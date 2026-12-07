import streamlit as st
import datetime
import re
from collections import Counter
import pandas as pd
from utils.charts import render_line_tight, slice_history
from utils.data_fetcher import fetch_web_search, fetch_news_search, fetch_youtube_search
from utils.report_downloader import render_download_buttons


def _qkey(query: str) -> str:
    """쿼리 기반 세션키 — 앞 20자 절단은 유사 쿼리끼리 같은 키가 돼 페이지/정렬 상태를
    공유하는 버그를 유발하므로, 전체 쿼리 해시(10자)로 충돌을 방지한다."""
    import hashlib
    return hashlib.md5((query or "").encode("utf-8")).hexdigest()[:10]


# ── 감성 분석 키워드 사전 ─────────────────────────────────────────────────
_POSITIVE_WORDS = {
    "상승", "급등", "호재", "성장", "개선", "회복", "활황", "강세", "최고",
    "돌파", "증가", "확대", "호조", "긍정", "수혜", "기대", "추천", "인기",
    "혁신", "돌파구", "신기록", "랠리", "반등", "호황", "흑자", "대박",
}
_NEGATIVE_WORDS = {
    "하락", "급락", "악재", "위축", "감소", "둔화", "약세", "최저",
    "폭락", "축소", "부진", "우려", "경고", "위기", "리스크", "적자",
    "침체", "하방", "손실", "붕괴", "악화", "불안", "충격", "규제",
}


def _analyze_news_trends(news_list: list[dict]) -> dict:
    """뉴스 제목에서 키워드 빈도 + 감성 경향 분석."""
    if not news_list:
        return {}

    all_titles = " ".join(n.get("title", "") for n in news_list)
    # 한글 키워드 추출 (2글자 이상)
    words = re.findall(r"[가-힣]{2,}", all_titles)
    # 불용어 제거
    stopwords = {"것으로", "에서", "관련", "대한", "위한", "으로", "이번", "오늘", "내일",
                 "지난", "올해", "이후", "까지", "부터", "하는", "있는", "없는", "되는"}
    words = [w for w in words if w not in stopwords]
    word_freq = Counter(words).most_common(10)

    # 감성 분석
    pos_count = sum(1 for w in words if w in _POSITIVE_WORDS)
    neg_count = sum(1 for w in words if w in _NEGATIVE_WORDS)
    total_sentiment = pos_count + neg_count

    if total_sentiment == 0:
        sentiment = "중립"
        sentiment_score = 50
    else:
        sentiment_score = int(pos_count / total_sentiment * 100)
        if sentiment_score >= 60:
            sentiment = "긍정적"
        elif sentiment_score <= 40:
            sentiment = "부정적"
        else:
            sentiment = "혼조"

    # 출처 분포
    sources = [n.get("source", "기타") for n in news_list if n.get("source")]
    source_freq = Counter(sources).most_common(5)

    return {
        "word_freq": word_freq,
        "sentiment": sentiment,
        "sentiment_score": sentiment_score,
        "pos_count": pos_count,
        "neg_count": neg_count,
        "source_freq": source_freq,
        "total_articles": len(news_list),
    }


def _render_news_trends(news_list: list[dict], title: str):
    """뉴스 경향 분석 결과를 Streamlit 위젯으로 표시."""
    analysis = _analyze_news_trends(news_list)
    if not analysis:
        return

    st.markdown(f"#### 📊 {title} 뉴스 경향 분석")

    # 감성 + 기사 수
    c1, c2, c3 = st.columns(3)
    c1.metric("분석 기사 수", f"{analysis['total_articles']}건")

    sentiment_icon = {"긍정적": "🟢", "부정적": "🔴", "혼조": "🟡", "중립": "⚪"}
    c2.metric("전체 감성", f"{sentiment_icon.get(analysis['sentiment'], '⚪')} {analysis['sentiment']}")
    c3.metric("긍정/부정 비율", f"{analysis['pos_count']}:{analysis['neg_count']}")

    # 키워드 빈도 차트
    if analysis["word_freq"]:
        kw_df = pd.DataFrame(analysis["word_freq"], columns=["키워드", "빈도"])
        st.markdown("**핵심 키워드 빈도**")
        st.bar_chart(kw_df.set_index("키워드"))

    # 출처 분포
    if analysis["source_freq"]:
        src_text = " · ".join(f"{s}({c}건)" for s, c in analysis["source_freq"])
        st.caption(f"📰 주요 출처: {src_text}")


