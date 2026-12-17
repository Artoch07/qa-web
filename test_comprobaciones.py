# -*- coding: utf-8 -*-
"""Autocomprobación de las comprobaciones de qa_web.py.  Uso:  python test_comprobaciones.py"""

import functools
import http.server
import re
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
<meta name="viewport" content="width=device-width">
<meta property="og:title" content="Inicio"><meta property="og:image" content="/og.jpg">
<script async src="https://www.googletagmanager.com/gtag/js?id=G-ABC1234"></script></head><body><h1>Hola</h1>
<img src="/a.jpg" alt="Foto"> <a href="/contacto">Contacto</a> <a href="mailto:hola@empresa.es">Escríbenos</a>
<a href="tel:+34 925 54 06 31">Llamar</a> <a href="/aviso-legal">Aviso legal</a>
<a href="/privacidad">Privacidad</a> <a href="/cookies">Cookies</a><footer>© {ANIO} Empresa</footer></body></html>"""


def tipos_pagina(html: str, url: str = "https://web.es/", segundos: float = 0.0) -> set:
    soup = BeautifulSoup(html, "lxml")
    return {f.tipo for f in q.revisar_pagina(soup, url, q.extraer_recursos(soup, url), {"web.es"}, segundos)}


def test_pagina():
    esperado = {"SEO: falta <title>", "SEO: falta meta description", "Indexación: página con noindex",
                "SEO: canonical a otro dominio", "Móvil: falta meta viewport",
                "Accesibilidad: falta idioma (lang)", "Seguridad: contenido mixto (http en https)",
                "Enlace a entorno de pruebas", "Accesibilidad: imágenes sin alt",
                "Accesibilidad: enlaces sin texto", "Enlace tel:/mailto: mal formado",
                "Contenido de ejemplo o sin procesar", "Pie: año de copyright desactualizado",
                "Rendimiento: página lenta", "Redes: faltan metadatos Open Graph",
                "Analítica: página sin medición"}
    got = tipos_pagina(MALO, segundos=5)
    assert got == esperado, (got ^ esperado)
    assert tipos_pagina(BUENO) == set(), tipos_pagina(BUENO)
    assert q.buscar_error_servidor(BeautifulSoup(MALO, "lxml").get_text()).startswith("Warning:")
    soup = BeautifulSoup(BUENO, "lxml")
    assert q.enlaces_legales_que_faltan(q.extraer_recursos(soup, "https://web.es/")) == []


FORMS = """<html><body>
<form role="search"><input name="s"></form>
<form class="woocommerce-cart"><input name="email"></form>
<form id="login"><input name="log"><input type="password" name="pwd"></form>
<form action="https://staging.otra.com/enviar"><input name="your-name" placeholder="Nombre">
  <input type="email" name="your-email"><textarea name="mensaje"></textarea><button>Enviar</button></form>
<form action="/ok"><label>Nombre <input name="nombre"></label><label for="m">Correo</label>
  <input id="m" type="email" name="correo"><input name="hp_trampa" style="display:none">
  <label><input type="checkbox" name="acepto" required> Acepto la política de privacidad</label>
  <button>Enviar</button></form>
</body></html>"""


def test_formularios():
    soup = BeautifulSoup(FORMS, "lxml")
    fs = q.formularios(soup, "https://web.es/contacto")
    assert [f["indice"] for f in fs] == [3, 4], "fuera buscador, carrito y acceso"
    assert fs[1]["nombres"] == ["nombre", "correo", "acepto"], "sin el campo trampa"
    malo = q.revisar_pagina(soup, "https://web.es/contacto", [], {"web.es"})
    por_tipo = {f.tipo: f for f in malo if f.tipo.startswith(("Formulario", "Accesibilidad: campos"))}
    assert set(por_tipo) == {"Formulario: envía a un sitio incorrecto", "Formulario: sin aceptación de privacidad",
                             "Formulario: sin antispam visible",
                             "Accesibilidad: campos de formulario sin etiqueta"}, sorted(por_tipo)
    assert all(f.raw == fs[0]["firma"] for f in por_tipo.values()), "solo el formulario malo"
    assert "your-name" in por_tipo["Accesibilidad: campos de formulario sin etiqueta"].detalle


def test_tecnologia_y_analitica():
    html = """<html><head><meta name="generator" content="WordPress 6.5.2">
