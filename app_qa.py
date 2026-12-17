#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
app_qa.py - Interfaz visual para qa_web.py.

Pones una URL, la app rastrea la web (enlaces rotos, imágenes, lorem ipsum,
encabezados), te enseña los fallos en pantalla, te hace un recorrido visual por
los más importantes (captura de la página con el elemento marcado en rojo) y te
deja descargar el informe en Excel (.xlsx) y Markdown (.md).

Cada análisis se guarda en resultados_app/<web>_<fecha>/resultado.json: aparece en
el historial, se puede volver a analizar (y comparar con el anterior) o
recomprobar un solo fallo tras arreglarlo en la web. La interfaz está en app_qa.html.

Uso:
    python app_qa.py            -> abre http://127.0.0.1:8765 en el navegador
    python app_qa.py --puerto 9000
"""

from __future__ import annotations

import argparse
import json
import re
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

import actualizador
import botones_manual
import enviar_formularios
import qa_web
import seguridad_web

AQUI = Path(__file__).resolve().parent
EMPAQUETADO = getattr(sys, "frozen", False)   # True cuando se ejecuta como "QA Web.exe"
# Dentro del .exe, app_qa.html va en la carpeta interna que crea PyInstaller
RECURSOS = Path(getattr(sys, "_MEIPASS", AQUI))


def carpeta_documentos() -> Path:
    """La carpeta Documentos real de Windows (puede estar en OneDrive)."""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf)   # 5 = CSIDL_PERSONAL
        if buf.value:
            return Path(buf.value)
    except (AttributeError, OSError):
        pass
    return Path.home() / "Documents"


# En el programa empaquetado los análisis van a Documentos, donde siempre se puede escribir
RESULTADOS = carpeta_documentos() / "QA Web" if EMPAQUETADO else AQUI / "resultados_app"
MAX_PASOS_RECORRIDO = 10

# Un único análisis a la vez: estado compartido entre el hilo de trabajo y el servidor
TRABAJO: dict = {"estado": "libre", "log": [], "id": None}
CANDADO = threading.Lock()
CANDADO_JSON = threading.RLock()   # lectura-modificación-escritura de resultado.json
# Sesión de prueba de botones a mano (independiente del análisis)
BOTONES: dict = {"estado": "libre", "log": [], "resultados": {}, "salida": None, "parar": False}


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

COLOR_FILA = {"Urgente": "FDE2E1", "Revisar a mano": "F1F5F9", "Mejora": "FEF3C7", "Fallo": "FDE2E1", "Dudoso": "FEF3C7", "Aviso": "FEF3C7", "OK": "DCFCE7"}


def guardar_xlsx(ruta: Path, titulo: str, cab: list, filas: list, anchos: tuple) -> None:
    """Hoja con cabecera fija, filtros y la primera columna coloreada según gravedad."""
    wb = Workbook()
    ws = wb.active
    ws.title = titulo
    ws.append(cab)
    for f in filas:
        ws.append(f)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F2937")
    for fila in ws.iter_rows(min_row=2):
        if fila[0].value in COLOR_FILA:
            fila[0].fill = PatternFill("solid", fgColor=COLOR_FILA[fila[0].value])
        for c in fila:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    for i, ancho in enumerate(anchos):
        ws.column_dimensions[chr(65 + i)].width = ancho
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(ruta)




ESTADO_FALLO = {None: "Pendiente", True: "Corregido", False: "Sigue fallando"}


def estado_fallo(f: dict) -> str:
    rc = f.get("recheck")
    return ESTADO_FALLO[rc["corregido"] if rc else None]


def exportar_xlsx(datos: dict, ruta: Path) -> None:
    filas = []
    for f in datos["fallos"]:
        rc = f.get("recheck")
        filas.append([NIVEL[f["gravedad"]], estado_fallo(f) + (f" ({rc['hora']})" if rc else ""),
                      f["tipo"], f["detalle"], f["usuario"], f.get("arreglo", ""), len(f["paginas"]),
                      "\n".join(f["paginas"]), "Sí" if f.get("nuevo") else ""])
    guardar_xlsx(ruta, "Fallos", ["Nivel", "Estado", "Tipo", "Detalle", "Qué ve el usuario", "Cómo se arregla",
                                  "Nº páginas", "Páginas", "Nuevo"], filas,
                 (15, 22, 28, 60, 60, 60, 11, 60, 8))


def exportar_md(datos: dict, salida: Path) -> str:
    """informe.md de qa_web más las recomprobaciones y la comparación con el análisis anterior."""
    base = salida / "informe.md"
    md = [base.read_text(encoding="utf-8") if base.is_file() else f"# Informe QA - {datos['url']}"]
    extra = [f for f in datos["fallos"] if f.get("vista_en_recorrido")]
    if extra:
        md += ["", f"## {qa_web.TIPO_ERROR_SERVIDOR} (visto en el recorrido) ({len(extra)})", ""]
        md += [f"- `{f['paginas'][0]}` -> {f['detalle']}" for f in extra]
    rc = [f for f in datos["fallos"] if f.get("recheck")]
    if rc:
        md += ["", f"## Recomprobaciones ({len(rc)})", ""]
        for f in rc:
            r = f["recheck"]
            linea = f"- **{estado_fallo(f)}** ({r['fecha']} {r['hora']}) · {f['tipo']}: {f['detalle']}"
            if r["siguen"]:
                linea += "\n  sigue en: " + ", ".join(f"`{p}`" for p in r["siguen"][:5])
            md.append(linea)
    comp = datos.get("comparacion")
    if comp:
        md += ["", f"## Comparación con el análisis anterior ({comp['fecha_anterior']})", "",
               f"- Fallos nuevos: **{sum(1 for f in datos['fallos'] if f.get('nuevo'))}**",
               f"- Fallos que ya no aparecen: **{len(comp['desaparecidos'])}**"]
        md += [f"  - {d['tipo']}: {d['detalle']}" for d in comp["desaparecidos"]]
    sg = datos.get("seguridad")
    if sg:
        md += ["", f"## Seguridad: riesgo {sg['nivel']}", "", sg["veredicto"], ""]
        md += [f"- **{h['gravedad']}** · {h['titulo']}: {h['detalle']}" + (f" {h['arreglo']}" if h["arreglo"] else "")
               for h in sg["hallazgos"]]
        md += [f"- **CISA KEV** · {v['tecnologia']}: {v['total']} vulnerabilidades explotadas (" +
               ", ".join(c["id"] for c in v["cves"]) + "). Comprueba que tu versión esté parcheada." for v in sg["vulnerabilidades"]]
        md += [f"- **Noticia** · {n['tecnologia']}: [{n['titulo']}]({n['enlace']}) ({n['fecha']})" for n in sg["noticias"]]
    return "\n".join(md) + "\n"


NOMBRE_RES = {"ok": "OK", "fallo": "Fallo", "aviso": "Aviso"}


def exportar_botones(resultados: dict, url: str, salida: Path) -> None:
    lista = sorted(resultados.values(), key=lambda r: ("fallo", "aviso", "ok").index(r["resultado"]))
    guardar_xlsx(salida / "botones.xlsx", "Botones",
                 ["Resultado", "Botón", "Detalle", "Página", "Veces pulsado", "Hora"],
                 [[NOMBRE_RES[r["resultado"]], r["boton"], r["detalle"], r["pagina"], r["veces"],
                   r["hora"]] for r in lista], (10, 40, 70, 50, 9, 9))
    n = {k: sum(r["resultado"] == k for r in lista) for k in NOMBRE_RES}
    md = [f"# Prueba de botones a mano - {url}", "",
          f"- Botones probados: **{len(lista)}**",
          f"- Funcionan: **{n['ok']}**  |  Fallan: **{n['fallo']}**  |  Avisos: **{n['aviso']}**", ""]
    for k, titulo in (("fallo", "Fallan"), ("aviso", "Avisos"), ("ok", "Funcionan")):
        grupo = [r for r in lista if r["resultado"] == k]
        if grupo:
            md += [f"## {titulo} ({len(grupo)})", ""]
            md += [f"- {r['boton']} -> {r['detalle']}\n  en `{r['pagina']}`" for r in grupo]
            md.append("")
    (salida / "botones.md").write_text("\n".join(md), encoding="utf-8")


# ---------------------------------------------------------------------------
# Recorrido visual (Playwright)
# ---------------------------------------------------------------------------

# Busca el elemento del fallo en la página, lo marca en rojo y lo centra en pantalla.
JS_MARCAR = r"""
([modo, raw, etiqueta]) => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  let cands = [];
  if (modo === 'url') {
    const attrs = ['href', 'src', 'data-src', 'data-lazy-src'];
    cands = [...document.querySelectorAll('a,img,link,script,iframe,source')]
      .filter(el => attrs.some(a => el.getAttribute(a) !== null && el.getAttribute(a).trim() === raw));
  } else if (modo === 'lorem') {
    const re = /lorem\s+ipsum|dolor\s+sit\s+amet|consectetur\s+adipiscing/i;
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n; (n = w.nextNode());) if (re.test(n.textContent) && n.parentElement) cands.push(n.parentElement);
    if (!cands.length) cands = [...document.querySelectorAll('img[alt],img[title]')]
      .filter(i => re.test(i.alt + ' ' + i.title));
  } else if (modo === 'h1') {
    cands = [...document.querySelectorAll('h1')];
  }
  const vis = cands.filter(visible);
  const marcar = vis.length ? vis : [];
  marcar.forEach(el => {
    el.style.setProperty('outline', '4px solid #ef4444', 'important');
    el.style.setProperty('outline-offset', '3px', 'important');
    el.style.setProperty('background-color', 'rgba(239,68,68,.25)', 'important');
  });
  if (marcar.length) {
    // scroll instantáneo: con scroll suave la posición se leería antes de llegar
    document.documentElement.style.setProperty('scroll-behavior', 'auto', 'important');
    marcar[0].scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    const r = marcar[0].getBoundingClientRect();
    const b = document.createElement('div');
    b.textContent = etiqueta;
    b.style.cssText = 'position:absolute;z-index:2147483647;background:#ef4444;color:#fff;' +
      'font:bold 14px system-ui;padding:4px 10px;border-radius:6px;pointer-events:none;' +
      'box-shadow:0 2px 8px rgba(0,0,0,.4);' +
      `left:${Math.max(4, r.left + scrollX)}px;top:${Math.max(4, r.top + scrollY - 36)}px`;
    document.body.appendChild(b);
  }
  return {encontrados: cands.length, visibles: vis.length};
}
"""

PRIORIDAD = [  # (condición, modo de búsqueda) en orden de importancia
    (lambda x: x.tipo == qa_web.TIPO_ERROR_SERVIDOR, "nada"),
    (lambda x: x.tipo == "URL rota" and x.detalle.startswith("enlace"), "url"),
    (lambda x: x.tipo == "URL rota" and "imagen" in x.detalle.split(" ")[0], "url"),
    (lambda x: x.tipo == "URL rota", "url"),
    (lambda x: x.tipo == "Lorem ipsum", "lorem"),
    (lambda x: x.tipo == "Encabezados: h1 duplicado", "h1"),
    (lambda x: x.tipo == "Encabezados: falta h1", "nada"),
]


def elegir_pasos(fallos) -> list[tuple]:
    pasos, usados = [], set()
    for cond, modo in PRIORIDAD:
        for x in fallos:
            if id(x) not in usados and cond(x):
                usados.add(id(x))
                pasos.append((x, modo))
    return pasos[:MAX_PASOS_RECORRIDO]




def hacer_recorrido(fallos, inseguro: bool, salida: Path, log) -> tuple[list[dict], list]:
    """Capturas de los fallos más importantes. Devuelve (pasos, fallos nuevos vistos al
    abrir las páginas: errores intermitentes del servidor)."""
    from playwright.sync_api import Error as PWError
    from playwright.sync_api import sync_playwright

    pasos = elegir_pasos(fallos)
    if not pasos:
        return [], []
    carpeta = salida / "recorrido"
    carpeta.mkdir(parents=True, exist_ok=True)
    resultado, extra, con_error = [], [], set()
    # Playwright se crea dentro de este hilo: la API síncrona no se comparte entre hilos
    with sync_playwright() as pw:
        nav = botones_manual.lanzar_navegador(pw)
        ctx = nav.new_context(viewport={"width": 1280, "height": 800},
                              ignore_https_errors=inseguro, user_agent=qa_web.NAVEGADOR)
        pagina = ctx.new_page()
        for i, (x, modo) in enumerate(pasos, 1):
            log(f"  Recorrido {i}/{len(pasos)}: {x.tipo} en {x.pagina}")
            nota, error_srv = "", ""
            try:
                resp = pagina.goto(x.pagina, wait_until="load", timeout=30000)
                if resp and resp.status == 429:   # la web pide calma: un reintento tras esperar
                    pagina.wait_for_timeout(15000)
                    resp = pagina.goto(x.pagina, wait_until="load", timeout=30000)
                pagina.wait_for_timeout(800)
                try:
                    error_srv = qa_web.buscar_error_servidor(pagina.inner_text("body", timeout=3000))
                except PWError:
                    pass
                if not error_srv and resp and resp.status >= 500:
                    error_srv = f"HTTP {resp.status}"
                info = {"encontrados": 0, "visibles": 0}
                if modo != "nada" and not error_srv:
                    info = pagina.evaluate(JS_MARCAR, [modo, x.raw, x.tipo])
                    pagina.wait_for_timeout(400)
                if error_srv and x.tipo != qa_web.TIPO_ERROR_SERVIDOR:
                    nota = (f"Al abrir la página para la captura, el servidor mostró «{error_srv}» "
                            "en vez del contenido. Es un fallo real e intermitente (en el análisis la "
                            "página sí cargó): se ha añadido a la lista de fallos.")
                    if x.pagina not in con_error:
                        con_error.add(x.pagina)
                        extra.append(qa_web.Fallo(
                            x.pagina, qa_web.TIPO_ERROR_SERVIDOR,
                            f"La página mostró «{error_srv}» durante el recorrido (intermitente)",
                            usuario=qa_web.USUARIO_ERROR_SERVIDOR))
                elif resp and resp.status == 429:
                    nota = qa_web.MOTIVO_LIMITE
                elif modo == "nada" and x.tipo.startswith("Encabezados"):
                    nota = "Este fallo no se ve en pantalla: es la estructura interna de la página."
                elif modo != "nada" and not info["encontrados"]:
                    nota = "No se localizó el elemento (puede cargarse dinámicamente)."
                elif modo != "nada" and not info["visibles"]:
                    nota = ("El elemento existe pero está oculto (menú desplegable, versión móvil "
                            "o recurso sin parte visible como CSS/JS).")
                pagina.screenshot(path=str(carpeta / f"{i}.jpg"), type="jpeg", quality=75)
                img = f"/recorrido/{salida.name}/{i}.jpg"
            except PWError as e:
                nota, img = f"No se pudo abrir la página: {str(e).splitlines()[0][:120]}", ""
            resultado.append({"fallo_id": fallos.index(x), "tipo": x.tipo, "detalle": x.detalle,
                              "pagina": x.pagina, "error_servidor": error_srv,
                              "usuario": x.usuario or qa_web.USUARIO_ENCABEZADOS.get(x.tipo, ""),
                              "n_paginas": len(x.paginas or [x.pagina]), "nota": nota, "img": img})
        nav.close()
    return resultado, extra


# ---------------------------------------------------------------------------
# Análisis guardados (historial)
# ---------------------------------------------------------------------------

def a_dict(x, grav: str) -> dict:
    return {"gravedad": grav, "tipo": x.tipo, "detalle": x.detalle,
            "usuario": x.usuario or qa_web.USUARIO_ENCABEZADOS.get(x.tipo, ""),
            "paginas": x.paginas or [x.pagina], "raw": x.raw, "recheck": None}


def nombre_carpeta(url: str, prefijo: str = "") -> str:
    """<web>_<fecha>, sin caracteres que Windows no admite (p. ej. el ':' del puerto)."""
    web = re.sub(r"[^\w.\-]", "_", qa_web.host_base(url))
    return f"{prefijo}{web}_{time.strftime('%Y%m%d_%H%M%S')}"


def carpeta_de(id_: str) -> Path | None:
    """Carpeta de un análisis guardado; None si el id no es válido (evita salir de RESULTADOS)."""
    if not re.fullmatch(r"[\w.\-]+", id_ or ""):
        return None
    c = RESULTADOS / id_
    return c if (c / "resultado.json").is_file() else None


RE_EXCEPCION = re.compile(r"(No se pudo conectar): HTTPS?ConnectionPool.*")
NIVEL = {"Fallo": "Urgente", "Aviso": "Mejora", "Dudoso": "Revisar a mano"}


def al_dia(datos: dict) -> dict:
    """Aplica a un análisis guardado los niveles y explicaciones de esta versión."""
    for f in datos["fallos"]:
        # antes de la 1.0.5 un 429 (web saturada) se guardaba como enlace roto
        if f["tipo"] == "URL rota" and f["detalle"].endswith("HTTP 429"):
            f.update(tipo="URL dudosa", gravedad="Dudoso", usuario=qa_web.MOTIVO_LIMITE)
        if f["tipo"] == "URL rota" and "/cdn-cgi/" in f["detalle"]:
            f.update(tipo="URL dudosa", gravedad="Dudoso",
                     usuario="Es la protección de correo de Cloudflare: en el navegador funciona.")
        if f["tipo"] == "SEO: canonical a otro dominio":   # antes de la 1.0.5 saltaba al redirigir de dominio
            destino = qa_web.host_base(f["detalle"].split()[-1])
            if all(qa_web.host_base(p) == destino for p in f.get("paginas") or ["?"]):
                f.update(tipo="URL dudosa", gravedad="Dudoso",
                         usuario="Aviso falso de una versión anterior: el canonical es del mismo dominio.")
        if f["gravedad"] == "Fallo":
            f["gravedad"] = qa_web.GRAVEDAD_TIPO.get(f["tipo"], "Fallo")
        f["detalle"] = RE_EXCEPCION.sub(r"\1: el servidor no responde", f["detalle"])
        f["arreglo"] = qa_web.COMO_ARREGLAR.get(f["tipo"], "")
    if datos.get("recorrido"):   # los falsos fallos tampoco salen en el recorrido; `fallos` no se toca (índices)
        datos["recorrido"] = [p for p in datos["recorrido"] if datos["fallos"][p["fallo_id"]]["gravedad"] != "Dudoso"]
        for p in datos["recorrido"]:   # cada paso guarda su propia copia del detalle
            p["detalle"] = datos["fallos"][p["fallo_id"]]["detalle"]
    return datos


def leer(id_: str) -> dict | None:
    c = carpeta_de(id_)
    return al_dia(json.loads((c / "resultado.json").read_text(encoding="utf-8"))) if c else None


def guardar(datos: dict) -> None:
    with CANDADO_JSON:
        ruta = RESULTADOS / datos["id"] / "resultado.json"
        tmp = ruta.with_suffix(".tmp")
        tmp.write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(ruta)   # escritura atómica: un fallo a mitad no deja el JSON roto


def historial() -> list[dict]:
    out = []
    for c in RESULTADOS.glob("*/resultado.json"):
        try:
            d = al_dia(json.loads(c.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError):
            continue
        fs = d["fallos"]
        out.append({"id": d["id"], "url": d["url"], "fecha": d["fecha"],
                    "n_paginas": d["n_paginas"],
                    "fallos": sum(f["gravedad"] == "Fallo" for f in fs),
                    "dudosos": sum(f["gravedad"] == "Dudoso" for f in fs),
                    "avisos": sum(f["gravedad"] == "Aviso" for f in fs),
                    "corregidos": sum(bool(f["recheck"] and f["recheck"]["corregido"]) for f in fs)})
    # el id termina en _AAAAMMDD_HHMMSS: ordena al segundo aunque la fecha se muestre por minutos
    return sorted(out, key=lambda d: d["id"][-15:], reverse=True)


def clave_fallo(f: dict) -> tuple:
    return (f["tipo"], f["detalle"])


def comparar(datos: dict) -> None:
    """Marca los fallos nuevos y lista los que desaparecieron respecto al último análisis
    de la misma URL."""
    previos = [h for h in historial() if h["url"] == datos["url"] and h["id"] != datos["id"]]
    if not previos:
        return
    ant = leer(previos[0]["id"])
    claves_ant = {clave_fallo(f) for f in ant["fallos"]}
    claves = {clave_fallo(f) for f in datos["fallos"]}
    for f in datos["fallos"]:
        f["nuevo"] = clave_fallo(f) not in claves_ant
    datos["comparacion"] = {
        "id_anterior": ant["id"], "fecha_anterior": ant["fecha"],
        "desaparecidos": [{"tipo": f["tipo"], "detalle": f["detalle"]} for f in ant["fallos"]
                          if clave_fallo(f) not in claves]}


# ---------------------------------------------------------------------------
# Trabajo en segundo plano
# ---------------------------------------------------------------------------

def trabajar(url: str, max_paginas: int | None, inseguro: bool, sin_externas: bool, recorrido: bool,
             enviar: bool = False, seguridad: bool = True):
    def log(m: str):
        TRABAJO["log"].append(m)

    try:
        if inseguro:
            import urllib3
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        id_ = nombre_carpeta(url)
        salida = RESULTADOS / id_
        res = qa_web.analizar(url, max_paginas=max_paginas, inseguro=inseguro, salida=salida,
                              sin_externas=sin_externas, log=log)
        if not res:
            TRABAJO["estado"] = "error"
            return
        datos = {"id": id_, "url": url, "fecha": time.strftime("%Y-%m-%d %H:%M"),
                 "opciones": {"max_paginas": max_paginas, "inseguro": inseguro,
                              "sin_externas": sin_externas, "recorrido": recorrido,
                              "enviar_formularios": enviar, "seguridad": seguridad},
                 "tecnologia": res["tecnologia"], "formularios_enviados": [],
                 "n_paginas": res["n_paginas"], "n_urls": res["n_urls"],
                 "truncado": res["truncado"], "desglose": res["desglose"], "dominios": res["dominios"],
                 "fallos": [a_dict(x, "Fallo") for x in res["fallos"]]
                           + [a_dict(x, "Aviso") for x in res["avisos"]]
                           + [a_dict(x, "Dudoso") for x in res["dudosos"]],
                 "recorrido": [], "seguridad": None}
        if seguridad:
            try:
                datos["seguridad"] = seguridad_web.revisar(url, res["tecnologia"], inseguro, log)
            except Exception as e:   # la revisión de seguridad es un extra: si falla, el QA sigue
                log(f"No se pudo revisar la seguridad: {e}")
        guardar(datos)
        TRABAJO["id"] = id_   # la interfaz ya puede enseñar la tabla mientras se hace el recorrido
        if recorrido:
            TRABAJO["estado"] = "recorrido"
            log("Preparando el recorrido visual por los fallos más importantes...")
            pasos, extra = hacer_recorrido(res["fallos"], inseguro, salida, log)
            datos["recorrido"] = pasos
            for x in extra:
                datos["fallos"].append({**a_dict(x, "Fallo"), "vista_en_recorrido": True})
                log(f"  ¡Error del servidor visto en {x.pagina}! Añadido a los fallos.")
        if enviar:   # mismo estado que el recorrido: así nada cierra ni actualiza la app a medias
            TRABAJO["estado"] = "recorrido"
            log(f"Enviando {min(len(res['formularios']), enviar_formularios.MAX_FORMULARIOS)} "
                "formulario(s) con datos de prueba..." if res["formularios"] else "No hay formularios que enviar.")
            if res["formularios"]:
                datos["formularios_enviados"] = enviar_formularios.enviar_todos(res["formularios"], inseguro, log)
            for h in datos["formularios_enviados"]:
                if h["resultado"] != "ok":
                    tipo = "Formulario: el envío falla" if h["resultado"] == "falla" else \
                        "Formulario: no se pudo probar el envío"
                    x = qa_web.nuevo_fallo(h["pagina"], tipo, f"El {h['nombre']}: {h['motivo']}", raw=h["firma"])
                    datos["fallos"].append(a_dict(x, "Fallo" if h["resultado"] == "falla" else "Dudoso"))
        comparar(datos)
        guardar(datos)
        TRABAJO["estado"] = "hecho"
        log("Listo.")
    except Exception as e:  # el hilo no debe morir en silencio: el error se ve en la interfaz
        log(f"ERROR: {e}")
        log(traceback.format_exc())
        TRABAJO["estado"] = "error"


def recomprobar(id_: str, idxs: list[int]) -> dict | None:
    """Recomprueba varios fallos de un análisis de una vez (cada página se descarga una
    sola vez para todos). Devuelve {índice: fallo actualizado}."""
    datos = leer(id_)
    if not datos or not idxs or not all(0 <= i < len(datos["fallos"]) for i in idxs):
        return None
    idxs = list(dict.fromkeys(idxs))
    res = qa_web.recomprobar_varios([datos["fallos"][i] for i in idxs], datos["opciones"]["inseguro"],
                                    base=datos.get("dominios", ()))
    fecha, hora = time.strftime("%Y-%m-%d"), time.strftime("%H:%M")
    with CANDADO_JSON:   # releer dentro del candado: otra recomprobación pudo guardar entretanto
        datos = leer(id_)
        for i, r in zip(idxs, res):
            datos["fallos"][i]["recheck"] = {**r, "fecha": fecha, "hora": hora}
        guardar(datos)
    return {i: datos["fallos"][i] for i in idxs}


def sesion_botones(url: str, inseguro: bool):
    def log(m: str):
        BOTONES["log"].append(m)

    salida = RESULTADOS / nombre_carpeta(url, "botones_")
    try:
        botones_manual.probar_a_mano(url, inseguro, BOTONES["resultados"],
                                     lambda: BOTONES["parar"], log)
    except Exception as e:  # se guarda lo probado aunque el navegador falle
        log(f"ERROR: {e}")
        log(traceback.format_exc())
    if BOTONES["resultados"]:
        salida.mkdir(parents=True, exist_ok=True)
        exportar_botones(BOTONES["resultados"], url, salida)
        BOTONES["salida"] = salida
        log(f"Sesión terminada: {len(BOTONES['resultados'])} botones probados.")
    else:
        log("Sesión terminada sin botones probados.")
    BOTONES["estado"] = "hecho"


# ---------------------------------------------------------------------------
# Servidor HTTP
# ---------------------------------------------------------------------------

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class Manejador(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silencia el log de cada petición en consola
        pass

    def _enviar(self, cuerpo: bytes, tipo: str, codigo: int = 200, extra: dict | None = None):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(cuerpo)

    def _json(self, datos, codigo: int = 200):
        self._enviar(json.dumps(datos, ensure_ascii=False).encode(), "application/json", codigo)

    def _descarga(self, cuerpo: bytes, tipo: str, nombre: str):
        self._enviar(cuerpo, tipo, extra={"Content-Disposition": f'attachment; filename="{nombre}"'})

    def do_GET(self):
        u = urlparse(self.path)
        ruta, q = u.path, parse_qs(u.query)
        id_ = q.get("id", [""])[0]
        if ruta == "/":
            return self._enviar((RECURSOS / "app_qa.html").read_bytes(), "text/html; charset=utf-8")
        if ruta == "/api/estado":
            return self._json({
                "estado": TRABAJO["estado"], "log": TRABAJO["log"], "id": TRABAJO["id"],
                "botones": {"estado": BOTONES["estado"], "log": BOTONES["log"][-30:],
                            "resultados": list(BOTONES["resultados"].values()),
                            "descargas": bool(BOTONES["salida"])}})
        if ruta == "/api/historial":
            return self._json(historial())
        if ruta == "/api/version":
            if q.get("forzar"):   # botón "Buscar actualizaciones": volver a preguntar a GitHub
                _NUEVA.pop("info", None)
            try:
                nueva, error = nueva_version(), ""
            except Exception as e:   # la versión actual se enseña igual; el motivo real, al usuario
                traceback.print_exc()
                nueva, error = None, f"No se pudo comprobar si hay versión nueva: {e}"
            return self._json({"actual": actualizador.VERSION, "nueva": nueva, "error": error,
                               "puede": EMPAQUETADO and bool(actualizador.REPO)})
        if ruta == "/api/analisis":
            datos = leer(id_)
            return self._json(datos) if datos else self._json({"error": "No existe"}, 404)
        if ruta in ("/descargar/xlsx", "/descargar/md"):
            datos = leer(id_)
            if not datos:
                return self._json({"error": "No existe"}, 404)
            if ruta.endswith("md"):
                return self._descarga(exportar_md(datos, RESULTADOS / id_).encode(),
                                      "text/markdown; charset=utf-8", f"qa_{id_}.md")
            tmp = RESULTADOS / id_ / "fallos.xlsx"
            exportar_xlsx(datos, tmp)
            return self._descarga(tmp.read_bytes(), XLSX, f"qa_{id_}.xlsx")
        b = BOTONES["salida"]
        if b and ruta in ("/descargar/botones_xlsx", "/descargar/botones_md"):
            ext = ruta.rsplit("_", 1)[1]
            ruta_b = b / f"botones.{ext}"
            if ruta_b.is_file():
                return self._descarga(ruta_b.read_bytes(),
                                      XLSX if ext == "xlsx" else "text/markdown; charset=utf-8",
                                      f"{b.name}.{ext}")
        m = re.fullmatch(r"/recorrido/([\w.\-]+)/(\d+)\.jpg", ruta)
        if m and carpeta_de(m.group(1)):
            img = RESULTADOS / m.group(1) / "recorrido" / f"{m.group(2)}.jpg"
            if img.is_file():
                return self._enviar(img.read_bytes(), "image/jpeg")
        self._json({"error": "No encontrado"}, 404)

    def do_POST(self):
        ruta = urlparse(self.path).path
        if ruta == "/api/botones/parar":
            BOTONES["parar"] = True
            return self._json({"ok": True})
        try:
            datos = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self._json({"error": "Datos no válidos"}, 400)
        if ruta == "/api/latido":
            PESTANAS[str(datos.get("id", ""))[:40]] = time.monotonic()
            CICLO["adios"] = None
            return self._json({"ok": True})
        if ruta == "/api/adios":   # la pestaña se cierra (o recarga: volverá a latir enseguida)
            PESTANAS.pop(str(datos.get("id", ""))[:40], None)
            if not PESTANAS:
                CICLO["adios"] = time.monotonic()
            return self._json({"ok": True})
        if ruta == "/api/salir":
            if trabajando() and not datos.get("forzar"):
                return self._json({"error": "Hay un análisis en marcha"}, 409)
            threading.Timer(0.5, salir).start()
            return self._json({"ok": True})
        if ruta == "/api/actualizar":
            info = nueva_version()
            if not info:
                return self._json({"error": "No hay ninguna versión nueva"}, 400)
            if TRABAJO["estado"] in ("analizando", "recorrido") or BOTONES["estado"] == "activo":
                return self._json({"error": "Hay un análisis en marcha: espera a que termine"}, 409)
            try:
                actualizador.instalar(info["url"], actualizador.carpeta_programa(), os.getpid(),
                                      OPCIONES)
            except Exception as exc:   # sin internet, sin permisos, zip malo...: nada tocado
                return self._json({"error": f"No se pudo actualizar: {exc}"}, 500)
            threading.Timer(1.5, os._exit, [0]).start()   # deja contestar antes de cerrarse
            return self._json({"ok": True})
        if ruta == "/api/borrar":
            id_ = str(datos.get("id", ""))
            c = carpeta_de(id_)   # valida el id: solo carpetas de análisis dentro de RESULTADOS
            if not c:
                return self._json({"error": "No existe ese análisis"}, 404)
            if id_ == TRABAJO["id"] and TRABAJO["estado"] in ("analizando", "recorrido"):
                return self._json({"error": "Ese análisis está en marcha: espera a que termine"}, 409)
            with CANDADO_JSON:
                shutil.rmtree(c)
            return self._json({"ok": True})
        if ruta == "/api/recomprobar":
            try:
                idxs = [int(i) for i in datos.get("fallos", [])]
            except (ValueError, TypeError):
                return self._json({"error": "Datos no válidos"}, 400)
            try:
                res = recomprobar(str(datos.get("id", "")), idxs)
            except Exception as e:  # que la interfaz lo cuente en vez de quedarse sin respuesta
                traceback.print_exc()
                return self._json({"error": f"No se pudo recomprobar: {e}"}, 500)
            return self._json(res) if res else self._json({"error": "No existe ese fallo"}, 404)
        if ruta not in ("/api/analizar", "/api/botones"):
            return self._json({"error": "No encontrado"}, 404)
        try:
            url = str(datos.get("url", "")).strip()
            # sin max_paginas se analizan todas (qa_web pone un tope de seguridad)
            max_paginas = int(datos["max_paginas"]) if datos.get("max_paginas") else None
        except (ValueError, TypeError):
            return self._json({"error": "Datos no válidos"}, 400)
        if not re.match(r"^https?://", url):
            url = "https://" + url
        if not urlparse(url).netloc:
            return self._json({"error": "URL no válida"}, 400)
        if ruta == "/api/botones":
            with CANDADO:
                if BOTONES["estado"] == "activo":
                    return self._json({"error": "Ya hay una sesión de botones abierta"}, 409)
                BOTONES.update(estado="activo", log=[], resultados={}, salida=None, parar=False)
            threading.Thread(target=sesion_botones, daemon=True,
                             args=(url, bool(datos.get("inseguro")))).start()
            return self._json({"ok": True, "url": url})
        with CANDADO:
            if TRABAJO["estado"] in ("analizando", "recorrido"):
                return self._json({"error": "Ya hay un análisis en marcha"}, 409)
            TRABAJO.update(estado="analizando", log=[], id=None)
        threading.Thread(target=trabajar, daemon=True, args=(
            url, max_paginas, bool(datos.get("inseguro")), bool(datos.get("sin_externas")),
            bool(datos.get("recorrido", True)), bool(datos.get("enviar_formularios")),
            bool(datos.get("seguridad", True)))).start()
        self._json({"ok": True, "url": url})



def ruta_chrome() -> str | None:
    """chrome.exe si está instalado (registro de Windows o carpetas habituales)."""
    try:
        import winreg
        for raiz in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(raiz, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                    ruta = winreg.QueryValue(k, None)
                if ruta and Path(ruta).is_file():
                    return ruta
            except OSError:
                continue
    except ImportError:   # no es Windows
        return None
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("LOCALAPPDATA")):
        if base and (Path(base) / "Google/Chrome/Application/chrome.exe").is_file():
            return str(Path(base) / "Google/Chrome/Application/chrome.exe")
    return None


def abrir_interfaz(url: str) -> None:
    """Abre la app en Chrome si está instalado; si no, en el navegador predeterminado."""
    chrome = ruta_chrome()
    if chrome:
        try:
            subprocess.Popen([chrome, url])
            return
        except OSError:
            pass
    webbrowser.open(url)


_NUEVA: dict = {}
OPCIONES: list[str] = []   # con las que se arrancó, para reabrir igual tras actualizar


def nueva_version() -> dict | None:
    """La Release más nueva de GitHub, mirada una sola vez. Solo en el programa empaquetado."""
    if EMPAQUETADO and "info" not in _NUEVA:
        _NUEVA["info"] = actualizador.buscar_actualizacion()
    return _NUEVA.get("info")


class Servidor(ThreadingHTTPServer):
    # En Windows, SO_REUSEADDR deja abrir dos veces el mismo puerto: la segunda copia de la
    # app "robaría" el puerto en vez de detectar que ya hay una abierta.
    allow_reuse_address = False
    daemon_threads = True


# ---------------------------------------------------------------------------
# Ciclo de vida: el programa vive mientras haya alguna pestaña de QA Web abierta
# ---------------------------------------------------------------------------
# Solo en el .exe (en desarrollo molestaría que se cerrase el servidor); QAWEB_CICLO=1 para probar
CICLO_ACTIVO = EMPAQUETADO or os.environ.get("QAWEB_CICLO") == "1"
PESTANAS: dict[str, float] = {}           # id de pestaña -> último latido
CICLO = {"adios": None, "arranque": time.monotonic()}
ESPERA_ADIOS = 10        # s tras cerrar la última pestaña (da tiempo a recargar la página)
SIN_LATIDOS = 30 * 60    # una pestaña que no da señales en 30 min se da por cerrada
SIN_ESTRENO = 5 * 60     # arrancado y nadie lo abre (p. ej. tras reiniciar el ordenador)
CLAVE_ARRANQUE = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"


def trabajando() -> bool:
    return TRABAJO["estado"] in ("analizando", "recorrido") or BOTONES["estado"] == "activo"


def recordar_al_arrancar(si: bool) -> None:
    """
    Mientras está abierto, deja apuntado en RunOnce (solo de este usuario) que se abra al
    iniciar sesión: si se apaga el ordenador con QA Web abierta y el navegador restaura la
    pestaña, el programa ya estará esperándola. Al cerrarse bien, lo borra.
    """
    if not EMPAQUETADO or sys.platform != "win32":   # shortcut: en Mac no se reabre al iniciar sesión
        return
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, CLAVE_ARRANQUE) as k:
            if si:
                winreg.SetValueEx(k, "QA Web", 0, winreg.REG_SZ, f'"{sys.executable}" --restaurado')
            else:
                try:
                    winreg.DeleteValue(k, "QA Web")
                except FileNotFoundError:
                    pass
    except OSError:
        pass   # sin permiso en el registro: solo se pierde la restauración


def salir() -> None:
    recordar_al_arrancar(False)
    os._exit(0)


def vigilar() -> None:
    """Cierra el programa cuando ya no queda ninguna pestaña de QA Web abierta."""
    while True:
        time.sleep(5)
        ahora = time.monotonic()
        for id_, t in list(PESTANAS.items()):
            if ahora - t > SIN_LATIDOS:
                PESTANAS.pop(id_, None)
                if not PESTANAS:
                    CICLO["adios"] = ahora
        if PESTANAS or trabajando():
            continue
        if CICLO["adios"] is not None:
            if ahora - CICLO["adios"] > ESPERA_ADIOS:
                salir()
        elif ahora - CICLO["arranque"] > SIN_ESTRENO:
            salir()


def opciones_de(args) -> list[str]:
    return ["--puerto", str(args.puerto)] + (["--sin-navegador"] if args.sin_navegador else [])


def main() -> None:
    ap = argparse.ArgumentParser(description="Interfaz visual de QA web")
    ap.add_argument("--puerto", type=int, default=8765)
    ap.add_argument("--sin-navegador", action="store_true", help="No abrir el navegador")
    ap.add_argument("--restaurado", action="store_true",
                    help=argparse.SUPPRESS)   # arrancado al iniciar sesión: sin abrir navegador
    ap.add_argument("--completar-actualizacion", nargs=2, metavar=("CARPETA", "PID"),
                    help=argparse.SUPPRESS)   # lo usa el actualizador, no las personas
    args = ap.parse_args()
    if args.completar_actualizacion:
        destino, pid = args.completar_actualizacion
        actualizador.completar(actualizador.carpeta_programa(), Path(destino), int(pid),
                               opciones_de(args))
        return
    OPCIONES[:] = opciones_de(args)
    if EMPAQUETADO:
        actualizador.limpiar_temporales()
    url = f"http://127.0.0.1:{args.puerto}"
    RESULTADOS.mkdir(parents=True, exist_ok=True)
    if sys.stdout is None:   # .exe sin ventana: los mensajes y errores van a un registro
        sys.stdout = sys.stderr = (RESULTADOS / "registro.log").open("a", encoding="utf-8",
                                                                    buffering=1)
    if args.restaurado:
        args.sin_navegador = True
    try:
        # Solo en local: el servidor pide cualquier URL que le pasen, en la red sería un proxy abierto
        srv = Servidor(("127.0.0.1", args.puerto), Manejador)
    except OSError:
        # Ya está abierta (doble clic otra vez en el icono): basta con enseñarla
        if not args.sin_navegador:
            abrir_interfaz(url)
        print(f"QA Web ya estaba abierta en {url}")
        return
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("=" * 60)
    print("  QA Web está funcionando.")
    print(f"  Se ha abierto en tu navegador: {url}")
    print(f"  Los análisis se guardan en: {RESULTADOS}")
    print()
    print("=" * 60)
    if CICLO_ACTIVO:
        recordar_al_arrancar(True)
        threading.Thread(target=vigilar, daemon=True).start()
    if not args.sin_navegador:
        abrir_interfaz(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
