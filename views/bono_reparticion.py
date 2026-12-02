"""
VISTA: REPARTICIÓN Y CONCILIACIÓN DEL BONO POR COLABORADOR

Consolida el BONO FINAL por almacén de Conciliación con las políticas de distribución
por cargo de Talento Humano y la cascada completa de descuentos:
1. Descuentos de Inventarios (en pesos $)
2. Faltas RRHH Tipo 1, Tipo 2, Tipo 3 (en porcentaje %)
3. Ausencias, Permisos, Vacaciones e Incapacidades (en porcentaje %)
4. Novedades Administrativas de Gerencia (en porcentaje %)
"""

from __future__ import annotations

import importlib
from datetime import date
import numpy as np
import pandas as pd
import streamlit as st

from src import rrhh_dist as dist
from src import rrhh_nov as nov
from src import bono_reparto as reparto

# Forzar recarga en caliente para evitar módulos desfasados en caché de Streamlit
try:
    importlib.reload(dist)
    importlib.reload(nov)
    importlib.reload(reparto)
except Exception:
    pass

from src.conexion_db import (
    conn,
    MAP_SERIE_FACTURA,
    cargar_bonos_pagos,
    cargar_bonos_anticipos,
    cargar_pagos_consolidados,
    calcular_distribucion_bono_almacen,
    obtener_exentas_auditadas_por_almacen,
    resolver_periodo_metas,
    resolver_periodo_escala,
    resolver_periodo_bono,
    _match_intervalo,
    obtener_decision_contabilidad,
    catalogo_ejecutivos_sap,
    mapa_ejecom_vinculos,
)

# ============================================================
# CONFIGURACIÓN Y CONTROL DE ACCESO
# ============================================================
st.set_page_config(
    page_title="Repartición del Bono",
    page_icon=":material/payments:",
    layout="wide",
    initial_sidebar_state="expanded"
)

ROLES_BONIFICACIONES = ["admin", "gerente", "gerente_comercial"]
rol_actual = st.session_state.get("rol_actual")
usuario_actual = st.session_state.get("usuario_actual", "admin")
nombre_usuario = st.session_state.get("nombre_completo", usuario_actual)

if rol_actual not in ROLES_BONIFICACIONES:
    st.error("⛔ Acceso denegado. Este módulo solo es accesible por Gerencia o Administración.")
    st.stop()

st.title("Repartición y Liquidación del Bono por Colaborador")
st.caption(f"Sesión: **{nombre_usuario}** · Rol: **{rol_actual.upper()}**. Conciliación comercial y liquidación neta a pagar.")

# ============================================================
#  ESTILO Y FORMATO (misma estética de Variables / Detalle Bono)
# ============================================================
from html import escape as _escape

st.markdown("""
<style>
.kpi-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 12px; margin: 8px 0 20px 0; }
.kpi { border: 1px solid rgba(128,128,128,.35); border-radius: 8px; padding: 14px 16px; min-width: 0; }
.kpi-l { font-size: .75rem; letter-spacing: .04em; text-transform: uppercase; opacity: .72;
         line-height: 1.3; font-weight: 600; }
.kpi-v { font-size: clamp(1.1rem, 1.8vw, 1.5rem); font-weight: 700; line-height: 1.3; margin-top: 6px;
         font-variant-numeric: tabular-nums; overflow-wrap: anywhere; color: #1f77b4; }
.kpi-s { font-size: .75rem; opacity: .65; margin-top: 4px; line-height: 1.3; overflow-wrap: anywhere; }
</style>
""", unsafe_allow_html=True)

def tarjetas(items):
    """Grid de tarjetas KPI: (etiqueta, valor grande, subtítulo)."""
    html = ['<div class="kpi-grid">']
    for it in items:
        lab, val = it[0], it[1]
        sub = it[2] if len(it) > 2 else ""
        s = f'<div class="kpi-s">{_escape(sub)}</div>' if sub else ""
        html.append(f'<div class="kpi"><div class="kpi-l">{_escape(lab)}</div>'
                    f'<div class="kpi-v">{_escape(val)}</div>{s}</div>')
    html.append("</div>")
    st.markdown("".join(html), unsafe_allow_html=True)

def fmt_cop_dec(v) -> str:
    return "-" if v is None or pd.isna(v) else f"${v:,.2f}"

def fmt_compacto(v) -> str:
    """Número corto para la tarjeta: miles de millones → '30.62 mil M'; millones → '94.8 M'."""
    if v is None or pd.isna(v):
        return "-"
    av = abs(v)
    if av >= 1_000_000_000:
        return f"${v / 1_000_000_000:,.2f} mil M"
    if av >= 1_000_000:
        return f"${v / 1_000_000:,.1f} M"
    return f"${v:,.2f}"

# ============================================================
# FUNCIONES AUXILIARES DE CÁLCULO DE CONCILIACIÓN
# ============================================================
def aplicar_tramo_ventas(pvp, tramos_df):
    if tramos_df is None or tramos_df.empty:
        return 0.0
    tramo = _match_intervalo(float(pvp), tramos_df, "umbral_min", "min_inclusivo", "umbral_max", "max_inclusivo")
    return float(tramo["pct_aplica"]) if tramo is not None else 0.0

def aplicar_escala_rent(rent_ratio, escala_df):
    if escala_df is None or escala_df.empty:
        return -1.0
    rango = _match_intervalo(float(rent_ratio), escala_df, "cond_min", "min_inclusivo", "cond_max", "max_inclusivo")
    return float(rango["pct_bono"]) if rango is not None else -1.0

@st.cache_data(ttl=3600, show_spinner="Cargando ventas netas de SAP...")
def cargar_ventas_sap():
    q = """
        SELECT nombre_serie,
               fecha_contabilizacion::date AS fecha,
               SUM(precio_sin_iva) AS pvp,
               SUM(costo_total)  AS costo_total,
               SUM(rentabilidad) AS rentabilidad,
               SUM(precio_sin_iva) FILTER (WHERE tax_code IN ('IVAEXE', 'IVDEXE', 'IVAIEXE')) AS exentas
        FROM sap_raw.ventas_netas
        GROUP BY 1, 2
    """
    df = conn.query(q)
    if not df.empty:
        df["fecha"] = pd.to_datetime(df["fecha"], errors="coerce")
        df["exentas"] = pd.to_numeric(df["exentas"], errors="coerce").fillna(0.0)
    return df


# ============================================================
# 🧑‍💼 EJECOM — evaluación INDIVIDUAL (réplica de Conciliación)
# ============================================================
EJECOM_COD = "EJECOM"
EJECOM_NOM = "EJECUTIVOS COMERCIALES"


