# -*- coding: utf-8 -*-
"""
enviar_formularios.py - Envía de verdad cada formulario con datos de prueba (lo usa app_qa.py
solo si el usuario marca «Enviar formularios de prueba»: al cliente le llegan correos reales).

Cada formulario distinto se envía una sola vez. Solo se rellenan los campos visibles (los
ocultos son trampas antispam). Con captcha no se intenta: se pide probarlo a mano.
El resultado se decide por lo que contesta el servidor y por el mensaje que enseña la web.
"""

from __future__ import annotations

import json
import re
import time
from urllib.parse import urlparse

from playwright.sync_api import Error as PWError
from playwright.sync_api import sync_playwright

import botones_manual
import qa_web

MAX_FORMULARIOS = 10
NOMBRE = "Prueba QA Web"
EMAIL = "prueba-qa@example.com"
TELEFONO = "600000000"
MENSAJE = "MENSAJE DE PRUEBA enviado automáticamente por QA Web para comprobar el formulario. Puede ignorarse."
RE_OK = re.compile(r"gracias|enviad[oa]|recibid[oa]|thank|success|éxito|correctamente|nos pondremos en contacto",
                   re.I)
RE_ERROR = re.compile(r"no se ha podido|ha habido un (?:error|problema)|ha ocurrido un error|error al enviar|"
                      r"int[ée]ntalo (?:de nuevo|más tarde)|failed to send|there was an error|could not be sent",
                      re.I)

# Índice del formulario cuyos campos coinciden con los del análisis (el orden puede cambiar con JS)
JS_BUSCAR = """(nombres) => [...document.forms].findIndex(f =>
  nombres.every(n => f.querySelector(`[name="${CSS.escape(n)}"], #${CSS.escape(n)}`)))"""

JS_RELLENAR = """(f, d) => {
  const vis = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                    && getComputedStyle(el).visibility !== 'hidden';
  const radios = new Set(), sinRellenar = [];
  for (const el of f.querySelectorAll('input, textarea, select')) {
    const t = (el.type || '').toLowerCase(), n = (el.name || el.id || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(t) || el.disabled) continue;
    // las casillas obligatorias a veces van ocultas tras un dibujo: esas sí se marcan
    if (t === 'checkbox') { if (vis(el) || el.required) el.checked = true; }
    else if (!vis(el)) continue;   // campo trampa (honeypot): se deja vacío
    else if (t === 'radio') { if (!radios.has(el.name)) { radios.add(el.name); el.checked = true; } }
    else if (el.tagName === 'SELECT') {
      const o = [...el.options].find(o => o.value && !o.disabled); if (o) el.value = o.value;
    }
    else if (t === 'file') { if (el.required) sinRellenar.push(el.name || 'archivo'); continue; }
    else if (el.tagName === 'TEXTAREA') el.value = d.mensaje;
    else if (t === 'email' || /mail|correo/.test(n)) el.value = d.email;
    else if (t === 'tel' || /tel|phone|movil|móvil/.test(n)) el.value = d.telefono;
    else if (t === 'number' || t === 'range') el.value = el.min || '1';
    else if (t === 'date') el.value = new Date().toISOString().slice(0, 10);
    else if (t === 'url') el.value = 'https://example.com';
    else el.value = d.nombre;
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  const malos = [...f.querySelectorAll('input, textarea, select')].filter(e => !e.checkValidity())
    .map(e => e.name || e.id || e.type);
  return {sinRellenar, malos};
}"""


def clasificar(respuestas: list[tuple[int, str]], texto: str, navego: bool) -> tuple[str, str]:
    """('ok' | 'falla' | 'dudoso', motivo) a partir de las respuestas POST del servidor
    (estado, cuerpo) y el texto de la página tras enviar."""
    for estado, cuerpo in respuestas:
        if estado >= 400:
            return "falla", f"El servidor respondió HTTP {estado} al enviar"
        try:
            j = json.loads(cuerpo)
        except ValueError:
            continue
        if isinstance(j, dict):
            st = str(j.get("status", "")).lower()
            if st == "mail_failed":   # Contact Form 7: se guarda pero el correo no sale
                return "falla", "La web dice que lo ha recibido pero el correo no se ha enviado (mail_failed)"
            if st in ("validation_failed", "spam", "aborted"):
                return "dudoso", f"El formulario rechazó los datos de prueba ({st}): pruébalo a mano"
            if j.get("success") is False:
                return "falla", "El servidor contestó que el envío ha fallado"
    if RE_ERROR.search(texto):
        return "falla", f"La web muestra un error: «{RE_ERROR.search(texto).group(0)}»"
    if RE_OK.search(texto):
        return "ok", f"Enviado: la web muestra «{RE_OK.search(texto).group(0)}»"
    if not respuestas and not navego:
        return "falla", "Al pulsar enviar no se envía nada"
    return "dudoso", "Se envió pero no se ve ningún mensaje de confirmación: comprueba si llegó el correo"


