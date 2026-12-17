"""Observability — one desk: alerts first, evidence below."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Observability — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="📡", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=60)
def render_observe():
    P.render_rail("observe")
    P.render_command_center()

    snap = P.get_snap("observe_snap", 60, lambda: {
        "alerts": P.fetch_alerts(), "fleet": P.fetch_fleet(),
        "omega": P.fetch_omega()})

    st.markdown('<div class="inst-header"><div class="header-brand">OBSERVABILITY</div></div>',
                unsafe_allow_html=True)
    P.render_pulse_tape(snap.get("fleet"))

    bundle = snap.get("alerts") or {}
    alerts = bundle.get("alerts") or []
    counts = bundle.get("counts") or {}
    crit, warn = counts.get("critical", 0), counts.get("warning", 0)

    st.markdown(f"**{crit} critical · {warn} warnings** · "
                f"checked {bundle.get('timestamp', '')[11:19]}")

    if not alerts:
        st.success("Nothing needs you. The desk is quiet.")
    for i, a in enumerate(alerts):
        with st.container(border=True):
            c1, c2 = st.columns([4, 1])
            c1.markdown(P.sev_pill(a.get("severity", "?")) +
                        f" **{a.get('bot', '?')}** · {a.get('rule', '?')}",
                        unsafe_allow_html=True)
            c1.caption(a.get("detail", ""))
            c1.caption("Next step: " + a.get("action", ""))
            if (a.get("bot") or "") in P.BOTS:
                if c2.button("Open bot", key=f"obs_open_{i}_{a.get('bot')}"):
                    P.jump_to_bot(a["bot"], "pages/0_Bot_Overview.py")

    with st.expander("Prometheus metrics (/metrics)"):
        st.caption("Scrape http://<this-host>:8000/metrics — per-bot gauges plus fleet totals.")
        txt = P.get_snap("metrics_snap", 60, P.fetch_metrics_text)
        st.code((txt or "metrics unavailable")[:6000])

    with st.expander("Operator audit trail"):
        audit = bundle.get("audit_tail") or []
        if not audit:
            st.caption("No commands recorded yet.")
        for e in reversed(audit):
            st.caption(f"{e.get('ts', '')[:19]} · {e.get('bot')} · "
                       f"{e.get('action')} {e.get('params') or ''}")

    with st.expander("Omega autonomy feed"):
        auto = (snap.get("omega") or {}).get("autonomy_tail") or []
        if not auto:
            st.caption("No autonomy events yet.")
        for e in reversed(auto):
            st.caption(f"{e.get('ts', '')[:19]} · {e.get('event')} · "
                       f"{e.get('bot', '')} "
                       f"{e.get('symbol', e.get('threshold', ''))}")


def main():
    render_observe()


if __name__ == "__main__":
    main()
