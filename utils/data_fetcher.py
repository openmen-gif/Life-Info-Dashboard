"""Data fetchers for weather, news, and traffic information.
Supports dual-mode: API (FastAPI backend) and Standalone (Local fetching)."""
import socket
# [주석] feedparser, urllib 등 내부 타임아웃 제어가 불가능한 라이브러리의 무한 락을 예방하고자 
#        모든 소켓 네트워크 연결에 3초 타임아웃을 전역 강제합니다.
socket.setdefaulttimeout(3.0)

import requests
import datetime
import feedparser
import re
from typing import Optional
import streamlit as st
from utils.config import (
    IS_API_MODE, API_BASE_URL, NAVER_CLIENT_ID, NAVER_CLIENT_SECRET, HAS_NAVER,
    OPENWEATHER_API_KEY, YOUTUBE_API_KEY, HAS_YOUTUBE_API,
)

# 외부 의존성 모듈 레벨 import (lazy: 실패 시 None)
try:
    from ddgs import DDGS as _DDGS
except ImportError:
    _DDGS = None  # type: ignore

try:
    import yfinance as _yf
except ImportError:
    _yf = None  # type: ignore

# ── 사전 컴파일 정규식 ────────────────────────────────────────────────────────
_PUNCT_RE = re.compile(r"[^\w\s]")
_SPACE_RE = re.compile(r"\s+")

# ── 분야별 제외 키워드 (교차 오염 방지) ──────────────────────────────────────
DOMAIN_EXCLUDE_KEYWORDS = {
    "부동산": ["여행", "관광", "항공권", "호캉스", "맛집", "주식", "코스피", "나스닥", "증시"],
    "주식": ["여행", "관광", "항공권", "부동산", "아파트", "청약", "전세", "매매", "맛집"],
    "여행": ["아파트", "청약", "전세", "매매", "코스피", "나스닥", "증시", "금리", "대출"],
    "생활금융": ["여행", "관광", "항공권", "호캉스", "아파트", "청약", "코스피", "나스닥"],
    "식생활": ["아파트", "청약", "전세", "코스피", "나스닥", "증시", "항공권"],
    "건강": ["아파트", "청약", "코스피", "나스닥", "증시", "항공권", "관광"],
    "교육": ["아파트", "코스피", "나스닥", "항공권", "관광", "맛집"],
    "생활법률": ["맛집", "관광", "항공권", "코스피", "나스닥"],
    "환율": ["아파트", "청약", "맛집", "관광", "항공권", "호캉스"],
    "관세": ["아파트", "청약", "맛집", "관광", "코스피", "나스닥"],
    "주식 분석": ["여행", "관광", "항공권", "부동산", "아파트", "청약", "전세", "매매", "맛집"],
    "IT": ["아파트", "청약", "전세", "매매", "맛집", "관광", "항공권", "호캉스"],
    "취업": ["아파트", "청약", "전세", "코스피", "나스닥", "관광", "항공권", "맛집"],
}


_DOMAIN_KEYWORDS = {
    "부동산": ["부동산", "아파트", "청약", "전세", "매매", "리츠"],
    "주식": ["주식", "코스피", "코스닥", "증시", "나스닥", "S&P", "시황"],
    "주식 분석": ["주식", "코스피", "코스닥", "증시", "나스닥", "S&P", "시황"],
    "여행": ["여행", "관광", "호캉스", "항공권", "명소"],
    "생활금융": ["재테크", "저축", "금리", "생활금융"],
    "식생활": ["외식", "맛집", "요리", "식생활"],
    "건강": ["헬스케어", "메디컬", "건강"],
    "교육": ["에듀테크", "입시", "교육"],
    "생활법률": ["법률", "판례", "대법원"],
    "환율": ["환율", "달러", "엔화"],
    "관세": ["관세", "수출입", "무역"],
    "IT": ["AI", "반도체", "스마트폰", "IT", "클라우드", "사이버보안"],
    "취업": ["채용", "취업", "자격증", "구인", "이직", "면접"],
}

def _detect_domain(query: str) -> str:
    """검색 쿼리에서 도메인을 감지하여 제외 키워드 매핑."""
    for domain, keywords in _DOMAIN_KEYWORDS.items():
        for kw in keywords:
            if kw in query:
                return domain
    return ""


def _filter_by_domain(items: list[dict], domain: str, title_key: str = "title") -> list[dict]:
    """제외 키워드 기반으로 해당 도메인에 맞지 않는 결과를 필터링."""
    exclude_words = DOMAIN_EXCLUDE_KEYWORDS.get(domain, [])
    if not exclude_words:
        return items
    filtered = []
    for item in items:
        title = item.get(title_key, "")
        if not any(ew in title for ew in exclude_words):
            filtered.append(item)
    return filtered if filtered else items  # 필터 후 결과가 없으면 원본 유지


def _deduplicate_news(items: list[dict], title_key: str = "title") -> list[dict]:
    """제목 기반 중복 기사 제거. 정규화된 키워드 frozenset 해시로 O(n) 처리."""
    if not items:
        return items

    def _normalize_key(text: str) -> frozenset:
        text = _PUNCT_RE.sub("", text)
        words = sorted(text.split())
        # 주요 키워드(상위 5개)만 비교하여 유사 제목 그룹핑
        return frozenset(words[:5]) if len(words) > 5 else frozenset(words)

    seen: set[frozenset] = set()
    unique: list[dict] = []
    for item in items:
        title = item.get(title_key, "")
        key = _normalize_key(title)
        if not key:
            unique.append(item)
            continue
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique

# ── Local Fetching Logic (Fallback/Standalone) ──────────────────────────────

KOR_CITY_MAP = {
    # 광역시·도
    "서울": "Seoul", "부산": "Busan", "대구": "Daegu", "인천": "Incheon",
    "광주": "Gwangju", "대전": "Daejeon", "울산": "Ulsan", "세종": "Sejong",
    "경기": "Gyeonggi-do", "강원": "Gangwon-do", "충북": "Chungcheongbuk-do",
    "충남": "Chungcheongnam-do", "전북": "Jeollabuk-do", "전남": "Jeollanam-do",
    "경북": "Gyeongsangbuk-do", "경남": "Gyeongsangnam-do", "제주": "Jeju",
    # 경기/강원 주요 시
    "수원": "Suwon", "성남": "Seongnam", "용인": "Yongin", "고양": "Goyang",
    "부천": "Bucheon", "안산": "Ansan", "안양": "Anyang", "남양주": "Namyangju",
    "화성": "Hwaseong", "평택": "Pyeongtaek", "의정부": "Uijeongbu",
    "시흥": "Siheung", "파주": "Paju", "김포": "Gimpo", "광명": "Gwangmyeong",
    "이천": "Icheon", "양주": "Yangju", "오산": "Osan", "구리": "Guri",
    "안성": "Anseong", "포천": "Pocheon", "하남": "Hanam", "여주": "Yeoju",
    "춘천": "Chuncheon", "원주": "Wonju", "강릉": "Gangneung", "동해": "Donghae",
    "속초": "Sokcho", "삼척": "Samcheok", "태백": "Taebaek",
    # 충청 주요 시
    "청주": "Cheongju", "충주": "Chungju", "제천": "Jecheon",
    "천안": "Cheonan", "아산": "Asan", "공주": "Gongju", "보령": "Boryeong",
    "서산": "Seosan", "논산": "Nonsan", "당진": "Dangjin",
    # 전라 주요 시
    "전주": "Jeonju", "익산": "Iksan", "군산": "Gunsan", "정읍": "Jeongeup",
    "남원": "Namwon", "김제": "Gimje",
    "목포": "Mokpo", "여수": "Yeosu", "순천": "Suncheon", "나주": "Naju",
    "광양": "Gwangyang",
    # 경상 주요 시 (창원 포함)
    "창원": "Changwon", "진주": "Jinju", "통영": "Tongyeong", "사천": "Sacheon",
    "김해": "Gimhae", "양산": "Yangsan", "거제": "Geoje", "밀양": "Miryang",
    "포항": "Pohang", "경주": "Gyeongju", "구미": "Gumi", "안동": "Andong",
    "영주": "Yeongju", "경산": "Gyeongsan", "상주": "Sangju", "문경": "Mungyeong",
    "김천": "Gimcheon",
    # 제주
    "제주시": "Jeju", "서귀포": "Seogwipo",
    # ── 미국 ──
    "뉴욕": "New York", "엘에이": "Los Angeles", "로스앤젤레스": "Los Angeles",
    "시카고": "Chicago", "샌프란시스코": "San Francisco", "시애틀": "Seattle",
    "휴스턴": "Houston", "마이애미": "Miami", "보스턴": "Boston",
    "워싱턴": "Washington", "라스베이거스": "Las Vegas", "댈러스": "Dallas",
    "필라델피아": "Philadelphia", "애틀랜타": "Atlanta", "디트로이트": "Detroit",
    "미니애폴리스": "Minneapolis", "올랜도": "Orlando", "샌디에이고": "San Diego",
    "호놀룰루": "Honolulu", "앵커리지": "Anchorage", "피닉스": "Phoenix",
    "덴버": "Denver", "포틀랜드": "Portland", "솔트레이크시티": "Salt Lake City",
    "오스틴": "Austin", "샌안토니오": "San Antonio", "내슈빌": "Nashville",
    "뉴올리언스": "New Orleans", "샬럿": "Charlotte", "콜럼버스": "Columbus",
    "인디애나폴리스": "Indianapolis", "신시내티": "Cincinnati", "클리블랜드": "Cleveland",
    "피츠버그": "Pittsburgh", "밀워키": "Milwaukee", "캔자스시티": "Kansas City",
    "세인트루이스": "St. Louis", "탬파": "Tampa", "잭슨빌": "Jacksonville",
    "멤피스": "Memphis", "버펄로": "Buffalo", "새크라멘토": "Sacramento",
    "투손": "Tucson", "앨버커키": "Albuquerque", "오마하": "Omaha",
    # ── 캐나다 ──
    "토론토": "Toronto", "밴쿠버": "Vancouver", "몬트리올": "Montreal",
    "오타와": "Ottawa", "캘거리": "Calgary", "에드먼턴": "Edmonton",
    "퀘벡": "Quebec City", "위니펙": "Winnipeg", "핼리팩스": "Halifax",
    # ── 중남미 ──
    "멕시코시티": "Mexico City", "과달라하라": "Guadalajara", "몬테레이": "Monterrey",
    "칸쿤": "Cancun", "티후아나": "Tijuana",
    "아바나": "Havana", "파나마시티": "Panama City", "산호세": "San Jose",
    "과테말라시티": "Guatemala City",
    "리마": "Lima", "산티아고": "Santiago", "보고타": "Bogota",
    "카라카스": "Caracas", "키토": "Quito", "라파스": "La Paz",
    "아순시온": "Asuncion", "몬테비데오": "Montevideo", "메데인": "Medellin",
    "상파울루": "Sao Paulo", "리우데자네이루": "Rio de Janeiro",
    "브라질리아": "Brasilia", "살바도르": "Salvador", "포르탈레자": "Fortaleza",
    "벨루오리존치": "Belo Horizonte", "쿠리치바": "Curitiba",
    "부에노스아이레스": "Buenos Aires", "코르도바": "Cordoba",
    # ── 유럽 (서유럽) ──
    "런던": "London", "에든버러": "Edinburgh", "맨체스터": "Manchester",
    "버밍엄": "Birmingham", "리버풀": "Liverpool", "글래스고": "Glasgow",
    "더블린": "Dublin", "리스본": "Lisbon", "포르투": "Porto",
    "파리": "Paris", "리옹": "Lyon", "마르세유": "Marseille",
    "니스": "Nice", "보르도": "Bordeaux", "툴루즈": "Toulouse",
    "스트라스부르": "Strasbourg",
    "베를린": "Berlin", "뮌헨": "Munich", "프랑크푸르트": "Frankfurt",
    "함부르크": "Hamburg", "쾰른": "Cologne", "뒤셀도르프": "Dusseldorf",
    "슈투트가르트": "Stuttgart", "라이프치히": "Leipzig", "드레스덴": "Dresden",
    "로마": "Rome", "밀라노": "Milan", "베니스": "Venice", "베네치아": "Venice",
    "피렌체": "Florence", "나폴리": "Naples", "토리노": "Turin",
    "볼로냐": "Bologna", "팔레르모": "Palermo",
    "마드리드": "Madrid", "바르셀로나": "Barcelona", "세비야": "Seville",
    "발렌시아": "Valencia", "빌바오": "Bilbao", "그라나다": "Granada",
    "암스테르담": "Amsterdam", "로테르담": "Rotterdam", "헤이그": "The Hague",
    "위트레흐트": "Utrecht",
    "브뤼셀": "Brussels", "안트베르펜": "Antwerp", "브뤼헤": "Bruges",
    "비엔나": "Vienna", "잘츠부르크": "Salzburg", "그라츠": "Graz",
    "인스브루크": "Innsbruck",
    "취리히": "Zurich", "제네바": "Geneva", "베른": "Bern",
    "바젤": "Basel", "루체른": "Lucerne", "로잔": "Lausanne",
    # ── 유럽 (북유럽) ──
    "스톡홀름": "Stockholm", "예테보리": "Gothenburg", "오슬로": "Oslo",
    "베르겐": "Bergen", "코펜하겐": "Copenhagen", "헬싱키": "Helsinki",
    "레이캬비크": "Reykjavik",
    # ── 유럽 (동유럽) ──
    "프라하": "Prague", "부다페스트": "Budapest", "바르샤바": "Warsaw",
    "크라쿠프": "Krakow", "그단스크": "Gdansk", "브로츠와프": "Wroclaw",
    "브라티슬라바": "Bratislava", "류블랴나": "Ljubljana", "자그레브": "Zagreb",
    "소피아": "Sofia", "부쿠레슈티": "Bucharest", "베오그라드": "Belgrade",
    "키이우": "Kyiv", "키예프": "Kyiv",
    "탈린": "Tallinn", "리가": "Riga", "빌뉴스": "Vilnius",
    "아테네": "Athens", "테살로니키": "Thessaloniki",
    "이스탄불": "Istanbul", "앙카라": "Ankara", "이즈미르": "Izmir",
    "안탈리아": "Antalya",
    "모스크바": "Moscow", "상트페테르부르크": "Saint Petersburg",
    "노보시비르스크": "Novosibirsk", "예카테린부르크": "Yekaterinburg",
    "블라디보스토크": "Vladivostok",
    # ── 일본 ──
    "도쿄": "Tokyo", "오사카": "Osaka", "교토": "Kyoto", "삿포로": "Sapporo",
    "후쿠오카": "Fukuoka", "나고야": "Nagoya", "요코하마": "Yokohama",
    "고베": "Kobe", "센다이": "Sendai", "히로시마": "Hiroshima",
    "나가사키": "Nagasaki", "오키나와": "Naha", "나하": "Naha",
    "가나자와": "Kanazawa", "벳푸": "Beppu",
    # ── 중국 ──
    "베이징": "Beijing", "상하이": "Shanghai", "광저우": "Guangzhou",
    "선전": "Shenzhen", "심천": "Shenzhen", "청두": "Chengdu",
    "충칭": "Chongqing", "시안": "Xian", "톈진": "Tianjin",
    "항저우": "Hangzhou", "난징": "Nanjing", "쑤저우": "Suzhou",
    "우한": "Wuhan", "칭다오": "Qingdao", "다롄": "Dalian",
    "하얼빈": "Harbin", "쿤밍": "Kunming", "샤먼": "Xiamen",
    "산야": "Sanya", "라싸": "Lhasa", "우루무치": "Urumqi",
    # ── 홍콩/대만 ──
    "홍콩": "Hong Kong", "마카오": "Macau",
    "타이베이": "Taipei", "가오슝": "Kaohsiung", "타이중": "Taichung",
    # ── 동남아시아 ──
    "싱가포르": "Singapore", "쿠알라룸푸르": "Kuala Lumpur",
    "페낭": "Penang", "조호르바루": "Johor Bahru",
    "방콕": "Bangkok", "치앙마이": "Chiang Mai", "푸켓": "Phuket",
    "파타야": "Pattaya", "코사무이": "Koh Samui",
    "호치민": "Ho Chi Minh", "하노이": "Hanoi", "다낭": "Da Nang",
    "나트랑": "Nha Trang", "하롱": "Ha Long",
    "자카르타": "Jakarta", "수라바야": "Surabaya", "발리": "Denpasar",
    "덴파사르": "Denpasar", "족자카르타": "Yogyakarta",
    "마닐라": "Manila", "세부": "Cebu", "다바오": "Davao",
    "보라카이": "Boracay",
    "프놈펜": "Phnom Penh", "시엠레아프": "Siem Reap",
    "양곤": "Yangon", "만달레이": "Mandalay",
    "비엔티안": "Vientiane", "루앙프라방": "Luang Prabang",
    "반다르스리브가완": "Bandar Seri Begawan",
    # ── 남아시아 ──
    "뭄바이": "Mumbai", "뉴델리": "New Delhi", "델리": "New Delhi",
    "방갈로르": "Bangalore", "벵갈루루": "Bangalore",
    "콜카타": "Kolkata", "첸나이": "Chennai", "하이데라바드": "Hyderabad",
    "푸네": "Pune", "아마다바드": "Ahmedabad", "자이푸르": "Jaipur",
    "고아": "Goa", "다카": "Dhaka", "콜롬보": "Colombo",
    "카트만두": "Kathmandu", "팀부": "Thimphu",
    "카라치": "Karachi", "라호르": "Lahore", "이슬라마바드": "Islamabad",
    # ── 중동 ──
    "두바이": "Dubai", "아부다비": "Abu Dhabi", "도하": "Doha",
    "리야드": "Riyadh", "제다": "Jeddah", "메카": "Mecca", "메디나": "Medina",
    "테헤란": "Tehran", "쿠웨이트": "Kuwait City", "마나마": "Manama",
    "무스카트": "Muscat", "암만": "Amman", "베이루트": "Beirut",
    "다마스쿠스": "Damascus", "바그다드": "Baghdad",
    "예루살렘": "Jerusalem", "텔아비브": "Tel Aviv",
    # ── 오세아니아 ──
    "시드니": "Sydney", "멜버른": "Melbourne", "브리즈번": "Brisbane",
    "퍼스": "Perth", "애들레이드": "Adelaide", "캔버라": "Canberra",
    "골드코스트": "Gold Coast", "다윈": "Darwin", "호바트": "Hobart",
    "케언스": "Cairns",
    "오클랜드": "Auckland", "웰링턴": "Wellington",
    "크라이스트처치": "Christchurch", "퀸스타운": "Queenstown",
    "수바": "Suva", "포트모르즈비": "Port Moresby",
    "파페에테": "Papeete", "괌": "Hagatna", "사이판": "Saipan",
    # ── 아프리카 ──
    "카이로": "Cairo", "알렉산드리아": "Alexandria",
    "케이프타운": "Cape Town", "요하네스버그": "Johannesburg",
    "더반": "Durban", "프리토리아": "Pretoria",
    "나이로비": "Nairobi", "라고스": "Lagos", "아부자": "Abuja",
    "카사블랑카": "Casablanca", "라바트": "Rabat", "마라케시": "Marrakesh",
    "튀니스": "Tunis", "알제": "Algiers", "트리폴리": "Tripoli",
    "아디스아바바": "Addis Ababa", "하르툼": "Khartoum",
    "아크라": "Accra", "다카르": "Dakar", "아비장": "Abidjan",
    "몸바사": "Mombasa", "다르에스살람": "Dar es Salaam",
    "킨샤사": "Kinshasa", "루안다": "Luanda", "하라레": "Harare",
    "마푸토": "Maputo", "안타나나리보": "Antananarivo",
}

