# -*- coding: utf-8 -*-
"""
construir_programa.py - Empaqueta la app en un programa de Windows para quien no usa comandos.

    python construir_programa.py              # solo construir
    python construir_programa.py --publicar   # construir y subirlo como Release de GitHub
                                              # (las copias instaladas se actualizan solas)

Genera dist/QA Web/ (con "QA Web.exe") y dist/QA Web.zip, listo para pasar.
En un Mac genera dist/QA Web.app y dist/QA Web-mac.tar.gz (lo hace GitHub solo al publicar:
.github/workflows/mac.yml; desde Windows no se puede construir la de Mac).
Necesita: pip install pyinstaller pillow.  Vuelve a ejecutarlo tras cada cambio en la app.

El programa no lleva navegador: usa el Chrome o el Edge que ya tenga el ordenador.
"""

import os
import plistlib
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

from PIL import Image, ImageDraw

import actualizador

AQUI = Path(__file__).resolve().parent
# QAWEB_DIST: construir en otra carpeta (p. ej. si la copia de dist/ está abierta)
DIST = Path(os.environ.get("QAWEB_DIST", AQUI.parent / "dist"))
BUILD = AQUI.parent / "build"
NOMBRE = "QA Web"

LEEME = """QA WEB - Revisión de páginas web
================================

CÓMO SE USA
1. Haz doble clic en "QA Web.exe" (dentro de esta carpeta).
2. Se abre en tu navegador. Escribe la dirección de la web y pulsa "Analizar".
3. Para salir, cierra la pestaña o pulsa "Cerrar QA Web" (abajo a la izquierda).
   Si dejas la pestaña abierta sin usarla, se pone en pausa y se reanuda al volver.

ANTES DE DESCOMPRIMIR (si te ha llegado por correo, Teams o una descarga)
Así Windows no muestra el aviso "Windows protegió su PC". Se hace una sola vez:
1. Haz clic derecho en "QA Web.zip" y elige "Propiedades".
2. En la pestaña "General", abajo del todo, marca la casilla "Desbloquear".
   (Si no aparece esa casilla, el archivo ya está desbloqueado: sigue.)
3. Pulsa "Aceptar".
4. Ahora sí: clic derecho en el zip > "Extraer todo..." > "Extraer".
Si te lo han pasado por USB o por una carpeta de la red, no hace falta.

LA PRIMERA VEZ
- Si aun así Windows dice "Windows protegió su PC", pulsa "Más información" y
  luego "Ejecutar de todas formas". Sale porque el programa no está firmado:
  es normal y no vuelve a salir.
- Si el antivirus o el firewall pregunta, permite el acceso (solo funciona
  dentro de tu ordenador).

DÓNDE SE GUARDAN LOS ANÁLISIS
En Documentos > QA Web. Desde la propia aplicación puedes abrirlos, volver a
analizar, descargar el Excel o el informe y eliminarlos.

CONSEJO
Haz clic derecho en "QA Web.exe" > "Enviar a" > "Escritorio (crear acceso
directo)" para tenerlo a mano. No muevas el .exe fuera de esta carpeta: necesita
los archivos que lo acompañan.
"""

LEEME_MAC = """QA WEB - Revisión de páginas web
================================

INSTALARLA (una sola vez)
1. Haz doble clic en "QA Web-mac.tar.gz" si aún no está descomprimido.
2. Arrastra "QA Web" a la carpeta Aplicaciones. Ábrela siempre desde ahí:
   si no, no se puede actualizar sola.
3. La primera vez, el Mac dice que no puede comprobar el desarrollador (el programa
   no está firmado por Apple). Pulsa "Aceptar" y luego:
   Ajustes del Sistema > Privacidad y seguridad > abajo del todo, "Abrir igualmente".
   Vuelve a abrirla y confirma con "Abrir". No vuelve a preguntarlo.
4. Si pregunta si QA Web puede acceder a la carpeta Documentos, pulsa "Permitir":
   ahí guarda los análisis.

CÓMO SE USA
1. Abre QA Web (desde Aplicaciones o Launchpad).
2. Se abre en tu navegador. Escribe la dirección de la web y pulsa "Analizar".
3. Para salir, cierra la pestaña o pulsa "Cerrar QA Web" (abajo a la izquierda).
   No sale en el Dock: funciona por detrás mientras la pestaña esté abierta.

NECESITA
Google Chrome o Microsoft Edge instalado (con Safari solo no puede revisar las webs),
y un Mac con chip Apple (M1 o posterior).

DÓNDE SE GUARDAN LOS ANÁLISIS
En Documentos > QA Web. Desde la propia aplicación puedes abrirlos, volver a
analizar, descargar el Excel o el informe y eliminarlos.
"""


