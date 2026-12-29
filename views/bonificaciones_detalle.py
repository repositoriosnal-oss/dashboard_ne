"""
DETALLE BONO — Auditoría detallada de pagos, anticipos y conciliación
Organizado por modo: Almacenes (réplica Power BI) | Ejecutivos Comerciales (EJECOM)
Estética inspirada en Variables del Bono con tarjetas CSS y contenedores limpios
"""
import streamlit as st
import pandas as pd
import numpy as np
from src.conexion_db import (cargar_bonos_pagos, cargar_bonos_anticipos,
                             cargar_pagos_consolidados, cargar_pagos_a_cuenta,
                             resumen_pagos_a_cuenta)
from datetime import date
from html import escape
from src.conexion_db import (
    cargar_bonos_pagos, 
    cargar_bonos_anticipos, 
    cargar_pagos_consolidados
)

# ============================================================
# CONFIGURACIÓN DE PÁGINA
# ============================================================
st.set_page_config(
    page_title="Detalle Bono",
    page_icon=":material/redeem:",
    layout="wide",
    initial_sidebar_state="expanded",
)

# 🔐 CONTROL DE ACCESO
ROLES_BONIFICACIONES = ["admin", "gerente", "gerente_comercial"]
if st.session_state.get("rol_actual") not in ROLES_BONIFICACIONES:
    st.error("⛔ Acceso denegado. El módulo de Bonificaciones está disponible únicamente para Gerencia y Administrador.")
    st.stop()

# ============================================================
# ESTILO Y FORMATO (inspirado en bono_variables.py)
# ============================================================
st.markdown("""
<style>
.kpi-grid { 
    display: grid; 
    grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
    gap: 12px; 
    margin: 8px 0 20px 0; 
}
.kpi { 
    border: 1px solid rgba(128,128,128,.35); 
    border-radius: 8px; 
    padding: 14px 16px; 
    min-width: 0;
    background: rgba(255,255,255,0.02);
    transition: all 0.2s ease;
}
.kpi:hover {
    border-color: rgba(31, 119, 180, 0.5);
    box-shadow: 0 2px 8px rgba(0,0,0,0.1);
}
.kpi-l { 
    font-size: .75rem; 
    letter-spacing: .04em; 
    text-transform: uppercase; 
    opacity: .72; 
    line-height: 1.3; 
    font-weight: 600;
}
.kpi-v { 
    font-size: clamp(1.1rem, 1.8vw, 1.5rem); 
    font-weight: 700; 
    line-height: 1.3; 
    margin-top: 6px;
    font-variant-numeric: tabular-nums; 
    overflow-wrap: anywhere;
    color: #1f77b4;
}
.kpi-s { 
    font-size: .75rem; 
    opacity: .65; 
    margin-top: 4px; 
    line-height: 1.3; 
    overflow-wrap: anywhere; 
}
.section-header {
    border-left: 4px solid #1f77b4;
    padding-left: 12px;
    margin: 24px 0 16px 0;
}
.section-header h3 {
    margin: 0;
    font-size: 1.3rem;
    font-weight: 600;
}
.section-header p {
    margin: 4px 0 0 0;
    font-size: 0.85rem;
    opacity: 0.75;
}
</style>
""", unsafe_allow_html=True)

def tarjetas(items):
    """Renderiza una grid de tarjetas KPI estilo bono_variables"""
    html = ['<div class="kpi-grid">']
    for it in items:
        lab, val = it[0], it[1]
        sub = it[2] if len(it) > 2 else ""
        s = f'<div class="kpi-s">{escape(sub)}</div>' if sub else ""
        html.append(f'<div class="kpi"><div class="kpi-l">{escape(lab)}</div>'
                   f'<div class="kpi-v">{escape(val)}</div>{s}</div>')
    html.append("</div>")
    st.markdown("".join(html).replace("$  ", "$"), unsafe_allow_html=True)

def fmt_cop(v) -> str:
    """Formatea valores monetarios en pesos colombianos"""
    if v is None or pd.isna(v):
        return "-"
    return f"${v:,.0f}"

def fmt_cop_dec(v) -> str:
    """Formatea valores monetarios con decimales"""
    if v is None or pd.isna(v):
        return "-"
    return f"${v:,.2f}"

def fmt_compacto(v) -> str:
    """Versión corta para tarjetas: miles de millones → '12.34 mil M'; millones → '123.4 M'.
    Evita que los números de 16 caracteres desborden los recuadros."""
    if v is None or pd.isna(v):
        return "-"
    av = abs(v)
    if av >= 1_000_000_000:
        return f"${v / 1_000_000_000:,.2f} mil M"
    if av >= 1_000_000:
        return f"${v / 1_000_000:,.1f} M"
    return f"${v:,.2f}"

# ============================================================
# ENCABEZADO Y CARGA
# ============================================================
st.title("Detalle Bono")
st.caption("Auditoría detallada de pagos aplicados, anticipos diferidos y conciliación consolidada. "
           "Fuente única de verdad para la liquidación de bonificaciones.")

ALMACEN_EJECOM = "EJECUTIVOS COMERCIALES"

df = cargar_bonos_pagos()
if df.empty:
    st.warning("Sin datos de pagos aún. Ejecuta Forzar Sincronización SAP.")
    st.stop()

# 🔒 FILTRO FIJO: solo pagos aplicados en el mes.
df = df[df["estado_comision"] == "Pago Aplicado en el Mes"].copy()
df["nom_empleado"] = df["nom_empleado"].fillna("").replace("", "(Sin vendedor)")

