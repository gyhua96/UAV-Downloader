#!/usr/bin/env python
# coding: utf-8
"""KanAV (kanav.ad / kanav.info) HLS downloader and browse/search adapter."""

from __future__ import annotations

import base64
import html
import json
import re
import threading
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit, urlunsplit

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


KANAV_ROOT = 'https://kanav.ad'
_HOSTS = frozenset({'kanav.ad', 'www.kanav.ad', 'kanav.info', 'www.kanav.info'})
_BLOCKED_MSG = "所有鏡像都被 Cloudflare 阻擋（可能是你的網路/IP 信譽問題，請改用 VPN 或不同網路）"

_browser_scraper = None
_browser_scraper_lock = threading.Lock()


def _make_scraper():
    if _use_cffi:
        return cffi_requests.Session(impersonate='chrome')
    return cloudscraper.create_scraper(browser=request_headers, delay=10)


def _clean_text(value) -> str:
    return ' '.join(html.unescape(str(value or '')).replace('\xa0', ' ').split())


def _extract_vod_id(url: str) -> str | None:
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
    match = re.fullmatch(
        r'/index\.php/vod/(?:play/id/([1-9][0-9]*)/sid/[1-9][0-9]*/nid/[1-9][0-9]*|detail/id/([1-9][0-9]*))\.html',
        parsed.path,
    )
    if not match:
        return None
    return match.group(1) or match.group(2)


