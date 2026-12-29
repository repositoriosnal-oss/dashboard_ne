# -*- coding: utf-8 -*-
"""
CONTABILIDAD — Disponibilidad Bancaria
Tablero ejecutivo + carga auditada de saldos diarios por banco y tipo de cuenta.

Autocontenido: solo depende de src.conexion_db.conn.
Tema claro. La fuente de los iconos de Streamlit NO se sobrescribe.
"""
from __future__ import annotations

import io
import re
import unicodedata
from datetime import date, datetime, timedelta
from html import escape

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import text

from src.conexion_db import conn

try:
    st.set_page_config(page_title="Disponibilidad Bancaria", page_icon="🏦", layout="wide")
except Exception:
    pass

# ══════════════════════════════════════════════════════════════════════
# ACCESO
# ══════════════════════════════════════════════════════════════════════
ROLES = ["contabilidad", "gerente", "admin"]
ROL = st.session_state.get("rol_actual")
USUARIO = st.session_state.get("usuario_actual", "desconocido")
NOMBRE_USR = st.session_state.get("nombre_completo", USUARIO)

if ROL not in ROLES:
    st.error("⛔ Acceso denegado. Módulo disponible para Contabilidad, Gerencia y Administración.")
    st.stop()

# ══════════════════════════════════════════════════════════════════════
# PALETA — tesorería: verde profundo, oro, índigo, coral
# ══════════════════════════════════════════════════════════════════════
C = {
    "bg": "#F7F6F3", "surface": "#FFFFFF", "surface2": "#FBFAF8",
    "line": "#E4E0D9", "line2": "#EFECE6",
    "txt": "#1B1A17", "mut": "#6F6A61",
    "primary": "#0F766E", "primary2": "#0D9488",
    "gold": "#B45309", "gold2": "#F59E0B",
    "indigo": "#4F46E5", "up": "#047857", "down": "#BE123C",
    "warn": "#B45309", "info": "#1D4ED8",
}
SERIE = ["#0F766E", "#4F46E5", "#B45309", "#BE123C", "#7C3AED",
         "#0891B2", "#4D7C0F", "#DB2777"]
TIPO_COL = {
    "CORRIENTE": "#0F766E", "AHORROS": "#0EA5E9", "CANJE": "#F59E0B",
    "RENTA LIQUIDEZ": "#8B5CF6", "FIDUCIA": "#DB2777", "CDT": "#4D7C0F",
    "INVERSIONES": "#7C3AED", "FONDOS": "#0891B2",
}
TIPOS_LIQUIDEZ = {"CORRIENTE", "AHORROS"}
TIPOS_INVERSION = {"RENTA LIQUIDEZ", "FIDUCIA", "CDT", "INVERSIONES", "FONDOS"}
TIPO_CANJE = "CANJE"

CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600;700&family=Barlow:wght@400;500;600;700&display=swap');

:root{
  --bg:#F7F6F3; --surface:#FFFFFF; --surface2:#FBFAF8;
  --line:#E4E0D9; --line2:#EFECE6;
  --txt:#1B1A17; --mut:#6F6A61;
  --primary:#0F766E; --primary2:#0D9488; --gold:#B45309; --gold2:#F59E0B;
  --indigo:#4F46E5; --up:#047857; --down:#BE123C; --warn:#B45309; --info:#1D4ED8;
  --font:'Barlow','Segoe UI',system-ui,-apple-system,Arial,sans-serif;
  --fnum:'Barlow Condensed','Arial Narrow','Segoe UI',sans-serif;
  color-scheme: light !important;
}

html, body, .stApp,
[data-testid="stAppViewContainer"],
[data-testid="stMain"],
[data-testid="stMainBlockContainer"]{
  background:
    radial-gradient(58vw 46vh at 8% -12%, rgba(13,148,136,.13), transparent 62%),
    radial-gradient(48vw 42vh at 96% 4%, rgba(245,158,11,.12), transparent 60%),
    radial-gradient(52vw 50vh at 50% 108%, rgba(79,70,229,.09), transparent 64%),
    var(--bg) !important;
  color: var(--txt) !important;
}
[data-testid="stHeader"]{ background: rgba(247,246,243,.86) !important; backdrop-filter: blur(10px); }
[data-testid="stToolbar"], [data-testid="stDecoration"]{ background: transparent !important; }
[data-testid="stSidebar"]{ background: var(--surface) !important; border-right:1px solid var(--line); }
[data-testid="stSidebar"] p, [data-testid="stSidebar"] li{ color: var(--txt) !important; }

/* ══════════════════════════════════════════════════════════════
   TIPOGRAFÍA — SOLO elementos de texto.
   NUNCA span/div/label genéricos: ahí viven los iconos de Streamlit.
   ══════════════════════════════════════════════════════════════ */
.stApp p, .stApp li, .stApp td, .stApp th,
[data-testid="stMarkdownContainer"] p,
[data-testid="stMarkdownContainer"] li,
[data-testid="stWidgetLabel"] p,
[data-testid="stCaptionContainer"] p,
[data-testid="stSidebarNavLink"] p,
[data-testid="stSidebarNav"] p,
button[data-testid^="stBaseButton"] p,
[data-testid="stDownloadButton"] button p,
[data-testid="stFileUploaderDropzoneInstructions"] p,
[data-testid="stMetricLabel"] p,
[data-testid="stTab"] p,
[data-testid="stRadio"] label p,
[data-testid="stCheckbox"] label p,
[data-testid="stToggle"] label p,
[data-testid="stExpander"] summary p{
  font-family: var(--font);
}
.stApp h1,.stApp h2,.stApp h3,.stApp h4,.stApp h5{
  font-family: var(--fnum); color: var(--txt) !important; letter-spacing:.01em;
}

/* ══════════════════════════════════════════════════════════════
   ICONOS MATERIAL — restauración explícita y blindada.
   Sin esto, los nombres de ligadura (home, savings, sync, upload…)
   se leen como texto y enciman el menú.
   ══════════════════════════════════════════════════════════════ */
[data-testid="stIconMaterial"],
[data-testid="stIconMaterial"] *,
span[class*="material-symbols"],
span[class*="material-icons"],
span[class*="stIcon"],
.material-symbols-rounded,
.material-symbols-outlined,
.material-symbols-sharp,
.material-icons,
[data-testid="stSidebarCollapseButton"] span,
[data-testid="stSidebarHeader"] button span,
[data-testid="stFileUploaderDropzoneInstructions"] span[aria-hidden="true"],
[data-testid="stFileUploaderDeleteBtn"] span{
  font-family: "Material Symbols Rounded","Material Symbols Outlined","Material Icons",
               "Material Symbols Sharp" !important;
  font-weight: normal !important;
  font-style: normal !important;
  font-size: 20px !important;
  line-height: 1 !important;
  letter-spacing: normal !important;
  text-transform: none !important;
  white-space: nowrap !important;
  word-wrap: normal !important;
  direction: ltr !important;
  -webkit-font-feature-settings: 'liga' !important;
  font-feature-settings: 'liga' !important;
  -webkit-font-smoothing: antialiased !important;
  font-variation-settings: 'FILL' 0,'wght' 400,'GRAD' 0,'opsz' 20 !important;
}

/* Sidebar: filas alineadas, sin encimado */
[data-testid="stSidebarNav"] ul{ gap:.1rem; }
[data-testid="stSidebarNavLink"], [data-testid="stSidebarNav"] a{
  display:flex !important; align-items:center !important; gap:.55rem !important;
  min-height:2.15rem; padding:.32rem .6rem !important; border-radius:.5rem;
  line-height:1.3 !important; overflow:hidden;
}
[data-testid="stSidebarNavLink"] [data-testid="stIconMaterial"]{ flex:0 0 20px; }
[data-testid="stSidebarNavLink"] p{
  margin:0 !important; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
  font-size:.92rem; font-weight:500;
}
[data-testid="stSidebarNavLink"][aria-current="page"]{
  background: rgba(15,118,110,.10) !important;
}
[data-testid="stSidebarNavLink"][aria-current="page"] p{ color: var(--primary) !important; font-weight:700; }
[data-testid="stSidebarUserContent"]{ padding-top:.4rem; }

[data-testid="stMarkdownContainer"] p, [data-testid="stMarkdownContainer"] li{ color: var(--txt); }
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p{ color: var(--mut) !important; }
[data-testid="stWidgetLabel"] p, [data-testid="stWidgetLabel"] label{
  color: var(--mut) !important; font-weight:600; font-size:.82rem;
}

/* Tabs */
[data-testid="stTabs"] [role="tablist"]{ gap:.35rem; border-bottom:1px solid var(--line); }
[data-testid="stTab"]{ background: transparent !important; }
[data-testid="stTab"] p{ color: var(--mut) !important; font-weight:600; font-size:.95rem; }
[data-testid="stTab"][aria-selected="true"] p{ color: var(--primary) !important; }
[data-baseweb="tab-highlight"], [data-testid="stTabs"] .react-aria-SelectionIndicator{
  background: var(--primary) !important; height:3px; border-radius:3px;
}

/* Alerts */
[data-testid="stAlert"]{ border-radius:.7rem; border:1px solid var(--line); }
[data-testid="stAlert"] p, [data-testid="stAlert"] li{ color: var(--txt) !important; }
[data-testid="stAlertContentInfo"]{ background: rgba(29,78,216,.07) !important; }
[data-testid="stAlertContentSuccess"]{ background: rgba(4,120,87,.08) !important; }
[data-testid="stAlertContentWarning"]{ background: rgba(180,83,9,.09) !important; }
[data-testid="stAlertContentError"]{ background: rgba(190,18,60,.08) !important; }

