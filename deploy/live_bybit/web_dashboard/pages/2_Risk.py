"""Risk — gates, drawdown discipline, and health. Principal view: distance to every tripwire."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Risk — {os.getenv('DASH_BOT_NAME', 'Alpha 3')}", page_icon="🛡️", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_risk():
    P.render_rail("risk")
    P.render_command_center()
    st.sidebar.markdown("---")
    do_refresh = st.sidebar.button("🔄 Refresh now", width="stretch")

    snap = P.get_snap("risk_snap", P.REFRESH_INTERVAL, lambda: {
        "risk": P.fetch_risk(), "system": P.fetch_system(),
        "analytics": P.fetch_analytics()}, force=do_refresh)
    risk, system, analytics = snap.get("risk"), snap.get("system"), snap.get("analytics")

    st.markdown('<div class="inst-header"><div class="header-brand">RISK & DRAWDOWN DISCIPLINE</div></div>',
                unsafe_allow_html=True)
    P.render_watchdogs(risk, system)
    P.render_status_strip(risk, system, None)

    st.markdown('<div class="inst-panel"><div class="panel-title">Gate distances</div>',
                unsafe_allow_html=True)
    if risk:
        dd = (risk.get("current_dd") or 0) * 100
        halt = (risk.get("halt_threshold") or 0.5) * 100
        c1, c2, c3, c4 = st.columns(4)
        with c1:
            st.metric("Drawdown now", f"{dd:.2f}%")
        with c2:
            st.metric("Halt gate", f"{halt:.0f}%")
        with c3:
            st.metric("Headroom", f"{halt - dd:+.2f}pp")
        with c4:
            st.metric("Worst drawdown", f"{(risk.get('worst_drawdown_pct') or 0) * 100:.2f}%")
        d1, d2, d3, d4 = st.columns(4)
        with d1:
            st.metric("Cooldown", f"{risk.get('cooldown_remaining', 0)} bars")
        with d2:
            st.metric("Consec. losses", f"{risk.get('consecutive_losses', 0)} / 7")
        with d3:
            st.metric("Stake", f"{(risk.get('stake_pct') or 0) * 100:.0f}% × {risk.get('leverage', 0):.0f}x")
        with d4:
            st.metric("Best return", f"{(risk.get('best_return_pct') or 0) * 100:+.2f}%")
    else:
        st.info("Risk state unreachable.")
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Health & thresholds</div>',
                unsafe_allow_html=True)
    health = (analytics or {}).get("health") or {}
    rep = (analytics or {}).get("risk") or {}
    if health or rep:
        lvl = str(health.get("level", "unknown"))
        st.markdown(f"Level: **{lvl}** · Sharpe {rep.get('sharpe', '—')} · "
                    f"PF {rep.get('pf', '—')} · Ulcer {(health.get('ulcer') or 0) * 100:.2f}%")
        for a in (health.get("alerts") or []):
            st.markdown(f'<div class="banner banner-amber">{a}</div>', unsafe_allow_html=True)
        if not (health.get("alerts") or []):
            st.success("All thresholds OK.")
    else:
        st.info("Health analytics unavailable.")
    st.markdown('</div>', unsafe_allow_html=True)


def main():
    render_risk()


if __name__ == "__main__":
    main()
