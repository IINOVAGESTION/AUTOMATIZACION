"""
core/pdf_simple.py — Escritor de PDF mínimo, SIN librerías externas.

Reemplaza a reportlab (que el programa instalado no trae) para el manifiesto
provisional. Solo implementa lo que ese documento necesita: rectángulos, texto
en Helvetica / Helvetica-Bold (acentos incluidos), colores en gris/RGB,
transparencia, escalar/rotar/mover y una página. Las medidas de las letras
(para centrar, ajustar y cortar líneas) vienen de las tablas oficiales de
Helvetica incluidas abajo.
"""
import zlib
import math

# Ancho de cada carácter (códigos 32..255, codificación WinAnsi/cp1252) por cada 1000 unidades.
_ANCHOS_HELVETICA = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584, 761,
    556, 556, 222, 556, 333, 1000, 556, 556, 333, 1000, 667, 333, 1000, 556, 611, 556,
    556, 222, 222, 333, 333, 350, 556, 1000, 333, 1000, 500, 333, 944, 556, 500, 667,
    278, 333, 556, 556, 556, 556, 260, 556, 333, 737, 370, 556, 584, 333, 737, 333,
    400, 584, 333, 333, 333, 556, 537, 278, 333, 333, 365, 556, 834, 834, 834, 611,
    667, 667, 667, 667, 667, 667, 1000, 722, 667, 667, 667, 667, 278, 278, 278, 278,
    722, 722, 778, 778, 778, 778, 778, 584, 778, 722, 722, 722, 722, 667, 667, 611,
    556, 556, 556, 556, 556, 556, 889, 500, 556, 556, 556, 556, 278, 278, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 584, 611, 556, 556, 556, 556, 500, 556, 500,
]

_ANCHOS_HELVETICA_BOLD = [
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584, 761,
    556, 611, 278, 556, 500, 1000, 556, 556, 333, 1000, 667, 333, 1000, 611, 611, 611,
    611, 278, 278, 500, 500, 350, 556, 1000, 333, 1000, 556, 333, 944, 611, 500, 667,
    278, 333, 556, 556, 556, 556, 280, 556, 333, 737, 370, 556, 584, 333, 737, 333,
    400, 584, 333, 333, 333, 611, 556, 278, 333, 333, 365, 556, 834, 834, 834, 611,
    722, 722, 722, 722, 722, 722, 1000, 722, 667, 667, 667, 667, 278, 278, 278, 278,
    722, 722, 778, 778, 778, 778, 778, 584, 778, 722, 722, 722, 722, 667, 667, 611,
    556, 556, 556, 556, 556, 556, 889, 556, 556, 556, 556, 556, 278, 278, 278, 278,
    611, 611, 611, 611, 611, 611, 611, 584, 611, 611, 611, 611, 611, 556, 611, 556,
]


def _ancho_caracter(ch, negrita):
    try:
        codigo = ch.encode("cp1252")[0]
    except (UnicodeEncodeError, IndexError):
        codigo = ord("?")
    if codigo < 32:
        codigo = 32
    tabla = _ANCHOS_HELVETICA_BOLD if negrita else _ANCHOS_HELVETICA
    return tabla[codigo - 32]


def ancho_texto(texto, fuente, tam):
    negrita = "Bold" in fuente
    return sum(_ancho_caracter(ch, negrita) for ch in str(texto)) * tam / 1000.0


def partir_texto(texto, fuente, tam, ancho_max):
    """Corta un texto en líneas que quepan en ancho_max (respeta los saltos de línea)."""
    lineas = []
    for parrafo in str(texto or "").split("\n"):
        actual = ""
        for palabra in parrafo.split():
            prueba = palabra if not actual else actual + " " + palabra
            if actual and ancho_texto(prueba, fuente, tam) > ancho_max:
                lineas.append(actual)
                actual = palabra
            else:
                actual = prueba
        lineas.append(actual)
    return lineas


def _num(x):
    s = ("%.4f" % x).rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def _escapar(texto):
    b = str(texto).encode("cp1252", errors="replace")
    b = b.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b


