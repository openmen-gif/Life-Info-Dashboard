import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import requests

from utils import data_fetcher as fetcher


search_api = fetcher._yt_search_api
search_google_rss = fetcher._yt_search_google_rss


@pytest.fixture(autouse=True)
def isolated_collection(monkeypatch):
    fetcher._fetch_youtube_cached.clear()
    monkeypatch.setattr(fetcher, "_YT_EMPTY_COOLDOWN", {})
    monkeypatch.setattr(fetcher, "_YT_LAST_GOOD", {})
    monkeypatch.setattr(fetcher, "_yt_search_api", lambda *args, **kwargs: [])
    monkeypatch.setattr(fetcher, "_yt_search_google_rss", lambda *args, **kwargs: [])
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


def test_extract_video_id_supports_direct_and_gnews_redirect_urls():
    import base64

    assert fetcher._yt_extract_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10") == "dQw4w9WgXcQ"
    assert fetcher._yt_extract_video_id("https://youtu.be/AbCdEf12345?si=test") == "AbCdEf12345"
    assert fetcher._yt_extract_video_id("https://www.youtube.com/shorts/XyZ98765432") == "XyZ98765432"

    # 구형 Google News Base64 토큰 내장 YouTube URL 복호화
    legacy_payload = b"\x08\x13\"4https://www.youtube.com/watch?v=LegacyVid01\xd2\x01\x00"
    legacy_token = base64.urlsafe_b64encode(legacy_payload).decode("ascii").rstrip("=")
    assert fetcher._yt_extract_video_id(
        f"https://news.google.com/rss/articles/{legacy_token}?oc=5"
    ) == "LegacyVid01"

    # 암호화된 신형 Google News 리다이렉트 URL은 예외 없이 빈 문자열 반환
    assert fetcher._yt_extract_video_id(
        "https://news.google.com/rss/articles/CBMiVkFVX3lxTE1jazg1a21QZTgtN3l0?oc=5"
    ) == ""


