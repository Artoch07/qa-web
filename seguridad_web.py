# -*- coding: utf-8 -*-
"""
seguridad_web.py - Revisión de seguridad EXTERNA y PASIVA de una web.

Solo hace peticiones GET normales (como un navegador) a la portada y a unas pocas
rutas típicas; no prueba contraseñas, no inyecta nada, no ataca. Úsala en webs tuyas
o de clientes que te lo hayan pedido.

Qué mira:
  1. Cabeceras de seguridad, cookies, versiones que la web anuncia, certificado y
     archivos que nunca deberían ser públicos (.git, .env, copias de seguridad...).
  2. Cruza la tecnología detectada (WordPress, plugins, nginx, PHP...) con el catálogo
     de vulnerabilidades explotadas de CISA (KEV) y con las noticias recientes de
     ciberseguridad.

Es una revisión desde fuera: no puede decir que una web sea "segura", solo qué se ve mal.
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from qa_web import MOTIVO_LIMITE, SesionAmable

KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
NOTICIAS = ["https://feeds.feedburner.com/TheHackersNews"]
DIAS_KEV, DIAS_NOTICIAS, CACHE_SEG = 730, 45, 6 * 3600
NAVEGADOR = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"

ALTA, MEDIA, BAJA = "Alta", "Media", "Baja"

CABECERAS = [   # cabecera, qué pasa si falta, gravedad
    ("content-security-policy", "Sin Content-Security-Policy: si alguien logra meter un script en la web, el navegador no lo frena.", BAJA),
    ("strict-transport-security", "Sin HSTS: el navegador no obliga a usar https y se puede forzar una conexión sin cifrar.", MEDIA),
    ("x-content-type-options", "Sin X-Content-Type-Options: el navegador puede interpretar un archivo como otro tipo.", BAJA),
    ("referrer-policy", "Sin Referrer-Policy: se envían las direcciones internas a webs externas al pulsar un enlace.", BAJA),
]

# (ruta, texto que debe contener para que cuente: evita falsos positivos con webs que devuelven 200 a todo)
EXPUESTOS = [
    ("/.git/config", "[core]", "Repositorio .git público: se puede descargar el código fuente entero."),
    ("/.env", "=", "Archivo .env público: suele contener contraseñas y claves."),
    ("/wp-config.php.bak", "DB_PASSWORD", "Copia de wp-config.php pública: contiene la contraseña de la base de datos."),
    ("/wp-config.php~", "DB_PASSWORD", "Copia de wp-config.php pública: contiene la contraseña de la base de datos."),
    ("/backup.sql", "CREATE TABLE", "Volcado de la base de datos público."),
    ("/dump.sql", "CREATE TABLE", "Volcado de la base de datos público."),
    ("/phpinfo.php", "PHP Version", "phpinfo() público: enseña la configuración interna del servidor."),
    ("/.DS_Store", "Bud1", "Archivo .DS_Store público: lista las carpetas del servidor."),
    ("/server-status", "Apache Server Status", "Estado interno de Apache público."),
    ("/wp-content/debug.log", "PHP", "Registro de errores de WordPress público: puede incluir rutas y datos internos."),
]

# Librerías con versión visible en la ruta del script y la versión mínima segura
LIBRERIAS = [("jquery", (3, 5, 0), "jQuery {v} tiene vulnerabilidades XSS conocidas (CVE-2020-11022/11023): actualiza a 3.5.0 o superior."),
             ("bootstrap", (4, 3, 1), "Bootstrap {v} tiene vulnerabilidades XSS conocidas (CVE-2019-8331): actualiza a 4.3.1 o superior.")]

_CACHE: dict[str, tuple[float, object]] = {}


def hallazgo(titulo: str, detalle: str, gravedad: str, arreglo: str = "") -> dict:
    return {"titulo": titulo, "detalle": detalle, "gravedad": gravedad, "arreglo": arreglo}


def _descargar(url: str, parse):
    """GET con caché de 6 h (el catálogo KEV pesa 2 MB). None si no hay conexión."""
    t, v = _CACHE.get(url, (0, None))
    if v is not None and time.time() - t < CACHE_SEG:
        return v
    try:
        r = requests.get(url, timeout=25, headers={"User-Agent": NAVEGADOR})
        r.raise_for_status()
        v = parse(r)
    except (requests.RequestException, ValueError, ET.ParseError):
        return None
    _CACHE[url] = (time.time(), v)
    return v


def _version(txt: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", txt)[:3])


def revisar_web(url: str, verify: bool = True) -> tuple[list[dict], str]:
    """Cabeceras, cookies, archivos expuestos y librerías antiguas. Devuelve (hallazgos, Server + X-Powered-By)."""
    out: list[dict] = []
    p = urlparse(url)
    raiz = f"{p.scheme}://{p.netloc}"
    s = SesionAmable()
    s.headers["User-Agent"] = NAVEGADOR
    try:
        try:
            r = s.get(url, timeout=20, verify=verify)
        except requests.exceptions.SSLError:   # se anota y se sigue sin verificar para revisar el resto
            out.append(hallazgo("El certificado https no es válido", "Los navegadores avisan al visitante de que la conexión no es segura (certificado caducado, autofirmado o de otro dominio).",
                                ALTA, "Instala un certificado válido (p. ej. Let's Encrypt) para este dominio."))
            verify = False
            requests.packages.urllib3.disable_warnings()
            r = s.get(url, timeout=20, verify=False)
    except requests.RequestException as e:
        return [hallazgo("No se pudo abrir la web", str(e)[:200], MEDIA)], ""
    if r.status_code == 429:   # las cabeceras serían las de la página de bloqueo, no las de la web
        return [hallazgo("No se pudo revisar la seguridad", MOTIVO_LIMITE, MEDIA, "Vuelve a analizar dentro de un rato.")], ""
    p = urlparse(r.url)   # si redirige a otro dominio, los archivos y el certificado son los de allí
    raiz = f"{p.scheme}://{p.netloc}"
    h = {k.lower(): v for k, v in r.headers.items()}
    servidor = f"{h.get('server', '')} {h.get('x-powered-by', '')}"
    https = r.url.startswith("https://")

    for cab, texto, grav in CABECERAS:
        if cab == "strict-transport-security" and not https:
            continue
        if cab not in h:
            out.append(hallazgo(f"Falta la cabecera {cab}", texto, grav, f"Añade la cabecera {cab} en la configuración del servidor."))
    if "x-frame-options" not in h and "frame-ancestors" not in h.get("content-security-policy", ""):
        out.append(hallazgo("Falta protección contra clickjacking", "Otra web puede incrustar esta dentro de un marco y engañar al usuario para que pulse donde no quiere.",
                            BAJA, "Añade la cabecera X-Frame-Options: SAMEORIGIN."))

    for cab in ("server", "x-powered-by"):
        if re.search(r"\d+\.\d+", h.get(cab, "")):
            out.append(hallazgo(f"El servidor anuncia su versión ({h[cab]})", "Facilita a un atacante buscar fallos conocidos de esa versión exacta.",
                                BAJA, "Oculta la versión (ServerTokens Prod en Apache, server_tokens off en nginx, expose_php=Off en PHP)."))

    for c in r.raw.headers.getlist("Set-Cookie") if hasattr(r.raw.headers, "getlist") else []:
        nombre, bajo = c.split("=")[0], c.lower()
        sesion = re.search(r"sess|token|auth|login", nombre, re.I)
        if https and "secure" not in bajo:
            out.append(hallazgo(f"Cookie «{nombre}» sin Secure", "Puede viajar sin cifrar si el usuario entra por http.", MEDIA if sesion else BAJA))
        if sesion and "httponly" not in bajo:
            out.append(hallazgo(f"Cookie de sesión «{nombre}» sin HttpOnly", "Un script malicioso podría leerla y robar la sesión.", MEDIA))

    if https and verify:   # con certificado inválido ya se avisó arriba
        dias = dias_certificado(p.hostname, p.port or 443)
        if dias is not None and dias < 15:
            out.append(hallazgo("El certificado caduca pronto", f"Caduca en {dias} días.", MEDIA,
                                "Renueva el certificado (o activa la renovación automática)."))

    for ruta, firma, texto in EXPUESTOS:
        try:
            x = s.get(raiz + ruta, timeout=10, verify=verify, allow_redirects=False)
        except requests.RequestException:
            continue
        if x.status_code == 200 and firma in x.text[:20000] and "<html" not in x.text[:200].lower():
            out.append(hallazgo(f"Archivo expuesto: {ruta}", texto, ALTA, f"Bloquea el acceso a {ruta} en el servidor y borra el archivo."))

    if s.limitadas:
        out.append(hallazgo("Revisión de archivos expuestos incompleta", MOTIVO_LIMITE, BAJA))

    soup = BeautifulSoup(r.text, "lxml")
    for lib, minima, texto in LIBRERIAS:
        for sc in soup.find_all("script", src=True):
            m = re.search(rf"{lib}[-.@/]*(?:min[-.])?v?(\d+\.\d+(?:\.\d+)?)", sc["src"], re.I)
            if m and _version(m.group(1)) < minima:
                out.append(hallazgo(f"Librería antigua: {lib} {m.group(1)}", texto.format(v=m.group(1)), MEDIA))
                break
    return out, servidor


def dias_certificado(host: str, puerto: int) -> int | None:
    """Días que le quedan al certificado. None si no se pudo leer."""
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, puerto), timeout=8) as sk, ctx.wrap_socket(sk, server_hostname=host) as t:
            cad = ssl.cert_time_to_seconds(t.getpeercert()["notAfter"])
    except (OSError, ValueError, KeyError):
        return None
    return int((cad - time.time()) // 86400)


def palabras_clave(tecnologia: dict, cabeceras_server: str = "") -> dict[str, str]:
    """Nombre en minúsculas a buscar en las noticias y en KEV -> cómo se la enseñamos al usuario."""
    kw: dict[str, str] = {}
    for c in tecnologia.get("cms", []):
        nombre = re.sub(r"\s*[\d.]+$", "", c).strip()
        if nombre:
            kw[nombre.lower()] = c
    for nombre, version in tecnologia.get("plugins", []):
        kw[nombre.replace("-", " ").lower()] = f"Plugin {nombre}" + (f" {version}" if version else "")
    for srv in re.findall(r"(nginx|apache|php|iis|litespeed|openssl)", cabeceras_server.lower()):
        kw[srv] = srv
    return {k: v for k, v in kw.items() if len(k) >= 4}


def _kev() -> list[dict]:
    corte = (datetime.now(timezone.utc) - timedelta(days=DIAS_KEV)).strftime("%Y-%m-%d")
    v = _descargar(KEV_URL, lambda r: r.json()["vulnerabilities"])
    return [x for x in v or [] if x.get("dateAdded", "") >= corte]


def _noticias() -> list[dict]:
    items = []
    corte = datetime.now(timezone.utc) - timedelta(days=DIAS_NOTICIAS)
    for feed in NOTICIAS:
        def leer(r):
            return [{"titulo": i.findtext("title") or "", "enlace": i.findtext("link") or "",
                     "fecha": i.findtext("pubDate") or "", "resumen": re.sub(r"<[^>]+>", " ", i.findtext("description") or "")}
                    for i in ET.fromstring(r.content).iter("item")]
        for n in _descargar(feed, leer) or []:
            try:
                f = datetime.strptime(n["fecha"][:25].strip(), "%a, %d %b %Y %H:%M:%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if f >= corte:
                items.append({**n, "fecha": f.strftime("%Y-%m-%d")})
    return items


def _contiene(texto: str, palabra: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(palabra)}(?![a-z0-9])", texto.lower()) is not None


def cruzar(kw: dict[str, str], kev: list[dict], noticias: list[dict]) -> tuple[list[dict], list[dict]]:
    """(vulnerabilidades explotadas, noticias) que mencionan alguna tecnología de la web."""
    vulns, news = [], []
    for k, nombre in kw.items():
        hits = [x for x in kev if _contiene(f"{x.get('product', '')} {x.get('vendorProject', '')} {x.get('vulnerabilityName', '')}", k)]
        if hits:
            hits.sort(key=lambda x: x["dateAdded"], reverse=True)
            vulns.append({"tecnologia": nombre, "total": len(hits),
                          "cves": [{"id": x["cveID"], "nombre": x["vulnerabilityName"], "fecha": x["dateAdded"]} for x in hits[:4]]})
    visto = set()
    for n in noticias:
        for k, nombre in kw.items():
            if n["enlace"] not in visto and _contiene(n["titulo"], k):
                visto.add(n["enlace"])
                news.append({"tecnologia": nombre, "titulo": n["titulo"], "enlace": n["enlace"], "fecha": n["fecha"]})
    return vulns, sorted(news, key=lambda n: n["fecha"], reverse=True)[:8]


def veredicto(hallazgos: list[dict], vulns: list[dict]) -> tuple[str, str]:
    """(nivel, frase). Es una estimación desde fuera: nunca garantiza que no haya fallos."""
    if any(h["gravedad"] == ALTA for h in hallazgos):
        return ALTA, "Hay problemas graves a la vista: conviene arreglarlos cuanto antes."
    if any(h["gravedad"] == MEDIA for h in hallazgos) or vulns:
        return MEDIA, "No se ve nada crítico, pero hay puntos débiles o tecnología con vulnerabilidades explotadas recientemente."
    return BAJA, "Desde fuera no se ve nada grave. Eso no garantiza que la web sea segura."


def revisar(url: str, tecnologia: dict, inseguro: bool = False, log=print) -> dict:
    """Revisión completa. Nunca lanza: si falla la red, lo cuenta en `avisos`."""
    log("Revisando seguridad (cabeceras, cookies, archivos expuestos, certificado)...")
    hallazgos, servidor = revisar_web(url, not inseguro)
    avisos = []
    log("Consultando vulnerabilidades explotadas (CISA) y noticias de ciberseguridad...")
    kev, noticias = _kev(), _noticias()
    if not kev:
        avisos.append("No se pudo descargar el catálogo de vulnerabilidades de CISA (¿sin internet?).")
    if not noticias:
        avisos.append("No se pudieron descargar las noticias de ciberseguridad.")
    kw = palabras_clave(tecnologia, servidor)
    vulns, news = cruzar(kw, kev, noticias)
    nivel, frase = veredicto(hallazgos, vulns)
    return {"nivel": nivel, "veredicto": frase, "hallazgos": hallazgos, "vulnerabilidades": vulns,
            "noticias": news, "tecnologias": sorted(kw.values()), "avisos": avisos,
            "fecha": time.strftime("%Y-%m-%d %H:%M")}


if __name__ == "__main__":
    import sys
    print(json.dumps(revisar(sys.argv[1], {"cms": [], "plugins": []}), ensure_ascii=False, indent=1))