class Lienzo:
    """Una sola página. Las coordenadas son como en PDF: (0,0) abajo a la izquierda."""

    def __init__(self, ruta, tamano):
        self.ruta = ruta
        self.ancho, self.alto = tamano
        self.titulo = ""
        self.autor = ""
        self._ops = []
        self._fuente = ("Helvetica", 10)
        self._alfas = {}        # transparencia -> nombre de estado gráfico

    # --- estado gráfico ---
    def setTitle(self, t): self.titulo = t
    def setAuthor(self, a): self.autor = a
    def saveState(self): self._ops.append("q")
    def restoreState(self): self._ops.append("Q")
    def translate(self, x, y): self._ops.append(f"1 0 0 1 {_num(x)} {_num(y)} cm")
    def scale(self, sx, sy): self._ops.append(f"{_num(sx)} 0 0 {_num(sy)} 0 0 cm")

    def rotate(self, grados):
        a = math.radians(grados)
        c, s = math.cos(a), math.sin(a)
        self._ops.append(f"{_num(c)} {_num(s)} {_num(-s)} {_num(c)} 0 0 cm")

    def setLineWidth(self, w): self._ops.append(f"{_num(w)} w")
    def setFillGray(self, g): self._ops.append(f"{_num(g)} g")
    def setFillColorRGB(self, r, g, b): self._ops.append(f"{_num(r)} {_num(g)} {_num(b)} rg")

    def setFillAlpha(self, alfa):
        nombre = self._alfas.setdefault(round(alfa, 3), f"GS{len(self._alfas) + 1}")
        self._ops.append(f"/{nombre} gs")

    # --- dibujo ---
    def rect(self, x, y, w, h, stroke=1, fill=0):
        op = "B" if (stroke and fill) else ("S" if stroke else ("f" if fill else "n"))
        self._ops.append(f"{_num(x)} {_num(y)} {_num(w)} {_num(h)} re {op}")

    def setFont(self, nombre, tam): self._fuente = (nombre, tam)
    def stringWidth(self, texto, fuente, tam): return ancho_texto(texto, fuente, tam)

    def _texto(self, x, y, texto):
        nombre, tam = self._fuente
        clave = "F2" if "Bold" in nombre else "F1"
        self._ops.append(f"BT /{clave} {_num(tam)} Tf {_num(x)} {_num(y)} Td")
        self._ops.append("(" + _escapar(texto).decode("latin-1") + ") Tj ET")

    def drawString(self, x, y, texto): self._texto(x, y, texto)

    def drawCentredString(self, x, y, texto):
        self._texto(x - ancho_texto(texto, *self._fuente) / 2.0, y, texto)

    def drawRightString(self, x, y, texto):
        self._texto(x - ancho_texto(texto, *self._fuente), y, texto)

    def showPage(self): pass

    # --- salida ---
    def save(self):
        contenido = "\n".join(self._ops).encode("latin-1")
        comprimido = zlib.compress(contenido)
        estados = "".join(f"/{n} << /Type /ExtGState /ca {a} /CA {a} >> " for a, n in self._alfas.items())
        objetos = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_num(self.ancho)} {_num(self.alto)}] "
             f"/Contents 4 0 R /Resources << /Font << /F1 5 0 R /F2 6 0 R >> "
             f"/ExtGState << {estados}>> >> >>").encode("latin-1"),
            (b"<< /Length " + str(len(comprimido)).encode() + b" /Filter /FlateDecode >>\nstream\n"
             + comprimido + b"\nendstream"),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
            b"<< /Title (" + _escapar(self.titulo) + b") /Author (" + _escapar(self.autor) + b") /Producer (Automatizacion RNDC) >>",
        ]
        salida = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        posiciones = []
        for i, cuerpo in enumerate(objetos, start=1):
            posiciones.append(len(salida))
            salida += f"{i} 0 obj\n".encode() + cuerpo + b"\nendobj\n"
        inicio_xref = len(salida)
        salida += f"xref\n0 {len(objetos) + 1}\n".encode() + b"0000000000 65535 f \n"
        for pos in posiciones:
            salida += f"{pos:010d} 00000 n \n".encode()
        salida += (f"trailer\n<< /Size {len(objetos) + 1} /Root 1 0 R /Info 7 0 R >>\n"
                   f"startxref\n{inicio_xref}\n%%EOF\n").encode()
        with open(self.ruta, "wb") as f:
            f.write(salida)
