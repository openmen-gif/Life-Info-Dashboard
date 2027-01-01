# -*- coding: utf-8 -*-
"""세계 지도 — 해외 공개 지도 사이트 바로가기"""
import streamlit as st
from utils.css_loader import apply_custom_css

apply_custom_css()

st.title("🗺️ 세계 지도")
st.markdown("---")
st.info("버튼을 눌러 전 세계 지도를 확인하세요. (새 탭)")

st.link_button("⚡ 전 세계 전력망 지도 (OpenInfraMap)", "https://openinframap.org/", use_container_width=True)
st.caption("발전소와 송전선을 지도로 봅니다.")

st.link_button("🌊 전 세계 어선·선박 지도 (Global Fishing Watch)", "https://globalfishingwatch.org/map", use_container_width=True)
st.caption("처음 열면 며칠 전까지의 자료가 나오고 실시간은 아닙니다.")

st.link_button("📷 전 세계 공개 교통 카메라 (Argos Atlas)", "https://argosatlas.com/", use_container_width=True)
st.caption("해외 사이트이고 가입과 광고가 있을 수 있어요. 대부분은 영상이 아니라 주기적으로 바뀌는 사진이에요.")
