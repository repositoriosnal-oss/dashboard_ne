# -*- coding: utf-8 -*-
"""
TALENTO HUMANO — Carga masiva de NOVEDADES (faltas y ausencias). Lógica pura, SIN Streamlit.

Por qué existe (problemas del bloque anterior, que vivía dentro de la vista):
  1. Validaba TODAS las filas contra el «Periodo» elegido arriba en la pestaña
     (validar_novedad(..., periodo=mes)): un archivo con fechas de varios meses fallaba entero.
     Aquí el periodo lo define la fecha de cada fila.
  2. El tope de 3 faltas se contaba solo contra el mes del selector y mezclando meses distintos.
     Aquí se cuenta por (colaborador, mes), contra la base y contra el propio archivo.
  3. Tras importar, el archivo seguía cargado: al re-renderizar volvía a validarse contra la base
     (ya con lo importado) y mostraba «No se importará nada» o permitía importar dos veces.
     Aquí una novedad idéntica ya registrada se marca OMITIDA (volver a subir el mismo archivo es
     inofensivo) y la vista reinicia el cargador al terminar.
  4. La cédula leída como número (1012345678.0), celdas vacías («nan»), otra hoja que no se llame
     «novedades», o un grado escrito distinto, rompían la lectura.

Contrato:
    leer_excel(bytes)                       -> DataFrame (COLUMNAS + _fila)
    validar(df, colaboradores, grados, existentes, hoy) -> (resultado, registros)
    impacto(registros, existentes, config, nombres)     -> DataFrame con el % de descuento
    importar(con, registros, insertar, resumen_cb, archivo) -> n   (NO hace commit)
    plantilla_bytes(...)                    -> bytes
"""
import io
import re
import unicodedata
from datetime import date, datetime, timedelta

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from src import rrhh_dist as dist
from src import rrhh_nov as nov

COLUMNAS = ["cedula", "tipo", "grado_falta", "fecha_falta", "fecha_inicio", "fecha_fin",
            "incluye_dominical", "observacion"]
OBLIGATORIAS = ["cedula", "tipo"]

_ALIAS = {
    "cedula": {"cedula", "cc", "documento", "identificacion", "nro_cedula", "numero_de_cedula"},
    "tipo": {"tipo", "tipo_de_novedad", "novedad", "tipo_novedad", "tipo_de_ausencia"},
    "grado_falta": {"grado_falta", "grado", "grado_de_falta", "tipo_falta", "tipo_de_falta"},
    "fecha_falta": {"fecha_falta", "fecha_de_la_falta", "fecha_de_falta"},
    "fecha_inicio": {"fecha_inicio", "inicio", "desde", "fecha_desde"},
    "fecha_fin": {"fecha_fin", "fin", "hasta", "fecha_hasta"},
    "incluye_dominical": {"incluye_dominical", "dominical", "con_dominical"},
    "observacion": {"observacion", "observaciones", "comentario", "justificacion", "detalle"},
}
_TIPO_ALIAS = {"FALTAS": "FALTA", "AUSENCIAS": "AUSENCIA", "INCAPACIDADES": "INCAPACIDAD",
               "VACACION": "VACACIONES", "PERMISOS": "PERMISO", "MEMO": "MEMORANDO",
               "MEMORANDOS": "MEMORANDO"}
_SI = {"SI", "S", "SÍ", "YES", "Y", "TRUE", "1", "X"}


# ------------------------------------------------------------------
# Utilidades
# ------------------------------------------------------------------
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


def _cedula(v) -> str:
    s = _txt(v)
    if not s:
        return ""
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".")[0]
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):
        return re.sub(r"[.,]", "", s)
    return re.sub(r"\s", "", s)


def parse_fecha(v):
    """(date | None, ok). ok=False si hay contenido pero no se pudo interpretar.
    Acepta datetime, AAAA-MM-DD, DD/MM/AAAA (día primero) y serial de Excel."""
    if v is pd.NaT:
        return None, True
    if isinstance(v, (datetime, pd.Timestamp)):
        return (None, True) if pd.isna(v) else (v.date(), True)
    if isinstance(v, date):
        return v, True
    s = _txt(v)
    if not s:
        return None, True
    if re.fullmatch(r"\d+(\.0+)?", s) and 20000 < float(s) < 80000:
        return (datetime(1899, 12, 30) + timedelta(days=int(float(s)))).date(), True
    d = pd.to_datetime(s, errors="coerce") if re.match(r"\d{4}-\d{1,2}-\d{1,2}", s) \
        else pd.to_datetime(s, errors="coerce", dayfirst=True)
    return (None, False) if pd.isna(d) else (d.date(), True)


