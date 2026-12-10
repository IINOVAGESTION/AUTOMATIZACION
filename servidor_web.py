"""
RNDC - SERVIDOR WEB LOCAL
==========================
Corre una página web en tu propia computadora (no sale a internet)
donde puedes:
 1. Iniciar sesión con tu usuario/contraseña de ESTE programa (distintos
    a los del RNDC), verificados contra tu tabla de Google Sheets.
 2. Llenar un formulario con los datos del viaje (reemplaza el Bloc de
    Notas).
 3. Ver el progreso en vivo mientras el navegador hace todo el trabajo.

CÓMO USARLO:
    1. pip install flask requests
    2. python servidor_web.py
    3. Abre en tu navegador: http://localhost:5000
"""

import sys
import os

# Cuando el programa corre empaquetado como .exe SIN ventana de consola,
# sys.stdout queda en None, y cualquier print() rompería el programa.
# En ese caso, se redirige todo a un archivo de registro en vez de a la
# consola (que no existe), para que el programa siga funcionando y quede
# un archivo consultable si algo falla.
if getattr(sys, "frozen", False) and sys.stdout is None:
    _carpeta_exe = os.path.dirname(sys.executable)
    _archivo_log = os.path.join(_carpeta_exe, "log_servidor.txt")
    _log_f = open(_archivo_log, "a", encoding="utf-8", buffering=1)
    sys.stdout = _log_f
    sys.stderr = _log_f

from flask import Flask, request, session, redirect, url_for, render_template, jsonify
import threading
import uuid
import subprocess
import json
import re
import time
import requests
from datetime import timedelta, datetime

import rndc_core
from backend.config import (
    RUTAS_SIN_ACTIVIDAD, URL_HOJA_USUARIOS, VERSION_APP, URL_HOJA_VERSION,
    URL_WEBHOOK_SHEETS, OBSERVACIONES_POR_DEFECTO,
)
from backend.historial import (
    registrar_historial, buscar_consecutivo_hoy, sugerir_conductor_para_placa,
    calcular_estadisticas,
)
from backend.sheets import (
    registrar_en_sheets, marcar_anulado_en_sheets, revisar_actualizacion, validar_usuario_app,
    obtener_rango_consecutivos, consecutivo_en_rango, siguiente_consecutivo,
)
from backend import actualizador


def resource_path(nombre_carpeta):
    """Ruta a una carpeta de recursos (templates/, static/). Con el
    lanzador nuevo, servidor_web.py SIEMPRE corre desde la carpeta de
    código externa y actualizable (ver lanzador.py/backend/actualizador.py),
    nunca desde adentro sellado del .exe — así que basta con mirar al
    lado de este mismo archivo, tanto en modo normal como empaquetado."""
    base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, nombre_carpeta)


app = Flask(
    __name__,
    template_folder=resource_path("templates"),
    static_folder=resource_path("static"),
)
def _obtener_secret_key():
    """La clave que Flask usa para "sellar" las sesiones de cada persona
    (para que nadie pueda falsificar su propia cookie de "ya inicié
    sesión"). Antes estaba escrita fija en este archivo — pero como el
    código ahora es público en GitHub, cualquiera podía verla ahí
    mismo. En vez de eso, cada computadora genera la SUYA propia la
    primera vez que corre, y la guarda por fuera de la carpeta de
    código (que el botón "Actualizar" reemplaza por completo), para
    que nunca quede visible en el repositorio y sobreviva a las
    actualizaciones."""
    import secrets
    ruta = os.path.join(actualizador.carpeta_datos_appdata(), "flask_secret.txt")
    if os.path.exists(ruta):
        try:
            with open(ruta, "r", encoding="utf-8") as f:
                clave_guardada = f.read().strip()
            if clave_guardada:
                return clave_guardada
        except Exception:
            pass
    clave_nueva = secrets.token_hex(32)
    try:
        with open(ruta, "w", encoding="utf-8") as f:
            f.write(clave_nueva)
    except Exception:
        pass  # si por algo no se puede guardar, se usa igual solo para esta sesión
    return clave_nueva


app.secret_key = _obtener_secret_key()
app.permanent_session_lifetime = timedelta(minutes=30)


@app.context_processor
def datos_de_la_barra_superior():
    """La barra superior compartida (templates/_barra_superior.html) muestra
    la versión de la app en todas las pantallas, sin que cada ruta tenga que
    pasarla por su cuenta."""
    return {"bs_version": VERSION_APP}


@app.before_request
def revisar_inactividad():
    if "usuario_app" not in session:
        return
    ahora = time.time()
    ultima = session.get("ultima_actividad", ahora)

    hay_trabajos_activos = any(t["estado"] in ("pendiente", "corriendo") for t in trabajos)
    if (ahora - ultima) > app.permanent_session_lifetime.total_seconds() and not hay_trabajos_activos:
        session.clear()
        return redirect(url_for("login"))

    if request.endpoint not in RUTAS_SIN_ACTIVIDAD:
        session["ultima_actividad"] = ahora
        session.permanent = True


@app.after_request
def evitar_cache_del_navegador(respuesta):
    """Como el botón "Actualizar" puede cambiar el HTML/JS de la app
    mientras sigue corriendo el mismo servidor en localhost:5000, el
    navegador interno (WebView2/Edge) NO debe guardar en caché estas
    páginas — si lo hiciera, después de actualizar y reiniciar seguiría
    mostrando la versión vieja (con los bugs viejos) aunque el archivo
    en disco ya esté corregido, y ni cerrar sesión ni nada del lado del
    servidor lo arreglaría, porque el caché vive en el navegador."""
    respuesta.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    respuesta.headers["Pragma"] = "no-cache"
    return respuesta


# ============================================================
# FILA DE TRABAJOS: en vez de bloquear mientras corre un viaje,
# cada "Ejecutar" agrega un trabajo a esta fila. Un hilo dedicado los
# va sacando y procesando uno detrás de otro, automáticamente. Así
# puedes volver al formulario y meter el siguiente viaje sin esperar
# a que termine el anterior.
# ============================================================
trabajos = []          # lista de dicts: id, descripcion, estado, log, ok
siguiente_id_trabajo = 1
candado = threading.Lock()

# Recuerda los últimos datos que se escribieron en el formulario, para que
# si algo falla no haya que volver a escribir todo desde cero.
ultimo_formulario = {}

# ---------------------------------------------------------------------
# Borrador en disco del RÉCORD: si la app se cierra, se cae o el RNDC falla
# a mitad de camino, los viajes escritos NO se pierden. Se guarda cada vez
# que se envía el Récord y cada vez que termina un viaje de la cola, con una
# marca por viaje: "ok" (ya salió bien: no se repite), "error" (falló, con el
# motivo) o "pendiente" (no alcanzó a hacerse). Al abrir la app de nuevo, si
# había un Récord sin terminar, el formulario sale con esos viajes puestos.
# La contraseña del RNDC NUNCA se guarda.
# ---------------------------------------------------------------------
ARCHIVO_BORRADOR = os.path.join(os.path.dirname(rndc_core.ARCHIVO_SEDES), "borrador_record.json")


def _hay_record_en_curso():
    try:
        return any((t.get("v") or {}).get("TipoViaje") == "Cola" and t.get("estado") != "terminado"
                   for t in list(trabajos))
    except Exception:
        return False


def guardar_borrador():
    """Guarda en disco el formulario recordado, solo si es un Récord."""
    try:
        if ultimo_formulario.get("TipoViaje") != "Cola":
            # Se hizo otro tipo de viaje: el borrador del Récord solo se borra si
            # ya no tenía nada pendiente (si había viajes sin terminar, se conserva).
            if os.path.exists(ARCHIVO_BORRADOR):
                try:
                    with open(ARCHIVO_BORRADOR, "r", encoding="utf-8") as f:
                        viejo = json.load(f)
                    filas = json.loads((viejo.get("formulario") or {}).get("ColaJSON") or "[]")
                    pendiente = viejo.get("en_curso") or any(fila.get("estado") for fila in filas)
                except Exception:
                    pendiente = False
                if not pendiente:
                    os.remove(ARCHIVO_BORRADOR)
            return
        datos = {k: v for k, v in ultimo_formulario.items()
                 if "password" not in k.lower() and not k.startswith("_")}
        tmp = ARCHIVO_BORRADOR + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"en_curso": _hay_record_en_curso(), "formulario": datos}, f, ensure_ascii=False)
        os.replace(tmp, ARCHIVO_BORRADOR)
    except Exception:
        pass   # el borrador es una red de seguridad: nunca debe tumbar un viaje


def cargar_borrador():
    """Al abrir la app: recupera el Récord que quedó sin terminar."""
    try:
        with open(ARCHIVO_BORRADOR, "r", encoding="utf-8") as f:
            guardado = json.load(f)
        datos = guardado.get("formulario") or {}
        filas = json.loads(datos.get("ColaJSON") or "[]")
    except Exception:
        return
    sin_terminar = guardado.get("en_curso") or any(fila.get("estado") for fila in filas)
    if datos.get("TipoViaje") == "Cola" and filas and sin_terminar:
        ultimo_formulario.update(datos)
        ultimo_formulario["_record_recuperado"] = True


def aplicar_marcas_cola(cola_json, marcas):
    """marcas: lista de (consecutivo, estado, mensaje). Devuelve el JSON de
    filas con la marca puesta a cada viaje. Si ya quedaron TODOS bien, se
    quitan las marcas (el formulario vuelve a comportarse como siempre)."""
    try:
        filas = json.loads(cola_json or "[]")
    except Exception:
        return cola_json
    por_consecutivo = {(c or "").strip(): (estado, mensaje) for c, estado, mensaje in marcas}
    for fila in filas:
        c = (fila.get("consecutivo") or "").strip()
        if c in por_consecutivo:
            fila["estado"], fila["mensaje"] = por_consecutivo[c]
    if filas and all(fila.get("estado") == "ok" for fila in filas):
        for fila in filas:
            fila.pop("estado", None)
            fila.pop("mensaje", None)
    return json.dumps(filas)


def _marcar_viajes_cola(trabajo, marcas):
    """Pone las marcas en el formulario recordado y en el trabajo (para que
    'Corregir' desde la fila de viajes también las traiga) y guarda en disco."""
    try:
        if ultimo_formulario.get("TipoViaje") == "Cola" and ultimo_formulario.get("ColaJSON"):
            ultimo_formulario["ColaJSON"] = aplicar_marcas_cola(ultimo_formulario["ColaJSON"], marcas)
        if trabajo["v"].get("ColaJSON"):
            trabajo["v"]["ColaJSON"] = aplicar_marcas_cola(trabajo["v"]["ColaJSON"], marcas)
        guardar_borrador()
    except Exception:
        pass


def _marca_de_resultado(resultado_item):
    if resultado_item.get("ok"):
        return "ok", "Listo. Manifiesto radicado " + str(resultado_item.get("radicado_manifiesto") or "")
    return "error", str(resultado_item.get("error") or "No se pudo hacer este viaje.")[:300]


def titulo_para_fila(v):
    """Texto que se muestra en la fila de viajes: el cliente con la placa
    (ej. 'ACME SAS — AAA111'). Es solo para mostrar -- la "descripcion"
    (con el consecutivo y las ciudades) se sigue guardando aparte porque
    el historial la usa para detectar consecutivos repetidos."""
    cliente = (v.get("Cliente") or "").strip() or "Sin cliente"
    placa = (v.get("Placa") or "").strip().upper() or "sin placa"
    titulo = f"{cliente} — {placa}"
    if v.get("TipoViaje") == "Cola":
        cantidad = len(v.get("_viajes_cola") or [])
        if cantidad:
            titulo += f" ({cantidad} viajes)"
    return titulo