# ============================================================
# FILTROS LATERALES (rango + modo de visualización)
# ============================================================
with st.sidebar:
    st.markdown("### 🔍 Filtros")
    f_min = df["fecha_aplicacion"].min().date()
    f_max = df["fecha_aplicacion"].max().date()
    
    def _clamp(d):
        return min(max(d, f_min), f_max)
    
    _def_hasta = f_max
    _def_desde = date(f_max.year, f_max.month, 1)   # primer día del último mes con datos
    col_f1, col_f2 = st.columns(2)
    with col_f1:
        desde = st.date_input("Desde:", value=_clamp(_def_desde),
                              min_value=f_min, max_value=f_max, key="sb_bono_desde")
    with col_f2:
        hasta = st.date_input("Hasta:", value=_clamp(_def_hasta),
                              min_value=f_min, max_value=f_max, key="sb_bono_hasta")
    
    st.markdown("---")
    modo = st.radio(
        "Modo de visualización",
        ["Almacenes", "Ejecutivos Comerciales"],
        key="sb_bono_modo",
        help="Almacenes: réplica Power BI por punto de venta. "
             "Ejecutivos: solo serie EJECOM, agrupado por comercial.",
    )
    
    alm_sel, ejec_sel = [], []
    if modo == "Almacenes":
        alm_disp = sorted(df["nombre_almacen"].dropna().unique().tolist())
        alm_sel = st.multiselect("Almacén:", alm_disp, default=alm_disp, key="sb_bono_alm")
    else:
        ej_disp = sorted(df.loc[df["nombre_almacen"] == ALMACEN_EJECOM, "nom_empleado"].unique().tolist())
        if "(Sin vendedor)" in ej_disp:
            ej_disp.remove("(Sin vendedor)")
            ej_disp.append("(Sin vendedor)")
        ejec_sel = st.multiselect("Ejecutivo comercial:", ej_disp, default=ej_disp, key="sb_bono_ejec")
        st.caption("En este modo todas las tablas se filtran a la serie EJECOM "
                   "y se agrupan por comercial.")

# ============================================================
# FILTRADO POR RANGO + MODO
# ============================================================
if isinstance(desde, date) and isinstance(hasta, date) and desde > hasta:
    st.warning("Rango inválido: Desde no puede ser mayor que Hasta.")
    st.stop()

dfp = df[
    (df["fecha_aplicacion"].dt.date >= desde)
    & (df["fecha_aplicacion"].dt.date <= hasta)
].copy()

if modo == "Almacenes":
    if alm_sel:
        dfp = dfp[dfp["nombre_almacen"].isin(alm_sel)]
else:
    dfp = dfp[dfp["nombre_almacen"] == ALMACEN_EJECOM]
    if ejec_sel:
        dfp = dfp[dfp["nom_empleado"].isin(ejec_sel)]

if dfp.empty:
    st.warning("Sin pagos en el rango y filtros seleccionados.")
    st.stop()

# 🆕 Anticipos del mes presente (Pagos a Cuenta) con los filtros actuales
pac = resumen_pagos_a_cuenta(desde, hasta,
                             alm_sel if modo == "Almacenes" else [ALMACEN_EJECOM])
df_pac = pac["filas"]


# ============================================================
# 📊 TARJETAS DE RESUMEN EJECUTIVO (KPIs principales)
# ============================================================
df_ant = cargar_bonos_anticipos()
ant = pd.DataFrame()
if not df_ant.empty:
    ant = df_ant[
        (df_ant["fecha_recibo_pago"].dt.date >= desde)
        & (df_ant["fecha_recibo_pago"].dt.date <= hasta)
    ].copy()
    if modo == "Almacenes":
        if alm_sel:
            ant = ant[ant["nombre_almacen"].isin(alm_sel)]
    else:
        ant = ant[ant["nombre_almacen"] == ALMACEN_EJECOM]

    if not ant.empty:
        if "liq_anticipo_total" in ant.columns:
            ant["liq_app"] = ant["liq_anticipo_total"]   # misma fuente que Conciliación
        else:
            ant["liq_app"] = np.where(
                ant["monto_validado"] > 0,
                (ant["monto_validado"] / 1.19) * 0.975 * 0.008 * ant["pct_bono"],
                0
            )

dfc = pd.DataFrame()
df_cons = cargar_pagos_consolidados()
if not df_cons.empty:
    dfc = df_cons[
        (df_cons["fecha_recibo"].dt.date >= desde)
        & (df_cons["fecha_recibo"].dt.date <= hasta)
    ].copy()
    if modo == "Almacenes":
        if alm_sel:
            dfc = dfc[dfc["nombre_almacen"].isin(alm_sel)]
    else:
        dfc = dfc[dfc["nombre_almacen"] == ALMACEN_EJECOM]

total_liq_pagos = float(dfp["liquidacion_ok"].sum())
total_liq_anticipos = float(ant["liq_app"].sum()) if not ant.empty else 0.0
total_bruto = total_liq_pagos + total_liq_anticipos
total_descuento = float((dfc["diferencia"] * 0.008).sum()) if not dfc.empty else 0.0
gran_total_bono = total_bruto - total_descuento

st.markdown('<div class="section-header"><h3>📊 Resumen Primera Etapa del Bono</h3>'
            '<p>Liquidación de pagos aplicados, anticipos diferidos y descuentos por conciliación</p></div>',
            unsafe_allow_html=True)