<link rel="stylesheet" href="/wp-content/plugins/contact-form-7/s.css?ver=5.9.3">
<script src="/wp-content/plugins/elementor/a.js?ver=6.5.2"></script>
<link rel="stylesheet" href="/wp-content/themes/astra/style.css?ver=4.6"></head><body>
<script>(function(w,d,s,l,i){})(window,document,'script','dataLayer','GTM-AB12CD');
gtag('config', 'UA-123456-1'); fbq('init', '987654321');
(function(c,l,a,r,i,t,y){})(window, document, "clarity", "script", "abc123xyz");</script></body></html>"""
    soup = BeautifulSoup(html, "lxml")
    t = q.tecnologia(soup, q.extraer_recursos(soup, "https://web.es/"))
    ficha = q.juntar_tecnologia([t], [q.analitica(html)])
    assert ficha["cms"] == ["WordPress 6.5.2"] and ficha["tema"] == ["astra"]
    assert ficha["plugins"] == [["contact-form-7", "5.9.3"], ["elementor", ""]], "6.5.2 es la de WordPress"
    assert dict(ficha["analitica"]) == {"Google Tag Manager": "GTM-AB12CD", "Universal Analytics (obsoleto)":
                                        "UA-123456-1", "Meta Pixel (Facebook)": "987654321",
                                        "Microsoft Clarity": "abc123xyz"}, ficha["analitica"]
    solo_ua = '<html><head><script>ga("create", "UA-1234-1")</script></head></html>'
    assert "Analítica: Universal Analytics obsoleto" in tipos_pagina(solo_ua)


class R:   # respuesta falsa para tiene_favicon
    def __init__(self, status, texto="", ctype="text/html"):
        self.status_code, self.text, self.content = status, texto, texto.encode()
        self.headers = {"Content-Type": ctype}


def test_favicon():
    con_link = lambda u: R(200, '<link rel="shortcut icon" href="/f.png">')
    assert q.tiene_favicon("https://web.es/", con_link)
    soft404 = lambda u: R(200, "<html>No existe</html>")
    assert not q.tiene_favicon("https://web.es/", soft404), "una página de error no es un icono"
    ico = lambda u: R(200, "<html></html>") if u.endswith("/") else R(200, "\x00\x00\x01", "image/x-icon")
    assert q.tiene_favicon("https://web.es/", ico)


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
                      "Enlace interno con redirección", "Favicon: la web no tiene"):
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


def servir(manejador):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), manejador)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class Falsa(http.server.BaseHTTPRequestHandler):
    """Web de prueba: `limite` respuestas 429 seguidas por dirección, o redirige a `destino`."""
    limite, destino = 0, ""
    vistas: dict = {}

    def log_message(self, *a):
        pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        n = self.vistas[self.path] = self.vistas.get(self.path, 0) + 1
        if self.destino:
            self.send_response(302)
            self.send_header("Location", self.destino + self.path)
            return self.end_headers()
        if self.path not in ("/", "/b"):
            self.send_response(404)
            return self.end_headers()
        self.send_response(429 if n <= self.limite else 200)
        if n <= self.limite:
            self.send_header("Retry-After", "1")
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if self.command == "GET":
            yo = f"http://127.0.0.1:{self.server.server_address[1]}"
            self.wfile.write(f'<html lang="es"><head><title>{self.path}</title><link rel="canonical" '
                             f'href="{yo}{self.path}"></head><body><h1>x</h1><a href="/b">b</a>'
                             '</body></html>'.encode())


def test_limite_de_peticiones():
    """Un 429 pasajero se espera y reintenta; si no afloja, es «dudoso», nunca «URL rota»."""
    for limite, analizadas in ((1, 2), (99, 0)):
        srv, raiz = servir(type("W", (Falsa,), {"limite": limite, "vistas": {}}))
        try:
            with tempfile.TemporaryDirectory() as d:
                if not analizadas:
                    s = q.SesionAmable()
                    r = s.get(raiz + "/")
                    assert r.status_code == 429 and s.limitadas == 1
                    fallo = q.recomprobar("SEO: página 404 devuelve 200", "", "", [raiz + "/b"])
                    assert not fallo["corregido"] and q.MOTIVO_LIMITE in fallo["motivos"], fallo
                    continue
                res = q.analizar(raiz + "/", delay=0, salida=Path(d), log=lambda m: None)
                assert res["n_paginas"] == analizadas, res["n_paginas"]
                assert not [f for f in res["fallos"] if f.tipo == "URL rota"], res["fallos"]
        finally:
            srv.shutdown()


def test_redireccion_a_otro_dominio():
    """Si la dirección escrita redirige a otro dominio, ese también es propio."""
    final, raiz_final = servir(type("F", (Falsa,), {"vistas": {}}))
    viejo, raiz_viejo = servir(type("V", (Falsa,), {"destino": raiz_final, "vistas": {}}))
    try:
        with tempfile.TemporaryDirectory() as d:
            res = q.analizar(raiz_viejo + "/", delay=0, salida=Path(d), log=lambda m: None)
        assert res["n_paginas"] == 2, res["n_paginas"]
        tipos = {f.tipo for f in res["fallos"] + res["avisos"]}
        assert "SEO: canonical a otro dominio" not in tipos, tipos
    finally:
        viejo.shutdown()
        final.shutdown()


def test_niveles_y_arreglos():
    """Todo tipo tiene su «cómo se arregla», el nivel lo decide el tipo y Cloudflare no cuenta."""
    fuente = Path(q.__file__).read_text(encoding="utf-8")
    prefijos = "SEO|Indexación|Seguridad|Accesibilidad|Móvil|Rendimiento|Legal|Formulario|Favicon|Redes|Analítica|Pie|Encabezados"
    sin = {t for t in re.findall(rf'"((?:{prefijos}): [^"{{]+)"', fuente) if t not in q.COMO_ARREGLAR}
    assert not sin, sin
    assert q.Fallo("p", "Encabezados: salto de nivel", "d").gravedad == "Aviso"
    assert q.Fallo("p", "URL rota", "d").gravedad == "Fallo"
    html = '<a href="/cdn-cgi/l/email-protection">correo</a>'
    assert not q.extraer_recursos(BeautifulSoup(html, "lxml"), "https://web.es/")


def test_al_dia():
    """Los análisis antiguos se ven con los niveles de ahora y sin los falsos fallos, sin mover índices."""
    import app_qa
    f = lambda tipo, detalle: {"gravedad": "Fallo", "tipo": tipo, "detalle": detalle, "usuario": "u"}
    d = app_qa.al_dia({"fallos": [f("URL rota", "enlace x -> HTTP 429"),
                                  f("URL rota", "enlace https://web.es/cdn-cgi/l/email-protection -> HTTP 404"),
                                  f("Encabezados: salto de nivel", "d"), f("URL rota", "enlace y -> HTTP 404"),
                                  {**f("SEO: canonical a otro dominio", "El canonical apunta a https://web.es/a"),
                                   "paginas": ["https://web.es/a"]},
                                  {**f("SEO: canonical a otro dominio", "El canonical apunta a https://pre.web.es/a"),
                                   "paginas": ["https://web.es/a"]}],
                       "recorrido": [{"fallo_id": 0}, {"fallo_id": 1}, {"fallo_id": 3, "detalle": "viejo"}]})
    assert [x["gravedad"] for x in d["fallos"]] == ["Dudoso", "Dudoso", "Aviso", "Fallo", "Dudoso", "Fallo"], d["fallos"]
    assert d["recorrido"] == [{"fallo_id": 3, "detalle": "enlace y -> HTTP 404"}] and d["fallos"][3]["arreglo"]


def test_ritmo_se_recupera_y_texto_visible():
    srv, raiz = servir(type("W", (Falsa,), {"vistas": {}}))
    try:
        s, host = q.SesionAmable(), raiz.split("//")[1]
        s._esperar_turno = lambda h: 0.0   # sin esperar de verdad
        s._intervalo[host] = 4.0
        for _ in range(30):
            s.get(raiz + "/")
        assert s._intervalo[host] == 3.0, s._intervalo
    finally:
        srv.shutdown()
    html = "<p>uno<!-- no --></p><script>no</script><noscript><b>no</b></noscript><template><i>no</i></template> dos"
    assert q.texto_visible(BeautifulSoup(html, "lxml")) == "uno dos"


if __name__ == "__main__":
    test_ritmo_se_recupera_y_texto_visible()
    test_al_dia()
    test_niveles_y_arreglos()
    test_limite_de_peticiones()
    test_redireccion_a_otro_dominio()
    test_pagina()
    test_formularios()
    test_tecnologia_y_analitica()
    test_favicon()
    test_sitio()
    test_sitemap_y_todas_las_paginas()
    print("OK: todas las comprobaciones funcionan")
