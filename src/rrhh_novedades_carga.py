# -*- coding: utf-8 -*-
"""
TALENTO HUMANO — Carga masiva de NOVEDADES (lógica pura, SIN Streamlit).

leer_excel()      lee el .xlsx tolerando encabezados distintos, cédulas como número,
                  fechas como texto (día primero) o como serial de Excel.
validar()         clasifica fila por fila: LISTA / AVISO / ERROR / OMITIDA.
plantilla_bytes() plantilla en blanco o PRE-LLENADA con los colaboradores de un almacén
                  (RRHH solo completa tipo y fechas de quienes tuvieron novedad).
importar()        inserta el lote en UNA transacción (todo o nada); NO hace commit.

Las reglas de negocio NO se duplican: se delegan en src/rrhh_nov.py
(validar_novedad, dias_por_mes, pct_por_dias, pct_falta_vigente).
"""
import io
import re
import unicodedata
from datetime import date, datetime, timedelta

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

COLUMNAS = ["cedula", "nombre", "almacen", "tipo", "grado_falta",
            "fecha_falta", "fecha_inicio", "fecha_fin", "incluye_dominical", "observacion"]
OBLIGATORIAS = ["cedula", "tipo"]
INFORMATIVAS = ("nombre", "almacen")     # solo ayuda visual: la identidad es la cédula
TIPO_FALTA = "FALTA"

_ALIAS = {
    "cedula": {"cedula", "cc", "documento", "identificacion", "numero_de_cedula", "nro_cedula"},
    "nombre": {"nombre", "nombres", "nombre_completo", "colaborador", "empleado"},
    "almacen": {"almacen", "almacen_codigo", "punto", "punto_de_venta", "sede"},
    "tipo": {"tipo", "tipo_novedad", "novedad", "categoria"},
    "grado_falta": {"grado_falta", "grado", "tipo_falta", "grado_de_falta"},
    "fecha_falta": {"fecha_falta", "fecha_de_la_falta", "dia_falta"},
    "fecha_inicio": {"fecha_inicio", "inicio", "desde", "fecha_desde"},
    "fecha_fin": {"fecha_fin", "fin", "hasta", "fecha_hasta"},
    "incluye_dominical": {"incluye_dominical", "dominical", "incluye_domingo"},
    "observacion": {"observacion", "observaciones", "justificacion", "comentario", "detalle"},
}
_SI = {"SI", "S", "SÍ", "YES", "Y", "TRUE", "1", "X"}


# ------------------------------------------------------------------ utilidades
def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower().strip()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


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


def _limpiar_cedula(v) -> str:
    s = _txt(v)
    if not s:
        return ""
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".")[0]
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", s):
        return re.sub(r"[.,]", "", s)
    return re.sub(r"\s", "", s)


def _es_notacion_cientifica(s: str) -> bool:
    return re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", s or "") is not None


def parse_fecha(v):
    """(date | None, ok). Acepta date/datetime, AAAA-MM-DD, DD/MM/AAAA y serial de Excel."""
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
    if re.match(r"\d{4}-\d{1,2}-\d{1,2}", s):
        d = pd.to_datetime(s, errors="coerce")
    else:
        d = pd.to_datetime(s, errors="coerce", dayfirst=True)
    return (None, False) if pd.isna(d) else (d.date(), True)


def _reglas_por_defecto():
    from src import rrhh_nov as nov
    return nov


# ------------------------------------------------------------------ 1) lectura
def leer_excel(fuente) -> pd.DataFrame:
    if isinstance(fuente, (bytes, bytearray)):
        fuente = io.BytesIO(fuente)
    try:
        xl = pd.ExcelFile(fuente)
    except Exception as e:
        raise ValueError(f"No se pudo abrir el archivo. Debe ser un .xlsx válido ({e}).")

    hoja = next((h for h in xl.sheet_names if _norm(h) == "novedades"), xl.sheet_names[0])
    df = xl.parse(hoja, dtype=object)

    renombre = {}
    for c in df.columns:
        n = _norm(c)
        for oficial, alias in _ALIAS.items():
            if n in alias and oficial not in renombre.values():
                renombre[c] = oficial
                break
    df = df.rename(columns=renombre)

    faltan = [c for c in OBLIGATORIAS if c not in df.columns]
    if faltan:
        raise ValueError(f"En la hoja «{hoja}» faltan las columnas: {', '.join(faltan)}. "
                         "Descarga la plantilla y copia tus datos sin cambiar los encabezados.")
    for c in COLUMNAS:
        if c not in df.columns:
            df[c] = None
    df = df[COLUMNAS].copy()
    df["_fila"] = df.index + 2
    vacias = df[COLUMNAS].map(lambda x: _txt(x) == "").all(axis=1)
    return df[~vacias].reset_index(drop=True)


