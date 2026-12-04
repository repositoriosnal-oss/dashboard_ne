# -*- coding: utf-8 -*-
"""
TALENTO HUMANO — Carga masiva de colaboradores (lógica pura, SIN Streamlit).

Se separa de la vista para poder probarla sin base de datos ni interfaz:

    leer_excel()      lee el .xlsx tolerando encabezados distintos, cédulas como número,
                      fechas como texto o como serial de Excel.
    validar()         valida fila por fila y devuelve (tabla_para_mostrar, registros_importables).
    plantilla_bytes() genera la plantilla (en blanco o pre-llenada con los ejecutivos de SAP).
    importar()        inserta TODO el lote en una sola transacción (todo o nada).

Convenciones del módulo de Colaboradores que se respetan aquí:
    * cédula: solo dígitos, 5 a 12.
    * EJECOM (Ejecutivos Comerciales): la identidad comercial es el SlpCode de SAP; un SlpCode
      solo puede estar vinculado a UN colaborador.
    * Prueba: si no se dan fechas, inicio = fecha de ingreso y fin = inicio + 60 días
      (igual que el formulario individual).
"""
import io
import re
import unicodedata
from datetime import date, datetime, timedelta

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

SLP_EXCLUIDOS = (-1, 0)          # marcadores de SAP para "sin vendedor"
ALM_EJECOM = "EJECOM"
CARGO_EJECUTIVO = "Ejecutivo Comercial"
DIAS_PRUEBA = 60

# Columnas de la plantilla, en orden.
COLUMNAS = ["cedula", "nombre", "almacen", "cargo", "fecha_ingreso",
            "en_periodo_prueba", "prueba_inicio", "prueba_fin", "slp_code"]
OBLIGATORIAS = ["cedula", "nombre", "almacen", "cargo", "fecha_ingreso"]

# Encabezados que se aceptan además del nombre oficial (ya normalizados: sin tildes, minúscula, "_").
_ALIAS = {
    "cedula": {"cedula", "cc", "documento", "identificacion", "numero_de_cedula", "nro_cedula", "no_cedula"},
    "nombre": {"nombre", "nombres", "nombre_completo", "colaborador", "empleado"},
    "almacen": {"almacen", "almacen_codigo", "punto", "punto_de_venta", "sede"},
    "cargo": {"cargo", "puesto"},
    "fecha_ingreso": {"fecha_ingreso", "fecha_de_ingreso", "ingreso"},
    "en_periodo_prueba": {"en_periodo_prueba", "periodo_de_prueba", "en_prueba", "prueba"},
    "prueba_inicio": {"prueba_inicio", "inicio_prueba", "inicio_periodo_prueba"},
    "prueba_fin": {"prueba_fin", "fin_prueba", "fin_periodo_prueba"},
    "slp_code": {"slp_code", "slpcode", "slp", "codigo_sap", "cod_sap", "codigo_vendedor"},
}
_SI = {"SI", "S", "SÍ", "YES", "Y", "TRUE", "1", "X"}
_NO = {"NO", "N", "FALSE", "0", ""}


# ------------------------------------------------------------------
# Utilidades de texto / fechas
# ------------------------------------------------------------------
def _norm(s) -> str:
    """'Fecha de Ingreso ' -> 'fecha_de_ingreso' (sin tildes, minúscula, guion bajo)."""
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower().strip()
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def _txt(v) -> str:
    """Celda -> texto limpio. NaN/None/NaT -> ''."""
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
    """'1.020.304.050' / '1020304050.0' / ' 1020 304050 ' -> '1020304050'.
    Deja intacto lo que no pueda interpretar con seguridad (para que la validación lo rechace)."""
    s = _txt(v)
    if not s:
        return ""
    if re.fullmatch(r"\d+\.0+", s):                  # Excel la guardó como número decimal
        return s.split(".")[0]
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):      # separador de miles
        return re.sub(r"[.,]", "", s)
    return re.sub(r"\s", "", s)


def _cedula_ok(c: str) -> bool:
    return re.fullmatch(r"\d{5,12}", c or "") is not None

def _es_notacion_cientifica(s: str) -> bool:
    return re.fullmatch(r"\d+(?:\.\d+)?[eE][+-]?\d+", s or "") is not None

