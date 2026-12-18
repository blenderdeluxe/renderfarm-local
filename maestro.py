# -*- coding: utf-8 -*-
"""
RenderFarm Local - MAESTRO
Cola de trabajos, panel web, mapa visual de sala, reparto de frames y galeria.
Solo libreria estandar de Python (funciona con Python Embeddable).
"""
import glob
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PUERTO = int(os.environ.get("RENDERFARM_PORT", "8000"))
PUERTO_UDP = 8912
PUERTO_UDP_AGENTE = 8913   # avisos directos a los agentes (cruzan subred)

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_ARCHIVO = os.path.join(BASE, "maestro.log")
PANEL = os.path.join(BASE, "panel.html")
CARPETA_SALIDA = os.path.join(BASE, "renders_terminados")
ARCHIVO_ESTADO = os.path.join(BASE, "estado_trabajo.json")
ARCHIVO_MAPA = os.path.join(BASE, "mapa_sala.json")
os.makedirs(CARPETA_SALIDA, exist_ok=True)

lock = threading.Lock()
trabajo = None      # trabajo en curso
ultimo = None       # ultimo trabajo terminado
cola = []           # trabajos esperando
historial = []      # trabajos anteriores (maximo 5)
nodos = {}
eventos = []
pausado = False     # pausa global: no se asignan frames nuevos

# Reintentos tipo Flamenco: un frame no muere al primer fallo y un PC que falla
# repetido en un trabajo se aparta de ESE trabajo sin salir de la granja.
def _entero_env(nombre, defecto, minimo=1):
    raw = os.environ.get(nombre)
    if not raw:
        return defecto
    try:
        return max(minimo, int(raw))
    except ValueError:
        return defecto


SOFTFAIL_MAX = _entero_env("RENDERFARM_SOFTFAIL_MAX", 3, 2)      # PCs distintos que deben fallar un frame
BLOCKLIST_THRESHOLD = _entero_env("RENDERFARM_BLOCKLIST", 3, 1)  # fallas de un PC en un trabajo para bloqueado
TOTAL_FALLOS_MAX = SOFTFAIL_MAX + 1                              # tope duro de intentos por frame

MAPA_DEFECTO = {
    "nombre": "Sala de Clases",
    "filas": 5,
    "columnas": 6,
    "frente": "Pizarra / Proyector",
    "celdas": {}
}
mapa_sala = dict(MAPA_DEFECTO)

# ---------------------------------------------------------- software
CARPETA_SOFTWARE = os.path.join(BASE, "cache_software")
os.makedirs(CARPETA_SOFTWARE, exist_ok=True)
PLATAFORMAS = {"windows": ("windows-x64", "zip"), "linux": ("linux-x64", "tar.xz")}
BLENDER_BASE = os.environ.get("RENDERFARM_BLENDER_URL",
                              "https://download.blender.org/release/Blender{version}/")
BLENDER_ULTIMAS = {"4.2": "4.2.20", "4.5": "4.5.9", "5.0": "5.0.1",
                   "5.1": "5.1.2", "5.2": "5.2.5", "5.3": "5.3.0"}
software_estado = {}
_paquetes = {}


def _clave_sw(ver, plat):
    return "%s-%s" % (ver, plat)


def _escanear_software():
    """Registra paquetes ya descargados para no volver a bajarlos."""
    for nombre in os.listdir(CARPETA_SOFTWARE):
        m = re.match(r"blender-(\d+\.\d+)", nombre)
        if not m or not (nombre.endswith(".zip") or nombre.endswith(".tar.xz")):
            continue
        plat = "windows" if "windows" in nombre else "linux"
        ruta = os.path.join(CARPETA_SOFTWARE, nombre)
        software_estado[_clave_sw(m.group(1), plat)] = {
            "estado": "listo", "pct": 100, "archivo": ruta,
            "mb": round(os.path.getsize(ruta) / 1048576.0)}


def estado_software(ver, plat="windows"):
    if plat not in PLATAFORMAS:
        plat = "windows"
    return software_estado.get(_clave_sw(ver, plat), {"estado": "ausente", "pct": 0})


def descubrir_paquete(version, plataforma):
    """Busca el ultimo paquete real de esa version en blender.org."""
    clave = (version, plataforma)
    if clave in _paquetes:
        return _paquetes[clave]
    sufijo, ext = PLATAFORMAS[plataforma]
    base = BLENDER_BASE.format(version=version)
    nombre = None
    if base.startswith("http"):
        try:
            with urllib.request.urlopen(base, timeout=20) as r:
                html = r.read().decode("utf-8", "ignore")
            pat = r"blender-(\d+\.\d+\.\d+)-%s\.%s" % (re.escape(sufijo), re.escape(ext))
            cands = re.findall(pat, html)
            if cands:
                mejor = max(cands, key=lambda v: tuple(int(x) for x in v.split(".")))
                nombre = "blender-%s-%s.%s" % (mejor, sufijo, ext)
        except Exception as e:
            log_evento("warn", "No pude listar el deposito de Blender (%s)" % e)
    if not nombre:
        full = BLENDER_ULTIMAS.get(version)
        if not full:
            raise RuntimeError("No hay paquete conocido para Blender %s" % version)
        nombre = "blender-%s-%s.%s" % (full, sufijo, ext)
    _paquetes[clave] = (nombre, base + nombre)
    return _paquetes[clave]


def preparar_software(version, plataforma="windows"):
    """Descarga el paquete una sola vez en el maestro; los agentes lo bajan por LAN."""
    if plataforma not in PLATAFORMAS:
        plataforma = "windows"
    clave = _clave_sw(version, plataforma)
    e = software_estado.get(clave)
    if e and e["estado"] in ("descargando", "listo"):
        return e
    software_estado[clave] = {"estado": "descargando", "pct": 0, "mb": 0}
    threading.Thread(target=_bajar_software, args=(version, plataforma), daemon=True).start()
    return software_estado[clave]


def _bajar_software(version, plataforma):
    clave = _clave_sw(version, plataforma)
    try:
        nombre, url = descubrir_paquete(version, plataforma)
        destino = os.path.join(CARPETA_SOFTWARE, nombre)
        parcial = destino + ".part"
        log_evento("info", "Descargando Blender %s para la sala (una sola vez)" % version)
        with urllib.request.urlopen(url, timeout=60) as r, open(parcial, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            leido = 0
            while True:
                trozo = r.read(262144)
                if not trozo:
                    break
                f.write(trozo)
                leido += len(trozo)
                software_estado[clave] = {
                    "estado": "descargando", "mb": round(leido / 1048576.0),
                    "pct": round(leido * 100.0 / total) if total else 0}
        os.replace(parcial, destino)
        software_estado[clave] = {"estado": "listo", "pct": 100, "archivo": destino,
                                  "mb": round(os.path.getsize(destino) / 1048576.0)}
        log_evento("ok", "Blender %s listo en el maestro (%s MB)" % (version, software_estado[clave]["mb"]))
    except Exception as e:
        software_estado[clave] = {"estado": "error", "pct": 0, "detalle": str(e)}
        log_evento("err", "No pude preparar Blender %s: %s" % (version, e))


_escanear_software()


CODIGOS = {"pendiente": "pend", "en_proceso": "run", "completado": "ok", "error": "err"}

ANSI = {"ok": "\033[32m", "run": "\033[36m", "warn": "\033[33m", "err": "\033[31m",
        "info": "\033[90m"}


def habilitar_ansi():
    if os.name != "nt":
        return True
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-11)
        modo = ctypes.c_uint32()
        if not k.GetConsoleMode(h, ctypes.byref(modo)):
            return False
        return bool(k.SetConsoleMode(h, modo.value | 0x0004))
    except Exception:
        return False


COLOR = habilitar_ansi()


