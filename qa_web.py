#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qa_web.py - Revisión de calidad (QA) de una web completa.

Dada una URL, rastrea las páginas internas y comprueba:
  1. Texto de relleno "lorem ipsum" (texto visible, <title>, meta description
     y atributos alt/title de las imágenes).
  2. URLs rotas: enlaces <a>, imágenes, CSS, JS e iframes (internos y externos).
  3. Jerarquía de encabezados h1..h6: falta de h1, h1 duplicado, saltos de
     nivel (h2 -> h4) y encabezados vacíos.
  4. Errores del servidor visibles (base de datos caída, errores/avisos de PHP).
  5. Fallos graves: noindex, robots.txt que bloquea todo, canonical a otro dominio,
     contenido mixto, http sin redirección a https, enlaces a entornos de pruebas,
     tel:/mailto: mal formados, contenido de ejemplo o shortcodes sin procesar,
     falta de aviso legal / privacidad / cookies, falta de <title>.
  6. Avisos (a tener en cuenta): meta description, títulos y descripciones
     duplicados, sitemap, 404 que devuelve 200, imágenes sin alt, enlaces sin
     texto, lang, viewport, páginas lentas, imágenes de más de 1 MB, enlaces
     internos con redirección y año de copyright desactualizado.

Genera en la carpeta de salida:
  informe.md   informe legible, agrupado por tipo de fallo
  fallos.csv   una fila por fallo (pagina, tipo, detalle) para pasar a un cliente

Uso:
    python qa_web.py https://ejemplo.es/ --inseguro
    python qa_web.py https://ejemplo.es/ --max-paginas 50 --delay 0.5   (sin --max-paginas: todas)
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urljoin, urldefrag, urlparse

import requests
from bs4 import BeautifulSoup

NAVEGADOR = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 QA-Web"
)

RE_LOREM = re.compile(
    r"lorem\s+ipsum|dolor\s+sit\s+amet|consectetur\s+adipiscing|"
    r"adipiscing\s+elit|sed\s+do\s+eiusmod|\bipsum\s+dolor\b",
    re.IGNORECASE,
)

# Mensajes que muestra la web cuando el servidor falla (WordPress/PHP): la página
# "carga", pero el usuario solo ve el error.
RE_ERROR_SERVIDOR = re.compile(
    r"Error establishing a database connection|Error al establecer una conexión con la base de datos|"
    r"There has been a critical error on this website|Ha habido un error crítico en esta web|"
    r"Briefly unavailable for scheduled maintenance|"
    r"(?:Fatal|Parse) error:\s|Uncaught (?:Error|Exception)|"
    r"\b(?:Warning|Notice|Deprecated): .{1,300}? on line \d+|"
    r"502 Bad Gateway|503 Service (?:Temporarily )?Unavailable|504 Gateway Time-?out",
    re.IGNORECASE,
)
TIPO_ERROR_SERVIDOR = "Error del servidor en la página"

# Extensiones que no son páginas HTML: no se rastrean, solo se comprueban
EXT_NO_HTML = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".svg", ".ico", ".bmp",
    ".pdf", ".zip", ".rar", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".mp3", ".mp4", ".avi", ".mov", ".css", ".js", ".json", ".xml", ".woff",
    ".woff2", ".ttf", ".eot", ".txt",
}

ESQUEMAS_IGNORADOS = ("mailto:", "tel:", "javascript:", "data:", "sms:", "whatsapp:")

# Estados que suelen significar "el sitio bloquea bots", no "enlace roto"
ESTADOS_DUDOSOS = {400, 401, 403, 405, 429, 999}


@dataclass
class Fallo:
    pagina: str
    tipo: str
    detalle: str
    paginas: list[str] = field(default_factory=list)  # si el fallo se repite en varias
    usuario: str = ""   # qué ve o nota el usuario al navegar
    raw: str = ""       # href/src tal cual en el HTML de `pagina` (para localizarlo en el recorrido)
    gravedad: str = "Fallo"   # "Fallo" (urgente) o "Aviso" (mejora)

    def __post_init__(self):   # la gravedad la decide el tipo, se cree el fallo como se cree
        self.gravedad = GRAVEDAD_TIPO.get(self.tipo, self.gravedad)


@dataclass
class Recurso:
    url: str
    origen: str   # página donde se encontró
    tag: str      # a, img, link, script
    raw: str = "" # href/src tal como está escrito en el HTML
    texto: str = ""   # texto visible del enlace / alt de la imagen
    zona: str = ""    # menú, pie de página o contenido


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def normalizar(url: str) -> str:
    """Quita el #fragmento y unifica la barra final de la raíz."""
    url, _ = urldefrag(url.strip())
    return url


def clave_url(url: str) -> str:
    """Clave para detectar duplicados: /x y /x/ son la misma página."""
    u = normalizar(url)
    return u if urlparse(u).path in ("", "/") else u.rstrip("/")


def host_base(url: str) -> str:
    h = urlparse(url).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def es_interna(url: str, base: set[str]) -> bool:
    """`base`: los dominios propios (el escrito y, si redirige, el de destino)."""
    return host_base(url) in base


def dominios(inicio: str, sesion: requests.Session, verify: bool, timeout: float) -> tuple[set[str], str]:
    """(dominios propios, dirección de inicio tras las redirecciones)."""
    try:
        r = sesion.get(inicio, timeout=timeout, verify=verify)
    except requests.exceptions.RequestException:
        return {host_base(inicio)}, inicio
    return {host_base(inicio), host_base(r.url)}, r.url


# ---------------------------------------------------------------------------
# Peticiones sin saturar la web
# ---------------------------------------------------------------------------

MOTIVO_LIMITE = "La web limitó las peticiones (HTTP 429): no se ha podido comprobar"
TIPO_SIN_ANALIZAR = "Página sin analizar: la web limitó las peticiones"
REINTENTOS_LIMITE = 3
ESPERA_MAXIMA = 60.0


def _limitada(r: requests.Response) -> bool:
    return r.status_code in (429, 503, 508)   # 503 y 508: hosting compartido saturado


def _espera(r: requests.Response, intento: int) -> float:
    """Segundos que pide la web (Retry-After, en segundos o fecha); si no dice, 5, 10, 20."""
    v = r.headers.get("Retry-After", "").strip()
    try:
        s = float(v) if v.isdigit() else parsedate_to_datetime(v).timestamp() - time.time()
    except (TypeError, ValueError):
        s = 5.0 * 2 ** intento
    return min(max(s, 1.0), ESPERA_MAXIMA)


class SesionAmable(requests.Session):
    """Sesión que respeta el límite de peticiones: si la web responde 429, espera, reintenta
    y sigue más despacio con ese dominio. Vale para varios hilos a la vez."""

    def __init__(self, avisar=lambda m: None):
        super().__init__()
        self.headers["User-Agent"] = NAVEGADOR
        self.avisar = avisar
        self.limitadas = 0          # respuestas que se quedaron en 429 tras insistir
        self._candado = threading.Lock()
        self._intervalo: dict[str, float] = {}   # segundos entre peticiones a cada dominio
        self._turno: dict[str, float] = {}       # cuándo puede salir la siguiente
        self._frenado: dict[str, float] = {}     # cuándo se bajó el ritmo por última vez
        self._rendidas: dict[str, int] = {}      # seguidas sin conseguir respuesta
        self._bien: dict[str, int] = {}          # seguidas sin 429, para volver a acelerar

    def _esperar_turno(self, host: str) -> float:
        while True:
            with self._candado:
                ahora = time.monotonic()
                falta = self._turno.get(host, 0.0) - ahora
                if falta <= 0:
                    self._turno[host] = ahora + self._intervalo.get(host, 0.0)
                    return ahora
            time.sleep(falta)

    def send(self, peticion, **kw):   # send y no request: así también cubre las redirecciones
        host = urlparse(peticion.url).netloc
        intento = 0
        while True:
            salida = self._esperar_turno(host)
            r = super().send(peticion, **kw)
            if r.request is not peticion:   # redirigida: ese salto ya pasó por aquí
                return r
            if not _limitada(r):
                self._rendidas[host] = 0
                with self._candado:   # tras 30 seguidas sin queja se acelera un poco, sin bajar de 1 s
                    self._bien[host] = self._bien.get(host, 0) + 1
                    if self._bien[host] >= 30 and self._intervalo.get(host, 0.0) > 1.0:
                        self._intervalo[host] = max(self._intervalo[host] * 0.75, 1.0)
                        self._bien[host] = 0
                return r
            self._bien[host] = 0
            espera = _espera(r, intento)
            with self._candado:
                # varios hilos reciben el 429 a la vez: el ritmo solo se baja una vez por tanda
                if salida >= self._frenado.get(host, 0.0):
                    if host not in self._intervalo:
                        self.avisar(f"  {host} limita las peticiones: espero y sigo más despacio "
                                    "(el análisis tardará más)")
                    self._intervalo[host] = min(max(self._intervalo.get(host, 0.0) * 2, 1.0), 5.0)
                    self._frenado[host] = time.monotonic()
            # si la web no afloja, se deja de insistir para no tardar horas
            if intento >= REINTENTOS_LIMITE or self._rendidas.get(host, 0) >= 3:
                self._rendidas[host] = self._rendidas.get(host, 0) + 1
                self.limitadas += 1
                return r
            with self._candado:
                self._turno[host] = max(self._turno.get(host, 0.0), time.monotonic() + espera)
            r.close()
            intento += 1


def tiene_ext_no_html(url: str) -> bool:
    ruta = urlparse(url).path.lower()
    return any(ruta.endswith(e) for e in EXT_NO_HTML)


# ---------------------------------------------------------------------------
# Análisis de una página
# ---------------------------------------------------------------------------

def texto_visible(soup: BeautifulSoup) -> str:
    # sin copiar ni reinterpretar la página: soup.strings ya deja fuera script, style, template y comentarios
    ocultas = {id(s) for n in soup("noscript") for s in n.strings}
    return re.sub(r"\s+", " ", " ".join(s for s in soup.strings if id(s) not in ocultas)).strip()


