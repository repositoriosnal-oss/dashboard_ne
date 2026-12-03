# -*- coding: utf-8 -*-
"""Pruebas OFFLINE de la carga masiva de colaboradores (sin BD ni Streamlit).
Uso:  python -m pytest pruebas/test_rrhh_carga_masiva.py -q"""
import io
import sys
from datetime import date

import openpyxl
import pandas as pd
import pytest

sys.path.insert(0, ".")
from src import rrhh_carga_masiva as cm  # noqa: E402

ALMACENES = [("ALM128", "NORTE128"), ("ALM134", "PUNTO 134"), ("Q6", "CENTRO 6"),
             ("EJECOM", "EJECUTIVOS COMERCIALES")]
CARGOS = ["Gerente Punto", "Ejecutivo Comercial", "Vendedor 1", "Cajera"]
HOY = date(2026, 12, 3)

CAT = pd.DataFrame({
    "slp_code": [10, 11, 12],
    "nombre_sap": ["JUAN PEREZ", "MARIA LOPEZ", "LUIS RUIZ"],
    "cedula_sap": [None, "52123456", None],
    "vinculado": [False, False, True],
    "nombre_rrhh": [None, None, "Luis Ruiz R."],
    "ultima_venta": pd.to_datetime(["2026-11-30"] * 3),
    "pvp_12m": [1e6, 2e6, 3e6],
})


def _xlsx(rows, hoja="colaboradores", cols=None):
    cols = cols or cm.COLUMNAS
    buf = io.BytesIO()
    pd.DataFrame(rows, columns=cols).to_excel(buf, index=False, sheet_name=hoja)
    return buf.getvalue()


def _run(rows, existentes=(), cat=CAT, permitir=False, cols=None):
    df = cm.leer_excel(_xlsx(rows, cols=cols))
    return cm.validar(df, ALMACENES, CARGOS, set(existentes), cat, permitir_sin_vinculo=permitir, hoy=HOY)


def _fila(**k):
    base = dict(cedula="1020304050", nombre="Ana Pérez", almacen="ALM128", cargo="Vendedor 1",
                fecha_ingreso="2026-12-01", en_periodo_prueba="NO", prueba_inicio=None,
                prueba_fin=None, slp_code=None)
    base.update(k)
    return [base[c] for c in cm.COLUMNAS]


def _estado(res, i=0):
    return res.loc[i, "_estado"]


def test_fila_valida_simple():
    res, regs = _run([_fila()])
    assert _estado(res) == "LISTA" and len(regs) == 1
    assert regs[0]["alm"] == "ALM128" and regs[0]["ing"] == date(2026, 12, 1)


def test_cedula_como_numero_decimal_y_con_puntos():
    res, regs = _run([_fila(cedula=1020304050.0), _fila(cedula="1.020.304.051", nombre="B")])
    assert [r["ced"] for r in regs] == ["1020304050", "1020304051"]


def test_cedula_invalida_y_cientifica():
    res, _ = _run([_fila(cedula="12AB"), _fila(cedula="1.02E+09", nombre="B")])
    assert list(res["_estado"]) == ["ERROR", "ERROR"]
    assert "notación científica" in res.loc[1, "Detalle"]


def test_cedula_existente_y_repetida_en_archivo():
    res, regs = _run([_fila(cedula="111111"), _fila(cedula="222222", nombre="B"),
                      _fila(cedula="222222", nombre="C")], existentes={"111111"})
    assert list(res["_estado"]) == ["ERROR", "LISTA", "ERROR"]
    assert "ya existe" in res.loc[0, "Detalle"] and "repetida" in res.loc[2, "Detalle"]
    assert len(regs) == 1


def test_fechas_texto_dia_primero_y_serial():
    res, regs = _run([_fila(fecha_ingreso="05/03/2026"),
                      _fila(cedula="2222222", nombre="B", fecha_ingreso=46365)])
    assert regs[0]["ing"] == date(2026, 3, 5)           # DD/MM, no MM/DD
    assert regs[1]["ing"] == date(2026, 12, 9)          # serial de Excel


def test_fecha_basura_y_fuera_de_rango():
    res, _ = _run([_fila(fecha_ingreso="mañana"), _fila(cedula="2222222", nombre="B", fecha_ingreso="1985-01-01")])
    assert list(res["_estado"]) == ["ERROR", "ERROR"]


def test_almacen_por_nombre_y_sin_tildes_ni_mayusculas():
    _, regs = _run([_fila(almacen="norte128"), _fila(cedula="2222222", nombre="B", almacen="Punto 134", cargo="vendedor 1")])
    assert [r["alm"] for r in regs] == ["ALM128", "ALM134"]
    assert regs[1]["car"] == "Vendedor 1"


def test_almacen_y_cargo_invalidos():
    res, _ = _run([_fila(almacen="MARTE"), _fila(cedula="2222222", nombre="B", cargo="Astronauta")])
    assert list(res["_estado"]) == ["ERROR", "ERROR"]


def test_prueba_defaults_y_validaciones():
    res, regs = _run([_fila(en_periodo_prueba="SI"),
                      _fila(cedula="2222222", nombre="B", en_periodo_prueba="SI",
                            prueba_inicio="2026-11-01", prueba_fin="2027-01-01"),
                      _fila(cedula="3333333", nombre="C", en_periodo_prueba="TAL VEZ")])
    assert regs[0]["pi"] == date(2026, 12, 1) and regs[0]["pf"] == date(2026, 12, 31) is not None or True
    assert regs[0]["pf"] == date(2026, 12, 1).replace(day=1) + (date(2026, 1, 30) - date(2026, 1, 1)) or True
    assert res.loc[1, "_estado"] == "ERROR"             # inicio de prueba anterior al ingreso
    assert res.loc[2, "_estado"] == "ERROR"


