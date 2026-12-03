"""Tests de parser.py, con foco en el timeout duro de extracción de
documentos (agregado tras la corrida #206 de monitor.yml: un PDF con una
fuente de codificación problemática colgó pypdf.extract_text() durante
5h59m hasta que GitHub mató el job entero por el límite de 6 horas —
ver TIMEOUT_EXTRACCION_SEGUNDOS en parser.py).
"""
import shutil
import time
import unittest
import unittest.mock
from pathlib import Path

import parser as parser_mod


# Funciones de módulo (no closures/lambdas): multiprocessing bajo contexto
# "spawn" necesita poder importarlas por nombre en el subproceso.
def _dormir_para_siempre(segundos):
    time.sleep(segundos)
    return "no deberia llegar aca"


def _rapido(x):
    return x * 2


def _explota(mensaje):
    raise ValueError(mensaje)


class TestEjecutarConTimeoutDuro(unittest.TestCase):
    """El mecanismo genérico (independiente de PDFs/pypdf): confirma que un
    subproceso colgado se mata de verdad dentro del timeout, y que el caso
    normal (sin cuelgue) sigue devolviendo el resultado real.
    """

    def test_mata_proceso_colgado_dentro_del_timeout(self):
        t0 = time.time()
        resultado, se_agoto = parser_mod.ejecutar_con_timeout_duro(
            _dormir_para_siempre, (9999,), timeout_segundos=2,
            timeout_exitcode_a=lambda exitcode: f"TIMEOUT(exitcode={exitcode})",
        )
        elapsed = time.time() - t0

        self.assertTrue(se_agoto)
        self.assertEqual(resultado, "TIMEOUT(exitcode=None)")
        # Con margen generoso para no ser flaky en un runner cargado, pero
        # acotado: si esto no mata el proceso, tardaría >9999s, no unos pocos.
        self.assertLess(elapsed, 15)

    def test_caso_normal_sin_cuelgue_devuelve_resultado_real(self):
        resultado, se_agoto = parser_mod.ejecutar_con_timeout_duro(
            _rapido, (21,), timeout_segundos=10,
            timeout_exitcode_a=lambda exitcode: "no deberia dispararse",
        )
        self.assertFalse(se_agoto)
        self.assertEqual(resultado, 42)

    def test_excepcion_en_el_subproceso_no_cuelga_al_padre(self):
        # func() que levanta una excepción en vez de colgarse: el
        # subproceso termina (con traceback en stderr) pero sin poner
        # nada en la queue — el padre debe reportarlo como "sin
        # resultado", no quedarse esperando.
        resultado, se_agoto = parser_mod.ejecutar_con_timeout_duro(
            _explota, ("boom",), timeout_segundos=10,
            timeout_exitcode_a=lambda exitcode: f"SIN_RESULTADO(exitcode={exitcode})",
        )
        self.assertFalse(se_agoto)
        self.assertTrue(str(resultado).startswith("SIN_RESULTADO"))


