#!/usr/bin/env python
# coding: utf-8
"""HohoJ (hohoj.tv) HLS downloader and browse/search adapter."""

from __future__ import annotations

import html
import re
import threading
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import cloudscraper
try:
    from curl_cffi import requests as cffi_requests
    _use_cffi = True
except ImportError:
    _use_cffi = False
from bs4 import BeautifulSoup

from uav_downloader.core import config
from uav_downloader.i18n import sites as site_i18n
from uav_downloader.sites.base import (
    M3U8Crawler,
    MirrorsBlockedError,
    fetch_with_mirrors,
    request_headers,
)
from uav_downloader.sites.supjav import _public_https_url


HOHOJ_ROOT = 'https://hohoj.tv'
_HOSTS = frozenset({'hohoj.tv', 'www.hohoj.tv'})
_BLOCKED_MSG = "所有鏡像都被 Cloudflare 阻擋（可能是你的網路/IP 信譽問題，請改用 VPN 或不同網路）"

_browser_scraper = None
_browser_scraper_lock = threading.Lock()


def _make_scraper():
    if _use_cffi:
        return cffi_requests.Session(impersonate='chrome')
    return cloudscraper.create_scraper(browser=request_headers, delay=10)


def _clean_text(value) -> str:
    return ' '.join(html.unescape(str(value or '')).replace('\xa0', ' ').split())


def _extract_video_id(url: str) -> str | None:
    if (not isinstance(url, str) or len(url) > 2048
            or re.search(r'[\s\\\x00-\x1f\x7f]', url)):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    host = (parsed.hostname or '').lower()
    if (parsed.scheme != 'https' or host not in _HOSTS
            or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443) or parsed.fragment):
        return None
    if parsed.path not in ('/video', '/embed'):
        return None
    params = parse_qsl(parsed.query, keep_blank_values=True)
    if len(params) != 1 or params[0][0] != 'id':
        return None
    vid = params[0][1]
    if not re.fullmatch(r'[1-9][0-9]*', vid):
        return None
    return vid


def _extract_title(soup) -> str:
    candidates = []
    meta = soup.select_one('meta[property="og:title"][content]')
    if meta:
        candidates.append(meta.get('content', ''))
    h1 = soup.find('h1')
    if h1:
        candidates.append(h1.get_text(' ', strip=True))
    if soup.title:
        candidates.append(soup.title.get_text(' ', strip=True))
    for raw in candidates:
        title = _clean_text(raw)
        title = re.sub(r'\s*HoHoJ\s+打J好幫手.*$', '', title, flags=re.I)
        title = re.sub(r'\s*\|\s*免費線上AV.*$', '', title, flags=re.I)
        title = re.sub(r'\s*[-|]\s*HoHoJ.*$', '', title, flags=re.I)
        if title:
            return title
    return ''


def _extract_image(soup, base_url: str = HOHOJ_ROOT) -> str | None:
    meta = soup.select_one('meta[property="og:image"][content]')
    raw = meta.get('content', '') if meta else ''
    if not raw:
        return None
    return _public_https_url(urljoin(base_url, raw))


def _extract_video_src(embed_html: str) -> str | None:
    text = str(embed_html or '').replace('\\/', '/')
    for pattern in (
        r'var\s+videoSrc\s*=\s*["\']([^"\']+)["\']',
        r'videoSrc\s*[:=]\s*["\']([^"\']+)["\']',
        r'https://[^\s"\'<>]+\.m3u8(?:[^\s"\'<>]*)?',
    ):
        match = re.search(pattern, text)
        if match:
            candidate = match.group(1) if match.lastindex else match.group(0)
            url = _public_https_url(candidate)
            if url:
                return url
    return None


def _parse_videos(soup, listing_url: str = '') -> list[dict]:
    videos = []
    seen = set()
    for card in soup.select('div.video-item'):
        anchor = card.select_one('a[href*="/video?id="]')
        if not anchor:
            continue
        raw_url = urljoin(HOHOJ_ROOT, anchor.get('href', ''))
        vid = _extract_video_id(raw_url)
        if not vid:
            continue
        video_url = f'{HOHOJ_ROOT}/video?id={vid}'
        if video_url in seen:
            continue
        seen.add(video_url)

        title_el = card.select_one('.video-item-title')
        img = card.select_one('img')
        title = _clean_text(
            title_el.get_text(' ', strip=True) if title_el
            else (img.get('alt', '') if img else ''))
        thumb = ''
        if img:
            raw_thumb = img.get('data-src') or img.get('src') or ''
            if raw_thumb and 'no_image' not in raw_thumb:
                thumb = urljoin(HOHOJ_ROOT, raw_thumb)
        item = {
            'url': video_url,
            'title': title or f'HohoJ {vid}',
            'thumbnail': thumb,
            'duration': '',
            'date': '',
        }
        if listing_url:
            item['_source_listing_url'] = listing_url
        videos.append(item)

    if videos:
        return videos

    # Fallback when page markup uses direct video anchors without .video-item.
    for anchor in soup.select('a[href*="/video?id="]'):
        raw_url = urljoin(HOHOJ_ROOT, anchor.get('href', ''))
        vid = _extract_video_id(raw_url)
        if not vid:
            continue
        video_url = f'{HOHOJ_ROOT}/video?id={vid}'
        if video_url in seen:
            continue
        seen.add(video_url)
        img = anchor.select_one('img')
        title = _clean_text(
            anchor.get('title', '')
            or (img.get('alt', '') if img else '')
            or anchor.get_text(' ', strip=True))
        thumb = urljoin(HOHOJ_ROOT, (img.get('data-src') or img.get('src') or '')) if img else ''
        item = {
            'url': video_url,
            'title': title or f'HohoJ {vid}',
            'thumbnail': thumb,
            'duration': '',
            'date': '',
        }
        if listing_url:
            item['_source_listing_url'] = listing_url
        videos.append(item)
    return videos


