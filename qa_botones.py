#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
qa_botones.py - Navega la web como un usuario y comprueba que los botones funcionan.

Abre cada página interna en un Chromium real (Playwright), hace clic en cada botón
y comprueba si ocurre algo: navega, abre ventana o menú, cambia la página, etc.

Detecta:
  - Botón sin efecto (clic y no pasa nada)
  - Botón que lleva a una página con error (404, 500...)
  - Ancla "#algo" cuyo destino no existe en la página
  - Botón que provoca errores de JavaScript o peticiones fallidas
  - Botón/enlace sin destino (href vacío, "#" o javascript:void(0))

No envía formularios: los botones de envío se listan aparte como "no probados"
para no mandar correos ni crear datos reales en la web.

Los botones repetidos en varias páginas (menú, pie...) se prueban una sola vez y se
informa de todas las páginas donde aparecen.

Uso:
    python qa_botones.py https://ejemplo.es/ --inseguro
    python qa_botones.py https://ejemplo.es/ --max-paginas 30 --salida ./resultados_botones
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urldefrag, urlparse

from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

EXT_NO_HTML = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".pdf", ".zip", ".doc",
               ".docx", ".xls", ".xlsx", ".mp4", ".mp3", ".css", ".js", ".xml")

# Marca los elementos accionables de la página y devuelve su descripción.
# Se ejecuta igual tras cada recarga, así el índice data-qa apunta siempre al mismo elemento.
JS_MARCAR = """
() => {
  const SEL = [
    'button', '[role=button]', 'input[type=button]', 'input[type=submit]',
    'input[type=image]', 'summary', '[onclick]',
    'a[href^="#"]', 'a[href^="javascript:"]', 'a:not([href])', 'a[href=""]',
    'a[class*=btn], a[class*=button], a[class*=boton], a[class*=cta]',
    '.elementor-button', '.wp-block-button__link'
  ].join(',');
  const vistos = new Set();
  const out = [];
  let i = 0;
  for (const el of document.querySelectorAll(SEL)) {
    if (vistos.has(el)) continue;
    vistos.add(el);
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const visible = r.width > 1 && r.height > 1 && cs.visibility !== 'hidden' && cs.display !== 'none';
    el.setAttribute('data-qa-idx', String(i));
    const texto = (el.innerText || el.value || el.getAttribute('aria-label') ||
                   el.getAttribute('title') || el.querySelector('img[alt]')?.alt || '').trim()
                   .replace(/\\s+/g, ' ').slice(0, 80);
    const form = el.closest('form');
    const tipo = (el.getAttribute('type') || '').toLowerCase();
    const esSubmit = !!form && (tipo === 'submit' || (el.tagName === 'BUTTON' && tipo === ''));
    out.push({
      idx: i, tag: el.tagName.toLowerCase(), texto, visible,
      href: el.getAttribute('href'), id: el.id || '',
      clase: (el.getAttribute('class') || '').split(/\\s+/).slice(0, 3).join('.'),
      esSubmit, enForm: !!form, disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      target: el.getAttribute('target') || '',
      anclaOk: (() => { const h = el.getAttribute('href') || '';
        if (el.tagName !== 'A' || h.length < 2 || h[0] !== '#') return true;
        const id = decodeURIComponent(h.slice(1));
        return !!(document.getElementById(id) || document.getElementsByName(id)[0]); })(),
    });
    i++;
  }
  return out;
}
"""

JS_HUELLA = "() => document.body ? document.body.innerHTML.length + '|' + document.body.innerHTML.slice(0, 4000).length + '|' + (document.documentElement.scrollTop|0) + '|' + document.querySelectorAll('[aria-expanded=true],.active,.open,.show,.is-active').length + '|' + [...document.querySelectorAll('dialog[open],[role=dialog],.modal,.popup')].filter(e=>e.offsetParent!==null).length : ''"

JS_ANCLA_EXISTE_OBSOLETO = """
(h) => { const id = decodeURIComponent(h.slice(1)); return !!(document.getElementById(id) ||
          document.getElementsByName(id)[0]); }
"""


