#!/usr/bin/env python
# coding: utf-8
"""MemoJav (memojav.org / memojav.com) HLS and direct-MP4 downloader and browse adapter."""

from __future__ import annotations

import base64
import html
import json
import re
import threading
import time
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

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


MEMOJAV_ROOT = 'https://memojav.org'
_HOSTS = frozenset({'memojav.org', 'www.memojav.org', 'memojav.com', 'www.memojav.com'})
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
    match = re.fullmatch(r'/(?:video|embed)/([A-Za-z0-9_-]+)/?', parsed.path)
    if not match:
        return None
    slug = match.group(1)
    # /video/page-2 is MemoJav's listing pagination path, not a video slug.
    if re.fullmatch(r'page-\d+', slug, flags=re.I):
        return None
    return slug


def _build_video_sig(timestamp_ms: int | None = None) -> tuple[str, int]:
    """Compute MemoJav's get_video_info.php sig & sts parameters."""
    ts = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    encoded = base64.b64encode(str(ts).encode('ascii')).decode('ascii')
    start = max(0, len(encoded) - 12)
    sig = encoded[start:start + 10]
    sts = 1 + sum(ord(ch) * idx * 1743 for idx, ch in enumerate(sig))
    return sig, sts


def _parse_video_info_payload(raw_text: str) -> dict | None:
    text = str(raw_text or '').strip()
    if 'for (;;);' in text:
        text = text.split('for (;;);', 1)[1].strip()
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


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
        title = re.sub(r'\s*[-|]\s*MemoJav.*$', '', title, flags=re.I)
        title = re.sub(r'^([A-Za-z0-9_-]+)\s+Video\s*\|\s*', r'\1 ', title, flags=re.I)
        title = re.sub(r'^([A-Za-z0-9_-]+)\s*\|\s*', r'\1 ', title)
        if title:
            return title
    return fallback_code


def _extract_image(soup, base_url: str = MEMOJAV_ROOT) -> str | None:
    meta = soup.select_one('meta[property="og:image"][content]')
    raw = meta.get('content', '') if meta else ''
    if not raw:
        return None
    return _public_https_url(urljoin(base_url, raw))


def _parse_videos(soup, listing_url: str = '') -> list[dict]:
    videos = []
    seen = set()
    for anchor in soup.select('a.video-item[href^="/video/"], a[href*="/video/"]'):
        raw_url = urljoin(MEMOJAV_ROOT, anchor.get('href', ''))
        code = _extract_video_code(raw_url)
        if not code:
            continue
        video_url = f'{MEMOJAV_ROOT}/video/{code}'
        if video_url in seen:
            continue
        seen.add(video_url)

        title_el = anchor.select_one('.video-title')
        meta_el = anchor.select_one('.video-metadata')
        img = anchor.select_one('img')
        title_text = _clean_text(
            title_el.get_text(' ', strip=True) if title_el
            else (img.get('alt', '') if img else anchor.get_text(' ', strip=True)))
        # Ensure the JAV code leads the display title for deduplication/filename consistency.
        if title_text and not title_text.upper().startswith(code.upper()):
            title = f'{code} {title_text}'
        else:
            title = title_text or code
        thumb = ''
        if img:
            raw_thumb = img.get('data-src') or img.get('src') or ''
            if raw_thumb:
                thumb = urljoin(MEMOJAV_ROOT, raw_thumb)
        item = {
            'url': video_url,
            'title': title,
            'thumbnail': thumb,
            'duration': '',
            'date': '',
            'meta': _clean_text(meta_el.get_text(' ', strip=True)) if meta_el else '',
        }
        if listing_url:
            item['_source_listing_url'] = listing_url
        videos.append(item)
    return videos