class SiteHohoJ(M3U8Crawler):
    website_pattern = r'https://(?:www\.)?hohoj\.tv/(?:video|embed)\?id=[1-9][0-9]*\Z'
    website_dirname_pattern = r'https://(?:www\.)?hohoj\.tv/(?:video|embed)\?id=([1-9][0-9]*)\Z'

    @classmethod
    def validate_url(cls, url):
        return _extract_video_id(url)

    def get_url_infos(self):
        vid = self.validate_url(self._url)
        if not vid:
            raise Exception(f'無效的 HohoJ 網址: {self._url}')
        video_url = f'{HOHOJ_ROOT}/video?id={vid}'
        with _make_scraper() as scraper:
            def _validate_video(resp):
                return '/embed?id=' in resp.text or 'og:title' in resp.text

            video_resp, host, reason = fetch_with_mirrors(
                scraper, video_url, 'hohoj', _validate_video, timeout=30)
            if reason == 'blocked':
                raise MirrorsBlockedError(_BLOCKED_MSG)
            if reason != 'ok':
                raise Exception(f'頁面解析失敗（版面改版或影片不存在）: {self._url}')

            soup = BeautifulSoup(video_resp.text, 'html.parser')
            title = _extract_title(soup) or f'HohoJ {vid}'
            image_url = _extract_image(soup, f'https://{host}/')

            embed_url = f'https://{host}/embed?id={vid}'
            embed_resp = scraper.get(
                embed_url,
                headers={'Referer': f'https://{host}/video?id={vid}'},
                timeout=30,
                **config.proxy_request_kwargs(),
            )
            if int(getattr(embed_resp, 'status_code', 0) or 0) >= 400:
                raise Exception(f'HohoJ 播放器頁讀取失敗 (HTTP {embed_resp.status_code})')
            m3u8_url = _extract_video_src(embed_resp.text)
            if not m3u8_url:
                raise Exception(f'無法解析 HohoJ 影片串流: {self._url}')

        self._targetName = title
        self._imageUrl = image_url
        self._m3u8url = m3u8_url
        self._extra_headers = {'Referer': f'https://{host}/'}


class HohoJBrowser:
    """Fetches categories and video listings from hohoj.tv."""

    _url_root = HOHOJ_ROOT

    HOMEPAGE_SECTIONS = [
        ('最近更新', 'https://hohoj.tv/search?type=all&order=latest'),
        ('中文字幕', 'https://hohoj.tv/search?type=chinese'),
        ('無碼', 'https://hohoj.tv/search?type=uncensored'),
        ('有碼', 'https://hohoj.tv/search?type=censored&order=latest'),
        ('歐美', 'https://hohoj.tv/search?type=europe'),
    ]

    @classmethod
    def _get_scraper(cls):
        global _browser_scraper
        with _browser_scraper_lock:
            if _browser_scraper is None:
                _browser_scraper = _make_scraper()
            return _browser_scraper

    @classmethod
    def is_listing_url(cls, url: str) -> bool:
        if (not isinstance(url, str) or len(url) > 2048
                or re.search(r'[\s\\\x00-\x1f\x7f]', url)):
            return False
        if SiteHohoJ.validate_url(url):
            return False
        try:
            parsed = urlsplit(url)
        except ValueError:
            return False
        host = (parsed.hostname or '').lower()
        return (parsed.scheme == 'https' and host in _HOSTS
                and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443))

    @classmethod
    def search_url(cls, query: str) -> str:
        return f'{HOHOJ_ROOT}/search?text={quote(str(query or "").strip(), safe="")}'

    @classmethod
    def page_url(cls, base_url: str, page: int) -> str:
        if page <= 1:
            return base_url
        parsed = urlsplit(base_url)
        if parsed.path in ('', '/') and not parsed.query:
            return f'{HOHOJ_ROOT}/search?type=all&p={page}'
        params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != 'p']
        params.append(('p', str(page)))
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ''))

    @classmethod
    def fetch_categories(cls) -> list[dict]:
        return [
            {
                'name': site_i18n.loc(site_i18n.CATEGORY_I18N, url, name),
                'url': url,
                'count': 0,
                'section': True,
            }
            for name, url in cls.HOMEPAGE_SECTIONS
        ]

    @classmethod
    def fetch_page(cls, url: str) -> list[dict]:
        def _validate(resp):
            return 'video-item' in resp.text or '/video?id=' in resp.text or 'HoHoJ' in resp.text

        resp, _host, reason = fetch_with_mirrors(cls._get_scraper(), url, 'hohoj', _validate)
        if reason == 'blocked':
            raise MirrorsBlockedError(_BLOCKED_MSG)
        if reason != 'ok':
            raise RuntimeError(
                'HohoJ returned an unrecognized listing page. '
                'Check proxy/network access or retry later.'
            )
        soup = BeautifulSoup(resp.content, 'html.parser')
        return _parse_videos(soup, listing_url=url)