def published_ts(v: dict) -> float:
    """published 문자열(ISO·RFC822 등 소스별 혼재)을 타임스탬프로 변환 — 정렬용.

    문자열 그대로 정렬하면 RSS 포맷("Sat, 18 Jul ...")이 요일 알파벳순으로 섞여
    '정렬 안 됨'으로 보이는 버그가 생긴다. 반드시 이 함수를 정렬 키로 쓸 것."""
    s = str(v.get("published", "") or "").strip()
    if not s:
        return 0.0
    try:
        from dateutil import parser as _dp
        dt = _dp.parse(s)
        return dt.timestamp() if dt.tzinfo is None else dt.astimezone().timestamp()
    except (ValueError, OverflowError, TypeError):
        return 0.0


def _parse_view_count(vc) -> int:
    """Parse view count string to int for sorting."""
    if not vc:
        return 0
    s = str(vc).replace(",", "").replace("회", "").replace("views", "").strip()
    try:
        return int(s)
    except ValueError:
        return 0


def _show_empty_state(msg: str):
    """데이터 없음 상태 + 재시도 안내 — 빈 결과/레이트리밋/일시 실패를 구분 안내."""
    st.warning(
        f"⚠️ {msg}\n\n"
        "클라우드(HF) IP 레이트리밋이거나 일시적 수집 실패일 수 있어요. "
        "백그라운드에서 몇 분 내 자동 재수집을 시도합니다 — 잠시 후 새로고침하거나, "
        "지금 바로 시도하려면 상단 **🔄 데이터 갱신**을 눌러주세요.  \n"
        "*(팁: 지속적으로 실패할 경우, Hugging Face Space 설정의 Repository Secrets에 **YOUTUBE_API_KEY** (YouTube Data API v3)를 등록하면 차단 없이 안정적인 수집이 가능합니다.)*"
    )


_PLATFORM_ICONS = {
    "YouTube": "▶️", "Naver TV": "🟢", "Kakao": "💬",
    "TikTok": "🎵", "X": "🐦", "Instagram": "📸",
    "Facebook": "👤", "Vimeo": "🎬",
}


@st.fragment
def _render_paginated_videos(videos: list[dict], page_key: str, per_page: int = 4):
    # fragment: 페이지 버튼 클릭 시 이 구역만 재실행 — 페이지 전체 rerun 딜레이 제거
    """Shared helper: render paginated video grid with navigation."""
    import math
    total = len(videos)
    total_pages = max(1, math.ceil(total / per_page))
    if page_key not in st.session_state:
        st.session_state[page_key] = 0
    cp = st.session_state[page_key]
    s, e = cp * per_page, min((cp + 1) * per_page, total)

    cols = st.columns(2)
    for idx, v in enumerate(videos[s:e]):
        with cols[idx % 2]:
            _render_video_card(v, show_desc=True)

    if total_pages > 1:
        nav_cols = st.columns(total_pages + 2)
        with nav_cols[0]:
            if st.button("◀", key=f"{page_key}_prev", disabled=(cp == 0)):
                st.session_state[page_key] = cp - 1
                st.rerun(scope="fragment")
        for p in range(total_pages):
            with nav_cols[p + 1]:
                label = f"**[{p+1}]**" if p == cp else f"{p+1}"
                if st.button(label, key=f"{page_key}_p{p}"):
                    st.session_state[page_key] = p
                    st.rerun(scope="fragment")
        with nav_cols[total_pages + 1]:
            if st.button("▶", key=f"{page_key}_next", disabled=(cp >= total_pages - 1)):
                st.session_state[page_key] = cp + 1
                st.rerun(scope="fragment")
            # 모바일 세로 스택 예외용 마커 — css_loader의 :has(.pager-marker) 규칙이 참조
            st.markdown('<span class="pager-marker"></span>', unsafe_allow_html=True)
        st.caption(f"페이지 {cp + 1} / {total_pages} (총 {total}건)")


