"""Offline unit and integration tests for HohoJ, MemoJav, KanAV, and AvToday."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from urllib.parse import quote

from bs4 import BeautifulSoup
import pytest

from uav_downloader import metadata, sites
from uav_downloader.apps import browse, downloads, watch, watch_categories
from uav_downloader.cli.args import get_parser
from uav_downloader.core import config
from uav_downloader.core.video_identity import SOURCE_PRIORITY, site_from_url
from uav_downloader.sites import avtoday, base as base_mod, hohoj, kanav, memojav
from uav_downloader.web.queue import validate_job


class _FakeResponse:
    def __init__(self, text='', status_code=200, url='https://example.test/', headers=None):
        self.text = text
        self.content = text.encode('utf-8')
        self.status_code = status_code
        self.url = url
        self.headers = headers or {}


class _FakeSession:
    def __init__(self, routes):
        self._routes = routes
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for pattern, resp in self._routes:
            if pattern in url:
                return resp(url, kwargs) if callable(resp) else resp
        return _FakeResponse('Not Found', status_code=404, url=url)


# ── Registry, URL validation, and web queue security ─────────────────────────


@pytest.mark.parametrize('url,cls_name,expected_id,expected_site', [
    ('https://hohoj.tv/video?id=4970', 'SiteHohoJ', '4970', 'HohoJ'),
    ('https://www.hohoj.tv/video?id=4970', 'SiteHohoJ', '4970', 'HohoJ'),
    ('https://hohoj.tv/embed?id=4970', 'SiteHohoJ', '4970', 'HohoJ'),
    ('https://memojav.org/video/SDDE-777', 'SiteMemoJav', 'SDDE-777', 'MemoJav'),
    ('https://memojav.com/video/SDDE-777/', 'SiteMemoJav', 'SDDE-777', 'MemoJav'),
    ('https://www.memojav.org/embed/SDDE-777', 'SiteMemoJav', 'SDDE-777', 'MemoJav'),
    ('https://kanav.ad/index.php/vod/play/id/133542/sid/1/nid/1.html', 'SiteKanAV', '133542', 'KanAV'),
    ('https://kanav.info/index.php/vod/detail/id/133542.html', 'SiteKanAV', '133542', 'KanAV'),
    ('https://avtoday.io/en/video/FNS-280.html', 'SiteAvToday', 'FNS-280', 'AvToday'),
    ('https://avtoday.io/cht/video/FNS-280.html', 'SiteAvToday', 'FNS-280', 'AvToday'),
    ('https://www.avtoday.io/video/FNS-280.html', 'SiteAvToday', 'FNS-280', 'AvToday'),
])
def test_registry_and_web_queue_accept_canonical_urls(url, cls_name, expected_id, expected_site):
    adapter = sites.validate_url(url)
    assert adapter is not None
    assert adapter.__name__ == cls_name
    assert adapter in sites.FEATURED_SITE_CLASSES
    assert adapter.validate_url(url) == expected_id
    assert validate_job({'url': url})['url'] == url
    assert site_from_url(url) == expected_site
    assert downloads.site_name(url) == expected_site
    assert expected_site in SOURCE_PRIORITY
    assert expected_site in metadata.FEATURED_SITES


@pytest.mark.parametrize('url', [
    'http://hohoj.tv/video?id=4970',
    'https://hohoj.tv/video?id=0',
    'https://hohoj.tv/video?id=4970&extra=1',
    'https://hohoj.tv/video?id=4970#frag',
    'https://evil.hohoj.tv/video?id=4970',
    'https://user:pass@hohoj.tv/video?id=4970',
    'https://hohoj.tv:8443/video?id=4970',
    'https://memojav.org/video/page-2',
    'https://memojav.org/video/SDDE-777?token=secret',
    'https://memojav.org/video/../../etc',
    'https://memojav.org.evil.test/video/SDDE-777',
    'https://kanav.ad/index.php/vod/type/id/1.html',
    'https://kanav.ad/index.php/vod/play/id/0/sid/1/nid/1.html',
    'https://kanav.ad/index.php/vod/play/id/133542/sid/1/nid/1.html?x=1',
    'https://avtoday.io/en/new.html',
    'https://avtoday.io/en/video/FNS-280.html?x=1',
    'https://avtoday.io/en/video/../../FNS-280.html',
    'https://avtoday.io.evil.test/en/video/FNS-280.html',
])
def test_registry_and_web_queue_reject_unsafe_or_nonvideo_urls(url):
    assert sites.validate_url(url) is None
    with pytest.raises(ValueError):
        validate_job({'url': url})


# ── Browser / Watcher / CLI integration ──────────────────────────────────────


@pytest.mark.parametrize('site_name,browser_cls', [
    ('HohoJ', hohoj.HohoJBrowser),
    ('MemoJav', memojav.MemoJavBrowser),
    ('KanAV', kanav.KanAVBrowser),
    ('AvToday', avtoday.AvTodayBrowser),
])
def test_browser_and_watcher_registration(site_name, browser_cls):
    assert browse.SITES[site_name]['browser'] is browser_cls
    assert watch_categories.SITES[site_name]['browser'] is browser_cls
    targets = list(watch_categories.iter_targets(site_name))
    assert len(targets) >= 2
    assert len({t['id'] for t in targets}) == len(targets)
    assert all(t['url'].startswith('https://') for t in targets)
    cats = browser_cls.fetch_categories()
    assert len(cats) == len(browser_cls.HOMEPAGE_SECTIONS)
    assert site_name in get_parser().format_help()


@pytest.mark.parametrize('url,expected', [
    ('https://hohoj.tv/search?type=chinese', True),
    ('https://hohoj.tv/video?id=4970', False),
    ('https://memojav.org/video/', True),
    ('https://memojav.org/video/page-2', True),
    ('https://memojav.org/best/', True),
    ('https://memojav.org/video/SDDE-777', False),
    ('https://kanav.ad/index.php/vod/type/id/1.html', True),
    ('https://kanav.ad/index.php/vod/play/id/133542/sid/1/nid/1.html', False),
    ('https://avtoday.io/en/new.html', True),
    ('https://avtoday.io/en/video/FNS-280.html', False),
])
def test_browse_is_listing_url_distinguishes_videos_and_listings(url, expected):
    assert browse.ModernApp._is_listing_url(None, url) is expected


@pytest.mark.parametrize('site_key,query,expected_url', [
    ('HohoJ', 'GMA-060', 'https://hohoj.tv/search?text=GMA-060'),
    ('MemoJav', 'sdde-777', 'https://memojav.org/video/SDDE-777'),
    ('KanAV', 'GMA-060', 'https://kanav.ad/index.php/vod/search.html?wd=GMA-060'),
    ('AvToday', 'FNS-280', 'https://avtoday.io/search?s=FNS-280'),
])
def test_browse_on_search_uses_site_specific_browser(site_key, query, expected_url):
    app = SimpleNamespace(
        _site_key=site_key,
        _search_var=SimpleNamespace(get=lambda: query),
        _selected_urls=set(),
        _selected_videos={},
        _selected_source_subtitle_evidence={},
        _update_selection_count=lambda: None,
        _load_page=lambda: None,
    )
    browse.ModernApp._on_search(app)
    assert app._current_base_url == expected_url
    assert app._page == 1


def test_pagination_and_filename_templates():
    worker = watch.SmallToolWorker.__new__(watch.SmallToolWorker)
    assert worker._build_page_url('HohoJ', 'https://hohoj.tv/search?type=chinese', 2) == (
        'https://hohoj.tv/search?type=chinese&p=2')
    assert worker._build_page_url('MemoJav', 'https://memojav.org/video/', 3) == (
        'https://memojav.org/video/page-3')
    assert worker._build_page_url('KanAV', 'https://kanav.ad/index.php/vod/type/id/1.html', 2) == (
        'https://kanav.ad/index.php/vod/type/id/1/page/2.html')
    assert worker._build_page_url('KanAV', 'https://kanav.ad/index.php/vod/search.html?wd=SDDE', 2) == (
        'https://kanav.ad/index.php/vod/search/page/2/wd/SDDE.html')
    assert worker._build_page_url('AvToday', 'https://avtoday.io/en/new.html', 2) == (
        'https://avtoday.io/en/new.html?page=2')

    assert base_mod._apply_filename_template(
        'GMA-060 Sample', '4970', 'https://hohoj.tv/video?id=4970', '[{site}] {code}'
    ) == '[HohoJ] GMA-060'
    assert base_mod._apply_filename_template(
        'SDDE-777 Sample', 'SDDE-777', 'https://memojav.org/video/SDDE-777', '[{site}] {code}'
    ) == '[MemoJav] SDDE-777'
    assert base_mod._apply_filename_template(
        'ABC-123 Sample', '133542', 'https://kanav.ad/index.php/vod/play/id/133542/sid/1/nid/1.html',
        '[{site}] {code}'
    ) == '[KanAV] ABC-123'
    assert base_mod._apply_filename_template(
        'FNS-280 Sample', 'FNS-280', 'https://avtoday.io/en/video/FNS-280.html', '[{site}] {code}'
    ) == '[AvToday] FNS-280'


# ── HohoJ parsing & crawler ──────────────────────────────────────────────────


def test_hohoj_parsing_and_crawler(monkeypatch, tmp_path):
    video_html = '''
    <html><head>
      <meta property="og:title" content="GMA-060 測試影片 HoHoJ 打J好幫手 | 免費線上AV" />
      <meta property="og:image" content="https://cdn-1.ggjav.com/media/video/large_1.jpg" />
    </head><body><iframe src="/embed?id=4970"></iframe></body></html>
    '''
    embed_html = '<script>var videoSrc = "https://video-2.ggjav.com/video_1/135258-GMA-060.mp4/index.m3u8";</script>'
    session = _FakeSession([
        ('/video?id=4970', _FakeResponse(video_html, url='https://hohoj.tv/video?id=4970')),
        ('/embed?id=4970', _FakeResponse(embed_html, url='https://hohoj.tv/embed?id=4970')),
    ])
    monkeypatch.setattr(hohoj, '_make_scraper', lambda: session)
    monkeypatch.setattr(config, 'MIRRORS', {**config.MIRRORS, 'hohoj': ['hohoj.tv']})

    job = hohoj.SiteHohoJ('https://hohoj.tv/video?id=4970', savepath=str(tmp_path), silence=True)
    assert job.is_url_vaildate() is True
    assert job.target_name() == 'GMA-060 測試影片'
    assert job._imageUrl == 'https://cdn-1.ggjav.com/media/video/large_1.jpg'
    assert job._m3u8url == 'https://video-2.ggjav.com/video_1/135258-GMA-060.mp4/index.m3u8'
    assert job._extra_headers == {'Referer': 'https://hohoj.tv/'}

    listing = '''
    <div class="video-item">
      <a href="/video?id=4970">
        <img src="https://cdn-1.ggjav.com/media/video/small_1.jpg" alt="GMA-060 測試影片" />
        <div class="video-item-title">GMA-060 測試影片</div>
      </a>
    </div>
    '''
    items = hohoj._parse_videos(BeautifulSoup(listing, 'html.parser'), 'https://hohoj.tv/search?type=chinese')
    assert len(items) == 1
    assert items[0]['url'] == 'https://hohoj.tv/video?id=4970'
    assert items[0]['title'] == 'GMA-060 測試影片'
    assert items[0]['thumbnail'] == 'https://cdn-1.ggjav.com/media/video/small_1.jpg'


# ── MemoJav sig, parsing & crawler (HLS + direct MP4) ────────────────────────


def test_memojav_sig_and_hls_and_mp4_modes(monkeypatch, tmp_path):
    sig, sts = memojav._build_video_sig(1796285358123)
    assert len(sig) == 10
    assert sts == 1 + sum(ord(ch) * i * 1743 for i, ch in enumerate(sig))

    video_html = '''
    <html><head>
      <meta property="og:title" content="SDDE-777 | Sample Title - MemoJav" />
      <meta property="og:image" content="https://pics.dmm.co.jp/digital/video/1sdde00777/1sdde00777pl.jpg" />
    </head><body><iframe src="/embed/SDDE-777"></iframe></body></html>
    '''
    hls_payload = 'for (;;);{"type":"hls","url":"https%3A%2F%2Fvideo10.memojav.net%2Fstream%2FSDDE-777%2Fmaster.m3u8","success":true}'
    session = _FakeSession([
        ('/video/SDDE-777', _FakeResponse(video_html, url='https://memojav.org/video/SDDE-777')),
        ('/hls/get_video_info.php', _FakeResponse(hls_payload, url='https://memojav.org/hls/get_video_info.php')),
    ])
    monkeypatch.setattr(memojav, '_make_scraper', lambda: session)
    monkeypatch.setattr(config, 'MIRRORS', {**config.MIRRORS, 'memojav': ['memojav.org', 'memojav.com']})

    job = memojav.SiteMemoJav('https://memojav.com/video/SDDE-777', savepath=str(tmp_path), silence=True)
    assert job.is_url_vaildate() is True
    assert job.target_name() == 'SDDE-777 Sample Title'
    assert job._m3u8url == 'https://video10.memojav.net/stream/SDDE-777/master.m3u8'
    assert job._direct_url is None

    mp4_payload = 'for (;;);{"type":"mp4","url":"https%3A%2F%2Fcdn.memojav.net%2FSDDE-777.mp4","success":true}'
    session2 = _FakeSession([
        ('/video/SDDE-777', _FakeResponse(video_html, url='https://memojav.org/video/SDDE-777')),
        ('/hls/get_video_info.php', _FakeResponse(mp4_payload, url='https://memojav.org/hls/get_video_info.php')),
    ])
    monkeypatch.setattr(memojav, '_make_scraper', lambda: session2)
    job2 = memojav.SiteMemoJav('https://memojav.org/video/SDDE-777', savepath=str(tmp_path), silence=True)
    assert job2.is_url_vaildate() is True
    assert job2._m3u8url is None
    assert job2._direct_url == 'https://cdn.memojav.net/SDDE-777.mp4'

    listing = '''
    <div id="relative-video">
      <a class="video-item" href="/video/SDDE-777">
        <img src="https://pics.dmm.co.jp/sample.jpg" alt="SDDE-777 POSTER" />
        <div class="video-metadata">SDDE-777 • SOD</div>
        <div class="video-title">Sample Title</div>
      </a>
    </div>
    '''
    items = memojav._parse_videos(BeautifulSoup(listing, 'html.parser'), 'https://memojav.org/video/')
    assert len(items) == 1
    assert items[0]['url'] == 'https://memojav.org/video/SDDE-777'
    assert items[0]['title'] == 'SDDE-777 Sample Title'


# ── KanAV MacCMS player_aaaa decoding & crawler ──────────────────────────────


def test_kanav_player_aaaa_decoding_and_crawler(monkeypatch, tmp_path):
    target_m3u8 = 'https://cdn15.11yun.space/GAV2/349911/349911.m3u8'
    encoded = base64.b64encode(quote(target_m3u8, safe='').encode('utf-8')).decode('ascii')
    play_html = f'''
    <html><head><title>ABC-123 測試 - KanAV</title></head><body>
    <script>var player_aaaa={{"encrypt":2,"vod_data":{{"vod_name":"ABC-123 測試"}},"url":"{encoded}"}}</script>
    </body></html>
    '''
    detail_html = '<a href="/index.php/vod/play/id/133542/sid/1/nid/1.html">Play</a>'
    session = _FakeSession([
        ('/index.php/vod/detail/id/133542.html', _FakeResponse(detail_html, url='https://kanav.ad/index.php/vod/detail/id/133542.html')),
        ('/index.php/vod/play/id/133542/sid/1/nid/1.html', _FakeResponse(play_html, url='https://kanav.ad/index.php/vod/play/id/133542/sid/1/nid/1.html')),
    ])
    monkeypatch.setattr(kanav, '_make_scraper', lambda: session)
    monkeypatch.setattr(config, 'MIRRORS', {**config.MIRRORS, 'kanav': ['kanav.ad', 'kanav.info']})

    job = kanav.SiteKanAV('https://kanav.info/index.php/vod/detail/id/133542.html', savepath=str(tmp_path), silence=True)
    assert job.is_url_vaildate() is True
    assert job.target_name() == 'ABC-123 測試'
    assert job._m3u8url == target_m3u8

    # Encrypt modes 1 and 0
    assert kanav._decode_player_url({'encrypt': 1, 'url': quote(target_m3u8, safe='')}) == target_m3u8
    assert kanav._decode_player_url({'encrypt': 0, 'url': target_m3u8}) == target_m3u8

    listing = '''
    <div class="video-item">
      <a href="/index.php/vod/play/id/133542/sid/1/nid/1.html">
        <img data-original="https://img.11yun.xyz/test.jpg" alt="ABC-123 測試" />
      </a>
      <span class="model-view">01:30:00</span>
    </div>
    '''
    items = kanav._parse_videos(BeautifulSoup(listing, 'html.parser'), 'https://kanav.ad/index.php/vod/type/id/1.html')
    assert len(items) == 1
    assert items[0]['url'] == 'https://kanav.ad/index.php/vod/play/id/133542/sid/1/nid/1.html'
    assert items[0]['thumbnail'] == 'https://img.11yun.xyz/test.jpg'
    assert items[0]['duration'] == '01:30:00'


# ── AvToday direct MP4 / HLS parsing, ad-card filtering & crawler ────────────


def test_avtoday_parsing_ad_filtering_and_crawler(monkeypatch, tmp_path):
    video_html = '''
    <html><head>
      <meta property="og:title" content="FNS-280 Sample Title" />
      <meta property="og:image" content="https://avtoday.io/pic/2026/12/FNS-280.jpg" />
    </head><body><iframe src="/player?s=FNS-280"></iframe></body></html>
    '''
    player_html = """
    <script>
      var m3u8_url = '';
      var video_link = 'https://video.xdmm.workers.dev/2026/12/sample.mp4?exp=1&sig=abc';
    </script>
    """
    session = _FakeSession([
        ('/en/video/FNS-280.html', _FakeResponse(video_html, url='https://avtoday.io/en/video/FNS-280.html')),
        ('/player?s=FNS-280', _FakeResponse(player_html, url='https://avtoday.io/player?s=FNS-280')),
    ])
    monkeypatch.setattr(avtoday, '_make_scraper', lambda: session)
    monkeypatch.setattr(config, 'MIRRORS', {**config.MIRRORS, 'avtoday': ['avtoday.io']})

    job = avtoday.SiteAvToday('https://avtoday.io/en/video/FNS-280.html', savepath=str(tmp_path), silence=True)
    assert job.is_url_vaildate() is True
    assert job.target_name() == 'FNS-280 Sample Title'
    assert job._m3u8url is None
    assert job._direct_url == 'https://video.xdmm.workers.dev/2026/12/sample.mp4?exp=1&sig=abc'
    assert job._direct_referer == 'https://avtoday.io/player?s=FNS-280'

    listing = '''
    <div class="thumbnail col">
      <div class="video-card"><a href="https://avtoday.io/live">Ad</a></div>
      <div class="video-title"><a href="/live">[廣告] 免费直播</a></div>
    </div>
    <div class="thumbnail col">
      <div class="video-card real-card" data-spcode="FNS-280">
        <a href="/en/video/FNS-280.html">
          <video style="background: url('/pic/2026/12/FNS-280.jpg') 0 0 / cover no-repeat;"></video>
        </a>
        <span class="video-duration">01:55:00</span>
      </div>
      <div class="video-title"><a href="/en/video/FNS-280.html">FNS-280 Sample Title</a></div>
      <div class="video-date">2026-12-03</div>
    </div>
    '''
    items = avtoday._parse_videos(BeautifulSoup(listing, 'html.parser'), 'https://avtoday.io/en/new.html')
    assert len(items) == 1
    assert items[0]['url'] == 'https://avtoday.io/en/video/FNS-280.html'
    assert items[0]['thumbnail'] == 'https://avtoday.io/pic/2026/12/FNS-280.jpg'
    assert items[0]['duration'] == '01:55:00'
    assert items[0]['date'] == '2026-12-03'
