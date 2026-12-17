"""Attribution — P&L by bot, exits by reason, regime snapshot (read-only)."""
import streamlit as st
import os
import pandas as pd
import panels as P

st.set_page_config(page_title=f"Attribution — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="📊", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_attribution():
    P.render_rail("attribution")
    P.render_command_center()
    st.markdown('<div class="inst-header"><div class="header-brand">FLEET ATTRIBUTION</div></div>',
                unsafe_allow_html=True)

    a = P.fetch_attribution() or {}
    if not a:
        st.error("Attribution unavailable — backend offline.")
        return
    st.caption(a.get("cutoff_note", ""))

    st.markdown('<div class="inst-panel"><div class="panel-title">P&L by bot (authoritative counters)</div>',
                unsafe_allow_html=True)
    rows = a.get("pnl_by_bot") or []
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    else:
        st.info("No bot rows.")
    st.markdown('</div>', unsafe_allow_html=True)

    c1, c2 = st.columns(2)
    with c1:
        st.markdown('<div class="inst-panel"><div class="panel-title">Closes by reason (fleet, log windows)</div>',
                    unsafe_allow_html=True)
        st.json(a.get("closes_by_reason_fleet") or {"note": "no closes in current log windows"})
        st.markdown('</div>', unsafe_allow_html=True)
    with c2:
        st.markdown('<div class="inst-panel"><div class="panel-title">Regime snapshot (current)</div>',
                    unsafe_allow_html=True)
        st.json({"regimes": a.get("regime_snapshot"),
                 "skips_fleet": a.get("skip_reasons_fleet")})
        st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Not telemetered — never synthesised</div>',
                unsafe_allow_html=True)
    for item in a.get("not_telemetered") or []:
        st.caption(f"⚪ NOT TELEMETRIED: {item}")
    st.markdown('</div>', unsafe_allow_html=True)


def main():
    render_attribution()


if __name__ == "__main__":
    main()