def enviar_todos(formularios: list[dict], inseguro: bool, log, headless: bool = True) -> list[dict]:
    """Envía cada formulario ({"pagina","nombres","nombre","firma"}) y devuelve uno por formulario:
    {"pagina","nombre","firma","resultado","motivo"}."""
    hechos = []
    with sync_playwright() as pw:
        nav = botones_manual.lanzar_navegador(pw, headless=headless)
        try:
            for i, x in enumerate(formularios[:MAX_FORMULARIOS], 1):
                log(f"  Formulario {i}/{min(len(formularios), MAX_FORMULARIOS)}: {x['nombre']} en {x['pagina']}")
                ctx = nav.new_context(ignore_https_errors=inseguro, user_agent=qa_web.NAVEGADOR)
                try:
                    resultado, motivo = enviar_uno(ctx.new_page(), x)
                except PWError as e:   # uno que falle no para los demás
                    resultado, motivo = "dudoso", f"No se pudo probar: {str(e).splitlines()[0][:120]}"
                finally:
                    ctx.close()
                log(f"    -> {motivo}")
                hechos.append({**{k: x[k] for k in ("pagina", "nombre", "firma")},
                               "resultado": resultado, "motivo": motivo})
        finally:
            nav.close()
    return hechos


def enviar_uno(pagina, x: dict) -> tuple[str, str]:
    pagina.goto(x["pagina"], wait_until="load", timeout=30000)
    pagina.wait_for_timeout(3000)   # algunos antispam rechazan lo que se envía nada más cargar
    idx = pagina.evaluate(JS_BUSCAR, x["nombres"])
    if idx < 0:
        return "dudoso", "El formulario ya no está en la página"
    form = pagina.locator("form").nth(idx)
    if qa_web.RE_CAPTCHA.search(pagina.content()):
        return "dudoso", "Tiene captcha: no se puede enviar automáticamente, pruébalo a mano"
    r = form.evaluate(JS_RELLENAR, {"nombre": NOMBRE, "email": EMAIL, "telefono": TELEFONO, "mensaje": MENSAJE})
    if r["sinRellenar"] or r["malos"]:
        return "dudoso", f"No se pudo rellenar solo: {', '.join((r['sinRellenar'] + r['malos'])[:4])}"
    host = urlparse(x["pagina"]).netloc
    posts = []
    pagina.on("response", lambda resp: posts.append(resp) if resp.request.method == "POST"
              and urlparse(resp.url).netloc == host else None)   # fuera analítica de terceros
    antes = pagina.url
    lineas_antes = set(pagina.inner_text("body").splitlines())
    boton = form.locator("[type=submit], button:not([type=button]):not([type=reset])")
    if boton.count():
        boton.first.click(timeout=10000)
    else:
        form.evaluate("f => f.requestSubmit()")
    fin = time.monotonic() + 10   # espera a la respuesta y al mensaje (máx. 10 s)
    while time.monotonic() < fin:
        pagina.wait_for_timeout(500)
        try:   # solo lo que ha aparecido al enviar: un «gracias» que ya estaba no cuenta
            texto = "\n".join(l for l in pagina.inner_text("body", timeout=2000).splitlines()
                              if l not in lineas_antes)
        except PWError:
            texto = ""
        if posts and (RE_OK.search(texto) or RE_ERROR.search(texto)):
            break
    respuestas = []
    for p in posts:
        try:
            respuestas.append((p.status, p.text()[:5000]))
        except PWError:
            respuestas.append((p.status, ""))
    return clasificar(respuestas, texto, pagina.url != antes)
