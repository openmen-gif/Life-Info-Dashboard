"""세계 지도 화면의 외부 지도 링크와 메뉴 위치를 확인한다."""
import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PAGE = "views/39_WorldMap.py"

URLS = (
    "https://openinframap.org/",
    "https://globalfishingwatch.org/map",
    "https://argosatlas.com/",
)


def _read(relative):
    return (ROOT / relative).read_text(encoding="utf-8")


def test_world_map_page_has_three_links_and_notes():
    source = _read(PAGE)
    for label, url in zip(
        (
            "⚡ 전 세계 전력망 지도 (OpenInfraMap)",
            "🌊 전 세계 어선·선박 지도 (Global Fishing Watch)",
            "📷 전 세계 공개 교통 카메라 (Argos Atlas)",
        ),
        URLS,
    ):
        assert f'st.link_button("{label}", "{url}"' in source
    for note in (
        "발전소와 송전선을 지도로 봅니다.",
        "처음 열면 며칠 전까지의 자료가 나오고 실시간은 아닙니다.",
        "해외 사이트이고 가입과 광고가 있을 수 있어요. 대부분은 영상이 아니라 주기적으로 바뀌는 사진이에요.",
    ):
        assert f'st.caption("{note}")' in source


def test_old_screens_no_longer_have_world_map_links():
    for view in ("views/31_Environment.py", "views/03_Traffic.py"):
        source = _read(view)
        for url in URLS:
            assert url not in source, f"{view} 에 {url} 가 남아 있습니다."


def test_both_menus_list_world_map_under_global():
    dashboard = ast.parse(_read("Dashboard.py"))
    pages = next(
        node.value for node in ast.walk(dashboard)
        if isinstance(node, ast.Assign) and node.targets[0].id == "pages"
    )
    global_pages = next(
        value for key, value in zip(pages.keys, pages.values)
        if key.value == "🌍 글로벌"
    )
    assert PAGE in [call.args[0].value for call in global_pages.elts]

    home = ast.parse(_read("views/00_Home.py"))
    categories = next(
        ast.literal_eval(node.value) for node in ast.walk(home)
        if isinstance(node, ast.Assign)
        and getattr(node.targets[0], "id", None) == "_categories"
    )
    assert (PAGE, "세계 지도", "🗺️") in dict(categories)["🌍 글로벌"]
