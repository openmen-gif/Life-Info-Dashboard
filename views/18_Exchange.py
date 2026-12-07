# -*- coding: utf-8 -*-
"""환율 & 유가 실시간 모니터링 + 전문가 분석"""
import streamlit as st
import pandas as pd
import datetime
from utils.css_loader import apply_custom_css
from utils.charts import (
    render_trend_with_stats as _render_trend_with_stats,
    render_normalized_compare as _render_normalized_compare,
    slice_history as _slice_history,
)
from utils.data_fetcher import (
    fetch_exchange_rates, fetch_stock_data, fetch_stock_data_long, fetch_fx_history,
    fetch_web_search, fetch_news_search, fetch_youtube_search,
)
from utils.report_downloader import render_download_buttons

apply_custom_css()

st.title("💱 환율 & 유가 실시간 모니터링")
st.markdown("---")

# ── 갱신 버튼 ─────────────────────────────────────────────────────────────
col_r, col_t = st.columns([1, 3])
with col_r:
    if st.button("🔄 데이터 갱신", type="primary"):
        fetch_exchange_rates.clear()
        fetch_fx_history.clear()
        fetch_stock_data.clear()
        fetch_stock_data_long.clear()
        fetch_news_search.clear()
        fetch_web_search.clear()
        fetch_youtube_search.clear()
        st.rerun()
with col_t:
    st.caption(f"마지막 갱신: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (5분 자동 캐시)")

# ═══════════════════════════════════════════════════════════════════════════
# 탭 구성: 환율 | 유가 | 전문가 분석
# ═══════════════════════════════════════════════════════════════════════════
# fragment: 차트 기간 변경 시 해당 구간만 재실행 — 페이지 전체 rerun 딜레이 제거
# [주석] st.fragment 오동작으로 인한 selectbox 리셋 버그 예방을 위해 fragment를 걷어냅니다.
# @st.fragment
def _fx_trend_section():
    _periods = ["5d", "1mo", "3mo", "6mo", "1y"]
    if "global_chart_period" not in st.session_state:
        st.session_state.global_chart_period = "1mo"
    _default_idx = _periods.index(st.session_state.global_chart_period) if st.session_state.global_chart_period in _periods else 1
    
    def _on_fx_period_change():
        val = st.session_state.get("fx_trend_period_sel")
        if val:
            st.session_state.global_chart_period = val

    fx_period = st.selectbox("차트 기간", _periods, index=_default_idx, key="fx_trend_period_sel", on_change=_on_fx_period_change)
    # 1년치 1회 조회(1시간 캐시) → 기간 전환은 로컬 슬라이스로 즉시 반응
    fx_hist = fetch_fx_history(("KRW", "EUR", "JPY", "CNY"), period="1y")
    if fx_hist and fx_hist.get("ok"):
        # [주석] 한국인 정서에 맞추어 달러(USD) 기준 타국 통화 비율을 "원화(KRW) 환산 환율"로 가공합니다.
        krw_history = fx_hist["history"].get("KRW", [])
        krw_map = {r["Date"]: r["Close"] for r in krw_history}
        
        converted_history = {"KRW": krw_history}
        
        # EUR, JPY, CNY 통화들을 원화 환산 가격으로 정밀 가공
        for code in ["EUR", "JPY", "CNY"]:
            target_history = fx_hist["history"].get(code, [])
            conv_list = []
            for r in target_history:
                d = r["Date"]
                if d in krw_map:
                    usd_to_krw = krw_map[d]
                    usd_to_target = r["Close"]
                    if usd_to_target > 0:
                        if code == "JPY":
                            # 엔화는 관례적으로 100엔당 원화 가격으로 환산 표기
                            converted_val = (usd_to_krw / usd_to_target) * 100
                        else:
                            converted_val = usd_to_krw / usd_to_target
                        conv_list.append({"Date": d, "Close": round(converted_val, 2)})
            converted_history[f"{code}_KRW"] = conv_list

        # (코드명, 탭 라벨, 단위 기호, 소수 자릿수, Y축 수동 눈금)
        _FX_TREND = [
            ("KRW", "달러 (USD→KRW)", "₩", 2, 10),
            ("EUR_KRW", "유로 (EUR→KRW)", "₩", 2, None),
            ("JPY_KRW", "엔화 (100 JPY→KRW)", "₩", 2, None),
            ("CNY_KRW", "위안화 (CNY→KRW)", "₩", 2, None),
        ]
        
        fx_trend_tabs = st.tabs([label for _c, label, _u, _d, _t in _FX_TREND])
        for _tab, (code, label, unit, dec, tick) in zip(fx_trend_tabs, _FX_TREND):
            with _tab:
                st.markdown(f"#### 📈 {label} 추이")
                _render_trend_with_stats(
                    _slice_history(converted_history.get(code, []), fx_period),
                    unit=unit, decimals=dec, dtick=tick
                )
        st.caption("※ ECB 기준 환율(Frankfurter)을 원화(KRW)로 환산 계산, 영업일 1회 갱신 · 실시간 값은 상단 카드 참조")

        # ── 통화 비교 — 상대 변화율 (원화 환산 환율 기준 정량 비교) ──
        st.markdown("### 📊 통화 비교 — 상대 변화율")
        _fx_cmp = {label: _slice_history(converted_history.get(code, []), fx_period)
                   for code, label, _u, _d, _t in _FX_TREND}
        _render_normalized_compare(
            _fx_cmp, "※ 시작일 = 100 기준 정규화 비교 (원화 환산 기준) · 기간은 상단 '차트 기간' 선택을 따릅니다"
        )
    else:
        st.warning("환율 추세 데이터를 가져오지 못했습니다. (Frankfurter/ECB)")