# Frases del registro que marcan en qué paso va un viaje. Son las mismas que
# usa la pantalla de progreso (templates/progreso.html, actualizarPasos): si
# se cambian allá, conviene cambiarlas aquí también (solo afecta el texto
# "Paso 3 de 4" que se muestra en la fila).
PASOS_DEL_VIAJE = [
    ("Verificación", ["Login realizado", "Creando remesa", "Verificando remitente"]),
    ("Remesa", ["Llenando REMESA", "Radicado de remesa", "Radicado del manifiesto",
                "Creando remesa", "Radicado de la remesa", "Creando manifiesto"]),
    ("Manifiesto", ["Llenando MANIFIESTO", "Radicado del manifiesto", "Creando manifiesto"]),
    ("PDF", ["Descargando el PDF", "guardado correctamente", "RESUMEN",
             "Abriendo el navegador solo para descargar"]),
]


def paso_del_log(lineas):
    """Dice en qué paso va un viaje que sigue corriendo, leyendo su registro.
    Devuelve algo como 'Paso 3 de 4 · Manifiesto', o None si todavía no hay
    nada que lo indique."""
    texto = "\n".join(lineas or [])
    ultimo = None
    for i, (nombre, frases) in enumerate(PASOS_DEL_VIAJE):
        if any(f in texto for f in frases):
            ultimo = i
    if ultimo is None:
        return None
    return f"Paso {ultimo + 1} de {len(PASOS_DEL_VIAJE)} · {PASOS_DEL_VIAJE[ultimo][0]}"


def detalle_para_fila(v):
    """Línea de apoyo bajo el título de cada viaje en la fila: el consecutivo
    y la ruta (o el rango de consecutivos, si es una Cola)."""
    tipo = v.get("TipoViaje") or "Normal"
    if tipo == "Cola":
        consecutivos = [str(i.get("Consecutivo") or "").strip() for i in (v.get("_viajes_cola") or [])]
        consecutivos = [c for c in consecutivos if c]
        if len(consecutivos) >= 2:
            return f"{consecutivos[0]} a {consecutivos[-1]}"
        return consecutivos[0] if consecutivos else ""
    consecutivo = (v.get("Consecutivo") or "").strip()
    paradas = v.get("Paradas") or []
    if paradas:
        origen, destino = paradas[0].get("Origen", "?"), paradas[-1].get("Destino", "?")
        etiqueta = "Ida y Regreso" if tipo == "IdaYRegreso" else "Multiparada"
        partes = [consecutivo, etiqueta, f"{origen} → {destino}"]
    else:
        partes = [consecutivo]
        if tipo == "Municipal":
            partes.append("Municipal")
        partes.append(f"{(v.get('Origen') or '?').strip()} → {(v.get('Destino') or '?').strip()}")
    return " · ".join(p for p in partes if p)


def radicados_del_resumen(resumen):
    """Saca los radicados de las líneas de resumen que dejan los dos caminos
    (Web Service y navegador), ej. 'Remesa AF1 -> radicado: 168964822'."""
    encontrados = []
    for linea in resumen or []:
        m = re.search(r"^(Remesa|Manifiesto)\b.*?->\s*radicado:\s*(\d+)", str(linea))
        if m:
            encontrados.append({"tipo": m.group(1), "numero": m.group(2)})
    return encontrados


def motivo_del_error(resultado):
    """Una sola línea con el motivo por el que falló un viaje, para la fila.
    En una Cola cuenta cuántos fallaron y muestra el primer motivo."""
    if resultado.get("ok"):
        return None
    por_viaje = resultado.get("resultados") or []
    if por_viaje:
        fallidos = [r for r in por_viaje if not r.get("ok")]
        primero = next((str(r.get("error")) for r in fallidos if r.get("error")), "")
        texto = f"{len(fallidos)} de {len(por_viaje)} viajes con error"
        return f"{texto}. Primero: {primero}" if primero else texto
    error = resultado.get("error")
    return str(error) if error else None


def datos_para_fila(t):
    """Lo que la pantalla de la fila necesita saber de un viaje."""
    v = t.get("v") or {}
    inicio, fin = t.get("inicio"), t.get("fin")
    motivo = " ".join(str(t.get("motivo") or "").split())
    return {
        "id": t["id"],
        "descripcion": t["descripcion"],
        "titulo": t.get("titulo") or t["descripcion"],
        "detalle": detalle_para_fila(v),
        "estado": t["estado"],
        "ok": t["ok"],
        "hora": time.strftime("%H:%M", time.localtime(inicio)) if inicio else None,
        "duracion": int(round(fin - inicio)) if inicio and fin else None,
        "paso": paso_del_log(t.get("log")) if t["estado"] == "corriendo" else None,
        "radicados": radicados_del_resumen(t.get("resumen")),
        "motivo": (motivo[:220] + "…") if len(motivo) > 220 else (motivo or None),
        "consecutivo": (v.get("Consecutivo") or "").strip() if v.get("TipoViaje") != "Cola" else "",
        "es_cola": v.get("TipoViaje") == "Cola",
        "placa": (v.get("Placa") or "").strip().upper() if v.get("TipoViaje") != "Cola" else "",
    }


def agregar_trabajo(v, usuario, password, descripcion):
    global siguiente_id_trabajo
    with candado:
        trabajo = {
            "id": siguiente_id_trabajo,
            "descripcion": descripcion,
            "titulo": titulo_para_fila(v),
            "estado": "pendiente",  # pendiente -> corriendo -> terminado
            "log": [],
            "ok": None,
            "v": v,
            "usuario": usuario,
            "password": password,
            "inicio": None,
            "fin": None,
            "resumen": [],
            "motivo": None,
            "archivos": [],
        }
        trabajos.append(trabajo)
        siguiente_id_trabajo += 1
        posicion = sum(1 for t in trabajos if t["estado"] in ("pendiente", "corriendo"))
    return trabajo["id"], posicion


def trabajador_de_fondo():
    """Corre para siempre en un hilo aparte: va tomando trabajos
    pendientes de la fila y los procesa uno a la vez, en orden."""
    while True:
        trabajo = None
        with candado:
            for t in trabajos:
                if t["estado"] == "pendiente":
                    trabajo = t
                    t["estado"] = "corriendo"
                    t["inicio"] = time.time()
                    break
        if trabajo is None:
            time.sleep(1)
            continue

        try:
            def log_trabajo(mensaje, _t=trabajo):
                # print() puede fallar con UnicodeEncodeError en el .exe
                # empacado con --noconsole cuando el mensaje trae un emoji
                # (✅⚠️❌, que usa TODO el programa) — la salida estándar ahí
                # usa una codificación vieja (cp1252) que no los entiende.
                # Sin este try/except, ese error pasaba ANTES de guardar el
                # mensaje en el log que ve la pantalla, y además mataba este
                # hilo de fondo por completo (siendo un "while True" sin
                # nada que lo reinicie) — por eso un viaje se quedaba
                # congelado para siempre justo después del primer mensaje
                # con emoji, y ningún viaje más volvía a procesarse en toda
                # esa sesión de la app, sin ningún error visible.
                try:
                    print(mensaje)
                except Exception:
                    pass
                with candado:
                    _t["log"].append(mensaje)

            try:
                if trabajo["v"].get("TipoViaje") == "Cola" and trabajo["v"].get("UsarAPI"):
                    log_trabajo("    (Récord: usando el Web Service en vez del navegador)")

                    def _al_terminar_viaje(v_item, r_item, _t=trabajo):
                        estado, mensaje = _marca_de_resultado(r_item)
                        _marcar_viajes_cola(_t, [(v_item.get("Consecutivo"), estado, mensaje)])

                    resultado = rndc_core.ejecutar_cola_api(
                        trabajo["v"]["_viajes_cola"], trabajo["usuario"], trabajo["password"], log_trabajo,
                        al_terminar_viaje=_al_terminar_viaje,
                    )
                elif trabajo["v"].get("TipoViaje") == "Cola":
                    resultado = rndc_core.ejecutar_cola(
                        trabajo["v"]["_viajes_cola"], trabajo["usuario"], trabajo["password"], log_trabajo
                    )
                elif (
                    trabajo["v"].get("UsarAPI")
                    and trabajo["v"].get("TipoViaje") in ("Normal", "Municipal", "IdaYRegreso", "Multiparada")
                ):
                    # Camino nuevo (Web Service) -- cubre viajes Normales,
                    # Ida y Regreso y Multiparada, con o sin segundo
                    # conductor.
                    log_trabajo("    (usando el Web Service en vez del navegador)")
                    resultado = rndc_core.ejecutar_viaje_api(
                        trabajo["v"], trabajo["usuario"], trabajo["password"], log_trabajo
                    )
                else:
                    resultado = rndc_core.ejecutar_automatizacion(
                        trabajo["v"], trabajo["usuario"], trabajo["password"], log_trabajo
                    )
            except Exception as e:
                log_trabajo(f"❌ Error inesperado: {rndc_core.traducir_error(e)}")
                resultado = {"ok": False}

            with candado:
                # Récord: se dejan marcados todos los viajes (✅ hecho / ❌ falló /
                # ⏸ sin hacer) para que no se pierda nada y se pueda reintentar o corregir.
                if trabajo["v"].get("TipoViaje") == "Cola":
                    _lista = trabajo["v"].get("_viajes_cola") or []
                    _res = resultado.get("resultados") or []
                    _marcas = []
                    _marcas_nuevas = []   # las que todavía no se marcaron viaje por viaje
                    for _i, _vi in enumerate(_lista):
                        if _i < len(_res):
                            _e, _m = _marca_de_resultado(_res[_i])
                            if not trabajo["v"].get("UsarAPI"):   # por Web Service ya se marcó cada uno al terminar
                                _marcas_nuevas.append((_vi.get("Consecutivo"), _e, _m))
                        else:
                            _e, _m = "pendiente", "No alcanzó a hacerse (el proceso se detuvo antes)."
                            _marcas_nuevas.append((_vi.get("Consecutivo"), _e, _m))
                        _marcas.append((_vi.get("Consecutivo"), _e, _m))
                    trabajo["resultados_cola"] = _marcas
                    if _marcas_nuevas:
                        _marcar_viajes_cola(trabajo, _marcas_nuevas)
                trabajo["fin"] = time.time()
                trabajo["resumen"] = resultado.get("resumen") or []
                trabajo["motivo"] = motivo_del_error(resultado)
                trabajo["estado"] = "terminado"
                trabajo["ok"] = resultado.get("ok")
                trabajo["archivos"] = resultado.get("archivos", [])
                # Si el viaje salió bien, el segundo conductor no se
                # arrastra al siguiente viaje (el resto de datos sí se
                # recuerdan). Si falló, se deja para poder corregir y
                # reintentar sin volver a escribirlo.
                cedula2 = (trabajo["v"].get("Cedula_Conductor2") or "").strip()
                if resultado.get("ok") and cedula2 and \
                        (ultimo_formulario.get("Cedula_Conductor2") or "").strip() == cedula2:
                    ultimo_formulario["Cedula_Conductor2"] = ""
                    ultimo_formulario["Tipo_Documento_Conductor2"] = "C"
                # Tras un viaje exitoso también se borran el cliente, el
                # remolque y lo que se haya añadido a las observaciones
                # (vuelve la observación fija). Solo si el formulario
                # recordado sigue siendo el de este mismo viaje.
                if resultado.get("ok"):
                    for campo in ("Cliente", "Placa_Remolque"):
                        valor = (trabajo["v"].get(campo) or "").strip()
                        if valor and (ultimo_formulario.get(campo) or "").strip() == valor:
                            ultimo_formulario[campo] = ""
                    obs = (trabajo["v"].get("Observaciones") or "").strip()
                    if (ultimo_formulario.get("Observaciones") or "").strip() == obs:
                        ultimo_formulario.pop("Observaciones", None)
                    # Remitente y destinatario: se borran los NIT/cédulas y el
                    # tipo vuelve a "Fijo" (el NIT fijo de la empresa) para
                    # el siguiente manifiesto.
                    for campo_nit, campo_tipo in (("NIT_Remitente_Cliente", "TipoID_Remitente_Cliente"),
                                                  ("NIT_Destinatario_Cliente", "TipoID_Destinatario_Cliente")):
                        if (ultimo_formulario.get(campo_nit) or "") == (trabajo["v"].get(campo_nit) or ""):
                            ultimo_formulario[campo_nit] = ""
                            ultimo_formulario[campo_tipo] = ""
                    import json as _json
                    if trabajo["v"].get("TipoViaje") == "Cola":
                        try:
                            filas = _json.loads(ultimo_formulario.get("ColaJSON") or "[]")
                            for fila in filas:
                                fila["observaciones"] = ""
                                for k in ("tipoid_rem", "nit_rem", "tipoid_des", "nit_des"):
                                    fila[k] = ""
                            ultimo_formulario["ColaJSON"] = _json.dumps(filas)
                        except Exception:
                            pass
                    elif trabajo["v"].get("TipoViaje") in ("Multiparada", "IdaYRegreso"):
                        try:
                            if ((ultimo_formulario.get("Consecutivo") or "").strip()
                                    == (trabajo["v"].get("Consecutivo") or "").strip()):
                                tramos = _json.loads(ultimo_formulario.get("ParadasJSON") or "[]")
                                for t in tramos:
                                    for k in ("TipoID_Remitente", "NIT_Remitente", "TipoID_Destinatario", "NIT_Destinatario"):
                                        if k in t:
                                            t[k] = ""
                                ultimo_formulario["ParadasJSON"] = _json.dumps(tramos)
                        except Exception:
                            pass
                # Con rango de consecutivos, tras un viaje exitoso el
                # consecutivo se vacía: el formulario propone el siguiente.
                if resultado.get("ok") and trabajo["v"].get("RangoConsecutivo"):
                    if trabajo["v"].get("TipoViaje") == "Cola":
                        try:
                            import json as _json
                            filas = _json.loads(ultimo_formulario.get("ColaJSON") or "[]")
                            for fila in filas:
                                fila["consecutivo"] = ""
                            ultimo_formulario["ColaJSON"] = _json.dumps(filas)
                        except Exception:
                            pass
                    elif (ultimo_formulario.get("Consecutivo") or "").strip() == (trabajo["v"].get("Consecutivo") or "").strip():
                        ultimo_formulario["Consecutivo"] = ""

            guardar_borrador()
            duracion = time.time() - trabajo["inicio"]

            if trabajo["v"].get("TipoViaje") == "Cola":
                # Se registra cada viaje de la cola por separado (con su
                # propia placa/conductor), no como un solo renglón genérico.
                viajes_cola = trabajo["v"].get("_viajes_cola", [])
                resultados_cola = resultado.get("resultados", [])
                duracion_por_viaje = duracion / len(viajes_cola) if viajes_cola else duracion
                for i, v_item in enumerate(viajes_cola):
                    resultado_item = resultados_cola[i] if i < len(resultados_cola) else {"ok": resultado.get("ok")}
                    ok_item = resultado_item.get("ok")
                    desc_item = f"Consecutivo {v_item.get('Consecutivo') or '?'} ({v_item.get('Origen', '?')} → {v_item.get('Destino', '?')})"
                    registrar_historial(
                        desc_item, ok_item, duracion_por_viaje,
                        placa=v_item.get("Placa"), cedula_conductor=v_item.get("Cedula_Conductor"),
                    )
                    if ok_item:
                        registrar_en_sheets(v_item, resultado_item, log_trabajo)
            else:
                registrar_historial(
                    trabajo["descripcion"], resultado.get("ok"), duracion,
                    placa=trabajo["v"].get("Placa"), cedula_conductor=trabajo["v"].get("Cedula_Conductor"),
                )
                if resultado.get("ok"):
                    registrar_en_sheets(trabajo["v"], resultado, log_trabajo)
        except Exception:
            # Red de seguridad final: bajo NINGUNA circunstancia este hilo
            # debe morir — si muriera, ningún viaje más se procesaría en
            # el resto de la sesión de la app (se quedarían todos
            # "Esperando turno en la fila..." para siempre), sin ningún
            # aviso visible de que eso pasó. Mejor marcar este trabajo
            # como fallido y seguir con el siguiente.
            with candado:
                trabajo["fin"] = time.time()
                trabajo["estado"] = "terminado"
                trabajo["ok"] = False