MOCK_COORD_MAP = {
    "Seoul": (37.5665, 126.9780),
    "Busan": (35.1796, 129.0756),
    "Jeju": (33.4996, 126.5312),
    "New York": (40.7128, -74.0060),
    "Chicago": (41.8781, -87.6298),
    "London": (51.5074, -0.1278),
    "Tokyo": (35.6762, 139.6503),
    "Osaka": (34.6937, 135.5023),
    "Paris": (48.8566, 2.3522),
    "Texas": (31.9686, -99.9018)
}

WMO_WEATHER_CODES = {
    0: ("맑음", "01d"), 1: ("대체로 맑음", "02d"), 2: ("구름 조금", "03d"), 3: ("흐림", "04d"),
    45: ("안개", "50d"), 48: ("짙은 안개", "50d"),
    51: ("이슬비", "09d"), 53: ("이슬비", "09d"), 55: ("강한 이슬비", "09d"),
    61: ("약한 비", "10d"), 63: ("비", "10d"), 65: ("강한 비", "10d"),
    71: ("약한 눈", "13d"), 73: ("눈", "13d"), 75: ("강한 눈", "13d"),
    77: ("싸락눈", "13d"), 80: ("소나기", "09d"), 81: ("소나기", "09d"), 82: ("강한 소나기", "09d"),
    85: ("눈보라", "13d"), 86: ("강한 눈보라", "13d"),
    95: ("뇌우", "11d"), 96: ("우박 뇌우", "11d"), 99: ("강한 우박 뇌우", "11d"),
}

# Geocoding for common cities (lat, lon)
CITY_COORDS = {
    # 광역시·도
    "Seoul": (37.5665, 126.9780), "Busan": (35.1796, 129.0756),
    "Daegu": (35.8714, 128.6014), "Incheon": (37.4563, 126.7052),
    "Gwangju": (35.1595, 126.8526), "Daejeon": (36.3504, 127.3845),
    "Ulsan": (35.5384, 129.3114), "Sejong": (36.4800, 126.9252),
    "Jeju": (33.4996, 126.5312), "Seogwipo": (33.2541, 126.5601),
    # 경기/강원 주요 시
    "Suwon": (37.2636, 127.0286), "Seongnam": (37.4201, 127.1262),
    "Yongin": (37.2411, 127.1776), "Goyang": (37.6584, 126.8320),
    "Bucheon": (37.5035, 126.7660), "Ansan": (37.3219, 126.8309),
    "Anyang": (37.3943, 126.9568), "Namyangju": (37.6360, 127.2167),
    "Hwaseong": (37.1996, 126.8311), "Pyeongtaek": (36.9921, 127.1129),
    "Uijeongbu": (37.7381, 127.0337), "Siheung": (37.3803, 126.8030),
    "Paju": (37.7599, 126.7800), "Gimpo": (37.6151, 126.7159),
    "Gwangmyeong": (37.4787, 126.8649), "Icheon": (37.2725, 127.4350),
    "Yangju": (37.7853, 127.0457), "Osan": (37.1499, 127.0773),
    "Guri": (37.5944, 127.1297), "Anseong": (37.0080, 127.2797),
    "Pocheon": (37.8949, 127.2003), "Hanam": (37.5392, 127.2148),
    "Yeoju": (37.2982, 127.6371),
    "Chuncheon": (37.8813, 127.7298), "Wonju": (37.3422, 127.9202),
    "Gangneung": (37.7519, 128.8761), "Donghae": (37.5246, 129.1145),
    "Sokcho": (38.2070, 128.5918), "Samcheok": (37.4499, 129.1655),
    "Taebaek": (37.1640, 128.9856),
    # 충청 주요 시
    "Cheongju": (36.6424, 127.4890), "Chungju": (36.9711, 127.9325),
    "Jecheon": (37.1326, 128.1908),
    "Cheonan": (36.8151, 127.1139), "Asan": (36.7898, 127.0017),
    "Gongju": (36.4467, 127.1192), "Boryeong": (36.3334, 126.6128),
    "Seosan": (36.7848, 126.4503), "Nonsan": (36.1872, 127.0986),
    "Dangjin": (36.8895, 126.6457),
    # 전라 주요 시
    "Jeonju": (35.8242, 127.1480), "Iksan": (35.9483, 126.9577),
    "Gunsan": (35.9678, 126.7368), "Jeongeup": (35.5697, 126.8559),
    "Namwon": (35.4163, 127.3905), "Gimje": (35.8033, 126.8809),
    "Mokpo": (34.8118, 126.3922), "Yeosu": (34.7604, 127.6622),
    "Suncheon": (34.9506, 127.4872), "Naju": (35.0157, 126.7106),
    "Gwangyang": (34.9407, 127.6957),
    # 경상 주요 시
    "Changwon": (35.2280, 128.6811), "Jinju": (35.1800, 128.1076),
    "Tongyeong": (34.8544, 128.4331), "Sacheon": (35.0035, 128.0644),
    "Gimhae": (35.2284, 128.8893), "Yangsan": (35.3349, 129.0376),
    "Geoje": (34.8806, 128.6212), "Miryang": (35.5036, 128.7466),
    "Pohang": (36.0190, 129.3435), "Gyeongju": (35.8562, 129.2247),
    "Gumi": (36.1196, 128.3445), "Andong": (36.5684, 128.7294),
    "Yeongju": (36.8056, 128.6240), "Gyeongsan": (35.8252, 128.7415),
    "Sangju": (36.4111, 128.1592), "Mungyeong": (36.5945, 128.1869),
    "Gimcheon": (36.1397, 128.1136),
    # 해외 주요 도시 — 미국/캐나다
    "New York": (40.7128, -74.0060), "Los Angeles": (34.0522, -118.2437),
    "Chicago": (41.8781, -87.6298), "San Francisco": (37.7749, -122.4194),
    "Seattle": (47.6062, -122.3321), "Houston": (29.7604, -95.3698),
    "Miami": (25.7617, -80.1918), "Boston": (42.3601, -71.0589),
    "Washington": (38.9072, -77.0369), "Las Vegas": (36.1699, -115.1398),
    "Dallas": (32.7767, -96.7970), "Philadelphia": (39.9526, -75.1652),
    "Atlanta": (33.7490, -84.3880), "Detroit": (42.3314, -83.0458),
    "Minneapolis": (44.9778, -93.2650), "Orlando": (28.5384, -81.3789),
    "San Diego": (32.7157, -117.1611), "Honolulu": (21.3099, -157.8581),
    "Anchorage": (61.2181, -149.9003),
    "Toronto": (43.6532, -79.3832), "Vancouver": (49.2827, -123.1207),
    "Montreal": (45.5017, -73.5673), "Ottawa": (45.4215, -75.6972),
    "Calgary": (51.0447, -114.0719),
    # 중남미
    "Mexico City": (19.4326, -99.1332), "Lima": (-12.0464, -77.0428),
    "Santiago": (-33.4489, -70.6693), "Bogota": (4.7110, -74.0721),
    "Caracas": (10.4806, -66.9036),
    "Sao Paulo": (-23.5505, -46.6333), "Rio de Janeiro": (-22.9068, -43.1729),
    "Buenos Aires": (-34.6037, -58.3816),
    # 유럽
    "London": (51.5074, -0.1278), "Paris": (48.8566, 2.3522),
    "Berlin": (52.5200, 13.4050), "Munich": (48.1351, 11.5820),
    "Frankfurt": (50.1109, 8.6821), "Hamburg": (53.5511, 9.9937),
    "Rome": (41.9028, 12.4964), "Milan": (45.4642, 9.1900),
    "Venice": (45.4408, 12.3155), "Florence": (43.7696, 11.2558),
    "Naples": (40.8518, 14.2681),
    "Madrid": (40.4168, -3.7038), "Barcelona": (41.3851, 2.1734),
    "Seville": (37.3891, -5.9845),
    "Amsterdam": (52.3676, 4.9041), "Rotterdam": (51.9244, 4.4777),
    "Brussels": (50.8503, 4.3517),
    "Vienna": (48.2082, 16.3738), "Zurich": (47.3769, 8.5417),
    "Geneva": (46.2044, 6.1432), "Bern": (46.9480, 7.4474),
    "Prague": (50.0755, 14.4378), "Budapest": (47.4979, 19.0402),
    "Warsaw": (52.2297, 21.0122),
    "Stockholm": (59.3293, 18.0686), "Oslo": (59.9139, 10.7522),
    "Copenhagen": (55.6761, 12.5683), "Helsinki": (60.1699, 24.9384),
    "Dublin": (53.3498, -6.2603), "Lisbon": (38.7223, -9.1393),
    "Athens": (37.9838, 23.7275),
    "Istanbul": (41.0082, 28.9784), "Ankara": (39.9334, 32.8597),
    "Moscow": (55.7558, 37.6173), "Saint Petersburg": (59.9311, 30.3609),
    # 아시아
    "Tokyo": (35.6762, 139.6503), "Osaka": (34.6937, 135.5023),
    "Kyoto": (35.0116, 135.7681), "Sapporo": (43.0618, 141.3545),
    "Fukuoka": (33.5904, 130.4017), "Nagoya": (35.1815, 136.9066),
    "Yokohama": (35.4437, 139.6380),
    "Beijing": (39.9042, 116.4074), "Shanghai": (31.2304, 121.4737),
    "Guangzhou": (23.1291, 113.2644), "Shenzhen": (22.5431, 114.0579),
    "Chengdu": (30.5728, 104.0668), "Chongqing": (29.4316, 106.9123),
    "Xian": (34.3416, 108.9398), "Tianjin": (39.0842, 117.2010),
    "Hong Kong": (22.3193, 114.1694), "Macau": (22.1987, 113.5439),
    "Taipei": (25.0330, 121.5654),
    "Singapore": (1.3521, 103.8198), "Kuala Lumpur": (3.1390, 101.6869),
    "Bangkok": (13.7563, 100.5018), "Chiang Mai": (18.7883, 98.9853),
    "Ho Chi Minh": (10.8231, 106.6297), "Hanoi": (21.0285, 105.8542),
    "Da Nang": (16.0544, 108.2022),
    "Jakarta": (-6.2088, 106.8456), "Denpasar": (-8.6705, 115.2126),
    "Manila": (14.5995, 120.9842), "Cebu": (10.3157, 123.8854),
    "Mumbai": (19.0760, 72.8777), "New Delhi": (28.6139, 77.2090),
    "Bangalore": (12.9716, 77.5946), "Kolkata": (22.5726, 88.3639),
    "Chennai": (13.0827, 80.2707),
    "Dubai": (25.2048, 55.2708), "Abu Dhabi": (24.4539, 54.3773),
    "Doha": (25.2854, 51.5310), "Riyadh": (24.7136, 46.6753),
    "Tehran": (35.6892, 51.3890), "Kuwait City": (29.3759, 47.9774),
    # 오세아니아
    "Sydney": (-33.8688, 151.2093), "Melbourne": (-37.8136, 144.9631),
    "Brisbane": (-27.4698, 153.0251), "Perth": (-31.9505, 115.8605),
    "Adelaide": (-34.9285, 138.6007), "Canberra": (-35.2809, 149.1300),
    "Auckland": (-36.8485, 174.7633), "Wellington": (-41.2865, 174.7762),
    # 아프리카
    "Cairo": (30.0444, 31.2357), "Cape Town": (-33.9249, 18.4241),
    "Johannesburg": (-26.2041, 28.0473), "Nairobi": (-1.2921, 36.8219),
    "Lagos": (6.5244, 3.3792), "Casablanca": (33.5731, -7.5898),
}


