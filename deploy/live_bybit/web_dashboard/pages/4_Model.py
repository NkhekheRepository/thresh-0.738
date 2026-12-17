"""Signal model — gate, features, training honesty, weekly candidate."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Model — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🧠", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_model():
    P.render_rail("model")
    P.render_command_center()
    st.sidebar.markdown("---")
    do_refresh = st.sidebar.button("🔄 Refresh now", width="stretch")

    snap = P.get_snap("model_snap", P.REFRESH_INTERVAL, lambda: {
        "model": P.fetch_model(), "candidate": P.fetch_candidate(),
        "omega": P.fetch_omega()}, force=do_refresh)
    st.markdown('<div class="inst-header"><div class="header-brand">MODEL — SIGNAL GATE</div></div>',
                unsafe_allow_html=True)
    model = snap.get("model") or {}
    cal = model.get("calibration") or {}
    bot = model.get("calibration_bot") or P.current_bot()
    if cal.get("method") in ("platt", "pooled"):
        src = "pooled fleet map" if cal.get("method") == "pooled" else "own closed trades"
        st.caption(f"{P.BOTS.get(bot, bot)} gate: shared RF score + {bot}-specific "
                   f"{cal.get('method')} calibration fit on {cal.get('n')} {src}.")
    elif cal:
        st.caption(f"{P.BOTS.get(bot, bot)} gate: shared RF score, calibration unavailable "
                   f"({cal.get('method')}) — raw probability used.")
    else:
        st.caption("Shared RF signal score; per-bot calibration map not loaded.")
    P.render_model_card(model)
    if cal.get("method") in ("platt", "pooled"):
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Calibration", str(cal.get("method")).title())
        c2.metric("Fit n", f"{cal.get('n', 0):,}")
        c3.metric("Brier raw", f"{cal.get('brier_raw')}")
        c4.metric("Brier calibrated", f"{cal.get('brier_cal')}")
        st.caption(f"Map fit {str(cal.get('fitted_ts') or '')[:19]} · "
                   f"raw prob band {cal.get('min_prob')}–{cal.get('max_prob')}"
                   f"{' · THIN sample' if cal.get('thin') else ''}")

    st.markdown("### Weekly candidate")
    cand = snap.get("candidate") or {}
    if cand.get("status") == "ok":
        c = cand.get("candidate") or {}
        prod = cand.get("production") or {}
        worthy = cand.get("promote_worthy")
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Candidate OOF AUC", f"{c.get('oof_auc', 0):.4f}",
                  f"{(c.get('oof_auc', 0) or 0) - (prod.get('oof_auc') or 0):+.4f} vs prod")
        k2.metric("Production OOF AUC", f"{prod.get('oof_auc') or 0:.4f}")
        k3.metric("Candidate threshold", f"{c.get('threshold', 0):.2f}")
        k4.metric("Trained on", f"{c.get('n_samples', 0):,} samples")
        st.caption(f"Built {c.get('artifact_mtime', '')[:19]} · "
                   f"{c.get('model_type', '?')} · {c.get('n_features', '?')} features")
        if worthy:
            st.markdown(P.sev_pill("ok") + " promote-worthy — ties or beats production.",
                        unsafe_allow_html=True)
        else:
            st.markdown(P.sev_pill("warning") + " trails production — promotion not advised.",
                        unsafe_allow_html=True)
            st.caption(cand.get("note", ""))
        confirm = st.checkbox("I understand runners load the model once at startup — "
                              "a unified restart is required after promoting.",
                              key="promote_confirm")
        if st.button("Promote candidate to production", disabled=not confirm,
                     key="promote_go"):
            with st.spinner("Backing up production and promoting..."):
                res = P.promote_model()
            if res.get("status") == "success":
                st.success(res.get("message", "Promoted.") +
                           f" Backup: {res.get('backup_ts')}.")
                st.toast("Promoted — restart unified to apply.")
            else:
                st.error(res.get("detail", "Promotion failed."))
    else:
        st.caption(cand.get("note") or "No candidate published yet.")
        try:
            m = ((snap.get("omega") or {}).get("report") or {}).get("model") or {}
            st.caption(f"Retrain gate: model {m.get('age_days', '?')} days old · "
                       f"{m.get('fleet_trades', '?')} fleet trades · "
                       f"ready={m.get('retrain_ready')}")
        except Exception:
            pass


def main():
    render_model()


if __name__ == "__main__":
    main()
