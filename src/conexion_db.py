import time
import streamlit as st
import pandas as pd
import numpy as np
from datetime import date as _date, timedelta as _td
import pyodbc
from sqlalchemy import create_engine, text
from psycopg2.extensions import register_adapter, AsIs

import io as _io
import csv as _csv

# False = una consulta por tabla (más rápido). True = partir por meses con conexión
# nueva por tramo (más lento, pero sobrevive a caídas de socket rc=10053).
SAP_TRAMOS_MES = False


def _copy_bulk(eng, df, tabla, schema="sap_raw"):
    """Carga masiva por COPY. La tabla debe existir y estar vacía (o sin índices)."""
    if df.empty:
        return 0
    buf = _io.StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="\\N", quoting=_csv.QUOTE_ALL)
    buf.seek(0)
    cols = ", ".join(f'"{c}"' for c in df.columns)
    sql = (f'COPY "{schema}"."{tabla}" ({cols}) FROM STDIN '
           f"WITH (FORMAT csv, NULL '\\N', FORCE_NULL ({cols}))")
    raw = eng.raw_connection()
    try:
        with raw.cursor() as cur:
            cur.copy_expert(sql, buf)
        raw.commit()
    finally:
        raw.close()
    return len(df)

# Adaptadores para que psycopg2 entienda los tipos de numpy
register_adapter(np.int64, AsIs)
register_adapter(np.int32, AsIs)
register_adapter(np.bool_, lambda v: AsIs("TRUE" if v else "FALSE"))

# Importación de utilidades nativas y validaciones
from src.bono_config import (
    py as _py, fecha as _fecha, entero as _entero,
    validar_metas as _validar_metas, validar_escala as _validar_escala,
)

# ============================================================
# CONEXIÓN CENTRALIZADA POSTGRESQL (usando secretos seguros)
# ============================================================
CADENA_CONEXION_PG = st.secrets["postgres"]["url"]
conn = st.connection("postgresql", type="sql", url=CADENA_CONEXION_PG)

def _conectar_sap():
    """Conexión nueva a SAP HANA (una por tramo: si el socket muere, no arrastra todo)."""
    c = st.secrets["sap"]
    return pyodbc.connect(
        f"DRIVER={c['driver']};SERVERNODE={c['server']};UID={c['user']};PWD={c['password']}"
    )


def _tramos_mensuales(desde, hasta):
    """[(2025-04-01, 2025-04-30), (2025-05-01, 2025-05-31), ...] hasta `hasta`."""
    ini = pd.Timestamp(desde).normalize()
    fin_total = pd.Timestamp(hasta).normalize()
    while ini <= fin_total:
        fin_mes = (ini + pd.offsets.MonthEnd(0)).normalize()
        yield ini.date(), min(fin_mes, fin_total).date()
        ini = fin_mes + pd.Timedelta(days=1)


def _leer_sap_tramos(plantilla_sql, tok_desde, tok_hasta, desde, hasta, etiqueta,
                     reintentos=2):
    """Ejecuta la misma consulta partida por meses. Conexión nueva por tramo + reintento.
    Imprime filas y segundos de cada tramo para saber exactamente dónde se va el tiempo."""
    partes, total_t = [], 0.0
    for ini, fin in _tramos_mensuales(desde, hasta):
        q = plantilla_sql.replace(tok_desde, ini.isoformat()).replace(tok_hasta, fin.isoformat())
        ultimo_err = None
        for intento in range(reintentos + 1):
            con = None
            try:
                con = _conectar_sap()
                t0 = time.perf_counter()
                df = pd.read_sql(q, con)
                dt = time.perf_counter() - t0
                total_t += dt
                partes.append(df)
                print(f"  {etiqueta} {ini:%Y-%m}: {len(df):>9,} filas  {dt:6.1f}s"
                      + (f"  (reintento {intento})" if intento else ""))
                ultimo_err = None
                break
            except Exception as e:
                ultimo_err = e
                print(f"  ⚠ {etiqueta} {ini:%Y-%m} intento {intento+1} falló: {str(e)[:120]}")
                time.sleep(1.5 * (intento + 1))
            finally:
                try:
                    if con is not None:
                        con.close()
                except Exception:
                    pass
        if ultimo_err is not None:
            raise RuntimeError(f"{etiqueta} {ini:%Y-%m} agotó reintentos: {ultimo_err}")
    print(f"  ── {etiqueta} TOTAL: {sum(len(p) for p in partes):,} filas en {total_t:.1f}s")
    return pd.concat(partes, ignore_index=True) if partes else pd.DataFrame()