tarjetas([
    ("Total Pagos Aplicados", fmt_cop_dec(total_liq_pagos), 
     f"{len(dfp)} pagos en el período"),
    ("Total Anticipos Diferidos", fmt_cop_dec(total_liq_anticipos),
     f"{len(ant)} anticipos con Monto Final > 0" if not ant.empty else "Sin anticipos"),
    ("Descuento Conciliación", f"-{fmt_cop_dec(total_descuento)}",
     "0.8% de diferencia en pagos consolidados"),
    ("Gran Total Bono Ajustado", fmt_cop_dec(gran_total_bono),
     "Pagos + Anticipos − Descuentos"),
])

# ============================================================
# TABLA DE PAGOS (réplica Power BI; en modo Ejecutivos muestra el Comercial)
# ============================================================
st.markdown('<div class="section-header"><h3>Detalle de Pagos Aplicados</h3>'
            '<p>Una fila por aplicación (recibo → factura). Incluye NIT, cliente, vendedor y fechas.</p></div>',
            unsafe_allow_html=True)

dfp["pago_nro"] = dfp["pago_nro"].astype(str)
dfp["nro_factura"] = dfp["nro_factura"].astype(str)
dfp["tasa_pct"] = dfp["tasa"] * 100.0
dfp["pct_bono_pct"] = dfp["pct_bono"] * 100.0

cols_linea = ["pago_nro", "codigo_cliente", "nombre_cliente", "nom_empleado",
              "nombre_almacen", "nro_factura", "fecha_factura", "fecha_pago",
              "fecha_aplicacion", "dias_pago", "tasa_pct", "pct_bono_pct",
              "monto_aplicado", "monto_validado", "valor_base", "liquidacion_ok",
              "total_pagado", "total_factura_original", "estado_comision"]
tabla = dfp[cols_linea].copy().sort_values(["fecha_pago", "pago_nro", "nro_factura"])

# Totales correctos: montos de línea se suman por fila; totales de recibo/factura
# se suman UNA sola vez por documento para no duplicar.
tot_pagado = float(dfp.drop_duplicates("pago_nro")["total_pagado"].sum())
tot_factura = float(dfp.drop_duplicates("nro_factura")["total_factura_original"].sum())
fila_total = pd.DataFrame([{
    "pago_nro": "Total", "codigo_cliente": "", "nombre_cliente": "", "nom_empleado": "",
    "nombre_almacen": "", "nro_factura": "", "fecha_factura": pd.NaT, "fecha_pago": pd.NaT,
    "fecha_aplicacion": pd.NaT, "dias_pago": None, "tasa_pct": None, "pct_bono_pct": None,
    "monto_aplicado": tabla["monto_aplicado"].sum(),
    "monto_validado": tabla["monto_validado"].sum(),
    "valor_base": tabla["valor_base"].sum(),
    "liquidacion_ok": tabla["liquidacion_ok"].sum(),
    "total_pagado": tot_pagado, "total_factura_original": tot_factura, "estado_comision": "",
}])
tabla_mostrar = pd.concat([tabla, fila_total], ignore_index=True)

with st.container(border=True):
    st.dataframe(
        tabla_mostrar.rename(columns={
            "pago_nro": "Pago Nro", "codigo_cliente": "NIT Cliente", "nombre_cliente": "Cliente",
            "nom_empleado": "Vendedor", "nombre_almacen": "Almacén", "nro_factura": "Factura Nro",
            "fecha_factura": "Fecha Factura", "fecha_pago": "Fecha Pago",
            "fecha_aplicacion": "Fecha Aplicación", "dias_pago": "Días Pago",
            "tasa_pct": "Tasa %", "pct_bono_pct": "% Bono",
            "monto_aplicado": "Monto Aplicado", "monto_validado": "Monto Validado",
            "valor_base": "Valor Base", "liquidacion_ok": "Liquidación OK",
            "total_pagado": "Total Recibo (ref)", "total_factura_original": "Total Factura (ref)",
            "estado_comision": "Estado Comisión",
        }),
        use_container_width=True, hide_index=True, height=560,
        column_config={
            "Fecha Factura": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "Fecha Pago": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "Fecha Aplicación": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "Días Pago": st.column_config.NumberColumn(format="%d"),
            "Tasa %": st.column_config.NumberColumn(format="%.2f%%"),
            "% Bono": st.column_config.NumberColumn(format="%.2f%%"),
            "Monto Aplicado": st.column_config.NumberColumn(format="$%,.2f"),
            "Monto Validado": st.column_config.NumberColumn(format="$%,.2f"),
            "Valor Base": st.column_config.NumberColumn(format="$%,.2f"),
            "Liquidación OK": st.column_config.NumberColumn(format="$%,.2f"),
            "Total Recibo (ref)": st.column_config.NumberColumn(format="$%,.2f"),
            "Total Factura (ref)": st.column_config.NumberColumn(format="$%,.2f"),
        },
    )
st.caption("Una fila por aplicación recibo→factura. 'Total Recibo (ref)' y 'Total Factura (ref)' son "
           "valores de referencia del documento: en la fila Total se suman una sola vez por documento. "
           "Los montos de línea (Aplicado / Validado / Base / Liquidación) sí se suman por fila.")

# ============================================================
# 🎁 TABLA DE ANTICIPOS
# ============================================================
st.markdown('<div class="section-header"><h3> Anticipos (Aplicaciones Diferidas)</h3>'
            '<p>Recibos con aplicación diferida o saldo a cuenta: Monto Final > 0</p></div>',
            unsafe_allow_html=True)

