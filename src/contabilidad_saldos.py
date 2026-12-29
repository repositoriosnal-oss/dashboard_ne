# -*- coding: utf-8 -*-
"""
CONTABILIDAD — Saldos bancarios diarios. Lógica pura, SIN Streamlit.

leer_excel()   lee el .xlsx tolerando encabezados, valores como texto ("$  1,234.56",
               "$  - 0"), fechas M/D/YY o D/M/YY y serial de Excel.
clasificar()   compara cada fila contra lo que ya hay en PostgreSQL y devuelve
               (tabla_para_mostrar, registros) con estados:
               NUEVO · SIN_CAMBIO · CAMBIO · ERROR · OMITIDA
anomalias()    avisos que un Excel no detecta (corte incompleto, saltos de digitación,
               ceros, huecos de fechas, CANJE que coincide con otra cuenta).
importar()     inserta/actualiza en UNA transacción. NO hace commit.
"""
from __future__ import annotations

import io
import re
import unicodedata
from datetime import date, datetime, timedelta

import pandas as pd

COLUMNAS = ["fecha", "banco", "tipo_cuenta", "valor", "cuenta"]
OBLIGATORIAS = ["fecha", "banco", "tipo_cuenta", "valor"]

_ALIAS = {
    "fecha": {"fecha", "fecha_del_extracto", "fecha_reporte", "dia", "fecha_corte"},
    "banco": {"banco", "nombre_banco", "nombre_del_banco", "entidad", "banco_nombre"},
    "tipo_cuenta": {"tipo_cuenta", "tipo_de_cuenta", "tipo", "cuenta_tipo", "producto"},
    "valor": {"valor", "saldo", "saldo_actual", "monto", "valor_saldo", "disponible"},
    "cuenta": {"cuenta", "numero_cuenta", "alias", "ultimos4", "ultimos_4", "id_cuenta"},
}

# Agrupación para la vista consolidada (los sufijos son puntos de recaudo distintos)
TIPOS_LIQUIDEZ = {"CORRIENTE", "AHORROS"}
TIPOS_INVERSION = {"RENTA LIQUIDEZ", "FIDUCIA", "CDT", "INVERSIONES", "FONDOS"}
TIPO_CANJE = "CANJE"


# ------------------------------------------------------------------ utilidades
def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", s.lower().strip()).strip("_")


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


def normalizar_banco(v) -> str:
    """'BANCO CAJA SOCIAL - HYATT' -> 'BANCO CAJA SOCIAL - HYATT' (mayúsculas, espacios limpios)."""
    s = " ".join(_txt(v).upper().split())
    return re.sub(r"\s*-\s*", " - ", s)


def entidad_de(banco: str) -> str:
    """Agrupación para el consolidado: 'BANCO CAJA SOCIAL - HYATT' -> 'CAJA SOCIAL'."""
    s = normalizar_banco(banco).split(" - ")[0].strip()
    s = re.sub(r"^BANCO\s+DE\s+", "", s)
    s = re.sub(r"^BANCO\s+", "", s)
    return s or normalizar_banco(banco)


def normalizar_tipo(v) -> str:
    return " ".join(_txt(v).upper().split())


def parse_valor(v):
    """(float | None, ok). Acepta número, '$  5,066,954,593.46', '$  - 0',
    '5.066.954.593,46' y '(1.234,00)' como negativo contable."""
    if isinstance(v, bool):
        return None, False
    if isinstance(v, (int, float)):
        return (None, False) if pd.isna(v) else (float(v), True)
    s = _txt(v)
    if not s:
        return None, False
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"[^\d.,\-]", "", s)
    if not s or s in ("-", ".", ",", "-.", "-,"):
        return None, False
    if "," in s and "." in s:
        s = s.replace(",", "") if s.rfind(".") > s.rfind(",") else s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", "") if re.fullmatch(r"-?\d{1,3}(?:,\d{3})+", s) else s.replace(",", ".")
    elif "." in s:
        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", s):
            s = s.replace(".", "")
    try:
        x = float(s)
    except ValueError:
        return None, False
    x = -abs(x) if neg else x
    return (0.0 if x == 0 else x), True