# ============================================================
# FUNCIÓN PRINCIPAL DE SINCRONIZACIÓN ELT DESDE SAP
# ============================================================
def ejecutar_sincronizacion_desde_sap():
    """Extrae datos de SAP HANA y los almacena en PostgreSQL"""
    _t0 = time.perf_counter()      # ← arranque REAL de esta sincronización
    try:
        sap_conf = st.secrets["sap"]
        conn_str_sap = (
            f"DRIVER={sap_conf['driver']};"
            f"SERVERNODE={sap_conf['server']};"
            f"UID={sap_conf['user']};"
            f"PWD={sap_conf['password']}"
        )
        conexion_sap = pyodbc.connect(conn_str_sap)

        # ============================================================
        # 1. QUERIES DE EXTRACCIÓN SAP (módulos existentes)
        # ============================================================
        query_remisiones = """
            SELECT T0."DocNum" as "Documento", T0."CardName" as "Cliente", T0."DocDate" as "Fecha_Contabilizacion", 
            T0."DocStatus" as "Status_Documento", T0."SlpCode" as "Empleado_Ventas", T0."OwnerCode" as "Propietario_Doc",
            T2."WhsName" as "Sede_Codigo",
            T1."ItemCode" as "Numero_Articulo", T1."Dscription" as "Descripcion", 
            T1."Quantity" as "Cantidad", T1."Price" as "Precio", T1."LineTotal" AS "Precio_Sin_IVA", 
            T1."LineTotal" + T1."VatSum" AS "Precio_Total", T2."WhsName" as "Almacen", T3."U_NAME" as "Nombre_Usuario",
            T5."ItmsGrpNam" as "Linea", T6."FirmName" AS "Marca",
            COALESCE(NULLIF(TRIM(T8."firstName" || ' ' || T8."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."ODLN" T0 
            INNER JOIN "NE042025"."DLN1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID"
            INNER JOIN "NE042025"."OITM" T4 ON T1."ItemCode" = T4."ItemCode"
            INNER JOIN "NE042025"."OITB" T5 ON T4."ItmsGrpCod" = T5."ItmsGrpCod"
            INNER JOIN "NE042025"."OMRC" T6 ON T4."FirmCode" = T6."FirmCode"
            LEFT JOIN "NE042025"."OUSR" T7 ON T0."OwnerCode" = T7."USERID"
            LEFT JOIN "NE042025"."OHEM" T8 ON T7."INTERNAL_K" = T8."empID"
            WHERE T0."DocStatus" = 'O' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """
        query_colaboradores = """
            SELECT T0."lastName" as "Nombre", T0."firstName" as "Apellido", T0."Code" as "Codigo" FROM "NE042025"."OHEM" T0
        """
        query_cotizaciones = """
            SELECT 
                T0."DocNum" as "Documento", 
                T0."CardCode" as "Numero_Cliente",
                T0."CardName" as "Cliente", 
                T0."DocDate" as "Fecha_Contabilizacion", 
                T0."DocStatus" as "Status_Documento", 
                T0."SlpCode" as "Empleado_Ventas", 
                T0."OwnerCode" as "Propietario_Doc",
                T2."WhsName" as "Sede_Codigo", 
                T1."ItemCode" as "Numero_Articulo", 
                T1."Dscription" as "Descripcion", 
                T1."Quantity" as "Cantidad", 
                T1."Price" as "Precio", 
                T1."LineTotal" AS "Precio_Sin_IVA", 
                T1."LineTotal" + T1."VatSum" AS "Precio_Total",
                T1."GrssProfit" AS "Rentabilidad",
                T2."WhsName" as "Almacen", 
                T3."U_NAME" as "Nombre_Usuario",
                T6."CreditLine" AS "Cupo_Credito",
                COALESCE(NULLIF(TRIM(T4."firstName" || ' ' || T4."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."OQUT" T0 
            INNER JOIN "NE042025"."QUT1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID" 
            LEFT JOIN "NE042025"."OUSR" T5 ON T0."OwnerCode" = T5."USERID"
            LEFT JOIN "NE042025"."OHEM" T4 ON T5."INTERNAL_K" = T4."empID"
            INNER JOIN "NE042025"."OCRD" T6 ON T0."CardCode" = T6."CardCode"
            WHERE T0."DocStatus" = 'O' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """
        query_ordenes = """
            SELECT T0."DocNum" as "Documento", T0."CardCode" as "Numero_Cliente", T0."CardName" as "Cliente", T0."DocDate" as "Fecha_Contabilizacion", 
            T0."DocStatus" as "Status_Documento", T0."SlpCode" as "Empleado_Ventas", T0."OwnerCode" as "Propietario_Doc",
            T2."WhsName" as "Sede_Codigo", T1."ItemCode" as "Numero_Articulo", T1."Dscription" as "Descripcion", 
            T1."Quantity" as "Cantidad", T1."Price" as "Precio", T1."LineTotal" AS "Precio_Sin_IVA", 
            T1."LineTotal" + T1."VatSum" AS "Precio_Total", T2."WhsName" as "Almacen", T3."U_NAME" as "Nombre_Usuario",
            COALESCE(NULLIF(TRIM(T4."firstName" || ' ' || T4."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."ORDR" T0 INNER JOIN "NE042025"."RDR1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID" 
            LEFT JOIN "NE042025"."OUSR" T5 ON T0."OwnerCode" = T5."USERID"
            LEFT JOIN "NE042025"."OHEM" T4 ON T5."INTERNAL_K" = T4."empID"
            WHERE T0."DocStatus" = 'O' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """
        query_solicitudes = """
            SELECT 
            T0."DocNum" as "Documento", T0."Comments" as "Observaciones", T0."DocDate" as "Fecha_Contabilizacion", 
            T0."DocStatus" as "Status_Documento", T0."SlpCode" as "Empleado_Ventas", T0."OwnerCode" as "Propietario_Doc",
            T2."WhsName" as "Sede_Codigo", 
            T1."ItemCode" as "Numero_Articulo", T1."Dscription" as "Descripcion", 
            T1."Quantity" as "Cantidad", T1."Price" as "Precio", 
            T1."LineTotal" AS "Precio_Sin_IVA", T1."LineTotal" + T1."VatSum" AS "Precio_Total",
            T2."WhsName" as "Almacen", T3."U_NAME" as "Nombre_Usuario",
            COALESCE(NULLIF(TRIM(T4."firstName" || ' ' || T4."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."OPRQ" T0 
            INNER JOIN "NE042025"."PRQ1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID" 
            LEFT JOIN "NE042025"."OUSR" T5 ON T0."OwnerCode" = T5."USERID"
            LEFT JOIN "NE042025"."OHEM" T4 ON T5."INTERNAL_K" = T4."empID"
            WHERE T0."DocStatus" = 'O' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """
        query_traslados = """
            SELECT 
                T0."DocNum" as "Documento", T0."Comments" as "Observaciones", 
                T6."WhsName" as "Almacen_Origen",
                T0."DocDate" as "Fecha_Contabilizacion", 
                T0."DocStatus" as "Status_Documento", 
                T0."OwnerCode" as "Propietario_Doc",
                T2."WhsName" as "Sede_Codigo",
                T1."ItemCode" as "Numero_Articulo", T1."Dscription" as "Descripcion", 
                T1."Quantity" as "Cantidad", T1."Price" as "Precio", 
                T1."LineTotal" AS "Precio_Sin_IVA", T1."LineTotal" + T1."VatSum" AS "Precio_Total",
                T2."WhsName" as "Almacen", T3."U_NAME" as "Nombre_Usuario",
                COALESCE(NULLIF(TRIM(T4."firstName" || ' ' || T4."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."OWTQ" T0 
            INNER JOIN "NE042025"."WTQ1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID" 
            LEFT JOIN "NE042025"."OUSR" T5 ON T0."OwnerCode" = T5."USERID"
            LEFT JOIN "NE042025"."OHEM" T4 ON T5."INTERNAL_K" = T4."empID"
            LEFT JOIN "NE042025"."OWHS" T6 ON T0."Filler" = T6."WhsCode"
            WHERE T0."DocStatus" = 'O' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """
        query_facturas = """
            SELECT T0."DocNum" as "Documento", T0."CardCode" as "Numero_Cliente", T0."CardName" as "Cliente", T0."DocDate" as "Fecha_Contabilizacion", 
            T0."DocStatus" as "Status_Documento", T0."SlpCode" as "Empleado_Ventas", T0."OwnerCode" as "Propietario_Doc",
            T2."WhsName" as "Sede_Codigo", T1."ItemCode" as "Numero_Articulo", T1."Dscription" as "Descripcion", 
            T1."Quantity" as "Cantidad", T1."Price" as "Precio", T1."LineTotal" AS "Precio_Sin_IVA", 
            T1."LineTotal" + T1."VatSum" AS "Precio_Total", T2."WhsName" as "Almacen", T3."U_NAME" as "Nombre_Usuario",
            COALESCE(NULLIF(TRIM(T4."firstName" || ' ' || T4."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."OINV" T0 
            INNER JOIN "NE042025"."INV1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID" 
            LEFT JOIN "NE042025"."OUSR" T5 ON T0."OwnerCode" = T5."USERID"
            LEFT JOIN "NE042025"."OHEM" T4 ON T5."INTERNAL_K" = T4."empID"
            WHERE T0."DocStatus" = 'O' AND T0."isIns" = 'Y' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """
        query_notas = """
            SELECT T0."DocNum" as "Documento", T0."CardCode" as "Numero_Cliente", T0."CardName" as "Cliente", T0."DocDate" as "Fecha_Contabilizacion", 
            T0."DocStatus" as "Status_Documento", T0."SlpCode" as "Empleado_Ventas", T0."OwnerCode" as "Propietario_Doc",
            T2."WhsName" as "Sede_Codigo", T1."ItemCode" as "Numero_Articulo", T1."Dscription" as "Descripcion", 
            T1."Quantity" as "Cantidad", T1."Price" as "Precio", T1."LineTotal" AS "Precio_Sin_IVA", 
            T1."LineTotal" + T1."VatSum" AS "Precio_Total", T2."WhsName" as "Almacen", T3."U_NAME" as "Nombre_Usuario",
            COALESCE(NULLIF(TRIM(T4."firstName" || ' ' || T4."lastName"), ''), T3."U_NAME") as "Colaborador"
            FROM "NE042025"."ORIN" T0 
            INNER JOIN "NE042025"."RIN1" T1 ON T0."DocEntry" = T1."DocEntry" 
            INNER JOIN "NE042025"."OWHS" T2 ON T1."WhsCode" = T2."WhsCode"  
            INNER JOIN "NE042025"."OUSR" T3 ON T0."UserSign" = T3."USERID" 
            LEFT JOIN "NE042025"."OUSR" T5 ON T0."OwnerCode" = T5."USERID"
            LEFT JOIN "NE042025"."OHEM" T4 ON T5."INTERNAL_K" = T4."empID"
            WHERE T0."DocStatus" = 'O' AND T2."WhsName" <> 'BODEGA INGENIERIA'
        """

        # ============================================================
        # 🎯 VENTANA DE AUDITORÍA LOCAL (periodo fijo y reducido)
        # Mientras validamos contra Power BI/Excel usamos fechas fijas.
        # MESES_HISTORICO_VENTAS (ADD_MONTHS).
        # ============================================================
        MESES_HISTORICO_VENTAS = 14  # reservado para producción
        FECHA_INICIO_AUDITORIA = "2025-04-01"
        FECHA_FIN_AUDITORIA = (_date.today() + _td(days=1)).isoformat()   # ← mañana, siempre
        _TOK_D, _TOK_H = "__DESDE__", "__HASTA__"     # 🆕 marcadores para partir por mes

        # ============================================================
        # 🆕 QUERY: VENTAS NETAS (Facturas - Notas Crédito)
        # ============================================================
        query_ventas_netas = f"""
            SELECT
                T0."DocDate" AS "fecha_contabilizacion",
                T0."DocNum" AS "documento",
                T0."CardCode" AS "codigo_cliente",
                T0."CardName" AS "nombre_cliente",
                T1."LineTotal" AS "precio_sin_iva",
                (T1."LineTotal" + T1."VatSum") AS "precio_con_iva",
                (T1."LineTotal" - T1."GrssProfit") AS "costo_total",
                T1."GrssProfit" AS "rentabilidad",
                T1."TaxCode" AS "tax_code",
                COALESCE(T2."U_NAME", 'Sin Usuario') AS "nombre_usuario",
                T0."SlpCode" AS "codigo_vendedor",
                COALESCE(T4."SlpName", 'Sin Vendedor') AS "nombre_vendedor",
                COALESCE(T3."SeriesName", '') AS "nombre_serie",
                COALESCE(T3."BeginStr", '') AS "prefijo_serie",
                T1."WhsCode" AS "codigo_almacen",
                CASE 
                    WHEN T3."SeriesName" IN ('128E', 'NCNT128.', 'ND-NT128', 'RC-NT128', 'NPNT128', '128J', '128F') THEN 'ALM128'
                    WHEN T3."SeriesName" IN ('134E', '134F', 'NCAU134', 'NDFAU134', 'NPAU134', 'RC-AU134', '134J') THEN 'ALM134'
                    WHEN T3."SeriesName" IN ('170E', '170F', '170J', 'NDFP170', 'NCPU170.', 'NPPU170', 'RC-PU170') THEN 'ALM170'
                    WHEN T3."SeriesName" IN ('7AGE', 'NC7AGOS.', 'NP7AGOS', 'RC-7AGOS', 'NDF7AGOS', '7AGJ', '7AGF') THEN '7AGOS'
                    WHEN T3."SeriesName" IN ('A19E', 'A19F', 'NCAVE19.', 'RC-AVE19', 'A19J', 'NDFAV19', 'NPAVE19') THEN 'AV19'
                    WHEN T3."SeriesName" IN ('ARME', 'ARMJ', 'NCARMEN.', 'NDFARMEN', 'NPARMEN', 'RC-ARMEN', 'ND-ARMEN', 'ARMF') THEN 'ARME'
                    WHEN T3."SeriesName" IN ('CHIE', 'CHIF', 'CHIJ', 'NCCHIA.', 'ND-CHIA', 'NPCHIA', 'RC-CHIA', 'NDFCHIA') THEN 'CHIA' 
                    WHEN T3."SeriesName" IN ('COME', 'COMJ', 'NCCOMER.', 'ND-COMER', 'NDFCOMER', 'NPCOMER', 'RC-COMER', 'COMF') THEN 'EJECOM' 
                    WHEN T3."SeriesName" IN ('CT1E', 'NCCENT1.', 'ND-CENT1', 'NDFCENT1', 'RC-CENT1', 'CT1J', 'NPCENT1', 'CT1F') THEN 'Q1' 
                    WHEN T3."SeriesName" IN ('CT3E', 'CT3F', 'NCCENT3.', 'NPCENT3', 'RC-CENT3', 'CT3J') THEN 'Q3' 
                    WHEN T3."SeriesName" IN ('CT5E', 'CT5F', 'NCCENT5.', 'NPCENT5', 'RC-CENT5', 'NDFCENT5', 'CT5J') THEN 'Q5' 
                    WHEN T3."SeriesName" IN ('CT6E', 'CT6F', 'CT6J', 'NCCENT6.', 'NPCENT6', 'RC-CENT6', 'NDFCENT6') THEN 'Q6' 
                    WHEN T3."SeriesName" IN ('VILE', 'VILF', 'VILJ', 'NCVILLA.', 'NPVILLA', 'RC-VILLA', 'ND-VILLA') THEN 'VILL'
                    WHEN T3."SeriesName" IN ('GIRE', 'GIRJ', 'GIRF', 'NPGIRAR', 'NCGIRAR') THEN 'GIRAR' 
                    ELSE COALESCE(T5."WhsName", 'Sin Almacen') 
                END AS "nombre_almacen",
                T0."OwnerCode" AS "propietario_doc",
                COALESCE(T6."Code", '') AS "codigo_colaborador_slp",
                COALESCE(T6."jobTitle", '') AS "documento_identidad",
                COALESCE(T8."Code", '') AS "codigo_colaborador_owner"
            FROM "NE042025".OINV T0
            INNER JOIN "NE042025".INV1 T1 ON T0."DocEntry" = T1."DocEntry"
            LEFT JOIN "NE042025".OUSR T2 ON T0."UserSign" = T2."USERID"
            LEFT JOIN "NE042025".NNM1 T3 ON T0."Series" = T3."Series"
            LEFT JOIN "NE042025".OSLP T4 ON T0."SlpCode" = T4."SlpCode"
            LEFT JOIN "NE042025".OWHS T5 ON T1."WhsCode" = T5."WhsCode"
            LEFT JOIN "NE042025".OHEM T6 ON T4."SlpCode" = T6."salesPrson"
            LEFT JOIN "NE042025".OUSR T7 ON T0."OwnerCode" = T7."USERID"
            LEFT JOIN "NE042025".OHEM T8 ON T7."INTERNAL_K" = T8."empID"
            WHERE
                T0."CANCELED" = 'N'
                AND T0."DocDate" >= '{FECHA_INICIO_AUDITORIA}'
                AND T0."DocDate" <= '{FECHA_FIN_AUDITORIA}'
                -- AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -{MESES_HISTORICO_VENTAS})
                -- AND T0."DocDate" <= CURRENT_DATE
                AND (T3."SeriesName" IS NULL 
                     OR T3."SeriesName" NOT IN ('INGE','NDFINGEN','INGF','NCINGEN.','ND-INGEN','NPINGEN','FactClie','RC-INGEN'))
                AND COALESCE(T5."WhsName", '') <> 'BODEGA INGENIERIA'

            UNION ALL

            SELECT
                T0."DocDate" AS "fecha_contabilizacion",
                T0."DocNum" AS "documento",
                T0."CardCode" AS "codigo_cliente",
                T0."CardName" AS "nombre_cliente",
                -T1."LineTotal" AS "precio_sin_iva",
                (T1."LineTotal" + T1."VatSum") AS "precio_con_iva",
                -(T1."LineTotal" - T1."GrssProfit") AS "costo_total",
                -T1."GrssProfit" AS "rentabilidad",
                T1."TaxCode" AS "tax_code",
                COALESCE(T2."U_NAME", 'Sin Usuario') AS "nombre_usuario",
                T0."SlpCode" AS "codigo_vendedor",
                COALESCE(T4."SlpName", 'Sin Vendedor') AS "nombre_vendedor",
                COALESCE(T3."SeriesName", '') AS "nombre_serie",
                COALESCE(T3."BeginStr", '') AS "prefijo_serie",
                T1."WhsCode" AS "codigo_almacen",
                CASE 
                    WHEN T3."SeriesName" IN ('128E', 'NCNT128.', 'ND-NT128', 'RC-NT128', 'NPNT128', '128J', '128F') THEN 'ALM128'
                    WHEN T3."SeriesName" IN ('134E', '134F', 'NCAU134', 'NDFAU134', 'NPAU134', 'RC-AU134', '134J') THEN 'ALM134'
                    WHEN T3."SeriesName" IN ('170E', '170F', '170J', 'NDFP170', 'NCPU170.', 'NPPU170', 'RC-PU170') THEN 'ALM170'
                    WHEN T3."SeriesName" IN ('7AGE', 'NC7AGOS.', 'NP7AGOS', 'RC-7AGOS', 'NDF7AGOS', '7AGJ', '7AGF') THEN '7AGOS'
                    WHEN T3."SeriesName" IN ('A19E', 'A19F', 'NCAVE19.', 'RC-AVE19', 'A19J', 'NDFAV19', 'NPAVE19') THEN 'AV19'
                    WHEN T3."SeriesName" IN ('ARME', 'ARMJ', 'NCARMEN.', 'NDFARMEN', 'NPARMEN', 'RC-ARMEN', 'ND-ARMEN', 'ARMF') THEN 'ARME'
                    WHEN T3."SeriesName" IN ('CHIE', 'CHIF', 'CHIJ', 'NCCHIA.', 'ND-CHIA', 'NPCHIA', 'RC-CHIA', 'NDFCHIA') THEN 'CHIA' 
                    WHEN T3."SeriesName" IN ('COME', 'COMJ', 'NCCOMER.', 'ND-COMER', 'NDFCOMER', 'NPCOMER', 'RC-COMER', 'COMF') THEN 'EJECOM' 
                    WHEN T3."SeriesName" IN ('CT1E', 'NCCENT1.', 'ND-CENT1', 'NDFCENT1', 'RC-CENT1', 'CT1J', 'NPCENT1', 'CT1F') THEN 'Q1' 
                    WHEN T3."SeriesName" IN ('CT3E', 'CT3F', 'NCCENT3.', 'NPCENT3', 'RC-CENT3', 'CT3J') THEN 'Q3' 
                    WHEN T3."SeriesName" IN ('CT5E', 'CT5F', 'NCCENT5.', 'NPCENT5', 'RC-CENT5', 'NDFCENT5', 'CT5J') THEN 'Q5' 
                    WHEN T3."SeriesName" IN ('CT6E', 'CT6F', 'CT6J', 'NCCENT6.', 'NPCENT6', 'RC-CENT6', 'NDFCENT6') THEN 'Q6' 
                    WHEN T3."SeriesName" IN ('VILE', 'VILF', 'VILJ', 'NCVILLA.', 'NPVILLA', 'RC-VILLA', 'ND-VILLA') THEN 'VILL' 
                    WHEN T3."SeriesName" IN ('GIRE', 'GIRJ', 'GIRF', 'NPGIRAR', 'NCGIRAR') THEN 'GIRAR' 
                    ELSE COALESCE(T5."WhsName", 'Sin Almacen') 
                END AS "nombre_almacen",
                T0."OwnerCode" AS "propietario_doc",
                COALESCE(T6."Code", '') AS "codigo_colaborador_slp",
                COALESCE(T6."jobTitle", '') AS "documento_identidad",
                COALESCE(T8."Code", '') AS "codigo_colaborador_owner"
            FROM "NE042025".ORIN T0
            INNER JOIN "NE042025".RIN1 T1 ON T0."DocEntry" = T1."DocEntry"
            LEFT JOIN "NE042025".OUSR T2 ON T0."UserSign" = T2."USERID"
            LEFT JOIN "NE042025".NNM1 T3 ON T0."Series" = T3."Series"
            LEFT JOIN "NE042025".OSLP T4 ON T0."SlpCode" = T4."SlpCode"
            LEFT JOIN "NE042025".OWHS T5 ON T1."WhsCode" = T5."WhsCode"
            LEFT JOIN "NE042025".OHEM T6 ON T4."SlpCode" = T6."salesPrson"
            LEFT JOIN "NE042025".OUSR T7 ON T0."OwnerCode" = T7."USERID"
            LEFT JOIN "NE042025".OHEM T8 ON T7."INTERNAL_K" = T8."empID"
            WHERE
                T0."CANCELED" = 'N'
                AND T0."DocDate" >= '{FECHA_INICIO_AUDITORIA}'
                AND T0."DocDate" <= '{FECHA_FIN_AUDITORIA}'
                -- AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -{MESES_HISTORICO_VENTAS})
                -- AND T0."DocDate" <= CURRENT_DATE
                AND (T3."SeriesName" IS NULL 
                     OR T3."SeriesName" NOT IN ('INGE','NDFINGEN','INGF','NCINGEN.','ND-INGEN','NPINGEN','FactClie','RC-INGEN'))
                AND COALESCE(T5."WhsName", '') <> 'BODEGA INGENIERIA'
        """

        # ============================================================
        #  QUERY: PAGOS APLICADOS (base de liquidación de bonos)
        # ============================================================
        query_bonos_pagos = f"""
            SELECT
                T0."DocNum" AS "pago_nro",
                T0."CardCode" AS "codigo_cliente",
                T0."CardName" AS "nombre_cliente",
                T0."DocDate" AS "fecha_pago",
                T0."DocDate" AS "fecha_aplicacion",
                T0."DocTotal" AS "total_pagado",
                T0."PrjCode" AS "proyecto",
                COALESCE(T5."SeriesName", '') AS "nombre_serie_pago",
                T2."DocNum" AS "nro_factura",
                T2."DocDate" AS "fecha_factura",
                T2."DocTotal" AS "total_factura_original",
                T1."SumApplied" AS "monto_aplicado",
                COALESCE(T4."SlpName", '') AS "nom_empleado",
                COALESCE(T6."SeriesName", '') AS "nombre_serie_factura",
                'Factura' AS "tipo_doc_pagado",
                'Pago Directo' AS "origen_relacion",
                'Pago Aplicado en el Mes' AS "estado_comision"
            FROM "NE042025"."ORCT" T0
            INNER JOIN "NE042025"."RCT2" T1 ON T0."DocEntry" = T1."DocNum"
            INNER JOIN "NE042025"."OINV" T2 ON T1."DocEntry" = T2."DocEntry" AND T1."InvType" = '13'
            INNER JOIN "NE042025"."OSLP" T4 ON T2."SlpCode" = T4."SlpCode"
            LEFT JOIN "NE042025"."NNM1" T5 ON T0."Series" = T5."Series"
            LEFT JOIN "NE042025"."NNM1" T6 ON T2."Series" = T6."Series"
            WHERE T0."Canceled" = 'N'
              -- AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -{{MESES_HISTORICO_VENTAS}})
              AND T0."DocDate" >= '{FECHA_INICIO_AUDITORIA}'
              AND T0."DocDate" <= '{FECHA_FIN_AUDITORIA}'
              AND T5."SeriesName" NOT IN ('INGE','NDFINGEN','INGF','NCINGEN.','ND-INGEN','NPINGEN','FactClie','RC-INGEN')

            UNION ALL

            SELECT
                T0."DocNum" AS "pago_nro",
                T0."CardCode" AS "codigo_cliente",
                T0."CardName" AS "nombre_cliente",
                T0."DocDate" AS "fecha_pago",
                T6."ReconDate" AS "fecha_aplicacion",
                T0."DocTotal" AS "total_pagado",
                T0."PrjCode" AS "proyecto",
                COALESCE(T5."SeriesName", '') AS "nombre_serie_pago",
                T4."DocNum" AS "nro_factura",
                T4."DocDate" AS "fecha_factura",
                T4."DocTotal" AS "total_factura_original",
                T3."ReconSum" AS "monto_aplicado",
                COALESCE(T7."SlpName", '') AS "nom_empleado",
                COALESCE(T8."SeriesName", '') AS "nombre_serie_factura",
                'Factura' AS "tipo_doc_pagado",
                'Reconciliación Interna' AS "origen_relacion",
                CASE
                    WHEN YEAR(T0."DocDate") = YEAR(T6."ReconDate") AND MONTH(T0."DocDate") = MONTH(T6."ReconDate")
                    THEN 'Pago Aplicado en el Mes'
                    ELSE 'Anticipo Aplicado Posterior'
                END AS "estado_comision"
            FROM "NE042025"."ORCT" T0
            INNER JOIN "NE042025"."ITR1" T2 ON T0."DocEntry" = T2."SrcObjAbs" AND T2."SrcObjTyp" = '24'
            INNER JOIN "NE042025"."ITR1" T3 ON T2."ReconNum" = T3."ReconNum" AND T3."SrcObjTyp" = '13'
            INNER JOIN "NE042025"."OINV" T4 ON T3."SrcObjAbs" = T4."DocEntry"
            LEFT JOIN "NE042025"."NNM1" T5 ON T0."Series" = T5."Series"
            INNER JOIN "NE042025"."OITR" T6 ON T2."ReconNum" = T6."ReconNum"
            INNER JOIN "NE042025"."OSLP" T7 ON T4."SlpCode" = T7."SlpCode"
            LEFT JOIN "NE042025"."NNM1" T8 ON T4."Series" = T8."Series"
            WHERE T0."Canceled" = 'N'
              AND T6."CancelAbs" = 0
              -- AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -{{MESES_HISTORICO_VENTAS}})
              AND T6."ReconDate" >= '{FECHA_INICIO_AUDITORIA}'
              AND T6."ReconDate" <= '{FECHA_FIN_AUDITORIA}'
              AND T5."SeriesName" NOT IN ('INGE','NDFINGEN','INGF','NCINGEN.','ND-INGEN','NPINGEN','FactClie','RC-INGEN')
              AND NOT EXISTS (
                  SELECT 1 FROM "NE042025"."RCT2" R
                  WHERE R."DocNum" = T0."DocEntry"
                    AND R."DocEntry" = T4."DocEntry"
                    AND R."InvType" = '13'
              )
        """ #.replace("{MESES_HISTORICO_VENTAS}", str(MESES_HISTORICO_VENTAS))   # quitar comentario para aplicar por meses

        # ============================================================
        # 🎁 QUERY: ANTICIPOS (recibos con aplicación diferida / saldo a cuenta)
        # ============================================================
        query_bonos_anticipos = f"""
            SELECT
                T0."DocNum" AS "pago_nro",
                T0."CardCode" AS "codigo_cliente",
                T0."CardName" AS "nombre_cliente",
                T0."DocDate" AS "fecha_recibo_pago",
                T0."DocTotal" AS "total_pago_original",
                T0."U_NAL_Tipo_Factura" AS "tipo_factura",
                T0."PayNoDoc" AS "pago_a_cuenta",                          -- 🆕 'Y' = Pago a Cuenta
                COALESCE(T0."U_NAL_Tipo_Pago", '') AS "concepto_anticipo", -- 🆕 Anticipo / Pago a Cartera
                COALESCE(T0."U_pedAbierto", '') AS "pedido_abierto",       -- 🆕 pedido obligatorio si es Anticipo
                COALESCE(T5."SeriesName", '') AS "nombre_serie_pago",
                T0."PrjCode" AS "proyecto",
                T4."ReconDate" AS "fecha_aplicacion",
                COALESCE(T2."ReconSum", 0) AS "monto_aplicado",
                T3."DocNum" AS "nro_factura_aplicada",
                T3."DocDate" AS "fecha_factura",
                COALESCE(T6."SeriesName", '') AS "nombre_serie_factura",
                CASE
                    WHEN T4."ReconNum" IS NULL THEN 'Anticipo Pendiente (Saldo a Favor)'
                    WHEN TO_VARCHAR(T0."DocDate", 'YYYYMM') < TO_VARCHAR(T4."ReconDate", 'YYYYMM')
                         THEN 'Anticipo Aplicado Mes Posterior'
                    ELSE 'Pago Aplicado en el mismo Mes'
                END AS "tipo_movimiento",
                CASE
                    WHEN T4."ReconNum" IS NULL THEN T0."OpenBal"
                    ELSE 0
                END AS "saldo_a_cuenta"
            FROM "NE042025"."ORCT" T0
            LEFT JOIN "NE042025"."NNM1" T5 ON T0."Series" = T5."Series"
            LEFT JOIN "NE042025"."ITR1" T1 ON T0."DocEntry" = T1."SrcObjAbs" AND T1."SrcObjTyp" = '24'
            LEFT JOIN "NE042025"."ITR1" T2 ON T1."ReconNum" = T2."ReconNum" AND T2."SrcObjTyp" = '13'
            LEFT JOIN "NE042025"."OINV" T3 ON T2."SrcObjAbs" = T3."DocEntry"
            LEFT JOIN "NE042025"."OITR" T4 ON T1."ReconNum" = T4."ReconNum" AND T4."CancelAbs" = 0
            LEFT JOIN "NE042025"."NNM1" T6 ON T3."Series" = T6."Series"
            WHERE T0."Canceled" = 'N'
              AND T5."SeriesName" NOT IN ('INGE','NDFINGEN','INGF','NCINGEN.','ND-INGEN','NPINGEN','FactClie','RC-INGEN')
              AND T0."DocDate" >= '{FECHA_INICIO_AUDITORIA}'
              AND T0."DocDate" <= '{FECHA_FIN_AUDITORIA}'
        """
        _t_sap = time.perf_counter()
        # ============================================================
        # 2. QUERIES EN SAP — medición por tabla y total
        #    Las 8 livianas van en la conexión ya abierta.
        #    Las 3 pesadas van cada una en su propia conexión (si el socket
        #    muere, no arrastra a las demás) y opcionalmente por tramos mensuales.
        # ============================================================
        queries_livianas = {
            "remisiones":            query_remisiones,
            "colaboradores":         query_colaboradores,
            "cotizaciones":          query_cotizaciones,
            "ordenes_venta":         query_ordenes,
            "solicitudes_compras":   query_solicitudes,
            "solicitudes_traslados": query_traslados,
            "facturas_reserva":      query_facturas,
            "notas_credito":         query_notas,
        }
        queries_pesadas = {
            "ventas_netas":     query_ventas_netas,
            "bonos_pagos":      query_bonos_pagos,
            "bonos_anticipos":  query_bonos_anticipos,
        }

        dfs = {}
        _t_sap = time.perf_counter()
        print("\n--- EXTRACCIÓN SAP ---")
        try:
            for nom, q in queries_livianas.items():
                _t = time.perf_counter()
                dfs[nom] = pd.read_sql(q, conexion_sap)
                print(f"SAP  {nom:24s} {len(dfs[nom]):>10,} filas  {time.perf_counter()-_t:7.1f}s")
        finally:
            try:
                conexion_sap.close()
                print(f"SAP TOTAL LECTURA: {time.perf_counter()-_t_sap:.1f}s")
            except Exception:
                pass

        for nom, q in queries_pesadas.items():
            if SAP_TRAMOS_MES:
                plantilla = (q.replace(FECHA_INICIO_AUDITORIA, _TOK_D)
                              .replace(FECHA_FIN_AUDITORIA, _TOK_H))
                dfs[nom] = _leer_sap_tramos(
                    plantilla, _TOK_D, _TOK_H,
                    FECHA_INICIO_AUDITORIA, FECHA_FIN_AUDITORIA, nom)
            else:
                _t = time.perf_counter()
                con = _conectar_sap()
                try:
                    dfs[nom] = pd.read_sql(q, con)
                finally:
                    try:
                        con.close()
                    except Exception:
                        pass
                print(f"SAP  {nom:24s} {len(dfs[nom]):>10,} filas  {time.perf_counter()-_t:7.1f}s")

        print(f"SAP  {'TOTAL LECTURA':24s} {'':>10s}       {time.perf_counter()-_t_sap:7.1f}s")

        # ============================================================
        # 3. CARGA EN POSTGRES — camino rápido (DROP + CREATE + COPY)
        #    ⚠️ Las vistas se retiran durante la carga: usar de noche o
        #       cuando no haya usuarios conectados.
        # ============================================================
        pg_engine = create_engine(CADENA_CONEXION_PG)

        sql_vistas = {
            "vw_remisiones_con_rangos": 'SELECT r.*, sap_raw.calcular_rango_dias(r."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.remisiones r',
            "vw_cotizaciones_con_rangos": 'SELECT c.*, sap_raw.calcular_rango_dias(c."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.cotizaciones c',
            "vw_ordenes_venta_con_rangos": 'SELECT o.*, sap_raw.calcular_rango_dias(o."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.ordenes_venta o',
            "vw_solicitudes_compras_con_rangos": 'SELECT s.*, sap_raw.calcular_rango_dias(s."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.solicitudes_compras s',
            "vw_solicitudes_traslados_con_rangos": 'SELECT s.*, sap_raw.calcular_rango_dias(s."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.solicitudes_traslados s',
            "vw_facturas_reserva_con_rangos": 'SELECT f.*, sap_raw.calcular_rango_dias(f."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.facturas_reserva f',
            "vw_notas_credito_con_rangos": 'SELECT n.*, sap_raw.calcular_rango_dias(n."Fecha_Contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.notas_credito n',
            "vw_ventas_netas_con_rangos": 'SELECT v.*, sap_raw.calcular_rango_dias(v."fecha_contabilizacion"::date) AS "Rango_Dias" FROM sap_raw.ventas_netas v',
        }

        with pg_engine.begin() as c:
            for v in sql_vistas:
                c.execute(text(f"DROP VIEW IF EXISTS sap_raw.{v} CASCADE"))

        _t_pg = time.perf_counter()
        print("\n--- CARGA POSTGRES ---")
        for nom, df in dfs.items():
            _t = time.perf_counter()
            df.head(0).to_sql(nom, pg_engine, schema="sap_raw",
                              if_exists="replace", index=False)   # DROP+CREATE: instantáneo, sin índices
            _copy_bulk(pg_engine, df, nom)                        # COPY: masivo
            print(f"PG   {nom:24s} {len(df):>10,} filas  {time.perf_counter()-_t:7.1f}s")
        print(f"PG   {'TOTAL ESCRITURA':24s} {'':>10s}       {time.perf_counter()-_t_pg:7.1f}s")

        _t_idx = time.perf_counter()
        with pg_engine.begin() as c:
            for v, cuerpo in sql_vistas.items():
                c.execute(text(f"CREATE OR REPLACE VIEW sap_raw.{v} AS {cuerpo}"))
            for idx in (
                "CREATE INDEX IF NOT EXISTS idx_ventas_fecha ON sap_raw.ventas_netas (fecha_contabilizacion)",
                "CREATE INDEX IF NOT EXISTS idx_ventas_almacen ON sap_raw.ventas_netas (codigo_almacen)",
                "CREATE INDEX IF NOT EXISTS idx_ventas_vendedor ON sap_raw.ventas_netas (codigo_vendedor)",
                "CREATE INDEX IF NOT EXISTS idx_bonos_fecha ON sap_raw.bonos_pagos (fecha_pago)",
                "CREATE INDEX IF NOT EXISTS idx_ant_fecha ON sap_raw.bonos_anticipos (fecha_recibo_pago)",
            ):
                c.execute(text(idx))
        print(f"PG   {'VISTAS + ÍNDICES':24s} {'':>10s}       {time.perf_counter()-_t_idx:7.1f}s")
        print(f"\n⏱️ TOTAL SINCRONIZACIÓN {time.perf_counter()-_t0:.1f}s\n")

        return True
    except Exception as e:
        st.error(f"❌ Error en sincronización: {e}")
        return False