if ant.empty:
    st.info("Sin anticipos en el rango y filtros seleccionados.")
else:
    ant["pago_nro"] = ant["pago_nro"].astype(str)

    grupo = ant.groupby("pago_nro").agg(
        Estado=("estado_anticipo", "first"),
        Pedido=("pedido_abierto", "first"),
        Almacen=("nombre_almacen", "first"),
        NIT=("codigo_cliente", "first"),
        Cliente=("nombre_cliente", "first"),
        FechaRecibo=("fecha_recibo_pago", "first"),
        FechaAplicacion=("fecha_aplicacion", "min"),
        FechaFactura=("fecha_factura", "min"),
        NroFacturas=("nro_factura_aplicada", "nunique"),
        Facturas=("nro_factura_aplicada",
                  lambda s: ", ".join(sorted({str(x) for x in s if pd.notna(x)}))),
        total_pago_original=("total_pago_original", "first"),
        monto_aplicado=("monto_aplicado", "sum"),
        saldo_a_cuenta=("saldo_a_cuenta", "first"),
        monto_validado=("monto_validado", "sum"),
        liquidacion_ok_apps=("liq_app", "sum"),
    ).reset_index()
    
    grupo["monto_final"] = np.where(grupo["monto_validado"] > 0,
                                     grupo["monto_validado"], grupo["saldo_a_cuenta"])
    grupo = grupo[grupo["monto_final"] > 0].copy()
    
    if grupo.empty:
        st.info("Sin anticipos con Monto Final > 0 en el rango y filtros seleccionados.")
    else:
        grupo["valor_base"] = (grupo["monto_final"] / 1.19) * 0.975
        grupo["liquidacion_ok"] = np.where(grupo["monto_validado"] > 0,
                                           grupo["liquidacion_ok_apps"], 0)
        
        pagos_liq_total = float(dfp["liquidacion_ok"].sum())
        
        # 1. Se agregan Estado y Pedido a la tabla
        tabla_ant = grupo[["pago_nro", "Estado", "Pedido", "Almacen", "NIT", "Cliente",
                           "FechaRecibo", "FechaAplicacion", "FechaFactura", "NroFacturas", "Facturas",
                           "total_pago_original", "monto_aplicado", "saldo_a_cuenta",
                           "monto_final", "liquidacion_ok"]].copy()
        tabla_ant["Valor_Bono"] = pagos_liq_total + tabla_ant["liquidacion_ok"]
        fila_total_ant = pd.DataFrame([{
            "pago_nro": "Total", "Estado": "", "Pedido": "", "Almacen": "", "NIT": "", "Cliente": "",
            "FechaRecibo": pd.NaT, "FechaAplicacion": pd.NaT, "FechaFactura": pd.NaT,
            "NroFacturas": None, "Facturas": "",
            "total_pago_original": tabla_ant["total_pago_original"].sum(),
            "monto_aplicado": tabla_ant["monto_aplicado"].sum(),
            "saldo_a_cuenta": tabla_ant["saldo_a_cuenta"].sum(),
            "monto_final": tabla_ant["monto_final"].sum(),
            "liquidacion_ok": tabla_ant["liquidacion_ok"].sum(),
            "Valor_Bono": pagos_liq_total + tabla_ant["liquidacion_ok"].sum(),
        }])
        tabla_ant_mostrar = pd.concat([tabla_ant, fila_total_ant], ignore_index=True)
        with st.container(border=True):
            st.dataframe(
                tabla_ant_mostrar.rename(columns={
                    "pago_nro": "Pago Nro", "Estado": "Estado anticipo", "Pedido": "Pedido abierto (SAP)",
                    "Almacen": "Almacén", "NIT": "NIT Cliente", "Cliente": "Cliente",
                    "FechaRecibo": "Fecha Recibo", "FechaAplicacion": "Fecha Aplicación",
                    "FechaFactura": "Fecha Factura", "NroFacturas": "N° Facturas", "Facturas": "Facturas",
                    "total_pago_original": "Suma de Total Pago Original",
                    "monto_aplicado": "Suma de Monto Aplicado",
                    "saldo_a_cuenta": "Suma de Saldo a Cuenta",
                    "monto_final": "Suma de Monto Final",
                    "liquidacion_ok": "Suma de Liquidacion Ok", "Valor_Bono": "Valor Bono",
                }),
                use_container_width=True, hide_index=True, height=420,
                column_config={
                    "Estado anticipo": st.column_config.TextColumn(width="small"),
                    "Pedido abierto (SAP)": st.column_config.TextColumn(width="medium"),
                    "Almacén": st.column_config.TextColumn(width="medium"),
                    "NIT Cliente": st.column_config.TextColumn(width="small"),
                    "Cliente": st.column_config.TextColumn(width="medium"),
                    "Fecha Recibo": st.column_config.DateColumn(format="DD/MM/YYYY"),
                    "Fecha Aplicación": st.column_config.DateColumn(format="DD/MM/YYYY"),
                    "Fecha Factura": st.column_config.DateColumn(format="DD/MM/YYYY"),
                    "N° Facturas": st.column_config.NumberColumn(format="%d"),
                    "Suma de Total Pago Original": st.column_config.NumberColumn(format="$%,.2f"),
                    "Suma de Monto Aplicado": st.column_config.NumberColumn(format="$%,.2f"),
                    "Suma de Saldo a Cuenta": st.column_config.NumberColumn(format="$%,.2f"),
                    "Suma de Monto Final": st.column_config.NumberColumn(format="$%,.2f"),
                    "Suma de Liquidacion Ok": st.column_config.NumberColumn(format="$%,.2f"),
                    "Valor Bono": st.column_config.NumberColumn(format="$%,.2f"),
                },
            )
        st.caption("Fecha Aplicación / Fecha Factura muestran la más antigua cuando un recibo tiene varias "
                   "aplicaciones; el detalle completo de facturas está en la columna 'Facturas'.")
        
        # 4. Nuevo Control de no duplicidad (reemplaza tu bloque de auditoría viejo)
        if "liq_anticipo_total" in ant.columns:
            st.markdown("---")
            st.subheader("Control de no duplicidad de anticipos")
            ctrl = ant.groupby("estado_anticipo", as_index=False).agg(
                recibos=("pago_nro", "nunique"), saldo=("monto_final", "sum"),
                liq=("liq_anticipo_total", "sum"))
            st.dataframe(ctrl.rename(columns={"estado_anticipo": "Estado", "recibos": "Recibos",
                                               "saldo": "Saldo/Valor ($)", "liq": "Liquidación ($)"}),
                         use_container_width=True, hide_index=True,
                         column_config={"Saldo/Valor ($)": st.column_config.NumberColumn(format="$%,.2f"),
                                        "Liquidación ($)": st.column_config.NumberColumn(format="$%,.2f")})
            verif = float(ant["liq_aplicada"].sum() + ant["liq_estimada"].sum() - ant["liq_anticipo_total"].sum())
            st.caption(f"Cada recibo vive en un único estado. Verificación de solape "
                       f"(aplicada + estimada − total, debe ser $0.00): ${verif:,.2f}")
        else:
            st.warning("⚠️ Las columnas de auditoría aún no existen. Ejecuta **Forzar Sincronización SAP**.")

        if modo == "Ejecutivos Comerciales":
            st.caption("ℹ️ Los anticipos no traen código de vendedor desde SAP: en modo "
                      "Ejecutivos se muestran y suman a nivel EJECOM, sin atribuirlos a un comercial.")
            
