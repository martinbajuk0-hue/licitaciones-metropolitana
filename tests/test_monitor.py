import email
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import historial
import monitor


class TestMonitorFechaRango(unittest.TestCase):
    """monitor._fecha_lic_a_iso() es la pieza nueva y testeable sin red:
    normaliza lic['fecha'] (que puede venir en ISO del feed OCDS, o en
    RFC822 crudo si se cayó al fallback RSS — ver obtener_licitaciones())
    a 'YYYY-MM-DD' para poder compararla contra el rango de
    --test-rango-fechas.
    """

    def test_fecha_iso_se_devuelve_truncada_a_10_caracteres(self):
        self.assertEqual(monitor._fecha_lic_a_iso("2026-08-13"), "2026-08-13")
        self.assertEqual(monitor._fecha_lic_a_iso("2026-08-13T14:30:00Z"), "2026-08-13")

    def test_fecha_rfc822_se_normaliza_a_iso(self):
        self.assertEqual(monitor._fecha_lic_a_iso("Wed, 13 Aug 2026 10:00:00 GMT"), "2026-08-13")

    def test_fecha_vacia_devuelve_none(self):
        self.assertIsNone(monitor._fecha_lic_a_iso(""))

    def test_fecha_no_parseable_devuelve_none(self):
        self.assertIsNone(monitor._fecha_lic_a_iso("no es una fecha"))


class TestAlquilerDeInmueble(unittest.TestCase):
    """Caso real reportado por el usuario 2026-08-17: Concurso de Precios
    12/2026, "Contratación de local apto para el dictado de clases
    curriculares de Educación Física para los alumnos del liceo N°60 de
    Montevideo". La auditoría en vivo (run #190) mostró que matcheó por
    'arcos de fútbol', encontrado en un formulario tipo checklist donde
    el organismo le pregunta a cada local candidato qué equipamiento YA
    TIENE instalado:

        "10 (diez) pelotas de fútbol Sí …. No ...... Arcos de fútbol
        Sí …. No..... Red de voleibol Sí..."
        "Piso: Madera: .......... Baldosa: ............ Hormigón: ..."

    Es decir: el organismo busca ALQUILAR un local ya construido, no
    comprar productos — el pliego menciona madera/baldosa/arcos de
    fútbol únicamente para preguntar qué tiene el local candidato, no
    para pedir que se los provean. Metropolitana no alquila inmuebles,
    así que este tipo de compra nunca es una oportunidad real sin
    importar qué término del rubro aparezca casualmente.
    """

    def test_es_alquiler_de_inmueble_detecta_el_titulo_real(self):
        titulo = (
            'concurso de precios n° 12/2026 "contratación de local apto para el '
            "dictado de clases curriculares de educación física para los alumnos "
            'del liceo n°60 de montevideo"'
        )
        self.assertTrue(monitor._es_alquiler_de_inmueble(titulo))

    def test_es_alquiler_de_inmueble_no_dispara_con_texto_normal_del_rubro(self):
        texto = "suministro e instalación de piso vinílico y zócalos en el local comercial de la intendencia"
        self.assertFalse(monitor._es_alquiler_de_inmueble(texto))

    def test_arcos_de_futbol_en_checklist_de_local_alquilado_no_marca_relevante(self):
        lic = {
            "titulo": (
                'Concurso de Precios N° 12/2026 "Contratación de local apto para el '
                "dictado de clases curriculares de Educación Física para los alumnos "
                'del liceo N°60 de Montevideo"'
            ),
            "descripcion": "Contratación de local apto para el dictado de clases curriculares de Educación Física.",
            "documentos": [],
            "url": "https://www.comprasestatales.gub.uy/ocds/release/test-concurso-12-2026",
        }
        relevante, kw, fuente, texto, *_resto = monitor.es_relevante(lic)
        self.assertFalse(relevante, f"No debería ser relevante (alquiler de local), pero marcó: {kw!r} (fuente: {fuente})")

    def test_alquiler_de_inmueble_no_se_detecta_solo_por_la_palabra_local(self):
        # Guarda contra un filtro demasiado amplio: la palabra "local" sola
        # (ej. "gobierno local", "sucursal local") no debe activar el filtro,
        # solo la frase completa "contratación/alquiler/arrendamiento de local(es)".
        texto = "el proveedor deberá tener representación local en montevideo para el soporte técnico"
        self.assertFalse(monitor._es_alquiler_de_inmueble(texto))