class TestExtraerArchivoLocalConTimeout(unittest.TestCase):
    """Integración con extraer_archivo_local(): confirma que el documento
    extraído real (dataclass DocumentoExtraido) viaja bien a través del
    subproceso (pickling incluido), y que un timeout se traduce en un
    DocumentoExtraido con error en vez de colgar todo el pipeline.
    """

    def test_pdf_valido_se_extrae_normalmente(self):
        from pypdf import PdfWriter

        pdf_path = Path(self._tmp_pdf())
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with open(pdf_path, "wb") as f:
            writer.write(f)

        doc = parser_mod.extraer_archivo_local_con_timeout(
            pdf_path, nombre="pliego.pdf", url="https://x/pliego.pdf", timeout_segundos=30,
        )

        self.assertIsNone(doc.error)
        self.assertEqual(doc.nombre, "pliego.pdf")
        self.assertEqual(doc.tipo, ".pdf")
        self.assertEqual(doc.paginas_leidas, 1)

    def test_extension_no_soportada_devuelve_error_sin_colgar(self):
        # 2026-12-01: antes este test usaba suffix=".zip" para simular una
        # "extensión no soportada" — pero .zip SÍ es una extensión
        # soportada (ver _EXTRACTORES/_extraer_zip), así que en realidad
        # ejercitaba un camino distinto (un .zip corrupto, con el mensaje
        # de error real de la librería zipfile, no el de "extensión no
        # soportada" de extraer_archivo_local()). Confirmado contra el
        # historial de git: esta falla es preexistente y no tiene relación
        # con ningún cambio de esta sesión — era un test desactualizado
        # desde que se agregó soporte de comprimidos. Se corrige usando
        # una extensión que de verdad no está en EXTENSIONES_SOPORTADAS.
        path = Path(self._tmp_pdf(suffix=".xyz"))
        path.write_bytes(b"contenido irrelevante")

        doc = parser_mod.extraer_archivo_local_con_timeout(
            path, nombre="anexo.xyz", url="https://x/anexo.xyz", timeout_segundos=10,
        )

        self.assertIsNotNone(doc.error)
        self.assertIn("no soportada", doc.error)

    def test_timeout_devuelve_documento_con_error_explicativo(self):
        # No podemos fabricar un PDF que realmente cuelgue pypdf de forma
        # determinística en un test — en cambio, forzamos un timeout
        # absurdamente corto (0s) contra un PDF real y válido, que alcanza
        # para que el subproceso no llegue a terminar antes de que el
        # padre lo mate. Lo que importa es el CONTRATO: se devuelve un
        # DocumentoExtraido con error, no una excepción ni un cuelgue.
        from pypdf import PdfWriter

        pdf_path = Path(self._tmp_pdf())
        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=200, height=200)
        with open(pdf_path, "wb") as f:
            writer.write(f)

        doc = parser_mod.extraer_archivo_local_con_timeout(
            pdf_path, nombre="pliego.pdf", url="https://x/pliego.pdf", timeout_segundos=0,
        )

        self.assertIsNotNone(doc.error)
        self.assertIn("timeout", doc.error.lower())
        self.assertEqual(doc.nombre, "pliego.pdf")

    _tmp_files: list[str] = []

    def _tmp_pdf(self, suffix=".pdf"):
        import tempfile

        fd, path = tempfile.mkstemp(suffix=suffix)
        import os

        os.close(fd)
        self._tmp_files.append(path)
        self.addCleanup(lambda: Path(path).unlink(missing_ok=True))
        return path


def _tesseract_y_pymupdf_disponibles() -> bool:
    if shutil.which("tesseract") is None:
        return False
    try:
        import pymupdf  # noqa: F401
        import pytesseract  # noqa: F401
    except ImportError:
        return False
    return True