@st.cache_data(ttl=300, show_spinner=False)
def ventas_ejecutivos_mes(desde_d, hasta_d):
    """PVP, costo, rentabilidad y exentas de CADA ejecutivo (por SlpCode)."""
    q = """
        SELECT codigo_vendedor AS slp_code,
               MIN(nombre_vendedor) AS nombre_sap,
               SUM(precio_sin_iva) AS pvp,
               SUM(costo_total)    AS costo,
               SUM(rentabilidad)   AS rentabilidad,
               SUM(precio_sin_iva) FILTER (WHERE tax_code IN ('IVAEXE','IVDEXE','IVAIEXE')) AS exentas
        FROM sap_raw.ventas_netas
        WHERE nombre_almacen IN ('EJECOM','EJECUTIVOS COMERCIALES')
          AND fecha_contabilizacion::date BETWEEN :d AND :h
          AND codigo_vendedor IS NOT NULL AND codigo_vendedor NOT IN (-1, 0)
        GROUP BY codigo_vendedor
    """
    df = conn.query(q, params={"d": desde_d, "h": hasta_d}, ttl=0)
    cols = ["slp_code", "nombre_sap", "pvp", "costo", "rentabilidad", "exentas"]
    if df.empty:
        return pd.DataFrame(columns=cols)
    df["slp_code"] = pd.to_numeric(df["slp_code"], errors="coerce")
    df = df[df["slp_code"].notna()].copy()
    df["slp_code"] = df["slp_code"].astype(int)
    for c in ("pvp", "costo", "rentabilidad", "exentas"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
    return df


def construir_liquidacion_ejecutivos(desde_d, hasta_d, pm_str, meta_ind, escala_df, factor_ex):
#    """Mismo universo y fórmulas que Conciliación:
#    · Valor Bono = liquidación propia × factor_pool
#    · Escala de ALMACEN; si es negativa → recibe (1 + escala)
#    · Meta adicional: base = SU meta individual, bloque y % compartidos
#    · Exentas auditadas por comercial sobre su propio PVP
#    """
    cat = catalogo_ejecutivos_sap()
    nom2slp = ({str(r["nombre_sap"]).strip().upper(): int(r["slp_code"])
                for _, r in cat.iterrows()} if not cat.empty else {})
    vinc = mapa_ejecom_vinculos()

    pag = cargar_bonos_pagos()
    liq_por_slp, pagos_sin_ejec = {}, 0.0
    if not pag.empty and "estado_comision" in pag.columns:
        p = pag[(pag["estado_comision"] == "Pago Aplicado en el Mes")
                & (pag["nombre_almacen"] == EJECOM_NOM)]
        p = p[(p["fecha_aplicacion"].dt.date >= desde_d) &
              (p["fecha_aplicacion"].dt.date <= hasta_d)].copy()
        p["_slp"] = p["nom_empleado"].astype(str).str.strip().str.upper().map(nom2slp)
        liq_por_slp = {int(k): float(v) for k, v in
                       p.dropna(subset=["_slp"]).groupby("_slp")["liquidacion_ok"].sum().items()}
        pagos_sin_ejec = float(p[p["_slp"].isna()]["liquidacion_ok"].sum())

    pool = calcular_distribucion_bono_almacen(desde_d, hasta_d, [EJECOM_NOM])
    pool_pagos = float(pool["liq_pagos"].sum()) if not pool.empty else 0.0
    pool_valor = float(pool["Total_Bono"].sum()) if not pool.empty else 0.0
    factor_pool = (pool_valor / pool_pagos) if pool_pagos > 0 else 0.0

    meta_bloque = float(periodo_general["meta_adic_bloque"])
    meta_pct = float(periodo_general["meta_adic_pct"])

    vta = ventas_ejecutivos_mes(desde_d, hasta_d)
    filas = []
    for _, r in vta.iterrows():
        slp, nom_sap = int(r["slp_code"]), str(r["nombre_sap"])
        pvp, costo, rent = float(r["pvp"]), float(r["costo"]), float(r["rentabilidad"])
        ex_raw = float(r["exentas"])
        pct_rent = (rent / costo * 100.0) if costo else 0.0
        escala = float(aplicar_escala_rent(pct_rent / 100.0, escala_df))
        escala_norm = escala if escala >= 0 else (1.0 + escala)   # igual que Conciliación
        liq_propia = float(liq_por_slp.get(slp, 0.0))
        valor_bono = liq_propia * factor_pool
        cumple = bool(pvp >= float(meta_ind))
        dif = pvp - float(meta_ind)
        pct_adic = float(np.trunc(dif / meta_bloque) * meta_pct) if dif > 0 else 0.0
        bono_total = valor_bono * escala_norm
        bono_final = bono_total * (1.0 + pct_adic) if cumple else 0.0
        ex_aud = obtener_decision_contabilidad(pm_str, EJECOM_NOM, nom_sap)
        ex_fin = float(ex_aud) if ex_aud is not None else ex_raw
        pct_ex = (ex_fin / pvp) if pvp else 0.0
        info = vinc.get(slp)
        filas.append({
            "slp_code": slp, "nombre_sap": nom_sap,
            "colaborador_id": int(info["colaborador_id"]) if info else None,
            "cedula": str(info["cedula"]) if info else "",
            "nombre_rrhh": str(info["nombre"]) if info else "",
            "vinculado": info is not None,
            "pvp": pvp, "meta": float(meta_ind),
            "cumplimiento": (pvp / float(meta_ind) * 100.0) if meta_ind else 0.0,
            "cumple": cumple, "rent_costo": pct_rent,
            "escala_raw": escala * 100.0, "escala_norm": escala_norm,
            "bloques": int(np.trunc(dif / meta_bloque)) if dif > 0 else 0,
            "pct_adic": pct_adic,
            "liq_pagos": liq_propia, "valor_bono": valor_bono,
            "bono_final": bono_final,
            "exentas_sap": ex_raw, "exentas_auditadas": ex_fin,
            "pct_desc_exentas": pct_ex * float(factor_ex),
        })
    df = pd.DataFrame(filas)
    # Int64 nullable: los sin vincular quedan como pd.NA (no NaN float)
    if not df.empty and "colaborador_id" in df.columns:
        df["colaborador_id"] = pd.array(df["colaborador_id"], dtype="Int64")
    atribuido = float(df["valor_bono"].sum()) if not df.empty else 0.0
    info_pool = {"pool_valor": pool_valor, "pool_pagos": pool_pagos,
                 "factor_pool": factor_pool, "atribuido": atribuido,
                 "no_atribuido": pool_valor - atribuido,
                 "pagos_sin_ejecutivo": pagos_sin_ejec}
    return df, info_pool


# ============================================================
# CARGA DE CATÁLOGOS BASE
# ============================================================
df_fac = cargar_ventas_sap()
if df_fac.empty:
    st.warning("⚠️ Sin datos de facturación en `sap_raw.ventas_netas`. Ejecuta **Forzar Sincronización SAP**.")
    st.stop()

df_fac["nom_almacen"] = df_fac["nombre_serie"].map(MAP_SERIE_FACTURA).fillna("OTRO")

ALMACENES_DB = dist.cargar_almacenes(conn)
NOM_A_COD = {a["nombre"]: a["codigo"] for a in ALMACENES_DB}
COD_A_NOM = {a["codigo"]: a["nombre"] for a in ALMACENES_DB}
MODO_ALM = {a["codigo"]: a["modo_bono"] for a in ALMACENES_DB}

# Meses disponibles (con fallback automático a lista_meses si fuera necesario)
if not df_fac.empty and df_fac["fecha"].notna().any():
    meses_disponibles = sorted(df_fac["fecha"].dt.to_period("M").dropna().unique())
else:
    hoy = date.today()
    mes_act = dist.inicio_mes(hoy)
    mes_min = dist.sumar_meses(mes_act, -12)
    mes_max = dist.sumar_meses(mes_act, 2)
    meses_disponibles = [pd.Period(m.strftime("%Y-%m"), freq="M") for m in dist.lista_meses(mes_min, mes_max)]

mes_default = pd.Period("2025-12", freq="M") if pd.Period("2025-12", freq="M") in meses_disponibles else meses_disponibles[-1]

# ============================================================
# FILTROS SUPERIORES
# ============================================================
col_f1, col_f2, col_f3 = st.columns([1.5, 2, 2.5])

mes_sel = col_f1.selectbox(
    "Selecciona el Mes a Liquidar:",
    options=list(reversed(meses_disponibles)),
    index=list(reversed(meses_disponibles)).index(mes_default) if mes_default in meses_disponibles else 0,
    format_func=lambda p: p.strftime("%B %Y").capitalize(),
    key="sb_reparto_mes"
)

desde = mes_sel.start_time.date()
hasta = mes_sel.end_time.date()
mes_date = dist.inicio_mes(desde)

# Resolver períodos generales y metas
periodo_metas, tramos_metas = resolver_periodo_metas(desde)
periodo_escala, rangos_escala = resolver_periodo_escala(desde)
periodo_general, _, _ = resolver_periodo_bono(desde)

if periodo_metas is None or periodo_escala is None or periodo_general is None:
    st.error("⚠️ No hay configuración de períodos en **Variables del Bono** para el mes seleccionado.")
    st.stop()

# Opciones de Almacén
lista_almacenes = sorted(df_fac["nom_almacen"].unique().tolist())
TODOS_ALMS = "🏢 Todos los Almacenes"
opciones_almacen = [TODOS_ALMS] + [f"{NOM_A_COD.get(a, a)} — {a}" for a in lista_almacenes]

alm_sel_label = col_f2.selectbox(
    "Filtrar por Almacén:",
    options=opciones_almacen,
    index=0,
    key="sb_reparto_alm"
)

busqueda_colab = col_f3.text_input(
    "Buscar colaborador (nombre o cédula):",
    placeholder="Escribe para filtrar...",
    key="inp_filtro_colab"
)

# ============================================================
# MOTOR DE CONCILIACIÓN DEL BONO POR ALMACÉN (TABLA 3)
# ============================================================
@st.cache_data(ttl=300, show_spinner="Calculando liquidación de bonos de los almacenes...")
def calcular_tabla_liquidacion_almacenes(desde_d, hasta_d, periodo_mes_str):
    dff = df_fac[(df_fac["fecha"].dt.date >= desde_d) & (df_fac["fecha"].dt.date <= hasta_d)]
    if dff.empty:
        return pd.DataFrame()

    t1 = dff.groupby("nom_almacen", as_index=False).agg(
        Precio_Total_PVP=("pvp", "sum"),
        Suma_Costo_Total=("costo_total", "sum"),
        Suma_Rentabilidad=("rentabilidad", "sum"),
    )
    t1["Pct_Rent_Costo"] = np.where(
        t1["Suma_Costo_Total"] != 0,
        t1["Suma_Rentabilidad"] / t1["Suma_Costo_Total"] * 100.0,
        0.0,
    )

    # Anticipos y Exentas
    df_ant = cargar_bonos_anticipos()
    if not df_ant.empty and "tipo_factura" in df_ant.columns:
        ant = df_ant.copy()
        ant["tipo_factura"] = ant["tipo_factura"].astype(str).str.strip()
        ant = ant[ant["tipo_factura"] == "2"]
        ant = ant[ant["fecha_factura"].notna()]
        ant = ant[(ant["fecha_recibo_pago"].dt.date >= desde_d) & (ant["fecha_recibo_pago"].dt.date <= hasta_d)]
        ant = ant[
            ant["fecha_aplicacion"].notna()
            & (ant["fecha_recibo_pago"].dt.to_period("M") != ant["fecha_aplicacion"].dt.to_period("M"))
        ]
        ant["nom_almacen"] = ant["nombre_serie_pago"].map(MAP_SERIE_FACTURA).fillna("OTRO")
        g_ant = ant.groupby("nom_almacen", as_index=False)["monto_aplicado"].sum().rename(columns={"monto_aplicado": "Suma_Total_Anticipo"})
    else:
        g_ant = pd.DataFrame(columns=["nom_almacen", "Suma_Total_Anticipo"])

    g_ex = dff.groupby("nom_almacen", as_index=False)["exentas"].sum().rename(columns={"exentas": "Suma_Precio_Total_Exentas"})
    exentas_auditadas = obtener_exentas_auditadas_por_almacen(periodo_mes_str)
    g_ex["Suma_Precio_Total_Exentas"] = g_ex.apply(
        lambda r: float(exentas_auditadas.get(r["nom_almacen"], r["Suma_Precio_Total_Exentas"])),
        axis=1,
    )

    t2 = pd.merge(g_ant, g_ex, on="nom_almacen", how="outer").fillna(0.0)
    t2["total_exentas"] = t2["Suma_Total_Anticipo"] + t2["Suma_Precio_Total_Exentas"]

    # Valor Bono conciliado
    distrib_bono = calcular_distribucion_bono_almacen(desde_d, hasta_d, None)
    t3 = t1.merge(t2[["nom_almacen", "total_exentas"]], on="nom_almacen", how="left").fillna(0.0)
    t3 = t3.merge(
        distrib_bono.rename(columns={"Total_Bono": "Valor_Bono"}),
        left_on="nom_almacen", right_on="nombre_almacen", how="left"
    ).drop(columns=["nombre_almacen"], errors="ignore")
    t3["Valor_Bono"] = t3["Valor_Bono"].fillna(0.0)

    # 🆕 % y descuento de exentas (idéntico a Conciliación Bono, ya auditado)
    factor_ex = float(periodo_general["factor_desc_exentas"])
    t3["Pct_Exentas"] = np.where(t3["Precio_Total_PVP"] != 0,
                                 t3["total_exentas"] / t3["Precio_Total_PVP"], 0.0)
    t3["Desc_Exentas"] = t3["Pct_Exentas"] * factor_ex

    # Escala de rentabilidad
    r = t3["Pct_Rent_Costo"] / 100.0
    t3["Pct_Bono"] = r.apply(lambda rent: aplicar_escala_rent(rent, rangos_escala))
    # Directriz Gerencia: multiplica directo; el negativo se muestra negativo
    t3["Bono_Total"] = t3["Valor_Bono"] * t3["Pct_Bono"]

    # Meta Adicional
    meta_base = float(periodo_general["meta_adic_base"])
    meta_bloque = float(periodo_general["meta_adic_bloque"])
    meta_pct = float(periodo_general["meta_adic_pct"])
    dif_meta = t3["Precio_Total_PVP"] - meta_base
    t3["Pct_Meta_Adicional"] = np.where(dif_meta > 0, np.trunc(dif_meta / meta_bloque) * meta_pct, 0.0)

    # Bono Final
    t3["aplica"] = t3["Precio_Total_PVP"].apply(lambda pvp: aplicar_tramo_ventas(pvp, tramos_metas))
    t3["Bono_Final"] = np.where(t3["aplica"] != 0, (1.0 + t3["Pct_Meta_Adicional"]) * t3["Bono_Total"], 0.0)

    return t3

periodo_mes_str = mes_sel.strftime("%Y-%m")
df_liq_almacenes = calcular_tabla_liquidacion_almacenes(desde, hasta, periodo_mes_str)

if df_liq_almacenes.empty:
    st.warning("No hay datos de liquidación para el período seleccionado.")
    st.stop()

# Diccionario rápido de liquidación por nombre de almacén
MAP_LIQ_ALM = {
    r["nom_almacen"]: {
        "pvp": float(r["Precio_Total_PVP"]),
        "aplica": float(r["aplica"]) != 0,
        "rent_costo": float(r["Pct_Rent_Costo"]),
        "valor_bono": float(r["Valor_Bono"]),
        "bono_total": float(r["Bono_Total"]),
        "pct_adic": float(r["Pct_Meta_Adicional"]),
        "pct_rent": float(r["Pct_Bono"]),
        "pct_desc_exentas": float(r["Desc_Exentas"]),
        "bono_final": float(r["Bono_Final"]),
    }
    for _, r in df_liq_almacenes.iterrows()
}

# ============================================================
# CARGA DE DATOS DE TALENTO HUMANO, DISTRIBUCIÓN Y DEDUCCIONES
# ============================================================
PERIODOS_DIST = dist.cargar_periodos(conn)
CARGOS_CONFIG = dist.cargar_cargos_config(conn)
ASIGNACIONES = dist.cargar_asignaciones(conn)

DESCUENTOS_INV = reparto.cargar_descuentos_inventarios_mes(conn, mes_date)
NOVEDADES_RRHH, CONFIG_FALTAS = reparto.cargar_novedades_rrhh_mes(conn, mes_date)
NOVEDADES_ADMIN = reparto.cargar_novedades_admin_mes(conn, mes_date)

# ============================================================
# 🧮 CASCADA DE LIQUIDACIÓN POR COLABORADOR
# Base → Rentabilidad → Meta Adic → Exentas → Inventarios
#      → Faltas → Ausencias (base reducida) → Gerencia → Neto
# ============================================================
def recalcular_cascada_colaboradores(df: pd.DataFrame, map_liq: dict) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()

    def _liq(r):
        k = r.get("liq_key")
        if k and k in map_liq:
            return map_liq[k]
        return (map_liq.get(r["almacen_nombre"])
                or map_liq.get(r["almacen_codigo"]) or {})

    liq = out.apply(_liq, axis=1)
    pct_rent = liq.apply(lambda d: float(d.get("pct_rent", 0.0)))
    pct_adic = liq.apply(lambda d: float(d.get("pct_adic", 0.0)))
    pct_ex = liq.apply(lambda d: float(d.get("pct_desc_exentas", 0.0)))
    aplica = liq.apply(lambda d: bool(d.get("aplica", False)))

    def _col(name):
        return (pd.to_numeric(out[name], errors="coerce").fillna(0.0)
                if name in out.columns else pd.Series(0.0, index=out.index))

    pf, pa, pg, inv = _col("pct_faltas"), _col("pct_ausencias"), _col("pct_admin"), _col("desc_inv_pesos")

    out["pct_rent_disp"] = pct_rent * 100.0
    out["bono_rent"] = out["bono_base"] * pct_rent
    out["pct_adic_disp"] = np.where(aplica, pct_adic * 100.0, 0.0)
    out["bono_bruto"] = np.where(aplica, out["bono_rent"] * (1.0 + pct_adic), 0.0)

    out["pct_exentas_disp"] = pct_ex * 100.0
    hay_bono = out["bono_bruto"] > 0
    out["desc_exentas_pesos"] = np.where(hay_bono, out["bono_bruto"] * pct_ex, 0.0)
    out["desc_inv_pesos"] = inv
    out["desc_faltas_pesos"] = np.where(hay_bono, out["bono_bruto"] * pf / 100.0, 0.0)
    base_aus = (out["bono_bruto"] - out["desc_exentas_pesos"] - inv).clip(lower=0.0)
    out["desc_ausencias_pesos"] = base_aus * pa / 100.0
    out["desc_admin_pesos"] = np.where(hay_bono, out["bono_bruto"] * pg / 100.0, 0.0)

    out["total_descuentos"] = (out["desc_exentas_pesos"] + inv + out["desc_faltas_pesos"]
                               + out["desc_ausencias_pesos"] + out["desc_admin_pesos"])
    out["bono_neto"] = (out["bono_bruto"] - out["total_descuentos"]).clip(lower=0.0)
    out["saldo_pendiente"] = (out["total_descuentos"] - out["bono_bruto"]).clip(lower=0.0)
    out["estado"] = np.where(
        ~aplica, "No aplica meta",
        np.where(out["bono_neto"] > 0, "✅ Pagar",
                 np.where(out["saldo_pendiente"] > 0, "⚠️ Saldo pendiente", "Sin bono")))
    return out

# ============================================================
# CONSOLIDACIÓN GENERAL DE COLABORADORES
# ============================================================
todos_los_colaboradores: list[dict] = []

for alm in ALMACENES_DB:
    cod_alm = alm["codigo"]
    nom_alm = alm["nombre"]
    modo = alm.get("modo_bono", dist.MODO_PORCENTAJE)
    datos_liq = MAP_LIQ_ALM.get(nom_alm) or MAP_LIQ_ALM.get(cod_alm) or {
        "pvp": 0.0, "aplica": False, "valor_bono": 0.0, "bono_final": 0.0
    }


    # Si es individual (EJECOM), no usa bolsa
    if modo == dist.MODO_INDIVIDUAL:
        continue

    # Calcular reparto de cargos (parámetros nombrados)
    rep_dist = dist.calcular_reparto_mes(
        almacen=cod_alm,
        mes=mes_date,
        periodos=PERIODOS_DIST,
        cargos_config=CARGOS_CONFIG,
        asignaciones=ASIGNACIONES,
        modo=modo
    )

    filas_alm = reparto.consolidar_reparticion_almacen(
        almacen_codigo=cod_alm,
        almacen_nombre=nom_alm,
        mes=mes_date,
        valor_bono_almacen=datos_liq["valor_bono"],
        bono_final_almacen=datos_liq["bono_final"],
        aplica_meta=datos_liq["aplica"],
        reparto_dist=rep_dist,
        descuentos_inv=DESCUENTOS_INV,
        novedades_rrhh=NOVEDADES_RRHH,
        config_faltas=CONFIG_FALTAS,
        novedades_admin=NOVEDADES_ADMIN
    )
    todos_los_colaboradores.extend(filas_alm)

# ============================================================
# 🧑‍💼 EJECOM: cada ejecutivo es "un almacén de una sola persona"
# ============================================================
meta_ind = float(periodo_general.get("meta_ejecutivo_mensual", 430_000_000) or 430_000_000)
factor_ex_ej = float(periodo_general["factor_desc_exentas"])
df_ej, INFO_EJ = construir_liquidacion_ejecutivos(
    desde, hasta, periodo_mes_str, meta_ind, rangos_escala, factor_ex_ej)

LIQ_EJ, filas_ej = {}, []
if not df_ej.empty:
    rep_ej = None
    try:
        rep_ej = dist.calcular_reparto_mes(
            almacen=EJECOM_COD, mes=mes_date, periodos=PERIODOS_DIST,
            cargos_config=CARGOS_CONFIG, asignaciones=ASIGNACIONES,
            modo=dist.MODO_INDIVIDUAL)
    except Exception as e:
        st.warning(f"No se pudo leer la distribución de EJECOM: {e}")
    if rep_ej:
        try:
            filas_ej = reparto.consolidar_reparticion_almacen(
                almacen_codigo=EJECOM_COD, almacen_nombre=EJECOM_NOM, mes=mes_date,
                valor_bono_almacen=INFO_EJ["pool_valor"],
                bono_final_almacen=INFO_EJ["pool_valor"],
                aplica_meta=True, reparto_dist=rep_ej,
                descuentos_inv=DESCUENTOS_INV, novedades_rrhh=NOVEDADES_RRHH,
                config_faltas=CONFIG_FALTAS, novedades_admin=NOVEDADES_ADMIN)
        except Exception as e:
            st.warning(f"No se pudieron consolidar las deducciones de EJECOM: {e}")

    ej_por_cid = {int(r["colaborador_id"]): r for _, r in df_ej.iterrows()
                  if pd.notna(r["colaborador_id"])}
    for f in filas_ej:
        cid = int(f.get("colaborador_id", 0) or 0)
        r = ej_por_cid.get(cid)
        f["pct_efectivo"] = 100.0          # recibe su bono completo
        if r is None:
            f["bono_base"] = 0.0
            f["liq_key"] = f"EJECOM::sin_vinculo::{cid}"
            LIQ_EJ[f["liq_key"]] = {"aplica": False, "pct_rent": 0.0,
                                    "pct_adic": 0.0, "pct_desc_exentas": 0.0}
        else:
            f["bono_base"] = float(r["valor_bono"])
            f["liq_key"] = f"EJECOM::{int(r['slp_code'])}"
            LIQ_EJ[f["liq_key"]] = {
                "aplica": bool(r["cumple"]),
                "pct_rent": float(r["escala_norm"]),
                "pct_adic": float(r["pct_adic"]),
                "pct_desc_exentas": float(r["pct_desc_exentas"])}
        todos_los_colaboradores.append(f)

# Vista de almacenes para tarjetas/resumen: EJECOM = SUMA de los individuos
MAP_LIQ_VIEW = {k: dict(v) for k, v in MAP_LIQ_ALM.items()}
if not df_ej.empty:
    pagables = df_ej[df_ej["vinculado"]]
    vb = float(pagables["valor_bono"].sum())
    adic_pond = (float((pagables["pct_adic"] * pagables["valor_bono"]).sum()) / vb) if vb else 0.0
    MAP_LIQ_VIEW.setdefault(EJECOM_NOM, {"pvp": 0.0, "aplica": False, "rent_costo": 0.0,
                                         "valor_bono": 0.0, "bono_final": 0.0,
                                         "pct_adic": 0.0, "pct_rent": 0.0,
                                         "pct_desc_exentas": 0.0})
    MAP_LIQ_VIEW[EJECOM_NOM].update({
        "pvp": float(df_ej["pvp"].sum()),
        "bono_final": float(pagables["bono_final"].sum()),
        "aplica": bool(pagables["cumple"].any()),
        "pct_adic": adic_pond,
    })

df_colabs_total = pd.DataFrame(todos_los_colaboradores)
df_colabs_total = recalcular_cascada_colaboradores(df_colabs_total, {**MAP_LIQ_ALM, **LIQ_EJ})

# Filtrado según selector
if alm_sel_label != TODOS_ALMS:
    cod_sel = alm_sel_label.split(" — ")[0].strip()
    df_filtrado = df_colabs_total[df_colabs_total["almacen_codigo"] == cod_sel].copy() if not df_colabs_total.empty else pd.DataFrame()
else:
    df_filtrado = df_colabs_total.copy() if not df_colabs_total.empty else pd.DataFrame()

# Filtrado por búsqueda de texto
if busqueda_colab.strip() and not df_filtrado.empty:
    b = busqueda_colab.strip().lower()
    df_filtrado = df_filtrado[
        df_filtrado["nombre"].str.lower().str.contains(b, na=False) |
        df_filtrado["cedula"].str.lower().str.contains(b, na=False) |
        df_filtrado["cargo"].str.lower().str.contains(b, na=False)
    ]

# ============================================================
# TARJETAS DE MÉTRICAS GLOBALES SUPERIORES
# ============================================================
alms_aplicaron = sum(1 for v in MAP_LIQ_VIEW.values() if v["aplica"])
alms_no_aplicaron = len(MAP_LIQ_ALM) - alms_aplicaron

total_pvp_red = sum(v["pvp"] for v in MAP_LIQ_VIEW.values())
total_bono_base_red = sum(v["valor_bono"] for v in MAP_LIQ_ALM.values())
total_bono_final_red = sum(v["bono_final"] for v in MAP_LIQ_ALM.values())

tot_bruto_colabs = float(df_colabs_total["bono_bruto"].sum()) if not df_colabs_total.empty else 0.0
tot_desc_colabs = float(df_colabs_total["total_descuentos"].sum()) if not df_colabs_total.empty else 0.0
tot_neto_colabs = float(df_colabs_total["bono_neto"].sum()) if not df_colabs_total.empty else 0.0
cant_beneficiarios = int((df_colabs_total["bono_neto"] > 0).sum()) if not df_colabs_total.empty else 0

tarjetas([
    ("Ventas Totales Red (PVP)", fmt_compacto(total_pvp_red),
     f"Exacto: {fmt_cop_dec(total_pvp_red)}"),
    ("Almacenes con Bono", f"{alms_aplicaron} Sí · {alms_no_aplicaron} No",
     f"De {alms_aplicaron + alms_no_aplicaron} almacenes evaluados en el mes"),
    ("Bono Base (Valor Bono)", fmt_compacto(total_bono_base_red),
     f"Exacto: {fmt_cop_dec(total_bono_base_red)}"),
    ("BONO FINAL Generado", fmt_compacto(total_bono_final_red),
     f"Exacto: {fmt_cop_dec(total_bono_final_red)}"),
    ("Total Descuentos Deducidos", f"-{fmt_compacto(tot_desc_colabs)}",
     f"Exacto: -{fmt_cop_dec(tot_desc_colabs)} (inventarios + faltas + ausencias + gerencia)"),
    ("Gran Total Neto a Pagar", fmt_compacto(tot_neto_colabs),
     f"Exacto: {fmt_cop_dec(tot_neto_colabs)} · {cant_beneficiarios} beneficiarios"),
])
st.markdown("---")

# ============================================================
# PESTAÑAS DE VISTA
# ============================================================
tab_reparto_persona, tab_resumen_almacen, tab_auditoria_desc = st.tabs([
    "👥 Liquidación y Repartición por Colaborador",
    "🏬 Resumen y Cumplimiento por Almacén",
    "🔍 Detalle de Deducciones Cruzadas"
])

# ------------------------------------------------------------
# PESTAÑA 1: LIQUIDACIÓN Y REPARTICIÓN POR COLABORADOR
# ------------------------------------------------------------
with tab_reparto_persona:
    st.subheader(f"Liquidación Individual · {alm_sel_label}")
    if not df_ej.empty:
        with st.expander("🧑‍💼 Ejecutivos Comerciales · evaluación individual y cuadre", expanded=True):
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Pool EJECOM", f"${INFO_EJ['pool_valor']:,.2f}")
            c2.metric("Factor de reparto", f"{INFO_EJ['factor_pool']:.6f}", "pool ÷ liquidación de pagos")
            c3.metric("Meta individual", f"${meta_ind:,.0f}")
            c4.metric("No atribuido", f"${INFO_EJ['no_atribuido']:,.2f}",
                      "pagos sin ejecutivo con ventas", delta_color="inverse")
            st.caption(
                f"Meta base individual por Ejecutivo Comercial **{fmt_cop_dec(meta_ind)}**"                                
#                f"Meta adicional: base **{fmt_cop_dec(meta_ind)}** (su meta individual), "
#                f"bloque {fmt_cop_dec(float(periodo_general['meta_adic_bloque']))} al "
#                f"{float(periodo_general['meta_adic_pct'])*100:.0f}%. "
#                "Escala: la misma de almacenes que usa Conciliación; si es negativa, el ejecutivo "
#                "recibe (1 + escala) y en la tabla se muestra el % que efectivamente recibe."
                )

            sin_vinc = df_ej[(~df_ej["vinculado"]) & (df_ej["valor_bono"] > 0)]
            if not sin_vinc.empty:
                st.warning("⚠ Ejecutivos con Valor **⚠ sin vincular** en columna Ejecutivo " 
                           "(el valor del bono es igual a $0 hasta vincularse; NO se reparte entre los demás)"
#                           + ", ".join(f"{r['nombre_sap']} (SlpCode {r['slp_code']}, "
#                                       f"${r['valor_bono']:,.0f})" for _, r in sin_vinc.iterrows())
                )

            presentes = {int(f.get("colaborador_id", 0) or 0) for f in filas_ej}
            sin_asig = df_ej[(df_ej["vinculado"]) & (~df_ej["colaborador_id"].isin(presentes))]
            if not sin_asig.empty:
                st.warning("⚠ Vinculados **sin asignación vigente** en el mes (no aparecen en la tabla): "
                           + ", ".join(sin_asig["nombre_rrhh"].astype(str)))

            vista = df_ej.copy()
            vista["Ejecutivo"] = np.where(vista["vinculado"],
                                          vista["nombre_rrhh"] + " · CC " + vista["cedula"],
                                          vista["nombre_sap"] + " · ⚠ sin vincular")
            st.dataframe(
                vista[["Ejecutivo", "slp_code", "pvp", "cumplimiento", "cumple", "rent_costo",
                       "escala_raw", "bloques", "pct_adic", "liq_pagos", "valor_bono",
                       "exentas_auditadas", "bono_final"]]
                .rename(columns={"slp_code": "SlpCode", "pvp": "PVP del mes",
                                 "cumplimiento": "% de la meta", "cumple": "¿Cumple?",
                                 "rent_costo": "% Rent/Costo", "escala_raw": "% Escala",
                                 "bloques": "Bloques", "pct_adic": "% Meta Adic",
                                 "liq_pagos": "Liquidación propia", "valor_bono": "Valor Bono",
                                 "exentas_auditadas": "Exentas auditadas", "bono_final": "Bono Final"}),
                use_container_width=True, hide_index=True,
                column_config={
                    "PVP del mes": st.column_config.NumberColumn(format="$%,.2f"),
                    "% de la meta": st.column_config.NumberColumn(format="%.1f%%"),
                    "% Rent/Costo": st.column_config.NumberColumn(format="%.2f%%"),
                    "% Escala": st.column_config.NumberColumn(format="%.2f%%"),
                    "% Meta Adic": st.column_config.NumberColumn(format="%.2f%%"),
                    "Liquidación propia": st.column_config.NumberColumn(format="$%,.2f"),
                    "Valor Bono": st.column_config.NumberColumn(format="$%,.2f"),
                    "Exentas auditadas": st.column_config.NumberColumn(format="$%,.2f"),
                    "Bono Final": st.column_config.NumberColumn(format="$%,.2f"),
                })
#            st.caption(f"Cuadre: atribuido ${INFO_EJ['atribuido']:,.2f} + no atribuido "
#                       f"${INFO_EJ['no_atribuido']:,.2f} = pool ${INFO_EJ['pool_valor']:,.2f}. "
#                       "El 'Bono Final' de esta tabla debe coincidir con el 'Bono Final (Bruto)' "
#                       "de la tabla por colaborador.")
    st.caption(
        "Consolidado del Bono Base, el adicional por superar meta, y la secuencia de deducciones "
        "(Inventarios $, Faltas %, Ausencias % y Novedades Gerencia %) para obtener el **Bono Neto a Pagar**."
    )

    # 🆕 Aviso: almacenes sin colaboradores asignados en el mes
    alms_con_gente = set(df_colabs_total["almacen_codigo"]) if not df_colabs_total.empty else set()
    alms_sin_gente = [a["nombre"] for a in ALMACENES_DB
                      if a.get("modo_bono", dist.MODO_PORCENTAJE) != dist.MODO_INDIVIDUAL
                      and a["codigo"] not in alms_con_gente]
    if alms_sin_gente:
        st.caption("ℹ️ Tabla por colaborador: solo se presentan los almacenes con personas asignadas en el mes. "
                   "Los almacenes sin colaboradores asignados son: " + ", ".join(alms_sin_gente)
#                  + ". Su Valor Bono y cumplimiento se consultan en 'Resumen y Cumplimiento por Almacén'."
                   )

    if df_filtrado.empty:
        st.info("No se encontraron registros de colaboradores para los filtros seleccionados.")
    else:
        # Fila de Totales Consolidados para la vista
        fila_totales = pd.DataFrame([{
            "almacen_nombre": "TOTALES", "cargo": "—",
            "nombre": f"{len(df_filtrado)} colaboradores", "cedula": "—",
            "pct_efectivo": float(df_filtrado["pct_efectivo"].sum()),
            "bono_base": float(df_filtrado["bono_base"].sum()),
            "pct_rent_disp": None,
            "bono_rent": float(df_filtrado["bono_rent"].sum()),
            "pct_adic_disp": None,
            "bono_bruto": float(df_filtrado["bono_bruto"].sum()),
            "pct_exentas_disp": None,
            "desc_exentas_pesos": float(df_filtrado["desc_exentas_pesos"].sum()),
            "desc_inv_pesos": float(df_filtrado["desc_inv_pesos"].sum()),
            "desc_faltas_pesos": float(df_filtrado["desc_faltas_pesos"].sum()),
            "desc_ausencias_pesos": float(df_filtrado["desc_ausencias_pesos"].sum()),
            "pct_admin": None,
            "desc_admin_pesos": float(df_filtrado["desc_admin_pesos"].sum()),
            "total_descuentos": float(df_filtrado["total_descuentos"].sum()),
            "bono_neto": float(df_filtrado["bono_neto"].sum()),
            "estado": f"{int((df_filtrado['bono_neto'] > 0).sum())} a pagar",
        }])
        cols_orden = [
            "almacen_nombre", "cargo", "nombre", "cedula",
            "pct_efectivo", "bono_base",
            "pct_rent_disp", "bono_rent",
            "pct_adic_disp", "bono_bruto",
            "pct_exentas_disp", "desc_exentas_pesos",
            "desc_inv_pesos", "desc_faltas_pesos", "desc_ausencias_pesos",
            "pct_admin", "desc_admin_pesos",
            "total_descuentos", "bono_neto", "estado",
        ]
        df_tabla_final = pd.concat([df_filtrado[cols_orden], fila_totales[cols_orden]], ignore_index=True)
        st.dataframe(
            df_tabla_final.rename(columns={
                "almacen_nombre": "Almacén", "cargo": "Cargo",
                "nombre": "Colaborador", "cedula": "Cédula",
                "pct_efectivo": "% Efectivo",
                "bono_base": "Valor Bono (Base)",
                "pct_rent_disp": "% Rent (escala)",
                "bono_rent": "Bono c/ Rentabilidad ($)",
                "pct_adic_disp": "% Meta Adicional",
                "bono_bruto": "Bono Final (Bruto) ($)",
                "pct_exentas_disp": "% Desc. Exentas",
                "desc_exentas_pesos": "Desc. Exentas ($)",
                "desc_inv_pesos": "Desc. Inventarios ($)",
                "desc_faltas_pesos": "Desc. Faltas ($)",
                "desc_ausencias_pesos": "Desc. Ausencias ($)",
                "pct_admin": "% Gerencia",
                "desc_admin_pesos": "Desc. Gerencia ($)",
                "total_descuentos": "Total Deducciones ($)",
                "bono_neto": "BONO NETO A PAGAR ($)",
                "estado": "Estado",
            }),
            use_container_width=True, hide_index=True,
            column_config={
                "% Efectivo": st.column_config.NumberColumn(format="%.2f%%"),
                "% Rent (escala)": st.column_config.NumberColumn(format="%.2f%%"),
                "% Meta Adicional": st.column_config.NumberColumn(format="%.2f%%"),
                "% Desc. Exentas": st.column_config.NumberColumn(format="%.2f%%"),
                "% Gerencia": st.column_config.NumberColumn(format="%.2f%%"),
                "Valor Bono (Base)": st.column_config.NumberColumn(format="$%,.2f"),
                "Bono c/ Rentabilidad ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Bono Final (Bruto) ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Desc. Exentas ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Desc. Inventarios ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Desc. Faltas ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Desc. Ausencias ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Desc. Gerencia ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "Total Deducciones ($)": st.column_config.NumberColumn(format="$%,.2f"),
                "BONO NETO A PAGAR ($)": st.column_config.NumberColumn(format="$%,.2f"),
            }
        )
        st.caption("ℹ️  El CSV descargable incluye todas las columnas.")
#                   "% Efectivo suma 100% por cada almacén (con todos los almacenes verás N×100%). "
#                   "Desc. Ausencias se calcula sobre (Bruto − Exentas − Inventarios); "
#                   "Faltas y Gerencia sobre el Bruto. El CSV descargable incluye todas las columnas.")

        # Botón de Descarga
        csv_colabs = df_tabla_final.to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            "📥 Descargar Liquidación Detallada de Colaboradores (CSV)",
            data=csv_colabs,
            file_name=f"liquidacion_colaboradores_{mes_sel.strftime('%Y_%m')}.csv",
            mime="text/csv"
        )

        # Inspección individual
        st.markdown("---")
        with st.expander("🔎 Ver Desglose y Justificación Individual de un Colaborador"):
            opciones_cols = [
                f"{r['nombre']} (CC {r['cedula']}) — {r['almacen_nombre']} [{r['cargo']}]"
                for _, r in df_filtrado.iterrows()
            ]
            if opciones_cols:
                sel_col_label = st.selectbox("Selecciona colaborador para ver soportes:", opciones_cols)
                idx_sel = opciones_cols.index(sel_col_label)
                item_sel = df_filtrado.iloc[idx_sel]
                raw_ded = item_sel["_deducciones_raw"]

                d1, d2, d3, d4 = st.columns(4)
                d1.metric("Bono Bruto Asignado", f"${item_sel['bono_bruto']:,.2f}")
                d2.metric("Total Descuentos", f"-${item_sel['total_descuentos']:,.2f}", delta_color="inverse")
                d3.metric("Bono Neto a Recibir", f"${item_sel['bono_neto']:,.2f}")
                d4.metric("Saldo Pendiente", f"${item_sel['saldo_pendiente']:,.2f}" if item_sel['saldo_pendiente'] > 0 else "$0.00")

                col_det1, col_det2 = st.columns(2)
                with col_det1:
                    st.markdown("##### 📦 Descuentos de Inventarios (en Pesos)")
                    if raw_ded["items_inv"]:
                        for inv in raw_ded["items_inv"]:
                            st.write(f"• **${inv['monto']:,.2f}** — *{inv['concepto']}*: {inv['observacion']}")
                    else:
                        st.caption("Sin descuentos de inventarios en este período.")

                    st.markdown("##### 📋 Faltas Disciplinarias RRHH (Tipo 1, 2, 3)")
                    if raw_ded["detalle_faltas"]:
                        for f in raw_ded["detalle_faltas"]:
                            st.write(f"• **{f['grado']}** ({f['pct']}%) el {f['fecha']}")
                    else:
                        st.caption("Sin faltas disciplinarias registradas.")

                with col_det2:
                    st.markdown("##### 🏖️ Ausencias, Vacaciones y Permisos")
                    if raw_ded["detalle_ausencias"]:
                        for tipo_aus, d_cant in raw_ded["detalle_ausencias"].items():
                            st.write(f"• **{tipo_aus}**: {d_cant} día(s) ({d_cant * (100.0/30.0):.2f}%)")
                    else:
                        st.caption("Sin ausencias o permisos en el período.")

                    st.markdown("##### ⚖️ Novedades Administrativas de Gerencia")
                    if raw_ded["items_admin"]:
                        for adm in raw_ded["items_admin"]:
                            st.write(f"• **{adm['porcentaje_descuento']:.2f}%** — *{adm['concepto']}*: {adm['observacion']}")
                    else:
                        st.caption("Sin novedades gerenciales aplicadas.")

