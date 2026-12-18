# -*- coding: utf-8 -*-
"""
RenderFarm Local - AGENTE
Pide frames al maestro, renderiza con Blender o Maya y devuelve la imagen.
Detecta todas las versiones instaladas, limpia su cache y atiende cancelaciones.
Solo libreria estandar de Python (funciona con Python Embeddable).
"""
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

PUERTO_HTTP_DEFECTO = 8000
PUERTO_UDP = 8912
PUERTO_UDP_AGENTE = 8913   # avisos directos del maestro (cruzan subred)
MAESTRO_ANUNCIADO = {"url": None, "ts": 0}
ES_WINDOWS = os.name == "nt"
SIN_VENTANA = 0x08000000 if ES_WINDOWS else 0
PRIORIDAD_BAJA = 0x00004000 if ES_WINDOWS else 0   # BELOW_NORMAL_PRIORITY_CLASS
FLAGS_RENDER = SIN_VENTANA | PRIORIDAD_BAJA

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_ARCHIVO = os.path.join(BASE, "agente.log")
CARPETA_CACHE = os.path.abspath(os.environ.get("RENDERFARM_CACHE")
                                or os.path.join(BASE, "cache_agente"))
os.makedirs(CARPETA_CACHE, exist_ok=True)
# Cola offline: un frame ya renderizado se guarda aqui hasta que el maestro lo
# confirme. Si el maestro se cae o cambia de IP, el render no se pierde.
CARPETA_PENDIENTES = os.path.join(CARPETA_CACHE, "pendientes")
MAX_PENDIENTES = 30
REINTENTO_PENDIENTE = int(os.environ.get("RENDERFARM_PENDIENTE_REINTENTO", "8"))

HOSTNAME = (os.environ.get("RENDERFARM_NAME") or socket.gethostname()).split(".")[0].upper()
TIMEOUT_RENDER = int(os.environ.get("RENDERFARM_RENDER_TIMEOUT", "0"))  # 0 = usar el del trabajo
CACHE_MAX_GB = float(os.environ.get("RENDERFARM_CACHE_GB", "8"))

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

PREFIJOS = {"[CONECTADO]": "ok", "[AVISO]": "warn", "[ERROR]": "err",
            "[TRABAJANDO]": "run", "[LISTO]": "ok", "[ESPERA]": "warn",
            "[PAUSA]": "warn"}


def log_info(msg):
    log(msg, "info")


def log_ok(msg):
    log(msg, "ok")


def _log_archivo(linea):
    """Deja rastro en agente.log aunque la ventana se cierre."""
    try:
        if os.path.exists(LOG_ARCHIVO) and os.path.getsize(LOG_ARCHIVO) > 1024 * 1024:
            os.replace(LOG_ARCHIVO, LOG_ARCHIVO + ".1")
        with open(LOG_ARCHIVO, "a", encoding="utf-8", errors="replace") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def log(msg, nivel=None):
    """Linea uniforme: hora, nivel y mensaje. Acepta el nivel por prefijo."""
    msg = (msg or "").strip()
    if nivel is None:
        for prefijo, nv in PREFIJOS.items():
            if msg.startswith(prefijo):
                msg = msg[len(prefijo):].strip()
                nivel = nv
                break
    if nivel is None:
        nivel = "info"
    etiqueta = {"ok": "OK", "run": "RUN", "warn": "WARN", "err": "ERR", "info": "INFO"}[nivel]
    color = ANSI[nivel] if COLOR else ""
    reset = "\033[0m" if COLOR else ""
    print("%s  %s%-4s%s %s" % (time.strftime("%H:%M:%S"), color, etiqueta, reset, msg), flush=True)
    _log_archivo("%s  %-4s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), etiqueta, msg))


# ---------------------------------------------------------------- hardware
def ejecutar(cmd, timeout=25):
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           creationflags=SIN_VENTANA, timeout=timeout)
        return r.stdout.decode("utf-8", "ignore")
    except Exception:
        return ""


def detectar_gpu():
    if ES_WINDOWS:
        salida = ejecutar(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                           "(Get-CimInstance Win32_VideoController).Name"])
        if not salida.strip():
            salida = ejecutar(["wmic", "path", "win32_VideoController", "get", "name"])
        nombres = [l.strip() for l in salida.splitlines() if l.strip() and "name" not in l.lower()]
        return ", ".join(nombres) if nombres else "No detectada"
    salida = ejecutar(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])
    return salida.strip() or "No detectada"


def detectar_blenders():
    """{version: ruta} con todas las instalaciones encontradas."""
    if ES_WINDOWS:
        patrones = [
            r"C:\Program Files\Blender Foundation\Blender*\blender.exe",
            os.path.join(CARPETA_CACHE, "blender", "*", "blender.exe"),
        ]
    else:
        patrones = ["/usr/bin/blender", "/usr/local/bin/blender",
                    os.path.expanduser("~/Descargas/blender-*/blender"),
                    os.path.join(CARPETA_CACHE, "blender", "*", "blender")]

    rutas = []
    for patron in patrones:
        rutas.extend(glob.glob(patron))
    rutas.extend(glob.glob(os.path.join(CARPETA_CACHE, "blender", "**", "blender.exe"), recursive=True))
    rutas.extend(glob.glob(os.path.join(CARPETA_CACHE, "blender", "**", "blender"), recursive=True))

    hallados = {}
    for exe in sorted(set(rutas)):
        if not os.path.isfile(exe):
            continue
        salida = ejecutar([exe, "--version"], timeout=20)
        m = re.search(r"Blender\s+(\d+\.\d+)", salida)
        version = m.group(1) if m else ""
        if not version:
            m = re.search(r"blender-(\d+\.\d+)", exe.lower())
            version = m.group(1) if m else ""
        if version and version not in hallados:
            hallados[version] = exe

    if os.environ.get("BLENDER_EXE"):
        exe = os.environ["BLENDER_EXE"]
        salida = ejecutar([exe, "--version"], timeout=20)
        m = re.search(r"Blender\s+(\d+\.\d+)", salida)
        hallados[m.group(1) if m else "auto"] = exe
    return hallados


