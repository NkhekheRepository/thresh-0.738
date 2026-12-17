"""Alpha Command Center — fleet-first home page.

Home shows ALL bots at a glance: fleet hero ribbon (combined NAV),
fleet table (one row per bot, click-through to detail), attention rail
(bots needing action only). Per-bot detail lives on the sub-pages, which
follow session_state["bot"].
"""
import streamlit as st
from datetime import datetime
import panels as P

st.set_page_config(
    page_title="Alpha Command Center",
    page_icon="🏛️",
    layout="wide",
    initial_sidebar_state="expanded"
)

P.apply_theme()

if "bot" not in st.session_state:
    st.session_state["bot"] = P.DEFAULT_BOT

P.consume_nav_target()


def gov_pill(gov, halted):
    color = "#F6465C" if halted else {"GREEN": "#0ECB81", "YELLOW": "#F0B90B",
                                      "ORANGE": "#F6465C", "RED": "#F6465C",
                                      "BLACK": "#F6465C"}.get(gov, "#848E9C")
    return (f'<span style="background:{color}22;color:{color};'
            f'border:1px solid {color}55;border-radius:4px;'
            f'padding:1px 8px;font-size:12px;font-weight:600;">{gov}</span>')


def dd_bar(dd):
    pct = min(100.0, max(0.0, dd * 100))
    color = "#0ECB81" if dd < 0.05 else "#F0B90B" if dd < 0.10 else "#F6465C"
    return (f'<div style="background:#1E2329;border-radius:3px;height:8px;'
            f'width:110px;"><div style="background:{color};height:8px;'
            f'border-radius:3px;width:{pct:.0f}%;"></div></div>'
            f'<span style="font-size:12px;color:#848E9C;">{dd*100:.1f}%</span>')


def age_text(sec):
    if sec is None:
        return '<span style="color:#F6465C;">never</span>'
    if sec < 120:
        return f'<span style="color:#0ECB81;">{sec:.0f}s</span>'
    if sec < 600:
        return f'<span style="color:#F0B90B;">{sec/60:.0f}m</span>'
    return f'<span style="color:#F6465C;">{sec/60:.0f}m STALE</span>'