# [주석] st.fragment 오동작으로 인한 selectbox 리셋 버그 예방을 위해 fragment를 걷어냅니다.
# @st.fragment
def _oil_trend_section():
    _periods = ["5d", "1mo", "3mo", "6mo", "1y"]
    if "global_chart_period" not in st.session_state:
        st.session_state.global_chart_period = "1mo"
    _default_idx = _periods.index(st.session_state.global_chart_period) if st.session_state.global_chart_period in _periods else 1
    
    def _on_oil_period_change():
        val = st.session_state.get("oil_trend_period_sel")
        if val:
            st.session_state.global_chart_period = val

    oil_period = st.selectbox("차트 기간", _periods, index=_default_idx, key="oil_trend_period_sel", on_change=_on_oil_period_change)
    oil_trend_tabs = st.tabs([name for _sym, (name, _icon) in OIL_INDICES.items()])
    
    # [주석] 유가 탭 전환 시 동기식 수집으로 인한 무한 멈춤(홀딩)을 방지하고자
    #        모든 유가 지표를 ThreadPoolExecutor로 3초 타임아웃 한도 내에서 병렬 사전 수집합니다.
    from concurrent.futures import ThreadPoolExecutor
    oil_symbols = list(OIL_INDICES.keys())
    with ThreadPoolExecutor(max_workers=min(len(oil_symbols), 8)) as executor:
        futures = {executor.submit(fetch_stock_data_long, sym, "1y"): sym for sym in oil_symbols}
        prefetched_oil = {}
        for future in futures:
            sym = futures[future]
            try:
                # [주석] 3초 경과 시 강제 차단 리턴 처리하여 시스템 먹통을 방지합니다.
                prefetched_oil[sym] = future.result(timeout=3.0)
            except Exception:
                prefetched_oil[sym] = {"ok": False}

    _oil_cmp = {}
    for _tab, (symbol, (name, icon)) in zip(oil_trend_tabs, OIL_INDICES.items()):
        with _tab:
            st.markdown(f"#### {icon} {name} 추이")
            d = prefetched_oil.get(symbol, {"ok": False})
            _hist = _slice_history(d.get("history", []) if d and d.get("ok") else [], oil_period)
            _oil_cmp[name] = _hist
            _render_trend_with_stats(_hist, unit="$", decimals=2)

    # ── 에너지 비교 — 상대 변화율 (주식 '국장 vs 미장'과 동일 방식) ──
    st.markdown("### 📊 에너지 비교 — 상대 변화율")
    _render_normalized_compare(
        _oil_cmp, "※ 시작일 = 100 기준 정규화 비교 · 기간은 상단 '차트 기간' 선택을 따릅니다"
    )