# ------------------------------------------------------------------ 2) validación
_ETIQUETA = {"LISTA": "✅ Lista", "AVISO": "⚠️ Con aviso",
             "ERROR": "❌ Error", "OMITIDA": "⏭️ Omitida"}


def validar(df, *, personas, grados, tipos, mes, mapa_grado,
            ya_en_mes=(), reglas=None, max_faltas=3):
    """
    personas   : DataFrame id, cedula, nombre, almacen, cargo (colaboradores ACTIVOS)
    grados     : [nombre_grado, ...]        tipos: [FALTA, PERMISO, ...]
    mapa_grado : {nombre_grado: id}         ya_en_mes: novedades ya guardadas en el mes
    Devuelve (resultado_para_mostrar, registros_importables).
    """
    R = reglas or _reglas_por_defecto()
    por_ced = {_limpiar_cedula(r["cedula"]): r for _, r in personas.iterrows()}
    grados_ok = {_norm(g): g for g in grados}
    tipos_ok = {_norm(t): t for t in tipos}

    faltas_previas = {}
    for n in ya_en_mes:
        if n.get("tipo") == TIPO_FALTA:
            faltas_previas[n["colaborador_id"]] = faltas_previas.get(n["colaborador_id"], 0) + 1

    vistos, filas, regs = {}, [], []

    for _, r in df.iterrows():
        fila = int(r["_fila"])
        errs, avisos = [], []
        ced = _limpiar_cedula(r["cedula"])
        tipo_txt = _txt(r["tipo"])

        # Fila pre-llenada sin diligenciar → se omite (no es un error)
        if not tipo_txt:
            filas.append(_fila_res(fila, "OMITIDA", ced, _txt(r["nombre"]), _txt(r["almacen"]),
                                   "", "", None, None, False, 0, 0.0, 0.0, _txt(r["observacion"]),
                                   "Sin tipo de novedad: no se importa."))
            continue

        tipo = tipos_ok.get(_norm(tipo_txt))
        if tipo is None:
            errs.append(f"Tipo «{tipo_txt}» no existe. Opciones: {', '.join(tipos)}.")

        # Identidad
        info = por_ced.get(ced)
        if not ced:
            errs.append("Cédula obligatoria.")
        elif _es_notacion_cientifica(ced):
            errs.append("La cédula quedó en notación científica: formatea la columna como Texto.")
        elif not re.fullmatch(r"\d{5,12}", ced):
            errs.append(f"Cédula inválida ({ced}): solo números, 5 a 12 dígitos.")
        elif info is None:
            errs.append(f"La cédula {ced} no existe o el colaborador está inactivo.")

        cid = int(info["id"]) if info is not None else None
        nom = str(info["nombre"]) if info is not None else _txt(r["nombre"])
        alm = str(info["almacen"] or "") if info is not None else _txt(r["almacen"])
        if info is not None and _txt(r["nombre"]) and _norm(_txt(r["nombre"])) != _norm(nom):
            avisos.append(f"El nombre del archivo no coincide; se usa el del sistema: {nom}.")

        # Grado y fechas según el tipo
        grado, tf_id = None, None
        dom = _txt(r["incluye_dominical"]).upper() in _SI
        if tipo == TIPO_FALTA:
            g_txt = _txt(r["grado_falta"])
            grado = grados_ok.get(_norm(g_txt))
            if not g_txt:
                errs.append("Falta sin grado: elige Tipo 1, Tipo 2 o Tipo 3.")
            elif grado is None:
                errs.append(f"Grado «{g_txt}» no existe. Opciones: {', '.join(grados)}.")
            tf_id = mapa_grado.get(grado)
            fi, ok = parse_fecha(r["fecha_falta"])
            if not ok or fi is None:
                fi, ok2 = parse_fecha(r["fecha_inicio"])
                if fi is not None:
                    avisos.append("Fecha de la falta tomada de fecha_inicio.")
            if fi is None:
                errs.append("fecha_falta inválida o vacía (AAAA-MM-DD o DD/MM/AAAA).")
            ff = fi
            if dom:
                avisos.append("En FALTA el dominical no aplica: se ignoró.")
            dom = False
        else:
            fi, ok_i = parse_fecha(r["fecha_inicio"])
            ff, ok_f = parse_fecha(r["fecha_fin"])
            if not ok_i or fi is None:
                errs.append("fecha_inicio inválida o vacía.")
            if not ok_f or ff is None:
                errs.append("fecha_fin inválida o vacía.")
            if _txt(r["grado_falta"]):
                avisos.append("El grado solo aplica a FALTA: se ignoró.")
            if _txt(r["fecha_falta"]):
                avisos.append("fecha_falta solo aplica a FALTA: se ignoró.")

        # Reglas de negocio del módulo (no se duplican aquí)
        if tipo is not None and fi is not None and ff is not None:
            e2, w2 = R.validar_novedad(tipo, grado, fi, ff, dom, periodo=mes)
            errs += list(e2)
            avisos += list(w2)

        # Tope de faltas por persona y periodo
        if tipo == TIPO_FALTA and cid is not None and not errs:
            usadas = faltas_previas.get(cid, 0)
            if usadas + 1 > max_faltas:
                errs.append(f"{nom} ya tiene {usadas} falta(s) en el periodo "
                            f"(máximo {max_faltas}).")

        # Duplicado dentro del archivo
        clave = (cid, tipo, grado, fi, ff, dom)
        if cid is not None and tipo is not None and fi is not None:
            if clave in vistos:
                errs.append(f"Novedad repetida dentro del archivo (también en la fila {vistos[clave]}).")

        # Métricas de la vista previa
        dias, pf, pd_ = 0, 0.0, 0.0
        if tipo is not None and fi is not None and ff is not None and not errs:
            if tipo == TIPO_FALTA:
                pf = float(R.pct_falta_vigente([], tf_id, mes) or 0.0) if tf_id is not None else 0.0
            else:
                dias = int(R.dias_por_mes(fi, ff, dom).get(mes, 0))
                pd_ = float(R.pct_por_dias(dias))
                if dias == 0:
                    avisos.append(f"No toca {mes:%m/%Y}: se aplicará en el mes que le corresponda.")

        if errs:
            estado = "ERROR"
        else:
            estado = "AVISO" if avisos else "LISTA"
            vistos[clave] = fila
            if tipo == TIPO_FALTA and cid is not None:
                faltas_previas[cid] = faltas_previas.get(cid, 0) + 1
            regs.append({"fila": fila, "cid": cid, "tipo": tipo, "tipo_falta_id": tf_id,
                         "grado": grado, "fi": fi, "ff": ff, "dom": dom,
                         "obs": _txt(r["observacion"]) or None, "origen": "Excel",
                         "avisos": avisos})

        filas.append(_fila_res(fila, estado, ced, nom, alm, tipo or tipo_txt, grado or "",
                               fi, ff, dom, dias, pf, pd_, _txt(r["observacion"]),
                               " · ".join(errs + avisos)))

    cols = ["Fila Excel", "Estado", "Cédula", "Colaborador", "Almacén", "Tipo", "Grado",
            "Desde", "Hasta", "Dominical", "Días en el mes", "% falta", "% días",
            "Observación", "Detalle", "_estado"]
    return pd.DataFrame(filas, columns=cols), regs