cargar_borrador()   # recupera el Récord que quedó sin terminar la vez anterior
threading.Thread(target=trabajador_de_fondo, daemon=True).start()


# Las plantillas HTML viven ahora en templates/ (login.html, formulario.html,
# progreso.html, cola.html) y se cargan con render_template().


# =========================================================================
# RUTAS
# =========================================================================

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        usuario = request.form.get("usuario", "").strip()
        password = request.form.get("password", "").strip()
        ok, mensaje_error, rndc_vinculado = validar_usuario_app(usuario, password)
        if ok:
            session["usuario_app"] = usuario
            # Rango de consecutivos propio de este usuario (columna "Rango"
            # de la hoja de usuarios); si no tiene, no hay límite.
            rango = obtener_rango_consecutivos(usuario)
            if rango:
                session["rango_consecutivos"] = rango
            else:
                session.pop("rango_consecutivos", None)
            if rndc_vinculado:
                session["usuario_rndc_vinculado"] = rndc_vinculado[0]
                session["password_rndc_vinculado"] = rndc_vinculado[1]
            else:
                session.pop("usuario_rndc_vinculado", None)
                session.pop("password_rndc_vinculado", None)
            return redirect(url_for("formulario"))
        else:
            error = mensaje_error
    return render_template('login.html', error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/descartar_record_guardado", methods=["POST"])
def descartar_record_guardado():
    """Botón 'Empezar de cero' del aviso del Récord: olvida las marcas
    (hecho/falló/sin hacer) y borra el borrador guardado en disco."""
    if "usuario_app" not in session:
        return jsonify({"ok": False}), 403
    try:
        filas = json.loads(ultimo_formulario.get("ColaJSON") or "[]")
        for fila in filas:
            fila.pop("estado", None)
            fila.pop("mensaje", None)
        ultimo_formulario["ColaJSON"] = json.dumps(filas)
    except Exception:
        pass
    ultimo_formulario.pop("_record_recuperado", None)
    try:
        if os.path.exists(ARCHIVO_BORRADOR):
            os.remove(ARCHIVO_BORRADOR)
    except Exception:
        pass
    return jsonify({"ok": True})


@app.route("/", methods=["GET"])
def formulario():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    iniciar_actualizacion_automatica_de_listas()
    sedes_reales = []
    try:
        with open(rndc_core.ARCHIVO_SEDES, "r", encoding="utf-8") as f:
            sedes_reales = json.load(f)
    except Exception:
        pass
    conductores_reales = {}
    try:
        with open(rndc_core.ARCHIVO_CONDUCTORES, "r", encoding="utf-8") as f:
            conductores_reales = json.load(f)
    except Exception:
        pass
    return render_template(
        'formulario.html', v=ultimo_formulario,
        OBSERVACIONES_POR_DEFECTO=OBSERVACIONES_POR_DEFECTO,
        sedes_reales=sedes_reales,
        conductores_reales=conductores_reales,
        stats=calcular_estadisticas(),
        rndc_vinculado=session.get("usuario_rndc_vinculado"),
        actualizacion=revisar_actualizacion(),
        VERSION_APP=VERSION_APP,
    )


@app.route("/siguiente_consecutivo")
def siguiente_consecutivo_route():
    """Para el formulario: el rango de consecutivos de este usuario y el
    siguiente número libre (o rango=None si no tiene rango asignado)."""
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    rango = session.get("rango_consecutivos")
    if not rango:
        return jsonify({"ok": True, "rango": None})
    from backend.historial import consecutivos_usados_localmente
    numero, origen = siguiente_consecutivo(rango, consecutivos_usados_localmente())
    return jsonify({
        "ok": True, "rango": rango, "numero": numero, "prefijo": rango["prefijo"],
        "agotado": numero > rango["hasta"], "quedan": max(0, rango["hasta"] - numero + 1),
        "origen": origen,
    })


def _traer_sedes(usuario_rndc, password_rndc, mensajes):
    """Trae las sedes (ciudades) reales del RNDC y las guarda en el archivo.
    Primero por el navegador (lee el desplegable real del sitio, con el
    nombre completo "Ciudad Departamento" tal como aparece en el RNDC); si
    eso falla (ej. Chrome no está listo en una PC nueva), cae al Web
    Service como respaldo -- más rápido, pero sus nombres vienen más
    cortos/inconsistentes (a veces sin el departamento)."""
    try:
        return rndc_core.obtener_lista_sedes_empresa(usuario_rndc, password_rndc, mensajes.append)
    except Exception as e_navegador:
        mensajes.append(f"(El navegador falló, probando por el Web Service: {e_navegador})")
        nit_empresa = rndc_core.FIJOS_REMESA["NUMIDPROPIETARIO"]
        return rndc_core.obtener_lista_sedes_empresa_api(usuario_rndc, password_rndc, nit_empresa, mensajes.append)


@app.route("/actualizar_sedes", methods=["POST"])
def actualizar_sedes():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    mensajes = []
    try:
        opciones = _traer_sedes(usuario_rndc, password_rndc, mensajes)
        return jsonify({"ok": True, "cantidad": len(opciones)})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "log": mensajes})


# ---------------------------------------------------------------------------
# Actualización automática de ciudades y conductores al iniciar el programa.
# Se hace UNA vez por cada vez que se abre el programa, en segundo plano, la
# primera vez que alguien abre el formulario con su usuario del RNDC ya
# vinculado. Espera a que no haya viajes en curso para no cruzarse con ellos.
# ---------------------------------------------------------------------------
estado_listas = {"sedes": "pendiente", "conductores": "pendiente"}
_actualizacion_automatica_iniciada = False
_candado_listas = threading.Lock()


def _esperar_sin_viajes_en_curso(maximo_segundos=900):
    """Espera (hasta 15 min) a que no haya viajes corriendo ni en fila."""
    limite = time.time() + maximo_segundos
    while time.time() < limite:
        with candado:
            ocupado = any(t["estado"] in ("pendiente", "corriendo") for t in trabajos)
        if not ocupado:
            return True
        time.sleep(5)
    return False


