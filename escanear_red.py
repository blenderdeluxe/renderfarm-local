# -*- coding: utf-8 -*-
"""
RenderFarm Local - ESCANER DE SALA
Lista los PCs de la sala donde se ejecuta, aunque esten en subredes distintas.
No necesita instalar nada.
"""
import json
import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

SIN_VENTANA = 0x08000000 if os.name == "nt" else 0
PUERTOS = [445, 135, 5405]   # SMB, RPC, NetSupport
RANGO = range(1, 41)         # puestos 01..40


def puerto_abierto(ip, puerto, timeout=0.7):
    try:
        with socket.create_connection((ip, puerto), timeout=timeout):
            return True
    except OSError:
        return False


def responde_ping(ip):
    cmd = ["ping", "-n", "1", "-w", "900", ip]
    if os.name != "nt":
        cmd = ["ping", "-c", "1", "-W", "1", ip]
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=SIN_VENTANA)
    return r.returncode == 0


def revisar(numero, prefijo, propio):
    hostname = "%s%02d" % (prefijo, numero)
    if hostname == propio:
        return None
    try:
        ip = socket.gethostbyname(hostname)
    except OSError:
        return None
    online = any(puerto_abierto(ip, p) for p in PUERTOS) or responde_ping(ip)
    return {"ip": ip, "hostname": hostname} if online else None


def main():
    propio = socket.gethostname().split(".")[0].upper()
    prefijo = propio[:-2]

    print("Equipo actual: %s" % propio)
    print("Buscando puestos %s01 .. %s%02d ...\n" % (prefijo, prefijo, RANGO[-1]))

    nodos = []
    with ThreadPoolExecutor(max_workers=20) as pool:
        for nodo in pool.map(lambda n: revisar(n, prefijo, propio), RANGO):
            if nodo:
                nodos.append(nodo)
                print("[ONLINE] %-15s | %s" % (nodo["ip"], nodo["hostname"]))

    nodos.sort(key=lambda n: n["hostname"])
    with open("nodos_sala.json", "w", encoding="utf-8") as f:
        json.dump(nodos, f, indent=4, ensure_ascii=False)

    print("\n%d equipos encontrados. Guardado en nodos_sala.json" % len(nodos))


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()