/* Inputs */
[data-baseweb="select"] > div, [data-baseweb="input"] > div,
[data-testid="stTextInput"] input, [data-testid="stNumberInput"] input,
[data-testid="stTextArea"] textarea, [data-testid="stDateInput"] input{
  background: var(--surface) !important; border-color: var(--line) !important;
  color: var(--txt) !important; border-radius:.55rem !important;
}
[data-baseweb="popover"] [role="listbox"], [data-baseweb="menu"]{
  background: var(--surface) !important; border:1px solid var(--line);
}
[data-baseweb="menu"] li, [role="option"]{ color: var(--txt) !important; background: var(--surface) !important; }
[role="option"]:hover{ background: var(--surface2) !important; }
[data-baseweb="tag"]{ background: rgba(15,118,110,.12) !important; }
[data-baseweb="tag"] span{ color: var(--primary) !important; }

/* Buttons */
button[data-testid^="stBaseButton"], a[data-testid^="stBaseLinkButton"],
[data-testid="stDownloadButton"] button, [data-testid="stFileUploaderDropzone"] button{
  border-radius:.6rem !important; font-weight:600 !important;
  border:1px solid var(--line) !important; background: var(--surface) !important;
  color: var(--txt) !important;
  transition: transform .12s ease, box-shadow .12s ease, border-color .12s ease;
}
button[data-testid^="stBaseButton"]:hover, [data-testid="stDownloadButton"] button:hover{
  border-color: var(--primary2) !important; color: var(--primary) !important;
  transform: translateY(-1px); box-shadow: 0 6px 18px rgba(15,118,110,.14);
}
button[data-testid="stBaseButton-primary"],
[data-testid="stFormSubmitButton"] button[kind="primaryFormSubmit"]{
  background: linear-gradient(135deg, var(--primary) 0%, var(--primary2) 100%) !important;
  color:#fff !important; border-color: transparent !important;
  box-shadow: 0 8px 22px rgba(15,118,110,.26);
}
button[data-testid="stBaseButton-primary"] p,
[data-testid="stFormSubmitButton"] button[kind="primaryFormSubmit"] p{ color:#fff !important; }
button[data-testid="stBaseButton-primary"] [data-testid="stIconMaterial"]{ color:#fff !important; }
button[data-testid="stBaseButton-primary"]:hover{
  transform: translateY(-1px); box-shadow: 0 12px 28px rgba(15,118,110,.32);
}
button:disabled{ opacity:.5 !important; transform:none !important; box-shadow:none !important; }

/* Uploader */
[data-testid="stFileUploaderDropzone"]{
  background: linear-gradient(180deg, rgba(13,148,136,.06), rgba(245,158,11,.05)) !important;
  border: 2px dashed var(--primary2) !important; border-radius: .9rem !important; padding: 1.1rem !important;
}
[data-testid="stFileUploaderDropzoneInstructions"] p{ color: var(--txt) !important; }
[data-testid="stFileUploaderFileName"], [data-testid="stFileUploaderFile"] p{ color: var(--txt) !important; }

/* Metrics */
[data-testid="stMetric"]{
  background: var(--surface); border:1px solid var(--line); border-radius:.7rem; padding:.7rem .85rem;
}
[data-testid="stMetricLabel"] p{
  color: var(--mut) !important; font-weight:600; font-size:.76rem;
  text-transform:uppercase; letter-spacing:.05em;
}
[data-testid="stMetricValue"]{ color: var(--txt) !important; font-family: var(--fnum); font-weight:700; }

/* Tables / expanders / charts */
[data-testid="stDataFrame"], [data-testid="stTable"]{
  border:1px solid var(--line); border-radius:.7rem; overflow:hidden; background: var(--surface);
}
[data-testid="stExpander"] details{ border:1px solid var(--line); border-radius:.7rem; background: var(--surface); }
[data-testid="stExpander"] summary p{ color: var(--txt) !important; font-weight:600; }
[data-testid="stExpander"] summary:hover p{ color: var(--primary) !important; }
[data-testid="stPlotlyChart"]{
  background: var(--surface); border:1px solid var(--line); border-radius:.8rem; padding:.4rem;
}
[data-testid="stCheckbox"] label p, [data-testid="stToggle"] label p,
[data-testid="stRadio"] label p{ color: var(--txt) !important; }
hr{ border-color: var(--line) !important; }

/* Scrollbars propios */
*{ scrollbar-width: thin; scrollbar-color: var(--primary2) var(--line2); }
::-webkit-scrollbar{ width:11px; height:11px; }
::-webkit-scrollbar-track{ background: var(--line2); border-radius:99px; }
::-webkit-scrollbar-thumb{
  background: linear-gradient(180deg, var(--primary2), var(--primary));
  border-radius:99px; border:2px solid var(--line2);
}
::-webkit-scrollbar-thumb:hover{ background: linear-gradient(180deg, var(--gold2), var(--gold)); }
::-webkit-scrollbar-corner{ background: var(--line2); }

/* ── Componentes propios ── */
.sb-hd{
  display:flex; justify-content:space-between; align-items:flex-end; gap:1.2rem; flex-wrap:wrap;
  padding:1rem 1.25rem; margin-bottom:1rem; border-radius:1rem;
  background: linear-gradient(120deg, rgba(15,118,110,.10) 0%, rgba(255,255,255,.9) 42%, rgba(245,158,11,.12) 100%);
  border:1px solid var(--line); box-shadow: 0 10px 30px rgba(27,26,23,.06);
}
.sb-hd .t1{ font-family:var(--fnum); font-size:2rem; font-weight:700; line-height:1.05; color:var(--txt); }
.sb-hd .t2{ font-family:var(--font); font-size:.86rem; color:var(--mut); margin-top:.28rem; }
.sb-hd .badge{
  display:inline-flex; align-items:center; gap:.4rem; font-family:var(--font);
  font-size:.7rem; font-weight:700; letter-spacing:.08em; text-transform:uppercase;
  color:var(--primary); background:rgba(13,148,136,.13);
  border:1px solid rgba(13,148,136,.28); border-radius:99px; padding:.2rem .6rem; margin-bottom:.45rem;
}
.sb-corte{ text-align:right; }
.sb-corte .l{ font-family:var(--font); font-size:.68rem; text-transform:uppercase; letter-spacing:.1em; color:var(--mut); font-weight:700; }
.sb-corte .v{ font-family:var(--fnum); font-size:1.5rem; font-weight:700; color:var(--primary); line-height:1.1; }
.sb-corte .s{ font-family:var(--font); font-size:.76rem; color:var(--mut); }

.sb-grid{ display:grid; grid-template-columns:repeat(auto-fit,minmax(196px,1fr)); gap:.8rem; margin:.2rem 0 1.1rem; }
.sb-k{
  position:relative; background:var(--surface); border:1px solid var(--line);
  border-left:4px solid var(--c,var(--primary)); border-radius:.8rem; padding:.8rem .95rem;
  box-shadow: 0 4px 14px rgba(27,26,23,.05); overflow:hidden;
}
.sb-k::after{
  content:""; position:absolute; right:-28px; top:-28px; width:82px; height:82px; border-radius:50%;
  background: var(--c,var(--primary)); opacity:.07;
}
.sb-k .l{ font-family:var(--font); font-size:.68rem; text-transform:uppercase; letter-spacing:.07em; color:var(--mut); font-weight:700; }
.sb-k .v{ font-family:var(--fnum); font-size:1.72rem; font-weight:700; color:var(--txt); line-height:1.1; margin-top:.28rem; font-variant-numeric:tabular-nums; }
.sb-k .s{ font-family:var(--font); font-size:.76rem; color:var(--mut); margin-top:.18rem; font-variant-numeric:tabular-nums; }
.sb-k .s.up{ color:var(--up); font-weight:600; } .sb-k .s.dn{ color:var(--down); font-weight:600; }

.sb-panel{ background:var(--surface); border:1px solid var(--line); border-radius:.85rem; padding:.75rem .95rem; box-shadow:0 4px 14px rgba(27,26,23,.05); }
.sb-panel h5{ margin:.1rem 0 .5rem; font-size:1.02rem; color:var(--txt); }

.sb-steps{ display:grid; grid-template-columns:repeat(auto-fit,minmax(215px,1fr)); gap:.8rem; margin:.4rem 0 1rem; }
.sb-step{ background:var(--surface); border:1px solid var(--line); border-radius:.8rem; padding:.85rem .95rem; }
.sb-step .n{
  display:inline-flex; align-items:center; justify-content:center; width:1.6rem; height:1.6rem; border-radius:50%;
  background: linear-gradient(135deg,var(--primary),var(--primary2)); color:#fff;
  font-family:var(--font); font-weight:700; font-size:.85rem; margin-bottom:.4rem;
}
.sb-step .h{ font-family:var(--font); font-weight:700; color:var(--txt); font-size:.95rem; }
.sb-step .p{ font-family:var(--font); font-size:.82rem; color:var(--mut); margin-top:.2rem; line-height:1.4; }

.sb-note{ font-family:var(--font); font-size:.8rem; color:var(--mut); line-height:1.45; margin-top:.45rem; }
.sb-tag{
  display:inline-block; font-family:var(--font); font-size:.7rem; font-weight:700;
  padding:.14rem .5rem; border-radius:99px;
  background:rgba(180,83,9,.12); color:var(--gold); border:1px solid rgba(180,83,9,.26);
}
.sb-demo{
  font-family:var(--font);
  background: linear-gradient(120deg, rgba(245,158,11,.12), rgba(255,255,255,.85));
  border:1px solid rgba(180,83,9,.28); border-radius:.8rem; padding:.7rem .9rem; margin-bottom:.8rem;
  font-size:.85rem; color:var(--txt);
}
</style>
"""
st.markdown(CSS, unsafe_allow_html=True)


# ══════════════════════════════════════════════════════════════════════
# FORMATO es-CO
# ══════════════════════════════════════════════════════════════════════
def num(v, dec=0, signo=False) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    s = f"{float(v):+,.{dec}f}" if signo else f"{float(v):,.{dec}f}"
    return s.replace(",", "§").replace(".", ",").replace("§", ".")


def cop(v, dec=0) -> str:
    return "—" if v is None or pd.isna(v) else "$ " + num(v, dec)


def corto(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    a = abs(v)
    if a >= 1e9:
        return f"$ {num(v / 1e9, 2)} mil M"
    if a >= 1e6:
        return f"$ {num(v / 1e6, 1)} M"
    return "$ " + num(v, 0)


MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def f_larga(d) -> str:
    if d is None:
        return "—"
    d = pd.Timestamp(d)
    return f"{DIAS[d.weekday()]} {d.day} {MESES[d.month - 1]} {d.year}"


def mostrar_fig(fig, key=None):
    cfg = {"displayModeBar": False, "responsive": True}
    try:
        st.plotly_chart(fig, width="stretch", config=cfg, key=key)
    except Exception:
        st.plotly_chart(fig, use_container_width=True, config=cfg, key=key)


def estilo_fig(fig, alto=380):
    fig.update_layout(
        height=alto, paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        font=dict(family="Barlow, Segoe UI, sans-serif", color=C["txt"], size=13),
        margin=dict(l=12, r=18, t=26, b=12), hovermode="closest", separators=",.",
        legend=dict(orientation="h", y=1.12, x=0, font=dict(size=12, color=C["txt"])),
        hoverlabel=dict(bgcolor="#FFFFFF", bordercolor=C["line"],
                        font=dict(color=C["txt"], size=13)),
    )
    fig.update_xaxes(gridcolor=C["line2"], zeroline=False, linecolor=C["line"],
                     tickfont=dict(color=C["mut"]))
    fig.update_yaxes(gridcolor=C["line2"], zeroline=False, linecolor=C["line"],
                     tickfont=dict(color=C["mut"]), tickformat=",.0f", automargin=True)
    return fig


def tarjetas(items):
    h = ['<div class="sb-grid">']
    for lab, val, sub, col, cls in items:
        h.append(f'<div class="sb-k" style="--c:{col}"><div class="l">{escape(lab)}</div>'
                 f'<div class="v">{escape(val)}</div><div class="s {cls}">{escape(sub)}</div></div>')
    st.markdown("".join(h) + "</div>", unsafe_allow_html=True)


# ══════════════════════════════════════════════════════════════════════
# TABLAS (idempotente)
# ══════════════════════════════════════════════════════════════════════
with conn.session as _c:
    _c.execute(text("""
        CREATE TABLE IF NOT EXISTS app.saldos_bancarios (
            id SERIAL PRIMARY KEY,
            fecha DATE NOT NULL,
            banco TEXT NOT NULL,
            tipo_cuenta TEXT NOT NULL,
            cuenta TEXT NOT NULL DEFAULT '',
            valor NUMERIC(18,2) NOT NULL,
            entidad TEXT,
            origen TEXT DEFAULT 'excel',
            cargado_por TEXT,
            creado_en TIMESTAMPTZ DEFAULT now(),
            actualizado_en TIMESTAMPTZ,
            UNIQUE (fecha, banco, tipo_cuenta, cuenta)
        )"""))
    _c.execute(text("ALTER TABLE app.saldos_bancarios ADD COLUMN IF NOT EXISTS origen TEXT DEFAULT 'excel'"))
    _c.execute(text("CREATE INDEX IF NOT EXISTS ix_saldos_fecha ON app.saldos_bancarios (fecha)"))
    _c.execute(text("""
        CREATE TABLE IF NOT EXISTS app.saldos_auditoria (
            id SERIAL PRIMARY KEY,
            fecha DATE, banco TEXT, tipo_cuenta TEXT, cuenta TEXT,
            accion TEXT NOT NULL,
            valor_anterior NUMERIC(18,2), valor_nuevo NUMERIC(18,2),
            motivo TEXT, usuario TEXT, nombre_usuario TEXT, rol TEXT, archivo TEXT,
            momento TIMESTAMPTZ DEFAULT now()
        )"""))
    _c.commit()


def auditar(con, d):
    con.execute(text("""
        INSERT INTO app.saldos_auditoria
            (fecha, banco, tipo_cuenta, cuenta, accion, valor_anterior, valor_nuevo,
             motivo, usuario, nombre_usuario, rol, archivo)
        VALUES (:fecha,:banco,:tipo_cuenta,:cuenta,:accion,:valor_anterior,:valor_nuevo,
                :motivo,:usuario,:nombre_usuario,:rol,:archivo)"""), d)


# ══════════════════════════════════════════════════════════════════════
# LÓGICA PURA
# ══════════════════════════════════════════════════════════════════════
COLUMNAS = ["fecha", "banco", "tipo_cuenta", "valor", "cuenta"]
OBLIG = ["fecha", "banco", "tipo_cuenta", "valor"]
ALIAS = {
    "fecha": {"fecha", "fecha_del_extracto", "fecha_reporte", "dia", "fecha_corte", "fecha_extracto"},
    "banco": {"banco", "nombre_banco", "nombre_del_banco", "entidad", "banco_nombre"},
    "tipo_cuenta": {"tipo_cuenta", "tipo_de_cuenta", "tipo", "cuenta_tipo", "producto"},
    "valor": {"valor", "saldo", "saldo_actual", "monto", "valor_saldo", "disponible"},
    "cuenta": {"cuenta", "numero_cuenta", "nro_cuenta", "alias", "ultimos4", "ultimos_4", "id_cuenta"},
}
ETIQ = {"NUEVO": "🟢 Nuevo", "SIN_CAMBIO": "⏭️ Sin cambio", "CAMBIO": "🟡 Corrección",
        "ERROR": "🔴 Error", "OMITIDA": "⚪ Omitida"}


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", s.lower().strip()).strip("_")


def _txt(v) -> str:
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    s = str(v).strip()
    return "" if s.lower() in ("nan", "none", "nat") else s


def norm_banco(v) -> str:
    s = " ".join(_txt(v).upper().split())
    return re.sub(r"\s*-\s*", " - ", s)


def entidad_de(banco: str) -> str:
    s = norm_banco(banco).split(" - ")[0].strip()
    s = re.sub(r"^BANCO\s+DE\s+", "", s)
    s = re.sub(r"^BANCO\s+", "", s)
    return s or norm_banco(banco)


def norm_tipo(v) -> str:
    return " ".join(_txt(v).upper().split())


def parse_valor(v):
    if isinstance(v, bool):
        return None, False
    if isinstance(v, (int, float)):
        return (None, False) if pd.isna(v) else (float(v), True)
    s = _txt(v)
    if not s:
        return None, False
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"[^\d.,\-]", "", s)
    if not s or s in ("-", ".", ",", "-.", "-,"):
        return None, False
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", "") if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", s) else s.replace(",", ".")
    elif "." in s:
        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", s):
            s = s.replace(".", "")
    try:
        x = float(s)
    except ValueError:
        return None, False
    x = -abs(x) if neg else x
    return (0.0 if x == 0 else x), True


def detectar_orden(valores):
    prim, seg = [], []
    for v in valores:
        m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})$", _txt(v))
        if m:
            prim.append(int(m.group(1)))
            seg.append(int(m.group(2)))
    if not prim:
        return "DMY", "las fechas ya vienen como fecha de Excel (sin ambigüedad)"
    if max(seg) > 12:
        return "MDY", f"hay un segundo número {max(seg)} > 12 → mes/día/año"
    if max(prim) > 12:
        return "DMY", f"hay un primer número {max(prim)} > 12 → día/mes/año"
    return "DMY", "todos los números son ≤ 12: confirma el formato abajo"


def parse_fecha(v, orden="DMY"):
    if v is pd.NaT:
        return None, True
    if isinstance(v, (datetime, pd.Timestamp)):
        return (None, True) if pd.isna(v) else (v.date(), True)
    if isinstance(v, date):
        return v, True
    s = _txt(v)
    if not s:
        return None, True
    if re.fullmatch(r"\d+(?:\.0+)?", s) and 20000 < float(s) < 80000:
        return (datetime(1899, 12, 30) + timedelta(days=int(float(s)))).date(), True
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s):
        d = pd.to_datetime(s, errors="coerce")
    else:
        d = pd.to_datetime(s, errors="coerce", dayfirst=(orden == "DMY"))
    return (None, False) if pd.isna(d) else (d.date(), True)


def leer_excel(fuente) -> pd.DataFrame:
    if isinstance(fuente, (bytes, bytearray)):
        fuente = io.BytesIO(fuente)
    try:
        xl = pd.ExcelFile(fuente)
    except Exception as e:
        raise ValueError(f"No se pudo abrir el archivo. Debe ser un .xlsx válido ({e}).")
    hoja = next((h for h in xl.sheet_names if _norm(h) in ("saldos", "saldos_bancarios")), xl.sheet_names[0])
    df = xl.parse(hoja, dtype=object)
    ren = {}
    for c in df.columns:
        n = _norm(c)
        for of, al in ALIAS.items():
            if n in al and of not in ren.values():
                ren[c] = of
                break
    df = df.rename(columns=ren)
    faltan = [c for c in OBLIG if c not in df.columns]
    if faltan:
        raise ValueError(f"En la hoja «{hoja}» faltan las columnas: {', '.join(faltan)}. "
                         "Descarga la plantilla y copia tus datos sin cambiar los encabezados.")
    for c in COLUMNAS:
        if c not in df.columns:
            df[c] = None
    df = df[COLUMNAS].copy()
    df["_fila"] = df.index + 2
    vac = df[OBLIG].map(lambda x: _txt(x) == "").all(axis=1)
    return df[~vac].reset_index(drop=True)


def _clave(f, b, t, c):
    return (f, norm_banco(b), norm_tipo(t), _txt(c))


def clasificar(df, existentes, orden="DMY", hoy=None):
    hoy = hoy or date.today()
    prev = {}
    if existentes is not None and len(existentes):
        for _, r in existentes.iterrows():
            f, _ = parse_fecha(r["fecha"], orden)
            if f is None:
                continue
            v, _ = parse_valor(r["valor"])
            prev[_clave(f, r["banco"], r["tipo_cuenta"], r.get("cuenta"))] = float(v or 0.0)

    filas, regs, vistos = [], [], {}
    for _, r in df.iterrows():
        fila = int(r["_fila"])
        errs, avisos = [], []
        f, okf = parse_fecha(r["fecha"], orden)
        banco, tipo, cuenta = norm_banco(r["banco"]), norm_tipo(r["tipo_cuenta"]), _txt(r["cuenta"])
        valor, okv = parse_valor(r["valor"])

        if not okf or f is None:
            errs.append("Fecha inválida o vacía.")
        elif f > hoy + timedelta(days=1):
            errs.append(f"Fecha futura ({f}).")
        elif f.year < 2015:
            errs.append(f"Fecha fuera de rango ({f}).")
        if not banco:
            errs.append("Banco obligatorio.")
        if not tipo:
            errs.append("Tipo de cuenta obligatorio.")
        if not okv or valor is None:
            errs.append("Valor inválido o vacío.")

        cl = _clave(f, banco, tipo, cuenta) if f else None
        if cl is not None:
            if cl in vistos:
                errs.append(f"Llave repetida en el archivo (también fila {vistos[cl]}). "
                            "Si son dos cuentas distintas del mismo banco y tipo, usa la columna «cuenta».")
            elif not errs:
                vistos[cl] = fila

        if errs:
            estado, anterior, dif = "ERROR", None, None
        elif cl in prev:
            anterior = prev[cl]
            dif = valor - anterior
            estado = "SIN_CAMBIO" if abs(dif) < 0.005 else "CAMBIO"
        else:
            estado, anterior, dif = "NUEVO", None, None

        if estado in ("NUEVO", "CAMBIO"):
            regs.append({"fila": fila, "fecha": f, "banco": banco, "tipo_cuenta": tipo,
                         "cuenta": cuenta, "valor": float(valor), "entidad": entidad_de(banco),
                         "estado": estado, "valor_anterior": anterior})

        filas.append({"Fila Excel": fila, "Estado": ETIQ[estado], "Fecha": f, "Banco": banco,
                      "Entidad": entidad_de(banco), "Tipo": tipo, "Cuenta": cuenta or "—",
                      "Valor en BD": anterior, "Valor Excel": valor, "Diferencia": dif,
                      "Detalle": " · ".join(errs + avisos), "_estado": estado})

    cols = ["Fila Excel", "Estado", "Fecha", "Banco", "Entidad", "Tipo", "Cuenta",
            "Valor en BD", "Valor Excel", "Diferencia", "Detalle", "_estado"]
    return pd.DataFrame(filas, columns=cols), regs


def anomalias(regs, existentes, umbral_pct=35.0, umbral_abs=500_000_000.0):
    out = []
    if not regs:
        return out
    ex = existentes if existentes is not None else pd.DataFrame(
        columns=["fecha", "banco", "tipo_cuenta", "cuenta", "valor"])
    if len(ex):
        ex = ex.copy()
        ex["_f"] = pd.to_datetime(ex["fecha"], errors="coerce").dt.date
        ex["_v"] = [parse_valor(v)[0] or 0.0 for v in ex["valor"]]
        ex["_bn"] = ex["banco"].map(norm_banco)
        ex["_tp"] = ex["tipo_cuenta"].map(norm_tipo)
        ex["_cu"] = ex["cuenta"].map(_txt)

    fechas = sorted({r["fecha"] for r in regs})

    if len(ex):
        ult = max(ex["_f"].dropna())
        esperado = {(b, t, c) for b, t, c in zip(ex.loc[ex["_f"] == ult, "_bn"],
                                                ex.loc[ex["_f"] == ult, "_tp"],
                                                ex.loc[ex["_f"] == ult, "_cu"])}
        for f in fechas:
            presente = {(r["banco"], r["tipo_cuenta"], r["cuenta"]) for r in regs if r["fecha"] == f}
            faltan = sorted(esperado - presente)
            if faltan and len(presente) < len(esperado):
                out.append(("alto", f"Corte incompleto del {f:%d/%m/%Y}",
                            "No vienen: " + ", ".join(f"{b} · {t}" for b, t, _ in faltan[:8])
                            + ". El total consolidado caería artificialmente."))

    for r in regs:
        ref = None
        if len(ex):
            m = ex[(ex["_bn"] == r["banco"]) & (ex["_tp"] == r["tipo_cuenta"])
                   & (ex["_cu"] == r["cuenta"]) & (ex["_f"] < r["fecha"])]
            if len(m):
                ref = float(m.sort_values("_f").iloc[-1]["_v"])
        v, et = r["valor"], f"{r['banco']} · {r['tipo_cuenta']}"
        if v == 0:
            out.append(("medio", f"Saldo en $0 — {et}",
                        f"{r['fecha']:%d/%m/%Y}: confirma si la cuenta está en cero o la celda quedó sin diligenciar."))
        elif v < 0:
            out.append(("medio", f"Saldo negativo — {et}",
                        f"{r['fecha']:%d/%m/%Y}: {cop(v, 2)}. Confirma si es sobregiro real."))
        if ref is not None and ref > 0:
            pct, razon = (v / ref - 1) * 100, v / ref
            if razon >= 10 or razon <= 0.1:
                out.append(("alto", f"Posible error de ceros — {et}",
                            f"Pasó de {cop(ref)} a {cop(v)} (×{num(razon, 2)}). Revisa si se digitó un cero de más o de menos."))
            elif abs(pct) >= umbral_pct and abs(v - ref) >= umbral_abs:
                out.append(("medio", f"Variación fuerte — {et}",
                            f"{num(pct, 1, True)} % ({cop(v - ref)}) frente al último corte. Confirma que el movimiento es real."))
            elif abs(v - ref) < 0.005:
                out.append(("info", f"Saldo idéntico al corte anterior — {et}",
                            "Variación $0. En cuentas operativas puede indicar que no se actualizó la celda."))

    todas = sorted(set(fechas) | (set(ex["_f"].dropna()) if len(ex) else set()))
    for a, b in zip(todas, todas[1:]):
        d = (b - a).days
        if d > 3:
            out.append(("info", f"{d - 1} día(s) sin reporte",
                        f"Entre {a:%d/%m/%Y} y {b:%d/%m/%Y}. Puede ser fin de semana o festivo: no se inventan valores."))

    for f in fechas:
        dia = [r for r in regs if r["fecha"] == f]
        for r in dia:
            if r["tipo_cuenta"] != TIPO_CANJE or r["valor"] <= 0:
                continue
            for o in dia:
                if (o is not r and o["entidad"] == r["entidad"] and o["tipo_cuenta"] != TIPO_CANJE
                        and abs(o["valor"] - r["valor"]) < 0.005):
                    out.append(("alto", f"CANJE coincide con otra cuenta — {r['entidad']}",
                                f"{f:%d/%m/%Y}: CANJE {cop(r['valor'], 2)} es idéntico a {o['banco']} · {o['tipo_cuenta']}. "
                                "Podría ser el mismo dinero contado dos veces."))
    return out


class ErrorFila(Exception):
    def __init__(self, fila, original):
        self.fila, self.original = fila, original
        super().__init__(f"Fila {fila}: {original}")

    def mensaje_amigable(self):
        return f"Fila {self.fila}: {self.original}"


def importar(con, regs, archivo="", motivo=None):
    n_new = n_upd = 0
    for r in regs:
        if r["estado"] == "CAMBIO" and not (motivo and motivo.strip()):
            raise ErrorFila(r["fila"], "hay correcciones sobre datos existentes: escribe el motivo.")
        try:
            prev = con.execute(text("""
                SELECT id, valor FROM app.saldos_bancarios
                WHERE fecha=:f AND banco=:b AND tipo_cuenta=:t AND cuenta=:c
            """), {"f": r["fecha"], "b": r["banco"], "t": r["tipo_cuenta"], "c": r["cuenta"]}).fetchone()

            if prev is None:
                con.execute(text("""
                    INSERT INTO app.saldos_bancarios
                        (fecha, banco, tipo_cuenta, cuenta, valor, entidad, origen, cargado_por)
                    VALUES (:f,:b,:t,:c,:v,:e,'excel',:u)
                """), {"f": r["fecha"], "b": r["banco"], "t": r["tipo_cuenta"], "c": r["cuenta"],
                       "v": r["valor"], "e": r["entidad"], "u": USUARIO})
                accion, antes, n_new = "CREATE", None, n_new + 1
            elif abs(float(prev[1]) - r["valor"]) < 0.005:
                continue
            else:
                con.execute(text("""
                    UPDATE app.saldos_bancarios
                    SET valor=:v, entidad=:e, cargado_por=:u, actualizado_en=now() WHERE id=:i
                """), {"v": r["valor"], "e": r["entidad"], "u": USUARIO, "i": prev[0]})
                accion, antes, n_upd = "UPDATE", float(prev[1]), n_upd + 1

            auditar(con, dict(fecha=r["fecha"], banco=r["banco"], tipo_cuenta=r["tipo_cuenta"],
                              cuenta=r["cuenta"], accion=accion, valor_anterior=antes,
                              valor_nuevo=r["valor"], motivo=(motivo or None), usuario=USUARIO,
                              nombre_usuario=NOMBRE_USR, rol=ROL, archivo=archivo))
        except ErrorFila:
            raise
        except Exception as e:
            raise ErrorFila(r["fila"], e) from e

    auditar(con, dict(fecha=None, banco=None, tipo_cuenta=None, cuenta=None, accion="IMPORT",
                      valor_anterior=None, valor_nuevo=None,
                      motivo=f"{n_new} nuevos · {n_upd} corregidos", usuario=USUARIO,
                      nombre_usuario=NOMBRE_USR, rol=ROL, archivo=archivo))
    return n_new, n_upd


def plantilla_bytes(bancos=None) -> bytes:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        ejemplo = pd.DataFrame([
            {"fecha": "2026-12-10", "banco": "BANCO DE BOGOTA", "tipo_cuenta": "CORRIENTE",
             "valor": 431121305.33, "cuenta": ""},
            {"fecha": "2026-12-10", "banco": "BANCOLOMBIA", "tipo_cuenta": "AHORROS",
             "valor": 33751850.78, "cuenta": ""},
        ])
        ejemplo.to_excel(xw, index=False, sheet_name="saldos")
        ws = xw.sheets["saldos"]
        for i in range(1, len(COLUMNAS) + 1):
            c = ws.cell(row=1, column=i)
            c.fill = PatternFill("solid", fgColor="0F766E")
            c.font = Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(horizontal="center")
        ws.freeze_panes = "A2"
        for col, w in zip("ABCDE", (14, 34, 20, 22, 18)):
            ws.column_dimensions[col].width = w
        for r in range(2, 1001):
            ws[f"A{r}"].number_format = "YYYY-MM-DD"
            ws[f"D{r}"].number_format = "#,##0.00"
        dv = DataValidation(type="list",
                            formula1='"CORRIENTE,AHORROS,CANJE,RENTA LIQUIDEZ,FIDUCIA,CDT"',
                            allow_blank=True, showErrorMessage=True)
        ws.add_data_validation(dv)
        dv.add("C2:C1000")

        pd.DataFrame([
            ("fecha", "SÍ", "Fecha del extracto (la del informe). AAAA-MM-DD o DD/MM/AAAA.", "2026-12-10"),
            ("banco", "SÍ", "Nombre tal como aparece en el extracto. Los puntos de recaudo van separados.", "BANCO CAJA SOCIAL - HYATT"),
            ("tipo_cuenta", "SÍ", "Desplegable: CORRIENTE, AHORROS, CANJE, RENTA LIQUIDEZ…", "CORRIENTE"),
            ("valor", "SÍ", "Saldo. Acepta $  1,234,567.89 y también 1.234.567,89. Vacío = error.", "431121305.33"),
            ("cuenta", "No", "Solo si un banco tiene DOS cuentas del mismo tipo: alias o últimos 4 dígitos.", "4512"),
        ], columns=["campo", "obligatorio", "qué escribir", "ejemplo"]).to_excel(
            xw, index=False, sheet_name="ayuda")
        xw.sheets["ayuda"].column_dimensions["C"].width = 86
        xw.sheets["ayuda"].column_dimensions["D"].width = 30

        if bancos:
            pd.DataFrame({"banco": sorted(set(bancos))}).to_excel(
                xw, index=False, sheet_name="bancos_conocidos")
    return buf.getvalue()


# ══════════════════════════════════════════════════════════════════════
# DATOS DE EJEMPLO (estructura real del informe de Contabilidad)
# ══════════════════════════════════════════════════════════════════════
_DEMO_ESTRUCTURA = [
    ("BANCO DE BOGOTA", "CORRIENTE"), ("BANCO DE BOGOTA", "CANJE"),
    ("BANCO DE BOGOTA", "AHORROS"), ("BANCO CAJA SOCIAL", "CORRIENTE"),
    ("BANCO CAJA SOCIAL", "CANJE"), ("BANCO CAJA SOCIAL", "AHORROS"),
    ("BANCO CAJA SOCIAL - HYATT", "CORRIENTE"), ("BANCO CAJA SOCIAL - TIBITOC", "CORRIENTE"),
    ("BANCOLOMBIA", "CORRIENTE"), ("BANCOLOMBIA", "CANJE"),
    ("BANCOLOMBIA", "AHORROS"), ("BANCOLOMBIA", "RENTA LIQUIDEZ"),
    ("DAVIVIENDA", "CORRIENTE"), ("DAVIVIENDA", "CANJE"), ("BANCO POPULAR", "CORRIENTE"),
]
_DEMO_VALORES = {
    "2026-12-01": [5066954593.46, 0, 35669110.18, 193541456.19, 28698441.12, 459546126.53,
                   28698441.12, 62805145.66, 311001123.43, 0, 64731391.70, 15354466.35,
                   333635001.68, 0, 10858750.79],
    "2026-12-02": [1414914915.43, 0, 35688484.18, 529466266.59, 0, 659442475.18,
                   28698469.82, 62811395.81, 131849188.78, 0, 66649411.30, 15359202.24,
                   637641417.18, 0, 10858750.79],
    "2026-12-03": [283059201.30, 0, 35688484.18, 370596913.01, 0, 909930245.66,
                   28698498.52, 62817645.63, 788437276.91, 0, 76852836.85, 15362810.19,
                   78959734.88, 0, 10858750.79],
    "2026-12-04": [823766084.20, 0, 35688484.18, 143670456.24, 0, 313870763.99,
                   28698527.22, 62823897.12, 577001626.24, 1078084.00, 100716194.75,
                   15365483.76, 188378146.88, 0, 10858750.79],
    "2026-12-05": [842460964.76, 0, 35688484.18, 412745539.81, 0, 37364856.72,
                   28698555.92, 62830148.28, 183582255.45, 0, 7156365.55, 1185698266.09,
                   130259843.99, 0, 10858750.79],
    "2026-12-06": [423075950.36, 0, 35688484.18, 418376214.04, 0, 329130732.07,
                   28698613.32, 62842653.60, 261389503.55, 0, 9633162.93, 1186027198.51,
                   145533602.99, 0, 10858750.79],
    "2026-12-07": [651660530.63, 0, 35688484.18, 415940665.39, 0, 597625799.76,
                   28698670.72, 62855161.59, 330201718.17, 0, 13371440.55, 1736756226.34,
                   271774029.39, 0, 11407065.79],
    "2026-12-10": [431121305.33, 0, 35944428.18, 547981354.07, 0, 500141969.55,
                   28698699.42, 62861416.09, 794019206.16, 0, 33751850.78, 35433806.40,
                   836464349.79, 0, 11407065.79],
}


def sembrar_demo():
    n = 0
    with conn.session as con:
        try:
            for f_txt, vals in _DEMO_VALORES.items():
                f = date.fromisoformat(f_txt)
                for (banco, tipo), v in zip(_DEMO_ESTRUCTURA, vals):
                    con.execute(text("""
                        INSERT INTO app.saldos_bancarios
                            (fecha, banco, tipo_cuenta, cuenta, valor, entidad, origen, cargado_por)
                        VALUES (:f,:b,:t,'',:v,:e,'demo',:u)
                        ON CONFLICT (fecha, banco, tipo_cuenta, cuenta) DO NOTHING
                    """), {"f": f, "b": banco, "t": tipo, "v": float(v),
                           "e": entidad_de(banco), "u": USUARIO})
                    n += 1
            auditar(con, dict(fecha=None, banco=None, tipo_cuenta=None, cuenta=None,
                              accion="DEMO_CARGAR", valor_anterior=None, valor_nuevo=None,
                              motivo=f"{n} filas de ejemplo (8 cortes de diciembre 2026)",
                              usuario=USUARIO, nombre_usuario=NOMBRE_USR, rol=ROL, archivo="demo"))
            con.commit()
        except Exception:
            con.rollback()
            raise
    return n


def borrar_demo():
    with conn.session as con:
        try:
            n = con.execute(text("DELETE FROM app.saldos_bancarios WHERE origen='demo'")).rowcount
            auditar(con, dict(fecha=None, banco=None, tipo_cuenta=None, cuenta=None,
                              accion="DEMO_BORRAR", valor_anterior=None, valor_nuevo=None,
                              motivo=f"{n} filas de ejemplo retiradas", usuario=USUARIO,
                              nombre_usuario=NOMBRE_USR, rol=ROL, archivo="demo"))
            con.commit()
        except Exception:
            con.rollback()
            raise
    return n


# ══════════════════════════════════════════════════════════════════════
# CARGADORES
# ══════════════════════════════════════════════════════════════════════
@st.cache_data(ttl=60, show_spinner=False)
def cargar_saldos():
    return conn.query("""
        SELECT fecha, banco, tipo_cuenta, cuenta, valor, entidad, origen
        FROM app.saldos_bancarios ORDER BY fecha, banco, tipo_cuenta""", ttl=0)


def flash(msg, tipo="success"):
    st.session_state["_sb_flash"] = (tipo, msg)


_f = st.session_state.pop("_sb_flash", None)
if _f:
    getattr(st, _f[0])(_f[1])


# ══════════════════════════════════════════════════════════════════════
# PANEL DE CARGA
# ══════════════════════════════════════════════════════════════════════
def panel_carga(sufijo: str, bancos=None):
    st.markdown(
        '<div class="sb-steps">'
        '<div class="sb-step"><div class="n">1</div><div class="h">Descarga la plantilla</div>'
        '<div class="p">Trae 2 filas de ejemplo y una hoja de ayuda. Copia tus datos sin cambiar los encabezados.</div></div>'
        '<div class="sb-step"><div class="n">2</div><div class="h">Sube el Excel</div>'
        '<div class="p">Puede traer un solo día o varios. El sistema lee la fecha, el banco, el tipo y el valor.</div></div>'
        '<div class="sb-step"><div class="n">3</div><div class="h">Revisa y confirma</div>'
        '<div class="p">Verás qué es nuevo, qué no cambia y qué corrige un dato existente. Nada se guarda sin tu confirmación.</div></div>'
        '</div>', unsafe_allow_html=True)

    st.download_button("Descargar plantilla (.xlsx)", plantilla_bytes(bancos),
                       file_name="plantilla_saldos_bancarios.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       key=f"dl_plant_{sufijo}", use_container_width=True,
                       icon=":material/download:")

    n_up = st.session_state.get(f"_sb_upn_{sufijo}", 0)
    upl = st.file_uploader("Arrastra aquí tu Excel o haz clic para elegirlo",
                           type=["xlsx"], key=f"up_{sufijo}_{n_up}")

    if upl is None:
        st.info("Sube el archivo para ver la revisión fila por fila. Todavía no se guarda nada.",
                icon=":material/upload_file:")
        return

    try:
        dfx = leer_excel(upl.getvalue())
    except ValueError as e:
        st.error(str(e))
        return
    except Exception as e:
        st.error(f"No se pudo leer el archivo: {e}")
        return

    if dfx.empty:
        st.warning("El archivo no tiene filas diligenciadas.")
        return

    ex = conn.query("SELECT fecha, banco, tipo_cuenta, cuenta, valor FROM app.saldos_bancarios", ttl=0)
    orden_def, motivo_det = detectar_orden(dfx["fecha"].tolist())
    c1, c2 = st.columns([1.3, 2.2])
    orden = c1.radio("Formato de fecha del archivo", ["DMY", "MDY"],
                     index=0 if orden_def == "DMY" else 1, horizontal=True,
                     format_func=lambda x: "día/mes/año" if x == "DMY" else "mes/día/año",
                     key=f"orden_{sufijo}")
    c2.caption(f"Detección automática: **{motivo_det}**. Revisa la columna *Fecha* de la tabla; "
               "si no corresponde, cambia el formato aquí.")

    res, regs = clasificar(dfx, ex, orden=orden)
    est = res["_estado"]
    n_err = int((est == "ERROR").sum())
    n_cam = int((est == "CAMBIO").sum())

    st.markdown("##### Revisión del archivo")
    m = st.columns(5)
    m[0].metric("Filas leídas", len(res))
    m[1].metric("Nuevos", int((est == "NUEVO").sum()))
    m[2].metric("Correcciones", n_cam)
    m[3].metric("Sin cambio", int((est == "SIN_CAMBIO").sum()))
    m[4].metric("Con error", n_err)

    ver = st.radio("Ver", ["Todas", "Solo correcciones", "Solo errores", "Solo nuevos"],
                   horizontal=True, key=f"ver_{sufijo}")
    vista = res
    if ver == "Solo correcciones":
        vista = res[est == "CAMBIO"]
    elif ver == "Solo errores":
        vista = res[est == "ERROR"]
    elif ver == "Solo nuevos":
        vista = res[est == "NUEVO"]

    st.dataframe(vista.drop(columns=["_estado", "Entidad"]), use_container_width=True,
                 hide_index=True, height=330,
                 column_config={
                     "Fecha": st.column_config.DateColumn(format="DD/MM/YYYY"),
                     "Valor en BD": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Valor Excel": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Diferencia": st.column_config.NumberColumn(format="$ %,.2f")})

    avs = anomalias(regs, ex)
    if avs:
        with st.expander(f"Avisos del archivo ({len(avs)})", expanded=any(a[0] == "alto" for a in avs)):
            for nivel, tit, det in avs:
                txt = f"**{tit}** — {det}"
                {"alto": st.error, "medio": st.warning, "info": st.info}[nivel](txt)

    motivo_txt = ""
    if n_cam:
        st.markdown("##### Autorización de correcciones")
        st.caption(f"{n_cam} fila(s) cambian un valor que ya está en la base. "
                   "El motivo queda en el historial junto con el antes y el después.")
        motivo_txt = st.text_area("Motivo de la corrección (obligatorio)", key=f"mot_{sufijo}",
                                  placeholder="Ej.: el extracto del banco corrigió el saldo de la cuenta de ahorros.")

    if n_err:
        st.error(f"Hay {n_err} fila(s) con error: **no se guardará nada**. Corrige el archivo "
                 "(columna *Detalle*) y vuelve a subirlo.")
        st.download_button("Descargar errores (CSV)",
                           res[est == "ERROR"].drop(columns=["_estado"]).to_csv(index=False).encode("utf-8-sig"),
                           file_name="errores_saldos.csv", mime="text/csv", key=f"dl_err_{sufijo}")
        return
    if not regs:
        st.success("Todo lo del archivo ya está registrado con el mismo valor. No hay nada que importar.")
        return

    ok = (not n_cam) or bool(motivo_txt.strip())
    if not ok:
        st.warning("Escribe el motivo de la corrección para habilitar el botón.")
    if st.button(f"Confirmar carga de {len(regs)} fila(s)", type="primary",
                 disabled=not ok, key=f"go_{sufijo}", icon=":material/check_circle:"):
        try:
            with conn.session as con:
                try:
                    nn, nu = importar(con, regs, archivo=upl.name, motivo=motivo_txt.strip() or None)
                    con.commit()
                except Exception:
                    con.rollback()
                    raise
        except ErrorFila as e:
            st.error("No se guardó nada (transacción revertida). " + e.mensaje_amigable())
            return
        except Exception as e:
            st.error(f"No se guardó nada (transacción revertida): {e}")
            return
        st.cache_data.clear()
        st.session_state[f"_sb_upn_{sufijo}"] = n_up + 1
        st.session_state["_sb_inf"] = {
            "resumen": f"{nn} nuevo(s) · {nu} corrección(es)",
            "tabla": res.drop(columns=["_estado", "Entidad"]),
        }
        flash(f"{nn} registro(s) nuevos y {nu} corrección(es) aplicadas. Todo quedó auditado.")
        st.rerun()


# ══════════════════════════════════════════════════════════════════════
# TABLERO
# ══════════════════════════════════════════════════════════════════════
def tablero(DF: pd.DataFrame):
    DF = DF.copy()
    DF["fecha"] = pd.to_datetime(DF["fecha"]).dt.date
    DF["valor"] = pd.to_numeric(DF["valor"], errors="coerce").fillna(0.0)
    DF["entidad"] = DF["entidad"].fillna(DF["banco"].map(entidad_de))
    fechas = sorted(DF["fecha"].unique())
    corte = fechas[-1]

    st.markdown(f"""
    <div class="sb-hd">
      <div>
        <div class="badge">Tesorería · Contabilidad</div>
        <div class="t1">Disponibilidad Bancaria</div>
        <div class="t2">{len(fechas)} cortes · {DF['banco'].nunique()} cuentas reportadas ·
          {DF['entidad'].nunique()} entidades · {len(DF):,} registros</div>
      </div>
      <div class="sb-corte">
        <div class="l">Corte al</div>
        <div class="v">{f_larga(corte)}</div>
        <div class="s">Informe de la mañana · cierre del día hábil anterior</div>
      </div>
    </div>""", unsafe_allow_html=True)

    if (DF["origen"] == "demo").any():
        n_demo = int((DF["origen"] == "demo").sum())
        st.markdown(f'<div class="sb-demo"><span class="sb-tag">Datos de ejemplo</span> '
                    f'Hay {n_demo} filas de demostración cargadas para que veas el tablero funcionando. '
                    f'Retíralas cuando cargues tus extractos reales.</div>', unsafe_allow_html=True)
        if st.button("Retirar datos de ejemplo", key="del_demo_top", icon=":material/delete:"):
            n = borrar_demo()
            st.cache_data.clear()
            flash(f"{n} filas de ejemplo retiradas. Tus datos reales no se tocaron.", "warning")
            st.rerun()

    f1, f2, f3, f4, f5 = st.columns([1.1, 1.5, 1.5, 1.3, 1.1])
    rango = f1.selectbox("Rango", ["5 días", "15 días", "30 días", "Mes completo", "Todo"], index=1)
    ent_sel = f2.multiselect("Banco / punto", sorted(DF["banco"].unique()), default=[])
    tipo_sel = f3.multiselect("Tipo de cuenta", sorted(DF["tipo_cuenta"].unique()), default=[])
    grupo = f4.selectbox("Agrupación", ["Todas", "Liquidez inmediata", "Inversiones / Fondos"])
    inc_canje = f5.toggle("Incluir CANJE", value=True,
                          help="CANJE puede ser el mismo dinero que ya está en otra cuenta del mismo banco. "
                               "Desactívalo para ver el saldo sin canje.")

    d = DF.copy()
    if not inc_canje:
        d = d[d["tipo_cuenta"] != TIPO_CANJE]
    if ent_sel:
        d = d[d["banco"].isin(ent_sel)]
    if tipo_sel:
        d = d[d["tipo_cuenta"].isin(tipo_sel)]
    if grupo == "Liquidez inmediata":
        d = d[d["tipo_cuenta"].isin(TIPOS_LIQUIDEZ)]
    elif grupo == "Inversiones / Fondos":
        d = d[d["tipo_cuenta"].isin(TIPOS_INVERSION)]

    if rango == "Mes completo":
        d = d[d["fecha"] >= corte.replace(day=1)]
    elif rango != "Todo":
        d = d[d["fecha"] >= corte - timedelta(days=int(rango.split()[0]) - 1)]

    if d.empty:
        st.warning("No hay datos con los filtros seleccionados. Amplía el rango o limpia los filtros.")
        return

    por_fecha = d.groupby("fecha", as_index=False)["valor"].sum().sort_values("fecha")
    corte_eff = por_fecha["fecha"].iloc[-1]
    tot = float(por_fecha.iloc[-1]["valor"])
    ant = float(por_fecha.iloc[-2]["valor"]) if len(por_fecha) > 1 else None
    var_d = (tot - ant) if ant is not None else None
    pct_d = (tot / ant - 1) * 100 if ant else None

    def hace(n):
        sub = por_fecha[por_fecha["fecha"] <= corte_eff - timedelta(days=n)]
        return float(sub.iloc[-1]["valor"]) if len(sub) else None

    v7, v30 = hace(7), hace(30)
    conc = d[d["fecha"] == corte_eff].groupby("entidad")["valor"].sum().sort_values(ascending=False)
    top_ent, top_val = (conc.index[0], float(conc.iloc[0])) if len(conc) else ("—", 0.0)
    top_pct = (top_val / tot * 100) if tot else 0.0

    def sgn(v, pct=None):
        if v is None:
            return "sin corte previo", ""
        s = num(v, 0, True) + (f"  ({num(pct, 2, True)} %)" if pct is not None else "")
        return s, ("up" if v > 0 else "dn" if v < 0 else "")

    s1, c1_ = sgn(var_d, pct_d)
    s7, c7_ = sgn(tot - v7 if v7 is not None else None, (tot / v7 - 1) * 100 if v7 else None)
    s30, c30_ = sgn(tot - v30 if v30 is not None else None, (tot / v30 - 1) * 100 if v30 else None)

    tarjetas([
        ("Saldo total al corte", corto(tot), cop(tot, 2), C["primary"], ""),
        ("Corte anterior", corto(ant) if ant is not None else "—",
         f_larga(por_fecha["fecha"].iloc[-2]) if ant is not None else "primer corte", C["mut"], ""),
        ("Variación diaria", num(var_d, 0, True) if var_d is not None else "—", s1,
         C["up"] if (var_d or 0) > 0 else C["down"], c1_),
        ("Variación 7 días", corto(tot - v7) if v7 is not None else "—", s7,
         C["up"] if (tot - (v7 or tot)) > 0 else C["down"], c7_),
        ("Variación 30 días", corto(tot - v30) if v30 is not None else "—", s30,
         C["up"] if (tot - (v30 or tot)) > 0 else C["down"], c30_),
        ("Concentración", f"{num(top_pct, 1)} %", f"{top_ent} · {corto(top_val)}",
         C["warn"] if top_pct >= 40 else C["indigo"], ""),
    ])

    dc = d[d["fecha"] == corte_eff]

    g1, g2 = st.columns([1.05, 1])
    with g1:
        st.markdown('<div class="sb-panel"><h5>Saldo por banco · corte actual</h5></div>', unsafe_allow_html=True)
        v1 = st.radio("Vista banco", ["Consolidado por entidad", "Desglosado por tipo de cuenta"],
                      horizontal=True, key="v1", label_visibility="collapsed")
        if v1 == "Consolidado por entidad":
            agg = dc.groupby("entidad", as_index=False)["valor"].sum().sort_values("valor")
            cols = [SERIE[i % len(SERIE)] for i in range(len(agg))]
            fig = go.Figure(go.Bar(
                x=agg["valor"], y=agg["entidad"], orientation="h",
                marker=dict(color=cols, line=dict(color="rgba(0,0,0,.06)", width=1)),
                text=[corto(v) for v in agg["valor"]], textposition="outside",
                textfont=dict(size=12, color=C["txt"]),
                hovertemplate="%{y}<br>$ %{x:,.2f}<extra></extra>"))
            fig.update_layout(showlegend=False)
        else:
            orden_b = dc.groupby("banco")["valor"].sum().sort_values().index.tolist()
            fig = go.Figure()
            for t in sorted(dc["tipo_cuenta"].unique()):
                sub = dc[dc["tipo_cuenta"] == t].groupby("banco")["valor"].sum().reindex(orden_b).fillna(0)
                fig.add_trace(go.Bar(x=sub.values, y=sub.index, orientation="h", name=t,
                                     marker=dict(color=TIPO_COL.get(t, C["mut"])),
                                     hovertemplate="%{y} · " + t + "<br>$ %{x:,.2f}<extra></extra>"))
            fig.update_layout(barmode="stack")
        mostrar_fig(estilo_fig(fig, 420), "fig_banco")

    with g2:
        st.markdown('<div class="sb-panel"><h5>Evolución del saldo</h5></div>', unsafe_allow_html=True)
        v2 = st.radio("Serie evolución", ["Total consolidado", "Por entidad", "Por tipo de cuenta"],
                      horizontal=True, key="v2", label_visibility="collapsed")
        if v2 == "Total consolidado":
            fig = go.Figure(go.Scatter(
                x=por_fecha["fecha"], y=por_fecha["valor"], mode="lines+markers",
                line=dict(color=C["primary"], width=3.2, shape="spline"),
                marker=dict(size=8, color=C["primary"], line=dict(color="#fff", width=2)),
                fill="tozeroy", fillcolor="rgba(15,118,110,.12)",
                hovertemplate="%{x|%d/%m/%Y}<br>$ %{y:,.2f}<extra></extra>"))
            fig.update_layout(showlegend=False)
        else:
            clave = "entidad" if v2 == "Por entidad" else "tipo_cuenta"
            piv = d.pivot_table(index="fecha", columns=clave, values="valor", aggfunc="sum").sort_index()
            fig = go.Figure()
            for i, cc in enumerate(piv.columns):
                col = TIPO_COL.get(str(cc), SERIE[i % len(SERIE)]) if clave == "tipo_cuenta" else SERIE[i % len(SERIE)]
                fig.add_trace(go.Scatter(x=piv.index, y=piv[cc], name=str(cc), mode="lines+markers",
                                         line=dict(color=col, width=2.6), marker=dict(size=6),
                                         hovertemplate="%{x|%d/%m/%Y}<br>$ %{y:,.2f}<extra>" + str(cc) + "</extra>"))
        mostrar_fig(estilo_fig(fig, 420), "fig_evo")
        st.markdown('<div class="sb-note">La línea une solo los cortes reales. Fines de semana y '
                    'festivos no se rellenan con valores inventados.</div>', unsafe_allow_html=True)

    g3, g4 = st.columns([1, 1.35])
    with g3:
        st.markdown('<div class="sb-panel"><h5>Composición por tipo de cuenta</h5></div>', unsafe_allow_html=True)
        comp = dc.groupby("tipo_cuenta", as_index=False)["valor"].sum().sort_values("valor", ascending=False)
        comp = comp[comp["valor"] > 0]
        if comp.empty:
            st.info("Sin saldos positivos en el corte.")
        else:
            fig = go.Figure(go.Pie(
                labels=comp["tipo_cuenta"], values=comp["valor"], hole=.62,
                marker=dict(colors=[TIPO_COL.get(t, SERIE[i % len(SERIE)]) for i, t in enumerate(comp["tipo_cuenta"])],
                            line=dict(color="#FFFFFF", width=2)),
                textinfo="percent", textfont=dict(size=13, color="#FFFFFF"),
                hovertemplate="%{label}<br>$ %{value:,.2f}<br>%{percent}<extra></extra>"))
            fig.update_layout(annotations=[dict(text=corto(tot), x=.5, y=.5, showarrow=False,
                                                font=dict(size=19, family="Barlow Condensed", color=C["txt"]))])
            mostrar_fig(estilo_fig(fig, 330), "fig_pie")

    with g4:
        st.markdown('<div class="sb-panel"><h5>Variación por banco · último corte vs anterior</h5></div>',
                    unsafe_allow_html=True)
        if ant is None:
            st.info("Se necesita al menos dos cortes para comparar.")
        else:
            f_ant = por_fecha["fecha"].iloc[-2]
            a = dc.groupby("entidad")["valor"].sum()
            b = d[d["fecha"] == f_ant].groupby("entidad")["valor"].sum()
            delta = (a - b.reindex(a.index).fillna(0)).sort_values()
            fig = go.Figure(go.Bar(
                x=delta.values, y=delta.index, orientation="h",
                marker=dict(color=[C["up"] if v >= 0 else C["down"] for v in delta.values]),
                text=[num(v, 0, True) for v in delta.values], textposition="outside",
                textfont=dict(size=11, color=C["txt"]),
                hovertemplate="%{y}<br>$ %{x:,.2f}<extra></extra>"))
            fig.update_layout(showlegend=False)
            fig.update_xaxes(zeroline=True, zerolinecolor=C["mut"], zerolinewidth=1)
            mostrar_fig(estilo_fig(fig, 330), "fig_delta")

    st.markdown("### Detalle por cuenta")
    dt = dc.copy()
    f_prev = por_fecha["fecha"].iloc[-2] if len(por_fecha) > 1 else None
    if f_prev is not None:
        dp = d[d["fecha"] == f_prev][["banco", "tipo_cuenta", "cuenta", "valor"]].rename(columns={"valor": "anterior"})
        dt = dt.merge(dp, on=["banco", "tipo_cuenta", "cuenta"], how="left")
    else:
        dt["anterior"] = None
    dt["Variación $"] = dt["valor"] - dt["anterior"]
    dt["Variación %"] = (dt["valor"] / dt["anterior"] - 1) * 100
    dt["Participación %"] = dt["valor"] / tot * 100 if tot else 0.0
    dt = dt.sort_values("valor", ascending=False)

    tabla = dt[["banco", "tipo_cuenta", "cuenta", "anterior", "valor",
                "Variación $", "Variación %", "Participación %"]].rename(columns={
        "banco": "Banco / punto", "tipo_cuenta": "Tipo", "cuenta": "Cuenta",
        "anterior": "Corte anterior", "valor": "Saldo al corte"})
    st.dataframe(tabla, use_container_width=True, hide_index=True, height=420,
                 column_config={
                     "Corte anterior": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Saldo al corte": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Variación $": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Variación %": st.column_config.NumberColumn(format="%.2f%%"),
                     "Participación %": st.column_config.NumberColumn(format="%.2f%%")})

    tot_row = pd.DataFrame([{"Banco / punto": "TOTAL", "Tipo": "", "Cuenta": "",
                             "Corte anterior": ant, "Saldo al corte": tot,
                             "Variación $": var_d, "Variación %": pct_d, "Participación %": 100.0}])
    st.dataframe(tot_row, use_container_width=True, hide_index=True,
                 column_config={
                     "Corte anterior": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Saldo al corte": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Variación $": st.column_config.NumberColumn(format="$ %,.2f"),
                     "Variación %": st.column_config.NumberColumn(format="%.2f%%"),
                     "Participación %": st.column_config.NumberColumn(format="%.2f%%")})

    cexp1, cexp2 = st.columns(2)
    cexp1.download_button("Descargar detalle del corte (CSV)",
                          tabla.to_csv(index=False).encode("utf-8-sig"),
                          file_name=f"saldos_{corte_eff:%Y%m%d}.csv", mime="text/csv",
                          use_container_width=True, key="dl_det", icon=":material/download:")
    serie_exp = d.groupby(["fecha", "banco", "tipo_cuenta", "cuenta"], as_index=False)["valor"].sum()
    cexp2.download_button("Descargar serie completa (CSV)",
                          serie_exp.to_csv(index=False).encode("utf-8-sig"),
                          file_name="saldos_serie_completa.csv", mime="text/csv",
                          use_container_width=True, key="dl_serie", icon=":material/download:")

    canje = dc[(dc["tipo_cuenta"] == TIPO_CANJE) & (dc["valor"] > 0)]
    for _, r in canje.iterrows():
        igual = dc[(dc["entidad"] == r["entidad"]) & (dc["tipo_cuenta"] != TIPO_CANJE)
                   & ((dc["valor"] - r["valor"]).abs() < 0.005)]
        if len(igual):
            st.warning(f"**CANJE de {r['entidad']}** por {cop(r['valor'], 2)} es idéntico a "
                       f"{igual.iloc[0]['banco']} · {igual.iloc[0]['tipo_cuenta']}. Podría ser el mismo "
                       "dinero contado dos veces. Usa el interruptor «Incluir CANJE» para ver el efecto "
                       "y confírmalo con Contabilidad.", icon=":material/warning:")


# ══════════════════════════════════════════════════════════════════════
# PÁGINA
# ══════════════════════════════════════════════════════════════════════
DF = cargar_saldos()
HAY_DATOS = not DF.empty
BANCOS = sorted(DF["banco"].unique().tolist()) if HAY_DATOS else None

tab_dash, tab_carga, tab_hist, tab_ayuda = st.tabs(
    ["Tablero ejecutivo", "Cargar extracto", "Historial", "Cómo funciona"])

with tab_dash:
    if HAY_DATOS:
        tablero(DF)
    else:
        st.markdown("""
        <div class="sb-hd">
          <div>
            <div class="badge">Tesorería · Contabilidad</div>
            <div class="t1">Disponibilidad Bancaria</div>
            <div class="t2">Saldos diarios por banco y tipo de cuenta</div>
          </div>
          <div class="sb-corte"><div class="l">Estado</div><div class="v">Sin datos aún</div>
            <div class="s">Carga tu primer extracto abajo</div></div>
        </div>""", unsafe_allow_html=True)

        st.markdown("#### Empieza en un minuto")
        st.caption("Puedes subir tu Excel aquí mismo, o cargar unos datos de ejemplo para ver "
                   "el tablero funcionando antes de cargar los reales.")

        cd1, cd2 = st.columns([1, 1])
        with cd1:
            st.markdown('<div class="sb-panel"><h5>Ver el tablero con datos de ejemplo</h5>'
                        '<div class="sb-note">Carga 8 cortes de diciembre 2026 con los 7 bancos y '
                        'puntos de recaudo reales (120 registros). Se marcan como ejemplo y puedes '
                        'retirarlos con un clic; nunca se mezclan con tus datos reales.</div></div>',
                        unsafe_allow_html=True)
            if st.button("Cargar datos de ejemplo", type="primary", use_container_width=True,
                         key="demo_btn", icon=":material/auto_awesome:"):
                try:
                    n = sembrar_demo()
                    st.cache_data.clear()
                    flash(f"{n} registros de ejemplo cargados. Ya puedes explorar el tablero. "
                          "Retíralos cuando cargues tus extractos reales.")
                    st.rerun()
                except Exception as e:
                    st.error(f"No se pudieron cargar los datos de ejemplo: {e}")
        with cd2:
            st.markdown('<div class="sb-panel"><h5>Cargar mi extracto real</h5>'
                        '<div class="sb-note">Descarga la plantilla, copia los datos de tu informe '
                        '(fecha, banco, tipo de cuenta, valor) y sube el archivo aquí abajo. '
                        'Verás la revisión antes de guardar.</div></div>', unsafe_allow_html=True)

        st.markdown("---")
        panel_carga("dash", BANCOS)

with tab_carga:
    st.subheader("Cargar extracto diario")
    st.caption("Nada se guarda hasta que pulses **Confirmar carga**. El sistema compara cada fila "
               "contra la base y te muestra qué es nuevo, qué no cambia y qué corrige un dato existente.")

    inf = st.session_state.get("_sb_inf")
    if inf:
        with st.expander(f"Informe de la última carga · {inf['resumen']}", expanded=False):
            st.dataframe(inf["tabla"], use_container_width=True, hide_index=True)
            st.download_button("Descargar informe (CSV)",
                               inf["tabla"].to_csv(index=False).encode("utf-8-sig"),
                               file_name="informe_carga_saldos.csv", mime="text/csv", key="dl_inf")
            if st.button("Cerrar informe", key="cerrar_inf"):
                st.session_state.pop("_sb_inf", None)
                st.rerun()

    if not HAY_DATOS:
        c1, c2 = st.columns([2, 1])
        c1.info("Aún no hay saldos. Sube tu primer archivo abajo o carga los datos de ejemplo "
                "desde la pestaña **Tablero ejecutivo**.")
        if c2.button("Cargar ejemplo", use_container_width=True, key="demo_btn2",
                     icon=":material/auto_awesome:"):
            try:
                n = sembrar_demo()
                st.cache_data.clear()
                flash(f"{n} registros de ejemplo cargados.")
                st.rerun()
            except Exception as e:
                st.error(f"{e}")

    panel_carga("main", BANCOS)

with tab_hist:
    st.subheader("Historial de cambios")
    st.caption("Append-only: cada creación, corrección o importación queda con autor, motivo y "
               "valores antes / después. Nada se edita ni se borra de este registro.")
    h = conn.query("""
        SELECT id, momento, accion, fecha, banco, tipo_cuenta, cuenta,
               valor_anterior, valor_nuevo, motivo, usuario, nombre_usuario, rol, archivo
        FROM app.saldos_auditoria ORDER BY id DESC LIMIT 500""", ttl=0)
    if h.empty:
        st.info("Sin movimientos registrados todavía.")
    else:
        f1, f2 = st.columns(2)
        accs = ["Todas"] + sorted(h["accion"].dropna().unique().tolist())
        fa = f1.selectbox("Acción", accs, key="h_acc")
        fq = f2.text_input("Buscar (banco, motivo, usuario)", key="h_q")
        vh = h
        if fa != "Todas":
            vh = vh[vh["accion"] == fa]
        if fq.strip():
            b = fq.strip().lower()
            vh = vh[vh[["banco", "motivo", "usuario", "nombre_usuario", "archivo"]]
                    .fillna("").astype(str).apply(lambda s: s.str.lower().str.contains(b)).any(axis=1)]
        st.dataframe(vh.rename(columns={
            "momento": "Fecha/Hora", "accion": "Acción", "fecha": "Corte", "banco": "Banco",
            "tipo_cuenta": "Tipo", "cuenta": "Cuenta", "valor_anterior": "Valor anterior",
            "valor_nuevo": "Valor nuevo", "motivo": "Motivo", "usuario": "Usuario",
            "nombre_usuario": "Autor", "rol": "Rol", "archivo": "Archivo"}),
            use_container_width=True, hide_index=True, height=520,
            column_config={"Fecha/Hora": st.column_config.DatetimeColumn(format="DD/MM/YYYY HH:mm"),
                           "Corte": st.column_config.DateColumn(format="DD/MM/YYYY"),
                           "Valor anterior": st.column_config.NumberColumn(format="$ %,.2f"),
                           "Valor nuevo": st.column_config.NumberColumn(format="$ %,.2f")})
        st.download_button("Descargar historial (CSV)", h.to_csv(index=False).encode("utf-8-sig"),
                           file_name="historial_saldos.csv", mime="text/csv", key="dl_hist",
                           icon=":material/download:")

with tab_ayuda:
    st.subheader("Cómo funciona el módulo")
    st.markdown("""
**El flujo mensual**

1. Contabilidad descarga los saldos de cada banco en la mañana y los consolida en el Excel.
2. Sube el archivo en **Cargar extracto**. El sistema clasifica cada fila:
   **Nuevo** · **Sin cambio** (ya estaba igual) · **Corrección** (cambia un valor existente) · **Error**.
3. Si hay correcciones, se pide un **motivo obligatorio** y queda el antes / después en el historial.
4. Todo se guarda en **una sola transacción**: si algo falla, no queda nada a medias.
5. El tablero se actualiza solo y queda listo para compartir con Gerencia.

**Reglas de lectura**

- La **fecha** es la del informe que envía Contabilidad en la mañana; el saldo refleja el cierre del día hábil anterior.
- Los sufijos **HYATT** y **TIBITOC** se conservan como puntos de recaudo separados; el tablero ofrece
  también la vista consolidada por entidad.
- **CANJE** se incluye por defecto para coincidir con el informe actual, con un interruptor para excluirlo.
- Los días sin reporte (fines de semana, festivos) **no se rellenan**: la línea une solo cortes reales.
- Un banco puede tener dos cuentas del mismo tipo usando la columna opcional **cuenta** (alias o últimos 4 dígitos).
    """)

    with st.expander("Preguntas pendientes de confirmar con Contabilidad", expanded=True):
        st.markdown("""
1. **¿CANJE suma al saldo disponible?** El 1-dic, `CAJA SOCIAL · CANJE` = $28.698.441,12 es idéntico a
   `CAJA SOCIAL - HYATT · CORRIENTE`. Si es el mismo cheque en tránsito, sumarlo cuenta el dinero dos veces.
2. **¿Un mismo banco tiene dos cuentas del mismo tipo?** Si sí, se usa la columna opcional `cuenta`.
3. **La fecha del informe, ¿es del saldo o de la descarga?** Hoy se muestra como *“Corte al [fecha del archivo]”*.
4. **¿Qué días no se genera informe?** Con esa lista se dejan de marcar como hueco.
5. **Saltos grandes** (ej.: Bogotá 1→2 dic, −72 %): ¿movimiento real? Calibra el umbral de alerta (hoy ±35 % y > $500 M).
6. **Saldos en $0 y negativos**: ¿cuenta inactiva / sobregiro real, o celda sin diligenciar?
7. **¿HYATT y TIBITOC se consolidan para el informe a Dueños?** Hoy se muestran separados y hay vista consolidada.
        """)

    st.markdown("---")
    st.caption("Módulo de Contabilidad · Portal Analítico SAP. Los datos de ejemplo están marcados "
               "y se retiran con un clic sin afectar los registros reales.")