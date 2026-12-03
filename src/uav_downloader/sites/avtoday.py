#!/usr/bin/env python
# coding: utf-8
"""AvToday (avtoday.io) HLS and direct-MP4 downloader and browse/search adapter."""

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
    MirrorsBlockedError,
    fetch_with_mirrors,
    request_headers,
)
from uav_downloader.sites.supjav import SiteSupJav, _public_https_url


AVTODAY_ROOT = 'https://avtoday.io'
_HOSTS = frozenset({'avtoday.io', 'www.avtoday.io'})
_BLOCKED_MSG = "所有鏡像都被 Cloudflare 阻擋（可能是你的網路/IP 信譽問題，請改用 VPN 或不同網路）"

_browser_scraper = None
_browser_scraper_lock = threading.Lock()


def _make_scraper():
    if _use_cffi:
        return cffi_requests.Session(impersonate='chrome')
    return cloudscraper.create_scraper(browser=request_headers, delay=10)


def _clean_text(value) -> str:
    return ' '.join(html.unescape(str(value or '')).replace('\xa0', ' ').split())


def _extract_video_code(url: str) -> str | None:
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
            or parsed.port not in (None, 443) or parsed.query or parsed.fragment):
        return None
    match = re.fullmatch(r'/(?:(?:en|cht|chs)/)?video/([A-Za-z0-9_-]+)\.html', parsed.path)
    if not match:
        return None
    return match.group(1)


def _extract_title(soup, fallback_code: str = '') -> str:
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
        title = re.sub(r'\s*[-|]\s*AVToday.*$', '', title, flags=re.I)
        if title:
            return title
    return fallback_code


def _extract_image(soup, base_url: str = AVTODAY_ROOT) -> str | None:
    meta = soup.select_one('meta[property="og:image"][content]')
    raw = meta.get('content', '') if meta else ''
    if not raw:
        return None
    return _public_https_url(urljoin(base_url, raw))


def _extract_player_path(html_text: str, fallback_code: str) -> str:
    match = re.search(r'src="(/player\?s=[A-Za-z0-9_-]+)"', str(html_text or ''))
    if match:
        return match.group(1)
    return f'/player?s={quote(fallback_code, safe="")}'


def _extract_player_streams(player_html: str) -> tuple[str | None, str | None]:
    """Return (m3u8_url, direct_mp4_url) from AvToday's /player?s=... markup."""
    text = str(player_html or '').replace('\\/', '/')
    m3u8_url = None
    direct_url = None

    m_hls = re.search(r"var\s+m3u8_url\s*=\s*['\"]([^'\"]*)['\"]", text)
    if m_hls and m_hls.group(1).strip():
        m3u8_url = _public_https_url(m_hls.group(1).strip())

    m_mp4 = re.search(r"var\s+video_link\s*=\s*['\"]([^'\"]*)['\"]", text)
    if m_mp4 and m_mp4.group(1).strip():
        direct_url = _public_https_url(m_mp4.group(1).strip())

    if not m3u8_url:
        m_any = re.search(r'https://[^\s"\'<>]+\.m3u8(?:[^\s"\'<>]*)?', text)
        if m_any:
            m3u8_url = _public_https_url(m_any.group(0))
    return m3u8_url, direct_url


def _extract_bg_thumbnail(card, base_url: str = AVTODAY_ROOT) -> str:
    video_el = card.select_one('video[style], [style*="background"]')
    if video_el:
        style = video_el.get('style', '')
        match = re.search(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)", style)
        if match:
            return urljoin(base_url, match.group(1).strip())
    img = card.select_one('img')
    if img:
        raw = img.get('data-src') or img.get('src') or ''
        if raw:
            return urljoin(base_url, raw)
    return ''


def _parse_videos(soup, listing_url: str = '') -> list[dict]:
    videos = []
    seen = set()
    for thumb_col in soup.select('div.thumbnail'):
        real_card = thumb_col.select_one('div.video-card.real-card')
        if real_card is None:
            continue
        anchor = (
            thumb_col.select_one('.video-title a[href*="/video/"]')
            or real_card.select_one('a[href*="/video/"]')
        )
        if not anchor:
            continue
        raw_url = urljoin(AVTODAY_ROOT, anchor.get('href', ''))
        code = _extract_video_code(raw_url)
        if not code or code in seen:
            continue
        seen.add(code)
        parsed = urlsplit(raw_url)
        video_url = f'{AVTODAY_ROOT}{parsed.path}'

        title_el = thumb_col.select_one('.video-title a, .video-title')
        dur_el = thumb_col.select_one('.video-duration')
        date_el = thumb_col.select_one('.video-date')
        title = _clean_text(title_el.get_text(' ', strip=True) if title_el else code)
        item = {
            'url': video_url,
            'title': title or code,
            'thumbnail': _extract_bg_thumbnail(real_card, AVTODAY_ROOT),
            'duration': _clean_text(dur_el.get_text(' ', strip=True)) if dur_el else '',
            'date': _clean_text(date_el.get_text(' ', strip=True)) if date_el else '',
        }
        if listing_url:
            item['_source_listing_url'] = listing_url
        videos.append(item)
    return videos


