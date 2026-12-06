import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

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
    assert "count=0" in events[0]
    assert not any(value in events[0] for value in ("https:", "mock-secret", "private-query", "private-body"))


@pytest.fixture
def collection_events(monkeypatch):
    events = []

    class Logger:
        def info(self, fmt, *args):
            events.append(fmt % args)

    monkeypatch.setattr(fetcher, "_YT_LOG", Logger())
    return events


@pytest.mark.parametrize(
    ("detail", "reason"),
    [
        ({"details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                      "reason": "API_KEY_INVALID", "metadata": {"key": "mock-secret"}}]},
         "API_KEY_INVALID"),
        ({"errors": [{"reason": "invalidFilters"}]}, "invalidFilters"),
        ({"errors": [{"reason": "private-body"}]}, "other"),
    ],
)
def test_api_logs_only_allowlisted_reason(monkeypatch, collection_events, detail, reason):
    response = requests.Response()
    response.status_code = 400
    response._content = json.dumps({"error": {"message": "private-body https://invalid.test", **detail}}).encode()
    monkeypatch.setattr(fetcher, "HAS_YOUTUBE_API", True)
    monkeypatch.setattr(fetcher, "YOUTUBE_API_KEY", "mock-secret")
    monkeypatch.setattr(fetcher.requests, "get", lambda *args, **kwargs: response)

    assert search_api("private-query") == []
    assert len(collection_events) == 1
    entry = collection_events[0]
    assert f"api_reason={reason}" in entry
    assert all(value not in entry for value in ("private-body", "https:", "mock-secret", "private-query"))


def atom_feed(*entries):
    items = "".join(
        f'<entry><title>{title}</title><link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/></entry>'
        for vid, title in entries
    )
    return f'<feed xmlns="http://www.w3.org/2005/Atom">{items}</feed>'.encode()


@pytest.mark.parametrize(
    ("status", "body", "category", "parsed", "matched", "count"),
    [
        (404, b"private-body", "http_error", None, None, 0),
        (None, b"", "request_timeout", None, None, 0),
        (200, atom_feed(), "empty_feed", 0, 0, 0),
        (200, atom_feed(("unrelated", "교통")), "filtered_empty", 1, 0, 0),
        (200, atom_feed(("relevant", "날씨"), ("unrelated", "교통")), "none", 2, 1, 1),
    ],
)
def test_rss_reports_http_and_candidate_boundaries(
    monkeypatch, collection_events, status, body, category, parsed, matched, count,
):
    def get(*args, **kwargs):
        if status is None:
            raise requests.Timeout("https://invalid.test/private-body")
        response = requests.Response()
        response.status_code = status
        response._content = body
        return response

    monkeypatch.setattr(fetcher.requests, "get", get)
    channels = [(str(i), "Public channel") for i in range(4)]
    items = fetcher._yt_search_rss("날씨", limit=2, channels=channels)

    assert [item["vid_id"] for item in items] == (["relevant"] if count else [])
    assert len(collection_events) == 4
    for event in collection_events:
        assert f"error={category} http_status={status}" in event
        assert f"count={count}" in event
        assert "private-body" not in event and "https:" not in event
        if parsed is not None:
            assert f"rss_parsed={parsed} rss_considered={parsed} rss_title_matched={matched}" in event


def test_collection_id_correlates_workers_without_reusing_ids(monkeypatch, collection_events):
    response = requests.Response()
    response.status_code = 404
    monkeypatch.setattr(fetcher.requests, "get", lambda *args, **kwargs: response)
    ids = []
    for query in ("날씨 비공개", "뉴스 비공개"):
        collection_events.clear()
        assert fetcher.fetch_youtube_search(query, limit=1) == []
        events = [event for event in collection_events if "stage=cache" not in event]
        run_ids = {re.search(r"\brun_id=([0-9a-f]{32})\b", event).group(1) for event in events}
        assert len(run_ids) == 1
        assert any("stage=rss_http" in event for event in events)
        assert any("stage=collection" in event for event in events)
        assert all(query not in event for event in events)
        [run_id] = run_ids
        assert any(f"stage=cache error=empty" in event and f"run_id={run_id}" in event
                   for event in collection_events)
        ids.extend(run_ids)
    assert ids[0] != ids[1]



def test_empty_collection_preserves_other_menu_cache(monkeypatch):
    calls = []
    weather = video("weather", "오늘 날씨")

    def search(query, *args, **kwargs):
        calls.append(query)
        return [weather] if query == "날씨" else []

    monkeypatch.setattr(fetcher, "_yt_search_scrape", search)
    monkeypatch.setattr(fetcher, "_yt_search_rss", lambda *args, **kwargs: [])
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert fetcher.fetch_youtube_search("교통", limit=1) == []
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert calls == ["날씨", "교통"]


def test_warm_success_is_available_after_cache_loss_and_outage(monkeypatch):
    weather = video("weather", "오늘 날씨")
    monkeypatch.setattr(fetcher, "_yt_search_scrape", lambda *args, **kwargs: [weather])
    monkeypatch.setattr(fetcher, "_yt_search_rss", lambda *args, **kwargs: [])
    fetcher.warm_youtube_search("날씨", limit=1, retries=1)
    fetcher.fetch_youtube_search.clear()
    monkeypatch.setattr(fetcher, "_yt_search_scrape", lambda *args, **kwargs: [])
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert fetcher.get_youtube_stale_age_min("날씨", limit=1) == 0


@pytest.mark.parametrize(
    ("query", "title"),
    [("환율 유가 경제 분석 동향", "원달러 환율 전망"),
     ("주식 시황 분석 코스피 나스닥 증시", "코스피 주식 시황")],
)
def test_economy_official_feeds_return_only_relevant_items(monkeypatch, query, title):
    def get(url, **kwargs):
        response = requests.Response()
        official = url.endswith(("UCF8AeLlUbEpKju6v1H6p8Eg", "UClErHbdZKUnD1NyIUeQWvuQ"))
        response.status_code = 200 if official else 404
        response._content = atom_feed(("related", title), ("unrelated", "오늘 날씨"))
        return response

    monkeypatch.setattr(fetcher.requests, "get", get)
    items = fetcher._yt_search_rss(query, 12)
    assert [item["vid_id"] for item in items] == ["related"]


@pytest.mark.parametrize("old_succeeds", [True, False])
def test_delayed_warm_cannot_replace_or_hide_newer_click(monkeypatch, old_succeeds):
    old_started = threading.Event()
    release_old = threading.Event()
    calls = []
    old_video = video("old", "이전 날씨")
    new_video = video("new", "새 날씨")

    def collect(*args):
        calls.append(None)
        if len(calls) == 1:
            old_started.set()
            assert release_old.wait(5)
            return [old_video] if old_succeeds else []
        return [new_video] if len(calls) == 2 else []

    monkeypatch.setattr(fetcher, "_collect_youtube", collect)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(fetcher.warm_youtube_search, "날씨", 1, None, 1)
        try:
            assert old_started.wait(5)
            fetcher.fetch_youtube_search.clear()
            assert fetcher.fetch_youtube_search("날씨", limit=1) == [new_video]
        finally:
            release_old.set()
        old.result(timeout=5)

    assert fetcher.get_youtube_stale_age_min("날씨", limit=1) is None
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [new_video]
    assert len(calls) == 2
    fetcher.fetch_youtube_search.clear()
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [new_video]
    assert len(calls) == 3


def test_cache_hits_do_not_refresh_last_success_timestamp(monkeypatch):
    now = 100_000
    calls = []
    weather = video("weather", "오늘 날씨")
    monkeypatch.setattr(time, "time", lambda: now)

    def collect(*args):
        calls.append(None)
        return [weather] if len(calls) == 1 else []

    monkeypatch.setattr(fetcher, "_collect_youtube", collect)
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    now += 25 * 60
    fetcher.warm_youtube_search("날씨", limit=1, retries=1)
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert len(calls) == 1
    fetcher.fetch_youtube_search.clear()
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert fetcher.get_youtube_stale_age_min("날씨", limit=1) == 25
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert len(calls) == 2


def test_warm_retry_hits_success_added_during_retry_delay(monkeypatch):
    retry_waiting = threading.Event()
    release_retry = threading.Event()
    calls = []
    weather = video("fresh", "새 날씨")

    def wait_for_success_delay(seconds):
        retry_waiting.set()
        assert release_retry.wait(5)

    def collect(*args):
        calls.append(None)
        return [weather] if len(calls) == 2 else []

    monkeypatch.setattr(fetcher, "_yt_time", SimpleNamespace(
        monotonic=time.monotonic, time=time.time, sleep=wait_for_success_delay,
    ))
    monkeypatch.setattr(fetcher, "_collect_youtube", collect)
    with ThreadPoolExecutor(max_workers=1) as pool:
        warm = pool.submit(fetcher.warm_youtube_search, "날씨", 1, None, 2)
        try:
            assert retry_waiting.wait(5)
            assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
        finally:
            release_retry.set()
        warm.result(timeout=5)

    assert fetcher.get_youtube_stale_age_min("날씨", limit=1) is None
    assert fetcher.fetch_youtube_search("날씨", limit=1) == [weather]
    assert len(calls) == 2