# ============================================================
# 🚩 TABLA DE CONTROL: PAGOS EN CONCILIACIÓN CONSOLIDADA
# ============================================================
st.markdown('<div class="section-header"><h3>🚩 Control: Pagos en Conciliación Consolidada</h3>'
            '<p>Recibos cuya suma aplicada supera el valor del recibo (conciliaciones con N pagos y M facturas). '
            'Regla: diferencia > $100.</p></div>',
            unsafe_allow_html=True)

if dfc.empty:
    st.info("Sin pagos consolidados en el rango y filtros seleccionados.")
else:
    dfc["pago_nro"] = dfc["pago_nro"].astype(str)
    if not ant.empty:
        _a = ant.copy()
        _a["pago_nro"] = _a["pago_nro"].astype(str)
        extra = _a.groupby("pago_nro").agg(
            fecha_aplicacion_min=("fecha_aplicacion", "min"),
            facturas=("nro_factura_aplicada",
                      lambda s: ", ".join(sorted({str(x) for x in s if pd.notna(x)}))),
        ).reset_index()
        dfc = dfc.merge(extra, on="pago_nro", how="left")
    else:
        dfc["fecha_aplicacion_min"] = pd.NaT
        dfc["facturas"] = ""

    tabla_cons = dfc[[
        "pago_nro", "codigo_cliente", "nombre_cliente", "fecha_recibo",
        "fecha_aplicacion_min", "facturas", "nombre_almacen",
        "pr", "vr_aplicado", "diferencia", "n_facturas", "n_aplicaciones",
    ]].copy()
    tabla_cons["descuento_liq"] = tabla_cons["diferencia"] * 0.008
    fila_total_cons = pd.DataFrame([{
        "pago_nro": "Total", "codigo_cliente": "", "nombre_cliente": f"{len(tabla_cons)} pagos observados",
        "fecha_recibo": pd.NaT, "fecha_aplicacion_min": pd.NaT, "facturas": "", "nombre_almacen": "",
        "pr": tabla_cons["pr"].sum(), "vr_aplicado": tabla_cons["vr_aplicado"].sum(),
        "diferencia": tabla_cons["diferencia"].sum(),
        "descuento_liq": tabla_cons["descuento_liq"].sum(),
        "n_facturas": None, "n_aplicaciones": None,
    }])
    tabla_cons_mostrar = pd.concat([tabla_cons, fila_total_cons], ignore_index=True)
    with st.container(border=True):
        st.dataframe(
            tabla_cons_mostrar.rename(columns={
                "pago_nro": "Pago Nro", "codigo_cliente": "NIT Cliente", "nombre_cliente": "Cliente",
                "fecha_recibo": "Fecha Recibo", "fecha_aplicacion_min": "Fecha Aplicación",
                "facturas": "Facturas aplicadas", "nombre_almacen": "Almacén",
                "pr": "Total Recibo (PR)", "vr_aplicado": "VR Aplicado", "diferencia": "Diferencia",
                "descuento_liq": "Descuento Liquidación", "n_facturas": "Facturas",
                "n_aplicaciones": "Aplicaciones",
            }),
            use_container_width=True, hide_index=True, height=420,
            column_config={
                "Fecha Recibo": st.column_config.DateColumn(format="DD/MM/YYYY"),
                "Fecha Aplicación": st.column_config.DateColumn(format="DD/MM/YYYY"),
                "Almacén": st.column_config.TextColumn(width="medium"),
                "Cliente": st.column_config.TextColumn(width="large"),
                "Total Recibo (PR)": st.column_config.NumberColumn(format="$%,.2f"),
                "VR Aplicado": st.column_config.NumberColumn(format="$%,.2f"),
                "Diferencia": st.column_config.NumberColumn(format="$%,.2f"),
                "Descuento Liquidación": st.column_config.NumberColumn(format="$%,.2f"),
            },
        )

    # ============================================================
    # 📥 ANTICIPOS DEL MES PRESENTE (PAGOS A CUENTA · ORCT.PayNoDoc = 'Y')
    # ============================================================
    st.markdown("---")
    st.subheader("Anticipos del Mes Presente (Pagos a Cuenta)")
    st.caption(
        "Recibos marcados como 'Pago a Cuenta' en SAP (ORCT.PayNoDoc = 'Y'). "
        "Concepto **Anticipo** (`U_NAL_Tipo_Pago`) → suma como anticipo del mes y exige "
        "pedido abierto (`U_pedAbierto`). Concepto **Pago a Cartera** → NO suma. "
        "Estos totales son INFORMATIVOS: no entran al Gran Total Bono ni al Valor Bono por "
        "almacén hasta que Gerencia defina si se liquidan el mismo mes. Cuando el anticipo se "
        "aplique a una factura en un mes siguiente, ya entra por la tabla de Anticipos normal."
    )
    
    # 1. Cargar y filtrar (Mantiene tu lógica de fechas y modos)
    df_pac = cargar_pagos_a_cuenta() 
    
    if df_pac.empty:
        st.info("No hay pagos a cuenta registrados en la base de datos.")
    else:
        # Detectar nombre de columna de fecha por si en tu DB varía
        col_fecha = 'fecha_recibo_pago' if 'fecha_recibo_pago' in df_pac.columns else 'fecha_recibo'
        
        pac_filtrado = df_pac[
            (df_pac[col_fecha].dt.date >= desde) & 
            (df_pac[col_fecha].dt.date <= hasta)
        ].copy()
        
        # Aplicar filtros del sidebar (Almacenes o Ejecutivos)
        if modo == "Almacenes" and alm_sel:
            pac_filtrado = pac_filtrado[pac_filtrado["nombre_almacen"].isin(alm_sel)]
        elif modo != "Almacenes":
            pac_filtrado = pac_filtrado[pac_filtrado["nombre_almacen"] == ALMACEN_EJECOM]
            
        if pac_filtrado.empty:
            st.info("No hay anticipos registrados (pagos a cuenta) en el rango y filtros seleccionados.")
        else:
            # 2. Preparar datos y calcular métricas para la interfaz
            # Normalizar conceptos (por si vienen en mayúsculas/minúsculas)
            if "es_anticipo" not in pac_filtrado.columns or "es_cartera" not in pac_filtrado.columns:
                _conc = (pac_filtrado.get("concepto_anticipo", pd.Series([""] * len(pac_filtrado)))
                       .astype(str).str.strip().str.upper()
                       .replace({"1": "PAGO A CARTERA", "2": "ANTICIPO"}))
                pac_filtrado["es_anticipo"] = _conc.str.contains("ANTICIPO", na=False)
                pac_filtrado["es_cartera"] = _conc.str.contains("CARTERA", na=False) & ~pac_filtrado["es_anticipo"]
            
            # Detectar si falta pedido abierto
            tiene_pedido = pac_filtrado.get("pedido_abierto", pd.Series([False] * len(pac_filtrado))).astype(bool)
            pac_filtrado["pedido_faltante"] = pac_filtrado["es_anticipo"] & (~tiene_pedido)
            
            # Columna de monto (por si en tu DB se llama 'total_pago' o 'total_pago_original')
            col_monto = 'total_pago_original' if 'total_pago_original' in pac_filtrado.columns else 'total_pago'
            if "liq_estimada" not in pac_filtrado.columns:
                pac_filtrado["liq_estimada"] = 0.0  # Placeholder si no viene de la DB
            
            # Diccionario 'pac' que exige la interfaz visual
            pac = {
                'recibidos': float(pac_filtrado[col_monto].sum()),
                'anticipo': float(pac_filtrado.loc[pac_filtrado["es_anticipo"], col_monto].sum()),
                'cartera': float(pac_filtrado.loc[pac_filtrado["es_cartera"], col_monto].sum()),
                'sin_concepto': float(pac_filtrado.loc[~pac_filtrado["es_anticipo"] & ~pac_filtrado["es_cartera"], col_monto].sum()),
                'liq_estimada': float(pac_filtrado["liq_estimada"].sum())
            }
            
            # Sobreescribimos df_pac con el filtrado para la tabla final
            df_pac = pac_filtrado 

            # 3. INTERFAZ VISUAL (Tarjetas KPI y Alertas)
                     # 3. INTERFAZ VISUAL (mismo estilo de tarjetas del Resumen: sin altura fija)
            tarjetas([
                ("Recibido a cuenta", fmt_compacto(pac["recibidos"]),
                 f"Exacto: {fmt_cop_dec(pac['recibidos'])} · Recibos con PayNoDoc = 'Y' en el rango"),
                ("Concepto ANTICIPO (sí cuenta)", fmt_compacto(pac["anticipo"]),
                 f"Exacto: {fmt_cop_dec(pac['anticipo'])}"),
                ("Concepto PAGO A CARTERA (no cuenta)", fmt_compacto(pac["cartera"]),
                 f"Exacto: {fmt_cop_dec(pac['cartera'])}"),
                ("Sin concepto", fmt_compacto(pac["sin_concepto"]),
                 f"Exacto: {fmt_cop_dec(pac['sin_concepto'])} · Revisar con contabilidad"),
                ("LIQ estimada anticipos (info)", fmt_compacto(pac["liq_estimada"]),
                 f"Exacto: {fmt_cop_dec(pac['liq_estimada'])} · valor_base × 0.8% × % bono del mes del recibo"),
            ])

            if "estado_anticipo" in df_pac.columns:
                n_sin_tier = int((df_pac["estado_anticipo"].astype(str).str.contains("estimado", na=False)
                                  & (df_pac["liq_estimada"].fillna(0) == 0)).sum())
                n_aplicados = int((df_pac["estado_anticipo"].astype(str)
                                   .str.contains("aplicado", na=False)).sum())
                if n_sin_tier:
                    st.caption(f"ℹ️ {n_sin_tier} recibo(s) con switch ON y saldo abierto muestran LIQ estimada $0 "
                               "porque su almacén no alcanzó tramo de meta en el mes del recibo (misma regla que "
                               "tendrán al aplicarse: sin tramo, liquidación 0).")
                if n_aplicados:
                    st.caption(f"ℹ️ {n_aplicados} recibo(s) ya aplicados: su liquidación vive en 'Liq. aplicada' "
                               "(estado 'Anticipo aplicado'), nunca en la estimada, para evitar doble conteo.")

            faltan = df_pac[df_pac["pedido_faltante"]]
            if not faltan.empty:
                st.warning(f"⚠️ {len(faltan)} recibo(s) con concepto 'Anticipo' SIN pedido abierto ")
                           #f"(SAP ORCT.U_pedAbierto): {', '.join(faltan['pago_nro'].astype(str).head(10))}.")
            if pac["sin_concepto"] > 0:
                st.warning("Hay recibos a cuenta sin concepto de anticipo: no se clasifican ni como "
                           "anticipo ni como pago a cartera.")            


            cols_tabla = ["pago_nro", "codigo_cliente", col_fecha, "nombre_almacen", "nombre_cliente",
                          "fecha_aplicacion", "fecha_factura", "nro_factura_aplicada",
                          col_monto, "monto_final", "valor_base", "concepto_anticipo",
                          "pedido_abierto", "es_anticipo", "estado_anticipo",
                          "pct_bono_mes_recibo", "switch_mismo_mes",
                          "liq_aplicada", "liq_estimada", "liq_anticipo_total"]
            for c in ("estado_anticipo", "pct_bono_mes_recibo", "switch_mismo_mes",
                      "liq_aplicada", "liq_anticipo_total", "valor_base",
                      "fecha_aplicacion", "fecha_factura", "nro_factura_aplicada", "codigo_cliente"):
                if c not in df_pac.columns:
                    df_pac[c] = None
            for c in cols_tabla:
                if c not in df_pac.columns:
                    if c == "monto_final" and "saldo_a_cuenta" in df_pac.columns:
                        df_pac["monto_final"] = df_pac["saldo_a_cuenta"]
                    else:
                        df_pac[c] = None
            st.dataframe(
                df_pac[cols_tabla].rename(columns={
                    "pago_nro": "Recibo", "codigo_cliente": "NIT Cliente", col_fecha: "Fecha Recibo",
                    "nombre_almacen": "Almacén", "nombre_cliente": "Cliente",
                    "fecha_aplicacion": "Fecha Aplicación", "fecha_factura": "Fecha Factura",
                    "nro_factura_aplicada": "Factura Aplicada",
                    col_monto: "Valor Recibo", "monto_final": "Saldo a Cuenta", "valor_base": "Valor Base",
                    "concepto_anticipo": "Concepto (U_NAL_Tipo_Pago)",
                    "pedido_abierto": "Pedido Abierto (U_pedAbierto)",
                    "es_anticipo": "¿Cuenta como Anticipo?",
                    "estado_anticipo": "Estado", "pct_bono_mes_recibo": "% bono mes recibo",
                    "switch_mismo_mes": "Switch MM",
                    "liq_aplicada": "Liq. Aplicada", "liq_estimada": "Liq. Estimada (info)",
                    "liq_anticipo_total": "Liq. Total Anticipo",
                }),
                use_container_width=True, hide_index=True, height=400,
                column_config={
                    "Fecha Recibo": st.column_config.DateColumn(format="DD/MM/YYYY"),
                    "Fecha Aplicación": st.column_config.DateColumn(format="DD/MM/YYYY"),
                    "Fecha Factura": st.column_config.DateColumn(format="DD/MM/YYYY"),
                    "Almacén": st.column_config.TextColumn(width="medium"),
                    "Cliente": st.column_config.TextColumn(width="large"),
                    "Valor Recibo": st.column_config.NumberColumn(format="$%,.2f"),
                    "Saldo a Cuenta": st.column_config.NumberColumn(format="$%,.2f"),
                    "Valor Base": st.column_config.NumberColumn(format="$%,.2f"),
                    "Liq. Aplicada": st.column_config.NumberColumn(format="$%,.2f"),
                    "Liq. Estimada (info)": st.column_config.NumberColumn(format="$%,.2f"),
                    "Liq. Total Anticipo": st.column_config.NumberColumn(format="$%,.2f"),
                    "¿Cuenta como Anticipo?": st.column_config.CheckboxColumn(),
                    "Estado": st.column_config.TextColumn(width="medium"),
                    "% bono mes recibo": st.column_config.NumberColumn(format="%.2f"),
                    "Switch MM": st.column_config.CheckboxColumn(),
                })

