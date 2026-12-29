"""Phone / installed-app layer for the Streamlit dashboard.

Everything here is additive and the desktop layout is left exactly as it was:
  * MOBILE_CSS only exists inside @media (max-width: 768px). A normal Windows browser window never matches it.
  * APP_CSS only applies when the page was opened with ?app=1 (the "Open as app" shortcut / an installed PWA)
    and only on wide screens.
  * The PWA tags (manifest, icons, theme colour) are plain <head> additions; they change nothing visible.
"""
from __future__ import annotations

import streamlit as st

# --------------------------------------------------------------------------- phone layout (<= 768 px wide)
MOBILE_CSS = """
.st-key-pwa_shell {display:none !important;}
@media (max-width: 768px) {
  html, body {overscroll-behavior-y:contain; -webkit-text-size-adjust:100%;}
  html, body, .stApp, button, input, textarea, select {font-family:system-ui,-apple-system,'Segoe UI',Roboto,sans-serif !important;}
  .block-container {padding:.55rem .7rem calc(5.6rem + env(safe-area-inset-bottom)) !important; max-width:100% !important;}
  div[data-testid="stVerticalBlock"] {gap:.65rem;}
  input, textarea, select, [data-baseweb="select"] input {font-size:16px !important;}      /* no zoom-on-focus on iPhone */
  .stButton>button, .stDownloadButton>button {min-height:44px;}
  .ph .t {font-size:1.35rem;} .ph .s {font-size:.8rem;}
  .sec {margin:1rem 0 .2rem 0;}

  /* ---- columns: the base CSS pins every column to min-width:0, which switches off Streamlit's own phone stacking and leaves
          two-column screens (incident list + details) squeezed side by side. Restore it: 2 columns stack, 3+ go two per row.
          :where() keeps these rules at zero weight so the specific rules below (top bar, stat chips) still win. ---- */
  :where(div[data-testid="stHorizontalBlock"]) {flex-wrap:wrap !important;}
  :where(div[data-testid="stHorizontalBlock"]) > :where(div[data-testid="stColumn"]) {flex:1 1 100% !important; width:100% !important;}
  :where(div[data-testid="stHorizontalBlock"]:has(> div:nth-child(3))) > :where(div[data-testid="stColumn"]) {flex:1 1 calc(50% - 8px) !important; width:calc(50% - 8px) !important;}

  /* ---- top bar: logo + name on the left, refresh / data / LIVE on the right, one row ---- */
  div[data-testid="stHorizontalBlock"]:has(.brand) {flex-direction:row !important; flex-wrap:nowrap !important; align-items:center !important; gap:8px !important;}
  div[data-testid="stHorizontalBlock"]:has(.brand) > div[data-testid="stColumn"]:nth-child(1) {flex:1 1 auto !important; width:auto !important; min-width:0 !important;}
  div[data-testid="stHorizontalBlock"]:has(.brand) > div[data-testid="stColumn"]:nth-child(2) {flex:0 0 0 !important; width:0 !important; min-width:0 !important; overflow:visible !important; padding:0 !important;}
  div[data-testid="stHorizontalBlock"]:has(.brand) > div[data-testid="stColumn"]:nth-child(3) {flex:0 0 auto !important; width:auto !important; min-width:0 !important;}
  [data-testid="stColumn"]:has(.brand) [data-testid="stMarkdownContainer"] {margin:0 !important;}   /* Streamlit gives markdown a -16px bottom margin that pushes the logo below the buttons */
  .brand {gap:9px;} .brand .logo {width:34px; height:34px; border-radius:10px; font-size:1rem;}
  .brand .nm {font-size:1.05rem;} .brand .sb {display:none;}
  div[data-testid="stHorizontalBlock"]:has(.st-key-hdr_refresh):not(:has(.brand)) {flex-direction:row !important; flex-wrap:nowrap !important; gap:6px !important; align-items:center !important;}
  div[data-testid="stHorizontalBlock"]:has(.st-key-hdr_refresh):not(:has(.brand)) > div[data-testid="stColumn"] {flex:0 0 auto !important; width:auto !important; min-width:0 !important;}
  div[data-testid="stHorizontalBlock"]:has(.st-key-hdr_refresh):not(:has(.brand)) [data-testid="stPopover"] button [data-testid="stMarkdownContainer"] {display:none;}
  div[data-testid="stHorizontalBlock"]:has(.st-key-hdr_refresh):not(:has(.brand)) [data-testid="stPopover"] button {min-width:44px; padding:0 8px;}
  .st-key-hdr_refresh button {min-width:44px; height:40px;}
  /* ---- small-screen text: let labels wrap instead of being cut with "..." ---- */
  .stMarkdownEllipsis {white-space:normal !important; overflow:visible !important; text-overflow:clip !important; overflow-wrap:anywhere;}
  .kpi {height:auto !important;}
  .kpi .v, .kpi .s {white-space:normal !important; overflow:visible !important; text-overflow:clip !important; overflow-wrap:anywhere;}
  .st-key-ws_sev button {min-height:40px;}
  .modebar-container, .modebar {display:none !important;}      /* chart toolbar sits on top of chart titles on a phone and is not usable by touch anyway */
  .livebox {margin:0 !important; padding:0 10px; height:40px;}
  [data-testid="stColumn"]:has(.livebox) div:has(.livebox) {height:40px !important; min-height:40px !important; display:flex !important; align-items:center !important; margin:0 !important;}   /* only inside the LIVE chip's own column */
  .live {font-size:.64rem; letter-spacing:.06em;}
  .rule {margin:.4rem 0;}
  [data-testid="stPopoverBody"] {max-width:92vw !important;}

  /* ---- bottom tab bar (the six pages): icon above its label, never stacked on top of each other ---- */
  .st-key-nav {position:fixed !important; left:0; right:0; bottom:0; width:100% !important; z-index:1000;
    background:rgba(255,255,255,.97); border-top:1px solid var(--bd); box-shadow:0 -4px 18px rgba(20,33,61,.10);
    padding:5px 4px calc(5px + env(safe-area-inset-bottom)); margin:0 !important;}
  .st-key-nav [data-testid="stButtonGroup"], .st-key-nav div[role="radiogroup"], .st-key-nav > div {width:100% !important; max-width:100% !important;}
  .st-key-nav [data-testid="stButtonGroup"], .st-key-nav div[role="radiogroup"] {display:flex !important; flex-wrap:nowrap !important; justify-content:space-between !important; gap:2px !important;
    background:transparent !important; padding:0 !important; border-radius:0 !important; margin:0 !important;}
  .st-key-nav [role="radio"] {flex:1 1 0 !important; min-width:0 !important; display:flex !important; flex-direction:column !important; align-items:center !important; justify-content:center !important;
    gap:1px !important; padding:5px 0 4px !important; min-height:50px; border-radius:10px !important; overflow:hidden;}
  .st-key-nav [role="radio"] > *, .st-key-nav [role="radio"] [data-testid="stMarkdownContainer"] {display:flex !important; flex-direction:column !important; align-items:center !important; justify-content:center !important; width:100%; min-width:0;}
  .st-key-nav [role="radio"] p {font-size:.56rem !important; line-height:1.15 !important; margin:0 !important; white-space:nowrap !important; overflow:hidden; text-overflow:ellipsis; max-width:100%; text-align:center;}
  .st-key-nav [role="radio"] span {font-size:1.35rem !important; line-height:1 !important;}
  .st-key-nav [role="radio"]:hover {transform:none !important; box-shadow:none !important;}
  .st-key-nav [role="radio"] > div > span {display:flex !important; flex-direction:column !important; align-items:center !important; justify-content:center !important; gap:2px !important; width:100% !important;}
  .st-key-nav [role="radio"] [data-testid="stMarkdownContainer"] {width:100% !important; min-width:0 !important;}
  /* incident details: let the page scroll instead of a second fixed-height scroll box inside it */
  [data-testid="stColumn"]:has(.st-key-ws_list) + [data-testid="stColumn"] > [data-testid="stVerticalBlock"] > [data-testid="stLayoutWrapper"] {height:auto !important; max-height:none !important;}
  [data-testid="stColumn"]:has(.st-key-ws_list) + [data-testid="stColumn"] > [data-testid="stVerticalBlock"] > [data-testid="stLayoutWrapper"] > [data-testid="stVerticalBlock"] {height:auto !important; max-height:none !important; overflow:visible !important;}
  [data-testid="stLayoutWrapper"]:has(> .st-key-ws_list) {height:auto !important; max-height:360px !important;}
  .st-key-ws_list {max-height:360px !important;}      /* incident list is its own scroll box: keep it short so the details below are one swipe away */
  .st-key-ws_sev [data-testid="stButtonGroup"], .st-key-ws_sev div[role="radiogroup"] {flex-wrap:wrap !important; gap:6px !important;}

  /* ---- stat chips: two per row instead of one long column ---- */
  div[data-testid="stHorizontalBlock"]:has([class*="st-key-kc_"]) {flex-direction:row !important; flex-wrap:wrap !important; gap:8px !important;}
  div[data-testid="stHorizontalBlock"]:has([class*="st-key-kc_"]) > div[data-testid="stColumn"] {flex:1 1 calc(50% - 8px) !important; width:calc(50% - 8px) !important; min-width:calc(50% - 8px) !important;}
  [class*="st-key-kc_"] button, .threat {height:84px; min-height:84px;}
  .kpi {min-height:84px;}
  .kpi .v, [class*="st-key-kc_"] button p:nth-child(2) {font-size:1.35rem !important;}
  .threat .big {font-size:1.3rem;}
  .pp {padding:14px 16px;} .pp .big {font-size:1.6rem;}

  /* ---- lists, cards, dialogs ---- */
  .inc-card {padding:10px 12px; gap:10px;} .inc-card .rk {min-width:48px;} .inc-card .rk b {font-size:1.25rem;}
  div[data-testid="stPlotlyChart"] {padding:4px;}
  div[data-testid="stTabs"] button[data-baseweb="tab"] {padding:8px 10px; min-height:44px;}
  div[role="dialog"] {width:100vw !important; max-width:100vw !important; margin:0 !important; border-radius:16px 16px 0 0 !important; max-height:94vh;}
  .step {padding:14px 14px 14px 56px;} .tc {padding:14px 16px;}
}
@media (max-width: 380px) {
  .live {font-size:.58rem;} .brand .nm {font-size:.98rem;}
  .st-key-nav [role="radio"] p {font-size:.55rem !important;}
}
"""