class SiteAvToday(SiteSupJav):
    website_pattern = r'https://(?:www\.)?avtoday\.io/(?:(?:en|cht|chs)/)?video/[A-Za-z0-9_-]+\.html\Z'
    website_dirname_pattern = r'https://(?:www\.)?avtoday\.io/(?:(?:en|cht|chs)/)?video/([A-Za-z0-9_-]+)\.html\Z'
    direct_site_name = 'AvToday'
    direct_default_referer = AVTODAY_ROOT + '/'

    def _transform_segment(self, data):
        return data

    @classmethod
    def validate_url(cls, url):
        return _extract_video_code(url)

    def get_url_infos(self):
        self._direct_url = None
        self._direct_referer = None
        self._hls_sources = []
        self._m3u8url = None

        code = self.validate_url(self._url)
        if not code:
            raise Exception(f'無效的 AvToday 網址: {self._url}')

        with _make_scraper() as scraper:
            def _validate(resp):
                return '/player?s=' in resp.text or 'og:title' in resp.text

            video_resp, host, reason = fetch_with_mirrors(
                scraper, self._url, 'avtoday', _validate, timeout=30)
            if reason == 'blocked':
                raise MirrorsBlockedError(_BLOCKED_MSG)
            if reason != 'ok':
                raise Exception(f'頁面解析失敗（版面改版或影片不存在）: {self._url}')

            soup = BeautifulSoup(video_resp.text, 'html.parser')
            title = _extract_title(soup, fallback_code=code)
            image_url = _extract_image(soup, f'https://{host}/')

            player_path = _extract_player_path(video_resp.text, code)
            player_url = f'https://{host}{player_path}'
            player_resp = scraper.get(
                player_url,
                headers={'Referer': str(getattr(video_resp, 'url', '') or self._url)},
                timeout=30,
                **config.proxy_request_kwargs(),
            )
            if int(getattr(player_resp, 'status_code', 0) or 0) >= 400:
                raise Exception(f'AvToday 播放器頁讀取失敗 (HTTP {player_resp.status_code})')
            m3u8_url, direct_url = _extract_player_streams(player_resp.text)
            if not m3u8_url and not direct_url:
                raise Exception(f'無法解析 AvToday 影片串流: {self._url}')

        self._targetName = title
        self._imageUrl = image_url
        if m3u8_url:
            headers = {'Referer': player_url}
            self._m3u8url = m3u8_url
            self._extra_headers = headers
            self._hls_sources = [('HLS', m3u8_url, headers)]
        if direct_url:
            self._direct_url = direct_url
            self._direct_referer = player_url
            if not self._extra_headers:
                self._extra_headers = {'Referer': player_url}


class AvTodayBrowser:
    """Fetches categories and video listings from avtoday.io."""

    _url_root = AVTODAY_ROOT

    HOMEPAGE_SECTIONS = [
        ('最新影片', 'https://avtoday.io/en/new.html'),
        ('熱門影片', 'https://avtoday.io/en/hot.html'),
        ('無碼影片', 'https://avtoday.io/en/no-mosaic.html'),
        ('中文字幕', 'https://avtoday.io/en/catalog/%E4%B8%AD%E6%96%87%E5%AD%97%E5%B9%95.html'),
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
        if SiteAvToday.validate_url(url):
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
        return f'{AVTODAY_ROOT}/search?s={quote(str(query or "").strip(), safe="")}'

    @classmethod
    def page_url(cls, base_url: str, page: int) -> str:
        if page <= 1:
            return base_url
        parsed = urlsplit(base_url)
        path = parsed.path or '/en/new.html'
        if path in ('', '/', '/en/index.html', '/cht/index.html', '/chs/index.html'):
            path = '/en/new.html'
        params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != 'page']
        params.append(('page', str(page)))
        return urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(params), ''))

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
            return 'real-card' in resp.text or '/video/' in resp.text or 'AVToday' in resp.text

        resp, _host, reason = fetch_with_mirrors(cls._get_scraper(), url, 'avtoday', _validate)
        if reason == 'blocked':
            raise MirrorsBlockedError(_BLOCKED_MSG)
        if reason != 'ok':
            raise RuntimeError(
                'AvToday returned an unrecognized listing page. '
                'Check proxy/network access or retry later.'
            )
        soup = BeautifulSoup(resp.content, 'html.parser')
        return _parse_videos(soup, listing_url=url)
