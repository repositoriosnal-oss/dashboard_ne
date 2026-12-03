# -*- coding: utf-8 -*-
"""Prueba de INTEGRACIÓN contra PostgreSQL real (opcional).
Usa las MISMAS funciones de negocio de la vista (_crear_colaborador, _nueva_asignacion, ...), extraídas
con ast, y el módulo carga.importar(). Se omite si no hay PG_TEST_URL.
Uso:  PG_TEST_URL=postgresql+psycopg2://postgres:x@localhost/t python -m pytest pruebas/test_rrhh_carga_masiva_pg.py -q"""
import ast
import io
import os
import re
import sys
from datetime import date, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

sys.path.insert(0, ".")
URL = os.environ.get("PG_TEST_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Sin PG_TEST_URL")
from src import rrhh_carga_masiva as cm  # noqa: E402

ALMACENES = [("ALM128", "NORTE128"), ("Q6", "CENTRO 6"), ("EJECOM", "EJECUTIVOS COMERCIALES")]
CARGOS = ["Gerente Punto", "Ejecutivo Comercial", "Vendedor 1", "Cajera"]
NOMBRES = {"_pdate", "_cedula_ok", "_solape", "_vigente", "_nueva_asignacion", "_existe", "_crear_colaborador"}


def _helpers_de_la_vista():
    src = open("views/rrhh_colaboradores.py", encoding="utf-8").read()
    tree = ast.parse(src)
    ns = {"text": text, "pd": pd, "re": re, "date": date, "timedelta": timedelta}
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in NOMBRES:
            exec(compile(ast.Module([n], []), "vista", "exec"), ns)
    return ns


@pytest.fixture()
def pg():
    eng = create_engine(URL)
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA IF EXISTS rrhh CASCADE; DROP SCHEMA IF EXISTS app CASCADE;"))
        c.execute(text("CREATE SCHEMA app; CREATE SCHEMA rrhh;"))
        c.execute(text("CREATE TABLE app.almacenes (codigo TEXT PRIMARY KEY, nombre_serie TEXT UNIQUE, "
                       "nombre_whs TEXT UNIQUE, activo BOOLEAN DEFAULT TRUE)"))
        for cod, nom in ALMACENES:
            c.execute(text("INSERT INTO app.almacenes (codigo, nombre_serie) VALUES (:c,:n)"), {"c": cod, "n": nom})
        c.execute(text("""CREATE TABLE rrhh.colaboradores (
            id SERIAL PRIMARY KEY, cedula TEXT UNIQUE NOT NULL, nombre TEXT NOT NULL, slp_code INT,
            owner_code INT, usuario_portal TEXT, fecha_ingreso DATE NOT NULL, periodo_prueba_meses INT DEFAULT 2,
            activo BOOLEAN DEFAULT TRUE, almacen_actual TEXT, cargo_actual TEXT,
            en_prueba BOOLEAN NOT NULL DEFAULT FALSE, prueba_inicio DATE, prueba_fin DATE, fecha_inactividad DATE)"""))
        c.execute(text("CREATE UNIQUE INDEX uq_colaboradores_slp_code ON rrhh.colaboradores (slp_code) WHERE slp_code IS NOT NULL"))
        c.execute(text("""CREATE TABLE rrhh.asignaciones (
            id SERIAL PRIMARY KEY, colaborador_id INT NOT NULL REFERENCES rrhh.colaboradores(id),
            almacen TEXT NOT NULL REFERENCES app.almacenes(codigo), cargo TEXT NOT NULL,
            fecha_desde DATE NOT NULL, fecha_hasta DATE, CHECK (fecha_hasta IS NULL OR fecha_hasta >= fecha_desde))"""))
        c.execute(text("""ALTER TABLE rrhh.asignaciones ADD CONSTRAINT asignaciones_no_solape EXCLUDE USING gist
            (colaborador_id WITH =, daterange(fecha_desde, COALESCE(fecha_hasta, DATE '2100-12-31'), '[]') WITH &&)"""))
        c.execute(text("""CREATE TABLE rrhh.rrhh_auditoria (id SERIAL PRIMARY KEY, tabla TEXT NOT NULL, registro_id TEXT,
            accion TEXT NOT NULL, antes JSONB, despues JSONB, usuario TEXT, fecha TIMESTAMPTZ DEFAULT now(),
            rol TEXT, nombre_usuario TEXT)"""))
    yield eng


def _auditar(tabla, registro_id, accion, antes, despues, con=None, motivo=None):   # mismo SQL que src.rrhh
    import json
    con.execute(text("INSERT INTO rrhh.rrhh_auditoria (tabla, registro_id, accion, antes, despues, usuario, rol, nombre_usuario) "
                     "VALUES (:t,:r,:a,CAST(:b AS jsonb),CAST(:d AS jsonb),'u','rol','Nombre')"),
                {"t": tabla, "r": str(registro_id), "a": accion,
                 "b": json.dumps(antes) if antes is not None else None, "d": json.dumps(despues, default=str)})
    return True


