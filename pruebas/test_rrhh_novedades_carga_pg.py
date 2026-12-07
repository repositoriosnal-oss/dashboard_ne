# -*- coding: utf-8 -*-
"""Integración contra PostgreSQL real (opcional). Usa insertar_novedad/auditar_con DE LA VISTA (vía ast).
ATENCIÓN: borra y recrea los esquemas rrhh/app: solo contra una base de pruebas desechable.
Uso:  PG_TEST_URL=postgresql+psycopg2://usuario:clave@localhost/base_pruebas python -m pytest pruebas/test_rrhh_novedades_carga_pg.py -q"""
import ast
import json
import os
import sys
from datetime import date

import pandas as pd
import pytest
from sqlalchemy import create_engine, text

sys.path.insert(0, ".")
URL = os.environ.get("PG_TEST_URL")
pytestmark = pytest.mark.skipif(not URL, reason="Sin PG_TEST_URL")
from src import rrhh_nov as nov  # noqa: E402
from src import rrhh_novedades_carga as cx  # noqa: E402

VISTA = os.environ.get("VISTA_NOVEDADES", "views/rrhh_novedades.py")
GRADOS = {"Falta Tipo 1": 1, "Falta Tipo 2": 2, "Falta Tipo 3": 3}


def _helpers():
    tree = ast.parse(open(VISTA, encoding="utf-8").read())
    ns = {"text": text, "json": json, "pd": pd, "nov": nov, "date": date, "math": __import__("math"),
          "usuario": "tester", "rol": "admin", "nombre_usr": "Tester",
          "COL_INFO": {1: {"nombre": "Ana", "cedula": "111111"}, 2: {"nombre": "Beto", "cedula": "222222"}}}
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in {"_limpiar_para_json", "auditar_con", "insertar_novedad"}:
            exec(compile(ast.Module([n], []), "vista", "exec"), ns)
    return ns


@pytest.fixture()
def pg():
    eng = create_engine(URL)
    with eng.begin() as c:
        c.execute(text("DROP SCHEMA IF EXISTS rrhh CASCADE; CREATE SCHEMA rrhh;"))
        c.execute(text("CREATE TABLE rrhh.colaboradores (id SERIAL PRIMARY KEY, cedula TEXT UNIQUE NOT NULL, "
                       "nombre TEXT NOT NULL, activo BOOLEAN DEFAULT TRUE)"))
        c.execute(text("INSERT INTO rrhh.colaboradores (cedula, nombre) VALUES ('111111','Ana'),('222222','Beto')"))
        c.execute(text("CREATE TABLE rrhh.tipos_falta (id SERIAL PRIMARY KEY, nombre TEXT UNIQUE NOT NULL, activo BOOLEAN DEFAULT TRUE)"))
        c.execute(text("INSERT INTO rrhh.tipos_falta (nombre) VALUES ('Falta Tipo 1'),('Falta Tipo 2'),('Falta Tipo 3')"))
        c.execute(text("""CREATE TABLE rrhh.novedades (id SERIAL PRIMARY KEY,
            colaborador_id INT NOT NULL REFERENCES rrhh.colaboradores(id),
            tipo TEXT NOT NULL CHECK (tipo IN ('FALTA','AUSENCIA','INCAPACIDAD','MEMORANDO','VACACIONES','PERMISO','PERIODO_PRUEBA')),
            tipo_falta_id INT REFERENCES rrhh.tipos_falta(id), fecha_inicio DATE NOT NULL, fecha_fin DATE NOT NULL,
            soporte TEXT, cargado_por TEXT, creado_en TIMESTAMPTZ DEFAULT now(),
            incluye_dominical BOOLEAN NOT NULL DEFAULT FALSE, observacion TEXT,
            CHECK (fecha_fin >= fecha_inicio), CHECK ((tipo = 'FALTA') = (tipo_falta_id IS NOT NULL)))"""))
        c.execute(text("""CREATE TABLE rrhh.rrhh_auditoria (id SERIAL PRIMARY KEY, tabla TEXT NOT NULL, registro_id TEXT,
            accion TEXT NOT NULL, antes JSONB, despues JSONB, usuario TEXT, fecha TIMESTAMPTZ DEFAULT now(),
            rol TEXT, nombre_usuario TEXT)"""))
    yield eng


