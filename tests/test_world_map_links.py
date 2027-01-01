"""환경과 교통 화면의 외부 지도 링크 및 안내 문구를 확인한다."""
import ast
from pathlib import Path


VIEWS = Path(__file__).resolve().parents[1] / "views"


def test_environment_world_maps():
    tree = ast.parse((VIEWS / "31_Environment.py").read_text(encoding="utf-8"))
    links = next(
        ast.literal_eval(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "external_links"
    )
    assert ("⚡ 전 세계 전력망 지도 (OpenInfraMap)", "https://openinframap.org/") in links
    assert ("🌊 전 세계 어선·선박 지도 (Global Fishing Watch)", "https://globalfishingwatch.org/map") in links


def test_traffic_camera_button_and_notice():
    source = (VIEWS / "03_Traffic.py").read_text(encoding="utf-8")
    maps = source.split("### 🌐 전국 교통 지도")[0]
    assert 'st.link_button("📷 전 세계 공개 교통 카메라 (Argos Atlas)", "https://argosatlas.com/"' in maps
    assert 'st.caption("해외 사이트이고 가입과 광고가 있을 수 있어요. 대부분은 영상이 아니라 주기적으로 바뀌는 사진이에요.")' in maps
