"""Settings — timezone, candle colors, fleet subset, notifications.

Persisted to dry_data/dashboard_settings.json (dashboard-owned file).
Candle colors apply to the trade board immediately; fleet subset seeds
the board filter; notifications are stored for future consumers.
"""
import streamlit as st
import os
import panels as P

st.set_page_config(page_title=f"Settings — {os.getenv('DASH_BOT_NAME', 'Alpha')}", page_icon="⚙️", layout="wide")
P.apply_theme()
P.consume_nav_target()


def main():
    P.render_rail("settings")
    st.markdown('<div class="inst-header"><div class="header-brand">SETTINGS</div></div>',
                unsafe_allow_html=True)
    cfg = P.load_settings()
    tz = st.selectbox("Timezone", ["UTC", "Africa/Johannesburg"],
                      index=["UTC", "Africa/Johannesburg"].index(cfg.get("timezone", "UTC"))
                      if cfg.get("timezone") in ("UTC", "Africa/Johannesburg") else 0)
    c1, c2 = st.columns(2)
    up = c1.color_picker("Up candles", cfg.get("up_color", "#0ECB81"))
    down = c2.color_picker("Down candles", cfg.get("down_color", "#F6465C"))
    subset = st.multiselect("Default fleet subset", list(P.BOTS),
                            default=[b for b in P.BOTS if b in cfg.get("fleet_subset", list(P.BOTS))],
                            format_func=P.BOTS.get)
    st.markdown("**Notifications (stored; consumed by future consumers)**")
    n = cfg.get("notifications", {})
    fills = st.checkbox("Fills", value=bool(n.get("fills", True)))
    halts = st.checkbox("Halts", value=bool(n.get("halts", True)))
    errors = st.checkbox("Errors", value=bool(n.get("errors", True)))
    if st.button("Save", width="stretch"):
        ok = P.save_settings({"timezone": tz, "up_color": up, "down_color": down,
                              "fleet_subset": subset,
                              "notifications": {"fills": fills, "halts": halts, "errors": errors}})
        st.success("Saved.") if ok else st.error("Save failed.")


def main_wrap():
    main()


if __name__ == "__main__":
    main_wrap()
