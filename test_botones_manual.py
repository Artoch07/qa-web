# -*- coding: utf-8 -*-
"""Autocomprobación de la prueba de botones a mano.  Uso:  python test_botones_manual.py

Simula al usuario con clics reales del ratón (Playwright pasa el ratón por encima
antes de pulsar, como una persona), sin abrir ventanas."""

import functools
import http.server
import tempfile
import threading
import time
from pathlib import Path

import botones_manual

WEB = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
.sub-menu{display:none} li:hover > .sub-menu{display:block}
#roto + .sub-menu{display:none !important}
</style></head><body><ul>
 <li class="menu-item menu-item-has-children"><a id="hover" href="#">Servicios</a>
   <ul class="sub-menu"><li><a href="/a">Chapa</a></li></ul></li>
 <li class="menu-item menu-item-has-children"><a id="roto" href="#">Trabajos</a>
   <ul class="sub-menu"><li><a href="/b">Camiones</a></li></ul></li>
</ul>
<button id="clic" aria-expanded="false" aria-controls="m2"
  onclick="const m=document.getElementById('m2');m.hidden=!m.hidden;this.setAttribute('aria-expanded',String(!m.hidden))">Menú</button>
<div id="m2" hidden><a href="/c">Opción</a></div>
<button id="muerto">Muerto</button>
<p style="height:400px">relleno</p></body></html>"""

ESPERADO = {'<a> "Servicios"': "ok", '<button> "Menú"': "ok",
            '<a> "Trabajos"': "fallo", '<button> "Muerto"': "fallo"}


def test_desplegables():
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "index.html").write_text(WEB, encoding="utf-8")
        h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=d)
        h.log_message = lambda *a: None
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        guion = [lambda p: p.wait_for_timeout(1000)] + \
                [functools.partial(lambda sel, p: p.click(sel), s) for s in ("#roto", "#hover", "#clic", "#muerto")]
        res, t0 = {}, time.time()
        try:
            botones_manual.probar_a_mano(f"http://127.0.0.1:{srv.server_address[1]}/index.html", False, res,
                                         lambda: len(res) >= 4 or time.time() - t0 > 60, lambda m: None,
                                         headless=True, guion=guion)
        finally:
            srv.shutdown()
        got = {r["boton"]: r["resultado"] for r in res.values()}
        assert got == ESPERADO, (got, [(r["boton"], r["detalle"]) for r in res.values()])
        detalles = {r["boton"]: r["detalle"] for r in res.values()}
        assert "submenú" in detalles['<a> "Servicios"'] and "submenú" in detalles['<a> "Trabajos"']


if __name__ == "__main__":
    test_desplegables()
    print("OK: los desplegables se evalúan bien")