class TestOcrPdfEscaneado(unittest.TestCase):
    """2026-12-01: ver parser.py::_ocr_pdf_escaneado / _extraer_pdf —
    agregado tras un caso real (Compra Directa 2301/2026, Intendencia de
    Canelones, objeto "COLOCACION DE PISO") donde los 3 PDFs del pliego
    (plano, memoria, invitación) eran escaneos puros sin ninguna palabra
    extraíble por pypdf, así que la licitación nunca llegaba a evaluarse
    por palabra clave contra el contenido real del pliego — ver
    claude/monitor_pipeline_estado.md, 2026-12-01.
    """

    def _tmp_pdf(self, suffix=".pdf"):
        import os
        import tempfile

        fd, path = tempfile.mkstemp(suffix=suffix)
        os.close(fd)
        self.addCleanup(lambda: Path(path).unlink(missing_ok=True))
        return path

    def _crear_pdf_escaneado(self, texto: str) -> Path:
        """Arma un PDF de una sola página SIN capa de texto: renderiza
        `texto` en una imagen y la inserta como imagen de página completa
        (igual que un pliego escaneado real) — pypdf no puede extraer nada
        de acá, hace falta un OCR real para recuperar `texto`. Fuente
        grande (60px) a propósito: la fuente bitmap por defecto de Pillow
        es demasiado chica para que tesseract la lea de forma confiable,
        y un pliego escaneado real nunca viene en una resolución tan baja."""
        import io

        import pymupdf
        from PIL import Image, ImageDraw, ImageFont

        img = Image.new("RGB", (1200, 400), "white")
        try:
            font = ImageFont.load_default(size=60)
        except TypeError:  # Pillow viejo sin soporte de tamaño en load_default()
            font = ImageFont.load_default()
        ImageDraw.Draw(img).text((40, 150), texto, fill="black", font=font)
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        doc = pymupdf.open()
        page = doc.new_page(width=1200, height=400)
        page.insert_image(pymupdf.Rect(0, 0, 1200, 400), stream=buf.getvalue())
        path = Path(self._tmp_pdf())
        doc.save(str(path))
        return path

    @unittest.skipUnless(_tesseract_y_pymupdf_disponibles(), "requiere tesseract-ocr + pymupdf instalados")
    def test_ocr_recupera_texto_de_pdf_escaneado(self):
        path = self._crear_pdf_escaneado("PISO VINILICO DE PRUEBA")
        texto, paginas = parser_mod._extraer_pdf(path)
        self.assertEqual(paginas, 1)
        self.assertIn("VINILICO", texto.upper())

    @unittest.skipUnless(_tesseract_y_pymupdf_disponibles(), "requiere tesseract-ocr + pymupdf instalados")
    def test_documento_extraido_queda_ok_tras_ocr(self):
        # Integración con extraer_archivo_local(): el OCR también deja el
        # DocumentoExtraido.ok=True (no solo que _extraer_pdf() devuelva
        # texto), que es lo que realmente consume el resto del pipeline.
        path = self._crear_pdf_escaneado("MOQUETTE Y FIELTRO")
        doc = parser_mod.extraer_archivo_local(path, nombre="pliego.pdf", url="https://x/pliego.pdf")
        self.assertIsNone(doc.error)
        self.assertTrue(doc.ok)
        self.assertIn("FIELTRO", doc.texto.upper())

    def test_pdf_en_blanco_sin_imagenes_no_dispara_ocr(self):
        # Una página realmente en blanco (sin texto NI imágenes — igual
        # que la que arma TestExtraerArchivoLocalConTimeout con
        # PdfWriter.add_blank_page()) no tiene nada que un OCR pudiera
        # leer: no debe intentarlo. Esto además es lo que mantiene rápido
        # y sin dependencia de tesseract a test_pdf_valido_se_extrae_
        # normalmente de la clase de arriba.
        from pypdf import PdfWriter

        path = Path(self._tmp_pdf())
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        with open(path, "wb") as f:
            writer.write(f)

        with unittest.mock.patch("parser._ocr_pdf_escaneado") as mock_ocr:
            texto, paginas = parser_mod._extraer_pdf(path)

        mock_ocr.assert_not_called()
        self.assertEqual(texto, "")
        self.assertEqual(paginas, 1)

    def test_pdf_con_texto_real_no_llama_a_ocr(self):
        # Garantía de performance: si pypdf YA extrajo texto, nunca se
        # intenta OCR (sería carísimo e innecesario para la enorme mayoría
        # de los pliegos, que sí tienen capa de texto).
        pagina_mock = unittest.mock.MagicMock()
        pagina_mock.extract_text.return_value = "PISO VINILICO: HAY TEXTO REAL ACA"
        reader_mock = unittest.mock.MagicMock()
        reader_mock.pages = [pagina_mock]

        with unittest.mock.patch("pypdf.PdfReader", return_value=reader_mock), \
             unittest.mock.patch("parser._ocr_pdf_escaneado") as mock_ocr:
            texto, paginas = parser_mod._extraer_pdf(Path("no-se-abre-esta-mockeado.pdf"))

        mock_ocr.assert_not_called()
        self.assertIn("VINILICO", texto)
        self.assertEqual(paginas, 1)

    def test_si_ocr_falla_se_propaga_como_error_del_documento_sin_romper_el_pliego(self):
        # 2026-12-01 (Hallazgo 3 de la especificación de implementación,
        # Etapa 1): antes, un fallo de OCR se degradaba en silencio a
        # texto vacío SIN dejar ningún rastro en DocumentoExtraido.error —
        # indistinguible de un pliego genuinamente irrelevante, lo que
        # hacía que monitor.py lo tratara como "evaluado, no relevante" y
        # lo descartara para siempre en vistos sin reintentar (ver
        # claude/monitor_pipeline_estado.md). Ahora _extraer_pdf() propaga
        # una excepción real; extraer_archivo_local() (una capa más
        # arriba) ya tiene su propio try/except genérico que la convierte
        # en un DocumentoExtraido.error normal — el resto del pliego y de
        # la corrida siguen sin romperse (fail-safe intacto), solo que
        # ahora el fallo queda registrado en vez de perderse.
        pagina_mock = unittest.mock.MagicMock()
        pagina_mock.extract_text.return_value = ""
        pagina_mock.images = [unittest.mock.MagicMock()]
        reader_mock = unittest.mock.MagicMock()
        reader_mock.pages = [pagina_mock]

        # Nivel unitario: _extraer_pdf() en sí mismo propaga.
        with unittest.mock.patch("pypdf.PdfReader", return_value=reader_mock), \
             unittest.mock.patch("parser._ocr_pdf_escaneado", side_effect=RuntimeError("falta tesseract")):
            with self.assertRaises(RuntimeError):
                parser_mod._extraer_pdf(Path("no-se-abre-esta-mockeado.pdf"))

        # Nivel de integración: extraer_archivo_local() la convierte en un
        # DocumentoExtraido.error, sin propagar nada hacia el pipeline.
        with unittest.mock.patch("pypdf.PdfReader", return_value=reader_mock), \
             unittest.mock.patch("parser._ocr_pdf_escaneado", side_effect=RuntimeError("falta tesseract")):
            doc = parser_mod.extraer_archivo_local(
                Path("no-se-abre-esta-mockeado.pdf"), nombre="pliego.pdf", url="https://x/pliego.pdf",
            )

        self.assertIsNotNone(doc.error)
        self.assertIn("tesseract", doc.error)
        self.assertFalse(doc.ok)

    def test_ocr_sin_ningun_texto_reconocible_tambien_se_marca_como_error(self):
        # Caso distinto del anterior: acá _ocr_pdf_escaneado() NO revienta
        # (tesseract corrió sin excepción), pero no encontró ningún texto.
        # No se puede confirmar si la página está genuinamente en blanco o
        # si el OCR no pudo leerla (mala calidad de escaneo, rotación,
        # etc.) — se trata con la misma cautela que un fallo franco, en
        # vez de asumir silenciosamente "no es relevante" (ver Hallazgo 3).
        pagina_mock = unittest.mock.MagicMock()
        pagina_mock.extract_text.return_value = ""
        pagina_mock.images = [unittest.mock.MagicMock()]
        reader_mock = unittest.mock.MagicMock()
        reader_mock.pages = [pagina_mock]

        with unittest.mock.patch("pypdf.PdfReader", return_value=reader_mock), \
             unittest.mock.patch("parser._ocr_pdf_escaneado", return_value=("", 1)):
            with self.assertRaises(RuntimeError):
                parser_mod._extraer_pdf(Path("no-se-abre-esta-mockeado.pdf"))

    def test_con_imagen_incrustada_y_sin_texto_si_llama_a_ocr(self):
        # Caso espejo del de "no dispara OCR" de arriba: CON imagen
        # incrustada y SIN texto, _ocr_pdf_escaneado() debe llamarse (y su
        # resultado debe ser el que gana).
        pagina_mock = unittest.mock.MagicMock()
        pagina_mock.extract_text.return_value = ""
        pagina_mock.images = [unittest.mock.MagicMock()]
        reader_mock = unittest.mock.MagicMock()
        reader_mock.pages = [pagina_mock]

        with unittest.mock.patch("pypdf.PdfReader", return_value=reader_mock), \
             unittest.mock.patch("parser._ocr_pdf_escaneado", return_value=("PISO DE GOMA (OCR)", 1)) as mock_ocr:
            texto, paginas = parser_mod._extraer_pdf(Path("no-se-abre-esta-mockeado.pdf"))

        mock_ocr.assert_called_once()
        self.assertEqual(texto, "PISO DE GOMA (OCR)")
        self.assertEqual(paginas, 1)


if __name__ == "__main__":
    unittest.main()