def detectar_orden_fecha(valores) -> tuple[str, str]:
    """('MDY'|'DMY'|'AMBIGUO', motivo). Nunca adivina en silencio."""
    prim, seg = [], []
    for v in valores:
        s = _txt(v)
        m = re.match(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})$", s)
        if m:
            prim.append(int(m.group(1)))
            seg.append(int(m.group(2)))
    if not prim:
        return "MDY", "fechas ya en formato de fecha (no texto ambiguo)"
    if max(seg) > 12:
        return "MDY", f"hay un segundo componente {max(seg)} > 12 → mes/día/año"
    if max(prim) > 12:
        return "DMY", f"hay un primer componente {max(prim)} > 12 → día/mes/año"
    return "AMBIGUO", "todos los componentes son ≤ 12: confirma el formato abajo"


def parse_fecha(v, orden: str = "MDY"):
    """(date | None, ok)."""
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
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s):
        d = pd.to_datetime(s, errors="coerce")
    else:
        d = pd.to_datetime(s, errors="coerce", dayfirst=(orden == "DMY"))
    return (None, False) if pd.isna(d) else (d.date(), True)


# ------------------------------------------------------------------ lectura
def leer_excel(fuente) -> pd.DataFrame:
    if isinstance(fuente, (bytes, bytearray)):
        fuente = io.BytesIO(fuente)
    try:
        xl = pd.ExcelFile(fuente)
    except Exception as e:
        raise ValueError(f"No se pudo abrir el archivo. Debe ser un .xlsx válido ({e}).")
    hoja = next((h for h in xl.sheet_names if _norm(h) in ("saldos", "saldos_bancarios")), xl.sheet_names[0])
    df = xl.parse(hoja, dtype=object)

    ren = {}
    for c in df.columns:
        n = _norm(c)
        for oficial, alias in _ALIAS.items():
            if n in alias and oficial not in ren.values():
                ren[c] = oficial
                break
    df = df.rename(columns=ren)
    faltan = [c for c in OBLIGATORIAS if c not in df.columns]
    if faltan:
        raise ValueError(f"En la hoja «{hoja}» faltan las columnas: {', '.join(faltan)}. "
                         "Descarga la plantilla y copia tus datos sin cambiar los encabezados.")
    for c in COLUMNAS:
        if c not in df.columns:
            df[c] = None
    df = df[COLUMNAS].copy()
    df["_fila"] = df.index + 2
    vacias = df[OBLIGATORIAS].map(lambda x: _txt(x) == "").all(axis=1)
    return df[~vacias].reset_index(drop=True)


# ------------------------------------------------------------------ clasificación
_ETIQ = {"NUEVO": "🟢 Nuevo", "SIN_CAMBIO": "⏭️ Sin cambio", "CAMBIO": "🟡 Corrección",
         "ERROR": "🔴 Error", "OMITIDA": "⚪ Omitida"}


def _clave(fecha, banco, tipo, cuenta):
    return (fecha, normalizar_banco(banco), normalizar_tipo(tipo), _txt(cuenta))