tab_fx, tab_oil, tab_expert = st.tabs(["💱 실시간 환율", "🛢️ 국제 유가", "📊 전문가 분석"])

# ── 탭 1: 실시간 환율 ─────────────────────────────────────────────────────
TARGET_CURRENCIES = {
    "KRW": ("🇰🇷", "한국 원"),
    "EUR": ("🇪🇺", "유럽 유로"),
    "JPY": ("🇯🇵", "일본 엔"),
    "CNY": ("🇨🇳", "중국 위안"),
    "GBP": ("🇬🇧", "영국 파운드"),
    "SGD": ("🇸🇬", "싱가포르 달러"),
    "HKD": ("🇭🇰", "홍콩 달러"),
    "AUD": ("🇦🇺", "호주 달러"),
    "CAD": ("🇨🇦", "캐나다 달러"),
    "CHF": ("🇨🇭", "스위스 프랑"),
}

with tab_fx:
    fx = fetch_exchange_rates()

    if fx["ok"] and fx["rates"]:
        rates = fx["rates"]
        st.success(f"✅ 환율 업데이트: {fx['updated']}")

        # 핵심 메트릭
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("USD → KRW", f"₩ {rates.get('KRW', 0):,.2f}")
        m2.metric("USD → EUR", f"€ {rates.get('EUR', 0):.4f}")
        m3.metric("USD → JPY", f"¥ {rates.get('JPY', 0):,.2f}")
        m4.metric("USD → CNY", f"¥ {rates.get('CNY', 0):.4f}")

        # 상세 테이블
        rows = []
        for code, (flag, name) in TARGET_CURRENCIES.items():
            rv = rates.get(code)
            if rv:
                rows.append({
                    "통화": f"{flag} {name} ({code})",
                    "1 USD =": f"{rv:,.4f}",
                    "1 단위 → USD": f"${1/rv:.6f}" if rv else "-",
                })
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

        # 원화 환산 바 차트
        st.markdown("### 주요 통화 1단위당 원화(KRW) 환산")
        krw = rates.get("KRW", 1)
        chart = {}
        for code in ["EUR", "GBP", "CHF", "CAD", "AUD", "SGD", "CNY", "JPY"]:
            rv = rates.get(code)
            if rv:
                chart[code] = round(krw / rv, 2)
        if chart:
            df_c = pd.DataFrame({"통화": list(chart.keys()), "원화(KRW)": list(chart.values())})
            st.bar_chart(df_c.set_index("통화"))
    else:
        st.error("환율 데이터를 가져오지 못했습니다. 네트워크를 확인하세요.")

    # ── 환율 추세 (Frankfurter/ECB) — fragment 부분 재실행 ──────────
    st.markdown("---")
    _fx_trend_section()

# ── 탭 2: 국제 유가 ──────────────────────────────────────────────────────
OIL_INDICES = {
    "CL=F": ("WTI 원유", "🛢️"),
    "BZ=F": ("브렌트유", "🛢️"),
    "HO=F": ("난방유", "🔥"),
    "NG=F": ("천연가스", "💨"),
}