CAT = pd.DataFrame({"slp_code": [10, 11], "nombre_sap": ["JUAN PEREZ", "MARIA LOPEZ"], "cedula_sap": [None, None],
                    "vinculado": [False, False], "nombre_rrhh": [None, None]})


def _excel(filas):
    buf = io.BytesIO()
    pd.DataFrame(filas, columns=cm.COLUMNAS).to_excel(buf, index=False)
    return buf.getvalue()


def _f(ced, nom, alm, car, ing="2026-12-01", pr="NO", slp=None):
    return [ced, nom, alm, car, ing, pr, None, None, slp]


def test_importa_mixto_normales_y_ejecutivos_y_queda_todo_auditado(pg):
    h = _helpers_de_la_vista()
    filas = [_f("1000001", "Ana", "ALM128", "Vendedor 1", pr="SI"),
             _f("1000002", "Beto", "Q6", "Cajera"),
             _f("1000003", None, None, None, slp=10),               # ejecutivo con SlpCode
             _f("1000004", "Dora", "EJECOM", "Ejecutivo Comercial")]  # ejecutivo sin vínculo
    df = cm.leer_excel(_excel(filas))
    res, regs = cm.validar(df, ALMACENES, CARGOS, set(), CAT, permitir_sin_vinculo=True, hoy=date(2026, 12, 3))
    assert len(regs) == 4, res[["Fila Excel", "Estado", "Detalle"]].to_string()
    with pg.connect() as con:
        n = cm.importar(con, regs, h["_crear_colaborador"], h["_nueva_asignacion"], _auditar, archivo="x.xlsx")
        con.commit()
    assert n == 4
    with pg.connect() as con:
        c = pd.read_sql(text("SELECT cedula, nombre, slp_code, almacen_actual, cargo_actual, en_prueba, prueba_fin "
                             "FROM rrhh.colaboradores ORDER BY cedula"), con)
        a = pd.read_sql(text("SELECT count(*) n, count(*) FILTER (WHERE fecha_hasta IS NULL) abiertas FROM rrhh.asignaciones"), con)
        au = pd.read_sql(text("SELECT accion, count(*) n FROM rrhh.rrhh_auditoria GROUP BY 1 ORDER BY 1"), con)
    assert list(c["cedula"]) == ["1000001", "1000002", "1000003", "1000004"]
    e = c[c.cedula == "1000003"].iloc[0]
    assert e.slp_code == 10 and e.nombre == "JUAN PEREZ" and e.almacen_actual == "EJECOM" and e.cargo_actual == "Ejecutivo Comercial"
    assert pd.isna(c[c.cedula == "1000004"].iloc[0].slp_code)
    assert bool(c[c.cedula == "1000001"].iloc[0].en_prueba) and c[c.cedula == "1000001"].iloc[0].prueba_fin == date(2027, 1, 30)
    assert a.iloc[0].n == 4 and a.iloc[0].abiertas == 4
    assert dict(zip(au.accion, au.n)) == {"CREAR": 4, "IMPORT": 1}


def test_todo_o_nada_si_falla_una_fila_se_revierte_el_lote(pg):
    h = _helpers_de_la_vista()
    df = cm.leer_excel(_excel([_f("2000001", "Uno", "ALM128", "Cajera"), _f("2000002", None, None, None, slp=11)]))
    res, regs = cm.validar(df, ALMACENES, CARGOS, set(), CAT, hoy=date(2026, 12, 3))
    assert len(regs) == 2
    # Carrera: otro usuario vincula el SlpCode 11 después de la revisión y antes de importar.
    with pg.begin() as c:
        c.execute(text("INSERT INTO rrhh.colaboradores (cedula, nombre, slp_code, fecha_ingreso) VALUES ('999','Otro',11,'2026-01-01')"))
    with pytest.raises(cm.ErrorFila) as ei:
        with pg.connect() as con:
            try:
                cm.importar(con, regs, h["_crear_colaborador"], h["_nueva_asignacion"], _auditar)
                con.commit()
            except Exception:
                con.rollback()
                raise
    assert ei.value.fila == 3 and "ya fue vinculado" in ei.value.mensaje_amigable()
    with pg.connect() as con:
        assert con.execute(text("SELECT count(*) FROM rrhh.colaboradores WHERE cedula = '2000001'")).scalar() == 0
        assert con.execute(text("SELECT count(*) FROM rrhh.rrhh_auditoria")).scalar() == 0


def test_cedula_existente_en_bd_se_detecta_en_la_revision(pg):
    with pg.begin() as c:
        c.execute(text("INSERT INTO rrhh.colaboradores (cedula, nombre, fecha_ingreso) VALUES ('3000001','Ya','2026-01-01')"))
    existentes = set(pd.read_sql(text("SELECT cedula FROM rrhh.colaboradores"), pg.connect())["cedula"])
    df = cm.leer_excel(_excel([_f("3000001", "Dup", "ALM128", "Cajera")]))
    res, regs = cm.validar(df, ALMACENES, CARGOS, existentes, CAT, hoy=date(2026, 12, 3))
    assert res.loc[0, "_estado"] == "ERROR" and not regs