@dataclass
class Hallazgo:
    tipo: str
    boton: str
    detalle: str
    paginas: list[str] = field(default_factory=list)


def normalizar(url: str) -> str:
    return urldefrag(url.strip())[0]


def clave_url(url: str) -> str:
    u = normalizar(url)
    return u if urlparse(u).path in ("", "/") else u.rstrip("/")


def host_base(url: str) -> str:
    h = urlparse(url).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def descr(b: dict) -> str:
    base = f"<{b['tag']}>"
    if b["clase"]:
        base += f" .{b['clase']}"
    return f'{base} "{b["texto"]}"' if b["texto"] else f"{base} (sin texto)"


def main() -> int:
    ap = argparse.ArgumentParser(description="QA de botones navegando como un usuario.")
    ap.add_argument("url")
    ap.add_argument("--max-paginas", type=int, default=60)
    ap.add_argument("--espera", type=float, default=1.2, help="Segundos tras cada clic")
    ap.add_argument("--inseguro", action="store_true", help="Ignorar errores de certificado")
    ap.add_argument("--salida", default="./resultados_botones")
    ap.add_argument("--ver", action="store_true", help="Mostrar el navegador")
    args = ap.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    base = host_base(args.url)
    hallazgos: dict[tuple, Hallazgo] = {}
    no_probados: dict[tuple, Hallazgo] = {}
    probados: dict[tuple, str] = {}      # clave del botón -> resultado ("ok" / tipo de fallo)
    paginas_vistas: list[str] = []
    n_botones = 0

    def registrar(destino: dict, clave: tuple, tipo: str, boton: str, detalle: str, pagina: str):
        h = destino.setdefault(clave, Hallazgo(tipo, boton, detalle))
        if pagina not in h.paginas:
            h.paginas.append(pagina)

    with sync_playwright() as pw:
        navegador = pw.chromium.launch(headless=not args.ver)
        ctx = navegador.new_context(ignore_https_errors=args.inseguro,
                                    viewport={"width": 1366, "height": 850},
                                    locale="es-ES")
        ctx.set_default_timeout(8000)
        page = ctx.new_page()

        # --- estado compartido que rellenan los listeners ---
        ev = {"respuestas": [], "errores_js": [], "dialogos": 0, "popups": []}
        page.on("response", lambda r: ev["respuestas"].append((r.status, r.url, r.request.is_navigation_request())))
        page.on("pageerror", lambda e: ev["errores_js"].append(str(e)[:160]))
        page.on("dialog", lambda d: (ev.__setitem__("dialogos", ev["dialogos"] + 1), d.dismiss()))
        ctx.on("page", lambda p: ev["popups"].append(p) if p != page else None)

        def reset():
            ev["respuestas"].clear(); ev["errores_js"].clear()
            ev["dialogos"] = 0
            for p in ev["popups"]:
                try: p.close()
                except PWError: pass
            ev["popups"].clear()

        def cargar(url: str) -> int | None:
            try:
                r = page.goto(url, wait_until="domcontentloaded", timeout=60000)
                try:
                    page.wait_for_load_state("load", timeout=30000)
                except (PWTimeout, PWError):
                    pass
                page.wait_for_timeout(500)
                return r.status if r else None
            except (PWTimeout, PWError):
                return None

        cola = deque([normalizar(args.url)])
        vistas = {clave_url(args.url)}
        print(f"Navegando {args.url} como un usuario (máx. {args.max_paginas} páginas)...")

        while cola and len(paginas_vistas) < args.max_paginas:
            url = cola.popleft()
            estado = cargar(url)
            if estado is None or estado >= 400:
                print(f"  [--] {url}  (no carga: {estado})")
                continue
            final = normalizar(page.url)
            if clave_url(final) in {clave_url(p) for p in paginas_vistas}:
                continue
            paginas_vistas.append(final)
            n_pag = len(paginas_vistas)

            # Nuevas páginas internas a visitar
            try:
                hrefs = page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
            except PWError:
                hrefs = []
            for h in hrefs:
                if not h.startswith(("http://", "https://")):
                    continue
                if host_base(h) != base or urlparse(h).path.lower().endswith(EXT_NO_HTML):
                    continue
                if clave_url(h) not in vistas:
                    vistas.add(clave_url(h))
                    cola.append(normalizar(h))

            # Botones de esta página
            try:
                botones = page.evaluate(JS_MARCAR)
            except PWError:
                botones = []
            nuevos = 0
            for b in botones:
                clave = (b["tag"], b["texto"], b["href"], b["id"], b["clase"])
                nombre = descr(b)
                if clave in probados:
                    # Repetido (menú, pie...): solo anotamos la página
                    for dic in (hallazgos, no_probados):
                        if clave in dic:
                            registrar(dic, clave, "", nombre, "", final)
                    continue
                if not b["visible"]:
                    continue   # copia oculta (p. ej. formulario duplicado): no cuenta como "visto"
                probados[clave] = "pendiente"
                n_botones += 1
                nuevos += 1

                if b["esSubmit"]:
                    probados[clave] = "submit"
                    registrar(no_probados, clave, "No probado (envía un formulario)", nombre,
                              "Revisar a mano con datos de prueba", final)
                    continue
                if b["disabled"]:
                    probados[clave] = "disabled"
                    continue

                href = b["href"]
                # Sin destino evidente
                if b["tag"] == "a" and (href is None or href.strip() in ("", "#") or
                                        href.strip().lower().startswith("javascript:")):
                    sin_destino = True
                else:
                    sin_destino = False
                # Ancla interna cuyo destino no existe (comprobada en la misma carga)
                if not b["anclaOk"]:
                    registrar(hallazgos, clave, "Ancla sin destino", nombre,
                              f"El enlace {href} apunta a un id que no existe en la página", final)
                    probados[clave] = "fallo"
                    continue

                # tel:, mailto:... no hacen nada visible en un PC: solo se valida el valor
                if href and href.strip().lower().startswith(("tel:", "mailto:", "sms:", "whatsapp:")):
                    val = href.split(":", 1)[1].strip()
                    if not val:
                        registrar(hallazgos, clave, "Enlace tel:/mailto: vacío", nombre,
                                  f"href='{href}'", final)
                        probados[clave] = "fallo"
                    else:
                        probados[clave] = "ok"
                    continue

                espera_nav = (b["tag"] == "a" and not sin_destino and b["target"] != "_blank"
                              and href is not None and not href.startswith("#"))
                espera_popup = b["tag"] == "a" and b["target"] == "_blank" and not sin_destino

                # --- clic real, en una carga limpia para no arrastrar estado ---
                cargar(final)
                try:
                    page.evaluate(JS_MARCAR)
                except PWError:
                    pass
                reset()
                loc = page.locator(f'[data-qa-idx="{b["idx"]}"]').first
                try:
                    antes_url = page.url
                    antes = page.evaluate(JS_HUELLA)
                    loc.scroll_into_view_if_needed(timeout=3000)
                    loc.click(timeout=5000, no_wait_after=True)
                except (PWTimeout, PWError) as e:
                    motivo = str(e).split("\n")[0][:140]
                    registrar(hallazgos, clave, "No se puede hacer clic", nombre, motivo, final)
                    probados[clave] = "fallo"
                    continue
                t_clic = time.time()
                if espera_nav or espera_popup:
                    # La web puede ser lenta: esperamos a que de verdad navegue o abra algo
                    limite = t_clic + 20
                    while time.time() < limite:
                        page.wait_for_timeout(300)
                        if (espera_nav and clave_url(page.url) != clave_url(antes_url)) or                                 (espera_popup and ev["popups"]):
                            break
                    if espera_nav:
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=20000)
                        except (PWTimeout, PWError):
                            pass
                else:
                    page.wait_for_timeout(int(args.espera * 1000))
                t_efecto = time.time() - t_clic

                try:
                    despues_url = page.url
                    despues = page.evaluate(JS_HUELLA)
                except PWError:
                    despues_url, despues = page.url, antes  # la página se estaba navegando

                navego = clave_url(despues_url) != clave_url(antes_url) or \
                    despues_url.split("#")[0] != antes_url.split("#")[0]
                hash_cambio = despues_url != antes_url
                popup = bool(ev["popups"])
                hubo_efecto = navego or hash_cambio or popup or ev["dialogos"] > 0 or despues != antes

                problemas = []
                # Páginas con error alcanzadas por el clic
                for st, ru, es_nav in ev["respuestas"]:
                    if es_nav and st >= 400:
                        problemas.append(("Lleva a una página con error", f"HTTP {st} en {ru}"))
                for p in ev["popups"]:
                    try:
                        p.wait_for_load_state("domcontentloaded", timeout=5000)
                    except (PWTimeout, PWError):
                        pass
                for st, ru, es_nav in ev["respuestas"]:
                    if not es_nav and st >= 400 and not ru.endswith((".ico", ".map")):
                        problemas.append(("Petición fallida al hacer clic", f"HTTP {st} en {ru}"))
                for e in ev["errores_js"][:2]:
                    problemas.append(("Error de JavaScript al hacer clic", e))
                if hubo_efecto and (espera_nav or espera_popup) and t_efecto > 6:
                    problemas.append(("Aviso: respuesta lenta",
                                      f"Tarda unos {t_efecto:.0f} s en responder al clic"))
                if not hubo_efecto and not problemas:
                    problemas.append(("Botón sin efecto",
                                      "Sin destino (href vacío, # o javascript:)" if sin_destino
                                      else "Al hacer clic no navega, ni abre nada, ni cambia la página"))

                if problemas:
                    probados[clave] = "fallo"
                    for tipo, det in problemas:
                        registrar(hallazgos, (*clave, tipo), tipo, nombre, det, final)
                else:
                    probados[clave] = "ok"

                if clave_url(page.url) != clave_url(final):
                    cargar(final)

            print(f"  [{n_pag:>3}] {final}  ({len(botones)} elementos, {nuevos} nuevos probados)",
                  flush=True)

        navegador.close()

    # ---------------- informe ----------------
    salida = Path(args.salida)
    salida.mkdir(parents=True, exist_ok=True)
    lista = sorted(hallazgos.values(), key=lambda h: (h.tipo, h.boton))

    with open(salida / "botones.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["tipo", "boton", "detalle", "n_paginas", "paginas"])
        for h in lista + list(no_probados.values()):
            w.writerow([h.tipo, h.boton, h.detalle, len(h.paginas), " | ".join(h.paginas)])

    l = [f"# QA de botones - {args.url}", "",
         f"- Páginas recorridas: **{len(paginas_vistas)}**",
         f"- Botones distintos probados: **{n_botones - len(no_probados)}**",
         f"- Botones con fallo: **{len(lista)}**  |  No probados (envían formulario): "
         f"**{len(no_probados)}**", ""]
    por_tipo: dict[str, list[Hallazgo]] = {}
    for h in lista:
        por_tipo.setdefault(h.tipo, []).append(h)
    for tipo in sorted(por_tipo):
        l += [f"## {tipo} ({len(por_tipo[tipo])})", ""]
        for h in por_tipo[tipo]:
            ej = ", ".join(f"`{p}`" for p in h.paginas[:3])
            resto = f" y {len(h.paginas) - 3} más" if len(h.paginas) > 3 else ""
            l.append(f"- {h.boton} -> {h.detalle}")
            l.append(f"  en **{len(h.paginas)} página(s)**: {ej}{resto}")
        l.append("")
    if no_probados:
        l += [f"## No probados: botones de envío de formulario ({len(no_probados)})", ""]
        for h in no_probados.values():
            l.append(f"- {h.boton}  en {len(h.paginas)} página(s): `{h.paginas[0]}`")
        l.append("")
    if not lista:
        l.append("Sin fallos detectados en los botones.")
    (salida / "botones.md").write_text("\n".join(l), encoding="utf-8")

    print(f"\nRESUMEN: {len(paginas_vistas)} páginas, {n_botones} botones distintos, "
          f"{len(lista)} con fallo, {len(no_probados)} sin probar (formularios)")
    for tipo in sorted(por_tipo):
        print(f"  {len(por_tipo[tipo]):>4}  {tipo}")
    print(f"Informe: {salida / 'botones.md'}\nCSV:     {salida / 'botones.csv'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