# ============================================================
# 📊 DISTRIBUCIÓN (por almacén o por ejecutivo, según el modo)
# ============================================================
col_grupo = "nombre_almacen" if modo == "Almacenes" else "nom_empleado"
etiqueta_grupo = "Punto de Venta (Almacén)" if modo == "Almacenes" else "Ejecutivo Comercial"

st.markdown(f'<div class="section-header"><h3>📊 Distribución por {etiqueta_grupo}</h3>'
            f'<p>Agrupación de pagos, anticipos y descuentos por {etiqueta_grupo.lower()}</p></div>',
            unsafe_allow_html=True)

resumen_pagos = dfp.groupby(col_grupo, as_index=False)["liquidacion_ok"].sum()
resumen_pagos = resumen_pagos.rename(columns={"liquidacion_ok": "liq_pagos"})

if not ant.empty and col_grupo in ant.columns:
    resumen_anticipos = ant.groupby(col_grupo, as_index=False)["liq_app"].sum()
    resumen_anticipos = resumen_anticipos.rename(columns={"liq_app": "liq_anticipos"})
else:
    resumen_anticipos = pd.DataFrame(columns=[col_grupo, "liq_anticipos"])

if not dfc.empty and col_grupo in dfc.columns:
    dfc_temp = dfc.copy()
    dfc_temp["descuento_liq"] = dfc_temp["diferencia"] * 0.008
    resumen_descuentos = dfc_temp.groupby(col_grupo, as_index=False)["descuento_liq"].sum()
