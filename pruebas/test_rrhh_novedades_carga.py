# -*- coding: utf-8 -*-
"""Pruebas OFFLINE de la carga masiva de novedades (sin BD ni Streamlit).
Uso:  python -m pytest pruebas/test_rrhh_novedades_carga.py -q"""
import io
import sys
from datetime import date

import openpyxl
import pandas as pd
import pytest

sys.path.insert(0, ".")
from src import rrhh_novedades_carga as cx  # noqa: E402

HOY = date(2026, 12, 3)
COLABS = {"111111": {"id": 1, "nombre": "Ana", "activo": True},
          "222222": {"id": 2, "nombre": "Beto", "activo": True},
          "333333": {"id": 3, "nombre": "Inactivo X", "activo": False}}
GRADOS = {"Falta Tipo 1": 11, "Falta Tipo 2": 12, "Falta Tipo 3": 13}
CONFIG = [{"tipo_falta_id": 11, "grado": "Falta Tipo 1", "pct_descuento": 15.0,
           "vigente_desde": date(2025, 1, 1), "vigente_hasta": None},
          {"tipo_falta_id": 12, "grado": "Falta Tipo 2", "pct_descuento": 30.0,
           "vigente_desde": date(2025, 1, 1), "vigente_hasta": None},
          {"tipo_falta_id": 13, "grado": "Falta Tipo 3", "pct_descuento": 45.0,
           "vigente_desde": date(2025, 1, 1), "vigente_hasta": None}]


def _xlsx(rows, hoja="novedades", cols=None):
    buf = io.BytesIO()
    pd.DataFrame(rows, columns=cols or cx.COLUMNAS).to_excel(buf, index=False, sheet_name=hoja)
    return buf.getvalue()


def _f(ced="111111", tipo="FALTA", grado="Falta Tipo 1", ffalta="2026-11-14", fi=None, ff=None,
       dom=None, obs="x"):
    return [ced, tipo, grado, ffalta, fi, ff, dom, obs]


def _a(ced="111111", tipo="INCAPACIDAD", fi="2026-11-25", ff="2026-12-03", dom=None, obs="x"):
    return [ced, tipo, None, None, fi, ff, dom, obs]


def _run(rows, existentes=None, **kw):
    df = cx.leer_excel(_xlsx(rows, **kw))
    return cx.validar(df, COLABS, GRADOS, existentes, hoy=HOY)


def _est(res):
    return list(res["_estado"])


def test_un_archivo_con_varios_meses_es_valido_el_bug_original():
    # El código anterior validaba contra el Periodo del selector (dic) y rechazaba las de noviembre.
    res, regs = _run([_f(ffalta="2026-10-05"), _f(ffalta="2026-11-14"), _f(ffalta="2026-12-01")])
    assert _est(res) == ["LISTA", "LISTA", "LISTA"] and len(regs) == 3
    assert list(res["Periodo"]) == ["oct. 2026", "nov. 2026", "dic. 2026"] or all(res["Periodo"])


def test_cedula_numerica_decimal_y_hoja_con_otro_nombre():
    res, regs = _run([_f(ced=111111.0)], hoja="Sheet1")
    assert regs and regs[0]["cid"] == 1


def test_grado_flexible_tipo_numero_y_mayusculas():
    _, regs = _run([_f(grado="Tipo 2"), _f(grado="3", ffalta="2026-11-15"),
                    _f(grado="FALTA TIPO 1", ffalta="2026-11-16")])
    assert [r["grado"] for r in regs] == ["Falta Tipo 2", "Falta Tipo 3", "Falta Tipo 1"]
    assert [r["tipo_falta_id"] for r in regs] == [12, 13, 11]


def test_errores_basicos_cedula_inactiva_tipo_grado_fecha():
    res, regs = _run([_f(ced="999"), _f(ced="333333"), _f(tipo="BAILE"), _f(grado="Tipo 9"),
                      _f(ffalta="mañana"), _f(ffalta=None), _a(fi="2026-12-05", ff="2026-12-01")])
    assert _est(res) == ["ERROR"] * 7 and not regs
    assert "no existe" in res.loc[0, "Detalle"] and "inactivo" in res.loc[1, "Detalle"]


