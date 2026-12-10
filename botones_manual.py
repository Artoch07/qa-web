# -*- coding: utf-8 -*-
"""
botones_manual.py - Prueba de botones guiada por el usuario (la usa app_qa.py).

Abre un Chromium visible. En cada página marca los botones detectados (recuadro
azul). El usuario hace clic donde quiera y, tras cada clic, se comprueba solo si
funcionó: navega, abre algo o cambia la página, sin errores 4xx/5xx ni de JS.
El botón queda en verde (funciona) o rojo (falla) también en las demás páginas.

Mismos criterios que qa_botones.py, pero aquí el que hace clic es el usuario: los
formularios solo se envían si él decide pulsarlos.
"""

from __future__ import annotations

import time

from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

# Las marcas se dibujan en una capa aparte fuera de <body>: así no alteran la
# "huella" del body con la que se detecta si el clic cambió algo.
JS_CAPA = r"""
(() => {
  if (window.top !== window || window.__qaCapa) return;
  window.__qaCapa = true;
  const SEL = ['button', '[role=button]', 'input[type=button]', 'input[type=submit]',
    'input[type=image]', 'summary', '[onclick]', 'a[href^="#"]', 'a[href^="javascript:"]',
    'a:not([href])', 'a[href=""]', 'a[class*=btn]', 'a[class*=button]', 'a[class*=boton]',
    'a[class*=cta]', '.elementor-button', '.wp-block-button__link'].join(',');
  const PROBABLE = SEL + ',a[href]';   // cualquier enlace que se pulse también se comprueba
  const COLOR = {ok: '#16a34a', fallo: '#dc2626', aviso: '#f59e0b'};
  let resultados = {}, capa = null, barra = null;

  const visible = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const texto = el => (el.innerText || el.value || el.getAttribute('aria-label') ||
    el.getAttribute('title') || el.querySelector('img[alt]')?.alt || '').trim().replace(/\s+/g, ' ').slice(0, 80);
  const clave = el => [el.tagName.toLowerCase(), texto(el), el.getAttribute('href') || '', el.id || ''].join('|');
  window.__qaHuella = () => document.body ? [document.body.innerHTML.length,
    document.documentElement.scrollTop | 0,
    document.querySelectorAll('[aria-expanded=true],.active,.open,.show,.is-active').length,
    [...document.querySelectorAll('dialog[open],[role=dialog],.modal,.popup')].filter(e => e.offsetParent !== null).length
  ].join('|') : '';

  function asegurarCapa() {
    if (capa && capa.isConnected) return;
    capa = document.createElement('qa-capa');
    capa.style.cssText = 'position:absolute;left:0;top:0;width:0;height:0;z-index:2147483646;pointer-events:none';
    barra = document.createElement('div');
    barra.style.cssText = 'position:fixed;left:12px;bottom:12px;z-index:2147483647;background:#111827;color:#fff;' +
      'font:13px/1.4 system-ui;padding:8px 12px;border-radius:8px;box-shadow:0 4px 14px rgba(0,0,0,.35);pointer-events:none';
    document.documentElement.append(capa, barra);
  }

  async function pintar() {
    if (!document.body) return;
    asegurarCapa();
    try { resultados = await window.qaEstado(); } catch (e) {}
    capa.textContent = '';
    let n = 0, ok = 0, ko = 0;
    for (const el of document.querySelectorAll(SEL)) {
      if (!visible(el)) continue;
      n++;
      const res = resultados[clave(el)];
      if (res === 'ok') ok++; if (res === 'fallo') ko++;
      const enForm = !!el.closest('form') && ['submit', ''].includes((el.getAttribute('type') || '').toLowerCase())
                     && el.tagName !== 'A';
      const r = el.getBoundingClientRect(), b = document.createElement('div');
      const color = COLOR[res] || (enForm ? '#f59e0b' : '#2563eb');
      b.style.cssText = `position:absolute;left:${r.left + scrollX - 3}px;top:${r.top + scrollY - 3}px;` +
        `width:${r.width + 6}px;height:${r.height + 6}px;border:2px ${res ? 'solid' : 'dashed'} ${color};border-radius:4px`;
      capa.appendChild(b);
    }
    barra.innerHTML = `<b>QA botones</b> · ${n} en esta página · <span style="color:#4ade80">${ok} funcionan</span>` +
      ` · <span style="color:#f87171">${ko} fallan</span><br><span style="opacity:.75">Azul: sin probar · ` +
      `Naranja: envía formulario (cuidado) · Haz clic en los que quieras probar</span>`;
  }

  // --- desplegables: el elemento abre un submenú (por hover o por clic) en vez de navegar ---
  const vistoDe = el => { if (!el) return false; const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    return r.width > 1 && r.height > 1 && cs.visibility !== 'hidden' && cs.display !== 'none' && +cs.opacity > 0.05; };
  function submenuDe(el) {
    const ids = (el.getAttribute('aria-controls') || '').split(/\s+/).filter(Boolean);
    const cands = ids.map(id => document.getElementById(id));
    const li = el.closest('li,.menu-item,.dropdown,[class*=has-children],[class*=has-submenu],[class*=has-dropdown]');
    if (li) cands.push(...li.querySelectorAll(':scope > ul, :scope > .sub-menu, :scope > .dropdown-menu, ' +
      ':scope > [role=menu], :scope > div > ul, :scope > .elementor-nav-menu--dropdown'));
    const sig = el.nextElementSibling;
    if (sig && /^(UL|DIV|NAV)$/.test(sig.tagName)) cands.push(sig);
    if (el.tagName === 'SUMMARY') cands.push(...[...el.parentElement.children].filter(c => c !== el));
    return cands.find(c => c && !c.contains(el)) || null;
  }
  const esDesplegable = (el, sub) => !!sub || el.hasAttribute('aria-haspopup') || el.hasAttribute('aria-expanded') ||
    el.tagName === 'SUMMARY' || /dropdown|submenu|sub-menu|sub-arrow|has-children|menu-toggle|hamburger/i
      .test((el.getAttribute('class') || '') + ' ' + (el.parentElement?.getAttribute('class') || ''));
  let ultimo = null;   // en variable JS y no en el DOM: marcarlo cambiaría la huella del clic
  window.__qaDespues = () => ultimo ? {sub: vistoDe(ultimo.sub), exp: ultimo.el.getAttribute('aria-expanded')} : null;

  window.__qaAviso = (res, msg) => {
    asegurarCapa();
    const t = document.createElement('div');
    t.textContent = (res === 'ok' ? '✔ ' : res === 'fallo' ? '✖ ' : '⚠ ') + msg;
    t.style.cssText = `position:fixed;right:16px;top:16px;z-index:2147483647;max-width:420px;background:${COLOR[res]};` +
      'color:#fff;font:600 14px/1.4 system-ui;padding:10px 14px;border-radius:8px;box-shadow:0 4px 14px rgba(0,0,0,.35)';
    document.documentElement.appendChild(t);
    setTimeout(() => t.remove(), 4500);
    pintar();
  };

  document.addEventListener('click', e => {
    const el = e.target.closest && e.target.closest(PROBABLE);
    if (!el) return;
    const href = el.getAttribute('href');
    const tipo = (el.getAttribute('type') || '').toLowerCase();
    let anclaOk = true;
    if (el.tagName === 'A' && href && href.length > 1 && href[0] === '#') {
      const id = decodeURIComponent(href.slice(1));
      anclaOk = !!(document.getElementById(id) || document.getElementsByName(id)[0]);
    }
    const sub = submenuDe(el);
    ultimo = {el, sub};
    window.qaClic({clave: clave(el), tag: el.tagName.toLowerCase(), texto: texto(el), href,
      desplegable: esDesplegable(el, sub), tieneSub: !!sub, subAntes: vistoDe(sub),
      expAntes: el.getAttribute('aria-expanded'),
      target: el.getAttribute('target') || '', anclaOk, huella: window.__qaHuella(), url: location.href,
      esSubmit: !!el.closest('form') && (tipo === 'submit' || (el.tagName === 'BUTTON' && tipo === ''))});
  }, true);

  setInterval(pintar, 1200);
  addEventListener('scroll', () => requestAnimationFrame(pintar), {passive: true});
  if (document.readyState !== 'loading') pintar(); else addEventListener('DOMContentLoaded', pintar);
})();
"""


