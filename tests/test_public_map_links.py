"""환경과 교통 화면의 공개 지도 링크를 확인한다."""
from pathlib import Path

import pytest


VIEWS = Path(__file__).resolve().parents[1] / "views"


@pytest.mark.parametrize("view, label, url", [
    ("31_Environment.py", "⚡ 전 세계 전력망 지도 (OpenInfraMap)", "https://openinframap.org/"),
    ("31_Environment.py", "🌊 전 세계 어선·선박 지도 (Global Fishing Watch)", "https://globalfishingwatch.org/map"),
    ("03_Traffic.py", "📷 전 세계 공개 교통 카메라 (Argos Atlas)", "https://argosatlas.com/"),
])
def test_public_map_link(view, label, url):
    source = (VIEWS / view).read_text(encoding="utf-8")
    assert label in source
    assert url in source