def detectar_mayas():
    """{ano: ruta Render.exe} segun la carpeta de instalacion."""
    if ES_WINDOWS:
        patrones = [r"C:\Program Files\Autodesk\Maya*\bin\Render.exe"]
    else:
        patrones = ["/usr/autodesk/maya*/bin/Render", "/usr/autodesk/maya*/bin/Render.exe"]
    hallados = {}
    for patron in patrones:
        for exe in sorted(glob.glob(patron)):
            m = re.search(r"Maya(\d{4})", exe, re.IGNORECASE)
            if m and m.group(1) not in hallados:
                hallados[m.group(1)] = exe
    if os.environ.get("MAYA_EXE"):
        exe = os.environ["MAYA_EXE"]
        m = re.search(r"Maya(\d{4})", exe, re.IGNORECASE)
        hallados[m.group(1) if m else "auto"] = exe
    return hallados


PLATAFORMA = "windows" if ES_WINDOWS else "linux"


def _pedir_json(url_base, ruta, timeout=15):
    with urllib.request.urlopen(url_base + ruta, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _buscar_blender(base):
    patrones = ["**/blender.exe"] if ES_WINDOWS else ["**/blender"]
    for patron in patrones:
        for exe in sorted(glob.glob(os.path.join(base, patron), recursive=True)):
            if os.path.isfile(exe):
                return exe
    return None


def _extraer(paquete, destino):
    if paquete.lower().endswith(".zip"):
        with zipfile.ZipFile(paquete) as z:
            z.extractall(destino)
    else:
        with tarfile.open(paquete, "r:xz") as t:
            t.extractall(destino)


def asegurar_blender(version, url_base):
    """Version exacta: instalada, ya cacheada o traida del maestro por LAN."""
    if version in BLENDERS:
        return BLENDERS[version]

    base = os.path.join(CARPETA_CACHE, "blender", str(version))
    exe = _buscar_blender(base)
    if exe:
        BLENDERS[version] = exe
        return exe

    os.makedirs(base, exist_ok=True)
    while True:
        try:
            info = _pedir_json(url_base, "/software?version=%s&plataforma=%s" % (version, PLATAFORMA))
        except Exception as e:
            raise RuntimeError("No pude pedir Blender %s al maestro: %s" % (version, e))
        estado = info.get("estado")
        if estado == "listo":
            nombre = os.path.basename(info.get("archivo") or "")
            break
        if estado == "error":
            raise RuntimeError("El maestro no pudo bajar Blender %s: %s" %
                               (version, info.get("detalle")))
        log_info("preparando blender %s en el maestro (%s%% - %s MB)" %
                 (version, info.get("pct", 0), info.get("mb", 0)))
        time.sleep(6)

    paquete = os.path.join(base, nombre)
    if not os.path.isfile(paquete) or os.path.getsize(paquete) == 0:
        log_info("descargando blender %s desde el maestro por LAN" % version)
        parcial = paquete + ".part"
        url = url_base + "/software/paquete?version=%s&plataforma=%s" % (version, PLATAFORMA)
        with urllib.request.urlopen(url, timeout=3600) as r, open(parcial, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            leido = 0
            aviso = 0
            while True:
                trozo = r.read(262144)
                if not trozo:
                    break
                f.write(trozo)
                leido += len(trozo)
                if total and leido - aviso > 52428800:
                    aviso = leido
                    log_info("  ... %d%% (%d MB)" % (leido * 100 // total, leido // 1048576))
        os.replace(parcial, paquete)

    _extraer(paquete, base)
    try:
        os.remove(paquete)
    except OSError:
        pass

    exe = _buscar_blender(base)
    if not exe:
        raise RuntimeError("Blender %s se descargo pero no encontre el ejecutable" % version)
    if not ES_WINDOWS:
        os.chmod(exe, 0o755)
    BLENDERS[version] = exe
    log_ok("blender %s listo en este PC" % version)
    return exe


BLENDERS = {}
MAYAS = {}
BLENDER_AUTO = None
BLENDER_AUTO_VER = ""
MAYA_AUTO = None


# ---------------------------------------------------------------- cache
def tam_carpeta(ruta):
    total = 0
    for base, _dirs, archivos in os.walk(ruta):
        for a in archivos:
            try:
                total += os.path.getsize(os.path.join(base, a))
            except OSError:
                pass
    return total


def carpeta_escena(nombre, tamano, file_hash=""):
    """Cache por archivo. Con hash no hay colisiones aunque pese lo mismo."""
    seguro = re.sub(r"[^A-Za-z0-9._-]", "_", nombre or "escena")
    clave = file_hash or str(tamano or 0)
    return os.path.join(CARPETA_CACHE, "%s_%s" % (seguro, clave))


def limpiar_cache(conservar=None):
    """Borra escenas viejas; deja solo la que se esta usando."""
    liberado = 0
    for ruta in sorted(glob.glob(os.path.join(CARPETA_CACHE, "*")), key=os.path.getmtime):
        if not os.path.isdir(ruta):
            continue
        if conservar and os.path.abspath(ruta) == os.path.abspath(conservar):
            continue
        if os.path.basename(ruta) in ("blender", "pendientes"):
            continue
        liberado += tam_carpeta(ruta)
        shutil.rmtree(ruta, ignore_errors=True)

    limite = CACHE_MAX_GB * 1073741824
    if limite > 0:
        while tam_carpeta(CARPETA_CACHE) > limite:
            candidatos = [os.path.join(CARPETA_CACHE, d) for d in os.listdir(CARPETA_CACHE)
                          if os.path.isdir(os.path.join(CARPETA_CACHE, d))
                          and d not in ("blender", "pendientes")
                          and (not conservar or os.path.abspath(os.path.join(CARPETA_CACHE, d)) != os.path.abspath(conservar))]
            if not candidatos:
                break
            viejo = min(candidatos, key=os.path.getmtime)
            liberado += tam_carpeta(viejo)
            shutil.rmtree(viejo, ignore_errors=True)

    if liberado > 5242880:
        log("cache liberada: %.1f MB" % (liberado / 1048576.0))


# ---------------------------------------------------------------- maestro
def leer_config():
    """Candidatos de maestro, en orden: entorno, argumento, maestro.txt.

    maestro.txt admite varias lineas: se prueban todas en orden, asi se puede
    dejar la IP fija y un nombre de equipo como respaldo.
    """
    candidatos = []
    if os.environ.get("RENDERFARM_MAESTRO"):
        candidatos.append((os.environ["RENDERFARM_MAESTRO"].strip(), "variable de entorno"))
    for arg in sys.argv[1:]:
        if not arg.startswith("-"):
            candidatos.append((arg.strip(), "argumento"))
    ruta = os.path.join(BASE, "maestro.txt")
    if os.path.exists(ruta):
        with open(ruta, encoding="utf-8", errors="ignore") as f:
            for linea in f:
                linea = linea.split("#")[0].strip()
                if linea:
                    candidatos.append((linea, "maestro.txt"))
    return candidatos


def ip_propia():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


def resolver(destino):
    destino = (destino or "").strip()
    if not destino:
        return None
    if destino.lower().startswith("http://"):
        destino = destino[7:]
    destino = destino.strip("/")
    puerto = PUERTO_HTTP_DEFECTO
    if destino.count(":") == 1:
        host, posible = destino.split(":")
        if posible.isdigit():
            destino, puerto = host, int(posible)
    try:
        ip = socket.gethostbyname(destino)
    except OSError:
        return None
    return "http://%s:%d" % (ip, puerto)


def es_maestro(url, timeout=1.5):
    try:
        with urllib.request.urlopen(url + "/identificar", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("servicio") == "renderfarm-local":
            return True
    except Exception:
        pass
    try:
        with urllib.request.urlopen(url + "/estado", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        return "mi_ip" in d and "nodos" in d
    except Exception:
        return False


def info_maestro(url, timeout=1.5):
    """Devuelve el hostname del maestro si responde; None si ahi no hay maestro."""
    try:
        with urllib.request.urlopen(url + "/identificar", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("servicio") == "renderfarm-local":
            return d.get("hostname") or ""
    except Exception:
        pass
    return None


def leer_cache():
    """Guarda la URL del maestro y su hostname: sirve para resolverlo por DNS."""
    ruta = os.path.join(BASE, "maestro_cache.txt")
    if not os.path.exists(ruta):
        return []
    with open(ruta, encoding="utf-8", errors="ignore") as f:
        return [l.strip() for l in f if l.strip()]


def guardar_cache(url, hostname=""):
    try:
        lineas = [url]
        if hostname:
            lineas.append(hostname)
        with open(os.path.join(BASE, "maestro_cache.txt"), "w", encoding="utf-8") as f:
            f.write("\n".join(lineas) + "\n")
    except OSError:
        pass


def escuchar_avisos_maestro():
    """Recibe el aviso directo del maestro cuando cambia de IP o de subred."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("", PUERTO_UDP_AGENTE))
    except OSError as e:
        log("[AVISO] no pude escuchar avisos del maestro en UDP %s: %s" % (PUERTO_UDP_AGENTE, e))
        return
    while True:
        try:
            datos, _addr = s.recvfrom(1024)
            texto = datos.decode("utf-8", "ignore").strip()
            if texto.startswith("RENDERFARM_MASTER"):
                partes = texto.split()
                if len(partes) >= 3:
                    MAESTRO_ANUNCIADO["url"] = "http://%s:%s" % (partes[1], partes[2])
                    MAESTRO_ANUNCIADO["ts"] = time.time()
        except OSError:
            continue


def descubrir_udp(segundos=6):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.7)
    destinos = [("255.255.255.255", PUERTO_UDP)]
    ip = ip_propia()
    if ip:
        p = ip.split(".")
        destinos.append((".".join(p[:3]) + ".255", PUERTO_UDP))
        destinos.append((".".join(p[:2]) + ".255.255", PUERTO_UDP))
    fin = time.time() + segundos
    while time.time() < fin:
        for d in destinos:
            try:
                s.sendto(b"RENDERFARM_DISCOVER", d)
            except OSError:
                pass
        for _ in range(len(destinos)):
            try:
                datos, _addr = s.recvfrom(1024)
            except socket.timeout:
                break
            texto = datos.decode("utf-8", "ignore")
            if texto.startswith("RENDERFARM_MASTER"):
                partes = texto.split()
                if len(partes) >= 3:
                    s.close()
                    return "http://%s:%s" % (partes[1], partes[2])
    s.close()
    return None


def ips_conocidas():
    ips = set()
    propia = ip_propia()
    if propia:
        ips.add(propia)
    ruta = os.path.join(BASE, "nodos_sala.json")
    if os.path.exists(ruta):
        try:
            with open(ruta, encoding="utf-8") as f:
                for n in json.load(f):
                    if n.get("ip"):
                        ips.add(n["ip"])
        except (OSError, ValueError):
            pass
    if len(HOSTNAME) > 2:
        prefijo = HOSTNAME[:-2]

        def un_puesto(i):
            try:
                return socket.gethostbyname("%s%02d" % (prefijo, i))
            except OSError:
                return None

        with ThreadPoolExecutor(max_workers=12) as pool:
            for ip in pool.map(un_puesto, range(1, 41)):
                if ip:
                    ips.add(ip)
    return ips


def puerto_abierto(host, puerto=PUERTO_HTTP_DEFECTO, timeout=0.3):
    try:
        with socket.create_connection((host, puerto), timeout=timeout):
            return True
    except OSError:
        return False


def buscar_por_escaneo():
    ips = ips_conocidas()
    redes = sorted({".".join(ip.split(".")[:3]) for ip in ips if ip.count(".") == 3})
    if not redes:
        return None
    objetivos = ["%s.%d" % (red, i) for red in redes for i in range(1, 255)]
    log("    %d equipos en %d subredes, puerto %d..." %
        (len(objetivos), len(redes), PUERTO_HTTP_DEFECTO))
    abiertos = []
    with ThreadPoolExecutor(max_workers=128) as pool:
        for host, ok in zip(objetivos, pool.map(puerto_abierto, objetivos)):
            if ok:
                abiertos.append(host)
    for host in abiertos:
        url = "http://%s:%d" % (host, PUERTO_HTTP_DEFECTO)
        if es_maestro(url, 1.5):
            return url
    return None


def buscar_maestro():
    intento = 0
    while True:
        intento += 1

        # 0. Aviso directo del maestro (UDP unicast: cruza subredes)
        anunciado = MAESTRO_ANUNCIADO.get("url")
        if anunciado:
            host_m = info_maestro(anunciado, 2.0)
            if host_m is not None:
                log("[CONECTADO] maestro por aviso directo: %s" % anunciado)
                guardar_cache(anunciado, host_m)
                MAESTRO_ANUNCIADO["url"] = None
                return anunciado

        # 1. maestro.txt / variable de entorno / argumento (varias lineas, en orden)
        for destino, origen in leer_config():
            url = resolver(destino)
            host_m = info_maestro(url, 1.5) if url else None
            if host_m is not None:
                log("[CONECTADO] maestro (%s): %s" % (origen, url))
                guardar_cache(url, host_m)
                return url
            log("[AVISO] '%s' (%s) no responde. Sigo buscando..." % (destino, origen))

        # 2. Cache: ultima IP conocida y hostname del maestro (DNS local)
        for entrada in leer_cache():
            url = resolver(entrada)
            host_m = info_maestro(url, 1.5) if url else None
            if host_m is not None:
                log("[CONECTADO] maestro recuperado por cache/DNS: %s" % url)
                guardar_cache(url, host_m)
                return url

        # 3. El PC docente de la sala por DNS (puestos 00, 01 y 02)
        if len(HOSTNAME) > 2:
            prefijo = HOSTNAME[:-2]
            for puesto in ("00", "01", "02"):
                url = resolver(prefijo + puesto)
                host_m = info_maestro(url, 1.5) if url else None
                if host_m is not None:
                    log("[CONECTADO] maestro en %s: %s" % (prefijo + puesto, url))
                    guardar_cache(url, host_m)
                    return url

        # 4. Broadcast UDP (solo sirve dentro de la misma subred)
        if os.environ.get("RENDERFARM_SIN_UDP"):
            log("broadcast UDP desactivado (modo prueba)")
        else:
            log("preguntando por broadcast UDP...")
            url = descubrir_udp(4)
            host_m = info_maestro(url, 1.5) if url else None
            if host_m is not None:
                log("[CONECTADO] maestro por broadcast: %s" % url)
                guardar_cache(url, host_m)
                return url

        # 5. Escaneo de la subred propia (cada 3 intentos, para no saturar)
        if intento % 3 == 1:
            log("escaneando la subred buscando el maestro...")
            url = buscar_por_escaneo()
            if url:
                host_m = info_maestro(url, 1.5)
                log("[CONECTADO] maestro por escaneo: %s" % url)
                guardar_cache(url, host_m or "")
                return url

        log("[AVISO] maestro no encontrado (intento %d). Reintento en 5 s." % intento)
        log("Si la red no lo encuentra, escribe la IP del maestro en maestro.txt.")
        time.sleep(5)


# ---------------------------------------------------------------- trabajo
def registrar(url_base, payload):
    req = urllib.request.Request(url_base + "/registrar",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read().decode("utf-8", "ignore")


def descargar_escena(url_base, job_id, nombre, tamano, file_hash=""):
    carpeta = carpeta_escena(nombre, tamano, file_hash)
    os.makedirs(carpeta, exist_ok=True)
    destino = os.path.join(carpeta, nombre)
    if os.path.exists(destino) and tamano and os.path.getsize(destino) == tamano:
        return destino
    parcial = destino + ".parcial"
    log("descargando escena %s (%.1f MB)" % (nombre, (tamano or 0) / 1048576.0))
    url = url_base + "/descargar_archivo?job_id=" + urllib.parse.quote(str(job_id))
    with urllib.request.urlopen(url, timeout=1800) as r, open(parcial, "wb") as f:
        shutil.copyfileobj(r, f, 1024 * 1024)
    if tamano and os.path.getsize(parcial) != tamano:
        raise RuntimeError("Descarga incompleta (%d de %d bytes)" %
                           (os.path.getsize(parcial), tamano))
    if os.path.exists(destino):
        os.remove(destino)
    os.rename(parcial, destino)
    return destino


class Cancelado(Exception):
    pass


def vigilar(url_base, job_id, frame, ref, stop):
    """Si el maestro cancelo el trabajo, mata el render al instante."""
    while not stop.is_set():
        try:
            url = (url_base + "/job_activo?job_id=" + urllib.parse.quote(str(job_id))
                   + "&hostname=" + urllib.parse.quote(HOSTNAME)
                   + "&frame=" + urllib.parse.quote(str(frame)))
            with urllib.request.urlopen(url, timeout=4) as r:
                activo = json.loads(r.read().decode("utf-8")).get("activo")
            if not activo:
                ref["cancelado"] = True
                proc = ref.get("proc")
                if proc and proc.poll() is None:
                    proc.terminate()
                    time.sleep(2)
                    if proc.poll() is None:
                        proc.kill()
                return
        except Exception:
            pass
        stop.wait(2)


FORMATOS_BLENDER = {"png": "PNG", "jpg": "JPEG", "exr": "OPEN_EXR", "exr_multi": "OPEN_EXR_MULTILAYER"}
FORMATOS_MAYA = {"png": "png", "jpg": "jpeg", "exr": "exr", "exr_multi": "exr"}


def expr_dispositivo(modo):
    """Codigo que Blender ejecuta al abrir la escena para fijar GPU o CPU."""
    if modo == "cpu":
        return ("import bpy\n"
                "try:\n"
                "    bpy.context.scene.cycles.device = 'CPU'\n"
                "except Exception:\n"
                "    pass\n"
                "print('RFGPU:CPU')\n")
    return (
        "import bpy\n"
        "elegido = None\n"
        "try:\n"
        "    prefs = bpy.context.preferences.addons['cycles'].preferences\n"
        "    for tipo in ('OPTIX', 'CUDA', 'HIP', 'METAL', 'ONEAPI'):\n"
        "        try:\n"
        "            prefs.compute_device_type = tipo\n"
        "            prefs.get_devices()\n"
        "            if any(d.type == tipo for d in prefs.devices):\n"
        "                elegido = tipo\n"
        "                break\n"
        "        except Exception:\n"
        "            pass\n"
        "    if elegido:\n"
        "        for d in prefs.devices:\n"
        "            d.use = (d.type == elegido)\n"
        "        bpy.context.scene.cycles.device = 'GPU'\n"
        "except Exception:\n"
        "    elegido = None\n"
        "if not elegido:\n"
        "    try:\n"
        "        bpy.context.scene.cycles.device = 'CPU'\n"
        "    except Exception:\n"
        "        pass\n"
        "print('RFGPU:' + (elegido or 'CPU'))\n"
    )


def motor_eevee_para(version):
    """Blender 4.2-4.5 usa BLENDER_EEVEE_NEXT; <=4.1 y >=5.0 usan BLENDER_EEVEE."""
    try:
        partes = [int(x) for x in str(version).split(".")[:2]]
        if len(partes) == 2:
            v = (partes[0], partes[1])
            if (4, 2) <= v < (5, 0):
                return "BLENDER_EEVEE_NEXT"
    except ValueError:
        pass
    return "BLENDER_EEVEE"


def renderizar(url_base, tarea, escena):
    software = tarea["software"]
    version = tarea.get("version", "auto")
    motor = tarea.get("motor", "auto")
    formato = (tarea.get("formato") or "auto").strip().lower()
    dispositivo = (tarea.get("dispositivo") or "auto").strip().lower()
    frame = tarea["frame"]
    timeout = int(tarea.get("timeout") or 900)
    if TIMEOUT_RENDER:
        timeout = TIMEOUT_RENDER

    salida = tempfile.mkdtemp(prefix="frame_%04d_" % frame, dir=CARPETA_CACHE)
    t0 = time.time()
    try:
        if software == "blender":
            ver_usada = version if version not in ("auto", "", None) else BLENDER_AUTO_VER
            exe = BLENDERS.get(version) if version not in ("auto", "", None) else BLENDER_AUTO
            if not exe and version not in ("auto", "", None):
                exe = asegurar_blender(version, url_base)
            if not exe:
                raise RuntimeError("Blender %s no disponible en este PC (%s)" %
                                   (version, ", ".join(sorted(BLENDERS)) or "ninguna version"))
            cmd = [exe, "-b", escena]
            if motor == "cycles":
                cmd += ["-E", "CYCLES"]
            elif motor == "eevee":
                cmd += ["-E", motor_eevee_para(ver_usada)]
            if dispositivo in ("gpu", "cpu"):
                cmd += ["--python-expr", expr_dispositivo(dispositivo)]
            if formato in FORMATOS_BLENDER:
                cmd += ["-F", FORMATOS_BLENDER[formato]]
            cmd += ["-o", os.path.join(salida, "frame_####"), "-f", str(frame)]
        elif software == "maya":
            exe = MAYAS.get(version) if version not in ("auto", "", None) else MAYA_AUTO
            if not exe:
                raise RuntimeError("Maya %s no disponible en este PC (%s)" %
                                   (version, ", ".join(sorted(MAYAS)) or "ninguna version"))
            cmd = [exe]
            if motor in ("arnold", "sw", "hw2"):
                cmd += ["-r", motor]
            if formato in FORMATOS_MAYA:
                cmd += ["-of", FORMATOS_MAYA[formato]]
            cmd += ["-s", str(frame), "-e", str(frame), "-rd", salida]
            if formato == "exr_multi":
                mel = ('setAttr "defaultArnoldDriver.mergeAOVs" 1; '
                       'setAttr -type "string" "defaultArnoldDriver.aiTranslator" "exr";')
                cmd += ["-preRender", mel]
            cmd.append(escena)
        else:
            raise RuntimeError("Software no soportado: %s" % software)

        antes = set(glob.glob(os.path.join(salida, "**", "*"), recursive=True))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=FLAGS_RENDER)
        ref = {"proc": proc, "cancelado": False}
        stop = threading.Event()
        hilo = threading.Thread(target=vigilar,
                                args=(url_base, tarea["job_id"], frame, ref, stop),
                                daemon=True)
        hilo.start()

        try:
            salida_txt = proc.communicate(timeout=timeout)[0].decode("utf-8", "ignore")
            for _linea in salida_txt.splitlines():
                if _linea.strip().startswith("RFGPU:"):
                    log("  dispositivo: %s" % _linea.strip()[6:])
                    break
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            stop.set()
            raise RuntimeError("El render excedio %s segundos" % timeout)
        finally:
            stop.set()

        if ref["cancelado"]:
            raise Cancelado()

        nuevos = [f for f in glob.glob(os.path.join(salida, "**", "*"), recursive=True)
                  if os.path.isfile(f) and f not in antes and os.path.getmtime(f) >= t0 - 2]
        nuevos.sort(key=os.path.getmtime, reverse=True)
        if not nuevos:
            cola = "\n".join(salida_txt.strip().splitlines()[-12:])
            raise RuntimeError("Sin imagen de salida (codigo %s). %s" % (proc.returncode, cola))
        imagen = nuevos[0]
        if not os.path.splitext(imagen)[1]:
            ext = {"png": ".png", "jpg": ".jpg", "exr": ".exr", "exr_multi": ".exr"}.get(formato, ".png")
            destino = imagen + ext
            os.replace(imagen, destino)
            imagen = destino
        return imagen, salida
    except Exception:
        shutil.rmtree(salida, ignore_errors=True)
        raise


PASES_PREVIEW = ("combined", "beauty", "rgb", "rgba", "final")


def elegir_pase(nombres):
    """De los pases de un EXR elige el que se ve: combined o beauty primero."""
    limpios = [(n or "").strip() for n in nombres]
    bajos = [n.lower() for n in limpios]
    for objetivo in PASES_PREVIEW:
        for n, b in zip(limpios, bajos):
            if b == objetivo:
                return n
    for objetivo in PASES_PREVIEW:
        for n, b in zip(limpios, bajos):
            if objetivo in b:
                return n
    return limpios[0] if limpios else ""


def _oiiotool():
    for nombre in ("oiiotool", "oiiotool.exe"):
        ruta = shutil.which(nombre)
        if ruta:
            return ruta
    candidatos = glob.glob(r"C:\Program Files\Autodesk\Arnold\*\bin\oiiotool.exe")
    candidatos += glob.glob("/opt/autodesk/arnold/*/bin/oiiotool")
    return sorted(candidatos)[-1] if candidatos else None


def _pases_exr(ruta, oiiotool):
    """[(indice, nombre)] de las subimagenes del EXR."""
    try:
        r = subprocess.run([oiiotool, "--info", "-v", ruta],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=60, creationflags=SIN_VENTANA)
        texto = r.stdout.decode("utf-8", "ignore")
    except Exception:
        return []
    salida = []
    for m in re.finditer(r"subimage\s+(\d+):.*?name=([A-Za-z0-9_.\-]+)", texto):
        salida.append((int(m.group(1)), m.group(2)))
    if not salida:
        for i, m in enumerate(re.finditer(r"name=([A-Za-z0-9_.\-]+)", texto)):
            salida.append((i, m.group(1)))
    return salida


def _preview_con_blender(ruta, destino, ancho=960):
    blender = BLENDER_AUTO or (sorted(BLENDERS.values())[-1] if BLENDERS else None)
    if not blender or not os.path.isfile(blender):
        return None
    script = (
        "import bpy, os\n"
        "ruta = os.environ['RF_EXR']; destino = os.environ['RF_JPG']\n"
        "ancho = int(os.environ.get('RF_ANCHO', '960'))\n"
        "img = bpy.data.images.load(ruta, check_existing=False)\n"
        "slots = getattr(img, 'render_slots', None)\n"
        "try:\n"
        "    if slots is not None and len(slots):\n"
        "        nombres = [s.name for s in slots]\n"
        "        objetivos = ('combined', 'beauty', 'rgb', 'rgba', 'final')\n"
        "        elegido = 0\n"
        "        for obj in objetivos:\n"
        "            hallado = [i for i, n in enumerate(nombres) if n.split('.')[0].strip().lower() == obj]\n"
        "            if hallado:\n"
        "                elegido = hallado[0]\n"
        "                break\n"
        "        slots.active_index = elegido\n"
        "except Exception:\n"
        "    pass\n"
        "esc = bpy.context.scene\n"
        "esc.render.image_settings.file_format = 'JPEG'\n"
        "esc.render.image_settings.quality = 80\n"
        "w, h = img.size\n"
        "if w and w > ancho:\n"
        "    img.scale(ancho, max(1, int(h * ancho / w)))\n"
        "img.save_render(destino, scene=esc)\n"
    )
    entorno = dict(os.environ, RF_EXR=ruta, RF_JPG=destino, RF_ANCHO=str(ancho))
    try:
        r = subprocess.run([blender, "-b", "--factory-startup", "--python-expr", script],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=180, env=entorno, creationflags=SIN_VENTANA)
    except Exception:
        return None
    if os.path.isfile(destino) and os.path.getsize(destino) > 0:
        return destino
    log("[AVISO] Blender no pudo hacer el preview (%s)" % r.stdout.decode("utf-8", "ignore")[-200:])
    return None


def generar_preview(ruta_img, destino, ancho=960):
    """JPG liviano para el visor web. En EXR usa el pase combined/beauty."""
    if not ruta_img or not ruta_img.lower().endswith((".exr", ".exr.gz")):
        return None
    if os.path.isfile(destino):
        return destino
    oiio = _oiiotool()
    if oiio:
        pases = _pases_exr(ruta_img, oiio)
        nombre = elegir_pase([n for _, n in pases])
        idx = next((i for i, n in pases if n == nombre), None)
        cmd = [oiio, ruta_img]
        if idx is not None:
            cmd += ["--subimage", str(idx)]
        cmd += ["--ch", "R,G,B", "--resize", "%dx0" % ancho,
                "--colorconvert", "linear", "sRGB", "-o", destino]
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=120, creationflags=SIN_VENTANA)
            if os.path.isfile(destino) and os.path.getsize(destino) > 0:
                log_info("preview generado con pase %s" % (nombre or "?"))
                return destino
            log("[AVISO] oiiotool fallo: %s" % r.stdout.decode("utf-8", "ignore")[-160:])
        except Exception as e:
            log("[AVISO] oiiotool no disponible: %s" % e)
    return _preview_con_blender(ruta_img, destino, ancho)


def subir_preview(url_base, ruta_jpg, tarea, intentos=2):
    tam = os.path.getsize(ruta_jpg)
    for i in range(1, intentos + 1):
        try:
            with open(ruta_jpg, "rb") as f:
                req = urllib.request.Request(
                    url_base + "/subir_preview", data=f, method="POST",
                    headers={"Content-Type": "image/jpeg",
                             "Content-Length": str(tam),
                             "X-Job": tarea["job_id"],
                             "X-Frame": str(tarea["frame"])})
                with urllib.request.urlopen(req, timeout=120) as r:
                    return r.read()
        except Exception as e:
            if i < intentos:
                time.sleep(1)
            else:
                log("[AVISO] no pude subir el preview del frame %s: %s"
                    % (tarea.get("frame"), e))
    return None


def subir(url_base, ruta_img, tarea, intentos=3, timeout=300):
    """Un microcorte de LAN no debe costar un frame ya renderizado."""
    tam = os.path.getsize(ruta_img)
    ultimo = None
    for i in range(1, intentos + 1):
        try:
            with open(ruta_img, "rb") as f:
                req = urllib.request.Request(
                    url_base + "/subir_resultado", data=f, method="POST",
                    headers={"Content-Type": "application/octet-stream",
                             "Content-Length": str(tam),
                             "X-Job": tarea["job_id"],
                             "X-Frame": str(tarea["frame"]),
                             "X-Filename": os.path.basename(ruta_img),
                             "X-Hostname": HOSTNAME})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.read()
        except Exception as e:
            ultimo = e
            if i < intentos:
                log("[AVISO] fallo la subida del frame %s (%s). Reintento %d/%d"
                    % (tarea.get("frame"), e, i, intentos - 1))
                time.sleep(2)
    raise ultimo


def reportar_error(url_base, tarea, detalle):
    try:
        req = urllib.request.Request(url_base + "/reportar_error",
                                     data=json.dumps({"frame": tarea["frame"],
                                                      "job_id": tarea["job_id"],
                                                      "hostname": HOSTNAME,
                                                      "detalle": str(detalle)[:400]}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


# ------------------------------------------------- cola offline (estilo Flamenco)
def pendientes_total():
    if not os.path.isdir(CARPETA_PENDIENTES):
        return 0
    return sum(1 for d in os.listdir(CARPETA_PENDIENTES)
               if os.path.isfile(os.path.join(CARPETA_PENDIENTES, d, "meta.json")))


def _podar_pendientes():
    """No acumular renders huerfanos: si pasa del tope, se van los mas viejos."""
    try:
        dirs = [os.path.join(CARPETA_PENDIENTES, d) for d in os.listdir(CARPETA_PENDIENTES)]
        dirs = [d for d in dirs if os.path.isdir(d)]
        while len(dirs) > MAX_PENDIENTES:
            viejo = min(dirs, key=os.path.getmtime)
            shutil.rmtree(viejo, ignore_errors=True)
            dirs.remove(viejo)
            log("[AVISO] cola local llena: descarto el frame guardado mas viejo")
    except OSError:
        pass


def pendiente_crear(img, tarea):
    """Guarda imagen + preview en disco hasta que el maestro confirme la subida."""
    os.makedirs(CARPETA_PENDIENTES, exist_ok=True)
    clave = "%s_%05d" % (re.sub(r"[^A-Za-z0-9_-]", "_", str(tarea["job_id"])), int(tarea["frame"]))
    carpeta = os.path.join(CARPETA_PENDIENTES, clave)
    shutil.rmtree(carpeta, ignore_errors=True)
    os.makedirs(carpeta, exist_ok=True)
    nombre = os.path.basename(img)
    destino = os.path.join(carpeta, nombre)
    try:
        shutil.move(img, destino)
    except Exception:
        shutil.copy2(img, destino)
    meta = {"job_id": tarea["job_id"], "frame": tarea["frame"], "archivo": nombre,
            "ts": time.time()}
    try:
        jpg = os.path.join(carpeta, "preview_%04d.jpg" % int(tarea["frame"]))
        if generar_preview(destino, jpg):
            meta["preview"] = os.path.basename(jpg)
    except Exception as e:
        log("[AVISO] sin preview del frame %s: %s" % (tarea.get("frame"), e))
    with open(os.path.join(carpeta, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    _podar_pendientes()
    return carpeta


def enviar_pendientes(url_base, timeout=20):
    """Reintenta los frames guardados. Devuelve cuantos quedan sin subir. Nunca lanza."""
    if not os.path.isdir(CARPETA_PENDIENTES):
        return 0
    try:
        for clave in sorted(os.listdir(CARPETA_PENDIENTES)):
            carpeta = os.path.join(CARPETA_PENDIENTES, clave)
            ruta_meta = os.path.join(carpeta, "meta.json")
            if not os.path.isfile(ruta_meta):
                continue
            try:
                with open(ruta_meta, encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            tarea = {"job_id": meta.get("job_id"), "frame": meta.get("frame")}
            img = os.path.join(carpeta, meta.get("archivo") or "")
            if not meta.get("archivo") or not os.path.isfile(img):
                shutil.rmtree(carpeta, ignore_errors=True)
                continue
            try:
                subir(url_base, img, tarea, intentos=1, timeout=timeout)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    log("[AVISO] frame %s descartado: el maestro ya no tiene ese trabajo"
                        % meta.get("frame"))
                    shutil.rmtree(carpeta, ignore_errors=True)
                    continue
                return pendientes_total()
            except Exception:
                return pendientes_total()
            prev = meta.get("preview")
            if prev:
                ruta_jpg = os.path.join(carpeta, prev)
                if os.path.isfile(ruta_jpg):
                    try:
                        subir_preview(url_base, ruta_jpg, tarea, intentos=1)
                    except Exception:
                        pass
            shutil.rmtree(carpeta, ignore_errors=True)
            log("[ENVIADO] frame %s subido desde la cola local" % meta.get("frame"))
    except Exception as e:
        log("[AVISO] cola local: %s" % e)
    return pendientes_total()


def main():
    global BLENDER_AUTO, MAYA_AUTO
    print("")
    print("  RENDERFARM - AGENTE   %s" % HOSTNAME)
    print("  " + "-" * 52)
    print("  IP local   %s" % (ip_propia() or "desconocida"))
    print("  Blender    %s" % (", ".join(sorted(BLENDERS)) or "NO ENCONTRADO"))
    print("  Maya       %s" % (", ".join(sorted(MAYAS)) or "NO ENCONTRADO"))
    print("  " + "-" * 52)
    print("")

    gpu = detectar_gpu()
    payload = {
        "hostname": HOSTNAME,
        "cpu_cores": os.cpu_count(),
        "gpu": gpu,
        "blenders": BLENDERS,
        "mayas": MAYAS,
        "blender": BLENDER_AUTO,
        "maya": MAYA_AUTO,
        "blender_versions": sorted(BLENDERS),
        "maya_versions": sorted(MAYAS),
        "plataforma": PLATAFORMA,
        "arranque": True,
    }

    threading.Thread(target=escuchar_avisos_maestro, daemon=True).start()
    url_base = buscar_maestro()
    ultimo_registro = 0
    fallos = 0
    carpeta_actual = ""
    ultimo_envio_pend = 0

    while True:
        # Lo que quedo sin subir de un corte anterior sale antes de pedir mas trabajo.
        if pendientes_total() and time.time() - ultimo_envio_pend > REINTENTO_PENDIENTE:
            ultimo_envio_pend = time.time()
            try:
                quedan = enviar_pendientes(url_base)
                if quedan:
                    log("[AVISO] %d frame(s) esperando subir (el maestro no responde)" % quedan)
            except Exception:
                pass
        aviso = MAESTRO_ANUNCIADO.get("url")
        if aviso and aviso != url_base and (time.time() - MAESTRO_ANUNCIADO.get("ts", 0)) < 180:
            if info_maestro(aviso, 2.0) is not None:
                log("[CONECTADO] el maestro aviso su nueva direccion: %s" % aviso)
                url_base = aviso
                MAESTRO_ANUNCIADO["url"] = None
                ultimo_registro = 0
                fallos = 0
        if time.time() - ultimo_registro > 240:
            try:
                registrar(url_base, payload)
                payload["arranque"] = False
                ultimo_registro = time.time()
                log("registrado - esperando frames")
            except Exception as e:
                log("[AVISO] no pude registrarme: %s" % e)

        try:
            with urllib.request.urlopen(url_base + "/pedir_tarea?hostname=" + urllib.parse.quote(HOSTNAME),
                                        timeout=8) as r:
                tarea = json.loads(r.read().decode("utf-8"))
            fallos = 0
        except Exception:
            fallos += 1
            if fallos >= 3:
                log("[AVISO] perdi conexion con el maestro. Buscando de nuevo...")
                url_base = buscar_maestro()
                fallos = 0
                ultimo_registro = 0
            else:
                time.sleep(3)
            continue

        if tarea.get("estado") != "renderizar":
            motivo = tarea.get("motivo")
            if motivo in ("nodo_pausado", "en_pausa", "bloqueado"):
                time.sleep(3)
            elif motivo == "preparando_software":
                log("[ESPERA] preparando %s %s para este PC..." %
                    (tarea.get("software", "blender"), tarea.get("version", "")))
                try:
                    exe = asegurar_blender(tarea.get("version"), url_base)
                    BLENDERS[str(tarea.get("version"))] = exe
                    payload["blenders"] = BLENDERS
                    payload["blender_versions"] = sorted(BLENDERS)
                    registrar(url_base, payload)
                    ultimo_registro = time.time()
                    log("[LISTO] %s disponible en este PC" % tarea.get("version"))
                except Exception as e:
                    log("[AVISO] no pude preparar %s: %s" % (tarea.get("version"), e))
                    time.sleep(20)
            elif motivo in ("sin_version", "sin_blender", "sin_maya"):
                log("[PAUSA] el maestro no me asignara frames: %s" % motivo)
                time.sleep(15)
            else:
                time.sleep(2)
            continue

        carpeta = carpeta_escena(tarea.get("nombre_archivo"), tarea.get("tamano"),
                                 tarea.get("hash"))
        if carpeta != carpeta_actual:
            carpeta_actual = carpeta
            limpiar_cache(carpeta_actual)

        frame = tarea["frame"]
        log("[TRABAJANDO] frame %s - %s %s" % (frame, tarea["software"],
                                                tarea.get("version", "auto")))
        inicio = time.time()
        tmp = None
        try:
            escena = descargar_escena(url_base, tarea["job_id"], tarea["nombre_archivo"],
                                      tarea.get("tamano"), tarea.get("hash"))
            img, tmp = renderizar(url_base, tarea, escena)
            pendiente_crear(img, tarea)
            quedan = enviar_pendientes(url_base)
            if quedan:
                log("[AVISO] frame %s guardado en la cola local (%d pendiente(s)); "
                    "se sube solo cuando el maestro responda" % (frame, quedan))
            log("[LISTO] frame %s en %.1f s - %s" % (frame, time.time() - inicio,
                                                     os.path.basename(img)))
        except Cancelado:
            log("[AVISO] frame %s cancelado desde el panel" % frame)
        except Exception as e:
            log("[ERROR] frame %s: %s" % (frame, e))
            reportar_error(url_base, tarea, e)
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            for sobrante in glob.glob(os.path.join(CARPETA_CACHE, "frame_%04d_*" % frame)):
                shutil.rmtree(sobrante, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    BLENDERS = detectar_blenders()
    MAYAS = detectar_mayas()
    if BLENDERS:
        mejor = sorted(BLENDERS, key=lambda v: [int(p) for p in v.split(".") if p.isdigit()],
                       reverse=True)[0]
        BLENDER_AUTO = BLENDERS[mejor]
        BLENDER_AUTO_VER = mejor
    MAYA_AUTO = MAYAS[sorted(MAYAS, reverse=True)[0]] if MAYAS else None
    try:
        main()
    except KeyboardInterrupt:
        log("agente detenido")
    except Exception as e:
        log("error fatal: %s" % e)
        _log_archivo(traceback.format_exc())
        try:
            input("Presiona Enter para cerrar...")
        except Exception:
            pass
