"""Trade board — open trades with live P&L + pair candles (freqtrade-style).

View-only: force entry/exit buttons render disabled until the unified
runner (Phase 3) implements them safely in one place.
"""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Trades — {os.getenv('DASH_BOT_NAME', 'Alpha')}", page_icon="📋", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=10)
def render_board():
    P.render_rail("trades")
    P.render_command_center()
    b = P.current_bot()
    snap = P.get_snap("trades_board", 10, lambda: {
        "state": P.fetch_state(), "balance": P.fetch_balance()})
    state = snap.get("state") or {}
    positions = state.get("current_positions", []) or []
    bal = snap.get("balance") or {}
    st.markdown('<div class="inst-header"><div class="header-brand">TRADE BOARD</div>'
                '<div class="header-metrics"><div class="metric-pair">'
                '<span class="metric-label">book</span>'
                f'<span class="metric-value">${bal.get("committed_notional", 0):,.2f} / '
                f'free ${bal.get("free", 0):,.2f}</span></div></div></div>',
                unsafe_allow_html=True)
    if not positions:
        st.info(f"No open trades for {P.BOTS[b]} — gate at 0.59, paper flow building.")
        return
    df_t = P.pd.DataFrame([{
        "symbol": p.get("symbol"), "side": p.get("side"),
        "entry": p.get("entry_price"), "last": p.get("current_price"),
        "pnl $": round(p.get("pnl", 0), 4),
        "pnl %": round(p.get("pnl_pct", 0), 3),
        "TP": p.get("tp"), "SL": p.get("sl"),
        "age": p.get("age_bars"),
    } for p in positions if isinstance(p, dict)])
    st.dataframe(df_t, width="stretch", hide_index=True)
    st.caption("Force actions disabled — view-only until the unified runner implements them (Phase 3).")

    syms = [p.get("symbol") for p in positions
            if isinstance(p, dict) and p.get("symbol")]
    sel = st.selectbox("Chart pair", syms, key="board_pair")
    pos = next((p for p in positions if p.get("symbol") == sel), {})
    data = P.fetch_pair_candles(sel, 120)
    candles = (data or {}).get("candles") or []
    if len(candles) < 2:
        st.info(f"No stored candles for {sel} yet.")
        return
    df = P.pd.DataFrame(candles)
    _cfg = P.load_settings()
    fig = P.go.Figure(data=[P.go.Candlestick(
        x=list(range(len(df))), open=df["o"], high=df["h"],
        low=df["l"], close=df["c"], name=sel,
        increasing_line_color=_cfg.get("up_color", "#0ECB81"),
        decreasing_line_color=_cfg.get("down_color", "#F6465C"))])
    entry = pos.get("entry_price") or 0
    if entry:
        fig.add_hline(y=entry, line_dash="dash", line_color="#EAECEF",
                      line_width=1.5, annotation_text="entry")
    if pos.get("tp"):
        fig.add_hline(y=pos["tp"], line_dash="dot", line_color="#0ECB81",
                      line_width=1, annotation_text="TP")
    if pos.get("sl"):
        fig.add_hline(y=pos["sl"], line_dash="dot", line_color="#F6465C",
                      line_width=1, annotation_text="SL")
    ind = (data or {}).get("indicators") or {}
    if ind.get("ma_20"):
        fig.add_trace(P.go.Scatter(x=list(range(len(df))), y=ind["ma_20"],
                                   mode="lines", line=dict(color="#F0B90B", width=1),
                                   name="MA20"))
    P.slate_fig(fig)
    fig.update_layout(height=420, margin=dict(l=10, r=60, t=10, b=10),
                      yaxis=dict(side="right", showgrid=True, gridcolor="#1E2329"),
                      xaxis=dict(showgrid=False, rangeslider=dict(visible=False)),
                      hovermode="x unified", showlegend=True)
    st.plotly_chart(fig, width="stretch")
    if ind.get("rsi_14"):
        st.caption(f"RSI-14 (last): {ind['rsi_14'][-1]}")


def main():
    render_board()


if __name__ == "__main__":
    main()