def _actualizar_listas_en_segundo_plano(usuario_rndc, password_rndc):
    for clave in ("sedes", "conductores"):
        estado_listas[clave] = "esperando"
    _esperar_sin_viajes_en_curso()
    mensajes = []
    estado_listas["sedes"] = "corriendo"
    try:
        _traer_sedes(usuario_rndc, password_rndc, mensajes)
        estado_listas["sedes"] = "ok"
    except Exception as e:
        print(f"(Actualización automática de ciudades falló: {e})")
        estado_listas["sedes"] = "error"
    # Los conductores van DESPUÉS y solo si no entró un viaje mientras tanto
    # (recorre muchas páginas del RNDC y puede tardar varios minutos).
    _esperar_sin_viajes_en_curso()
    estado_listas["conductores"] = "corriendo"
    try:
        cantidad = rndc_core.obtener_lista_conductores_empresa(usuario_rndc, password_rndc, mensajes.append)
        estado_listas["conductores"] = "ok" if cantidad else "error"
    except Exception as e:
        print(f"(Actualización automática de conductores falló: {e})")
        estado_listas["conductores"] = "error"


def iniciar_actualizacion_automatica_de_listas():
    """Arranca la actualización automática una sola vez por inicio del
    programa, y solo si ya hay usuario/contraseña del RNDC vinculados."""
    global _actualizacion_automatica_iniciada
    usuario_rndc = session.get("usuario_rndc_vinculado")
    password_rndc = session.get("password_rndc_vinculado")
    if not usuario_rndc or not password_rndc:
        return
    with _candado_listas:
        if _actualizacion_automatica_iniciada:
            return
        _actualizacion_automatica_iniciada = True
    threading.Thread(
        target=_actualizar_listas_en_segundo_plano,
        args=(usuario_rndc, password_rndc), daemon=True,
    ).start()


@app.route("/estado_listas")
def estado_listas_route():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    return jsonify({"ok": True, **estado_listas})


@app.route("/listas_actuales")
def listas_actuales():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    sedes, conductores = [], {}
    try:
        with open(rndc_core.ARCHIVO_SEDES, "r", encoding="utf-8") as f:
            sedes = json.load(f)
    except Exception:
        pass
    try:
        with open(rndc_core.ARCHIVO_CONDUCTORES, "r", encoding="utf-8") as f:
            conductores = json.load(f)
    except Exception:
        pass
    return jsonify({"ok": True, "sedes": sedes, "conductores": conductores})


@app.route("/actualizar_conductores", methods=["POST"])
def actualizar_conductores():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    mensajes = []
    try:
        conductores = rndc_core.obtener_lista_conductores_empresa(usuario_rndc, password_rndc, mensajes.append)
        return jsonify({"ok": True, "cantidad": len(conductores), "log": mensajes})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "log": mensajes})


@app.route("/verificar_tercero", methods=["POST"])
def verificar_tercero_route():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    numero_id = request.form.get("numero_id", "").strip()
    tipo_id = request.form.get("tipo_id", "C").strip() or "C"
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not numero_id:
        return jsonify({"ok": False, "error": "Escribe una cédula/NIT primero."})
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC (más abajo)."})
    try:
        resultado = rndc_core.verificar_tercero(tipo_id, numero_id, usuario_rndc, password_rndc, print)
        return jsonify({"ok": True, **resultado})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/ejecutar", methods=["POST"])
def ejecutar():
    if "usuario_app" not in session:
        return redirect(url_for("login"))

    import json

    f = request.form
    tipo_viaje = f.get("TipoViaje", "Normal")
    multiparada = tipo_viaje == "Multiparada"
    ida_y_regreso = tipo_viaje == "IdaYRegreso"
    municipal = tipo_viaje == "Municipal"
    es_cola = tipo_viaje == "Cola"

    paradas = []
    if multiparada or ida_y_regreso:
        try:
            paradas = json.loads(f.get("ParadasJSON", "[]"))
        except Exception:
            paradas = []

    cola_viajes = []
    if es_cola:
        try:
            cola_viajes = json.loads(f.get("ColaJSON", "[]"))
        except Exception:
            cola_viajes = []

    def convertir_fecha_html_a_rndc(valor):
        """El campo de calendario del formulario da 'AAAA-MM-DD'. El RNDC
        necesita 'DD/MM/AAAA'. Si está vacío, se deja vacío (se usa la
        fecha por defecto)."""
        valor = (valor or "").strip()
        if not valor:
            return ""
        try:
            anio, mes, dia = valor.split("-")
            return f"{dia}/{mes}/{anio}"
        except Exception:
            return ""

    fecha_expedicion = convertir_fecha_html_a_rndc(f.get("FechaExpedicionFecha"))
    fecha_pago = convertir_fecha_html_a_rndc(f.get("FechaPagoFecha"))

    # Campos GLOBALES: se usan igual para todos los viajes (también para
    # cada uno de la Cola). Los que varían por viaje en modo Cola
    # (Consecutivo, Placa, Origen, Destino, Producto, Peso, Cédula del
    # conductor, Flete, Anticipo) se completan por separado más abajo.
    v = {
        "Consecutivo": f.get("Consecutivo", "").strip(),
        "Origen": f.get("Origen", "").strip(),
        "Destino": f.get("Destino", "").strip(),
        "Producto": f.get("Producto", "").strip(),
        "Peso": f.get("Peso", "").strip(),
        "TipoViaje": tipo_viaje,
        "Multiparada": multiparada,
        "IdaYRegreso": ida_y_regreso,
        "Municipal": municipal,
        "Paradas": paradas,
        "Cedula_Titular": f.get("Cedula_Titular", "").strip(),
        "Nombre_Titular": f.get("Nombre_Titular", "").strip(),
        "Apellido1_Titular": f.get("Apellido1_Titular", "").strip(),
        "Apellido2_Titular": f.get("Apellido2_Titular", "").strip(),
        "Municipio_Titular": f.get("Municipio_Titular", "").strip(),
        "Direccion_Titular": f.get("Direccion_Titular", "").strip(),
        "Placa": f.get("Placa", "").strip(),
        "Placa_Remolque": f.get("Placa_Remolque", "").strip(),
        "Cedula_Conductor": f.get("Cedula_Conductor", "").strip(),
        "Tipo_Documento_Conductor": f.get("Tipo_Documento_Conductor", "C").strip() or "C",
        "Cedula_Conductor2": f.get("Cedula_Conductor2", "").strip(),
        "Tipo_Documento_Conductor2": f.get("Tipo_Documento_Conductor2", "C").strip() or "C",
        "Nombre_Conductor": f.get("Nombre_Conductor", "").strip(),
        "Apellido1_Conductor": f.get("Apellido1_Conductor", "").strip(),
        "Apellido2_Conductor": f.get("Apellido2_Conductor", "").strip(),
        "Municipio_Conductor": f.get("Municipio_Conductor", "").strip(),
        "Direccion_Conductor": f.get("Direccion_Conductor", "").strip(),
        "Tipo_Vehiculo_Nuevo": f.get("Tipo_Vehiculo_Nuevo", "").strip(),
        "Modelo_Vehiculo_Nuevo": f.get("Modelo_Vehiculo_Nuevo", "").strip(),
        "Combustible_Vehiculo_Nuevo": f.get("Combustible_Vehiculo_Nuevo", "").strip(),
        "Flete": f.get("Flete", "").strip(),
        "Anticipo": f.get("Anticipo", "").strip(),
        "Cliente": f.get("Cliente", "").strip(),
        "TipoID_Remitente_Cliente": f.get("TipoID_Remitente_Cliente", "").strip(),
        "NIT_Remitente_Cliente": f.get("NIT_Remitente_Cliente", "").strip(),
        "TipoID_Destinatario_Cliente": f.get("TipoID_Destinatario_Cliente", "").strip(),
        "NIT_Destinatario_Cliente": f.get("NIT_Destinatario_Cliente", "").strip(),
        "Observaciones": f.get("Observaciones", "").strip(),
        "FechaExpedicion": fecha_expedicion,
        "FechaPago": fecha_pago,
        "Invisible": f.get("Invisible") == "on",
        "ModoPractica": f.get("ModoPractica") == "on",
        # "Solo manifiesto": la remesa ya existe; solo se crea el manifiesto
        # (solo funciona por el Web Service, por eso fuerza UsarAPI).
        "SoloManifiesto": f.get("SoloManifiesto") == "on",
        "Remesas_Existentes": f.get("Remesas_Existentes", "").strip(),
        "UsarAPI": f.get("UsarAPI") == "on" or f.get("SoloManifiesto") == "on",
        # Quién de la empresa hizo este viaje (con qué usuario inició
        # sesión en la app) — no es lo mismo que usuario_rndc, que es la
        # cuenta del RNDC en sí (varias personas pueden compartir la
        # misma cuenta vinculada del RNDC). Viaja junto con "v" hasta el
        # registro en Google Sheets al final, y también lo heredan los
        # viajes de la cola de Récord (todos comparten este mismo dato).
        "usuario_app": session.get("usuario_app", ""),
        "RangoConsecutivo": session.get("rango_consecutivos"),
    }
    usuario_rndc = session.get("usuario_rndc_vinculado") or f.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or f.get("password_rndc", "").strip()

    # Construir la lista de viajes del Récord: TODOS comparten el mismo
    # vehículo/conductor/titular/cliente (los campos generales de arriba,
    # ya copiados en "v"), y cada uno trae sus propios Consecutivo/Fecha/
    # Origen/Destino/Producto/Peso/Flete/Anticipo/Observaciones.
    lista_viajes_cola = []
    for item in cola_viajes:
        if item.get("estado") == "ok":
            continue   # ya salió bien en un intento anterior: no se repite
        v_item = dict(v)
        fecha_item = convertir_fecha_html_a_rndc(item.get("fecha"))
        v_item.update({
            "TipoViaje": "Normal",
            "Multiparada": False,
            "IdaYRegreso": False,
            "Municipal": False,
            "Paradas": [],
            "Consecutivo": (item.get("consecutivo") or "").strip(),
            "Origen": (item.get("origen") or "").strip(),
            "Destino": (item.get("destino") or "").strip(),
            "Producto": (item.get("producto") or "").strip(),
            "Peso": (item.get("peso") or "").strip(),
            "Flete": (item.get("flete") or "").strip(),
            "Anticipo": (item.get("anticipo") or "").strip(),
            "TipoID_Remitente_Cliente": (item.get("tipoid_rem") or "").strip(),
            "NIT_Remitente_Cliente": (item.get("nit_rem") or "").strip(),
            "TipoID_Destinatario_Cliente": (item.get("tipoid_des") or "").strip(),
            "NIT_Destinatario_Cliente": (item.get("nit_des") or "").strip(),
            "Observaciones": (item.get("observaciones") or "").strip() or v["Observaciones"],
            "FechaExpedicion": fecha_item or v["FechaExpedicion"],
        })
        lista_viajes_cola.append(v_item)

    # Se recuerdan estos datos para pre-cargar el formulario la próxima
    # vez (por si algo falla y hay que volver a intentar). La contraseña
    # del RNDC NUNCA se guarda aquí, por seguridad.
    global ultimo_formulario
    ultimo_formulario = dict(v)
    ultimo_formulario["usuario_rndc"] = usuario_rndc
    ultimo_formulario["ParadasJSON"] = f.get("ParadasJSON", "[]")
    ultimo_formulario["ColaJSON"] = f.get("ColaJSON", "[]")

    if not usuario_rndc or not password_rndc:
        return "Faltan tu usuario y contraseña del RNDC.", 400

    # El Cliente es obligatorio para cualquier viaje (también para cada
    # viaje de la Cola, que comparten el mismo campo general): sin él no
    # se encola nada. Se revisa aquí en el servidor, además del "required"
    # del formulario, para que no se pueda saltar de ninguna forma.
    if not (v.get("Cliente") or "").strip():
        return "Falta el Cliente: es obligatorio para poder hacer el viaje. No se envió nada.", 400

    # Cada usuario solo puede usar consecutivos de SU rango (columna
    # "Rango" de la hoja de usuarios). Si no tiene rango, no se revisa.
    rango = v.get("RangoConsecutivo")
    if rango:
        a_revisar = [i["Consecutivo"] for i in lista_viajes_cola] if es_cola else [v["Consecutivo"]]
        for c in a_revisar:
            if not consecutivo_en_rango(c, rango):
                return (f"El consecutivo '{c}' no está en tu rango ({rango['texto']}). "
                        f"(se permite una letra al final para correcciones, ej. {rango['prefijo']}{rango['desde']}A). "
                        f"Usa uno de tu rango o pídele a quien administra la hoja de usuarios que lo ajuste. "
                        f"No se envió nada."), 400

    # El Flete también es obligatorio (menos en Récord, donde cada viaje
    # trae el suyo). Sin él, antes se llegaba a crear las Remesas y recién
    # al crear el Manifiesto salía un error raro.
    # Viaje Municipal o Urbano: el remitente siempre va con NIT y el
    # destinatario siempre con cédula (el manifiesto sale como "Viaje
    # Municipal o Urbano"). Se fuerzan aquí para que no dependa de lo que
    # haya quedado marcado en el formulario.
    if municipal:
        cedula_dest = "".join(c for c in v["NIT_Destinatario_Cliente"] if c.isdigit())
        if not cedula_dest:
            return ("Viaje Municipal: falta la cédula del destinatario (siempre va con cédula). "
                    "No se envió nada."), 400
        v["NIT_Destinatario_Cliente"] = cedula_dest
        v["TipoID_Destinatario_Cliente"] = "C"
        v["TipoID_Remitente_Cliente"] = "N"
        ultimo_formulario.update(v)

    if not es_cola and not "".join(c for c in str(v.get("Flete") or "") if c.isdigit()).strip("0"):
        return "Falta el valor del flete: es obligatorio. No se envió nada.", 400

    if es_cola:
        if not lista_viajes_cola:
            return ("Todos los viajes de este Récord ya salieron bien (✅). No se envió nada. "
                    "Si quieres repetir alguno, cámbiale algún dato o quítalo y vuelve a escribirlo."), 400
        v["_viajes_cola"] = lista_viajes_cola
        v["ColaJSON"] = f.get("ColaJSON", "[]")   # con las marcas, para 'Corregir' desde la fila de viajes
        ya_hechos = len(cola_viajes) - len(lista_viajes_cola)
        descripcion = f"Cola de {len(lista_viajes_cola)} viaje(s)"
        if ya_hechos:
            descripcion += f" (se omiten {ya_hechos} que ya salieron bien)"
    else:
        descripcion = f"Consecutivo {v.get('Consecutivo') or '?'} ({v.get('Origen', '?')} → {v.get('Destino', '?')})"
        if v.get("SoloManifiesto"):
            descripcion += " — solo manifiesto"

    # "Solo manifiesto" nunca se recuerda para el siguiente viaje: cada viaje
    # nuevo vuelve a crear remesa + manifiesto salvo que se marque a propósito.
    ultimo_formulario.pop("SoloManifiesto", None)
    ultimo_formulario.pop("Remesas_Existentes", None)
    ultimo_formulario.pop("_record_recuperado", None)
    if es_cola:
        ultimo_formulario["ColaJSON"] = f.get("ColaJSON", "[]")
    id_trabajo, posicion = agregar_trabajo(v, usuario_rndc, password_rndc, descripcion)
    guardar_borrador()
    mensaje_inicial = (
        f"Agregado a la fila (posición {posicion})." if posicion > 1
        else "Arrancando ahora mismo..."
    )

    return render_template('progreso.html', id_trabajo=id_trabajo, mensaje_inicial=mensaje_inicial)