def parse_fecha(v):
    """Devuelve (date | None, ok). ok=False si hay texto pero no se pudo interpretar.
    Acepta datetime/Timestamp, 'AAAA-MM-DD', 'DD/MM/AAAA' (día primero) y serial de Excel."""
    if v is pd.NaT:
        return None, True
    if isinstance(v, (datetime, pd.Timestamp)):
        return (None, True) if pd.isna(v) else (v.date(), True)
    if isinstance(v, date):
        return v, True
    s = _txt(v)
    if not s:
        return None, True
    if re.fullmatch(r"\d+(\.0+)?", s) and 20000 < float(s) < 80000:      # serial de Excel
        return (datetime(1899, 12, 30) + timedelta(days=int(float(s)))).date(), True
    if re.match(r"\d{4}-\d{1,2}-\d{1,2}", s):
        d = pd.to_datetime(s, errors="coerce")
    else:
        d = pd.to_datetime(s, errors="coerce", dayfirst=True)
    return (None, False) if pd.isna(d) else (d.date(), True)


def _slp_int(v):
    """Devuelve (int | None, ok)."""
    s = _txt(v)
    if not s:
        return None, True
    if re.fullmatch(r"-?\d+(\.0+)?", s):
        return int(float(s)), True
    return None, False


# ------------------------------------------------------------------
# 1) Lectura del Excel
# ------------------------------------------------------------------
def leer_excel(fuente) -> pd.DataFrame:
    """Lee el archivo y devuelve un DataFrame con COLUMNAS + '_fila' (número de fila en Excel).
    `fuente`: bytes o archivo. Lanza ValueError con un mensaje entendible si no sirve."""
    if isinstance(fuente, (bytes, bytearray)):
        fuente = io.BytesIO(fuente)
    try:
        xl = pd.ExcelFile(fuente)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"No se pudo abrir el archivo. Debe ser un .xlsx válido ({e}).")
    hoja = next((h for h in xl.sheet_names if _norm(h) == "colaboradores"), xl.sheet_names[0])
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
        raise ValueError(
            f"En la hoja «{hoja}» faltan las columnas: {', '.join(faltan)}. "
            "Descarga la plantilla y copia tus datos en ella sin cambiar los encabezados.")
    for c in COLUMNAS:
        if c not in df.columns:
            df[c] = None
    df = df[COLUMNAS].copy()
    df["_fila"] = df.index + 2                     # +1 por el encabezado, +1 porque Excel empieza en 1
    vacias = df[COLUMNAS].map(lambda x: _txt(x) == "").all(axis=1)
    return df[~vacias].reset_index(drop=True)