def buscar_lorem(soup: BeautifulSoup) -> list[str]:
    """Devuelve fragmentos de contexto donde aparece lorem ipsum."""
    fuentes: list[tuple[str, str]] = [("texto", texto_visible(soup))]
    if soup.title and soup.title.string:
        fuentes.append(("<title>", soup.title.string))
    meta = soup.find("meta", attrs={"name": "description"})
    if meta and meta.get("content"):
        fuentes.append(("meta description", meta["content"]))
    for img in soup.find_all("img"):
        for attr in ("alt", "title"):
            if img.get(attr):
                fuentes.append((f"img {attr}", img[attr]))

    hallazgos = []
    for donde, txt in fuentes:
        m = RE_LOREM.search(txt)
        if m:
            ini = max(0, m.start() - 40)
            fin = min(len(txt), m.end() + 60)
            hallazgos.append(f"[{donde}] ...{txt[ini:fin].strip()}...")
    return hallazgos


def buscar_error_servidor(texto: str) -> str:
    """Devuelve el mensaje de error del servidor que aparece en el texto, o ''."""
    m = RE_ERROR_SERVIDOR.search(texto)
    return m.group(0).strip() if m else ""


def revisar_encabezados(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Devuelve lista de (tipo, detalle) con los problemas de jerarquía."""
    problemas: list[tuple[str, str]] = []
    encabezados = soup.find_all(re.compile(r"^h[1-6]$"))
    niveles = [(int(h.name[1]), re.sub(r"\s+", " ", h.get_text(" ")).strip())
               for h in encabezados]

    h1s = [t for n, t in niveles if n == 1]
    if not h1s:
        problemas.append(("Encabezados: falta h1", "La página no tiene ningún h1"))
    elif len(h1s) > 1:
        lista = " | ".join(f'"{t[:40]}"' for t in h1s)
        problemas.append(("Encabezados: h1 duplicado",
                          f"Hay {len(h1s)} h1: {lista}"))

    previo = 0
    for nivel, texto in niveles:
        if not texto:
            problemas.append(("Encabezados: vacío", f"h{nivel} sin texto"))
        if previo and nivel > previo + 1:
            problemas.append((
                "Encabezados: salto de nivel",
                f'De h{previo} a h{nivel} en "{texto[:50]}"',
            ))
        previo = nivel
    return problemas


def texto_elemento(el) -> str:
    if el is None:
        return ""
    t = re.sub(r"\s+", " ", el.get_text(" ")).strip()
    if not t:
        img = el.find("img", alt=True)
        t = (img.get("alt") if img else "") or el.get("aria-label") or el.get("title") or el.get("alt") or ""
    return t.strip()[:70]


def zona_elemento(el) -> str:
    """Dónde está en la página: menú/cabecera, pie de página o contenido."""
    if el is None:
        return "el contenido de la página"
    for p in [el, *el.parents]:
        if not getattr(p, "name", None):
            continue
        marcas = " ".join([p.name, p.get("id") or "", " ".join(p.get("class") or [])]).lower()
        if p.name == "footer" or "footer" in marcas:
            return "el pie de página"
        if p.name in ("header", "nav") or re.search(r"\b(header|menu|navbar|nav)\b", marcas):
            return "el menú o cabecera"
    return "el contenido de la página"


def extraer_recursos(soup: BeautifulSoup, url_pagina: str) -> list[Recurso]:
    recursos: list[Recurso] = []

    def anadir(valor: str | None, tag: str, el=None):
        if not valor:
            return
        valor = valor.strip()
        if not valor or valor.startswith("#") or valor.lower().startswith(ESQUEMAS_IGNORADOS):
            return
        absoluta = normalizar(urljoin(url_pagina, valor))
        if "/cdn-cgi/" in urlparse(absoluta).path:   # Cloudflare (p. ej. correo oculto): da 404 a un programa
            return
        if absoluta.startswith(("http://", "https://")):
            recursos.append(Recurso(absoluta, url_pagina, tag, valor,
                                    texto_elemento(el), zona_elemento(el)))

    for a in soup.find_all("a", href=True):
        anadir(a["href"], "a", a)
    for img in soup.find_all("img"):
        anadir(img.get("src") or img.get("data-src") or img.get("data-lazy-src"), "img", img)
    for link in soup.find_all("link", href=True):
        if any(r in (link.get("rel") or []) for r in ("stylesheet", "icon", "shortcut")):
            anadir(link["href"], "link", link)
    for s in soup.find_all("script", src=True):
        anadir(s["src"], "script", s)
    for f in soup.find_all("iframe"):
        anadir(f.get("src") or f.get("data-src"), "iframe", f)
    return recursos


# ---------------------------------------------------------------------------
# Comprobaciones adicionales (SEO, indexación, accesibilidad, seguridad, legal...)
# ---------------------------------------------------------------------------

AVISO = "Aviso"   # gravedad de lo "a tener en cuenta"; el resto son fallos graves

# Contenido de ejemplo de plantillas/WordPress y shortcodes que no se han procesado
RE_RELLENO = re.compile(
    r"\[(?:contact-form-7|vc_|et_pb_|elementor-template|gravityform|wpforms|caldera_form|"
    r"rev_slider|ninja_form|fusion_|av_)[^\]]{0,80}\]|"
    r"Hello world!|¡Hola,? mundo!|\bSample Page\b|Página de ejemplo|Just another WordPress site|"
    r"Otro sitio realizado con WordPress|Texto de ejemplo|Your text here|Escribe aquí tu texto|"
    r"Add your text|Insert (?:your )?text here|Click here to edit|Haz clic para editar",
    re.IGNORECASE,
)
RE_COPYRIGHT = re.compile(r"(?:©|\(c\)|copyright)\s*(?:\d{4}\s*[-–]\s*)?((?:19|20)\d{2})", re.I)
RE_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
LEGALES = {  # página obligatoria (LSSI/RGPD) -> patrón en el texto o la URL de algún enlace
    "aviso legal": r"aviso[\s_-]*legal|legal[\s_-]*notice|nota[\s_-]*legal",
    "política de privacidad": r"privacidad|privacy|protecci[oó]n[\s_-]*de[\s_-]*datos",
    "política de cookies": r"cookie",
}
# Analítica: nombre -> patrón; el grupo 1 (si lo hay) es el identificador de la cuenta.
# Se busca en el HTML tal cual llega: lo que se inyecta después con JavaScript no se ve.
ANALITICA = {
    "Google Tag Manager": r"googletagmanager\.com/gtm\.js\?id=(GTM-[A-Z0-9]+)|['\"](GTM-[A-Z0-9]{4,})['\"]",
    "Google Analytics 4": r"googletagmanager\.com/gtag/js\?id=(G-[A-Z0-9]+)|"
                          r"gtag\(\s*['\"]config['\"]\s*,\s*['\"](G-[A-Z0-9]+)",
    "Universal Analytics (obsoleto)": r"['\"](UA-\d{4,10}-\d{1,4})['\"]",
    "Google Ads": r"['\"](AW-\d{6,})['\"]",
    "Meta Pixel (Facebook)": r"fbq\(\s*['\"]init['\"]\s*,\s*['\"](\d+)|connect\.facebook\.net/[\w_]+/fbevents\.js",
    "Microsoft Clarity": r"clarity\.ms/tag/([a-z0-9]{6,})|['\"]clarity['\"]\s*,\s*['\"]script['\"]\s*,\s*['\"]([a-z0-9]{6,})",
    "Hotjar": r"hjid\s*:\s*(\d+)|static\.hotjar\.com",
    "LinkedIn Insight": r"_linkedin_partner_id\s*=\s*['\"]?(\d+)|snap\.licdn\.com",
    "TikTok Pixel": r"analytics\.tiktok\.com",
    "Matomo": r"matomo\.js|piwik\.js",
}
RE_ANALITICA = {n: re.compile(p) for n, p in ANALITICA.items()}
RE_CAPTCHA = re.compile(r"g-recaptcha|grecaptcha|recaptcha/api|hcaptcha|cf-turnstile|challenges\.cloudflare\.com",
                        re.I)
# Campos trampa (honeypot) de los plugins de formularios: invisibles para las personas
RE_HONEYPOT = re.compile(r"honeypot|hp[_-]|[_-]hp\b|ak_hp|wpforms\[hp\]|nf-field-hp|address_2_hp", re.I)
RE_DATOS_PERSONALES = re.compile(r"e-?mail|correo|tel[eé]fono|\btel\b|phone|m[oó]vil|nombre|\bname\b|apellido",
                                 re.I)
RE_PRIVACIDAD = re.compile(r"privacidad|privacy|protecci[oó]n de datos|datos personales|rgpd|gdpr", re.I)
SEGUNDOS_LENTA = 3.0
BYTES_IMAGEN_PESADA = 1024 * 1024

USUARIO_TIPO = {
    "SEO: falta <title>": "La pestaña del navegador y el resultado de Google salen sin título (o con la URL).",
    "SEO: falta meta description": "Google se inventa el texto bajo el título en los resultados de búsqueda.",
    "SEO: título duplicado": "Varias páginas salen en Google con el mismo título: compiten entre sí y no se distinguen.",
    "SEO: descripción duplicada": "Varias páginas tienen el mismo texto en Google: el usuario no sabe cuál elegir.",
    "SEO: canonical a otro dominio": "Google puede ignorar esta página y mandar las visitas al otro dominio "
                                     "(típico de webs copiadas desde el entorno de pruebas).",
    "SEO: no hay sitemap.xml": "No se nota al navegar; Google tarda más en descubrir todas las páginas.",
    "SEO: URL del sitemap con error": "El sitemap le dice a Google que indexe una página que no existe o da error.",
    "SEO: página 404 devuelve 200": "Las direcciones que no existen no dan error 404: Google indexa páginas vacías.",
    "Indexación: página con noindex": "La página no saldrá en Google. Grave si la web ya está publicada "
                                      "(se suele olvidar al pasar de pruebas a producción).",
    "Indexación: robots.txt bloquea toda la web": "Google no puede rastrear la web: no saldrá en los buscadores.",
    "Seguridad: contenido mixto (http en https)": "El navegador bloquea esos recursos (imágenes, scripts o "
                                                  "estilos que no salen) y puede quitar el candado.",
    "Seguridad: http no redirige a https": "Quien entre escribiendo la dirección sin https ve la web como "
                                           "«No segura» en el navegador.",
    "Seguridad: la web no usa https": "El navegador marca la web como «No segura».",
    "Enlace a entorno de pruebas": "Al hacer clic, el usuario va a una web de pruebas/desarrollo o a una "
                                   "dirección que solo existe en el ordenador del desarrollador.",
    "Enlace tel:/mailto: mal formado": "Al pulsar el teléfono o el correo no se abre la llamada o el email "
                                       "correctamente.",
    "Contenido de ejemplo o sin procesar": "Se ve texto de plantilla o un código entre corchetes (shortcode) "
                                           "en lugar del contenido real, p. ej. un formulario que no aparece.",
    "Legal: falta página obligatoria": "No se encuentra el enlace a una página legal obligatoria en España "
                                       "(LSSI/RGPD): riesgo de sanción.",
    "Accesibilidad: imágenes sin alt": "Los lectores de pantalla no pueden describir esas imágenes; también "
                                       "empeora el SEO de imágenes.",
    "Accesibilidad: enlaces sin texto": "Los lectores de pantalla anuncian «enlace» sin decir a dónde lleva "
                                        "(típico de iconos de redes sociales).",
    "Accesibilidad: falta idioma (lang)": "Los lectores de pantalla pueden leer el texto con la pronunciación "
                                          "de otro idioma.",
    "Móvil: falta meta viewport": "En el móvil la página se ve como en un ordenador, en miniatura.",
    "Rendimiento: página lenta": "La página tarda en empezar a cargar: parte de los usuarios se va antes.",
    "Rendimiento: imagen muy pesada": "La imagen tarda en cargar, sobre todo en el móvil, y gasta datos.",
    "Enlace interno con redirección": "Funciona, pero pasa por una redirección: más lento y peor para el SEO.",
    "Pie: año de copyright desactualizado": "Se ve un año antiguo (o futuro) en el pie: da imagen de web abandonada.",
    "Favicon: la web no tiene": "La pestaña del navegador y los favoritos salen con un icono genérico en "
                                "vez del logo.",
    "Redes: faltan metadatos Open Graph": "Al compartir la página en WhatsApp, LinkedIn o Facebook sale sin "
                                          "imagen o con un título y texto que elige la red social.",
    "Analítica: página sin medición": "No se nota al navegar, pero las visitas a esta página no se miden: "
                                      "no habrá datos de ella en Analytics.",
    "Analítica: Universal Analytics obsoleto": "Ese código de Google dejó de medir en 2023: si es la única "
                                               "analítica, la web no está midiendo nada.",
    "Formulario: sin aceptación de privacidad": "El formulario pide datos personales sin casilla ni texto de "
                                                "privacidad: obligatorio por el RGPD.",
    "Formulario: envía a un sitio incorrecto": "Al enviar, los datos van a una web de pruebas o sin cifrar "
                                               "(http): se pierden o el navegador avisa de que no es seguro.",
    "Formulario: sin antispam visible": "No se ve captcha ni campo trampa: puede llegar spam. Puede que lo "
                                        "filtre el servidor (p. ej. Akismet), que desde fuera no se ve.",
    "Accesibilidad: campos de formulario sin etiqueta": "Los lectores de pantalla no dicen qué hay que escribir "
                                                        "en esos campos.",
    "Formulario: el envío falla": "El usuario rellena el formulario y no llega: el contacto se pierde.",
    "Formulario: no se pudo probar el envío": "No se ha podido enviar solo: pruébalo a mano.",
}
GRAVEDAD_TIPO = {t: AVISO for t in (
    "SEO: falta meta description", "SEO: título duplicado", "SEO: descripción duplicada",
    "SEO: no hay sitemap.xml", "SEO: página 404 devuelve 200", "Accesibilidad: imágenes sin alt",
    "Accesibilidad: enlaces sin texto", "Accesibilidad: falta idioma (lang)",
    "Móvil: falta meta viewport", "Rendimiento: página lenta", "Rendimiento: imagen muy pesada",
    "Enlace interno con redirección", "Pie: año de copyright desactualizado",
    "Favicon: la web no tiene", "Redes: faltan metadatos Open Graph", "Analítica: página sin medición",
    "Analítica: Universal Analytics obsoleto", "Formulario: sin antispam visible",
    "Accesibilidad: campos de formulario sin etiqueta",
    "Encabezados: falta h1", "Encabezados: h1 duplicado", "Encabezados: salto de nivel",
    "Encabezados: vacío", "SEO: falta <title>",
    "SEO: URL del sitemap con error")}

COMO_ARREGLAR = {
    TIPO_ERROR_SERVIDOR: "Mira el registro de errores del servidor o avisa al hosting; en WordPress, desactiva el último plugin o tema cambiado.",
    "URL rota": "Cambia o quita el enlace o archivo. Si la página se ha movido, redirige la dirección antigua a la nueva (301).",
    "URL dudosa": "Ábrelo en el navegador: si carga bien, no hay que hacer nada (la web rechaza a los programas).",
    TIPO_SIN_ANALIZAR: "Vuelve a analizar la web dentro de un rato.",
    "Lorem ipsum": "Sustituye el texto de relleno por el definitivo, o borra el bloque.",
    "Contenido de ejemplo o sin procesar": "Borra el contenido de ejemplo; si es un shortcode, activa su plugin o quítalo.",
    "Encabezados: falta h1": "Pon un único título principal (h1) en la página.",
    "Encabezados: h1 duplicado": "Deja un solo h1 y convierte los demás en h2.",
    "Encabezados: salto de nivel": "Usa los niveles en orden (h1, h2, h3); el tamaño se ajusta con estilos, no cambiando de nivel.",
    "Encabezados: vacío": "Escribe el título o elimina la etiqueta vacía.",
    "SEO: falta <title>": "Pon un título a la página (campo «Título SEO» en WordPress).",
    "SEO: falta meta description": "Escribe una descripción de unas 150 letras para la página (con Yoast o Rank Math en WordPress).",
    "SEO: título duplicado": "Da a cada página un título propio que diga de qué va.",
    "SEO: descripción duplicada": "Escribe una descripción distinta para cada página.",
    "SEO: canonical a otro dominio": "Cambia la etiqueta canonical para que apunte a la dirección de la propia página.",
    "SEO: no hay sitemap.xml": "Genera el sitemap (Yoast o Rank Math lo hacen solos) y decláralo en robots.txt.",
    "SEO: URL del sitemap con error": "Quita esa dirección del sitemap o recupera la página.",
    "SEO: página 404 devuelve 200": "Configura el servidor para que las direcciones inexistentes respondan 404.",
    "Indexación: página con noindex": "Si la página debe salir en Google, quita «noindex» (en WordPress: Ajustes > Lectura y el plugin SEO).",
    "Indexación: robots.txt bloquea toda la web": "Quita «Disallow: /» de robots.txt (en WordPress, desmarca «Disuadir a los motores de búsqueda»).",
    "Seguridad: contenido mixto (http en https)": "Cambia esas direcciones de http:// a https://.",
    "Seguridad: http no redirige a https": "Activa la redirección de http a https en el hosting o el servidor.",
    "Seguridad: la web no usa https": "Instala un certificado (Let's Encrypt es gratis) y redirige todo a https.",
    "Enlace a entorno de pruebas": "Cambia el enlace a la dirección real de la web.",
    "Enlace tel:/mailto: mal formado": "Escríbelo como tel:+34XXXXXXXXX o mailto:correo@dominio.es, sin espacios ni texto de más.",
    "Legal: falta página obligatoria": "Crea la página y enlázala en el pie de todas las páginas.",
    "Accesibilidad: imágenes sin alt": "Rellena el texto alternativo de cada imagen (vacío si es solo decorativa).",
    "Accesibilidad: enlaces sin texto": "Pon texto en el enlace o un aria-label que diga adónde lleva.",
    "Accesibilidad: falta idioma (lang)": "Añade el idioma a la etiqueta <html>, por ejemplo lang=\"es\".",
    "Accesibilidad: campos de formulario sin etiqueta": "Añade una etiqueta (label) a cada campo del formulario.",
    "Móvil: falta meta viewport": "Añade <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">.",
    "Rendimiento: página lenta": "Activa la caché, reduce el peso de las imágenes y quita plugins que no se usen.",
    "Rendimiento: imagen muy pesada": "Redimensiona la imagen a como se ve y guárdala en WebP o JPEG comprimido.",
    "Enlace interno con redirección": "Enlaza directamente a la dirección final.",
    "Pie: año de copyright desactualizado": "Actualiza el año del pie, o haz que se ponga solo.",
    "Favicon: la web no tiene": "Sube un icono del sitio (en WordPress: Apariencia > Personalizar > Identidad del sitio).",
    "Redes: faltan metadatos Open Graph": "Activa las etiquetas para redes sociales en el plugin SEO y elige una imagen.",
    "Analítica: página sin medición": "Instala la etiqueta de Analytics o Tag Manager en todas las páginas.",
    "Analítica: Universal Analytics obsoleto": "Sustituye el código UA- por una propiedad de Google Analytics 4.",
    "Formulario: sin aceptación de privacidad": "Añade una casilla obligatoria que enlace a la política de privacidad.",
    "Formulario: envía a un sitio incorrecto": "Cambia el destino (action) del formulario a la web real, con https.",
    "Formulario: sin antispam visible": "Si llega spam, añade un captcha o un campo trampa.",
    "Formulario: el envío falla": "Revisa la configuración de correo del formulario (SMTP, destinatario) y su plugin.",
    "Formulario: no se pudo probar el envío": "Envíalo tú a mano y comprueba que llega el correo.",
}
TIPOS_ENVIO = {"Formulario: el envío falla", "Formulario: no se pudo probar el envío"}


def nuevo_fallo(pagina: str, tipo: str, detalle: str, paginas=None, raw: str = "") -> Fallo:
    return Fallo(pagina, tipo, detalle, paginas or [], USUARIO_TIPO.get(tipo, ""), raw,
                 GRAVEDAD_TIPO.get(tipo, "Fallo"))


def _ejemplos(items: list[str], n: int = 3) -> str:
    vistos = list(dict.fromkeys(items))
    resto = f" (+{len(vistos) - n} más)" if len(vistos) > n else ""
    return ", ".join(vistos[:n]) + resto


def _nombre_archivo(url: str) -> str:
    return urlparse(url).path.rsplit("/", 1)[-1] or url


def es_entorno_pruebas(url: str) -> bool:
    h = (urlparse(url).hostname or "").lower()
    return (h in ("localhost", "127.0.0.1", "0.0.0.0") or h.endswith((".local", ".test", ".localhost"))
            or bool(re.match(r"^(staging|stage|dev|test|pre|preprod|desarrollo|pruebas)\.", h)))


def analitica(html: str) -> dict[str, set[str]]:
    """Herramientas de analítica del HTML -> identificadores de cuenta encontrados."""
    out: dict[str, set[str]] = {}
    for nombre, rx in RE_ANALITICA.items():
        for m in rx.finditer(html):
            out.setdefault(nombre, set()).update(g for g in m.groups() if g)
    return out


def tecnologia(soup: BeautifulSoup, recursos: list[Recurso]) -> dict:
    """CMS, tema y plugins que se ven desde fuera (rutas de sus archivos y meta generator)."""
    gen = [m.get("content", "").strip() for m in soup.find_all("meta", attrs={"name": re.compile("^generator$", re.I)})]
    temas, plugins = set(), {}
    for r in recursos:
        if m := re.search(r"/wp-content/themes/([^/?#]+)/", r.url):
            temas.add(m.group(1))
        if m := re.search(r"/wp-content/plugins/([^/?#]+)/", r.url):
            v = re.search(r"[?&]ver=([\w.\-]+)", r.url)
            plugins.setdefault(m.group(1), set()).update([v.group(1)] if v else [])
    if any("cdn.shopify.com" in r.url for r in recursos):
        gen.append("Shopify")
    return {"cms": {g for g in gen if g}, "tema": temas, "plugins": plugins}


def juntar_tecnologia(partes: list[dict], analiticas: list[dict]) -> dict:
    """Une lo visto en cada página en una ficha para el informe (listas, para el JSON)."""
    cms = set().union(*(p["cms"] for p in partes)) if partes else set()
    temas = set().union(*(p["tema"] for p in partes)) if partes else set()
    plugins: dict[str, set] = {}
    for p in partes:
        for k, v in p["plugins"].items():
            plugins.setdefault(k, set()).update(v)
    # ?ver= igual a la versión de WordPress es la del núcleo, no la del plugin
    nucleo = {m.group(1) for g in cms if (m := re.match(r"WordPress ([\d.]+)", g))}
    medicion: dict[str, set] = {}
    for a in analiticas:
        for k, v in a.items():
            medicion.setdefault(k, set()).update(v)
    return {"cms": sorted(cms), "tema": sorted(temas),
            "plugins": [[k, ", ".join(sorted(v - nucleo))] for k, v in sorted(plugins.items())],
            "analitica": [[k, ", ".join(sorted(v))] for k, v in sorted(medicion.items())]}


def formularios(soup: BeautifulSoup, url: str) -> list[dict]:
    """Formularios que piden datos personales (contacto, presupuesto, newsletter...). Fuera
    quedan buscadores, accesos con contraseña y carrito/pago de las tiendas."""
    out = []
    for i, f in enumerate(soup.find_all("form")):
        campos = [c for c in f.find_all(["input", "textarea", "select"])
                  if (c.get("type") or "text").lower() not in ("hidden", "submit", "button", "image", "reset")]
        tipos = {(c.get("type") or c.name).lower() for c in campos}
        nombres = [c.get("name") or c.get("id") or "" for c in campos]
        clases = " ".join(f.get("class") or []) + " " + (f.get("action") or "") + " " + (f.get("id") or "")
        if ("password" in tipos or "search" in tipos or f.get("role") == "search"
                or set(nombres) & {"s", "q", "search"}
                or re.search(r"cart|checkout|carrito|woocommerce|login|search", clases, re.I)):
            continue
        if not ({"email", "tel"} & tipos or any(RE_DATOS_PERSONALES.search(n) for n in nombres)):
            continue
        visibles = [n for n in nombres if n and not RE_HONEYPOT.search(n)]
        out.append({"indice": i, "form": f, "campos": campos, "nombres": visibles,
                    "firma": f"{f.get('action') or ''}|{','.join(visibles)}",
                    "nombre": "formulario con campos " + ", ".join(visibles[:5]) + ("…" if len(visibles) > 5 else ""),
                    "action": urljoin(url, f.get("action") or url)})
    return out


def revisar_formulario(x: dict, url: str, base: set[str], html: str, ids_con_label: set) -> list[tuple]:
    """(tipo, detalle) de un formulario, sin enviarlo."""
    out, f, nombre = [], x["form"], x["nombre"]
    if es_entorno_pruebas(x["action"]) and not es_interna(x["action"], base):
        out.append(("Formulario: envía a un sitio incorrecto", f"El {nombre} envía a {x['action']}"))
    elif url.startswith("https://") and x["action"].startswith("http://"):
        out.append(("Formulario: envía a un sitio incorrecto", f"El {nombre} envía sin cifrar a {x['action']}"))
    casillas = [c for c in x["campos"] if (c.get("type") or "").lower() == "checkbox"]
    if not casillas and not RE_PRIVACIDAD.search(f.get_text(" ") + " ".join(a.get("href", "") for a in f.find_all("a"))):
        out.append(("Formulario: sin aceptación de privacidad", f"El {nombre} no tiene casilla ni texto de privacidad"))
    honeypot = any(RE_HONEYPOT.search(c.get("name") or "") for c in f.find_all("input"))
    if not honeypot and not RE_CAPTCHA.search(html):
        out.append(("Formulario: sin antispam visible", f"El {nombre} no tiene captcha ni campo trampa visible"))
    sin = [c.get("name") or c.get("type") or c.name for c in x["campos"]
           if not (c.get("aria-label") or c.get("aria-labelledby") or c.get("title")
                   or c.find_parent("label") or (c.get("id") and c["id"] in ids_con_label))
           and (c.get("type") or "").lower() not in ("checkbox", "radio")
           and not RE_HONEYPOT.search(c.get("name") or "")]
    if sin:
        out.append(("Accesibilidad: campos de formulario sin etiqueta", f"En el {nombre}: {_ejemplos(sin)}"))
    return out


def revisar_pagina(soup: BeautifulSoup, url: str, recursos: list[Recurso], base: set[str],
                   segundos: float = 0.0, x_robots: str = "") -> list[Fallo]:
    """Comprobaciones de una sola página que no necesitan más peticiones."""
    out: list[Fallo] = []

    def add(tipo: str, detalle: str, raw: str = ""):
        out.append(nuevo_fallo(url, tipo, detalle, raw=raw))

    if not (soup.title and soup.title.get_text(strip=True)):
        add("SEO: falta <title>", "La página no tiene <title>")
    desc = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if not (desc and (desc.get("content") or "").strip()):
        add("SEO: falta meta description", "La página no tiene meta description")
    robots = " ".join(m.get("content") or "" for m in
                      soup.find_all("meta", attrs={"name": re.compile(r"^(robots|googlebot)$", re.I)}))
    if "noindex" in f"{robots} {x_robots}".lower():
        add("Indexación: página con noindex",
            "La página pide no salir en Google (" + ("meta robots" if "noindex" in robots.lower()
                                                     else "cabecera X-Robots-Tag") + ": noindex)")
    can = soup.find("link", rel=lambda v: v and "canonical" in v)
    if can and can.get("href"):
        cu = urljoin(url, can["href"].strip())
        if not es_interna(cu, base):
            add("SEO: canonical a otro dominio", f"El canonical apunta a {cu}")
    if not soup.find("meta", attrs={"name": re.compile(r"^viewport$", re.I)}):
        add("Móvil: falta meta viewport", "La página no tiene <meta name=\"viewport\">")
    html = soup.find("html")
    if not (html and (html.get("lang") or "").strip()):
        add("Accesibilidad: falta idioma (lang)", "La etiqueta <html> no tiene atributo lang")

    if url.startswith("https://"):
        mixtos = [r.url for r in recursos if r.tag != "a" and r.url.startswith("http://")]
        if mixtos:
            add("Seguridad: contenido mixto (http en https)",
                f"Recursos cargados por http: {_ejemplos(mixtos)}")
    for r in recursos:
        if r.tag == "a" and es_entorno_pruebas(r.url) and not es_interna(r.url, base):
            add("Enlace a entorno de pruebas", f"Enlace «{r.texto or 'sin texto'}» a {r.url}", r.raw)

    sin_alt = [_nombre_archivo(urljoin(url, i.get("src") or i.get("data-src") or ""))
               for i in soup.find_all("img") if i.get("alt") is None]
    if sin_alt:
        add("Accesibilidad: imágenes sin alt", f"Imágenes sin atributo alt: {_ejemplos(sin_alt)}")
    vacios = [a["href"].strip() for a in soup.find_all("a", href=True)
              if not texto_elemento(a) and not a.find("svg", attrs={"aria-label": True})]
    if vacios:
        add("Accesibilidad: enlaces sin texto", f"Enlaces sin texto ni aria-label: {_ejemplos(vacios)}")

    for a in soup.find_all("a", href=True):
        h = a["href"].strip()
        valor = unquote(h.split(":", 1)[1].split("?")[0]).strip() if ":" in h else ""
        if h.lower().startswith("mailto:") and not RE_EMAIL.fullmatch(valor):
            add("Enlace tel:/mailto: mal formado", f"Correo no válido: {h}", h)
        elif h.lower().startswith("tel:"):
            digitos = re.sub(r"[\s\-().+/]", "", valor)
            if not digitos.isdigit() or len(digitos) < 6:
                add("Enlace tel:/mailto: mal formado", f"Teléfono no válido: {h}", h)

    texto = texto_visible(soup)
    relleno = [m.group(0) for m in RE_RELLENO.finditer(texto)]
    if relleno:
        add("Contenido de ejemplo o sin procesar", f"Aparece: {_ejemplos([f'«{r}»' for r in relleno])}")
    anios = [int(y) for y in RE_COPYRIGHT.findall(texto)]
    actual = time.localtime().tm_year
    if anios and actual not in anios:
        add("Pie: año de copyright desactualizado",
            f"El pie dice © {max(anios)} y estamos en {actual}")
    if segundos > SEGUNDOS_LENTA:
        add("Rendimiento: página lenta", f"El servidor tardó {segundos:.1f} s en responder")

    faltan = [p for p in ("og:title", "og:image")
              if not soup.find("meta", attrs={"property": p, "content": re.compile(r"\S")})]
    if faltan:
        add("Redes: faltan metadatos Open Graph", "Falta " + " y ".join(faltan))
    html = str(soup)
    medicion = analitica(html)
    if not medicion:
        add("Analítica: página sin medición", "No hay ninguna herramienta de analítica en el HTML "
            "(Google Analytics, Tag Manager, Meta Pixel, Clarity…)")
    elif set(medicion) == {"Universal Analytics (obsoleto)"}:
        ids = ", ".join(sorted(medicion["Universal Analytics (obsoleto)"]))
        add("Analítica: Universal Analytics obsoleto", f"Solo hay Universal Analytics ({ids}), que ya no mide")
    con_label = {l["for"] for l in soup.find_all("label", attrs={"for": True})}
    for x in formularios(soup, url):
        for tipo, detalle in revisar_formulario(x, url, base, html, con_label):
            add(tipo, detalle, x["firma"])
    return out


def enlaces_legales_que_faltan(recursos: list[Recurso]) -> list[str]:
    textos = " ".join(f"{r.texto} {r.url}" for r in recursos if r.tag == "a").lower()
    return [n for n, pat in LEGALES.items() if not re.search(pat, textos)]


def revisar_sitio(inicio: str, sesion: requests.Session, verify: bool, timeout: float,
                  recursos: list[Recurso]) -> list[Fallo]:
    """Comprobaciones de la web entera: robots.txt, sitemap, https, 404 y páginas legales."""
    out: list[Fallo] = []
    p = urlparse(inicio)
    raiz = f"{p.scheme}://{p.netloc}"

    def get(url: str, **kw):
        try:
            return sesion.get(url, timeout=timeout, verify=verify, **kw)
        except requests.exceptions.RequestException:
            return None

    # un 429 no dice si el archivo existe: en la duda, no se acusa a la web de no tenerlo

    r = get(raiz + "/robots.txt")
    robots = r.text if r is not None and r.status_code == 200 else ""
    # Grupo "User-agent: *" con "Disallow: /" a secas = toda la web bloqueada
    grupo, bloquea = False, False
    for linea in robots.splitlines():
        linea = linea.split("#")[0].strip()
        k, _, v = linea.partition(":")
        k, v = k.strip().lower(), v.strip()
        if k == "user-agent":
            grupo = v == "*"
        elif k == "disallow" and grupo and v == "/":
            bloquea = True
    if bloquea:
        out.append(nuevo_fallo(raiz + "/robots.txt", "Indexación: robots.txt bloquea toda la web",
                               "robots.txt tiene «User-agent: *» con «Disallow: /»"))
    tiene_sitemap = "sitemap:" in robots.lower() or any(
        (x := get(raiz + s)) is not None and x.status_code in (200, 429)
        for s in ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml"))
    if not tiene_sitemap:
        out.append(nuevo_fallo(inicio, "SEO: no hay sitemap.xml",
                               "No hay sitemap.xml ni sitemap declarado en robots.txt"))

    r = get(f"{raiz}/qa-web-pagina-que-no-existe-{int(time.time())}")
    if r is not None and r.status_code == 200:
        out.append(nuevo_fallo(inicio, "SEO: página 404 devuelve 200",
                               "Una dirección inexistente responde 200 en vez de 404"))

    if p.scheme == "http":
        out.append(nuevo_fallo(inicio, "Seguridad: la web no usa https", f"Se ha analizado {raiz}"))
    else:
        r = get(f"http://{p.netloc}/", allow_redirects=True)
        if r is not None and r.url.startswith("http://"):
            out.append(nuevo_fallo(inicio, "Seguridad: http no redirige a https",
                                   f"http://{p.netloc}/ se queda en http"))

    if not tiene_favicon(inicio, get):
        out.append(nuevo_fallo(inicio, "Favicon: la web no tiene",
                               "Ni <link rel=\"icon\"> en la portada ni /favicon.ico"))

    for falta in enlaces_legales_que_faltan(recursos):
        out.append(nuevo_fallo(inicio, "Legal: falta página obligatoria",
                               f"No hay ningún enlace a «{falta}» en las páginas analizadas"))
    return out


def tiene_favicon(inicio: str, get) -> bool:
    """<link rel=icon> en la portada, o un /favicon.ico que sea una imagen (no una página de error)."""
    r = get(inicio)
    if r is not None and r.status_code == 429:
        return True
    if r is not None and r.status_code < 400:
        if any("icon" in " ".join(l.get("rel") or []).lower() for l in BeautifulSoup(r.text, "lxml").find_all("link")):
            return True
    p = urlparse(inicio)
    r = get(f"{p.scheme}://{p.netloc}/favicon.ico")
    if r is not None and r.status_code == 429:
        return True
    return (r is not None and r.status_code == 200 and r.content[:1] != b"<"
            and "html" not in r.headers.get("Content-Type", "").lower())


def agrupar(fallos: list[Fallo]) -> list[Fallo]:
    """Une los fallos iguales (mismo tipo y detalle) de varias páginas en uno solo."""
    grupos: dict[tuple, Fallo] = {}
    for f in fallos:
        g = grupos.get((f.tipo, f.detalle))
        if g is None:
            f.paginas = list(f.paginas or [f.pagina])
            grupos[(f.tipo, f.detalle)] = f
        else:
            g.paginas += [p for p in (f.paginas or [f.pagina]) if p not in g.paginas]
    return list(grupos.values())


def duplicados(paginas: dict[str, dict]) -> list[Fallo]:
    """Títulos y meta descriptions repetidos en varias páginas."""
    out = []
    for tipo, campo in (("SEO: título duplicado", "titulo"), ("SEO: descripción duplicada", "descripcion")):
        por_valor: dict[str, list[str]] = {}
        for url, d in paginas.items():
            v = d[campo]
            if v:
                por_valor.setdefault(v, []).append(url)
        for v, urls in por_valor.items():
            if len(urls) > 1:
                out.append(nuevo_fallo(urls[0], tipo, f"«{v[:90]}» en {len(urls)} páginas", urls))
    return out


def _titulo(soup: BeautifulSoup) -> str:
    return soup.title.get_text(strip=True) if soup.title else ""


def _descripcion(soup: BeautifulSoup) -> str:
    d = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    return (d.get("content") or "").strip() if d else ""


# ---------------------------------------------------------------------------
# Comprobación de URLs
# ---------------------------------------------------------------------------

class Comprobador:
    """Comprueba cada URL una sola vez (con caché) usando HEAD y GET de respaldo."""

    def __init__(self, sesion: requests.Session, verify: bool, timeout: float,
                 reintentos: int = 2):
        self.reintentos = reintentos
        self.sesion = sesion
        self.verify = verify
        self.timeout = timeout
        self.cache: dict[str, tuple[int | None, str, str]] = {}
        self.tamanos: dict[str, int] = {}   # Content-Length, para detectar imágenes pesadas

    def _intento(self, url: str) -> tuple[int | None, str, str]:
        """Devuelve (estado, error, url_final) en un único intento."""
        try:
            r = self.sesion.head(url, allow_redirects=True, timeout=self.timeout,
                                 verify=self.verify)
            if r.status_code in (403, 404, 405, 501) or r.status_code >= 500:
                # Muchos servidores responden mal a HEAD: reintentamos con GET
                r = self.sesion.get(url, allow_redirects=True, timeout=self.timeout,
                                    verify=self.verify, stream=True)
                r.close()
            if (r.headers.get("Content-Length") or "").isdigit():
                self.tamanos[url] = int(r.headers["Content-Length"])
            return r.status_code, "", r.url
        except requests.exceptions.SSLError as e:
            return None, f"Error SSL: {str(e)[:80]}", url
        except requests.exceptions.Timeout:
            return None, "Timeout", url
        except requests.exceptions.ConnectionError as e:
            return None, "No se pudo conectar: el servidor no responde", url
        except requests.exceptions.RequestException as e:
            return None, f"Error: {str(e)[:80]}", url

    def _una(self, url: str) -> tuple[int | None, str, str]:
        """Como _intento, pero reintenta fallos transitorios (5xx, timeout, red)."""
        res = self._intento(url)
        for espera in range(1, self.reintentos + 1):
            estado, error, _ = res
            transitorio = (estado is None and not error.startswith("Error SSL"))                 or (estado is not None and estado >= 500)
            if not transitorio:
                break
            time.sleep(espera * 1.5)
            res = self._intento(url)
        return res

    def comprobar_todas(self, urls: list[str], hilos: int = 4):
        pendientes = [u for u in set(urls) if u not in self.cache]
        with ThreadPoolExecutor(max_workers=hilos) as pool:
            for url, res in zip(pendientes, pool.map(self._una, pendientes)):
                self.cache[url] = res


# ---------------------------------------------------------------------------
# Rastreo
# ---------------------------------------------------------------------------

ETIQUETAS = {"a": "enlace", "img": "imagen", "link": "CSS/icono", "script": "JS", "iframe": "iframe"}


# Tope de seguridad del "todas las páginas": evita rastrear sin fin webs con URLs
# infinitas (calendarios, filtros combinables...).
LIMITE_PAGINAS = 5000


def urls_de_sitemaps(inicio: str, sesion: requests.Session, verify: bool, timeout: float,
                     log=print) -> list[str]:
    """URLs de los sitemaps de la web (robots.txt, sitemap.xml, índices de sitemaps)."""
    p = urlparse(inicio)
    raiz = f"{p.scheme}://{p.netloc}"
    pendientes = [raiz + s for s in ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml")]
    try:
        r = sesion.get(raiz + "/robots.txt", timeout=timeout, verify=verify)
        if r.status_code == 200:
            pendientes = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r.text) + pendientes
    except requests.exceptions.RequestException:
        pass
    vistos, urls = set(), []
    while pendientes and len(vistos) < 200:   # tope: índices con cientos de sitemaps
        sm = pendientes.pop(0)
        if sm in vistos:
            continue
        vistos.add(sm)
        try:
            r = sesion.get(sm, timeout=timeout, verify=verify)
        except requests.exceptions.RequestException:
            continue
        if r.status_code != 200 or "<loc" not in r.text:
            continue
        locs = [unquote(x.strip()) for x in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>",
                                                       r.text, re.S)]
        if "<sitemapindex" in r.text:
            pendientes += locs
        else:
            urls += locs
    if urls:
        log(f"  Sitemap: {len(urls)} URLs encontradas")
    return urls


def analizar_pagina(soup: BeautifulSoup, url: str, recursos: list[Recurso], base: set[str],
                    segundos: float, x_robots: str) -> list[Fallo]:
    """Todos los fallos que se ven mirando solo esta página."""
    fallos = []
    err = buscar_error_servidor(texto_visible(soup))
    if err:
        fallos.append(Fallo(url, TIPO_ERROR_SERVIDOR, f"La página muestra «{err}»",
                            usuario=USUARIO_ERROR_SERVIDOR))
    fallos += [Fallo(url, "Lorem ipsum", frag) for frag in buscar_lorem(soup)]
    fallos += [Fallo(url, tipo, detalle) for tipo, detalle in revisar_encabezados(soup)]
    return fallos + revisar_pagina(soup, url, recursos, base, segundos, x_robots)


def rastrear(inicio: str, max_paginas: int | None, delay: float, sesion: requests.Session,
             verify: bool, timeout: float, log=print, hilos: int = 4):
    """Recorre la web (todas sus páginas si max_paginas es None) y analiza cada página al
    descargarla; solo se guardan los resultados, no el HTML, para que quepan miles."""
    base, final_inicio = dominios(inicio, sesion, verify, timeout)
    limite = min(max_paginas or LIMITE_PAGINAS, LIMITE_PAGINAS)
    cola = deque([normalizar(inicio)])
    vistas = {clave_url(inicio)}
    paginas: dict[str, dict] = {}
    fallos_carga: list[Fallo] = []
    sin_analizar: list[str] = []
    cargadas: dict[str, str] = {}   # dirección pedida -> final, para no volver a comprobarla

    del_sitemap = set()
    for u in urls_de_sitemaps(final_inicio, sesion, verify, timeout, log):
        if es_interna(u, base) and not tiene_ext_no_html(u) and clave_url(u) not in vistas:
            vistas.add(clave_url(u))
            del_sitemap.add(normalizar(u))
            cola.append(normalizar(u))

    def pedir(u: str):
        try:
            return sesion.get(u, timeout=timeout, verify=verify)
        finally:
            time.sleep(delay)   # pausa por hilo: no saturar la web

    # Se descargan varias páginas a la vez pero se procesan en el orden de la cola: mismo resultado
    pendientes: deque = deque()
    with ThreadPoolExecutor(max_workers=hilos) as pool:
      while True:
        while cola and len(pendientes) < hilos and len(paginas) + len(pendientes) < limite:
            u = cola.popleft()
            pendientes.append((u, pool.submit(pedir, u)))
        if not pendientes:
            break
        url, futuro = pendientes.popleft()
        try:
            r = futuro.result()
        except requests.exceptions.RequestException as e:
            fallos_carga.append(Fallo(url, "URL rota", f"No se pudo cargar: {str(e)[:100]}"))
            continue

        if r.status_code == 429:
            sin_analizar.append(url)
            continue
        if r.status_code >= 400:
            # Las páginas internas con error también salen en la comprobación de
            # enlaces; la de inicio y las del sitemap se registran aquí.
            if url == normalizar(inicio):
                fallos_carga.append(Fallo(url, "URL rota",
                                          f"La página de inicio responde HTTP {r.status_code}"))
            elif url in del_sitemap:
                fallos_carga.append(nuevo_fallo(url, "SEO: URL del sitemap con error",
                                                f"{url} está en el sitemap y responde HTTP {r.status_code}"))
            continue
        cargadas[url] = r.url
        if "html" not in r.headers.get("Content-Type", "").lower():
            continue

        final = normalizar(r.url)
        if final in paginas:   # redirección a una página que ya analizamos
            continue
        url = final

        r.encoding = r.apparent_encoding if r.encoding in (None, "ISO-8859-1") else r.encoding
        soup = BeautifulSoup(r.text, "lxml")
        recursos = extraer_recursos(soup, r.url)
        segundos = r.elapsed.total_seconds()
        paginas[url] = {"recursos": recursos, "titulo": _titulo(soup), "descripcion": _descripcion(soup),
                        "tecnologia": tecnologia(soup, recursos), "analitica": analitica(r.text),
                        "formularios": [{"pagina": url, "indice": x["indice"], "firma": x["firma"],
                                         "nombre": x["nombre"], "nombres": x["nombres"]}
                                        for x in formularios(soup, url)],
                        "fallos": analizar_pagina(soup, url, recursos, base, segundos,
                                                  r.headers.get("X-Robots-Tag", ""))}
        log(f"  [{len(paginas):>3}] {url}  (en cola: {len(cola)})")

        for rec in recursos:
            if (rec.tag == "a" and es_interna(rec.url, base)
                    and not tiene_ext_no_html(rec.url) and clave_url(rec.url) not in vistas):
                vistas.add(clave_url(rec.url))
                cola.append(rec.url)

    return paginas, fallos_carga, base, bool(cola), sin_analizar, final_inicio, cargadas


# ---------------------------------------------------------------------------
# Informe
# ---------------------------------------------------------------------------

CATEGORIAS = [
    "Páginas internas (enlaces <a>)",
    "Archivos internos enlazados (imágenes, PDF...)",
    "Imágenes (<img>)",
    "CSS e iconos",
    "Scripts JS",
    "Externas (otros dominios)",
]


def desglosar(recursos: list[Recurso], base: set[str]) -> dict[str, int]:
    """Cuenta las URLs distintas por tipo; cada URL cuenta una sola vez."""
    tags: dict[str, set[str]] = {}
    for r in recursos:
        tags.setdefault(r.url, set()).add(r.tag)
    cuenta = {c: 0 for c in CATEGORIAS}
    for url, t in tags.items():
        if not es_interna(url, base):
            cat = CATEGORIAS[5]
        elif "img" in t:
            cat = CATEGORIAS[2]
        elif "script" in t:
            cat = CATEGORIAS[4]
        elif "link" in t:
            cat = CATEGORIAS[3]
        elif tiene_ext_no_html(url):
            cat = CATEGORIAS[1]
        else:
            cat = CATEGORIAS[0]
        cuenta[cat] += 1
    return cuenta


def _que_pasa(motivo: str) -> str:
    m = motivo.lower()
    if "429" in m:
        return "una página que no hemos podido comprobar (la web limitó nuestras peticiones)"
    if "404" in m:
        return "una página que no existe (error 404)"
    if any(c in m for c in ("500", "502", "503")):
        return "un error del servidor (error 5xx)"
    if "http 4" in m:
        return "una página de error (" + motivo + ")"
    if "ssl" in m:
        return "un aviso de seguridad del navegador (certificado no válido)"
    if "timeout" in m:
        return "una página que no llega a cargar"
    return "una página que no carga"


def describir_usuario(etiquetas: set, motivo: str, ejemplos: list) -> str:
    """Frase en lenguaje de usuario: dónde está, qué toca y qué ve."""
    zonas = sorted({z for _, z in ejemplos})
    donde = " y ".join(zonas) if zonas else "la página"
    textos = [t for t, _ in ejemplos if t]
    nombre = f"«{textos[0]}»" if textos else "(sin texto)"
    if "enlace" in etiquetas:
        return (f"En {donde}, al hacer clic en el enlace {nombre} el usuario llega a "
                f"{_que_pasa(motivo)}.")
    if "imagen" in etiquetas:
        return f"En {donde}, una imagen no se muestra (aparece un hueco o un icono roto)."
    if "CSS/icono" in etiquetas:
        return f"En {donde}, falta una hoja de estilos o icono: la página puede verse sin formato."
    if "JS" in etiquetas:
        return f"En {donde}, no carga un script: alguna función de la página puede no responder."
    if "iframe" in etiquetas:
        return f"En {donde}, no carga un contenido incrustado (vídeo, mapa o formulario): se ve un hueco."
    return ""


USUARIO_ENCABEZADOS = {
    "Encabezados: falta h1": "No se nota al navegar, pero la página no tiene título principal: "
                             "afecta al posicionamiento (SEO) y a los lectores de pantalla.",
    "Encabezados: h1 duplicado": "No se aprecia al navegar; para Google y los lectores de pantalla "
                                 "hay dos títulos principales y se confunde de qué trata la página.",
    "Encabezados: salto de nivel": "No se aprecia al navegar; la estructura de títulos salta "
                                   "niveles y dificulta el SEO y la accesibilidad.",
    "Encabezados: vacío": "Hay un título sin texto: no se ve, pero los lectores de pantalla lo "
                          "anuncian vacío y ensucia la estructura de la página.",
}


USUARIO_ERROR_SERVIDOR = ("En lugar del contenido, el usuario ve un mensaje de error del servidor "
                          "(base de datos caída, error de PHP o servidor saturado).")


TIPOS_SITIO = {"Indexación: robots.txt bloquea toda la web", "SEO: no hay sitemap.xml",
               "SEO: página 404 devuelve 200", "Seguridad: la web no usa https",
               "Seguridad: http no redirige a https", "Favicon: la web no tiene"}


def _cargar(sesion: requests.Session, url: str, verify: bool, timeout: float):
    r = sesion.get(url, timeout=timeout, verify=verify)
    r.encoding = r.apparent_encoding if r.encoding in (None, "ISO-8859-1") else r.encoding
    return r, BeautifulSoup(r.text, "lxml")


class Recomprobacion:
    """Lo que comparten varias recomprobaciones seguidas: la sesión, las páginas ya
    descargadas (cada una se pide una sola vez) y las URLs ya comprobadas."""

    def __init__(self, inseguro: bool = False, timeout: float = 15.0, hilos: int = 4, base=()):
        self.sesion = SesionAmable()
        self.base = set(base)   # dominios propios que vio el análisis
        self.verify, self.timeout, self.hilos = not inseguro, timeout, hilos
        self.comp = Comprobador(self.sesion, self.verify, timeout, reintentos=1)
        self.paginas: dict[str, dict | Exception] = {}   # url -> análisis de la página, o el error al cargarla

    def _una(self, url: str):
        """Descarga y analiza la página una sola vez; cada fallo luego solo filtra el resultado."""
        try:
            r, soup = _cargar(self.sesion, url, self.verify, self.timeout)
        except requests.exceptions.RequestException as e:
            return url, e
        recursos = extraer_recursos(soup, r.url)
        return url, {"r": r, "soup": soup, "recursos": recursos,
                     "error": buscar_error_servidor(texto_visible(soup)),
                     "lorem": bool(buscar_lorem(soup)), "encabezados": revisar_encabezados(soup),
                     "fallos": revisar_pagina(soup, r.url, recursos, self.base | {host_base(url), host_base(r.url)},
                                              r.elapsed.total_seconds(), r.headers.get("X-Robots-Tag", ""))}

    def precargar(self, urls) -> None:
        """Descarga en paralelo las páginas que falten (pocas a la vez, para no saturar la web)."""
        pendientes = [u for u in dict.fromkeys(urls) if u not in self.paginas]
        with ThreadPoolExecutor(max_workers=self.hilos) as pool:
            for url, res in pool.map(self._una, pendientes):
                self.paginas[url] = res


def recomprobar_varios(fallos: list[dict], inseguro: bool = False, timeout: float = 15.0,
                      base=()) -> list[dict]:
    """Recomprueba varios fallos ({"tipo","detalle","raw","paginas"}) descargando cada página
    una sola vez para todos. Devuelve un resultado por fallo, en el mismo orden."""
    rc = Recomprobacion(inseguro, timeout, base=base)
    rc.precargar(p for f in fallos if f["tipo"] not in TIPOS_SITIO for p in f["paginas"])
    return [recomprobar(f["tipo"], f["detalle"], f.get("raw", ""), f["paginas"], rc=rc) for f in fallos]


def recomprobar(tipo: str, detalle: str, raw: str, paginas: list[str], inseguro: bool = False,
                timeout: float = 15.0, rc: Recomprobacion | None = None) -> dict:
    """Vuelve a mirar un único fallo solo en sus páginas. Devuelve
    {"corregido": bool, "siguen": [páginas donde sigue], "motivos": [...]}."""
    rc = rc or Recomprobacion(inseguro, timeout)
    sesion, verify, timeout, comp = rc.sesion, rc.verify, rc.timeout, rc.comp
    siguen, motivos = [], []

    def sigue(p: str, motivo: str):
        siguen.append(p)
        motivos.append(motivo)

    def resultado() -> dict:
        return {"corregido": not siguen, "siguen": siguen, "motivos": motivos}

    if tipo in TIPOS_ENVIO:   # comprobarlo es volver a mandar un correo al cliente
        for p in paginas:
            sigue(p, "Para comprobarlo hay que enviarlo otra vez: pruébalo a mano o analiza con "
                     "«Enviar formularios de prueba»")
        return resultado()

    if tipo in TIPOS_SITIO:
        antes = sesion.limitadas
        for f in revisar_sitio(paginas[0], sesion, verify, timeout, []):
            if f.tipo == tipo:
                sigue(paginas[0], f.detalle)
        if not siguen and sesion.limitadas > antes:
            sigue(paginas[0], MOTIVO_LIMITE)
        return resultado()

    cargadas = {}
    rc.precargar(paginas)
    for p in paginas:
        if isinstance(rc.paginas[p], Exception):
            sigue(p, f"La página no carga: {str(rc.paginas[p])[:80]}")
            continue
        pag = rc.paginas[p]
        r, soup, error = pag["r"], pag["soup"], pag["error"]
        if tipo == TIPO_ERROR_SERVIDOR:
            if error or r.status_code >= 400:
                sigue(p, error or f"HTTP {r.status_code}")
            continue
        if r.status_code == 429:
            sigue(p, MOTIVO_LIMITE)
            continue
        if r.status_code >= 400 or error:
            # sin la página no se puede saber si el fallo concreto está arreglado
            sigue(p, f"La página no se puede revisar ahora: {error or f'HTTP {r.status_code}'}")
            continue
        cargadas[p] = pag

    if tipo == TIPO_SIN_ANALIZAR:   # que cargue no dice que esté bien: su contenido no se revisó
        for p in cargadas:
            sigue(p, "Ya carga: vuelve a analizar la web para revisarla")
        return resultado()

    if tipo in ("SEO: título duplicado", "SEO: descripción duplicada"):
        sacar = _titulo if tipo == "SEO: título duplicado" else _descripcion
        valores = {p: sacar(pag["soup"]) for p, pag in cargadas.items()}
        for p, v in valores.items():
            if v and list(valores.values()).count(v) > 1:
                sigue(p, f"Sigue repetido: «{v[:60]}»")
        return resultado()

    if raw and tipo in ("URL rota", "URL dudosa", "Enlace interno con redirección",
                        "Rendimiento: imagen muy pesada"):
        # una ruta relativa apunta a una URL distinta en cada página: todas en paralelo de golpe
        comp.comprobar_todas([x.url for pag in cargadas.values() for x in pag["recursos"] if x.raw == raw],
                             rc.hilos)
    for p, pag in cargadas.items():
        recursos = pag["recursos"]
        recs = [x for x in recursos if x.raw == raw] if raw else []
        if tipo in ("URL rota", "URL dudosa", "Enlace interno con redirección",
                    "Rendimiento: imagen muy pesada"):
            if not recs:
                continue   # el enlace/imagen ya no está en la página
            comp.comprobar_todas([recs[0].url], 1)
            estado, err, final = comp.cache[recs[0].url]
            if tipo == "Enlace interno con redirección":
                if estado is not None and estado < 400 and clave_url(final) != clave_url(recs[0].url):
                    sigue(p, f"Sigue redirigiendo a {final}")
            elif tipo == "Rendimiento: imagen muy pesada":
                if comp.tamanos.get(recs[0].url, 0) > BYTES_IMAGEN_PESADA:
                    sigue(p, f"Sigue pesando {comp.tamanos[recs[0].url] / 1048576:.1f} MB")
            elif estado is None or estado >= 400:
                sigue(p, MOTIVO_LIMITE if estado == 429 else err or f"HTTP {estado}")
        elif tipo == "Lorem ipsum":
            if pag["lorem"]:
                sigue(p, "Sigue habiendo texto lorem ipsum")
        elif tipo.startswith("Encabezados"):
            iguales = [d for t, d in pag["encabezados"]
                       if t == tipo and (tipo != "Encabezados: salto de nivel" or d == detalle)]
            if iguales:
                sigue(p, iguales[0])
        elif tipo == "Legal: falta página obligatoria":
            if any(f"«{n}»" in detalle for n in enlaces_legales_que_faltan(recursos)):
                sigue(p, detalle)
        else:   # comprobaciones de una página (SEO, accesibilidad, contenido mixto...)
            quedan = [f for f in pag["fallos"] if f.tipo == tipo and (not raw or f.raw == raw)]
            if quedan:
                sigue(p, quedan[0].detalle)
    return resultado()


def _linea(x: Fallo) -> str:
    if len(x.paginas) <= 1:
        l = f"- `{x.pagina}` -> {x.detalle}"
    else:
        ej = ", ".join(f"`{p}`" for p in x.paginas[:3])
        resto = f" y {len(x.paginas) - 3} más" if len(x.paginas) > 3 else ""
        l = f"- {x.detalle}\n  aparece en **{len(x.paginas)} páginas**: {ej}{resto}"
    if x.usuario:
        l += f"\n  **Qué ve el usuario:** {x.usuario}"
    if x.tipo in COMO_ARREGLAR:
        l += f"\n  **Cómo se arregla:** {COMO_ARREGLAR[x.tipo]}"
    return l


def texto_tecnologia(ficha: dict) -> list[str]:
    l = ["### Tecnología y medición (lo que se ve desde fuera)", ""]
    l.append(f"- CMS: {', '.join(ficha['cms']) or 'no se identifica'}")
    if ficha["tema"]:
        l.append(f"- Tema: {', '.join(ficha['tema'])}")
    l.append(f"- Plugins ({len(ficha['plugins'])}): "
             + (", ".join(f"{n} {v}".strip() for n, v in ficha["plugins"]) or "ninguno visible"))
    l.append("- Analítica: " + ("; ".join(f"{n} {v}".strip() for n, v in ficha["analitica"])
                                or "ninguna en el HTML"))
    return l + [""]


def generar_informe(fallos: list[Fallo], dudosos: list[Fallo], url: str, n_paginas: int,
                    n_urls: int, truncado: bool, salida: Path,
                    desglose: dict[str, int] | None = None, avisos: list[Fallo] | None = None,
                    ficha: dict | None = None) -> str:
    avisos = avisos or []
    salida.mkdir(parents=True, exist_ok=True)

    with open(salida / "fallos.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["pagina", "tipo", "detalle", "que_ve_el_usuario", "n_paginas"])
        for x in fallos + dudosos + avisos:
            lista = x.paginas or [x.pagina]
            w.writerow([" | ".join(lista), x.tipo, x.detalle,
                        x.usuario or USUARIO_ENCABEZADOS.get(x.tipo, ""), len(lista)])

    por_tipo: dict[str, list[Fallo]] = {}
    for x in fallos:
        por_tipo.setdefault(x.tipo, []).append(x)

    lineas = [f"# Informe QA - {url}", "",
              f"- Páginas analizadas: **{n_paginas}**",
              f"- URLs distintas comprobadas: **{n_urls}**",
              f"- Urgentes: **{len(fallos)}**  |  Mejoras: **{len(avisos)}**"
              f"  |  Revisar a mano: **{len(dudosos)}**"]
    if desglose:
        lineas.append("")
        lineas += ["### URLs comprobadas, por tipo", "", "| Tipo | URLs |", "|---|---:|"]
        lineas += [f"| {c} | {n} |" for c, n in desglose.items() if n]
        lineas.append(f"| **Total** | **{sum(desglose.values())}** |")
        lineas.append("")
    if ficha:
        lineas += texto_tecnologia(ficha)
    if truncado:
        lineas.append("- AVISO: se alcanzó el límite de páginas; quedan páginas sin analizar.")
    lineas.append("")

    for tipo in sorted(por_tipo):
        items = por_tipo[tipo]
        lineas += [f"## {tipo} ({len(items)})", ""]
        if tipo in USUARIO_ENCABEZADOS:
            lineas += [f"_Qué ve el usuario:_ {USUARIO_ENCABEZADOS[tipo]}", ""]
        for x in items:
            lineas.append(_linea(x))
        lineas.append("")

    if avisos:
        lineas += [f"# Mejoras ({len(avisos)})", ""]
        por_tipo_a: dict[str, list[Fallo]] = {}
        for x in avisos:
            por_tipo_a.setdefault(x.tipo, []).append(x)
        for tipo in sorted(por_tipo_a):
            lineas += [f"## {tipo} ({len(por_tipo_a[tipo])})", ""]
            lineas += [_linea(x) for x in por_tipo_a[tipo]]
            lineas.append("")

    if dudosos:
        lineas += [f"## Dudosos - revisar a mano ({len(dudosos)})", ""]
        for x in dudosos:
            lineas.append(_linea(x))
        lineas.append("")

    if not fallos:
        lineas.append("Sin fallos detectados.")

    texto = "\n".join(lineas)
    (salida / "informe.md").write_text(texto, encoding="utf-8")
    return texto


def resumen_corto(fallos: list[Fallo], dudosos: list[Fallo], n_paginas: int,
                  n_urls: int, salida: Path, desglose: dict[str, int] | None = None,
                  avisos: list[Fallo] | None = None) -> str:
    avisos = avisos or []
    cuenta: dict[str, int] = {}
    for x in fallos + avisos:
        cuenta[x.tipo] = cuenta.get(x.tipo, 0) + 1
    l = [f"RESUMEN: {n_paginas} páginas, {n_urls} URLs comprobadas, "
         f"{len(fallos)} fallos graves, {len(avisos)} avisos, {len(dudosos)} dudosos"]
    for tipo, n in sorted(cuenta.items(), key=lambda kv: -kv[1]):
        l.append(f"  {n:>4}  {tipo}")
    if desglose:
        l.append("URLs comprobadas por tipo:")
        l += [f"  {n:>4}  {c}" for c, n in desglose.items() if n]
    l.append(f"Informe: {salida / 'informe.md'}")
    l.append(f"CSV:     {salida / 'fallos.csv'}")
    return "\n".join(l)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="QA de una web: lorem ipsum, URLs rotas, encabezados.")
    ap.add_argument("url", help="URL de inicio (normalmente la home)")
    ap.add_argument("--max-paginas", type=int, default=None,
                    help=f"Por defecto todas (tope de seguridad: {LIMITE_PAGINAS})")
    ap.add_argument("--delay", type=float, default=0.3, help="Segundos entre páginas")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--inseguro", action="store_true",
                    help="No verificar el certificado TLS (webs con certificado autofirmado)")
    ap.add_argument("--salida", default="./resultados", help="Carpeta del informe")
    ap.add_argument("--hilos", type=int, default=4,
                    help="Comprobaciones de URL en paralelo (bájalo si el servidor se satura)")
    ap.add_argument("--sin-externas", action="store_true",
                    help="No comprobar enlaces a otros dominios")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    res = analizar(args.url, args.max_paginas, args.delay, args.timeout, args.inseguro,
                   Path(args.salida), args.hilos, args.sin_externas,
                   log=lambda m: print(m, flush=True))
    return 0 if res else 1


def analizar(url_inicio: str, max_paginas: int | None = None, delay: float = 0.3,
             timeout: float = 15.0, inseguro: bool = False, salida: Path = Path("./resultados"),
             hilos: int = 4, sin_externas: bool = False, log=print) -> dict | None:
    """Rastrea y comprueba la web; escribe informe.md y fallos.csv. None si no se pudo."""
    verify = not inseguro
    if not verify:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    sesion = SesionAmable(log)

    log(f"Rastreando {url_inicio} ({f'máx. {max_paginas}' if max_paginas else 'todas las'} páginas)...")
    paginas, fallos, base, truncado, sin_analizar, final_inicio, cargadas = rastrear(
        url_inicio, max_paginas, delay, sesion, verify, timeout, log, hilos)

    if not paginas:
        motivo = "; ".join(f.detalle for f in fallos) or (MOTIVO_LIMITE if sin_analizar else "sin detalle")
        log(f"No se pudo analizar la web: {motivo}")
        log("Revisa la URL, prueba --inseguro si el certificado es autofirmado, "
            "o comprueba que el sitio no esté bloqueando peticiones automáticas.")
        return None

    # Fallos de cada página (ya calculados durante el rastreo) y de la web entera
    extra = [f for d in paginas.values() for f in d["fallos"]]
    log("Revisando robots.txt, sitemap, https, página 404 y páginas legales...")
    extra += revisar_sitio(final_inicio, sesion, verify, timeout,
                           [r for d in paginas.values() for r in d["recursos"]])
    fallos += agrupar(extra) + duplicados(paginas)

    # 2) URLs: una sola comprobación por URL distinta
    todos = [r for d in paginas.values() for r in d["recursos"]]
    if sin_externas:
        todos = [r for r in todos if es_interna(r.url, base)]
    # /x y /x/ son la misma URL: se comprueba un solo representante
    rep: dict[str, str] = {}
    for r in todos:
        rep.setdefault(clave_url(r.url), r.url)
    for r in todos:
        r.url = rep[clave_url(r.url)]
    urls_unicas = sorted(set(rep.values()))
    desglose = desglosar(todos, base)
    log(f"Comprobando {len(urls_unicas)} URLs distintas...")
    comp = Comprobador(sesion, verify, timeout)
    # Las páginas que el rastreo ya cargó bien no hace falta volver a pedirlas
    for pedida, final in [*cargadas.items(), *((u, u) for u in paginas)]:
        comp.cache[rep.get(clave_url(pedida), pedida)] = (200, "", final)
    comp.comprobar_todas(urls_unicas, hilos)

    # Un fallo por URL destino (aunque aparezca en muchas páginas), con su lista de páginas
    grupos: dict[str, dict] = {}
    for r in todos:
        estado, error, _final = comp.cache[r.url]
        if estado == 429:
            clase, motivo = "URL dudosa", "HTTP 429"
        elif estado is None:
            clase, motivo = "URL rota", error
        elif estado in ESTADOS_DUDOSOS and not es_interna(r.url, base):
            clase, motivo = "URL dudosa", f"HTTP {estado}"
        elif estado >= 400:
            clase, motivo = "URL rota", f"HTTP {estado}"
        else:
            continue
        etiqueta = ETIQUETAS[r.tag]
        # Un href relativo (sin "/" inicial ni esquema) se resuelve distinto en cada
        # página: se agrupa por cómo está escrito, no por la URL resultante.
        relativo = bool(r.raw) and not r.raw.startswith(("/", "//")) and "://" not in r.raw
        clave = f"relativo:{r.raw}" if relativo else r.url
        g = grupos.setdefault(clave, {"clase": clase, "motivo": motivo, "etiquetas": set(),
                                      "origenes": [], "url": r.url, "raw": r.raw,
                                      "relativo": relativo, "ejemplos": []})
        g["etiquetas"].add(etiqueta)
        if (r.texto, r.zona) not in g["ejemplos"]:
            g["ejemplos"].append((r.texto, r.zona))
        if r.origen not in g["origenes"]:
            g["origenes"].append(r.origen)

    dudosos: list[Fallo] = []
    if sin_analizar:
        log(f"Aviso: {len(sin_analizar)} página(s) sin analizar porque la web limitó las peticiones")
        dudosos.append(nuevo_fallo(
            sin_analizar[0], TIPO_SIN_ANALIZAR,
            "No se pudieron revisar: vuelve a analizar dentro de un rato", sin_analizar))
    for g in grupos.values():
        et = "/".join(sorted(g["etiquetas"]))
        if g["relativo"]:
            pista = ""
            if re.match(r"^[\w-]+(\.[\w-]+)+/", g["raw"]):
                pista = " (parece un dominio sin https:// delante)"
            desc = f"{et} con ruta relativa `{g['raw'][:120]}`{pista} -> {g['motivo']}"
        else:
            desc = f"{et} {g['url']} -> {g['motivo']}"
        f = Fallo(g["origenes"][0], g["clase"], desc, g["origenes"],
                  describir_usuario(g["etiquetas"], g["motivo"], g["ejemplos"]), g["raw"])
        (dudosos if g["clase"] == "URL dudosa" else fallos).append(f)

    # Enlaces internos que funcionan pero pasan por una redirección, e imágenes pesadas
    otros: dict[tuple, Fallo] = {}
    for r in todos:
        estado, _e, final = comp.cache[r.url]
        if estado is None or estado >= 400:
            continue
        if (r.tag == "a" and es_interna(r.url, base) and clave_url(final) != clave_url(r.url)
                and not tiene_ext_no_html(r.url)):
            k = ("Enlace interno con redirección", r.url)
            det = f"{r.url} redirige a {final}"
        elif r.tag == "img" and comp.tamanos.get(r.url, 0) > BYTES_IMAGEN_PESADA:
            k = ("Rendimiento: imagen muy pesada", r.url)
            det = f"{r.url} pesa {comp.tamanos[r.url] / 1048576:.1f} MB"
        else:
            continue
        f = otros.setdefault(k, nuevo_fallo(r.origen, k[0], det, [], r.raw))
        if r.origen not in f.paginas:
            f.paginas.append(r.origen)
    fallos += otros.values()
    avisos = [f for f in fallos if f.gravedad == AVISO]
    fallos = [f for f in fallos if f.gravedad != AVISO]

    ficha = juntar_tecnologia([d["tecnologia"] for d in paginas.values()],
                              [d["analitica"] for d in paginas.values()])
    unicos: dict[str, dict] = {}
    for d in paginas.values():
        for x in d["formularios"]:
            unicos.setdefault(x["firma"], x)
    generar_informe(fallos, dudosos, url_inicio, len(paginas), len(urls_unicas), truncado,
                    salida, desglose, avisos, ficha)
    log("")
    log(resumen_corto(fallos, dudosos, len(paginas), len(urls_unicas), salida, desglose, avisos))
    return {"fallos": fallos, "dudosos": dudosos, "avisos": avisos, "n_paginas": len(paginas),
            "n_urls": len(urls_unicas), "truncado": truncado, "desglose": desglose, "dominios": sorted(base),
            "salida": salida, "tecnologia": ficha, "formularios": list(unicos.values())}


if __name__ == "__main__":
    sys.exit(main())