@app.route("/reintentar/<int:id_trabajo>")
def reintentar_trabajo(id_trabajo):
    """Retoma un viaje ya TERMINADO (exitoso o con error) de la fila,
    llevando a la persona de vuelta al formulario con todos sus datos
    ya puestos — para poder corregir lo que haga falta y darle
    "Ejecutar" de nuevo, en vez de tener que volver a escribir todo
    desde cero. Solo funciona con trabajos que ya terminaron (no tiene
    sentido "corregir" uno que sigue corriendo o esperando turno)."""
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    with candado:
        trabajo = next((t for t in trabajos if t["id"] == id_trabajo), None)
    if not trabajo or trabajo["estado"] != "terminado":
        return redirect(url_for("ver_cola"))

    global ultimo_formulario
    nueva_v = dict(trabajo["v"])
    # El formulario reconstruye las filas de Multiparada/Ida y Regreso y
    # de Récord a partir de estos dos campos en formato texto (JSON) —
    # "Paradas"/"_viajes_cola" son la versión ya lista para Python que
    # se guardó junto con el trabajo, así que solo hace falta devolverla
    # a texto para que la página la vuelva a leer igual que la primera vez.
    if nueva_v.get("Paradas"):
        nueva_v["ParadasJSON"] = json.dumps(nueva_v["Paradas"])
    if nueva_v.get("_viajes_cola") and not nueva_v.get("ColaJSON"):
        # Trabajos viejos: reconstruir las filas del Récord a partir de los datos del viaje.
        nueva_v["ColaJSON"] = json.dumps([{
            "consecutivo": i.get("Consecutivo", ""), "fecha": "", "origen": i.get("Origen", ""),
            "destino": i.get("Destino", ""), "producto": i.get("Producto", ""), "peso": i.get("Peso", ""),
            "flete": i.get("Flete", ""), "anticipo": i.get("Anticipo", ""),
            "tipoid_rem": i.get("TipoID_Remitente_Cliente", ""), "nit_rem": i.get("NIT_Remitente_Cliente", ""),
            "tipoid_des": i.get("TipoID_Destinatario_Cliente", ""), "nit_des": i.get("NIT_Destinatario_Cliente", ""),
            "observaciones": i.get("Observaciones", ""),
        } for i in nueva_v["_viajes_cola"]])
    ultimo_formulario = nueva_v
    guardar_borrador()
    return redirect(url_for("formulario"))


@app.route("/cola")
def ver_cola():
    """Página con TODA la fila de trabajos (pendientes, corriendo y
    terminados), para ver de un vistazo cómo va todo."""
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    return render_template('cola.html')


@app.route("/progreso")
def progreso_trabajo():
    """Ver el detalle/log de un trabajo puntual de la fila (al hacerle
    clic desde la lista)."""
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    id_trabajo = request.args.get("id", type=int)
    with candado:
        trabajo = next((t for t in trabajos if t["id"] == id_trabajo), None)
    if not trabajo:
        return redirect(url_for("ver_cola"))
    mensajes_iniciales = {
        "pendiente": "Esperando turno en la fila...",
        "corriendo": "Ejecutando...",
        "terminado": "Terminado",
    }
    return render_template(
        'progreso.html', id_trabajo=id_trabajo,
        mensaje_inicial=mensajes_iniciales.get(trabajo["estado"], "..."),
    )


def armar_reporte_trabajo(trabajo):
    """Texto listo para pegar a quien dé soporte: versión de la app, los
    datos principales del viaje y el log completo. Solo se incluyen datos
    del viaje elegidos a propósito (nunca el usuario ni la contraseña del
    RNDC) y, como red de seguridad, cualquier contraseña que llegara a
    aparecer en el texto se tapa con asteriscos."""
    v = trabajo.get("v") or {}

    def txt(clave):
        valor = v.get(clave)
        return str(valor).strip() if valor not in (None, False) else ""

    if trabajo.get("estado") == "terminado":
        estado_texto = "Terminado con éxito" if trabajo.get("ok") else "Terminado con error"
    else:
        estado_texto = {"pendiente": "Pendiente", "corriendo": "Corriendo"}.get(
            trabajo.get("estado"), str(trabajo.get("estado")))

    lineas = [
        "=== REPORTE DE VIAJE ===",
        f"Versión de la app: {VERSION_APP}",
        f"Fecha del reporte: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}",
        f"Viaje #{trabajo.get('id')}: {trabajo.get('titulo') or trabajo.get('descripcion')}",
        f"Estado: {estado_texto}",
        "",
        "--- Datos del viaje ---",
        f"Tipo de viaje: {txt('TipoViaje') or 'Normal'}",
        f"Camino: {'Web Service' if v.get('UsarAPI') else 'Navegador'}"
        + (" (modo práctica)" if v.get("ModoPractica") else ""),
        f"Usuario de la app: {txt('usuario_app')}",
        f"Cliente: {txt('Cliente')}",
        f"Placa: {txt('Placa')}" + (f" | Remolque: {txt('Placa_Remolque')}" if txt("Placa_Remolque") else ""),
        f"Conductor: {txt('Tipo_Documento_Conductor') or 'C'} {txt('Cedula_Conductor')}"
        + (f" | Segundo conductor: {txt('Tipo_Documento_Conductor2') or 'C'} {txt('Cedula_Conductor2')}"
           if txt("Cedula_Conductor2") else ""),
        f"Titular: {txt('Cedula_Titular')}",
    ]
    viajes_cola = v.get("_viajes_cola") or []
    if viajes_cola:
        lineas.append(f"Viajes de la Cola ({len(viajes_cola)}):")
        for item in viajes_cola:
            lineas.append(
                f"  - {item.get('Consecutivo', '?')}: {item.get('Origen', '?')} → {item.get('Destino', '?')}"
                f" | {item.get('Producto', '')} | {item.get('Peso', '')} kg | flete {item.get('Flete', '')}"
            )
    else:
        lineas.append(f"Consecutivo: {txt('Consecutivo')}")
        paradas = v.get("Paradas") or []
        if paradas:
            for i, parada in enumerate(paradas, 1):
                lineas.append(f"  Parada {i}: {parada.get('Origen', '?')} → {parada.get('Destino', '?')}"
                              f" | {parada.get('Producto', '')} | {parada.get('Peso', '')} kg")
        else:
            lineas.append(f"Ruta: {txt('Origen')} → {txt('Destino')}")
            lineas.append(f"Producto: {txt('Producto')} | Peso: {txt('Peso')} kg")
        lineas.append(f"Flete: {txt('Flete')}" + (f" | Anticipo: {txt('Anticipo')}" if txt("Anticipo") else ""))
    lineas += ["", "=== LOG ==="] + list(trabajo.get("log") or [])

    texto = "\n".join(lineas)
    for secreto in (trabajo.get("password"), v.get("password_rndc")):
        if secreto and len(str(secreto)) >= 4:
            texto = texto.replace(str(secreto), "********")
    return texto


@app.route("/reporte_log")
def reporte_log():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    id_trabajo = request.args.get("id", type=int)
    with candado:
        trabajo = next((t for t in trabajos if t["id"] == id_trabajo), None)
        if not trabajo:
            return jsonify({"ok": False, "error": "No se encontró ese viaje."}), 404
        texto = armar_reporte_trabajo(trabajo)
    return jsonify({"ok": True, "texto": texto})


@app.route("/estado")
def estado():
    id_trabajo = request.args.get("id", type=int)
    with candado:
        lista = [datos_para_fila(t) for t in trabajos]
        if id_trabajo:
            trabajo = next((t for t in trabajos if t["id"] == id_trabajo), None)
            log_trabajo = list(trabajo["log"]) if trabajo else []
            estado_trabajo = trabajo["estado"] if trabajo else "desconocido"
            archivos = list(trabajo.get("archivos", [])) if trabajo else []
        else:
            log_trabajo = []
            estado_trabajo = None
            archivos = []
    return jsonify({
        "trabajos": lista,
        "log": log_trabajo,
        "estado_trabajo": estado_trabajo,
        "terminado": estado_trabajo == "terminado",
        "archivos": archivos,
    })