def icono(ruta: Path) -> None:
    """Icono: cuadrado redondeado con degradado y una marca de verificación (como el de la app)."""
    n = 256
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    fondo = Image.new("RGBA", (n, n))
    for y in range(n):   # degradado diagonal índigo -> cian
        for x in range(0, n, 4):
            t = (x + y) / (2 * n)
            c = (int(99 + (34 - 99) * t), int(102 + (211 - 102) * t), int(241 + (238 - 241) * t), 255)
            fondo.paste(c, (x, y, x + 4, y + 1))
    mascara = Image.new("L", (n, n), 0)
    ImageDraw.Draw(mascara).rounded_rectangle((8, 8, n - 8, n - 8), radius=56, fill=255)
    img.paste(fondo, (0, 0), mascara)
    ImageDraw.Draw(img).line([(70, 132), (112, 176), (190, 86)], fill="white", width=26, joint="curve")
    img.save(ruta, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def publicar(zip_: Path) -> int:
    """Sube el zip como Release vX.Y.Z del repositorio, con `gh` (la herramienta de GitHub)."""
    if not actualizador.REPO:
        print("[ERROR] Falta REPO en actualizador.py (\"tu-usuario/qa-web\")")
        return 1
    if not shutil.which("gh"):
        print("[ERROR] Falta la herramienta de GitHub: winget install GitHub.cli  y luego  gh auth login")
        return 1
    v = "v" + actualizador.VERSION
    notas = input(f"¿Qué cambia en la {v}? (una línea, se le muestra al actualizar): ").strip()
    return subprocess.run(["gh", "release", "create", v, str(zip_), "--repo", actualizador.REPO,
                           "--title", f"QA Web {actualizador.VERSION}",
                           "--notes", notas or "Mejoras y correcciones"]).returncode


def en_uso(exe: Path) -> bool:
    """Windows no deja abrir para escribir un .exe que se está ejecutando."""
    try:
        with exe.open("r+b"):
            return False
    except FileNotFoundError:
        return False
    except PermissionError:
        return True


def main() -> int:
    if en_uso(DIST / NOMBRE / f"{NOMBRE}.exe"):   # PyInstaller la borraría a medias y quedaría rota
        print(f"[ERROR] QA Web está abierta desde {DIST / NOMBRE}: ciérrala (botón «Cerrar QA Web») "
              "o construye en otra carpeta con la variable QAWEB_DIST.")
        return 1
    BUILD.mkdir(exist_ok=True)
    ico = BUILD / "qa_web.ico"
    icono(ico)
    sep = ";" if sys.platform == "win32" else ":"
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
        "--name", NOMBRE, "--icon", str(ico),
        "--noconsole",   # sin ventana negra: se cierra con la pestaña o con "Cerrar QA Web"
        "--add-data", f"{AQUI / 'app_qa.html'}{sep}.",
        "--collect-all", "playwright",   # incluye el driver de Playwright (node + scripts)
        # cosas del scraper (Scrapling) que están en el mismo entorno pero QA Web no usa
        *[x for m in ("patchright", "scrapling", "curl_cffi", "numpy") for x in ("--exclude-module", m)],
        "--distpath", str(DIST), "--workpath", str(BUILD), "--specpath", str(BUILD),
        str(AQUI / "app_qa.py"),
    ], check=True, cwd=AQUI)
    if sys.platform == "darwin":
        return empaquetar_mac()
    carpeta = DIST / NOMBRE
    # shortcut: el hook de playwright arrastra el driver de patchright (104 MB) como datos
    # aunque el módulo está excluido; con un entorno solo para QA Web no haría falta
    shutil.rmtree(carpeta / "_internal" / "patchright", ignore_errors=True)
    (carpeta / "LÉEME.txt").write_text(LEEME, encoding="utf-8-sig")
    zip_ = shutil.make_archive(str(DIST / NOMBRE), "zip", DIST, NOMBRE)
    tam = sum(f.stat().st_size for f in carpeta.rglob("*") if f.is_file()) / 1048576
    print(f"\nListo: {carpeta}  ({tam:.0f} MB)\nPara pasar: {zip_}  ({Path(zip_).stat().st_size / 1048576:.0f} MB)"
          f"\nVersión: {actualizador.VERSION}")
    return publicar(Path(zip_)) if "--publicar" in sys.argv else 0


def empaquetar_mac() -> int:
    """El .app sin icono en el Dock (sin ventana; si no, saldría como "no responde"),
    vuelto a firmar (sin firma de Apple) y en .tar.gz junto al LÉEME."""
    app = DIST / f"{NOMBRE}.app"
    plist = app / "Contents" / "Info.plist"
    datos = plistlib.loads(plist.read_bytes())
    datos.update(LSUIElement=True, CFBundleShortVersionString=actualizador.VERSION,
                 CFBundleVersion=actualizador.VERSION)
    plist.write_bytes(plistlib.dumps(datos))
    subprocess.run(["codesign", "--force", "--deep", "-s", "-", str(app)], check=True)
    leeme = DIST / "LÉEME.txt"   # fuera del .app: dentro rompería la firma
    leeme.write_text(LEEME_MAC, encoding="utf-8")
    paquete = DIST / f"{NOMBRE}-mac.tar.gz"
    with tarfile.open(paquete, "w:gz") as t:   # tarfile guarda los enlaces y permisos del .app
        t.add(app, arcname=app.name)
        t.add(leeme, arcname=leeme.name)
    print(f"\nListo: {paquete}  ({paquete.stat().st_size / 1048576:.0f} MB)\nVersión: {actualizador.VERSION}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