class TestEsRelevantePorCodigoArticulo(unittest.TestCase):
    """Pedido explícito del usuario 2026-08-18: si un llamado nuevo pide un
    ítem con el mismo "Código de artículo" ARCE (classification.id de
    OCDS, ver monitor._codigos_articulo()) que uno que Metropolitana ya
    facturó antes (historial.productos_por_codigo_ya_adjudicado()), el
    llamado se marca relevante SÍ O SÍ — sin pasar por el filtro de
    alquiler de inmueble ni por el umbral de 2+ términos de
    _decidir_relevancia(), porque es un match exacto por código, no una
    coincidencia de texto.

    Caso real verificado 2026-08-18: Compra Directa 10176/2026 (MEC),
    ítem "TATAMI" con Cód. Artículo 63663 (ver
    https://www.comprasestatales.gub.uy/ocds/release/llamado-1364508).
    """

    def setUp(self):
        self._orig_path = historial.HISTORIAL_PATH

    def tearDown(self):
        historial.HISTORIAL_PATH = self._orig_path
        historial._cargar.cache_clear()
        historial._items_metropolitana_normalizados.cache_clear()
        historial._codigos_metropolitana.cache_clear()

    def _usar_historial_con_tatami(self, tmp_path):
        data = {
            "generado": "2026-08-14",
            "items_metropolitana": [
                {"producto": "TATAMI", "codigo": "63663"},
                {"producto": "MOQUETTE", "codigo": "2925"},
            ],
            "items_otros_proveedores": [],
        }
        ruta = tmp_path / "historial.json"
        ruta.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        historial.HISTORIAL_PATH = ruta
        historial._cargar.cache_clear()
        historial._items_metropolitana_normalizados.cache_clear()
        historial._codigos_metropolitana.cache_clear()

    @patch("monitor._leer_pliego")
    def test_llamado_real_tatami_matchea_por_codigo_y_ahora_igual_lee_el_pliego(self, mock_leer_pliego):
        # 2026-10-08: hasta esta fecha, un match por código de artículo
        # (igual que uno por título/descripción/alerta total) devolvía
        # texto_pliego="" sin intentar leer el documento adjunto — el
        # match ya era suficiente para decidir relevancia, así que leer
        # el pliego parecía un gasto de red innecesario. El problema real
        # (caso Compra Directa 161/2026, ver monitor.es_relevante()) es
        # que ese ahorro le costaba precisión al informe: sin el pliego,
        # analyzer.extraer_campos_clave() no tiene de dónde sacar
        # organismo/fechas/garantías, y el score termina artificialmente
        # bajo pese a ser una coincidencia real. Pedido explícito del
        # usuario: leer igual el pliego para enriquecer el informe, sin
        # que esto cambie la decisión de relevancia (que sigue siendo por
        # código, no por lo que diga el pliego).
        mock_pliego = monitor.parser_mod.PliegoExtraido(
            documentos=[
                monitor.parser_mod.DocumentoExtraido(
                    nombre="pedido.pdf", url="http://x/pedido.pdf", tipo="pdf",
                    texto="MEC llama a Compra Directa 10176/2026 — TATAMI.",
                )
            ]
        )
        mock_leer_pliego.return_value = mock_pliego

        with tempfile.TemporaryDirectory() as tmp:
            self._usar_historial_con_tatami(Path(tmp))
            lic = {
                "titulo": "Compra Directa 10176/2026",
                "descripcion": (
                    "El Ministerio de Educación y Cultura invita a empresas interesadas a "
                    "presentar cotización para la adquisición de 115 placas de piso de goma "
                    "EVA tipo tatami."
                ),
                "documentos": [],
                "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-1364508",
                "codigos_articulo": ["63663"],
            }
            relevante, kw, fuente, texto_pliego, *_resto = monitor.es_relevante(lic)
            self.assertTrue(relevante)
            self.assertEqual(fuente, monitor.FUENTE_CODIGO_ARTICULO)
            self.assertIn("TATAMI", kw)
            # Ahora SÍ se lee/enriquece con el pliego, aunque la relevancia
            # ya estaba decidida por código.
            mock_leer_pliego.assert_called_once_with(lic)
            self.assertEqual(texto_pliego, mock_pliego.texto_completo)

    def test_codigo_sin_match_en_historial_sigue_el_flujo_normal_por_texto(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._usar_historial_con_tatami(Path(tmp))
            lic = {
                "titulo": "Compra Directa 999/2026 — adquisición de resmas de papel A4",
                "descripcion": "Adquisición de resmas de papel A4 para oficina.",
                "documentos": [],
                "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-9999999",
                "codigos_articulo": ["11111"],  # no está en el historial
            }
            relevante, kw, fuente, texto_pliego, *_resto = monitor.es_relevante(lic)
            self.assertFalse(relevante)

    def test_filtro_de_alquiler_de_inmueble_pisa_al_match_por_codigo(self):
        # Orden de prioridad invertido respecto a una primera versión de
        # este código: el filtro de alquiler de inmueble es un VETO
        # ABSOLUTO, ni siquiera un match por código lo pisa. Motivo
        # (evidencia real 2026-08-18): el historial puede tener códigos
        # genéricos o casos borde (ver historial._CODIGOS_NO_ESPECIFICOS,
        # ej. "ARRENDAMIENTO DE PISO") — más vale un falso negativo
        # ocasional que reintroducir el tipo de falso positivo que ya
        # causó "siento que no estás leyendo los pliegos".
        with tempfile.TemporaryDirectory() as tmp:
            self._usar_historial_con_tatami(Path(tmp))
            lic = {
                "titulo": 'Concurso de Precios N° 12/2026 "Contratación de local apto para clases"',
                "descripcion": "Contratación de local apto para el dictado de clases.",
                "documentos": [],
                "url": "https://www.comprasestatales.gub.uy/ocds/release/test-alquiler-con-codigo",
                "codigos_articulo": ["63663"],
            }
            relevante, kw, fuente, texto_pliego, *_resto = monitor.es_relevante(lic)
            self.assertFalse(relevante)

    def test_sin_codigos_articulo_no_rompe_el_flujo_normal(self):
        # lic sin la clave "codigos_articulo" (ej. viniendo de la rama OCDS
        # vieja, o de un test que no la setea) no debe romper — debe
        # comportarse como si la lista estuviera vacía.
        lic = {
            "titulo": "Compra Directa 1/2026 — insumos varios",
            "descripcion": "Insumos varios de oficina.",
            "documentos": [],
            "url": "https://www.comprasestatales.gub.uy/ocds/release/test-sin-codigos",
        }
        relevante, kw, fuente, texto_pliego, *_resto = monitor.es_relevante(lic)
        self.assertFalse(relevante)


class TestEsRelevanteLeeElPliegoAunConMatchPorTitulo(unittest.TestCase):
    """Caso real 2026-10-08: Compra Directa 161/2026 (Secretaría Nacional
    del Deporte, id 1378007) matcheó "piso de goma" directo en el título
    y nunca se abrió el pedido_1378007.zip adjunto (ver monitor.
    es_relevante() y catalogo.registrar_llamado()) — el informe quedó sin
    organismo/fechas/garantías y el score salió artificialmente bajo
    (26/100), casi sin llegar a mano porque hasta esa fecha el email
    filtraba por score mínimo. Ahora se lee igual el pliego para
    enriquecer el informe, aunque la relevancia ya esté decidida por
    título/descripción/ítems — el match sigue viniendo de ahí, el pliego
    solo aporta más texto para analyzer.extraer_campos_clave().
    """

    @patch("monitor._leer_pliego")
    def test_match_por_titulo_lee_el_pliego_y_devuelve_su_texto(self, mock_leer_pliego):
        mock_pliego = monitor.parser_mod.PliegoExtraido(
            documentos=[
                monitor.parser_mod.DocumentoExtraido(
                    nombre="pedido.zip", url="http://x/pedido.zip", tipo="zip",
                    texto="Secretaría Nacional del Deporte. Fecha de apertura: 15/10/2026.",
                )
            ]
        )
        mock_leer_pliego.return_value = mock_pliego

        lic = {
            "titulo": "Compra Directa 161/2026",
            "descripcion": "Adquisición de piso de goma (Tatami) encastrable.",
            "documentos": ["http://www.comprasestatales.gub.uy/Pliegos/pedido_1378007.zip"],
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-1378007",
        }
        relevante, kw, fuente, texto_pliego, *_resto = monitor.es_relevante(lic)

        self.assertTrue(relevante)
        self.assertEqual(fuente, "título/descripción/ítems")
        mock_leer_pliego.assert_called_once_with(lic)
        self.assertEqual(texto_pliego, mock_pliego.texto_completo)
        self.assertIn("Secretaría Nacional del Deporte", texto_pliego)
        # Y queda cacheado en el propio lic para que el llamador (main())
        # no tenga que descargarlo de nuevo solo para sacar
        # documentos_con_error.
        self.assertIs(lic["_pliego_leido"], mock_pliego)


class _RespuestaFalsa:
    """Doble mínimo de requests.Response para mockear requests.get() sin red."""

    def __init__(self, status_code=200, content=b"", json_data=None, text=""):
        self.status_code = status_code
        self.content = content
        self._json_data = json_data
        self.text = text
        self.headers = {"content-type": "application/xml"}

    def json(self):
        return self._json_data


def _rss_mensual_xml(items_guid: list[str]) -> bytes:
    # Mismo shape que produce comprasestatales.gub.uy/ocds/rss/AAAA/MM:
    # <channel><item><guid>llamado-123</guid><link>...</link>
    # <pubDate>...</pubDate><title>...</title></item>...</channel>
    items_xml = "".join(
        f"<item><guid>{g}</guid><link>https://www.comprasestatales.gub.uy/ocds/release/{g}</link>"
        f"<pubDate>Wed, 13 Aug 2026 10:00:00 GMT</pubDate><title>{g}</title></item>"
        for g in items_guid
    )
    return f"<rss><channel>{items_xml}</channel></rss>".encode("utf-8")


class TestMesesARelevar(unittest.TestCase):
    """monitor._meses_a_relevar() decide qué feeds RSS mensuales
    (settings.RSS_URL + "/AAAA/MM") pedir: el mes en curso + el anterior,
    para no perder cobertura los primeros días de cada mes (ver
    conversación 2026-08-18, "faltan organismos y rubros").
    """

    def test_mes_en_curso_y_anterior_mismo_anio(self):
        self.assertEqual(
            monitor._meses_a_relevar(datetime(2026, 8, 18)),
            [(2026, 7), (2026, 8)],
        )

    def test_enero_retrocede_a_diciembre_del_anio_anterior(self):
        self.assertEqual(
            monitor._meses_a_relevar(datetime(2026, 1, 15)),
            [(2025, 12), (2026, 1)],
        )


class TestObtenerLicitacionesFeedMensual(unittest.TestCase):
    """obtener_licitaciones() (rama RSS) ahora pide el feed RSS MENSUAL
    (mes actual + anterior) en vez del feed plano de 500 ítems — y, si se
    le pasa `vistos`, omite el refetch de detalle de ítems ya vistos
    (optimización necesaria: sin esto, cada corrida re-descargaría el
    detalle de los ~1000+ llamados del mes en vez de solo los nuevos).
    """

    def _mockear_ocds_caido_y_rss_mensual(self, mock_get, guids_por_mes, detalle_por_guid=None):
        detalle_por_guid = detalle_por_guid or {}

        def side_effect(url, headers=None, timeout=None):
            if url == monitor.settings.OCDS_URL:
                return _RespuestaFalsa(status_code=404, text="not found")
            for (anio, mes), guids in guids_por_mes.items():
                if url == f"{monitor.settings.RSS_URL}/{anio}/{mes:02d}":
                    return _RespuestaFalsa(status_code=200, content=_rss_mensual_xml(guids))
            # Fetch de detalle de un release individual.
            for guid, detalle in detalle_por_guid.items():
                if url.endswith(guid):
                    return _RespuestaFalsa(status_code=200, json_data=detalle)
            return _RespuestaFalsa(status_code=404, text="not found")

        mock_get.side_effect = side_effect

    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_pide_feed_mensual_de_mes_actual_y_anterior(self, mock_get, mock_datetime):
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        self._mockear_ocds_caido_y_rss_mensual(
            mock_get,
            {
                (2026, 7): ["llamado-1"],
                (2026, 8): ["llamado-2"],
            },
            detalle_por_guid={
                "llamado-1": {"releases": [{"tender": {"title": "Julio", "description": ""}}]},
                "llamado-2": {"releases": [{"tender": {"title": "Agosto", "description": ""}}]},
            },
        )
        licitaciones = monitor.obtener_licitaciones()
        titulos = sorted(lic["titulo"] for lic in licitaciones)
        self.assertEqual(titulos, ["Agosto", "Julio"])

    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_vistos_omite_refetch_de_detalle_de_items_ya_vistos(self, mock_get, mock_datetime):
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        self._mockear_ocds_caido_y_rss_mensual(
            mock_get,
            {
                (2026, 7): [],
                (2026, 8): ["llamado-3", "llamado-4"],
            },
            detalle_por_guid={
                "llamado-3": {"releases": [{"tender": {"title": "Nuevo", "description": ""}}]},
                "llamado-4": {"releases": [{"tender": {"title": "Viejo", "description": ""}}]},
            },
        )
        uid_viejo = monitor.hashlib.md5(b"llamado-4").hexdigest()
        vistos = {uid_viejo: {"titulo": "Viejo", "hash": "x", "primera_deteccion": "", "notificaciones": 1}}

        licitaciones = monitor.obtener_licitaciones(vistos)

        # El ya visto no debe aparecer en el resultado (main() lo saltea
        # igual por vistos, así que no hace falta re-traer su detalle)...
        titulos = [lic["titulo"] for lic in licitaciones]
        self.assertEqual(titulos, ["Nuevo"])
        # ...y en particular, nunca se pidió su release individual.
        urls_pedidas = [c.args[0] if c.args else c.kwargs.get("url") for c in mock_get.call_args_list]
        self.assertFalse(any(u.endswith("llamado-4") for u in urls_pedidas))

    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_sin_vistos_pide_detalle_de_todos_los_items(self, mock_get, mock_datetime):
        # auditar() y enviar_email_de_prueba_rango_fechas() llaman a
        # obtener_licitaciones() sin vistos (de solo lectura, quieren ver
        # todo) — deben seguir trayendo el detalle completo de cada ítem.
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        self._mockear_ocds_caido_y_rss_mensual(
            mock_get,
            {
                (2026, 7): [],
                (2026, 8): ["llamado-5", "llamado-6"],
            },
            detalle_por_guid={
                "llamado-5": {"releases": [{"tender": {"title": "A", "description": ""}}]},
                "llamado-6": {"releases": [{"tender": {"title": "B", "description": ""}}]},
            },
        )
        licitaciones = monitor.obtener_licitaciones()
        self.assertEqual(sorted(lic["titulo"] for lic in licitaciones), ["A", "B"])


class TestUrlFichaArce(unittest.TestCase):
    """Bug reportado 2026-08-18: el link "Ver ficha en ARCE" del visor
    abría el JSON del release OCDS (lic["url"], usado internamente por el
    pipeline) en vez de la página humana de ARCE. obtener_licitaciones()
    (rama RSS) debe poblar además lic["url_ficha"] con
    /consultas/detalle/id/{id numérico}, extraído del <guid> del feed
    ("llamado-1361110" -> "1361110").
    """

    def _mockear_ocds_caido_y_rss_mensual(self, mock_get, guids_por_mes, detalle_por_guid=None):
        detalle_por_guid = detalle_por_guid or {}

        def side_effect(url, headers=None, timeout=None):
            if url == monitor.settings.OCDS_URL:
                return _RespuestaFalsa(status_code=404, text="not found")
            for (anio, mes), guids in guids_por_mes.items():
                if url == f"{monitor.settings.RSS_URL}/{anio}/{mes:02d}":
                    return _RespuestaFalsa(status_code=200, content=_rss_mensual_xml(guids))
            for guid, detalle in detalle_por_guid.items():
                if url.endswith(guid):
                    return _RespuestaFalsa(status_code=200, json_data=detalle)
            return _RespuestaFalsa(status_code=404, text="not found")

        mock_get.side_effect = side_effect

    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_url_ficha_apunta_a_la_pagina_humana_no_al_json(self, mock_get, mock_datetime):
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        self._mockear_ocds_caido_y_rss_mensual(
            mock_get,
            {(2026, 7): [], (2026, 8): ["llamado-1361110"]},
            detalle_por_guid={
                "llamado-1361110": {"releases": [{"tender": {"title": "Piso vinílico", "description": ""}}]},
            },
        )
        licitaciones = monitor.obtener_licitaciones()
        self.assertEqual(len(licitaciones), 1)
        lic = licitaciones[0]
        self.assertEqual(
            lic["url"],
            "https://www.comprasestatales.gub.uy/ocds/release/llamado-1361110",
        )
        self.assertEqual(
            lic["url_ficha"],
            "https://www.comprasestatales.gub.uy/consultas/detalle/id/1361110",
        )

    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_url_ficha_cae_al_link_del_json_si_el_guid_no_matchea_el_patron(self, mock_get, mock_datetime):
        # _url_ficha_arce() es interno a obtener_licitaciones() (no hay
        # función module-level que testear en aislamiento), así que este
        # caso borde también se ejercita a través de la función pública.
        # No debería pasar en la práctica (ya se filtró por
        # _tipo_release == "llamado", que exige guid "llamado-<dígitos>"),
        # pero si igual llegara un guid con otro formato no hay que romper
        # ni devolver un link roto — se cae al link del JSON.
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        # Un guid que matchea _tipo_release() ("llamado-...") pero no el
        # patrón numérico estricto de _url_ficha_arce() ("llamado-\d+$").
        guid_raro = "llamado-1361110-bis"
        link = f"https://www.comprasestatales.gub.uy/ocds/release/{guid_raro}"

        def side_effect(url, headers=None, timeout=None):
            if url == monitor.settings.OCDS_URL:
                return _RespuestaFalsa(status_code=404, text="not found")
            if url == f"{monitor.settings.RSS_URL}/2026/08":
                items_xml = (
                    f"<item><guid>{guid_raro}</guid><link>{link}</link>"
                    f"<pubDate>Wed, 13 Aug 2026 10:00:00 GMT</pubDate><title>{guid_raro}</title></item>"
                )
                return _RespuestaFalsa(status_code=200, content=f"<rss><channel>{items_xml}</channel></rss>".encode())
            if url == f"{monitor.settings.RSS_URL}/2026/07":
                return _RespuestaFalsa(status_code=200, content=b"<rss><channel></channel></rss>")
            if url == link:
                return _RespuestaFalsa(
                    status_code=200,
                    json_data={"releases": [{"tender": {"title": "Raro", "description": ""}}]},
                )
            return _RespuestaFalsa(status_code=404, text="not found")

        mock_get.side_effect = side_effect
        licitaciones = monitor.obtener_licitaciones()
        self.assertEqual(len(licitaciones), 1)
        self.assertEqual(licitaciones[0]["url_ficha"], link)


class TestEsPublicacionReciente(unittest.TestCase):
    """Reportado 2026-08-19: un problema de concurrencia entre corridas
    (ver TestMainFiltraEmailPorFechaYTecho más abajo) hizo que main()
    mandara un email con ~450 tarjetas de una sola vez — nada útil para
    "acción rápida" (pedido explícito del usuario). _es_publicacion_reciente()
    es el filtro que evita que backlog viejo termine en el email del día.
    """

    @patch("monitor.datetime")
    def test_publicado_hoy_es_reciente(self, mock_datetime):
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        lic = {"fecha": "2026-08-19"}
        self.assertTrue(monitor._es_publicacion_reciente(lic))

    @patch("monitor.datetime")
    def test_publicado_dentro_del_margen_es_reciente(self, mock_datetime):
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        lic = {"fecha": "2026-08-17"}  # 2 días atrás, == DIAS_MAX_PARA_ALERTA_POR_MAIL
        self.assertTrue(monitor._es_publicacion_reciente(lic))

    @patch("monitor.datetime")
    def test_publicado_hace_semanas_no_es_reciente(self, mock_datetime):
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        lic = {"fecha": "2026-08-01"}  # backlog típico del feed mensual
        self.assertFalse(monitor._es_publicacion_reciente(lic))

    @patch("monitor.datetime")
    def test_sin_fecha_falla_abierto_se_considera_reciente(self, mock_datetime):
        # Fail-open: mejor una alerta de más que perder silenciosamente un
        # llamado nuevo real por un pubDate vacío o no parseable.
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        self.assertTrue(monitor._es_publicacion_reciente({"fecha": ""}))
        self.assertTrue(monitor._es_publicacion_reciente({"fecha": "no es una fecha"}))


class TestMainFiltraEmailPorFechaYTecho(unittest.TestCase):
    """Caso real 2026-08-18/19: una corrida procesó de una sola vez el
    backlog completo del feed mensual nuevo (ver monitor.py,
    _meses_a_relevar()) y mandó un único email con ~450 tarjetas. main()
    ahora filtra qué entra al email (no qué entra al catálogo del visor,
    que sigue recibiendo todo) por dos vías: antigüedad de publicación
    (DIAS_MAX_PARA_ALERTA_POR_MAIL) y un techo defensivo
    (MAX_ALERTAS_POR_EMAIL, mandando primero lo de mayor score).
    """

    def _lic(self, id_, titulo, fecha, score):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "keyword": "piso vinílico",
            "fuente": "rubro",
            "_score": score,
        }

    def _informe_falso(self, score):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_backlog_viejo_no_entra_ni_al_email_ni_al_catalogo_en_corrida_normal(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        # 2026-10-09: ver monitor._es_backlog_viejo() — en una corrida
        # normal (sin recuperación de caída, ver vistos["_meta"] más
        # abajo), el backlog viejo se saltea ANTES de leer el pliego o
        # analizarlo: no entra al email (pedido explícito del usuario
        # 2026-08-28) NI al catálogo del visor. Antes de esta fecha este
        # test (con otro nombre) esperaba que igual entrara al catálogo —
        # eso nunca fue cierto contra el código real (_es_backlog_viejo()
        # hace un "continue" antes de llegar a catalogo.registrar_llamado())
        # y quedaba sin cubrir por un test roto. El caso en el que el
        # backlog SÍ debe entrar al catálogo es la recuperación de una
        # caída — ver test_backlog_viejo_si_entra_al_catalogo_recuperando_
        # de_una_caida más abajo.
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        licitaciones = [
            self._lic("nueva-hoy", "Publicada hoy", "2026-08-19", 60),
            self._lic("backlog-viejo", "Backlog de hace semanas", "2026-08-01", 90),
        ]
        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = licitaciones
        mock_es_relevante.return_value = (True, "piso vinílico", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.side_effect = (
            lambda titulo, url, texto, errores, codigos_articulo=None, items_pliego=None: self._informe_falso(
                60 if titulo == "Publicada hoy" else 90
            )
        )

        monitor.main()

        # Solo la publicada hoy se registra en el catálogo del visor — el
        # backlog viejo ni se analiza.
        self.assertEqual(mock_catalogo.registrar_llamado.call_count, 1)
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, modificadas_enviadas, omitidas, novedades_seguimiento = args
        self.assertEqual([lic["titulo"] for lic in nuevas_enviadas], ["Publicada hoy"])
        self.assertEqual(omitidas, 0)
        self.assertEqual(novedades_seguimiento, [])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_backlog_viejo_si_entra_al_catalogo_recuperando_de_una_caida(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        # 2026-10-09: pedido explícito del usuario — caso real de
        # auditoría encontrado tras una caída de varios días (ver
        # HORAS_GAP_PARA_RECUPERACION_DE_CAIDA en monitor.py). Si la
        # última corrida exitosa (vistos["_meta"]["ultima_corrida_
        # exitosa"]) quedó mucho más atrás que el intervalo normal entre
        # corridas, lo publicado durante la caída es en realidad
        # reciente — el sistema simplemente no llegó a verlo a tiempo —
        # así que el backlog SÍ se analiza y entra al catálogo (sigue sin
        # mandarse por mail si ya es viejo, ver DIAS_MAX_PARA_ALERTA_POR_MAIL).
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        licitaciones = [
            self._lic("nueva-hoy", "Publicada hoy", "2026-08-19", 60),
            self._lic("backlog-viejo", "Backlog de hace semanas", "2026-08-01", 90),
        ]
        mock_cargar_vistos.return_value = {
            "_meta": {"ultima_corrida_exitosa": "2026-08-17T10:00:00"}
        }
        mock_obtener.return_value = licitaciones
        mock_es_relevante.return_value = (True, "piso vinílico", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.side_effect = (
            lambda titulo, url, texto, errores, codigos_articulo=None, items_pliego=None: self._informe_falso(
                60 if titulo == "Publicada hoy" else 90
            )
        )

        monitor.main()

        # Las DOS se registran en el catálogo del visor...
        self.assertEqual(mock_catalogo.registrar_llamado.call_count, 2)
        # ...pero al email solo entra la publicada hoy, el backlog sigue
        # sin ser "urgente" aunque ya se analizó.
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, modificadas_enviadas, omitidas, novedades_seguimiento = args
        self.assertEqual([lic["titulo"] for lic in nuevas_enviadas], ["Publicada hoy"])
        self.assertEqual(omitidas, 1)
        self.assertEqual(novedades_seguimiento, [])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_techo_manda_las_de_mayor_score_primero(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        # MAX_ALERTAS_POR_EMAIL + 5 licitaciones, todas publicadas hoy
        # (todas pasan el filtro de fecha), con scores decrecientes salvo
        # la última, que tiene el score más alto — debe sobrevivir el
        # techo mientras que algunas de score bajo quedan afuera.
        n = monitor.MAX_ALERTAS_POR_EMAIL + 5
        licitaciones = [self._lic(f"id-{i}", f"Lic {i}", "2026-08-19", 50) for i in range(n)]
        licitaciones[-1]["titulo"] = "La de mayor score"

        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = licitaciones

        def _es_relevante(lic):
            return True, "piso vinílico", "rubro", "", "ok", []

        mock_es_relevante.side_effect = _es_relevante

        def _analizar(titulo, url, texto, errores, codigos_articulo=None, items_pliego=None):
            score = 99 if titulo == "La de mayor score" else 50
            return self._informe_falso(score)

        mock_report_mod.analizar_licitacion.side_effect = _analizar

        monitor.main()

        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, omitidas, _novedades_seguimiento = args
        self.assertEqual(len(nuevas_enviadas), monitor.MAX_ALERTAS_POR_EMAIL)
        self.assertEqual(omitidas, 5)
        self.assertIn("La de mayor score", [lic["titulo"] for lic in nuevas_enviadas])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_score_bajo_ya_no_se_omite_del_email(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        # 2026-10-08: hasta esta fecha, un llamado relevante con score <
        # SCORE_MINIMO_EMAIL (45 por default) quedaba afuera del email,
        # salvo que hubiera matcheado por código de artículo o alerta
        # total. Caso real que expuso el problema: Compra Directa
        # 161/2026 (Secretaría Nacional del Deporte, "piso de goma"
        # Tatami, id 1378007) matcheó por título, nunca llegó a abrir el
        # pliego adjunto, y terminó con score 26/100 — nunca llegó por
        # mail aunque era una coincidencia real.
        #
        # Pedido explícito del usuario: igual mandarlo por mail aunque el
        # score sea bajo, porque cada ítem ya va con su resumen ("qué
        # es") y su score visible — que decida la persona, no el filtro.
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic("161-2026", "Compra Directa 161/2026", "2026-08-19", 26)
        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = [lic]
        # Matcheó por título/descripción — no por código ni alerta total,
        # que ya tenían bypass del filtro de score desde antes.
        mock_es_relevante.return_value = (True, "piso de goma", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.side_effect = lambda *a, **k: self._informe_falso(26)

        monitor.main()

        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, _omitidas, _novedades_seguimiento = args
        self.assertEqual([lic["titulo"] for lic in nuevas_enviadas], ["Compra Directa 161/2026"])
        # Y sigue registrado en el catálogo del visor, como siempre.
        mock_catalogo.registrar_llamado.assert_called_once()

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_checkpoint_guarda_vistos_periodicamente_no_solo_al_final(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        # Evidencia real 2026-08-19: la corrida #201 se canceló a mitad de
        # camino después de ~50 min de procesar backlog, sin haber
        # guardado nada (guardar_vistos() solo se llamaba una vez al
        # final del loop) — todo ese trabajo se perdió. Ahora debe haber
        # checkpoints periódicos, no un solo guardado al final.
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        n = 2 * monitor.CHECKPOINT_CADA_N_ITEMS + 1
        licitaciones = [self._lic(f"id-{i}", f"Lic {i}", "2026-08-19", 50) for i in range(n)]
        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = licitaciones
        mock_es_relevante.return_value = (True, "piso vinílico", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.side_effect = lambda *a, **k: self._informe_falso(50)

        monitor.main()

        # 2 checkpoints intermedios del loop de procesamiento + 1 guardado
        # de "notificacion_pendiente" inmediatamente antes de intentar el
        # envío (corrección del usuario, quinta ronda — ver
        # TestEtapa1PersistenciaDePendientesAntesDelEnvio) + 1 guardado
        # final tras la reconciliación = 4.
        self.assertEqual(mock_guardar_vistos.call_count, 4)


class TestHashContenidoIncluyeDocumentosEItems(unittest.TestCase):
    """2026-10-09: ver HASH_CONTENIDO_VERSION/_hash_contenido() en
    monitor.py — caso real sin test que lo cubriera, encontrado en
    auditoría: hasta esta fecha, el hash de un llamado solo consideraba
    título+descripción, así que una republicación del pliego/anexo con
    cambios reales (cantidades, plazos, un ítem nuevo) que no tocara el
    resumen corto del release OCDS pasaba completamente desapercibida —
    el llamado ni siquiera entraba a la rama de "modificadas" en main().
    """

    def _lic_base(self):
        return {
            "titulo": "Licitación X",
            "descripcion": "desc",
            "documentos": ["https://example.com/pliego.pdf"],
            "items_pliego": [{"descripcion": "piso vinílico", "cantidad": 10}],
        }

    def test_distintos_documentos_distinto_hash(self):
        lic_a = self._lic_base()
        lic_b = self._lic_base()
        lic_b["documentos"] = ["https://example.com/pliego_v2.pdf"]
        self.assertNotEqual(monitor._hash_contenido(lic_a), monitor._hash_contenido(lic_b))

    def test_distintos_items_pliego_distinto_hash(self):
        lic_a = self._lic_base()
        lic_b = self._lic_base()
        lic_b["items_pliego"] = [{"descripcion": "piso vinílico", "cantidad": 99}]
        self.assertNotEqual(monitor._hash_contenido(lic_a), monitor._hash_contenido(lic_b))

    def test_todo_igual_mismo_hash(self):
        lic_a = self._lic_base()
        lic_b = self._lic_base()
        self.assertEqual(monitor._hash_contenido(lic_a), monitor._hash_contenido(lic_b))


class TestMainReevaluaAclaracionesYMigracionDeHash(unittest.TestCase):
    """2026-10-09: ver monitor.py main() — pedido explícito del usuario,
    caso real de auditoría. Hasta esta fecha, un llamado marcado NO
    relevante en su primera lectura nunca se volvía a evaluar, ni aunque
    una aclaración/ajuste posterior agregara justo el producto que lo
    hacía relevante: el único camino para un llamado ya visto (previo is
    not None) era compararle el hash y, si cambiaba, tratarlo como
    "modificada" — algo que asume que el llamado YA está en el catálogo,
    cosa que nunca pasó si no era relevante la primera vez. Ahora, si el
    hash cambia para un llamado que antes NO era relevante, se lo vuelve
    a evaluar exactamente como si fuera nuevo (lectura de pliego,
    scoring, catálogo, email), conservando la fecha original de
    primera_deteccion.
    """

    def _lic(self, id_="lic-1", titulo="Licitación aclarada", documentos=None, items_pliego=None):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": "2026-10-09",
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": documentos or [],
            "items_pliego": items_pliego or [],
        }

    def _informe_falso(self, score=60):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_aclaracion_hace_relevante_un_llamado_que_antes_no_lo_era(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 10, 9, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic_sin_aclaracion = self._lic(items_pliego=[{"descripcion": "sin info relevante"}])
        hash_viejo = monitor._hash_contenido(lic_sin_aclaracion)

        lic_con_aclaracion = self._lic(items_pliego=[{"descripcion": "piso vinílico 500m2"}])

        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": "Licitación aclarada",
                "hash": hash_viejo,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-09-01T10:00:00",
                "notificaciones": 0,
            }
        }
        mock_obtener.return_value = [lic_con_aclaracion]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso(60)

        monitor.main()

        mock_catalogo.registrar_llamado.assert_called_once()
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, _omitidas, _novedades = args
        self.assertEqual([lic["titulo"] for lic in nuevas_enviadas], ["Licitación aclarada"])

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["primera_deteccion"], "2026-09-01T10:00:00")
        self.assertEqual(guardado["lic-1"]["notificaciones"], 1)

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_aclaracion_sigue_sin_ser_relevante_no_entra_al_catalogo(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 10, 9, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic_sin_ajuste = self._lic(items_pliego=[{"descripcion": "sin info relevante"}])
        hash_viejo = monitor._hash_contenido(lic_sin_ajuste)

        lic_con_ajuste = self._lic(items_pliego=[{"descripcion": "otro detalle administrativo"}])

        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": "Licitación aclarada",
                "hash": hash_viejo,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-09-01T10:00:00",
                "notificaciones": 0,
            }
        }
        mock_obtener.return_value = [lic_con_ajuste]
        mock_es_relevante.return_value = (False, None, None, "", "ok", [])

        monitor.main()

        mock_catalogo.registrar_llamado.assert_not_called()
        mock_report_mod.analizar_licitacion.assert_not_called()
        mock_enviar_email.assert_not_called()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["notificaciones"], 0)
        self.assertEqual(guardado["lic-1"]["primera_deteccion"], "2026-09-01T10:00:00")

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_hash_de_version_vieja_no_dispara_falso_cambio_el_dia_del_deploy(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        # El día del deploy, todo lo que ya estaba en vistos tiene un
        # hash calculado con la fórmula vieja (sin hash_version, o con un
        # hash_version anterior) — no debe dispararse un falso "cambio
        # detectado" solo porque cambió la fórmula, sin que el contenido
        # real haya cambiado.
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 10, 9, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic(
            documentos=["https://example.com/pliego.pdf"],
            items_pliego=[{"descripcion": "piso vinílico"}],
        )
        hash_formula_vieja = hashlib.md5(
            (lic["titulo"] + "|" + lic["descripcion"]).encode("utf-8")
        ).hexdigest()

        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": "Licitación aclarada",
                "hash": hash_formula_vieja,
                "primera_deteccion": "2026-09-01T10:00:00",
                "notificaciones": 1,
            }
        }
        mock_obtener.return_value = [lic]

        monitor.main()

        mock_es_relevante.assert_not_called()
        mock_catalogo.registrar_modificacion.assert_not_called()
        mock_enviar_email.assert_not_called()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["hash"], monitor._hash_contenido(lic))
        self.assertEqual(guardado["lic-1"]["hash_version"], monitor.HASH_CONTENIDO_VERSION)


class TestAlertasOperativas(unittest.TestCase):
    """2026-10-13: pedido explícito del usuario — quiere que le avisen por
    mail apenas el pipeline detecta que no pudo hacer su trabajo normal,
    sin tener que revisar el catálogo a mano. Cubre las dos señales que
    main() ya calculaba pero no comunicaba solas: recuperación de una
    caída (HORAS_GAP_PARA_RECUPERACION_DE_CAIDA) y reintentos de red
    agotados para un ítem (_ITEMS_SIN_ENRIQUECER, ver
    obtener_licitaciones()). La alerta por crash de la corrida entera
    (bloque __main__) no se prueba acá: vive fuera de cualquier función
    importable sin invocar un subproceso real.
    """

    def _lic(self, id_, titulo, fecha, score):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "keyword": "piso vinílico",
            "fuente": "rubro",
            "_score": score,
        }

    def _informe_falso(self, score):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    def tearDown(self):
        # Varios tests de este archivo (y los de este mismo módulo) dejan
        # obtener_licitaciones() mockeada, así que nunca corre el reset
        # real de este global — lo limpiamos a mano para no filtrar estado
        # entre tests.
        monitor._ITEMS_SIN_ENRIQUECER = []

    @patch("monitor._enviar_alerta_operativa")
    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_recuperacion_de_caida_manda_alerta_operativa(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod, mock_alerta,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        mock_cargar_vistos.return_value = {
            "_meta": {"ultima_corrida_exitosa": "2026-08-17T10:00:00"}
        }
        mock_obtener.return_value = [self._lic("nueva-hoy", "Publicada hoy", "2026-08-19", 60)]
        mock_es_relevante.return_value = (True, "piso vinílico", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso(60)

        monitor.main()

        asuntos = [c.args[0] for c in mock_alerta.call_args_list]
        self.assertTrue(any("recuperando" in a.lower() for a in asuntos), asuntos)

    @patch("monitor._enviar_alerta_operativa")
    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_corrida_normal_sin_caida_no_manda_alerta_de_recuperacion(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod, mock_alerta,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        # Gap normal entre corridas (6hs), bien por debajo del umbral.
        mock_cargar_vistos.return_value = {
            "_meta": {"ultima_corrida_exitosa": "2026-08-19T06:00:00"}
        }
        mock_obtener.return_value = [self._lic("nueva-hoy", "Publicada hoy", "2026-08-19", 60)]
        mock_es_relevante.return_value = (True, "piso vinílico", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso(60)

        monitor.main()

        mock_alerta.assert_not_called()

    @patch("monitor._enviar_alerta_operativa")
    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_items_sin_enriquecer_manda_alerta_operativa(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod, mock_alerta,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = [self._lic("nueva-hoy", "Publicada hoy", "2026-08-19", 60)]
        mock_es_relevante.return_value = (True, "piso vinílico", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso(60)

        # obtener_licitaciones() está mockeada, así que su reset real del
        # global no corre — simulamos el efecto que hubiera dejado un
        # fetch de detalle que agotó los 3 reintentos.
        monitor._ITEMS_SIN_ENRIQUECER = [
            {"titulo": "Llamado caído", "link": "https://example.com/x", "error": "timeout"}
        ]

        monitor.main()

        asuntos = [c.args[0] for c in mock_alerta.call_args_list]
        self.assertTrue(any("sin pliego enriquecido" in a.lower() for a in asuntos), asuntos)
        cuerpos = [c.args[1] for c in mock_alerta.call_args_list]
        self.assertTrue(any("Llamado caído" in c for c in cuerpos), cuerpos)


class TestObtenerLicitacionesRegistraFallosDeEnriquecimiento(unittest.TestCase):
    """2026-10-13: cuando el fetch del detalle de un release agota los 3
    reintentos (ver obtener_licitaciones()), el ítem se guarda igual con
    el título del feed pero sin descripción/documentos. Esto se junta en
    monitor._ITEMS_SIN_ENRIQUECER para que main() pueda avisar por mail
    (ver TestAlertasOperativas arriba) — acá se prueba solo que la lista
    se puebla correctamente, sin pasar por main().
    """

    def tearDown(self):
        monitor._ITEMS_SIN_ENRIQUECER = []

    @patch("monitor.time.sleep")
    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_fallo_persistente_se_registra_en_items_sin_enriquecer(self, mock_get, mock_datetime, mock_sleep):
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        link = "https://www.comprasestatales.gub.uy/ocds/release/llamado-9999999"

        def side_effect(url, headers=None, timeout=None):
            if url == monitor.settings.OCDS_URL:
                return _RespuestaFalsa(status_code=404, text="not found")
            if url == f"{monitor.settings.RSS_URL}/2026/08":
                return _RespuestaFalsa(status_code=200, content=_rss_mensual_xml(["llamado-9999999"]))
            if url == f"{monitor.settings.RSS_URL}/2026/07":
                return _RespuestaFalsa(status_code=200, content=_rss_mensual_xml([]))
            if url == link:
                raise ConnectionError("servidor no responde")
            return _RespuestaFalsa(status_code=404, text="not found")

        mock_get.side_effect = side_effect

        licitaciones = monitor.obtener_licitaciones()

        self.assertEqual(len(licitaciones), 1)
        self.assertEqual(licitaciones[0]["descripcion"], "")
        self.assertEqual(len(monitor._ITEMS_SIN_ENRIQUECER), 1)
        self.assertEqual(monitor._ITEMS_SIN_ENRIQUECER[0]["link"], link)
        self.assertIn("servidor no responde", monitor._ITEMS_SIN_ENRIQUECER[0]["error"])
        # 3 intentos → 2 esperas de backoff entre ellos.
        self.assertEqual(mock_sleep.call_count, 2)

    @patch("monitor.time.sleep")
    @patch("monitor.datetime")
    @patch("monitor.requests.get")
    def test_fallo_transitorio_que_se_recupera_no_queda_registrado(self, mock_get, mock_datetime, mock_sleep):
        mock_datetime.now.return_value = datetime(2026, 8, 18)
        link = "https://www.comprasestatales.gub.uy/ocds/release/llamado-8888888"
        intentos = {"n": 0}

        def side_effect(url, headers=None, timeout=None):
            if url == monitor.settings.OCDS_URL:
                return _RespuestaFalsa(status_code=404, text="not found")
            if url == f"{monitor.settings.RSS_URL}/2026/08":
                return _RespuestaFalsa(status_code=200, content=_rss_mensual_xml(["llamado-8888888"]))
            if url == f"{monitor.settings.RSS_URL}/2026/07":
                return _RespuestaFalsa(status_code=200, content=_rss_mensual_xml([]))
            if url == link:
                intentos["n"] += 1
                if intentos["n"] < 2:
                    raise ConnectionError("timeout transitorio")
                return _RespuestaFalsa(
                    status_code=200,
                    json_data={"releases": [{"tender": {"title": "OK", "description": "listo"}}]},
                )
            return _RespuestaFalsa(status_code=404, text="not found")

        mock_get.side_effect = side_effect

        licitaciones = monitor.obtener_licitaciones()

        self.assertEqual(licitaciones[0]["descripcion"], "listo")
        self.assertEqual(monitor._ITEMS_SIN_ENRIQUECER, [])


class TestEmailListaTodosLosArticulosSinTruncar(unittest.TestCase):
    """2026-10-22: el usuario aclaró, tras el fix anterior (link a "ver
    pliego completo"), que eso no era lo que pedía — "no quiero ver todo
    el pliego... quiero ver todos los artículos... lo quiero ver todo en
    el mismo mail". Se sacó el techo MAX_ARTICULOS_VISIBLES_EMAIL por
    completo: _objeto_html() (ver enviar_email()) ahora lista siempre
    TODOS los items_pliego dentro del <details>, sin truncar ni linkear
    a ningún lado.
    """

    def _lic(self, n_items=40):
        return {
            "titulo": "Compra de materiales eléctricos",
            "descripcion": "desc",
            "fecha": "2026-10-20",
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-123",
            "url_ficha": "https://example.com/ficha",
            "documentos": ["https://example.com/pliego.pdf"],
            "organismo": "Organismo de prueba",
            "items_pliego": [
                {"descripcion": f"Artículo {i}", "cantidad": "1", "unidad": "unidad", "veces": 1}
                for i in range(n_items)
            ],
        }

    def _html_enviado(self, mock_smtp) -> str:
        # msg.as_string() codifica el cuerpo HTML en base64 (ver
        # MIMEText(..., "html") en enviar_email()) — hay que parsear el
        # mensaje de verdad y decodificar el payload, no buscar el texto
        # plano adentro del base64 crudo.
        server = mock_smtp.return_value.__enter__.return_value
        _, _, mensaje = server.sendmail.call_args[0]
        parsed = email.message_from_string(mensaje)
        for parte in parsed.walk():
            if parte.get_content_type() == "text/html":
                return parte.get_payload(decode=True).decode("utf-8")
        raise AssertionError("no se encontró la parte text/html del mail")

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_lista_los_40_articulos_sin_truncar(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        monitor.enviar_email([self._lic(n_items=40)], [])

        html = self._html_enviado(mock_smtp)
        for i in range(40):
            self.assertIn(f"Artículo {i}", html)
        # Sin ningún rastro del viejo truncamiento/link.
        self.assertNotIn("artículo(s) más", html)
        self.assertNotIn("ver pliego completo", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_cantidad_en_el_resumen_del_details_coincide_con_el_total_real(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        monitor.enviar_email([self._lic(n_items=40)], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn("Artículos solicitados (40)", html)


class TestEnriquecerLicConInformeCopiaProductosDetectados(unittest.TestCase):
    """2026-11-20: caso real reportado por el usuario — "Compra Directa
    226613/2026" (MTSS) traía en tender.items (ARCE, ver items_pliego) un
    único ítem genérico "ACONDICIONAMIENTO DE EDIFICIO (1 UNIDAD)", que no
    dice nada de lo que hay que cotizar. El pliego real SÍ lo decía ("piso
    vinílico SPC con goma IXPE"), vía analyzer.identificar_productos(),
    pero ese resultado completo (informe.productos) nunca se copiaba al
    dict `lic` que arma el email — solo se usaba el primer match para una
    frase suelta dentro de "que_es" (ver analyzer._resumen_extractivo()).
    Ahora _enriquecer_lic_con_informe() copia TODOS los matches a
    lic["productos_detectados"], serializados como dict (igual que
    ProductoIdentificado.to_dict()).
    """

    def test_copia_todos_los_productos_como_dicts(self):
        lic = {"titulo": "x"}
        productos = [
            monitor.analyzer.ProductoIdentificado(
                categoria="pisos_spc",
                termino_encontrado="piso vinílico",
                fragmento="...se instalará un piso vinílico SPC de 5,5 mm con goma IXPE...",
            ),
            monitor.analyzer.ProductoIdentificado(
                categoria="accesorios",
                termino_encontrado="zócalo",
                fragmento="...se colocará zócalo perimetral de PVC...",
            ),
        ]
        informe = MagicMock()
        informe.clasificacion = MagicMock(puntaje=60, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        informe.que_es = "QUÉ ES: de prueba"
        informe.campos = MagicMock(organismo="MTSS", numero_licitacion="CD 226613/2026", fecha_apertura="2026-11-27")
        informe.productos = productos

        monitor._enriquecer_lic_con_informe(lic, informe)

        self.assertEqual(
            lic["productos_detectados"],
            [p.to_dict() for p in productos],
        )
        self.assertEqual(len(lic["productos_detectados"]), 2)
        self.assertEqual(lic["productos_detectados"][0]["termino_encontrado"], "piso vinílico")

    def test_sin_productos_queda_lista_vacia(self):
        lic = {"titulo": "x"}
        informe = MagicMock()
        informe.clasificacion = MagicMock(puntaje=60, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        informe.que_es = "QUÉ ES: de prueba"
        informe.campos = MagicMock(organismo="MTSS", numero_licitacion="CD 1/2026", fecha_apertura=None)
        informe.productos = []

        monitor._enriquecer_lic_con_informe(lic, informe)

        self.assertEqual(lic["productos_detectados"], [])


class TestEmailMuestraProductosDetectadosEnElPliego(unittest.TestCase):
    """Complementa TestEnriquecerLicConInformeCopiaProductosDetectados:
    acá se prueba que lic["productos_detectados"] efectivamente se
    renderiza en el HTML del mail (enviar_email()), como una lista
    separada de "Artículos solicitados" — nunca reemplazándolo, porque
    son dos fuentes distintas (ARCE/OCDS vs. texto real del pliego).
    """

    def _lic(self, items_pliego=None, productos_detectados=None):
        return {
            "titulo": "Compra Directa 226613/2026",
            "descripcion": "desc",
            "fecha": "2026-11-19",
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-999",
            "url_ficha": "https://example.com/ficha",
            "documentos": ["https://example.com/pliego.pdf"],
            "organismo": "Ministerio de Trabajo y Seguridad Social (MTSS)",
            "items_pliego": items_pliego or [],
            "productos_detectados": productos_detectados or [],
        }

    def _html_enviado(self, mock_smtp) -> str:
        server = mock_smtp.return_value.__enter__.return_value
        _, _, mensaje = server.sendmail.call_args[0]
        parsed = email.message_from_string(mensaje)
        for parte in parsed.walk():
            if parte.get_content_type() == "text/html":
                return parte.get_payload(decode=True).decode("utf-8")
        raise AssertionError("no se encontró la parte text/html del mail")

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_caso_real_acondicionamiento_de_edificio_muestra_el_piso_vinilico_detectado(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(
            items_pliego=[
                {"descripcion": "ACONDICIONAMIENTO DE EDIFICIO", "cantidad": "1", "unidad": "UNIDAD", "veces": 1},
            ],
            productos_detectados=[
                {
                    "categoria": "pisos_spc",
                    "termino_encontrado": "piso vinílico",
                    "fragmento": "se instalará un piso vinílico SPC de 5,5 mm de espesor con goma IXPE",
                },
            ],
        )
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn("Coincidencias detectadas en el pliego (1)", html)
        self.assertIn("piso vinílico", html)
        self.assertIn("goma IXPE", html)
        # El ítem genérico de ARCE se sigue mostrando también — no se pisan.
        self.assertIn("ACONDICIONAMIENTO DE EDIFICIO", html)
        self.assertIn("Artículos solicitados (1)", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_sin_productos_detectados_no_aparece_la_seccion(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(items_pliego=[{"descripcion": "CABLE", "cantidad": "10", "unidad": "M", "veces": 1}])
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertNotIn("Coincidencias detectadas en el pliego", html)


class TestFilaEmailMuestraBotonArceAdemasDelPliego(unittest.TestCase):
    """2026-11-20: el usuario, viendo el botón "Ver" de una fila del mail
    (que cuando hay pliego descargado apunta directo al PDF, ver
    _fila_html()), pidió un botón aparte que lleve siempre a la ficha
    humana de ARCE (lic["url_ficha"]) — antes esa ficha desaparecía por
    completo de la fila en cuanto había un documento de pliego.
    """

    def _lic(self, documentos=None, url_ficha="https://www.comprasestatales.gub.uy/consultas/detalle/id/999"):
        return {
            "titulo": "Compra Directa 226613/2026",
            "descripcion": "desc",
            "fecha": "2026-11-19",
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-999",
            "url_ficha": url_ficha,
            "documentos": documentos or [],
            "organismo": "Ministerio de Trabajo y Seguridad Social (MTSS)",
            "items_pliego": [],
            "productos_detectados": [],
        }

    def _html_enviado(self, mock_smtp) -> str:
        server = mock_smtp.return_value.__enter__.return_value
        _, _, mensaje = server.sendmail.call_args[0]
        parsed = email.message_from_string(mensaje)
        for parte in parsed.walk():
            if parte.get_content_type() == "text/html":
                return parte.get_payload(decode=True).decode("utf-8")
        raise AssertionError("no se encontró la parte text/html del mail")

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_con_pliego_descargado_aparecen_los_dos_botones(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(documentos=["https://example.com/pliego.pdf"])
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn('href="https://example.com/pliego.pdf"', html)
        self.assertIn('href="https://www.comprasestatales.gub.uy/consultas/detalle/id/999"', html)
        self.assertIn(">ARCE<", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_sin_pliego_descargado_no_duplica_el_boton(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(documentos=[])
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn('href="https://www.comprasestatales.gub.uy/consultas/detalle/id/999"', html)
        self.assertNotIn(">ARCE<", html)


class TestEnriquecerLicConInformeCopiaItemsClasificadosYCotizacionParcial(unittest.TestCase):
    """2026-11-25: pedido explícito del usuario — en llamados que piden
    varios materiales, mostrar cuáles son del rubro de Metropolitana
    (lo_tenemos) y si el pliego admite cotización parcial. Acá se prueba
    que _enriquecer_lic_con_informe() copia ambos campos del informe al
    dict `lic` que usa el email (ver report.InformeLicitacion)."""

    def _informe_base(self):
        informe = MagicMock()
        informe.clasificacion = MagicMock(puntaje=60, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        informe.que_es = "QUÉ ES: de prueba"
        informe.campos = MagicMock(organismo="MTSS", numero_licitacion="CD 1/2026", fecha_apertura=None)
        informe.productos = []
        return informe

    def test_copia_items_clasificados_y_acepta_cotizacion_parcial(self):
        lic = {"titulo": "x"}
        informe = self._informe_base()
        informe.items_clasificados = [
            {"descripcion": "Baldosa vinílica click", "categoria": "pisos_vinilicos", "lo_tenemos": True},
            {"descripcion": "Resma de papel A4", "categoria": None, "lo_tenemos": False},
        ]
        informe.acepta_cotizacion_parcial = True

        monitor._enriquecer_lic_con_informe(lic, informe)

        self.assertEqual(lic["items_clasificados"], informe.items_clasificados)
        self.assertTrue(lic["acepta_cotizacion_parcial"])

    def test_copia_acepta_cotizacion_parcial_none_sin_inventar(self):
        lic = {"titulo": "x"}
        informe = self._informe_base()
        informe.items_clasificados = []
        informe.acepta_cotizacion_parcial = None

        monitor._enriquecer_lic_con_informe(lic, informe)

        self.assertEqual(lic["items_clasificados"], [])
        self.assertIsNone(lic["acepta_cotizacion_parcial"])


class TestEmailMuestraQueTenemosYCotizacionParcial(unittest.TestCase):
    """Complementa la clase anterior: prueba que lic["items_clasificados"]
    y lic["acepta_cotizacion_parcial"] efectivamente se renderizan en el
    HTML del mail (enviar_email()) — pedido del usuario: "en las que piden
    varios materiales... de los que tenemos nosotros y de los que no
    tenemos, en cuáles sí podemos cotizar, es decir que aceptan cotización
    parcial"."""

    def _lic(self, items_clasificados=None, acepta_cotizacion_parcial=None):
        return {
            "titulo": "Compra Directa 226613/2026",
            "descripcion": "desc",
            "fecha": "2026-11-19",
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-999",
            "url_ficha": "https://example.com/ficha",
            "documentos": ["https://example.com/pliego.pdf"],
            "organismo": "Ministerio de Trabajo y Seguridad Social (MTSS)",
            "items_pliego": [],
            "productos_detectados": [],
            "items_clasificados": items_clasificados or [],
            "acepta_cotizacion_parcial": acepta_cotizacion_parcial,
        }

    def _html_enviado(self, mock_smtp) -> str:
        server = mock_smtp.return_value.__enter__.return_value
        _, _, mensaje = server.sendmail.call_args[0]
        parsed = email.message_from_string(mensaje)
        for parte in parsed.walk():
            if parte.get_content_type() == "text/html":
                return parte.get_payload(decode=True).decode("utf-8")
        raise AssertionError("no se encontró la parte text/html del mail")

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_admite_parcial_muestra_tenemos_y_no_tenemos(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(
            items_clasificados=[
                {"descripcion": "Baldosa vinílica click", "categoria": "pisos_vinilicos", "lo_tenemos": True},
                {"descripcion": "Resma de papel A4", "categoria": None, "lo_tenemos": False},
            ],
            acepta_cotizacion_parcial=True,
        )
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn("SÍ admite cotización parcial", html)
        self.assertIn("Artículos que sí podemos cotizar (1)", html)
        self.assertIn("Artículos que no son del rubro (1)", html)
        self.assertIn("Baldosa vinílica click", html)
        self.assertIn("Resma de papel A4", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_no_admite_parcial_lo_advierte(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(
            items_clasificados=[
                {"descripcion": "Baldosa vinílica click", "categoria": "pisos_vinilicos", "lo_tenemos": True},
                {"descripcion": "Resma de papel A4", "categoria": None, "lo_tenemos": False},
            ],
            acepta_cotizacion_parcial=False,
        )
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn("NO admite cotización parcial", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_sin_mencion_en_el_pliego_marca_no_detectado(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(
            items_clasificados=[
                {"descripcion": "Baldosa vinílica click", "categoria": "pisos_vinilicos", "lo_tenemos": True},
                {"descripcion": "Resma de papel A4", "categoria": None, "lo_tenemos": False},
            ],
            acepta_cotizacion_parcial=None,
        )
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertIn("NO DETECTADO EN PLIEGO", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_con_un_solo_item_clasificado_no_aparece_la_seccion(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        # Con un único ítem no hay nada que "separar" entre lo que
        # tenemos y lo que no — la sección solo tiene sentido con 2+.
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(
            items_clasificados=[
                {"descripcion": "Baldosa vinílica click", "categoria": "pisos_vinilicos", "lo_tenemos": True},
            ],
            acepta_cotizacion_parcial=True,
        )
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertNotIn("cotización parcial", html)
        self.assertNotIn("Artículos que sí podemos cotizar", html)

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_sin_items_clasificados_no_aparece_la_seccion(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        lic = self._lic(items_clasificados=[], acepta_cotizacion_parcial=None)
        monitor.enviar_email([lic], [])

        html = self._html_enviado(mock_smtp)
        self.assertNotIn("Artículos que sí podemos cotizar", html)
        self.assertNotIn("Artículos que no son del rubro", html)


class _FakeResponse:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


class TestParsearFechaArce(unittest.TestCase):
    """monitor._parsear_fecha_arce(): 'DD/MM/AAAA' -> 'AAAA-MM-DD', usado
    para convertir las fechas tal como las muestra la ficha de ARCE
    (Montevideo/Canelones) al mismo formato ISO que ya usa lic['fecha']
    para el resto de las fuentes (OCDS/RSS)."""

    def test_fecha_valida_se_convierte_a_iso(self):
        self.assertEqual(monitor._parsear_fecha_arce("27/11/2026"), "2026-11-27")

    def test_fecha_vacia_devuelve_cadena_vacia(self):
        self.assertEqual(monitor._parsear_fecha_arce(""), "")

    def test_fecha_con_formato_irreconocible_devuelve_cadena_vacia(self):
        self.assertEqual(monitor._parsear_fecha_arce("no identificada"), "")


class TestDetalleLlamadoSistemaPropio(unittest.TestCase):
    """monitor._detalle_llamado_sistema_propio(): descarga y parsea la
    ficha humana de ARCE de un llamado de Montevideo/Canelones (id con
    prefijo 'i') — ver nota 2026-11-30 en monitor.py para el contexto
    completo (Compra Directa D201226/2026 de IM, nunca detectada porque
    nunca llegó al feed OCDS/RSS)."""

    _HTML_REAL = """
    <html><body>
    <ol class="breadcrumb">
      <li><a href="#">Inicio</a></li>
      <li><small>Compra Directa D201226/2026</small></li>
    </ol>
    <div class="row content"><div class="col-md-12">
      <div class="row"><div class="col-md-12">
        <h2>Compra Directa D201226/2026 Intendencia de Montevideo | Intendencia de Montevideo</h2>
        <hr/>
      </div></div>
      <div class="row"><div class="col-md-12">
        <p>Retiro de fieltro actual, suministro y colocación de nueva moquette</p>
      </div></div>
      <hr/>
      <div class="row"><div class="col-md-12">
        <div><strong>Recepción de ofertas hasta:</strong> 02/12/2026 12:00hs</div>
        <div><strong>Fecha Publicación:</strong> 27/11/2026 19:30hs</div>
      </div></div>
    </div></div>
    </body></html>
    """

    @patch("monitor.requests.get")
    def test_extrae_tipo_numero_objeto_y_fecha_publicacion(self, mock_get):
        mock_get.return_value = _FakeResponse(self._HTML_REAL)

        detalle = monitor._detalle_llamado_sistema_propio("i507206", "Intendencia de Montevideo")

        self.assertEqual(detalle["tipo_y_numero"], "Compra Directa D201226/2026")
        self.assertEqual(detalle["objeto"], "Retiro de fieltro actual, suministro y colocación de nueva moquette")
        self.assertEqual(detalle["fecha_publicacion"], "2026-11-27")
        self.assertEqual(
            detalle["url"],
            "https://www.comprasestatales.gub.uy/consultas/detalle/mostrar-llamado/1/id/i507206",
        )

    @patch("monitor.requests.get")
    def test_error_de_red_devuelve_resultado_vacio_sin_romper(self, mock_get):
        mock_get.side_effect = Exception("timeout")

        detalle = monitor._detalle_llamado_sistema_propio("i999999", "Intendencia de Canelones")

        self.assertEqual(detalle["tipo_y_numero"], "i999999")
        self.assertEqual(detalle["objeto"], "")
        self.assertEqual(detalle["fecha_publicacion"], "")

    @patch("monitor.requests.get")
    def test_sin_h2_devuelve_id_como_tipo_y_numero(self, mock_get):
        mock_get.return_value = _FakeResponse("<html><body>Página sin la estructura esperada</body></html>")

        detalle = monitor._detalle_llamado_sistema_propio("i123456", "Intendencia de Montevideo")

        self.assertEqual(detalle["tipo_y_numero"], "i123456")
        self.assertEqual(detalle["objeto"], "")


class TestIdsIVigentes(unittest.TestCase):
    """monitor._ids_i_vigentes(): recorre el buscador público de ARCE
    (HTML, no el feed) para un inciso y devuelve todos los ids con
    prefijo 'i' encontrados, paginando hasta que una página no aporte
    nada nuevo."""

    def _pagina_con_ids(self, *ids):
        links = "".join(f'<a href="/consultas/detalle/mostrar-llamado/1/id/{i}">ver</a>' for i in ids)
        return _FakeResponse(f"<html><body>{links}</body></html>")

    @patch("monitor.requests.get")
    def test_una_sola_pagina_sin_duplicados(self, mock_get):
        mock_get.side_effect = [
            self._pagina_con_ids("i111", "i222", "i111"),
            _FakeResponse("<html><body>sin resultados</body></html>"),
        ]

        ids = monitor._ids_i_vigentes(98)

        self.assertEqual(ids, ["i111", "i222"])
        self.assertEqual(mock_get.call_count, 2)

    @patch("monitor.requests.get")
    def test_sigue_paginando_mientras_haya_ids_nuevos(self, mock_get):
        mock_get.side_effect = [
            self._pagina_con_ids("i111", "i222"),
            self._pagina_con_ids("i333"),
            _FakeResponse("<html><body>sin resultados</body></html>"),
        ]

        ids = monitor._ids_i_vigentes(98)

        self.assertEqual(ids, ["i111", "i222", "i333"])
        self.assertEqual(mock_get.call_count, 3)

    @patch("monitor.requests.get")
    def test_pagina_repetida_corta_el_loop_sin_llegar_al_tope(self, mock_get):
        # Red de seguridad: si el sitio devuelve la misma última página en
        # vez de una vacía al pasarse del total de páginas, no debe seguir
        # pidiendo páginas hasta MAX_PAGINAS_BUSCADOR_MUNICIPAL.
        mock_get.side_effect = [
            self._pagina_con_ids("i111"),
            self._pagina_con_ids("i111"),
        ]

        ids = monitor._ids_i_vigentes(98)

        self.assertEqual(ids, ["i111"])
        self.assertEqual(mock_get.call_count, 2)

    @patch("monitor.requests.get")
    def test_error_de_red_en_la_primera_pagina_devuelve_lista_vacia(self, mock_get):
        mock_get.side_effect = Exception("timeout")

        self.assertEqual(monitor._ids_i_vigentes(98), [])


class TestObtenerLlamadosSistemaPropio(unittest.TestCase):
    """monitor.obtener_llamados_sistema_propio(): arma el dict `lic` de
    cada llamado nuevo de Montevideo/Canelones, en el mismo formato que
    usa el resto del pipeline (ver obtener_licitaciones())."""

    @patch("monitor._detalle_llamado_sistema_propio")
    @patch("monitor._ids_i_vigentes")
    def test_arma_lic_con_los_campos_esperados(self, mock_ids, mock_detalle):
        mock_ids.side_effect = lambda inciso: ["i507206"] if inciso == 98 else []
        mock_detalle.return_value = {
            "url": "https://www.comprasestatales.gub.uy/consultas/detalle/mostrar-llamado/1/id/i507206",
            "tipo_y_numero": "Compra Directa D201226/2026",
            "objeto": "Retiro de fieltro actual, suministro y colocación de nueva moquette",
            "fecha_publicacion": "2026-11-27",
        }

        licitaciones = monitor.obtener_llamados_sistema_propio(vistos={})

        self.assertEqual(len(licitaciones), 1)
        lic = licitaciones[0]
        self.assertEqual(lic["id"], "arce-municipal:i507206")
        self.assertEqual(lic["titulo"], "Compra Directa D201226/2026")
        self.assertEqual(
            lic["descripcion"],
            "Intendencia de Montevideo — Retiro de fieltro actual, suministro y colocación de nueva moquette",
        )
        self.assertEqual(lic["fecha"], "2026-11-27")
        self.assertEqual(lic["documentos"], [])
        self.assertEqual(lic["items_pliego"], [])
        self.assertEqual(lic["codigos_articulo"], [])

    @patch("monitor._detalle_llamado_sistema_propio")
    @patch("monitor._ids_i_vigentes")
    def test_ids_ya_vistos_se_omiten_sin_pedir_el_detalle(self, mock_ids, mock_detalle):
        mock_ids.side_effect = lambda inciso: ["i111"] if inciso == 98 else []

        licitaciones = monitor.obtener_llamados_sistema_propio(vistos={"arce-municipal:i111": {}})

        self.assertEqual(licitaciones, [])
        mock_detalle.assert_not_called()

    @patch("monitor._detalle_llamado_sistema_propio")
    @patch("monitor._ids_i_vigentes")
    def test_procesa_ambos_incisos_montevideo_y_canelones(self, mock_ids, mock_detalle):
        mock_ids.side_effect = lambda inciso: {98: ["i111"], 81: ["i222"]}[inciso]
        mock_detalle.side_effect = lambda id_, organismo: {
            "url": f"https://example.com/{id_}", "tipo_y_numero": id_, "objeto": "", "fecha_publicacion": "",
        }

        licitaciones = monitor.obtener_llamados_sistema_propio(vistos={})

        self.assertEqual({lic["id"] for lic in licitaciones}, {"arce-municipal:i111", "arce-municipal:i222"})

    @patch("monitor._detalle_llamado_sistema_propio")
    @patch("monitor._ids_i_vigentes")
    def test_sin_objeto_la_descripcion_es_solo_el_organismo(self, mock_ids, mock_detalle):
        mock_ids.side_effect = lambda inciso: ["i111"] if inciso == 98 else []
        mock_detalle.return_value = {
            "url": "https://example.com/i111", "tipo_y_numero": "i111", "objeto": "", "fecha_publicacion": "",
        }

        licitaciones = monitor.obtener_llamados_sistema_propio(vistos={})

        self.assertEqual(licitaciones[0]["descripcion"], "Intendencia de Montevideo")


class TestObtenerLlamadosSistemaPropioSeguro(unittest.TestCase):
    """monitor._obtener_llamados_sistema_propio_seguro(): nunca debe
    propagar una excepción — un cambio de maquetación en el buscador de
    ARCE no debe tirar abajo la corrida principal del feed OCDS/RSS."""

    @patch("monitor.obtener_llamados_sistema_propio")
    def test_excepcion_inesperada_devuelve_lista_vacia(self, mock_obtener):
        mock_obtener.side_effect = RuntimeError("cambio de maquetación inesperado")

        self.assertEqual(monitor._obtener_llamados_sistema_propio_seguro({}), [])

    @patch("monitor.obtener_llamados_sistema_propio")
    def test_sin_error_devuelve_lo_mismo_que_obtener_llamados_sistema_propio(self, mock_obtener):
        mock_obtener.return_value = [{"id": "arce-municipal:i111"}]

        self.assertEqual(monitor._obtener_llamados_sistema_propio_seguro({}), [{"id": "arce-municipal:i111"}])


class TestMainCombinaFeedOcdsConSistemaPropio(unittest.TestCase):
    """main() debe sumar lo que encuentra obtener_llamados_sistema_propio()
    (Montevideo/Canelones) a lo que ya traía obtener_licitaciones() (feed
    OCDS/RSS) y procesar todo con el mismo loop — ver nota 2026-11-30."""

    def _lic(self, id_, titulo, fecha="2026-11-29"):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "items_pliego": [],
            "codigos_articulo": [],
        }

    def _informe_falso(self):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=60, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor._obtener_llamados_sistema_propio_seguro")
    @patch("monitor.obtener_licitaciones")
    def test_llamados_de_ambas_fuentes_llegan_al_catalogo(
        self, mock_obtener_ocds, mock_obtener_municipal, mock_cargar_vistos, mock_guardar_vistos,
        mock_es_relevante, mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email,
        mock_datetime, mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 11, 30, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()
        mock_cargar_vistos.return_value = {}
        mock_es_relevante.return_value = (True, "moquette", "rubro", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        mock_obtener_ocds.return_value = [self._lic("llamado-1390410", "Licitación Abreviada 50/2026")]
        mock_obtener_municipal.return_value = [
            self._lic("arce-municipal:i507206", "Compra Directa D201226/2026")
        ]

        monitor.main()

        # No se compara el dict `vistos` recibido tal cual contra {} porque
        # es el MISMO objeto mutable que main() sigue completando después
        # de esta llamada — para cuando se inspecciona call_args ya no
        # refleja el estado en el momento de la llamada real. Lo que
        # importa acá es que se llamó una sola vez, al principio.
        mock_obtener_municipal.assert_called_once()
        self.assertEqual(mock_catalogo.registrar_llamado.call_count, 2)
        ids_registrados = {args[0]["id"] for args, _ in mock_catalogo.registrar_llamado.call_args_list}
        self.assertEqual(ids_registrados, {"llamado-1390410", "arce-municipal:i507206"})


class TestEtapa1ReintentoDeLecturaIncompletaYNotificaciones(unittest.TestCase):
    """Etapa 1 (ESPECIFICACION_IMPLEMENTACION.md, Hallazgo 3 + 7 + 9):
    - Un pliego marcado "incompleta" en una corrida anterior se reintenta
      en la siguiente aunque el hash no haya cambiado (antes, un hash
      idéntico cortaba el procesamiento antes de mirar esto).
    - Una vez agotados MAX_REINTENTOS_LECTURA_INCOMPLETA, se deja de
      insistir.
    - Un reintento que confirma exactamente lo mismo que ya se había
      notificado antes no duplica el email.
    """

    def _lic(self, id_="lic-1", titulo="Licitación con pliego", documentos=None, items_pliego=None):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": "2026-12-01",
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": documentos or [],
            "items_pliego": items_pliego or [],
        }

    def _informe_falso(self, score=60):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_lectura_incompleta_se_reintenta_aunque_el_hash_no_cambie(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()
        mock_enviar_email.return_value = True

        lic = self._lic()
        hash_actual = monitor._hash_contenido(lic)

        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": lic["titulo"],
                "hash": hash_actual,  # SIN cambios respecto a la corrida anterior
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-11-20T10:00:00",
                "notificaciones": 0,
                "relevante_la_ultima_vez": False,
                "estado_lectura": "incompleta",
                "detalle_lectura_incompleta": ["pliego.pdf: OCR no devolvió texto reconocible"],
                "intentos_relectura": 1,
            }
        }
        mock_obtener.return_value = [lic]
        # Esta vez (reintento) la lectura se resuelve y resulta relevante.
        mock_es_relevante.return_value = (
            True, "piso vinílico", "título/descripción/ítems", "texto del pliego", "ok", [],
        )
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main()

        # Se reevaluó pese a que el hash no cambió — antes, esto se hubiera
        # saltado por la rama "else: continue".
        mock_es_relevante.assert_called_once()
        mock_catalogo.registrar_llamado.assert_called_once()
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, _omitidas, _novedades = args
        self.assertEqual([l["titulo"] for l in nuevas_enviadas], [lic["titulo"]])

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["estado_lectura"], "ok")
        self.assertEqual(guardado["lic-1"]["intentos_relectura"], 0)
        self.assertEqual(guardado["lic-1"]["notificaciones"], 1)
        self.assertTrue(guardado["lic-1"]["relevante_la_ultima_vez"])
        self.assertFalse(guardado["lic-1"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_lectura_incompleta_deja_de_reintentarse_tras_agotar_el_tope(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat

        lic = self._lic()
        hash_actual = monitor._hash_contenido(lic)

        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": lic["titulo"],
                "hash": hash_actual,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-11-01T10:00:00",
                "notificaciones": 0,
                "relevante_la_ultima_vez": False,
                "estado_lectura": "incompleta",
                "detalle_lectura_incompleta": ["pliego.pdf: error de red"],
                "intentos_relectura": monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA,  # tope ya alcanzado
            }
        }
        mock_obtener.return_value = [lic]

        monitor.main()

        # Ya se agotaron los reintentos: no se vuelve a llamar es_relevante
        # para este id (se toma la rama "else: continue", igual que
        # cualquier otro ítem con hash sin cambios).
        mock_es_relevante.assert_not_called()
        mock_catalogo.registrar_llamado.assert_not_called()
        mock_enviar_email.assert_not_called()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["intentos_relectura"], monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA)

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_relectura_que_confirma_lo_mismo_no_duplica_el_email(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic()
        hash_actual = monitor._hash_contenido(lic)

        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": lic["titulo"],
                "hash": hash_actual,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-11-01T10:00:00",
                "notificaciones": 1,
                "relevante_la_ultima_vez": True,  # YA se había notificado como relevante
                "estado_lectura": "incompleta",   # pero un documento adicional había fallado
                "detalle_lectura_incompleta": ["anexo2.pdf: error de red"],
                "intentos_relectura": 1,
                "notificacion_pendiente": False,
            }
        }
        mock_obtener.return_value = [lic]
        # El reintento esta vez lee todo bien y CONFIRMA que sigue siendo
        # relevante (mismo resultado que ya se había notificado antes).
        mock_es_relevante.return_value = (
            True, "piso vinílico", "título/descripción/ítems", "texto del pliego", "ok", [],
        )
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main()

        mock_es_relevante.assert_called_once()
        # Sigue entrando al catálogo (catalogo.registrar_llamado no depende
        # de si se notifica o no)...
        mock_catalogo.registrar_llamado.assert_called_once()
        # ...pero NO se duplica el email: no hay nada "notificable" nuevo.
        mock_enviar_email.assert_not_called()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["estado_lectura"], "ok")
        self.assertEqual(guardado["lic-1"]["notificaciones"], 1)  # sin incrementar
        self.assertFalse(guardado["lic-1"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_falla_de_envio_no_pierde_la_notificacion(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Hallazgo 9: si enviar_email() devuelve False (Gmail caído,
        credenciales rechazadas, etc.), la notificación NO se pierde — no
        se cuenta como enviada, pero queda pendiente para la próxima
        corrida en vez de marcarse "notificada" igual."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()
        mock_enviar_email.return_value = False  # Gmail caído / rechazó el envío

        lic = self._lic()
        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main()

        mock_enviar_email.assert_called_once()
        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["notificaciones"], 0)
        self.assertTrue(guardado["lic-1"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_notificacion_pendiente_se_reintenta_y_se_confirma_en_la_proxima_corrida(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Continuación del escenario anterior: una corrida posterior, con
        notificacion_pendiente=True arrastrado de la corrida que falló,
        reintenta el ENVÍO (no la evaluación de relevancia) aunque el hash
        no haya cambiado — y esta vez, con Gmail funcionando, confirma la
        notificación."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()
        mock_enviar_email.return_value = True  # esta vez Gmail SÍ acepta el envío

        lic = self._lic()
        hash_actual = monitor._hash_contenido(lic)
        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": lic["titulo"],
                "hash": hash_actual,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-12-01T09:00:00",
                "notificaciones": 0,             # la corrida anterior falló al enviar
                "relevante_la_ultima_vez": True,
                "estado_lectura": "ok",
                "detalle_lectura_incompleta": [],
                "intentos_relectura": 0,
                "notificacion_pendiente": True,  # quedó pendiente de la corrida anterior
            }
        }
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main()

        # El hash no cambió, pero notificacion_pendiente=True forzó la
        # reevaluación (ver "necesita_reevaluacion" en main()).
        mock_es_relevante.assert_called_once()
        mock_enviar_email.assert_called_once()
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, _omitidas, _novedades = args
        self.assertEqual([l["titulo"] for l in nuevas_enviadas], [lic["titulo"]])

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["notificaciones"], 1)
        self.assertFalse(guardado["lic-1"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_sin_email_no_cuenta_como_notificado_pero_resuelve_el_pendiente(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """--sin-email (enviar_email_flag=False) es una supresión
        deliberada, no una falla: no debe incrementar "notificaciones"
        (pedido explícito del usuario: el contador debe reflejar correos
        EFECTIVAMENTE enviados), pero tampoco debe dejar el id reintentando
        para siempre — se resuelve notificacion_pendiente=False."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic()
        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main(enviar_email_flag=False)

        mock_enviar_email.assert_not_called()
        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-1"]["notificaciones"], 0)
        self.assertFalse(guardado["lic-1"]["notificacion_pendiente"])


class TestEnviarEmailDevuelveSiRealmenteSeEnvio(unittest.TestCase):
    """Etapa 1 (Hallazgo 9): enviar_email() pasa de no tener ningún
    `return` explícito (siempre None, incluso si el envío fallaba) a
    devolver bool — main() usa este valor para decidir si confirma o no
    la notificación en vistos (ver TestEtapa1ReintentoDeLecturaIncompletaYNotificaciones)."""

    def _lic(self):
        return {
            "titulo": "Compra de pisos vinílicos",
            "descripcion": "desc",
            "fecha": "2026-12-01",
            "url": "https://example.com/llamado-1",
            "url_ficha": "https://example.com/llamado-1",
            "documentos": [],
            "items_pliego": [],
        }

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_envio_exitoso_devuelve_true(self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"

        self.assertTrue(monitor.enviar_email([self._lic()], []))

    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_sin_credenciales_devuelve_false(self, mock_gmail_user, mock_gmail_pass, mock_dest):
        mock_gmail_user.return_value = None
        mock_gmail_pass.return_value = None
        mock_dest.return_value = "martin@example.com"

        self.assertFalse(monitor.enviar_email([self._lic()], []))

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_falla_smtp_no_cubierta_por_los_except_especificos_devuelve_false_sin_propagar(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"
        # Un error de conexión (no es SMTPRecipientsRefused ni
        # SMTPResponseException, los dos únicos except específicos) — antes
        # esto se propagaba sin capturar y tiraba abajo el resto de main().
        mock_smtp.return_value.__enter__.side_effect = OSError("Network is unreachable")

        self.assertFalse(monitor.enviar_email([self._lic()], []))

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_smtp_recipients_refused_devuelve_false(self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp):
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"
        server = mock_smtp.return_value.__enter__.return_value
        server.sendmail.side_effect = monitor.smtplib.SMTPRecipientsRefused(
            {"martin@example.com": (550, b"rejected")}
        )

        self.assertFalse(monitor.enviar_email([self._lic()], []))

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_rechazo_parcial_de_destinatarios_no_se_trata_como_fallo_total(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        """Corrección del usuario (tercera ronda): server.sendmail() solo
        devuelve un dict de rechazados (en vez de lanzar SMTPRecipientsRefused)
        cuando AL MENOS UN destinatario sí recibió el correo — por contrato de
        smtplib, "return senderrs" solo se alcanza cuando "somebody got our
        mail". Tratar esto como fallo total (devolver False) haría que la
        próxima corrida reintente el envío completo y duplique el correo a
        quienes ya lo recibieron. enviar_email() debe seguir devolviendo True
        en este caso, solo logueando el rechazo parcial."""
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com,colega@example.com"
        server = mock_smtp.return_value.__enter__.return_value
        server.sendmail.return_value = {"colega@example.com": (550, b"User unknown")}

        self.assertTrue(monitor.enviar_email([self._lic()], []))

    @patch("monitor.smtplib.SMTP_SSL")
    @patch("monitor.settings.email_destino")
    @patch("monitor.settings.gmail_app_password")
    @patch("monitor.settings.gmail_user")
    def test_dest_se_pasa_como_string_unico_no_como_lista(
        self, mock_gmail_user, mock_gmail_pass, mock_dest, mock_smtp,
    ):
        """Documenta por qué el rechazo parcial es hoy inalcanzable en
        producción: EMAIL_DESTINO (vía settings.email_destino()) se pasa tal
        cual a server.sendmail(), sin separarlo en una lista de direcciones
        — smtplib envuelve un string bare en una lista de UN elemento, así
        que "ese uno rechazado" siempre coincide con "todos rechazados" y
        dispara SMTPRecipientsRefused en vez de devolver un dict parcial."""
        mock_gmail_user.return_value = "bot@example.com"
        mock_gmail_pass.return_value = "x"
        mock_dest.return_value = "martin@example.com"
        server = mock_smtp.return_value.__enter__.return_value
        server.sendmail.return_value = {}

        monitor.enviar_email([self._lic()], [])

        _from, to_addrs, _msg = server.sendmail.call_args[0]
        self.assertEqual(to_addrs, "martin@example.com")
        self.assertIsInstance(to_addrs, str)


class TestObtenerTodasLasFuentesUsadaPorLosTresModos(unittest.TestCase):
    """Etapa 1 (Hallazgo 8): antes, main() era el único de los 3 modos que
    combinaba el feed OCDS/RSS principal con el buscador municipal propio
    de Montevideo/Canelones — auditar() y
    enviar_email_de_prueba_rango_fechas() solo veían el feed principal.
    obtener_todas_las_fuentes() centraliza la unión para los 3 modos."""

    def _lic(self, id_, titulo, fecha="2026-12-01"):
        return {
            "id": id_, "titulo": titulo, "descripcion": "desc", "fecha": fecha,
            "url": f"https://example.com/{id_}", "url_ficha": f"https://example.com/{id_}",
            "documentos": [], "items_pliego": [],
        }

    @patch("monitor.es_relevante")
    @patch("monitor._obtener_llamados_sistema_propio_seguro")
    @patch("monitor.obtener_licitaciones")
    def test_auditar_combina_ambas_fuentes(self, mock_obtener_ocds, mock_obtener_municipal, mock_es_relevante):
        mock_obtener_ocds.return_value = [self._lic("llamado-1", "Llamado OCDS")]
        mock_obtener_municipal.return_value = [self._lic("arce-municipal:i1", "Llamado municipal")]
        mock_es_relevante.return_value = (False, None, None, "", "ok", [])

        monitor.auditar()

        mock_obtener_municipal.assert_called_once()
        ids_evaluados = {args[0]["id"] for args, _ in mock_es_relevante.call_args_list}
        self.assertEqual(ids_evaluados, {"llamado-1", "arce-municipal:i1"})

    @patch("monitor.es_relevante")
    @patch("monitor._obtener_llamados_sistema_propio_seguro")
    @patch("monitor.obtener_licitaciones")
    def test_enviar_email_de_prueba_rango_fechas_combina_ambas_fuentes(
        self, mock_obtener_ocds, mock_obtener_municipal, mock_es_relevante,
    ):
        mock_obtener_ocds.return_value = [self._lic("llamado-2", "Llamado OCDS", fecha="2026-12-01")]
        mock_obtener_municipal.return_value = [
            self._lic("arce-municipal:i2", "Llamado municipal", fecha="2026-12-01")
        ]
        mock_es_relevante.return_value = (False, None, None, "", "ok", [])

        monitor.enviar_email_de_prueba_rango_fechas("2026-12-01", "2026-12-01")

        mock_obtener_municipal.assert_called_once()
        ids_evaluados = {args[0]["id"] for args, _ in mock_es_relevante.call_args_list}
        self.assertEqual(ids_evaluados, {"llamado-2", "arce-municipal:i2"})


class TestEsRelevanteDevuelveEstadoDeLecturaIncompleta(unittest.TestCase):
    """Corrección del usuario (segunda ronda, punto 4): confirmar la
    cadena completa fallo de OCR -> DocumentoExtraido.error ->
    PliegoExtraido.documentos_con_error -> estado_lectura="incompleta",
    y que _texto_pliego_enriquecido() (dentro de es_relevante()) de verdad
    deja el PliegoExtraido cacheado en lic["_pliego_leido"] para que
    _estado_lectura() lo pueda leer — no alcanza con confiar en que el
    diff "se ve bien"."""

    @patch("monitor._leer_pliego")
    def test_documento_con_error_se_traduce_en_estado_lectura_incompleta(self, mock_leer_pliego):
        mock_pliego = monitor.parser_mod.PliegoExtraido(
            documentos=[
                monitor.parser_mod.DocumentoExtraido(
                    nombre="pliego_escaneado.pdf", url="http://x/pliego_escaneado.pdf", tipo="pdf",
                    texto="",
                    error=(
                        "OCR intentado sobre un PDF con imagen incrustada y sin texto "
                        "extraíble, pero no devolvió ningún texto reconocible"
                    ),
                )
            ]
        )
        mock_leer_pliego.return_value = mock_pliego

        lic = {
            "titulo": "Compra Directa 161/2026",
            "descripcion": "Adquisición de piso de goma (Tatami) encastrable.",
            "documentos": ["http://x/pliego_escaneado.pdf"],
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-1378007",
        }
        relevante, kw, fuente, texto_pliego, estado_lectura, detalle = monitor.es_relevante(lic)

        self.assertTrue(relevante)
        mock_leer_pliego.assert_called_once_with(lic)
        # El PliegoExtraido queda cacheado en el propio lic (ver
        # _texto_pliego_enriquecido(), dentro de es_relevante()) — es
        # justo lo que _estado_lectura() necesita leer vía
        # lic.get("_pliego_leido") para derivar el estado.
        self.assertIs(lic["_pliego_leido"], mock_pliego)
        self.assertEqual(mock_pliego.documentos_con_error, [mock_pliego.documentos[0]])
        self.assertEqual(estado_lectura, "incompleta")
        self.assertEqual(len(detalle), 1)
        self.assertIn("pliego_escaneado.pdf", detalle[0])
        self.assertIn("OCR intentado", detalle[0])

    @patch("monitor._leer_pliego")
    def test_documento_sin_error_se_traduce_en_estado_lectura_ok(self, mock_leer_pliego):
        mock_pliego = monitor.parser_mod.PliegoExtraido(
            documentos=[
                monitor.parser_mod.DocumentoExtraido(
                    nombre="pliego.pdf", url="http://x/pliego.pdf", tipo="pdf",
                    texto="Secretaría Nacional del Deporte. Fecha de apertura: 15/10/2026.",
                )
            ]
        )
        mock_leer_pliego.return_value = mock_pliego

        lic = {
            "titulo": "Compra Directa 161/2026",
            "descripcion": "Adquisición de piso de goma (Tatami) encastrable.",
            "documentos": ["http://x/pliego.pdf"],
            "url": "https://www.comprasestatales.gub.uy/ocds/release/llamado-1378007",
        }
        relevante, kw, fuente, texto_pliego, estado_lectura, detalle = monitor.es_relevante(lic)

        self.assertTrue(relevante)
        self.assertIs(lic["_pliego_leido"], mock_pliego)
        self.assertEqual(estado_lectura, "ok")
        self.assertEqual(detalle, [])


class TestEtapa1CorreccionesSegundaRonda(unittest.TestCase):
    """Segunda ronda de revisión del usuario sobre la Etapa 1 (2026-12-01):
    cuatro problemas concretos sobre el diff ya entregado, más la pregunta
    de si MAX_REINTENTOS_LECTURA_INCOMPLETA=3 debía permitir 3 reintentos
    reales (y no 2, como hacía el conteo original). Ver la sección de
    correcciones en ESPECIFICACION_IMPLEMENTACION.md."""

    def _lic(self, id_="lic-1", titulo="Licitación con pliego", fecha="2026-12-01", documentos=None, items_pliego=None):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": documentos or [],
            "items_pliego": items_pliego or [],
        }

    def _informe_falso(self, score=60):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_excluido_por_antiguedad_no_queda_pendiente_de_reintento(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Corrección del usuario, punto 1: un ítem relevante pero excluido
        del email por antigüedad (DIAS_MAX_PARA_ALERTA_POR_MAIL) nunca se
        intentó notificar — no debe quedar "notificacion_pendiente",
        porque si no se reprocesaría para siempre sin necesidad."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 8, 19, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        # Publicado hace 18 días: para que igual se analice (sin saltearse
        # por backlog viejo) se simula una recuperación de caída, igual
        # que test_backlog_viejo_si_entra_al_catalogo_recuperando_de_una_
        # caida ya existente — lo que se está probando acá es la etapa
        # SIGUIENTE (el filtro de antigüedad del email), no el chequeo de
        # backlog en sí.
        lic = self._lic(id_="lic-viejo", titulo="Backlog de hace semanas", fecha="2026-08-01")
        mock_cargar_vistos.return_value = {"_meta": {"ultima_corrida_exitosa": "2026-08-17T10:00:00"}}
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main()

        mock_catalogo.registrar_llamado.assert_called_once()
        mock_enviar_email.assert_not_called()
        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertFalse(guardado["lic-viejo"]["notificacion_pendiente"])
        self.assertEqual(guardado["lic-viejo"]["notificaciones"], 0)

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_excluido_por_techo_no_queda_pendiente_de_reintento(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Corrección del usuario, punto 1 (continuación): lo mismo que la
        antigüedad, pero para el techo MAX_ALERTAS_POR_EMAIL."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()
        mock_enviar_email.return_value = True

        # Un item extra por encima del techo, con un score estrictamente
        # más bajo que todos los demás (scores decrecientes y únicos por
        # índice) para que quede SIN AMBIGÜEDAD como el único excluido por
        # el techo tras el sort estable — así se puede afirmar con
        # precisión cuál id quedó afuera, en vez de "alguno de estos".
        n = monitor.MAX_ALERTAS_POR_EMAIL + 1
        licitaciones = [self._lic(id_=f"id-{i}", titulo=f"Lic {i}") for i in range(n)]
        scores = {f"id-{i}": 90 - i for i in range(n)}  # id-0 es el de mayor score, id-(n-1) el de menor

        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = licitaciones
        mock_es_relevante.side_effect = lambda lic: (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])

        def _analizar(titulo, url, texto, errores, codigos_articulo=None, items_pliego=None):
            idx = int(titulo.split()[-1])
            return self._informe_falso(score=scores[f"id-{idx}"])

        mock_report_mod.analizar_licitacion.side_effect = _analizar

        monitor.main()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        id_excluida = f"id-{n - 1}"  # el de menor score — el único que no entra en el techo
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, _omitidas, _novedades = args
        self.assertNotIn(id_excluida, [lic["id"] for lic in nuevas_enviadas])
        self.assertEqual(len(nuevas_enviadas), monitor.MAX_ALERTAS_POR_EMAIL)

        self.assertEqual(guardado["id-0"]["notificaciones"], 1)
        self.assertFalse(guardado["id-0"]["notificacion_pendiente"])

        self.assertFalse(
            guardado[id_excluida]["notificacion_pendiente"],
            f"{id_excluida} quedó excluida por el techo, no debería quedar pendiente",
        )
        self.assertEqual(guardado[id_excluida]["notificaciones"], 0)

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_pendiente_por_falla_smtp_sobrevive_sin_email_y_se_confirma_en_la_normal_siguiente(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Corrección del usuario, punto 2: secuencia de 3 corridas —
        (1) falla el envío real (SMTP caído), (2) --sin-email (debug
        local), (3) corrida normal con el envío funcionando. La
        notificación debe seguir pendiente después de (1) y (2), y recién
        confirmarse en (3) — --sin-email no debe cancelar un pendiente
        heredado de una falla real."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic()
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        # --- Corrida 1: falla el envío real ---
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_cargar_vistos.return_value = {}
        mock_enviar_email.return_value = False
        monitor.main()

        guardado_1 = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_1["lic-1"]["notificaciones"], 0)
        self.assertTrue(guardado_1["lic-1"]["notificacion_pendiente"])

        # --- Corrida 2: --sin-email (debug local) ---
        mock_datetime.now.return_value = datetime(2026, 12, 1, 15, 0)
        mock_cargar_vistos.return_value = guardado_1
        mock_enviar_email.reset_mock()
        monitor.main(enviar_email_flag=False)

        mock_enviar_email.assert_not_called()
        guardado_2 = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_2["lic-1"]["notificaciones"], 0)
        self.assertTrue(
            guardado_2["lic-1"]["notificacion_pendiente"],
            "--sin-email no debería cancelar un pendiente heredado de una falla real de SMTP",
        )

        # --- Corrida 3: normal, el envío funciona ---
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_cargar_vistos.return_value = guardado_2
        mock_enviar_email.return_value = True
        monitor.main()

        guardado_3 = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_3["lic-1"]["notificaciones"], 1)
        self.assertFalse(guardado_3["lic-1"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_relectura_incompleta_con_resultado_negativo_preserva_el_antecedente_y_no_duplica_email(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Corrección del usuario, punto 3: si una licitación ya notificada
        como relevante (relevante_la_ultima_vez=True) tiene, en una
        corrida de reintento, una lectura incompleta que esta vez no
        encuentra match (relevante=False), NO se debe pisar el antecedente
        con False — se preserva, para que la relectura siguiente que SÍ
        confirme relevancia no dispare un email duplicado."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic()
        hash_actual = monitor._hash_contenido(lic)

        # --- Corrida 1: ya notificada antes, esta vez la relectura
        # (todavía pendiente de resolverse, por eso estado_lectura ya
        # venía "incompleta") da un resultado negativo no confiable.
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": lic["titulo"],
                "hash": hash_actual,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-11-01T10:00:00",
                "notificaciones": 1,
                "relevante_la_ultima_vez": True,
                "estado_lectura": "incompleta",
                "detalle_lectura_incompleta": ["doc.pdf: error de red"],
                "intentos_relectura": 1,
                "notificacion_pendiente": False,
            }
        }
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (False, None, None, "", "incompleta", ["doc.pdf: error de red (otra vez)"])

        monitor.main()

        mock_es_relevante.assert_called_once()  # se reevaluó por estado_lectura="incompleta"
        mock_catalogo.registrar_llamado.assert_not_called()  # relevante=False esta vez: no entra al catálogo
        mock_enviar_email.assert_not_called()

        guardado_1 = mock_guardar_vistos.call_args_list[-1][0][0]
        # El antecedente NO se pierde pese a que esta corrida dio False.
        self.assertTrue(guardado_1["lic-1"]["relevante_la_ultima_vez"])
        self.assertEqual(guardado_1["lic-1"]["estado_lectura"], "incompleta")
        self.assertEqual(guardado_1["lic-1"]["notificaciones"], 1)  # sin cambios

        # --- Corrida 2: la relectura ahora sí se completa y confirma
        # relevancia — no debe duplicar el email.
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_cargar_vistos.return_value = guardado_1
        mock_es_relevante.reset_mock()
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "texto", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        monitor.main()

        mock_es_relevante.assert_called_once()
        mock_catalogo.registrar_llamado.assert_called_once()  # sí entra al catálogo esta vez
        mock_enviar_email.assert_not_called()  # pero NO se duplica el email

        guardado_2 = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_2["lic-1"]["estado_lectura"], "ok")
        self.assertEqual(guardado_2["lic-1"]["notificaciones"], 1)  # sigue en 1, no se duplicó

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_reintento_de_aviso_de_modificacion_tras_fallo_de_envio_conserva_clasificacion(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Pedido explícito del usuario: un aviso de "modificada" cuyo
        envío falló se reintenta en la corrida siguiente con una
        clasificación (score) correcta y recién calculada — no un
        placeholder ni datos corruptos, aunque el reintento pase por el
        camino de es_relevante() y no por la rama de "modificadas" (el
        hash ya no vuelve a cambiar en el reintento)."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic_v1 = self._lic(items_pliego=[{"descripcion": "versión original"}])
        hash_v1 = monitor._hash_contenido(lic_v1)
        lic_v2 = self._lic(items_pliego=[{"descripcion": "versión modificada"}])
        hash_v2 = monitor._hash_contenido(lic_v2)
        self.assertNotEqual(hash_v1, hash_v2)

        # --- Corrida 1: cambia el hash de un llamado ya relevante -> rama
        # "modificadas" -> falla el envío.
        mock_datetime.now.return_value = datetime(2026, 12, 1, 9, 0)
        mock_cargar_vistos.return_value = {
            "lic-1": {
                "titulo": lic_v1["titulo"],
                "hash": hash_v1,
                "hash_version": monitor.HASH_CONTENIDO_VERSION,
                "primera_deteccion": "2026-11-01T10:00:00",
                "notificaciones": 1,
                "relevante_la_ultima_vez": True,
                "estado_lectura": "ok",
                "detalle_lectura_incompleta": [],
                "intentos_relectura": 0,
                "notificacion_pendiente": False,
            }
        }
        mock_obtener.return_value = [lic_v2]
        mock_enviar_email.return_value = False

        monitor.main()

        mock_es_relevante.assert_not_called()  # rama "modificadas": no reevalúa relevancia
        guardado_1 = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_1["lic-1"]["hash"], hash_v2)
        self.assertEqual(guardado_1["lic-1"]["notificaciones"], 1)  # sin confirmar, falló el envío
        self.assertTrue(guardado_1["lic-1"]["notificacion_pendiente"])

        # --- Corrida 2: mismo hash (v2) que quedó guardado — el reintento
        # entra por es_relevante() (ya no por "modificadas", el hash no
        # volvió a cambiar), con una clasificación real y distinta (score
        # 77) para confirmar que no es un valor arrastrado/placeholder.
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_cargar_vistos.return_value = guardado_1
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso(score=77)
        mock_enviar_email.reset_mock()
        mock_enviar_email.return_value = True

        monitor.main()

        mock_es_relevante.assert_called_once()
        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, _omitidas, _novedades = args
        self.assertEqual(len(nuevas_enviadas), 1)
        self.assertEqual(nuevas_enviadas[0]["clasificacion"].puntaje, 77)

        guardado_2 = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_2["lic-1"]["notificaciones"], 2)
        self.assertFalse(guardado_2["lic-1"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_reintentos_de_lectura_incompleta_permite_exactamente_max_reintentos_tras_el_intento_original(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Confirma la semántica corregida de MAX_REINTENTOS_LECTURA_
        INCOMPLETA: el intento ORIGINAL que queda incompleto no cuenta
        como reintento — recién a partir de la segunda corrida (la
        primera reevaluación) se empieza a contar. Con MAX=3 se permiten
        3 reintentos reales después del intento original (4 intentos en
        total) antes de dejar de insistir."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic()
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (False, None, None, "", "incompleta", ["doc.pdf: error de red"])
        mock_cargar_vistos.return_value = {}

        intentos_esperados_tras_cada_corrida = [0, 1, 2, 3]
        vistos_actual: dict = {}
        for i, intentos_esperados in enumerate(intentos_esperados_tras_cada_corrida, start=1):
            mock_datetime.now.return_value = datetime(2026, 12, i, 9, 0)
            mock_cargar_vistos.return_value = vistos_actual
            mock_es_relevante.reset_mock()

            monitor.main()

            # Hasta la corrida 4 inclusive, siempre se reevalúa (corrida 1:
            # es nueva; corridas 2-4: intentos_relectura previo < 3).
            mock_es_relevante.assert_called_once()
            vistos_actual = mock_guardar_vistos.call_args_list[-1][0][0]
            self.assertEqual(vistos_actual["lic-1"]["intentos_relectura"], intentos_esperados)
            self.assertEqual(vistos_actual["lic-1"]["estado_lectura"], "incompleta")

        # Corrida 5: ya se agotaron los 3 reintentos (intentos_relectura
        # quedó en 3) — no se vuelve a llamar es_relevante().
        mock_datetime.now.return_value = datetime(2026, 12, 5, 9, 0)
        mock_cargar_vistos.return_value = vistos_actual
        mock_es_relevante.reset_mock()

        monitor.main()

        mock_es_relevante.assert_not_called()
        vistos_final = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(vistos_final["lic-1"]["intentos_relectura"], 3)


class TestEtapa1PersistenciaDePendientesAntesDelEnvio(unittest.TestCase):
    """Quinta ronda de revisión del usuario (2026-12-02): notificacion_
    pendiente se activa después de los filtros de antigüedad/techo, pero
    antes de esta corrección solo quedaba en memoria hasta el guardado
    final de guardar_vistos() (después de intentar enviar_email() y de la
    reconciliación). El checkpoint periódico intra-corrida
    (CHECKPOINT_CADA_N_ITEMS) solo corre DENTRO del loop de procesamiento,
    que ya terminó para cuando se activa el pendiente — así que si el
    proceso se interrumpía entre la activación y ese guardado final (ej.
    timeout del workflow durante el envío del email), el disco quedaba con
    el hash ya actualizado (eso sí lo persistía el checkpoint del loop)
    pero notificacion_pendiente=False — la próxima corrida no detectaba
    nada para reintentar y la notificación se perdía en silencio para
    siempre. Ahora se persiste inmediatamente después de activar el
    pendiente, ANTES de llamar a enviar_email()."""

    def _lic(self, id_="lic-1", titulo="Compra Directa 1/2026", fecha="2026-12-01"):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "items_pliego": [],
        }

    def _informe_falso(self, score=60):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_pendiente_queda_persistido_antes_de_llamar_a_enviar_email(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic()
        mock_cargar_vistos.return_value = {}
        mock_obtener.return_value = [lic]
        mock_es_relevante.return_value = (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.return_value = self._informe_falso()

        orden_de_llamadas: list[str] = []
        estado_pendiente_al_momento_de_guardar: list[bool | None] = []

        def fake_guardar_vistos(vistos):
            orden_de_llamadas.append("guardar_vistos")
            entrada = vistos.get(lic["id"])
            estado_pendiente_al_momento_de_guardar.append(
                entrada.get("notificacion_pendiente") if entrada else None
            )

        def fake_enviar_email(*args, **kwargs):
            orden_de_llamadas.append("enviar_email")
            return True

        mock_guardar_vistos.side_effect = fake_guardar_vistos
        mock_enviar_email.side_effect = fake_enviar_email

        monitor.main()

        # guardar_vistos() tiene que haberse llamado al menos una vez antes
        # que enviar_email() (y al menos otra vez después, al cierre).
        self.assertIn("guardar_vistos", orden_de_llamadas)
        self.assertIn("enviar_email", orden_de_llamadas)
        indice_primer_guardado = orden_de_llamadas.index("guardar_vistos")
        indice_envio = orden_de_llamadas.index("enviar_email")
        self.assertLess(
            indice_primer_guardado, indice_envio,
            "guardar_vistos() debe llamarse antes que enviar_email(), no después",
        )
        # Y en ESE primer guardado (el que ocurrió antes de intentar el
        # envío), notificacion_pendiente ya debe estar persistido en True
        # — no alcanza con que el cambio quede solo en memoria hasta el
        # guardado final.
        self.assertTrue(
            estado_pendiente_al_momento_de_guardar[0],
            "notificacion_pendiente debe estar persistido en True ANTES de intentar el envío",
        )


class TestEtapa1SextaRondaResolucionDePendientes(unittest.TestCase):
    """Sexta ronda de revisión del usuario (2026-12-02), tres escenarios
    sobre notificacion_pendiente que no quedaban resueltos explícitamente:
    1) debe tener prioridad sobre los filtros de antigüedad/techo del
       email (si no, puede quedar postergada para siempre); 2) si la
       reevaluación confirma con lectura confiable que ya no es relevante,
       el pendiente debe cancelarse explícitamente, no quedar colgado; 3)
       si la lectura sigue incompleta hasta agotar los reintentos, el
       pendiente debe resolverse (con alerta operativa) en vez de generar
       un ciclo de reprocesamiento sin fin."""

    def _lic(self, id_="lic-1", titulo="Licitación con pliego", fecha="2026-12-01"):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "items_pliego": [],
        }

    def _informe_falso(self, score=60):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    def _previo_pendiente(self, estado_lectura="ok", intentos_relectura=0, fecha_deteccion="2026-11-01T00:00:00"):
        return {
            "titulo": "pendiente de antes",
            "hash": "hash-viejo-irrelevante",
            "hash_version": monitor.HASH_CONTENIDO_VERSION,
            "primera_deteccion": fecha_deteccion,
            "notificaciones": 0,
            "relevante_la_ultima_vez": True,
            "estado_lectura": estado_lectura,
            "detalle_lectura_incompleta": [],
            "intentos_relectura": intentos_relectura,
            "notificacion_pendiente": True,
        }

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_pendiente_previo_tiene_prioridad_sobre_antiguedad_y_techo(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Punto 1: un pendiente heredado de un envío anterior que falló
        no debe quedar afuera del email ni por antigüedad (fecha vieja) ni
        por el techo (MAX_ALERTAS_POR_EMAIL ya lleno con detecciones
        nuevas) — tiene prioridad sobre ambos filtros."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 1, 12, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()
        mock_enviar_email.return_value = True

        # Exactamente MAX_ALERTAS_POR_EMAIL detecciones NUEVAS (sin
        # pendiente previo), publicadas hoy, con scores únicos — llenan el
        # techo justo al límite (ninguna se excluye todavía por técho).
        n = monitor.MAX_ALERTAS_POR_EMAIL
        nuevas_lics = [self._lic(id_=f"nueva-{i}", titulo=f"Nueva {i}", fecha="2026-12-01") for i in range(n)]
        scores = {f"nueva-{i}": 90 - i for i in range(n)}

        # Un ítem adicional que YA venía "notificacion_pendiente=True" de
        # una corrida anterior (SMTP falló): publicado hace mucho (sería
        # excluido por antigüedad) y con el score más bajo de todos (sería
        # excluido por techo si compitiera con los 30 de arriba).
        lic_pendiente = self._lic(id_="lic-pendiente", titulo="Pendiente vieja", fecha="2026-08-01")

        mock_cargar_vistos.return_value = {"lic-pendiente": self._previo_pendiente()}
        mock_obtener.return_value = nuevas_lics + [lic_pendiente]
        mock_es_relevante.side_effect = lambda lic: (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])

        def _analizar(titulo, url, texto, errores, codigos_articulo=None, items_pliego=None):
            if titulo == "Pendiente vieja":
                return self._informe_falso(score=1)  # el más bajo de todos
            idx = int(titulo.split()[-1])
            return self._informe_falso(score=scores[f"nueva-{idx}"])

        mock_report_mod.analizar_licitacion.side_effect = _analizar

        monitor.main()

        args, _ = mock_enviar_email.call_args
        nuevas_enviadas, _modificadas, omitidas, _novedades = args
        ids_enviados = [lic["id"] for lic in nuevas_enviadas]

        # Las 30 nuevas entran todas (el techo se llena justo, nada se
        # excluye todavía) Y el pendiente viejo entra IGUAL, por encima
        # del techo nominal y pese a su fecha vieja — no se le aplicó
        # ninguno de los dos filtros.
        self.assertIn("lic-pendiente", ids_enviados)
        self.assertEqual(len(nuevas_enviadas), n + 1)
        self.assertEqual(omitidas, 0)

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-pendiente"]["notificaciones"], 1)
        self.assertFalse(guardado["lic-pendiente"]["notificacion_pendiente"])

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_pendiente_se_cancela_explicitamente_si_reevaluacion_confirma_no_relevante(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Punto 2: si la reevaluación completa, con lectura CONFIABLE
        (estado_lectura="ok"), confirma que el llamado ya no es relevante,
        el pendiente debe cancelarse explícitamente — no debe quedar
        "notificacion_pendiente=True" colgado para siempre."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic(id_="lic-ya-no-relevante", fecha="2026-12-01")
        mock_cargar_vistos.return_value = {"lic-ya-no-relevante": self._previo_pendiente()}
        mock_obtener.return_value = [lic]
        # Lectura confiable ("ok") que confirma que ya no es relevante.
        mock_es_relevante.return_value = (False, None, None, "", "ok", [])

        monitor.main()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertFalse(
            guardado["lic-ya-no-relevante"]["notificacion_pendiente"],
            "un resultado NO relevante con lectura confiable debe cancelar el pendiente",
        )
        # No había nada más para mandar — no se intenta ningún envío.
        mock_enviar_email.assert_not_called()

    @patch("monitor._enviar_alerta_operativa")
    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_pendiente_se_cancela_y_alerta_al_agotar_reintentos_de_lectura_incompleta(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod, mock_alerta_operativa,
    ):
        """Punto 3: si la lectura sigue incompleta corrida tras corrida
        hasta agotar MAX_REINTENTOS_LECTURA_INCOMPLETA, el pendiente debe
        resolverse (cancelarse, con una alerta operativa para revisión
        manual) en vez de seguir disparando necesita_reevaluacion sin
        límite — evita el ciclo de reprocesamiento infinito."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic(id_="lic-roto", fecha="2026-12-01")
        # Ya veía incompleta, y ya agotó los reintentos (intentos_relectura
        # == MAX_REINTENTOS_LECTURA_INCOMPLETA).
        previo = self._previo_pendiente(
            estado_lectura="incompleta",
            intentos_relectura=monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA,
        )
        mock_cargar_vistos.return_value = {"lic-roto": previo}
        mock_obtener.return_value = [lic]
        # Sigue incompleta en ESTA corrida también.
        mock_es_relevante.return_value = (False, None, None, "", "incompleta", ["pliego.pdf: error de OCR"])

        monitor.main()

        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertFalse(
            guardado["lic-roto"]["notificacion_pendiente"],
            "reintentos agotados con lectura aún incompleta debe resolver (cancelar) el pendiente",
        )
        # intentos_relectura se mantiene en el tope, no sigue subiendo.
        self.assertEqual(guardado["lic-roto"]["intentos_relectura"], monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA)
        mock_alerta_operativa.assert_called_once()
        asunto, cuerpo = mock_alerta_operativa.call_args[0]
        self.assertIn("Licitación con pliego", asunto)  # el título de la licitación entra en el asunto
        self.assertIn("pendiente", asunto.lower())
        self.assertIn("reintentos", cuerpo.lower())
        mock_enviar_email.assert_not_called()


class TestEtapa1SeptimaRondaCasosLimite(unittest.TestCase):
    """Séptima ronda de revisión del usuario (2026-12-02), dos últimos
    casos límite sobre notificacion_pendiente: 1) --sin-email no debe
    activar ni persistir pendientes NUEVOS en el guardado intermedio (solo
    los heredados deben sobrevivir); 2) el agotamiento de reintentos para
    un pendiente debe calcularse con el contador RESULTANTE del intento
    actual (no con el previo, que deja una corrida de más), y una entrada
    que YA llega con el límite agotado no debe disparar otra extracción
    solo porque el pendiente siga activo."""

    def _lic(self, id_="lic-1", titulo="Licitación con pliego", fecha="2026-12-01"):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "items_pliego": [],
        }

    def _informe_falso(self, score=60):
        informe = MagicMock()
        informe.markdown = "informe"
        informe.clasificacion = MagicMock(puntaje=score, nivel=3, simbolo="★★★", etiqueta="Media")
        informe.ya_adjudicados = []
        informe.cierre = None
        return informe

    def _previo_pendiente(self, estado_lectura="ok", intentos_relectura=0):
        return {
            "titulo": "pendiente de antes",
            "hash": "hash-viejo-irrelevante",
            "hash_version": monitor.HASH_CONTENIDO_VERSION,
            "primera_deteccion": "2026-11-01T00:00:00",
            "notificaciones": 0,
            "relevante_la_ultima_vez": True,
            "estado_lectura": estado_lectura,
            "detalle_lectura_incompleta": [],
            "intentos_relectura": intentos_relectura,
            "notificacion_pendiente": True,
        }

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_sin_email_no_persiste_pendiente_nuevo_en_el_guardado_intermedio(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Punto 1: con --sin-email, un ítem recién detectado (sin
        pendiente previo) NUNCA debe aparecer con notificacion_pendiente=
        True en NINGÚN guardado de esta corrida — ni siquiera en uno
        intermedio — porque nunca hubo intención real de mandarlo. Si el
        proceso se "interrumpiera" justo después de cualquiera de los
        guardados capturados acá, el disco no debe mostrar un pendiente
        falso. El heredado, en cambio, debe seguir en True hasta el
        final, como ya garantizaba la quinta/sexta ronda."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic_nueva = self._lic(id_="nueva-sin-email", fecha="2026-12-01")
        lic_heredada = self._lic(id_="heredada-pendiente", fecha="2026-12-01")

        mock_cargar_vistos.return_value = {"heredada-pendiente": self._previo_pendiente()}
        mock_obtener.return_value = [lic_nueva, lic_heredada]
        mock_es_relevante.side_effect = lambda lic: (True, "piso vinílico", "título/descripción/ítems", "", "ok", [])
        mock_report_mod.analizar_licitacion.side_effect = lambda *a, **k: self._informe_falso(score=60)

        snapshots_guardados = []

        def fake_guardar_vistos(v):
            snapshots_guardados.append(json.loads(json.dumps(v)))

        mock_guardar_vistos.side_effect = fake_guardar_vistos

        monitor.main(enviar_email_flag=False)

        # --sin-email: nunca se intenta un envío real.
        mock_enviar_email.assert_not_called()

        # En NINGÚN guardado (ni intermedio ni final) el ítem recién
        # detectado debe aparecer con notificacion_pendiente=True —
        # simula que, aunque el proceso se hubiera interrumpido justo
        # después de cualquiera de estos guardados, el disco nunca
        # muestra un pendiente que nadie intentó mandar de verdad.
        for snap in snapshots_guardados:
            entrada_nueva = snap.get("nueva-sin-email")
            if entrada_nueva is not None:
                self.assertFalse(
                    entrada_nueva.get("notificacion_pendiente"),
                    "un ítem nuevo en --sin-email nunca debe quedar persistido como pendiente",
                )

        # El heredado sigue pendiente hasta el final — --sin-email no lo
        # cancela (no cambia respecto a rondas anteriores).
        guardado_final = snapshots_guardados[-1]
        self.assertTrue(guardado_final["heredada-pendiente"]["notificacion_pendiente"])

    @patch("monitor._enviar_alerta_operativa")
    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_tercer_reintento_incompleto_cancela_pendiente_en_la_misma_corrida(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod, mock_alerta_operativa,
    ):
        """Punto 2 (primera parte): con intentos_relectura previo=2 (van 2
        reintentos) y MAX_REINTENTOS_LECTURA_INCOMPLETA=3, si el 3er
        reintento de ESTA corrida también termina incompleto, el contador
        resultante pasa a 3 — justo el tope — y el pendiente debe
        cancelarse (con alerta) en ESTA MISMA corrida, no recién en la
        siguiente."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        self.assertEqual(monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA, 3)
        lic = self._lic(id_="lic-tercer-reintento", fecha="2026-12-01")
        previo = self._previo_pendiente(estado_lectura="incompleta", intentos_relectura=2)
        mock_cargar_vistos.return_value = {"lic-tercer-reintento": previo}
        mock_obtener.return_value = [lic]
        # El 3er reintento de esta corrida también sigue incompleto.
        mock_es_relevante.return_value = (False, None, None, "", "incompleta", ["pliego.pdf: error de OCR"])

        monitor.main()

        mock_es_relevante.assert_called_once()  # sí se reintentó esta vez (2 < 3)
        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado["lic-tercer-reintento"]["intentos_relectura"], 3)
        self.assertFalse(
            guardado["lic-tercer-reintento"]["notificacion_pendiente"],
            "el 3er reintento fallido debe cancelar el pendiente en la MISMA corrida, "
            "no dejarlo para la siguiente",
        )
        mock_alerta_operativa.assert_called_once()
        mock_enviar_email.assert_not_called()

    @patch("monitor._enviar_alerta_operativa")
    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_limite_ya_agotado_no_dispara_otra_extraccion(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod, mock_alerta_operativa,
    ):
        """Punto 2 (segunda parte): si la entrada YA llega con
        intentos_relectura == MAX_REINTENTOS_LECTURA_INCOMPLETA (agotado
        desde una corrida anterior) y notificacion_pendiente sigue activo,
        no se debe llamar a es_relevante() de nuevo solo porque el
        pendiente siga en True — se resuelve y alerta directo."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic = self._lic(id_="lic-ya-agotado", fecha="2026-12-01")
        previo = self._previo_pendiente(
            estado_lectura="incompleta",
            intentos_relectura=monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA,
        )
        mock_cargar_vistos.return_value = {"lic-ya-agotado": previo}
        mock_obtener.return_value = [lic]

        monitor.main()

        mock_es_relevante.assert_not_called()  # no hace falta otra extracción
        guardado = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertFalse(guardado["lic-ya-agotado"]["notificacion_pendiente"])
        self.assertEqual(guardado["lic-ya-agotado"]["intentos_relectura"], monitor.MAX_REINTENTOS_LECTURA_INCOMPLETA)
        mock_alerta_operativa.assert_called_once()
        mock_enviar_email.assert_not_called()


class TestEtapa1OctavaRondaRamaModificadas(unittest.TestCase):
    """Octava ronda de revisión del usuario (2026-12-02): la rama
    "modificadas" (cambio de hash detectado sobre un llamado ya visto y
    que ya era relevante) activaba notificacion_pendiente=True de forma
    incondicional, sin mirar enviar_email_flag — el mismo riesgo que la
    séptima ronda (punto 1) ya había cerrado para "nuevas_para_mail",
    pero sin cerrarlo acá: un cambio recién detectado en una corrida
    --sin-email podía quedar persistido como pendiente por el checkpoint
    intra-loop si el proceso se interrumpía antes de la reconciliación
    final, generando un pendiente "falso" que una corrida normal futura
    reenviaría sin que nunca hubiera habido intención real de mandarlo
    esta vez."""

    def _lic(self, id_="lic-1", titulo="Licitación con pliego", fecha="2026-12-01"):
        return {
            "id": id_,
            "titulo": titulo,
            "descripcion": "desc",
            "fecha": fecha,
            "url": f"https://example.com/{id_}",
            "url_ficha": f"https://example.com/{id_}",
            "documentos": [],
            "items_pliego": [],
        }

    def _previo_modificable(self, notificacion_pendiente=False, notificaciones=1):
        """Un previo cuyo hash NO coincide con el que _hash_contenido()
        calcula para el lic de _lic() de arriba — dispara la rama
        "modificadas" — y que NO necesita reevaluación completa (lectura
        ok, sin pendiente heredado por defecto), para que el cambio se
        procese puramente por la rama de hash distinto."""
        return {
            "titulo": "título viejo, antes del cambio",
            "hash": "hash-viejo-no-coincide-con-el-actual",
            "hash_version": monitor.HASH_CONTENIDO_VERSION,
            "primera_deteccion": "2026-11-01T00:00:00",
            "notificaciones": notificaciones,
            "relevante_la_ultima_vez": True,
            "estado_lectura": "ok",
            "detalle_lectura_incompleta": [],
            "intentos_relectura": 0,
            "notificacion_pendiente": notificacion_pendiente,
        }

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_sin_email_modificada_nueva_no_persiste_pendiente_en_ningun_guardado(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """Con --sin-email, un cambio (rama "modificadas") detectado por
        primera vez en ESTA corrida (sin pendiente heredado) nunca debe
        aparecer con notificacion_pendiente=True en NINGÚN guardado —
        exactamente el mismo criterio que la séptima ronda ya garantizaba
        para "nuevas_para_mail", ahora también para "modificadas".

        El guardado dedicado post-loop (gateado por enviar_email_flag
        desde la séptima ronda) ya se salta en --sin-email sin importar
        esta rama, así que el único punto donde el bug de la octava
        ronda podía verse en el disco era el checkpoint periódico DENTRO
        del loop principal (CHECKPOINT_CADA_N_ITEMS=25): por eso acá se
        agregan ítems de relleno después de la 'modificada' hasta que ese
        checkpoint se dispare, y se captura esa foto intermedia."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic_modificada = self._lic(id_="modificada-sin-email", fecha="2026-12-01")
        rellenos = [self._lic(id_=f"relleno-{i}", fecha="2026-12-01") for i in range(2, 32)]
        mock_cargar_vistos.return_value = {
            "modificada-sin-email": self._previo_modificable(notificacion_pendiente=False),
        }
        mock_obtener.return_value = [lic_modificada] + rellenos
        # Los rellenos sí pasan por es_relevante() (no tienen hash previo
        # ni pendiente) — se marcan no relevantes para no sumar ruido.
        mock_es_relevante.side_effect = lambda lic: (False, None, None, "", "ok", [])
        mock_report_mod.analizar_licitacion.side_effect = lambda *a, **k: self._informe_falso(score=10)

        snapshots_guardados = []

        def fake_guardar_vistos(v):
            snapshots_guardados.append(json.loads(json.dumps(v)))

        mock_guardar_vistos.side_effect = fake_guardar_vistos

        monitor.main(enviar_email_flag=False)

        # El checkpoint periódico tiene que haberse disparado al menos
        # una vez antes del guardado final — si no, el test no estaría
        # probando nada (ver docstring).
        self.assertGreater(
            len(snapshots_guardados), 1,
            "el checkpoint periódico no se disparó — subir la cantidad de rellenos",
        )
        mock_enviar_email.assert_not_called()
        for snap in snapshots_guardados:
            entrada = snap.get("modificada-sin-email")
            if entrada is not None:
                self.assertFalse(
                    entrada.get("notificacion_pendiente"),
                    "una 'modificada' nueva en --sin-email nunca debe quedar persistida como "
                    "pendiente, ni siquiera en un guardado intermedio (checkpoint periódico)",
                )

    @patch("monitor.seguimiento_mod")
    @patch("monitor.datetime")
    @patch("monitor.enviar_email")
    @patch("monitor.catalogo")
    @patch("monitor.report_mod")
    @patch("monitor._leer_pliego")
    @patch("monitor.es_relevante")
    @patch("monitor.guardar_vistos")
    @patch("monitor.cargar_vistos")
    @patch("monitor.obtener_licitaciones")
    def test_modificada_se_activa_y_persiste_antes_del_envio_en_corrida_normal(
        self, mock_obtener, mock_cargar_vistos, mock_guardar_vistos, mock_es_relevante,
        mock_leer_pliego, mock_report_mod, mock_catalogo, mock_enviar_email, mock_datetime,
        mock_seguimiento_mod,
    ):
        """En una corrida normal (enviar_email_flag=True, el default),
        una "modificada" nueva sí debe quedar activada y persistida con
        notificacion_pendiente=True ANTES de llamar a enviar_email() —
        mismo criterio de persistencia previa al envío que ya regía para
        "nuevas_para_mail" desde la quinta ronda — y confirmada
        (notificaciones++, notificacion_pendiente=False) una vez que
        enviar_email() devuelve True."""
        mock_seguimiento_mod.cargar.return_value = {}
        mock_datetime.now.return_value = datetime(2026, 12, 2, 9, 0)
        mock_datetime.strptime = datetime.strptime
        mock_datetime.fromisoformat = datetime.fromisoformat
        mock_leer_pliego.return_value = monitor.parser_mod.PliegoExtraido()

        lic_modificada = self._lic(id_="modificada-normal", fecha="2026-12-01")
        mock_cargar_vistos.return_value = {
            "modificada-normal": self._previo_modificable(notificacion_pendiente=False, notificaciones=1),
        }
        mock_obtener.return_value = [lic_modificada]

        orden_de_eventos = []
        mock_enviar_email.side_effect = lambda *a, **k: orden_de_eventos.append("enviar_email") or True

        def fake_guardar_vistos(v):
            orden_de_eventos.append("guardar_vistos")
            entrada = v.get("modificada-normal")
            if entrada is not None and entrada.get("notificacion_pendiente") and "enviar_email" not in orden_de_eventos:
                orden_de_eventos.append("guardado_con_pendiente_antes_del_envio")

        mock_guardar_vistos.side_effect = fake_guardar_vistos

        monitor.main(enviar_email_flag=True)

        mock_enviar_email.assert_called_once()
        self.assertIn("guardado_con_pendiente_antes_del_envio", orden_de_eventos)
        self.assertLess(
            orden_de_eventos.index("guardado_con_pendiente_antes_del_envio"),
            orden_de_eventos.index("enviar_email"),
            "el pendiente de la 'modificada' debe persistirse ANTES de intentar enviar_email()",
        )

        guardado_final = mock_guardar_vistos.call_args_list[-1][0][0]
        self.assertEqual(guardado_final["modificada-normal"]["notificaciones"], 2)
        self.assertFalse(guardado_final["modificada-normal"]["notificacion_pendiente"])


if __name__ == "__main__":
    unittest.main()