@app.route("/verificar_consecutivo")
def verificar_consecutivo_route():
    if "usuario_app" not in session:
        return jsonify({"repetido": False}), 401
    consecutivo = request.args.get("consecutivo", "").strip()
    hora = buscar_consecutivo_hoy(consecutivo)
    return jsonify({"repetido": hora is not None, "hora": hora})


@app.route("/sugerir_conductor")
def sugerir_conductor_route():
    if "usuario_app" not in session:
        return jsonify({"conductor": None}), 401
    placa = request.args.get("placa", "").strip()
    conductor = sugerir_conductor_para_placa(placa)
    return jsonify({"conductor": conductor})


@app.route("/abrir_carpeta", methods=["POST"])
def abrir_carpeta():
    """Abre el Explorador de Windows con el PDF ya seleccionado, listo
    para que el usuario lo arrastre él mismo a donde quiera (correo,
    chat, otra carpeta) usando el propio Explorador, que sí soporta
    arrastrar de forma confiable (a diferencia del navegador)."""
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    nombre = request.form.get("archivo", "")
    nombre_seguro = os.path.basename(nombre)
    if not nombre_seguro.lower().endswith(".pdf"):
        return jsonify({"ok": False, "error": "Solo se pueden abrir archivos PDF."})
    ruta = os.path.join(rndc_core.CARPETA_DESCARGAS, nombre_seguro)
    if not os.path.isfile(ruta):
        return jsonify({"ok": False, "error": "No se encontró ese archivo en Descargas."})
    try:
        import subprocess
        subprocess.Popen(f'explorer /select,"{ruta}"')
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


@app.route("/crear_tercero", methods=["GET"])
def crear_tercero_pagina():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    return render_template(
        "crear_tercero.html",
        rndc_vinculado=session.get("usuario_rndc_vinculado"),
        actualizacion=revisar_actualizacion(),
        VERSION_APP=VERSION_APP,
    )


@app.route("/crear_tercero", methods=["POST"])
def crear_tercero_route():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    tipo_id = request.form.get("tipo_id", "C").strip()
    numero_id = request.form.get("numero_id", "").strip()
    nombre = request.form.get("nombre", "").strip()
    apellido1 = request.form.get("apellido1", "").strip()
    apellido2 = request.form.get("apellido2", "").strip()
    municipio = request.form.get("municipio", "").strip()
    direccion = request.form.get("direccion", "").strip()
    necesita_licencia = request.form.get("necesita_licencia") == "on"
    if not numero_id or not nombre or not apellido1 or not municipio:
        return jsonify({"ok": False, "error": "Faltan datos obligatorios (identificación, nombre, "
                                                "primer apellido y municipio)."})
    mensajes = []
    try:
        if necesita_licencia:
            guardado = rndc_core.crear_tercero_via_navegador(
                usuario_rndc, password_rndc, tipo_id, numero_id, nombre, apellido1,
                apellido2 or None, municipio, direccion=direccion or None, log=mensajes.append,
            )
            if not guardado:
                return jsonify({"ok": False, "error": "No se pudo registrar por el navegador.", "log": mensajes})
        else:
            nit_empresa = rndc_core.FIJOS_REMESA["NUMIDPROPIETARIO"]
            rndc_core.crear_tercero_api(
                usuario_rndc, password_rndc, nit_empresa, tipo_id, numero_id, nombre, apellido1,
                apellido2 or None, municipio, direccion=direccion or None, log=mensajes.append,
            )
        return jsonify({"ok": True, "log": mensajes})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "log": mensajes})


@app.route("/anular", methods=["GET"])
def anular_pagina():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    return render_template(
        "anular.html",
        rndc_vinculado=session.get("usuario_rndc_vinculado"),
        actualizacion=revisar_actualizacion(),
        VERSION_APP=VERSION_APP,
        motivos=rndc_core.MOTIVOS_ANULACION_MANIFIESTO,
    )


@app.route("/anular", methods=["POST"])
def anular_route():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    numero_manifiesto = request.form.get("numero_manifiesto", "").strip()
    motivo = request.form.get("motivo", "").strip()
    manifiesto_nuevo = request.form.get("manifiesto_nuevo", "").strip()
    observaciones = request.form.get("observaciones", "").strip()
    confirmacion = request.form.get("confirmacion", "").strip()
    if not numero_manifiesto or not motivo:
        return jsonify({"ok": False, "error": "Faltan el número de manifiesto y/o el motivo."})
    if confirmacion != "ANULAR":
        return jsonify({"ok": False, "error": "Hay que escribir ANULAR para confirmar -- no se mandó nada."})
    mensajes = []
    try:
        nit_empresa = rndc_core.FIJOS_REMESA["NUMIDPROPIETARIO"]
        rndc_core.anular_manifiesto_api(
            usuario_rndc, password_rndc, nit_empresa, numero_manifiesto, motivo,
            manifiesto_nuevo=manifiesto_nuevo or None,
            observaciones=observaciones or None, log=mensajes.append,
        )
        marcar_anulado_en_sheets(numero_manifiesto, mensajes.append)
        return jsonify({"ok": True, "log": mensajes})
    except Exception as e:
        texto = str(e)
        if "cumplido" in texto.lower():
            texto += (" -- Este manifiesto tiene remesas cumplidas: primero anula el cumplido de sus "
                      "remesas en Herramientas → Anular cumplido de remesa y luego vuelve a intentar.")
        return jsonify({"ok": False, "error": texto, "log": mensajes})


@app.route("/anular_cumplido", methods=["GET"])
def anular_cumplido_pagina():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    return render_template(
        "anular_cumplido.html",
        rndc_vinculado=session.get("usuario_rndc_vinculado"),
        actualizacion=revisar_actualizacion(),
        VERSION_APP=VERSION_APP,
        motivos=rndc_core.MOTIVOS_ANULACION_CUMPLIDO,
    )


@app.route("/anular_cumplido", methods=["POST"])
def anular_cumplido_route():
    """Anula el cumplido de una o varias remesas (una llamada al RNDC por
    cada remesa). Si una
    falla, sigue con las demás y avisa el resultado de cada una."""
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    tipo = request.form.get("tipo", "inicial").strip()
    motivo = request.form.get("motivo", "").strip()
    observaciones = request.form.get("observaciones", "").strip()
    numero_manifiesto = request.form.get("numero_manifiesto", "").strip().upper()
    confirmacion = request.form.get("confirmacion", "").strip()
    remesas = [r.strip().upper() for r in re.split(r"[,;\s]+", request.form.get("remesas", "")) if r.strip()]
    if tipo not in rndc_core.TIPOS_ANULACION_CUMPLIDO:
        return jsonify({"ok": False, "error": "Tipo de anulación no válido."})
    if not remesas or not motivo:
        return jsonify({"ok": False, "error": "Faltan el consecutivo de la remesa y/o el motivo."})
    if not numero_manifiesto:
        return jsonify({"ok": False, "error": "Falta el consecutivo del manifiesto de esas remesas."})
    if len(observaciones) < 20:
        return jsonify({"ok": False, "error": "Las observaciones son obligatorias y deben tener mínimo 20 caracteres (regla del RNDC)."})
    if confirmacion != "ANULAR":
        return jsonify({"ok": False, "error": "Hay que escribir ANULAR para confirmar -- no se mandó nada."})
    nit_empresa = rndc_core.FIJOS_REMESA["NUMIDPROPIETARIO"]
    mensajes, resultados = [], []
    for remesa in remesas:
        try:
            rndc_core.anular_cumplido_remesa_api(
                usuario_rndc, password_rndc, nit_empresa, remesa, motivo, tipo=tipo,
                observaciones=observaciones, log=mensajes.append,
                numero_manifiesto=numero_manifiesto,
            )
            resultados.append({"remesa": remesa, "ok": True})
        except Exception as e:
            mensajes.append(f"❌ Remesa {remesa}: {e}")
            resultados.append({"remesa": remesa, "ok": False, "error": str(e)})
    return jsonify({"ok": all(r["ok"] for r in resultados), "resultados": resultados, "log": mensajes})


@app.route("/reimprimir", methods=["GET"])
def reimprimir_pagina():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    return render_template(
        "reimprimir.html",
        rndc_vinculado=session.get("usuario_rndc_vinculado"),
        actualizacion=revisar_actualizacion(),
        VERSION_APP=VERSION_APP,
    )


@app.route("/reimprimir", methods=["POST"])
def reimprimir_route():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    tipo_documento = request.form.get("tipo_documento", "viaje").strip()
    por = "consecutivo" if request.form.get("buscar_por") == "consecutivo" else "radicado"
    radicado = request.form.get("radicado", "").strip()
    placa = re.sub(r"[^A-Za-z0-9]", "", request.form.get("placa", "")).upper()
    if not radicado:
        return jsonify({"ok": False, "error": f"Escribe el {por} a reimprimir."})
    if tipo_documento == "viaje":
        remesas = [r.strip().upper() for r in re.split(r"[,;\s]+", request.form.get("remesas", "")) if r.strip()]
        mensajes = []
        try:
            nit_empresa = rndc_core.FIJOS_REMESA["NUMIDPROPIETARIO"]
            r = rndc_core.reimprimir_viaje_api(
                usuario_rndc, password_rndc, nit_empresa, radicado.upper(),
                remesas=remesas, placa=placa, log=mensajes.append,
            )
            if not r["archivos"]:
                return jsonify({"ok": False, "error": " ".join(r["faltantes"]) or "No se encontró ningún PDF.",
                                "log": mensajes})
            return jsonify({"ok": not r["faltantes"], **r, "log": mensajes})
        except Exception as e:
            return jsonify({"ok": False, "error": str(e), "log": mensajes})
    mensajes = []
    nombre_archivo = f"reimpreso_{tipo_documento}_{radicado}" + (f"_{placa}" if placa else "")
    try:
        archivo = rndc_core.reimprimir_documento_api(
            usuario_rndc, password_rndc, tipo_documento, radicado, nombre_archivo, mensajes.append,
            por=por,
        )
        if archivo:
            return jsonify({"ok": True, "archivo": archivo, "log": mensajes})
        return jsonify({"ok": False, "error": f"No se encontró un PDF para ese {por}.", "log": mensajes})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "log": mensajes})


# ---------------------------------------------------------------------------
# Descargar varios manifiestos a partir de sus consecutivos (Herramientas).
# Corre en segundo plano (puede tardar varios minutos) y la página va
# preguntando el avance. Cada PDF se guarda con la placa en el nombre.
# ---------------------------------------------------------------------------
MAX_CONSECUTIVOS_POR_LOTE = 100
lotes_manifiestos = {}
_candado_lotes = threading.Lock()


@app.route("/manifiestos_lote", methods=["GET"])
def manifiestos_lote_pagina():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    return render_template(
        "manifiestos_lote.html",
        rndc_vinculado=session.get("usuario_rndc_vinculado"),
        actualizacion=revisar_actualizacion(),
        VERSION_APP=VERSION_APP,
        MAX_CONSECUTIVOS=MAX_CONSECUTIVOS_POR_LOTE,
    )


