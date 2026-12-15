# QA Web

Revisa una web entera y enseña sus fallos de forma visual: enlaces e imágenes rotos,
errores del servidor, textos de relleno, encabezados, SEO básico, contenido mixto…
Incluye un recorrido con capturas por los problemas más importantes, prueba de botones
a mano, una revisión de seguridad externa y pasiva (cabeceras, cookies, archivos expuestos,
certificado, y cruce con las vulnerabilidades explotadas de CISA y las noticias de ciberseguridad)
y descarga del informe en Excel y Markdown. Úsala solo en webs tuyas o de clientes.

## Para usarla (sin instalar nada)

1. Descarga `QA.Web.zip` de la última [Release](../../releases/latest).
2. Clic derecho en el zip > Propiedades > marca **Desbloquear** > Aceptar. Descomprímelo.
3. Doble clic en **QA Web.exe**. Se abre en el navegador.

Necesita Windows 10/11 y Chrome o Edge. Los análisis se guardan en `Documentos\QA Web`.

**En Mac** (con chip Apple, M1 o posterior): descarga `QA.Web-mac.tar.gz`, ábrelo y arrastra
**QA Web** a Aplicaciones. La primera vez: Ajustes del Sistema > Privacidad y seguridad >
**Abrir igualmente**. Más detalles en el `LÉEME.txt` que lo acompaña.
Cuando hay una versión nueva, la propia app lo avisa (o pulsa **Buscar actualizaciones**
en la barra lateral) y se actualiza sola.

## Para desarrollar

```powershell
pip install -r requirements.txt
python app_qa.py            # la app en http://127.0.0.1:8765
python qa_web.py https://ejemplo.es/   # lo mismo por consola
```

Pruebas: `python test_comprobaciones.py`, `python test_botones_manual.py`,
`python test_actualizador.py`, `python test_enviar_formularios.py`, `python test_seguridad.py`.

## Publicar una versión nueva

1. Sube `VERSION` en `actualizador.py` (p. ej. 1.0.0 → 1.0.1).
2. `python construir_programa.py --publicar` (necesita `pip install pyinstaller pillow`
   y la herramienta `gh` con la sesión iniciada).

Al publicar, GitHub construye también la versión de Mac y la añade a la Release
(`.github/workflows/mac.yml`, tarda unos minutos). Las copias instaladas lo detectan al abrirse y se actualizan con un clic.

## Seguridad

- El servidor de la app solo escucha en `127.0.0.1`: no se puede abrir desde otro equipo.
- Las actualizaciones solo se descargan de las Releases de este repositorio, por HTTPS.