# ------------------------------------------------------------
# PESTAÑA 2: RESUMEN Y CUMPLIMIENTO POR ALMACÉN
# ------------------------------------------------------------
with tab_resumen_almacen:
    st.subheader(f"Cumplimiento y Liquidación de Almacenes · {mes_sel.strftime('%B %Y')}")
    st.caption("Visión consolidada por punto de venta: cumplimiento de meta, escala de rentabilidad y montos totales.")

    filas_resumen_alm = []
    for alm in ALMACENES_DB:
        cod = alm["codigo"]
        nom = alm["nombre"]
        modo = alm.get("modo_bono", dist.MODO_PORCENTAJE)
        liq = MAP_LIQ_VIEW.get(nom, {
            "pvp": 0.0, "aplica": False, "rent_costo": 0.0, "valor_bono": 0.0, "bono_final": 0.0, "pct_adic": 0.0
        })

        colabs_este_alm = [c for c in todos_los_colaboradores if c["almacen_codigo"] == cod]
        tot_bruto = sum(c["bono_bruto"] for c in colabs_este_alm)
        tot_desc = sum(c["total_descuentos"] for c in colabs_este_alm)
        tot_neto = sum(c["bono_neto"] for c in colabs_este_alm)

        filas_resumen_alm.append({
            "Código": cod,
            "Almacén": nom,
            "Modalidad": modo,
            "Ventas PVP": liq["pvp"],
            "¿Aplica Bono?": "✅ SÍ" if liq["aplica"] else "❌ NO",
            "% Rent. Costo": liq["rent_costo"],
            "Valor Bono Base": liq["valor_bono"],
            "% Meta Adicional": liq["pct_adic"],
            "BONO FINAL Almacén": liq["bono_final"],
            "Colaboradores": len(colabs_este_alm),
            "Total Descuentos": tot_desc,
            "Gran Total Neto": tot_neto
        })

    df_res_alm = pd.DataFrame(filas_resumen_alm)
    st.dataframe(
        df_res_alm,
        use_container_width=True,
        hide_index=True,
        column_config={
            "Ventas PVP": st.column_config.NumberColumn(format="$%,.2f"),
            "% Rent. Costo": st.column_config.NumberColumn(format="%.2f%%"),
            "Valor Bono Base": st.column_config.NumberColumn(format="$%,.2f"),
            "% Meta Adicional": st.column_config.NumberColumn(format="%.2f%%"),
            "BONO FINAL Almacén": st.column_config.NumberColumn(format="$%,.2f"),
            "Total Descuentos": st.column_config.NumberColumn(format="$%,.2f"),
            "Gran Total Neto": st.column_config.NumberColumn(format="$%,.2f"),
        }
    )