def clasificar(df, existentes, orden_fecha="MDY", hoy=None):
    """
    existentes : DataFrame con fecha, banco, tipo_cuenta, cuenta, valor (lo que hay en BD)
    Devuelve (resumen, registros). registros trae lo que se insertará/actualizará.
    """
    hoy = hoy or date.today()
    prev = {}
    if existentes is not None and len(existentes):
        for _, r in existentes.iterrows():
            f, ok = parse_fecha(r["fecha"], orden_fecha)
            if f is None:
                continue
            v, _ = parse_valor(r["valor"])
            prev[_clave(f, r["banco"], r["tipo_cuenta"], r.get("cuenta"))] = float(v or 0.0)

    filas, regs, vistos = [], [], {}
    for _, r in df.iterrows():
        fila = int(r["_fila"])
        errs, avisos = [], []
        fecha, ok_f = parse_fecha(r["fecha"], orden_fecha)
        banco = normalizar_banco(r["banco"])
        tipo = normalizar_tipo(r["tipo_cuenta"])
        cuenta = _txt(r["cuenta"])
        valor, ok_v = parse_valor(r["valor"])

        if not ok_f or fecha is None:
            errs.append("Fecha inválida o vacía.")
        elif fecha > hoy + timedelta(days=1):
            errs.append(f"Fecha futura ({fecha}).")
        elif fecha.year < 2015:
            errs.append(f"Fecha fuera de rango ({fecha}).")
        if not banco:
            errs.append("Banco obligatorio.")
        if not tipo:
            errs.append("Tipo de cuenta obligatorio.")
        if not ok_v or valor is None:
            errs.append("Valor inválido o vacío.")

        clave = _clave(fecha, banco, tipo, cuenta) if fecha else None
        if clave is not None:
            if clave in vistos:
                errs.append(f"Llave repetida en el archivo (también en la fila {vistos[clave]}). "
                            "Si son dos cuentas distintas del mismo banco y tipo, usa la columna «cuenta».")
            elif not errs:
                vistos[clave] = fila

        if errs:
            estado, anterior, dif = "ERROR", None, None
        elif clave in prev:
            anterior = prev[clave]
            dif = valor - anterior
            estado = "SIN_CAMBIO" if abs(dif) < 0.005 else "CAMBIO"
        else:
            estado, anterior, dif = "NUEVO", None, None

        if estado in ("NUEVO", "CAMBIO"):
            regs.append({"fila": fila, "fecha": fecha, "banco": banco, "tipo_cuenta": tipo,
                         "cuenta": cuenta, "valor": float(valor), "entidad": entidad_de(banco),
                         "estado": estado, "valor_anterior": anterior})

        filas.append({"Fila Excel": fila, "Estado": _ETIQ[estado], "Fecha": fecha,
                      "Banco": banco, "Entidad": entidad_de(banco), "Tipo": tipo,
                      "Cuenta": cuenta or "—",
                      "Valor en BD": anterior, "Valor Excel": valor, "Diferencia": dif,
                      "Detalle": " · ".join(errs + avisos), "_estado": estado})

    cols = ["Fila Excel", "Estado", "Fecha", "Banco", "Entidad", "Tipo", "Cuenta",
            "Valor en BD", "Valor Excel", "Diferencia", "Detalle", "_estado"]
    return pd.DataFrame(filas, columns=cols), regs