@st.fragment(run_every=30)
def render_fleet():
    P.render_rail("home")
    P.render_command_center()
    snap = P.fetch_fleet()
    st.sidebar.caption(datetime.now().strftime("%H:%M:%S"))
    if not snap or not snap.get("bots"):
        st.error("Fleet unreachable — backend offline. Start API :8000, then Refresh.")
        return
    # Phase 1 reconciliation discipline: totals must reconcile; UNKNOWN when empty.
    # Display-only — never auto-corrects (§4, §10). Missing endpoint -> UNKNOWN banner.
    try:
        _rec = P.fetch_reconciliation() or {}
    except Exception:
        _rec = {}
    _rstatus = (_rec or {}).get("status", "RECONCILIATION_UNKNOWN")
    if _rstatus == "RECONCILIATION_FAILURE":
        _bad = [c for c in (_rec.get("checks") or []) if c.get("status") == "RECONCILIATION_FAILURE"]
        _desc = "; ".join(f"{c.get('metric')}: expected {c.get('expected')} observed {c.get('observed')} diff {c.get('difference')}" for c in _bad[:4])
        st.error(f"RECONCILIATION_FAILURE — {_desc} · {str((_rec.get('timestamp') or ''))[:19]} · source GET /fleet (single call)")
    elif _rstatus == "RECONCILIATION_UNKNOWN":
        st.warning("Reconciliation UNKNOWN — no reachable bots or endpoint unavailable. Totals are not verified.")
    else:
        st.caption(f"Reconciled · fleet totals = Σ bot totals · {str((_rec.get('timestamp') or ''))[:19]}")

    bots = snap["bots"]
    bots_all = list(bots)  # unfiltered copy for the alpha4+alpha8 shared ribbon
    _cfg = P.load_settings()
    _subset = set(_cfg.get("fleet_subset", list(P.BOTS)))
    show = st.multiselect("Bots on board", list(P.BOTS),
                          default=[b for b in P.BOTS if b in _subset],
                          format_func=P.BOTS.get, key="fleet_subset")
    bots = [b for b in bots if b.get("bot") in show]
    live = [b for b in bots if b.get("reachable")]

    # ---- hero ribbon: combined fleet NAV ----
    st.markdown('<div class="inst-panel"><div class="panel-title">Fleet NAV</div>',
                unsafe_allow_html=True)
    c1, c2, c3, c4 = st.columns(4)
    _live_ok = bool(snap.get('live_reachable') and snap.get('live_equity'))
    # OPERATOR 2026-10-17: "Shared equity" is now the alpha4 + alpha8 pair —
    # the shared Binance wallet equity is NOT shown (legacy money + the
    # foreign XRP leg made it read ~$34 while both bots are fresh $20 books).
    _pair = {b.get("bot"): b for b in (bots_all or [])
             if b.get("bot") in ("alpha4", "alpha8") and b.get("reachable")}
    if len(_pair) == 2:
        _eq = float(_pair["alpha4"].get("equity", 0.0) or 0.0) + float(_pair["alpha8"].get("equity", 0.0) or 0.0)
        _un = float(_pair["alpha4"].get("unrealized", 0.0) or 0.0) + float(_pair["alpha8"].get("unrealized", 0.0) or 0.0)
        _op = int(_pair["alpha4"].get("open", 0) or 0) + int(_pair["alpha8"].get("open", 0) or 0)
        c1.metric("Shared equity", f"${_eq:,.2f}")
        c2.metric("Unrealized", f"${_un:+,.2f}")
        c3.metric("Open positions", f"{_op}")
        c4.metric("Worst DD", f"{max(float(_pair['alpha4'].get('drawdown', 0.0) or 0.0), float(_pair['alpha8'].get('drawdown', 0.0) or 0.0))*100:.1f}%")
        st.caption(f"alpha4 ${float(_pair['alpha4'].get('equity', 0.0) or 0.0):,.2f} + alpha8 ${float(_pair['alpha8'].get('equity', 0.0) or 0.0):,.2f} · alpha4 ◆ live on Bybit mirror · both fresh $20 books")
    elif _live_ok:
        c1.metric("Shared live equity", f"${snap.get('live_equity', 0):,.2f}")
        c2.metric("Unrealized (live)", f"${snap.get('live_unrealized_total', 0):+,.2f}")
        c3.metric("Open positions", f"{snap.get('total_open', 0)}")
        c4.metric("Worst DD", f"{snap.get('worst_drawdown', 0)*100:.1f}%")
        st.caption(f"wallet ${snap.get('live_wallet', 0):,.2f} · avail ${snap.get('live_available', 0):,.2f} · {snap.get('live_fetched_at', '')} · curve tail snaps paper-sum to live")
    else:
        c1.metric("Total equity", f"${snap.get('total_equity', 0):,.2f}")
        c2.metric("Unrealized", f"${snap.get('total_unrealized', 0):+,.2f}")
        c3.metric("Open positions", f"{snap.get('total_open', 0)}")
        c4.metric("Worst DD", f"{snap.get('worst_drawdown', 0)*100:.1f}%")
        st.caption("live offline — paper fallback")
    curve = snap.get("fleet_nav") or []
    if len(curve) >= 2:
        df = P.pd.DataFrame(curve)
        df["t"] = P.pd.to_datetime(df["t"], errors="coerce", utc=True)
        df = df.dropna(subset=["t"]).sort_values("t")
        fig = P.px.line(df, x="t", y="rebased", template="plotly_dark")
        fig.update_traces(line_color="#F0B90B", line_width=2, name="Fleet")
        P.slate_fig(fig)
        # Clamp x to the data window so a sparse post-reset curve cannot
        # pad the axis into adjacent days.
        _t0, _t1 = df["t"].min(), df["t"].max()
        if _t0 == _t1:
            _t0, _t1 = _t0 - P.pd.Timedelta(minutes=5), _t1 + P.pd.Timedelta(minutes=5)
        fig.update_layout(height=260, margin=dict(l=10, r=60, t=10, b=10),
                          yaxis=dict(side="right", showgrid=True, gridcolor="#1E2329",
                                     title="Rebased 100"),
                          xaxis=dict(title="", range=[_t0, _t1]),
                          hovermode="x unified", showlegend=False)
        st.plotly_chart(fig, width="stretch",
                        config={"displayModeBar": False})
    else:
        st.info("Fleet curve building — equity history accumulating.")
    st.markdown('</div>', unsafe_allow_html=True)

    # ---- regime gate strip (shadow, read-only) — alpha4/alpha8 scope leads ----
    _rg = {}
    try:
        _rg = P.fetch_regime_gate_a4a8() or {}
    except Exception:
        _rg = {}
    if _rg.get("status") != "OK":
        try:
            _rg = P.fetch_regime_gate() or {}
        except Exception:
            _rg = {}
    if _rg.get("status") == "OK":
        _cur = _rg.get("current") or {}
        _st = (_cur.get("state") or "?").upper()
        _col = "#F6465C" if _st == "VETO" else "#0ECB81"
        _icon = "✕ VETO" if _st == "VETO" else ("✓ KEEP" if _st == "KEEP" else f"? {_st}")
        _share = _cur.get("share")
        _sh = f"{_share * 100:.1f}%" if isinstance(_share, (int, float)) else "n/a"
        _verdict = str(_rg.get("verdict") or "PENDING")
        _sc_txt = "α4/8" if (_rg.get("scope") or []) == ["alpha4", "alpha8"] else "fleet"
        _age = ((_rg.get("files") or {}).get("state") or {}).get("age_sec")
        _age_txt = (f"rebuilt {_age / 60:.0f}m ago"
                    if isinstance(_age, (int, float)) and _age >= 90
                    else "rebuilt just now" if isinstance(_age, (int, float)) else "")
        _rg1, _rg2 = st.columns([8.4, 1.6])
        _rg1.markdown(
            f'<div style="background:#12161C;border:1px solid #2B3139;border-radius:4px;'
            f'padding:6px 12px;margin-bottom:1rem;font-size:0.85rem;">'
            f'<span style="color:#848E9C;font-size:0.72rem;font-weight:600;'
            f'letter-spacing:0.5px;">REGIME GATE · {_sc_txt} </span>'
            f'<span style="color:{_col};font-weight:700;">{_icon}</span> '
            f'<span style="color:#EAECEF;">2h {_sc_txt} share {_sh}</span> '
            f'<span style="color:#848E9C;">· {_verdict} · {_age_txt}</span>'
            f'</div>', unsafe_allow_html=True)
        with _rg2:
            try:
                st.page_link("pages/14_Regime_Gate.py", label="Open gate")
            except Exception:
                pass

    # ---- BTC regime observer strip (alpha4/alpha8, read-only) ----
    try:
        _br = P.fetch_btc_regime() or {}
    except Exception:
        _br = {}
    if _br.get("status") == "OK":
        _lv = _br.get("live") or {}
        _reg = str(_lv.get("regime") or "?").lower()
        _col = "#0ECB81" if _reg == "down" else ("#F6465C" if _reg == "up" else "#848E9C")
        _x = _lv.get("btc24h_pct")
        _xt = f"{_x:+.2f}%" if isinstance(_x, (int, float)) else "n/a"
        _ev4 = ((_br.get("bots") or {}).get("alpha4") or {}).get("evidence") or {}
        _ev8 = ((_br.get("bots") or {}).get("alpha8") or {}).get("evidence") or {}
        _br1, _br2 = st.columns([8.4, 1.6])
        _br1.markdown(
            f'<div style="background:#12161C;border:1px solid #2B3139;border-radius:4px;'
            f'padding:6px 12px;margin-bottom:1rem;font-size:0.85rem;">'
            f'<span style="color:#848E9C;font-size:0.72rem;font-weight:600;'
            f'letter-spacing:0.5px;">BTC REGIME </span>'
            f'<span style="color:{_col};font-weight:700;">{_xt} 24h</span> '
            f'<span style="color:#EAECEF;">alpha4 {_ev4.get("verdict", "PENDING")} '
            f'({_ev4.get("n_down", 0)}/{_ev4.get("n_up", 0)}) · alpha8 '
            f'{_ev8.get("verdict", "PENDING")} ({_ev8.get("n_down", 0)}/{_ev8.get("n_up", 0)})</span> '
            f'<span style="color:#848E9C;">· observe only</span>'
            f'</div>', unsafe_allow_html=True)
        with _br2:
            try:
                st.page_link("pages/15_BTC_Regime.py", label="Open BTC")
            except Exception:
                pass

    # ---- attention rail: bots needing action only ----
    needy = [b for b in live if b.get("halted") or b.get("kill_armed")
             or (b.get("state_age_sec") or 0) > 600
             or not b.get("trading_enabled", True)]
    if needy:
        st.markdown('<div class="inst-panel"><div class="panel-title">Needs attention</div>',
                    unsafe_allow_html=True)
        for b in needy:
            reasons = []
            if b.get("halted"):
                reasons.append(f"halted ({b.get('governor')})")
            if b.get("kill_armed"):
                reasons.append("kill armed")
            if not b.get("trading_enabled", True):
                reasons.append("paused")
            if (b.get("state_age_sec") or 0) > 600:
                reasons.append("stale feed")
            st.warning(f"**{b['name']}** — {', '.join(reasons)} | "
                       f"EQ ${b.get('equity', 0):,.2f} | DD {b.get('drawdown', 0)*100:.1f}%")
        st.markdown('</div>', unsafe_allow_html=True)

    # ---- fleet table ----
    st.markdown('<div class="inst-panel"><div class="panel-title">Bots</div>',
                unsafe_allow_html=True)
    for b in bots:
        if not b.get("reachable"):
            st.error(f"**{b.get('name', b.get('bot'))}** — backend cannot read its state file.")
            continue
        cols = st.columns([1.2, 1.4, 1.2, 1.6, 1.0, 0.9, 0.9, 0.8])
        cols[0].markdown(f"**{b['name']}**")
        pnl = b.get("net_pnl", 0)
        cols[1].markdown(f"${b.get('equity', 0):,.2f} "
                         f"(<span style=\"color:{'#0ECB81' if pnl >= 0 else '#F6465C'}\">"
                         f"{pnl:+,.2f}</span>)", unsafe_allow_html=True)
        cols[2].markdown(dd_bar(b.get("drawdown", 0)), unsafe_allow_html=True)
        cols[3].markdown(gov_pill(b.get("governor", "?"), b.get("halted", False)),
                         unsafe_allow_html=True)
        cols[4].caption(f"{b.get('open', 0)} open · {b.get('trades', 0)} trades · "
                        f"WR {b.get('win_rate', 0):.0f}%")
        cols[5].caption(f"{b.get('regime', '?')}")
        cols[6].markdown(age_text(b.get("state_age_sec")), unsafe_allow_html=True)
        if cols[7].button("Open", key=f"open_{b['bot']}", width="stretch"):
            P.jump_to_bot(b["bot"], "pages/0_Bot_Overview.py")
    st.markdown('</div>', unsafe_allow_html=True)
    # Reachability is a FLEET fact: numerator and denominator must both come
    # from the authoritative /fleet payload. Previously the denominator was the
    # operator-filtered row count, which rendered a misleading "9/8 reachable"
    # whenever the saved fleet_subset was smaller than the fleet.
    _fleet_total = len(snap.get("bots", []) or [])
    _fleet_ok = int(snap.get("n_reachable", 0) or 0)
    _subset_note = (f" · showing {len(bots)}/{_fleet_total} on board"
                    if len(bots) != _fleet_total else "")
    st.caption(f"Fleet snapshot {snap.get('timestamp', '')[:19]} · "
               f"{_fleet_ok}/{_fleet_total} reachable{_subset_note}")


def main():
    render_fleet()


if __name__ == "__main__":
    main()
