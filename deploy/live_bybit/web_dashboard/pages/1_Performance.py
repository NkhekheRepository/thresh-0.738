"""Performance tearsheet — fund-style P&L analysis for a principal audience.

Every ratio ships with its basis; annualized figures are withheld (with reason)
until the window supports them. Thin-data states over impressive-looking noise.
"""
import streamlit as st
import os
import pandas as pd
import plotly.express as px
import panels as P

st.set_page_config(page_title=f"Performance — {os.getenv('DASH_BOT_NAME', 'Alpha 3')}", page_icon="📈", layout="wide")
P.apply_theme()
P.consume_nav_target()


def _fmt_pct(v):
    return f"{v * 100:+.2f}%" if isinstance(v, (int, float)) else "—"


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_performance():
    P.render_rail("perf")
    P.render_command_center()
    st.sidebar.markdown("---")
    do_refresh = st.sidebar.button("🔄 Refresh now", width="stretch")
    freq = st.sidebar.selectbox("Bar frequency", ["1H", "15m", "1D", "raw"],
                                index=0, key="perf_freq")

    sk = P.snap_key(f"perf_{freq}")
    snap = P.get_snap(f"perf_{freq}", P.REFRESH_INTERVAL, lambda: {
        "p": P.fetch_performance(freq), "b": P.fetch_benchmark()},
        force=do_refresh)
    p, b = snap.get("p"), snap.get("b")

    st.markdown('<div class="inst-header"><div class="header-brand">PERFORMANCE TEARSHEET</div>'
                '<div class="header-metrics"><div class="metric-pair">'
                '<span class="metric-label">freq</span>'
                f'<span class="metric-value">{freq}</span></div></div></div>',
                unsafe_allow_html=True)

    if not p:
        st.error("Performance engine unreachable. Check the backend.")
        return

    m = p.get("method", {})
    if not m.get("annualized_credible", True):
        st.markdown(f'<div class="banner banner-amber"><b>Preliminary figures.</b> '
                    f'{m.get("withheld", "")} Annualized ratios appear after 30 days.</div>',
                    unsafe_allow_html=True)

    c1, c2, c3, c4, c5 = st.columns(5)
    with c1:
        st.metric("NAV", f"${p.get('nav_end', 0):,.2f}")
    with c2:
        st.metric("Total return", _fmt_pct(p.get("total_return")))
    with c3:
        st.metric("CAGR", _fmt_pct(p.get("cagr")) if p.get("cagr") is not None else "n/a")
    with c4:
        st.metric("Max drawdown", f"{(p.get('max_dd') or 0) * 100:.2f}%")
    with c5:
        st.metric("Calmar", f"{p.get('calmar'):.2f}" if p.get("calmar") is not None else "n/a")
    st.caption(f"Window {p.get('window_start', '')[:16]} → {p.get('window_end', '')[:16]} UTC · "
               f"{p.get('n_points')} points · basis: {m.get('calendar')}, rf {m.get('risk_free')}")

    st.markdown('<div class="inst-panel"><div class="panel-title">Net asset value vs BTC buy-and-hold (rebased 100)</div>',
                unsafe_allow_html=True)
    curve = p.get("nav_curve") or []
    if curve:
        df = pd.DataFrame(curve)
        df["t"] = pd.to_datetime(df["t"])
        fig = px.line(df, x="t", y="rebased", template="plotly_dark")
        fig.update_traces(line_color="#F0B90B", line_width=2, name="Strategy NAV")
        if b and b.get("curve"):
            dfb = pd.DataFrame(b["curve"])
            dfb["t"] = pd.to_datetime(dfb["t"])
            fig.add_scatter(x=dfb["t"], y=dfb["rebased"], mode="lines",
                            line=dict(color="#848E9C", width=1, dash="dash"), name="BTC B&H")
        P.slate_fig(fig)
        st.plotly_chart(fig, width="stretch")
        ex = (b or {}).get("excess_return")
        st.markdown(f"Strategy {_fmt_pct(p.get('total_return'))} · BTC "
                    f"{_fmt_pct((b or {}).get('btc_return'))} · "
                    f"**Excess {_fmt_pct(ex) if ex is not None else '—'}**"
                    + (f" (BTC window: {(b or {}).get('window_start', '')[:16]} → "
                       f"{(b or {}).get('window_end', '')[:16]})" if b else " · benchmark unavailable"))
    else:
        st.info("NAV curve unavailable.")
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Underwater + drawdown episodes</div>',
                unsafe_allow_html=True)
    if curve:
        df = pd.DataFrame(curve)
        df["t"] = pd.to_datetime(df["t"])
        fig_u = px.area(df, x="t", y="underwater", template="plotly_dark")
        fig_u.update_traces(line_color="#EF4444", fillcolor="rgba(239,68,68,0.2)")
        P.slate_fig(fig_u)
        st.plotly_chart(fig_u, width="stretch")
    eps = p.get("dd_episodes") or []
    if eps:
        st.dataframe(pd.DataFrame([{
            "depth %": round(e.get("depth", 0) * 100, 2),
            "bars": e.get("bars"), "start": str(e.get("start"))[:16],
            "recovered": "yes" if e.get("recovered") else "open",
        } for e in eps]), width="stretch", hide_index=True)
    else:
        st.info("No underwater episodes in window.")
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Monthly returns</div>',
                unsafe_allow_html=True)
    mat = p.get("monthly") or {}
    if mat:
        df_m = pd.DataFrame.from_dict(mat, orient="index").sort_index()
        st.dataframe(df_m.style.format("{:+.2%}", na_rep="·"), width="stretch")
    else:
        st.info("Monthly matrix needs a multi-month window. Check back as history accrues.")
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Trade economics (closed trades)</div>',
                unsafe_allow_html=True)
    te = p.get("trade_econ") or {}
    if te and te.get("n"):
        k1, k2, k3, k4, k5 = st.columns(5)
        with k1:
            st.metric("Trades", f"{te.get('n')}")
        with k2:
            st.metric("Payoff ratio", f"{te.get('payoff'):.2f}" if te.get("payoff") else "—")
        with k3:
            st.metric("Expectancy $", f"{te.get('expectancy', 0):+.4f}")
        with k4:
            st.metric("Profit factor", f"{te.get('profit_factor'):.2f}" if te.get("profit_factor") else "—")
        with k5:
            st.metric("Est. fee drag $", f"{te.get('fee_drag_est', 0):.2f}")
        st.caption(f"Streaks — win {te.get('win_streak_max')}, loss {te.get('loss_streak_max')} · "
                   f"Fees: {te.get('fee_method', '')}")
        d1, d2 = st.columns(2)
        with d1:
            st.markdown("Long vs short")
            bd = te.get("by_direction") or {}
            if bd:
                df_d = pd.DataFrame.from_dict(bd, orient="index")
                st.dataframe(df_d.style.format("{:.4f}", na_rep="—"), width="stretch")
        with d2:
            st.markdown("By exit reason")
            br = te.get("by_reason") or {}
            if br:
                df_r = pd.DataFrame.from_dict(br, orient="index")
                st.dataframe(df_r.style.format("{:.4f}", na_rep="—"), width="stretch")
    else:
        st.info("No closed trades yet.")
    st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">When we make money (UTC)</div>',
                unsafe_allow_html=True)
    by_h = (te.get("by_hour") or {}) if te else {}
    total_h = sum((v.get("n") or 0) for v in by_h.values())
    if te and total_h >= 50:
        mode = st.radio("Exits", ["All", "TP/SL only"], horizontal=True,
                        key="tod_exits")
        src = (te.get("by_hour_barrier") or {}) if mode == "TP/SL only" else by_h
        rows = []
        for hh in range(24):
            v = src.get(str(hh)) or {}
            rows.append({"hour": hh,
                         "label": f"{hh:02d}:00",
                         "n": int(v.get("n") or 0),
                         "pnl": float(v.get("pnl") or 0.0),
                         "win_rate": float(v.get("win_rate") or 0.0),
                         "avg": float(v.get("avg") or 0.0)})
        df_h = pd.DataFrame(rows)
        # 24-hour dial: expectancy by hour, green/red by sign.
        import plotly.graph_objects as go
        colors = ["#0ECB81" if x >= 0 else "#F6465C" for x in df_h["avg"]]
        dial = go.Figure(go.Barpolar(
            r=df_h["avg"].abs(), theta=df_h["hour"] * 15,
            width=[14] * 24, marker_color=colors, opacity=0.85,
            hovertemplate="hour %{theta}° (%{customdata})<br>avg $%{r:.4f}<extra></extra>",
            customdata=df_h["label"]))
        dial.update_layout(template="plotly_dark", showlegend=False,
                           polar=dict(radialaxis=dict(showticklabels=False),
                                      angularaxis=dict(direction="clockwise",
                                                       rotation=90,
                                                       tickmode="array",
                                                       tickvals=[h * 15 for h in range(0, 24, 3)],
                                                       ticktext=[f"{h:02d}" for h in range(0, 24, 3)])))
        P.slate_fig(dial)
        st.plotly_chart(dial, width="stretch")
        good = df_h[(df_h["n"] >= 5) & (df_h["avg"] > 0)].sort_values("pnl", ascending=False)
        bad = df_h[(df_h["n"] >= 5) & (df_h["avg"] <= 0)].sort_values("pnl")
        st.markdown("Best (UTC): **{}** · Avoid (UTC): **{}**".format(
            ", ".join(good["label"].head(3)) or "—",
            ", ".join(bad["label"].head(6)) or "—"))
        saved = float((-bad["pnl"]).sum())
        st.caption(f"Blocking the avoid hours would have kept ${saved:+.2f} "
                   f"in this window (informative only — no filter is live).")
        df_plot = df_h.copy()
        df_plot["color"] = ["#0ECB81" if x >= 0 else "#F6465C" for x in df_plot["pnl"]]
        fig_h = px.bar(df_plot, x="label", y="pnl", template="plotly_dark",
                       labels={"label": "hour (UTC)", "pnl": "net $"})
        fig_h.update_traces(marker_color=df_plot["color"].tolist())
        P.slate_fig(fig_h)
        st.plotly_chart(fig_h, width="stretch")
        fig_w = px.bar(df_plot, x="label", y="win_rate", template="plotly_dark",
                       labels={"label": "hour (UTC)", "win_rate": "win rate"})
        fig_w.update_traces(marker_color="#F0B90B")
        P.slate_fig(fig_w)
        st.plotly_chart(fig_w, width="stretch")
        st.caption(f"Hours in UTC · n={total_h} closed trades · "
                   f"exit timestamps ≈ entry + hold (0–100 min earlier).")
    else:
        st.info(f"Not enough trades yet for an hourly read (n={total_h}, need 50).")
    st.markdown('</div>', unsafe_allow_html=True)


def main():
    render_performance()


if __name__ == "__main__":
    main()