else:
    resumen_descuentos = pd.DataFrame(columns=[col_grupo, "descuento_liq"])

resumen = pd.merge(resumen_pagos, resumen_anticipos, on=col_grupo, how="outer").fillna(0)
resumen = pd.merge(resumen, resumen_descuentos, on=col_grupo, how="outer").fillna(0)
resumen["Total_Bono"] = resumen["liq_pagos"] + resumen["liq_anticipos"] - resumen["descuento_liq"]
resumen = resumen.sort_values("Total_Bono", ascending=False)

if modo != "Almacenes":
    resid_pagos = float(dfp["liquidacion_ok"].sum()) - float(resumen["liq_pagos"].sum())
    ant_ej = float(ant["liq_app"].sum()) if not ant.empty else 0.0
    desc_ej = float((dfc["diferencia"] * 0.008).sum()) if not dfc.empty else 0.0
    if abs(resid_pagos) > 1 or abs(ant_ej) > 1 or abs(desc_ej) > 1:
        resumen = pd.concat([resumen, pd.DataFrame([{
            col_grupo: "No atribuido (sin vendedor / nivel EJECOM)",
            "liq_pagos": resid_pagos, "liq_anticipos": ant_ej, "descuento_liq": desc_ej}])],
            ignore_index=True)
        resumen["Total_Bono"] = resumen["liq_pagos"] + resumen["liq_anticipos"] - resumen["descuento_liq"]