# --------------------------------------------------------------------------- installed-app look on Windows (only with ?app=1, wide screens)
APP_CSS = """
@media (min-width: 769px) {
  html, body, .stApp, button, input, textarea {font-family:'Segoe UI Variable Text','Segoe UI',system-ui,sans-serif !important;}
  .block-container {padding-top:.7rem;}
  ::-webkit-scrollbar {width:10px; height:10px;} ::-webkit-scrollbar-track {background:transparent;}
  ::-webkit-scrollbar-thumb {background:#c9c5b9; border-radius:8px; border:2px solid var(--bg);} ::-webkit-scrollbar-thumb:hover {background:#a9a597;}
  [class*="st-key-kc_"] button:hover, [class*="st-key-pick_"] button:hover, .st-key-nav [role="radio"]:hover {transform:none !important;}
  body {user-select:none;} input, textarea, [data-testid="stDataFrame"], .ai-box, .stMarkdown {user-select:text;}
}
"""

# --------------------------------------------------------------------------- head tags so the browser can install it as an app
_PWA_JS = """
<script>
(function () {
  var d = document, h = d.head;
  function meta(n, c) { var m = h.querySelector('meta[name="' + n + '"]'); if (!m) { m = d.createElement('meta'); m.name = n; h.appendChild(m); } m.content = c; }
  function link(rel, href) { if (h.querySelector('link[rel="' + rel + '"]')) return; var l = d.createElement('link'); l.rel = rel; l.href = href; h.appendChild(l); }
  var vp = h.querySelector('meta[name="viewport"]');
  if (vp && vp.content.indexOf('viewport-fit') < 0) vp.content += ', viewport-fit=cover';
  meta('theme-color', '#0f766e');
  meta('mobile-web-app-capable', 'yes');
  meta('apple-mobile-web-app-capable', 'yes');
  meta('apple-mobile-web-app-title', 'SOC Triage');
  meta('apple-mobile-web-app-status-bar-style', 'default');
  link('manifest', '/app/static/manifest.webmanifest');
  link('apple-touch-icon', '/app/static/apple-touch-icon.png');
})();
</script>
"""


def is_app_mode() -> bool:
    """True when opened through the 'Open as app' shortcut / installed app (?app=1)."""
    try:
        return str(st.query_params.get("app", "")) == "1"
    except Exception:
        return False


def css() -> str:
    """Extra CSS to be merged into the dashboard's main <style> block (adds no extra page element)."""
    return MOBILE_CSS + (APP_CSS if is_app_mode() else "")


def inject_head_tags() -> None:
    """Add manifest / icons / theme colour once per session. Needs Streamlit >= 1.52 (st.html + JS); silently skipped otherwise."""
    if st.session_state.get("_pwa_tags"):
        return
    try:
        with st.container(key="pwa_shell"):                 # hidden by CSS: no layout gap
            st.html(_PWA_JS, unsafe_allow_javascript=True)
        st.session_state["_pwa_tags"] = True
    except Exception:
        st.session_state["_pwa_tags"] = True               # older Streamlit: the page still works, just not installable