def _meses_de(tipo, fi, ff, dom):
    """Meses (primer día) que toca la novedad."""
    if tipo == "FALTA":
        return [dist.inicio_mes(fi)]
    return sorted(nov.dias_por_mes(fi, ff, dom).keys())


def _etq_meses(meses):
    return ", ".join(dist.etiqueta_mes(m) for m in meses)


# ------------------------------------------------------------------
# 1) Lectura
# ------------------------------------------------------------------
def leer_excel(fuente) -> pd.DataFrame:
    if isinstance(fuente, (bytes, bytearray)):
        fuente = io.BytesIO(fuente)
    try:
        xl = pd.ExcelFile(fuente)
    except Exception as e:  # noqa: BLE001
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


# ------------------------------------------------------------------
# 2) Validación
# ------------------------------------------------------------------
def _resolver_grado(txt, grados):
    """'Tipo 1' / '1' / 'falta tipo 1' / 'FALTA TIPO 1' -> nombre oficial del grado, o None."""
    if not txt:
        return None
    por_norm = {_norm(n): n for n in grados}
    n = _norm(txt)
    if n in por_norm:
        return por_norm[n]
    m = re.search(r"(?:^|_)(\d)$", n)
    if m:
        cand = [nom for nom in grados if re.search(rf"{m.group(1)}\s*$", nom)]
        if len(cand) == 1:
            return cand[0]
    return None


def _clave(cid, tipo, tfid, fi, ff):
    return (int(cid), tipo, int(tfid) if tfid not in (None, "") and not pd.isna(tfid) else 0, fi, ff)