def lanzar_navegador(pw, headless: bool = True):
    """Usa el navegador que ya tenga el ordenador (así el programa empaquetado no tiene que
    llevar uno de 700 MB): primero Chrome, si no Edge (viene con Windows) y, en último
    caso, el Chromium que instala Playwright."""
    for canal in ("chrome", "msedge"):
        try:
            return pw.chromium.launch(channel=canal, headless=headless)
        except PWError:
            continue
    return pw.chromium.launch(headless=headless)


def nombre_boton(i: dict) -> str:
    return f'<{i["tag"]}> "{i["texto"]}"' if i["texto"] else f'<{i["tag"]}> (sin texto)'


def sin_ancla(url: str) -> str:
    return url.split("#")[0].rstrip("/")


def evaluar_clic(c: dict, ev: dict, pagina, pagina_activa) -> tuple[str, list[str]]:
    """Espera el efecto del clic `c` y devuelve (resultado, problemas)."""
    i, href = c["info"], (c["info"]["href"] or "").strip()
    if not i["anclaOk"]:
        return "fallo", [f"Ancla sin destino: {href} apunta a un id que no existe en la página"]
    if href.lower().startswith(("tel:", "mailto:", "sms:", "whatsapp:")):
        return ("ok", []) if href.split(":", 1)[1].strip() else ("fallo", [f"Enlace vacío: {href}"])

    sin_destino = i["tag"] == "a" and (href in ("", "#") or href.lower().startswith("javascript:"))
    espera_nav = i["tag"] == "a" and not sin_destino and i["target"] != "_blank" and not href.startswith("#")
    espera_pop = i["tag"] == "a" and not sin_destino and i["target"] == "_blank"
    espera = 15 if (espera_nav or espera_pop or i["esSubmit"]) else 1.5
    if i.get("desplegable") and espera_nav:
        espera = 2.5   # un desplegable con enlace puede navegar o solo abrir el submenú: no esperar 15 s
    limite = c["t"] + espera
    while time.time() < limite:
        pagina_activa.wait_for_timeout(250)
        if (espera_nav and sin_ancla(pagina.url) != sin_ancla(i["url"])) or \
           (espera_pop and len(ev["popups"]) > c["n_pop"]):
            pagina_activa.wait_for_timeout(800)   # deja llegar la respuesta y los errores de la página nueva
            break
    t_efecto = time.time() - c["t"]

    try:
        despues = pagina.evaluate("() => window.__qaHuella ? window.__qaHuella() : ''")
    except PWError:
        despues = None   # se estaba navegando: cuenta como cambio
    # un "#" vacío al final (href="#") no es navegar: solo ensucia la URL
    navego = pagina.url.rstrip("#") != i["url"].rstrip("#")
    desp = None
    if i.get("desplegable") and not navego:
        try:
            desp = pagina.evaluate("() => window.__qaDespues ? window.__qaDespues() : null")
        except PWError:
            pass
    popups = ev["popups"][c["n_pop"]:]
    hubo_efecto = navego or popups or ev["dialogos"] > c["n_dlg"] or despues != i["huella"]

    problemas = []
    for st, url, es_nav in ev["respuestas"][c["n_resp"]:]:
        if es_nav and st >= 400:
            problemas.append(f"Lleva a una página con error: HTTP {st} en {url}")
        elif not es_nav and st >= 400 and not url.endswith((".ico", ".map")):
            problemas.append(f"Petición fallida al hacer clic: HTTP {st} en {url}")
    problemas += [f"Error de JavaScript: {e}" for e in ev["errores_js"][c["n_err"]:][:2]]
    if i.get("desplegable") and not navego and not popups and not problemas:
        # No lleva a ningún sitio y es lo normal: funciona si su submenú se ve, sea porque se
        # abrió al pasar el ratón (ya visible al hacer clic) o por el propio clic.
        abre = i["subAntes"] or bool(desp and (desp["sub"] or desp["exp"] != i["expAntes"])) \
            or despues != i["huella"]
        if abre:
            return "ok", ["Desplegable: abre su submenú"]
        if i["tieneSub"]:
            return "fallo", ["Desplegable: su submenú no se abre ni al pasar el ratón ni al hacer clic"]
        return "aviso", ["Parece un desplegable, pero no se ha visto abrirse nada: revísalo a mano"]
    if not hubo_efecto and not problemas:
        problemas.append("Sin destino (href vacío, # o javascript:)" if sin_destino
                         else "Al hacer clic no navega, ni abre nada, ni cambia la página")
    if problemas:
        return "fallo", problemas
    if t_efecto > 6 and (espera_nav or espera_pop):
        return "aviso", [f"Funciona, pero tarda unos {t_efecto:.0f} s en responder"]
    return "ok", []


