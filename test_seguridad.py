# -*- coding: utf-8 -*-
"""Autocomprobación de seguridad_web contra una web local.  Uso:  python test_seguridad.py"""
import http.server
import threading

import seguridad_web as s


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        cuerpo, tipo = b"<html><script src='/js/jquery-1.12.4.min.js'></script></html>", "text/html"
        if self.path == "/.env":
            cuerpo, tipo = b"DB_PASSWORD=secreto", "text/plain"
        elif self.path != "/":
            self.send_response(404); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Server", "Apache/2.4.1")
        self.send_header("Set-Cookie", "PHPSESSID=abc; Path=/")
        self.end_headers(); self.wfile.write(cuerpo)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
hs, servidor = s.revisar_web(f"http://127.0.0.1:{srv.server_port}/")


class Redirige(H):
    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", f"http://127.0.0.1:{srv.server_port}{self.path}")
        self.end_headers()


viejo = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirige)
threading.Thread(target=viejo.serve_forever, daemon=True).start()
redirigidos, _ = s.revisar_web(f"http://127.0.0.1:{viejo.server_port}/")
assert "Archivo expuesto: /.env" in [h["titulo"] for h in redirigidos], redirigidos
viejo.shutdown()
srv.shutdown()
titulos = " | ".join(h["titulo"] for h in hs)
assert "Archivo expuesto: /.env" in titulos, titulos
assert "Librería antigua: jquery 1.12.4" in titulos, titulos
assert "anuncia su versión" in titulos and "HttpOnly" in titulos, titulos
assert "Apache" in servidor
assert s.veredicto(hs, [])[0] == s.ALTA

kev = [{"product": "WordPress", "vendorProject": "Automattic", "vulnerabilityName": "Plugin Contact Form 7 RCE",
        "cveID": "CVE-1", "dateAdded": "2026-01-01"}]
noticias = [{"titulo": "Critical flaw in nginx", "enlace": "u1", "fecha": "2026-12-01", "resumen": ""},
            {"titulo": "Something about nginxy things", "enlace": "u2", "fecha": "2026-12-02", "resumen": ""}]
kw = s.palabras_clave({"cms": ["WordPress 6.4"], "plugins": [["contact-form-7", "5.8"]]}, "nginx/1.2")
v, n = s.cruzar(kw, kev, noticias)
assert {x["tecnologia"] for x in v} == {"WordPress 6.4", "Plugin contact-form-7 5.8"}, v
assert [x["enlace"] for x in n] == ["u1"], n   # "nginxy" no cuenta: palabra completa
assert s.veredicto([], v)[0] == s.MEDIA and s.veredicto([], [])[0] == s.BAJA
print("OK")