def _validar(eng, filas):
    buf = pd.DataFrame(filas, columns=cx.COLUMNAS)
    import io
    b = io.BytesIO(); buf.to_excel(b, index=False)
    with eng.connect() as c:
        colabs = {r.cedula: {"id": r.id, "nombre": r.nombre, "activo": r.activo}
                  for r in c.execute(text("SELECT id, cedula, nombre, activo FROM rrhh.colaboradores"))}
        ex = pd.read_sql(text("SELECT colaborador_id, tipo, tipo_falta_id, fecha_inicio, fecha_fin FROM rrhh.novedades"), c)
    return cx.validar(cx.leer_excel(b.getvalue()), colabs, GRADOS, ex, hoy=date(2026, 12, 3))


def _importar(eng, regs, h, nombre="a.xlsx"):
    def resumen(con, d):
        h["auditar_con"](con, "novedades", "bulk", "IMPORT", None, d, "tester", "admin", "Tester")
    with eng.connect() as con:
        try:
            n = cx.importar(con, regs, h["insertar_novedad"], resumen, archivo=nombre)
            con.commit()
            return n
        except Exception:
            con.rollback()
            raise


FILAS = [["111111", "FALTA", "Tipo 1", "2026-10-05", None, None, None, "tarde"],
         ["111111", "FALTA", "Tipo 2", "2026-11-14", None, None, None, "ausente"],
         ["222222", "INCAPACIDAD", None, None, "2026-11-25", "2026-12-03", "SI", "reposo"]]


def test_importa_varios_meses_audita_y_reimportar_es_inofensivo(pg):
    h = _helpers()
    res, regs = _validar(pg, FILAS)
    assert len(regs) == 3, res[["Estado", "Detalle"]].to_string()
    assert _importar(pg, regs, h) == 3
    with pg.connect() as c:
        n = pd.read_sql(text("SELECT colaborador_id, tipo, tipo_falta_id, fecha_inicio, fecha_fin, incluye_dominical "
                             "FROM rrhh.novedades ORDER BY id"), c)
        au = pd.read_sql(text("SELECT accion, count(*) n FROM rrhh.rrhh_auditoria GROUP BY 1 ORDER BY 1"), c)
    assert list(n["tipo"]) == ["FALTA", "FALTA", "INCAPACIDAD"] and list(n["tipo_falta_id"].fillna(0)) == [1, 2, 0]
    assert bool(n.loc[2, "incluye_dominical"]) is True
    assert dict(zip(au.accion, au.n)) == {"CREATE": 3, "IMPORT": 1}
    # El mismo archivo otra vez: todo ya registrado, nada que importar, nada duplicado.
    res2, regs2 = _validar(pg, FILAS)
    assert list(res2["_estado"]) == ["OMITIDA"] * 3 and not regs2
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM rrhh.novedades")).scalar() == 3


def test_todo_o_nada_si_otro_usuario_registra_una_novedad_mientras_revisabas(pg):
    h = _helpers()
    res, regs = _validar(pg, FILAS)
    with pg.begin() as c:                                    # carrera: la 3ª fila ya la cargó otro usuario
        c.execute(text("INSERT INTO rrhh.novedades (colaborador_id,tipo,fecha_inicio,fecha_fin,incluye_dominical) "
                       "VALUES (2,'INCAPACIDAD','2026-11-25','2026-12-03',true)"))
    with pytest.raises(cx.ErrorFila) as ei:
        _importar(pg, regs, h)
    assert ei.value.fila == 4 and "ya fue registrada" in ei.value.mensaje_amigable()
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM rrhh.novedades")).scalar() == 1           # solo la de la carrera
        assert c.execute(text("SELECT count(*) FROM rrhh.rrhh_auditoria")).scalar() == 0      # nada de auditoría suelta


def test_tope_de_faltas_se_revalida_dentro_de_la_transaccion(pg):
    h = _helpers()
    filas = [["111111", "FALTA", "Tipo 1", f"2026-11-0{d}", None, None, None, "x"] for d in (2, 3, 4)]
    res, regs = _validar(pg, filas)
    assert len(regs) == 3
    with pg.begin() as c:                                    # otro usuario cargó una falta de noviembre
        c.execute(text("INSERT INTO rrhh.novedades (colaborador_id,tipo,tipo_falta_id,fecha_inicio,fecha_fin) "
                       "VALUES (1,'FALTA',1,'2026-11-20','2026-11-20')"))
    with pytest.raises(cx.ErrorFila, match="máx"):
        _importar(pg, regs, h)
    with pg.connect() as c:
        assert c.execute(text("SELECT count(*) FROM rrhh.novedades")).scalar() == 1