def probar_a_mano(url: str, inseguro: bool, resultados: dict, parar, log,
                  headless: bool = False, guion=None) -> None:
    """Bucle de la sesión. `resultados` (clave -> dict) se va rellenando en vivo.
    Termina cuando `parar()` es True o el usuario cierra el navegador.
    `guion` (solo para tests): lista de funciones(page) que hacen de usuario, una por pausa."""
    guion = list(guion or [])
    clics: list[dict] = []
    ev = {"respuestas": [], "errores_js": [], "dialogos": 0, "popups": []}

    with sync_playwright() as pw:
        nav = lanzar_navegador(pw, headless)
        ctx = nav.new_context(viewport=None, ignore_https_errors=inseguro, locale="es-ES")

        def al_clic(origen, info):
            # Aquí no se puede llamar a Playwright: solo se anota y se evalúa en el bucle
            clics.append({"t": time.time(), "info": info, "pagina": origen["page"],
                          "n_resp": len(ev["respuestas"]), "n_err": len(ev["errores_js"]),
                          "n_dlg": ev["dialogos"], "n_pop": len(ev["popups"])})

        def dialogo(d):
            ev["dialogos"] += 1
            d.dismiss()

        def nueva_pagina(p):
            p.on("pageerror", lambda e: ev["errores_js"].append(str(e)[:160]))
            p.on("dialog", dialogo)
            if ctx.pages and p != ctx.pages[0]:
                ev["popups"].append(p)

        ctx.expose_binding("qaClic", al_clic)
        ctx.expose_function("qaEstado", lambda: {k: v["resultado"] for k, v in resultados.items()})
        ctx.add_init_script(JS_CAPA)
        ctx.on("page", nueva_pagina)
        ctx.on("response", lambda r: ev["respuestas"].append(
            (r.status, r.url, r.request.is_navigation_request())))

        principal = ctx.new_page()
        try:
            principal.goto(url, wait_until="domcontentloaded", timeout=60000)
        except PWError as e:
            log(f"No se pudo abrir {url}: {str(e).splitlines()[0]}")
        log("Navegador abierto: haz clic en los botones que quieras probar.")

        while not parar():
            vivas = [p for p in ctx.pages if not p.is_closed()]
            if not vivas:
                break   # el usuario cerró el navegador
            try:
                if not clics:
                    vivas[0].wait_for_timeout(200)   # también despacha los eventos de Playwright
                    if guion and not clics:
                        guion.pop(0)(vivas[0])
                    continue
                c = clics.pop(0)
                pag = c["pagina"]
                res, problemas = evaluar_clic(c, ev, pag, pag if not pag.is_closed() else vivas[0])
            except PWError:
                continue   # página cerrada a mitad de comprobación
            i = c["info"]
            nombre = nombre_boton(i)
            msg = "; ".join(problemas) or "Funciona"
            if i["esSubmit"]:
                msg += " (envió un formulario)"
            r = resultados.setdefault(i["clave"], {"boton": nombre, "pagina": i["url"], "veces": 0})
            r.update(resultado=res, detalle=msg, veces=r["veces"] + 1, hora=time.strftime("%H:%M:%S"))
            log(f"  {res.upper():5} {nombre} -> {msg}")
            for p in ev["popups"][c["n_pop"]:]:   # pestañas nuevas abiertas por el clic: ya comprobadas
                if not p.is_closed():
                    p.close()
            try:
                if not pag.is_closed():
                    pag.evaluate("([r, m]) => window.__qaAviso && window.__qaAviso(r, m)",
                                 [res, f"{nombre}: {msg}"])
            except PWError:
                pass
        try:
            nav.close()
        except PWError:
            pass