def _render_video_card(v: dict, show_desc: bool = False):
    """Render a single video card (YouTube + other platforms)."""
    thumbnail = v.get("thumbnail", "")
    if thumbnail:
        st.image(thumbnail, use_container_width=True)
    elif v.get("platform") == "YouTube":
        # Google News 리다이렉트 등으로 썸네일이 없을 때 클릭 가능한 YouTube 배지를 표시한다.
        st.markdown(
            "<div style='padding:10px 12px;border-radius:8px;background:rgba(255,0,0,0.08);"
            "border:1px solid rgba(255,0,0,0.2);font-size:0.85rem;margin-bottom:6px;'>"
            "▶️ YouTube 영상 (제목 클릭 시 이동)</div>",
            unsafe_allow_html=True,
        )
    st.markdown(f"**[{v['title']}]({v['url']})**")

    # Metadata line
    meta_parts = []
    platform = v.get("platform", "")
    if platform and platform != "YouTube":
        icon = _PLATFORM_ICONS.get(platform, "🎬")
        meta_parts.append(f"{icon} {platform}")
    if v.get("uploader"):
        meta_parts.append(f"📺 {v['uploader']}")
    if v.get("duration"):
        meta_parts.append(f"⏱ {v['duration']}")
    vc = _parse_view_count(v.get("view_count"))
    if vc > 0:
        if vc >= 10000:
            meta_parts.append(f"🔥 {vc:,}회")
        else:
            meta_parts.append(f"👁 {vc:,}회")
    if v.get("published"):
        # 소스별 포맷 혼재(ISO·RFC822) — 파싱해 YYYY-MM-DD로 통일 표기
        _ts = published_ts(v)
        if _ts:
            meta_parts.append(f"📅 {datetime.datetime.fromtimestamp(_ts).strftime('%Y-%m-%d')}")
        else:
            meta_parts.append(f"📅 {str(v['published'])[:10]}")
    if meta_parts:
        st.caption(" | ".join(meta_parts))

    # Description
    if show_desc and v.get("description"):
        st.markdown(
            f"<small style='color:var(--muted)'>{v['description'][:150]}</small>",
            unsafe_allow_html=True,
        )


def render_youtube_section(query: str, limit: int = 12, per_page: int = 4,
                           sort: str = "views", auto_load: bool = False) -> list[dict]:
    """Shared helper: 영상 그리드 섹션(지연 로드 게이트 + 정렬 + 페이지네이션).

    화면부는 내부 fragment(_youtube_section_fragment)가 담당해 버튼·정렬·페이지
    클릭이 섹션만 재실행되고, 반환값(다운로드 리포트용)은 게이트가 열린 뒤의
    전체 실행 시점에 캐시 히트로 채워진다."""
    _tl = "d" if sort == "latest" else None
    _yt_gate = f"yt_loaded_{_qkey(query)}"
    _youtube_section_fragment(query, limit, per_page, sort, _tl, _yt_gate, auto_load)
    if st.session_state.get(_yt_gate):
        try:
            return fetch_youtube_search(query, limit=limit, timelimit=_tl) or []
        except Exception:
            return []
    return []