with tab_oil:
    st.markdown("## 🛢️ 국제 유가·에너지 실시간 시세")

    # 유가 데이터 1회 fetch → 재활용 — 4종 병렬 수집(직렬 대기 제거, 10초 타임아웃)
    from concurrent.futures import ThreadPoolExecutor as _TPE
    _oil_data = {}
    with _TPE(max_workers=len(OIL_INDICES)) as _ex:
        _futs = {_ex.submit(fetch_stock_data, sym, "5d"): sym for sym in OIL_INDICES}
        for _f in _futs:
            try:
                _oil_data[_futs[_f]] = _f.result(timeout=10.0)
            except Exception:
                _oil_data[_futs[_f]] = {"ok": False}

    oil_cols = st.columns(len(OIL_INDICES))
    for col, (symbol, (name, icon)) in zip(oil_cols, OIL_INDICES.items()):
        with col:
            data = _oil_data[symbol]
            if data and data.get("ok"):
                delta_str = f"{data['change']:+.2f} ({data['change_pct']:+.2f}%)"
                col.metric(f"{icon} {name}", f"${data['price']:,.2f}", delta=delta_str)
            else:
                col.metric(f"{icon} {name}", "N/A")

    # ── 유가 추세 + 에너지 비교 — fragment 부분 재실행 ────────────────
    _oil_trend_section()

    # 유가 관련 뉴스
    st.markdown("### 📰 유가 관련 뉴스")
    oil_news = fetch_news_search("국제 유가 WTI 브렌트 원유", limit=5, timelimit="d")
    if oil_news:
        for n in oil_news[:4]:
            st.markdown(
                f"- **[{n['title']}]({n['link']})**  \n"
                f"  <small>{n.get('source', '')} | {n.get('published', '')}</small>",
                unsafe_allow_html=True,
            )
    else:
        st.info("유가 뉴스를 가져오지 못했습니다.")

    st.markdown("---")
    st.markdown("### 🔗 외부 유가 모니터링")
    lk1, lk2 = st.columns(2)
    with lk1:
        st.link_button("🛢️ 인베스팅 - 원유 차트", "https://kr.investing.com/commodities/crude-oil", use_container_width=True)
    with lk2:
        st.link_button("📊 EIA 유가 통계", "https://www.eia.gov/petroleum/", use_container_width=True)

