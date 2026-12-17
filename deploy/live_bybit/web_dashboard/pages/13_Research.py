"""Research — experiments, candidate, validation, lineage (read-only, never auto-deploy)."""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Research — {os.getenv('DASH_BOT_NAME', 'Alpha Command Center')}",
                   page_icon="🧬", layout="wide")
P.apply_theme()
P.consume_nav_target()


@st.fragment(run_every=P.REFRESH_INTERVAL)
def render_research():
    P.render_rail("research")
    P.render_command_center()
    st.markdown('<div class="inst-header"><div class="header-brand">RESEARCH CONTROL PLANE</div></div>',
                unsafe_allow_html=True)
    st.caption("Read-only lineage. Promotion is human-only via the existing model-promote control.")

    r = P.fetch_research() or {}
    if not r:
        st.error("Research unavailable — backend offline.")
        return

    c1, c2 = st.columns(2)
    with c1:
        st.markdown('<div class="inst-panel"><div class="panel-title">Candidate vs production</div>',
                    unsafe_allow_html=True)
        st.json(r.get("candidate") or {"status": "unavailable"})
        st.markdown('</div>', unsafe_allow_html=True)
    with c2:
        st.markdown('<div class="inst-panel"><div class="panel-title">Validation summaries</div>',
                    unsafe_allow_html=True)
        st.json(r.get("validation") or {})
        st.markdown('</div>', unsafe_allow_html=True)

    st.markdown('<div class="inst-panel"><div class="panel-title">Experiments tail (alpha4)</div>',
                unsafe_allow_html=True)
    exp = r.get("experiments_tail") or []
    if exp:
        st.json(exp)
    else:
        st.info("No experiment rows in the current tail.")
    st.markdown('</div>', unsafe_allow_html=True)

    for title, key in (("ADRs", "adr"), ("Docs", "docs"), ("Reproducibility", "reproducibility")):
        blk = r.get(key) or {}
        with st.expander(f"{title} ({len((blk.get('entries') or []))} listed)"):
            if blk.get("available"):
                st.json(blk.get("entries"))
            else:
                st.caption(f"⚪ NOT AVAILABLE: {blk.get('error', 'directory unreadable')}")


def main():
    render_research()


if __name__ == "__main__":
    main()
