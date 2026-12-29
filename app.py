"""SOC Triage Platform - Streamlit dashboard (S4: Dashboard & Integration).

Run:  streamlit run app.py        (Windows / VS Code: .venv\\Scripts\\activate first)
"""
from __future__ import annotations

import html
import json
import logging
import numbers
import re
from datetime import timedelta

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import plotly.io as pio
import streamlit as st

from soc import ai_assistant, appshell, config, db, stats
from soc import telegram_notifier as tg
from soc.integration_check import health_report, run_checks

st.set_page_config(page_title="SOC Dashboard", page_icon=":material/shield:", layout="wide")


def _safe_px(fn):
    """A plotting-library incompatibility must never take a whole page down: draw a note instead."""
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception as e:
            logging.getLogger("soc.charts").warning("chart %s failed: %s: %s", fn.__name__, type(e).__name__, e)
            fig = go.Figure()
            fig.add_annotation(text=f"Chart unavailable ({type(e).__name__})", showarrow=False)
            return fig
    return wrapper


for _name in ("bar", "pie", "scatter", "area", "line"):
    if hasattr(px, _name):
        setattr(px, _name, _safe_px(getattr(px, _name)))

SEV_COLORS = {"Critical": "#c81e1e", "High": "#d9610b", "Medium": "#b7791f", "Low": "#15803d", "Unknown": "#6b7280"}
STATUS_COLORS = {"New": "#2563eb", "Investigating": "#7c3aed", "Escalated": "#db2777",
                 "Resolved": "#15803d", "False Positive": "#6b7280"}
STATE_COLORS = {"Connected": "#15803d", "Configured but not tested": "#b7791f", "Not configured": "#6b7280",
                "Disconnected": "#d9610b", "Error": "#c81e1e", "Disabled": "#6b7280"}
STATE_ICONS = {"Connected": "🟢", "Configured but not tested": "🟡", "Not configured": "⚪",
               "Disconnected": "🟠", "Error": "🔴", "Disabled": "⚪"}

ACCENTS = {"raw": "#2563eb", "total": "#0f766e", "open": "#b7791f", "crithigh": "#c81e1e", "avg": "#15803d",
           "tg_sent": "#15803d", "tg_failed": "#c81e1e", "ai_ok": "#7c3aed", "ai_not": "#6b7280"}
ICONS = {"raw": "sensors", "total": "inventory_2", "open": "mark_email_unread", "crithigh": "crisis_alert", "avg": "speed",
         "tg_sent": "check_circle", "tg_failed": "error", "ai_ok": "smart_toy", "ai_not": "hourglass_empty",
         "sev_Critical": "crisis_alert", "sev_High": "warning", "sev_Medium": "report", "sev_Low": "verified_user",
         "sev_Unknown": "help", "st_New": "fiber_new", "st_Investigating": "search", "st_Escalated": "trending_up",
         "st_Resolved": "task_alt", "st_False_Positive": "block"}
NAV_ICONS = {"Workspace": "space_dashboard", "Analytics": "insights", "Incidents": "table_rows", "Notifications": "notifications",
             "AI Assistant": "smart_toy", "System": "hub"}
ACCENTS.update({f"sev_{k}": v for k, v in SEV_COLORS.items()})
ACCENTS.update({f"st_{k.replace(' ', '_')}": v for k, v in STATUS_COLORS.items()})

pio.templates["soc"] = go.layout.Template(layout=dict(
    paper_bgcolor="#ffffff", plot_bgcolor="#ffffff",
    font=dict(color="#374151", family="Inter, Segoe UI, sans-serif", size=13),
    title=dict(font=dict(size=15, color="#14213d"), x=0.01),
    xaxis=dict(gridcolor="#eee9dc", zerolinecolor="#eee9dc", linecolor="#e5e0d3", title=dict(font=dict(size=12, color="#6b7280"))),
    yaxis=dict(gridcolor="#eee9dc", zerolinecolor="#eee9dc", linecolor="#e5e0d3", title=dict(font=dict(size=12, color="#6b7280"))),
    legend=dict(bgcolor="rgba(0,0,0,0)", orientation="h", y=-0.2),
    hoverlabel=dict(bgcolor="#ffffff", bordercolor="#0f766e", font=dict(color="#14213d")),
    colorway=["#0f766e", "#2563eb", "#7c3aed", "#d9610b", "#b7791f", "#db2777"],
))
pio.templates.default = "plotly_white+soc"