@st.fragment
def _youtube_section_fragment(query: str, limit: int, per_page: int,
                              sort: str, _tl, _yt_gate: str,
                              auto_load: bool = False) -> None:
    # 지연 로드 게이트 — 유튜브 수집(수 초)은 페이지 첫 로딩의 최대 지연 요인이라
    # 버튼 클릭 시에만 표시한다. fragment라 클릭 시 이 섹션만 재실행된다.
    if auto_load:
        st.session_state[_yt_gate] = True
    if not st.session_state.get(_yt_gate):
        # 백그라운드 프리페치 — 첫 로딩은 막지 않되, 수집·1차 정렬 대상 데이터를
        # 미리 캐시에 데워 버튼 클릭 시 즉시 표시되게 한다 (세션당 1회)
        _warm_key = f"yt_warm_{_qkey(query)}"
        if not st.session_state.get(_warm_key):
            st.session_state[_warm_key] = True
            import threading

            def _warm(q=query, lm=limit, tl=_tl):
                try:
                    # 실패 시 90초 간격 자동 재시도(3회) — HF 간헐 차단의 성공 창을 잡아
                    # 캐시를 채워두면 이후 클릭이 즉시 뜬다 (쿨다운 우회 웜 전용 경로)
                    from utils.data_fetcher import warm_youtube_search
                    warm_youtube_search(q, limit=lm, timelimit=tl)
                except Exception:
                    pass

            _t = threading.Thread(target=_warm, daemon=True)
            # ScriptRunContext 부착 — 없으면 st.cache_data가 스레드에서 캐시를 못 채워
            # 프리페치가 조용히 무효가 된다 (Streamlit 공식 스레드 패턴)
            try:
                from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
                add_script_run_ctx(_t, get_script_run_ctx())
            except Exception:
                pass
            _t.start()
        st.caption("페이지를 빠르게 열기 위해 영상 목록은 버튼을 누를 때 표시합니다 (백그라운드에서 미리 준비 중).")
        if st.button("관련 영상 보기", key=f"{_yt_gate}_btn", use_container_width=True):
            st.session_state[_yt_gate] = True
            st.rerun(scope="fragment")
        return

    # 웜(백그라운드 수집)이 진행 중이면 캐시 잠금에 매달리지 않고 즉시 안내 —
    # 잠금 특성상 같은 키를 부르면 웜(최대 45초)이 끝날 때까지 같이 기다리게 된다.
    from utils.data_fetcher import is_youtube_warm_inflight
    if is_youtube_warm_inflight(query, limit, _tl):
        st.info("영상 목록을 백그라운드에서 수집하고 있어요 — 잠시 후 아래 버튼으로 확인해 주세요.")
        if st.button("목록 확인", key=f"{_yt_gate}_chk", use_container_width=True):
            st.rerun(scope="fragment")
        return

    # 클릭 즉시 피드백 — 수집 중임을 스피너로 표시 (무반응처럼 보이는 문제 해소)
    with st.spinner("영상 목록 준비 중... (최대 12초)"):
        videos = fetch_youtube_search(query, limit=limit, timelimit=_tl)
    if not videos:
        _show_empty_state("관련 영상을 찾지 못했습니다.")
        return
    # 지난 성공분 폴백 표시 중이면 정직하게 안내
    from utils.data_fetcher import get_youtube_stale_age_min
    _age = get_youtube_stale_age_min(query, limit, _tl)
    if _age is not None:
        st.caption(f"⚠️ 지금은 수집이 일시 실패 상태라 {_age}분 전 성공한 목록을 표시 중입니다 — 백그라운드에서 자동 재수집합니다.")

    # Sort toggle checkbox
    sort_key = f"sort_toggle_{_qkey(query)}"
    if sort == "latest":
        use_views = st.checkbox("조회수 많은 순으로 보기", key=sort_key, value=False)
        active_sort = "views" if use_views else "latest"
    else:
        use_latest = st.checkbox("최신순으로 보기", key=sort_key, value=False)
        active_sort = "latest" if use_latest else "views"

    if active_sort == "latest":
        videos_sorted = sorted(videos, key=published_ts, reverse=True)
    else:
        videos_sorted = sorted(
            videos,
            key=lambda v: (_parse_view_count(v.get("view_count")), published_ts(v)),
            reverse=True,
        )

    # Summary metrics
    total = len(videos_sorted)
    top_views = _parse_view_count(videos_sorted[0].get("view_count")) if videos_sorted else 0
    mc1, mc2, mc3 = st.columns(3)
    mc1.metric("검색 영상", f"{total}건")
    if active_sort == "latest":
        newest = videos_sorted[0].get("published", "")[:10] if videos_sorted else "N/A"
        mc2.metric("최신 영상", newest)
    else:
        mc2.metric("최고 조회수", f"{top_views:,}회" if top_views else "N/A")
    channels = set(v.get("uploader", "") for v in videos_sorted if v.get("uploader"))
    mc3.metric("채널 수", f"{len(channels)}개")

    # Pagination (공통 헬퍼 사용 — 중첩 fragment)
    page_key = f"yt_page_{_qkey(query)}"
    _render_paginated_videos(videos_sorted, page_key, per_page)


def _build_section_video_query(title: str, default_query: str) -> str:
    """하단 고정 영상 섹션 쿼리 생성 시 제목과 첫 키워드 중복을 제거한다."""
    clean_title = (title or "").strip()
    tokens = (default_query or "").split()
    first_tok = tokens[0] if tokens else ""
    if first_tok and first_tok not in clean_title:
        return f"{clean_title} {first_tok} 분석 동향".strip()
    return f"{clean_title} 분석 동향".strip()