# ------------------------------------------------------------------ anomalías
def anomalias(regs, existentes, umbral_pct=35.0, umbral_abs=500_000_000.0):
    """Avisos que el Excel no detecta. Devuelve lista de dicts(nivel, titulo, detalle)."""
    out = []
    if not regs:
        return out
    ex = existentes if existentes is not None else pd.DataFrame(
        columns=["fecha", "banco", "tipo_cuenta", "cuenta", "valor"])
    if len(ex):
        ex = ex.copy()
        ex["_f"] = pd.to_datetime(ex["fecha"], errors="coerce").dt.date
        ex["_k"] = [_clave(f, b, t, c) for f, b, t, c in
                    zip(ex["_f"], ex["banco"], ex["tipo_cuenta"], ex.get("cuenta", ""))]
        ex["_v"] = [parse_valor(v)[0] or 0.0 for v in ex["valor"]]

    fechas_archivo = sorted({r["fecha"] for r in regs})

    # 1) Corte incompleto: falta un banco/tipo que sí estaba en el último corte de BD
    if len(ex):
        ult_bd = max(ex["_f"].dropna())
        esperado = {(normalizar_banco(b), normalizar_tipo(t), _txt(c))
                    for b, t, c in zip(ex.loc[ex["_f"] == ult_bd, "banco"],
                                       ex.loc[ex["_f"] == ult_bd, "tipo_cuenta"],
                                       ex.loc[ex["_f"] == ult_bd, "cuenta"])}
        for f in fechas_archivo:
            presente = {(r["banco"], r["tipo_cuenta"], r["cuenta"]) for r in regs if r["fecha"] == f}
            faltan = sorted(esperado - presente)
            if faltan and len(presente) < len(esperado):
                out.append(dict(nivel="alto", titulo=f"Corte incompleto del {f:%d/%m/%Y}",
                                detalle="No vienen: " + ", ".join(f"{b} · {t}" for b, t, _ in faltan[:8])
                                + ". El total consolidado caería artificialmente."))

    # 2) Salto brusco / error de ceros  ·  3) Idéntico al anterior  ·  5) Cero o negativo
    for r in regs:
        k = _clave(r["fecha"], r["banco"], r["tipo_cuenta"], r["cuenta"])
        ref = None
        if len(ex):
            mismo = ex[(ex["_k"].map(lambda x: x[1:] == k[1:])) & (ex["_f"] < r["fecha"])]
            if len(mismo):
                ref = float(mismo.sort_values("_f").iloc[-1]["_v"])
        v = r["valor"]
        et = f"{r['banco']} · {r['tipo_cuenta']}"
        if v == 0:
            out.append(dict(nivel="medio", titulo=f"Saldo en $0 — {et}",
                            detalle=f"{r['fecha']:%d/%m/%Y}: confirma si la cuenta está en cero o la celda quedó sin diligenciar."))
        elif v < 0:
            out.append(dict(nivel="medio", titulo=f"Saldo negativo — {et}",
                            detalle=f"{r['fecha']:%d/%m/%Y}: ${v:,.2f}. Confirma si es sobregiro real."))
        if ref is not None and ref > 0:
            pct = (v / ref - 1.0) * 100.0
            razon = v / ref
            if razon >= 10 or razon <= 0.1:
                out.append(dict(nivel="alto", titulo=f"Posible error de ceros — {et}",
                                detalle=f"Pasó de ${ref:,.0f} a ${v:,.0f} (×{razon:,.2f}). "
                                        "Revisa si se digitó un cero de más o de menos."))
            elif abs(pct) >= umbral_pct and abs(v - ref) >= umbral_abs:
                out.append(dict(nivel="medio", titulo=f"Variación fuerte — {et}",
                                detalle=f"{pct:+.1f}% (${v - ref:+,.0f}) frente al último corte. "
                                        "Confirma que el movimiento es real."))
            elif abs(v - ref) < 0.005:
                out.append(dict(nivel="info", titulo=f"Saldo idéntico al corte anterior — {et}",
                                detalle="Variación $0. En cuentas operativas puede indicar que no se actualizó la celda."))

    # 4) Huecos de fechas (fines de semana y festivos son esperados: es informativo)
    todas = sorted(set(fechas_archivo) | (set(ex["_f"].dropna()) if len(ex) else set()))
    for a, b in zip(todas, todas[1:]):
        dias = (b - a).days
        if dias > 3:
            out.append(dict(nivel="info", titulo=f"{dias - 1} día(s) sin reporte",
                            detalle=f"Entre {a:%d/%m/%Y} y {b:%d/%m/%Y}. "
                                    "Puede ser fin de semana o festivo: no se inventan valores."))

    # 6) CANJE que coincide con otra cuenta de la misma entidad (riesgo de doble conteo)
    for f in fechas_archivo:
        del_dia = [r for r in regs if r["fecha"] == f]
        for r in del_dia:
            if r["tipo_cuenta"] != TIPO_CANJE or r["valor"] <= 0:
                continue
            for o in del_dia:
                if (o is not r and o["entidad"] == r["entidad"]
                        and o["tipo_cuenta"] != TIPO_CANJE
                        and abs(o["valor"] - r["valor"]) < 0.005):
                    out.append(dict(nivel="alto", titulo=f"CANJE coincide con otra cuenta — {r['entidad']}",
                                    detalle=f"{f:%d/%m/%Y}: CANJE ${r['valor']:,.2f} es idéntico a "
                                            f"{o['banco']} · {o['tipo_cuenta'].replace('CANJE','')}. "
                                            "Podría ser el mismo dinero contado dos veces."))
    return out


# ------------------------------------------------------------------ importación
class ErrorFila(Exception):
    def __init__(self, fila, original):
        self.fila, self.original = fila, original
        super().__init__(f"Fila {fila}: {original}")

    def mensaje_amigable(self):
        return f"Fila {self.fila}: {self.original}"