def _log_archivo(linea):
    """Deja rastro en maestro.log aunque la ventana se cierre."""
    try:
        if os.path.exists(LOG_ARCHIVO) and os.path.getsize(LOG_ARCHIVO) > 2 * 1024 * 1024:
            os.replace(LOG_ARCHIVO, LOG_ARCHIVO + ".1")
        with open(LOG_ARCHIVO, "a", encoding="utf-8", errors="replace") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def log_evento(nivel, texto):
    eventos.append({"t": time.time(), "nivel": nivel, "texto": texto})
    if len(eventos) > 400:
        del eventos[:120]
    etiqueta = {"ok": "OK", "run": "RUN", "warn": "WARN", "err": "ERR", "info": "INFO"}.get(nivel, nivel.upper())
    color = ANSI.get(nivel, "") if COLOR else ""
    reset = "\033[0m" if COLOR else ""
    print("%s  %s%-4s%s %s" % (time.strftime("%H:%M:%S"), color, etiqueta, reset, texto), flush=True)
    _log_archivo("%s  %-4s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), etiqueta, texto))


def ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


MI_IP = ip_local()
MI_HOSTNAME = socket.gethostname().split(".")[0].upper()
CONTADOR = [0]


# ---------------------------------------------------------------- mapa sala
def validar_mapa(datos):
    if not isinstance(datos, dict):
        raise ValueError("Formato de mapa invalido")
    filas = max(1, min(20, int(datos.get("filas", 5))))
    columnas = max(1, min(20, int(datos.get("columnas", 6))))
    nombre = str(datos.get("nombre") or "Sala de Clases").strip()[:80]
    frente = str(datos.get("frente") or "Pizarra / Proyector").strip()[:80]
    celdas_in = datos.get("celdas") or {}
    celdas_out = {}
    if isinstance(celdas_in, dict):
        for k, v in celdas_in.items():
            if not isinstance(v, dict):
                continue
            m = re.match(r"^(\d+),(\d+)$", str(k))
            if not m:
                continue
            r, c = int(m.group(1)), int(m.group(2))
            if r < 0 or r >= filas or c < 0 or c >= columnas:
                continue
            tipo = v.get("tipo", "pc")
            if tipo not in ("pc", "docente", "obstaculo"):
                continue
            celda = {
                "tipo": tipo,
                "etiqueta": str(v.get("etiqueta") or "").strip()[:30],
            }
            if tipo == "pc":
                celda["hostname"] = str(v.get("hostname") or "").strip().upper()[:64]
            celdas_out["%d,%d" % (r, c)] = celda
    return {
        "nombre": nombre,
        "filas": filas,
        "columnas": columnas,
        "frente": frente,
        "celdas": celdas_out,
    }


def guardar_mapa():
    tmp = ARCHIVO_MAPA + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(mapa_sala, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ARCHIVO_MAPA)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def cargar_mapa():
    global mapa_sala
    if not os.path.exists(ARCHIVO_MAPA):
        mapa_sala = dict(MAPA_DEFECTO)
        mapa_sala["celdas"] = {}
        return
    try:
        with open(ARCHIVO_MAPA, encoding="utf-8") as f:
            mapa_sala = validar_mapa(json.load(f))
    except (OSError, ValueError):
        mapa_sala = dict(MAPA_DEFECTO)
        mapa_sala["celdas"] = {}


# ---------------------------------------------------------------- estado
def guardar_estado():
    """Escritura atomica: si se corta la luz, el JSON anterior sigue intacto."""
    datos = {"trabajo": trabajo, "ultimo": ultimo, "cola": cola,
             "historial": historial, "nodos": nodos, "pausado": pausado}
    tmp = ARCHIVO_ESTADO + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(datos, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ARCHIVO_ESTADO)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _normalizar_job(j):
    """Campos nuevos en trabajos guardados por versiones anteriores."""
    j.setdefault("bloqueados", {})
    for f in j["frames"].values():
        f.setdefault("fallos", [])
        f.setdefault("intentos", 0)


def cargar_estado():
    global trabajo, ultimo, cola, historial, nodos, pausado
    if not os.path.exists(ARCHIVO_ESTADO):
        return
    try:
        with open(ARCHIVO_ESTADO, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return
    for clave in ("trabajo", "ultimo"):
        j = d.get(clave)
        if j:
            j["frames"] = {int(k): v for k, v in j["frames"].items()}
            _normalizar_job(j)
            if clave == "trabajo":
                for v in j["frames"].values():
                    if v["estado"] == "en_proceso":
                        v["estado"] = "pendiente"
                j.setdefault("iniciado_ts", time.time())
    trabajo = d.get("trabajo")
    ultimo = d.get("ultimo")
    cola = d.get("cola", [])
    for j in cola:
        j["frames"] = {int(k): v for k, v in j["frames"].items()}
        _normalizar_job(j)
    historial = d.get("historial", [])
    for j in historial:
        j["frames"] = {int(k): v for k, v in j["frames"].items()}
        _normalizar_job(j)
    nodos = d.get("nodos", {})
    pausado = bool(d.get("pausado"))


def nuevo_id():
    CONTADOR[0] += 1
    return "%d-%d" % (int(time.time()), CONTADOR[0])


def resumen_de(j):
    """Resumen de un trabajo para el panel."""
    if not j:
        return None
    frames = j["frames"]
    ahora = time.time()
    estados = [f["estado"] for f in frames.values()]
    completados = estados.count("completado")
    errores = estados.count("error")
    en_proceso = [{"frame": n, "nodo": f.get("nodo") or "?"}
                  for n, f in sorted(frames.items()) if f["estado"] == "en_proceso"]

    duraciones = [(n, f["fin_ts"] - f["inicio_ts"]) for n, f in sorted(frames.items())
                  if f["estado"] == "completado" and f.get("fin_ts") and f.get("inicio_ts")]
    segundos = [round(d, 2) for _, d in duraciones]
    promedio = (sum(segundos) / len(segundos)) if segundos else 0.0

    pendientes = estados.count("pendiente") + estados.count("en_proceso")
    en_curso = len({f.get("nodo") for f in frames.values()
                    if f["estado"] == "en_proceso" and f.get("nodo")}) or 1
    eta = (promedio * pendientes / en_curso) if promedio else 0
    base = j.get("iniciado_ts") or j.get("creado_ts") or ahora
    transcurrido = max(0.0, ahora - base) if j.get("iniciado_ts") else 0
    velocidad = (completados / transcurrido * 60.0) if transcurrido > 5 else 0

    return {
        "id": j["id"],
        "archivo": os.path.basename(j["archivo"]),
        "ruta": j["archivo"],
        "software": j["software"],
        "version": j.get("version", "auto"),
        "motor": j.get("motor", "auto"),
        "formato": j.get("formato", "auto"),
        "dispositivo": j.get("dispositivo", "auto"),
        "timeout": j.get("timeout", 900),
        "salida": j["carpeta_salida"],
        "rango": [j["inicio"], j["fin"]],
        "total": len(estados),
        "completados": completados,
        "en_proceso": estados.count("en_proceso"),
        "errores": errores,
        "cancelado": bool(j.get("cancelado")),
        "terminado": (completados + errores) == len(estados),
        "en_proceso_detalle": en_proceso,
        "promedio": round(promedio, 1),
        "eta": round(eta),
        "transcurrido": round(transcurrido),
        "velocidad": round(velocidad, 1),
        "spark": [s for s in segundos][-200:],
        "bloqueados": sorted((j.get("bloqueados") or {}).keys()),
        "frames": [[n, CODIGOS.get(f["estado"], "pend"), f.get("nodo") or "",
                    1 if f.get("archivo") else 0, f.get("intentos", 0)]
                   for n, f in sorted(frames.items())],
    }


def versiones_instaladas():
    """Versiones que reportan los nodos conectados."""
    bl, my = set(), set()
    for n in nodos.values():
        for v in (n.get("blenders") or {}):
            bl.add(v)
        for v in (n.get("mayas") or {}):
            my.add(v)
    return {"blender": sorted(bl, key=lambda x: [int(p) for p in x.split(".") if p.isdigit()], reverse=True),
            "maya": sorted(my, reverse=True)}


def nodos_compatibles(software, version, excluir=None):
    total = 0
    for h, n in nodos.items():
        if excluir and h == excluir:
            continue
        if not n.get("registrado"):
            continue
        if software == "blender":
            if version in ("auto", "", None):
                total += 1 if n.get("blender") else 0
            else:
                total += 1 if version in (n.get("blenders") or {}) else 0
        else:
            if version in ("auto", "", None):
                total += 1 if n.get("maya") else 0
            else:
                total += 1 if version in (n.get("mayas") or {}) else 0
    return total


def resumen_nodos():
    ahora = time.time()
    en_proceso = {}
    if trabajo:
        for num, f in trabajo["frames"].items():
            if f["estado"] == "en_proceso" and f.get("nodo"):
                en_proceso[f["nodo"]] = num

    hechos = {}
    ref = trabajo or ultimo
    if ref:
        for f in ref["frames"].values():
            if f["estado"] == "completado" and f.get("nodo"):
                hechos[f["nodo"]] = hechos.get(f["nodo"], 0) + 1
    total_hechos = sum(hechos.values())

    sw = trabajo["software"] if trabajo else None
    ver = trabajo.get("version", "auto") if trabajo else "auto"

    salida = []
    for h, n in nodos.items():
        visto = n.get("ultimo", 0)
        if visto and ahora - visto > 600:
            continue
        conectado = bool(visto) and (ahora - visto) <= 20
        if h in en_proceso:
            estado = "renderizando"
        elif n.get("pausado"):
            estado = "pausado"
        elif not conectado:
            estado = "desconectado"
        elif sw:
            disponible = False
            if sw == "blender":
                disponible = bool(n.get("blender")) if ver in ("auto", "", None) else ver in (n.get("blenders") or {})
            else:
                disponible = bool(n.get("maya")) if ver in ("auto", "", None) else ver in (n.get("mayas") or {})
            estado = "listo" if disponible else "sin_version"
        else:
            estado = "listo"

        salida.append({
            "hostname": h,
            "ip": n.get("ip", ""),
            "cpu": n.get("cpu", "?"),
            "gpu": n.get("gpu", "?"),
            "seg": n.get("ultimo_seg"),
            "promedio_seg": n.get("promedio_seg"),
            "blender": bool(n.get("blender")),
            "maya": bool(n.get("maya")),
            "blenders": sorted((n.get("blenders") or {}), reverse=True),
            "mayas": sorted((n.get("mayas") or {}), reverse=True),
            "pausado": bool(n.get("pausado")),
            "estado": estado,
            "frame_actual": en_proceso.get(h),
            "frames": hechos.get(h, 0),
            "aporte": round(hechos.get(h, 0) * 100.0 / total_hechos) if total_hechos else 0,
            "visto": round(ahora - visto) if visto else None,
        })

    orden = {"renderizando": 0, "listo": 1, "pausado": 2, "sin_version": 3, "desconectado": 4}
    salida.sort(key=lambda x: (orden.get(x["estado"], 9), x["hostname"]))
    return salida


# ---------------------------------------------------------------- trabajos
def hash_archivo(ruta):
    """Huella corta del archivo: evita reusar cache de una escena distinta igual de grande."""
    h = hashlib.sha256()
    try:
        with open(ruta, "rb") as f:
            while True:
                bloque = f.read(1048576)
                if not bloque:
                    break
                h.update(bloque)
    except OSError:
        return ""
    return h.hexdigest()[:16]


FPS_MAYA = {"game": 15, "film": 24, "pal": 25, "ntsc": 30,
            "show": 48, "palf": 50, "ntscf": 60}


def frames_del_rango(inicio, fin, datos):
    """Todos los frames, una muestra de 3 (prueba) o uno cada N (paso)."""
    prueba = str(datos.get("prueba") or "").strip().lower() in ("1", "true", "si", "sí", "on")
    try:
        paso = max(1, int(datos.get("paso") or 1))
    except (TypeError, ValueError):
        paso = 1
    if prueba:
        return sorted({inicio, (inicio + fin) // 2, fin})
    if paso > 1:
        return list(range(inicio, fin + 1, paso))
    return list(range(inicio, fin + 1))


def _blender_instalado():
    for nombre in ("blender", "blender.exe"):
        ruta = shutil.which(nombre)
        if ruta:
            return ruta
    patrones = [r"C:\Program Files\Blender Foundation\Blender*\blender.exe",
                "/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender",
                os.path.expanduser("~/Descargas/blender-*/blender"),
                os.path.expanduser("~/blender*/blender")]
    for patron in patrones:
        hallados = sorted(glob.glob(patron))
        if hallados:
            return hallados[-1]
    return None


def _mayapy():
    for nombre in ("mayapy", "mayapy.exe"):
        ruta = shutil.which(nombre)
        if ruta:
            return ruta
    for patron in (r"C:\Program Files\Autodesk\Maya*\bin\mayapy.exe",
                   "/usr/autodesk/maya*/bin/mayapy"):
        hallados = sorted(glob.glob(patron))
        if hallados:
            return hallados[-1]
    return None


def metadatos_ma(ruta):
    inicio = fin = None
    fps = 24.0
    try:
        with open(ruta, "r", encoding="utf-8", errors="ignore") as f:
            for i, linea in enumerate(f):
                if i > 600:
                    break
                if "currentUnit" in linea and "-t " in linea:
                    m = re.search(r"-t\s+(\w+)", linea)
                    if m:
                        val = m.group(1)
                        if val in FPS_MAYA:
                            fps = float(FPS_MAYA[val])
                        elif val.endswith("fps") and val[:-3].isdigit():
                            fps = float(val[:-3])
                if "playbackOptions" in linea:
                    m1 = re.search(r"-min\s+(-?\d+)", linea)
                    m2 = re.search(r"-max\s+(-?\d+)", linea)
                    if m1:
                        inicio = int(m1.group(1))
                    if m2:
                        fin = int(m2.group(1))
    except OSError:
        pass
    return {"inicio": inicio, "fin": fin, "fps": fps, "sin_empaquetar": None, "origen": "ma"}


def metadatos_blend(ruta):
    blender = _blender_instalado()
    if not blender:
        return {"inicio": None, "fin": None, "fps": None,
                "sin_empaquetar": None, "origen": "blend (sin Blender en el maestro)"}
    expr = (
        "import bpy, json;"
        "s = bpy.context.scene;"
        "sin = any((not i.packed_file) and i.source == 'FILE' for i in bpy.data.images);"
        "print('RFMETA' + json.dumps({'inicio': s.frame_start, 'fin': s.frame_end,"
        "'fps': round(s.render.fps / (s.render.fps_base or 1), 3),"
        "'sin_empaquetar': bool(sin),"
        "'camara': s.camera.name if s.camera else ''}))"
    )
    try:
        r = subprocess.run([blender, "-b", ruta, "--factory-startup", "--python-expr", expr],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    except Exception as e:
        return {"inicio": None, "fin": None, "fps": None,
                "sin_empaquetar": None, "origen": "blend (%s)" % e}
    texto = r.stdout.decode("utf-8", "ignore")
    for linea in texto.splitlines():
        if linea.strip().startswith("RFMETA"):
            try:
                d = json.loads(linea.strip()[6:])
                d["origen"] = "blend"
                return d
            except ValueError:
                pass
    return {"inicio": None, "fin": None, "fps": None,
            "sin_empaquetar": None, "origen": "blend (sin respuesta)"}


def metadatos_mb(ruta):
    mayapy = _mayapy()
    if not mayapy:
        return {"inicio": None, "fin": None, "fps": None,
                "sin_empaquetar": None, "origen": "mb (sin mayapy en el maestro)"}
    codigo = (
        "import maya.standalone, maya.cmds as cmds, json\n"
        "maya.standalone.initialize(name='python')\n"
        "cmds.file(r'%s', open=True, force=True)\n"
        "ini = cmds.playbackOptions(q=True, minTime=True)\n"
        "fin = cmds.playbackOptions(q=True, maxTime=True)\n"
        "fps = cmds.currentUnit(q=True, time=True)\n"
        "print('RFMETA' + json.dumps({'inicio': int(ini), 'fin': int(fin), 'fps': fps}))\n"
    ) % ruta.replace("\\", "\\\\")
    try:
        r = subprocess.run([mayapy, "-c", codigo], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=180)
        texto = r.stdout.decode("utf-8", "ignore")
        for linea in texto.splitlines():
            if linea.strip().startswith("RFMETA"):
                d = json.loads(linea.strip()[6:])
                d["origen"] = "mb"
                d["sin_empaquetar"] = None
                return d
    except Exception as e:
        return {"inicio": None, "fin": None, "fps": None,
                "sin_empaquetar": None, "origen": "mb (%s)" % e}
    return {"inicio": None, "fin": None, "fps": None,
            "sin_empaquetar": None, "origen": "mb (sin respuesta)"}


def leer_metadatos(ruta):
    ext = os.path.splitext(ruta)[1].lower()
    if ext == ".ma":
        return metadatos_ma(ruta)
    if ext == ".blend":
        return metadatos_blend(ruta)
    if ext == ".mb":
        return metadatos_mb(ruta)
    return {"inicio": None, "fin": None, "fps": None,
            "sin_empaquetar": None, "origen": "formato no soportado"}


def crear_job(datos):
    ruta = (datos.get("archivo") or "").strip().strip('"')
    if not os.path.isfile(ruta):
        raise ValueError("No existe el archivo '%s' en este PC" % ruta)
    try:
        inicio = int(datos.get("inicio"))
        fin = int(datos.get("fin"))
    except (TypeError, ValueError):
        raise ValueError("Rango de frames invalido")
    if fin < inicio:
        raise ValueError("El frame final es menor que el inicial")
    if fin - inicio > 20000:
        raise ValueError("Rango demasiado grande (maximo 20000 frames)")

    job_id = nuevo_id()
    nombre = os.path.splitext(os.path.basename(ruta))[0]
    carpeta = os.path.join(CARPETA_SALIDA, "%s_%s" % (nombre, job_id))
    os.makedirs(carpeta, exist_ok=True)

    timeout = 900
    try:
        timeout = max(30, min(86400, int(datos.get("timeout") or 900)))
    except (TypeError, ValueError):
        pass

    return {
        "id": job_id,
        "archivo": ruta,
        "software": datos.get("software", "blender"),
        "version": datos.get("version", "auto"),
        "motor": datos.get("motor", "auto"),
        "formato": datos.get("formato", "auto"),
        "dispositivo": (datos.get("dispositivo") or "auto").strip().lower(),
        "timeout": timeout,
        "carpeta_salida": carpeta,
        "hash": hash_archivo(ruta),
        "inicio": inicio,
        "fin": fin,
        "creado_ts": time.time(),
        "iniciado_ts": 0,
        "cancelado": False,
        "paso": max(1, int(datos.get("paso") or 1)),
        "prueba": bool(datos.get("prueba")),
        "bloqueados": {},
        "frames": {n: {"estado": "pendiente", "nodo": None, "inicio_ts": 0,
                       "fin_ts": 0, "intentos": 0, "detalle": "", "archivo": "",
                       "fallos": []}
                   for n in frames_del_rango(inicio, fin, datos)},
    }


def _fallos_de(j, host):
    """Fallas acumuladas de un PC en un trabajo (para el bloqueo estilo Flamenco)."""
    total = 0
    for f in j["frames"].values():
        for x in (f.get("fallos") or []):
            if x.get("nodo") == host:
                total += 1
    return total


def registrar_fallo(j, num, host, motivo):
    """Fallo blando: el frame vuelve a la cola y el PC que reincide se aparta del trabajo.

    Copiado de Flamenco: el frame solo se da por error cuando fallaron varios PCs
    distintos (SOFTFAIL_MAX) o cuando acumula TOTAL_FALLOS_MAX intentos; un PC con
    BLOCKLIST_THRESHOLD fallas en el mismo trabajo deja de recibir frames de ese
    trabajo (sigue disponible para los siguientes).
    """
    f = j["frames"].get(num)
    if not f or f["estado"] == "completado":
        return None
    host = host or f.get("nodo") or "?"
    fallos = f.setdefault("fallos", [])
    fallos.append({"nodo": host, "motivo": str(motivo)[:200], "ts": time.time()})
    f["intentos"] = f.get("intentos", 0) + 1
    f["detalle"] = str(motivo)[:200]
    f["nodo"] = None
    f["inicio_ts"] = 0

    bloq = j.setdefault("bloqueados", {})
    if host not in bloq and _fallos_de(j, host) >= BLOCKLIST_THRESHOLD:
        bloq[host] = {"motivo": str(motivo)[:120], "ts": time.time()}
        log_evento("warn", "Nodo %s bloqueado en este trabajo (%d fallas)" %
                   (host, _fallos_de(j, host)))

    distintos = sorted({x["nodo"] for x in fallos})
    if len(distintos) >= SOFTFAIL_MAX or len(fallos) >= TOTAL_FALLOS_MAX:
        f["estado"] = "error"
        f["detalle"] = "fallo en %d PC(s) (%s): %s" % (
            len(distintos), ", ".join(distintos), str(motivo)[:120])
        log_evento("err", "Frame %s pasa a error: fallo en %s" % (num, ", ".join(distintos)))
    else:
        f["estado"] = "pendiente"
        log_evento("warn", "Frame %s devuelto a la cola (%s fallo: %s)" %
                   (num, host, str(motivo)[:120]))
    guardar_estado()
    return f["estado"]


def _hosts_compatibles(j):
    """Hostnames registrados que pueden renderizar este trabajo."""
    out = set()
    ver = j.get("version", "auto")
    for h, n in nodos.items():
        if not n.get("registrado"):
            continue
        if j["software"] == "blender":
            if ver in ("auto", "", None):
                if n.get("blender"):
                    out.add(h)
            elif ver in (n.get("blenders") or {}):
                out.add(h)
        else:
            if ver in ("auto", "", None):
                if n.get("maya"):
                    out.add(h)
            elif ver in (n.get("mayas") or {}):
                out.add(h)
    return out


def _desbloquear_si_todos(j):
    """Si nadie puede tomar frames de este trabajo, la lista de bloqueo se limpia."""
    bloq = j.get("bloqueados") or {}
    if not bloq:
        return
    if not any(f["estado"] == "pendiente" for f in j["frames"].values()):
        return
    compat = _hosts_compatibles(j)
    if compat and not (compat - set(bloq)):
        j["bloqueados"] = {}
        log_evento("warn", "Todos los equipos compatibles estaban bloqueados; se limpia la lista")


def liberar_huerfanos(ahora):
    """Si un nodo dejo de dar senal, su frame vuelve a la cola sin esperar el timeout."""
    if not trabajo:
        return
    for num, f in trabajo["frames"].items():
        if f["estado"] != "en_proceso":
            continue
        if ahora - f["inicio_ts"] < 30:
            continue
        n = nodos.get(f.get("nodo") or "")
        if n and (ahora - n.get("ultimo", 0)) <= 60:
            continue
        registrar_fallo(trabajo, num, f.get("nodo"), "nodo desconectado")


def planificador():
    """Activa el siguiente trabajo de la cola cuando el actual termina."""
    global trabajo, ultimo, historial
    while True:
        with lock:
            if trabajo and not pausado:
                liberar_huerfanos(time.time())
                _desbloquear_si_todos(trabajo)
            if trabajo:
                r = resumen_de(trabajo)
                if r["terminado"]:
                    ultimo = trabajo
                    historial.insert(0, trabajo)
                    del historial[5:]
                    log_evento("ok" if not r["errores"] else "warn",
                               "Trabajo terminado: %s (%d/%d, %d errores)" %
                               (r["archivo"], r["completados"], r["total"], r["errores"]))
                    trabajo = None
                    guardar_estado()
            if trabajo is None and cola:
                j = cola.pop(0)
                j["iniciado_ts"] = time.time()
                trabajo = j
                log_evento("info", "Iniciando %s (%s %s, frames %s-%s)" %
                           (os.path.basename(j["archivo"]), j["software"],
                            j.get("version", "auto"), j["inicio"], j["fin"]))
                if not nodos_compatibles(j["software"], j.get("version", "auto")):
                    log_evento("warn", "Ningun equipo conectado tiene %s %s" %
                               (j["software"], j.get("version", "auto")))
                guardar_estado()
        time.sleep(1)


def asignar(hostname):
    ahora = time.time()
    with lock:
        nodo = nodos.setdefault(hostname, {"hostname": hostname, "ip": "", "cpu": "?",
                                           "gpu": "?", "blender": None, "maya": None,
                                           "frames": 0, "ultimo": 0})
        nodo["ultimo"] = ahora
        if not trabajo or trabajo.get("cancelado") or pausado:
            return {"estado": "esperar", "motivo": "en_pausa" if pausado else "sin_trabajo"}
        if nodo.get("pausado"):
            return {"estado": "esperar", "motivo": "nodo_pausado"}
        bloq = trabajo.setdefault("bloqueados", {})
        if hostname in bloq:
            return {"estado": "esperar", "motivo": "bloqueado",
                    "detalle": bloq[hostname].get("motivo", "")}

        sw = trabajo["software"]
        ver = trabajo.get("version", "auto")
        if sw == "blender":
            exe = (nodo.get("blenders") or {}).get(ver) if ver not in ("auto", "", None) else nodo.get("blender")
        else:
            exe = (nodo.get("mayas") or {}).get(ver) if ver not in ("auto", "", None) else nodo.get("maya")
        if not exe:
            if sw == "blender" and ver not in ("auto", "", None):
                plat = nodo.get("plataforma") or "windows"
                st = estado_software(ver, plat)
                if st["estado"] == "error":
                    return {"estado": "esperar", "motivo": "sin_version",
                            "version": ver, "detalle": st.get("detalle", "")}
                if st["estado"] != "listo":
                    try:
                        preparar_software(ver, plat)
                    except Exception:
                        pass
                # No se asigna frame hasta que el PC tenga esa version: si no,
                # el timeout del frame corre mientras el agente baja 400 MB.
                return {"estado": "esperar", "motivo": "preparando_software",
                        "software": sw, "version": ver}
            return {"estado": "esperar", "motivo": "sin_version"}

        timeout = trabajo.get("timeout", 900)
        for num, info in trabajo["frames"].items():
            if info["estado"] == "en_proceso" and ahora - info["inicio_ts"] > timeout:
                registrar_fallo(trabajo, num, info.get("nodo"), "sin respuesta en %s s" % timeout)

        for num, info in sorted(trabajo["frames"].items()):
            if info["estado"] == "pendiente":
                info["estado"] = "en_proceso"
                info["nodo"] = hostname
                info["inicio_ts"] = ahora
                nodo["frames"] = nodo.get("frames", 0) + 1
                guardar_estado()
                log_evento("run", "Frame %s asignado a %s" % (num, hostname))
                return {
                    "estado": "renderizar",
                    "job_id": trabajo["id"],
                    "software": sw,
                    "version": ver,
                    "motor": trabajo.get("motor", "auto"),
                    "formato": trabajo.get("formato", "auto"),
                    "dispositivo": trabajo.get("dispositivo", "auto"),
                    "nombre_archivo": os.path.basename(trabajo["archivo"]),
                    "tamano": os.path.getsize(trabajo["archivo"]),
                    "hash": trabajo.get("hash", ""),
                    "frame": num,
                    "timeout": timeout,
                }
        return {"estado": "esperar"}


def buscar_job(job_id):
    if trabajo and trabajo["id"] == job_id:
        return trabajo, "activo"
    if ultimo and ultimo["id"] == job_id:
        return ultimo, "ultimo"
    for j in cola:
        if j["id"] == job_id:
            return j, "cola"
    for j in historial:
        if j["id"] == job_id:
            return j, "historial"
    return None, ""


# ---------------------------------------------------------------- panel
def leer_panel():
    try:
        with open(PANEL, "rb") as f:
            return f.read()
    except OSError:
        return ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>RenderFarm</title></head>"
                "<body style='font-family:sans-serif;background:#0d0f15;color:#e9ecf4;padding:48px'>"
                "<h1>Falta panel.html</h1><p>Debe estar en la misma carpeta que maestro.py.</p>"
                "</body></html>").encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _enviar(self, cuerpo, tipo, codigo=200):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(cuerpo)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, data, codigo=200):
        self._enviar(json.dumps(data, ensure_ascii=False).encode("utf-8"),
                     "application/json; charset=utf-8", codigo)

    def _texto(self, txt, codigo=200):
        self._enviar(txt.encode("utf-8"), "text/plain; charset=utf-8", codigo)

    def _cuerpo(self, largo):
        datos = b""
        restante = largo
        while restante > 0:
            bloque = self.rfile.read(min(262144, restante))
            if not bloque:
                break
            datos += bloque
            restante -= len(bloque)
        return datos

    # ---- GET
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)

        if u.path == "/":
            self._enviar(leer_panel(), "text/html; charset=utf-8")
            return

        if u.path == "/identificar":
            self._json({"servicio": "renderfarm-local", "version": 4,
                        "hostname": MI_HOSTNAME,
                        "puerto": PUERTO, "mi_ip": MI_IP})
            return

        if u.path == "/mapa_sala":
            with lock:
                copia = json.loads(json.dumps(mapa_sala))
            self._json(copia)
            return

        if u.path == "/software":
            ver = q.get("version", [""])[0]
            plat = q.get("plataforma", ["windows"])[0]
            if not ver:
                self._json({"error": "falta version"}, 400)
                return
            e = estado_software(ver, plat)
            if e["estado"] == "ausente":
                e = preparar_software(ver, plat)
            self._json(dict(e))
            return

        if u.path == "/software/paquete":
            ver = q.get("version", [""])[0]
            plat = q.get("plataforma", ["windows"])[0]
            e = estado_software(ver, plat)
            if e["estado"] != "listo" or not os.path.isfile(e.get("archivo", "")):
                self._texto("Paquete no disponible", 404)
                return
            ruta = e["archivo"]
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(os.path.getsize(ruta)))
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % os.path.basename(ruta))
            self.end_headers()
            try:
                with open(ruta, "rb") as f:
                    while True:
                        trozo = f.read(262144)
                        if not trozo:
                            break
                        self.wfile.write(trozo)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if u.path == "/metadatos":
            ruta = (q.get("archivo", [""])[0] or "").strip().strip('"')
            if not os.path.isfile(ruta):
                self._json({"error": "no existe", "inicio": None, "fin": None, "fps": None})
                return
            try:
                d = leer_metadatos(ruta)
            except Exception as e:
                d = {"error": str(e), "inicio": None, "fin": None, "fps": None}
            self._json(d)
            return

        if u.path == "/job_frames":
            jid = q.get("job_id", [""])[0]
            with lock:
                j, _donde = buscar_job(jid)
                r = resumen_de(j)
            if not r:
                self._texto("Sin trabajo", 404)
                return
            self._json(r)
            return

        if u.path == "/estado":
            with lock:
                r = resumen_de(trabajo)
                u2 = resumen_de(ultimo)
                c = [{"id": j["id"], "archivo": os.path.basename(j["archivo"]),
                      "software": j["software"], "version": j.get("version", "auto"),
                      "motor": j.get("motor", "auto"), "formato": j.get("formato", "auto"),
                      "dispositivo": j.get("dispositivo", "auto"),
                      "rango": [j["inicio"], j["fin"]], "total": len(j["frames"]),
                      "creado": round(time.time() - j.get("creado_ts", time.time()))}
                     for j in cola]
                h = [{"id": j["id"], "archivo": os.path.basename(j["archivo"]),
                      "software": j["software"], "total": len(j["frames"]),
                      "completados": sum(1 for f in j["frames"].values() if f["estado"] == "completado"),
                      "errores": sum(1 for f in j["frames"].values() if f["estado"] == "error")}
                     for j in historial]
                n = resumen_nodos()
                ev = eventos[-60:]
                vv = versiones_instaladas()
                pp = pausado
            self._json({"trabajo": r, "ultimo": u2, "cola": c, "historial": h, "nodos": n,
                        "eventos": ev, "versiones": vv, "pausado": pp,
                        "mi_ip": MI_IP, "mi_hostname": MI_HOSTNAME, "puerto": PUERTO})
            return

        if u.path == "/validar":
            ruta = (q.get("ruta", [""])[0] or "").strip().strip('"')
            if not ruta:
                self._json({"existe": False})
                return
            try:
                existe = os.path.isfile(ruta)
                tam = os.path.getsize(ruta) if existe else 0
            except OSError:
                existe, tam = False, 0
            ext = os.path.splitext(ruta)[1].lstrip(".").lower()
            self._json({"existe": existe, "tamano": tam, "tipo": ext or "?"})
            return

        if u.path == "/explorar":
            ruta = (q.get("ruta", [""])[0] or "").strip()
            if not ruta:
                ruta = os.path.expanduser("~")
            ruta = os.path.abspath(ruta)
            if not os.path.isdir(ruta):
                ruta = os.path.dirname(ruta) or os.path.expanduser("~")
            dirs, archivos = [], []
            try:
                for nombre in sorted(os.listdir(ruta), key=lambda s: s.lower()):
                    if nombre.startswith("."):
                        continue
                    completo = os.path.join(ruta, nombre)
                    if os.path.isdir(completo):
                        dirs.append(nombre)
                    elif os.path.splitext(nombre)[1].lower() in (".blend", ".ma", ".mb"):
                        archivos.append({"nombre": nombre, "tamano": os.path.getsize(completo)})
            except OSError as e:
                self._json({"error": str(e), "ruta": ruta, "dirs": [], "archivos": []})
                return
            padre = os.path.dirname(ruta)
            if padre == ruta:
                padre = ""
            unidades = []
            if os.name == "nt":
                import string
                for letra in string.ascii_uppercase:
                    if os.path.exists(letra + ":\\"):
                        unidades.append(letra + ":\\")
            self._json({"ruta": ruta, "padre": padre, "dirs": dirs,
                        "archivos": archivos, "unidades": unidades})
            return

        if u.path == "/job_activo":
            jid = q.get("job_id", [""])[0]
            host = q.get("hostname", [""])[0]
            try:
                num = int(q.get("frame", ["0"])[0])
            except ValueError:
                num = 0
            with lock:
                if host and host in nodos:
                    nodos[host]["ultimo"] = time.time()
                # Pausar reparto no mata los frames que ya estan renderizando; solo cancelar lo hace
                activo = bool(trabajo and trabajo["id"] == jid and not trabajo.get("cancelado"))
                if activo and num:
                    f = trabajo["frames"].get(num)
                    # Si el frame se borro (rango acortado) o se reasigno a otro PC,
                    # este agente debe matar su Blender: si no, quedan dos renders
                    # quemando la misma GPU y el nodo parece 5 veces mas lento.
                    activo = bool(f and f.get("estado") == "en_proceso"
                                  and f.get("nodo") == host)
                    if not activo:
                        log_evento("warn", "Frame %s ya no es de %s: se le pide cortar" % (num, host))
            self._json({"activo": activo})
            return

        if u.path == "/frame_info":
            jid = q.get("job_id", [""])[0]
            try:
                num = int(q.get("frame", ["0"])[0])
            except ValueError:
                num = 0
            with lock:
                j, _ = buscar_job(jid)
                info = j["frames"].get(num) if j else None
                carpeta = j["carpeta_salida"] if j else ""
            if not info:
                self._texto("Frame no encontrado", 404)
                return
            ruta = os.path.join(carpeta, info.get("archivo", "")) if info.get("archivo") else ""
            self._json({
                "frame": num, "estado": info["estado"], "nodo": info.get("nodo") or "",
                "detalle": info.get("detalle") or "",
                "inicio": info.get("inicio_ts") or 0, "fin": info.get("fin_ts") or 0,
                "duracion": round((info.get("fin_ts") or 0) - (info.get("inicio_ts") or 0), 1)
                if info.get("fin_ts") and info.get("inicio_ts") else 0,
                "archivo": info.get("archivo") or "",
                "tamano": os.path.getsize(ruta) if ruta and os.path.isfile(ruta) else 0,
            })
            return

        if u.path == "/preview":
            jid = q.get("job_id", [""])[0]
            try:
                num = int(q.get("frame", ["0"])[0])
            except ValueError:
                num = 0
            with lock:
                j, _ = buscar_job(jid)
                info = j["frames"].get(num) if j else None
                carpeta = j["carpeta_salida"] if j else ""
            if not info:
                self._texto("Sin frame", 404)
                return
            jpg = os.path.join(carpeta, "_previews", "frame_%04d.jpg" % num)
            original = os.path.join(carpeta, info.get("archivo", "")) if info.get("archivo") else ""
            if os.path.isfile(jpg):
                ruta = jpg
            elif original and os.path.isfile(original) and original.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                ruta = original
            else:
                self._texto("Sin preview", 404)
                return
            tipo = mimetypes.guess_type(ruta)[0] or "image/jpeg"
            try:
                with open(ruta, "rb") as f:
                    datos = f.read()
            except OSError:
                self._texto("No se pudo leer", 500)
                return
            self._enviar(datos, tipo)
            return

        if u.path == "/frame":
            jid = q.get("job_id", [""])[0]
            try:
                num = int(q.get("frame", ["0"])[0])
            except ValueError:
                num = 0
            with lock:
                j, _ = buscar_job(jid)
                info = j["frames"].get(num) if j else None
                ruta = os.path.join(j["carpeta_salida"], info.get("archivo", "")) if info else ""
            if not info or not info.get("archivo") or not os.path.isfile(ruta):
                self._texto("Sin imagen", 404)
                return
            tipo = mimetypes.guess_type(ruta)[0] or "application/octet-stream"
            try:
                with open(ruta, "rb") as f:
                    datos = f.read()
            except OSError:
                self._texto("No se pudo leer", 500)
                return
            self._enviar(datos, tipo)
            return

        if u.path == "/pedir_tarea":
            self._json(asignar(q.get("hostname", ["desconocido"])[0]))
            return

        if u.path == "/descargar_archivo":
            jid = q.get("job_id", [""])[0]
            with lock:
                j = buscar_job(jid)[0] if jid else (trabajo or ultimo)
            if not j or not os.path.isfile(j["archivo"]):
                self._texto("Sin archivo", 404)
                return
            tam = os.path.getsize(j["archivo"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(tam))
            self.end_headers()
            try:
                with open(j["archivo"], "rb") as f:
                    while True:
                        bloque = f.read(262144)
                        if not bloque:
                            break
                        self.wfile.write(bloque)
            except (BrokenPipeError, ConnectionResetError):
                log_evento("warn", "Descarga de escena interrumpida por un agente")
            return

        self._texto("No encontrado", 404)

    # ---- POST
    def do_POST(self):
        global trabajo, ultimo, pausado, mapa_sala
        u = urllib.parse.urlparse(self.path)
        try:
            largo = int(self.headers.get("Content-Length", 0))
        except ValueError:
            largo = 0

        if u.path == "/mapa_sala":
            try:
                datos = json.loads(self._cuerpo(largo).decode("utf-8"))
                nuevo = validar_mapa(datos)
            except (ValueError, UnicodeDecodeError) as e:
                self._json({"ok": False, "error": str(e)}, 400)
                return
            with lock:
                mapa_sala = nuevo
                guardar_mapa()
            total_pcs = sum(1 for c in nuevo["celdas"].values() if c.get("tipo") == "pc")
            log_evento("ok", "Mapa de sala guardado: %s (%dx%d, %d PCs)" %
                       (nuevo["nombre"], nuevo["filas"], nuevo["columnas"], total_pcs))
            self._json({"ok": True, "mapa": nuevo})
            return

        if u.path == "/registrar":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            h = datos.get("hostname", "?").upper()
            with lock:
                n = nodos.setdefault(h, {})
                n.update(datos)
                n["hostname"] = h
                n["ip"] = self.client_address[0]
                n["cpu"] = datos.get("cpu_cores", n.get("cpu", "?"))
                n["ultimo"] = time.time()
                n["registrado"] = True
                n.setdefault("frames", 0)
                if datos.get("arranque") and trabajo:
                    for num, f in trabajo["frames"].items():
                        if f["estado"] == "en_proceso" and f.get("nodo") == h:
                            f["estado"] = "pendiente"
                            f["inicio_ts"] = 0
                            log_evento("warn", "Frame %s liberado (%s se reinicio)" % (num, h))
                guardar_estado()
            log_evento("info", "%s conectado desde %s - %s hilos - %s" %
                       (h, self.client_address[0], datos.get("cpu_cores"), datos.get("gpu")))
            if not datos.get("blender") and not datos.get("maya"):
                log_evento("warn", "%s no tiene Blender ni Maya detectados" % h)
            self._texto("OK")
            return

        if u.path == "/nuevo_trabajo":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            try:
                j = crear_job(datos)
            except ValueError as e:
                self._texto("ERROR: %s" % e, 400)
                return
            if (j["software"] == "blender" and j.get("version") not in ("auto", "", None)
                    and not any(j["version"] in (n.get("blenders") or {}) for n in nodos.values())):
                for plat in {n.get("plataforma") or "windows" for n in nodos.values()} or {"windows"}:
                    preparar_software(j["version"], plat)
            with lock:
                cola.append(j)
                pos = len(cola)
                if not trabajo:
                    log_evento("info", "Encolado %s (frames %s-%s)" % (os.path.basename(j["archivo"]), j["inicio"], j["fin"]))
                else:
                    log_evento("info", "Encolado %s en posicion %d" % (os.path.basename(j["archivo"]), pos))
                guardar_estado()
            self._texto("Encolado en posicion %d: %d frames." % (pos, len(j["frames"])))
            return

        if u.path == "/cola_mover":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            jid = datos.get("id")
            direccion = datos.get("dir", "up")
            with lock:
                for i, j in enumerate(cola):
                    if j["id"] == jid:
                        if direccion == "up" and i > 0:
                            cola[i - 1], cola[i] = cola[i], cola[i - 1]
                        elif direccion == "down" and i < len(cola) - 1:
                            cola[i + 1], cola[i] = cola[i], cola[i + 1]
                        elif direccion == "top":
                            cola.insert(0, cola.pop(i))
                        guardar_estado()
                        break
            self._texto("OK")
            return

        if u.path == "/cola_eliminar":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            jid = datos.get("id")
            eliminado = None
            with lock:
                for i, j in enumerate(cola):
                    if j["id"] == jid:
                        eliminado = cola.pop(i)
                        break
                guardar_estado()
            if eliminado:
                log_evento("warn", "Quitado de la cola: %s" % os.path.basename(eliminado["archivo"]))
            self._texto("Eliminado de la cola." if eliminado else "No estaba en la cola.")
            return

        if u.path == "/editar_rango":
            try:
                datos = json.loads(self._cuerpo(largo).decode("utf-8"))
                nuevo_fin = int(datos.get("fin"))
            except (ValueError, UnicodeDecodeError):
                self._texto("Fin invalido", 400)
                return
            jid = datos.get("job_id", "")
            with lock:
                j, donde = buscar_job(jid)
                if not j:
                    self._texto("Trabajo no encontrado", 404)
                    return
                if nuevo_fin < j["inicio"] or nuevo_fin - j["inicio"] > 20000:
                    self._texto("Rango invalido", 400)
                    return
                fin_anterior = j["fin"]
                if nuevo_fin > fin_anterior:
                    for n in range(fin_anterior + 1, nuevo_fin + 1):
                        j["frames"].setdefault(n, {"estado": "pendiente", "nodo": None,
                                                   "inicio_ts": 0, "fin_ts": 0,
                                                   "intentos": 0, "detalle": "", "archivo": "",
                                                   "fallos": []})
                    j["fin"] = nuevo_fin
                    j["bloqueados"] = {}
                    if donde in ("ultimo", "historial"):
                        historial[:] = [x for x in historial if x["id"] != jid]
                        j["cancelado"] = False
                        if trabajo is None:
                            trabajo = j
                            ultimo = None
                        else:
                            cola.insert(0, j)
                    log_evento("info", "Rango de %s ampliado a %d-%d" %
                               (os.path.basename(j["archivo"]), j["inicio"], nuevo_fin))
                elif nuevo_fin < fin_anterior:
                    for n in list(j["frames"].keys()):
                        if n > nuevo_fin and j["frames"][n]["estado"] != "completado":
                            del j["frames"][n]
                    j["fin"] = nuevo_fin
                    log_evento("info", "Rango de %s recortado a %d-%d" %
                               (os.path.basename(j["archivo"]), j["inicio"], nuevo_fin))
                else:
                    self._texto("Sin cambios")
                    return
                guardar_estado()
            self._json({"ok": True, "inicio": j["inicio"], "fin": j["fin"],
                        "total": len(j["frames"])})
            return

        if u.path == "/cancelar_trabajo":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            jid = datos.get("id") or (trabajo["id"] if trabajo else None)
            with lock:
                j, _ = buscar_job(jid) if jid else (None, "")
                if j and j is trabajo:
                    j["cancelado"] = True
                    for f in j["frames"].values():
                        if f["estado"] != "completado":
                            f["estado"] = "error"
                            f["detalle"] = "cancelado por el usuario"
                    log_evento("warn", "Trabajo cancelado: %s" % os.path.basename(j["archivo"]))
                    guardar_estado()
                elif j:
                    for i, x in enumerate(cola):
                        if x["id"] == j["id"]:
                            cola.pop(i)
                            log_evento("warn", "Trabajo quitado de la cola: %s" % os.path.basename(j["archivo"]))
                            break
                    guardar_estado()
            self._texto("Trabajo cancelado. Los agentes detienen el render en segundos.")
            return

        if u.path == "/reintentar":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            jid = datos.get("job_id", "")
            frames = datos.get("frames")
            with lock:
                j, donde = buscar_job(jid)
                if not j:
                    self._texto("Trabajo no encontrado", 404)
                    return
                if donde == "ultimo":
                    historial[:] = [x for x in historial if x["id"] != jid]
                    trabajo = j
                    ultimo = None
                    j["iniciado_ts"] = time.time()
                    j["cancelado"] = False
                elif donde == "activo":
                    j["cancelado"] = False
                else:
                    self._texto("Solo se puede reintentar el trabajo activo o el ultimo.", 400)
                    return
                objetivos = frames if frames else [n for n, f in j["frames"].items() if f["estado"] == "error"]
                n_ok = 0
                for num in objetivos:
                    f = j["frames"].get(int(num))
                    if f and f["estado"] in ("error", "completado", "pendiente"):
                        f.update(estado="pendiente", nodo=None, inicio_ts=0, fin_ts=0,
                                 intentos=0, detalle="", fallos=[])
                        n_ok += 1
                j["bloqueados"] = {}
                guardar_estado()
            log_evento("info", "Reintentando %d frame(s) de %s" % (n_ok, os.path.basename(j["archivo"])))
            self._texto("Reintentando %d frame(s)." % n_ok)
            return

        if u.path == "/nodo_pausa":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            h = datos.get("hostname", "")
            with lock:
                if h in nodos:
                    nodos[h]["pausado"] = bool(datos.get("pausado"))
                    guardar_estado()
                    log_evento("info", "%s %s" % (h, "pausado" if nodos[h]["pausado"] else "reanudado"))
            self._texto("OK")
            return

        if u.path == "/pausar":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            with lock:
                pausado = bool(datos.get("pausado"))
                guardar_estado()
            log_evento("warn" if pausado else "info", "Reparto %s" % ("pausado" if pausado else "reanudado"))
            self._texto("Reparto pausado." if pausado else "Reparto reanudado.")
            return

        if u.path == "/subir_resultado":
            frame = int(self.headers.get("X-Frame", "0"))
            jid = self.headers.get("X-Job", "")
            nombre = os.path.basename(self.headers.get("X-Filename", "frame_%04d.png" % frame))
            host = self.headers.get("X-Hostname", "?")

            with lock:
                j, donde = buscar_job(jid)
                carpeta = j["carpeta_salida"] if j else None
            if not j or not carpeta:
                self._cuerpo(largo)
                self._texto("Trabajo no encontrado", 404)
                return

            destino = os.path.join(carpeta, nombre)
            parcial = destino + ".part"
            recibido = 0
            try:
                self.connection.settimeout(300)
                with open(parcial, "wb") as f:
                    restante = largo
                    while restante > 0:
                        bloque = self.rfile.read(min(262144, restante))
                        if not bloque:
                            break
                        f.write(bloque)
                        recibido += len(bloque)
                        restante -= len(bloque)
                if recibido != largo:
                    raise OSError("Se recibieron %d de %d bytes" % (recibido, largo))
                os.replace(parcial, destino)
            except OSError as e:
                try:
                    os.remove(parcial)
                except OSError:
                    pass
                self._texto("Error al escribir: %s" % e, 500)
                return

            with lock:
                if frame in j["frames"] and recibido:
                    f = j["frames"][frame]
                    f["estado"] = "completado"
                    f["detalle"] = ""
                    f["archivo"] = nombre
                    f["fin_ts"] = time.time()
                    if f.get("inicio_ts"):
                        dur = f["fin_ts"] - f["inicio_ts"]
                        nodo = nodos.get(host)
                        if nodo is not None:
                            nodo["ultimo_seg"] = round(dur, 1)
                            previo = nodo.get("promedio_seg") or dur
                            nodo["promedio_seg"] = round(previo * 0.7 + dur * 0.3, 1)
                    guardar_estado()
                    log_evento("ok", "Frame %s listo en %s - %s (%d KB)" %
                               (frame, host, nombre, recibido // 1024))
            self._texto("OK")
            return

        if u.path == "/subir_preview":
            try:
                frame = int(self.headers.get("X-Frame", "0"))
            except ValueError:
                frame = 0
            jid = self.headers.get("X-Job", "")
            with lock:
                j, _ = buscar_job(jid)
                carpeta = j["carpeta_salida"] if j else None
            if not j or not carpeta:
                self._cuerpo(largo)
                self._texto("Trabajo no encontrado", 404)
                return
            destino_dir = os.path.join(carpeta, "_previews")
            os.makedirs(destino_dir, exist_ok=True)
            destino = os.path.join(destino_dir, "frame_%04d.jpg" % frame)
            parcial = destino + ".part"
            recibido = 0
            try:
                self.connection.settimeout(120)
                with open(parcial, "wb") as f:
                    restante = largo
                    while restante > 0:
                        bloque = self.rfile.read(min(262144, restante))
                        if not bloque:
                            break
                        f.write(bloque)
                        recibido += len(bloque)
                        restante -= len(bloque)
                if recibido != largo:
                    raise OSError("Se recibieron %d de %d bytes" % (recibido, largo))
                os.replace(parcial, destino)
            except OSError as e:
                try:
                    os.remove(parcial)
                except OSError:
                    pass
                self._texto("Error al escribir: %s" % e, 500)
                return
            self._texto("OK")
            return

        if u.path == "/reportar_error":
            datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            frame = int(datos.get("frame", 0))
            jid = datos.get("job_id", "")
            host = datos.get("hostname", "?")
            estado = None
            with lock:
                j, _ = buscar_job(jid)
                if j and frame in j["frames"] and j["frames"][frame]["estado"] != "completado":
                    estado = registrar_fallo(j, frame, host, datos.get("detalle", "error"))
            log_evento("err" if estado == "error" else "warn",
                       "Frame %s fallo en %s: %s" %
                       (frame, host, str(datos.get("detalle"))[:160]))
            self._texto("OK")
            return

        if u.path == "/abrir_carpeta":
            datos = {}
            try:
                if largo:
                    datos = json.loads(self._cuerpo(largo).decode("utf-8"))
            except ValueError:
                pass
            with lock:
                j, _ = buscar_job(datos.get("job_id", "")) if datos.get("job_id") else (None, "")
                destino = (j or trabajo or ultimo or {}).get("carpeta_salida", CARPETA_SALIDA)
            if not os.path.isdir(destino):
                destino = CARPETA_SALIDA
            try:
                if os.name == "nt":
                    os.startfile(destino)
                else:
                    subprocess.Popen(["xdg-open", destino])
                self._texto("Abriendo %s" % destino)
            except Exception as e:
                self._texto("No pude abrirla: %s" % e, 500)
            return

        self._texto("No encontrado", 404)

    def log_message(self, fmt, *args):
        pass


def abrir_navegador():
    url = "http://localhost:%s" % PUERTO
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("PROGRAMFILES", "")):
            if not base:
                continue
            for rel in ("Microsoft\\Edge\\Application\\msedge.exe",
                        "Google\\Chrome\\Application\\chrome.exe"):
                exe = os.path.join(base, rel)
                if os.path.exists(exe):
                    try:
                        subprocess.Popen([exe, "--app=" + url, "--window-size=1440,920"])
                        return
                    except OSError:
                        pass
    if not webbrowser.open(url):
        log_evento("warn", "Abre el panel en el navegador: %s" % url)


def responder_descubrimiento():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    try:
        s.bind(("", PUERTO_UDP))
    except OSError as e:
        log_evento("warn", "No pude abrir UDP %s (%s). Los agentes usaran maestro.txt." % (PUERTO_UDP, e))
        return
    while True:
        try:
            datos, addr = s.recvfrom(1024)
            if not datos.startswith(b"RENDERFARM_DISCOVER"):
                continue
            tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                tmp.connect((addr[0], 9))
                mi = tmp.getsockname()[0]
            except OSError:
                mi = MI_IP
            finally:
                tmp.close()
            s.sendto(("RENDERFARM_MASTER %s %s" % (mi, PUERTO)).encode(), addr)
        except OSError:
            continue


def notificar_agentes(ip_actual, solo_desconectados=False):
    """Avisa por UDP directo a los agentes conocidos cual es la IP del maestro."""
    ahora = time.time()
    destinos = set()
    with lock:
        for n in nodos.values():
            ip = n.get("ip")
            if not ip or ip in ("127.0.0.1", ""):
                continue
            if solo_desconectados and (ahora - n.get("ultimo", 0)) <= 30:
                continue
            destinos.add(ip)
    if not destinos:
        return
    msg = ("RENDERFARM_MASTER %s %s %s" % (ip_actual, PUERTO, MI_HOSTNAME)).encode("utf-8")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for ip in destinos:
            try:
                s.sendto(msg, (ip, PUERTO_UDP_AGENTE))
            except OSError:
                pass
    finally:
        s.close()
    log_evento("info", "Aviso de IP enviado a %d agente(s)" % len(destinos))


def _actualizar_maestro_txt(ip_vieja, ip_nueva):
    """Refresca maestro.txt del propio maestro si tenia la IP vieja."""
    ruta = os.path.join(BASE, "maestro.txt")
    try:
        valor = ""
        if os.path.exists(ruta):
            with open(ruta, encoding="utf-8", errors="ignore") as f:
                for linea in f:
                    linea = linea.split("#")[0].strip()
                    if linea:
                        valor = linea
                        break
        if valor in ("", ip_vieja):
            with open(ruta, "w", encoding="utf-8") as f:
                f.write("# IP o nombre del PC maestro. Generado automaticamente.\n%s\n" % ip_nueva)
    except OSError:
        pass


def vigilar_red():
    """Detecta cambios de IP del maestro y re-engancha a los agentes."""
    global MI_IP
    while True:
        try:
            nueva_ip = ip_local()
            if nueva_ip and nueva_ip != "127.0.0.1" and nueva_ip != MI_IP:
                vieja = MI_IP
                MI_IP = nueva_ip
                log_evento("warn", "Cambio de IP: %s -> %s. Avisando a los agentes..." % (vieja, MI_IP))
                _actualizar_maestro_txt(vieja, MI_IP)
                notificar_agentes(MI_IP, solo_desconectados=False)
            else:
                notificar_agentes(MI_IP, solo_desconectados=True)
        except Exception as e:
            log_evento("warn", "vigilar_red: %s" % e)
        time.sleep(15)


def escribir_ip_para_agentes():
    ruta = os.path.join(BASE, "maestro.txt")
    valor = ""
    if os.path.exists(ruta):
        with open(ruta, encoding="utf-8", errors="ignore") as f:
            for linea in f:
                linea = linea.split("#")[0].strip()
                if linea:
                    valor = linea
                    break
    if not valor:
        with open(ruta, "w", encoding="utf-8") as f:
            f.write("# IP o nombre del PC maestro. Generado automaticamente.\n%s\n" % MI_IP)


def main():
    cargar_estado()
    cargar_mapa()
    threading.Thread(target=responder_descubrimiento, daemon=True).start()
    threading.Thread(target=planificador, daemon=True).start()
    escribir_ip_para_agentes()
    threading.Thread(target=vigilar_red, daemon=True).start()

    try:
        servidor = ThreadingHTTPServer(("0.0.0.0", PUERTO), Handler)
    except OSError as e:
        print("")
        print("  ERROR: no pude abrir el puerto %s" % PUERTO)
        print("  Detalle: %s" % e)
        print("")
        print("  Lo mas probable es que ya haya otro maestro abierto en este PC.")
        print("  Cierra esa ventana (o ese proceso) y vuelve a intentar.")
        print("  Si el puerto lo usa otro programa: set RENDERFARM_PORT=8010")
        print("")
        try:
            input("  Presiona Enter para cerrar...")
        except Exception:
            pass
        sys.exit(1)
    servidor.daemon_threads = True

    print("")
    print("  RENDERFARM - MAESTRO (%s)" % MI_HOSTNAME)
    print("  " + "-" * 46)
    print("  Panel      http://localhost:%s" % PUERTO)
    print("  Agentes    %s:%s" % (MI_IP, PUERTO))
    print("  Mapa sala  %s" % ARCHIVO_MAPA)
    print("  Salida     %s" % CARPETA_SALIDA)
    print("  " + "-" * 46)
    if trabajo:
        log_evento("info", "Trabajo recuperado: %s" % os.path.basename(trabajo["archivo"]))
    if cola:
        log_evento("info", "%d trabajo(s) en cola" % len(cola))
    log_evento("info", "Maestro escuchando (UDP %s para autodescubrimiento)" % PUERTO_UDP)
    print("")

    threading.Timer(1.0, abrir_navegador).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nMaestro detenido.")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()
