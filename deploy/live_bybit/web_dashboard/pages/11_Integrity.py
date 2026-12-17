"""Integrity — expected vs runtime parameters, artifact visibility (read-only)."""
import streamlit as st
import os
import pandas as pd
import panels as P

st.set_page_config(page_title=f"Integrity — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🛡️", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_integrity():
    P.render_rail("integrity")
    P.render_command_center()
    st.markdown('<div class="inst-header"><div class="header-brand">MODEL / RUNNER INTEGRITY</div></div>',
                unsafe_allow_html=True)

    integ = P.fetch_integrity() or {}
    if not integ:
        st.error("Integrity unavailable — backend offline.")
        return
    st.caption(f"{str(integ.get('timestamp', ''))[:19]} · status {integ.get('status')} · {integ.get('note', '')}")
    rows = integ.get("rows") or []
    if rows:
        df = pd.DataFrame([{"Parameter": r.get("parameter"), "Expected": str(r.get("expected")),
                            "Runtime": str(r.get("runtime")), "Status": r.get("status"),
                            "Evidence": r.get("evidence")} for r in rows])
        st.dataframe(df, width="stretch", hide_index=True)
        bad = [r for r in rows if r.get("status") == "MISMATCH"]
        if bad:
            st.error(f"MODEL/RUNNER MISMATCH × {len(bad)}: " +
                     "; ".join(f"{r['parameter']} expected {r['expected']} runtime {r['runtime']}" for r in bad[:5]) +
                     " — display only; runtime values are never auto-changed.")
        else:
            st.success("No mismatches. Tune overrides are authorised mechanism, not faults.")
    else:
        st.warning("No integrity rows — config import failed (see first row).")


def main():
    render_integrity()


if __name__ == "__main__":
    main()