fila_total_resumen = pd.DataFrame([{
    col_grupo: "TOTAL GENERAL",
    "liq_pagos": resumen["liq_pagos"].sum(),
    "liq_anticipos": resumen["liq_anticipos"].sum(),
    "descuento_liq": resumen["descuento_liq"].sum(),
    "Total_Bono": resumen["Total_Bono"].sum(),
}])

resumen_mostrar = pd.concat([resumen, fila_total_resumen], ignore_index=True)

with st.container(border=True):
    st.dataframe(
        resumen_mostrar.rename(columns={
            col_grupo: etiqueta_grupo,
            "liq_pagos": "Liquidación Pagos",
            "liq_anticipos": "Liquidación Anticipos",
            "descuento_liq": "Descuento Liquidación",
            "Total_Bono": "Total Bono",
        }),
        use_container_width=True,
        hide_index=True,
        column_config={
            etiqueta_grupo: st.column_config.TextColumn(width="medium"),
            "Liquidación Pagos": st.column_config.NumberColumn(format="$%,.2f"),
            "Liquidación Anticipos": st.column_config.NumberColumn(format="$%,.2f"),
            "Descuento Liquidación": st.column_config.NumberColumn(format="$%,.2f"),
            "Total Bono": st.column_config.NumberColumn(format="$%,.2f"),
        },
    )

if modo != "Almacenes":
    st.caption("En modo Ejecutivos, anticipos y descuentos por conciliación quedan en 0 por "
              "comercial porque el recibo no trae vendedor: se ven a nivel EJECOM en las "
              "tablas de arriba y en el Resumen.")

# ============================================================
# PIE DE PÁGINA
# ============================================================
#st.markdown("---")
#st.caption("💡 **Nota:** La Primera Etapa del Bono se compone de la suma de la Liquidación de Pagos "
#          "(aplicados en el mes) más la Liquidación de Anticipos (aplicaciones diferidas con Monto Final > 0). "
#          "Esta vista resume el impacto por cada Punto de Venta para la toma de decisiones gerenciales.")
#st.markdown("---")
#st.caption("🚧 **En construcción:** próxima iteración = anticipos + % Bono Aplicable Factura (tabla FACTURAS Y NC).")