def importar(con, regs, auditar, usuario, nombre_usuario=None, rol=None,
             archivo="", motivo=None):
    """UPSERT + auditoría en la MISMA transacción. NO hace commit: lo hace quien llama."""
    from sqlalchemy import text
    n_new = n_upd = 0
    for r in regs:
        if r["estado"] == "CAMBIO" and not (motivo and motivo.strip()):
            raise ErrorFila(r["fila"], "hay correcciones sobre datos existentes: escribe el motivo.")
        try:
            prev = con.execute(text("""
                SELECT id, valor FROM app.saldos_bancarios
                WHERE fecha=:f AND banco=:b AND tipo_cuenta=:t AND cuenta=:c
            """), {"f": r["fecha"], "b": r["banco"], "t": r["tipo_cuenta"], "c": r["cuenta"]}).fetchone()

            if prev is None:
                con.execute(text("""
                    INSERT INTO app.saldos_bancarios
                        (fecha, banco, tipo_cuenta, cuenta, valor, entidad, cargado_por)
                    VALUES (:f,:b,:t,:c,:v,:e,:u)
                """), {"f": r["fecha"], "b": r["banco"], "t": r["tipo_cuenta"], "c": r["cuenta"],
                       "v": r["valor"], "e": r["entidad"], "u": usuario})
                accion, antes, n_new = "CREATE", None, n_new + 1
            elif abs(float(prev[1]) - r["valor"]) < 0.005:
                continue
            else:
                con.execute(text("""
                    UPDATE app.saldos_bancarios
                    SET valor=:v, entidad=:e, cargado_por=:u, actualizado_en=now()
                    WHERE id=:i
                """), {"v": r["valor"], "e": r["entidad"], "u": usuario, "i": prev[0]})
                accion, antes, n_upd = "UPDATE", float(prev[1]), n_upd + 1

            auditar(con, dict(fecha=r["fecha"], banco=r["banco"], tipo_cuenta=r["tipo_cuenta"],
                              cuenta=r["cuenta"], accion=accion, valor_anterior=antes,
                              valor_nuevo=r["valor"], motivo=(motivo or None), usuario=usuario,
                              nombre_usuario=nombre_usuario, rol=rol, archivo=archivo))
        except ErrorFila:
            raise
        except Exception as e:
            raise ErrorFila(r["fila"], e) from e

    auditar(con, dict(fecha=None, banco=None, tipo_cuenta=None, cuenta=None, accion="IMPORT",
                      valor_anterior=None, valor_nuevo=None,
                      motivo=f"{n_new} nuevos · {n_upd} corregidos", usuario=usuario,
                      nombre_usuario=nombre_usuario, rol=rol, archivo=archivo))
    return n_new, n_upd


# ------------------------------------------------------------------ plantilla
def plantilla_bytes(bancos_sugeridos=None) -> bytes:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame(columns=COLUMNAS).to_excel(xw, index=False, sheet_name="saldos")
        ws = xw.sheets["saldos"]
        for i in range(1, len(COLUMNAS) + 1):
            c = ws.cell(row=1, column=i)
            c.fill = PatternFill("solid", fgColor="0F3D2E")
            c.font = Font(bold=True, color="FFFFFF")
            c.alignment = Alignment(horizontal="center")
        ws.freeze_panes = "A2"
        for col, w in zip("ABCDE", (14, 34, 20, 22, 20)):
            ws.column_dimensions[col].width = w
        for r in range(2, 1001):
            ws[f"A{r}"].number_format = "YYYY-MM-DD"
            ws[f"D{r}"].number_format = "#,##0.00"
        dv = DataValidation(type="list",
                            formula1='"CORRIENTE,AHORROS,CANJE,RENTA LIQUIDEZ,FIDUCIA,CDT"',
                            allow_blank=True, showErrorMessage=True)
        ws.add_data_validation(dv); dv.add("C2:C1000")

        pd.DataFrame([
            ("fecha", "SÍ", "Fecha del extracto (la del informe). AAAA-MM-DD o M/D/AA.", "2026-12-10"),
            ("banco", "SÍ", "Nombre tal como aparece en el extracto. Los puntos de recaudo van separados.", "BANCO CAJA SOCIAL - HYATT"),
            ("tipo_cuenta", "SÍ", "Desplegable: CORRIENTE, AHORROS, CANJE, RENTA LIQUIDEZ…", "CORRIENTE"),
            ("valor", "SÍ", "Saldo. Acepta $  1,234,567.89 y también 1.234.567,89. Vacío = error.", "431121305.33"),
            ("cuenta", "No", "Solo si un banco tiene DOS cuentas del mismo tipo: alias o últimos 4 dígitos.", "4512"),
        ], columns=["campo", "obligatorio", "qué escribir", "ejemplo"]).to_excel(
            xw, index=False, sheet_name="ayuda")
        xw.sheets["ayuda"].column_dimensions["C"].width = 88

        if bancos_sugeridos:
            pd.DataFrame({"banco": sorted(set(bancos_sugeridos))}).to_excel(
                xw, index=False, sheet_name="bancos_conocidos")
    return buf.getvalue()