def validar(df, colaboradores, grados, existentes=None, hoy=None):
    """
    colaboradores : {cedula: {"id": int, "nombre": str, "activo": bool}}
    grados        : {nombre_grado: tipo_falta_id}
    existentes    : DataFrame/lista de dicts con colaborador_id, tipo, tipo_falta_id,
                    fecha_inicio, fecha_fin (las novedades que ya están en la base)
    Devuelve (resultado, registros). resultado['_estado'] ∈ {LISTA, AVISO, ERROR, OMITIDA}.
    """
    hoy = hoy or date.today()
    if existentes is None:
        existentes = []
    if isinstance(existentes, pd.DataFrame):
        existentes = existentes.to_dict("records")

    db_claves, db_faltas, db_aus = set(), {}, {}
    for e in existentes:
        fi, _ = parse_fecha(e.get("fecha_inicio"))
        ff, _ = parse_fecha(e.get("fecha_fin"))
        if fi is None:
            continue
        ff = ff or fi
        db_claves.add(_clave(e["colaborador_id"], e["tipo"], e.get("tipo_falta_id"), fi, ff))
        if e["tipo"] == "FALTA":
            k = (int(e["colaborador_id"]), dist.inicio_mes(fi))
            db_faltas[k] = db_faltas.get(k, 0) + 1
        else:
            db_aus.setdefault(int(e["colaborador_id"]), []).append((fi, ff))

    tipos = {_norm(t).upper(): t for t in nov.TIPOS_NOVEDAD}
    tipos.update({_norm(k).upper(): v for k, v in _TIPO_ALIAS.items()})

    file_claves, file_faltas, file_aus = {}, {}, {}
    filas, registros = [], []

    for _, r in df.iterrows():
        fila = int(r["_fila"])
        errs, avisos = [], []
        ced = _cedula(r["cedula"])
        tipo_txt = _txt(r["tipo"])
        tipo = tipos.get(_norm(tipo_txt).upper()) if tipo_txt else None
        col = colaboradores.get(ced) if ced else None

        # ---- colaborador ----
        if not ced:
            errs.append("Cédula obligatoria.")
        elif re.fullmatch(r"\d+(\.\d+)?[eE]\+?\d+", ced):
            errs.append("La cédula quedó en notación científica: formatea la columna como Texto.")
        elif col is None:
            errs.append(f"La cédula {ced} no existe en Colaboradores.")
        elif not col["activo"]:
            errs.append(f"{col['nombre']} (CC {ced}) está inactivo: no se le pueden cargar novedades.")

        # ---- tipo ----
        if not tipo_txt:
            errs.append("Tipo obligatorio.")
        elif tipo is None:
            errs.append(f"Tipo «{tipo_txt}» no válido. Usa: {', '.join(nov.TIPOS_NOVEDAD)}.")

        # ---- fechas / grado según el tipo ----
        grado = grado_id = None
        fi = ff = None
        dom = False
        if tipo == "FALTA":
            g_txt = _txt(r["grado_falta"])
            grado = _resolver_grado(g_txt, list(grados))
            if not g_txt:
                errs.append("La falta requiere grado (Tipo 1/2/3).")
            elif grado is None:
                errs.append(f"Grado «{g_txt}» no válido. Usa: {', '.join(grados)}.")
            else:
                grado_id = grados[grado]
            f1, ok1 = parse_fecha(r["fecha_falta"])
            f2, ok2 = parse_fecha(r["fecha_inicio"])
            if not ok1 or (f1 is None and not ok2):
                errs.append("La fecha de la falta no es válida (AAAA-MM-DD o DD/MM/AAAA).")
            fi = f1 or f2
            if fi is None and ok1 and ok2:
                errs.append("La falta requiere fecha_falta.")
            ff = fi
            if _txt(r["incluye_dominical"]).upper() in _SI:
                avisos.append("El dominical no aplica a faltas: se ignora.")
            if not _txt(r["observacion"]):
                avisos.append("Falta sin observación (conviene explicar lo sucedido).")
        elif tipo is not None:
            fi, ok1 = parse_fecha(r["fecha_inicio"])
            ff, ok2 = parse_fecha(r["fecha_fin"])
            if not ok1 or fi is None:
                errs.append("fecha_inicio obligatoria o inválida (AAAA-MM-DD o DD/MM/AAAA).")
            if not ok2 or ff is None:
                errs.append("fecha_fin obligatoria o inválida (AAAA-MM-DD o DD/MM/AAAA).")
            dom = _txt(r["incluye_dominical"]).upper() in _SI

        if fi is not None and (fi.year < 2000 or fi > hoy + timedelta(days=366)):
            errs.append(f"Fecha fuera de rango ({fi}).")
        elif fi is not None and fi > hoy + timedelta(days=31):
            avisos.append(f"Fecha futura ({fi}).")

        # ---- reglas del motor (sin periodo: el periodo es el de cada fila) ----
        if tipo is not None and fi is not None and ff is not None and not any("fuera de rango" in e for e in errs):
            e2, w2 = nov.validar_novedad(tipo, grado, fi, ff, dom, periodo=None)
            errs += [x for x in e2 if x not in errs]
            avisos += [x for x in w2 if x not in avisos and "dominical no aplica" not in x]

        estado = "ERROR" if errs else None
        cid = col["id"] if col else None

        # ---- duplicados / tope de faltas / traslapes (solo si la fila es válida) ----
        if estado is None and cid is not None:
            clave = _clave(cid, tipo, grado_id, fi, ff)
            if clave in db_claves:
                estado = "OMITIDA"
                avisos = ["Ya está registrada (idéntica): no se vuelve a crear."]
            elif clave in file_claves:
                errs.append(f"Repetida: es idéntica a la fila {file_claves[clave]}.")
                estado = "ERROR"
            elif tipo == "FALTA":
                k = (cid, dist.inicio_mes(fi))
                total = db_faltas.get(k, 0) + file_faltas.get(k, 0) + 1
                if total > nov.MAX_FALTAS_POR_PERIODO:
                    errs.append(f"{col['nombre']} quedaría con {total} faltas en "
                                f"{dist.etiqueta_mes(k[1])} (máx. {nov.MAX_FALTAS_POR_PERIODO}).")
                    estado = "ERROR"
            else:
                previos = db_aus.get(cid, []) + file_aus.get(cid, [])
                if any(dist.dias_solape(fi, ff, a, b) > 0 for a, b in previos):
                    avisos.append("Se traslapa con otra ausencia de la persona (riesgo de doble descuento).")

        if estado is None:
            estado = "AVISO" if avisos else "LISTA"
            file_claves[clave] = fila
            if tipo == "FALTA":
                k = (cid, dist.inicio_mes(fi))
                file_faltas[k] = file_faltas.get(k, 0) + 1
            else:
                file_aus.setdefault(cid, []).append((fi, ff))
            registros.append({"fila": fila, "origen": "Excel", "cid": cid, "tipo": tipo,
                              "grado": grado, "tipo_falta_id": grado_id, "fi": fi, "ff": ff,
                              "dom": dom, "obs": _txt(r["observacion"]) or None, "avisos": list(avisos)})

        periodos = _etq_meses(_meses_de(tipo, fi, ff, dom)) if (tipo and fi and ff) else ""
        filas.append({
            "Fila Excel": fila, "Estado": _ETIQ[estado],
            "Colaborador": col["nombre"] if col else "", "Cédula": ced,
            "Tipo": tipo or tipo_txt, "Grado": grado or "", "Desde": fi, "Hasta": ff,
            "Dominical": "SÍ" if dom else "", "Periodo": periodos,
            "Detalle": " · ".join(errs + avisos), "_estado": estado})

    cols = ["Fila Excel", "Estado", "Colaborador", "Cédula", "Tipo", "Grado", "Desde", "Hasta",
            "Dominical", "Periodo", "Detalle", "_estado"]
    return pd.DataFrame(filas, columns=cols), registros


