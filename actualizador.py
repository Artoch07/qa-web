# -*- coding: utf-8 -*-
"""
actualizador.py - El programa "QA Web.exe" se actualiza solo desde las Releases de GitHub.

Cómo publicar una versión nueva:
  1. Sube VERSION aquí abajo (1.0.0 -> 1.0.1).
  2. python construir_programa.py --publicar     (necesita `gh`, la herramienta de GitHub)
Cada copia del programa, al abrirse, compara su VERSION con la última Release y, si hay
una más nueva, ofrece "Actualizar": baja el zip, sustituye sus archivos y se reabre.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

import requests

VERSION = "1.0.2"
REPO = "Artoch07/qa-web"
# Variables de entorno solo para las pruebas (un GitHub falso en local)
REPO = os.environ.get("QAWEB_REPO", REPO)
API = os.environ.get("QAWEB_API", "https://api.github.com")
MAC = sys.platform == "darwin"
# En Mac el programa es "QA Web.app" (una carpeta) y va en .tar.gz: conserva los permisos de
# ejecución y los enlaces internos del .app, y las copias de Windows (que buscan .zip) no lo ven
EXE = "QA Web" if MAC else "QA Web.exe"
PAQUETE = ".tar.gz" if MAC else ".zip"
PREFIJO_TMP = "qaweb_act_"


def numeros(v: str) -> tuple[int, ...]:
    """'v1.10.2' -> (1, 10, 2), para comparar versiones como números y no como texto."""
    return tuple(int(n) for n in re.findall(r"\d+", v)) or (0,)


def buscar_actualizacion(repo: str = REPO, api: str = API, timeout: float = 5) -> dict | None:
    """La última Release si es más nueva que esta, o None (también sin internet)."""
    if not repo:
        return None
    try:
        r = requests.get(f"{api}/repos/{repo}/releases/latest", timeout=timeout,
                         headers={"Accept": "application/vnd.github+json"})
        if r.status_code != 200:
            return None
        rel = r.json()
        zips = [a["browser_download_url"] for a in rel.get("assets", [])
                if a.get("name", "").lower().endswith(PAQUETE)]
        if not zips or numeros(rel.get("tag_name", "")) <= numeros(VERSION):
            return None
        return {"version": rel["tag_name"].lstrip("v"), "url": zips[0],
                "notas": (rel.get("body") or "").strip()[:1500]}
    except (requests.RequestException, ValueError, KeyError):
        return None


def carpeta_programa() -> Path:
    """Lo que se sustituye al actualizar: la carpeta del .exe, o en Mac el "QA Web.app" entero
    (el ejecutable está en QA Web.app/Contents/MacOS)."""
    exe = Path(sys.executable)
    return exe.parents[2] if MAC else exe.parent


def instalar(url: str, destino: Path, pid: int, opciones: list[str] = ()) -> None:
    """
    Baja el zip y lo descomprime en una carpeta temporal, y arranca desde ahí la versión
    NUEVA con --completar-actualizacion: esa espera a que esta se cierre, copia sus
    archivos encima de `destino` y vuelve a abrir el programa.
    Lanza excepción si algo falla ANTES de tocar nada de la instalación.
    """
    if not os.access(destino, os.W_OK):
        raise PermissionError(f"No se puede escribir en {destino}. " + (
            "Arrastra QA Web a la carpeta Aplicaciones y ábrela desde ahí." if MAC else
            "Mueve la carpeta de QA Web a Documentos o al Escritorio y vuelve a intentarlo."))
    tmp = Path(tempfile.mkdtemp(prefix=PREFIJO_TMP))
    zip_ = tmp / ("nueva" + PAQUETE)
    with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        with zip_.open("wb") as fh:
            for bloque in r.iter_content(1 << 20):
                fh.write(bloque)
    if MAC:   # filter="data": nada fuera de tmp ni enlaces que apunten fuera
        with tarfile.open(zip_) as t:
            t.extractall(tmp / "nueva", filter="data")
    else:
        with zipfile.ZipFile(zip_) as z:   # extractall descarta rutas absolutas y "..": no sale de tmp
            z.extractall(tmp / "nueva")
    zip_.unlink()
    exes = [e for e in (tmp / "nueva").rglob(EXE) if e.is_file()]
    if not exes:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ValueError(f"El zip descargado no contiene {EXE}")
    subprocess.Popen([str(exes[0]), "--completar-actualizacion", str(destino), str(pid),
                      *opciones],
                     cwd=str(exes[0].parent), close_fds=True)


def esperar_cierre(pid: int, segundos: float = 60) -> None:
    """Espera a que termine el proceso pid (sin matarlo: os.kill en Windows lo mataría)."""
    if sys.platform != "win32":
        fin = time.monotonic() + segundos
        while time.monotonic() < fin:
            try:
                os.kill(pid, 0)   # señal 0 solo pregunta si existe
            except ProcessLookupError:
                return
            except PermissionError:   # existe pero es de otro usuario
                pass
            time.sleep(0.2)
        return
    import ctypes
    h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if h:
        ctypes.windll.kernel32.WaitForSingleObject(h, int(segundos * 1000))
        ctypes.windll.kernel32.CloseHandle(h)


def completar(origen: Path, destino: Path, pid: int, reabrir: list[str] | None = None) -> None:
    """Lo ejecuta la versión nueva desde la carpeta temporal: se copia encima de la vieja."""
    print("Actualizando QA Web, un momento...")
    esperar_cierre(pid)
    if MAC:
        cambiar_app(origen, destino)
    else:
        copiar_encima(origen, destino)
    if reabrir is not None:   # [] = reabrir sin opciones
        exe = destino / "Contents" / "MacOS" / EXE if MAC else destino / EXE
        subprocess.Popen([str(exe), *reabrir], cwd=str(exe.parent), close_fds=True)


def cambiar_app(origen: Path, destino: Path) -> None:
    """Mac: cambia el .app entero (copiar encima dejaría restos y rompería su firma)."""
    nueva, vieja = destino.with_name(destino.name + ".nueva"), destino.with_name(destino.name + ".vieja")
    for d in (nueva, vieja):
        shutil.rmtree(d, ignore_errors=True)
    shutil.copytree(origen, nueva, symlinks=True)
    destino.rename(vieja)
    nueva.rename(destino)
    shutil.rmtree(vieja, ignore_errors=True)


def copiar_encima(origen: Path, destino: Path) -> None:
    for intento in range(20):   # el antivirus o Windows pueden tener algún archivo cogido un rato
        try:
            shutil.copytree(origen, destino, dirs_exist_ok=True)
            break
        except OSError:
            if intento == 19:
                raise
            time.sleep(1)


def limpiar_temporales() -> None:
    """Borra las carpetas de actualizaciones anteriores (la de la actual sigue en uso)."""
    for d in Path(tempfile.gettempdir()).glob(PREFIJO_TMP + "*"):
        shutil.rmtree(d, ignore_errors=True)
