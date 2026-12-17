"""Bot overview — restored single-bot command view for the selected bot.

Hero + health + positions + NAV for session_state["bot"]. The fleet
total lives on home (frontend.py); this page never shows other bots.
"""
import streamlit as st
import os
from datetime import datetime
import panels as P

st.set_page_config(page_title=f"Bot — {os.getenv('DASH_BOT_NAME', 'Alpha')}", page_icon="🎯", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=10)
def render_pulse():
    P.render_rail("bot")
    P.render_command_center()
    snap = P.get_snap("bot_pulse", 10, lambda: {
        "state": P.fetch_state(), "history": P.fetch_history(),
        "risk": P.fetch_risk(), "model": P.fetch_model(),
        "system": P.fetch_system()})
    state, history = snap.get("state"), snap.get("history")
    risk, model = snap.get("risk"), snap.get("model")
    st.sidebar.caption(f"{P.BOTS[P.current_bot()]} · {datetime.now().strftime('%H:%M:%S')}")
    if not state:
        P.render_watchdogs(risk, snap.get("system"))
        st.error(f"🚨 {P.BOTS[P.current_bot()]} unreachable — runner or state file down.")
        return
    P.render_hero(state, history, risk)
    P.render_watchdogs(risk, snap.get("system"))
    P.render_status_strip(risk, snap.get("system"), model)