_ETIQ = {"LISTA": "🟢 Nueva", "AVISO": "🟡 Nueva con aviso", "ERROR": "🔴 Error",
         "OMITIDA": "⏭️ Ya registrada"}


# ------------------------------------------------------------------
# 3) Impacto en el descuento (informativo, igual que la vista previa manual)
# ------------------------------------------------------------------
def _como_nov(x):
    return {"tipo": x["tipo"], "tipo_falta_id": x.get("tipo_falta_id"), "grado": x.get("grado"),
            "fecha_inicio": x.get("fecha_inicio", x.get("fi")), "fecha_fin": x.get("fecha_fin", x.get("ff")),
            "incluye_dominical": bool(x.get("incluye_dominical", x.get("dom", False)))}


def impacto(registros, existentes, config, nombres):
    """% de descuento por persona y mes: lo que ya hay vs. lo que quedará con la carga."""
    if isinstance(existentes, pd.DataFrame):
        existentes = existentes.to_dict("records")
    por = {}
    for r in registros:
        for m in _meses_de(r["tipo"], r["fi"], r["ff"], r["dom"]):
            por.setdefault((r["cid"], m), []).append(r)
    filas = []
    for (cid, m), news in sorted(por.items(), key=lambda kv: (nombres.get(kv[0][0], ""), kv[0][1])):
        previas = [_como_nov(e) for e in existentes if int(e["colaborador_id"]) == cid]
        antes = nov.calcular_persona_mes(previas, config, m)
        despues = nov.calcular_persona_mes(previas + [_como_nov(n) for n in news], config, m)
        filas.append({"Colaborador": nombres.get(cid, str(cid)), "Periodo": dist.etiqueta_mes(m),
                      "Novedades nuevas": len(news), "% descuento actual": antes["total"],
                      "% con esta carga": despues["total"],
                      "Tope 100%": "SÍ" if despues["tope_aplicado"] else ""})
    return pd.DataFrame(filas, columns=["Colaborador", "Periodo", "Novedades nuevas",
                                        "% descuento actual", "% con esta carga", "Tope 100%"])


# ------------------------------------------------------------------
# 4) Importación (todo o nada; NO hace commit)
# ------------------------------------------------------------------
class ErrorFila(Exception):
    def __init__(self, fila, original):
        self.fila, self.original = fila, original
        super().__init__(f"Fila {fila}: {original}")

    def mensaje_amigable(self):
        return f"Fila {self.fila}: {self.original}"


def importar(con, registros, insertar, resumen_cb=None, archivo=""):
    """Inserta en la transacción recibida. Revalida DENTRO de ella (otro usuario pudo cargar entre la
    revisión y la confirmación). Cualquier fallo lanza ErrorFila; quien llama hace rollback."""
    from sqlalchemy import text
    n = 0
    for r in registros:
        try:
            dup = con.execute(text(
                "SELECT 1 FROM rrhh.novedades WHERE colaborador_id=:c AND tipo=:t AND fecha_inicio=:fi "
                "AND fecha_fin=:ff AND COALESCE(tipo_falta_id,0)=COALESCE(:tf,0) LIMIT 1"),
                {"c": r["cid"], "t": r["tipo"], "fi": r["fi"], "ff": r["ff"], "tf": r["tipo_falta_id"]}).fetchone()
            if dup:
                raise ErrorFila(r["fila"], "esta novedad ya fue registrada por otro usuario mientras "
                                           "revisabas. Vuelve a subir el archivo: se marcará como ya registrada.")
            if r["tipo"] == "FALTA":
                m1 = dist.inicio_mes(r["fi"])
                cnt = con.execute(text(
                    "SELECT count(*) FROM rrhh.novedades WHERE colaborador_id=:c AND tipo='FALTA' "
                    "AND fecha_inicio >= :a AND fecha_inicio < :b"),
                    {"c": r["cid"], "a": m1, "b": dist.sumar_meses(m1, 1)}).scalar()
                if cnt >= nov.MAX_FALTAS_POR_PERIODO:
                    raise ErrorFila(r["fila"], f"la persona ya tiene {cnt} faltas en {dist.etiqueta_mes(m1)} "
                                               f"(máx. {nov.MAX_FALTAS_POR_PERIODO}).")
            insertar(con, r)
        except ErrorFila:
            raise
        except Exception as e:  # noqa: BLE001
            raise ErrorFila(r["fila"], e) from e
        n += 1
    if resumen_cb:
        resumen_cb(con, {"archivo": archivo, "filas": n})
    return n


