# -*- coding: utf-8 -*-
"""Prueba del actualizador (sin GitHub real):  python test_actualizador.py
La prueba completa con el .exe (1.0.0 -> 1.0.1) se hizo a mano con un GitHub falso en local."""

import http.server
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import actualizador as a

assert a.numeros("v1.10.0") > a.numeros("1.9.9") > a.numeros("1.9")   # números, no texto

RELEASE = {}


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *x):
        pass

    def do_GET(self):
        b = json.dumps(RELEASE).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Api)
threading.Thread(target=srv.serve_forever, daemon=True).start()
api = f"http://127.0.0.1:{srv.server_port}"
zip_ = {"name": "QA.Web.zip", "browser_download_url": "http://x/QA.Web.zip"}

tgz = {"name": "QA.Web-mac.tar.gz", "browser_download_url": "http://x/QA.Web-mac.tar.gz"}
RELEASE.update(tag_name="v99.0.0", body="Novedades", assets=[tgz, zip_])
nueva = a.buscar_actualizacion("x/y", api)
assert nueva["version"] == "99.0.0"
assert nueva["url"] == (tgz if a.MAC else zip_)["browser_download_url"], "el paquete de su sistema"
RELEASE.update(tag_name="v" + a.VERSION)
assert a.buscar_actualizacion("x/y", api) is None, "la misma versión no es nueva"
RELEASE.update(tag_name="v99.0.0", assets=[])
assert a.buscar_actualizacion("x/y", api) is None, "sin zip no hay nada que instalar"
assert a.buscar_actualizacion("", api) is None, "sin REPO no se mira nada"
assert a.buscar_actualizacion("x/y", "http://127.0.0.1:1") is None, "sin conexión: None, sin fallar"

# completar() espera a que se cierre el programa viejo antes de copiar encima
with tempfile.TemporaryDirectory() as t:
    nueva, vieja = Path(t, "nueva"), Path(t, "vieja")
    (nueva / "_internal").mkdir(parents=True)
    (nueva / "_internal" / "x.txt").write_text("nuevo")
    (vieja / "_internal").mkdir(parents=True)
    (vieja / "_internal" / "x.txt").write_text("viejo")
    (vieja / "datos_del_usuario.txt").write_text("no se toca")
    viejo = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    t0 = time.time()
    a.completar(nueva, vieja, viejo.pid)
    assert time.time() - t0 > 1.5, "no ha esperado a que se cierre"
    assert (vieja / "_internal" / "x.txt").read_text() == "nuevo"
    # Windows copia encima; en Mac se cambia el .app entero (los datos van en Documentos)
    assert (vieja / "datos_del_usuario.txt").exists() != a.MAC
srv.shutdown()
print("OK: el actualizador funciona")