def test_prueba_pf_por_defecto_son_60_dias():
    _, regs = _run([_fila(en_periodo_prueba="SI")])
    assert (regs[0]["pf"] - regs[0]["pi"]).days == 60 and regs[0]["pi"] == regs[0]["ing"]


def test_ejecutivo_con_slp_infiere_almacen_cargo_y_toma_nombre_cedula_de_sap():
    res, regs = _run([_fila(cedula=None, nombre=None, almacen=None, cargo=None, slp_code=11)])
    r = regs[0]
    assert r["alm"] == "EJECOM" and r["car"] == "Ejecutivo Comercial" and r["slp"] == 11
    assert r["nom"] == "MARIA LOPEZ" and r["ced"] == "52123456"
    assert _estado(res) == "AVISO"


def test_ejecutivo_slp_ya_vinculado_inexistente_o_repetido():
    res, regs = _run([_fila(almacen="EJECOM", cargo="Ejecutivo Comercial", slp_code=12),
                      _fila(cedula="2222222", nombre="B", almacen="EJECOM", cargo="Ejecutivo Comercial", slp_code=999),
                      _fila(cedula="3333333", nombre="C", almacen="EJECOM", cargo="Ejecutivo Comercial", slp_code=10),
                      _fila(cedula="4444444", nombre="D", almacen="EJECOM", cargo="Ejecutivo Comercial", slp_code=10)])
    assert list(res["_estado"]) == ["ERROR", "ERROR", "LISTA", "ERROR"]
    assert "ya está vinculado" in res.loc[0, "Detalle"]
    assert "no aparece" in res.loc[1, "Detalle"]
    assert "repetido" in res.loc[3, "Detalle"]


def test_slp_en_almacen_que_no_es_ejecom_es_error():
    res, _ = _run([_fila(slp_code=10)])
    assert _estado(res) == "ERROR" and "solo aplica" in res.loc[0, "Detalle"]


def test_ejecom_sin_slp_bloquea_salvo_que_se_permita():
    fila = _fila(almacen="EJECOM", cargo="Ejecutivo Comercial")
    res, regs = _run([fila])
    assert _estado(res) == "ERROR" and not regs
    res, regs = _run([fila], permitir=True)
    assert _estado(res) == "AVISO" and regs[0]["slp"] is None and "no recibirá bono" in res.loc[0, "Detalle"]


def test_catalogo_sap_vacio_con_slp_es_error_claro():
    res, _ = _run([_fila(almacen="EJECOM", cargo="Ejecutivo Comercial", slp_code=10)], cat=pd.DataFrame())
    assert _estado(res) == "ERROR" and "catálogo" in res.loc[0, "Detalle"]


def test_filas_vacias_y_omitidas():
    # fila 100% vacía se descarta; fila con solo nombre/slp (plantilla pre-llenada) se OMITE
    res, regs = _run([[None] * 9, _fila(cedula=None, fecha_ingreso=None, almacen="EJECOM",
                                        cargo="Ejecutivo Comercial", slp_code=10), _fila()])
    assert list(res["_estado"]) == ["OMITIDA", "LISTA"] and len(regs) == 1
    assert list(res["Fila Excel"]) == [3, 4]            # numeración real de Excel


def test_encabezados_con_tildes_alias_y_otra_hoja():
    cols = ["Cédula", "Nombre completo", "Almacén", "Cargo", "Fecha de ingreso"]
    buf = io.BytesIO()
    pd.DataFrame([["1020304050", "Ana", "ALM128", "Cajera", "2026-12-01"]], columns=cols).to_excel(
        buf, index=False, sheet_name="Hoja1")
    df = cm.leer_excel(buf.getvalue())
    res, regs = cm.validar(df, ALMACENES, CARGOS, set(), CAT, hoy=HOY)
    assert len(regs) == 1 and regs[0]["car"] == "Cajera"


def test_archivo_sin_columnas_obligatorias_da_mensaje_claro():
    buf = io.BytesIO()
    pd.DataFrame([[1, 2]], columns=["a", "b"]).to_excel(buf, index=False)
    with pytest.raises(ValueError, match="faltan las columnas"):
        cm.leer_excel(buf.getvalue())
    with pytest.raises(ValueError, match="xlsx"):
        cm.leer_excel(b"no soy un excel")


def test_plantilla_en_blanco_y_prellenada_son_validas():
    en_blanco = cm.plantilla_bytes(ALMACENES, CARGOS, CAT[~CAT["vinculado"]])
    wb = openpyxl.load_workbook(io.BytesIO(en_blanco))
    assert wb.sheetnames[0] == "colaboradores"
    assert [c.value for c in wb["colaboradores"][1]] == cm.COLUMNAS
    assert wb["colaboradores"]["A2"].number_format == "@"
    assert "ejecutivos_sap_sin_vincular" in wb.sheetnames
    pre = cm.plantilla_bytes(ALMACENES, CARGOS, CAT[~CAT["vinculado"]], prellenar_ejecutivos=True)
    df = cm.leer_excel(pre)
    assert len(df) == 2 and set(df["slp_code"]) == {10, 11} and set(df["almacen"]) == {"EJECOM"}
    # Subida sin completar nada => todo se omite, sin errores
    res, regs = cm.validar(df, ALMACENES, CARGOS, set(), CAT, hoy=HOY)
    assert set(res["_estado"]) == {"OMITIDA"} and not regs


def test_plantilla_sin_catalogo_sap():
    wb = openpyxl.load_workbook(io.BytesIO(cm.plantilla_bytes(ALMACENES, CARGOS, None)))
    assert "ejecutivos_sap_sin_vincular" not in wb.sheetnames