# ------------------------------------------------------------------
# 5) Plantilla
# ------------------------------------------------------------------
def plantilla_bytes(tipos, grados, colaboradores=None) -> bytes:
    """colaboradores: DataFrame con cedula, nombre (y opcional almacen, cargo) de los ACTIVOS."""
    n = 1000
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame(columns=COLUMNAS).to_excel(xw, index=False, sheet_name="novedades")
        ws = xw.sheets["novedades"]
        for i, _ in enumerate(COLUMNAS, start=1):
            c = ws.cell(row=1, column=i)
            c.fill, c.font = PatternFill("solid", fgColor="1F4E78"), Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(horizontal="center")
        ws.freeze_panes = "A2"
        for col, w in zip("ABCDEFGH", (16, 16, 18, 16, 15, 15, 18, 50)):
            ws.column_dimensions[col].width = w
        for r in range(2, n + 1):
            ws[f"A{r}"].number_format = "@"                       # cédula como texto
            for col in ("D", "E", "F"):
                ws[f"{col}{r}"].number_format = "YYYY-MM-DD"

        def _lista(valores, rango, titulo):
            dv = DataValidation(type="list", formula1='"' + ",".join(valores) + '"', allow_blank=True,
                                showErrorMessage=True, errorTitle=titulo, error="Elige un valor de la lista.")
            ws.add_data_validation(dv)
            dv.add(rango)
        _lista(list(tipos), f"B2:B{n}", "Tipo")
        _lista(list(grados), f"C2:C{n}", "Grado de falta")
        _lista(["SI", "NO"], f"G2:G{n}", "Incluye dominical")

        pd.DataFrame([
            ("cedula", "SÍ", "Cédula de un colaborador ACTIVO (solo números). Ver hoja colaboradores_activos.", "1020304050"),
            ("tipo", "SÍ", f"Uno de: {', '.join(tipos)}.", "FALTA"),
            ("grado_falta", "Solo FALTA", "Grado de la falta (desplegable).", list(grados)[0] if grados else ""),
            ("fecha_falta", "Solo FALTA", "Día de la falta. Define el periodo (mes) del descuento.", "2026-11-14"),
            ("fecha_inicio", "Solo ausencias", "Primer día de la ausencia.", "2026-11-25"),
            ("fecha_fin", "Solo ausencias", "Último día (≥ inicio). Si cruza de mes, se reparte por mes.", "2026-12-03"),
            ("incluye_dominical", "No", "SI/NO. Suma 1 día (el primer domingo posterior al fin).", "SI"),
            ("observacion", "No*", "Justificación. *Recomendada en las faltas.", "Llegó 3 h tarde sin aviso"),
        ], columns=["campo", "obligatorio", "qué escribir", "ejemplo"]).to_excel(xw, index=False, sheet_name="ayuda")
        xw.sheets["ayuda"].column_dimensions["C"].width = 90
        xw.sheets["ayuda"].column_dimensions["D"].width = 28
        pd.DataFrame({"nota": [
            "El PERIODO lo define la fecha de cada fila: un mismo archivo puede traer varios meses.",
            "Una fila por novedad. Si alguien tuvo dos faltas, escribe dos filas (máx. 3 faltas por persona y mes).",
            "Si subes dos veces el mismo archivo, las novedades que ya existen se omiten (no se duplican).",
        ]}).to_excel(xw, index=False, sheet_name="ayuda", startrow=11)

        if colaboradores is not None and len(colaboradores):
            cols = [c for c in ("cedula", "nombre", "almacen", "cargo") if c in colaboradores.columns]
            colaboradores[cols].to_excel(xw, index=False, sheet_name="colaboradores_activos")
            xw.sheets["colaboradores_activos"].column_dimensions["B"].width = 36
    return buf.getvalue()