def render_expert_page(
    title: str,
    icon: str,
    default_query: str,
    tickers: dict | None = None,
    external_links: list | None = None,
    auto_news_query: str | None = None,
    sub_topics: list | None = None,
    youtube_sort: str = "views",
):
    """
    Render a standard expert page with search, statistics, reporting,
    and optional real-time monitoring widgets.

    Args:
        tickers: {symbol: display_name} for yfinance real-time metrics
        external_links: [(label, url), ...] for reference links
        youtube_sort: "views" (조회수순) or "latest" (최신순)
        auto_news_query: auto-load news on page open (no button needed)
        sub_topics: [(tab_icon, tab_name, search_query), ...] for categorized news tabs
    """
    st.title(f"{icon} {title} 전문가")

    # ── 페이지 설명 + 갱신 컨트롤 ─────────────────────────────────────────
    _desc_map = {
        "생활금융": "재테크·저축·금리·투자 트렌드를 실시간으로 확인하세요.",
        "건강": "헬스케어·의약품·운동·정신건강 최신 동향을 제공합니다.",
        "식생활": "외식·맛집·요리·식품 트렌드와 가격 동향을 분석합니다.",
        "부동산": "아파트·청약·전세·매매 시장 동향을 실시간 모니터링합니다.",
        "교육": "입시·에듀테크·교육 정책 최신 동향을 확인하세요.",
        "여행": "국내외 여행지·항공권·호텔 트렌드를 제공합니다.",
        "생활법률": "생활 속 법률·판례·규정 변경 사항을 확인하세요.",
        "쇼핑/소비": "온라인 쇼핑·소비 트렌드·할인 정보를 분석합니다.",
        "육아/보육": "육아·보육 정책·용품 트렌드를 확인하세요.",
        "문화/예술": "전시·공연·K-문화 최신 동향을 제공합니다.",
        "반려동물": "반려동물·사료·펫 헬스케어 트렌드를 분석합니다.",
        "화훼/식물": "플랜테리어·다육식물·화훼 트렌드를 확인하세요.",
        "환율유가": "달러·엔화·유가 실시간 동향을 모니터링합니다.",
        "관세/무역": "수출입·관세·무역 동향을 분석합니다.",
        "사업/창업": "스타트업·창업 지원·비즈니스 트렌드를 확인하세요.",
        "운송/물류": "물류·해운·항공 운송 동향을 분석합니다.",
        "해외 분쟁/전쟁": "글로벌 분쟁·안보 상황을 실시간 확인합니다.",
        "IT/테크": "AI·반도체·클라우드·IT 기술 최신 동향을 제공합니다.",
        "취업/채용": "채용·취업 시장·자격증·직업 전망을 분석합니다.",
        "스포츠": "KBO·EPL·NBA 등 국내외 스포츠 경기·결과를 분석합니다.",
        "연예/엔터": "K-POP·드라마·영화·예능 최신 동향을 제공합니다.",
        "자동차": "신차·중고차·전기차·자동차 보험 트렌드를 분석합니다.",
        "보험/연금": "국민연금·건강보험·실손보험 정책과 비교 정보를 제공합니다.",
        "환경/에너지": "미세먼지·기후변화·신재생에너지 동향을 모니터링합니다.",
        "암호화폐": "비트코인·이더리움·가상자산 시세와 규제 동향을 분석합니다.",
    }
    desc = _desc_map.get(title, f"{title} 관련 최신 동향을 AI 전문가가 분석합니다.")
    st.caption(desc)

    col_r, col_period, col_t = st.columns([1, 1, 2])
    with col_r:
        if st.button("🔄 데이터 갱신", type="primary", key=f"refresh_{title}"):
            fetch_news_search.clear()
            fetch_web_search.clear()
            fetch_youtube_search.clear()
            if tickers:
                from utils.data_fetcher import fetch_stock_data as _fsd, fetch_stock_data_long as _fsdl
                _fsd.clear()
                _fsdl.clear()
            st.rerun()
    with col_period:
        _period_labels = ["1일", "1주일", "1개월", "3개월", "6개월", "1년", "2년", "3년"]
        _period_values = ["d", "w", "m", "3m", "6m", "y", "2y", "3y"]
        _sel_idx = st.selectbox(
            "뉴스 검색 기간", range(len(_period_labels)),
            index=2, format_func=lambda i: _period_labels[i],
            key=f"news_period_{title}",
        )
        _news_timelimit = _period_values[_sel_idx]
    with col_t:
        st.caption(f"마지막 갱신: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (자동 캐시 적용)")

    st.markdown("---")

    # ── 실시간 모니터링 (tickers) ─────────────────────────────────────────
    if tickers:
        from utils.data_fetcher import fetch_stock_data, fetch_stock_data_long

        st.markdown(f"### 📊 {title} 실시간 지표")
        cols = st.columns(min(len(tickers), 4))
        ticker_items = list(tickers.items())
        for i, (symbol, name) in enumerate(ticker_items):
            with cols[i % len(cols)]:
                # [주석] 상단 메트릭 카드는 5분 캐시(fetch_stock_data)를 타서 실시간성을 최고로 보장합니다.
                d = fetch_stock_data(symbol, period="5d")
                if d and d.get("ok"):
                    price_fmt = f"${d['price']:,.2f}" if not symbol.endswith((".KS", ".KQ")) else f"{d['price']:,.0f}"
                    delta = f"{d['change']:+,.2f} ({d['change_pct']:+.2f}%)"
                    st.metric(name, price_fmt, delta=delta)
                else:
                    st.metric(name, "N/A")

        # 모든 ticker 차트 (st.tabs 형태로 모든 티커 지표 차트들을 기간 선택 selectbox 연동형으로 전면 배포)
        st.markdown(f"#### 📈 {title} 지표 추이 분석")
        
        # [주석] 모든 페이지/탭에서 선택 기간을 일관되게 공유하기 위해 전역 세션 상태를 양방향 연동합니다.
        _periods = ["5d", "1mo", "3mo", "6mo", "1y"]
        if "global_chart_period" not in st.session_state:
            st.session_state.global_chart_period = "1mo"
        _default_idx = _periods.index(st.session_state.global_chart_period) if st.session_state.global_chart_period in _periods else 1
        
        def _on_expert_period_change():
            val = st.session_state.get(f"chart_period_sel_{title}")
            if val:
                st.session_state.global_chart_period = val

        chart_period = st.selectbox(
            "차트 기간", _periods, index=_default_idx, 
            key=f"chart_period_sel_{title}", on_change=_on_expert_period_change
        )
        
        # [주석] 탭 전환 시 동기식 순차 호출로 인한 프리즈를 예방하기 위해 
        #        모든 티커의 1y 데이터를 ThreadPoolExecutor를 사용해 동시 병렬 사전 수집합니다.
        #        (이때 무거운 1y 데이터는 6시간 캐시 fetch_stock_data_long 을 사용합니다.)
        from concurrent.futures import ThreadPoolExecutor
        symbols = [sym for sym, _name in ticker_items]
        with ThreadPoolExecutor(max_workers=min(len(symbols), 8)) as executor:
            futures = {executor.submit(fetch_stock_data_long, sym, "1y"): sym for sym in symbols}
            prefetched_results = {}
            for future in futures:
                sym = futures[future]
                try:
                    # [주석] 야후 파이낸스 지연으로 인한 무한 멈춤을 방지하고자 3초 강제 타임아웃을 주입합니다.
                    prefetched_results[sym] = future.result(timeout=3.0)
                except Exception:
                    prefetched_results[sym] = {"ok": False}
        
        ticker_tabs = st.tabs([name for _sym, name in ticker_items])
        for _tab, (symbol, name) in zip(ticker_tabs, ticker_items):
            with _tab:
                st.markdown(f"##### 📈 {name} ({symbol}) 추이")
                d = prefetched_results.get(symbol, {"ok": False})
                if d and d.get("ok") and d.get("history"):
                    _hist = slice_history(d["history"], chart_period)
                    render_line_tight(_hist)
                    prices = [r["Close"] for r in _hist]
                    if prices:
                        sc1, sc2, sc3 = st.columns(3)
                        sc1.metric("최고", f"{max(prices):,.2f}")
                        sc2.metric("최저", f"{min(prices):,.2f}")
                        sc3.metric("평균", f"{sum(prices)/len(prices):,.2f}")
        st.markdown("---")

    # ── 카테고리별 뉴스 탭 (sub_topics) ──────────────────────────────────
    if sub_topics:
        st.markdown(f"## 📂 {title} 카테고리별 최신 동향")
        st.caption("아래 탭을 눌러 세부 카테고리의 최근 뉴스를 확인하세요.")
        st.caption("아래 탭을 누르고 '뉴스 불러오기'를 클릭하면 해당 카테고리만 로드됩니다 (클라우드 레이트리밋 회피·속도 최적화).")
        tab_labels = [f"{t[0]} {t[1]}" for t in sub_topics]
        tabs = st.tabs(tab_labels)
        for _ti, (tab, (tab_icon, tab_name, tab_query)) in enumerate(zip(tabs, sub_topics)):
            with tab:
                # 탭 안에 명확한 sub-header — 탭 라벨과 뉴스 항목 구분
                st.markdown(f"#### {tab_icon} {tab_name} 최근 뉴스")
                st.caption(f"검색어: `{tab_query}`")
                # 지연 로드: 첫 탭만 자동, 나머지는 버튼 클릭 시 fetch.
                # HF 클라우드에서 모든 탭을 콜드 로드에 한꺼번에 fetch하면 같은 IP의
                # DDG/RSS 요청이 버스트로 몰려 레이트리밋 → 첫 탭만 뜨고 나머지 빈값이 됨.
                # 요청을 사용자 상호작용에 분산시켜 순차 부하를 낮춘다.
                _lazy_key = f"_subnews_{title}_{_ti}"
                _do_fetch = (_ti == 0) or st.session_state.get(_lazy_key)
                if not _do_fetch:
                    if st.button(f"📰 {tab_name} 뉴스 불러오기", key=f"btn_{_lazy_key}", use_container_width=True):
                        st.session_state[_lazy_key] = True
                        _do_fetch = True
                if _do_fetch:
                    news = fetch_news_search(tab_query, limit=5, timelimit=_news_timelimit)
                    if news:
                        with st.container(border=True):
                            for n in news[:4]:
                                st.markdown(
                                    f"📰 **[{n['title']}]({n['link']})**  \n"
                                    f"  <small style='color:var(--muted)'>{n.get('source', '')} · {n.get('published', '')}</small>",
                                    unsafe_allow_html=True,
                                )
                        # 카테고리별 경향 분석
                        _render_news_trends(news, tab_name)
                    else:
                        _show_empty_state(f"{tab_name} 관련 뉴스를 가져오지 못했습니다.")
                elif not _do_fetch:
                    st.caption("👆 위 버튼을 눌러 이 카테고리 뉴스를 불러오세요.")
        st.divider()

    # ── 최신 뉴스 + 경향 분석 — 지연 로드(버튼) 게이트 (D단계 최적화) ──
    if auto_news_query:
        st.markdown(f"## 📰 {title} 최신 뉴스")
        st.caption(f"검색어: `{auto_news_query}`")
        _news_gate = f"auto_news_loaded_{_qkey(auto_news_query)}"
        if not st.session_state.get(_news_gate):
            if st.button("최신 뉴스 불러오기", key=f"{_news_gate}_btn", use_container_width=True):
                st.session_state[_news_gate] = True
                st.rerun()
        else:
            auto_news = fetch_news_search(auto_news_query, limit=8, timelimit=_news_timelimit)
            if auto_news:
                with st.container(border=True):
                    for n in auto_news[:5]:
                        st.markdown(
                            f"📰 **[{n['title']}]({n['link']})**  \n"
                            f"  <small style='color:var(--muted)'>{n.get('source', '')} · {n.get('published', '')}</small>",
                            unsafe_allow_html=True,
                        )
                # 뉴스 경향 분석
                _render_news_trends(auto_news, title)
            else:
                _show_empty_state(f"{title} 관련 뉴스를 가져오지 못했습니다.")
        st.divider()

    # ── 전문가 검색 & 분석 ────────────────────────────────────────────────
    st.markdown(f"## 🔍 {title} 전문가 분석")
    query = st.text_input(f"🔍 {title} 관련 검색어 입력", value=default_query)

    col1, col2 = st.columns([2, 1])

    with col1:
        analyze_btn = st.button("데이터 분석 및 리포트 갱신", type="primary", use_container_width=True)

    state_key = f"expert_data_{title}"

    if analyze_btn:
        with st.spinner("최신 트렌드 및 뉴스 수집 중..."):
            web_results = fetch_web_search(query, limit=5, timelimit=_news_timelimit)
            news_results = fetch_news_search(query, limit=8, timelimit=_news_timelimit)
            _yt_tl = "d" if youtube_sort == "latest" else None
            youtube_results = fetch_youtube_search(query, limit=12, timelimit=_yt_tl)

            from utils.data_fetcher import build_trend_for_query as _btq

            # Determine best ticker for real trend data
            _proxy_map = {
                "주식": "069500.KS", "코스피": "069500.KS", "코스닥": "229200.KS",
                "환율": "KRW=X", "관세": "069500.KS", "무역": "069500.KS",
                "금융": "069500.KS", "부동산": "069500.KS", "유가": "CL=F",
                "운송": "BZ=F", "사업": "069500.KS",
            }

            target_sym = None
            if tickers:
                target_sym = list(tickers.keys())[0]
            else:
                for kw, sym in _proxy_map.items():
                    if kw in title or kw in query:
                        target_sym = sym
                        break
                if not target_sym:
                    target_sym = "069500.KS"  # Default: KOSPI

            # 검색어 기간 의도(예: '1년 추세')에 맞춰 표본 시계열 생성
            dates, values, _trend_period = _btq(query, symbol=target_sym)
            df = pd.DataFrame({"Date": dates, "Trend": values})

            st.session_state[state_key] = {
                "query": query,
                "web": web_results,
                "news": news_results,
                "youtube": youtube_results,
                "df": df,
                "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }

    data = st.session_state.get(state_key)

    if data:
        st.success(f"최근 분석 완료: {data['updated_at']}")

        st.markdown(f"### 📈 최근 7일 '{data['query']}' 관심도 트렌드")
        chart_data = data["df"].set_index("Date")
        st.bar_chart(chart_data)

        st.markdown("### 📰 핵심 관련 뉴스")
        if data["news"]:
            for n in data["news"][:5]:
                st.markdown(
                    f"- **[{n['title']}]({n['link']})**  \n"
                    f"  <small>{n.get('source', '')} | {n.get('published', '')}</small>",
                    unsafe_allow_html=True,
                )
            # 검색 결과 경향 분석
            _render_news_trends(data["news"], data["query"])
        else:
            _show_empty_state("관련 뉴스를 찾지 못했습니다.")

        st.markdown("---")
        st.markdown("### 🌐 웹 검색 결과 요약")
        if data["web"]:
            for w in data["web"][:3]:
                st.markdown(
                    f"- **[{w['title']}]({w['link']})**  \n"
                    f"  <small>{w.get('snippet', '')}</small>",
                    unsafe_allow_html=True,
                )
        else:
            _show_empty_state("관련 웹 검색 결과를 찾지 못했습니다.")

        st.markdown("---")
        st.markdown(f"### 🎬 관련 영상")
        if data.get("youtube"):
            if youtube_sort == "latest":
                videos = sorted(data["youtube"], key=published_ts, reverse=True)
            else:
                videos = sorted(data["youtube"], key=lambda v: _parse_view_count(v.get("view_count")), reverse=True)
            _render_paginated_videos(videos, f"yt_ep_{title}")
        else:
            _show_empty_state("관련 영상을 찾지 못했습니다.")

        st.markdown("---")

        trend_records = []
        if isinstance(data.get("df"), pd.DataFrame) and not data["df"].empty:
            trend_records = data["df"].to_dict('records')

        data_context = {
            "query": data["query"],
            "news": data["news"],
            "web": data["web"],
            "youtube": data.get("youtube", []),
            "df": trend_records
        }

        render_download_buttons(context=data_context)
    else:
        st.info("상단 버튼을 눌러 데이터를 수집하고 인사이트를 확인하세요.")

    # ── 관련 YouTube 영상 (항상 표시) ─────────────────────────────────────
    st.markdown("---")
    _sort_label = "최신" if youtube_sort == "latest" else "인기"
    st.markdown(f"## 🎬 {title} 관련 {_sort_label} 영상")
    render_youtube_section(_build_section_video_query(title, default_query), sort=youtube_sort)

    # ── 외부 참고 링크 ────────────────────────────────────────────────────
    if external_links:
        st.markdown("---")
        st.markdown(f"### 🔗 {title} 외부 모니터링")
        cols = st.columns(min(len(external_links), 3))
        for i, (label, url) in enumerate(external_links):
            with cols[i % len(cols)]:
                st.link_button(label, url, use_container_width=True)