# ============================================================
# FUNCIONES DE CARGA Y TRANSFORMACIÓN (módulos existentes)
# ============================================================
@st.cache_data(ttl=600)
def cargar_y_transformar_remisiones():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_remisiones_con_rangos")
        columnas_esperadas = ['Documento', 'Cliente', 'Fecha_Contabilizacion', 'Status_Documento', 'Empleado_Ventas', 'Propietario_Doc', 'Sede_Codigo', 'Numero_Articulo', 'Descripcion', 'Cantidad', 'Precio', 'Precio_Sin_IVA', 'Precio_Total', 'Almacen', 'Nombre_Usuario', 'Linea', 'Marca', 'Colaborador', 'Rango_Dias']
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        if 'Colaborador' not in df.columns: df['Colaborador'] = "Sin Asignar"
        else: df['Colaborador'] = df['Colaborador'].fillna('Sin Asignar').replace('', 'Sin Asignar')
        return df
    except Exception as e:
        st.error(f"Error analizando datos en Postgres: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=600)
def cargar_y_transformar_cotizaciones():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_cotizaciones_con_rangos")
        columnas_esperadas = ['Documento', 'Numero_Cliente', 'Cliente', 'Fecha_Contabilizacion', 'Status_Documento', 'Empleado_Ventas', 'Propietario_Doc', 'Sede_Codigo', 'Numero_Articulo', 'Descripcion', 'Cantidad', 'Precio', 'Precio_Sin_IVA', 'Precio_Total', 'Rentabilidad', 'Almacen', 'Nombre_Usuario', 'Cupo_Credito', 'Colaborador', 'Rango_Dias']
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        return df
    except Exception as e:
        st.error(f"Error analizando cotizaciones en Postgres: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=600)
def cargar_y_transformar_ordenes():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_ordenes_venta_con_rangos")
        columnas_esperadas = ['Documento', 'Numero_Cliente', 'Cliente', 'Fecha_Contabilizacion', 'Status_Documento', 'Empleado_Ventas', 'Propietario_Doc', 'Sede_Codigo', 'Numero_Articulo', 'Descripcion', 'Cantidad', 'Precio', 'Precio_Sin_IVA', 'Precio_Total', 'Almacen', 'Nombre_Usuario', 'Colaborador', 'Rango_Dias']
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        return df
    except Exception as e:
        st.error(f"Error analizando órdenes de venta en Postgres: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=600)
def cargar_y_transformar_solicitudes():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_solicitudes_compras_con_rangos")
        columnas_esperadas = ['Documento', 'Observaciones', 'Fecha_Contabilizacion', 'Status_Documento', 'Empleado_Ventas', 'Propietario_Doc', 'Sede_Codigo', 'Numero_Articulo', 'Descripcion', 'Cantidad', 'Precio', 'Precio_Sin_IVA', 'Precio_Total', 'Almacen', 'Nombre_Usuario', 'Colaborador', 'Rango_Dias']
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        return df
    except Exception as e:
        st.error(f"Error analizando solicitudes en Postgres: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=600)
def cargar_y_transformar_traslados():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_solicitudes_traslados_con_rangos")
        columnas_esperadas = [
            'Documento', 'Observaciones', 'Almacen_Origen', 'Fecha_Contabilizacion', 'Status_Documento',
            'Propietario_Doc', 'Numero_Articulo', 'Descripcion', 'Cantidad', 'Precio',
            'Precio_Sin_IVA', 'Precio_Total', 'Almacen', 'Nombre_Usuario', 'Colaborador', 'Rango_Dias'
        ]
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        return df
    except Exception as e:
        st.error(f"Error analizando traslados en Postgres: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=600)
def cargar_y_transformar_facturas():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_facturas_reserva_con_rangos")
        columnas_esperadas = [
            'Documento', 'Numero_Cliente', 'Cliente', 'Fecha_Contabilizacion', 'Status_Documento',
            'Empleado_Ventas', 'Propietario_Doc', 'Sede_Codigo', 'Numero_Articulo',
            'Descripcion', 'Cantidad', 'Precio', 'Precio_Sin_IVA', 'Precio_Total',
            'Almacen', 'Nombre_Usuario', 'Colaborador', 'Rango_Dias'
        ]
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        return df
    except Exception as e:
        st.error(f"Error analizando facturas reserva en Postgres: {e}")
        return pd.DataFrame()

@st.cache_data(ttl=600)
def cargar_y_transformar_notas():
    try:
        df = conn.query("SELECT * FROM sap_raw.vw_notas_credito_con_rangos")
        columnas_esperadas = [
            'Documento', 'Numero_Cliente', 'Cliente', 'Fecha_Contabilizacion', 'Status_Documento',
            'Empleado_Ventas', 'Propietario_Doc', 'Sede_Codigo', 'Numero_Articulo',
            'Descripcion', 'Cantidad', 'Precio', 'Precio_Sin_IVA', 'Precio_Total',
            'Almacen', 'Nombre_Usuario', 'Colaborador', 'Rango_Dias'
        ]
        mapeo = {c.lower().strip(): c for c in columnas_esperadas}
        df.columns = [mapeo.get(c.lower().strip(), c) for c in df.columns]
        df['Fecha_Contabilizacion'] = pd.to_datetime(df['Fecha_Contabilizacion'], errors='coerce')
        df['Dias'] = (pd.Timestamp.now().normalize() - df['Fecha_Contabilizacion']).dt.days
        df['Fecha_Texto'] = df['Fecha_Contabilizacion'].dt.strftime('%d/%m/%Y')
        return df
    except Exception as e:
        st.error(f"Error analizando notas crédito en Postgres: {e}")
        return pd.DataFrame()

# ============================================================
# 🎛️ METAS DE VENTAS POR PERÍODO (valores por defecto para nuevos períodos)
# ============================================================
METAS_2025 = [
    (0, True, 1_380_000_000, False, 0.00),
    (1_380_000_000, True, 1_955_000_000, False, 0.33),
    (1_955_000_000, True, 2_300_000_000, False, 0.67),
    (2_300_000_000, True, None, False, 1.00),
]

METAS_2026 = [
    (0, True, 2_190_000_000, False, 0.00),
    (2_190_000_000, True, 2_580_000_000, False, 0.67),
    (2_580_000_000, True, None, False, 1.00),
]

META_EJECUTIVO_MENSUAL = 430_000_000
METAS_EJECOM_DEFAULT = [
    (0, True, META_EJECUTIVO_MENSUAL, False, 0.00),
    (META_EJECUTIVO_MENSUAL, True, None, False, 1.00),
]
AMBITOS_BONO = ("ALMACEN", "EJECOM")


def _ts(v):
    """date | datetime | Timestamp | str | None -> pd.Timestamp (NaT si None/NaT).
    Evita el error 'Cannot compare Timestamp with datetime.date'."""
    if v is None:
        return pd.NaT
    try:
        if pd.isna(v):
            return pd.NaT
    except (TypeError, ValueError):
        pass
    return pd.Timestamp(v)

def _mask_vigencia(df, fecha) -> pd.Series:
    """Máscara de filas cuyo [fecha_inicio, fecha_fin] cubre `fecha` (fin NaT = abierto).
    Normaliza dtypes: soporta columnas DATE que llegan como datetime.date (object)
    o como datetime64, y evita 'Cannot compare Timestamp with datetime.date'."""
    ts = pd.Timestamp(fecha)
    ini = pd.to_datetime(df["fecha_inicio"], errors="coerce")
    fin = pd.to_datetime(df["fecha_fin"], errors="coerce")
    return (ini <= ts) & (fin.isna() | (fin >= ts))

# ============================================================
#  FUNCIÓN: CARGA Y TRANSFORMACIÓN DE VENTAS NETAS
# ============================================================
@st.cache_data(ttl=600)
def cargar_y_transformar_ventas():
    """Lee ventas netas desde PostgreSQL"""
    try:
        df = conn.query("SELECT * FROM sap_raw.ventas_netas")
        if df.empty:
            return pd.DataFrame()

        df["fecha_contabilizacion"] = pd.to_datetime(df["fecha_contabilizacion"], errors="coerce")
        for col in ["precio_sin_iva", "costo_total", "rentabilidad"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
        
        # ✅ Asignación directa (el SQL ya trae códigos cortos)
        df["Almacen_Corto"] = df["nombre_almacen"]
        df["Mes_Texto"] = df["fecha_contabilizacion"].dt.strftime("%b %Y")
        df["Dias"] = (pd.Timestamp.now().normalize() - df["fecha_contabilizacion"]).dt.days
        return df
    except Exception as e:
        st.error(f"Error analizando ventas netas en Postgres: {e}")
        return pd.DataFrame()


# ============================================================
# ✅ FUNCIÓN ORIGINAL: RLS GENERAL (Para Remisiones, Cotizaciones, etc.)
# ============================================================
def aplicar_seguridad_rls(df):
    import streamlit as st
    if df is None or df.empty: 
        return df
    rol = st.session_state.get('rol_actual', 'comercial')
    df_filtrado = df.copy()
    
    if 'Propietario_Doc' in df_filtrado.columns: 
        df_filtrado['Propietario_Doc'] = df_filtrado['Propietario_Doc'].astype(str).str.strip()
    if 'Empleado_Ventas' in df_filtrado.columns: 
        df_filtrado['Empleado_Ventas'] = df_filtrado['Empleado_Ventas'].astype(str).str.strip()
    if 'Sede_Codigo' in df_filtrado.columns: 
        df_filtrado['Sede_Codigo'] = df_filtrado['Sede_Codigo'].astype(str).str.strip()
        
    if rol in ["admin", "gerente", "gerente_comercial"]: 
        return df_filtrado
    elif rol == "admin_punto":
        sap_branch = st.session_state.get('sap_branch_code')
        if sap_branch and str(sap_branch).strip().lower() not in ['none', '']:
            sap_branch = str(sap_branch).strip().upper()
            if 'Sede_Codigo' in df_filtrado.columns:
                return df_filtrado[df_filtrado['Sede_Codigo'].str.upper() == sap_branch]
        return df_filtrado.iloc[0:0]
    elif rol == "comercial":
        sap_owner = str(st.session_state.get('sap_owner_code', '')).strip()
        sap_slp = str(st.session_state.get('sap_slp_code', '')).strip()
        condicion_owner = df_filtrado['Propietario_Doc'] == sap_owner if sap_owner else False
        condicion_slp = df_filtrado['Empleado_Ventas'] == sap_slp if sap_slp else False
        return df_filtrado[condicion_owner | condicion_slp]
    return df_filtrado


# ============================================================
# FUNCIÓN: RLS ESPECÍFICO PARA VENTAS (Metas) - CORREGIDA FINAL
# ============================================================
def aplicar_seguridad_rls_ventas(df: pd.DataFrame) -> pd.DataFrame:
    """RLS específico para el módulo de ventas con metas."""
    if df is None or df.empty:
        return df
    
    rol = st.session_state.get("rol_actual", "comercial")
    df_filtrado = df.copy()

    # ✅ SOLUCIÓN DEFINITIVA: Limpieza robusta de códigos (maneja 466, 466.0, '466.0', etc.)
    def clean_code(val):
        if pd.isna(val):
            return ''
        try:
            # Forzar a float primero para manejar strings como '466.0' o números
            num = float(val)
            if num.is_integer():
                return str(int(num))  # Convierte 466.0 a '466'
            return str(num)
        except (ValueError, TypeError):
            return str(val).strip()



    # Aplicar limpieza a las columnas clave
    if 'propietario_doc' in df_filtrado.columns:
        df_filtrado['propietario_doc'] = df_filtrado['propietario_doc'].apply(clean_code)
    if 'codigo_vendedor' in df_filtrado.columns:
        df_filtrado['codigo_vendedor'] = df_filtrado['codigo_vendedor'].apply(clean_code)
    if 'Almacen_Corto' in df_filtrado.columns:
        df_filtrado['Almacen_Corto'] = df_filtrado['Almacen_Corto'].astype(str).str.strip().str.upper()

    # Roles gerenciales ven todo
    if rol in ["admin", "gerente", "gerente_comercial"]:
        return df_filtrado

    # ==========================================
    # ROL: admin_punto (FILTRADO POR ALMACÉN)
    # ==========================================
    if rol == "admin_punto":
        sap_branch = st.session_state.get('sap_branch_code')
        if sap_branch is None or str(sap_branch).strip().lower() in ['none', '', 'nan']:
            return df_filtrado.iloc[0:0]
        
        branch_str = str(sap_branch).strip().upper()
        mapa_inverso = {
            "EJECUTIVOS COMERCIALES": "EJECOM", "PUNTO 134": "ALM134", "7 DE AGOSTO": "7AGOS", 
            "AVENIDA19": "AV19", "CENTRO 1": "Q1", "CENTRO 3": "Q3", "CENTRO 5": "Q5", "CENTRO 6": "Q6",
            "PUNTO170": "ALM170", "NORTE128": "ALM128", "VILLAVICENCIO": "VILL", "ARMENIA": "ARME", "CHIA": "CHIA",
            "GIRARDOT": "GIRAR",
        }
        codigo_corto = mapa_inverso.get(branch_str, branch_str)
        
        if 'Almacen_Corto' in df_filtrado.columns:
            return df_filtrado[df_filtrado['Almacen_Corto'] == codigo_corto].copy()
        return df_filtrado.iloc[0:0]

    # ==========================================
    # ROL: comercial (FILTRADO ESTRICTO POR PROPIETARIO_DOC, IGUAL QUE POWER BI)
    # ==========================================
    elif rol == "comercial":
        sap_owner_raw = st.session_state.get('sap_owner_code')
        
        if sap_owner_raw is None:
            return df_filtrado.iloc[0:0]
        
        sap_owner_clean = clean_code(sap_owner_raw)
        
        if not sap_owner_clean or sap_owner_clean.lower() in ['none', 'nan', '']:
            return df_filtrado.iloc[0:0]
        
        # ✅ CORRECCIÓN CRÍTICA: Filtrar SOLO por propietario_doc. 
        # Se eliminó por completo el operador OR con codigo_vendedor.
        # Esto evita que aparezcan documentos de otros almacenes (ej. VILL) 
        # solo porque el comercial los creó (OwnerCode), respetando la lógica de Power BI.
        if 'propietario_doc' in df_filtrado.columns:
            df_resultado = df_filtrado[df_filtrado['propietario_doc'] == sap_owner_clean].copy()
        else:
            df_resultado = df_filtrado.iloc[0:0]
        
        return df_resultado

    return df_filtrado



# ============================================================
# 🆕 ROTACIÓN DE ARTÍCULOS (Módulo Compras)
# ============================================================
def sincronizar_rotacion_articulos():
    """Carga incremental: la 1ª vez trae todo desde 2025-04-01;
    después solo recarga los últimos 3 días (correcciones) + días nuevos."""
    try:
        sap_conf = st.secrets["sap"]
        conn_str_sap = (
            f"DRIVER={sap_conf['driver']};"
            f"SERVERNODE={sap_conf['server']};"
            f"UID={sap_conf['user']};"
            f"PWD={sap_conf['password']}"
        )
        conexion_sap = pyodbc.connect(conn_str_sap)
        pg_engine = create_engine(CADENA_CONEXION_PG)

        # 1. Determinar fecha de inicio (blindado: nunca antes de 2025-04-01)
        fecha_inicio = "2025-04-01"
        try:
            with pg_engine.connect() as c:
                max_fecha = c.execute(text(
                    "SELECT MAX(fecha_contabilizacion) FROM sap_raw.rotacion_articulos"
                )).scalar()
            if max_fecha is not None:
                desde = pd.Timestamp(max_fecha) - pd.Timedelta(days=2)
                if desde < pd.Timestamp("2025-04-01"):
                    desde = pd.Timestamp("2025-04-01")
                fecha_inicio = desde.strftime("%Y-%m-%d")
                # Borrar la ventana que se va a recargar (evita duplicados)
                with pg_engine.begin() as c:
                    c.execute(text(
                        "DELETE FROM sap_raw.rotacion_articulos WHERE fecha_contabilizacion >= :f"
                    ), {"f": fecha_inicio})
        except Exception:
            pass  # La tabla no existe aún → carga inicial completa

        # 2. Query SAP: Facturas - Notas Crédito (SIN excluir Ingeniería)
        query_rotacion = f"""
            SELECT
                T0."DocDate" AS "fecha_contabilizacion",
                T0."DocNum" AS "documento",
                T1."ItemCode" AS "codigo_articulo",
                COALESCE(T4."ItemName", 'Sin Nombre') AS "nombre_articulo",
                COALESCE(T5."ItmsGrpNam", 'Sin Línea') AS "nombre_linea",
                T1."Quantity" AS "cantidad",
                T1."LineTotal" AS "precio_sin_iva",
                (T1."LineTotal" + T1."VatSum") AS "precio_con_iva",
                T1."WhsCode" AS "codigo_almacen",
                COALESCE(T2."WhsName", 'Sin Almacen') AS "nombre_almacen"
            FROM "NE042025".OINV T0
            INNER JOIN "NE042025".INV1 T1 ON T0."DocEntry" = T1."DocEntry"
            LEFT JOIN "NE042025".OWHS T2 ON T1."WhsCode" = T2."WhsCode"
            LEFT JOIN "NE042025".OITM T4 ON T1."ItemCode" = T4."ItemCode"
            LEFT JOIN "NE042025".OITB T5 ON T4."ItmsGrpCod" = T5."ItmsGrpCod"
            WHERE T0."CANCELED" = 'N' AND T0."DocDate" >= '{fecha_inicio}'

            UNION ALL

            SELECT
                T0."DocDate" AS "fecha_contabilizacion",
                T0."DocNum" AS "documento",
                T1."ItemCode" AS "codigo_articulo",
                COALESCE(T4."ItemName", 'Sin Nombre') AS "nombre_articulo",
                COALESCE(T5."ItmsGrpNam", 'Sin Línea') AS "nombre_linea",
                -T1."Quantity" AS "cantidad",
                -T1."LineTotal" AS "precio_sin_iva",
                -(T1."LineTotal" + T1."VatSum") AS "precio_con_iva",
                T1."WhsCode" AS "codigo_almacen",
                COALESCE(T2."WhsName", 'Sin Almacen') AS "nombre_almacen"
            FROM "NE042025".ORIN T0
            INNER JOIN "NE042025".RIN1 T1 ON T0."DocEntry" = T1."DocEntry"
            LEFT JOIN "NE042025".OWHS T2 ON T1."WhsCode" = T2."WhsCode"
            LEFT JOIN "NE042025".OITM T4 ON T1."ItemCode" = T4."ItemCode"
            LEFT JOIN "NE042025".OITB T5 ON T4."ItmsGrpCod" = T5."ItmsGrpCod"
            WHERE T0."CANCELED" = 'N' AND T0."DocDate" >= '{fecha_inicio}'
        """
        df_rot = pd.read_sql(query_rotacion, conexion_sap)
        conexion_sap.close()

        # 3. Agregar a PostgreSQL (la tabla se crea sola la primera vez)
        if not df_rot.empty:
            df_rot.to_sql("rotacion_articulos", pg_engine, schema="sap_raw",
                          if_exists="append", index=False)

        # 4. Índices para que el dashboard vuele
        with pg_engine.begin() as c:
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_rot_fecha ON sap_raw.rotacion_articulos (fecha_contabilizacion)"))
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_rot_art ON sap_raw.rotacion_articulos (codigo_articulo)"))
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_rot_lin ON sap_raw.rotacion_articulos (nombre_linea)"))
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_rot_alm ON sap_raw.rotacion_articulos (nombre_almacen)"))

        print(f"✅ Rotación sincronizada: {len(df_rot)} filas desde {fecha_inicio}")
        return True
    except Exception as e:
        print(f"❌ Error sincronizando rotación: {e}")
        return False


# ============================================================
# 🆕 CARGA DE DIMENSIONES (filtros del sidebar, caché 1 hora)
# ============================================================
@st.cache_data(ttl=3600, show_spinner="Cargando dimensiones...")
def cargar_dimensiones_rotacion():
    try:
        df_anios = conn.query("""
            SELECT DISTINCT EXTRACT(YEAR FROM fecha_contabilizacion)::int AS anio
            FROM sap_raw.rotacion_articulos
            WHERE fecha_contabilizacion >= '2025-04-01' ORDER BY 1
        """)
        df_almacenes = conn.query("""
            SELECT DISTINCT nombre_almacen FROM sap_raw.rotacion_articulos
            ORDER BY nombre_almacen
        """)
        df_art_linea = conn.query("""
            SELECT DISTINCT nombre_linea, codigo_articulo, nombre_articulo
            FROM sap_raw.rotacion_articulos
            ORDER BY nombre_linea, codigo_articulo
        """)
        return df_anios, df_almacenes, df_art_linea
    except Exception as e:
        st.error(f"Error cargando dimensiones de rotación: {e}")
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()


# ============================================================
# 🆕 FUNCIÓN: CARGA Y TRANSFORMACIÓN DE ROTACIÓN DE ARTÍCULOS
# ============================================================
@st.cache_data(ttl=3600, show_spinner="Cargando datos de rotación...")
def cargar_y_transformar_rotacion(
    anios=None, 
    meses=None, 
    almacenes=None, 
    lineas=None, 
    articulos=None
):
    """
    Carga datos de rotación con filtros aplicados en PostgreSQL.
    Cache de 1 hora porque son datos históricos.
    """
    try:
        # Construir query dinámico con filtros
        query = "SELECT * FROM sap_raw.rotacion_articulos WHERE 1=1"
        params = {}
        
        if anios:
            query += " AND EXTRACT(YEAR FROM fecha_contabilizacion) = ANY(:anios)"
            params['anios'] = anios
        
        if meses:
            query += " AND EXTRACT(MONTH FROM fecha_contabilizacion) = ANY(:meses)"
            params['meses'] = meses
        
        if almacenes and almacenes != ['Todos']:
            query += " AND nombre_almacen = ANY(:almacenes)"
            params['almacenes'] = almacenes
        
        if lineas and lineas != ['Todas']:
            query += " AND nombre_linea = ANY(:lineas)"
            params['lineas'] = lineas
        
        if articulos and articulos != ['Todos']:
            query += " AND codigo_articulo = ANY(:articulos)"
            params['articulos'] = articulos
        
        df = conn.query(query, params=params)
        
        if df.empty:
            return pd.DataFrame()
        
        # Transformaciones
        df["fecha_contabilizacion"] = pd.to_datetime(df["fecha_contabilizacion"])
        df["anio"] = df["fecha_contabilizacion"].dt.year
        df["mes"] = df["fecha_contabilizacion"].dt.month
        df["mes_nombre"] = df["fecha_contabilizacion"].dt.strftime("%B")
        df["anio_mes"] = df["fecha_contabilizacion"].dt.strftime("%Y-%m")
        
        return df
        
    except Exception as e:
        st.error(f"Error cargando rotación: {e}")
        return pd.DataFrame()


# ============================================================
# 🆕 SINCRONIZACIÓN DE INVENTARIO (SNAPSHOT - REFRESCO TOTAL)
# ============================================================
def sincronizar_inventario_articulos():
    """Inventario = foto del momento: se reemplaza COMPLETO en cada corrida.
    ✅ SIN exclusiones de almacén: coincide con SAP B1 y Power BI."""
    try:
        sap_conf = st.secrets["sap"]
        conn_str_sap = (
            f"DRIVER={sap_conf['driver']};"
            f"SERVERNODE={sap_conf['server']};"
            f"UID={sap_conf['user']};"
            f"PWD={sap_conf['password']}"
        )
        conexion_sap = pyodbc.connect(conn_str_sap)
        pg_engine = create_engine(CADENA_CONEXION_PG)

        # 🎯 Query alineado con Power BI, SIN cláusula WHERE de exclusión.
        # Se conservan alias snake_case y cálculos idénticos al DAX.
        query_inventario = """
            SELECT
                T0."ItemCode"        AS "codigo_articulo",
                COALESCE(T0."ItemName", 'Sin Nombre') AS "nombre_articulo",
                T0."ItmsGrpCod"      AS "codigo_linea",
                COALESCE(T3."ItmsGrpNam", 'Sin Línea') AS "nombre_linea",
                COALESCE(T0."AvgPrice", 0) AS "costo_articulo",
                COALESCE(T0."LastPurPrc", 0) AS "ultimo_precio_compra",
                T0."LastPurDat"      AS "ultima_fecha_compra",
                COALESCE(T0."U_NAL_CATEGORIA", '')  AS "categoria",
                COALESCE(T0."U_NAL_SUBGRUPO1", '')  AS "subgrupo1",
                COALESCE(T0."U_NAL_SUBGRUPO2", '')  AS "subgrupo2",
                T1."WhsCode"         AS "codigo_almacen",
                COALESCE(T2."WhsName", 'Sin Almacen') AS "nombre_almacen",
                COALESCE(T1."OnHand", 0)     AS "on_hand",
                COALESCE(T1."IsCommited", 0) AS "comprometido",
                COALESCE(T1."OnOrder", 0)    AS "on_order",
                COALESCE(T1."AvgPrice", 0)   AS "precio_promedio_almacen",
                COALESCE(T1."StockValue", 0) AS "valor_stock",
                COALESCE(T0."U_NAL_UnidPaquete", 0) AS "unid_paquete",
                COALESCE(T0."U_Nal_UN_EM_PRO", 0)   AS "unid_empaque_pro",
                (COALESCE(T1."OnHand",0) + COALESCE(T1."OnOrder",0) - COALESCE(T1."IsCommited",0)) AS "disponible",
                (COALESCE(T0."AvgPrice",0) * (COALESCE(T1."OnHand",0) + COALESCE(T1."OnOrder",0) - COALESCE(T1."IsCommited",0))) AS "costo_disponible"
            FROM "NE042025".OITM T0
            INNER JOIN "NE042025".OITW T1 ON T0."ItemCode" = T1."ItemCode"
            INNER JOIN "NE042025".OWHS T2 ON T1."WhsCode" = T2."WhsCode"
            INNER JOIN "NE042025".OITB T3 ON T0."ItmsGrpCod" = T3."ItmsGrpCod"
        """

        print("📦 Consultando inventario desde SAP (todos los almacenes)...")
        df_inv = pd.read_sql(query_inventario, conexion_sap)
        conexion_sap.close()
        print(f"📊 Obtenidas {len(df_inv)} filas de inventario")

        # Refresco total (snapshot): replace borra y recrea la tabla
        df_inv.to_sql("inventario_articulos", pg_engine, schema="sap_raw",
                      if_exists="replace", index=False)

        with pg_engine.begin() as c:
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_inv_art ON sap_raw.inventario_articulos (codigo_articulo)"))
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_inv_alm ON sap_raw.inventario_articulos (nombre_almacen)"))
            c.execute(text("CREATE INDEX IF NOT EXISTS idx_inv_lin ON sap_raw.inventario_articulos (nombre_linea)"))

        print(f"✅ Inventario sincronizado: {len(df_inv)} filas (snapshot completo, sin exclusiones)")
        return True
    except Exception as e:
        print(f"❌ Error sincronizando inventario: {e}")
        import traceback
        traceback.print_exc()
        return False

# ============================================================
# 🆕 CARGA DE INVENTARIO (caché 1 hora)
# ============================================================
@st.cache_data(ttl=3600, show_spinner="Cargando inventario...")
def cargar_inventario_articulos():
    """Lee el snapshot completo de inventario desde PostgreSQL."""
    try:
        return conn.query("SELECT * FROM sap_raw.inventario_articulos")
    except Exception as e:
        st.error(f"Error cargando inventario: {e}")
        return pd.DataFrame()

# ============================================================
# 🎁 BONIFICACIONES: mapeo serie → almacén (LEGADO, se conserva por compatibilidad)
# ============================================================
MAPEO_SERIES_BONO = {
    **{k: "NORTE128" for k in ['128E', 'NCNT128.', 'ND-NT128', 'RC-NT128', 'NPNT128', '128J', '128F']},
    **{k: "PUNTO 134" for k in ['134E', '134F', 'NCAU134', 'NDFAU134', 'NPAU134', 'RC-AU134', '134J']},
    **{k: "PUNTO170" for k in ['170E', '170F', '170J', 'NDFP170', 'NCPU170.', 'NPPU170', 'RC-PU170']},
    **{k: "7 DE AGOSTO" for k in ['7AGE', 'NC7AGOS.', 'NP7AGOS', 'RC-7AGOS', 'NDF7AGOS', '7AGJ', '7AGF']},
    **{k: "AVENIDA19" for k in ['A19E', 'A19F', 'NCAVE19.', 'RC-AVE19', 'A19J', 'NDFAV19', 'NPAVE19']},
    **{k: "ARMENIA" for k in ['ARME', 'ARMJ', 'NCARMEN.', 'NDFARMEN', 'NPARMEN', 'RC-ARMEN', 'ND-ARMEN', 'ARMF']},
    **{k: "CHIA" for k in ['CHIE', 'CHIF', 'CHIJ', 'NCCHIA.', 'ND-CHIA', 'NPCHIA', 'RC-CHIA', 'NDFCHIA']},
    **{k: "EJECUTIVOS COMERCIALES" for k in ['COME', 'COMJ', 'NCCOMER.', 'ND-COMER', 'NDFCOMER', 'NPCOMER', 'RC-COMER', 'COMF']},
    **{k: "CENTRO 1" for k in ['CT1E', 'NCCENT1.', 'ND-CENT1', 'NDFCENT1', 'RC-CENT1', 'CT1J', 'NPCENT1', 'CT1F']},
    **{k: "CENTRO 3" for k in ['CT3E', 'CT3F', 'NCCENT3.', 'NPCENT3', 'RC-CENT3', 'CT3J']},
    **{k: "CENTRO 5" for k in ['CT5E', 'CT5F', 'CT5J', 'NPCENT5', 'RC-CENT5', 'NDFCENT5']},
    **{k: "CENTRO 6" for k in ['CT6E', 'CT6F', 'CT6J', 'NCCENT6.', 'NPCENT6', 'RC-CENT6', 'NDFCENT6']},
    **{k: "VILLAVICENCIO" for k in ['VILE', 'VILF', 'VILJ', 'NCVILLA.', 'NPVILLA', 'RC-VILLA', 'ND-VILLA']},
    **{k: "BODEGA INGENIERIA" for k in ['INGE', 'INGF', 'NCINGEN.', 'ND-INGEN', 'NPINGEN', 'FactClie', 'RC-INGEN', 'NDFINGEN']},
    **{k: "GIRARDOT" for k in ['GIRE', 'GIRJ', 'GIRF', 'NPGIRAR', 'NCGIRAR']},
}

# ============================================================
# 🎁 BONIFICACIONES: mapas literales del modelo Power BI
# ============================================================
INGE_SERIES = {'INGE', 'NDFINGEN', 'INGF', 'NCINGEN.', 'ND-INGEN', 'NPINGEN', 'FactClie', 'RC-INGEN'}

MAP_SERIE_FACTURA = {
    **{k: "NORTE128" for k in ['128E', 'NCNT128.', 'ND-NT128', 'RC-NT128', 'NPNT128', '128J', '128F']},
    **{k: "PUNTO 134" for k in ['134E', '134F', 'NCAU134', 'NDFAU134', 'NPAU134', 'RC-AU134', '134J']},
    **{k: "PUNTO 170" for k in ['170E', '170F', '170J', 'NDFP170', 'NCPU170.', 'NPPU170', 'RC-PU170']},
    **{k: "7 DE AGOSTO" for k in ['7AGE', 'NC7AGOS.', 'NP7AGOS', 'RC-7AGOS', 'NDF7AGOS', '7AGJ', '7AGF']},
    **{k: "AVENIDA 19" for k in ['A19E', 'A19F', 'NCAVE19.', 'RC-AVE19', 'A19J', 'NDFAV19', 'NPAVE19']},
    **{k: "ARMENIA" for k in ['ARME', 'ARMJ', 'NCARMEN.', 'NDFARMEN', 'NPARMEN', 'RC-ARMEN', 'ND-ARMEN', 'ARMF']},
    **{k: "CHIA" for k in ['CHIE', 'CHIF', 'CHIJ', 'NCCHIA.', 'ND-CHIA', 'NPCHIA', 'RC-CHIA', 'NDFCHIA']},
    **{k: "EJECUTIVOS COMERCIALES" for k in ['COME', 'COMJ', 'NCCOMER.', 'ND-COMER', 'NDFCOMER', 'NPCOMER', 'RC-COMER', 'COMF']},
    **{k: "CENTRO 1" for k in ['CT1E', 'NCCENT1.', 'ND-CENT1', 'NDFCENT1', 'RC-CENT1', 'CT1J', 'NPCENT1', 'CT1F']},
    **{k: "CENTRO 3" for k in ['CT3E', 'CT3F', 'NCCENT3.', 'NPCENT3', 'RC-CENT3', 'CT3J']},
    **{k: "CENTRO 5" for k in ['CT5E', 'CT5F', 'NCCENT5.', 'NPCENT5', 'RC-CENT5', 'NDFCENT5', 'CT5J']},
    **{k: "CENTRO 6" for k in ['CT6E', 'CT6F', 'CT6J', 'NCCENT6.', 'NPCENT6', 'RC-CENT6', 'NDFCENT6']},
    **{k: "VILLAVICENCIO" for k in ['VILE', 'VILF', 'VILJ', 'NCVILLA.', 'NPVILLA', 'RC-VILLA', 'ND-VILLA']},
    **{k: "GIRARDOT" for k in ['GIRE', 'GIRJ', 'GIRF', 'NPGIRAR', 'NCGIRAR']},
}

MAP_SERIE_PAGO = {
    **{k: "NORTE128" for k in ['128E', 'NCNT128.', 'ND-NT128', 'RC-NT128']},
    **{k: "PUNTO 134" for k in ['134E', '134F', 'NCAU134', 'NDFAU134', 'NPAU134', 'RC-AU134', '134J']},
    **{k: "PUNTO 170" for k in ['170E', 'NDFP170', 'NCPU170.', 'NPPU170', 'RC-PU170']},
    **{k: "7 DE AGOSTO" for k in ['7AGE', 'NC7AGOS.', 'NP7AGOS', 'RC-7AGOS']},
    **{k: "AVENIDA 19" for k in ['A19E', 'NCAVE19.', 'RC-AVE19']},
    **{k: "ARMENIA" for k in ['ARME', 'ARMJ', 'NCARMEN.', 'NDFARMEN', 'NPARMEN', 'RC-ARMEN']},
    **{k: "CHIA" for k in ['CHIE', 'CHIF', 'CHIJ', 'NCCHIA.', 'ND-CHIA', 'NPCHIA', 'RC-CHIA']},
    **{k: "EJECUTIVOS COMERCIALES" for k in ['COME', 'NCCOMER.', 'ND-COMER', 'NDFCOMER', 'NPCOMER', 'RC-COMER']},
    **{k: "CENTRO 1" for k in ['CT1E', 'NCCENT1.', 'ND-CENT1', 'NDFCENT1', 'RC-CENT1']},
    **{k: "CENTRO 3" for k in ['CT3E', 'NCCENT3.', 'NPCENT3', 'RC-CENT3']},
    **{k: "CENTRO 5" for k in ['CT5E', 'CT5F', 'NPCENT5', 'RC-CENT5', 'NDFCENT5']},
    **{k: "CENTRO 6" for k in ['CT6E', 'CT6J', 'NCCENT6.', 'NPCENT6', 'RC-CENT6', 'NDFCENT6']},
    **{k: "VILLAVICENCIO" for k in ['VILE', 'VILF', 'VILJ', 'NCVILLA.', 'NPVILLA', 'RC-VILLA', 'ND-VILLA']},
    **{k: "GIRARDOT" for k in ['GIRE', 'GIRJ', 'GIRF', 'NPGIRAR', 'NCGIRAR']},
}
SHORT2FULL = {
    "ALM128": "NORTE128", "ALM134": "PUNTO 134", "ALM170": "PUNTO170",
    "7AGOS": "7 DE AGOSTO", "AV19": "AVENIDA 19", "ARME": "ARMENIA",
    "CHIA": "CHIA", "EJECOM": "EJECUTIVOS COMERCIALES",
    "Q1": "CENTRO 1", "Q3": "CENTRO 3", "Q5": "CENTRO 5", "Q6": "CENTRO 6",
    "VILL": "VILLAVICENCIO",
    "GIRAR": "GIRARDOT",
}
META_BONO_PLENO = 2_580_000_000
META_BONO_PARCIAL = 2_190_000_000
FECHA_MIN_FACTURAS = "2025-04-01"


# ============================================================
# 🎁 CARGA DE PAGOS DE BONIFICACIONES (réplica DAX 1-9, metas HISTÓRICAS)
# ============================================================
@st.cache_data(ttl=3600, show_spinner="Cargando pagos de bonificaciones...")
def cargar_bonos_pagos():
    try:
        df = conn.query("SELECT * FROM sap_raw.bonos_pagos")
        if df.empty:
            return df

        df["fecha_pago"] = pd.to_datetime(df["fecha_pago"], errors="coerce")
        df["fecha_aplicacion"] = pd.to_datetime(df["fecha_aplicacion"], errors="coerce")
        df["fecha_factura"] = pd.to_datetime(df["fecha_factura"], errors="coerce")
        for c in ["total_pagado", "total_factura_original", "monto_aplicado"]:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)

        serie_fact = df["nombre_serie_factura"].map(MAP_SERIE_FACTURA).fillna("OTRO")
        en_tabla_facturas = (
            df["fecha_factura"] >= pd.Timestamp(FECHA_MIN_FACTURAS)
        ) & (~df["nombre_serie_factura"].isin(INGE_SERIES))
        df["almacen_factura"] = np.where(en_tabla_facturas, serie_fact, "Sin Almacén Encontrado")

        df["factura_coincide"] = df["nombre_serie_pago"].map(MAP_SERIE_PAGO).fillna("OTRO")
        df["nombre_almacen"] = np.where(
            df["almacen_factura"] != "Sin Almacén Encontrado",
            df["almacen_factura"],
            df["factura_coincide"],
        )

        # % Bono histórico por mes-almacén (Opción A: metas del período vigente)
        lookup_pct = pct_bono_por_mes_almacen().rename(
            columns={"nombre_almacen": "almacen_key"}
        )[["anio", "mes", "almacen_key", "pct_bono"]]
        df["_anio_f"] = df["fecha_factura"].dt.year
        df["_mes_f"] = df["fecha_factura"].dt.month
        df = df.merge(lookup_pct, left_on=["_anio_f", "_mes_f", "almacen_factura"],
                      right_on=["anio", "mes", "almacen_key"], how="left")
        df["pct_bono"] = df["pct_bono"].fillna(0.0)
        df.drop(columns=["anio", "mes", "almacen_key", "_anio_f", "_mes_f"], inplace=True, errors="ignore")

        mismo_mes = df["fecha_pago"].dt.to_period("M") == df["fecha_aplicacion"].dt.to_period("M")
        df["monto_validado"] = np.where(mismo_mes, df["monto_aplicado"], np.nan)
        df["valor_base"] = (df["monto_validado"] / 1.19) * 0.975
        df["dias_pago"] = (df["fecha_pago"] - df["fecha_factura"]).dt.days
        tasa = np.select(
            [df["dias_pago"] > 71, df["dias_pago"] >= 61, df["dias_pago"] >= 46,
             df["dias_pago"] >= 31, df["dias_pago"] >= 6],
            [0.0, 0.0015, 0.003, 0.004, 0.006], default=0.008)
        df["tasa"] = tasa
        df["liq_sin_bono"] = df["valor_base"] * tasa
        df["liquidacion_ok"] = df["valor_base"] * tasa * df["pct_bono"]
        df["mes_aplicacion"] = df["fecha_aplicacion"].dt.to_period("M").astype(str)
        return df
    except Exception as e:
        st.error(f"Error cargando pagos de bonificaciones: {e}")
        return pd.DataFrame()


# DAX 3 de la tabla Anticipos
MAP_SERIE_ANTICIPOS = {
    **{k: "NORTE128" for k in ['128E', 'NCNT128.', 'ND-NT128', 'RC-NT128']},
    **{k: "PUNTO 134" for k in ['134E', '134F', 'NCAU134', 'NDFAU134', 'NPAU134', 'RC-AU134']},
    **{k: "PUNTO 170" for k in ['170E', 'NDFP170', 'NCPU170.', 'NPPU170', 'RC-PU170']},
    **{k: "7 DE AGOSTO" for k in ['7AGE', 'NC7AGOS.', 'NP7AGOS', 'RC-7AGOS']},
    **{k: "AVENIDA 19" for k in ['A19E', 'NCAVE19.', 'RC-AVE19']},
    **{k: "ARMENIA" for k in ['ARME', 'ARMJ', 'NCARMEN.', 'NDFARMEN', 'NPARMEN', 'RC-ARMEN']},
    **{k: "CHIA" for k in ['CHIE', 'CHIF', 'CHIJ', 'NCCHIA.', 'ND-CHIA', 'NPCHIA', 'RC-CHIA']},
    **{k: "EJECUTIVOS COMERCIALES" for k in ['COME', 'NCCOMER.', 'ND-COMER', 'NDFCOMER', 'NPCOMER', 'RC-COMER']},
    **{k: "CENTRO 1" for k in ['CT1E', 'NCCENT1.', 'ND-CENT1', 'NDFCENT1', 'RC-CENT1']},
    **{k: "CENTRO 3" for k in ['CT3E', 'NCCENT3.', 'NPCENT3', 'RC-CENT3']},
    **{k: "CENTRO 5" for k in ['CT5E', 'NCCENT5.', 'RC-CENT5']},
    **{k: "CENTRO 6" for k in ['CT6E', 'CT6J', 'NCCENT6.', 'NPCENT6', 'RC-CENT6']},
    **{k: "BODEGA INGENIERIA" for k in ['INGE', 'INGF', 'NCINGEN.', 'ND-INGEN', 'NPINGEN', 'FactClie', 'RC-INGEN']},
    **{k: "VILLAVICENCIO" for k in ['VILE', 'VILF', 'VILJ', 'NCVILLA.', 'NPVILLA', 'RC-VILLA']},
    **{k: "GIRARDOT" for k in ['GIRE', 'GIRJ', 'GIRF', 'NPGIRAR', 'NCGIRAR']},
}

# ============================================================
# 🚩 DETECCIÓN DE PAGOS EN CONCILIACIÓN CONSOLIDADA
# Regla: suma de montos aplicados por recibo > total del recibo + tolerancia.
# Ocurre cuando un recibo participa en una conciliación interna con N pagos
# y M facturas (cada pago "ve" todas las facturas del pool).
# SOLO LECTURA: no altera ningún cálculo existente del bono.
# ============================================================
@st.cache_data(ttl=3600, show_spinner="Detectando pagos consolidados...")
def cargar_pagos_consolidados(tolerancia: float = 100.0):
    q = """
        WITH g AS (
            SELECT
                pago_nro,
                MIN(fecha_recibo_pago)               AS fecha_recibo,
                MIN(nombre_serie_pago)               AS serie,
                MIN(codigo_cliente)                  AS codigo_cliente,
                MIN(nombre_cliente)                  AS nombre_cliente,
                MAX(total_pago_original)             AS pr,
                SUM(monto_aplicado)                  AS vr_aplicado,
                COUNT(*)                             AS n_aplicaciones,
                COUNT(DISTINCT nro_factura_aplicada) AS n_facturas
            FROM sap_raw.bonos_anticipos
            GROUP BY pago_nro
        )
        SELECT
            pago_nro, fecha_recibo, serie, codigo_cliente, nombre_cliente,
            pr, vr_aplicado, n_aplicaciones, n_facturas,
            (vr_aplicado - pr) AS diferencia
        FROM g
        WHERE (vr_aplicado - pr) > :tol
        ORDER BY diferencia DESC
    """
    df = conn.query(q, params={"tol": tolerancia})
    if not df.empty:
        df["fecha_recibo"] = pd.to_datetime(df["fecha_recibo"], errors="coerce")
        df["nombre_almacen"] = df["serie"].map(MAP_SERIE_ANTICIPOS).fillna("OTRO")
    return df

@st.cache_data(ttl=3600, show_spinner="Cargando anticipos...")
def cargar_bonos_anticipos():
    try:
        df = conn.query("SELECT * FROM sap_raw.bonos_anticipos")
        if df.empty:
            return df
            
        for c in ["fecha_recibo_pago", "fecha_aplicacion", "fecha_factura"]:
            df[c] = pd.to_datetime(df[c], errors="coerce")
        for c in ["total_pago_original", "monto_aplicado", "saldo_a_cuenta"]:
            df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)
            
        df["nombre_almacen"] = df["nombre_serie_pago"].map(MAP_SERIE_ANTICIPOS).fillna("OTRO")
        
        distinto_mes = (
            (df["fecha_recibo_pago"].dt.to_period("M") != df["fecha_aplicacion"].dt.to_period("M"))
            | df["fecha_aplicacion"].isna()
        )
        factura_posterior = df["fecha_factura"].isna() | (df["fecha_factura"] > df["fecha_recibo_pago"])
        df["monto_validado"] = np.where(distinto_mes & factura_posterior, df["monto_aplicado"], 0.0)
        df["monto_final"] = np.where(df["monto_validado"] == 0, df["saldo_a_cuenta"], df["monto_validado"])
        df["valor_base"] = (df["monto_final"] / 1.19) * 0.975
        
        serie_fact = df["nombre_serie_factura"].map(MAP_SERIE_FACTURA).fillna("OTRO")
        en_tabla = (
            df["fecha_factura"].notna()
            & (~df["nombre_serie_factura"].isin(INGE_SERIES))
            & (df["fecha_factura"] >= pd.Timestamp(FECHA_MIN_FACTURAS))
        )
        df["almacen_factura"] = np.where(en_tabla, serie_fact, "Sin Almacén Encontrado")
        df["_anio_f"] = df["fecha_factura"].dt.year
        df["_mes_f"] = df["fecha_factura"].dt.month
        
        lookup = pct_bono_por_mes_almacen().rename(
            columns={"nombre_almacen": "almacen_key"}
        )[["anio", "mes", "almacen_key", "pct_bono"]]
        df = df.merge(lookup, left_on=["_anio_f", "_mes_f", "almacen_factura"],
                      right_on=["anio", "mes", "almacen_key"], how="left")
        df["pct_bono"] = df["pct_bono"].fillna(0.0)
        df.drop(columns=["anio", "mes", "almacen_key", "_anio_f", "_mes_f"], inplace=True, errors="ignore")

        # ==========================================
        # 🆕 AQUÍ VA EL BLOQUE QUE ME PREGUNTAS
        # ==========================================
        # ---- 🆕 Pagos a cuenta / concepto / pedido (ORCT) ----
        if "pago_a_cuenta" in df.columns:
            df["pago_a_cuenta"] = (df["pago_a_cuenta"].astype(str).str.strip().str.upper()
                                   .replace({"": "N", "NONE": "N", "NAN": "N"}).fillna("N"))
        else:
            df["pago_a_cuenta"] = "N"
            
        df["concepto_anticipo"] = (df["concepto_anticipo"].fillna("").astype(str).str.strip()
                                   if "concepto_anticipo" in df.columns else pd.Series("", index=df.index))
        df["pedido_abierto"] = (df["pedido_abierto"].fillna("").astype(str).str.strip()
                                if "pedido_abierto" in df.columns else pd.Series("", index=df.index))
        
        # ---- Normalización del concepto: el UDF de SAP tipo lista guarda el
        # CÓDIGO ('1' = Pago Cartera, '2' = Anticipo), no el texto. Aceptamos ambos.
        _CON_CODIGO = {"1": "PAGO A CARTERA", "2": "ANTICIPO"}
        _conc = (df["concepto_anticipo"].astype(str).str.strip().str.upper()
                 .replace(_CON_CODIGO))
        df["es_anticipo"] = _conc.str.contains("ANTICIPO", na=False)
        df["es_cartera"] = _conc.str.contains("CARTERA", na=False) & ~df["es_anticipo"]
        # Etiqueta legible para las tablas (conserva el original si es otro valor)
        df["concepto_anticipo"] = np.where(
            _conc.str.contains("ANTICIPO", na=False), "Anticipo",
            np.where(_conc.str.contains("CARTERA", na=False), "Pago a Cartera",
                     df["concepto_anticipo"].fillna("")))

        # ---- Switch INDEPENDIENTE de anticipos mismo-mes (períodos propios) ----
        switch = {}
        for m in df["fecha_recibo_pago"].dt.to_period("M").unique():
            switch[m] = resolver_switch_anticipo(m.start_time.date())

        df["_mes_rec"] = df["fecha_recibo_pago"].dt.to_period("M")
        df["switch_mismo_mes"] = df["_mes_rec"].map(switch).fillna(False)

        # ---- % bono del mes del recibo (base de la estimación) ----
        lk = pct_bono_por_mes_almacen().rename(columns={"nombre_almacen": "almacen_key"})[
            ["anio", "mes", "almacen_key", "pct_bono"]]
        df["_anio_r"] = df["fecha_recibo_pago"].dt.year
        df["_mes_r"] = df["fecha_recibo_pago"].dt.month
        df = df.merge(lk, left_on=["_anio_r", "_mes_r", "nombre_almacen"],
                      right_on=["anio", "mes", "almacen_key"], how="left", suffixes=("", "_rec"))
        df["pct_bono_mes_recibo"] = df["pct_bono_rec"].fillna(0.0)

        # ---- Estados mutuamente excluyentes (anti doble conteo) ----
        aplicada = df["monto_validado"] > 0
        sin_saldo = df["monto_final"] <= 0
        marcada = (df["pago_a_cuenta"] == "Y") & df["es_anticipo"]
        
        df["liq_aplicada"] = np.where(aplicada, df["valor_base"] * 0.008 * df["pct_bono"], 0.0)
        df["liq_estimada"] = np.where((~aplicada) & (~sin_saldo) & marcada & df["switch_mismo_mes"],
                                      df["valor_base"] * 0.008 * df["pct_bono_mes_recibo"], 0.0)
                                      
        # Defensa profunda: un recibo aplicado jamás conserva estimación
        df.loc[aplicada, "liq_estimada"] = 0.0
        df["liq_anticipo_total"] = df["liq_aplicada"] + df["liq_estimada"]
        
        df["estado_anticipo"] = np.select(
            [aplicada, sin_saldo, marcada & df["switch_mismo_mes"], marcada & ~df["switch_mismo_mes"]],
            ["Anticipo aplicado (mes posterior)",
             "Pago aplicado (no anticipo)",
             "Anticipo contado mismo mes (estimado)",
             "Anticipo pendiente (switch OFF)"],
            default="Pago a cuenta sin concepto anticipo (no cuenta)")
            
        df["pedido_faltante"] = marcada & (df["pedido_abierto"] == "") & (~aplicada)
        
        # ==========================================
        # 🛡️ REEMPLAZO DE LA LÍNEA FINAL
        # ==========================================
        # Antigua línea: df["liquidacion_ok"] = df["valor_base"] * 0.008 * df["pct_bono"]
        # Nueva línea (usa el total blindado para que el sistema lea la suma de aplicada + estimada):
        df["liquidacion_ok"] = df["liq_anticipo_total"]   
        
        # Si prefieres que SOLO cuente la real (ignorando la estimada del mismo mes), 
        # cambia la línea de arriba por: df["liquidacion_ok"] = df["liq_aplicada"]
        
        df = df.drop(columns=["anio", "mes", "almacen_key", "_anio_r", "_mes_r", "_mes_rec", "pct_bono_rec"], errors="ignore")
        
        return df
        
    except Exception as e:
        st.error(f"Error cargando anticipos: {e}")
        return pd.DataFrame()
    
# ============================================================
# 📥 ANTICIPOS DEL MES PRESENTE (PAGOS A CUENTA · ORCT.PayNoDoc = 'Y')
# Fuente única: se derivan de cargar_bonos_anticipos(), que ya trae
# pago_a_cuenta, concepto_anticipo, pedido_abierto y los estados liq_*.
# INFORMATIVO: no entra al Total_Bono hasta que Gerencia active el switch.
# ============================================================
@st.cache_data(ttl=3600, show_spinner="Cargando pagos a cuenta (anticipos del mes)...")
def cargar_pagos_a_cuenta():
    """Recibos de ORCT marcados 'Pago a Cuenta' (PayNoDoc = 'Y'), con estados."""
    df = cargar_bonos_anticipos()
    if df.empty or "pago_a_cuenta" not in df.columns:
        return pd.DataFrame()
    return df[df["pago_a_cuenta"] == "Y"].copy()


def resumen_pagos_a_cuenta(desde, hasta, alm_sel=None) -> dict:
    """Totales del rango para los KPIs de Detalle Bono (no toca el cálculo del bono)."""
    out = {"recibidos": 0.0, "anticipo": 0.0, "cartera": 0.0, "sin_concepto": 0.0,
           "estimado": 0.0, "liq_estimada": 0.0, "aplicado": 0.0, "filas": pd.DataFrame()}
    pac = cargar_pagos_a_cuenta()
    if pac.empty:
        return out
    f = pac[(pac["fecha_recibo_pago"].dt.date >= desde) &
            (pac["fecha_recibo_pago"].dt.date <= hasta)]
    if alm_sel:
        f = f[f["nombre_almacen"].isin(alm_sel)]
    out["filas"] = f
    out["recibidos"] = float(f["monto_final"].sum())
    out["anticipo"] = float(f.loc[f["es_anticipo"], "monto_final"].sum())
    out["cartera"] = float(f.loc[f["es_cartera"], "monto_final"].sum())
    out["sin_concepto"] = float(f.loc[~f["es_anticipo"] & ~f["es_cartera"], "monto_final"].sum())
    out["estimado"] = float(f["liq_estimada"].sum())
    out["liq_estimada"] = out["estimado"]          # alias: ambas claves quedan disponibles
    out["aplicado"] = float(f["liq_aplicada"].sum())
    return out

# ============================================================
# 🎯 VALOR BONO CONCILIADO POR ALMACÉN (fuente única)
# Misma fórmula que "Detalle Bono" ▸ "Distribución por Punto de Venta":
# Liquidación Pagos + Liquidación Anticipos - Descuento por Conciliación.
# La usan tanto "Detalle Bono" como "Conciliación Bono" para que ambos
# módulos siempre muestren el mismo Valor Bono por almacén.
# ============================================================
def calcular_distribucion_bono_almacen(desde, hasta, alm_sel=None):
    """
    Devuelve, por nombre_almacen, el Total_Bono conciliado (Primera Etapa del Bono)
    para el rango [desde, hasta], filtrando opcionalmente por alm_sel.
    Columnas: nombre_almacen, liq_pagos, liq_anticipos, descuento_liq, Total_Bono.
    """
    cols_out = ["nombre_almacen", "liq_pagos", "liq_anticipos", "descuento_liq", "Total_Bono"]

    df_pagos = cargar_bonos_pagos()
    if df_pagos.empty or "estado_comision" not in df_pagos.columns:
        return pd.DataFrame(columns=cols_out)

    pag = df_pagos[df_pagos["estado_comision"] == "Pago Aplicado en el Mes"].copy()
    pag = pag[(pag["fecha_aplicacion"].dt.date >= desde) & (pag["fecha_aplicacion"].dt.date <= hasta)]
    if alm_sel:
        pag = pag[pag["nombre_almacen"].isin(alm_sel)]
    resumen_pagos = pag.groupby("nombre_almacen", as_index=False)["liquidacion_ok"].sum()
    resumen_pagos = resumen_pagos.rename(columns={"liquidacion_ok": "liq_pagos"})

    df_ant = cargar_bonos_anticipos()
    if not df_ant.empty:
        ant = df_ant[
            (df_ant["fecha_recibo_pago"].dt.date >= desde)
            & (df_ant["fecha_recibo_pago"].dt.date <= hasta)
        ].copy()
        if alm_sel:
            ant = ant[ant["nombre_almacen"].isin(alm_sel)]
            
        # 🆕 Lógica blindada para liq_app (anticipos)
        if "liq_anticipo_total" in ant.columns:
            ant["liq_app"] = ant["liq_anticipo_total"]      # aplicada + estimada, excluyentes
        else:
            ant["liq_app"] = np.where(ant["monto_validado"] > 0,
                                      (ant["monto_validado"] / 1.19) * 0.975 * 0.008 * ant["pct_bono"], 0)
                                      
        # Agrupamos por la columna calculada/validada 'liq_app'
        resumen_anticipos = ant.groupby("nombre_almacen", as_index=False)["liq_app"].sum()
        resumen_anticipos = resumen_anticipos.rename(columns={"liq_app": "liq_anticipos"})
    else:
        resumen_anticipos = pd.DataFrame(columns=["nombre_almacen", "liq_anticipos"])

    df_cons = cargar_pagos_consolidados()
    if not df_cons.empty:
        dfc = df_cons[
            (df_cons["fecha_recibo"].dt.date >= desde)
            & (df_cons["fecha_recibo"].dt.date <= hasta)
        ].copy()
        if alm_sel:
            dfc = dfc[dfc["nombre_almacen"].isin(alm_sel)]
        dfc["descuento_liq"] = dfc["diferencia"] * 0.008
        resumen_descuentos = dfc.groupby("nombre_almacen", as_index=False)["descuento_liq"].sum()
    else:
        resumen_descuentos = pd.DataFrame(columns=["nombre_almacen", "descuento_liq"])

    resumen = pd.merge(resumen_pagos, resumen_anticipos, on="nombre_almacen", how="outer").fillna(0.0)
    resumen = pd.merge(resumen, resumen_descuentos, on="nombre_almacen", how="outer").fillna(0.0)
    resumen["Total_Bono"] = resumen["liq_pagos"] + resumen["liq_anticipos"] - resumen["descuento_liq"]
    return resumen[cols_out]

# ============================================================
# 🎛️ VARIABLES DEL BONO: bootstrap, resolver y CRUD auditado
# ============================================================
import json as _json

_ROLES_EDIT_BONO = ["admin", "gerente"]

ESCALA_RENT_DEFAULT = [
    (0.17,  False, None,  False, 1.10),
    (0.14,  False, 0.17,  True,  1.00),
    (0.13,  False, 0.14,  True,  0.80),
    (0.115, False, 0.13,  True,  0.60),
    (0.10,  False, 0.115, True,  0.50),
    (0.10,  True,  None,  False, 0.00),
    (0.095, True,  0.10,  False, -0.05),
    (0.09,  True,  0.095, False, -0.10),
    (0.085, True,  0.09,  False, -0.15),
    (0.08,  True,  0.085, False, -0.20),
    (0.075, True,  0.08,  False, -0.25),
    (0.07,  True,  0.075, False, -0.30),
    (0.065, True,  0.07,  False, -0.35),
    (0.06,  True,  0.065, False, -0.40),
    (0.055, True,  0.06,  False, -0.45),
    (0.05,  True,  0.055, False, -0.50),
    (0.045, True,  0.05,  False, -0.55),
    (0.04,  True,  0.045, False, -0.60),
    (0.035, True,  0.04,  False, -0.65),
    (0.03,  True,  0.035, False, -0.70),
    (0.025, True,  0.03,  False, -0.75),
    (0.02,  True,  0.025, False, -0.80),
    (0.015, True,  0.02,  False, -0.85),
    (0.01,  True,  0.015, False, -0.90),
    (0.005, True,  0.01,  False, -0.95),
    (0.0,   True,  0.005, False, -1.00),
    (None,  False, 0.0,   False, -1.00),
]

METAS_2025 = [
    (0,             True, 1_380_000_000, False, 0.00),
    (1_380_000_000, True, 1_955_000_000, False, 0.33),
    (1_955_000_000, True, 2_300_000_000, False, 0.67),
    (2_300_000_000, True, None,          False, 1.00),
]
METAS_2026 = [
    (0,             True, 2_190_000_000, False, 0.00),
    (2_190_000_000, True, 2_580_000_000, False, 0.67),
    (2_580_000_000, True, None,          False, 1.00),
]

SEED_PERIODOS = [
    ("2025",         "2025-01-01", "2025-12-31", 0.50, 2_300_000_000, 100_000_000, 0.06, METAS_2025),
    ("2026 Ene–Jul", "2026-01-01", "2026-07-31", 0.50, 2_580_000_000, 100_000_000, 0.06, METAS_2026),
    ("2026 Ago→",    "2026-08-01", None,          0.75, 2_580_000_000, 100_000_000, 0.06, METAS_2026),
]


@st.cache_resource(show_spinner=False)
def _pg_engine_bono():
    """Un solo engine compartido para auditoría + CRUD, con pool acotado y reciclado."""
    return create_engine(
        CADENA_CONEXION_PG,
        pool_size=5, max_overflow=5, pool_timeout=30,
        pool_pre_ping=True, pool_recycle=1800,
    )


import math

def _limpiar_para_json(obj):
    """
    Reemplaza recursivamente NaN, NaT y pd.NA por None para que json.dumps 
    genere 'null' (el único valor nulo válido para el tipo jsonb de PostgreSQL).
    """
    if isinstance(obj, dict):
        return {k: _limpiar_para_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [_limpiar_para_json(v) for v in obj]
    elif isinstance(obj, float) and math.isnan(obj):
        return None
    try:
        if pd.isna(obj):
            return None
    except (ValueError, TypeError):
        pass
    return obj

def _auditar_bono(tabla, registro_id, accion, antes, despues):
    usuario = st.session_state.get("usuario_actual", "desconocido")
    
    # 1. Limpiamos los diccionarios de valores NaN/NaT provenientes de Pandas
    antes_clean = _limpiar_para_json(antes) if antes is not None else None
    despues_clean = _limpiar_para_json(despues) if despues is not None else None
    
    with _pg_engine_bono().begin() as c:
        c.execute(text("""
            INSERT INTO app.bono_auditoria (tabla, registro_id, accion, usuario, valores_anteriores, valores_nuevos)
            VALUES (:t, :r, :a, :u, CAST(:va AS jsonb), CAST(:vn AS jsonb))
        """), {
            "t": tabla, "r": registro_id, "a": accion, "u": usuario,
            "va": _json.dumps(antes_clean, default=str) if antes_clean is not None else None,
            "vn": _json.dumps(despues_clean, default=str) if despues_clean is not None else None,
        })

def bootstrap_bono_variables():
    """
    Idempotente y seguro. Arquitectura final:
      · app.bono_periodos = ÚNICO padre, con tipo ('GENERAL'|'METAS'|'ESCALA') y ambito.
      · app.bono_periodos_metas / _escala = VISTAS filtradas por tipo.
      · Las hijas (bono_metas_ventas / bono_escala_rentabilidad) conservan su FK a
        app.bono_periodos(id): con ids únicos globales el FK es válido y no hay colisiones.
    Fases: 1) DDL  2) semilla  3) auditoría.
    NUNCA se destruye información: si encuentra el esquema viejo, lo RENOMBRA.
    """
    eng = _pg_engine_bono()

    # ============================================================
    # FASE 1: DDL (una sentencia por execute → errores localizables)
    # ============================================================
    with eng.begin() as c:
        # ---- 1.1 Padre único ----
        c.execute(text("""
            CREATE TABLE IF NOT EXISTS app.bono_periodos (
                id SERIAL PRIMARY KEY,
                nombre TEXT NOT NULL,
                fecha_inicio DATE NOT NULL,
                fecha_fin DATE,
                factor_desc_exentas NUMERIC NOT NULL DEFAULT 0.50,
                meta_adic_base NUMERIC NOT NULL DEFAULT 0,
                meta_adic_bloque NUMERIC NOT NULL DEFAULT 0,
                meta_adic_pct NUMERIC NOT NULL DEFAULT 0,
                tipo TEXT NOT NULL DEFAULT 'GENERAL',
                ambito TEXT NOT NULL DEFAULT 'ALMACEN',
                activo BOOLEAN NOT NULL DEFAULT TRUE,
                creado_por TEXT, creado_en TIMESTAMPTZ DEFAULT now(),
                actualizado_por TEXT, actualizado_en TIMESTAMPTZ
            )
        """))
        # Bases que ya existían: se agregan las columnas nuevas (idempotente)
        c.execute(text("ALTER TABLE app.bono_periodos ADD COLUMN IF NOT EXISTS tipo TEXT NOT NULL DEFAULT 'GENERAL'"))
        c.execute(text("ALTER TABLE app.bono_periodos ADD COLUMN IF NOT EXISTS ambito TEXT NOT NULL DEFAULT 'ALMACEN'"))
        c.execute(text("ALTER TABLE app.bono_periodos ADD COLUMN IF NOT EXISTS meta_ejecutivo_mensual NUMERIC NOT NULL DEFAULT 430000000"))
        c.execute(text("ALTER TABLE app.bono_periodos ADD COLUMN IF NOT EXISTS liquidar_anticipos_mismo_mes BOOLEAN NOT NULL DEFAULT FALSE"))
        # Los períodos METAS/ESCALA no usan estos campos: necesitan DEFAULT para poder insertarse
        c.execute(text("ALTER TABLE app.bono_periodos ALTER COLUMN meta_adic_base SET DEFAULT 0"))
        c.execute(text("ALTER TABLE app.bono_periodos ALTER COLUMN meta_adic_bloque SET DEFAULT 0"))
        c.execute(text("ALTER TABLE app.bono_periodos ALTER COLUMN meta_adic_pct SET DEFAULT 0"))

        # ---- 1.2 Anticipos (lista de meses cerrados) ----
        c.execute(text("""
            CREATE TABLE IF NOT EXISTS app.bono_anticipos_periodos (
                id SERIAL PRIMARY KEY,
                periodo_mes DATE NOT NULL UNIQUE,
                liquidar BOOLEAN NOT NULL DEFAULT TRUE,
                activo BOOLEAN NOT NULL DEFAULT TRUE,
                creado_por TEXT, creado_en TIMESTAMPTZ DEFAULT now(),
                actualizado_por TEXT, actualizado_en TIMESTAMPTZ
            )
        """))
        # Migración del esquema viejo (rangos fecha_inicio/fecha_fin) al nuevo (lista de meses)
        c.execute(text("""
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_schema='app' AND table_name='bono_anticipos_periodos'
                      AND column_name='fecha_inicio'
                ) THEN
                    ALTER TABLE app.bono_anticipos_periodos RENAME TO _legacy_bono_anticipos_periodos;
                    CREATE TABLE app.bono_anticipos_periodos (
                        id SERIAL PRIMARY KEY,
                        periodo_mes DATE NOT NULL UNIQUE,
                        liquidar BOOLEAN NOT NULL DEFAULT TRUE,
                        activo BOOLEAN NOT NULL DEFAULT TRUE,
                        creado_por TEXT, creado_en TIMESTAMPTZ DEFAULT now(),
                        actualizado_por TEXT, actualizado_en TIMESTAMPTZ
                    );
                END IF;
            END $$;
        """))

        # ---- 1.3 Tablas hijas ----
        c.execute(text("""
            CREATE TABLE IF NOT EXISTS app.bono_metas_ventas (
                id SERIAL PRIMARY KEY,
                periodo_id INT NOT NULL REFERENCES app.bono_periodos(id) ON DELETE CASCADE,
                orden INT NOT NULL,
                umbral_min NUMERIC, min_inclusivo BOOLEAN NOT NULL DEFAULT TRUE,
                umbral_max NUMERIC, max_inclusivo BOOLEAN NOT NULL DEFAULT FALSE,
                pct_aplica NUMERIC NOT NULL
            )
        """))
        c.execute(text("""
            CREATE TABLE IF NOT EXISTS app.bono_escala_rentabilidad (
                id SERIAL PRIMARY KEY,
                periodo_id INT NOT NULL REFERENCES app.bono_periodos(id) ON DELETE CASCADE,
                orden INT NOT NULL,
                cond_min NUMERIC, min_inclusivo BOOLEAN NOT NULL DEFAULT FALSE,
                cond_max NUMERIC, max_inclusivo BOOLEAN NOT NULL DEFAULT FALSE,
                pct_bono NUMERIC NOT NULL
            )
        """))
        c.execute(text("CREATE INDEX IF NOT EXISTS idx_bmv_periodo ON app.bono_metas_ventas (periodo_id, orden)"))
        c.execute(text("CREATE INDEX IF NOT EXISTS idx_ber_periodo ON app.bono_escala_rentabilidad (periodo_id, orden)"))

        # ---- 1.4 Auditoría ----
        c.execute(text("""
            CREATE TABLE IF NOT EXISTS app.bono_auditoria (
                id SERIAL PRIMARY KEY,
                tabla TEXT NOT NULL,
                registro_id INT,
                accion TEXT NOT NULL,
                usuario TEXT,
                momento TIMESTAMPTZ DEFAULT now(),
                valores_anteriores JSONB,
                valores_nuevos JSONB
            )
        """))

        # ---- 1.5 Si aún existen como TABLAS (esquema viejo), se renombran: no se pierde nada ----
        c.execute(text("""
            DO $$
            DECLARE k CHAR;
            BEGIN
                SELECT c.relkind INTO k FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname='app' AND c.relname='bono_periodos_metas';
                IF k = 'r' THEN
                    ALTER TABLE app.bono_periodos_metas RENAME TO _legacy_bono_periodos_metas;
                END IF;

                SELECT c.relkind INTO k FROM pg_class c
                  JOIN pg_namespace n ON n.oid = c.relnamespace
                 WHERE n.nspname='app' AND c.relname='bono_periodos_escala';
                IF k = 'r' THEN
                    ALTER TABLE app.bono_periodos_escala RENAME TO _legacy_bono_periodos_escala;
                END IF;
            END $$;
        """))

        # ---- 1.6 VISTAS (idempotente: CREATE OR REPLACE, sin DROP) ----
        c.execute(text("""
            CREATE OR REPLACE VIEW app.bono_periodos_metas AS
            SELECT id, nombre, fecha_inicio, fecha_fin, activo, ambito,
                   creado_por, creado_en, actualizado_por, actualizado_en
            FROM app.bono_periodos
            WHERE tipo = 'METAS'
            WITH CASCADED CHECK OPTION
        """))
        c.execute(text("""
            CREATE OR REPLACE VIEW app.bono_periodos_escala AS
            SELECT id, nombre, fecha_inicio, fecha_fin, activo, ambito,
                   creado_por, creado_en, actualizado_por, actualizado_en
            FROM app.bono_periodos
            WHERE tipo = 'ESCALA'
            WITH CASCADED CHECK OPTION
        """))

    # ============================================================
    # FASE 2: SEMILLA (tablas ya confirmadas y visibles)
    # ============================================================
    creados = []
    with eng.begin() as c:
        usuario = st.session_state.get("usuario_actual", "bootstrap")

        def _nuevo(tipo, ambito, nombre, fi, ff, fac=0.50, base=0, bloq=0, pct=0):
            return c.execute(text("""
                INSERT INTO app.bono_periodos
                    (nombre, fecha_inicio, fecha_fin, factor_desc_exentas,
                     meta_adic_base, meta_adic_bloque, meta_adic_pct,
                     tipo, ambito, creado_por)
                VALUES (:nom, CAST(:fi AS date), CAST(:ff AS date), :fac, :base, :bloq, :pct,
                        :tipo, :amb, :u)
                RETURNING id
            """), {"nom": nombre, "fi": fi, "ff": ff, "fac": fac, "base": base,
                   "bloq": bloq, "pct": pct, "tipo": tipo, "amb": ambito, "u": usuario}).scalar()

        def _metas(pid, metas):
            for i, (mn, mi, mx, mxi, p) in enumerate(metas, 1):
                c.execute(text("""
                    INSERT INTO app.bono_metas_ventas
                        (periodo_id, orden, umbral_min, min_inclusivo, umbral_max, max_inclusivo, pct_aplica)
                    VALUES (:p, :o, :mn, :mi, :mx, :mxi, :pct)
                """), {"p": pid, "o": i, "mn": mn, "mi": mi, "mx": mx, "mxi": mxi, "pct": p})

        def _escala(pid, escala):
            for i, (cmn, cmi, cmx, cxi, pb) in enumerate(escala, 1):
                c.execute(text("""
                    INSERT INTO app.bono_escala_rentabilidad
                        (periodo_id, orden, cond_min, min_inclusivo, cond_max, max_inclusivo, pct_bono)
                    VALUES (:p, :o, :cmn, :cmi, :cmx, :cxi, :pb)
                """), {"p": pid, "o": i, "cmn": cmn, "cmi": cmi, "cmx": cmx, "cxi": cxi, "pb": pb})

        def _vacio(tipo, ambito=None):
            if ambito is None:
                n = c.execute(text("SELECT COUNT(*) FROM app.bono_periodos WHERE tipo=:t"),
                              {"t": tipo}).scalar()
            else:
                n = c.execute(text("SELECT COUNT(*) FROM app.bono_periodos WHERE tipo=:t AND ambito=:a"),
                              {"t": tipo, "a": ambito}).scalar()
            return not n

        # ---- 2.1 Períodos GENERALES (parámetros compartidos) ----
        if _vacio("GENERAL"):
            for (nom, fi, ff, fac, base, bloq, pct, metas) in SEED_PERIODOS:
                pid = _nuevo("GENERAL", "ALMACEN", nom, fi, ff, fac, base, bloq, pct)
                _metas(pid, metas)
                _escala(pid, ESCALA_RENT_DEFAULT)
                creados.append((pid, {"nombre": nom, "fecha_inicio": fi, "fecha_fin": ff,
                                      "tipo": "GENERAL"}))

        # ---- 2.2 TRAMOS DE META por ámbito (2025 con umbrales de 2025) ----
        SEM_METAS = {
            "ALMACEN": [
                ("Almacenes 2025",          "2025-01-01", "2025-12-31", METAS_2025),
                ("Almacenes 2026 Ene–Jul",  "2026-01-01", "2026-07-31", METAS_2026),
                ("Almacenes 2026 Ago→",     "2026-08-01", None,         METAS_2026),
            ],
            "EJECOM": [
                ("EJECOM 2025",             "2025-01-01", "2025-12-31", METAS_EJECOM_DEFAULT),
                ("EJECOM 2026→",            "2026-01-01", None,         METAS_EJECOM_DEFAULT),
            ],
        }
        for amb, lista in SEM_METAS.items():
            if _vacio("METAS", amb):
                for nom, fi, ff, metas in lista:
                    pid = _nuevo("METAS", amb, nom, fi, ff)
                    _metas(pid, metas)
                    creados.append((pid, {"nombre": nom, "tipo": "METAS", "ambito": amb}))

        # ---- 2.3 ESCALA DE RENTABILIDAD por ámbito ----
        SEM_ESC = {
            "ALMACEN": [("Escala almacenes 2025", "2025-01-01", "2025-12-31"),
                        ("Escala almacenes 2026→", "2026-01-01", None)],
            "EJECOM":  [("Escala EJECOM 2025", "2025-01-01", "2025-12-31"),
                        ("Escala EJECOM 2026→", "2026-01-01", None)],
        }
        for amb, lista in SEM_ESC.items():
            if _vacio("ESCALA", amb):
                for nom, fi, ff in lista:
                    pid = _nuevo("ESCALA", amb, nom, fi, ff)
                    _escala(pid, ESCALA_RENT_DEFAULT)
                    creados.append((pid, {"nombre": nom, "tipo": "ESCALA", "ambito": amb}))

    # ============================================================
    # FASE 3: AUDITORÍA post-commit (best-effort)
    # ============================================================
    for pid, payload in creados:
        try:
            _auditar_bono("bono_periodos", pid, "CREATE_SEED", None, payload)
        except Exception:
            pass


@st.cache_data(ttl=300, show_spinner=False)
def _cargar_config_bono():
    per = conn.query("SELECT * FROM app.bono_periodos WHERE activo AND tipo = 'GENERAL' ORDER BY fecha_inicio")
    met = conn.query("SELECT * FROM app.bono_metas_ventas ORDER BY periodo_id, orden")
    esc = conn.query("SELECT * FROM app.bono_escala_rentabilidad ORDER BY periodo_id, orden")
    return per, met, esc


@st.cache_data(ttl=300, show_spinner=False)
def _cargar_periodos_metas():
    return conn.query("SELECT * FROM app.bono_periodos_metas WHERE activo ORDER BY fecha_inicio")


@st.cache_data(ttl=300, show_spinner=False)
def _cargar_periodos_escala():
    return conn.query("SELECT * FROM app.bono_periodos_escala WHERE activo ORDER BY fecha_inicio")


def resolver_periodo_metas(fecha, ambito="ALMACEN"):
    """Retorna (fila_período_metas, df_tramos) vigentes para la fecha en el ámbito dado."""
    if isinstance(fecha, str):
        fecha = pd.Timestamp(fecha if len(fecha) == 10 else fecha + "-01").date()
    elif isinstance(fecha, pd.Timestamp):
        fecha = fecha.date()
    per_m = _cargar_periodos_metas()
    if "ambito" in per_m.columns:
        per_m = per_m[per_m["ambito"] == ambito]
    met = conn.query("SELECT * FROM app.bono_metas_ventas ORDER BY periodo_id, orden")
    if per_m.empty:
        return None, None
    mask = _mask_vigencia(per_m, fecha)
    sel = per_m[mask]
    if sel.empty:
        return None, None
    row = sel.iloc[0]
    return row, met[met["periodo_id"] == int(row["id"])]


def resolver_periodo_escala(fecha, ambito="ALMACEN"):
    """Retorna (fila_período_escala, df_rangos) vigentes para la fecha en el ámbito dado."""
    if isinstance(fecha, str):
        fecha = pd.Timestamp(fecha if len(fecha) == 10 else fecha + "-01").date()
    elif isinstance(fecha, pd.Timestamp):
        fecha = fecha.date()
    per_e = _cargar_periodos_escala()
    if "ambito" in per_e.columns:
        per_e = per_e[per_e["ambito"] == ambito]
    esc = conn.query("SELECT * FROM app.bono_escala_rentabilidad ORDER BY periodo_id, orden")
    if per_e.empty:
        return None, None
    mask = _mask_vigencia(per_e, fecha)
    sel = per_e[mask]
    if sel.empty:
        return None, None
    row = sel.iloc[0]
    return row, esc[esc["periodo_id"] == int(row["id"])]


def crear_periodo_metas(nombre, f_ini, f_fin, usuario, ambito="ALMACEN"):
    """Crea un período de tramos de meta en el ámbito indicado (ALMACEN o EJECOM)."""
    with _pg_engine_bono().begin() as c:
        pid = c.execute(text("""
            INSERT INTO app.bono_periodos (nombre, fecha_inicio, fecha_fin, ambito, tipo, creado_por)
            VALUES (:n, CAST(:fi AS date), CAST(:ff AS date), :amb, 'METAS', :u) RETURNING id
        """), {"n": nombre, "fi": f_ini, "ff": f_fin, "amb": ambito, "u": usuario}).scalar()
    _auditar_bono("bono_periodos_metas", pid, "CREATE", None,
                  {"nombre": nombre, "fecha_inicio": str(f_ini), "fecha_fin": str(f_fin),
                   "ambito": ambito, "tipo": "METAS"})
    _cargar_periodos_metas.clear()
    return pid


def crear_periodo_escala(nombre, f_ini, f_fin, usuario, ambito="ALMACEN"):
    """Crea un período de escala de rentabilidad en el ámbito indicado."""
    with _pg_engine_bono().begin() as c:
        pid = c.execute(text("""
            INSERT INTO app.bono_periodos (nombre, fecha_inicio, fecha_fin, ambito, tipo, creado_por)
            VALUES (:n, CAST(:fi AS date), CAST(:ff AS date), :amb, 'ESCALA', :u) RETURNING id
        """), {"n": nombre, "fi": f_ini, "ff": f_fin, "amb": ambito, "u": usuario}).scalar()
    _auditar_bono("bono_periodos_escala", pid, "CREATE", None,
                  {"nombre": nombre, "fecha_inicio": str(f_ini), "fecha_fin": str(f_fin),
                   "ambito": ambito, "tipo": "ESCALA"})
    _cargar_periodos_escala.clear()
    return pid


# ============================================================
# CRUD ADICIONAL: actualizar y eliminar períodos de metas y escala
# UNA sola definición de cada función (se eliminaron las copias
# viejas sin ámbito y sin normalización de tipos, que eran las
# que Python usaba por estar definidas de últimas).
# ============================================================
def _validar_sin_solape_tabla(tabla, f_ini, f_fin, excluir_id=None, ambito=None):
    per = conn.query(f"SELECT * FROM {tabla} WHERE activo")
    if ambito is not None and "ambito" in per.columns:
        per = per[per["ambito"] == ambito]
    ini = _ts(f_ini)
    fin = _ts(f_fin) if f_fin is not None else pd.Timestamp("2262-01-01")
    if ini is pd.NaT:
        return
    for _, r in per.iterrows():
        if excluir_id is not None and int(r["id"]) == int(excluir_id):
            continue
        r_ini = _ts(r["fecha_inicio"])
        r_fin = _ts(r["fecha_fin"]) if pd.notna(r["fecha_fin"]) else pd.Timestamp("2262-01-01")
        if ini <= r_fin and r_ini <= fin:
            raise ValueError(f"Se solapa con el período '{r['nombre']}'")


def actualizar_periodo_metas(pid, campos, usuario):
    pid = int(pid)
    campos = {k: v for k, v in campos.items() if k in {"nombre", "fecha_inicio", "fecha_fin", "activo"}}
    if not campos:
        raise ValueError("No hay campos válidos para actualizar.")
    per = _cargar_periodos_metas()
    antes = per[per["id"] == pid]
    if antes.empty:
        raise ValueError("Período de tramos no encontrado")
    antes_dict = antes.iloc[0].to_dict()
    ambito = antes_dict.get("ambito", "ALMACEN") if "ambito" in antes_dict else "ALMACEN"
    f_ini = campos.get("fecha_inicio", antes_dict["fecha_inicio"])
    f_fin = campos.get("fecha_fin", antes_dict["fecha_fin"])
    _validar_sin_solape_tabla("app.bono_periodos_metas", f_ini, f_fin, excluir_id=pid, ambito=ambito)
    sets = ", ".join([f"{k} = :{k}" for k in campos])
    params = dict(campos); params["pid"] = pid; params["u"] = usuario
    with _pg_engine_bono().begin() as c:
        c.execute(text(f"UPDATE app.bono_periodos_metas SET {sets}, actualizado_por = :u, "
                       f"actualizado_en = now() WHERE id = :pid"), params)
    _auditar_bono("bono_periodos_metas", pid, "UPDATE", antes_dict, campos)
    _cargar_periodos_metas.clear()
    pct_bono_por_mes_almacen.clear()


def actualizar_periodo_escala(pid, campos, usuario):
    pid = int(pid)
    campos = {k: v for k, v in campos.items() if k in {"nombre", "fecha_inicio", "fecha_fin", "activo"}}
    if not campos:
        raise ValueError("No hay campos válidos para actualizar.")
    per = _cargar_periodos_escala()
    antes = per[per["id"] == pid]
    if antes.empty:
        raise ValueError("Período de escala no encontrado")
    antes_dict = antes.iloc[0].to_dict()
    ambito = antes_dict.get("ambito", "ALMACEN") if "ambito" in antes_dict else "ALMACEN"
    f_ini = campos.get("fecha_inicio", antes_dict["fecha_inicio"])
    f_fin = campos.get("fecha_fin", antes_dict["fecha_fin"])
    _validar_sin_solape_tabla("app.bono_periodos_escala", f_ini, f_fin, excluir_id=pid, ambito=ambito)
    sets = ", ".join([f"{k} = :{k}" for k in campos])
    params = dict(campos); params["pid"] = pid; params["u"] = usuario
    with _pg_engine_bono().begin() as c:
        c.execute(text(f"UPDATE app.bono_periodos_escala SET {sets}, actualizado_por = :u, "
                       f"actualizado_en = now() WHERE id = :pid"), params)
    _auditar_bono("bono_periodos_escala", pid, "UPDATE", antes_dict, campos)
    _cargar_periodos_escala.clear()


def eliminar_periodo_metas(pid, usuario):
    """Elimina un período de tramos y sus tramos asociados (CASCADE)."""
    pid = int(pid)
    per = _cargar_periodos_metas()
    antes = per[per["id"] == pid]
    if antes.empty:
        raise ValueError("Período de tramos no encontrado")
    antes_dict = antes.iloc[0].to_dict()
    tramos = conn.query("SELECT * FROM app.bono_metas_ventas WHERE periodo_id = :p", params={"p": pid})
    with _pg_engine_bono().begin() as c:
        c.execute(text("DELETE FROM app.bono_periodos_metas WHERE id = :pid"), {"pid": pid})
    _auditar_bono("bono_periodos_metas", pid, "DELETE",
                  {"periodo": antes_dict, "tramos": tramos.to_dict("records")}, None)
    _cargar_periodos_metas.clear()
    pct_bono_por_mes_almacen.clear()


def eliminar_periodo_escala(pid, usuario):
    """Elimina un período de escala y sus rangos asociados (CASCADE)."""
    pid = int(pid)
    per = _cargar_periodos_escala()
    antes = per[per["id"] == pid]
    if antes.empty:
        raise ValueError("Período de escala no encontrado")
    antes_dict = antes.iloc[0].to_dict()
    rangos = conn.query("SELECT * FROM app.bono_escala_rentabilidad WHERE periodo_id = :p", params={"p": pid})
    with _pg_engine_bono().begin() as c:
        c.execute(text("DELETE FROM app.bono_periodos_escala WHERE id = :pid"), {"pid": pid})
    _auditar_bono("bono_periodos_escala", pid, "DELETE",
                  {"periodo": antes_dict, "rangos": rangos.to_dict("records")}, None)
    _cargar_periodos_escala.clear()


@st.cache_data(ttl=300, show_spinner=False)
def pct_bono_por_mes_almacen():
    """% de bono por (año, mes, almacén) usando los tramos del período de METAS vigente."""
    df = conn.query("""
        SELECT EXTRACT(YEAR FROM fecha_contabilizacion)::int AS anio,
               EXTRACT(MONTH FROM fecha_contabilizacion)::int AS mes,
               nombre_almacen,
               SUM(precio_sin_iva) AS ventas_mes
        FROM sap_raw.ventas_netas
        GROUP BY 1, 2, 3
    """)
    if df.empty:
        return pd.DataFrame(columns=["anio", "mes", "nombre_almacen", "ventas_mes", "pct_bono"])
    df["nombre_almacen"] = df["nombre_almacen"].map(lambda x: SHORT2FULL.get(x, x))
    df = df.groupby(["anio", "mes", "nombre_almacen"], as_index=False)["ventas_mes"].sum()

    per_m = _cargar_periodos_metas()
    if "ambito" in per_m.columns:
        per_m = per_m[per_m["ambito"] == "ALMACEN"]
    met = conn.query("SELECT * FROM app.bono_metas_ventas ORDER BY periodo_id, orden")

    resultados = []
    for (anio, mes), grp in df.groupby(["anio", "mes"]):
        fecha = pd.Timestamp(year=int(anio), month=int(mes), day=1).date()
        sel = per_m[_mask_vigencia(per_m, fecha)]
        grp = grp.copy()
        if sel.empty:
            grp["pct_bono"] = 0.0
            resultados.append(grp)
            continue
        pid = int(sel.iloc[0]["id"])
        metas = met[met["periodo_id"] == pid].sort_values("orden")
        conds, vals = [], []
        for _, t in metas.iterrows():
            c = pd.Series(True, index=grp.index)
            if pd.notna(t["umbral_min"]):
                c &= (grp["ventas_mes"] >= t["umbral_min"]) if t["min_inclusivo"] else (grp["ventas_mes"] > t["umbral_min"])
            if pd.notna(t["umbral_max"]):
                c &= (grp["ventas_mes"] <= t["umbral_max"]) if t["max_inclusivo"] else (grp["ventas_mes"] < t["umbral_max"])
            conds.append(c)
            vals.append(float(t["pct_aplica"]))
        grp["pct_bono"] = np.select(conds, vals, default=0.0)
        resultados.append(grp)
    return pd.concat(resultados, ignore_index=True)


def _invalidar_caches_bono():
    _cargar_config_bono.clear()
    _cargar_cfg_anticipos.clear() 
    pct_bono_por_mes_almacen.clear()
    cargar_bonos_pagos.clear()
    cargar_bonos_anticipos.clear()


def resolver_periodo_bono(fecha):
    if isinstance(fecha, str):
        s = fecha if len(fecha) == 10 else fecha + "-01"
        fecha = pd.Timestamp(s).date()  # <-- CAMBIO: .date()
    elif isinstance(fecha, pd.Timestamp):
        fecha = fecha.date()  # <-- CAMBIO: .date()
    per, met, esc = _cargar_config_bono()
    if per.empty:
        return None, None, None
    mask = _mask_vigencia(per, fecha)
    sel = per[mask]
    if sel.empty:
        return None, None, None
    row = sel.iloc[0]
    pid = int(row["id"])
    return row, met[met["periodo_id"] == pid], esc[esc["periodo_id"] == pid]


#============================================================
#📥 PERÍODOS INDEPENDIENTES DE ANTICIPOS (LISTA DE MESES)
# Una fila por MES CERRADO (periodo_mes = día 1). Sin rangos:
# se agrega, se activa/desactiva y se quita de la lista.
#============================================================
@st.cache_data(ttl=300, show_spinner=False)
def _cargar_cfg_anticipos():
    try:
        return conn.query(
            "SELECT * FROM app.bono_anticipos_periodos WHERE activo ORDER BY periodo_mes DESC")
    except Exception as e:
        if "no existe la relación" in str(e) or "UndefinedTable" in str(type(e)):
            return pd.DataFrame(columns=["id", "periodo_mes", "liquidar", "activo"])
        raise e


def resolver_switch_anticipo(fecha) -> bool:
    """TRUE si el mes de `fecha` está EN LA LISTA con liquidar = TRUE."""
    cfg = _cargar_cfg_anticipos()
    if cfg is None or cfg.empty:
        return False
    if isinstance(fecha, str):
        fecha = pd.Timestamp(fecha).date()
    elif isinstance(fecha, pd.Timestamp):
        fecha = fecha.date()
    elif hasattr(fecha, "date"):
        fecha = fecha.date()
    mes_target = fecha.replace(day=1)
    for _, row in cfg.iterrows():
        row_mes = row["periodo_mes"]
        if hasattr(row_mes, "date"):
            row_mes = row_mes.date()
        elif isinstance(row_mes, pd.Timestamp):
            row_mes = row_mes.date()
        if row_mes == mes_target:
            return bool(row["liquidar"])
    return False


def crear_periodo_anticipos(periodo_mes, liquidar, usuario):
    """Agrega un mes a la lista (o lo reactiva si estaba quitado)."""
    pm = _fecha(periodo_mes)
    if pm is None:
        raise ValueError("El período (mes) es obligatorio")
    pm = pm.replace(day=1)
    with _pg_engine_bono().begin() as c:
        prev = c.execute(text(
            "SELECT id, activo FROM app.bono_anticipos_periodos WHERE periodo_mes = :pm"
        ), {"pm": pm}).mappings().first()
        if prev is not None:
            if prev["activo"]:
                raise ValueError(f"El mes {pm:%B %Y} ya está en la lista.")
            c.execute(text("""
                UPDATE app.bono_anticipos_periodos
                SET activo = TRUE, liquidar = :liq,
                    actualizado_por = :u, actualizado_en = now()
                WHERE id = :id"""),
                {"liq": bool(liquidar), "u": _py(usuario), "id": prev["id"]})
            pid, accion = prev["id"], "REACTIVAR"
        else:
            pid = c.execute(text("""
                INSERT INTO app.bono_anticipos_periodos (periodo_mes, liquidar, creado_por)
                VALUES (:pm, :liq, :u) RETURNING id"""),
                {"pm": pm, "liq": bool(liquidar), "u": _py(usuario)}).scalar()
            accion = "CREATE"
    _auditar_bono("bono_anticipos_periodos", pid, accion, None,
                  {"periodo_mes": str(pm), "liquidar": bool(liquidar)})
    _invalidar_caches_bono()
    return int(pid)


def actualizar_periodo_anticipos(pid, campos, usuario):
    """Solo permite cambiar liquidar / activo (la identidad del mes no se edita)."""
    pid = _entero(pid)
    campos = {k: _py(v) for k, v in campos.items() if k in {"liquidar", "activo"}}
    if not campos:
        raise ValueError("No hay campos para actualizar")
    cfg = _cargar_cfg_anticipos()
    antes = cfg[cfg["id"].astype(int) == pid]
    if antes.empty:
        raise ValueError("Mes no encontrado en la configuración")
    antes_dict = antes.iloc[0].to_dict()
    sets = ", ".join(f"{k} = :{k}" for k in campos)
    prm = dict(campos); prm["pid"] = pid; prm["u"] = _py(usuario)
    with _pg_engine_bono().begin() as c:
        c.execute(text(f"UPDATE app.bono_anticipos_periodos SET {sets}, "
                       f"actualizado_por = :u, actualizado_en = now() WHERE id = :pid"), prm)
    _auditar_bono("bono_anticipos_periodos", pid, "UPDATE", antes_dict, campos)
    _invalidar_caches_bono()


def eliminar_periodo_anticipos(pid, usuario):
    """Quita el mes de la lista (baja lógica: activo=FALSE, conserva auditoría)."""
    pid = _entero(pid)
    cfg = _cargar_cfg_anticipos()
    antes = cfg[cfg["id"].astype(int) == pid]
    if antes.empty:
        raise ValueError("Mes no encontrado en la configuración")
    antes_dict = antes.iloc[0].to_dict()
    with _pg_engine_bono().begin() as c:
        c.execute(text("""
            UPDATE app.bono_anticipos_periodos
            SET activo = FALSE, actualizado_por = :u, actualizado_en = now()
            WHERE id = :pid"""), {"u": _py(usuario), "pid": pid})
    _auditar_bono("bono_anticipos_periodos", pid, "DELETE", antes_dict, None)
    _invalidar_caches_bono()


def _match_intervalo(valor, df, col_min, col_min_inc, col_max, col_max_inc):
    for _, r in df.iterrows():
        ok_min = True if pd.isna(r[col_min]) else (
            valor >= r[col_min] if r[col_min_inc] else valor > r[col_min])
        ok_max = True if pd.isna(r[col_max]) else (
            valor <= r[col_max] if r[col_max_inc] else valor < r[col_max])
        if ok_min and ok_max:
            return r
    return None


def aplicar_meta_ventas(pvp, metas_df):
    r = _match_intervalo(float(pvp), metas_df, "umbral_min", "min_inclusivo", "umbral_max", "max_inclusivo")
    return float(r["pct_aplica"]) if r is not None else 0.0


def aplicar_escala_rentabilidad(rent_ratio, esc_df):
    r = _match_intervalo(float(rent_ratio), esc_df, "cond_min", "min_inclusivo", "cond_max", "max_inclusivo")
    return float(r["pct_bono"]) if r is not None else -1.0


def _validar_sin_solape(f_ini, f_fin, excluir_id=None):
    per, _, _ = _cargar_config_bono()
    ini = _ts(f_ini)
    fin = _ts(f_fin) if f_fin is not None else pd.Timestamp("2262-01-01")
    if ini is pd.NaT:
        return
    for _, r in per.iterrows():
        if excluir_id is not None and int(r["id"]) == int(excluir_id):
            continue
        r_ini = _ts(r["fecha_inicio"])
        r_fin = _ts(r["fecha_fin"]) if pd.notna(r["fecha_fin"]) else pd.Timestamp("2262-01-01")
        if ini <= r_fin and r_ini <= fin:
            raise ValueError(f"Se solapa con el período '{r['nombre']}'")


CAMPOS_PERIODO_PERMITIDOS = {
    "nombre", "fecha_inicio", "fecha_fin", "factor_desc_exentas",
    "meta_adic_base", "meta_adic_bloque", "meta_adic_pct", "activo",
    "meta_ejecutivo_mensual", "liquidar_anticipos_mismo_mes"
}


def crear_periodo(nombre, f_ini, f_fin, factor, base, bloque, pct, metas, escala, usuario):
    _validar_sin_solape(f_ini, f_fin)
    with _pg_engine_bono().begin() as c:
        pid = c.execute(text("""
            INSERT INTO app.bono_periodos
                (nombre, fecha_inicio, fecha_fin, factor_desc_exentas,
                 meta_adic_base, meta_adic_bloque, meta_adic_pct, tipo, ambito, creado_por)
            VALUES (:nom, CAST(:fi AS date), CAST(:ff AS date), :fac, :base, :bloq, :pct,
                'GENERAL', 'ALMACEN', :u)
            RETURNING id
        """), {"nom": nombre, "fi": f_ini, "ff": f_fin, "fac": factor,
               "base": base, "bloq": bloque, "pct": pct, "u": usuario}).scalar()
        for i, (mn, mi, mx, mxi, p) in enumerate(metas, 1):
            c.execute(text("""INSERT INTO app.bono_metas_ventas
                (periodo_id, orden, umbral_min, min_inclusivo, umbral_max, max_inclusivo, pct_aplica)
                VALUES (:p,:o,:mn,:mi,:mx,:mxi,:pct)"""),
                {"p": pid, "o": i, "mn": mn, "mi": mi, "mx": mx, "mxi": mxi, "pct": p})
        for i, (cmn, cmi, cmx, cxi, pb) in enumerate(escala, 1):
            c.execute(text("""INSERT INTO app.bono_escala_rentabilidad
                (periodo_id, orden, cond_min, min_inclusivo, cond_max, max_inclusivo, pct_bono)
                VALUES (:p,:o,:cmn,:cmi,:cmx,:cxi,:pb)"""),
                {"p": pid, "o": i, "cmn": cmn, "cmi": cmi, "cmx": cmx, "cxi": cxi, "pb": pb})
    _auditar_bono("bono_periodos", pid, "CREATE", None,
                  {"nombre": nombre, "fecha_inicio": f_ini, "fecha_fin": f_fin,
                   "factor_desc_exentas": factor, "meta_adic_base": base,
                   "meta_adic_bloque": bloque, "meta_adic_pct": pct})
    _invalidar_caches_bono()
    return pid


def actualizar_periodo(pid, campos: dict, usuario):
    pid = int(pid) 
    campos = {k: v for k, v in campos.items() if k in CAMPOS_PERIODO_PERMITIDOS}
    per, met, esc = _cargar_config_bono()
    antes = per[per["id"] == pid]
    if antes.empty:
        raise ValueError("Período no encontrado")
    antes_dict = antes.iloc[0].to_dict()
    f_ini = campos.get("fecha_inicio", antes_dict["fecha_inicio"])
    f_fin = campos.get("fecha_fin", antes_dict["fecha_fin"])
    _validar_sin_solape(f_ini, f_fin, excluir_id=pid)
    sets = ", ".join([f"{k} = :{k}" for k in campos])
    params = {k: v for k, v in campos.items()}
    params["pid"] = pid
    params["u"] = usuario
    with _pg_engine_bono().begin() as c:
        c.execute(text(f"UPDATE app.bono_periodos SET {sets}, actualizado_por = :u, actualizado_en = now() WHERE id = :pid"), params)
    _auditar_bono("bono_periodos", pid, "UPDATE", antes_dict, campos)
    _invalidar_caches_bono()


def reemplazar_metas(periodo_id, metas, usuario):
    periodo_id = int(periodo_id) 
    per, met, _ = _cargar_config_bono()
    antes = met[met["periodo_id"] == periodo_id].to_dict("records")
    with _pg_engine_bono().begin() as c:
        c.execute(text("DELETE FROM app.bono_metas_ventas WHERE periodo_id = :p"), {"p": periodo_id})
        for i, (mn, mi, mx, mxi, p) in enumerate(metas, 1):
            c.execute(text("""INSERT INTO app.bono_metas_ventas
                (periodo_id, orden, umbral_min, min_inclusivo, umbral_max, max_inclusivo, pct_aplica)
                VALUES (:p,:o,:mn,:mi,:mx,:mxi,:pct)"""),
                {"p": periodo_id, "o": i, "mn": mn, "mi": mi, "mx": mx, "mxi": mxi, "pct": p})
    _auditar_bono("bono_metas_ventas", periodo_id, "REPLACE", antes, metas)
    _invalidar_caches_bono()


def reemplazar_escala(periodo_id, escala, usuario):
    periodo_id = int(periodo_id)
    per, _, esc = _cargar_config_bono()
    antes = esc[esc["periodo_id"] == periodo_id].to_dict("records")
    with _pg_engine_bono().begin() as c:
        c.execute(text("DELETE FROM app.bono_escala_rentabilidad WHERE periodo_id = :p"), {"p": periodo_id})
        for i, (cmn, cmi, cmx, cxi, pb) in enumerate(escala, 1):
            c.execute(text("""INSERT INTO app.bono_escala_rentabilidad
                (periodo_id, orden, cond_min, min_inclusivo, cond_max, max_inclusivo, pct_bono)
                VALUES (:p,:o,:cmn,:cmi,:cmx,:cxi,:pb)"""),
                {"p": periodo_id, "o": i, "cmn": cmn, "cmi": cmi, "cmx": cmx, "cxi": cxi, "pb": pb})
    _auditar_bono("bono_escala_rentabilidad", periodo_id, "REPLACE", antes, escala)
    _invalidar_caches_bono()


def listar_auditoria_bono(limite=200):
    return conn.query("""
        SELECT id, momento, usuario, tabla, registro_id, accion, valores_anteriores, valores_nuevos
        FROM app.bono_auditoria ORDER BY id DESC LIMIT :n
    """, params={"n": limite})

#============================================================
#🏦 MÓDULO CONTABILIDAD: Auditoría de descuentos por exentas
#============================================================
def cargar_exentas_por_almacen(mes_periodo: str):
    """
    Calcula el descuento por exentas por almacén para un mes dado.
    mes_periodo: str formato 'YYYY-MM'
    """
    q = """
    SELECT
        nombre_almacen,
        SUM(precio_sin_iva) AS pvp_total,
        SUM(precio_sin_iva) FILTER (WHERE tax_code IN ('IVAEXE', 'IVDEXE', 'IVAIEXE')) AS total_exentas
    FROM sap_raw.ventas_netas 
    WHERE TO_CHAR(fecha_contabilizacion, 'YYYY-MM') = :mes
    GROUP BY nombre_almacen
    ORDER BY pvp_total DESC
    """
    df = conn.query(q, params={"mes": mes_periodo})
    if not df.empty:
        df["nombre_almacen"] = df["nombre_almacen"].map(lambda x: SHORT2FULL.get(x, x))
    return df

def cargar_exentas_por_comercial_ejecom(mes_periodo: str):
    """
    Calcula el descuento por exentas individualmente por comercial
    para los comerciales de EJECUTIVOS COMERCIALES (EJECOM).
    """
    q = """
    SELECT
        nombre_vendedor,
        documento_identidad,
        nombre_almacen,
        SUM(precio_sin_iva) AS pvp_total,
        SUM(precio_sin_iva) FILTER (WHERE tax_code IN ('IVAEXE', 'IVDEXE', 'IVAIEXE')) AS total_exentas
    FROM sap_raw.ventas_netas
    WHERE TO_CHAR(fecha_contabilizacion, 'YYYY-MM') = :mes
      AND nombre_almacen = 'EJECOM'
    GROUP BY nombre_vendedor, documento_identidad, nombre_almacen
    ORDER BY nombre_vendedor
    """
    df = conn.query(q, params={"mes": mes_periodo})
    return df


def guardar_decision_contabilidad(periodo_mes, tipo_registro, nombre_almacen,
                                  nombre_comercial, documento_comercial,
                                  valor_sistema, valor_corregido, decision,
                                  usuario, observacion=""):
    """UPSERT de la decisión + auditoría en la MISMA transacción:
    si algo falla, no se guarda nada (y si se guarda, queda el rastro)."""
    with _pg_engine_bono().begin() as c:
        prev = c.execute(text("""
            SELECT decision, valor_corregido, usuario_decision
            FROM app.contabilidad_decisiones_exentas
            WHERE periodo_mes = :pm AND tipo_registro = :tr
              AND nombre_almacen = :na AND nombre_comercial = :nc
        """), {"pm": periodo_mes, "tr": tipo_registro,
               "na": nombre_almacen, "nc": nombre_comercial}).fetchone()
        c.execute(text("""
            INSERT INTO app.contabilidad_decisiones_exentas
                (periodo_mes, tipo_registro, nombre_almacen, nombre_comercial,
                 documento_comercial, valor_sistema, valor_corregido, decision,
                 usuario_decision, observacion)
            VALUES (:pm, :tr, :na, :nc, :dc, :vs, :vc, :dec, :u, :obs)
            ON CONFLICT (periodo_mes, tipo_registro, nombre_almacen, nombre_comercial)
            DO UPDATE SET
                valor_corregido = EXCLUDED.valor_corregido,
                decision = EXCLUDED.decision,
                usuario_decision = EXCLUDED.usuario_decision,
                fecha_decision = now(),
                observacion = EXCLUDED.observacion
        """), {"pm": periodo_mes, "tr": tipo_registro, "na": nombre_almacen,
               "nc": nombre_comercial, "dc": documento_comercial,
               "vs": valor_sistema, "vc": valor_corregido,
               "dec": decision, "u": usuario, "obs": observacion})
        c.execute(text("""
            INSERT INTO app.bono_auditoria
                (tabla, accion, usuario, valores_anteriores, valores_nuevos)
            VALUES ('contabilidad_decisiones_exentas', :acc, :u,
                    CAST(:va AS jsonb), CAST(:vn AS jsonb))
        """), {
            "acc": "UPDATE_DECISION" if prev else "CREATE_DECISION",
            "u": usuario,
            "va": _json.dumps({"decision": prev[0], "valor_corregido": prev[1],
                               "usuario_decision": prev[2]}, default=str) if prev else None,
            "vn": _json.dumps({"periodo": periodo_mes, "tipo": tipo_registro,
                               "almacen": nombre_almacen, "comercial": nombre_comercial,
                               "decision": decision, "valor_corregido": valor_corregido,
                               "observacion": observacion}, default=str),
        })
    # 🔄 La decisión cambia el descuento por exentas → refrescar todo lo que depende de ella.
    # Se hace DESPUÉS del commit para que las nuevas consultas vean el dato ya confirmado.
    try:
        st.cache_data.clear()
    except Exception:
        pass


def obtener_decision_contabilidad(periodo_mes, nombre_almacen, nombre_comercial=""):
    """Obtiene la decisión vigente de contabilidad para un almacén/comercial."""
    q = """
        SELECT valor_corregido, decision, valor_sistema
        FROM app.contabilidad_decisiones_exentas
        WHERE periodo_mes = :pm
          AND nombre_almacen = :na
          AND nombre_comercial = :nc
        ORDER BY fecha_decision DESC
        LIMIT 1
    """
    df = conn.query(q, params={"pm": periodo_mes, "na": nombre_almacen, "nc": nombre_comercial}, ttl=0)
    if df.empty:
        return None
    row = df.iloc[0]
    if row["decision"] == "corregido" and row["valor_corregido"] is not None:
        return float(row["valor_corregido"])
    return None  # Aprobado o pendiente → usar valor calculado


def obtener_decisiones_por_periodo(periodo_mes):
    """Obtiene todas las decisiones de un período para el historial."""
    q = """
        SELECT * FROM app.contabilidad_decisiones_exentas
        WHERE periodo_mes = :pm
        ORDER BY tipo_registro, nombre_almacen, nombre_comercial, fecha_decision DESC
    """
    return conn.query(q, params={"pm": periodo_mes}, ttl=0)

def obtener_exentas_auditadas_por_almacen(mes_periodo: str):
    """{almacen: valor_exentas_auditado} con una sola consulta de decisiones (sin N+1)."""
    resultado = {}
    df_alm = cargar_exentas_por_almacen(mes_periodo)
    df_ej = cargar_exentas_por_comercial_ejecom(mes_periodo)
    df_dec = conn.query("""
        SELECT tipo_registro, nombre_almacen, nombre_comercial, valor_corregido
        FROM app.contabilidad_decisiones_exentas
        WHERE periodo_mes = :pm AND decision = 'corregido' AND valor_corregido IS NOT NULL
    """, params={"pm": mes_periodo}, ttl=0)
    dec_alm, dec_ej = {}, {}
    for _, r in df_dec.iterrows():
        if r["tipo_registro"] == "comercial":
            dec_ej[(r["nombre_almacen"], r["nombre_comercial"])] = float(r["valor_corregido"])
        else:
            dec_alm[r["nombre_almacen"]] = float(r["valor_corregido"])
    for _, row in df_alm.iterrows():
        alm = row["nombre_almacen"]
        if alm == "EJECUTIVOS COMERCIALES":
            continue
        resultado[alm] = dec_alm.get(alm, float(row["total_exentas"] or 0.0))
    total_ej = 0.0
    for _, row in df_ej.iterrows():
        clave = ("EJECUTIVOS COMERCIALES", row["nombre_vendedor"])
        total_ej += dec_ej.get(clave, float(row["total_exentas"] or 0.0))
    if not df_ej.empty:
        resultado["EJECUTIVOS COMERCIALES"] = total_ej
    return resultado

# ============================================================
# 🧑‍💼 EJECUTIVOS COMERCIALES (EJECOM): vínculo SAP ↔ RRHH
# Llave = OSLP.SlpCode (codigo_vendedor). La cédula sigue siendo la
# identidad de RRHH (inventarios / novedades / admin) y no se toca.
# ============================================================
SLP_EXCLUIDOS = (-1, 0)   # marcadores de SAP para "sin vendedor"


def bootstrap_ejecom_vinculo():
    """Idempotente. La columna slp_code ya existe; aquí se garantiza el
    candado de unicidad: un SlpCode ↔ un colaborador, impuesto por PostgreSQL."""
    with _pg_engine_bono().begin() as c:
        c.execute(text("ALTER TABLE rrhh.colaboradores ADD COLUMN IF NOT EXISTS slp_code INTEGER"))
        dup = c.execute(text("""
            SELECT slp_code, COUNT(*) AS n
            FROM rrhh.colaboradores
            WHERE slp_code IS NOT NULL
            GROUP BY slp_code HAVING COUNT(*) > 1
        """)).fetchall()
        if dup:
            codigos = ", ".join(str(r[0]) for r in dup)
            raise ValueError(
                f"Hay SlpCode repetidos en rrhh.colaboradores ({codigos}). "
                "Corrige esos duplicados antes de activar el candado de unicidad.")
        c.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_colaboradores_slp_code
            ON rrhh.colaboradores (slp_code)
            WHERE slp_code IS NOT NULL
        """))


@st.cache_data(ttl=300, show_spinner=False)
def catalogo_ejecutivos_sap():
    """Ejecutivos detectados en SAP (EJECOM) + su vínculo actual en RRHH.
    Sin filtro de fechas: nadie que haya vendido alguna vez queda por fuera.
    Excluye los marcadores vacíos (-1 / 0)."""
    df = conn.query("""
        SELECT v.codigo_vendedor                                AS slp_code,
               MIN(v.nombre_vendedor)                           AS nombre_sap,
               MAX(NULLIF(TRIM(v.documento_identidad), ''))      AS cedula_sap,
               SUM(v.precio_sin_iva) FILTER (
                   WHERE v.fecha_contabilizacion >= CURRENT_DATE - INTERVAL '12 months'
               )                                                AS pvp_12m,
               MIN(v.fecha_contabilizacion)::date                AS primera_venta,
               MAX(v.fecha_contabilizacion)::date                AS ultima_venta,
               COUNT(*)                                          AS lineas
        FROM sap_raw.ventas_netas v
        WHERE v.nombre_almacen IN ('EJECOM', 'EJECUTIVOS COMERCIALES')
          AND v.codigo_vendedor IS NOT NULL
          AND v.codigo_vendedor NOT IN (-1, 0)
        GROUP BY v.codigo_vendedor
        ORDER BY MIN(v.nombre_vendedor)
    """, ttl=0)
    if df.empty:
        return df
    df["slp_code"] = pd.to_numeric(df["slp_code"], errors="coerce")
    df = df[df["slp_code"].notna()].copy()
    df["slp_code"] = df["slp_code"].astype(int)
    df["pvp_12m"] = pd.to_numeric(df["pvp_12m"], errors="coerce").fillna(0.0)

    vinc = conn.query("""
        SELECT id, cedula, nombre, slp_code, almacen_actual, cargo_actual, activo
        FROM rrhh.colaboradores WHERE slp_code IS NOT NULL
    """, ttl=0)
    if not vinc.empty:
        vinc = vinc.copy()
        vinc["slp_code"] = pd.to_numeric(vinc["slp_code"], errors="coerce").astype("Int64")
        vinc = vinc.rename(columns={"id": "colaborador_id", "cedula": "cedula_rrhh",
                                    "nombre": "nombre_rrhh"})
        df = df.merge(vinc, on="slp_code", how="left")
    else:
        for c in ("colaborador_id", "cedula_rrhh", "nombre_rrhh",
                  "almacen_actual", "cargo_actual", "activo"):
            df[c] = None
    df["vinculado"] = df["colaborador_id"].notna()
    hoy = pd.Timestamp.today().normalize()
    df["reciente"] = df["ultima_venta"].apply(
        lambda d: bool(pd.notna(d) and (hoy - pd.Timestamp(d)).days <= 90))
    return df


@st.cache_data(ttl=300, show_spinner=False)
def mapa_ejecom_vinculos():
    """{slp_code: {colaborador_id, cedula, nombre, activo}} — lo usará Repartición."""
    df = conn.query("""
        SELECT id, cedula, nombre, slp_code, activo
        FROM rrhh.colaboradores WHERE slp_code IS NOT NULL
    """, ttl=0)
    out = {}
    for _, r in df.iterrows():
        try:
            k = int(float(r["slp_code"]))
        except (TypeError, ValueError):
            continue
        out[k] = {"colaborador_id": int(r["id"]), "cedula": str(r["cedula"]),
                  "nombre": str(r["nombre"]), "activo": bool(r["activo"])}
    return out


def _auditar_ejecom(colaborador_id, accion, antes, despues, usuario,
                    rol=None, nombre_usuario=None):
    """Auditoría en la misma tabla que usa el módulo de Colaboradores."""
    a = _json.dumps(_limpiar_para_json(antes), default=str) if antes is not None else None
    d = _json.dumps(_limpiar_para_json(despues), default=str) if despues is not None else None
    with _pg_engine_bono().begin() as c:
        c.execute(text("""
            INSERT INTO rrhh.rrhh_auditoria
                (usuario, nombre_usuario, rol, accion, tabla, registro_id, antes, despues)
            VALUES (:u, :nom, :rol, :acc, 'colaboradores', :r,
                    CAST(:a AS jsonb), CAST(:d AS jsonb))
        """), {"u": usuario, "nom": nombre_usuario or usuario, "rol": rol,
               "acc": accion, "r": int(colaborador_id), "a": a, "d": d})


def vincular_ejecom(colaborador_id, slp_code, usuario, rol=None, nombre_usuario=None):
    """Vincula un colaborador existente con un ejecutivo de SAP.
    Tres candados: el colaborador existe · el SlpCode es válido · el SlpCode no lo usa otro."""
    cid = _entero(colaborador_id)
    try:
        slp = int(float(slp_code))
    except (TypeError, ValueError):
        raise ValueError("El código SAP (SlpCode) no es válido.")
    if slp in SLP_EXCLUIDOS:
        raise ValueError("Ese código SAP es un marcador vacío, no un ejecutivo.")
    with _pg_engine_bono().begin() as c:
        col = c.execute(text("""
            SELECT id, cedula, nombre, slp_code FROM rrhh.colaboradores WHERE id = :i
        """), {"i": cid}).mappings().first()
        if col is None:
            raise ValueError("El colaborador no existe.")
        otro = c.execute(text("""
            SELECT id, nombre, cedula FROM rrhh.colaboradores
            WHERE slp_code::text = :s AND id <> :i
        """), {"s": str(slp), "i": cid}).mappings().first()
        if otro is not None:
            raise ValueError(f"El ejecutivo SAP {slp} ya está vinculado a "
                             f"{otro['nombre']} (CC {otro['cedula']}).")
        c.execute(text("UPDATE rrhh.colaboradores SET slp_code = :s WHERE id = :i"),
                  {"s": slp, "i": cid})
    _auditar_ejecom(cid, "VINCULAR_SAP", {"slp_code": col["slp_code"]},
                    {"slp_code": slp}, usuario, rol, nombre_usuario)
    catalogo_ejecutivos_sap.clear()
    mapa_ejecom_vinculos.clear()
    return slp


def desvincular_ejecom(colaborador_id, usuario, rol=None, nombre_usuario=None):
    """Quita el vínculo. El colaborador, su cédula y sus movimientos NO se tocan."""
    cid = _entero(colaborador_id)
    with _pg_engine_bono().begin() as c:
        col = c.execute(text("""
            SELECT id, nombre, slp_code FROM rrhh.colaboradores WHERE id = :i
        """), {"i": cid}).mappings().first()
        if col is None:
            raise ValueError("El colaborador no existe.")
        c.execute(text("UPDATE rrhh.colaboradores SET slp_code = NULL WHERE id = :i"),
                  {"i": cid})
    _auditar_ejecom(cid, "DESVINCULAR_SAP", {"slp_code": col["slp_code"]},
                    {"slp_code": None}, usuario, rol, nombre_usuario)
    catalogo_ejecutivos_sap.clear()
    mapa_ejecom_vinculos.clear()