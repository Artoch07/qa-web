# -*- coding: utf-8 -*-
"""Autocomprobación del envío de formularios contra una web local (nunca contra una real:
llegarían correos de verdad).  Uso:  python test_enviar_formularios.py"""

import http.server
import json
import threading
from urllib.parse import parse_qs

from bs4 import BeautifulSoup

import enviar_formularios as e
import qa_web

CAMPOS = """<label>Nombre <input name="nombre" required></label>
<label>Correo <input type="email" name="correo" required></label>
<label>Mensaje <textarea name="mensaje"></textarea></label>
<input name="hp_trampa" style="display:none">
<label><input type="checkbox" name="acepto" required> Acepto la privacidad</label>"""

PAGINAS = {
    "/ok.html": f'<p>Gracias por visitarnos</p><form method="post" action="/ok">{CAMPOS}<button>Enviar</button></form>',
    "/cf7.html": f"""<form id="f" action="/cf7">{CAMPOS}<button>Enviar</button></form><p id="msg"></p>
<script>f.onsubmit = ev => {{ ev.preventDefault();
  fetch('/cf7', {{method: 'POST', body: new URLSearchParams(new FormData(f))}})
    .then(r => r.json()).then(j => msg.textContent = j.message); }};</script>""",
    "/roto.html": f'<form method="post" action="/roto">{CAMPOS}<button>Enviar</button></form>',
    "/captcha.html": f'<form method="post" action="/ok">{CAMPOS}<div class="g-recaptcha"></div><button>Enviar</button></form>',
    "/muerto.html": f'<form method="post" action="/ok" onsubmit="return false">{CAMPOS}<button>Enviar</button></form>',
}
ESPERADO = {"/ok.html": "ok", "/cf7.html": "falla", "/roto.html": "falla", "/captcha.html": "dudoso",
            "/muerto.html": "falla"}
RECIBIDOS = []


class Web(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def responder(self, estado, cuerpo, tipo="text/html; charset=utf-8"):
        b = cuerpo.encode()
        self.send_response(estado)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self.responder(200, f"<html><body>{PAGINAS.get(self.path, '')}</body></html>")

    def do_POST(self):
        datos = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        RECIBIDOS.append((self.path, datos))
        if self.path == "/cf7":
            return self.responder(200, json.dumps({"status": "mail_failed",
                                                   "message": "Hubo un error al intentar enviar tu mensaje."}),
                                  "application/json")
        if self.path == "/roto":
            return self.responder(500, "<p>Internal Server Error</p>")
        self.responder(200, "<p>Spam detectado</p>" if datos.get("hp_trampa") else "<p>¡Mensaje enviado!</p>")


def test_envios():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Web)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    raiz = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        forms = []
        for ruta, html in PAGINAS.items():
            x = qa_web.formularios(BeautifulSoup(html, "lxml"), raiz + ruta)[0]
            forms.append({"pagina": raiz + ruta, "nombres": x["nombres"], "nombre": x["nombre"], "firma": ruta})
        res = e.enviar_todos(forms, False, lambda m: None)
    finally:
        srv.shutdown()
    got = {r["firma"]: r["resultado"] for r in res}
    assert got == ESPERADO, [(r["firma"], r["resultado"], r["motivo"]) for r in res]
    assert "mail_failed" in next(r["motivo"] for r in res if r["firma"] == "/cf7.html")
    ok = [d for p, d in RECIBIDOS if p == "/ok"]
    assert len(ok) == 1 and "hp_trampa" not in ok[0] and ok[0]["acepto"], "trampa vacía y casilla marcada"
    assert ok[0]["correo"] == [e.EMAIL]


assert e.clasificar([], "", False)[0] == "falla"
assert e.clasificar([(200, "")], "", False)[0] == "dudoso"

if __name__ == "__main__":
    test_envios()
    print("OK: el envío de formularios se evalúa bien")