def _resolve_city_coords(city: str) -> tuple:
    """도시명 → (lat, lon). 내장 좌표표 → 영문 지오코딩 → 한글 지오코딩 → 서울 폴백."""
    raw_city = city.strip()
    eng_city = KOR_CITY_MAP.get(raw_city, raw_city)
    coords = CITY_COORDS.get(eng_city)

    # 1. 영문 도시명으로 지오코딩
    if not coords:
        try:
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={eng_city}&count=1&language=en"
            gr = requests.get(geo_url, timeout=15)
            gr.raise_for_status()
            results = gr.json().get("results", [])
            if results:
                coords = (results[0]["latitude"], results[0]["longitude"])
        except Exception:
            pass

    # 2. 한글 도시명으로 지오코딩 (KOR_CITY_MAP에 없는 경우 백업)
    if not coords and raw_city != eng_city:
        try:
            geo_url = f"https://geocoding-api.open-meteo.com/v1/search?name={raw_city}&count=1&language=ko"
            gr = requests.get(geo_url, timeout=15)
            gr.raise_for_status()
            results = gr.json().get("results", [])
            if results:
                coords = (results[0]["latitude"], results[0]["longitude"])
        except Exception:
            pass

    # 3. 그래도 좌표를 못 찾았으면 서울 좌표로 폴백 (마지막 안전망)
    return coords or (37.5665, 126.9780)