# ------------------------------------------------------------------
# 2) Validación
# ------------------------------------------------------------------
def validar(df, almacenes, cargos, cedulas_existentes, catalogo_sap=None,
            permitir_sin_vinculo=False, hoy=None):
    """
    Valida cada fila. Devuelve (resultado, registros):
      resultado : DataFrame para mostrar (una fila por fila del Excel) con la columna '_estado'
                  en {LISTA, AVISO, ERROR, OMITIDA}.
      registros : lista de dicts importables (estados LISTA y AVISO), con las claves que usa importar().

    almacenes            [(codigo, nombre), ...]
    cargos               [str, ...]
    cedulas_existentes   set[str] de cédulas que ya están en rrhh.colaboradores
    catalogo_sap         DataFrame de catalogo_ejecutivos_sap() (slp_code, nombre_sap, cedula_sap,
                         vinculado, nombre_rrhh). None/vacío = no hay catálogo.
    permitir_sin_vinculo si False, un EJECOM sin slp_code es ERROR (igual que el formulario, que
                         exige confirmar "aún no tiene ventas en SAP").
    """
    hoy = hoy or date.today()
    alm_map = {}
    for cod, nom in almacenes:
        alm_map[_norm(cod)] = cod
        alm_map[_norm(nom)] = cod
    cargo_map = {_norm(c): c for c in cargos}

    sap = {}
    if catalogo_sap is not None and len(catalogo_sap):
        for _, r in catalogo_sap.iterrows():
            sap[int(r["slp_code"])] = r
    cat_vacio = not sap

    vistos_ced, vistos_slp = {}, {}
    filas, registros = [], []

    for _, r in df.iterrows():
        fila = int(r["_fila"])
        errs, avisos = [], []

        ced = _limpiar_cedula(r["cedula"])
        nom = " ".join(_txt(r["nombre"]).split())
        alm_txt, car_txt = _txt(r["almacen"]), _txt(r["cargo"])
        ing_raw = r["fecha_ingreso"]

        # --- Fila sin diligenciar (p. ej. ejecutivos pre-llenados que no son ingresos nuevos) ---
        if not ced and _txt(ing_raw) == "":
            filas.append(_fila_res(fila, "OMITIDA", ced, nom, alm_txt, car_txt, None, "", None,
                                   "Sin cédula ni fecha de ingreso: no se importa."))
            continue

        # --- SlpCode ---
        slp, slp_ok = _slp_int(r["slp_code"])
        if not slp_ok:
            errs.append("slp_code debe ser un número (el SlpCode de SAP).")
        info = None
        if slp is not None:
            if slp in SLP_EXCLUIDOS:
                errs.append(f"SlpCode {slp} es un marcador vacío de SAP, no un ejecutivo.")
            elif cat_vacio:
                errs.append("No hay catálogo de ejecutivos de SAP para validar el SlpCode: sincroniza SAP "
                            "o deja slp_code en blanco y vincúlalo después.")
            elif slp not in sap:
                errs.append(f"SlpCode {slp} no aparece entre los ejecutivos de SAP (EJECOM).")
            else:
                info = sap[slp]
                if bool(info["vinculado"]):
                    errs.append(f"SlpCode {slp} ya está vinculado a {info.get('nombre_rrhh')}.")
            if slp in vistos_slp:
                errs.append(f"SlpCode {slp} repetido (también en la fila {vistos_slp[slp]}).")

        # --- Almacén / cargo (con inferencia para ejecutivos) ---
        alm = alm_map.get(_norm(alm_txt)) if alm_txt else None
        car = cargo_map.get(_norm(car_txt)) if car_txt else None
        if not alm_txt and (slp is not None or car == CARGO_EJECUTIVO):
            alm = ALM_EJECOM
            avisos.append("Almacén asumido: EJECOM.")
        elif alm_txt and alm is None:
            errs.append(f"Almacén «{alm_txt}» no existe. Usa el código (ej. ALM128) o el nombre del catálogo.")
        elif not alm_txt:
            errs.append("Almacén obligatorio.")
        if not car_txt and alm == ALM_EJECOM:
            car = CARGO_EJECUTIVO
            avisos.append("Cargo asumido: Ejecutivo Comercial.")
        elif car_txt and car is None:
            errs.append(f"Cargo «{car_txt}» no existe. Opciones: {', '.join(cargos)}.")
        elif not car_txt:
            errs.append("Cargo obligatorio.")

        if slp is not None and alm and alm != ALM_EJECOM:
            errs.append("El SlpCode solo aplica a ejecutivos comerciales (almacén EJECOM).")
        if alm == ALM_EJECOM and car and car != CARGO_EJECUTIVO:
            avisos.append(f"Revisa: en EJECOM lo habitual es «{CARGO_EJECUTIVO}» (puesto: {car}).")
        if alm and alm != ALM_EJECOM and car == CARGO_EJECUTIVO:
            avisos.append(f"Revisa: «{CARGO_EJECUTIVO}» normalmente va en EJECOM (almacén: {alm}).")
        if alm == ALM_EJECOM and slp is None:
            if permitir_sin_vinculo:
                avisos.append("Sin vínculo SAP: no recibirá bono hasta vincularlo en "
                              "Editar / Movimientos ▸ Vínculo con SAP.")
            else:
                errs.append("Ejecutivo sin slp_code: indica el SlpCode de SAP, o marca "
                            "«Permitir ejecutivos sin vínculo SAP».")

        # --- Autocompletar desde SAP (nombre / cédula) ---
        if info is not None:
            if not nom:
                nom = " ".join(str(info["nombre_sap"]).split())
                avisos.append("Nombre tomado de SAP.")
            ced_sap = _limpiar_cedula(info.get("cedula_sap"))
            if not ced and _cedula_ok(ced_sap):
                ced = ced_sap
                avisos.append("Cédula tomada de SAP.")

        # --- Cédula ---
        if not ced:
            errs.append("Cédula obligatoria.")
        elif _es_notacion_cientifica(ced):
            errs.append("La cédula quedó en notación científica: formatea la columna como Texto.")
        elif not _cedula_ok(ced):
            errs.append("Cédula inválida (solo números, 5 a 12 dígitos).")
        else:
            if ced in cedulas_existentes:
                errs.append("La cédula ya existe: edítala en «Editar / Movimientos».")
            if ced in vistos_ced:
                errs.append(f"Cédula repetida (también en la fila {vistos_ced[ced]}).")

        if not nom:
            errs.append("Nombre obligatorio.")

        # --- Fechas ---
        ing, ok = parse_fecha(ing_raw)
        if not ok or ing is None:
            errs.append("fecha_ingreso inválida o vacía (usa AAAA-MM-DD o DD/MM/AAAA).")
            ing = None
        elif ing.year < 1990 or ing > hoy + timedelta(days=366):
            errs.append(f"fecha_ingreso fuera de rango ({ing}).")
            ing = None
        elif ing > hoy:
            avisos.append(f"Fecha de ingreso futura ({ing}).")

        # --- Periodo de prueba ---
        marca = _txt(r["en_periodo_prueba"]).upper()
        if marca in _SI:
            pr = True
        elif marca in _NO:
            pr = False
        else:
            pr = False
            errs.append("en_periodo_prueba debe ser SI o NO.")
        pi, ok_pi = parse_fecha(r["prueba_inicio"])
        pf, ok_pf = parse_fecha(r["prueba_fin"])
        if pr:
            if not ok_pi:
                errs.append("prueba_inicio inválida.")
            if not ok_pf:
                errs.append("prueba_fin inválida.")
            if ok_pi and ok_pf and ing is not None:
                pi = pi or ing
                pf = pf or (pi + timedelta(days=DIAS_PRUEBA))
                if pi < ing:
                    errs.append("El inicio de la prueba no puede ser anterior al ingreso.")
                if pf <= pi:
                    errs.append("El fin de la prueba debe ser posterior al inicio.")
        else:
            if pi is not None or pf is not None:
                avisos.append("Fechas de prueba ignoradas (en_periodo_prueba = NO).")
            pi = pf = None

        # --- Resultado de la fila ---
        if errs:
            estado = "ERROR"
        else:
            estado = "AVISO" if avisos else "LISTA"
            if ced:
                vistos_ced[ced] = fila
            if slp is not None:
                vistos_slp[slp] = fila
            registros.append({"fila": fila, "ced": ced, "nom": nom, "alm": alm, "car": car,
                              "ing": ing, "pr": pr, "pi": pi, "pf": pf, "slp": slp})
        if errs and ced and _cedula_ok(ced):
            vistos_ced.setdefault(ced, fila)          # para detectar repetidas posteriores
        if errs and slp is not None and slp in sap and not bool(sap[slp]["vinculado"]):
            vistos_slp.setdefault(slp, fila)
        detalle = " · ".join(errs + avisos)
        filas.append(_fila_res(fila, estado, ced, nom, alm or alm_txt, car or car_txt, ing,
                               "SI" if pr else "NO", slp, detalle))

    res = pd.DataFrame(filas, columns=["Fila Excel", "Estado", "Cédula", "Nombre", "Almacén", "Cargo",
                                       "Ingreso", "Prueba", "SlpCode SAP", "Detalle", "_estado"])
    return res, registros


