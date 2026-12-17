"""Flow & signals — entry funnel, close feed, and runner telemetry."""
import streamlit as st
import os
import pandas as pd
import panels as P

st.set_page_config(page_title=f"Flow — {os.getenv('DASH_BOT_NAME', 'Alpha 3')}", page_icon="🌊", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_flow():
    P.render_rail("flow")
    P.render_command_center()
    st.sidebar.markdown("---")
    st.sidebar.subheader("📡 Live Telemetry")
    do_refresh = st.sidebar.button("🔄 Refresh now", width="stretch")
    logs = P.fetch_logs(30)
    if logs:
        st.sidebar.code("\n".join(logs), language="text")
    else:
        st.sidebar.text("No logs available.")

    st.markdown('<div class="inst-header"><div class="header-brand">SIGNAL FLOW</div></div>',
                unsafe_allow_html=True)

    snap = P.get_snap("flow_snap", P.REFRESH_INTERVAL, lambda: {
        "funnel": P.fetch_funnel(), "history": P.fetch_history(),
        "risk": P.fetch_risk(), "system": P.fetch_system(),
        "ticker": P.fetch_ticker()}, force=do_refresh)
    P.render_watchdogs(snap.get("risk"), snap.get("system"))
    P.render_funnel_panel(snap.get("funnel"))

    st.markdown('<div class="inst-panel"><div class="panel-title">Candles · 1m stored system feed</div>',
                unsafe_allow_html=True)
    syms = [(t or {}).get("symbol") for t in ((snap.get("ticker") or {}).get("tickers") or [])]
    syms = [s for s in syms if s] or ["BTCUSDT"]
    focus = st.session_state.get("focus_symbol", "BTCUSDT")
    sym = st.selectbox("Symbol (heatmap follows here too)", syms,
                       index=syms.index(focus) if focus in syms else 0)
    st.session_state["focus_symbol"] = sym
    kl = P.fetch_klines(sym, 120) or {}
    if kl.get("klines"):
        st.plotly_chart(P.candle_fig(kl.get("klines"), sym), width="stretch")
    else:
        st.info("No stored candles for this symbol yet.")
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Recent closes</div>',
                unsafe_allow_html=True)
    trades = ((snap.get("history") or {}).get("trades") or [])[-15:]
    if trades:
        df = pd.DataFrame([{
            "time": str(t.get("time", ""))[:19], "symbol": t.get("symbol"),
            "side": t.get("dir"), "reason": t.get("reason"),
            "pnl %": t.get("pnl_pct"), "pnl $": t.get("pnl_dollar"),
            "prob": t.get("probability"),
        } for t in reversed(trades)])
        st.dataframe(df, width="stretch", hide_index=True)
    else:
        st.info("No closed trades yet.")
    st.markdown('</div>', unsafe_allow_html=True)


def main():
    render_flow()


if __name__ == "__main__":
    main()