@st.fragment(run_every=60)
def render_tables():
    snap = P.get_snap("bot_tables", 60, lambda: {
        "state": P.fetch_state(), "history": P.fetch_history(),
        "funnel": P.fetch_funnel()})
    state, history = snap.get("state"), snap.get("history")
    if not state:
        st.info(f"No state for {P.BOTS[P.current_bot()]} yet — runner still bootstrapping.")
        return
    positions = state.get("current_positions", [])
    if positions:
        st.markdown('<div class="inst-panel"><div class="panel-title">Tapes</div>',
                    unsafe_allow_html=True)
        syms = [p["symbol"] for p in positions if isinstance(p, dict) and p.get("symbol")]
        klines = P.fetch_klines_many(syms, 60)
        cols = st.columns(min(4, len(syms)))
        for i, pos in enumerate(positions):
            sym = pos["symbol"]
            kl = klines.get(sym) or []
            with cols[i % len(cols)]:
                if kl:
                    df = P.pd.DataFrame(kl)
                    fig = P.go.Figure()
                    fig.add_trace(P.go.Scatter(
                        x=list(range(len(df))), y=df["c"], mode="lines",
                        line=dict(color="#F0B90B", width=1.5), showlegend=False))
                    entry = pos.get("entry_price") or 0
                    if entry:
                        fig.add_hline(y=entry, line_dash="dash", line_color="#EAECEF",
                                      line_width=1)
                    if pos.get("tp"):
                        fig.add_hline(y=pos["tp"], line_dash="dot", line_color="#0ECB81",
                                      line_width=1)
                    if pos.get("sl"):
                        fig.add_hline(y=pos["sl"], line_dash="dot", line_color="#F6465C",
                                      line_width=1)
                    fig.update_layout(height=130, margin=dict(l=0, r=0, t=22, b=0),
                                      paper_bgcolor='rgba(0,0,0,0)', plot_bgcolor='rgba(0,0,0,0)',
                                      font_color="#848E9C", font_family='IBM Plex Sans',
                                      title=dict(text=f"{sym.replace('USDT', '')} {pos['side']}",
                                                 font=dict(size=11)),
                                      xaxis=dict(showgrid=False, showticklabels=False),
                                      yaxis=dict(showgrid=False, showticklabels=False))
                    st.plotly_chart(fig, width="stretch",
                                    config={"displayModeBar": False, "staticPlot": True})
                else:
                    st.caption(f"{sym} — candles pending.")
        st.markdown('</div>', unsafe_allow_html=True)
    dock = st.tabs(["Positions", "Closes"])
    with dock[0]:
        P.render_position_grid(state)
    with dock[1]:
        trades = ((history or {}).get("trades") or [])[-15:]
        if trades:
            df_t = P.pd.DataFrame([{
                "time": str(t.get("time", ""))[:19], "symbol": t.get("symbol"),
                "side": t.get("dir"), "reason": t.get("reason"),
                "pnl %": P.pd.to_numeric(t.get("pnl_pct"), errors="coerce"),
                "pnl $": P.pd.to_numeric(t.get("pnl_dollar"), errors="coerce"),
                "prob": P.pd.to_numeric(t.get("probability"), errors="coerce"),
            } for t in reversed(trades)])
            st.dataframe(df_t, width="stretch", hide_index=True)
        else:
            st.info(f"No closed trades for {P.BOTS[P.current_bot()]} yet — gate at 0.59, paper flow building.")


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_charts():
    show_bench = st.checkbox("BTC", value=True, key="bot_bench_toggle")
    snap = P.get_snap("bot_charts", P.REFRESH_INTERVAL, lambda: {
        "history": P.fetch_history(), "bench": P.fetch_benchmark(),
        "live": P.fetch_live_session()})
    history, bench = snap.get("history"), snap.get("bench")
    live = snap.get("live") or {}
    st.markdown('<div class="inst-panel"><div class="panel-title">NAV</div>',
                unsafe_allow_html=True)
    eq = (history or {}).get("equity_curve") or []
    live_curve = live.get("curve") or []
    src_note = "paper ledger"
    if len(live_curve) >= 2:
        df = P.pd.DataFrame([{"t": p.get("t"), "equity": p.get("e")}
                             for p in live_curve if isinstance(p, dict)])
        df["t"] = P.pd.to_datetime(df["t"], unit="s", errors="coerce", utc=True)
        df = df.dropna(subset=["t"]).sort_values("t")
        src_note = "live equity — Bybit mirror (sampled while dashboard open)"
    elif len(eq) >= 2:
        df = P.pd.DataFrame(eq)
        df["t"] = P.pd.to_datetime(df["t"] if "t" in df.columns else df.get("time"),
                                   errors="coerce", utc=True)
        df = df.dropna(subset=["t"]).sort_values("t")
    else:
        df = None
    if df is not None and len(df) >= 2:
        fig = P.px.line(df, x="t", y="equity", template="plotly_dark")
        fig.update_traces(line_color="#F0B90B", line_width=2, name="NAV")
        if show_bench and bench and bench.get("curve"):
            dfb = P.pd.DataFrame(bench["curve"])
            dfb["t"] = P.pd.to_datetime(dfb["t"], errors="coerce", utc=True)
            scale = (df["equity"].iloc[0] / 100.0) if len(df) else 1.0
            fig.add_scatter(x=dfb["t"], y=dfb["rebased"] * scale, mode="lines",
                            line=dict(color="#848E9C", width=1, dash="dash"), name="BTC B&H")
        last_px = float(df["equity"].iloc[-1])
        fig.add_hline(y=last_px, line_dash="dot", line_color="#F0B90B", line_width=1)
        P.slate_fig(fig)
        # Clamp x to the data window so a sparse post-reset curve cannot
        # pad the axis into adjacent days.
        _t0, _t1 = df["t"].min(), df["t"].max()
        if _t0 == _t1:
            _t0, _t1 = _t0 - P.pd.Timedelta(minutes=5), _t1 + P.pd.Timedelta(minutes=5)
        fig.update_layout(height=420, margin=dict(l=10, r=60, t=10, b=10),
                          yaxis=dict(side="right", showgrid=True, gridcolor="#1E2329"),
                          xaxis=dict(range=[_t0, _t1],
                              rangeselector=dict(buttons=[
                              dict(count=1, label="1H", step="hour", stepmode="backward"),
                              dict(step="all", label="ALL")]),
                              rangeslider=dict(visible=False)),
                          hovermode="x unified", showlegend=True)
        st.plotly_chart(fig, width="stretch")
        st.caption(f"curve source: {src_note}")
    else:
        st.info(f"NAV curve for {P.BOTS[P.current_bot()]} unavailable — equity history accumulating.")
    st.markdown('</div>', unsafe_allow_html=True)


def main():
    render_pulse()
    render_tables()
    render_charts()


if __name__ == "__main__":
    main()