def test_google_rss_parses_standard_cards_deduplicates_and_handles_redirects(monkeypatch):
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>\xec\xbd\x94\xec\x8a\xa4\xed\x94\xbc \xec\x8b\x9c\xed\x99\xa9 \xeb\xb6\x84\xec\x84\x9d - YouTube</title>
        <link>https://www.youtube.com/watch?v=VidDirect01</link>
        <pubDate>Mon, 07 Dec 2026 04:11:12 GMT</pubDate>
        <source url="https://www.youtube.com">YouTube</source>
      </item>
      <item>
        <title>\xec\xbd\x94\xec\x8a\xa4\xed\x94\xbc \xec\x8b\x9c\xed\x99\xa9 \xeb\xb6\x84\xec\x84\x9d - YouTube</title>
        <link>https://youtu.be/VidDirect01</link>
        <pubDate>Mon, 07 Dec 2026 04:11:12 GMT</pubDate>
        <source url="https://www.youtube.com">YouTube</source>
      </item>
      <item>
        <title>\xec\x82\xbc\xec\x84\xb1\xec\xa0\x84\xec\x9e\x90 \xec\xa0\x84\xeb\xa7\x9d - YouTube</title>
        <link>https://news.google.com/rss/articles/CBMiVkFVX3lxTE1jazg1a21QZTgtN3l0?oc=5</link>
        <pubDate>Sun, 06 Dec 2026 09:00:00 GMT</pubDate>
        <source url="https://www.youtube.com">YouTube</source>
      </item>
    </channel></rss>"""

    def fake_get(url, *, headers, timeout):
        assert "news.google.com/rss/search" in url
        assert timeout > 0
        resp = requests.Response()
        resp.status_code = 200
        resp._content = rss_xml
        return resp

    monkeypatch.setattr(fetcher.requests, "get", fake_get)
    items = search_google_rss("코스피 삼성전자", limit=5)

    assert len(items) == 2
    assert items[0]["vid_id"] == "VidDirect01"
    assert items[0]["title"] == "코스피 시황 분석"
    assert items[0]["url"] == "https://www.youtube.com/watch?v=VidDirect01"
    assert items[0]["thumbnail"] == "https://img.youtube.com/vi/VidDirect01/mqdefault.jpg"
    assert items[0]["published"] == "2026-12-07T04:11:12"
    assert items[0]["platform"] == "YouTube"

    assert items[1]["vid_id"] == ""
    assert items[1]["title"] == "삼성전자 전망"
    assert items[1]["url"].startswith("https://news.google.com/rss/articles/")
    assert items[1]["thumbnail"] == ""
    assert items[1]["published"] == "2026-12-06T09:00:00"
    assert items[1]["platform"] == "YouTube"


def test_google_rss_handles_timeout_and_http_errors_safely(monkeypatch):
    def raise_timeout(*args, **kwargs):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(fetcher.requests, "get", raise_timeout)
    assert search_google_rss("건강 식단", limit=5) == []

    resp_404 = requests.Response()
    resp_404.status_code = 404
    monkeypatch.setattr(fetcher.requests, "get", lambda *args, **kwargs: resp_404)
    assert search_google_rss("건강 식단", limit=5) == []


def test_keyless_free_query_and_non_rss_menu_use_google_rss_fallback(monkeypatch):
    sample = [{
        "vid_id": "FreeQuery01",
        "title": "반려동물 건강 관리 가이드",
        "url": "https://www.youtube.com/watch?v=FreeQuery01",
        "embed_url": "https://www.youtube.com/embed/FreeQuery01",
        "thumbnail": "https://img.youtube.com/vi/FreeQuery01/mqdefault.jpg",
        "duration": "",
        "uploader": "YouTube",
        "published": "2026-12-07T10:00:00",
        "view_count": "",
        "description": "",
        "platform": "YouTube",
    }]
    monkeypatch.setattr(fetcher, "HAS_YOUTUBE_API", False)
    monkeypatch.setattr(fetcher, "_yt_search_api", fetcher._yt_search_api)
    monkeypatch.setattr(fetcher, "_yt_search_scrape", lambda *args, **kwargs: [])
    monkeypatch.setattr(fetcher, "_yt_search_google_rss", lambda *args, **kwargs: sample)

    # 공식 RSS 매칭 채널이 0개인 메뉴/자유 검색어에서도 Google News RSS 폴백으로 반환
    assert fetcher._yt_rss_channels("반려동물 건강 관리") == []
    result = fetcher.fetch_youtube_search("반려동물 건강 관리", limit=4)
    assert result == sample


def test_rss_channels_exclude_permanent_404_channels():
    broken_ids = {
        "UCkinYTS9IHqOEwR1Ane-6UA",  # 구 SBS News (영구 404)
        "UCsU-I-vHLiaMfQ_5iBYLMoQ",  # 구 JTBC News (영구 404)
    }
    for query in ("오늘 뉴스 속보", "서울 날씨 예보", "코스피 주식 경제 환율 부동산"):
        channels = fetcher._yt_rss_channels(query)
        assert channels, f"{query}에 대한 공식 RSS 채널이 비어 있음"
        ids = {cid for cid, _ in channels}
        assert ids.isdisjoint(broken_ids)


def test_rss_partial_match_filter_accepts_compound_words_and_ranks_by_score(monkeypatch):
    body = atom_feed(
        ("single01", "부동산시장 주간 리포트"),
        ("double02", "부동산 아파트 시세 급변"),
        ("irrel003", "주말 프로야구 하이라이트"),
    )

    def fake_get(*args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = body
        return resp

    monkeypatch.setattr(fetcher.requests, "get", fake_get)
    channels = [(f"ch{i}", f"CH{i}") for i in range(4)]
    items = fetcher._yt_search_rss("부동산 아파트", limit=5, channels=channels)
    assert [it["vid_id"] for it in items] == ["double02", "single01"]


def test_api_empty_or_failed_result_is_not_cached_for_30_minutes(monkeypatch):
    attempts = {"count": 0}

    def fake_get(*args, **kwargs):
        attempts["count"] += 1
        resp = requests.Response()
        if attempts["count"] == 1:
            resp.status_code = 403
            resp._content = json.dumps({"error": {"errors": [{"reason": "quotaExceeded"}]}}).encode()
        else:
            resp.status_code = 200
            resp._content = json.dumps({
                "items": [{
                    "id": {"videoId": "Recovered01"},
                    "snippet": {
                        "title": "복구된 영상",
                        "channelTitle": "테스트채널",
                        "publishedAt": "2026-12-08T00:00:00Z",
                        "description": "설명",
                        "thumbnails": {"medium": {"url": "https://img.youtube.com/vi/Recovered01/mqdefault.jpg"}},
                    },
                }]
            }).encode()
        return resp

    monkeypatch.setattr(fetcher, "HAS_YOUTUBE_API", True)
    monkeypatch.setattr(fetcher, "YOUTUBE_API_KEY", "mock-key")
    monkeypatch.setattr(fetcher.requests, "get", fake_get)

    assert not hasattr(search_api, "clear")
    assert search_api("코스피", limit=2) == []
    recovered = search_api("코스피", limit=2)
    assert [it["vid_id"] for it in recovered] == ["Recovered01"]
    assert attempts["count"] == 2


def test_ui_fixes_news_single_gate_and_section_query_dedup():
    from pathlib import Path
    from utils.expert_template import _build_section_video_query

    root = Path(__file__).resolve().parents[1]
    news_src = (root / "views" / "02_News.py").read_text(encoding="utf-8")
    assert "뉴스 영상 불러오기" not in news_src
    assert 'render_youtube_section("오늘 뉴스 시사 이슈 분석 속보", sort="latest")' in news_src

    stock_src = (root / "views" / "12_Stock.py").read_text(encoding="utf-8")
    fx_src = (root / "views" / "18_Exchange.py").read_text(encoding="utf-8")
    assert '_show_empty_state("관련 영상을 찾지 못했습니다.")' in stock_src
    assert '_show_empty_state("관련 영상을 찾지 못했습니다.")' in fx_src

    assert _build_section_video_query("반려동물", "반려동물 케어") == "반려동물 분석 동향"
    assert _build_section_video_query("보험/연금", "보험 연금 추천") == "보험/연금 분석 동향"
    assert _build_section_video_query("정부정책", "정부 정책 지원금") == "정부정책 분석 동향"
    assert _build_section_video_query("부동산", "국내 아파트 시세") == "부동산 국내 분석 동향"