class SiteMemoJav(SiteSupJav):
    website_pattern = r'https://(?:www\.)?memojav\.(?:org|com)/(?:video|embed)/[A-Za-z0-9_-]+/?\Z'
    website_dirname_pattern = r'https://(?:www\.)?memojav\.(?:org|com)/(?:video|embed)/([A-Za-z0-9_-]+)/?\Z'
    direct_site_name = 'MemoJav'
    direct_default_referer = MEMOJAV_ROOT + '/'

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
            raise Exception(f'無效的 MemoJav 網址: {self._url}')
        video_url = f'{MEMOJAV_ROOT}/video/{code}'

        with _make_scraper() as scraper:
            def _validate_video(resp):
                return 'og:title' in resp.text or f'/embed/{code}' in resp.text

            video_resp, host, reason = fetch_with_mirrors(
                scraper, video_url, 'memojav', _validate_video, timeout=30)
            if reason == 'blocked':
                raise MirrorsBlockedError(_BLOCKED_MSG)
            if reason != 'ok':
                raise Exception(f'頁面解析失敗（版面改版或影片不存在）: {self._url}')

            soup = BeautifulSoup(video_resp.text, 'html.parser')
            title = _extract_title(soup, fallback_code=code)
            image_url = _extract_image(soup, f'https://{host}/')

            sig, sts = _build_video_sig()
            info_url = (
                f'https://{host}/hls/get_video_info.php'
                f'?id={quote(code, safe="")}&sig={sig}&sts={sts}'
            )
            info_resp = scraper.get(
                info_url,
                headers={'Referer': f'https://{host}/embed/{code}'},
                timeout=30,
                **config.proxy_request_kwargs(),
            )
            if int(getattr(info_resp, 'status_code', 0) or 0) >= 400:
                raise Exception(f'MemoJav 影片資訊讀取失敗 (HTTP {info_resp.status_code})')
            payload = _parse_video_info_payload(info_resp.text)
            if not payload or not payload.get('success'):
                detail = (payload or {}).get('reason') or (payload or {}).get('type') or '無可用串流'
                raise Exception(f'MemoJav 影片不可用 ({detail}): {self._url}')

            stream_type = str(payload.get('type') or '').lower()
            raw_stream_url = unquote(str(payload.get('url') or '').strip())
            media_url = _public_https_url(raw_stream_url)
            if not media_url:
                raise Exception(f'MemoJav 回傳無效的串流網址: {self._url}')

        referer = f'https://{host}/'
        self._targetName = title
        self._imageUrl = image_url
        if stream_type == 'mp4' and not urlsplit(media_url).path.lower().endswith('.m3u8'):
            self._direct_url = media_url
            self._direct_referer = referer
            self._extra_headers = {'Referer': referer}
        else:
            self._m3u8url = media_url
            self._extra_headers = {'Referer': referer}
            self._hls_sources = [('HLS', media_url, {'Referer': referer})]


class MemoJavBrowser:
    """Fetches categories and video listings from memojav.org."""

    _url_root = MEMOJAV_ROOT

    HOMEPAGE_SECTIONS = [
        ('最新影片', 'https://memojav.org/video/'),
        ('精選影片', 'https://memojav.org/best/'),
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
        if SiteMemoJav.validate_url(url):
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
        # MemoJav delegates site search to Google, so direct code lookup opens /video/{CODE}.
        code = re.sub(r'\s+', '-', str(query or '').strip()).upper()
        if not code:
            return f'{MEMOJAV_ROOT}/video/'
        return f'{MEMOJAV_ROOT}/video/{quote(code, safe="")}'

    @classmethod
    def page_url(cls, base_url: str, page: int) -> str:
        if page <= 1:
            return base_url
        parsed = urlsplit(base_url)
        path = parsed.path or '/video/'
        if path == '/':
            path = '/video/'
        path = re.sub(r'/page-\d+/?$', '', path.rstrip('/'))
        new_path = f'{path}/page-{page}'
        return urlunsplit((parsed.scheme, parsed.netloc, new_path, parsed.query, ''))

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
            return 'video-item' in resp.text or 'og:title' in resp.text

        resp, host, reason = fetch_with_mirrors(cls._get_scraper(), url, 'memojav', _validate)
        if reason == 'blocked':
            raise MirrorsBlockedError(_BLOCKED_MSG)
        if reason != 'ok':
            raise RuntimeError(
                'MemoJav returned an unrecognized listing page. '
                'Check proxy/network access or retry later.'
            )
        soup = BeautifulSoup(resp.content, 'html.parser')
        # Direct single-video search lookup (/video/{CODE}) returns that video card first.
        direct_code = _extract_video_code(url)
        if direct_code:
            title = _extract_title(soup, fallback_code=direct_code)
            thumb = _extract_image(soup, f'https://{host}/') or ''
            return [{
                'url': f'{MEMOJAV_ROOT}/video/{direct_code}',
                'title': title,
                'thumbnail': thumb,
                'duration': '',
                'date': '',
                '_source_listing_url': url,
            }]
        return _parse_videos(soup, listing_url=url)
