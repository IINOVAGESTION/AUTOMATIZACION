"""
core/manifiesto_provisional.py — Genera un PDF de MANIFIESTO PROVISIONAL con
la misma distribución (casillas, orden y textos) del Manifiesto Electrónico de
Carga original, para usarlo cuando el RNDC no responde y no se puede bajar el
original.

IMPORTANTE (a propósito):
  - NO lleva el escudo del Ministerio de Transporte ni de la Supertransporte,
    NO lleva código QR, NO trae número de "Autorización" y NO repite el texto
    legal de autenticidad del RNDC: esas cosas solo las da el RNDC al registrar
    el manifiesto de verdad. En su lugar sale una marca de agua "PROVISIONAL" y
    una leyenda que dice que debe registrarse en el RNDC apenas vuelva el servicio.
  - No se conecta al RNDC para nada: arma el PDF solo con los datos que se le pasan.
"""
import os
import re
import json
import threading
from datetime import datetime, timedelta


ANCHO_PAG, ALTO_PAG = 855.0, 612.0   # igual que el original (horizontal)
K = 72.0 / 130.0                      # medidas tomadas del original a 130 ppp (px -> puntos)

EMPRESA_POR_DEFECTO = {
    "nombre": "STARLIGHT CARGO S.A.S",
    "nit": "9020412810",
    "direccion": "DIAGONAL 21 NRO 51 54",
    "telefono": "3143592809",
    "ciudad": "CARTAGENA BOLIVAR",
}

LEYENDA_PROVISIONAL = (
    "DOCUMENTO PROVISIONAL generado por contingencia (el RNDC no estaba disponible). "
    "NO reemplaza al Manifiesto Electrónico de Carga: debe registrarse en el RNDC apenas "
    "se restablezca el servicio. Sin número de autorización ni código QR del RNDC."
)

# ----------------------------------------------------------------------------
# Memoria de datos que el RNDC suele traer (marca, SOAT, direcciones...), para
# que la segunda vez que se usa la misma placa o cédula ya salgan llenos.
# ----------------------------------------------------------------------------
_candado = threading.Lock()


def _ruta_memoria():
    from .config import obtener_carpeta_programa
    return os.path.join(obtener_carpeta_programa(), "manifiesto_provisional_datos.json")


def leer_memoria():
    try:
        with open(_ruta_memoria(), "r", encoding="utf-8") as f:
            m = json.load(f)
    except Exception:
        m = {}
    m.setdefault("empresa", dict(EMPRESA_POR_DEFECTO))
    for k, val in EMPRESA_POR_DEFECTO.items():
        m["empresa"].setdefault(k, val)
    m.setdefault("terceros", {})
    m.setdefault("vehiculos", {})
    m.setdefault("nits", {})
    # Limpieza: la v4.26 llevó por error unos datos de PRUEBA dentro de este archivo
    # (un conductor y una placa de ejemplo); se quitan si siguen ahí tal cual.
    if (m["terceros"].get("1091661364") or {}).get("nombre") == "ELIECER QUINTERO ACOSTA":
        m["terceros"].pop("1091661364", None)
    if (m["vehiculos"].get("XWB624") or {}).get("marca") == "CHEVROLET":
        m["vehiculos"].pop("XWB624", None)
    return m


def guardar_memoria(m):
    with _candado:
        try:
            with open(_ruta_memoria(), "w", encoding="utf-8") as f:
                json.dump(m, f, ensure_ascii=False, indent=1)
        except Exception:
            pass


def _solo_alfanum(t):
    return re.sub(r"[^A-Za-z0-9]", "", t or "").upper()


def _solo_digitos(t):
    return re.sub(r"\D", "", t or "")


def recordar_datos(d):
    """Guarda lo escrito en este manifiesto para reutilizarlo después."""
    m = leer_memoria()
    if d.get("empresa"):
        m["empresa"].update({k: (v or "").strip() for k, v in d["empresa"].items() if k in EMPRESA_POR_DEFECTO})
    for clave in ("titular", "conductor", "conductor2"):
        t = d.get(clave) or {}
        doc = _solo_digitos(t.get("doc"))
        if doc and (t.get("nombre") or "").strip():
            m["terceros"][doc] = {k: (t.get(k) or "").strip() for k in
                                  ("nombre", "direccion", "telefono", "ciudad", "licencia")}
    placa = _solo_alfanum(d.get("placa"))
    if placa:
        m["vehiculos"][placa] = {k: (d.get(k) or "").strip() for k in
                                 ("marca", "configuracion", "peso_vacio", "peso_vacio_remolque",
                                  "soat_cia", "soat_poliza", "soat_venc")}
    for r in d.get("remesas", []):
        for lado in ("remitente", "destinatario"):
            nit = _solo_digitos(r.get(lado + "_doc"))
            nom = (r.get(lado + "_nombre") or "").strip()
            if nit and nom:
                m["nits"][nit] = nom
    guardar_memoria(m)


