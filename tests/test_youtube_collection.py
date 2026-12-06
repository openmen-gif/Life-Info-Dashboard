import threading
import time

import pytest
import requests

from utils import data_fetcher as fetcher


search_api = fetcher._yt_search_api.__wrapped__


@pytest.fixture(autouse=True)
def isolated_collection(monkeypatch):
    fetcher._fetch_youtube_cached.clear()
    monkeypatch.setattr(fetcher, "_YT_EMPTY_COOLDOWN", {})
    monkeypatch.setattr(fetcher, "_YT_LAST_GOOD", {})
    monkeypatch.setattr(fetcher, "_yt_search_api", lambda *args, **kwargs: [])
    monkeypatch.setattr(fetcher, "_yt_search_ddg", lambda *args, **kwargs: [])
    yield
    fetcher._fetch_youtube_cached.clear()


def video(vid_id, title):
    return {"vid_id": vid_id, "title": title}


@pytest.mark.parametrize("rss_success", [True, False])
def test_click_reserves_rss_time_with_a_slow_front_stage(monkeypatch, rss_success):
    monkeypatch.setattr(fetcher, "_YT_BUDGET_DEFAULT_SEC", 1.2)
    monkeypatch.setattr(fetcher, "_YT_RSS_RESERVE_SEC", 0.45, raising=False)
    release = threading.Event()
    rss_started_at = []
    rss_video = video("weather", "오늘 날씨")

    def slow_scrape(*args, **kwargs):
        release.wait(4)
        return []

    def rss(*args, **kwargs):
        rss_started_at.append(time.monotonic())
        if rss_success:
            return [rss_video]
        release.wait(4)
        return []

    monkeypatch.setattr(fetcher, "_yt_search_scrape", slow_scrape)
    monkeypatch.setattr(fetcher, "_yt_search_rss", rss)
    started_at = time.monotonic()
    try:
        result = fetcher.fetch_youtube_search("오늘 날씨", limit=1)
        elapsed = time.monotonic() - started_at
    finally:
        release.set()

    assert len(rss_started_at) == 1
    assert rss_started_at[0] - started_at < 1.05
    assert elapsed < 1.45
    assert result == ([rss_video] if rss_success else [])


def test_fast_search_skips_fallback_and_reuses_success_and_stale(monkeypatch):
    calls = []
    available = True
    search_video = video("search", "오늘 날씨")

    def search(*args, **kwargs):
        calls.append("html")
        return [search_video] if available else []

    def rss(*args, **kwargs):
        calls.append("rss")
        return []

    monkeypatch.setattr(fetcher, "_yt_search_scrape", search)
    monkeypatch.setattr(fetcher, "_yt_search_rss", rss)
    for _ in range(2):
        assert fetcher.fetch_youtube_search("오늘 날씨", limit=1) == [search_video]
    assert calls == ["html"]

    available = False
    fetcher.fetch_youtube_search.clear()
    for _ in range(2):
        assert fetcher.fetch_youtube_search("오늘 날씨", limit=1) == [search_video]
    assert calls == ["html", "html", "rss"]
    assert fetcher.get_youtube_stale_age_min("오늘 날씨", limit=1) == 0


def test_html_http_error_uses_no_alternate_host_and_logs_only_safe_fields(monkeypatch):
    requests_made = []
    events = []
    response = requests.Response()
    response.status_code = 403
    response._content = b"private-body"

    def get(url, **kwargs):
        requests_made.append((url, kwargs))
        return response

    class Logger:
        def info(self, fmt, *args):
            events.append(fmt % args)

    monkeypatch.setattr(fetcher.requests, "get", get)
    monkeypatch.setattr(fetcher, "_YT_LOG", Logger(), raising=False)
    assert fetcher._yt_search_scrape("private-query", limit=1) == []
    assert len(requests_made) == 1
    assert not {"X-Forwarded-For", "Client-IP"} & requests_made[0][1]["headers"].keys()
    assert len(events) == 1
    assert "403" in events[0]
    assert "http_error" in events[0]
    assert not any(value in events[0] for value in ("https:", "private-query", "private-body"))


def test_rss_can_use_another_official_feed_after_a_timeout(monkeypatch):
    timeouts = []
    response = requests.Response()
    response.status_code = 200
    response._content = b"""<rss version="2.0"><channel><item><title>Weather forecast</title>
    <link>https://www.youtube.com/watch?v=local-test</link></item></channel></rss>"""

    def get(url, *, timeout):
        assert url.startswith("https://www.youtube.com/feeds/videos.xml?channel_id=")
        timeouts.append(timeout)
        if len(timeouts) == 1:
            raise requests.Timeout("private request URL")
        return response

    monkeypatch.setattr(fetcher.requests, "get", get)
    monkeypatch.setattr(
        fetcher, "_yt_rss_channels", lambda query: [("first", "First"), ("second", "Second")],
        raising=False,
    )
    videos = fetcher._yt_search_rss("날씨", limit=1, deadline=time.monotonic() + 4)
    assert [item["vid_id"] for item in videos] == ["local-test"]
    assert len(timeouts) == 2
    assert all(0 < timeout <= 4 for timeout in timeouts)


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [(429, b"private-body", "http_error"), (200, b"private-body", "invalid_json"),
     (200, b'{"items":[]}', "empty")],
)
def test_api_failure_and_empty_results_have_distinct_safe_logs(monkeypatch, status, body, error):
    events = []
    response = requests.Response()
    response.status_code = status
    response._content = body

    class Logger:
        def info(self, fmt, *args):
            events.append(fmt % args)

    def get(url, *, params, timeout):
        assert params["key"] == "mock-secret"
        return response

    monkeypatch.setattr(fetcher, "HAS_YOUTUBE_API", True)
    monkeypatch.setattr(fetcher, "YOUTUBE_API_KEY", "mock-secret")
    monkeypatch.setattr(fetcher.requests, "get", get)
    monkeypatch.setattr(fetcher, "_YT_LOG", Logger())
    assert search_api("private-query") == []
    assert len(events) == 1
    prefix = f"video_collection stage=api_http error={error} http_status={status} elapsed_ms="
    assert events[0].startswith(prefix)
    assert events[0].endswith("count=0")
    assert not any(value in events[0] for value in ("https:", "mock-secret", "private-query", "private-body"))
