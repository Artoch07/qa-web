# -*- coding: utf-8 -*-
"""Autocomprobación de las comprobaciones de qa_web.py.  Uso:  python test_comprobaciones.py"""

import functools
import http.server
import tempfile
import threading
import time
from pathlib import Path

from bs4 import BeautifulSoup

import qa_web as q

ANIO = time.localtime().tm_year

MALO = """<html><head>
<meta name="robots" content="noindex,follow">
<link rel="canonical" href="https://staging.otra-web.com/x">
</head><body><h1>Hola</h1>
<img src="http://cdn.ejemplo.com/a.jpg">
<a href="http://localhost:8000/p">Dev</a> <a href="/x"><i class="icon"></i></a>
<a href="mailto:pepe">correo</a> <a href="tel:llamanos">tel</a>
<p>[contact-form-7 id="12" title="Contacto"]</p><p>Warning: Undefined variable $x in /var/www/a.php on line 12</p>
<footer>© 2020 Empresa</footer></body></html>"""

BUENO = f"""<html lang="es"><head><title>Inicio</title><meta name="description" content="Texto">
<meta name="viewport" content="width=device-width"></head><body><h1>Hola</h1>
<img src="/a.jpg" alt="Foto"> <a href="/contacto">Contacto</a> <a href="mailto:hola@empresa.es">Escríbenos</a>
<a href="tel:+34 925 54 06 31">Llamar</a> <a href="/aviso-legal">Aviso legal</a>
<a href="/privacidad">Privacidad</a> <a href="/cookies">Cookies</a><footer>© {ANIO} Empresa</footer></body></html>"""


def tipos_pagina(html: str, url: str = "https://web.es/", segundos: float = 0.0) -> set:
    soup = BeautifulSoup(html, "lxml")
    return {f.tipo for f in q.revisar_pagina(soup, url, q.extraer_recursos(soup, url), "web.es", segundos)}


def test_pagina():
    esperado = {"SEO: falta <title>", "SEO: falta meta description", "Indexación: página con noindex",
                "SEO: canonical a otro dominio", "Móvil: falta meta viewport",
                "Accesibilidad: falta idioma (lang)", "Seguridad: contenido mixto (http en https)",
                "Enlace a entorno de pruebas", "Accesibilidad: imágenes sin alt",
                "Accesibilidad: enlaces sin texto", "Enlace tel:/mailto: mal formado",
                "Contenido de ejemplo o sin procesar", "Pie: año de copyright desactualizado",
                "Rendimiento: página lenta"}
    got = tipos_pagina(MALO, segundos=5)
    assert got == esperado, (got ^ esperado)
    assert tipos_pagina(BUENO) == set(), tipos_pagina(BUENO)
    assert q.buscar_error_servidor(BeautifulSoup(MALO, "lxml").get_text()).startswith("Warning:")
    soup = BeautifulSoup(BUENO, "lxml")
    assert q.enlaces_legales_que_faltan(q.extraer_recursos(soup, "https://web.es/")) == []


class Web(http.server.SimpleHTTPRequestHandler):
    """Web local: robots bloquea todo, 404 que devuelve 200 y /viejo redirige a /b.html."""
    soft404 = True

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/viejo":
            self.send_response(301)
            self.send_header("Location", "/b.html")
            self.end_headers()
            return
        if self.path.startswith("/qa-web-pagina-que-no-existe") and Web.soft404:
            self.path = "/b.html"
        super().do_GET()


