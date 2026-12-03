"""Load the console-wide presentation theme."""
from pathlib import Path

import streamlit as st


def apply_console_style():
    css = (Path(__file__).parent / "styles" / "console.css").read_text(encoding="utf-8")
    st.markdown(f"<style>{css}</style>", unsafe_allow_html=True)