def _extract_player_aaaa(html_text: str) -> dict | None:
    for match in re.finditer(r'player_aaaa\s*=\s*', str(html_text or '')):
        try:
            payload, _end = json.JSONDecoder().raw_decode(html_text, match.end())
        except (ValueError, RecursionError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _decode_player_url(player_data: dict) -> str | None:
    raw = str(player_data.get('url') or '').strip()
    if not raw:
        return None
    encrypt = player_data.get('encrypt', 0)
    try:
        encrypt_mode = int(encrypt)
    except (TypeError, ValueError):
        encrypt_mode = 0

    decoded = raw
    if encrypt_mode == 2:
        try:
            padded = raw + '=' * (-len(raw) % 4)
            decoded = unquote(base64.b64decode(padded).decode('utf-8'))
        except Exception:
            return None
    elif encrypt_mode == 1:
        decoded = unquote(raw)
    elif not decoded.startswith('http'):
        # Fallback if encrypt flag was omitted on a base64-encoded MacCMS URL.
        try:
            padded = raw + '=' * (-len(raw) % 4)
            candidate = unquote(base64.b64decode(padded).decode('utf-8'))
            if candidate.startswith('https://'):
                decoded = candidate
        except Exception:
            pass
    return _public_https_url(decoded)


def _extract_title(soup, player_data: dict | None = None, fallback: str = '') -> str:
    candidates = []
    if isinstance(player_data, dict):
        vod_data = player_data.get('vod_data')
        if isinstance(vod_data, dict) and vod_data.get('vod_name'):
            candidates.append(vod_data['vod_name'])
    h1 = soup.find('h1')
    if h1:
        candidates.append(h1.get_text(' ', strip=True))
    meta = soup.select_one('meta[property="og:title"][content]')
    if meta:
        candidates.append(meta.get('content', ''))
    if soup.title:
        candidates.append(soup.title.get_text(' ', strip=True))
    for raw in candidates:
        title = _clean_text(raw)
        title = re.sub(r'\s*[-|]\s*KanAV.*$', '', title, flags=re.I)
        if title:
            return title
    return fallback


def _extract_image(soup, player_data: dict | None = None, base_url: str = KANAV_ROOT) -> str | None:
    candidates = []
    if isinstance(player_data, dict):
        vod_data = player_data.get('vod_data')
        if isinstance(vod_data, dict) and vod_data.get('vod_pic'):
            candidates.append(vod_data['vod_pic'])
    meta = soup.select_one('meta[property="og:image"][content]')
    if meta:
        candidates.append(meta.get('content', ''))
    for raw in candidates:
        url = _public_https_url(urljoin(base_url, str(raw or '').strip()))
        if url:
            return url
    return None


def _parse_videos(soup, listing_url: str = '') -> list[dict]:
    videos = []
    seen = set()
    for card in soup.select('div.video-item'):
        anchor = card.select_one('a[href*="/index.php/vod/play/"], a[href*="/index.php/vod/detail/"]')
        if not anchor:
            continue
        raw_url = urljoin(KANAV_ROOT, anchor.get('href', ''))
        vod_id = _extract_vod_id(raw_url)
        if not vod_id:
            continue
        # Canonicalize on kanav.ad while preserving the play path.
        parsed = urlsplit(raw_url)
        video_url = f'{KANAV_ROOT}{parsed.path}'
        if vod_id in seen:
            continue
        seen.add(vod_id)

        img = card.select_one('img')
        title_el = card.select_one('.entry-title, .video-title, h3, h4, h6')
        title = _clean_text(
            (title_el.get_text(' ', strip=True) if title_el else '')
            or (img.get('alt', '') if img else '')
            or anchor.get('title', '')
            or anchor.get_text(' ', strip=True))
        thumb = ''
        if img:
            raw_thumb = img.get('data-original') or img.get('data-src') or img.get('src') or ''
            if raw_thumb:
                thumb = urljoin(KANAV_ROOT, raw_thumb)
        dur_el = card.select_one('.model-view')
        item = {
            'url': video_url,
            'title': title or f'KanAV {vod_id}',
            'thumbnail': thumb,
            'duration': _clean_text(dur_el.get_text(' ', strip=True)) if dur_el else '',
            'date': '',
        }
        if listing_url:
            item['_source_listing_url'] = listing_url
        videos.append(item)

    if videos:
        return videos

    for anchor in soup.select('a[href*="/index.php/vod/play/"], a[href*="/index.php/vod/detail/"]'):
        raw_url = urljoin(KANAV_ROOT, anchor.get('href', ''))
        vod_id = _extract_vod_id(raw_url)
        if not vod_id or vod_id in seen:
            continue
        seen.add(vod_id)
        parsed = urlsplit(raw_url)
        video_url = f'{KANAV_ROOT}{parsed.path}'
        img = anchor.select_one('img')
        title = _clean_text(
            anchor.get('title', '')
            or (img.get('alt', '') if img else '')
            or anchor.get_text(' ', strip=True))
        thumb = urljoin(KANAV_ROOT, (img.get('data-original') or img.get('data-src') or img.get('src') or '')) if img else ''
        item = {
            'url': video_url,
            'title': title or f'KanAV {vod_id}',
            'thumbnail': thumb,
            'duration': '',
            'date': '',
        }
        if listing_url:
            item['_source_listing_url'] = listing_url
        videos.append(item)
    return videos


class SiteKanAV(M3U8Crawler):
    website_pattern = (
        r'https://(?:www\.)?kanav\.(?:ad|info)/index\.php/vod/'
        r'(?:play/id/[1-9][0-9]*/sid/[1-9][0-9]*/nid/[1-9][0-9]*|detail/id/[1-9][0-9]*)\.html\Z'
    )
    website_dirname_pattern = (
        r'https://(?:www\.)?kanav\.(?:ad|info)/index\.php/vod/'
        r'(?:play|detail)/id/([1-9][0-9]*)(?:/sid/[1-9][0-9]*/nid/[1-9][0-9]*)?\.html\Z'
    )

    @classmethod
    def validate_url(cls, url):
        return _extract_vod_id(url)

    def get_url_infos(self):
        vod_id = self.validate_url(self._url)
        if not vod_id:
            raise Exception(f'無效的 KanAV 網址: {self._url}')
        with _make_scraper() as scraper:
            def _validate(resp):
                return 'player_aaaa' in resp.text or '/index.php/vod/play/' in resp.text

            page_resp, host, reason = fetch_with_mirrors(
                scraper, self._url, 'kanav', _validate, timeout=30)
            if reason == 'blocked':
                raise MirrorsBlockedError(_BLOCKED_MSG)
            if reason != 'ok':
                raise Exception(f'頁面解析失敗（版面改版或影片不存在）: {self._url}')

            html_text = page_resp.text
            player_data = _extract_player_aaaa(html_text)
            if player_data is None:
                # Detail page -> follow its play page link (or default sid/1/nid/1).
                play_match = re.search(
                    r'href="(/index\.php/vod/play/id/' + re.escape(vod_id) + r'/sid/\d+/nid/\d+\.html)"',
                    html_text,
                )
                play_path = play_match.group(1) if play_match else f'/index.php/vod/play/id/{vod_id}/sid/1/nid/1.html'
                play_resp = scraper.get(
                    f'https://{host}{play_path}',
                    headers={'Referer': f'https://{host}/'},
                    timeout=30,
                    **config.proxy_request_kwargs(),
                )
                if int(getattr(play_resp, 'status_code', 0) or 0) >= 400:
                    raise Exception(f'KanAV 播放頁讀取失敗 (HTTP {play_resp.status_code})')
                html_text = play_resp.text
                player_data = _extract_player_aaaa(html_text)

            if not player_data:
                raise Exception(f'找不到 KanAV 播放器資料: {self._url}')
            m3u8_url = _decode_player_url(player_data)
            if not m3u8_url:
                raise Exception(f'無法解析 KanAV 影片串流: {self._url}')

            soup = BeautifulSoup(html_text, 'html.parser')
            title = _extract_title(soup, player_data, fallback=f'KanAV {vod_id}')
            image_url = _extract_image(soup, player_data, f'https://{host}/')

        self._targetName = title
        self._imageUrl = image_url
        self._m3u8url = m3u8_url
        self._extra_headers = {'Referer': f'https://{host}/'}


class KanAVBrowser:
    """Fetches categories and video listings from kanav.ad."""

    _url_root = KANAV_ROOT

    HOMEPAGE_SECTIONS = [
        ('中文字幕', 'https://kanav.ad/index.php/vod/type/id/1.html'),
        ('日韓有碼', 'https://kanav.ad/index.php/vod/type/id/2.html'),
        ('日韓無碼', 'https://kanav.ad/index.php/vod/type/id/3.html'),
        ('國產AV', 'https://kanav.ad/index.php/vod/type/id/4.html'),
        ('流出自拍', 'https://kanav.ad/index.php/vod/type/id/22.html'),
        ('動漫番劇', 'https://kanav.ad/index.php/vod/type/id/20.html'),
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
        if SiteKanAV.validate_url(url):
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
        return f'{KANAV_ROOT}/index.php/vod/search.html?wd={quote(str(query or "").strip(), safe="")}'

    @classmethod
    def page_url(cls, base_url: str, page: int) -> str:
        if page <= 1:
            return base_url
        parsed = urlsplit(base_url)
        path = parsed.path or '/'
        if path == '/index.php/vod/search.html':
            params = dict(parse_qsl(parsed.query, keep_blank_values=True))
            wd = quote(params.get('wd', ''), safe='')
            if wd:
                return f'{parsed.scheme}://{parsed.netloc}/index.php/vod/search/page/{page}/wd/{wd}.html'
        m_search = re.fullmatch(r'/index\.php/vod/search/page/\d+/wd/(.+)\.html', path)
        if m_search:
            return f'{parsed.scheme}://{parsed.netloc}/index.php/vod/search/page/{page}/wd/{m_search.group(1)}.html'
        m_type = re.fullmatch(r'(/index\.php/vod/type/id/\d+)(?:/page/\d+)?\.html', path)
        if m_type:
            return f'{parsed.scheme}://{parsed.netloc}{m_type.group(1)}/page/{page}.html'
        if path in ('', '/'):
            return f'{parsed.scheme}://{parsed.netloc}/index.php/vod/type/id/1/page/{page}.html'
        return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ''))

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
            return 'video-item' in resp.text or '/index.php/vod/play/' in resp.text or 'KanAV' in resp.text

        resp, _host, reason = fetch_with_mirrors(cls._get_scraper(), url, 'kanav', _validate)
        if reason == 'blocked':
            raise MirrorsBlockedError(_BLOCKED_MSG)
        if reason != 'ok':
            raise RuntimeError(
                'KanAV returned an unrecognized listing page. '
                'Check proxy/network access or retry later.'
            )
        soup = BeautifulSoup(resp.content, 'html.parser')
        return _parse_videos(soup, listing_url=url)