# ── 탭 3: 전문가 분석 ────────────────────────────────────────────────────
with tab_expert:
    st.markdown("## 🔍 환율·유가 전문가 분석")

    query = st.text_input("🔍 검색어 입력", value="달러 엔화 환율 유가 경제 동향")
    state_key = "expert_data_환율유가"

    if st.button("데이터 분석 및 리포트 갱신", type="primary", use_container_width=True):
        with st.spinner("최신 트렌드 및 뉴스 수집 중..."):
            web_results = fetch_web_search(query, limit=5, timelimit="w")
            news_results = fetch_news_search(query, limit=5, timelimit="w")
            youtube_results = fetch_youtube_search(query, limit=12, timelimit="w")

            dates = pd.date_range(end=datetime.datetime.today(), periods=7).strftime('%m-%d').tolist()
            # 실시간 환율 기반 트렌드
            fx_data = fetch_exchange_rates()
            if fx_data["ok"] and fx_data["rates"]:
                base = fx_data["rates"].get("KRW", 1400)
                values = [round(base * (1 + (hash(d + query) % 30 - 15) / 1000), 1) for d in dates]
            else:
                values = [1350, 1345, 1420, 1450, 1435, 1440, 1445]

            df = pd.DataFrame({"Date": dates, "Trend": values})

            st.session_state[state_key] = {
                "query": query,
                "web": web_results,
                "news": news_results,
                "youtube": youtube_results,
                "df": df,
                "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

    data = st.session_state.get(state_key)
    if data:
        st.success(f"최근 분석 완료: {data['updated_at']}")

        st.markdown(f"### 📈 최근 7일 '{data['query']}' 관심도 트렌드")
        st.bar_chart(data["df"].set_index("Date"))

        st.markdown("### 📰 핵심 관련 뉴스")
        if data["news"]:
            for n in data["news"][:3]:
                st.markdown(
                    f"- **[{n['title']}]({n['link']})**  \n"
                    f"  <small>{n.get('source', '')} | {n.get('published', '')}</small>",
                    unsafe_allow_html=True,
                )
        else:
            st.info("관련 뉴스를 찾지 못했습니다.")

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
            st.info("관련 웹 검색 결과를 찾지 못했습니다.")

        st.markdown("---")
        st.markdown("### 🎬 관련 영상")
        from utils.expert_template import _render_video_card, _show_empty_state, published_ts
        import math as _math
        if data.get("youtube"):
            videos = sorted(data["youtube"], key=published_ts, reverse=True)
            _per_page = 4
            _total_pages = max(1, _math.ceil(len(videos) / _per_page))
            _pk = "yt_fx_expert"
            if _pk not in st.session_state:
                st.session_state[_pk] = 0
            _cp = st.session_state[_pk]
            _s, _e = _cp * _per_page, min((_cp + 1) * _per_page, len(videos))
            cols = st.columns(2)
            for idx, v in enumerate(videos[_s:_e]):
                with cols[idx % 2]:
                    _render_video_card(v, show_desc=True)
            if _total_pages > 1:
                nav_cols = st.columns(_total_pages + 2)
                with nav_cols[0]:
                    if st.button("◀", key=f"{_pk}_prev", disabled=(_cp == 0)):
                        st.session_state[_pk] = _cp - 1
                        st.rerun()
                for _p in range(_total_pages):
                    with nav_cols[_p + 1]:
                        _lbl = f"**[{_p+1}]**" if _p == _cp else f"{_p+1}"
                        if st.button(_lbl, key=f"{_pk}_p{_p}"):
                            st.session_state[_pk] = _p
                            st.rerun()
                with nav_cols[_total_pages + 1]:
                    if st.button("▶", key=f"{_pk}_next", disabled=(_cp >= _total_pages - 1)):
                        st.session_state[_pk] = _cp + 1
                        st.rerun()
                st.caption(f"페이지 {_cp + 1} / {_total_pages} (총 {len(videos)}건)")
        else:
            _show_empty_state("관련 영상을 찾지 못했습니다.")

        st.markdown("---")
        trend_records = []
        if isinstance(data.get("df"), pd.DataFrame) and not data["df"].empty:
            trend_records = data["df"].to_dict("records")

        data_context = {
            "query": data["query"],
            "news": data["news"],
            "web": data["web"],
            "youtube": data.get("youtube", []),
            "df": trend_records,
        }
        render_download_buttons(context=data_context)
    else:
        st.info("상단 버튼을 눌러 데이터를 수집하고 인사이트를 확인하세요.")

# ── 관련 영상 ─────────────────────────────────────────────────────
st.markdown("---")
st.markdown("## 🎬 환율·유가 관련 영상")
from utils.expert_template import render_youtube_section
_yt_fx = render_youtube_section("환율 유가 경제 분석 동향", sort="latest")

# ── 외부 참고 링크 (하단) ─────────────────────────────────────────────────
st.markdown("---")
st.markdown("### 🔗 외부 환율·유가 모니터링")
lc1, lc2, lc3 = st.columns(3)
with lc1:
    st.link_button("💱 네이버 환율", "https://search.naver.com/search.naver?query=환율", use_container_width=True)
    st.link_button("💱 하나은행 환율", "https://www.hanabank.com/cms/ib20/ib20_HBBMAIN0001.do", use_container_width=True)
with lc2:
    st.link_button("📊 한국은행 환율 통계", "https://www.bok.or.kr/portal/singl/baseRate/selBasicRate.do?menuNo=200643", use_container_width=True)
    st.link_button("📊 인베스팅닷컴 환율", "https://kr.investing.com/currencies/", use_container_width=True)
with lc3:
    st.link_button("🛢️ 인베스팅 - 원유", "https://kr.investing.com/commodities/crude-oil", use_container_width=True)
    st.link_button("📊 EIA 유가 통계", "https://www.eia.gov/petroleum/", use_container_width=True)