def _fila_res(fila, estado, ced, nom, alm, tipo, grado, fi, ff, dom, dias, pf, pd_, obs, detalle):
    return {"Fila Excel": fila, "Estado": _ETIQUETA[estado], "Cédula": ced,
            "Colaborador": nom, "Almacén": alm, "Tipo": tipo, "Grado": grado,
            "Desde": fi, "Hasta": ff, "Dominical": "SÍ" if dom else "",
            "Días en el mes": dias, "% falta": pf, "% días": pd_,
            "Observación": obs, "Detalle": detalle, "_estado": estado}


# ------------------------------------------------------------------ 3) importación
class ErrorFila(Exception):
    def __init__(self, fila, original):
        self.fila, self.original = fila, original
        super().__init__(f"Fila {fila}: {original}")

    def mensaje_amigable(self):
        return f"Fila {self.fila}: {self.original}"


def importar(con, registros, insertar_novedad, auditar=None, archivo=""):
    """Inserta el lote. NO hace commit: lo hace quien llama (para poder revertir)."""
    n = 0
    for r in registros:
        try:
            insertar_novedad(con, {k: r[k] for k in
                                   ("cid", "tipo", "tipo_falta_id", "grado", "fi", "ff", "dom", "obs")})
        except Exception as e:
            raise ErrorFila(r["fila"], e) from e
        n += 1
    if auditar is not None:
        auditar("novedades", "bulk", "IMPORT_NOVEDADES", None,
                {"archivo": archivo, "filas": n}, con=con)
    return n