# ----------------------------------------------------------------------------
# Formato de números (igual que el original: 1.000.000.00) y valor en letras
# ----------------------------------------------------------------------------
def a_numero(texto):
    """'1.000.000', '$ 1,000,000', '1000000.00' -> 1000000 (entero). Vacío -> 0."""
    s = str(texto or "").strip()
    if not s:
        return 0
    # Si termina en ,dd o .dd con 1-2 decimales se descartan (los fletes son en pesos enteros)
    s = re.sub(r"[.,]\d{1,2}$", "", s) if re.search(r"[.,]\d{1,2}$", s) and not re.search(r"[.,]\d{3}$", s) else s
    d = _solo_digitos(s)
    return int(d) if d else 0


def formato_pesos(n):
    return f"{int(n):,}".replace(",", ".") + ".00"


_UNIDADES = ["", "UN", "DOS", "TRES", "CUATRO", "CINCO", "SEIS", "SIETE", "OCHO", "NUEVE", "DIEZ",
             "ONCE", "DOCE", "TRECE", "CATORCE", "QUINCE", "DIECISEIS", "DIECISIETE", "DIECIOCHO",
             "DIECINUEVE", "VEINTE", "VEINTIUN", "VEINTIDOS", "VEINTITRES", "VEINTICUATRO",
             "VEINTICINCO", "VEINTISEIS", "VEINTISIETE", "VEINTIOCHO", "VEINTINUEVE"]
_DECENAS = ["", "", "", "TREINTA", "CUARENTA", "CINCUENTA", "SESENTA", "SETENTA", "OCHENTA", "NOVENTA"]
_CENTENAS = ["", "CIENTO", "DOSCIENTOS", "TRESCIENTOS", "CUATROCIENTOS", "QUINIENTOS",
             "SEISCIENTOS", "SETECIENTOS", "OCHOCIENTOS", "NOVECIENTOS"]


def _menos_de_mil(n):
    if n == 100:
        return "CIEN"
    partes = []
    c, r = divmod(n, 100)
    if c:
        partes.append(_CENTENAS[c])
    if r < 30:
        if r:
            partes.append(_UNIDADES[r])
    else:
        dec, uni = divmod(r, 10)
        partes.append(_DECENAS[dec] + (" Y " + _UNIDADES[uni] if uni else ""))
    return " ".join(partes)


def numero_a_letras(n):
    n = int(n)
    if n == 0:
        return "CERO"
    partes = []
    millones, resto = divmod(n, 1_000_000)
    miles, unidades = divmod(resto, 1000)
    if millones:
        partes.append("UN MILLON" if millones == 1 else _menos_de_mil(millones) + " MILLONES")
    if miles:
        partes.append("MIL" if miles == 1 else _menos_de_mil(miles) + " MIL")
    if unidades:
        partes.append(_menos_de_mil(unidades))
    return " ".join(partes)


def valor_en_letras(n):
    n = int(n)
    letras = numero_a_letras(n)
    # "UN MILLON PESOS" / "DOS MILLONES DE PESOS" (de se usa cuando termina en millón/millones)
    sufijo = " DE PESOS" if n and n % 1_000_000 == 0 and n >= 2_000_000 else " PESOS"
    if n == 1_000_000:
        sufijo = " PESOS"   # igual que el original: "UN MILLON PESOS"
    return letras + sufijo


def calcular_valores(flete, retencion_fuente=1, ica_por_mil=9, con_fopat=False, anticipo=0):
    flete = a_numero(flete)
    anticipo = a_numero(anticipo)
    ica = round(flete * float(ica_por_mil) / 1000.0)
    fopat = round(flete * 0.001) if con_fopat else 0
    neto = flete - int(retencion_fuente) - ica - fopat
    return {
        "flete": flete, "retencion_fuente": int(retencion_fuente), "ica": ica, "fopat": fopat,
        "neto": neto, "anticipo": anticipo, "saldo": neto - anticipo,
    }