_ETIQUETA = {"LISTA": "✅ Lista", "AVISO": "⚠️ Con aviso", "ERROR": "❌ Error", "OMITIDA": "⏭️ Omitida"}


def _fila_res(fila, estado, ced, nom, alm, car, ing, prueba, slp, detalle):
    return {"Fila Excel": fila, "Estado": _ETIQUETA[estado], "Cédula": ced, "Nombre": nom,
            "Almacén": alm, "Cargo": car, "Ingreso": ing, "Prueba": prueba,
            "SlpCode SAP": slp, "Detalle": detalle, "_estado": estado}


# ------------------------------------------------------------------
# 3) Importación (una sola transacción: todo o nada)
# ------------------------------------------------------------------
def importar(con, registros, crear_colaborador, nueva_asignacion, auditar, archivo=""):
    """Inserta los registros validados. NO hace commit: lo hace quien llama (así puede hacer rollback
    si algo falla). Recibe las funciones de la vista para no duplicar reglas de negocio:
        crear_colaborador(con, dict) -> id
        nueva_asignacion(con, id, almacen, cargo, desde)
        auditar(tabla, registro_id, accion, antes, despues, con=con)
    Si una fila falla lanza ImportError_Fila con el número de fila de Excel."""
    n = 0
    for r in registros:
        try:
            cid = crear_colaborador(con, {
                "ced": r["ced"], "nom": r["nom"], "slp": r["slp"], "own": None, "por": None,
                "ing": r["ing"], "act": True, "alm": r["alm"], "car": r["car"],
                "pr": r["pr"], "pi": r["pi"], "pf": r["pf"], "fi": None})
            nueva_asignacion(con, cid, r["alm"], r["car"], r["ing"])
            auditar("colaboradores", cid, "CREAR", None,
                    {"cedula": r["ced"], "nombre": r["nom"], "almacen": r["alm"], "cargo": r["car"],
                     "slp_code": r["slp"], "origen": "carga masiva"}, con=con)
        except Exception as e:  # noqa: BLE001
            raise ErrorFila(r["fila"], e) from e
        n += 1
    auditar("colaboradores", "bulk", "IMPORT", None, {"archivo": archivo, "filas": n}, con=con)
    return n