def _correr_lote_manifiestos(lote, usuario_rndc, password_rndc):
    por_consecutivo = {it["consecutivo"]: it for it in lote["items"]}

    def al_empezar(consecutivo):
        por_consecutivo[consecutivo]["estado"] = "bajando"

    def al_terminar(r):
        it = por_consecutivo[r["consecutivo"]]
        it["estado"] = "ok" if r["ok"] else "error"
        it["archivo"] = r.get("archivo", "")
        it["placa"] = r.get("placa", "")
        it["error"] = r.get("error", "")
        it["aviso"] = r.get("aviso", "")

    try:
        rndc_core.reimprimir_manifiestos_por_consecutivo_api(
            usuario_rndc, password_rndc, rndc_core.FIJOS_REMESA["NUMIDPROPIETARIO"],
            [it["consecutivo"] for it in lote["items"]],
            log=lote["log"].append, al_empezar=al_empezar, al_terminar=al_terminar,
        )
    except Exception as e:
        lote["log"].append(f"❌ Error inesperado: {e}")
    finally:
        for it in lote["items"]:
            if it["estado"] in ("pendiente", "bajando"):
                it["estado"] = "error"
                it["error"] = it["error"] or "No se pudo completar."
        lote["terminado"] = True


@app.route("/manifiestos_lote/iniciar", methods=["POST"])
def manifiestos_lote_iniciar():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    usuario_rndc = session.get("usuario_rndc_vinculado") or request.form.get("usuario_rndc", "").strip()
    password_rndc = session.get("password_rndc_vinculado") or request.form.get("password_rndc", "").strip()
    if not usuario_rndc or not password_rndc:
        return jsonify({"ok": False, "error": "Faltan tu usuario y contraseña del RNDC."})
    # Los consecutivos se pueden separar con saltos de línea, espacios, comas o punto y coma.
    crudos = [t.upper() for t in re.split(r"[\s,;]+", request.form.get("consecutivos", "")) if t]
    consecutivos, invalidos = [], []
    for t in crudos:
        # Letras + números, y una letra al final si es una corrección (ej. AF62681 o AF62681A)
        if re.fullmatch(r"[A-Z]{0,5}\d{1,10}[A-Z]?", t):
            if t not in consecutivos:
                consecutivos.append(t)
        elif t not in invalidos:
            invalidos.append(t)
    if invalidos:
        return jsonify({"ok": False, "error": "Estos no parecen consecutivos de manifiesto (ej. AF62681 o AF62681A): "
                        + ", ".join(invalidos[:10]) + ("..." if len(invalidos) > 10 else "")})
    if not consecutivos:
        return jsonify({"ok": False, "error": "Pega al menos un consecutivo."})
    if len(consecutivos) > MAX_CONSECUTIVOS_POR_LOTE:
        return jsonify({"ok": False, "error": f"Máximo {MAX_CONSECUTIVOS_POR_LOTE} consecutivos por vez "
                        f"(pegaste {len(consecutivos)}). Divide la lista en partes."})
    with _candado_lotes:
        if any(not l["terminado"] for l in lotes_manifiestos.values()):
            return jsonify({"ok": False, "error": "Ya hay una descarga en curso. Espera a que termine."})
        lote_id = uuid.uuid4().hex[:12]
        lote = {
            "id": lote_id, "terminado": False, "log": [],
            "items": [{"consecutivo": c, "estado": "pendiente", "archivo": "", "placa": "", "error": "", "aviso": ""}
                      for c in consecutivos],
        }
        lotes_manifiestos[lote_id] = lote
        for viejo in list(lotes_manifiestos)[:-10]:   # solo se recuerdan los últimos 10
            lotes_manifiestos.pop(viejo, None)
    threading.Thread(target=_correr_lote_manifiestos, args=(lote, usuario_rndc, password_rndc), daemon=True).start()
    return jsonify({"ok": True, "id": lote_id, "total": len(consecutivos)})


@app.route("/manifiestos_lote/estado/<lote_id>", methods=["GET"])
def manifiestos_lote_estado(lote_id):
    if "usuario_app" not in session:
        return jsonify({"ok": False, "error": "No autenticado"}), 401
    lote = lotes_manifiestos.get(lote_id)
    if not lote:
        return jsonify({"ok": False, "error": "No se encontró esa descarga (¿se reinició el programa?)."})
    return jsonify({"ok": True, "terminado": lote["terminado"], "items": lote["items"],
                    "carpeta": rndc_core.CARPETA_DESCARGAS, "log": lote["log"][-400:],
                    "version": VERSION_APP})


@app.route("/ver_pdf")
def ver_pdf():
    """Sirve un PDF ya descargado, SOLO desde la carpeta de descargas real
    y SOLO si termina en .pdf, para no arriesgarse a mostrar cualquier
    archivo de la computadora."""
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    nombre = request.args.get("archivo", "")
    # Se usa solo el nombre del archivo (sin carpetas) para evitar que
    # alguien intente pedir un archivo de otro lugar de la computadora.
    nombre_seguro = os.path.basename(nombre)
    if not nombre_seguro.lower().endswith(".pdf"):
        return "Solo se pueden ver archivos PDF.", 400
    ruta = os.path.join(rndc_core.CARPETA_DESCARGAS, nombre_seguro)
    if not os.path.isfile(ruta):
        return "No se encontró ese archivo.", 404
    from flask import send_file
    return send_file(ruta, mimetype="application/pdf")


# =========================================================================
# MANIFIESTO PROVISIONAL (cuando el RNDC no responde y no se puede bajar el
# original). Arma un PDF con el mismo formato, solo con los datos escritos;
# NO se conecta al RNDC. Ver core/manifiesto_provisional.py.
# =========================================================================
from core import manifiesto_provisional as mprov

precarga_provisional = {"manifiestos": []}   # lo que dejó el botón del formulario (se usa una sola vez)


def _fecha_html_a_barra(valor):
    """'AAAA-MM-DD' (campo calendario) -> 'AAAA/MM/DD' (como sale en el manifiesto)."""
    return (valor or "").strip().replace("-", "/")


def _leer_json_si_existe(ruta, defecto):
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return defecto


def _nombre_conocido_de_tercero(doc):
    """Nombre que la app ya conoce de esa cédula (lista de conductores
    de la empresa, o lo que se escribió en un provisional anterior)."""
    doc = mprov._solo_digitos(doc)
    if not doc:
        return {}
    memoria = mprov.leer_memoria()
    datos = dict(memoria["terceros"].get(doc, {}))
    if not datos.get("nombre"):
        nombre = _leer_json_si_existe(rndc_core.ARCHIVO_CONDUCTORES, {}).get(doc)
        if nombre:
            datos["nombre"] = nombre
    return datos


def _completar_con_memoria(d):
    """Rellena (solo lo que esté vacío) con lo que la app ya sabe."""
    memoria = mprov.leer_memoria()
    empresa = memoria["empresa"]
    d["empresa"] = {**empresa, **(d.get("empresa") or {})}
    for clave in ("titular", "conductor", "conductor2"):
        t = d.setdefault(clave, {})
        for k, val in _nombre_conocido_de_tercero(t.get("doc")).items():
            if val and not (t.get(k) or "").strip():
                t[k] = val
    placa = mprov._solo_alfanum(d.get("placa"))
    for k, val in memoria["vehiculos"].get(placa, {}).items():
        if val and not (d.get(k) or "").strip():
            d[k] = val
    for r in d.get("remesas", []):
        for lado in ("remitente", "destinatario"):
            nit = mprov._solo_digitos(r.get(lado + "_doc"))
            if nit and not (r.get(lado + "_nombre") or "").strip():
                if nit == mprov._solo_digitos(d["empresa"].get("nit")):
                    r[lado + "_nombre"] = d["empresa"].get("nombre", "")
                elif memoria["nits"].get(nit):
                    r[lado + "_nombre"] = memoria["nits"][nit]
    return d


def _manifiesto_provisional_en_blanco():
    emp = mprov.leer_memoria()["empresa"]
    hoy = datetime.now()
    d = {
        "consecutivo": "", "fecha_expedicion": hoy.strftime("%Y/%m/%d"), "tipo_manifiesto": "General",
        "origen_viaje": "", "municipio_intermedio": "", "destino_viaje": "", "via": "",
        "titular": {}, "conductor": {}, "conductor2": {}, "placa": "", "placa_remolque": "",
        "remesas": [{"nro": "", "cantidad": "", "producto_nombre": "",
                     "remitente_doc": emp["nit"], "destinatario_doc": emp["nit"], "origen": "", "destino": ""}],
        "flete": "", "anticipo": "", "retencion_fuente": 1, "ica_por_mil": 9, "con_fopat": False,
        "lugar_pago": "", "fecha_pago": (hoy + timedelta(days=5)).strftime("%Y/%m/%d"),
        "cargue_pagado_por": "REMITENTE", "descargue_pagado_por": "DESTINATARIO",
        "observaciones": OBSERVACIONES_POR_DEFECTO, "empresa": emp,
    }
    return d


def _manifiestos_provisionales_desde_formulario(f):
    """Convierte los datos del formulario principal (los mismos nombres de
    campo que usa /ejecutar) en uno o varios manifiestos provisionales."""
    tipo_viaje = f.get("TipoViaje", "Normal")
    emp = mprov.leer_memoria()["empresa"]
    nit_emp = emp["nit"]

    def limpio(clave):
        return (f.get(clave) or "").strip()

    def base(consecutivo, fecha_html):
        d = _manifiesto_provisional_en_blanco()
        fecha = _fecha_html_a_barra(fecha_html) or datetime.now().strftime("%Y/%m/%d")
        d["consecutivo"] = consecutivo
        d["fecha_expedicion"] = fecha
        try:
            f_exp = datetime.strptime(fecha, "%Y/%m/%d")
            d["fecha_pago"] = _fecha_html_a_barra(limpio("FechaPagoFecha")) or (f_exp + timedelta(days=5)).strftime("%Y/%m/%d")
        except Exception:
            pass
        d["tipo_manifiesto"] = {"Municipal": "Municipal", "Multiparada": "Multiparada",
                                "IdaYRegreso": "Ida y Regreso"}.get(tipo_viaje, "General")
        d["titular"] = {"doc": limpio("Cedula_Titular")}
        d["conductor"] = {"doc": limpio("Cedula_Conductor")}
        if limpio("Cedula_Conductor2"):
            d["conductor2"] = {"doc": limpio("Cedula_Conductor2")}
        d["placa"] = limpio("Placa").upper()
        d["placa_remolque"] = limpio("Placa_Remolque").upper()
        d["con_fopat"] = bool(d["placa_remolque"])
        d["observaciones"] = limpio("Observaciones") or OBSERVACIONES_POR_DEFECTO
        return d

    def remesa(nro, origen, destino, producto, peso, nit_rem, nit_des):
        return {
            "nro": nro, "cantidad": mprov.formato_pesos(mprov.a_numero(peso)) if peso else "",
            "producto_nombre": producto, "origen": origen, "destino": destino,
            "remitente_doc": mprov._solo_digitos(nit_rem) or nit_emp,
            "destinatario_doc": mprov._solo_digitos(nit_des) or nit_emp,
        }

    def cerrar(d, origen, destino, flete, anticipo):
        d["origen_viaje"], d["destino_viaje"], d["lugar_pago"] = origen, destino, destino
        d["flete"], d["anticipo"] = flete, anticipo
        d["ica_por_mil"] = int(rndc_core.calcular_retencion_ica(origen, destino, "9"))
        return _completar_con_memoria(d)

    resultado = []
    if tipo_viaje == "Cola":
        try:
            cola = json.loads(f.get("ColaJSON", "[]"))
        except Exception:
            cola = []
        for it in cola:
            d = base((it.get("consecutivo") or "").strip(), it.get("fecha") or limpio("FechaExpedicionFecha"))
            if (it.get("observaciones") or "").strip():
                d["observaciones"] = it["observaciones"].strip()
            d["remesas"] = [remesa(d["consecutivo"], (it.get("origen") or "").strip(), (it.get("destino") or "").strip(),
                                   (it.get("producto") or "").strip(), (it.get("peso") or "").strip(),
                                   it.get("nit_rem"), it.get("nit_des"))]
            resultado.append(cerrar(d, d["remesas"][0]["origen"], d["remesas"][0]["destino"],
                                    (it.get("flete") or "").strip(), (it.get("anticipo") or "").strip()))
        return resultado

    d = base(limpio("Consecutivo"), limpio("FechaExpedicionFecha"))
    if tipo_viaje in ("Multiparada", "IdaYRegreso"):
        try:
            paradas = json.loads(f.get("ParadasJSON", "[]"))
        except Exception:
            paradas = []
        letras = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        d["remesas"] = [
            remesa(f"{d['consecutivo']}{letras[i % 26]}", p.get("Origen", ""), p.get("Destino", ""),
                   p.get("Producto", ""), p.get("Peso", ""),
                   p.get("NIT_Remitente") or limpio("NIT_Remitente_Cliente"),
                   p.get("NIT_Destinatario") or limpio("NIT_Destinatario_Cliente"))
            for i, p in enumerate(paradas)
        ] or d["remesas"]
        origen = paradas[0].get("Origen", "") if paradas else limpio("Origen")
        destino = paradas[-1].get("Destino", "") if paradas else limpio("Destino")
        if tipo_viaje == "IdaYRegreso" and len(paradas) >= 2:
            d["municipio_intermedio"] = paradas[0].get("Destino", "")
    else:
        origen, destino = limpio("Origen"), limpio("Destino")
        d["remesas"] = [remesa(d["consecutivo"], origen, destino, limpio("Producto"), limpio("Peso"),
                               limpio("NIT_Remitente_Cliente"), limpio("NIT_Destinatario_Cliente"))]
    resultado.append(cerrar(d, origen, destino, limpio("Flete"), limpio("Anticipo")))
    return resultado