# ------------------------------------------------------------
# PESTAÑA 3: DETALLE DE DEDUCCIONES CRUZADAS
# ------------------------------------------------------------
with tab_auditoria_desc:
    st.subheader(f"Auditoría de Descuentos Registrados · {mes_sel.strftime('%B %Y')}")
    st.caption("Consolidado de todas las deducciones registradas en el sistema para este período.")

    sub_t1, sub_t2, sub_t3 = st.tabs([
        "📦 Inventarios ($)",
        "📋 Novedades RRHH (Faltas y Ausencias)",
        "⚖️ Novedades Gerencia (%)"
    ])

    with sub_t1:
        if DESCUENTOS_INV:
            df_di = pd.DataFrame(DESCUENTOS_INV)
            st.dataframe(
                df_di[["almacen_codigo", "colaborador_id", "monto", "concepto", "observacion"]].rename(columns={
                    "almacen_codigo": "Almacén",
                    "colaborador_id": "ID Colaborador",
                    "monto": "Monto ($)",
                    "concepto": "Concepto",
                    "observacion": "Observación"
                }),
                use_container_width=True,
                hide_index=True,
                column_config={"Monto ($)": st.column_config.NumberColumn(format="$%,.2f")}
            )
        else:
            st.info("Sin descuentos de inventarios registrados en este período.")

    with sub_t2:
        if NOVEDADES_RRHH:
            df_nr = pd.DataFrame(NOVEDADES_RRHH)
            st.dataframe(
                df_nr[["colaborador_id", "tipo", "fecha_inicio", "fecha_fin", "incluye_dominical", "observacion"]].rename(columns={
                    "colaborador_id": "ID Colaborador",
                    "tipo": "Tipo Novedad",
                    "fecha_inicio": "Fecha Inicio",
                    "fecha_fin": "Fecha Fin",
                    "incluye_dominical": "Incluye Dominical",
                    "observacion": "Observación"
                }),
                use_container_width=True,
                hide_index=True
            )
        else:
            st.info("Sin novedades de talento humano en este período.")

    with sub_t3:
        if NOVEDADES_ADMIN:
            df_na = pd.DataFrame(NOVEDADES_ADMIN)
            st.dataframe(
                df_na[["almacen_codigo", "colaborador_id", "porcentaje_descuento", "concepto", "observacion"]].rename(columns={
                    "almacen_codigo": "Almacén",
                    "colaborador_id": "ID Colaborador",
                    "porcentaje_descuento": "% Descuento",
                    "concepto": "Concepto",
                    "observacion": "Observación"
                }),
                use_container_width=True,
                hide_index=True,
                column_config={"% Descuento": st.column_config.NumberColumn(format="%.2f%%")}
            )
        else:
            st.info("Sin novedades de gerencia en este período.")