# ------------------------------------------------------------------ 4) plantilla
def plantilla_bytes(personas, grados, tipos, prellenar=False, almacen=None) -> bytes:
    """prellenar=True deja una fila por colaborador (cédula, nombre, almacén) para que
    RRHH solo complete tipo y fechas. Las filas sin tipo se OMITEN al subir."""
    filas = []
    if prellenar and personas is not None and len(personas):
        p = personas if not almacen else personas[personas["almacen"] == almacen]
        for _, c in p.sort_values(["almacen", "nombre"]).iterrows():
            filas.append({"cedula": str(c["cedula"]), "nombre": c["nombre"],
                          "almacen": c["almacen"], "tipo": None, "grado_falta": None,
                          "fecha_falta": None, "fecha_inicio": None, "fecha_fin": None,
                          "incluye_dominical": "NO", "observacion": None})
    n = max(1000, len(filas) + 50)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame(filas, columns=COLUMNAS).to_excel(xw, index=False, sheet_name="novedades")
        ws = xw.sheets["novedades"]
        enc = PatternFill("solid", fgColor="1F4E78")
        for i in range(1, len(COLUMNAS) + 1):
            c = ws.cell(row=1, column=i)
            c.fill, c.font = enc, Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(horizontal="center", vertical="center")
        ws.freeze_panes = "D2"
        for col, w in zip("ABCDEFGHIJ", (16, 32, 14, 18, 14, 14, 14, 14, 18, 46)):
            ws.column_dimensions[col].width = w
        for r in range(2, n + 1):
            ws[f"A{r}"].number_format = "@"                     # cédula como TEXTO
            for col in ("F", "G", "H"):
                ws[f"{col}{r}"].number_format = "YYYY-MM-DD"

        def _lista(vals, rango, titulo):
            dv = DataValidation(type="list", formula1='"' + ",".join(vals) + '"',
                                allow_blank=True, showErrorMessage=True,
                                errorTitle=titulo, error="Elige un valor de la lista.")
            ws.add_data_validation(dv)
            dv.add(rango)

        _lista(list(tipos), f"D2:D{n}", "Tipo de novedad")
        _lista(list(grados), f"E2:E{n}", "Grado de falta")
        _lista(["SI", "NO"], f"I2:I{n}", "Incluye dominical")

        pd.DataFrame([
            ("cedula", "SÍ", "Solo números. Identifica al colaborador (debe estar activo).", "1020304050"),
            ("nombre", "No", "Solo ayuda visual: se toma el nombre del sistema.", "Ana Pérez"),
            ("almacen", "No", "Solo ayuda visual.", "ALM128"),
            ("tipo", "SÍ", "FALTA o un tipo de ausencia (desplegable). Vacío = la fila se omite.", "FALTA"),
            ("grado_falta", "Solo FALTA", "Tipo 1 / Tipo 2 / Tipo 3 (desplegable).", "Tipo 1"),
            ("fecha_falta", "Solo FALTA", "Día de la falta; define el periodo.", "2026-12-05"),
            ("fecha_inicio", "Solo ausencias", "AAAA-MM-DD (también DD/MM/AAAA).", "2026-12-24"),
            ("fecha_fin", "Solo ausencias", "Último día de la ausencia.", "2026-12-25"),
            ("incluye_dominical", "Solo ausencias", "SI suma 1 día. En FALTA se ignora.", "NO"),
            ("observacion", "Recomendada", "Justificación o soporte.", "Permiso académico"),
        ], columns=["campo", "obligatorio", "qué escribir", "ejemplo"]).to_excel(
            xw, index=False, sheet_name="ayuda")
        xw.sheets["ayuda"].column_dimensions["C"].width = 80

        if personas is not None and len(personas):
            personas[["cedula", "nombre", "almacen", "cargo"]].sort_values(
                ["almacen", "nombre"]).to_excel(xw, index=False, sheet_name="colaboradores_activos")
            xw.sheets["colaboradores_activos"].column_dimensions["B"].width = 34
    return buf.getvalue()