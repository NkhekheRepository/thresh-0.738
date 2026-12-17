"""Omega — the fleet advisor. Recommendations only; nothing applies itself."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Omega — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🔬", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_omega():
    P.render_rail("omega")
    P.render_command_center()

    snap = P.get_snap("omega_snap", P.REFRESH_INTERVAL, lambda: {
        "omega": P.fetch_omega(), "fleet": P.fetch_fleet()})

    st.markdown('<div class="inst-header"><div class="header-brand">OMEGA — FLEET ADVISOR</div></div>',
                unsafe_allow_html=True)
    P.render_pulse_tape(snap.get("fleet"))

    bundle = snap.get("omega") or {}
    report = bundle.get("report") or {}
    tunes = bundle.get("tunes") or {}
    history = bundle.get("history") or []

    if report.get("status") == "no-report":
        st.info("Omega has not published yet. It writes its first report within an hour of starting.")
        return

    st.caption(f"Advisory only · report {report.get('timestamp', '')[:19]} · "
               f"{report.get('recommendations', 0)} open recommendation(s)")

    for bot, name in P.BOTS.items():
        data = (report.get("bots") or {}).get(bot)
        if not data:
            continue
        th = data.get("threshold") or {}
        status = th.get("status", "?")
        tune = tunes.get(bot)
        with st.container(border=True):
            c1, c2 = st.columns([3, 1])
            c1.markdown(f"**{name}** · {data.get('trades', 0)} trades · "
                        f"spec t={th.get('current', '?')}")
            if tune and tune.get("threshold") is not None:
                c2.markdown(P.sev_pill("ok") + f" tuned → {tune['threshold']}",
                            unsafe_allow_html=True)
            if status == "recommend":
                st.markdown(f"Proposed **t={th['recommended']}** — {th.get('reason', '')}")
                b1, b2 = st.columns(2)
                if b1.button("Apply this tune", key=f"omega_apply_{bot}"):
                    ok = P.send_command(
                        "tune",
                        {"threshold": th["recommended"],
                         "reason": th.get("reason", "")[:200],
                         "updated_by": "dashboard-omega"}, bot=bot)
                    st.toast("Tune sent — applies next cycle." if ok
                             else "Send failed — backend unreachable.")
                if b2.button("Dismiss", key=f"omega_dismiss_{bot}"):
                    st.toast("Dismissed for this report cycle.")
            elif status == "hold-optimal":
                st.caption(f"Holding t={th.get('current')} — confirmed optimal "
                           f"(select ${th.get('select_pnl', 0):+.2f}, "
                           f"confirm ${th.get('confirm_pnl', 0):+.2f}).")
            elif status == "confirm-failed":
                st.caption(f"Candidate t={th.get('candidate')} failed confirmation "
                           f"(${th.get('confirm_pnl', 0):+.2f}) — holding "
                           f"t={th.get('current')}.")
            else:
                st.caption(f"Collecting evidence "
                           f"({data.get('trades', 0)} trades — needs 30).")
            if tune and tune.get("threshold") is not None \
                    and tune.get("threshold") != th.get("current"):
                if st.button(f"Revert to spec t={th.get('current')}",
                             key=f"omega_revert_{bot}"):
                    ok = P.send_command(
                        "tune",
                        {"threshold": th.get("current"),
                         "reason": "manual revert to spec",
                         "updated_by": "dashboard-omega"}, bot=bot)
                    st.toast("Revert sent." if ok else "Send failed.")
            bl = data.get("blacklist_candidates") or []
            if bl:
                st.caption("Losing symbols (10+ trades): " +
                           ", ".join(f"{x['symbol']} (${x['pnl']:+.2f})" for x in bl[:5]))
            buckets = (th.get("buckets") or {})
            if buckets:
                st.caption("Expectancy by entry bucket: " +
                           " · ".join(f"{k}: ${v.get('avg', 0):+.3f}/t ({v.get('n', 0)})"
                                      for k, v in sorted(buckets.items())))

    with st.expander("Run history"):
        if not history:
            st.caption("No passes recorded yet.")
        for h in reversed(history[-10:]):
            st.caption(f"{h.get('ts', '')[:19]} — {h.get('recommendations', 0)} "
                       f"recommendation(s) · " +
                       ", ".join(f"{b}:{v.get('status')}"
                                 for b, v in (h.get("per_bot") or {}).items()))

    st.markdown("### Autonomy")
    autonomy = bundle.get("autonomy") or {}
    scopes = autonomy.get("scopes") or {}
    armed = [k for k, v in scopes.items() if v] if autonomy.get("enabled") else []
    st.caption("Armed: " + (", ".join(armed) if armed else "none (advisory-only)") +
               " · reviewer: opencode · every action needs an approval sidecar")
    c1, c2, c3, c4 = st.columns(4)
    want_tunes = c1.checkbox("Tunes", value=scopes.get("tunes", False),
                             key="arm_tunes")
    want_bl = c2.checkbox("Blacklist", value=scopes.get("blacklist", False),
                          key="arm_bl")
    want_model = c3.checkbox("Model", value=scopes.get("model", False),
                             key="arm_model")
    if c4.button("Apply arming", key="arm_go"):
        res = P.set_autonomy(True, {"tunes": want_tunes, "blacklist": want_bl,
                                    "model": want_model})
        st.toast("Arming updated." if "error" not in res else f"Failed: {res}")
    if autonomy.get("enabled") and st.button("DISARM ALL (advisory-only)",
                                             key="disarm_go"):
        res = P.set_autonomy(False, {})
        st.toast("Disarmed." if "error" not in res else f"Failed: {res}")

    st.markdown("#### Pending review queue")
    pending = bundle.get("pending") or []
    if not pending:
        st.caption("Queue empty — nothing awaiting review.")
    for p in pending:
        with st.container(border=True):
            st.markdown(f"**{p.get('type')}** · {p.get('bot')} · "
                        f"`{p.get('id')}` · expires {p.get('expires_at', '')[:16]}")
            st.caption(str(p.get("action")) + " · " + str(p.get("evidence"))[:300])

    st.markdown("#### Active blacklists (operator remove)")
    blacklists = bundle.get("blacklists") or {}
    any_bl = False
    for bot, syms in blacklists.items():
        for sym in sorted(syms or {}):
            any_bl = True
            cc1, cc2 = st.columns([3, 1])
            cc1.caption(f"{bot}: {sym} — "
                        f"{(syms[sym] or {}).get('reason', '')[:120]}")
            if cc2.button("Remove", key=f"blrm_{bot}_{sym}"):
                res = P.remove_blacklist(bot, sym)
                st.toast(f"{sym} removed." if res.get("status") == "success"
                         else f"Failed: {res}")
    if not any_bl:
        st.caption("No active blacklists.")

    with st.expander("Autonomy ledger (latest decisions)"):
        for e in reversed(bundle.get("autonomy_tail") or []):
            st.caption(f"{e.get('ts', '')[:19]} · {e.get('event')} · "
                       f"{e.get('bot', '')} {e.get('symbol', e.get('threshold', ''))}")


def main():
    render_omega()


if __name__ == "__main__":
    main()