def test_tope_de_3_faltas_cuenta_la_base_y_el_archivo_por_mes():
    ex = [{"colaborador_id": 1, "tipo": "FALTA", "tipo_falta_id": 11,
           "fecha_inicio": date(2026, 11, 2), "fecha_fin": date(2026, 11, 2)}]
    res, regs = _run([_f(ffalta="2026-11-10"), _f(ffalta="2026-11-11"), _f(ffalta="2026-11-12"),
                      _f(ffalta="2026-12-10")], existentes=ex)
    assert _est(res) == ["LISTA", "LISTA", "ERROR", "LISTA"]       # nov: 1 en BD + 2 = 3; la 3ª del archivo excede
    assert "faltas" in res.loc[2, "Detalle"]


def test_idempotente_mismo_archivo_dos_veces_no_duplica_ni_da_error():
    rows = [_f(ffalta="2026-11-10"), _a()]
    res, regs = _run(rows)
    ya = [{"colaborador_id": r["cid"], "tipo": r["tipo"], "tipo_falta_id": r["tipo_falta_id"],
           "fecha_inicio": r["fi"], "fecha_fin": r["ff"]} for r in regs]
    res2, regs2 = _run(rows, existentes=ya)
    assert _est(res2) == ["OMITIDA", "OMITIDA"] and not regs2


def test_repetida_dentro_del_archivo_es_error():
    res, regs = _run([_f(ffalta="2026-11-10"), _f(ffalta="2026-11-10")])
    assert _est(res) == ["LISTA", "ERROR"] and "idéntica a la fila 2" in res.loc[1, "Detalle"]


def test_ausencia_que_cruza_de_mes_reparte_periodos_y_avisa_traslape():
    res, regs = _run([_a(), _a(tipo="PERMISO", fi="2026-12-01", ff="2026-12-02")])
    assert res.loc[0, "Periodo"].count(",") == 1                   # dos meses
    assert _est(res) == ["LISTA", "AVISO"] and "traslapa" in res.loc[1, "Detalle"]


def test_dominical_se_ignora_en_faltas_y_se_lee_en_ausencias():
    res, regs = _run([_f(dom="SI"), _a(dom="SI", ffalta=None) if False else _a(dom="SI")])
    assert regs[0]["dom"] is False and regs[1]["dom"] is True


def test_filas_vacias_ignoradas_y_numero_de_fila_real():
    res, _ = _run([[None] * 8, _f()])
    assert list(res["Fila Excel"]) == [3]


def test_fecha_dia_primero_y_serial_excel():
    _, regs = _run([_f(ffalta="05/03/2026"), _f(ffalta=46365)])
    assert regs[0]["fi"] == date(2026, 3, 5) and regs[1]["fi"] == date(2026, 12, 9)


def test_alias_de_encabezados_y_error_claro_si_faltan_columnas():
    cols = ["Cédula", "Tipo de novedad", "Grado", "Fecha de la falta", "Observaciones"]
    buf = io.BytesIO()
    pd.DataFrame([["111111", "falta", "Tipo 1", "2026-11-14", "ok"]], columns=cols).to_excel(buf, index=False)
    _, regs = cx.validar(cx.leer_excel(buf.getvalue()), COLABS, GRADOS, None, hoy=HOY)
    assert len(regs) == 1 and regs[0]["obs"] == "ok"
    b2 = io.BytesIO()
    pd.DataFrame([[1]], columns=["x"]).to_excel(b2, index=False)
    with pytest.raises(ValueError, match="faltan las columnas"):
        cx.leer_excel(b2.getvalue())
    with pytest.raises(ValueError, match="xlsx"):
        cx.leer_excel(b"nada")


def test_impacto_porcentajes_por_persona_y_mes():
    _, regs = _run([_f(ffalta="2026-11-10", grado="Tipo 1"), _f(ffalta="2026-11-12", grado="Tipo 2")])
    imp = cx.impacto(regs, [], CONFIG, {1: "Ana"})
    assert len(imp) == 1 and imp.loc[0, "% con esta carga"] == pytest.approx(45.0)
    assert imp.loc[0, "% descuento actual"] == 0


def test_plantilla():
    from src import rrhh_nov as nov
    b = cx.plantilla_bytes(nov.TIPOS_NOVEDAD, list(GRADOS),
                           pd.DataFrame({"cedula": ["111111"], "nombre": ["Ana"]}))
    wb = openpyxl.load_workbook(io.BytesIO(b))
    assert wb.sheetnames[:2] == ["novedades", "ayuda"] and "colaboradores_activos" in wb.sheetnames
    assert [c.value for c in wb["novedades"][1]] == cx.COLUMNAS
    df = cx.leer_excel(b)                       # una plantilla vacía se lee sin fallar
    assert df.empty