@app.route("/manifiesto_provisional", methods=["GET"])
def manifiesto_provisional_pagina():
    if "usuario_app" not in session:
        return redirect(url_for("login"))
    manifiestos = precarga_provisional["manifiestos"] or [_manifiesto_provisional_en_blanco()]
    precarga_provisional["manifiestos"] = []     # se usa una sola vez
    return render_template("manifiesto_provisional.html", manifiestos=manifiestos)


@app.route("/manifiesto_provisional/precargar", methods=["POST"])
def manifiesto_provisional_precargar():
    """Lo llama el botón 'Manifiesto provisional' del formulario: deja los
    datos que ya se escribieron para que la pantalla del provisional salga llena."""
    if "usuario_app" not in session:
        return jsonify({"ok": False, "mensaje": "Sesión no válida."}), 403
    try:
        precarga_provisional["manifiestos"] = _manifiestos_provisionales_desde_formulario(request.form)
        return jsonify({"ok": True})
    except Exception as e:
        precarga_provisional["manifiestos"] = []
        return jsonify({"ok": False, "mensaje": f"No se pudo preparar el manifiesto: {e}"})


@app.route("/manifiesto_provisional/buscar", methods=["GET"])
def manifiesto_provisional_buscar():
    """Datos que la app ya conoce de una cédula, una placa o un NIT (para
    autocompletar mientras se escribe)."""
    if "usuario_app" not in session:
        return jsonify({"ok": False}), 403
    memoria = mprov.leer_memoria()
    cedula = request.args.get("cedula", "")
    placa = mprov._solo_alfanum(request.args.get("placa", ""))
    nit = mprov._solo_digitos(request.args.get("nit", ""))
    respuesta = {"ok": True}
    if cedula:
        respuesta["tercero"] = _nombre_conocido_de_tercero(cedula)
    if placa:
        respuesta["vehiculo"] = memoria["vehiculos"].get(placa, {})
    if nit:
        nombre = memoria["nits"].get(nit, "")
        if nit == mprov._solo_digitos(memoria["empresa"].get("nit")):
            nombre = memoria["empresa"].get("nombre", "")
        respuesta["nit_nombre"] = nombre
    return jsonify(respuesta)


@app.route("/manifiesto_provisional/generar", methods=["POST"])
def manifiesto_provisional_generar():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "mensaje": "Sesión no válida."}), 403
    try:
        d = request.get_json(force=True, silent=True) or {}
        consecutivo = (d.get("consecutivo") or "").strip().upper()
        if not consecutivo:
            return jsonify({"ok": False, "mensaje": "Falta el consecutivo del manifiesto."})
        d["consecutivo"] = consecutivo
        if not "".join(c for c in str(d.get("flete") or "") if c.isdigit()).strip("0"):
            return jsonify({"ok": False, "mensaje": f"Manifiesto {consecutivo}: falta el valor del flete."})
        placa = re.sub(r"[^A-Za-z0-9]", "", d.get("placa") or "").upper()
        nombre = f"Manifiesto_PROVISIONAL_{re.sub(r'[^A-Za-z0-9_-]', '', consecutivo)}" + (f"_{placa}" if placa else "") + ".pdf"
        os.makedirs(rndc_core.CARPETA_DESCARGAS, exist_ok=True)
        mprov.generar_pdf_provisional(d, os.path.join(rndc_core.CARPETA_DESCARGAS, nombre))
        mprov.recordar_datos(d)
        return jsonify({"ok": True, "archivo": nombre, "carpeta": rndc_core.CARPETA_DESCARGAS})
    except Exception as e:
        return jsonify({"ok": False, "mensaje": f"No se pudo generar el PDF: {e}"})


@app.route("/estado_actualizacion", methods=["GET"])
def estado_actualizacion():
    try:
        return jsonify({
            "token_configurado": bool(actualizador.leer_token()),
            "version": actualizador.leer_version_actual(),
        })
    except Exception as e:
        return jsonify({"token_configurado": False, "version": {}, "error": str(e)})


@app.route("/hay_actualizacion", methods=["GET"])
def hay_actualizacion():
    """Lo consulta la franja de aviso de la barra superior (en segundo
    plano, para no demorar la pantalla). Nunca da error: si no se puede
    saber, responde 'al día' y no se muestra nada."""
    try:
        return jsonify(actualizador.estado_aviso_actualizacion(VERSION_APP))
    except Exception:
        return jsonify({"estado": "al_dia", "version_nueva": "", "version_actual": VERSION_APP})


@app.route("/guardar_token_actualizacion", methods=["POST"])
def guardar_token_actualizacion():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "mensaje": "Sesión no válida."}), 403
    try:
        token = (request.form.get("token") or "").strip()
        if not token:
            return jsonify({"ok": False, "mensaje": "El token no puede estar vacío."})
        actualizador.guardar_token(token)
        return jsonify({"ok": True, "mensaje": "Token guardado en esta computadora."})
    except Exception as e:
        return jsonify({"ok": False, "mensaje": f"Error inesperado guardando el token: {e}"})


@app.route("/actualizar_codigo", methods=["POST"])
def actualizar_codigo():
    if "usuario_app" not in session:
        return jsonify({"ok": False, "mensaje": "Sesión no válida."}), 403
    try:
        ok, mensaje = actualizador.actualizar_desde_github()
        if ok:
            actualizador.marcar_actualizacion_aplicada()
        return jsonify({"ok": ok, "mensaje": mensaje})
    except Exception as e:
        import traceback
        detalle = traceback.format_exc()[-500:]
        return jsonify({"ok": False, "mensaje": f"Error inesperado actualizando: {e}\n{detalle}"})


def iniciar_servidor_flask_en_hilo():
    """Arranca el servidor Flask en un hilo aparte y espera de verdad a
    que responda antes de devolver el control (en vez de una pausa fija,
    que a veces no alcanza — sobre todo la primera vez que corre en una
    computadora, cuando el antivirus revisa más a fondo un programa
    nuevo). Deliberadamente NO toca nada de la ventana (pywebview): eso
    vive aparte, en lanzador.py, con sus propios imports "estáticos" —
    así, aunque este archivo se cargue desde una carpeta actualizable,
    la parte de la ventana (la única que alguna vez dio problemas al
    cargarse así) nunca se ve afectada.

    Devuelve (ok, mensaje_error_o_None)."""
    error_arranque_flask = []

    def iniciar_servidor_flask():
        try:
            app.run(host="127.0.0.1", port=5000, debug=False, threaded=True, use_reloader=False)
        except Exception as e:
            error_arranque_flask.append(str(e))

    hilo_flask = threading.Thread(target=iniciar_servidor_flask, daemon=True)
    hilo_flask.start()

    servidor_listo = False
    for intento in range(60):  # hasta 30 segundos de margen (60 x 0.5s)
        if error_arranque_flask:
            break
        try:
            requests.get("http://127.0.0.1:5000/login", timeout=1)
            servidor_listo = True
            break
        except Exception:
            time.sleep(0.5)

    if servidor_listo:
        return True, None

    mensaje_error = (
        "El programa no pudo iniciar su servidor interno, así que la "
        "ventana habría quedado en blanco con un error de conexión.\n\n"
    )
    if error_arranque_flask:
        texto_error = error_arranque_flask[0]
        if "Address already in use" in texto_error or "10048" in texto_error or "10013" in texto_error:
            mensaje_error += (
                "La causa más probable: ya hay OTRA copia de Automatización RNDC "
                "abierta (aunque no se vea en pantalla, puede seguir corriendo de "
                "fondo). Abre el Administrador de tareas (Ctrl+Shift+Esc), busca "
                "'AutomatizacionRNDC' o 'Innova', y termina esa tarea. Luego vuelve "
                "a abrir el programa."
            )
        else:
            mensaje_error += f"Motivo técnico: {texto_error}"
        return False, mensaje_error

    mensaje_error += (
        "El servidor tardó más de 30 segundos en responder (posiblemente el "
        "antivirus lo está revisando a fondo, sobre todo la primera vez que "
        "se usa en esta computadora)."
    )
    # Este caso (solo lentitud, sin un error real) no se trata como fatal:
    # quien llame puede decidir abrir la ventana de todas formas, por si
    # el servidor arranca en los próximos segundos mientras esta carga.
    return None, mensaje_error


if __name__ == "__main__":
    # Esto es solo para poder probar "python servidor_web.py" sueltos,
    # en desarrollo. El .exe de verdad usa lanzador.py como punto de
    # entrada (ver ese archivo para el arranque real de la ventana).
    servidor_listo, mensaje_error = iniciar_servidor_flask_en_hilo()

    if servidor_listo is False:
        try:
            print("AVISO:", mensaje_error)
        except Exception:
            pass
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, mensaje_error, "Automatización RNDC - No se pudo iniciar", 0x10)
        except Exception:
            pass
        sys.exit(1)
    elif servidor_listo is None:
        try:
            print("AVISO:", mensaje_error)
        except Exception:
            pass

    try:
        import webview
        webview.create_window(
            "Innova - Automatización RNDC",
            "http://localhost:5000",
            width=1250, height=850, min_size=(950, 650),
        )
        webview.start()
        os._exit(0)
    except ImportError:
        # Si pywebview no está instalado (ej: corriendo con
        # "python servidor_web.py" sin haber instalado requirements.txt
        # completo), se cae de vuelta al navegador normal.
        import webbrowser
        webbrowser.open("http://localhost:5000")
        print("Servidor iniciado. Abre en tu navegador: http://localhost:5000")
        while True:
            time.sleep(3600)
