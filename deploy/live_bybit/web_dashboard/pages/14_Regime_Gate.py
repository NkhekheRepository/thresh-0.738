"""Regime Gate — shadow regime-filter forward validation (read-only).

Operator directive 2026-10-18: the alpha4/alpha8-scoped variant leads
(dry_data/shadow_gate_a4a8_*); the closed fleet-wide program sits below in
an expander as a read-only record (FAIL at both checkpoints).
Shadow means: no runner behavior ever changes based on this page.
"""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Regime Gate — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🚦", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_gate_page():
    P.render_rail("gate")
    P.render_command_center()
    P.render_regime_gate()


def main():
    render_gate_page()


if __name__ == "__main__":
    main()