def _fetch_weather_open_meteo(city: str) -> Optional[dict]:
    """Fetch real-time weather from Open-Meteo (free, no API key).

    Retries once on transient network errors and converts wind speed
    from km/h (Open-Meteo default) to m/s for UI consistency.
    """
    lat, lon = _resolve_city_coords(city)
    url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
        f"&wind_speed_unit=ms"
        f"&timezone=auto"
    )
    # HF 등 데이터센터 IP는 기본 python-requests UA로 거부될 수 있어 브라우저 UA 부착.
    _OM_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    for _ in range(3):  # retry 2 → 3
        try:
            r = requests.get(url, timeout=15, headers=_OM_UA)  # 12 → 15
            r.raise_for_status()
            d = r.json()
            current = d.get("current", {})
            if not current or current.get("temperature_2m") is None:
                continue
            wmo_code = current.get("weather_code", 0)
            desc, icon = WMO_WEATHER_CODES.get(wmo_code, ("알 수 없음", "01d"))
            return {
                "city": city,
                "lat": lat,
                "lon": lon,
                "temp": round(float(current.get("temperature_2m", 0)), 1),
                "feels_like": round(float(current.get("apparent_temperature", 0)), 1),
                "humidity": int(current.get("relative_humidity_2m", 0) or 0),
                "desc": desc,
                "icon": icon,
                "wind_speed": round(float(current.get("wind_speed_10m", 0)), 1),
                "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
        except Exception:
            continue
    return None


def fetch_weather_series(city: str = "Seoul") -> dict:
    """기온 추이+예보 조회 — 성공은 30분 캐시, 실패(ok=False)는 캐시하지 않음.

    실패가 캐시에 고정되면 '날씨 그래프가 사라진 채 유지'되는 증상이 생기므로
    유튜브 수집과 같은 실패-비캐시 패턴을 적용한다 (기존 ttl=60 완화의 상위 호환)."""
    result = _fetch_weather_series_cached(city)
    if not (result and result.get("ok")):
        try:
            _fetch_weather_series_cached.clear()
        except Exception:
            pass
    return result or {"ok": False, "daily": [], "hourly": [], "today": "", "now": ""}


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_weather_series_cached(city: str = "Seoul") -> dict:
    """Open-Meteo 한 번 호출로 기온 추이(지난 7일) + 예보(7일) 시계열 조회.

    Returns:
      {"ok": bool,
       "daily": [{"Date","tmax","tmin","pop"}...],   # pop=강수확률(%) — 예보 구간만 값 존재
       "hourly": [{"Time","temp"}...],               # 1시간 간격, 과거 2일~예보 2일
       "today": "YYYY-MM-DD", "now": "YYYY-MM-DDTHH:00"}
    """
    lat, lon = _resolve_city_coords(city)
    url = (
        f"https://api.open-meteo.com/v1/forecast?"
        f"latitude={lat}&longitude={lon}"
        f"&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
        f"&hourly=temperature_2m"
        f"&past_days=7&forecast_days=8&timezone=auto"
    )
    _UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
           "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
    for _ in range(2):
        try:
            r = requests.get(url, timeout=5, headers=_UA)
            r.raise_for_status()
            d = r.json()
            dly = d.get("daily", {})
            dates = dly.get("time", [])
            if not dates:
                continue
            daily = []
            for i, ds in enumerate(dates):
                try:
                    daily.append({
                        "Date": ds,
                        "tmax": round(float(dly["temperature_2m_max"][i]), 1),
                        "tmin": round(float(dly["temperature_2m_min"][i]), 1),
                        "pop": dly.get("precipitation_probability_max", [None] * len(dates))[i],
                    })
                except (TypeError, ValueError, IndexError, KeyError):
                    continue
            hly = d.get("hourly", {})
            now = datetime.datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            now_hour = now.strftime("%Y-%m-%dT%H:00")
            hourly = []
            lo = (now - datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:00")
            hi = (now + datetime.timedelta(days=2)).strftime("%Y-%m-%dT%H:00")
            for t, v in zip(hly.get("time", []), hly.get("temperature_2m", [])):
                if v is None or not (lo <= t <= hi):
                    continue
                hourly.append({"Time": t, "temp": round(float(v), 1)})
            if daily:
                return {"ok": True, "daily": daily, "hourly": hourly,
                        "today": today_str, "now": now_hour}
        except Exception:
            continue
    return {"ok": False, "daily": [], "hourly": [], "today": "", "now": ""}


def _fetch_weather_wttr(city: str) -> Optional[dict]:
    """wttr.in 무키 날씨 폴백 — Open-Meteo 가 HF 데이터센터 IP에서 막힐 때 대체.

    다른 서비스라 차단 패턴이 달라 한쪽이 막혀도 다른 쪽이 응답할 수 있다.
    """
    raw_city = city.strip()
    eng_city = KOR_CITY_MAP.get(raw_city, raw_city)
    try:
        r = requests.get(
            f"https://wttr.in/{eng_city}?format=j1&lang=ko",
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36"},
            timeout=12,
        )
        r.raise_for_status()
        cc = (r.json().get("current_condition") or [{}])[0]
        if not cc or cc.get("temp_C") is None:
            return None
        desc = ""
        if cc.get("lang_ko"):
            desc = (cc["lang_ko"][0] or {}).get("value", "")
        if not desc and cc.get("weatherDesc"):
            desc = (cc["weatherDesc"][0] or {}).get("value", "")
        coords = CITY_COORDS.get(eng_city, (37.5665, 126.9780))
        return {
            "city": city,
            "lat": coords[0],
            "lon": coords[1],
            "temp": round(float(cc.get("temp_C", 0)), 1),
            "feels_like": round(float(cc.get("FeelsLikeC", cc.get("temp_C", 0))), 1),
            "humidity": int(cc.get("humidity", 0) or 0),
            "desc": desc or "현재 날씨",
            "icon": "01d",
            "wind_speed": round(float(cc.get("windspeedKmph", 0) or 0) / 3.6, 1),  # km/h → m/s
            "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    except Exception:
        return None


def _fetch_weather_local(city: str, api_key: Optional[str]) -> dict:
    # 1. Try OpenWeatherMap if API key provided
    if api_key:
        url = f"https://api.openweathermap.org/data/2.5/weather?q={city}&appid={api_key}&units=metric&lang=kr"
        try:
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            d = r.json()
            return {
                "city": city,
                "lat": d["coord"]["lat"],
                "lon": d["coord"]["lon"],
                "temp": d["main"]["temp"],
                "feels_like": d["main"]["feels_like"],
                "humidity": d["main"]["humidity"],
                "desc": d["weather"][0]["description"],
                "icon": d["weather"][0]["icon"],
                "wind_speed": d["wind"]["speed"],
                "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            }
        except Exception:
            pass

    # 2. Try Open-Meteo (free, no key)
    result = _fetch_weather_open_meteo(city)
    if result:
        return result

    # 2.5. wttr.in 무키 폴백 — Open-Meteo 가 HF에서 차단될 때 (다른 서비스라 차단 패턴 다름)
    result = _fetch_weather_wttr(city)
    if result:
        return result

    # 3. Final fallback — mock data
    eng_city = KOR_CITY_MAP.get(city.strip(), city.strip())
    mock_lat, mock_lon = CITY_COORDS.get(eng_city, (37.5665, 126.9780))

    return {
        "city": city, "lat": mock_lat, "lon": mock_lon, "temp": 0, "feels_like": 0, "humidity": 0,
        "desc": "데이터 없음", "icon": "01d", "wind_speed": 0,
        "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "_sample": True,
    }

NEWS_FEEDS = {
    "종합": "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko",
    "IT/과학": "https://news.google.com/rss/topics/CAAqIQgKIhtDQkFTRGdvSUwyMHZNRGRqTVhZU0FtdHZLQUFQAQ?hl=ko&gl=KR&ceid=KR:ko",
    "경제": "https://news.google.com/rss/topics/CAAqIggKIhxDQkFTRHdvSkwyMHZNR2RtY0RFU0FtdHZLQUFQAQ?hl=ko&gl=KR&ceid=KR:ko",
    "생활": "https://news.google.com/rss/topics/CAAqIggKIhxDQkFTRHdvSkwyMHZNREp0WTJvU0FtdHZLQUFQAQ?hl=ko&gl=KR&ceid=KR:ko",
}

def _fetch_news_local(category: str, limit: int) -> list[dict]:
    url = NEWS_FEEDS.get(category, NEWS_FEEDS["종합"])
    try:
        # User-Agent 헤더 추가 (HF Spaces에서 Google 차단 우회)
        _BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        feed = feedparser.parse(url, request_headers={"User-Agent": _BROWSER_UA})
        items = []
        for entry in feed.entries[:limit]:
            items.append({
                "title": entry.get("title", ""),
                "link": entry.get("link", ""),
                "source": entry.get("source", {}).get("title", ""),
                "published": entry.get("published", ""),
            })
        return items
    except Exception:
        return []

_TRAFFIC_QUERY = "고속도로 교통 도로 상황"
_TRAFFIC_STATUS_KEYWORDS = [
    ("원활", "원활", "green"), ("소통", "원활", "green"),
    ("서행", "서행", "orange"), ("혼잡", "혼잡", "orange"),
    ("지체", "지체", "orange"),
    ("정체", "정체", "red"), ("통제", "통제", "red"),
    ("사고", "사고", "red"),
]


def _classify_traffic(text: str) -> tuple[str, str]:
    """기사 본문/제목에서 교통 상태 키워드를 감지해 (status, color) 반환."""
    for kw, st_val, clr in _TRAFFIC_STATUS_KEYWORDS:
        if kw in text:
            return st_val, clr
    return "정보", "blue"


def _fetch_traffic_local() -> list[dict]:
    """실시간 교통 뉴스 수집. DDG news → Google News RSS 다단 폴백.

    실시간성을 위해 1일 → 1주 → RSS(7일) 순으로 시도하여 빈 결과를 피함.
    RSS는 Google News가 보통 최신순으로 보내주므로 묵은 기사 위험이 낮음.
    """
    items: list[dict] = []

    # ── DDG 시도 (1일 → 1주) ────────────────────────────────────────────
    def _try_ddg(timelimit: str) -> list:
        try:
            if not _DDGS:
                return []
            with _DDGS() as ddgs:
                return list(ddgs.news(
                    _TRAFFIC_QUERY,
                    region="kr-kr",
                    max_results=8,
                    timelimit=timelimit,
                ))
        except Exception:
            return []

    raw = _try_ddg("d")
    if len(raw) < 4:
        raw = raw + _try_ddg("w")

    for r in raw:
        title = _strip_html(r.get("title", ""))
        body = _strip_html(r.get("body", ""))
        if not title:
            continue
        status, color = _classify_traffic(title + " " + body)
        items.append({
            "title": title,
            "status": status,
            "color": color,
            "source": r.get("source", ""),
            "link": r.get("url", ""),
            "published": r.get("date", ""),
            "snippet": body[:120] if body else "",
        })

    # ── DDG가 비었거나 부족하면 Google News RSS 폴백 ─────────────────────
    if len(items) < 4:
        try:
            rss_results = _fetch_news_rss(_TRAFFIC_QUERY, limit=8, rss_when="7d")
            for r in rss_results:
                title = _strip_html(r.get("title", ""))
                if not title:
                    continue
                snippet = _strip_html(r.get("snippet", ""))
                status, color = _classify_traffic(title + " " + snippet)
                items.append({
                    "title": title,
                    "status": status,
                    "color": color,
                    "source": r.get("source", ""),
                    "link": r.get("link", ""),
                    "published": r.get("published", ""),
                    "snippet": snippet[:120],
                })
        except Exception:
            pass

    if not items:
        return []

    items = _deduplicate_news(items, title_key="title")
    items.sort(key=lambda v: v.get("published", "") or "", reverse=True)
    return items[:8]

# ── API Calls (Backend) and Public Functions ───────────────────────────────

@st.cache_data(ttl=900, show_spinner=False)
def _fetch_weather_cached(city: str, api_key: Optional[str]) -> dict:
    """캐시 가능한 실제 호출 — 실패 결과는 캐시되지 않도록 호출부에서 분기."""
    eng_city = KOR_CITY_MAP.get(city.strip(), city.strip())

    if IS_API_MODE:
        try:
            params = {"city": eng_city}
            if api_key:
                params["api_key"] = api_key
            r = requests.get(f"{API_BASE_URL}/data/weather", params=params, timeout=5)
            r.raise_for_status()
            return r.json()
        except Exception:
            pass  # Fallback to local on API failure
    return _fetch_weather_local(eng_city, api_key)


def fetch_weather(city: str = "Seoul", api_key: Optional[str] = None) -> dict:
    """Fetch weather data. Mock(_sample=True) 결과는 캐싱하지 않고 매 호출마다 재시도."""
    # HF Secrets 등에 OpenWeatherMap 키가 있으면 우선 사용(클라우드에서 Open-Meteo 차단 대비)
    if not api_key and OPENWEATHER_API_KEY:
        api_key = OPENWEATHER_API_KEY
    result = _fetch_weather_cached(city, api_key)
    if result.get("_sample"):
        # 캐시 무효화: 다음 호출에서 다시 시도하도록 캐시 비우기
        try:
            _fetch_weather_cached.clear()
        except Exception:
            pass
        # 즉시 한 번 더 직접 시도 (캐시 우회) — Open-Meteo → wttr.in 순
        eng_city = KOR_CITY_MAP.get(city.strip(), city.strip())
        retry = _fetch_weather_open_meteo(eng_city) or _fetch_weather_wttr(eng_city)
        if retry:
            return retry
    return result

_NEWS_CAT_QUERY = {
    "종합": "오늘 주요뉴스 시사 사회 정치",
    "IT/과학": "IT 과학 기술 AI 반도체 뉴스",
    "경제": "경제 금융 증시 환율 뉴스",
    "생활": "생활 사회 날씨 건강 뉴스",
}

@st.cache_data(ttl=1800, show_spinner=False)
def fetch_news(category: str = "종합", limit: int = 10) -> list[dict]:
    """Fetch news: DDG + Google RSS 병합 (부족하면 보충)."""
    if IS_API_MODE:
        try:
            r = requests.get(f"{API_BASE_URL}/data/news", params={"category": category, "limit": limit}, timeout=5)
            r.raise_for_status()
            news = r.json().get("news", [])
            if news:
                return _deduplicate_news(news)
        except Exception:
            pass

    query = _NEWS_CAT_QUERY.get(category, "오늘 주요 뉴스")
    result = []

    # 1순위: DDG 뉴스
    result = _fetch_news_ddg(query, limit=limit, timelimit="d")

    # 부족하면 1주일로 재시도
    if len(result) < limit:
        more = _fetch_news_ddg(query, limit=limit, timelimit="w")
        result = _deduplicate_news(result + more)

    # 2순위: Google News RSS 보충
    if len(result) < limit:
        rss = _fetch_news_local(category, limit)
        result = _deduplicate_news(result + rss)

    # 3순위: Google RSS 검색 보충
    if len(result) < limit:
        rss2 = _fetch_news_rss(query, limit=limit)
        result = _deduplicate_news(result + rss2)

    return result[:limit]

@st.cache_data(ttl=600, show_spinner=False)
def fetch_traffic_status() -> list[dict]:
    """Fetch traffic data from API or fallback to local execution."""
    if IS_API_MODE:
        try:
            r = requests.get(f"{API_BASE_URL}/data/traffic", timeout=5)
            r.raise_for_status()
            return r.json().get("traffic", [])
        except Exception:
            pass
    return _fetch_traffic_local()

def _strip_html(text: str) -> str:
    """Remove HTML tags and decode entities from text."""
    if not text:
        return ""
    from html import unescape
    clean = re.sub(r"<[^>]+>", " ", text)
    clean = unescape(clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean


def _is_similar(text1: str, text2: str, threshold: float = 0.6) -> bool:
    """Check if two texts are too similar by word overlap."""
    if not text1 or not text2:
        return False
    w1 = set(re.sub(r"[^\w\s]", "", text1).split())
    w2 = set(re.sub(r"[^\w\s]", "", text2).split())
    if not w1 or not w2:
        return False
    overlap = len(w1 & w2)
    return overlap / min(len(w1), len(w2)) >= threshold


def _fetch_news_ddg(query: str, limit: int = 10, timelimit: str = "w") -> list[dict]:
    """Fetch news via DuckDuckGo — provides real article snippets.

    Args:
        timelimit: "d" (1일), "w" (1주), "m" (1개월)
    """
    try:
        if not _DDGS:
            return []
        with _DDGS() as ddgs:
            results = list(ddgs.news(query, region="kr-kr", timelimit=timelimit, max_results=limit))
        items = []
        for r in results:
            title = _strip_html(r.get("title", ""))
            body = _strip_html(r.get("body", ""))
            # Ensure snippet is genuinely different from title
            if body and not _is_similar(body, title):
                snippet = body[:200]
            else:
                snippet = ""
            items.append({
                "title": title,
                "link": r.get("url", r.get("link", "")),
                "source": r.get("source", ""),
                "published": r.get("date", ""),
                "snippet": snippet,
            })
        return items
    except Exception:
        return []


def _fetch_news_rss(query: str, limit: int = 10, rss_when: str = "7d") -> list[dict]:
    """Fallback: search news via Google News RSS."""
    import urllib.parse
    encoded = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded}+when:{rss_when}&hl=ko&gl=KR&ceid=KR:ko"
    try:
        _BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        feed = feedparser.parse(url, request_headers={"User-Agent": _BROWSER_UA})
        items = []
        for entry in feed.entries[:limit]:
            raw_title = _strip_html(entry.get("title", ""))
            raw_summary = _strip_html(entry.get("summary", "") or "")[:200]
            # Google News RSS summary often equals title — word-overlap check
            if raw_summary and not _is_similar(raw_summary, raw_title):
                snippet = raw_summary
            else:
                snippet = ""
            if snippet.startswith("http") or len(snippet) < 10:
                snippet = ""
            items.append({
                "title": raw_title,
                "link": entry.get("link", ""),
                "source": entry.get("source", {}).get("title", ""),
                "published": entry.get("published", ""),
                "snippet": snippet,
            })
        return items
    except Exception:
        return []


def _fetch_news_naver(query: str, limit: int = 10) -> list[dict]:
    """Naver 검색 API 뉴스. 키(HAS_NAVER) 있을 때만 동작 — 없으면 즉시 [].

    클라우드(HF)에서 DDG/Google RSS 와 달리 레이트리밋이 없어 모든 카테고리가
    안정적으로 로드된다. 발급: https://developers.naver.com/apps/ (무료 일 25,000건).
    """
    if not HAS_NAVER:
        return []
    try:
        r = requests.get(
            "https://openapi.naver.com/v1/search/news.json",
            headers={
                "X-Naver-Client-Id": NAVER_CLIENT_ID,
                "X-Naver-Client-Secret": NAVER_CLIENT_SECRET,
            },
            params={"query": query, "display": min(max(limit, 1), 100), "sort": "date"},
            timeout=8,
        )
        r.raise_for_status()
        items = []
        for it in r.json().get("items", []):
            title = _strip_html(it.get("title", ""))
            desc = _strip_html(it.get("description", "") or "")[:200]
            snippet = desc if (desc and not _is_similar(desc, title)) else ""
            items.append({
                "title": title,
                "link": it.get("originallink") or it.get("link", ""),
                "source": "",
                "published": it.get("pubDate", ""),
                "snippet": snippet,
            })
        return items
    except Exception:
        return []


def _fetch_web_ddg(query: str, limit: int = 10, timelimit: str | None = None) -> list[dict]:
    """Fetch web results via DuckDuckGo — provides real snippets.

    Args:
        timelimit: DDG 시간 필터. "d"(1일), "w"(1주), "m"(1개월), "y"(1년). None이면 무필터.
    """
    try:
        if not _DDGS:
            return []
        with _DDGS() as ddgs:
            _kwargs = {"region": "kr-kr", "max_results": limit}
            if timelimit:
                _kwargs["timelimit"] = timelimit
            results = list(ddgs.text(query, **_kwargs))
        items = []
        for r in results:
            title = _strip_html(r.get("title", ""))
            body = _strip_html(r.get("body", ""))
            if body and not _is_similar(body, title):
                snippet = body[:200]
            else:
                snippet = ""
            items.append({
                "title": title,
                "link": r.get("href", r.get("link", "")),
                "source": "",
                "snippet": snippet,
            })
        return items
    except Exception:
        return []


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_web_search(query: str, limit: int = 10, timelimit: str = "w", sort_by_date: bool = True) -> list[dict]:
    """Fetch web search results. DuckDuckGo first, then RSS fallback.

    Args:
        timelimit: "d"(1일), "w"(1주), "m"(1개월), "3m"(3개월), "6m"(6개월), "y"(1년).
                   기본 "w" — 최신 이슈 우선 노출. DDG는 d/w/m/y만 지원하므로 3m/6m은 m으로 매핑.
        sort_by_date: published 필드 기준 내림차순 정렬. 기본 True.
    """
    _ddg_tl_map = {"d": "d", "w": "w", "m": "m", "3m": "m", "6m": "m", "y": "y"}
    _rss_when_map = {"d": "1d", "w": "7d", "m": "30d", "3m": "90d", "6m": "180d", "y": "365d"}
    _ddg_tl = _ddg_tl_map.get(timelimit, "w")
    _rss_when = _rss_when_map.get(timelimit, "7d")
    results = []
    if IS_API_MODE:
        try:
            r = requests.get(f"{API_BASE_URL}/data/search/web", params={"query": query, "limit": limit}, timeout=5)
            r.raise_for_status()
            results = r.json().get("results", [])
        except Exception:
            pass
    if not results:
        results = _fetch_news_naver(query, limit=limit)   # 키 있으면 최우선(레이트리밋 없음)
    _used_ddg = False
    if not results:
        results = _fetch_web_ddg(query, limit=limit, timelimit=_ddg_tl)
        _used_ddg = bool(results)
    if not results:
        results = _fetch_news_rss(query, limit=limit, rss_when=_rss_when)
    # DDG가 일부만 반환했을 때만 시간창 확장(w→m)으로 보충 — DDG 빈 결과면 재호출도
    # 레이트리밋만 늘리므로 생략(HF 요청 수 절감).
    if _used_ddg and len(results) < limit and timelimit == "w":
        _more_ddg = _fetch_web_ddg(query, limit=limit, timelimit="m")
        results = _deduplicate_news(results + _more_ddg, title_key="title")
    domain = _detect_domain(query)
    results = _filter_by_domain(results, domain, title_key="title")
    results = _deduplicate_news(results, title_key="title")
    if sort_by_date:
        results.sort(key=lambda v: v.get("published", "") or "", reverse=True)
    return results

@st.cache_data(ttl=300, show_spinner=False)
def fetch_exchange_rates() -> dict:
    """Fetch real-time exchange rates from open.er-api.com (free, no key)."""
    try:
        r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=8)
        r.raise_for_status()
        data = r.json()
        return {
            "rates": data.get("rates", {}),
            "updated": data.get("time_last_update_utc", ""),
            "ok": True,
        }
    except Exception as e:
        return {"rates": {}, "updated": str(e), "ok": False}


_FX_PERIOD_DAYS = {"5d": 7, "1mo": 35, "3mo": 95, "6mo": 185, "1y": 370}


def _fx_period_to_days(period: str) -> int:
    """환율 기간 코드 → Frankfurter 조회용 시작일 오프셋(달력일).
    주말·공휴일 갭을 감안해 여유를 둔다."""
    return _FX_PERIOD_DAYS.get(period, 35)


def _parse_frankfurter_timeseries(payload: dict, symbols) -> dict:
    """Frankfurter 시계열 응답 → {code: [{"Date","Close"}...]} (날짜 오름차순, Close>0만).

    payload 예: {"base":"USD","rates":{"2026-06-25":{"KRW":1542.92,...}, ...}}
    """
    rates = (payload or {}).get("rates", {}) or {}
    history: dict = {code: [] for code in symbols}
    for date_str in sorted(rates.keys()):
        day = rates.get(date_str) or {}
        for code in symbols:
            val = day.get(code)
            if val is None:
                continue
            try:
                close = round(float(val), 4)
            except (TypeError, ValueError):
                continue
            if close > 0:
                history[code].append({"Date": date_str, "Close": close})
    return history


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_fx_history(symbols: tuple = ("KRW", "EUR", "JPY", "CNY"),
                     period: str = "1mo") -> dict:
    """Frankfurter(ECB)로 USD 기준 환율 히스토리 조회.

    Returns: {"ok": bool, "history": {code: [{"Date","Close"}...]}, "updated": str}
    실패 시 {"ok": False, "history": {}}.
    """
    try:
        end = datetime.date.today()
        start = end - datetime.timedelta(days=_fx_period_to_days(period))
        sym_csv = ",".join(symbols)
        url = (
            f"https://api.frankfurter.dev/v1/{start.isoformat()}..{end.isoformat()}"
            f"?base=USD&symbols={sym_csv}"
        )
        _UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
               "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}
        r = requests.get(url, headers=_UA, timeout=10)
        r.raise_for_status()
        payload = r.json()
        history = _parse_frankfurter_timeseries(payload, symbols)
        if not any(history.values()):
            return {"ok": False, "history": {}}
        return {
            "ok": True,
            "history": history,
            "updated": payload.get("end_date", end.isoformat()),
        }
    except Exception:
        return {"ok": False, "history": {}}


def _kr_period_to_range(period: str) -> str:
    """yfinance period → 네이버 차트 range 변환."""
    return {"5d": "1W", "1mo": "1M", "3mo": "3M", "6mo": "6M", "1y": "1Y"}.get(period, "1M")


@st.cache_data(ttl=600, show_spinner=False)
def fetch_kr_index(code: str = "KOSPI", period: str = "1mo") -> dict:
    """네이버 금융 API로 한국 지수(KOSPI/KOSDAQ) 실시간 + 히스토리 데이터 조회."""
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        # 1) 현재가 조회
        url = f"https://m.stock.naver.com/api/index/{code}/basic"
        r = requests.get(url, headers=headers, timeout=8)
        r.raise_for_status()
        d = r.json()
        price = float(d.get("closePrice", "0").replace(",", ""))
        change = float(d.get("compareToPreviousClosePrice", "0").replace(",", ""))
        change_pct = float(d.get("fluctuationsRatio", "0").replace(",", ""))

        # 2) 히스토리 차트 데이터 조회
        history = []
        high_val, low_val = price, price
        try:
            period_days = {"5d": 5, "1mo": 22, "3mo": 66, "6mo": 132, "1y": 252}.get(period, 22)
            chart_url = f"https://m.stock.naver.com/api/index/{code}/price?pageSize={period_days}&page=1"
            cr = requests.get(chart_url, headers=headers, timeout=8)
            cr.raise_for_status()
            chart_data = cr.json()
            # 네이버 price API: list of {localTradedAt, closePrice, ...}
            if isinstance(chart_data, list):
                price_list = chart_data
            else:
                price_list = chart_data.get("priceInfos", chart_data.get("prices", []))

            price_list = price_list[:period_days]

            for item in reversed(price_list):
                close_str = item.get("closePrice", "0")
                close_val = float(str(close_str).replace(",", ""))
                date_str = item.get("localTradedAt", "")
                if not (date_str and len(date_str) >= 10):
                    continue            # 날짜 없는 레코드는 건너뜀(차트 파싱 오류 방지)
                date_fmt = date_str[:10]   # YYYY-MM-DD (연도 포함 — 트레일링 구간 정렬 보장)
                if close_val > 0:
                    history.append({"Date": date_fmt, "Close": round(close_val, 2), "Volume": 0})

            if history:
                closes = [h["Close"] for h in history]
                high_val = max(closes)
                low_val = min(closes)
        except Exception:
            pass

        # 네이버 차트는 pageSize 한도로 3mo+(66·132·252)에서 빈 응답 → yfinance로 히스토리 폴백
        _pdays = {"5d": 5, "1mo": 22, "3mo": 66, "6mo": 132, "1y": 252}.get(period, 22)
        if _yf and len(history) < max(5, int(_pdays * 0.5)):
            try:
                _yf_code = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11"}.get(code)
                if _yf_code:
                    _yh = _yf.Ticker(_yf_code).history(period=period)
                    _yrecs = []
                    for _dt, _row in _yh.iterrows():
                        _cv = float(_row["Close"])
                        if _cv == _cv and _cv > 0:          # NaN 제외
                            _vol = _row.get("Volume", 0)
                            _yrecs.append({
                                "Date": _dt.strftime("%Y-%m-%d"),
                                "Close": round(_cv, 2),
                                "Volume": int(_vol) if _vol == _vol else 0,
                            })
                    if len(_yrecs) > len(history):
                        history = _yrecs
                        _c = [h["Close"] for h in history]
                        high_val, low_val = max(_c), min(_c)
            except Exception:
                pass

        return {
            "name": code, "symbol": code,
            "price": round(price, 2),
            "change": round(change, 2),
            "change_pct": round(change_pct, 2),
            "high": round(high_val, 2), "low": round(low_val, 2), "volume": 0,
            "history": history, "ok": True,
            "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        }
    except Exception:
        # 네이버 API 일시 장애 시 yfinance 지수 심볼로 전체 폴백 (현재가+히스토리)
        _yf_code = {"KOSPI": "^KS11", "KOSDAQ": "^KQ11"}.get(code)
        if _yf_code:
            fb = fetch_stock_data(_yf_code, period=period)
            if fb and fb.get("ok"):
                return {**fb, "name": code, "symbol": code}
        return {"symbol": code, "ok": False}


@st.cache_data(ttl=300, show_spinner=False)
def fetch_stock_data(symbol: str, period: str = "5d") -> dict:
    """Fetch stock/index data via yfinance (free, no key).
    Returns: {name, symbol, price, change, change_pct, history, ok}
    """
    import math
    if not _yf:
        return {"symbol": symbol, "ok": False, "error": "yfinance not installed"}
    for attempt in range(2):
        try:
            ticker = _yf.Ticker(symbol)
            hist = ticker.history(period=period)
            # NaN 행 완전 제거 (Close 기준)
            if "Close" in hist.columns:
                hist = hist[hist["Close"].notna() & hist["Close"].apply(lambda x: not math.isnan(x) if isinstance(x, float) else True)]
            # NaN 잔여 컬럼도 정리
            for col in ["High", "Low", "Volume"]:
                if col in hist.columns:
                    hist[col] = hist[col].fillna(0)
            if hist.empty:
                if attempt == 0:
                    continue
                return {"symbol": symbol, "ok": False}
            last_close = float(hist["Close"].iloc[-1])
            if math.isnan(last_close):
                if attempt == 0:
                    continue
                return {"symbol": symbol, "ok": False}
            prev_close = float(hist["Close"].iloc[-2]) if len(hist) >= 2 else last_close
            if math.isnan(prev_close):
                prev_close = last_close
            change = last_close - prev_close
            change_pct = (change / prev_close * 100) if prev_close else 0
            hist_records = []
            for dt, row in hist.iterrows():
                vol = row.get("Volume", 0)
                hist_records.append({
                    "Date": dt.strftime("%Y-%m-%d"),
                    "Close": round(float(row["Close"]), 2),
                    "Volume": int(vol) if vol else 0,
                })
            high_val = round(float(hist["High"].max()), 2) if "High" in hist.columns and not hist["High"].isna().all() else last_close
            low_val = round(float(hist["Low"].min()), 2) if "Low" in hist.columns and not hist["Low"].isna().all() else last_close
            last_vol = hist["Volume"].iloc[-1] if "Volume" in hist.columns else 0
            return {
                "name": symbol,
                "symbol": symbol,
                "price": round(last_close, 2),
                "prev_close": round(prev_close, 2),
                "change": round(change, 2),
                "change_pct": round(change_pct, 2),
                "high": high_val,
                "low": low_val,
                "volume": int(last_vol) if last_vol else 0,
                "history": hist_records,
                "updated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "ok": True,
            }
        except Exception as e:
            if attempt == 0:
                continue  # sleep 제거 — 즉시 재시도
            return {"symbol": symbol, "ok": False, "error": str(e)}
    return {"symbol": symbol, "ok": False}


@st.cache_data(ttl=21600, show_spinner=False)
def fetch_stock_data_long(symbol: str, period: str = "1y") -> dict:
    """[주석] 장기 추이(1y 등) 차트 분석용 전용 수집기.
    일별 종가는 하루에 한 번만 갱신되므로 6시간(21600초) 장기 캐싱하여
    야후 파이낸스 측의 IP 임시 차단을 완벽하게 봉쇄하고 로딩 스피드를 극대화합니다.
    """
    return fetch_stock_data(symbol, period=period)


def period_points_for_query(query: str):
    """검색어의 기간 의도 → (yfinance period, 표본 점 수, 장기라벨 여부).
    예) '1년 추세'→('1y',12,True), '3개월'→('3mo',10,False), 기본→('1mo',8,False)."""
    import re as _re
    q = query or ""
    m = _re.search(r"(\d+)\s*(년|개월|분기|주|일)", q)
    if m:
        num, unit = int(m.group(1)), m.group(2)
        if unit == "년":
            return ("1y", 12, True)
        if unit == "개월":
            if num >= 6:
                return ("6mo", 12, True)
            if num >= 3:
                return ("3mo", 10, False)
            return ("1mo", 10, False)
        if unit == "분기":
            return ("3mo", 10, False)
        if unit in ("주", "일"):
            return ("5d", 7, False)
    if any(k in q for k in ("연간", "장기", "1년", "올해", "연중")):
        return ("1y", 12, True)
    if "반기" in q or "6개월" in q:
        return ("6mo", 12, True)
    if "분기" in q:
        return ("3mo", 10, False)
    if "월간" in q:
        return ("1mo", 10, False)
    if "주간" in q:
        return ("5d", 7, False)
    return ("1mo", 8, False)  # 기본: 최근 1개월(7일보다 정보량↑)


def build_trend_for_query(query: str, symbol: str = "069500.KS"):
    """검색어 기간 의도에 맞춰 실데이터 트렌드 시계열 생성 → (dates, values, period_label).
    장기(1y·6mo)는 'YY-MM', 단기는 'MM-DD' 라벨. 데이터 표본을 n개로 균등 샘플링."""
    import pandas as _pd
    period, n, long_fmt = period_points_for_query(query)
    d = fetch_stock_data(symbol, period=period)
    hist = (d.get("history") or []) if isinstance(d, dict) else []
    pairs = [(h.get("Date", ""), h.get("Close")) for h in hist if h.get("Close") is not None]
    if not pairs:
        dates = _pd.date_range(end=datetime.datetime.today(), periods=n).strftime("%m-%d").tolist()
        return dates, [0] * n, period
    if len(pairs) > n:
        idx = sorted(set(round(i * (len(pairs) - 1) / (n - 1)) for i in range(n)))
        pairs = [pairs[i] for i in idx]
    dates, values = [], []
    for dt_str, close in pairs:
        if long_fmt and len(dt_str) >= 7:
            dates.append(dt_str[2:7])   # YY-MM
        elif len(dt_str) >= 10:
            dates.append(dt_str[5:10])  # MM-DD
        else:
            dates.append(dt_str)
        values.append(close)
    return dates, values, period


# ── YouTube 검색: Data API → 검색 페이지 → 채널 RSS → DDG ────────────────
import json as _json
import time as _yt_time
from contextvars import ContextVar, copy_context
from uuid import uuid4
from streamlit.logger import get_logger as _get_logger

_YT_LOG = _get_logger(__name__)
_YT_RUN_ID = ContextVar("youtube_collection_run_id", default=None)


def _yt_log(stage, error, started, *, status=None, count=0, api_reason=None, rss_counts=None, run_id=None):
    # 외부 응답 및 예외 원문에는 쿼리나 인증 정보가 포함될 수 있다.
    fields = []
    if run_id := run_id or _YT_RUN_ID.get():
        fields.append(f"run_id={run_id}")
    if api_reason is not None:
        fields.append(f"api_reason={api_reason}")
    if rss_counts is not None:
        parsed, considered, title_matched = rss_counts
        fields.append(f"rss_parsed={parsed} rss_considered={considered} rss_title_matched={title_matched}")
    _YT_LOG.info(
        "video_collection stage=%s error=%s http_status=%s elapsed_ms=%.0f count=%d%s",
        stage, error, status, (_yt_time.monotonic() - started) * 1000, count,
        " " + " ".join(fields) if fields else "",
    )


def _yt_parse_item(vid_id: str, title: str, uploader: str, pub_str: str,
                   view_count, duration_str: str, desc: str) -> dict:
    """Build a standard video dict."""
    return {
        "title": title,
        "url": f"https://www.youtube.com/watch?v={vid_id}",
        "embed_url": f"https://www.youtube.com/embed/{vid_id}",
        "thumbnail": f"https://img.youtube.com/vi/{vid_id}/mqdefault.jpg",
        "vid_id": vid_id,
        "duration": duration_str,
        "uploader": uploader,
        "published": pub_str,
        "view_count": str(view_count) if view_count else "",
        "description": desc[:200] if desc else "",
    }


def _yt_search_scrape(query: str, limit: int, sort_by_date: bool = False) -> list[dict]:
    """Search YouTube by scraping search page — same results as browser.

    Args:
        sort_by_date: True → sort by upload date (sp=CAI%3D)
    """
    import urllib.parse
    started = _yt_time.monotonic()
    # sp=CAI%3D means sort by upload date on YouTube
    sp = "&sp=CAI%3D" if sort_by_date else ""
    youtube_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(query)}{sp}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    try:
        resp = requests.get(youtube_url, headers=headers, timeout=10)
    except requests.Timeout:
        _yt_log("html_http", "request_timeout", started)
        return []
    except requests.RequestException:
        _yt_log("html_http", "request_error", started)
        return []
    if resp.status_code != 200:
        _yt_log("html_http", "http_error", started, status=resp.status_code)
        return []

    # ytInitialData JSON 추출
    text = resp.text
    items = []

    # 방법1: var ytInitialData = {...};
    match = re.search(r'var\s+ytInitialData\s*=\s*(\{.+?\});\s*</script>', text, re.DOTALL)
    if not match:
        # 방법2: window["ytInitialData"] = {...};
        match = re.search(r'window\["ytInitialData"\]\s*=\s*(\{.+?\});\s*</script>', text, re.DOTALL)
    if not match:
        _yt_log("html_http", "missing_marker", started, status=resp.status_code)
        return []

    try:
        data = _json.loads(match.group(1))
    except _json.JSONDecodeError:
        _yt_log("html_http", "invalid_json", started, status=resp.status_code)
        return []

    # JSON 구조 탐색: 검색 결과 videoRenderer 추출
    try:
        contents = (data.get("contents", {})
                    .get("twoColumnSearchResultsRenderer", {})
                    .get("primaryContents", {})
                    .get("sectionListRenderer", {})
                    .get("contents"))
    except AttributeError:
        contents = None
    if not isinstance(contents, list):
        _yt_log("html_http", "unexpected_payload", started, status=resp.status_code)
        return []

    for section in contents:
        item_section = section.get("itemSectionRenderer", {})
        for item in item_section.get("contents", []):
            vr = item.get("videoRenderer")
            if not vr:
                continue
            vid_id = vr.get("videoId", "")
            if not vid_id:
                continue
            # 제목
            title = ""
            title_runs = vr.get("title", {}).get("runs", [])
            if title_runs:
                title = title_runs[0].get("text", "")
            # 업로더
            uploader = ""
            ch_runs = vr.get("ownerText", {}).get("runs", [])
            if ch_runs:
                uploader = ch_runs[0].get("text", "")
            # 게시일 (상대적: "13일 전", "1개월 전" 등)
            pub_text = vr.get("publishedTimeText", {}).get("simpleText", "")
            pub_str = _yt_relative_to_date(pub_text)
            # 조회수
            vc_text = vr.get("viewCountText", {}).get("simpleText", "")
            vc = re.sub(r"[^\d]", "", vc_text)
            # 길이
            dur_text = vr.get("lengthText", {}).get("simpleText", "")
            # 설명
            desc_parts = vr.get("detailedMetadataSnippets", [{}])
            desc = ""
            if desc_parts:
                snippet_runs = desc_parts[0].get("snippetText", {}).get("runs", [])
                desc = "".join(r.get("text", "") for r in snippet_runs)

            items.append(_yt_parse_item(vid_id, title, uploader, pub_str, vc, dur_text, desc))
            if len(items) >= limit:
                break
        if len(items) >= limit:
            break

    _yt_log("html_http", "none" if items else "empty", started,
            status=resp.status_code, count=len(items))
    return items


def _yt_relative_to_date(text: str) -> str:
    """Convert YouTube relative time ('13일 전', '1개월 전') to ISO date string."""
    if not text:
        return ""
    now = datetime.datetime.now()
    try:
        # 숫자 추출
        nums = re.findall(r"\d+", text)
        n = int(nums[0]) if nums else 0
        if "초" in text or "second" in text:
            dt = now - datetime.timedelta(seconds=n)
        elif "분" in text or "minute" in text:
            dt = now - datetime.timedelta(minutes=n)
        elif "시간" in text or "hour" in text:
            dt = now - datetime.timedelta(hours=n)
        elif "일" in text or "day" in text:
            dt = now - datetime.timedelta(days=n)
        elif "주" in text or "week" in text:
            dt = now - datetime.timedelta(weeks=n)
        elif "개월" in text or "month" in text:
            dt = now - datetime.timedelta(days=n * 30)
        elif "년" in text or "year" in text:
            dt = now - datetime.timedelta(days=n * 365)
        else:
            return ""
        return dt.strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ""


def _yt_extract_video_id(url: str) -> str:
    """YouTube 직접 URL 또는 Google News 리다이렉트 URL에서 영상 ID를 추출한다."""
    if not url:
        return ""
    import base64
    import urllib.parse

    candidates = [url]
    # Google News RSS articles 토큰(구형 CBMi...)에 원본 URL이 Base64로 포함된 경우 디코딩 시도
    gnews_match = re.search(r"news\.google\.com/(?:rss/)?articles/([A-Za-z0-9_-]+)", url)
    if gnews_match:
        token = gnews_match.group(1)
        try:
            padded = token + "=" * (-len(token) % 4)
            decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("latin-1", errors="ignore")
            embedded = re.findall(
                r"https?://(?:www\.|m\.)?(?:youtube\.com/[A-Za-z0-9_./?=&%-]+|youtu\.be/[A-Za-z0-9_./?=&%-]+)",
                decoded,
            )
            candidates.extend(embedded)
        except Exception:
            pass

    for raw in candidates:
        try:
            parsed = urllib.parse.urlparse(raw)
        except Exception:
            continue
        host = (parsed.netloc or "").lower()
        path = parsed.path or ""
        if "youtu.be" in host:
            seg = path.lstrip("/").split("/")[0]
            if seg and re.fullmatch(r"[A-Za-z0-9_-]{6,}", seg):
                return seg
        if "youtube.com" in host:
            qs = urllib.parse.parse_qs(parsed.query)
            v_vals = qs.get("v")
            if v_vals and re.fullmatch(r"[A-Za-z0-9_-]{6,}", v_vals[0]):
                return v_vals[0]
            m = re.match(r"^/(?:shorts|live|embed)/([A-Za-z0-9_-]{6,})", path)
            if m:
                return m.group(1)
        # 쿼리 파라미터·본문 내 watch?v= / youtu.be/ 패턴 폴백
        m = re.search(r"(?:watch\?[^#\s]*?v=|youtu\.be/|youtube\.com/(?:shorts|live|embed)/)([A-Za-z0-9_-]{6,})", raw)
        if m:
            return m.group(1)
    return ""


def _yt_parse_published(pub_raw: str) -> str:
    """RFC822·ISO 등 다양한 게시시각 문자열을 ISO 포맷(YYYY-MM-DDTHH:MM:SS)으로 정규화한다."""
    if not pub_raw:
        return ""
    try:
        from dateutil import parser as _dp
        return _dp.parse(pub_raw).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return str(pub_raw).strip()[:19]


def _yt_rss_channels(query: str) -> list[tuple[str, str]]:
    # HTTP 200 검증 완료된 공식 유튜브 RSS 채널만 유지(영구 404 SBS·JTBC 제거 및 교체)
    _YT_CHANNELS = {
        "뉴스": [
            ("UCcQTRi69dsVYHN3exePtZ1A", "KBS News"),
            ("UCF4Wxdo3inmxP-Y59wXDsFw", "MBC News"),
            ("UChlgI3UHCOnwUGzWzbJ3H5w", "YTN"),
            ("UCG9aFJTZ-lMCHAiO1KJsirg", "MBN News"),
            ("UCWlV3Lz_55UaX4JsMj-z__Q", "뉴스TVCHOSUN"),
        ],
        "날씨": [
            ("UCcQTRi69dsVYHN3exePtZ1A", "KBS News"),
            ("UCF4Wxdo3inmxP-Y59wXDsFw", "MBC News"),
            ("UChlgI3UHCOnwUGzWzbJ3H5w", "YTN"),
            ("UCG9aFJTZ-lMCHAiO1KJsirg", "MBN News"),
        ],
        "경제": [
            ("UCF8AeLlUbEpKju6v1H6p8Eg", "한국경제TV"),
            ("UClErHbdZKUnD1NyIUeQWvuQ", "머니투데이방송"),
            ("UC8Sv6O3Ux8ePVqorx8aOBMg", "이데일리TV"),
            ("UChlgI3UHCOnwUGzWzbJ3H5w", "YTN"),
        ],
    }
    _CHANNEL_KEYWORDS = {
        "날씨": "날씨", "기상": "날씨", "예보": "날씨", "일기예보": "날씨",
        "뉴스": "뉴스", "시사": "뉴스", "속보": "뉴스", "이슈": "뉴스",
        "경제": "경제", "주식": "경제", "금융": "경제", "환율": "경제",
        "금리": "경제", "유가": "경제", "부동산": "경제", "관세": "경제",
    }

    matched_channels = {}
    query_lower = query.lower()
    for kw, cat in _CHANNEL_KEYWORDS.items():
        if kw in query_lower:
            for ch in _YT_CHANNELS.get(cat, []):
                matched_channels[ch] = None
    return list(matched_channels)


def _yt_rss_match_score(title: str, query_tokens: set[str]) -> int:
    """검색어 토큰의 제목 부분일치 개수를 점수로 계산한다(복합어 탈락 방지)."""
    if not title or not query_tokens:
        return 0
    title_lower = title.lower()
    return sum(1 for tok in query_tokens if tok in title_lower)


def _yt_search_rss(query: str, limit: int, *, deadline: float | None = None,
                   channels: list[tuple[str, str]] | None = None) -> list[dict]:
    """검색어와 일치하는 기존 채널의 공식 RSS에서 영상을 수집한다."""
    matched_channels = _yt_rss_channels(query) if channels is None else channels
    if deadline is None:
        deadline = _yt_time.monotonic() + _YT_BUDGET_WARM_SEC
    scored_items: list[tuple[int, str, dict]] = []
    # 한글·영문/숫자 2자 이상 토큰 추출(완전일치 대신 부분일치 점수화)
    query_tokens = {tok.lower() for tok in re.findall(r"[가-힣]{2,}|[A-Za-z0-9]{2,}", query)}
    for index, (channel_id, channel_name) in enumerate(matched_channels):
        started = _yt_time.monotonic()
        remaining = deadline - started
        if remaining <= 0:
            break
        # 한 채널이 느려도 뒤 채널에 요청할 시간을 남긴다.
        timeout = min(3.0, remaining / (len(matched_channels) - index))
        feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        try:
            response = requests.get(feed_url, timeout=timeout)
        except requests.Timeout:
            _yt_log("rss_http", "request_timeout", started)
            continue
        except requests.RequestException:
            _yt_log("rss_http", "request_error", started)
            continue
        if response.status_code != 200:
            _yt_log("rss_http", "http_error", started, status=response.status_code)
            continue
        count_before = len(scored_items)
        parsed = considered = title_matched = 0
        try:
            feed = feedparser.parse(response.content)
            parsed = len(feed.entries)
            entries = feed.entries[:8]
            considered = len(entries)
            for entry in entries:
                title = entry.get("title", "")
                score = _yt_rss_match_score(title, query_tokens)
                # 다수 채널(4개 이상)일 때는 부분일치 1개 이상 요구, 소수 채널은 완화 폴백 허용
                if score == 0 and len(matched_channels) > 3:
                    continue
                title_matched += 1
                vid_url = entry.get("link", "")
                vid_id = _yt_extract_video_id(vid_url)
                if not vid_id:
                    continue
                pub_str = _yt_parse_published(entry.get("published", ""))
                item = _yt_parse_item(vid_id, title, channel_name, pub_str, "", "", entry.get("summary", ""))
                scored_items.append((score, pub_str, item))
            if feed.bozo:
                error = "invalid_feed"
            elif not parsed:
                error = "empty_feed"
            elif not title_matched:
                error = "filtered_empty"
            elif len(scored_items) == count_before:
                error = "missing_video_id"
            else:
                error = "none"
        except Exception:
            error = "invalid_feed"
        _yt_log("rss_http", error, started, status=response.status_code,
                 count=len(scored_items) - count_before, rss_counts=(parsed, considered, title_matched))

    # 관련도 점수 우선, 동점이면 최신 게시시각 순으로 정렬
    scored_items.sort(key=lambda row: (row[0], row[1]), reverse=True)
    seen = set()
    result = []
    for _, _, it in scored_items:
        if it["vid_id"] not in seen:
            seen.add(it["vid_id"])
            result.append(it)
            if len(result) >= limit:
                break
    return result


def _yt_search_google_rss(query: str, limit: int, timelimit: str | None = None,
                          *, deadline: float | None = None) -> list[dict]:
    """Google News RSS(site:youtube.com) 무키 폴백으로 임의 검색어의 YouTube 영상을 수집한다."""
    import urllib.parse

    started = _yt_time.monotonic()
    clean_query = (query or "").strip()
    if not clean_query or limit <= 0:
        return []

    if deadline is None:
        deadline = started + 6.0
    remaining = deadline - started
    if remaining <= 0:
        _yt_log("google_rss_http", "budget_skipped", started)
        return []

    when_map = {"d": "7d", "w": "7d", "m": "30d", "3m": "90d", "6m": "180d", "y": "365d"}
    when_val = when_map.get(timelimit, "30d") if timelimit else "30d"
    # 기간 제한 검색이 0건이면 기간 제한 없이 1회 완화 재시도(여유 시간이 충분할 때만)
    when_attempts = [when_val, None] if when_val else [None]
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    }

    items: list[dict] = []
    seen_keys: set[str] = set()
    seen_titles: set[str] = set()

    for attempt_idx, when in enumerate(when_attempts):
        attempt_started = _yt_time.monotonic()
        rem = deadline - attempt_started
        if rem <= 0.2:
            break
        timeout = min(5.0, rem)
        q_expr = f"site:youtube.com {clean_query}"
        if when:
            q_expr = f"{q_expr} when:{when}"
        rss_url = (
            f"https://news.google.com/rss/search?q={urllib.parse.quote(q_expr)}"
            "&hl=ko&gl=KR&ceid=KR:ko"
        )
        try:
            resp = requests.get(rss_url, headers=headers, timeout=timeout)
        except requests.Timeout:
            _yt_log("google_rss_http", "request_timeout", attempt_started)
            return items
        except requests.RequestException:
            _yt_log("google_rss_http", "request_error", attempt_started)
            return items

        if resp.status_code != 200:
            _yt_log("google_rss_http", "http_error", attempt_started, status=resp.status_code)
            return items

        try:
            feed = feedparser.parse(resp.content)
            entries = getattr(feed, "entries", []) or []
        except Exception:
            _yt_log("google_rss_http", "invalid_feed", attempt_started, status=resp.status_code)
            return items

        before = len(items)
        for entry in entries:
            raw_title = _strip_html(entry.get("title", "")).strip()
            title = re.sub(r"\s*[-–|]\s*YouTube\s*$", "", raw_title, flags=re.IGNORECASE).strip()
            if not title:
                continue
            raw_url = (entry.get("link") or "").strip()
            if not raw_url:
                continue

            # 직접 링크 또는 summary 내 YouTube URL에서 영상 ID 추출 시도
            vid_id = _yt_extract_video_id(raw_url)
            if not vid_id and entry.get("summary"):
                vid_id = _yt_extract_video_id(str(entry.get("summary")))

            if vid_id:
                final_url = f"https://www.youtube.com/watch?v={vid_id}"
                embed_url = f"https://www.youtube.com/embed/{vid_id}"
                thumbnail = f"https://img.youtube.com/vi/{vid_id}/mqdefault.jpg"
            else:
                # Google News 리다이렉트 URL 등 ID 미추출 시에도 YouTube 출처 항목은 정상 카드로 유지
                src_info = entry.get("source") or {}
                src_href = str(src_info.get("href", "") if isinstance(src_info, dict) else "").lower()
                src_title = str(src_info.get("title", "") if isinstance(src_info, dict) else "").lower()
                url_lower = raw_url.lower()
                is_yt_or_gnews = (
                    "youtube.com" in url_lower
                    or "youtu.be" in url_lower
                    or "news.google.com" in url_lower
                    or "youtube" in src_href
                    or "youtube" in src_title
                )
                if not is_yt_or_gnews:
                    continue
                final_url = raw_url
                embed_url = ""
                thumbnail = ""

            norm_title = re.sub(r"\s+", " ", title.lower())
            dedup_key = vid_id or final_url
            if dedup_key in seen_keys or norm_title in seen_titles:
                continue
            seen_keys.add(dedup_key)
            seen_titles.add(norm_title)

            pub_str = _yt_parse_published(entry.get("published", ""))
            src_info = entry.get("source") or {}
            uploader = (
                src_info.get("title", "").strip()
                if isinstance(src_info, dict) and src_info.get("title")
                else "YouTube"
            )
            items.append({
                "title": title,
                "url": final_url,
                "embed_url": embed_url,
                "thumbnail": thumbnail,
                "vid_id": vid_id,
                "duration": "",
                "uploader": uploader,
                "published": pub_str,
                "view_count": "",
                "description": "",
                "platform": "YouTube",
            })
            if len(items) >= limit:
                break

        added = len(items) - before
        _yt_log(
            "google_rss_http",
            "none" if added else "empty",
            attempt_started,
            status=resp.status_code,
            count=added,
        )
        if items or attempt_idx == len(when_attempts) - 1:
            break

    return items


def _yt_search_ddg(query: str, limit: int, youtube_only: bool = False,
                    timelimit: str | None = None) -> list[dict]:
    """DDG videos search — includes YouTube + Naver TV + Kakao etc.

    Args:
        timelimit: "d" (day), "w" (week), "m" (month), None (all time)
    """
    if not _DDGS:
        _yt_log("ddg_search", "unavailable", _yt_time.monotonic())
        return []
    results = []
    # 시간 범위를 점진적으로 넓혀가며 검색 (d → w → m → None)
    _time_order = []
    if timelimit == "d":
        _time_order = ["d", "w", "m", None]
    elif timelimit == "w":
        _time_order = ["w", "m", None]
    elif timelimit == "m":
        _time_order = ["m", None]
    else:
        _time_order = [None]

    for tl in _time_order:
        started = _yt_time.monotonic()
        try:
            with _DDGS() as ddgs:
                kwargs = {"region": "kr-kr", "max_results": limit + 10}
                if tl:
                    kwargs["timelimit"] = tl
                results = list(ddgs.videos(query, **kwargs))
            if len(results) >= 3:
                break
        except Exception:
            _yt_log("ddg_search", "search_error", started)
            continue
    if not results:
        return []
    items = []
    for r in results:
        url = r.get("content", "")
        if not url:
            continue
        # YouTube 전용 모드가 아니면 모든 영상 플랫폼 허용
        if youtube_only and "youtube.com" not in url and "youtu.be" not in url:
            continue
        title = _strip_html(r.get("title", ""))
        desc = _strip_html(r.get("description", ""))
        vid_id = ""
        thumbnail = r.get("thumbnail", "") or ""
        if "watch?v=" in url:
            vid_id = url.split("watch?v=")[-1].split("&")[0]
        elif "youtu.be/" in url:
            vid_id = url.split("youtu.be/")[-1].split("?")[0]
        # YouTube가 아닌 플랫폼도 처리
        if vid_id:
            thumbnail = f"https://img.youtube.com/vi/{vid_id}/mqdefault.jpg"
        # 플랫폼 표시
        platform = ""
        if "youtube.com" in url or "youtu.be" in url:
            platform = "YouTube"
        elif "naver.com" in url or "tv.naver" in url:
            platform = "Naver TV"
        elif "kakao" in url or "daum.net" in url:
            platform = "Kakao"
        elif "tiktok.com" in url:
            platform = "TikTok"
        elif "twitter.com" in url or "x.com" in url:
            platform = "X"
        elif "instagram.com" in url:
            platform = "Instagram"
        elif "facebook.com" in url or "fb.watch" in url:
            platform = "Facebook"
        elif "vimeo.com" in url:
            platform = "Vimeo"
        stats = r.get("statistics", {}) or {}
        item = {
            "title": title,
            "url": url,
            "embed_url": f"https://www.youtube.com/embed/{vid_id}" if vid_id else "",
            "thumbnail": thumbnail,
            "vid_id": vid_id,
            "duration": r.get("duration", ""),
            "uploader": r.get("uploader", ""),
            "published": r.get("published", ""),
            "view_count": str(stats.get("viewCount", "")),
            "description": desc[:200] if desc else "",
            "platform": platform,
        }
        items.append(item)
        if len(items) >= limit:
            break
    return items


_YT_API_REASONS = frozenset({
    "API_KEY_INVALID", "API_KEY_SERVICE_BLOCKED", "API_KEY_IP_ADDRESS_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED", "SERVICE_DISABLED", "CONSUMER_INVALID",
    "keyInvalid", "badRequest", "invalid", "invalidFilters", "incompatibleParameters",
    "missingRequiredParameter", "unexpectedParameter", "failedPrecondition",
    "invalidCredentials", "accessNotConfigured", "forbidden", "quotaExceeded",
    "rateLimitExceeded",
})


def _yt_api_error_reason(response):
    try:
        payload = response.json()
    except ValueError:
        return "other"
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "other"

    for field in ("details", "errors"):
        entries = error.get(field)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if field == "details" and entry.get("@type") != "type.googleapis.com/google.rpc.ErrorInfo":
                continue
            reason = entry.get("reason")
            if isinstance(reason, str) and reason in _YT_API_REASONS:
                return reason
    return "other"


# 상위 _fetch_youtube_cached 가 성공 결과만 30분 캐싱하므로 _yt_search_api 의
# 단독 캐시를 제거해 일시 오류·빈 결과([])의 30분 캐시 오염을 차단한다.
def _yt_search_api(query: str, limit: int = 12, sort_by_date: bool = False) -> list[dict]:
    """YouTube Data API v3가 설정된 경우 영상 목록을 수집한다."""
    started = _yt_time.monotonic()
    if not HAS_YOUTUBE_API:
        _yt_log("api_http", "unavailable", started)
        return []
    try:
        r = requests.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={
                "part": "snippet",
                "q": query,
                "type": "video",
                "maxResults": min(max(limit, 1), 50),
                "order": "date" if sort_by_date else "relevance",
                "regionCode": "KR",
                "relevanceLanguage": "ko",
                "key": YOUTUBE_API_KEY,
            },
            timeout=8,
        )
    except requests.Timeout:
        _yt_log("api_http", "request_timeout", started)
        return []
    except requests.RequestException:
        _yt_log("api_http", "request_error", started)
        return []
    if r.status_code >= 400:
        _yt_log("api_http", "http_error", started, status=r.status_code, api_reason=_yt_api_error_reason(r))
        return []

    try:
        payload = r.json()
    except ValueError:
        _yt_log("api_http", "invalid_json", started, status=r.status_code)
        return []
    try:
        items = []
        for it in payload.get("items", []):
            vid = (it.get("id") or {}).get("videoId", "")
            if not vid:
                continue
            sn = it.get("snippet", {})
            th = sn.get("thumbnails", {})
            thumb = (th.get("high") or th.get("medium") or th.get("default") or {}).get("url", "")
            items.append({
                "vid_id": vid,
                "title": _strip_html(sn.get("title", "")),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "thumbnail": thumb,
                "platform": "YouTube",
                "uploader": sn.get("channelTitle", ""),
                "published": sn.get("publishedAt", ""),
                "description": _strip_html(sn.get("description", "") or "")[:150],
            })
    except (AttributeError, TypeError, ValueError):
        _yt_log("api_http", "unexpected_payload", started, status=r.status_code)
        return []
    _yt_log("api_http", "none" if items else "empty", started,
            status=r.status_code, count=len(items))
    return items


# 빈 결과 쿨다운 — 수집이 전부 실패하는 환경(HF IP 차단)에서 프리페치·클릭이
# 매번 예산을 다시 태우는 것을 방지. 쿨다운 동안은 즉시 빈 응답, 이후 재시도.
_YT_EMPTY_COOLDOWN: dict = {}
_YT_EMPTY_TTL_SEC = 300.0

# 수집 예산(초) — 경로별 분리. 클릭(대화형)은 12초로 멈춤 방지, 백그라운드 웜은
# 45초로 'HF에서 느리지만 결국 성공'하는 수집을 살린다(예전 무제한 시절의 성공률 복원).
# threading.local: 캐시 키에 영향 없이 같은 캐시 엔트리를 채우기 위해 인자가 아닌
# 스레드 로컬로 전달한다.
import threading as _yt_threading
_YT_BUDGET_LOCAL = _yt_threading.local()
_YT_BUDGET_DEFAULT_SEC = 12.0
_YT_BUDGET_WARM_SEC = 45.0
_YT_RSS_RESERVE_SEC = 4.0

# 캐시를 수동 갱신할 때 이전 세대의 진행 중 요청 및 쓰기를 분리한다.
_YT_CACHE_GENERATION = 0
_YT_STATE_LOCK = _yt_threading.Lock()
_YT_INFLIGHT: dict = {}

# 마지막 성공 목록(프로세스 메모리) — 수집이 전면 실패하는 시간대에도
# '빈 화면' 대신 최근 성공분을 보여주기 위한 최후 폴백. {key: (epoch, list)}
_YT_LAST_GOOD: dict = {}


class _YouTubeEmptyCollection(Exception):
    """빈 결과가 Streamlit의 성공 캐시에 기록되지 않도록 전달한다."""

    def __init__(self, run_id):
        super().__init__()
        self.run_id = run_id


def get_youtube_stale_age_min(query: str, limit: int = 12,
                              timelimit: str | None = None):
    """현재 표시 목록이 '지난 성공분 폴백'이면 경과 분(int), 아니면 None."""
    _key = (query, limit, timelimit)
    with _YT_STATE_LOCK:
        if _key not in _YT_EMPTY_COOLDOWN:
            return None
        _good = _YT_LAST_GOOD.get(_key)
    if not _good:
        return None
    return max(0, int((_yt_time.time() - _good[0]) / 60))


def is_youtube_warm_inflight(query: str, limit: int = 12,
                             timelimit: str | None = None) -> bool:
    """해당 쿼리의 백그라운드 웜 수집이 진행 중인지 (클릭 경로의 잠금 대기 방지용)."""
    with _YT_STATE_LOCK:
        return _YT_INFLIGHT.get((query, limit, timelimit)) == _YT_CACHE_GENERATION


def warm_youtube_search(query: str, limit: int = 12, timelimit: str | None = None,
                        retries: int = 3, interval_sec: float = 90.0) -> None:
    """백그라운드 웜 전용 — 실패 시 interval 간격으로 재시도(쿨다운 우회).

    HF IP 차단은 간헐적이라, 페이지가 열려 있는 동안 성공 창을 잡으면
    캐시(30분)가 채워져 이후 클릭이 즉시 뜬다. 성공 시 쿨다운도 해제한다."""
    _key = (query, limit, timelimit)
    with _YT_STATE_LOCK:
        generation = _YT_CACHE_GENERATION
    for i in range(retries):
        with _YT_STATE_LOCK:
            if generation != _YT_CACHE_GENERATION or _YT_INFLIGHT.get(_key) == generation:
                return
            _YT_INFLIGHT[_key] = generation
        _YT_BUDGET_LOCAL.budget = _YT_BUDGET_WARM_SEC
        _YT_BUDGET_LOCAL.mark_empty = i == retries - 1
        try:
            _fetch_youtube_cached(query, limit, timelimit, generation)
            return
        except Exception:
            pass
        finally:
            _YT_BUDGET_LOCAL.budget = _YT_BUDGET_DEFAULT_SEC
            _YT_BUDGET_LOCAL.mark_empty = True
            with _YT_STATE_LOCK:
                if _YT_INFLIGHT.get(_key) == generation:
                    _YT_INFLIGHT.pop(_key)
        if i < retries - 1:
            _yt_time.sleep(interval_sec)


def fetch_youtube_search(query: str, limit: int = 12, timelimit: str | None = None) -> list[dict]:
    """Fetch YouTube videos. 빈 결과는 캐시 대신 5분 쿨다운으로 관리한다.

    - 성공(비어있지 않음): 30분 캐시 → 속도 + API 할당량 보호
    - 실패(빈 결과): 캐시 고정 없이 5분 쿨다운 — 쿨다운 중 재호출은 즉시 [] 반환
      (매 클릭 12초 재수집으로 멈춘 듯 보이던 문제 방지), 5분 후 자동 재시도
    """
    started = _yt_time.monotonic()
    _key = (query, limit, timelimit)
    with _YT_STATE_LOCK:
        generation = _YT_CACHE_GENERATION
        _ts = _YT_EMPTY_COOLDOWN.get(_key)
        _good = _YT_LAST_GOOD.get(_key)
        warming = _YT_INFLIGHT.get(_key) == generation
    if warming:
        return list(_good[1]) if _good else []
    if _ts is not None and started - _ts < _YT_EMPTY_TTL_SEC:
        # 쿨다운 중 — 지난 성공분이 있으면 빈 화면 대신 그것을 보여준다
        _yt_log("cache", "cooldown_stale" if _good else "cooldown", started,
                count=len(_good[1]) if _good else 0)
        return list(_good[1]) if _good else []
    try:
        return _fetch_youtube_cached(query, limit, timelimit, generation)
    except _YouTubeEmptyCollection as error:
        with _YT_STATE_LOCK:
            _good = _YT_LAST_GOOD.get(_key)
            cooling = generation == _YT_CACHE_GENERATION and _key in _YT_EMPTY_COOLDOWN
        category = ("stale" if _good else "empty") if cooling else "superseded"
        _yt_log("cache", category, started, count=len(_good[1]) if _good else 0, run_id=error.run_id)
        return list(_good[1]) if _good else []


@st.cache_data(ttl=1800, show_spinner=False)
def _fetch_youtube_cached(query: str, limit: int, timelimit: str | None, generation: int) -> list[dict]:
    key = (query, limit, timelimit)
    run_id = uuid4().hex
    token = _YT_RUN_ID.set(run_id)
    try:
        videos = _collect_youtube(query, limit, timelimit)
        # 수집을 실행한 스레드만 캐시 키 잠금을 가진 상태에서 결과를 반영한다.
        with _YT_STATE_LOCK:
            if generation == _YT_CACHE_GENERATION:
                if videos:
                    _YT_LAST_GOOD[key] = (_yt_time.time(), list(videos))
                    _YT_EMPTY_COOLDOWN.pop(key, None)
                elif getattr(_YT_BUDGET_LOCAL, "mark_empty", True):
                    _YT_EMPTY_COOLDOWN[key] = _yt_time.monotonic()
            elif videos and (newer := _YT_LAST_GOOD.get(key)):
                return list(newer[1])
        if not videos:
            raise _YouTubeEmptyCollection(run_id)
        return videos
    finally:
        _YT_RUN_ID.reset(token)


def _collect_youtube(query: str, limit: int, timelimit: str | None) -> list[dict]:
    """실제 수집: Data API(키) → YouTube 페이지 파싱 → 공식 RSS → Google News RSS → DDG (5단계 병합).

    Args:
        timelimit: "d"/"w"/"m"/None — when set, YouTube search sorts by upload date.
    """
    sort_by_date = timelimit is not None
    domain = _detect_domain(query)
    all_items = []
    existing_ids = set()

    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

    started = _yt_time.monotonic()
    budget = getattr(_YT_BUDGET_LOCAL, "budget", _YT_BUDGET_DEFAULT_SEC)
    deadline = started + budget
    rss_channels = _yt_rss_channels(query)
    # 대화형 클릭에서는 공식 RSS / Google News RSS 폴백 시간을 항상 예약해
    # 앞 단계(API·HTML)가 지연돼도 무키 폴백이 실행될 수 있게 한다.
    rss_reserve = _YT_RSS_RESERVE_SEC if budget == _YT_BUDGET_DEFAULT_SEC else 0
    search_deadline = deadline - rss_reserve

    def _run_stage(stage, cutoff, fn, *args, **kwargs):
        stage_started = _yt_time.monotonic()
        if cutoff <= stage_started:
            _yt_log(stage, "budget_skipped", stage_started)
            return []
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(copy_context().run, fn, *args, **kwargs)
            items = future.result(timeout=max(0, cutoff - _yt_time.monotonic())) or []
        except FutureTimeout:
            _yt_log(stage, "budget_timeout", stage_started)
            return []
        except Exception:
            _yt_log(stage, "stage_error", stage_started)
            return []
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        _yt_log(stage, "none" if items else "empty", stage_started, count=len(items))
        return items

    def _merge(new_items):
        for it in new_items:
            vid = it.get("vid_id", "")
            url = it.get("url", "")
            key = vid or url
            if key and key not in existing_ids:
                all_items.append(it)
                existing_ids.add(key)

    # 클릭에서 API와 HTML은 RSS/Google RSS 폴백에 배정한 시간을 사용하지 않는다.
    _merge(_run_stage("api", search_deadline, _yt_search_api,
                      query, limit, sort_by_date=sort_by_date))
    _merge(_run_stage("html", search_deadline, _yt_search_scrape,
                      query, limit, sort_by_date=sort_by_date))

    def _enough() -> bool:
        # 도메인 필터 후에도 limit 만큼 남으면 충분 → 느린 후속 단계 생략(표시 건수 보존).
        return len(_filter_by_domain(all_items, domain, title_key="title")) >= limit

    if not _enough():
        if rss_channels:
            rss_deadline = min(deadline, _yt_time.monotonic() + rss_reserve) if rss_reserve else deadline
            _merge(_run_stage("rss", rss_deadline, _yt_search_rss, query, limit,
                              deadline=rss_deadline, channels=rss_channels))
        else:
            _yt_log("rss", "no_matching_channel", _yt_time.monotonic())
    if not _enough():
        _merge(_run_stage("google_rss", deadline, _yt_search_google_rss,
                          query, limit, timelimit=timelimit, deadline=deadline))
    if not _enough():
        _merge(_run_stage("ddg", deadline, _yt_search_ddg, query, limit, timelimit=timelimit))

    if all_items:
        filtered = _filter_by_domain(all_items, domain, title_key="title")
        if sort_by_date:
            # published 는 소스별 포맷 혼재(ISO·RFC822) — 문자열 정렬 금지, 실시각 파싱
            def _pub_ts(v) -> float:
                s = str(v.get("published", "") or "").strip()
                if not s:
                    return 0.0
                try:
                    from dateutil import parser as _dp
                    _dt = _dp.parse(s)
                    return _dt.timestamp() if _dt.tzinfo is None else _dt.astimezone().timestamp()
                except Exception:
                    return 0.0
            filtered.sort(key=_pub_ts, reverse=True)
        result = filtered[:limit]
        _yt_log("collection", "none", started, count=len(result))
        return result

    _yt_log("collection", "empty", started)
    return []


# 여러 페이지의 '데이터 갱신' 버튼이 fetch_youtube_search.clear() 를 호출한다.
# 실제 캐시 clear + 빈 결과 쿨다운 해제를 함께 수행해야 수동 갱신이 즉시 재시도된다.
def _yt_clear_all():
    global _YT_CACHE_GENERATION
    with _YT_STATE_LOCK:
        _YT_CACHE_GENERATION += 1
        _YT_EMPTY_COOLDOWN.clear()
        _fetch_youtube_cached.clear()


fetch_youtube_search.clear = _yt_clear_all


@st.cache_data(ttl=1800, show_spinner=False)
def fetch_news_search(query: str, limit: int = 10, timelimit: str = "m") -> list[dict]:
    """Fetch news search results. DuckDuckGo first (better snippets), then RSS fallback.

    Args:
        timelimit: "d"(1일), "w"(1주), "m"(1개월), "3m"(3개월),
                   "6m"(6개월), "y"(1년), "2y"(2년), "3y"(3년)
    """
    _rss_when_map = {
        "d": "1d", "w": "7d", "m": "30d", "3m": "90d",
        "6m": "180d", "y": "365d", "2y": "730d", "3y": "1095d",
    }
    _ddg_tl_map = {"d": "d", "w": "w", "m": "m", "3m": "m", "6m": "m", "y": "y", "2y": "y", "3y": "y"}
    _rss_when = _rss_when_map.get(timelimit, "30d")
    _ddg_tl = _ddg_tl_map.get(timelimit, "m")
    news = []
    if IS_API_MODE:
        try:
            r = requests.get(f"{API_BASE_URL}/data/search/news", params={"query": query, "limit": limit}, timeout=5)
            r.raise_for_status()
            news = r.json().get("news", [])
        except Exception:
            pass
    if not news:
        news = _fetch_news_naver(query, limit=limit)   # 키 있으면 최우선(레이트리밋 없음)
    _rss_done = False
    if not news:
        news = _fetch_news_ddg(query, limit=limit, timelimit=_ddg_tl)
    if not news:
        news = _fetch_news_rss(query, limit=limit, rss_when=_rss_when)
        _rss_done = True
    # DDG가 일부만 반환했을 때만 RSS로 보충 — DDG 빈 결과면 RSS는 위에서 이미 호출했으므로
    # 재호출은 같은 HF IP 요청만 늘려 레이트리밋을 악화시킨다(중복 제거).
    if not _rss_done and len(news) < limit:
        more = _fetch_news_rss(query, limit=limit, rss_when=_rss_when)
        news = _deduplicate_news(news + more, title_key="title")
    domain = _detect_domain(query)
    news = _filter_by_domain(news, domain, title_key="title")
    news = _deduplicate_news(news, title_key="title")
    return news