class ErrorFila(Exception):
    """Falla al insertar una fila concreta del Excel."""
    def __init__(self, fila, original):
        self.fila, self.original = fila, original
        super().__init__(f"Fila {fila}: {original}")

    def mensaje_amigable(self):
        t = str(self.original)
        if "uq_colaboradores_slp_code" in t:
            return (f"Fila {self.fila}: ese ejecutivo de SAP ya fue vinculado a otro colaborador "
                    "mientras revisabas el archivo. Vuelve a subirlo.")
        if "colaboradores_cedula_key" in t or ("cedula" in t and "duplicate" in t.lower()):
            return f"Fila {self.fila}: la cédula ya existe (alguien la creó mientras revisabas). Vuelve a subir el archivo."
        return f"Fila {self.fila}: {t}"


# ------------------------------------------------------------------
# 4) Plantilla
# ------------------------------------------------------------------
def plantilla_bytes(almacenes, cargos, ejecutivos_libres=None, prellenar_ejecutivos=False) -> bytes:
    """Plantilla .xlsx. `ejecutivos_libres`: DataFrame del catálogo SAP sin vincular
    (slp_code, nombre_sap, cedula_sap, ultima_venta, pvp_12m). Con prellenar_ejecutivos=True la hoja
    'colaboradores' sale con una fila por ejecutivo (EJECOM, Ejecutivo Comercial, SlpCode y nombre de
    SAP): RRHH solo completa cédula y fecha de ingreso; las filas sin completar se omiten al subir."""
    libres = ejecutivos_libres if (ejecutivos_libres is not None and len(ejecutivos_libres)) else None
    n_filas = 1000
    filas = []
    if prellenar_ejecutivos and libres is not None:
        for _, e in libres.sort_values("nombre_sap").iterrows():
            # La cédula la aporta RRHH (SAP casi nunca la tiene): se deja en blanco a propósito, así una
            # fila sin completar se OMITE al subir en lugar de marcarse como error.
            filas.append({"cedula": None, "nombre": e["nombre_sap"],
                          "almacen": ALM_EJECOM, "cargo": CARGO_EJECUTIVO, "fecha_ingreso": None,
                          "en_periodo_prueba": "NO", "prueba_inicio": None, "prueba_fin": None,
                          "slp_code": int(e["slp_code"])})
        n_filas = max(n_filas, len(filas) + 50)

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        pd.DataFrame(filas, columns=COLUMNAS).to_excel(xw, index=False, sheet_name="colaboradores")
        ws = xw.sheets["colaboradores"]

        enc = PatternFill("solid", fgColor="1F4E78")
        for i, c in enumerate(COLUMNAS, start=1):
            cel = ws.cell(row=1, column=i)
            cel.fill, cel.font = enc, Font(bold=True, color="FFFFFF")
            cel.alignment = Alignment(horizontal="center", vertical="center")
        ws.freeze_panes = "A2"
        for col, w in zip("ABCDEFGHI", (16, 34, 14, 22, 15, 18, 15, 15, 12)):
            ws.column_dimensions[col].width = w

        # La cédula como TEXTO (Excel no la convierte a 1,02E+09) y las fechas con formato fijo.
        for r in range(2, n_filas + 1):
            ws[f"A{r}"].number_format = "@"
            for col in ("E", "G", "H"):
                ws[f"{col}{r}"].number_format = "YYYY-MM-DD"

        def _lista(valores, rango, titulo, bloquear=True):
            dv = DataValidation(type="list", formula1='"' + ",".join(valores) + '"', allow_blank=True,
                                showErrorMessage=True, errorTitle=titulo,
                                error="Elige un valor de la lista.")
            if not bloquear:
                dv.errorStyle = "warning"
            ws.add_data_validation(dv)
            dv.add(rango)

        _lista([c for c, _ in almacenes], f"C2:C{n_filas}", "Almacén")
        _lista(list(cargos), f"D2:D{n_filas}", "Cargo")
        _lista(["SI", "NO"], f"F2:F{n_filas}", "Periodo de prueba")

        if libres is not None:
            dv = DataValidation(type="list", allow_blank=True, showErrorMessage=True,
                                errorStyle="warning", errorTitle="SlpCode",
                                error="Ese SlpCode no está en la hoja ejecutivos_sap_sin_vincular.",
                                formula1=f"ejecutivos_sap_sin_vincular!$A$2:$A${len(libres) + 1}")
            ws.add_data_validation(dv)
            dv.add(f"I2:I{n_filas}")

        ayuda = pd.DataFrame([
            ("cedula", "SÍ", "Solo números, 5 a 12 dígitos. Sin puntos ni espacios.", "1020304050"),
            ("nombre", "SÍ*", "Nombre completo. *En ejecutivos con slp_code puede ir vacío: se toma de SAP.", "Ana María Pérez"),
            ("almacen", "SÍ*", "Código del almacén (desplegable). *Se asume EJECOM si hay slp_code.", "ALM128"),
            ("cargo", "SÍ*", "Cargo (desplegable). *Se asume Ejecutivo Comercial si el almacén es EJECOM.", "Vendedor 1"),
            ("fecha_ingreso", "SÍ", "AAAA-MM-DD (también se acepta DD/MM/AAAA).", "2026-12-01"),
            ("en_periodo_prueba", "No", "SI o NO. Vacío = NO.", "SI"),
            ("prueba_inicio", "No", f"Solo si hay prueba. Vacío = fecha de ingreso.", "2026-12-01"),
            ("prueba_fin", "No", f"Solo si hay prueba. Vacío = inicio + {DIAS_PRUEBA} días.", "2027-01-30"),
            ("slp_code", "Solo EJECOM", "SlpCode del ejecutivo en SAP (hoja ejecutivos_sap_sin_vincular). "
                                        "Vincula al colaborador con sus ventas para el bono.", "42"),
        ], columns=["campo", "obligatorio", "qué escribir", "ejemplo"])
        ayuda.to_excel(xw, index=False, sheet_name="ayuda")
        xw.sheets["ayuda"].column_dimensions["C"].width = 90
        xw.sheets["ayuda"].column_dimensions["D"].width = 18

        pd.DataFrame({"almacen_codigo": [c for c, _ in almacenes],
                      "almacen_nombre": [n for _, n in almacenes]}).to_excel(
            xw, index=False, sheet_name="catalogo_almacenes")
        pd.DataFrame({"cargo": list(cargos)}).to_excel(xw, index=False, sheet_name="catalogo_cargos")

        if libres is not None:
            cols = [c for c in ("slp_code", "nombre_sap", "cedula_sap", "ultima_venta", "pvp_12m")
                    if c in libres.columns]
            out = libres.sort_values("nombre_sap")[cols].copy()
            if "ultima_venta" in out:
                out["ultima_venta"] = pd.to_datetime(out["ultima_venta"], errors="coerce").dt.strftime("%Y-%m-%d")
            out.to_excel(xw, index=False, sheet_name="ejecutivos_sap_sin_vincular")
            xw.sheets["ejecutivos_sap_sin_vincular"].column_dimensions["B"].width = 36
    return buf.getvalue()