def test_sitio():
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d)
        (dd / "index.html").write_text(
            '<html lang="es"><head><title>Igual</title></head><body><h1>A</h1>'
            '<a href="/b.html">B</a> <a href="/viejo">Viejo</a></body></html>', encoding="utf-8")
        (dd / "b.html").write_text(
            '<html lang="es"><head><title>Igual</title></head><body><h1>B</h1></body></html>',
            encoding="utf-8")
        (dd / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Web, directory=d))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/index.html"
        try:
            res = q.analizar(url, max_paginas=5, delay=0, salida=dd / "out", log=lambda m: None)
            todos = {f.tipo: f for f in res["fallos"] + res["avisos"]}
            for t in ("Indexación: robots.txt bloquea toda la web", "SEO: no hay sitemap.xml",
                      "SEO: página 404 devuelve 200", "Seguridad: la web no usa https",
                      "Legal: falta página obligatoria", "SEO: título duplicado",
                      "Enlace interno con redirección"):
                assert t in todos, (t, sorted(todos))
            assert todos["SEO: título duplicado"].gravedad == "Aviso"
            assert todos["Indexación: robots.txt bloquea toda la web"].gravedad == "Fallo"

            # Se arregla la web y la recomprobación de cada fallo lo nota
            (dd / "robots.txt").write_text("User-agent: *\nDisallow:\nSitemap: /s.xml\n", encoding="utf-8")
            (dd / "b.html").write_text(
                '<html lang="es"><head><title>Otra</title></head><body><h1>B</h1></body></html>',
                encoding="utf-8")
            (dd / "index.html").write_text(
                '<html lang="es"><head><title>Igual</title></head><body><h1>A</h1>'
                '<a href="/b.html">B</a></body></html>', encoding="utf-8")
            Web.soft404 = False
            for t in ("Indexación: robots.txt bloquea toda la web", "SEO: no hay sitemap.xml",
                      "SEO: página 404 devuelve 200", "SEO: título duplicado",
                      "Enlace interno con redirección"):
                f = todos[t]
                r = q.recomprobar(f.tipo, f.detalle, f.raw, f.paginas or [f.pagina])
                assert r["corregido"], (t, r)
            f = todos["Legal: falta página obligatoria"]   # esta sigue sin arreglar
            assert not q.recomprobar(f.tipo, f.detalle, f.raw, f.paginas or [f.pagina])["corregido"]
        finally:
            srv.shutdown()


def test_sitemap_y_todas_las_paginas():
    """Sin límite de páginas: rastrea todo lo enlazado y además las páginas huérfanas del
    sitemap; una URL del sitemap que da 404 es un fallo."""
    with tempfile.TemporaryDirectory() as d:
        dd = Path(d)
        for i in range(30):   # cadena de 30 páginas enlazadas una tras otra
            (dd / f"p{i}.html").write_text(f'<html lang="es"><head><title>P{i}</title></head><body>'
                                           f'<h1>P{i}</h1><a href="p{i + 1}.html">sig</a></body></html>',
                                           encoding="utf-8")
        (dd / "p30.html").write_text('<html><head><title>fin</title></head><body><h1>F</h1></body></html>',
                                     encoding="utf-8")
        (dd / "huerfana.html").write_text('<html><head><title>H</title></head><body><h1>H</h1></body></html>',
                                          encoding="utf-8")
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Web, directory=d))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        raiz = f"http://127.0.0.1:{srv.server_address[1]}"
        (dd / "sitemap.xml").write_text(
            f'<?xml version="1.0"?><urlset><url><loc>{raiz}/huerfana.html</loc></url>'
            f'<url><loc>{raiz}/borrada.html</loc></url></urlset>', encoding="utf-8")
        try:
            res = q.analizar(raiz + "/p0.html", delay=0, salida=dd / "out", log=lambda m: None)
            assert res["n_paginas"] == 32 and not res["truncado"], res["n_paginas"]
            tipos = {f.tipo: f for f in res["fallos"] + res["avisos"]}
            assert "SEO: URL del sitemap con error" in tipos, sorted(tipos)
            assert "borrada.html" in tipos["SEO: URL del sitemap con error"].detalle
        finally:
            srv.shutdown()


if __name__ == "__main__":
    test_pagina()
    test_sitio()
    test_sitemap_y_todas_las_paginas()
    print("OK: todas las comprobaciones funcionan")
