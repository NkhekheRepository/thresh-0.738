"""Operations — source freshness, ledgers, logs, and backend latency."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Operations — {os.getenv('DASH_BOT_NAME', 'Alpha 3')}", page_icon="⚙️", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_ops():
    P.render_rail("ops")
    P.render_command_center()
    st.sidebar.markdown("---")
    do_refresh = st.sidebar.button("🔄 Refresh now", width="stretch")

    snap = P.get_snap("ops_snap", P.REFRESH_INTERVAL, lambda: {
        "system": P.fetch_system(), "botlogs": P.fetch_botlogs(30),
        "risk": P.fetch_risk()}, force=do_refresh)
    st.markdown('<div class="inst-header"><div class="header-brand">OPERATIONS</div></div>',
                unsafe_allow_html=True)
    P.render_watchdogs(snap.get("risk"), snap.get("system"))
    P.render_ops_panel(snap.get("system"), snap.get("botlogs"))


def main():
    render_ops()


if __name__ == "__main__":
    main()
