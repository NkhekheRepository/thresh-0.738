"""Decisions — funnel, open decisions, rejection reasons, chain coverage (read-only)."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Decisions — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🔍", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_decisions():
    P.render_rail("decisions")
    P.render_command_center()
    st.markdown('<div class="inst-header"><div class="header-brand">DECISIONS</div></div>',
                unsafe_allow_html=True)

    d = P.fetch_decisions() or {}
    if not d:
        st.error("Decisions unavailable — backend offline.")
        return
    st.caption(f"bot {d.get('bot')} · {str(d.get('timestamp', ''))[:19]} · "
               f"funnel window {(d.get('funnel') or {}).get('window_lines', '?')} log lines")

    c = d.get("counters") or {}
    c1, c2, c3 = st.columns(3)
    c1.metric("Total decisions", c.get("total_trades", "UNKNOWN"))
    c2.metric("Wins", c.get("total_wins", "UNKNOWN"))
    c3.metric("Losses", c.get("total_losses", "UNKNOWN"))

    st.markdown('<div class="inst-panel"><div class="panel-title">Decision funnel (log window, labelled)</div>',
                unsafe_allow_html=True)
    f = d.get("funnel") or {}
    counts = f.get("counts") or {}
    st.json({"counts": counts, "skip_reasons": f.get("skip_reasons"),
             "closes_by_reason": f.get("closes_by_reason"),
             "log_age_sec": f.get("log_age_sec")})
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Open decisions</div>',
                unsafe_allow_html=True)
    opens = d.get("open_decisions") or []
    if opens:
        st.dataframe(opens, width="stretch", hide_index=True)
    else:
        st.info("No open positions — fleet is flat. (Authoritative state, not zero-filled.)")
    st.markdown('</div>', unsafe_allow_html=True)

    stores = d.get("stores") or {}
    if not stores.get("trades_csv_available"):
        st.warning("Per-trade history file absent — " + str(stores.get("trades_csv_note", "")))

    st.markdown('<div class="inst-panel"><div class="panel-title">Decision-chain coverage (§21)</div>',
                unsafe_allow_html=True)
    for row in d.get("coverage") or []:
        badge = {"AVAILABLE": "🟢", "DERIVED": "🟡"}.get(row.get("status"), "⚪")
        st.caption(f"{badge} **{row.get('link')}** — {row.get('status')}: {row.get('evidence')}")
    st.markdown('</div>', unsafe_allow_html=True)


def main():
    render_decisions()


if __name__ == "__main__":
    main()