def plot(fig, container=st, **kw):
    """Chart with the SOC theme (theme=None stops Streamlit overriding our colours)."""
    try:                                   # whole-number counts get whole-number ticks (no 0.5 incidents)
        for axis, attr in (("y", "y"), ("x", "x")):
            vals = [v for t in fig.data if getattr(t, "type", "") == "bar" and getattr(t, "orientation", "v") == ("v" if axis == "y" else "h")
                    for v in (getattr(t, attr) if getattr(t, attr) is not None else []) if isinstance(v, numbers.Real)]
            if vals and max(vals) <= 6 and all(float(v).is_integer() for v in vals):
                getattr(fig, f"update_{axis}axes")(dtick=1)
    except Exception:
        pass
    fig.update_layout(paper_bgcolor="#ffffff", plot_bgcolor="#ffffff", bargap=0.5, legend_title_text="",
                      font=dict(family="Inter, Segoe UI, sans-serif", color="#14213d"), title_font=dict(size=15))
    try:
        if any(getattr(t, "type", "") not in ("pie", "indicator") for t in fig.data):
            fig.update_layout(legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="right", x=1))
        for ax in ("xaxis",):
            a = getattr(fig.layout, ax)
            if getattr(a, "type", None) == "category":          # long date axes: show ~7 evenly spaced labels
                cats = []
                for t in fig.data:
                    for v in (getattr(t, "x", None) if getattr(t, "x", None) is not None else []):
                        if v not in cats:
                            cats.append(v)
                if len(cats) > 8:
                    step = -(-len(cats) // 7)
                    fig.update_xaxes(tickmode="array", tickvals=cats[::step], tickangle=0)
    except Exception:
        pass
    container.plotly_chart(fig, use_container_width=True, theme=None, **kw)


CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Fraunces:opsz,wght@9..144,600;9..144,700&display=swap');
:root {--bg:#f4f1ea; --card:#ffffff; --card2:#fbfaf6; --bd:#e5e0d3; --tx:#14213d; --mu:#6b7280; --pr:#0f766e; --pr2:#14b8a6;
  --gold:#0f766e; --gold2:#0d9488; --ink:#14213d; --sh:0 1px 2px rgba(20,33,61,.05), 0 6px 20px rgba(20,33,61,.06);}
html, body, .stApp, button, input, textarea {font-family:'Inter','Segoe UI',system-ui,sans-serif !important;}
#MainMenu, footer, header[data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stDecoration"], [data-testid="stStatusWidget"] {visibility:hidden !important; height:0;}
section[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"], [data-testid="stExpandSidebarButton"] {display:none !important;}
.stApp {background:var(--bg); color:var(--tx);}
.block-container {padding-top:1.1rem; padding-bottom:3rem; max-width:1480px;}
h1, h2, h3 {color:var(--tx); font-weight:700 !important; letter-spacing:-.01em;}
div[data-testid="stHorizontalBlock"] {gap:14px !important; align-items:stretch;}
div[data-testid="stColumn"], div[data-testid="column"] {min-width:0 !important;}
div[data-testid="stVerticalBlock"] {gap:.8rem;}

/* ---------- top bar ---------- */
.brand {display:flex; align-items:center; gap:12px;}
.brand .logo {width:38px; height:38px; border-radius:11px; background:linear-gradient(135deg,#0f766e,#14b8a6); color:#fff; display:flex; align-items:center; justify-content:center;
  font-family:'Fraunces',serif; font-weight:700; font-size:1.1rem; box-shadow:0 4px 12px rgba(15,118,110,.35);}
.brand .nm {font-family:'Fraunces',serif; font-weight:700; font-size:1.25rem; color:var(--ink); line-height:1.1;}
.brand .sb {font-size:.68rem; color:var(--mu); letter-spacing:.06em; text-transform:uppercase;}
.rule {height:1px; background:var(--bd); margin:.2rem 0 .6rem 0;}
.st-key-hdr_refresh button{padding:0 !important;min-width:44px}
.st-key-nav [data-testid="stButtonGroup"] {justify-content:center;}
.st-key-nav div[role="radiogroup"] {gap:6px; justify-content:center; flex-wrap:wrap; background:#ebe7dc; padding:5px; border-radius:14px; width:fit-content; margin:0 auto;}
.st-key-nav div[role="radiogroup"] label {background:transparent; border:0; border-radius:10px; padding:7px 14px; transition:all .15s; cursor:pointer;}
.st-key-nav div[role="radiogroup"] label:hover {background:#f6f3ea;}
.st-key-nav div[role="radiogroup"] label:has(input:checked) {background:#ffffff; box-shadow:0 1px 3px rgba(20,33,61,.15);}
.st-key-nav div[role="radiogroup"] label:has(input:checked) p {color:var(--pr); font-weight:700;}
.st-key-nav div[role="radiogroup"] label p {color:#4b5563; font-size:.88rem; font-weight:600;}
.st-key-nav div[role="radiogroup"] label > *:not([data-testid="stMarkdownContainer"]):not(:has([data-testid="stMarkdownContainer"])) {display:none !important;}
[class*="st-key-hdr_"] button {border-radius:10px; background:var(--card); border:1px solid var(--bd); color:var(--ink);}
[class*="st-key-hdr_"] button:hover {border-color:var(--pr); color:var(--pr);}
.live {display:inline-flex; align-items:center; gap:7px; white-space:nowrap; padding:5px 12px; border-radius:999px; background:#e6f4f1; color:#0f766e; border:1px solid #b6e0d9; font-size:.7rem; font-weight:700; letter-spacing:.1em;}
.ai-steps {background:#fff; border:1px solid var(--bd); border-radius:12px; padding:14px 18px 8px 18px; margin:12px 0 10px 0; box-shadow:var(--sh);}
.ai-steps .t {font-weight:700; color:var(--tx); margin-bottom:6px;}
.ai-steps ol {margin:0; padding-left:22px;} .ai-steps li {padding:4px 0 6px 2px; color:#374151; line-height:1.45;}
.st-key-ws_list {overflow-x:hidden !important;}
.st-key-ws_list [data-testid="stVerticalBlock"] > div {flex-shrink:0;}
.livebox {height:40px; display:flex; align-items:center; justify-content:center; box-sizing:border-box; border-radius:10px; background:#e6f4f1; border:1px solid #b6e0d9; margin:0 0 16px 0;}
.livebox .live {background:transparent; border:0; padding:0;}
.live::before {content:""; width:7px; height:7px; border-radius:50%; background:#14b8a6; animation:pulse 1.8s infinite;}
.livebox.off {background:#ffffff; border-color:#e5e0d3;}
.live.off {color:#6b7280;}
.live.off::before {background:#94a3b8; animation:none;}
@keyframes pulse {50% {opacity:.3;}}
.pill {display:inline-flex; align-items:center; gap:6px; background:#e6f4f1; color:#0f766e; border:1px solid #b6e0d9; padding:4px 12px; border-radius:999px; font-size:.7rem; font-weight:700; letter-spacing:.1em;}

/* ---------- page title ---------- */
.ph {display:flex; align-items:baseline; gap:14px; margin:.2rem 0 .8rem 0; flex-wrap:wrap;}
.ph .t {font-family:'Fraunces',serif; font-size:1.7rem; font-weight:700; color:var(--ink); letter-spacing:-.01em;}
.ph .s {color:var(--mu); font-size:.88rem;}
.hero {display:none;}
.sec {display:flex; align-items:baseline; gap:12px; margin:1.4rem 0 .3rem 0;}
.sec .b {width:3px; height:1rem; border-radius:2px; background:var(--pr); align-self:center;}
.sec .h {font-size:.82rem; font-weight:700; color:var(--ink); text-transform:uppercase; letter-spacing:.14em;}
.sec .d {font-size:.78rem; color:var(--mu);}

/* ---------- stat chips (clickable) ---------- */
.kpi {min-height:92px; box-sizing:border-box; overflow:hidden; display:flex; flex-direction:column; justify-content:center; padding:12px 16px;
  background:var(--card); border:1px solid var(--bd); border-top:3px solid var(--accent,#0f766e); border-radius:14px; box-shadow:var(--sh);}
.kpi .l {color:var(--mu); font-size:.68rem; text-transform:uppercase; letter-spacing:.1em; font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
.kpi .v {color:var(--ink); font-size:1.7rem; font-weight:800; margin-top:3px; line-height:1.1; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
.kpi .s {color:var(--mu); font-size:.74rem; margin-top:2px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
[class*="st-key-kc_"] button {width:100%; height:92px; min-height:92px; box-sizing:border-box; padding:11px 14px; display:flex; flex-direction:column; align-items:flex-start; justify-content:center;
  text-align:left; overflow:hidden; background:var(--card); border:1px solid var(--bd); border-top:3px solid var(--pr); border-radius:14px; box-shadow:var(--sh);
  transition:transform .15s, box-shadow .15s; cursor:pointer;}
[class*="st-key-kc_"] button:hover {transform:translateY(-2px);}
[class*="st-key-kc_"] button:focus:not(:active) {outline:none;}
[class*="st-key-kc_"] button > div {width:100%; display:flex; flex-direction:column; align-items:flex-start;}
[class*="st-key-kc_"] button [data-testid="stMarkdownContainer"] {width:100%; display:flex !important; flex-direction:column !important; align-items:flex-start !important; text-align:left;}
[class*="st-key-kc_"] button [data-testid="stMarkdownContainer"] p {width:100%; display:block; margin:0 !important; line-height:1.15; text-align:left; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
[class*="st-key-kc_"] button p:nth-child(1) {color:var(--mu); font-size:.66rem; text-transform:uppercase; letter-spacing:.09em; font-weight:700; display:flex !important; align-items:center; gap:5px;}
[class*="st-key-kc_"] button p:nth-child(2) {color:var(--ink); font-size:1.55rem; font-weight:800; margin:3px 0 1px 0 !important;}
[class*="st-key-kc_"] button p:nth-child(3) {color:var(--mu); font-size:.72rem; font-weight:500;}

/* ---------- threat card ---------- */
.threat {height:92px; box-sizing:border-box; padding:12px 16px; border-radius:14px; color:#fff; box-shadow:var(--sh); display:flex; flex-direction:column; justify-content:center; overflow:hidden;}
.threat .k {font-size:.64rem; letter-spacing:.14em; text-transform:uppercase; opacity:.85; font-weight:700;}
.threat .big {font-family:'Fraunces',serif; font-size:1.65rem; font-weight:700; line-height:1.1; margin-top:2px;}
.threat .n {font-size:.74rem; opacity:.9; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}

/* ---------- master list ---------- */
[class*="st-key-pick_"] button {width:100%; min-height:84px; text-align:left; display:flex; flex-direction:column; align-items:flex-start; justify-content:center; padding:10px 14px;
  background:var(--card); border:1px solid var(--bd); border-left:5px solid #9ca3af; border-radius:12px; box-shadow:var(--sh); transition:all .12s;}
[class*="st-key-pick_"] button:hover {border-color:var(--pr); transform:translateX(2px);}
[class*="st-key-pick_"] button > div {width:100%; display:flex; flex-direction:column; align-items:flex-start;}
[class*="st-key-pick_"] button [data-testid="stMarkdownContainer"] {width:100%; display:flex !important; flex-direction:column !important; align-items:flex-start !important; text-align:left;}
[class*="st-key-pick_"] button [data-testid="stMarkdownContainer"] p {width:100%; display:block;}
div[data-testid="stMetricValue"] {font-size:1.35rem !important;}
[class*="st-key-pick_"] button p {margin:0 !important; text-align:left; line-height:1.25; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
[class*="st-key-pick_"] button p:nth-child(1) {font-size:.68rem; font-weight:700; letter-spacing:.07em; color:var(--mu); text-transform:uppercase;}
[class*="st-key-pick_"] button p:nth-child(2) {font-size:.95rem; font-weight:600; color:var(--ink); margin:2px 0 !important;}
[class*="st-key-pick_"] button p:nth-child(3) {font-size:.76rem; color:var(--mu);}
[class*="st-key-pick_"][class*="_sel"] button {background:#e6f4f1; border-color:var(--pr); box-shadow:0 0 0 1px var(--pr), var(--sh);}
[class*="st-key-open_"] button {border-radius:10px; background:var(--card); border:1px solid var(--bd); color:var(--pr); font-weight:600;}
[class*="st-key-open_"] button:hover {border-color:var(--pr); background:#f0faf8;}

/* ---------- cards, badges, panels ---------- */
.inc-card {background:var(--card); border:1px solid var(--bd); border-left:5px solid var(--c,#0f766e); border-radius:12px; padding:11px 16px; display:flex; align-items:center;
  justify-content:space-between; gap:14px; min-width:0; box-shadow:var(--sh);}
.inc-card > div:first-child {min-width:0; flex:1 1 auto;}
.inc-card .id {color:var(--mu); font-size:.74rem; font-weight:600; letter-spacing:.06em;}
.inc-card .ti {color:var(--ink); font-weight:600; font-size:.95rem; margin:3px 0; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
.inc-card .me {color:var(--mu); font-size:.78rem; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}
.inc-card .rk {text-align:center; min-width:60px;}
.inc-card .rk b {display:block; font-size:1.5rem; color:var(--c,#0f766e); line-height:1;}
.inc-card .rk span {color:var(--mu); font-size:.62rem; text-transform:uppercase; letter-spacing:.12em;}
.badge {display:inline-block; padding:2px 10px; border-radius:999px; font-size:.7rem; font-weight:700;}
.synthetic {display:inline-block; background:#fff7e0; color:#92400e; border:1px solid #f3d27a; padding:5px 14px; border-radius:8px; font-weight:600; font-size:.78rem; margin-bottom:.6rem;}
.ai-box {background:#f3faf8; border:1px solid #cfe8e3; border-left:4px solid var(--pr); color:var(--ink); padding:16px 18px; border-radius:12px; line-height:1.6;}

.posture {display:grid; grid-template-columns:1.1fr 2.2fr 1.2fr; gap:14px; margin:0 0 .4rem 0;}
.pp {background:var(--card); border:1px solid var(--bd); border-radius:14px; padding:16px 20px; box-shadow:var(--sh); min-width:0;}
.pp .k {color:var(--mu); font-size:.68rem; text-transform:uppercase; letter-spacing:.14em; font-weight:700;}
.pp .big {font-family:'Fraunces',serif; font-size:1.9rem; font-weight:700; line-height:1.15; margin-top:6px;}
.pp .n {color:var(--mu); font-size:.78rem; margin-top:4px;}
.sevbar {display:flex; height:12px; border-radius:999px; overflow:hidden; background:#ece8dc; margin:12px 0 10px 0; gap:2px;}
.sevbar span {display:block; height:100%;}
.legend {display:flex; flex-wrap:wrap; gap:6px 16px; font-size:.76rem; color:var(--mu);}
.legend i {display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:6px;}
.legend b {color:var(--ink);}
.mini {display:flex; justify-content:space-between; gap:10px; margin-top:8px;}
.mini div {flex:1; min-width:0;}
.mini .v {font-size:1.35rem; font-weight:800; color:var(--ink);}
.mini .l {font-size:.66rem; color:var(--mu); text-transform:uppercase; letter-spacing:.1em;}
@media (max-width:1000px) {.posture {grid-template-columns:1fr;}}

.flow {display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:14px;}
.step {position:relative; background:var(--card); border:1px solid var(--bd); border-radius:14px; padding:16px 18px 16px 62px; min-height:104px; box-shadow:var(--sh);}
.step .no {position:absolute; left:16px; top:16px; width:34px; height:34px; border-radius:50%; display:flex; align-items:center; justify-content:center; font-weight:800; color:#fff; background:linear-gradient(135deg,#0f766e,#14b8a6);}
.step .tt {color:var(--ink); font-weight:700; font-size:.98rem;}
.step .dd {color:var(--mu); font-size:.82rem; margin-top:4px; line-height:1.45;}
.step .tag {display:inline-block; margin-top:8px; font-size:.64rem; font-weight:700; letter-spacing:.1em; text-transform:uppercase; padding:2px 9px; border-radius:999px; border:1px solid var(--bd); color:var(--mu);}
.tag.det {color:#1d4ed8 !important; border-color:#93c5fd !important;} .tag.ai {color:#6d28d9 !important; border-color:#c4b5fd !important;}
.tag.hum {color:#b45309 !important; border-color:#fcd34d !important;} .tag.lab {color:#15803d !important; border-color:#86efac !important;}
.team {display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px;}
.tc {background:var(--card); border:1px solid var(--bd); border-top:3px solid var(--pr); border-radius:14px; padding:18px 20px; box-shadow:var(--sh);}
.tc .h {display:flex; align-items:center; gap:12px; margin-bottom:10px;}
.tc .s {font-family:'Fraunces',serif; font-size:1.5rem; color:var(--pr); font-weight:700;}
.tc .n {color:var(--ink); font-weight:700;} .tc .r {color:var(--mu); font-size:.8rem;}
.tc dl {margin:0;} .tc dt {color:var(--pr); font-size:.66rem; text-transform:uppercase; letter-spacing:.12em; margin-top:9px; font-weight:700;}
.tc dd {margin:2px 0 0 0; color:#374151; font-size:.84rem; line-height:1.5;}
.tc.me {box-shadow:0 0 0 2px var(--pr), var(--sh);}
.tie {display:grid; grid-template-columns:1fr auto 1fr; gap:18px; align-items:center;}
.tie .arrow {font-size:2rem; color:var(--pr);}
.rows {display:flex; flex-direction:column; gap:3px; background:#faf8f2; border:1px solid var(--bd); border-radius:12px; padding:12px; max-height:210px; overflow:hidden;}
.rows div {font-size:.74rem; color:var(--mu); font-family:ui-monospace,Consolas,monospace; border-bottom:1px dashed #e5e0d3; padding:2px 0;}
@media (max-width:1000px) {.flow, .team, .tie {grid-template-columns:1fr;} .tie .arrow {transform:rotate(90deg); text-align:center;}}

div[data-testid="stPlotlyChart"], div[data-testid="stPlotlyChart"] > div, div[data-testid="stPlotlyChart"] .js-plotly-plot, div[data-testid="stPlotlyChart"] .plot-container {background:#ffffff !important;}
div[data-testid="stPlotlyChart"] {background:var(--card); border:1px solid var(--bd); border-radius:14px; padding:8px; overflow:hidden; box-shadow:var(--sh);}
div[data-testid="stDataFrame"] {border:1px solid var(--bd); border-radius:12px; overflow:hidden;}
div[data-testid="stMetric"] {background:var(--card); border:1px solid var(--bd); border-radius:12px; padding:10px 14px;}
div[data-testid="stExpander"] details {background:var(--card); border:1px solid var(--bd); border-radius:12px;}
div[data-testid="stTabs"] button[data-baseweb="tab"] {font-weight:600; padding:8px 14px;}
div[role="dialog"] {border-radius:18px;}
.stButton>button[kind="primary"] {background:var(--pr); border:0; color:#fff; font-weight:700;}

/* ---------- main navigation: colored icons, solid active tab ---------- */
.st-key-nav [role="radio"] {background:transparent !important; border:1px solid transparent !important; border-radius:11px !important; padding:7px 14px !important; transition:all .15s;}
.st-key-nav [role="radio"] p {color:#374151 !important; font-weight:600 !important; font-size:.88rem !important;}
.st-key-nav [role="radio"]:hover {background:#ffffff !important; border-color:#e5e0d3 !important; transform:translateY(-1px); box-shadow:0 3px 10px rgba(20,33,61,.10);}
.st-key-nav [role="radio"][aria-checked="true"] {background:linear-gradient(135deg,#0f766e,#14958a) !important; border-color:#0f766e !important; box-shadow:0 4px 12px rgba(15,118,110,.35) !important;}
.st-key-nav [role="radio"][aria-checked="true"] p, .st-key-nav [role="radio"][aria-checked="true"] span {color:#ffffff !important;}
.st-key-nav [role="radio"]:nth-of-type(1)[aria-checked="false"] span {color:#0f766e !important;}
.st-key-nav [role="radio"]:nth-of-type(2)[aria-checked="false"] span {color:#2563eb !important;}
.st-key-nav [role="radio"]:nth-of-type(3)[aria-checked="false"] span {color:#c2410c !important;}
.st-key-nav [role="radio"]:nth-of-type(4)[aria-checked="false"] span {color:#b7791f !important;}
.st-key-nav [role="radio"]:nth-of-type(5)[aria-checked="false"] span {color:#7c3aed !important;}
.st-key-nav [role="radio"]:nth-of-type(6)[aria-checked="false"] span {color:#0e7490 !important;}
/* ---------- severity filter ---------- */
.st-key-ws_sev [role="radio"] {background:#fff !important; border:1px solid #e5e0d3 !important; border-radius:10px !important; padding:6px 14px !important; transition:all .15s;}
.st-key-ws_sev [role="radio"]::before {content:""; display:inline-block; box-sizing:border-box; flex:0 0 10px; width:10px; min-width:10px; max-width:10px; height:10px; min-height:10px; max-height:10px; aspect-ratio:1/1; border-radius:50%; margin-right:8px; background:#9ca3af;}
.st-key-ws_sev [role="radio"]:hover {transform:translateY(-1px); box-shadow:0 3px 10px rgba(20,33,61,.10);}
.st-key-ws_sev [role="radio"]:nth-of-type(1)::before {background:#0f766e;}
.st-key-ws_sev [role="radio"]:nth-of-type(1) p {color:#0f766e !important; font-weight:700 !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(1):hover {background:#0f766e14 !important; border-color:#0f766e !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(1)[aria-checked="true"] {background:#0f766e !important; border-color:#0f766e !important; box-shadow:0 4px 12px #0f766e59;}
.st-key-ws_sev [role="radio"]:nth-of-type(1)[aria-checked="true"] p {color:#fff !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(1)[aria-checked="true"]::before {background:#fff;}
.st-key-ws_sev [role="radio"]:nth-of-type(2)::before {background:#c81e1e;}
.st-key-ws_sev [role="radio"]:nth-of-type(2) p {color:#c81e1e !important; font-weight:700 !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(2):hover {background:#c81e1e14 !important; border-color:#c81e1e !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(2)[aria-checked="true"] {background:#c81e1e !important; border-color:#c81e1e !important; box-shadow:0 4px 12px #c81e1e59;}
.st-key-ws_sev [role="radio"]:nth-of-type(2)[aria-checked="true"] p {color:#fff !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(2)[aria-checked="true"]::before {background:#fff;}
.st-key-ws_sev [role="radio"]:nth-of-type(3)::before {background:#d9610b;}
.st-key-ws_sev [role="radio"]:nth-of-type(3) p {color:#d9610b !important; font-weight:700 !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(3):hover {background:#d9610b14 !important; border-color:#d9610b !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(3)[aria-checked="true"] {background:#d9610b !important; border-color:#d9610b !important; box-shadow:0 4px 12px #d9610b59;}
.st-key-ws_sev [role="radio"]:nth-of-type(3)[aria-checked="true"] p {color:#fff !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(3)[aria-checked="true"]::before {background:#fff;}
.st-key-ws_sev [role="radio"]:nth-of-type(4)::before {background:#b7791f;}
.st-key-ws_sev [role="radio"]:nth-of-type(4) p {color:#b7791f !important; font-weight:700 !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(4):hover {background:#b7791f14 !important; border-color:#b7791f !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(4)[aria-checked="true"] {background:#b7791f !important; border-color:#b7791f !important; box-shadow:0 4px 12px #b7791f59;}
.st-key-ws_sev [role="radio"]:nth-of-type(4)[aria-checked="true"] p {color:#fff !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(4)[aria-checked="true"]::before {background:#fff;}
.st-key-ws_sev [role="radio"]:nth-of-type(5)::before {background:#15803d;}
.st-key-ws_sev [role="radio"]:nth-of-type(5) p {color:#15803d !important; font-weight:700 !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(5):hover {background:#15803d14 !important; border-color:#15803d !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(5)[aria-checked="true"] {background:#15803d !important; border-color:#15803d !important; box-shadow:0 4px 12px #15803d59;}
.st-key-ws_sev [role="radio"]:nth-of-type(5)[aria-checked="true"] p {color:#fff !important;}
.st-key-ws_sev [role="radio"]:nth-of-type(5)[aria-checked="true"]::before {background:#fff;}
</style>
"""

_ACCENT_CSS = "".join(
    f'.st-key-kc_{t} button{{border-top-color:{c} !important;}}'
    f'.st-key-kc_{t} button p:nth-child(1) span{{color:{c} !important;}}'
    f'.st-key-kc_{t} button:hover{{border-color:{c} !important; box-shadow:0 10px 28px {c}40;}}'
    for t, c in ACCENTS.items())
_SEV_TINT = {"Critical": "#fdecec", "High": "#fff1e6", "Medium": "#fdf6e3", "Low": "#eaf6ee", "Unknown": "#f1f2f4"}
_SEV_CSS = "".join(
    f'[class*="st-key-pick_{k}_"] button{{border-left-color:{c} !important; background:linear-gradient(90deg,{_SEV_TINT[k]},#fff 70%) !important;}}'
    f'[class*="st-key-pick_{k}_"] button p:nth-child(1){{color:{c} !important;}}'
    f'[class*="st-key-pick_{k}_"][class*="_sel"] button{{background:{_SEV_TINT[k]} !important; border-color:{c} !important; box-shadow:0 0 0 1px {c}, var(--sh) !important;}}'
    f'.st-key-kc_sev_{k} button{{background:linear-gradient(180deg,{_SEV_TINT[k]},#fff) !important; border-color:{c}55 !important;}}'
    f'.st-key-kc_sev_{k} button p:nth-child(2){{color:{c} !important;}}'
    for k, c in SEV_COLORS.items())
st.markdown(CSS.replace("</style>", _ACCENT_CSS + _SEV_CSS + appshell.css() + "</style>"), unsafe_allow_html=True)
appshell.inject_head_tags()      # manifest + icons so phones / Edge can install it as an app (no visible change)

# ================================================================== helpers
def esc(v) -> str:
    """HTML-escape anything that came from logs/alerts before putting it in unsafe HTML."""
    return html.escape("" if v is None else str(v))


def badge(text: str, color: str) -> str:
    return (f'<span class="badge" style="background:{color}26;color:{color};'
            f'border:1px solid {color}55">{esc(text)}</span>')


def kpi(col, label, value, sub="", accent="#38bdf8"):
    tint = next((_SEV_TINT[k] for k, c in SEV_COLORS.items() if c.lower() == str(accent).lower()), "#fff")
    col.markdown(f'<div class="kpi" style="--accent:{accent}; background:linear-gradient(180deg,{tint},#fff); color-scheme:light"><div class="l">{esc(label)}</div>'
                 f'<div class="v" style="color:{accent if tint != "#fff" else "var(--ink)"}">{esc(value)}</div><div class="s">{esc(sub)}</div></div>', unsafe_allow_html=True)


def hero(title: str, subtitle: str = "", live: bool = False) -> None:
    if st.session_state.get("_nohero"):
        return
    pill = '<span class="live">LIVE</span>' if live else ""
    st.markdown(f'<div class="ph"><span class="t">{esc(title)}</span><span class="s">{esc(subtitle)}</span>{pill}</div>',
                unsafe_allow_html=True)


def section(title: str, desc: str = "") -> None:
    st.markdown(f'<div class="sec"><span class="b"></span><span class="h">{esc(title)}</span>'
                f'<span class="d">{esc(desc)}</span></div>', unsafe_allow_html=True)


def _by_risk(d):
    return d.sort_values(["risk_score", "alert_count"], ascending=False)


DRILLS = {
    "raw": ("Raw alerts per incident", lambda d: d.sort_values("alert_count", ascending=False)),
    "total": ("All incidents", _by_risk),
    "open": ("Open incidents (awaiting analyst)", lambda d: _by_risk(d[d["status"].isin(stats.OPEN_STATUSES)])),
    "crithigh": ("Critical & High priority queue", lambda d: _by_risk(d[d["severity"].isin(["Critical", "High"])])),
    "avg": ("Highest risk scores", _by_risk),
    "tg_sent": ("Telegram: notified incidents", lambda d: _by_risk(d[d["notify_state"] == "Sent"])),
    "tg_failed": ("Telegram: failed notifications", lambda d: _by_risk(d[d["notify_state"] == "Failed"])),
    "ai_ok": ("AI-analysed incidents", lambda d: _by_risk(d[d["ai_state"].isin(["Analyzed", "Template"])])),
    "ai_not": ("Not yet analysed by AI", lambda d: _by_risk(d[~d["ai_state"].isin(["Analyzed", "Template"])])),
}
for _s in ["Critical", "High", "Medium", "Low", "Unknown"]:
    DRILLS[f"sev_{_s}"] = (f"{_s} severity incidents", (lambda x: lambda d: _by_risk(d[d["severity"] == x]))(_s))
for _s in STATUS_COLORS:
    DRILLS[f"st_{_s.replace(' ', '_')}"] = (f"Status: {_s}", (lambda x: lambda d: _by_risk(d[d["status"] == x]))(_s))


def drill_view(token: str):
    title, fn = DRILLS[token]
    return title, fn(df)


def render_drill(token: str) -> None:
    """Body of the pop-up opened by a card: that card's own incidents, then full details on demand."""
    title, view = drill_view(token)
    st.caption(f"{len(view)} incident(s)")
    if view.empty:
        st.info("Nothing in this category right now.")
        return
    for r in view.head(25).itertuples():
        st.markdown(incident_card(r), unsafe_allow_html=True)
    if len(view) > 25:
        st.caption(f"+ {len(view) - 25} more - use the Incidents page filters")
    titles = df.set_index("incident_id")["title"]
    sel = st.selectbox("Open incident details", ["—"] + list(view["incident_id"]), key=f"drill_sel_{token}",
                       format_func=lambda i: i if i == "—" else f"{i} — {titles.get(i, '')}")
    if sel != "—":
        render_incident(sel, "dlg_")


def card(col, token: str, label: str, value, sub: str = "") -> None:
    """Equal-size clickable KPI card; a click opens a pop-up with that card's own details."""
    with col:
        text = f":material/{ICONS.get(token, 'circle')}: {label}\n\n{value}\n\n{sub or chr(0x200b)}"
        if st.button(text, key=f"kc_{token}", use_container_width=True):
            st.dialog(DRILLS[token][0], width="large")(render_drill)(token)


def posture_banner(k: dict) -> None:
    """Headline threat level + severity distribution + three key numbers (pure HTML, all values escaped)."""
    if k["critical"]:
        level, col, note = "CRITICAL", SEV_COLORS["Critical"], f"{k['critical']} critical incident(s) need action now"
    elif k["high"]:
        level, col, note = "ELEVATED", SEV_COLORS["High"], f"{k['high']} high-risk incident(s) in the queue"
    elif k["medium"]:
        level, col, note = "GUARDED", SEV_COLORS["Medium"], "Only medium-risk activity detected"
    else:
        level, col, note = "LOW", SEV_COLORS["Low"], "No significant activity"
    total = max(k["total"], 1)
    parts = [(n, k[n.lower()]) for n in ["Critical", "High", "Medium", "Low", "Unknown"]]
    segs = "".join(f'<span style="width:{v / total * 100:.2f}%;background:{SEV_COLORS[n]}"></span>' for n, v in parts if v)
    legend = "".join(f'<span><i style="background:{SEV_COLORS[n]}"></i>{esc(n)} <b>{v}</b></span>' for n, v in parts if v or n != "Unknown")
    closed = k["resolved"] + k["false_positive"]
    st.markdown(
        f'<div class="posture">'
        f'<div class="pp" style="border-top:2px solid {col}"><div class="k">Current threat level</div>'
        f'<div class="big" style="color:{col}">{esc(level)}</div><div class="n">{esc(note)}</div></div>'
        f'<div class="pp"><div class="k">Severity distribution</div><div class="sevbar">{segs}</div>'
        f'<div class="legend">{legend}</div></div>'
        f'<div class="pp"><div class="k">Operations</div><div class="mini">'
        f'<div><div class="v">{k["open"]}</div><div class="l">Open</div></div>'
        f'<div><div class="v">{closed}</div><div class="l">Closed</div></div>'
        f'<div><div class="v">{k["raw_alerts"] / total:.0f}×</div><div class="l">Noise cut</div></div>'
        f'</div></div></div>', unsafe_allow_html=True)


def incident_dialog(inc_id: str) -> None:
    st.dialog(f"Incident {inc_id}", width="large")(render_incident)(inc_id, "dlg_")


def incident_row(r, ctx: str) -> None:
    c = st.columns([10, 1.4], vertical_alignment="center")
    c[0].markdown(incident_card(r), unsafe_allow_html=True)
    if c[1].button("Details", key=f"open_{ctx}_{r.incident_id}", use_container_width=True):
        incident_dialog(r.incident_id)


def flash(kind: str, msg: str) -> None:
    """Show a message after the next st.rerun()."""
    st.session_state["_flash"] = (kind, msg)


def show_flash() -> None:
    f = st.session_state.pop("_flash", None)
    if f:
        getattr(st, f[0])(f[1])


def incident_card(r) -> str:
    col = SEV_COLORS.get(r.severity, "#64748b")
    return (f'<div class="inc-card" style="--c:{col}"><div>'
            f'<div class="id">{esc(r.incident_id)} &nbsp;{badge(r.severity, col)}&nbsp;'
            f'{badge(r.status, STATUS_COLORS.get(r.status, "#64748b"))}</div>'
            f'<div class="ti">{esc(r.title)}</div>'
            f'<div class="me">{esc(r.src_ip)} → {esc(r.target)} · {int(r.alert_count)} alerts · '
            f'{esc(str(r.last_seen)[:16] if r.last_seen else "N/A")}</div>'
            f'</div><div class="rk"><b>{int(r.risk_score)}</b><span>risk</span></div></div>')


def health_strip() -> None:
    try:
        items = health_report()
    except Exception as e:                                   # a broken check must not break the page
        st.warning(f"Health check failed: {config.redact(e)}")
        return
    chips = " ".join(badge(f"{i['component']} · {i['state']}", STATE_COLORS.get(i["state"], "#64748b")) for i in items)
    st.markdown(f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin:0 0 14px 0">{chips}</div>',
                unsafe_allow_html=True)


# ================================================================== live feed (real-time engine)
def _ago(seconds) -> str:
    if seconds is None:
        return "never"
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 90 else f"{seconds // 60} min" if seconds < 5400 else f"{seconds // 3600} h"


def live_pill(info: dict) -> None:
    """The header pill tells the truth: LIVE only while the real-time engine's heartbeat is fresh."""
    if info["running"]:
        cls, text = "", "LIVE"
        tip = "Real-time engine online" + (f" · last Wazuh alert {_ago(info['last_alert_age'])} ago"
                                           if info["last_alert_at"] else " · waiting for the first alert")
    elif info["available"]:
        cls, text, tip = "off", "OFFLINE", "The real-time engine is not running (no heartbeat). Showing stored data."
    else:
        cls, text, tip = "off", "OFFLINE", "No real-time engine detected. Start engine/run_engine.py to receive alerts live."
    st.markdown(f'<div class="livebox {cls}" title="{esc(tip)}"><span class="live {cls}">{text}</span></div>',
                unsafe_allow_html=True)


@st.fragment(run_every="3s")
def live_watch() -> None:
    """Every 3 s: cheap check of the engine's change counter; reload the whole page only when something changed."""
    if not st.session_state.get("auto_refresh", True) or st.session_state.get("_page") == "AI Assistant":
        return                                                  # never reload under someone who is typing to the AI
    if db.engine_signature() != st.session_state.get("_engine_sig"):
        st.rerun()


# ================================================================== data
try:
    db.init_db()
    st.session_state["_engine_sig"] = db.engine_signature()   # read BEFORE importing: anything newer triggers the next refresh
    sync = db.sync_from_engine_detailed()       # pull the latest S2 incidents; analyst edits are preserved
    live = db.engine_live_status()
    incidents = db.get_incidents()
    notif_log = db.get_notification_log()
    history = db.get_all_history()
except Exception as e:
    st.error(f"Could not open the dashboard database ({db.DB_PATH}): {config.redact(e)}")
    st.info("Restore a copy from data/backups/ or delete the damaged file and restart; "
            "incidents are re-imported from data/soc_incidents.db automatically.")
    st.stop()
df = stats.to_df(incidents)

PAGES = ["Workspace", "Analytics", "Incidents", "Notifications", "AI Assistant", "System"]
hc = st.columns([2.1, 6.6, 2.5], vertical_alignment="center")
with hc[0]:
    st.markdown('<div class="brand"><div class="logo">S</div><div><div class="nm">SOC Triage</div>'
                '<div class="sb">Alert triage &amp; incident response</div></div></div>', unsafe_allow_html=True)
with hc[1]:
    page = st.segmented_control("Navigate", PAGES, default="Workspace", key="nav", label_visibility="collapsed",
                                format_func=lambda p: f":material/{NAV_ICONS[p]}: {p}")
    page = page or st.session_state.get("_page", "Workspace")      # clicking the active tab again must not blank the page
    st.session_state["_page"] = page
with hc[2]:
    hb = st.columns([1.0, 2.2, 1.9], vertical_alignment="center")
    if hb[0].button(":material/refresh:", key="hdr_refresh", help="Refresh data", use_container_width=True):
        st.rerun()
    with hb[1].popover("Data", icon=":material/tune:", help="Data & demo tools", use_container_width=True):
        st.toggle("Auto-refresh", value=True, key="auto_refresh",
                  help="Checks the engine every 3 seconds and reloads the page only when new alerts arrive.")
        if live["running"]:
            st.caption(f":material/sensors: Engine online · {live['accepted']} Wazuh alerts accepted"
                       + (f" · last one {_ago(live['last_alert_age'])} ago" if live["last_alert_at"] else " · waiting for alerts"))
        elif live["available"]:
            st.caption(":material/sensors_off: Engine not running (last data is shown)")
        else:
            st.caption(":material/sensors_off: Real-time engine not detected")
        if sync["ok"]:
            st.caption(f":material/check_circle: Engine sync OK · {sync['total']} incidents in soc_incidents.db")
        elif sync["missing"]:
            st.caption(":material/help: Engine database not found (data/soc_incidents.db)")
        else:
            st.caption(f":material/warning: Engine sync failed at '{sync['stage']}'")
        st.caption("Demo data adds clearly labelled SYNTHETIC incidents. Real incidents, analyst edits and the "
                   "notification log are never touched. A backup is taken first.")
        if st.button(":material/science: Load SYNTHETIC demo data", use_container_width=True, key="demo_load"):
            try:
                from soc import seed_synthetic
                seed_synthetic.main()
                flash("success", "SYNTHETIC demo data loaded.")
            except Exception as e:
                flash("error", f"Could not load demo data: {config.redact(e)}")
            st.rerun()
        if st.button(":material/delete: Remove SYNTHETIC data", use_container_width=True, key="demo_del"):
            db.delete_synthetic()
            flash("success", "SYNTHETIC data removed.")
            st.rerun()
        st.caption("Human analyst decides every response. AI is advisory only.")
    with hb[2]:
        live_pill(live)
st.markdown('<div class="rule"></div>', unsafe_allow_html=True)
live_watch()

show_flash()
if not sync["ok"] and not sync["missing"]:
    st.error(f"Incident import failed at stage **{sync['stage']}**: {config.redact(sync['error'])}")
if (df["source"] == "SYNTHETIC").any():
    st.markdown('<span class="synthetic">⚠ SYNTHETIC DATA present — not real Wazuh telemetry</span>',
                unsafe_allow_html=True)


# ================================================================== pages
def empty_card(title: str, msg: str, height: int = 300) -> None:
    """Same-size placeholder so the chart grid never collapses or misaligns."""
    st.markdown(f'<div style="height:{height}px;box-sizing:border-box;background:#fff;border:1px solid var(--bd);border-radius:14px;'
                f'box-shadow:var(--sh);padding:18px 20px;display:flex;flex-direction:column;"><div style="font-weight:400;color:#14213d;'
                f'font-size:.95rem">{esc(title)}</div><div style="flex:1;display:flex;align-items:center;justify-content:center;'
                f'color:#6b7280;font-size:.9rem;text-align:center">{esc(msg)}</div></div>', unsafe_allow_html=True)


def page_analytics() -> None:
    hero("Analytics", "Severity, workflow, trends and where the activity comes from")
    if df.empty:
        st.info("No incidents in the database yet. Place the S2 engine output at **data/soc_incidents.db** "
                "(it is imported automatically), or load SYNTHETIC demo data from the Data menu (top right).")
        return
    k = stats.kpis(df, notif_log)
    posture_banner(k)
    section("At a glance", "click any card for its details")
    c = st.columns(5)
    card(c[0], "raw", "Raw alerts", k["raw_alerts"], "ingested from Wazuh")
    card(c[1], "total", "Incidents", k["total"], f"{k['raw_alerts'] / max(k['total'], 1):.0f}× noise reduction")
    card(c[2], "open", "Open", k["open"], "awaiting analyst")
    card(c[3], "crithigh", "Critical / High", k["critical"] + k["high"], "priority queue")
    card(c[4], "avg", "Avg risk", f"{k['avg_risk']:.0f}", "out of 100")

    section("Incidents by severity")
    c = st.columns(5)
    for col, name in zip(c, ["Critical", "High", "Medium", "Low", "Unknown"]):
        n = k[name.lower()]
        card(col, f"sev_{name}", name, n, f"{n / k['total']:.0%} of incidents")

    section("Analyst workflow")
    c = st.columns(5)
    card(c[0], "st_New", "New", k["new"], "not yet triaged")
    card(c[1], "st_Investigating", "Investigating", k["investigating"], "in progress")
    card(c[2], "st_Escalated", "Escalated", k["escalated"], "needs senior review")
    card(c[3], "st_Resolved", "Resolved", k["resolved"], "closed by analyst")
    card(c[4], "st_False_Positive", "False positive", k["false_positive"], "dismissed")

    section("Telegram & AI")
    c = st.columns(4)
    card(c[0], "tg_sent", "Telegram sent", k["notif_sent"], "delivered notifications")
    card(c[1], "tg_failed", "Telegram failed", k["notif_failed"], "will be retried")
    card(c[2], "ai_ok", "AI analysed", k["ai_analyzed"], "with a stored summary")
    card(c[3], "ai_not", "Not analysed", k["ai_pending"], f"{k['ai_failed']} failed attempts")

    section("Analytics")
    a, b = st.columns(2)
    with a:
        sev = stats.severity_counts(df).reset_index()
        sev.columns = ["severity", "count"]
        sev = sev[(sev["severity"] != "Unknown") | (sev["count"] > 0)]
        fig = px.bar(sev, x="severity", y="count", color="severity", color_discrete_map=SEV_COLORS,
                     title="Incidents by severity")
        fig.update_layout(showlegend=False, height=320, margin=dict(t=50, b=10))
        plot(fig)
    with b:
        stc = df["status"].value_counts().reset_index()
        stc.columns = ["status", "count"]
        fig = px.pie(stc, names="status", values="count", hole=.55, color="status",
                     color_discrete_map=STATUS_COLORS, title="Analyst status")
        fig.update_layout(height=320, margin=dict(t=50, b=10))
        plot(fig)

    a, b = st.columns(2)
    with a:
        d = stats.daily_counts(df)
        if d.empty:
            empty_card("Incidents per day (UTC)", "No dated incidents yet.")
        else:
            d = d.assign(date=d["date"].astype(str))
            fig = px.bar(d, x="date", y="incidents", title="Incidents per day (UTC)")
            fig.update_xaxes(type="category")
            fig.update_layout(height=300, margin=dict(t=50, b=10))
            plot(fig)
    with b:
        t = stats.type_counts(df)
        fig = px.bar(t, x="incidents", y="type", orientation="h", title="Incidents by type")
        fig.update_layout(height=300, margin=dict(t=50, b=10), yaxis=dict(autorange="reversed"))
        plot(fig)

    a, b = st.columns(2)
    with a:
        dv = stats.detected_vs_resolved(df, history)
        if dv.empty:
            empty_card("Detected vs resolved", "No data yet.")
        else:
            dv = dv.assign(date=dv["date"].astype(str))
            long = dv.melt(id_vars="date", value_vars=["detected", "resolved"], var_name="series", value_name="count")
            fig = px.bar(long, x="date", y="count", color="series", barmode="group", title="Detected vs resolved")
            fig.update_xaxes(type="category")
            fig.update_layout(height=300, margin=dict(t=50, b=10))
            plot(fig)
    with b:
        n = stats.notification_outcomes(notif_log)
        if int(n["count"].sum()) == 0:
            empty_card("Telegram notifications", "No notification attempted yet. Configure Telegram in Notifications → Settings.")
        else:
            fig = px.bar(n, x="result", y="count", color="result", title="Telegram notifications",
                         color_discrete_map={"Sent": "#15803d", "Failed": "#c81e1e"})
            fig.update_layout(showlegend=False, height=300, margin=dict(t=50, b=10))
            plot(fig)

    timeline = df.dropna(subset=["detected_at"]).assign(size=lambda x: x["alert_count"].clip(lower=1))
    if not timeline.empty:
        fig = px.scatter(timeline, x="detected_at", y="risk_score", size="size", color="severity",
                         color_discrete_map=SEV_COLORS, hover_name="title", title="Risk timeline", size_max=45)
        fig.update_layout(height=340, margin=dict(t=50, b=10))
        plot(fig)

    def _topn(f):
        x = df[f].dropna().astype(str)
        return len(x[~x.isin(["", "N/A", "None"])].value_counts().head(8))
    _top_h = max(220, 110 + 42 * max(_topn("src_ip"), _topn("target")))
    a, b = st.columns(2)
    for col, field, title in ((a, "src_ip", "Top source IPs"), (b, "target", "Most targeted assets")):
        with col:
            top = df[field].dropna().astype(str)
            top = top[~top.isin(["", "N/A", "None"])].value_counts().head(8)
            if top.empty:
                empty_card(title, "No data yet.")
            else:
                fig = go.Figure(go.Bar(x=list(top.values), y=list(top.index), orientation="h", marker_color="#0f766e"))
                fig.update_layout(title=title, height=_top_h, margin=dict(t=50, b=10), yaxis=dict(autorange="reversed"))
                plot(fig)


def _md(v) -> str:
    """Escape markdown specials so log-derived text cannot format a button label."""
    return re.sub(r"([\\`*_{}\[\]<>#|~])", r"\\\1", str(v if v not in (None, "") else "N/A"))


def _select(inc_id: str) -> None:
    st.session_state["ws_sel"] = inc_id


def threat_card(col, k: dict) -> None:
    if k["critical"]:
        level, bg, note = "CRITICAL", "linear-gradient(135deg,#991b1b,#dc2626)", f"{k['critical']} critical need action now"
    elif k["high"]:
        level, bg, note = "ELEVATED", "linear-gradient(135deg,#c2410c,#ea580c)", f"{k['high']} high-risk in the queue"
    elif k["medium"]:
        level, bg, note = "GUARDED", "linear-gradient(135deg,#a16207,#ca8a04)", "Only medium-risk activity"
    else:
        level, bg, note = "LOW", "linear-gradient(135deg,#166534,#16a34a)", "No significant activity"
    col.markdown(f'<div class="threat" style="background:{bg}"><div class="k">Threat level</div>'
                 f'<div class="big">{esc(level)}</div><div class="n">{esc(note)}</div></div>', unsafe_allow_html=True)


def page_workspace() -> None:
    hero("Triage workspace", "Pick an incident on the left - everything about it opens on the right")
    if df.empty:
        st.info("No incidents in the database yet. Place the S2 engine output at **data/soc_incidents.db** "
                "(it is imported automatically), or load SYNTHETIC demo data from the database menu at the top right.")
        return
    k = stats.kpis(df, notif_log)
    row = st.columns([2.3, 1, 1, 1, 1, 1, 1])
    threat_card(row[0], k)
    card(row[1], "total", "Incidents", k["total"], f"{k['raw_alerts']} raw alerts")
    card(row[2], "open", "Open", k["open"], "to triage")
    card(row[3], "sev_Critical", "Critical", k["critical"], "act now")
    card(row[4], "sev_High", "High", k["high"], "priority")
    card(row[5], "tg_sent", "Notified", k["notif_sent"], f"{k['notif_failed']} failed")
    card(row[6], "ai_ok", "AI analysed", k["ai_analyzed"], f"{k['ai_pending']} pending")
    health_strip()

    left, right = st.columns([4, 7], gap="medium")
    with left:
        sev = st.segmented_control("Severity", ["All", "Critical", "High", "Medium", "Low"], default="All", key="ws_sev",
                                   label_visibility="collapsed") or "All"
        q = st.text_input("Search", key="ws_q", placeholder="Search ID, title, IP, MITRE…", label_visibility="collapsed")
        sort_by = st.segmented_control("Sort", ["Newest first", "Highest risk first"], default="Newest first", key="ws_sort", label_visibility="collapsed") or "Newest first"
        _flt = stats.apply_filters(df, severities=None if sev == "All" else [sev], query=q)
        if sort_by == "Newest first":
            _tcol = next((c for c in ("last_seen", "updated_at", "timestamp", "created_at", "first_seen", "incident_id") if c in _flt.columns), None)
            view = _flt.sort_values(_tcol, ascending=False) if _tcol else _flt
        else:
            view = _by_risk(_flt)
        ids = list(view["incident_id"])
        known = set(df["incident_id"])
        sel = st.session_state.get("ws_sel")
        if sel not in known:
            sel = ids[0] if ids else None
        st.caption(f"{len(view)} incident(s) · {sort_by.lower()}")
        box = st.container(height=640, border=False, key="ws_list")
        with box:
            if view.empty:
                st.info("No incident matches.")
            for i, r in enumerate(view.head(80).itertuples()):
                text = (f"{_md(r.incident_id)}  ·  {_md(r.severity)}  ·  {_md(r.status)}\n\n{_md(r.title)}\n\n"
                        f"{_md(r.src_ip)} → {_md(r.target)}  ·  risk {int(r.risk_score)}")
                key = f"pick_{r.severity}_{i}" + ("_sel" if r.incident_id == sel else "")
                st.button(text, key=key, use_container_width=True, on_click=_select, args=(r.incident_id,))
    with right:
        if sel:
            with st.container(height=730, border=True):
                render_incident(sel, "ws_")
        else:
            st.info("Select an incident from the list.")


def page_system() -> None:
    hero("System", "Integration health and platform architecture")
    st.session_state["_nohero"] = True
    try:
        t_h, t_a = st.tabs([":material/monitor_heart: Health & integration", ":material/account_tree: Architecture & team"])
        with t_h:
            page_integration()
        with t_a:
            page_architecture()
    finally:
        st.session_state["_nohero"] = False


FILTER_DEFAULTS = {"f_sev": [], "f_status": [], "f_type": [], "f_source": [], "f_period": "All time",
                   "f_notify": "All", "f_ai": "All", "f_query": ""}


def reset_filters() -> None:
    for key, val in FILTER_DEFAULTS.items():
        st.session_state[key] = list(val) if isinstance(val, list) else val


def page_incidents() -> None:
    hero("Incident Queue", "Search, filter, investigate and decide")
    if df.empty:
        st.info("No incidents in the database yet.")
        return
    for key, val in FILTER_DEFAULTS.items():
        st.session_state.setdefault(key, list(val) if isinstance(val, list) else val)
    type_opts, src_opts = sorted(df["type"].unique()), sorted(df["source"].unique())
    st.session_state["f_type"] = [x for x in st.session_state["f_type"] if x in type_opts]     # options may change
    st.session_state["f_source"] = [x for x in st.session_state["f_source"] if x in src_opts]

    r1 = st.columns(4)
    r1[0].multiselect("Severity", db.SEVERITIES + ["Unknown"], key="f_sev", placeholder="All")
    r1[1].multiselect("Status", db.STATUSES, key="f_status", placeholder="All")
    r1[2].multiselect("Type", type_opts, key="f_type", placeholder="All")
    r1[3].multiselect("Source", src_opts, key="f_source", placeholder="All")
    r2 = st.columns([1.2, 1, 1, 0.8])
    r2[0].selectbox("Period", ["All time", "Last 7 days", "Last 30 days", "Last 90 days", "Custom range"], key="f_period")
    r2[1].selectbox("Telegram", ["All", "Sent", "Failed", "Sending", "Not attempted"], key="f_notify")
    r2[2].selectbox("AI analysis", ["All", "Analyzed", "Template", "Failed", "Not analyzed"], key="f_ai")
    r2[3].write("")
    r2[3].button(":material/restart_alt: Reset filters", on_click=reset_filters, use_container_width=True)
    st.text_input("Search (ID, title, type, IP, target, MITRE)", key="f_query", placeholder="e.g. 192.168.56.10 or brute force")

    period = st.session_state["f_period"]
    today = pd.Timestamp.now(tz="UTC").normalize()
    date_from = date_to = None
    if period.startswith("Last"):
        date_from = (today - timedelta(days=int(period.split()[1]))).date()
    elif period == "Custom range":
        lo = df["detected_at"].min()
        rng = st.date_input("Custom range (UTC dates)", value=((lo if pd.notna(lo) else today).date(), today.date()))
        if isinstance(rng, (tuple, list)):
            date_from = rng[0] if len(rng) > 0 else None
            date_to = rng[1] if len(rng) > 1 else None

    view = stats.apply_filters(df, severities=st.session_state["f_sev"], statuses=st.session_state["f_status"],
                               types=st.session_state["f_type"], sources=st.session_state["f_source"],
                               date_from=date_from, date_to=date_to, notify=st.session_state["f_notify"],
                               ai=st.session_state["f_ai"], query=st.session_state["f_query"])
    st.caption(f"Showing **{len(view)}** of {len(df)} incidents")
    vk = stats.kpis(view)
    c = st.columns(5)
    kpi(c[0], "Critical", vk["critical"], "", SEV_COLORS["Critical"])
    kpi(c[1], "High", vk["high"], "", SEV_COLORS["High"])
    kpi(c[2], "Medium", vk["medium"], "", SEV_COLORS["Medium"])
    kpi(c[3], "Low", vk["low"], "", SEV_COLORS["Low"])
    kpi(c[4], "Open", vk["open"], "in this selection", "#eab308")
    st.write("")

    if view.empty:
        st.info("No incidents match the filters.")
        return
    tbl = view.assign(detected=view["detected_at"].dt.strftime("%Y-%m-%d %H:%M").fillna("N/A"))
    tbl = tbl[["incident_id", "title", "type", "severity", "risk_score", "detected", "status", "source", "assignee",
               "notify_state", "ai_state"]].rename(columns={
        "incident_id": "Incident ID", "title": "Title", "type": "Type", "severity": "Severity", "risk_score": "Risk",
        "detected": "Detected (UTC)", "status": "Status", "source": "Source", "assignee": "Assigned to",
        "notify_state": "Telegram", "ai_state": "AI"})
    def _sev_style(v):
        c = SEV_COLORS.get(v)
        return f"background-color:{_SEV_TINT.get(v, '#fff')}; color:{c}; font-weight:700;" if c else ""
    try:
        tbl_show = tbl.style.map(_sev_style, subset=["Severity"])
    except Exception:
        tbl_show = tbl
    ev = st.dataframe(tbl_show, use_container_width=True, hide_index=True, on_select="rerun", selection_mode="single-row",
                      key="inc_table",
                      height=min(36 * (len(tbl_show.data) + 1) + 4, 540) if hasattr(tbl_show, "data") else "auto",
                      column_config={"Risk": st.column_config.ProgressColumn("Risk", min_value=0, max_value=100, format="%d", width=110),
                                     "Incident ID": st.column_config.TextColumn(width=88),
                                     "Title": st.column_config.TextColumn(width=205),
                                     "Type": st.column_config.TextColumn(width=190),
                                     "Severity": st.column_config.TextColumn(width=82),
                                     "Detected (UTC)": st.column_config.TextColumn(width=135),
                                     "Status": st.column_config.TextColumn(width=100),
                                     "Source": st.column_config.TextColumn(width=92),
                                     "Assigned to": st.column_config.TextColumn(width=92),
                                     "Telegram": st.column_config.TextColumn(width=108),
                                     "AI": st.column_config.TextColumn(width=98)})
    st.caption("Click a row (or pick below) to open the incident.")
    try:
        rows = list(ev.selection.rows)
    except Exception:
        rows = []
    ids = list(view["incident_id"])
    if rows and rows[0] < len(ids) and st.session_state.get("_row_seen") != ids[rows[0]]:
        st.session_state["_row_seen"] = ids[rows[0]]
        st.session_state["open_inc"] = ids[rows[0]]
    if st.session_state.get("open_inc") not in ids:
        st.session_state.pop("open_inc", None)
    titles = df.set_index("incident_id")["title"]
    sel = st.selectbox("Open incident", ids, key="open_inc", format_func=lambda i: f"{i} — {titles.get(i, '')}")
    render_incident(sel)


def render_analysis(out: dict) -> None:
    a = None
    if out.get("analysis_json"):
        try:
            a = json.loads(out["analysis_json"])
        except ValueError:
            a = None
    if a is None:                                                  # rows written by older S3 versions
        st.markdown(f'<div class="ai-box"><b>Summary</b><br>{esc(out.get("summary"))}<br><br>'
                    f'<b>What it indicates</b><br>{esc(out.get("explanation"))}</div>', unsafe_allow_html=True)
        try:
            steps = json.loads(out.get("suggested_steps") or "[]")
        except ValueError:
            steps = [out.get("suggested_steps")]
        items = "".join(f"<li>{esc(x)}</li>" for x in steps if x)
        st.markdown(f'<div class="ai-steps"><div class="t">Suggested investigation steps</div><ol>{items}</ol></div>', unsafe_allow_html=True)
        if out.get("report_draft"):
            with st.expander("Draft incident report"):
                st.write(out["report_draft"])
        return
    st.markdown(f'<div class="ai-box"><b>Summary</b><br>{esc(a.get("summary"))}</div>', unsafe_allow_html=True)
    st.write("")
    st.markdown(f"**Incident type:** {_md(a.get('incident_type'))}  ·  **Confidence:** {_md(a.get('confidence') or 'low')}")
    for title, key in [("Indicators / evidence", "indicators"), ("Probable causes", "probable_causes"),
                       ("Affected assets", "affected_assets"), ("Recommended response", "recommendations"),
                       ("Investigation steps", "investigation_steps")]:
        items = a.get(key) or []
        if items:
            st.markdown(f"**{title}**")
            for item in items:
                st.markdown(f"- {_md(item)}")                     # model/log text: no markdown injection
    st.caption(f"Uncertainty: {_md(a.get('uncertainty'))}")


def render_incident(sel: str, ns: str = "") -> None:
    inc = db.get_incident(sel)
    if inc is None:
        st.warning("Incident no longer exists.")
        return
    sev = db.normalize_severity(inc["severity"])
    if ns != "ws_":
        st.divider()
    h1, h2 = st.columns([3, 1])
    h1.markdown(f"### {_md(sel)} · {_md(inc['title'])}")
    h1.markdown(f"{badge(sev, SEV_COLORS[sev])} &nbsp; {badge(inc['status'], STATUS_COLORS.get(inc['status'], '#64748b'))} &nbsp; "
                f"`{inc['mitre_technique'] or 'N/A'}` &nbsp; source: `{inc['data_source']}`", unsafe_allow_html=True)
    gauge = go.Figure(go.Indicator(
        mode="gauge+number", value=inc["risk_score"], number={"font": {"size": 38, "color": "#14213d"}},
        gauge={"axis": {"range": [0, 100], "tickvals": [0, 25, 50, 75, 100], "tickfont": {"size": 10}},
               "bar": {"color": SEV_COLORS[sev], "thickness": 0.7}, "bgcolor": "#f4f1ea", "borderwidth": 0,
               "steps": [{"range": [0, 25], "color": "#eaf6ee"}, {"range": [25, 50], "color": "#fdf6e3"},
                         {"range": [50, 75], "color": "#fff1e6"}, {"range": [75, 100], "color": "#fdecec"}]}))
    gauge.update_layout(height=190, margin=dict(t=30, b=25, l=25, r=25))
    plot(gauge, container=h2)

    m = st.columns(4)
    m[0].metric("Source IP", inc["src_ip"] or "N/A")
    m[1].metric("Target", inc["target"] or "N/A")
    m[2].metric("Correlated alerts", inc["alert_count"])
    m[3].metric("Window", f"{str(inc['first_seen'] or '')[11:16] or 'N/A'} → {str(inc['last_seen'] or '')[11:16] or 'N/A'}")
    st.caption(f"Last updated: {inc['updated_at'] or 'N/A'} UTC · severity {sev} was assigned by the detection engine")

    t1, t2, t3, t4, t5 = st.tabs([":material/smart_toy: AI Analysis", ":material/bar_chart: Risk breakdown", ":material/description: Evidence", ":material/send: Telegram", ":material/person: Analyst action"])

    with t1:
        cfg = ai_assistant.status()
        best, last = db.get_ai_output(sel), db.get_last_ai_attempt(sel)
        b1, b2, b3 = st.columns([1, 1, 2])
        label = "Re-analyze with AI" if best and best["status"] == "success" else "Analyze with AI"
        if b1.button(f":material/smart_toy: {label}", key=f"{ns}ai_btn_{sel}", disabled=not cfg["configured"]):
            with st.spinner("Asking the AI model…"):
                res = ai_assistant.analyze_incident(sel, force=True)
            if res["status"] == "success":
                flash("success", f"AI analysis saved for {sel}.")
            else:
                flash("error", f"AI analysis {res['status']}: {ai_assistant.friendly_error(res.get('error'))}")
            st.rerun()
        if b2.button(":material/edit_note: Offline template", key=f"{ns}ai_tpl_{sel}", help="Deterministic template summary - not AI"):
            ai_assistant.generate_template_summary(sel)
            flash("info", "Template summary saved (labelled as template, not AI).")
            st.rerun()
        if not cfg["configured"]:
            b3.info(f"{cfg['reason']}. Configure it in **AI Assistant → Settings**.")
        if best is None:
            st.info("Not analysed yet. Use **Analyze with AI** (explicit action - the API is never called automatically).")
        else:
            if best["status"] == "failed":
                st.error(f"Last AI attempt failed: {ai_assistant.friendly_error(best['error'])}")
                with st.expander("Technical detail"):
                    st.code(best["error"] or "N/A", language=None)
                st.caption("Offline template (not AI) · generated now from the incident facts, not saved")
                render_analysis({"analysis_json": json.dumps(ai_assistant.fallback_analysis(inc))})
            else:
                label = "Offline template (not AI)" if best["status"] == "fallback" else f"{ai_assistant.PROVIDER_LABELS.get(best['provider'], best['provider'] or 'AI')} · {best['model']}"
                st.caption(f"{label} · analysed {best['created_at']} UTC · validated: {'yes' if best['validated'] else 'no'}")
                render_analysis(best)
                with st.expander(":material/description: Incident report draft"):
                    report_txt = ai_assistant.build_report_draft(inc, best)
                    st.code(report_txt, language=None)
                    st.download_button(":material/download: Download report (.txt)", report_txt,
                                       file_name=f"{sel}_report_draft.txt", mime="text/plain",
                                       key=f"{ns}rep_dl_{sel}")
                if last and last["id"] != best["id"] and last["status"] == "failed":
                    st.warning(f"A newer re-analysis attempt failed ({ai_assistant.friendly_error(last['error'])}); "
                               "showing the previous result.")
            st.caption("⚠ Advisory only — the assistant cannot change severity, status, or block anything.")

    with t2:
        try:
            parts = json.loads(inc["score_breakdown"] or "{}")
        except (json.JSONDecodeError, TypeError):
            parts = {}
        reasons: list[str] = []
        if isinstance(parts, list):                  # dict, list of dicts / pairs / strings - all supported
            as_dict: dict = {}
            for n, x in enumerate(parts, 1):
                if isinstance(x, dict):
                    name = x.get("rule") or x.get("reason") or x.get("name") or f"rule {n}"
                    as_dict[str(name)] = x.get("points", x.get("score", x.get("value", 0)))
                elif isinstance(x, (list, tuple)) and len(x) == 2:
                    as_dict[str(x[0])] = x[1]
                else:
                    reasons.append(str(x))
            parts = as_dict
        elif not isinstance(parts, dict):
            parts = {}
        if parts:
            names = [str(k) for k in parts]
            points = []
            for v in parts.values():
                try:
                    points.append(float(v))
                except (TypeError, ValueError):
                    points.append(0.0)
            fig = go.Figure(go.Bar(x=points, y=names, orientation="h", marker_color="#0f766e"))
            fig.update_layout(title="Deterministic score contributions", height=280, margin=dict(t=50, b=10),
                              yaxis=dict(autorange="reversed"))
            plot(fig)
        if not reasons and not parts and inc.get("pattern"):
            reasons = str(inc["pattern"]).split("; ")
        if reasons:
            st.markdown("**Why this classification (engine reasons)**")
            for reason in reasons:
                st.markdown(f"- {_md(reason)}")
        if not parts and not reasons:
            st.info("The engine did not provide a score breakdown for this incident.")
        st.caption("Scores come from explainable engine rules (S2), never from the AI.")

    with t3:
        alerts = pd.DataFrame(db.get_alerts(sel))
        if alerts.empty:
            st.info("No raw alerts stored for this incident. Raw alerts arrive when the real-time engine is running; "
                "older imports contain incident summaries only.")
        else:
            alerts["ts"] = pd.to_datetime(alerts["timestamp"], errors="coerce")
            ok_ts = alerts.dropna(subset=["ts"])
            if not ok_ts.empty:
                hist = ok_ts.set_index("ts").resample("1min").size().reset_index(name="alerts")
                plot(px.area(hist, x="ts", y="alerts", title="Alert burst").update_layout(height=230))
            st.dataframe(alerts[["timestamp", "rule_id", "rule_level", "rule_description", "src_ip", "dst_user",
                                 "agent_name", "data_source"]], use_container_width=True, hide_index=True, height=260)
            with st.expander("Original event (raw JSON, first alert)"):
                try:
                    st.json(json.loads(alerts.iloc[0]["raw_json"] or "{}"))
                except (ValueError, TypeError):
                    st.code(str(alerts.iloc[0]["raw_json"]))

    with t4:
        qual = tg.qualifies(inc)
        st.caption(f"Notification threshold: **{tg.threshold()}** or higher → this incident "
                   f"{'qualifies' if qual else 'does not qualify'}.")
        if st.button(":material/send: Send Telegram notification now", key=f"{ns}tg_{sel}", disabled=not tg.configured()):
            ok, msg = tg.send_incident(inc)
            flash("success" if ok else "error", f"{sel}: {msg}")
            st.rerun()
        if not tg.configured():
            st.info("Telegram is not configured (Notifications → Settings).")
        log = db.get_notification_log(sel)
        if log:
            st.dataframe(pd.DataFrame(log)[["created_at", "status", "attempt", "destination", "error"]],
                         use_container_width=True, hide_index=True)
        else:
            st.caption("No notification attempted for this incident.")

    with t5:
        with st.form(f"{ns}status_{sel}"):
            c1, c2 = st.columns(2)
            new = c1.selectbox("Status", db.STATUSES, index=db.STATUSES.index(inc["status"]) if inc["status"] in db.STATUSES else 0)
            who = c2.text_input("Analyst", value=inc.get("assigned_to") or "")
            note = st.text_area("Notes", value=inc.get("analyst_notes") or "")
            if st.form_submit_button("Save decision", type="primary"):
                if not who.strip():
                    st.error("Enter the analyst name.")
                else:
                    db.update_status(sel, new, who.strip(), note)
                    flash("success", "Status saved.")
                    st.rerun()
        hist = db.get_history(sel)
        if hist:
            st.markdown("**History**")
            st.dataframe(pd.DataFrame(hist)[["changed_at", "analyst", "old_status", "new_status", "note"]],
                         hide_index=True, use_container_width=True)


def page_notifications() -> None:
    hero("Telegram Notifications", "Notification only: it never blocks, contains or changes anything")
    t_set, t_log, t_queue = st.tabs([":material/settings: Settings", ":material/list_alt: Log", ":material/crisis_alert: Queue & preview"])
    token, chat = tg._creds()
    test = tg.last_test()

    with t_set:
        c = st.columns(3)
        kpi(c[0], "Credentials", "set" if tg.configured() else "missing", f"token {config.mask(token)}",
            "#22c55e" if tg.configured() else "#64748b")
        kpi(c[1], "Notifications", "ON" if tg.is_enabled() else "OFF", f"threshold: {tg.threshold()}+",
            "#38bdf8" if tg.is_enabled() else "#64748b")
        state = "not tested" if not (test and test.get("message")) else ("OK" if test["ok"] else "FAILED")
        kpi(c[2], "Last connection test", state, (test or {}).get("at", "never") if test else "never",
            {"OK": "#22c55e", "FAILED": "#ef4444"}.get(state, "#eab308"))
        if test and test.get("message"):
            (st.success if test["ok"] else st.error)(test["message"])
        last = db.get_notification_log(limit=1)
        if last:
            x = last[0]
            st.caption(f"Last attempt: {x['incident_id']} · {x['status']} · {x['created_at']} UTC"
                       + (f" · {x['error']}" if x["error"] else ""))

        with st.form("tg_settings"):
            enabled = st.checkbox("Enable Telegram notifications", value=tg.is_enabled())
            sev_opts = ["Critical", "High", "Medium", "Low"]
            min_sev = st.selectbox("Minimum severity to notify (this level and above)", sev_opts,
                                   index=sev_opts.index(tg.threshold()))
            dedupe = st.checkbox("Never re-send incidents that were already notified (recommended)",
                                 value=tg.dedupe_enabled())
            token_in = st.text_input("Bot token (from @BotFather)", type="password",
                                     placeholder=f"leave empty to keep the current token ({config.mask(token)})")
            chat_in = st.text_input("Chat ID", value=chat)
            st.caption("Saved to your local .env file (git-ignored). The token is never shown in full, logged or stored in the database.")
            if st.form_submit_button("Save settings", type="primary"):
                token_in, chat_in = token_in.strip(), chat_in.strip()
                if token_in and not re.fullmatch(r"\d{5,}:[\w-]{20,}", token_in):
                    st.error("That does not look like a Telegram bot token (expected 123456:ABC…).")
                elif chat_in and not re.fullmatch(r"-?\d+|@\w+", chat_in):
                    st.error("Chat ID must be a number (e.g. 123456789 or -100123…) or @channelname.")
                else:
                    tg.set_enabled(enabled)
                    db.set_setting("notify_min_severity", min_sev)
                    db.set_setting("notify_dedupe", "1" if dedupe else "0")
                    updates = {}
                    if token_in:
                        updates["TELEGRAM_BOT_TOKEN"] = token_in
                    if chat_in and chat_in != chat:
                        updates["TELEGRAM_CHAT_ID"] = chat_in
                    if updates:
                        try:
                            config.save_env(updates)
                            tg.clear_test()                      # credentials changed -> old test result is stale
                        except OSError as e:
                            st.error(f"Could not write .env: {e}")
                    flash("success", "Telegram settings saved.")
                    st.rerun()

        b = st.columns(3)
        if b[0].button(":material/power: Test connection", use_container_width=True, help="Checks the token (getMe) and the chat (getChat). Sends nothing."):
            ok, msg = tg.test_connection()
            flash("success" if ok else "error", msg)
            st.rerun()
        if b[1].button(":material/send: Send test message", use_container_width=True):
            ok, msg = tg.send("✅ SOC Dashboard test message.")
            flash("success" if ok else "error", f"Test message: {msg}")
            st.rerun()
        if b[2].button(":material/notifications_active: Notify pending / retry failed", type="primary", use_container_width=True):
            if not tg.is_enabled():
                flash("warning", "Notifications are switched off.")
            else:
                res = tg.notify_pending()
                if not res:
                    flash("info", "Nothing pending.")
                else:
                    ok_n = sum(1 for _, ok, _ in res if ok)
                    flash("success" if ok_n == len(res) else "warning",
                          f"{ok_n}/{len(res)} sent. " + " | ".join(f"{i}: {m}" for i, ok, m in res if not ok)[:400])
            st.rerun()

    with t_log:
        log = pd.DataFrame(notif_log)
        if log.empty:
            st.info("No notification has been attempted yet. (Incidents with no row here are 'Not attempted'.)")
        else:
            titles = df.set_index("incident_id")["title"] if not df.empty else pd.Series(dtype=str)
            log["title"] = log["incident_id"].map(titles).fillna("")
            sel_status = st.multiselect("Status", ["sent", "failed", "sending"], placeholder="All", key="log_status")
            if sel_status:
                log = log[log["status"].isin(sel_status)]
            st.dataframe(log[["created_at", "incident_id", "title", "status", "attempt", "destination", "error"]],
                         use_container_width=True, hide_index=True)

    with t_queue:
        qids = {i["incident_id"] for i in incidents if tg.qualifies(i)}
        q = df[df["incident_id"].isin(qids)]
        c = st.columns(3)
        kpi(c[0], "Qualifying", len(q))
        kpi(c[1], "Already sent", int((q["notify_state"] == "Sent").sum()))
        kpi(c[2], "Pending", int((q["notify_state"] != "Sent").sum()))
        st.subheader("Message preview")
        if q.empty:
            st.caption(f"No incident at {tg.threshold()} or above.")
        for iid in list(q["incident_id"])[:10]:
            inc = db.get_incident(iid)
            ai = db.get_ai_output(iid)
            st.code(tg.format_message(inc, ai if ai and ai["status"] != "failed" else None), language=None)


def page_ai() -> None:
    hero("AI Assistant", "Advisory analysis grounded in the database")
    t_chat, t_set = st.tabs([":material/chat: Assistant", ":material/settings: Settings"])
    cfg = ai_assistant.status()

    with t_chat:
        st.markdown(f"{badge(cfg['state'], STATE_COLORS.get(cfg['state'], '#64748b'))} &nbsp; "
                    f"<span style='color:#6b7280'>{esc(cfg['provider'])} / {esc(cfg['model'])}</span>", unsafe_allow_html=True)
        st.caption("Answers use only data retrieved from the database. Facts are shown separately from the model's analysis.")
        with st.form("chat_form", clear_on_submit=True):
            q = st.text_input("Ask about the incidents",
                              placeholder="e.g. How many critical incidents are open? · Recommendations for INC-001")
            asked = st.form_submit_button("Ask", type="primary")
        chat = st.session_state.setdefault("chat", [])
        if asked and q.strip():
            with st.spinner("Retrieving data and asking the model…"):
                chat.append({"q": q.strip(), **ai_assistant.answer_question(q.strip())})
            del chat[:-10]
        for item in reversed(chat):
            st.markdown(f"**You:** {_md(item['q'])}")
            with st.expander("Retrieved from the database (facts)", expanded=not item.get("answer")):
                st.json(item["retrieved"])
            if item.get("answer"):
                _src = ai_assistant.PROVIDER_LABELS.get(item.get("provider") or cfg["provider"], "AI")
                st.markdown(f"**Model answer (advisory · {esc(_src)} · {esc(item.get('model') or cfg['model'])}):**")
                st.markdown(item["answer"])
            else:
                st.warning(f"No model answer: {ai_assistant.friendly_error(item.get('error'))} "
                           "The facts above come straight from the database.")
            st.divider()

    with t_set:
        c = st.columns(3)
        kpi(c[0], "State", cfg["state"], cfg["reason"][:60], STATE_COLORS.get(cfg["state"], "#64748b"))
        kpi(c[1], "API key", cfg["key_masked"], "from env / .env / secrets", "#a78bfa")
        kpi(c[2], "Model", cfg["model"], f"timeout {cfg['timeout']}s · {cfg['retries']} retries", "#38bdf8")
        with st.form("ai_settings"):
            enabled = st.checkbox("Enable AI analysis", value=cfg["enabled"])
            provider = st.selectbox("Provider", list(ai_assistant.PROVIDERS),
                                    format_func=lambda p: ai_assistant.PROVIDERS[p]["label"],
                                    index=list(ai_assistant.PROVIDERS).index(cfg["provider"]))
            _dm = ai_assistant.PROVIDERS[cfg["provider"]]["default_model"]
            model = st.text_input("Model name", value=cfg["model"], placeholder=_dm,
                                  help=f"Default: {_dm}. If the provider retires a model, change the name here. "
                                       f"On overload the assistant tries "
                                       f"{ai_assistant.PROVIDERS[cfg['provider']].get('fallback_model')} once.")
            c1, c2 = st.columns(2)
            timeout = c1.number_input("Request timeout (seconds)", 5, 120, int(cfg["timeout"]))
            retries = c2.number_input("Retries on temporary errors", 0, 5, int(cfg["retries"]))
            key_in = st.text_input("API key", type="password",
                                   placeholder=f"leave empty to keep the current key ({cfg['key_masked']})")
            st.caption("The key is stored only in your local .env (git-ignored); it is never shown in full, logged, or sent to the model.")
            if st.form_submit_button("Save settings", type="primary"):
                key_in = key_in.strip()
                if key_in and (len(key_in) < 20 or re.search(r"\s", key_in)):
                    st.error("That does not look like a valid API key.")
                elif not model.strip():
                    st.error("Model name is required.")
                else:
                    ai_assistant.save_config(enabled=enabled, provider=provider, model=model, timeout=int(timeout),
                                             retries=int(retries))
                    if key_in:
                        try:
                            config.save_env({"GEMINI_API_KEY": key_in})
                        except OSError as e:
                            st.error(f"Could not write .env: {e}")
                    flash("success", "AI settings saved. Run the connection test.")
                    st.rerun()
        if st.button(":material/power: Test connection"):
            with st.spinner("Contacting the provider…"):
                ok, msg = ai_assistant.test_connection()
            flash("success" if ok else "error", msg)
            st.rerun()
        if cfg["last_test"]:
            st.caption(f"Last test: {cfg['last_test'].get('at')} UTC — {'OK' if cfg['last_test'].get('ok') else 'failed'}")

        st.markdown("#### Local fallback (Ollama)")
        st.caption("Free and offline. Used only when Gemini fails with a temporary error (busy / rate limit / timeout / "
                   "network). Never used when Gemini works, and never for API-key or model-name errors.")
        ocfg = ai_assistant.get_ollama_config()
        if ocfg["simulate_outage"]:
            st.warning("Gemini outage simulation is ON - answers come from the local fallback. Turn it off after the demo.")
        with st.form("ollama_settings"):
            o_on = st.checkbox("Use Ollama as local fallback", value=ocfg["enabled"])
            o_model = st.text_input("Ollama model", value=ocfg["model"],
                                    help=f"Default {ai_assistant.OLLAMA_DEFAULTS['model']} (small, runs on CPU). "
                                         f"Runtime: {ocfg['url']}")
            o_sim = st.checkbox("Simulate a Gemini outage (demo / testing only)", value=ocfg["simulate_outage"],
                                help="Leave OFF in normal use. When ON, Gemini is skipped as if it were overloaded, "
                                     "so you can show the local fallback live.")
            if st.form_submit_button("Save fallback settings"):
                ai_assistant.save_ollama_config(enabled=o_on, model=o_model, simulate_outage=o_sim)
                flash("success", "Local fallback settings saved.")
                st.rerun()
        if st.button(":material/computer: Test local fallback (Ollama)"):
            with st.spinner("Checking the local Ollama runtime…"):
                ok, msg = ai_assistant.ollama_test()
            flash("success" if ok else "warning", msg)
            st.rerun()


def page_integration() -> None:
    hero("Integration Health", "S1 Wazuh → S2 Triage Engine → SQLite → S3 AI → S4 Dashboard → Telegram")
    st.caption("“Connected” is shown only after a real check or a successful connection test — never just because settings exist.")
    if st.button(":material/power: Run connection tests (AI + Telegram)"):
        with st.spinner("Testing external services…"):
            ok_ai, m_ai = ai_assistant.test_connection()
            ok_tg, m_tg = tg.test_connection()
        flash("info", f"AI: {'OK' if ok_ai else 'FAILED'} — {m_ai}  |  Telegram: {'OK' if ok_tg else 'FAILED'} — {m_tg}")
        st.rerun()
    try:
        items = health_report()
    except Exception as e:                                   # a broken check must not break the page
        st.warning(f"Health check failed: {config.redact(e)}")
        items = []
    for i in range(0, len(items), 3):
        cols = st.columns(3)
        for c, item in zip(cols, items[i:i + 3]):
            with c, st.container(border=True):
                st.markdown(f"{STATE_ICONS.get(item['state'], '⚪')} **{item['component']}**")
                st.caption(f"{item['state']} · {item['detail']}")
    section("Data quality checks")
    icon = {"PASS": "🟢", "WARN": "🟡", "FAIL": "🔴"}
    try:
        checks = run_checks()
    except Exception as e:
        st.warning(f"Data quality checks failed: {config.redact(e)}")
        checks = []
    for name, status, detail in checks:
        st.markdown(f"{icon.get(status, '⚪')} **{name}** — {_md(detail)}")
    section("Import history (S2 → dashboard)")
    sl = db.get_sync_log(15)
    if sl:
        st.dataframe(pd.DataFrame(sl)[["created_at", "status", "stage", "inserted", "updated", "total", "error"]],
                     use_container_width=True, hide_index=True)
    else:
        st.caption("No import with changes or errors recorded yet.")
    backups = sorted(db.BACKUP_DIR.glob("*.db"), reverse=True)[:5] if db.BACKUP_DIR.exists() else []
    st.caption("Latest database backups: " + (", ".join(b.name for b in backups) if backups else "none yet"))


def page_architecture() -> None:
    hero("Platform Architecture", "From raw Wazuh alerts to a human decision - who builds what, and how it fits together")
    t_flow, t_inc, t_team, t_plan = st.tabs([":material/account_tree: System flow", ":material/compress: Alerts → incident",
                                              ":material/groups: Team & responsibilities", ":material/event_note: Four-day plan"])
    with t_flow:
        steps = [
            ("Controlled lab activity", "Kali Linux generates authorized test attacks against our own lab only.", "lab", "Lab · authorized"),
            ("Wazuh collects & alerts", "Ubuntu Server + Wazuh gather endpoint logs and raise real security alerts.", "lab", "S1 · real alerts"),
            ("Python Triage Engine", "Normalizes, deduplicates and correlates alerts into incidents.", "det", "S2 · rule-based, no AI"),
            ("Risk scoring", "Every incident gets a deterministic, explainable risk score and severity.", "det", "S2 · rule-based, no AI"),
            ("SQLite database", "Shared storage: alerts, incidents, AI outputs and analyst status.", "det", "Shared store"),
            ("Generative AI assistant", "Evidence-grounded summary and investigation suggestions. It never changes scores or blocks anything.", "ai", "S3 · advisory only"),
            ("Streamlit dashboard", "Incident list, details, severity, risk, AI panel and analyst status.", "det", "S4 · you are here"),
            ("Telegram bot", "Sends a short message when an incident meets the severity threshold.", "det", "S4 · notification only"),
            ("Human analyst", "Reviews every incident and decides on any response.", "hum", "Human decision"),
        ]
        html_steps = "".join(f'<div class="step"><div class="no">{n}</div><div class="tt">{esc(t)}</div><div class="dd">{esc(d)}</div>'
                             f'<span class="tag {k}">{esc(tag)}</span></div>' for n, (t, d, k, tag) in enumerate(steps, 1))
        st.markdown(f'<div class="flow">{html_steps}</div>', unsafe_allow_html=True)
        section("Data flow in this repository")
        st.graphviz_chart("""
        digraph {
          rankdir=LR; bgcolor="transparent";
          node [shape=box style="rounded,filled" fontname="Helvetica" fontcolor="white" color="#334155"];
          edge [color="#8c96ac"];
          kali [label="Kali Linux\\nControlled tests" fillcolor="#7f1d1d"];
          wazuh [label="Ubuntu + Wazuh\\nS1" fillcolor="#1e3a8a"];
          eng [label="Triage Engine\\nS2" fillcolor="#065f46"];
          edb [label="soc_incidents.db\\nengine output" fillcolor="#374151" shape=cylinder];
          sql [label="soc.db\\ndashboard store" fillcolor="#374151" shape=cylinder];
          ai [label="Gen AI Assistant\\nS3 (advisory)" fillcolor="#4c1d95"];
          dash [label="Streamlit Dashboard\\nS4" fillcolor="#0e7490"];
          tg [label="Telegram Bot\\nS4" fillcolor="#0369a1"];
          human [label="Human Analyst\\ndecides" fillcolor="#92400e"];
          kali -> wazuh -> eng -> edb -> sql; sql -> ai -> sql; sql -> dash -> human; sql -> tg -> human;
        }""")
    with t_inc:
        n = int(len(df)) if not df.empty else 0
        raw = int(df["alert_count"].sum()) if not df.empty else 0
        rows = "".join('<div>SSH login failed &nbsp;·&nbsp; same source &nbsp;·&nbsp; same target</div>' for _ in range(7))
        st.markdown(
            f'<div class="tie"><div><div class="k" style="color:var(--mu);font-size:.7rem;letter-spacing:.14em;text-transform:uppercase;margin-bottom:8px">Without triage · many separate alerts</div>'
            f'<div class="rows">{rows}<div>… and hundreds more</div></div></div>'
            f'<div class="arrow">➜</div>'
            f'<div class="pp" style="border-top:2px solid var(--gold)"><div class="k">With the Triage Engine · one incident</div>'
            f'<div class="big" style="color:var(--gold2)">1 incident</div>'
            f'<div class="n">Same source · same target · same pattern · volume · explainable risk score · next step: analyst reviews</div></div></div>',
            unsafe_allow_html=True)
        st.write("")
        c = st.columns(3)
        kpi(c[0], "Raw alerts in this database", raw, "ingested from the engine", "#5b8def")
        kpi(c[1], "Incidents they became", n, "correlated and scored", "#d4af37")
        kpi(c[2], "Noise reduction", f"{raw / max(n, 1):.0f}×" if n else "N/A", "fewer items for the analyst", "#34b27b")
        st.caption("The analyst starts from one clear incident instead of hundreds of rows. A human always decides on the response.")
    with t_team:
        team = [
            ("S1", "Wazuh & Security Lab", "Collects the real evidence", "Build and run the monitored lab and produce real Wazuh alerts.",
             "Wazuh showing real alerts, exported samples, a record of every test run.", "Wazuh runs, real alerts from a controlled SSH test are exported and documented.", False),
            ("S2", "Python SOC Triage Engine", "Turns alerts into incidents", "Turn raw alerts into correlated, scored incidents.",
             "Incident records with alert counts and risk scores in SQLite, plus tests of grouping and scoring.", "Real alerts become the expected incidents with explainable scores and the dashboard can read them.", False),
            ("S3", "Generative AI SOC Assistant", "Explains incidents, safely", "Help analysts understand incidents without deciding for them.",
             "A validated, evidence-grounded summary and investigation steps per incident, saved in the database.", "API failures fall back safely and the AI cannot trigger blocking or any other action.", False),
            ("S4", "Streamlit Dashboard & Integration", "Shows it all and connects it all", "Present results to the analyst and join the components into one platform.",
             "A dashboard reading stored data, Telegram messages for qualifying incidents, an end-to-end demo and progress evidence.", "The dashboard shows incidents, scores and AI summaries, Telegram fires, and the whole chain runs together.", True),
        ]
        cards = "".join(
            f'<div class="tc{" me" if me else ""}"><div class="h"><span class="s">{esc(sid)}</span><div><div class="n">{esc(nm)}</div><div class="r">{esc(role)}</div></div></div>'
            f'<dl><dt>Main task</dt><dd>{esc(task)}</dd><dt>Deliverable</dt><dd>{esc(dl)}</dd><dt>Ready when</dt><dd>{esc(rd)}</dd></dl></div>'
            for sid, nm, role, task, dl, rd, me in team)
        st.markdown(f'<div class="team">{cards}</div>', unsafe_allow_html=True)
        st.caption("S4 (highlighted) is this dashboard. Shared interface for the other students: soc/db.py and data/soc_incidents.db.")
    with t_plan:
        days = [
            ("Day 1", "Agree and start in parallel", ["Create the Ubuntu VM, start Wazuh", "Draft incident format, labelled synthetic alerts", "Set up Gemini API, mock incidents", "Repository, dashboard skeleton, architecture diagram"]),
            ("Day 2", "First standalone results", ["First real alerts from a controlled test", "Grouping and scoring on test data", "Summaries from mock incidents, fallback", "Dashboard reads stored incidents, Telegram test message"]),
            ("Day 3", "Integrate and test", ["Controlled SSH tests, exported alerts", "Run the engine on real alerts", "Run on real-derived incidents, check claims", "Connect engine, AI and dashboard, Telegram for qualifying incidents"]),
            ("Day 4", "Stabilize and prove", ["Rehearse a live scenario", "Freeze rules, results table", "Final checks, show safe fallback", "Report, slides, rehearsals, evidence folder"]),
        ]
        roles = ["S1 Wazuh & Lab", "S2 Triage Engine", "S3 AI Assistant", "S4 Dashboard & Integration"]
        for col, (d, ph, tasks) in zip(st.columns(4), days):
            with col, st.container(border=True):
                st.markdown(f"**{d}** · {ph}")
                for r, t in zip(roles, tasks):
                    st.caption(f"**{r}** — {t}")
        st.warning("Synthetic test data must be labelled SYNTHETIC everywhere and is never presented as real Wazuh telemetry. "
                   "If Wazuh is not ready, say so and keep demonstrating on labelled synthetic data.")


{"Workspace": page_workspace, "Analytics": page_analytics, "Incidents": page_incidents, "Notifications": page_notifications,
 "AI Assistant": page_ai, "System": page_system}[page]()
