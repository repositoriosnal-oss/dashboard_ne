# -*- coding: utf-8 -*-
"""Auditoría de la sincronización SAP → PostgreSQL. NO modifica sap_raw.

Fase 1: cronometra cada query SAP real (conexión nueva por query, tolera caídas).
Fase 2: cronometra la escritura en un esquema desechable (replace vs COPY).

Uso:
  .\\env\\Scripts\\python.exe auditar_sync.py                 # ambas fases
  .\\env\\Scripts\\python.exe auditar_sync.py --solo-lectura
  .\\env\\Scripts\\python.exe auditar_sync.py --solo-escritura
  .\\env\\Scripts\\python.exe auditar_sync.py --solo-escritura --tablas ventas_netas bonos_pagos
"""
import argparse
import ast
import csv
import io
import os
import pathlib
import sys
import time
import datetime as _dt
from datetime import date as _date, timedelta as _td

import pandas as pd
import pyodbc
from sqlalchemy import create_engine, text

RAIZ = pathlib.Path(__file__).resolve().parent
os.chdir(RAIZ)
sys.path.insert(0, str(RAIZ))

PESADAS = {"query_ventas_netas", "query_bonos_pagos", "query_bonos_anticipos"}
SCHEMA_AUDIT = "sap_audit"


# ---------------------------------------------------------------- secretos
def secretos():
    import tomllib
    with open(RAIZ / ".streamlit" / "secrets.toml", "rb") as fh:
        return tomllib.load(fh)


def conectar_sap(sec):
    c = sec["sap"]
    return pyodbc.connect(
        f"DRIVER={c['driver']};SERVERNODE={c['server']};UID={c['user']};PWD={c['password']}"
    )


# ------------------------------------------- extraer las queries del archivo real
def extraer_queries(ruta):
    """Saca los literales query_* y las constantes FECHA_*/MESES_* de la función real,
    ejecutando SOLO esas asignaciones (en orden de línea). Nada más del módulo."""
    tree = ast.parse(pathlib.Path(ruta).read_text(encoding="utf-8"))
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "ejecutar_sincronizacion_desde_sap")
    nodos = []
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
            nom = n.targets[0].id
            if nom.startswith(("query_", "FECHA_", "MESES_", "_TOK_")):
                nodos.append(n)
    ns = {"_dt": _dt, "_date": _date, "_td": _td, "pd": pd}
    for n in sorted(nodos, key=lambda x: x.lineno):
        try:
            exec(compile(ast.Module([n], []), "<query>", "exec"), ns)
        except Exception as e:
            print(f"  (aviso) no se pudo evaluar {n.targets[0].id}: {e}")
    return {k: v for k, v in ns.items() if k.startswith("query_") and isinstance(v, str)}


# ---------------------------------------------------------------- fase 1
def fase_lectura(sec, queries):
    print("\n" + "=" * 78)
    print("FASE 1 · LECTURA DESDE SAP (conexión nueva por consulta)")
    print("=" * 78)
    res = []
    for nom, q in queries.items():
        con, t0, dt, filas, err = None, time.perf_counter(), None, 0, None
        try:
            con = conectar_sap(sec)
            df = pd.read_sql(q, con)
            dt = time.perf_counter() - t0
            filas = len(df)
            del df
        except Exception as e:
            dt = time.perf_counter() - t0
            err = str(e).replace("\n", " ")[:110]
        finally:
            try:
                if con is not None:
                    con.close()
            except Exception:
                pass
        marca = "PESADA" if nom in PESADAS else "      "
        if err:
            print(f"{marca} {nom:26s} FALLÓ tras {dt:7.1f}s  → {err}")
        else:
            print(f"{marca} {nom:26s} {filas:>10,} filas  {dt:7.1f}s")
        res.append({"fase": "lectura", "objeto": nom, "filas": filas,
                    "segundos": round(dt, 1), "error": err or ""})
    return res


# ---------------------------------------------------------------- fase 2
def _copy_bulk(eng, df, tabla, schema):
    buf = io.StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="\\N", quoting=csv.QUOTE_ALL)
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


def fase_escritura(sec, tablas):
    print("\n" + "=" * 78)
    print(f"FASE 2 · ESCRITURA EN POSTGRES (esquema desechable {SCHEMA_AUDIT})")
    print("=" * 78)
    eng = create_engine(sec["postgres"]["url"])
    res = []
    with eng.begin() as c:
        c.execute(text(f'DROP SCHEMA IF EXISTS {SCHEMA_AUDIT} CASCADE'))
        c.execute(text(f'CREATE SCHEMA {SCHEMA_AUDIT}'))
    try:
        for tabla in tablas:
            t0 = time.perf_counter()
            df = pd.read_sql(f'SELECT * FROM sap_raw."{tabla}"', eng)
            t_lect = time.perf_counter() - t0
            n = len(df)
            if n == 0:
                print(f"{tabla:26s} vacía, se omite")
                del df
                continue

            # método A: replace (DROP+CREATE+INSERT fila a fila) — el actual
            t0 = time.perf_counter()
            df.to_sql(tabla, eng, schema=SCHEMA_AUDIT, if_exists="replace", index=False)
            t_replace = time.perf_counter() - t0

            # método B: tabla vacía sin índices + COPY
            t0 = time.perf_counter()
            df.head(0).to_sql(tabla, eng, schema=SCHEMA_AUDIT, if_exists="replace", index=False)
            _copy_bulk(eng, df, tabla, SCHEMA_AUDIT)
            t_copy = time.perf_counter() - t0

            factor = (t_replace / t_copy) if t_copy > 0 else 0
            print(f"{tabla:26s} {n:>10,} filas | leer PG {t_lect:6.1f}s | "
                  f"replace {t_replace:7.1f}s | COPY {t_copy:6.1f}s | ×{factor:5.1f}")
            res.append({"fase": "escritura", "objeto": tabla, "filas": n,
                        "segundos": round(t_replace, 1), "segundos_copy": round(t_copy, 1),
                        "factor": round(factor, 1)})
            del df
    finally:
        with eng.begin() as c:
            c.execute(text(f'DROP SCHEMA IF EXISTS {SCHEMA_AUDIT} CASCADE'))
        print(f"(esquema {SCHEMA_AUDIT} eliminado)")
    return res


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--solo-lectura", action="store_true")
    ap.add_argument("--solo-escritura", action="store_true")
    ap.add_argument("--archivo", default="src/conexion_db.py")
    ap.add_argument("--tablas", nargs="*", default=[
        "remisiones", "colaboradores", "cotizaciones", "ordenes_venta",
        "solicitudes_compras", "solicitudes_traslados", "facturas_reserva",
        "notas_credito", "ventas_netas", "bonos_pagos", "bonos_anticipos"])
    a = ap.parse_args()

    sec = secretos()
    todo = []
    if not a.solo_escritura:
        qs = extraer_queries(a.archivo)
        print(f"Queries extraídas de {a.archivo}: {len(qs)}")
        todo += fase_lectura(sec, qs)
    if not a.solo_lectura:
        todo += fase_escritura(sec, a.tablas)

    out = RAIZ / f"auditoria_sync_{_date.today():%Y%m%d}.csv"
    pd.DataFrame(todo).to_csv(out, index=False, encoding="utf-8-sig")
    print(f"\nResumen guardado en: {out}")


if __name__ == "__main__":
    main()