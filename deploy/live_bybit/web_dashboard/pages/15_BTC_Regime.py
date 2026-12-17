"""BTC Regime — observation-only forward classification of alpha4/alpha8 entries
by the true trailing-24h BTC return at entry (read-only).

Visualises dry_data/btc_regime_* artifacts: live BTC regime, the pre-registered
evidence path toward a future automation verdict, full-ledger context and an
entry-level scatter. Observation only: nothing here changes any runner, gate,
order or sizing. Automation only after a proven verdict.
"""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"BTC Regime — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🪙", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_btc_page():
    P.render_rail("btc")
    P.render_command_center()
    P.render_btc_regime()


def main():
    render_btc_page()


if __name__ == "__main__":
    main()