# ----------------------------------------------------------------------------
# Dibujo del PDF
# ----------------------------------------------------------------------------
def generar_pdf_provisional(d, ruta_pdf):
    """d: diccionario con los datos del manifiesto (ver servidor_web.py,
    ruta /manifiesto_provisional/generar). Escribe el PDF en ruta_pdf."""
    # reportlab se importa aquí (no al arrancar la app): si un computador no la
    # tiene, la app abre normal y solo esta función avisa.
    try:
        from reportlab.pdfgen import canvas
        from reportlab.lib.utils import simpleSplit
    except ImportError:
        raise RuntimeError("A este programa le falta un componente para armar el PDF provisional "
                           "(reportlab). Avisa a soporte para actualizar la instalación.")
    emp = {**EMPRESA_POR_DEFECTO, **(d.get("empresa") or {})}
    remesas = [r for r in (d.get("remesas") or [])] or [{}]
    n_rem = len(remesas)
    alto_fila = 74 if n_rem == 1 else 46
    dy = n_rem * alto_fila - 74           # cuánto se corre hacia abajo todo lo que va debajo de la mercancía

    alto_total_px = 975 + dy + 20
    escala = min(1.0, 1095.0 / alto_total_px)

    c = canvas.Canvas(ruta_pdf, pagesize=(ANCHO_PAG, ALTO_PAG))
    c.setTitle(f"Manifiesto PROVISIONAL {d.get('consecutivo', '')}")
    c.setAuthor(emp["nombre"])
    c.saveState()
    c.translate(0, ALTO_PAG)
    c.scale(escala, escala)
    c.translate(0, -ALTO_PAG)

    def X(px): return px * K
    def Y(py): return ALTO_PAG - py * K

    def caja(x1, y1, x2, y2, relleno=None, grosor=0.8):
        c.setLineWidth(grosor)
        if relleno:
            c.setFillGray(relleno)
            c.rect(X(x1), Y(y2), X(x2) - X(x1), Y(y1) - Y(y2), stroke=1, fill=1)
            c.setFillGray(0)
        else:
            c.rect(X(x1), Y(y2), X(x2) - X(x1), Y(y1) - Y(y2), stroke=1, fill=0)

    def texto(x, y, t, tam=8, negrita=False, centro=False, derecha=False, max_ancho=None):
        t = str(t or "")
        fuente = "Helvetica-Bold" if negrita else "Helvetica"
        tam_f = tam
        if max_ancho:
            while tam_f > 5 and c.stringWidth(t, fuente, tam_f) > X(max_ancho) - X(0):
                tam_f -= 0.5
        c.setFont(fuente, tam_f)
        if centro:
            c.drawCentredString(X(x), Y(y), t)
        elif derecha:
            c.drawRightString(X(x), Y(y), t)
        else:
            c.drawString(X(x), Y(y), t)

    def celda(x1, y1, x2, y2, rotulo, valor="", rot_centrado=False, tam_valor=10.5):
        caja(x1, y1, x2, y2)
        texto((x1 + x2) / 2 if rot_centrado else x1 + 8, y1 + 15, rotulo, 7, True, centro=rot_centrado,
              max_ancho=(x2 - x1) - 8)
        if valor:
            texto(x1 + 10, y2 - 9, valor, tam_valor, max_ancho=(x2 - x1) - 16)

    def parrafo(x1, y1, x2, texto_largo, tam=8.5, interlineado=11.5, max_lineas=99):
        lineas = simpleSplit(str(texto_largo or ""), "Helvetica", tam, X(x2) - X(x1))[:max_lineas]
        yy = Y(y1)
        c.setFont("Helvetica", tam)
        for ln in lineas:
            c.drawString(X(x1), yy, ln)
            yy -= interlineado

    # ---------------- Encabezado ----------------
    texto(642, 84, "MANIFIESTO DE CARGA - PROVISIONAL", 14.5, True, centro=True, max_ancho=450)
    texto(642, 108, emp["nombre"], 11, True, centro=True)
    texto(642, 153, "Nit: " + emp["nit"], 8.5, True, centro=True)
    texto(642, 177, emp["direccion"], 8.5, False, centro=True)
    texto(642, 204, f"Tel:  {emp['telefono']}  {emp['ciudad']}", 8.5, False, centro=True)

    # Franja de leyenda a la izquierda (donde van los escudos en el original)
    c.setFont("Helvetica-Bold", 9)
    c.setFillColorRGB(0.75, 0.1, 0.1)
    c.drawString(X(60), Y(90), "PROVISIONAL")
    c.setFont("Helvetica", 6.5)
    c.setFillColorRGB(0.3, 0.3, 0.3)
    for i, ln in enumerate(simpleSplit("Pendiente de registro en el RNDC", "Helvetica", 6.5, X(300) - X(60))):
        c.drawString(X(60), Y(108 + 12 * i), ln)
    c.setFillGray(0)

    # Leyenda a la derecha (en lugar del texto legal y del QR)
    parrafo(890, 70, 1230, LEYENDA_PROVISIONAL, tam=6.8, interlineado=8.2)
    caja(890, 153, 1235, 182, relleno=0.9, grosor=0.01)
    texto(895, 175, "Manifiesto : " + str(d.get("consecutivo", "")), 12.5, True)
    caja(890, 195, 1235, 226, relleno=0.9, grosor=0.01)
    texto(895, 218, "Autorización: PENDIENTE (sin RNDC)", 11, True, max_ancho=335)
    caja(1245, 55, 1435, 226)
    texto(1340, 130, "SIN CODIGO QR", 8, True, centro=True)
    texto(1340, 148, "PROVISIONAL", 8, True, centro=True)

    ahora = datetime.now()
    caja(210, 187, 362, 228)
    texto(215, 203, "FECHA HORA GENERACION", 7, True, max_ancho=145)
    texto(215, 222, ahora.strftime("%Y/%m/%d %H:%M"), 9.5)

    fecha_exp = d.get("fecha_expedicion") or ahora.strftime("%Y/%m/%d")
    celda(52, 232, 210, 278, "FECHA DE EXPEDICION", fecha_exp)
    celda(210, 232, 362, 278, "TIPO DE MANIFIESTO", d.get("tipo_manifiesto") or "General", rot_centrado=True)
    celda(362, 232, 668, 278, "ORIGEN DEL VIAJE", d.get("origen_viaje"))
    celda(668, 232, 925, 278, "MUNICIPIO INTERMEDIO", d.get("municipio_intermedio"))
    celda(925, 232, 1233, 278, "DESTINO DEL VIAJE", d.get("destino_viaje"))
    celda(52, 278, 362, 323, "ORIGEN TRAYECTO EN VACIO 1")
    celda(362, 278, 668, 323, "DESTINO TRAYECTO EN VACIO 1")
    celda(668, 278, 925, 323, "ORIGEN TRAYECTO EN VACIO 2")
    celda(925, 278, 1233, 323, "DESTINO TRAYECTO EN VACIO 2")
    caja(52, 323, 1435, 347)
    texto(60, 339, "VIA A UTILIZAR : " + (d.get("via") or ""), 7.5, True)

    # ---------------- Titular, vehículo, conductores ----------------
    caja(52, 347, 1435, 370, relleno=0.9)
    texto(743, 364, "INFORMACION DEL TITULAR, VEHICULO Y CONDUCTORES", 11, True, centro=True)

    ti = d.get("titular") or {}
    celda(52, 370, 380, 417, "TITULAR MANIFIESTO", ti.get("nombre"))
    celda(380, 370, 585, 417, "DOCUMENTO IDENTIFICACION", ti.get("doc"), rot_centrado=True)
    celda(585, 370, 918, 417, "DIRECCION", ti.get("direccion"), rot_centrado=True)
    celda(918, 370, 1030, 417, "TELEFONOS", ti.get("telefono"), rot_centrado=True)
    celda(1030, 370, 1235, 417, "CIUDAD", ti.get("ciudad"))
    caja(1235, 370, 1435, 417)

    celda(52, 417, 168, 464, "PLACA", d.get("placa"), rot_centrado=True)
    celda(168, 417, 318, 464, "MARCA", d.get("marca"), rot_centrado=True)
    celda(318, 417, 458, 464, "PLACA SEMIREMOLQUE", d.get("placa_remolque"))
    celda(458, 417, 585, 464, "PLACA SEMIREMOL 2")
    celda(585, 417, 695, 464, "CONFIGURACION", d.get("configuracion"), rot_centrado=True)
    caja(695, 417, 918, 464)
    texto(715, 432, "PesoVacío", 6.5, True)
    texto(800, 432, "PesoVacíoRemolque", 6.5, True, max_ancho=115)
    texto(740, 458, d.get("peso_vacio") or "", 10.5)
    texto(835, 458, d.get("peso_vacio_remolque") or "", 10.5)
    celda(918, 417, 1235, 464, "COMPAÑIA SEGUROS SOAT", d.get("soat_cia"), tam_valor=9)
    caja(1235, 417, 1435, 464)
    texto(1243, 432, "No POLIZA", 6.5, True, max_ancho=80)
    texto(1325, 432, "F.Vencimiento SOAT", 6.5, True, max_ancho=108)
    texto(1242, 458, d.get("soat_poliza") or "", 9.5, max_ancho=80)
    texto(1325, 458, d.get("soat_venc") or "", 9.5, max_ancho=105)

    def fila_conductor(y1, y2, titulo, cd):
        celda(52, y1, 380, y2, titulo, cd.get("nombre"), rot_centrado=False)
        celda(380, y1, 585, y2, "DOCUMENTO IDENTIFICACION", cd.get("doc"), rot_centrado=True)
        celda(585, y1, 918, y2, "DIRECCION", cd.get("direccion"), rot_centrado=True)
        celda(918, y1, 1068, y2, "TELEFONOS", cd.get("telefono"))
        celda(1068, y1, 1195, y2, "No de LICENCIA", cd.get("licencia"), rot_centrado=True, tam_valor=9)
        celda(1195, y1, 1435, y2, "CIUDAD CONDUCTOR" if y1 < 500 else "CIUDAD CONDUCTOR 2", cd.get("ciudad"))

    fila_conductor(464, 510, "CONDUCTOR", d.get("conductor") or {})
    fila_conductor(510, 558, "CONDUCTOR Nro. 2", d.get("conductor2") or {})

    # ---------------- Mercancía ----------------
    caja(52, 558, 1435, 584, relleno=0.9)
    texto(743, 577, "INFORMACION DE LA MERCANCIA TRANSPORTADA", 11, True, centro=True)

    columnas = [(52, 155, "Nro. Remesa"), (155, 258, "Unidad Medida"), (258, 323, "Cantidad"),
                (323, 418, "Naturaleza"), (418, 512, "Empaque"), (512, 667, "Producto Transportado"),
                (667, 978, "Información Remitente  / Lugar Cargue"),
                (978, 1290, "Información Destinatario / Lugar Descargue"), (1290, 1435, "Dueño Poliza")]
    for x1, x2, rot in columnas:
        caja(x1, 584, x2, 610)
        texto(x1 + 8, 603, rot, 7.5, False, max_ancho=x2 - x1 - 8)

    for i, r in enumerate(remesas):
        y1 = 610 + i * alto_fila
        y2 = y1 + alto_fila
        for x1, x2, _ in columnas:
            caja(x1, y1, x2, y2)
        texto(56, y1 + 16, r.get("nro") or d.get("consecutivo"), 8.5, max_ancho=96)
        texto(165, y1 + 16, r.get("unidad") or "Kilogramos", 8.5, max_ancho=90)
        texto(262, y1 + 16, r.get("cantidad"), 8.5, max_ancho=60)
        texto(327, y1 + 16, r.get("naturaleza") or "Carga Normal", 8.5, max_ancho=90)
        texto(422, y1 + 16, r.get("empaque") or "Paquetes.", 8.5, max_ancho=90)
        texto(516, y1 + 16, r.get("producto_codigo") or "009800", 8.5)
        texto(432, y1 + 36, r.get("producto_nombre"), 8.5, max_ancho=80)
        texto(672, y1 + 16, " ".join(x for x in (r.get("remitente_doc"), r.get("remitente_nombre")) if x),
              8.5, max_ancho=300)
        texto(680, y1 + 40, r.get("origen"), 8.5, max_ancho=290)
        texto(983, y1 + 16, " ".join(x for x in (r.get("destinatario_doc"), r.get("destinatario_nombre")) if x),
              8.5, max_ancho=300)
        texto(990, y1 + 40, r.get("destino"), 8.5, max_ancho=290)
        texto(1296, y1 + 16, r.get("dueno_poliza") or "No existe póliza", 8, max_ancho=135)

    # ---------------- Valores / observaciones (todo corrido "dy" hacia abajo) ----------------
    def Yd(py): return py + dy

    caja(52, Yd(684), 518, Yd(708), relleno=0.9)
    texto(285, Yd(702), "VALORES", 11, True, centro=True)
    caja(518, Yd(684), 890, Yd(708), relleno=0.9)
    caja(890, Yd(684), 1435, Yd(708), relleno=0.9)
    texto(905, Yd(702), "OBSERVACIONES", 11, True)

    val = calcular_valores(d.get("flete"), d.get("retencion_fuente", 1), d.get("ica_por_mil", 9),
                           bool(d.get("con_fopat")), d.get("anticipo"))
    filas_val = [
        ("VALOR TOTAL DEL VIAJE", val["flete"]), ("RETENCION EN LA FUENTE", val["retencion_fuente"]),
        ("RETENCION ICA", val["ica"]), ("RETENCION FOPAT", val["fopat"]),
        ("VALOR NETO A PAGAR", val["neto"]), ("VALOR ANTICIPO", val["anticipo"]),
        ("SALDO A PAGAR", val["saldo"]),
    ]
    caja(52, Yd(708), 518, Yd(910))
    for i, (rot, valor) in enumerate(filas_val):
        y1 = 709 + i * 25.2
        caja(287, Yd(y1), 482, Yd(y1 + 25.2))
        texto(170, Yd(y1 + 17), rot, 8.5, False, centro=True)
        texto(470, Yd(y1 + 17), formato_pesos(valor), 8.5, False, derecha=True)
    texto(65, Yd(903), "VALOR TOTAL DEL VIAJE EN LETRAS:", 7, False)
    texto(320, Yd(900), valor_en_letras(val["flete"]), 8, False, max_ancho=190)

    caja(518, Yd(708), 890, Yd(886))
    caja(600, Yd(712), 730, Yd(748))
    texto(530, Yd(726), "LUGAR", 7); texto(530, Yd(739), "DE PAGO", 7)
    texto(606, Yd(734), d.get("lugar_pago"), 9, max_ancho=120)
    texto(738, Yd(733), "FECHA", 7)
    caja(782, Yd(710), 876, Yd(745))
    texto(790, Yd(733), d.get("fecha_pago"), 9.5)
    texto(532, Yd(770), "CARGUE PAGADO POR", 7)
    caja(530, Yd(775), 884, Yd(800))
    texto(707, Yd(793), d.get("cargue_pagado_por") or "REMITENTE", 9, centro=True)
    texto(532, Yd(824), "DESCARGUE PAGADO POR", 7)
    caja(530, Yd(829), 884, Yd(853))
    texto(707, Yd(846), d.get("descargue_pagado_por") or "DESTINATARIO", 9, centro=True)

    caja(890, Yd(708), 1435, Yd(886))
    parrafo(903, Yd(730), 1425, d.get("observaciones"), tam=9.5, interlineado=12.2, max_lineas=12)

    caja(52, Yd(912), 565, Yd(975))
    parrafo(60, Yd(928), 558, "Documento provisional. Si el RNDC ya está disponible, registre este manifiesto "
                              "y use el original: " + "este PDF no sustituye el Manifiesto Electrónico de Carga.",
            tam=7, interlineado=9)
    caja(565, Yd(887), 1020, Yd(975))
    texto(792, Yd(930), "Firma y Huella TITULAR MANIFIESTO  o  ACEPTACION DIGITAL", 8.5, True, centro=True,
          max_ancho=445)
    caja(1020, Yd(887), 1435, Yd(975))
    texto(1227, Yd(930), "Firma y Huella del CONDUCTOR  o  ACEPTACION DIGITAL", 8.5, True, centro=True,
          max_ancho=405)

    c.restoreState()

    # ---------------- Marca de agua ----------------
    c.saveState()
    c.setFillColorRGB(0.8, 0.1, 0.1)
    try:
        c.setFillAlpha(0.11)
    except Exception:
        pass
    c.setFont("Helvetica-Bold", 120)
    c.translate(ANCHO_PAG / 2, ALTO_PAG / 2 - 30)
    c.rotate(28)
    c.drawCentredString(0, 0, "PROVISIONAL")
    c.restoreState()

    c.showPage()
    c.save()
    return ruta_pdf
