"""Paso 1-4 del flujo: revisar diariamente nuevos llamados en Compras
Estatales (ARCE), detectar aclaraciones/modificaciones sobre licitaciones
ya vistas, descargar la documentación y correr el pipeline completo
(analyzer + risk + checklist + report) sobre las que resulten relevantes.

Uso:
    python monitor.py              # corrida normal (usada por el cron de GitHub Actions)
    python monitor.py --sin-email  # corre el pipeline pero no envía email (debug local)
    python monitor.py --test-rango-fechas 2026-08-13:2026-08-14  # email de prueba con licitaciones reales de ese rango
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from html import escape as escapar_html

import requests
from bs4 import BeautifulSoup

import analyzer
import catalogo
import config.settings as settings
import historial as historial_mod
import parser as parser_mod
import report as report_mod
import seguimiento as seguimiento_mod

MAX_DOCUMENTOS_POR_LICITACION = 5

# 2026-10-22: existió un techo acá (MAX_ARTICULOS_VISIBLES_EMAIL, 25) que
# truncaba el listado de artículos del email y agregaba un link "ver
# pliego completo" para el resto — el usuario aclaró que eso no sirve,
# quiere los artículos EN el mail, no un link a otro lado. Se sacó el
# techo: _objeto_html() (ver enviar_email()) ahora siempre lista todos
# los items_pliego, sin excepción.

# Reportado 2026-08-18/19: al pasar al feed RSS mensual (ver
# _meses_a_relevar()), un problema de concurrencia entre corridas (dos
# Cada cuántos llamados procesados en main() se hace un checkpoint de
# guardar_vistos() (en vez de solo una vez al final del loop). Con el
# feed mensual, una corrida que procesa varios cientos de llamados nuevos
# puede tardar más de una hora (cada uno implica 1-2 requests HTTP con
# timeout) — si esa corrida se cancela o se cae a mitad de camino, sin
# checkpoints se pierde TODO lo procesado hasta ese punto y la próxima
# corrida vuelve a arrancar de cero (evidencia real 2026-08-19: la
# corrida #201 se canceló a mitad de camino después de ~50 min).
CHECKPOINT_CADA_N_ITEMS = 25

# 2026-08-27: la corrida real encontró de una sola vez varios miles de
# llamados "nuevos" (vistos nunca se llegó a persistir porque el job de
# GitHub Actions mata TODO el step a las 6h en seco, sin correr ni el
# guardado de caché ni el commit del catálogo — ver monitor.yml,
# "Guardar historial actualizado" / "Publicar catálogo del visor web").
# Evidencia real: corridas #220 a #226, cada una cancelada a las 6h0m
# exactas sin haber terminado ni una sola vez el for de más abajo — por
# eso ninguna llegó nunca a guardar_vistos() de cierre ni a
# enviar_email(). Techo de ítems procesados por corrida para que el loop
# SIEMPRE termine bien antes de las 6h: lo que quede pendiente se retoma
# solo en la próxima corrida (los ítems ya procesados en esta quedan
# marcados en vistos, así que la próxima vez se saltean rápido).
MAX_ITEMS_POR_CORRIDA = 1500

# corridas del workflow procesando el mismo backlog de ~1000 llamados en
# simultáneo — ver .github/workflows/monitor.yml, "concurrency"; y cada
# corrida perdía TODO su progreso si no llegaba a terminar, porque
# guardar_vistos() solo se llamaba una vez al final del loop — ver
# CHECKPOINT_CADA_N_ITEMS más abajo) hizo que main() mandara UN email con
# ~450 tarjetas ("novedades") de una sola vez.
# Un email así no sirve para "acción rápida" (pedido explícito del
# usuario) — así que además de arreglar la concurrencia, se pone un techo
# defensivo acá: si alguna vez una corrida encuentra de golpe muchas más
# licitaciones relevantes de las que puede haber publicado ARCE en un
# día real (backlog, glitch del feed, etc.), el email NO las vuelca todas
# — manda las más relevantes (mayor score) y avisa cuántas quedaron
# afuera, visibles igual en el catálogo del visor (catalogo.registrar_llamado()
# se sigue llamando para TODAS, esto solo filtra qué entra al mail).
MAX_ALERTAS_POR_EMAIL = 30

# Idem: solo se manda por mail lo publicado "hace poco" — un llamado
# encontrado relevante pero publicado hace semanas (típicamente backlog
# de una corrida que recién ahora lo procesa, no una novedad real de
# hoy) tampoco es una "alerta del día". Se admiten 2 días de margen (no
# 1) para no perder de vista algo publicado a última hora de la tarde
# antes de la corrida de las 7am, o durante un fin de semana sin
# corridas. El catálogo del visor sigue mostrando todo, sin este filtro.
DIAS_MAX_PARA_ALERTA_POR_MAIL = 2

# 2026-08-28: 60 días de margen (ver historial más abajo) no achicaba
# casi nada el backlog en la práctica — el feed RSS de ARCE solo trae
# el mes en curso + el anterior, así que casi todo caía adentro de esa
# ventana igual. Pedido explícito del usuario 2026-08-28: no le
# interesa revisar el histórico — quiere que el sistema mire "de ahora
# en adelante", no que se ponga al día con meses de llamados viejos.
# Con un umbral chico, todo lo publicado antes de esta ventana se
# saltea sin analizar (rápido: sin descarga ni análisis de pliego) y
# solo se procesa en serio lo genuinamente reciente. Un poco más
# generoso que DIAS_MAX_PARA_ALERTA_POR_MAIL (2 días) para no perder
# por un pelo algo publicado justo antes de la corrida.
DIAS_MAX_BACKLOG_SIN_ANALIZAR = 3

# 2026-10-09: pedido explícito del usuario, caso real encontrado en
# auditoría — DIAS_MAX_BACKLOG_SIN_ANALIZAR de arriba hace exactamente lo
# que el usuario pidió el 2026-08-28 en el día a día (no reprocesar
# historial viejo), PERO tiene un efecto no deseado cuando la corrida
# estuvo caída varios días seguidos (sitio de ARCE caído, feriado largo,
# corte en GitHub Actions — ya pasó, ver corridas #220-#226 más abajo en
# el historial del repo): lo publicado DURANTE esa caída es en realidad
# reciente, el sistema simplemente no llegó a verlo a tiempo, y aun así
# se descartaba sin leer el pliego ni guardarse en el catálogo del visor,
# para siempre.
#
# Esto distingue los dos casos con el momento de la última corrida que
# terminó OK (guardado en vistos["_meta"]["ultima_corrida_exitosa"], ver
# main()): si pasaron más de este umbral de horas desde esa corrida —
# bastante más que el intervalo normal entre corridas (7am/12pm/6pm, ~5-6
# horas) — se asume que se está recuperando de una caída, y el backlog SÍ
# se analiza y entra al catálogo (sigue sin mandarse por mail si ya es
# viejo — ver DIAS_MAX_PARA_ALERTA_POR_MAIL arriba, ese filtro no cambia).
# En el día a día normal (corridas sin caídas) el comportamiento pedido en
# agosto sigue intacto.
HORAS_GAP_PARA_RECUPERACION_DE_CAIDA = 20

# 2026-10-13: pedido explícito del usuario — quiere enterarse por mail
# apenas el pipeline detecta que "no pudo" hacer su trabajo normal, sin
# esperar a revisar el catálogo a mano. Esta lista se resetea al empezar
# cada obtener_licitaciones() y junta los ítems cuyo fetch de detalle
# agotó los 3 reintentos (ver ese bucle más abajo); main() la revisa
# después de llamar a obtener_licitaciones() y manda UNA alerta (ver
# _enviar_alerta_operativa()) si quedó algo adentro.
_ITEMS_SIN_ENRIQUECER: list[dict] = []


# ─── Estado (licitaciones ya vistas) ──────────────────────────────────────
# Formato: { id: {"titulo": str, "hash": str, "primera_deteccion": iso, "notificaciones": int} }
# Compatible hacia atrás: si el archivo viejo era una lista simple de ids,
# se migra automáticamente al formato nuevo en la primera corrida.

def cargar_vistos() -> dict:
    if not settings.ARCHIVO_VISTOS.exists():
        return {}
    with open(settings.ARCHIVO_VISTOS, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):  # formato legado
        return {uid: {"titulo": "", "hash": "", "primera_deteccion": "", "notificaciones": 1} for uid in data}
    return data


def guardar_vistos(vistos: dict) -> None:
    with open(settings.ARCHIVO_VISTOS, "w", encoding="utf-8") as f:
        json.dump(vistos, f, ensure_ascii=False, indent=2)


# 2026-10-09: versión del algoritmo de _hash_contenido() — ver más abajo
# por qué hace falta versionarlo en vez de solo cambiar la fórmula.
HASH_CONTENIDO_VERSION = 2

# Etapa 1 (ESPECIFICACION_IMPLEMENTACION.md, Hallazgo 3): tope de corridas
# consecutivas en las que se reintenta una lectura de pliego marcada
# "incompleta" (ver _estado_lectura()) antes de dejar de insistir — evita
# reintentar indefinidamente un pliego permanentemente roto (ej. un PDF
# escaneado de tan mala calidad que el OCR nunca va a poder leerlo).
MAX_REINTENTOS_LECTURA_INCOMPLETA = 3


def _hash_contenido(lic: dict) -> str:
    """Hash usado para detectar "hubo un cambio" en un llamado ya visto
    entre una corrida y la siguiente (ver main(), rama "modificadas").

    Hasta 2026-10-09 (versión 1) solo hasheaba título+descripción. Caso
    real sin test que lo cubriera (encontrado en auditoría): si el
    organismo republica el pliego/anexo con cambios reales (cantidades,
    plazos, un ítem nuevo) pero no toca ni una coma del título/
    descripción corta del release OCDS —lo más común, el PDF es lo que
    cambia, no el resumen—, el cambio pasaba completamente
    desapercibido: el hash quedaba idéntico y el llamado ni siquiera
    entraba a la rama de "modificadas".

    Versión 2 agrega los links a documentos del pliego y los ítems
    pedidos (ver _items_articulos()) al hash. Por eso además hace falta
    HASH_CONTENIDO_VERSION: el día del deploy, todo lo que ya estaba en
    vistos tiene un hash calculado con la fórmula vieja, que por
    definición no va a coincidir con el nuevo aunque el contenido real no
    haya cambiado en absoluto — sin la versión, eso dispararía una ola de
    falsos "cambio detectado" para todo el catálogo existente. main()
    compara hash solo cuando previo["hash_version"] == HASH_CONTENIDO_
    VERSION; si no, actualiza en silencio sin marcar cambio (ver ahí).
    """
    documentos = "|".join(sorted(lic.get("documentos") or []))
    items_pliego_txt = json.dumps(lic.get("items_pliego") or [], sort_keys=True, ensure_ascii=False)
    contenido = "|".join([lic["titulo"], lic["descripcion"], documentos, items_pliego_txt])
    return hashlib.md5(contenido.encode("utf-8")).hexdigest()


def _codigos_articulo(tender: dict) -> list[str]:
    """tender.items[].classification.id — el "Código de artículo" que ARCE
    le asigna a cada ítem pedido en el llamado (confirmado 2026-08-18
    contra el release real de la Compra Directa 10176/2026: el JSON trae
    "items": [{"classification": {"id": "63663", "description": "TATAMI"}, ...}],
    el mismo "Cód. Artículo 63663" que se ve en la ficha HTML del llamado).

    Es el mismo clasificador que usa knowledge/historial_adjudicaciones_
    metropolitana.json (campo "codigo") para cada ítem ya adjudicado a
    Metropolitana — por eso sirve para matchear EXACTO por código en vez
    de por texto (ver historial.productos_por_codigo_ya_adjudicado()).
    """
    items = tender.get("items", []) if isinstance(tender, dict) else []
    codigos = []
    for it in items:
        if not isinstance(it, dict):
            continue
        clasif = it.get("classification")
        if isinstance(clasif, dict) and clasif.get("id"):
            codigos.append(str(clasif["id"]))
    return codigos


def _items_articulos(tender: dict) -> list[dict]:
    """tender.items[] completo (descripción + cantidad + unidad de cada
    artículo pedido) — no solo el código de _codigos_articulo(). Pedido
    explícito del usuario 2026-09-01: "necesito que indique todo los
    artículos que se solicitan" — el score y la categoría detectada NO
    alcanzan para decidir sin abrir el pliego. Evidencia real: el
    "Concurso de Precios 103/2026" (score 49, ★★★) resultó ser en su
    mayoría insumos de aire acondicionado y plomería con un solo ítem de
    cinta de PVC — visible recién al leer tender.items del release OCDS
    real (llamado-1367676), no por el título ni la categoría.

    Se agrupan duplicados EXACTOS (misma descripción+cantidad+unidad) en
    una sola línea con sufijo "×N" — NO se suman las cantidades, porque
    asumir que dos líneas duplicadas son el mismo lote sería inventar algo
    que el dato no garantiza (regla del proyecto: prohibido inventar).
    """
    items = tender.get("items", []) if isinstance(tender, dict) else []
    contados: dict[tuple[str, str, str], int] = {}
    orden: list[tuple[str, str, str]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        clasif = it.get("classification") if isinstance(it.get("classification"), dict) else {}
        desc = (it.get("description") or clasif.get("description") or "").strip()
        if not desc:
            continue
        cantidad = it.get("quantity")
        cantidad_txt = str(cantidad) if cantidad not in (None, "") else ""
        unidad = it.get("unit") if isinstance(it.get("unit"), dict) else {}
        unidad_txt = (unidad.get("name") or "").strip()
        clave = (desc, cantidad_txt, unidad_txt)
        if clave not in contados:
            orden.append(clave)
        contados[clave] = contados.get(clave, 0) + 1

    return [
        {
            "descripcion": desc,
            "cantidad": cantidad_txt,
            "unidad": unidad_txt,
            "veces": contados[(desc, cantidad_txt, unidad_txt)],
        }
        for desc, cantidad_txt, unidad_txt in orden
    ]


# ─── Fetch de licitaciones (OCDS / RSS) ───────────────────────────────────

def _meses_a_relevar(ahora: datetime) -> list[tuple[int, int]]:
    """Mes actual + el anterior.

    settings.RSS_URL + "/AAAA/MM" es el feed RSS MENSUAL de ARCE — a
    diferencia de settings.RSS_URL a secas ("últimos 500 releases",
    mezclando TODOS los tipos de release de TODOS los organismos del
    país), este no tiene tope de 500 (confirmado 2026-08-18 contra la
    documentación oficial de ARCE y empíricamente: 7098 ítems para
    agosto/2026 a la fecha, de los cuales 1014 son de tipo "llamado",
    contra apenas 77 "llamado" visibles en esa misma ventana vía el feed
    plano de 500). Se pide también el mes anterior para no perder
    cobertura los primeros días de cada mes, cuando el feed del mes en
    curso todavía tiene pocos ítems publicados.
    """
    anio, mes = ahora.year, ahora.month
    anio_ant, mes_ant = (anio - 1, 12) if mes == 1 else (anio, mes - 1)
    return [(anio_ant, mes_ant), (anio, mes)]


def obtener_licitaciones(vistos: dict | None = None) -> list[dict]:
    """Intenta OCDS releases; si falla, usa el RSS mensual (mes actual +
    anterior), con fallback final al RSS plano de "últimos 500".

    Evidencia recogida corriendo esto en producción (ver commits de este
    branch): el feed RSS de comprasestatales.gub.uy NO trae texto de
    negocio en el <item> — solo un identificador interno como <title>
    (ej. "id_compra:1354587,release_id:adjudicacion-1354587"), <category>
    y <link> al release individual en JSON. Por eso acá se sigue el link
    de cada item category=="llamado" (nuevos llamados — lo que pide el
    paso 1 del flujo) para obtener el título/descripción reales.

    vistos: si se pasa (ver cargar_vistos()), los ítems "llamado" cuyo id
    ya está en vistos se omiten ANTES de pedir el detalle del release —
    evita re-descargar el JSON de ~1000+ llamados del mes en cada corrida
    (antes eran ~77/corrida bajo el feed plano de 500). Se pasa solo desde
    main() (la corrida real de producción); auditar() y
    enviar_email_de_prueba_rango_fechas() siguen pidiendo el detalle de
    TODOS los ítems (vistos=None) porque son de solo lectura y quieren
    ver todo, no solo lo nuevo.

    Trade-off aceptado (2026-08-18, ver "faltan organismos y rubros"): al
    omitir el refetch de ítems ya vistos, se deja de detectar si el
    release ORIGINAL de un llamado ya visto cambió de texto sin publicar
    un release separado (el hash-diff de enviar_email() para eso deja de
    dispararse en esos casos). No es una regresión de un caso ya
    manejado de punta a punta: aclar_llamado/ajuste_llamado (el mecanismo
    real de ARCE para modificaciones) siguen sin procesarse — ver
    PENDIENTE abajo — así que esto no elimina cobertura real, solo un
    caso borde ya fuera de alcance.

    PENDIENTE (no implementado, no inventado): aclar_llamado/adjudicacion/
    ajuste_* no se procesan todavía. El feed sí permite correlacionarlos
    con el id_compra del llamado original (visible en el propio <title>),
    pero vincularlos para el paso 2 (detectar aclaraciones/modificaciones/
    adjudicaciones sobre licitaciones ya vistas) requiere diseño propio —
    hoy monitor.py solo cubre "detectar llamados nuevos".
    """
    global _ITEMS_SIN_ENRIQUECER
    _ITEMS_SIN_ENRIQUECER = []
    licitaciones = []

    try:
        r = requests.get(settings.OCDS_URL, headers=parser_mod.HEADERS, timeout=30)
        print(f"  OCDS: status={r.status_code} content-type={r.headers.get('content-type')} body[:300]={r.text[:300]!r}")
        if r.status_code == 200:
            data = r.json()
            releases = data if isinstance(data, list) else data.get("releases", [])
            print(f"  OCDS: {len(releases)} release(s) en la respuesta")
            for rel in releases:
                tender = rel.get("tender", {})
                title = tender.get("title", "") or rel.get("title", "")
                desc = tender.get("description", "") or ""
                ocid = rel.get("ocid", "") or rel.get("id", "")
                date = rel.get("date", "")[:10] if rel.get("date") else ""
                url = (
                    f"https://www.comprasestatales.gub.uy/consultas/detalle/id/{ocid.split('-')[-1]}"
                    if ocid else ""
                )
                licitaciones.append({
                    "id": ocid, "titulo": title, "descripcion": desc, "fecha": date, "url": url,
                    # Acá "url" YA es la ficha humana (ver arriba) — se
                    # duplica en "url_ficha" para que el resto del código
                    # (catalogo.py, enviar_email(), report.analizar_licitacion())
                    # pueda usar siempre lic.get("url_ficha") sin importar
                    # de qué rama (OCDS/RSS) vino el llamado.
                    "url_ficha": url,
                    "codigos_articulo": _codigos_articulo(tender),
                    "items_pliego": _items_articulos(tender),
                })
            if licitaciones:
                return licitaciones
    except Exception as e:  # noqa: BLE001
        print(f"OCDS JSON falló: {e}")

    try:
        import xml.etree.ElementTree as ET

        ns = {"atom": "http://www.w3.org/2005/Atom"}
        todos_los_items = []
        for anio, mes in _meses_a_relevar(datetime.now()):
            url_mes = f"{settings.RSS_URL}/{anio}/{mes:02d}"
            r = requests.get(url_mes, headers=parser_mod.HEADERS, timeout=60)
            print(f"  RSS {anio}-{mes:02d}: status={r.status_code} content-type={r.headers.get('content-type')} body[:200]={r.text[:200]!r}")
            if r.status_code != 200:
                continue
            try:
                root_mes = ET.fromstring(r.content)
            except ET.ParseError as e:
                print(f"  RSS {anio}-{mes:02d}: XML inválido: {e}")
                continue
            channel_mes = root_mes.find("channel")
            if channel_mes is None:
                continue
            items_mes = channel_mes.findall("item")
            print(f"  RSS {anio}-{mes:02d}: {len(items_mes)} item(s)")
            todos_los_items.extend(items_mes)

        if not todos_los_items:
            # Red de seguridad: si el feed mensual no devolvió nada para
            # ninguno de los dos meses (ej. ambos pedidos fallaron), usar
            # el feed plano de "últimos 500" — mejor cobertura parcial que
            # ninguna, es el comportamiento que ya había antes de este fix.
            r = requests.get(settings.RSS_URL, headers=parser_mod.HEADERS, timeout=30)
            print(f"  RSS (fallback plano, sin tope mensual disponible): status={r.status_code} content-type={r.headers.get('content-type')} body[:300]={r.text[:300]!r}")
            root = ET.fromstring(r.content)
            channel = root.find("channel")
            if channel is None:
                for entry in root.findall("atom:entry", ns):
                    title = entry.findtext("atom:title", default="", namespaces=ns)
                    link = entry.findtext("atom:id", default="", namespaces=ns)
                    date = (entry.findtext("atom:updated", default="", namespaces=ns) or "")[:10]
                    uid = hashlib.md5(link.encode()).hexdigest()
                    licitaciones.append({"id": uid, "titulo": title, "descripcion": "", "fecha": date, "url": link, "url_ficha": link})
                return licitaciones
            todos_los_items = channel.findall("item")

        def _tipo_release(item) -> str:
            # El <category> del feed no distingue de forma confiable
            # "llamado" (confirmado con evidencia: un item de adjudicación
            # trae category="award"). El release_id embebido en <guid>/
            # <title> sí es confiable: "llamado-123", "adjudicacion-123",
            # "aclar_llamado-123-0", "ajuste_llamado-123", etc.
            guid = item.findtext("guid", default="") or item.findtext("title", default="")
            m = re.match(r"^([a-z_]+)-\d", guid)
            return m.group(1) if m else ""

        def _url_ficha_arce(guid: str, link: str) -> str:
            # lic["url"] (== link, el <link> del feed) apunta al JSON del
            # release OCDS (ej. ".../ocds/release/llamado-1361110") — sirve
            # para que el pipeline lea título/descripción/documentos, pero
            # si una persona lo abre en el navegador ve JSON crudo, no la
            # ficha de ARCE (reportado 2026-08-18: el link "Ver ficha en
            # ARCE" del visor mostraba el JSON en vez de la página). ARCE
            # sí tiene una página humana para el mismo llamado en
            # /consultas/detalle/id/{id numérico} — el mismo patrón que ya
            # se usa arriba para la rama OCDS (ocid.split('-')[-1]). El id
            # numérico de un guid "llamado-1361110" es la parte después del
            # último guion; si el guid no matchea ese formato exacto (no
            # debería pasar, ya se filtró por _tipo_release == "llamado"),
            # se cae al link del JSON antes que a un link roto.
            m = re.match(r"^llamado-(\d+)$", guid)
            if m:
                return f"https://www.comprasestatales.gub.uy/consultas/detalle/id/{m.group(1)}"
            return link

        items_llamado = [it for it in todos_los_items if _tipo_release(it) == "llamado"]
        tipos_vistos = sorted({_tipo_release(it) for it in todos_los_items})
        print(f"  RSS: {len(todos_los_items)} item(s) totales, {len(items_llamado)} de tipo 'llamado'. Tipos vistos: {tipos_vistos}")

        primer_release_impreso = False
        omitidos_por_vistos = 0
        for item in items_llamado:
            link = item.findtext("link", default="")
            guid = item.findtext("guid", default="") or link
            date = item.findtext("pubDate", default="")
            uid = hashlib.md5(guid.encode()).hexdigest()

            if vistos is not None and uid in vistos:
                omitidos_por_vistos += 1
                continue

            titulo, desc, documentos, codigos_articulo, items_pliego = "", "", [], [], []
            # 2026-10-09: antes, un solo timeout/error de red acá (algo común
            # contra un servidor del estado) dejaba el título/descripción/
            # documentos vacíos para SIEMPRE: el item quedaba guardado en
            # vistos con esos campos en blanco, así que es_relevante() nunca
            # podía matchear por descripción ni leer el pliego (sin
            # documentos listados), y la próxima corrida lo saltea sin
            # reintentar porque el id ya está en vistos (ver el "continue"
            # más arriba). Ahora se reintenta unas veces antes de resignarse,
            # y CADA intento fallido se imprime (antes solo se veía el
            # primero de toda la corrida).
            ultimo_error: Exception | None = None
            for intento in range(1, 4):
                try:
                    rr = requests.get(link, headers=parser_mod.HEADERS, timeout=15)
                    if rr.status_code == 200:
                        rel = rr.json()
                        # El JSON es un release package OCDS: uri/version/publisher
                        # a nivel superior, y la release real (con tender/parties)
                        # anidada en "releases": [...]. Confirmado con evidencia
                        # del log — el primer intento buscaba "tender" en el nivel
                        # equivocado y por eso siempre volvía vacío.
                        if isinstance(rel, dict) and isinstance(rel.get("releases"), list) and rel["releases"]:
                            rel = rel["releases"][0]
                        tender = rel.get("tender", {}) if isinstance(rel, dict) else {}
                        titulo = tender.get("title") or (rel.get("title") if isinstance(rel, dict) else "") or ""
                        desc = tender.get("description") or ""
                        # Estándar OCDS: los documentos del pliego van en
                        # tender.documents[].url — NO en un HTML para scrapear.
                        # lic["url"] apunta al JSON del release (no a una página
                        # HTML), así que parser.extraer_pliego() no podría
                        # encontrarlos ahí buscando <a href="...pdf">.
                        documentos = [
                            d.get("url") for d in tender.get("documents", []) if isinstance(d, dict) and d.get("url")
                        ]
                        codigos_articulo = _codigos_articulo(tender)
                        items_pliego = _items_articulos(tender)
                    if not primer_release_impreso:
                        print(
                            f"  RSS->release: status={rr.status_code} título={titulo!r} "
                            f"tender.keys={sorted(tender.keys()) if titulo or desc else 'N/A'} "
                            f"documentos={documentos} codigos_articulo={codigos_articulo} "
                            f"items_pliego={len(items_pliego)} artículo(s)"
                        )
                        primer_release_impreso = True
                    ultimo_error = None
                    break
                except Exception as e:  # noqa: BLE001
                    ultimo_error = e
                    print(f"  RSS->release: intento {intento}/3 falló para {link}: {e}")
                    if intento < 3:
                        time.sleep(2 * intento)
            if ultimo_error is not None:
                print(
                    f"  RSS->release: no se pudo obtener {link} tras 3 intentos "
                    f"({ultimo_error}) — se guarda con título del feed RSS pero sin "
                    "descripción ni documentos del pliego."
                )
                _ITEMS_SIN_ENRIQUECER.append({
                    "titulo": titulo or item.findtext("title", default=""),
                    "link": link,
                    "error": str(ultimo_error),
                })

            licitaciones.append({
                "id": uid,
                "titulo": titulo or item.findtext("title", default=""),
                "descripcion": desc,
                "fecha": date,
                "url": link,
                "url_ficha": _url_ficha_arce(guid, link),
                "documentos": documentos,
                "codigos_articulo": codigos_articulo,
                "items_pliego": items_pliego,
            })

        if vistos is not None:
            print(f"  RSS: {omitidos_por_vistos} ítem(s) 'llamado' ya vistos en corridas anteriores — se omitió el refetch de detalle.")
    except Exception as e:  # noqa: BLE001
        print(f"RSS también falló: {e}")

    return licitaciones


# ─── Fetch adicional: llamados de Montevideo/Canelones fuera del feed OCDS ──

# 2026-11-30: investigando por qué la Compra Directa D201226/2026
# (Intendencia de Montevideo, Centro de Fotografía, "Retiro de fieltro
# actual, suministro y colocación de nueva moquette") nunca apareció en el
# mail pese a que el título contiene "moquette" literal, se confirmó
# directamente contra comprasestatales.gub.uy que el llamado NUNCA estuvo
# en el feed OCDS/RSS que lee obtener_licitaciones() de arriba (ni el id, ni
# "moquette", ni "D201226" aparecen en absoluto en el feed mensual; tampoco
# existe un release llamado-507206 ni aclar_llamado-507206-0 en
# /ocds/release/<id>). La ficha humana de ARCE para este llamado usa un
# patrón de URL distinto a todos los demás llamados que SÍ llegan por el
# feed: /consultas/detalle/mostrar-llamado/1/id/i507206 (prefijo "i" en el
# id), contra el habitual /consultas/detalle/id/<número plano>.
#
# Medido en vivo contra el buscador público de ARCE (19 incisos de
# Intendencias + una muestra de ministerios/entes): ese prefijo "i" resultó
# ser el 90%+ (124/137) de TODO lo publicado por Intendencia de Montevideo
# vigente al momento de la medición, y el 100% (20/20) de lo publicado por
# Intendencia de Canelones — las dos únicas de las 19 Intendencias con este
# patrón. Las otras 17, y los organismos nacionales muestreados, usan el
# sistema estándar de ARCE con id numérico plano, que SÍ llega al feed
# OCDS/RSS sin problema. Conclusión (ver claude/monitor_pipeline_estado.md
# del proyecto de Claude, sección "2026-11-30", para el detalle completo de
# la medición): Montevideo y Canelones publican la gran mayoría de sus
# propios llamados a través de un sistema municipal propio que ARCE
# espeja en su buscador público pero que NO pasa por la API/feed de datos
# estructurados — un blind spot real de cobertura, no un bug de palabras
# clave (el título de este caso real matcheaba "moquette" sin ambigüedad).
#
# Fix: esta sección barre el BUSCADOR PÚBLICO (HTML, no la API/feed) de
# esos dos incisos, filtrando solo los ids con prefijo "i" (los numéricos
# de esos mismos incisos ya llegan por el feed OCDS/RSS — incluirlos acá
# los duplicaría). Para el resto del pipeline estos llamados son
# indistinguibles de cualquier otro: entran al mismo dict `lic` y al mismo
# loop de main() (vistos, relevancia, lectura de pliego, scoring, catálogo,
# email) sin ningún camino especial.

INCISOS_CON_SISTEMA_PROPIO = {
    98: "Intendencia de Montevideo",
    81: "Intendencia de Canelones",
}

MAX_PAGINAS_BUSCADOR_MUNICIPAL = 30


def _parsear_fecha_arce(fecha_dd_mm_aaaa: str) -> str:
    """'27/11/2026' -> '2026-11-27'. Cadena vacía si no matchea el formato
    esperado (fail-open: el resto del pipeline ya trata lic["fecha"] vacío
    como "no identificado" sin romperse — ver _fecha_lic_a_iso())."""
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", fecha_dd_mm_aaaa.strip())
    if not m:
        return ""
    dia, mes, anio = m.groups()
    return f"{anio}-{mes}-{dia}"


def _ids_i_vigentes(inciso: int) -> list[str]:
    """Todos los ids con prefijo 'i' (ej. 'i507206') listados como
    "vigentes" (recepción de ofertas todavía abierta) para este inciso,
    recorriendo todas las páginas del buscador público de ARCE.

    tipo-doc/C/filtro-cat/CAT: filtro verificado manualmente en el
    buscador (comprasestatales.gub.uy/consultas/buscar) que trae TODOS los
    tipos de llamado (Licitación Pública/Abreviada, Compra Directa,
    Concurso de Precios, etc.), no uno solo — así que esto no se limita a
    "Compra Directa" pese a que el caso real que disparó el fix era uno.
    """
    ids: list[str] = []
    for pagina in range(1, MAX_PAGINAS_BUSCADOR_MUNICIPAL + 1):
        url = (
            f"https://www.comprasestatales.gub.uy/consultas/buscar/tipo-pub/VIG/inciso/{inciso}/tipo-doc/C/filtro-cat/CAT"
            if pagina == 1
            else f"https://www.comprasestatales.gub.uy/consultas/index/page/{pagina}/tipo-pub/VIG/inciso/{inciso}/tipo-doc/C/filtro-cat/CAT"
        )
        try:
            r = requests.get(url, headers=parser_mod.HEADERS, timeout=20)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            print(f"  Buscador municipal (inciso {inciso}, página {pagina}): error al descargar: {e}")
            break

        encontrados = re.findall(r"/id/(i\d+)", r.text)
        if not encontrados:
            break

        hubo_nuevos = False
        for id_ in encontrados:
            if id_ not in ids:
                ids.append(id_)
                hubo_nuevos = True
        if pagina > 1 and not hubo_nuevos:
            # Red de seguridad: si el sitio repite la última página en vez
            # de devolver una vacía al pasarse del total, esto corta el
            # loop en vez de seguir pidiendo páginas idénticas hasta
            # MAX_PAGINAS_BUSCADOR_MUNICIPAL.
            break
    return ids


def _detalle_llamado_sistema_propio(id_: str, organismo: str) -> dict:
    """Descarga la ficha humana de ARCE para un id con prefijo 'i' y
    extrae lo poco que esta página SÍ expone de forma estructurada (tipo +
    número de llamado, objeto, fecha de publicación). Nunca inventa: lo
    que no se encuentra queda vacío ("" / listas vacías) y el llamado se
    procesa igual — organismo/fechas/relevancia pueden terminar de
    resolverse más abajo leyendo el pliego real (ver es_relevante() y
    _leer_pliego(), que ya sabe caer a parser_mod.extraer_pliego(lic["url"])
    cuando lic["documentos"] viene vacío, igual que el fallback RSS plano).

    Trabaja sobre texto aplanado (BeautifulSoup.get_text(), como ya hace
    resultados.py para esta misma familia de páginas de ARCE) en vez de
    sobre la estructura HTML exacta — más tolerante a cambios de
    maquetación que no toquen el contenido en sí.
    """
    url = f"https://www.comprasestatales.gub.uy/consultas/detalle/mostrar-llamado/1/id/{id_}"
    resultado = {"url": url, "tipo_y_numero": id_, "objeto": "", "fecha_publicacion": ""}

    try:
        r = requests.get(url, headers=parser_mod.HEADERS, timeout=20)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        print(f"  Ficha de {id_} ({organismo}): error al descargar: {e}")
        return resultado

    soup = BeautifulSoup(r.text, "html.parser")
    texto_plano = soup.get_text(" ", strip=True)

    h2 = soup.find("h2")
    h2_texto = h2.get_text(strip=True) if h2 else ""
    # "Compra Directa D201226/2026 Intendencia de Montevideo | Intendencia
    # de Montevideo" -> primera mitad antes del "|", organismo sacado del
    # final (ya lo conocemos por INCISOS_CON_SISTEMA_PROPIO, no hace falta
    # adivinar qué tipos de llamado existen para separarlo del número).
    primera_parte = h2_texto.split("|")[0].strip()
    tipo_y_numero = re.sub(rf"\s*{re.escape(organismo)}\s*$", "", primera_parte).strip()
    resultado["tipo_y_numero"] = tipo_y_numero or id_

    lineas = [l.strip() for l in soup.get_text("\n", strip=True).split("\n") if l.strip()]
    idx_apertura = next(
        (i for i, linea in enumerate(lineas) if linea.lower().startswith("recepción de ofertas hasta")),
        None,
    )
    if idx_apertura is not None:
        for j in range(idx_apertura - 1, -1, -1):
            # Se saltea la(s) línea(s) de encabezado repetidas (el h2
            # suele aparecer duplicado en el HTML real, una visible y otra
            # para lectores de pantalla) hasta encontrar la primera línea
            # distinta: el objeto del llamado.
            if lineas[j] not in (h2_texto, primera_parte) and lineas[j] != resultado["tipo_y_numero"]:
                resultado["objeto"] = lineas[j]
                break

    m_pub = re.search(r"Fecha Publicaci[óo]n:\s*(\d{2}/\d{2}/\d{4})", texto_plano)
    if m_pub:
        resultado["fecha_publicacion"] = _parsear_fecha_arce(m_pub.group(1))

    return resultado


def obtener_llamados_sistema_propio(vistos: dict | None = None) -> list[dict]:
    """Llamados de Montevideo/Canelones publicados por su sistema propio
    (ids con prefijo 'i'), ausentes del feed OCDS/RSS — ver nota arriba.

    vistos: igual que en obtener_licitaciones(), si se pasa se omiten los
    ids ya vistos ANTES de pedir el detalle (evita refetch innecesario en
    cada corrida de los ~150 llamados típicamente vigentes entre ambas
    intendencias).
    """
    licitaciones: list[dict] = []
    for inciso, organismo in INCISOS_CON_SISTEMA_PROPIO.items():
        try:
            ids = _ids_i_vigentes(inciso)
        except Exception as e:  # noqa: BLE001
            print(f"  Buscador municipal ({organismo}): error inesperado listando vigentes: {e}")
            continue
        print(f"  Buscador municipal ({organismo}): {len(ids)} llamado(s) con id 'i' vigente(s)")

        for id_ in ids:
            uid = f"arce-municipal:{id_}"
            if vistos is not None and uid in vistos:
                continue
            detalle = _detalle_llamado_sistema_propio(id_, organismo)
            licitaciones.append({
                "id": uid,
                "titulo": detalle["tipo_y_numero"],
                "descripcion": f"{organismo} — {detalle['objeto']}" if detalle["objeto"] else organismo,
                "fecha": detalle["fecha_publicacion"],
                "url": detalle["url"],
                "url_ficha": detalle["url"],
                "codigos_articulo": [],
                "items_pliego": [],
                "documentos": [],
            })
    return licitaciones


def _obtener_llamados_sistema_propio_seguro(vistos: dict | None = None) -> list[dict]:
    """Wrapper fail-safe: un cambio futuro en la maquetación del buscador
    público de ARCE (o cualquier otro error inesperado) nunca debe tirar
    abajo la corrida principal (feed OCDS/RSS) — en el peor caso, esta
    fuente adicional simplemente no aporta nada en esa corrida."""
    try:
        return obtener_llamados_sistema_propio(vistos)
    except Exception as e:  # noqa: BLE001
        print(f"  Buscador municipal (Montevideo/Canelones): error inesperado, se omite esta corrida: {e}")
        return []


def obtener_todas_las_fuentes(vistos: dict | None = None) -> list[dict]:
    """Unión de las dos fuentes de licitaciones (feed OCDS/RSS principal de
    ARCE + buscador municipal propio de Montevideo/Canelones), SIN aplicar
    ningún filtro de modo — cada caller (main(), auditar(),
    enviar_email_de_prueba_rango_fechas()) sigue aplicando el suyo después
    (vistos para incrementalidad en main(), rango de fechas en
    enviar_email_de_prueba_rango_fechas(), ninguno en auditar()).

    Etapa 1 (ESPECIFICACION_IMPLEMENTACION.md, Hallazgo 8): antes, main()
    era el único de los 3 modos que combinaba ambas fuentes (línea propia,
    `_obtener_llamados_sistema_propio_seguro()` agregado 2026-11-30) —
    auditar() y enviar_email_de_prueba_rango_fechas() solo veían el feed
    principal, así que un llamado municipal nunca se podía auditar ni
    probar con --test-rango-fechas. Reemplaza las 3 llamadas sueltas que
    había antes (una por modo) por un único punto de verdad.
    """
    licitaciones = obtener_licitaciones(vistos)
    licitaciones += _obtener_llamados_sistema_propio_seguro(vistos)
    return licitaciones


# ─── Filtro por palabras clave ─────────────────────────────────────────────

def _leer_pliego(lic: dict) -> "parser_mod.PliegoExtraido":
    """Descarga y extrae los documentos reales del pliego.

    Preferimos tender.documents[].url (URLs directas a PDF/Word/Excel,
    vienen en el JSON del release — campo estándar OCDS) sobre
    parser.extraer_pliego(lic['url']), que scrapea <a href="...pdf"> de
    una página HTML: lic['url'] apunta al JSON del release, no a una
    página HTML, así que ese scrape nunca encontraría nada ahí.
    """
    urls = lic.get("documentos") or []
    if urls:
        pliego = parser_mod.PliegoExtraido()
        for doc_url in urls[:MAX_DOCUMENTOS_POR_LICITACION]:
            pliego.documentos.append(parser_mod.descargar_y_extraer(doc_url))
        return pliego
    return parser_mod.extraer_pliego(lic["url"], max_documentos=MAX_DOCUMENTOS_POR_LICITACION)


def _matches_en_texto(texto_lower: str) -> list[str]:
    return [kw for kw in settings.todas_las_palabras_clave() if settings.coincide_palabra_clave(texto_lower, kw)]


_PATRONES_ALQUILER_INMUEBLE = [
    "contratación de local",
    "contratacion de local",
    "contratación de locales",
    "contratacion de locales",
    "alquiler de local",
    "alquiler de locales",
    "arrendamiento de local",
    "arrendamiento de locales",
    "alquiler de inmueble",
    "alquiler de inmuebles",
    "arrendamiento de inmueble",
    "arrendamiento de inmuebles",
    "locación de inmueble",
    "locacion de inmueble",
    "comodato de local",
    "comodato de inmueble",
]


def _es_alquiler_de_inmueble(texto_lower: str) -> bool:
    """True si el objeto de la compra es arrendar/alquilar un local o
    inmueble YA CONSTRUIDO (ej. auditoría real 2026-08-17, Concurso de
    Precios 12/2026: 'Contratación de local apto para el dictado de
    clases curriculares de Educación Física...') — Metropolitana vende e
    instala pisos/revestimientos/césped sintético/contenedores, no es
    propietaria de inmuebles para alquilar, así que este tipo de compra
    nunca es una oportunidad real sin importar qué términos matcheen.

    Este caso concreto matcheó por 'arcos de fútbol': el pliego es un
    formulario donde el organismo le pregunta a cada local candidato qué
    equipamiento YA TIENE instalado ("Piso: Madera:.... Baldosa:....
    Hormigón:...." / "Arcos de fútbol Sí .... No ....") — son casillas de
    verificación sobre infraestructura existente, no una compra de
    producto. Por eso este chequeo va ANTES de _decidir_relevancia(): un
    término multi-palabra específico del rubro no alcanza para salvar
    estos casos, hace falta descartarlos por el tipo de objeto.
    """
    return any(patron in texto_lower for patron in _PATRONES_ALQUILER_INMUEBLE)


def _decidir_relevancia(matches: list[str]) -> tuple[bool, str | None]:
    """Regla anti-falsos-positivos SIN IA (ver conversación 2026-07-13):
    una sola coincidencia de un término de UNA palabra (ej. "aluminio",
    "goma", "pvc") no alcanza para marcar relevante — la auditoría real
    contra ARCE mostró que esos términos sueltos matchean tan seguido en
    contextos ajenos al rubro (esponja de aluminio, ruedas de goma,
    conducto PVC) como en pliegos reales de pisos. Exigimos:
      - cualquier término de 2+ palabras (ya específico por construcción,
        ej. "piso vinílico", "césped sintético"), O
      - 2+ términos de una palabra DISTINTOS en el mismo texto (la señal
        real de un pliego de pisos es que aparecen varios juntos: pvc +
        zócalo + baldosa, no uno solo aislado).
    No reemplaza una verificación semántica real — sigue habiendo margen
    de falsos positivos (ej. "pvc" + "carpeta" en una compra de
    útiles de oficina), pero reduce el ruido sin costo ni dependencias.

    2026-10-12: pedido explícito del usuario — ver settings.
    terminos_genericos() para el diagnóstico completo (evidencia real
    contra el catálogo de producción: 307/881 ítems, 35%, eran puro
    ruido por este motivo). Términos de las listas "materiales"/
    "terminologia_pliegos" que no viven también en una lista más
    específica (categoría de producto, normativa, marca, error común,
    abreviatura) son "genéricos": aparecen en cualquier pliego público
    uruguayo, no solo en los del rubro de Metropolitana. Un match
    multi-palabra genérico (ej. "acero inoxidable", "memoria
    constructiva") YA NO alcanza solo — antes sí, por ser multi-palabra.
    Un conjunto de matches compuesto ÚNICAMENTE por términos genéricos
    nunca alcanza, sin importar cuántos sean. Pero un término genérico
    SÍ puede seguir corroborando un término no genérico (ej. "pvc" +
    "acero inoxidable" sigue siendo relevante, porque "pvc" ya es
    específico por sí mismo — vive también en categorias.pisos_vinilicos).
    """
    genericos = settings.terminos_genericos()

    multipalabra_no_generico = [
        kw for kw in matches
        if settings.es_termino_multipalabra(kw) and kw.lower() not in genericos
    ]
    if multipalabra_no_generico:
        return True, multipalabra_no_generico[0]

    no_genericos = [kw for kw in matches if kw.lower() not in genericos]
    if not no_genericos:
        # Todos los matches son genéricos (incluye el caso de un único
        # término multi-palabra genérico, ya descartado arriba) — nunca
        # alcanza solo, sin corroboración de un término no genérico.
        return False, None

    distintos = sorted({kw.lower() for kw in matches})
    if len(distintos) >= 2:
        return True, " + ".join(distintos[:3])
    return False, None


FUENTE_CODIGO_ARTICULO = "código de artículo ARCE (ya adjudicado)"

# Pedido explícito del usuario 2026-09-18 (ver knowledge/keywords.yaml,
# sección "alertas_totales"): un término como "cancha" se manda sí o sí,
# aunque no matchee ningún término de rubro específico ni junte el
# umbral de 2+ palabras de _decidir_relevancia() — mismo tratamiento que
# FUENTE_CODIGO_ARTICULO (bypassea también el filtro de score mínimo del
# email, ver main()/enviar_email_de_prueba_rango_fechas()). El único veto
# que sigue por encima es _es_alquiler_de_inmueble().
FUENTE_ALERTA_TOTAL = "alerta total (mención directa, sin filtro de score)"


def _estado_lectura(pliego) -> tuple[str, list[str]]:
    """Devuelve (estado_lectura, detalle) a partir de un PliegoExtraido ya
    leído (o None si no se llegó a leer ningún documento — p.ej. el veto
    de alquiler de inmueble por texto_base corta antes de leer nada).

    Etapa 1 (ESPECIFICACION_IMPLEMENTACION.md, Hallazgo 1 + corrección del
    usuario 2026-12-01): antes, un OCR que fallaba en silencio devolvía
    texto vacío sin dejar rastro en documentos_con_error, así que una
    licitación con un pliego genuinamente ilegible se evaluaba con texto
    incompleto sin que main() tuviera forma de saberlo ni de reintentarlo
    en la próxima corrida. Desde el fix en parser.py (_extraer_pdf ahora
    relanza en vez de degradar en silencio cuando el OCR no devuelve texto
    reconocible), cualquier documento que no se pudo leer queda registrado
    en pliego.documentos_con_error — esta función solo traduce eso a un
    estado que main() usa para decidir si conviene reintentar la lectura
    en la próxima corrida en vez de confiar en el resultado actual (ver el
    chequeo de prioridad de reintento al principio del loop de main()).

    estado_lectura="ok" NO garantiza que no haya habido ningún problema:
    solo que no hay evidencia (hoy) de que algo haya quedado sin leer.
    """
    if pliego is None:
        return "ok", []
    detalle = [f"{d.nombre}: {d.error}" for d in pliego.documentos_con_error]
    return ("incompleta", detalle) if detalle else ("ok", [])


def es_relevante(lic: dict) -> tuple[bool, str | None, str | None, str, str, list[str]]:
    """Devuelve (relevante, keyword, fuente, texto_pliego_si_se_leyo,
    estado_lectura, detalle_lectura_incompleta).

    estado_lectura es "ok" o "incompleta" (ver _estado_lectura()) y
    detalle_lectura_incompleta es la lista de documentos que fallaron
    (nombre + error), vacía cuando estado_lectura=="ok". Agregado en
    Etapa 1 — ver _estado_lectura() para el motivo. Los 3 call sites de
    producción (main(), auditar(), enviar_email_de_prueba_rango_fechas())
    se actualizaron junto con este cambio para desempaquetar la tupla de
    6 elementos; los tests ya desempaquetaban con *_resto, así que no se
    rompen por el tamaño de la tupla.

    texto_base incluye título + descripción del llamado Y las descripciones
    de tender.items[] (lic["items_pliego"], ver _items_articulos()) — no
    solo título/descripción. Caso real que expuso el hueco (2026-09-07):
    Licitación Abreviada 173/2026 (ASSE, idc 1369431) tenía como título
    solo el número de expediente y como descripción "COMPRA DE HASTA 2
    CONTENEDORES PARA CUARTO MEDICO BALNEARIO BUENOS AIRES" (sin la
    palabra "habitable"); el nombre real del producto, "CONTENEDOR
    HABITABLE", solo aparecía en tender.items[].description — un campo
    que ya se capturaba en items_pliego para mostrarlo en el mail, pero
    nunca se usaba para decidir relevancia. El pliego adjunto tampoco
    servía de red de seguridad: era un PDF escaneado sin capa de texto
    (0 caracteres extraíbles), así que ni la lectura de pliego más abajo
    lo hubiera detectado.

    El match por código de artículo (lic["codigos_articulo"], ver
    _codigos_articulo()) se chequea ANTES que el umbral de 2+ términos de
    _decidir_relevancia() (que existe para compensar la debilidad del
    match por texto — algo que un código exacto no tiene): si hay match,
    el llamado se manda por mail sí o sí. Pedido explícito del usuario
    2026-08-18.

    PERO el filtro de alquiler de inmueble se chequea PRIMERO que el
    código, como veto absoluto — no al revés. Motivo (evidencia real
    2026-08-18, ver historial._CODIGOS_NO_ESPECIFICOS): el historial tiene
    códigos genéricos/administrativos (ej. 35420 "CONTRATACION DE
    SERVICIOS PROFESIONALES", que disparó en la auditoría en vivo contra
    un llamado de Intendencia de Montevideo sin relación con pisos) que
    ya se filtran en historial._codigos_metropolitana(), pero un código
    específico también podría coincidir por casualidad con una compra que
    en realidad es un alquiler de local (ej. si algún día apareciera
    "ARRENDAMIENTO DE PISO" sin excluir) — así que ninguna señal, ni
    siquiera el código, debe pisar ese veto.

    2026-10-08: antes, cuando la relevancia se decidía por título/
    descripción/ítems/código/alerta (texto_base), la función devolvía
    texto_pliego="" SIN leer el documento adjunto — era una optimización
    (evita 1-2 requests HTTP por llamado) pero tenía un costo real: el
    informe/score se armaba solo con título+descripción, un texto
    demasiado corto para encontrar organismo/fechas/garantías, así que el
    score salía artificialmente bajo pese a ser una coincidencia real.
    Caso real: Compra Directa 161/2026 (Secretaría Nacional del Deporte,
    id 1378007) matcheó "piso de goma" en el título, nunca se abrió el
    pedido_1378007.zip adjunto, y el informe quedó con organismo/fechas
    "no identificado" y score 26/100 — casi no llegó a mano porque el
    filtro de score mínimo del email lo hubiera dejado afuera. Pedido
    explícito del usuario: leer igual el pliego para enriquecer el
    informe aunque la relevancia ya esté decidida — ya no es una
    optimización gratis, es perder precisión.
    """
    texto_items = " ".join(it["descripcion"] for it in (lic.get("items_pliego") or []))
    texto_base = (lic["titulo"] + " " + lic["descripcion"] + " " + texto_items).lower()
    if _es_alquiler_de_inmueble(texto_base):
        return False, None, None, "", "ok", []

    def _texto_pliego_enriquecido() -> str:
        print(f"  Leyendo pliego de: {lic['titulo'][:60]}... ({len(lic.get('documentos') or [])} documento(s))")
        pliego = _leer_pliego(lic)
        # Se cachea en el propio dict para que el llamador (main()/
        # enviar_email_de_prueba_rango_fechas()) no tenga que descargar
        # el mismo documento de nuevo solo para sacar
        # pliego.documentos_con_error — es una clave interna, nunca se
        # serializa (catalogo.registrar_llamado() y vistos[...] arman sus
        # propios dicts campo por campo, no vuelcan lic entero).
        lic["_pliego_leido"] = pliego
        return pliego.texto_completo

    termino_alerta = settings.coincide_alerta_total(texto_base)
    if termino_alerta:
        texto = _texto_pliego_enriquecido()
        estado, detalle = _estado_lectura(lic.get("_pliego_leido"))
        return True, termino_alerta, FUENTE_ALERTA_TOTAL, texto, estado, detalle

    codigos = lic.get("codigos_articulo") or []
    if codigos:
        productos_por_codigo = historial_mod.productos_por_codigo_ya_adjudicado(codigos)
        if productos_por_codigo:
            texto = _texto_pliego_enriquecido()
            estado, detalle = _estado_lectura(lic.get("_pliego_leido"))
            return (
                True,
                f"código ya adjudicado: {', '.join(productos_por_codigo)}",
                FUENTE_CODIGO_ARTICULO,
                texto,
                estado,
                detalle,
            )

    relevante, kw = _decidir_relevancia(_matches_en_texto(texto_base))
    if relevante:
        texto = _texto_pliego_enriquecido()
        estado, detalle = _estado_lectura(lic.get("_pliego_leido"))
        return True, kw, "título/descripción/ítems", texto, estado, detalle

    texto_pliego = _texto_pliego_enriquecido()
    estado, detalle = _estado_lectura(lic.get("_pliego_leido"))
    texto_lower = texto_pliego.lower()
    if _es_alquiler_de_inmueble(texto_lower):
        return False, None, None, texto_pliego, estado, detalle

    termino_alerta = settings.coincide_alerta_total(texto_lower)
    if termino_alerta:
        return True, termino_alerta, FUENTE_ALERTA_TOTAL, texto_pliego, estado, detalle

    relevante, kw = _decidir_relevancia(_matches_en_texto(texto_lower))
    if relevante:
        return True, kw, "pliego (PDF/Word/Excel)", texto_pliego, estado, detalle

    return False, None, None, texto_pliego, estado, detalle


# ─── Email ──────────────────────────────────────────────────────────────────

def _enriquecer_lic_con_informe(lic: dict, informe: "report_mod.InformeLicitacion") -> None:
    """Copia al dict `lic` los campos del informe que arma el email (ver
    enviar_email()) — nunca se recalculan por separado con menos datos,
    para que el mail muestre siempre lo mismo que quedó en el informe
    guardado (mismo score, mismo "ya adjudicaste antes", etc.).

    2026-09-02: se agregan organismo/numero_licitacion/fecha_apertura/
    categorias — pedido del usuario de un formato de tabla prolijo
    agrupado por rubro (antes el email solo usaba clasificacion/
    ya_adjudicados/cierre/que_es, sin organismo ni categoría explícitos).
    Usado tanto en main() (corrida real) como en
    enviar_email_de_prueba_rango_fechas() (--test-rango-fechas), para que
    ambos caminos arme el mismo dict y el mail de prueba se vea igual que
    el real.
    """
    lic["clasificacion"] = informe.clasificacion
    lic["ya_adjudicados"] = informe.ya_adjudicados
    lic["cierre"] = informe.cierre
    lic["que_es"] = informe.que_es
    lic["organismo"] = informe.campos.organismo
    lic["numero_licitacion"] = informe.campos.numero_licitacion
    lic["fecha_apertura"] = informe.campos.fecha_apertura
    categorias = sorted({settings.etiqueta_categoria(p.categoria) for p in informe.productos})
    lic["categorias"] = categorias or ["Sin categoría específica"]
    # 2026-11-20: pedido explícito del usuario — ver el comentario largo en
    # _objeto_html() (enviar_email()) sobre el caso "ACONDICIONAMIENTO DE
    # EDIFICIO". informe.productos ya se calculaba (analyzer.
    # identificar_productos() sobre el texto REAL del pliego) para decidir
    # relevancia/categoría, pero nunca se exponía como listado completo en
    # el email — solo el primero se citaba, suelto, dentro de "que_es".
    lic["productos_detectados"] = [p.to_dict() for p in informe.productos]
    # 2026-11-25: pedido explícito del usuario — ver el comentario largo
    # en _objeto_html() sobre "de los que tenemos y de los que no, en
    # cuáles podemos cotizar (cotización parcial)".
    lic["items_clasificados"] = informe.items_clasificados
    lic["acepta_cotizacion_parcial"] = informe.acepta_cotizacion_parcial


def enviar_email(
    nuevas: list[dict],
    modificadas: list[dict],
    omitidas_del_visor: int = 0,
    novedades_seguimiento: list[dict] | None = None,
) -> bool:
    """Devuelve True si el correo se mandó con éxito (Gmail lo aceptó para
    entrega), False en cualquier otro caso — credenciales no configuradas,
    o cualquier falla de SMTP. Agregado en Etapa 1 (Hallazgo 9,
    ESPECIFICACION_IMPLEMENTACION.md): antes esta función no tenía ningún
    `return` explícito (siempre None, incluso si el envío fallaba), así
    que main() no tenía forma de saber si una notificación realmente
    salió o no antes de marcarla como enviada en vistos — el valor de
    retorno es lo que permite a main() diferir el incremento de
    "notificaciones"/guardar_vistos() hasta confirmar el envío real, en
    vez de perderlo en silencio si Gmail está caído.

    omitidas_del_visor: cuántos llamados relevantes adicionales quedaron
    afuera de este email (por antigüedad o por el techo de
    MAX_ALERTAS_POR_EMAIL — ver main()) pero siguen visibles en el
    catálogo del visor. Es solo informativo: no cambia qué se manda, solo
    agrega una línea al pie para que quede claro que el email no es
    necesariamente "todo lo relevante", así no se lea como que faltó
    algo sin avisar.

    novedades_seguimiento: releases nuevos (aclaración/ajuste/adjudicación)
    detectados sobre licitaciones que el usuario marcó a mano para
    seguimiento (ver seguimiento.py y docs/index.html) — van en su propia
    sección, primero en el email y sin pasar por el filtro de relevancia
    ni de score: si el usuario la marcó, la quiere ver sí o sí.

    2026-09-02: formato rediseñado a pedido explícito del usuario ("quiero
    que sea un formato mas nítido, más amigable") — de tarjetas sueltas a
    tablas por rubro/categoría de producto (LLAMADO / ORGANISMO / OBJETO /
    RECEPCIÓN HASTA / Ver), con un encabezado tipo "N alertas en esta
    corrida", siguiendo el ejemplo visual que mandó (captura de un resumen
    diario de otro servicio de avisos). El score, "ya adjudicaste antes" y
    el listado de artículos (pedidos anteriores del usuario, no se
    descartan) quedan como texto secundario dentro de la celda Objeto, y
    los artículos en un <details> colapsable — para no perder esa
    información pero sin volver a la tarjeta densa de antes.
    """
    gmail_user = settings.gmail_user()
    gmail_pass = settings.gmail_app_password()
    dest = settings.email_destino()

    if not gmail_user or not gmail_pass:
        print("  GMAIL_USER/GMAIL_APP_PASSWORD no configurados: se omite el envío de email.")
        return False

    # Diagnóstico sin exponer los secrets: GitHub enmascara cualquier
    # coincidencia exacta de un secret en el log, pero el dominio del
    # destinatario no lo es, y alcanza para saber si EMAIL_DESTINO está
    # configurado o si el mail termina cayendo en la propia cuenta de envío.
    dominio_dest = dest.split("@")[-1] if dest and "@" in dest else "(dirección inválida o vacía)"
    print(
        f"  Email: EMAIL_DESTINO seteado como variable de entorno={'EMAIL_DESTINO' in os.environ} "
        f"destino_es_igual_a_gmail_user={dest == gmail_user} dominio_destino={dominio_dest!r}"
    )

    novedades_seguimiento = novedades_seguimiento or []
    total = len(nuevas) + len(modificadas) + len(novedades_seguimiento)
    subject = f"🏗️ {total} novedad(es) de licitaciones para Metropolitana — {datetime.today().strftime('%d/%m/%Y')}"
    if novedades_seguimiento:
        subject = f"🔔 {subject}"

    def _fecha_recepcion_html(lic: dict) -> str:
        # NO se inventa hora si no la tenemos: campos.fecha_apertura (ver
        # analyzer._normalizar_fecha()) es solo 'YYYY-MM-DD'. lic["cierre"]
        # (ver report.texto_cierre()) va como subtítulo chico porque es un
        # dato ya calculado y útil ("Cierra en N días"), no un reemplazo.
        fecha_apertura = lic.get("fecha_apertura")
        if fecha_apertura:
            try:
                fecha_txt = datetime.strptime(fecha_apertura, "%Y-%m-%d").strftime("%d/%m/%Y")
            except ValueError:
                fecha_txt = fecha_apertura
        else:
            fecha_txt = "No identificada"
        # El subtítulo "Cierra en N días" solo suma algo cuando SÍ hay
        # fecha — si no la hay, report.texto_cierre() devuelve el mismo
        # boilerplate ("Fecha de cierre no identificada...") que ya dice
        # fecha_txt de otra forma, y mostrar las dos líneas es redundante.
        cierre = lic.get("cierre") or ""
        cierre_html = (
            f'<div style="font-size:11px;color:#888;margin-top:2px;">{escapar_html(cierre)}</div>'
            if cierre and fecha_apertura else ""
        )
        return f'<div>{escapar_html(fecha_txt)}</div>{cierre_html}'

    def _objeto_html(lic: dict) -> str:
        partes = [f'<div style="font-weight:600;">{escapar_html(lic["titulo"])}</div>']

        # "Qué es" (ver analyzer.extraer_que_es()) — pedido del usuario
        # 2026-08-24: entender de qué se trata sin abrir el pliego.
        if lic.get("que_es"):
            partes.append(f'<div style="font-size:12px;color:#666;margin-top:3px;">{escapar_html(lic["que_es"])}</div>')

        clasif = lic.get("clasificacion")
        if clasif:
            partes.append(
                f'<div style="font-size:11px;color:#888;margin-top:3px;">⭐ {clasif.simbolo} — {clasif.etiqueta} (score {clasif.puntaje}/100)</div>'
            )

        ya_adjudicados = lic.get("ya_adjudicados") or []
        if ya_adjudicados:
            extra = " …" if len(ya_adjudicados) > 5 else ""
            partes.append(
                f'<div style="font-size:11px;color:#1e8e3e;font-weight:600;margin-top:3px;">✅ Ya adjudicaste antes: '
                f'{escapar_html(", ".join(ya_adjudicados[:5]))}{extra}</div>'
            )

        # Listado completo de artículos pedidos (tender.items, ver
        # _items_articulos()) — pedido explícito del usuario 2026-09-01:
        # "necesito que indique todo los artículos que se solicitan". Se
        # listan TODOS, sin ningún tope ni truncamiento (ver aclaración
        # del usuario 2026-10-22: "no quiero ver todo el pliego... quiero
        # ver todos los artículos... lo quiero ver todo en el mismo
        # mail" — un link al pliego completo NO sirve para esto, tiene
        # que ser el listado en sí, adentro del mail). Colapsados en un
        # <details> para no volver a la tarjeta densa de antes, pero el
        # contenido de adentro es siempre la lista entera.
        items_pliego = lic.get("items_pliego") or []
        if items_pliego:
            def _linea_item(it: dict) -> str:
                cant_unidad = " ".join(p for p in [it["cantidad"], it["unidad"]] if p)
                piezas = [escapar_html(it["descripcion"])]
                if cant_unidad:
                    piezas.append(f"({escapar_html(cant_unidad)})")
                if it["veces"] > 1:
                    piezas.append(f"×{it['veces']}")
                return " ".join(piezas)

            lis_html = "".join(f'<li style="margin-bottom:2px;">{_linea_item(it)}</li>' for it in items_pliego)
            partes.append(
                '<details style="margin-top:4px;">'
                f'<summary style="font-size:11px;color:#555;cursor:pointer;">📦 Artículos solicitados ({len(items_pliego)})</summary>'
                f'<ul style="margin:4px 0 0;padding-left:18px;font-size:11px;color:#444;">{lis_html}</ul>'
                "</details>"
            )

        # 2026-11-20: pedido explícito del usuario — caso real "Compra
        # Directa 226613/2026" (MTSS): tender.items de ARCE traía UN solo
        # ítem genérico/administrativo ("ACONDICIONAMIENTO DE EDIFICIO, 1
        # UNIDAD"), que no dice nada de lo que hay que cotizar. El pliego
        # de verdad SÍ lo decía ("piso vinílico SPC de 5,5mm con goma
        # IXPE"), pero ese hallazgo solo se usaba para UNA frase suelta
        # dentro de "qué es" (ver analyzer._resumen_extractivo(), que cita
        # nada más que productos[0]) — el resto de los matches de
        # analyzer.identificar_productos() (informe.productos, copiado acá
        # como lic["productos_detectados"] en _enriquecer_lic_con_informe())
        # se calculaban pero nunca se mostraban. Ahora se listan TODOS,
        # igual que se pidió para items_pliego: "que entres y verifiques
        # qué hay para hacer y me lo des listado". Es información
        # complementaria a "Artículos solicitados" (ARCE), no un
        # reemplazo — nunca se inventa nada, es texto citado tal cual
        # aparece en el pliego.
        productos_detectados = lic.get("productos_detectados") or []
        if productos_detectados:
            def _linea_producto(p: dict) -> str:
                etiqueta = settings.etiqueta_categoria(p["categoria"])
                fragmento = " ".join(p["fragmento"].split())
                if len(fragmento) > 200:
                    fragmento = fragmento[:200].rstrip() + "…"
                return (
                    f'<strong>{escapar_html(etiqueta)}</strong> — "{escapar_html(p["termino_encontrado"])}": '
                    f'«{escapar_html(fragmento)}»'
                )

            lis_productos = "".join(
                f'<li style="margin-bottom:4px;">{_linea_producto(p)}</li>' for p in productos_detectados
            )
            partes.append(
                '<details style="margin-top:4px;">'
                f'<summary style="font-size:11px;color:#555;cursor:pointer;">🔍 Coincidencias detectadas en el pliego ({len(productos_detectados)})</summary>'
                f'<ul style="margin:4px 0 0;padding-left:18px;font-size:11px;color:#444;">{lis_productos}</ul>'
                "</details>"
            )

        # 2026-11-25: pedido explícito del usuario — "en las que piden
        # varios materiales... de los que tenemos nosotros y de los que
        # no tenemos, en cuáles sí podemos cotizar, es decir que
        # aceptan cotización parcial". Un llamado con muchos ítems donde
        # Metropolitana solo tiene algunos puede descartarse por error
        # si no queda claro que igual se podría ofertar solo por esos —
        # siempre que el pliego admita cotización parcial (ver
        # analyzer.detectar_cotizacion_parcial(): nunca se asume que sí,
        # solo se dice SÍ/NO si el pliego lo menciona explícitamente,
        # si no, se marca NO DETECTADO EN PLIEGO en vez de inventar).
        # Solo se muestra con 2+ ítems — con uno solo no hay nada que
        # "separar". clasificar_items_pliego() solo matchea contra
        # categorías de PRODUCTO real (knowledge/keywords.yaml:
        # categorias), no contra las listas de señal débil/genérica
        # (materiales, normativas, etc.) que solo sirven para decidir si
        # el LLAMADO es relevante, no si ESE ítem puntual es un producto
        # de Metropolitana.
        items_clasificados = lic.get("items_clasificados") or []
        if len(items_clasificados) >= 2:
            los_tenemos = [it for it in items_clasificados if it["lo_tenemos"]]
            no_los_tenemos = [it for it in items_clasificados if not it["lo_tenemos"]]
            acepta_parcial = lic.get("acepta_cotizacion_parcial")
            if acepta_parcial is True:
                parcial_txt, parcial_color = "SÍ admite cotización parcial", "#1e8e3e"
            elif acepta_parcial is False:
                parcial_txt, parcial_color = "NO admite cotización parcial — hay que cubrir todos los ítems", "#c5221f"
            else:
                parcial_txt, parcial_color = "NO DETECTADO EN PLIEGO si admite cotización parcial — verificar manualmente", "#b06000"

            categorias_que_tenemos = sorted({
                settings.etiqueta_categoria(it["categoria"]) for it in los_tenemos if it["categoria"]
            })
            resumen_txt = (
                f"De {len(items_clasificados)} artículos pedidos: {len(los_tenemos)} del rubro Metropolitana"
                + (f" ({', '.join(categorias_que_tenemos)})" if categorias_que_tenemos else "")
                + f" · {len(no_los_tenemos)} no son del rubro."
            )
            partes.append(
                f'<div style="font-size:11px;color:{parcial_color};font-weight:600;margin-top:4px;">🧩 {escapar_html(parcial_txt)}</div>'
                f'<div style="font-size:11px;color:#444;margin-top:1px;">{escapar_html(resumen_txt)}</div>'
            )
            if los_tenemos:
                lis_si = "".join(
                    f'<li style="margin-bottom:2px;">{escapar_html(it["descripcion"])}'
                    f' — {escapar_html(settings.etiqueta_categoria(it["categoria"]))}</li>'
                    for it in los_tenemos
                )
                partes.append(
                    '<details style="margin-top:4px;">'
                    f'<summary style="font-size:11px;color:#1e8e3e;cursor:pointer;">✅ Artículos que sí podemos cotizar ({len(los_tenemos)})</summary>'
                    f'<ul style="margin:4px 0 0;padding-left:18px;font-size:11px;color:#444;">{lis_si}</ul>'
                    "</details>"
                )
            if no_los_tenemos:
                lis_no = "".join(
                    f'<li style="margin-bottom:2px;">{escapar_html(it["descripcion"])}</li>' for it in no_los_tenemos
                )
                partes.append(
                    '<details style="margin-top:4px;">'
                    f'<summary style="font-size:11px;color:#888;cursor:pointer;">✖️ Artículos que no son del rubro ({len(no_los_tenemos)})</summary>'
                    f'<ul style="margin:4px 0 0;padding-left:18px;font-size:11px;color:#444;">{lis_no}</ul>'
                    "</details>"
                )

        return "".join(partes)

    def _fila_html(lic: dict) -> str:
        llamado_txt = lic.get("numero_licitacion") or "N/D"
        # lic["url"] es el JSON del release OCDS (metadata para el
        # pipeline, no algo legible para una persona) — el botón "Ver" va
        # al PDF real del pliego (tender.documents[].url) si hay, y si no
        # a la ficha humana de ARCE (ver obtener_licitaciones()).
        documentos = lic.get("documentos") or []
        ficha_url = lic.get("url_ficha") or lic["url"]
        ver_url = documentos[0] if documentos else ficha_url
        ver_html = (
            f'<a href="{ver_url}" style="display:inline-block;padding:4px 14px;border:1px solid #1a73e8;'
            'border-radius:4px;font-size:12px;color:#1a73e8;text-decoration:none;white-space:nowrap;">Ver</a>'
        )
        # 2026-11-20: pedido del usuario — cuando "Ver" ya apunta al PDF
        # del pliego, la ficha de ARCE (la página humana del llamado en
        # comprasestatales.gub.uy, con los datos oficiales del organismo)
        # desaparecía por completo de la fila. Se agrega un segundo botón
        # que siempre lleva a esa ficha. Si no hay documento y "Ver" ya
        # apunta ahí mismo, no se duplica el botón.
        arce_html = ""
        if ver_url != ficha_url:
            arce_html = (
                f'<a href="{ficha_url}" style="display:inline-block;padding:4px 14px;border:1px solid #888;'
                'border-radius:4px;font-size:12px;color:#555;text-decoration:none;white-space:nowrap;margin-left:6px;">ARCE</a>'
            )
        return f"""
        <tr style="border-bottom:1px solid #eee;">
            <td style="padding:10px 12px;font-size:13px;color:#1a1a1a;vertical-align:top;white-space:nowrap;">{escapar_html(llamado_txt)}</td>
            <td style="padding:10px 12px;font-size:13px;color:#333;vertical-align:top;">{escapar_html(lic.get("organismo") or "No identificado")}</td>
            <td style="padding:10px 12px;font-size:13px;color:#1a1a1a;vertical-align:top;">{_objeto_html(lic)}</td>
            <td style="padding:10px 12px;font-size:12px;color:#555;vertical-align:top;white-space:nowrap;">{_fecha_recepcion_html(lic)}</td>
            <td style="padding:10px 12px;vertical-align:top;white-space:nowrap;">{ver_html}{arce_html}</td>
        </tr>
        """

    def _tabla_html(items: list[dict]) -> str:
        encabezado = "".join(
            f'<th style="text-align:left;padding:8px 12px;font-size:11px;color:#666;'
            f'text-transform:uppercase;letter-spacing:.03em;border-bottom:2px solid #eee;">{col}</th>'
            for col in ("Llamado", "Organismo", "Objeto", "Recepción hasta", "")
        )
        filas = "".join(_fila_html(lic) for lic in items)
        return f"""
        <table style="width:100%;border-collapse:collapse;background:#fff;border:1px solid #eee;border-radius:6px;margin-bottom:20px;">
            <tr style="background:#f5f6f7;">{encabezado}</tr>
            {filas}
        </table>
        """

    def _seccion_html(titulo: str, color: str, items: list[dict], agrupar_por_categoria: bool) -> str:
        if not items:
            return ""
        encabezado = f"""
        <div style="border-left:4px solid {color};padding:2px 0 2px 12px;margin:20px 0 10px;">
            <span style="font-size:15px;font-weight:700;color:#1a1a1a;">{escapar_html(titulo)} ({len(items)})</span>
        </div>
        """
        if not agrupar_por_categoria:
            return encabezado + _tabla_html(items)

        # Agrupado por categoría de producto Metropolitana (ver
        # settings.etiqueta_categoria()) — pedido del usuario, igual que
        # el ejemplo que mandó ("Construcción y Obras"). Un llamado con
        # varias categorías detectadas se agrupa por la primera (orden
        # alfabético) para no listarlo duplicado en dos tablas.
        grupos: dict[str, list[dict]] = {}
        for lic in items:
            cat = (lic.get("categorias") or ["Sin categoría específica"])[0]
            grupos.setdefault(cat, []).append(lic)

        cuerpo = "".join(
            f'<p style="font-size:12px;font-weight:700;color:#444;margin:14px 0 6px;'
            f'text-transform:uppercase;letter-spacing:.02em;">{escapar_html(cat)}</p>' + _tabla_html(grupos[cat])
            for cat in sorted(grupos)
        )
        return encabezado + cuerpo

    def _fila_seguimiento_html(item: dict) -> str:
        etiqueta = seguimiento_mod.etiqueta_tipo(item["tipo"])
        desc = (item.get("descripcion_release") or "")[:400]
        desc_html = (
            f'<div style="font-size:12px;color:#666;margin-top:3px;">{escapar_html(desc)}</div>' if desc else ""
        )
        return f"""
        <tr style="border-bottom:1px solid #eee;">
            <td style="padding:10px 12px;font-size:13px;color:#1a1a1a;vertical-align:top;">
                <div style="font-weight:600;">{escapar_html(item["titulo"])}</div>
                {desc_html}
            </td>
            <td style="padding:10px 12px;font-size:13px;color:#333;vertical-align:top;">{escapar_html(item.get("organismo") or "No identificado")}</td>
            <td style="padding:10px 12px;font-size:12px;vertical-align:top;white-space:nowrap;">
                <span style="display:inline-block;padding:2px 8px;background:#fce8e6;color:#c5221f;border-radius:10px;font-weight:600;">{escapar_html(etiqueta)}</span>
            </td>
            <td style="padding:10px 12px;vertical-align:top;">
                <a href="{item['url_ficha']}" style="display:inline-block;padding:4px 14px;border:1px solid #1a73e8;border-radius:4px;font-size:12px;color:#1a73e8;text-decoration:none;white-space:nowrap;">Ver</a>
            </td>
        </tr>
        """

    def _seccion_seguimiento_html(items: list[dict]) -> str:
        if not items:
            return ""
        encabezado = f"""
        <div style="border-left:4px solid #c5221f;padding:2px 0 2px 12px;margin:20px 0 10px;">
            <span style="font-size:15px;font-weight:700;color:#1a1a1a;">🔔 Actualizaciones en licitaciones que seguís ({len(items)})</span>
        </div>
        """
        columnas = "".join(
            f'<th style="text-align:left;padding:8px 12px;font-size:11px;color:#666;'
            f'text-transform:uppercase;letter-spacing:.03em;border-bottom:2px solid #eee;">{col}</th>'
            for col in ("Licitación", "Organismo", "Tipo de novedad", "")
        )
        filas = "".join(_fila_seguimiento_html(it) for it in items)
        tabla = f"""
        <table style="width:100%;border-collapse:collapse;background:#fff;border:1px solid #eee;border-radius:6px;margin-bottom:20px;">
            <tr style="background:#f5f6f7;">{columnas}</tr>
            {filas}
        </table>
        """
        return encabezado + tabla

    html_seguimiento = _seccion_seguimiento_html(novedades_seguimiento)
    html_nuevas = _seccion_html("Nuevos llamados", "#1a73e8", nuevas, agrupar_por_categoria=True)
    html_modificadas = _seccion_html("Aclaraciones / modificaciones", "#e8711a", modificadas, agrupar_por_categoria=False)

    omitidas_html = (
        f'<p style="font-size:12px;color:#888;margin:0 0 16px;">ℹ️ {omitidas_del_visor} llamado(s) relevante(s) '
        "más (backlog más antiguo, o por encima del techo de este email) no incluido(s) acá — "
        'ver el catálogo completo en el visor.</p>'
        if omitidas_del_visor else ""
    )

    html = f"""
    <html><body style="font-family:Arial,sans-serif;max-width:760px;margin:0 auto;padding:20px;color:#1a1a1a;">
        <h2 style="margin:0 0 2px;font-size:20px;color:#1a1a1a;">Resumen de licitaciones — Metropolitana Pisos</h2>
        <p style="color:#888;font-size:12px;margin:0 0 14px;">{datetime.today().strftime('%d/%m/%Y %H:%M')}</p>
        <p style="font-size:14px;color:#333;margin:0 0 4px;"><strong>{total} alerta(s)</strong> en esta corrida — coinciden con tus rubros y artículos de interés.</p>
        <hr style="border:none;border-top:1px solid #e0e0e0;margin:16px 0;">
        {omitidas_html}
        {html_seguimiento}
        {html_nuevas}
        {html_modificadas}
        <p style="font-size:11px;color:#aaa;margin-top:24px;">Monitoreo automático vía ARCE · comprasestatales.gub.uy · Informes completos en la carpeta reports/ del repositorio.</p>
    </body></html>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = dest
    msg.attach(MIMEText(html, "html"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_user, gmail_pass)
            rechazados = server.sendmail(gmail_user, dest, msg.as_string())
    except smtplib.SMTPRecipientsRefused as e:
        print(f"❌ El servidor de Gmail rechazó al destinatario (dirección inválida/inexistente): {e}")
        return False
    except smtplib.SMTPResponseException as e:
        print(f"❌ Error SMTP al enviar: código {e.smtp_code} — {e.smtp_error}")
        return False
    except Exception as e:  # noqa: BLE001
        # Hallazgo 9: cualquier falla de SMTP no prevista por los dos
        # except específicos de arriba (ej. error de conexión/timeout de
        # red contra smtp.gmail.com) antes se propagaba sin capturar y
        # tiraba abajo el resto de main() DESPUÉS de que vistos ya había
        # quedado persistido como "notificado" — se perdía la
        # notificación para siempre. Ahora se loguea y se devuelve False,
        # consistente con el resto de esta función: main() la reintenta
        # en la próxima corrida (ver notificacion_pendiente).
        print(f"❌ Error inesperado al enviar el email (no es un error de SMTP ya cubierto arriba): {e}")
        return False

    # Corrección del usuario (tercera ronda): server.sendmail() NO expresa
    # un rechazo PARCIAL como excepción — SMTPRecipientsRefused solo se
    # dispara si TODOS los destinatarios pasados en to_addrs fueron
    # rechazados (ver smtplib.SMTP.sendmail: "if len(senderrs) ==
    # len(to_addrs): raise SMTPRecipientsRefused"; la línea "return
    # senderrs" solo se alcanza cuando "somebody got our mail", es decir
    # cuando AL MENOS UN destinatario sí recibió el correo). Si hubo
    # varios destinatarios reales y Gmail aceptó al menos uno pero
    # rechazó otro(s), sendmail() devuelve ese dict en vez de lanzar.
    #
    # Importante: esto NUNCA debe tratarse como fallo total. Si lo
    # tratáramos como `False`, la próxima corrida reintentaría el envío
    # completo y duplicaría el correo a los destinatarios que SÍ lo
    # recibieron — exactamente el riesgo que señaló el usuario. Por eso
    # acá solo se loguea (para que quede visible en los logs de la
    # corrida) y se sigue considerando el envío exitoso.
    #
    # Dicho esto: verificado que, con la configuración ACTUAL, este caso
    # es estructuralmente inalcanzable. `settings.email_destino()`
    # devuelve un único string (nunca se parsea/divide en una lista de
    # direcciones independientes — ver config/settings.py), y
    # `server.sendmail(gmail_user, dest, ...)` envuelve ese string en una
    # lista de UN solo elemento (`to_addrs = [dest]` dentro de smtplib).
    # Con un solo destinatario, "ese uno fue rechazado" y "todos fueron
    # rechazados" son la misma condición — por lo tanto siempre dispara
    # `SMTPRecipientsRefused` (ya capturado arriba) y nunca llega a
    # devolver un dict no vacío. Este bloque queda como red de seguridad
    # documentada para si en el futuro `EMAIL_DESTINO` pasa a soportar
    # una lista real de múltiples destinatarios.
    if isinstance(rechazados, dict) and rechazados:
        print(
            f"⚠️ Gmail rechazó parcialmente el envío — destinatario(s) no entregado(s): {rechazados}. "
            "El resto de los destinatarios sí recibió el correo; no se reintenta para no duplicarles el envío."
        )

    # smtp 250 OK acá solo confirma que Gmail ACEPTÓ el mensaje para
    # entregarlo — no garantiza que llegue a la bandeja de entrada (puede
    # caer en spam/cuarentena del servidor destino sin que Gmail se entere).
    print(
        f"✅ Email aceptado por Gmail para entrega ({len(nuevas)} nuevas, {len(modificadas)} modificadas, "
        f"{len(novedades_seguimiento)} de seguimiento) — revisar spam si no aparece en la bandeja principal."
    )
    return True


def _enviar_alerta_operativa(asunto: str, cuerpo_texto: str) -> None:
    """Alerta operativa corta, aparte del email diario de licitaciones —
    pedido explícito del usuario 2026-10-13: avisarle por mail apenas el
    pipeline detecta que no pudo cumplir su trabajo normal (recuperación
    de una caída, reintentos de red agotados para un ítem, o la corrida
    entera se cae con una excepción — ver las llamadas a esta función en
    main() y en el bloque __main__ más abajo).

    Reutiliza las mismas credenciales/destino que enviar_email(). Nunca
    propaga una excepción: una alerta que no se pudo mandar (ej. GMAIL_*
    mal configurado, o el propio Gmail caído) no debe tirar abajo el resto
    de la corrida — ya es, en sí misma, la peor situación en la que querés
    que una excepción silencie el aviso.
    """
    gmail_user = settings.gmail_user()
    gmail_pass = settings.gmail_app_password()
    dest = settings.email_destino()

    if not gmail_user or not gmail_pass:
        print(f"  Alerta operativa NO enviada (GMAIL_USER/GMAIL_APP_PASSWORD no configurados): {asunto}")
        return

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = asunto
        msg["From"] = gmail_user
        msg["To"] = dest
        msg.attach(MIMEText(cuerpo_texto, "plain"))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_user, gmail_pass)
            server.sendmail(gmail_user, dest, msg.as_string())
        print(f"  Alerta operativa enviada: {asunto}")
    except Exception as e:  # noqa: BLE001
        print(f"  No se pudo enviar la alerta operativa ({asunto!r}): {e}")


# ─── Main ──────────────────────────────────────────────────────────────────

def main(enviar_email_flag: bool = True) -> None:
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] Consultando ARCE...")

    vistos = cargar_vistos()

    # 2026-10-09: ver HORAS_GAP_PARA_RECUPERACION_DE_CAIDA arriba — si pasó
    # mucho más que el intervalo normal entre corridas desde la última vez
    # que main() terminó una corrida completa con éxito (vistos["_meta"]
    # ["ultima_corrida_exitosa"], stampeado al final de esta función), se
    # asume que se está recuperando de una caída: el backlog viejo SÍ se
    # analiza y entra al catálogo (sigue sin mandarse por mail si ya es
    # viejo, ver DIAS_MAX_PARA_ALERTA_POR_MAIL). En el día a día normal
    # (sin caídas) el comportamiento pedido por el usuario en agosto sigue
    # intacto: el backlog viejo no se analiza.
    recuperando_de_caida = False
    ultima_corrida_exitosa = (vistos.get("_meta") or {}).get("ultima_corrida_exitosa")
    if ultima_corrida_exitosa:
        try:
            gap_horas = (
                datetime.now() - datetime.fromisoformat(ultima_corrida_exitosa)
            ).total_seconds() / 3600
            recuperando_de_caida = gap_horas > HORAS_GAP_PARA_RECUPERACION_DE_CAIDA
        except ValueError:
            recuperando_de_caida = False
    if recuperando_de_caida:
        print(
            f"  Última corrida exitosa: {ultima_corrida_exitosa} — más de "
            f"{HORAS_GAP_PARA_RECUPERACION_DE_CAIDA}hs atrás, se asume recuperación "
            "de una caída: el backlog viejo SÍ se analiza y entra al catálogo."
        )
        _enviar_alerta_operativa(
            f"ℹ️ Monitor de licitaciones: recuperando backlog (gap de {gap_horas:.0f}hs)",
            f"La última corrida exitosa registrada fue el {ultima_corrida_exitosa} — hace "
            f"{gap_horas:.1f}hs, más del umbral normal de {HORAS_GAP_PARA_RECUPERACION_DE_CAIDA}hs.\n\n"
            "Esto suele significar que el workflow de GitHub Actions no pudo correr con éxito "
            "durante ese período (falla técnica, el feed no respondió, etc. — revisá la pestaña "
            "Actions del repo si querés el motivo exacto).\n\n"
            "Esta corrida SÍ va a analizar el backlog viejo acumulado y agregarlo al catálogo del "
            "visor (el backlog muy viejo sigue sin entrar al email del día, eso no cambia)."
        )

    # Ver obtener_todas_las_fuentes() (Etapa 1, Hallazgo 8) — combina el feed
    # OCDS/RSS principal con el buscador municipal propio de Montevideo/
    # Canelones (ver "Fetch adicional", 2026-11-30), mismo punto de verdad
    # que usan auditar()/enviar_email_de_prueba_rango_fechas().
    licitaciones = obtener_todas_las_fuentes(vistos)
    print(f"  Total obtenidas: {len(licitaciones)}")

    if _ITEMS_SIN_ENRIQUECER:
        _items_alerta = _ITEMS_SIN_ENRIQUECER[:20]
        _resto = len(_ITEMS_SIN_ENRIQUECER) - len(_items_alerta)
        _enviar_alerta_operativa(
            f"⚠️ Monitor de licitaciones: {len(_ITEMS_SIN_ENRIQUECER)} llamado(s) sin pliego enriquecido",
            f"{len(_ITEMS_SIN_ENRIQUECER)} llamado(s) de esta corrida se guardaron con el título del "
            "feed RSS pero SIN descripción ni documentos del pliego (se agotaron los 3 reintentos "
            "contra comprasestatales.gub.uy en esta misma corrida):\n\n"
            + "\n".join(f"- {it['titulo']!r} — {it['link']} ({it['error']})" for it in _items_alerta)
            + (f"\n... y {_resto} más." if _resto else "")
            + "\n\nQuedan marcados como 'vistos' con esos datos incompletos: NO se van a reintentar "
            "solos en una corrida futura (habría que borrar su entrada en "
            "data/licitaciones_vistas.json para forzar un reintento)."
        )

    nuevas: list[dict] = []
    modificadas: list[dict] = []
    # Hallazgo 9 (corrección del usuario, segunda ronda): para distinguir,
    # en la reconciliación post-envío, una notificación que YA venía
    # pendiente de una corrida anterior (por una falla real de SMTP) de una
    # que recién se decide en ESTA corrida — una corrida con
    # enviar_email_flag=False (--sin-email) no debe cancelar la primera,
    # solo la segunda (ver resultado_envio == "no_intentado" más abajo).
    pendiente_heredado: dict[str, bool] = {}

    for idx, lic in enumerate(licitaciones, start=1):
        if idx > MAX_ITEMS_POR_CORRIDA:
            print(
                f"  Techo de {MAX_ITEMS_POR_CORRIDA} ítems procesados en esta corrida "
                "alcanzado — el resto queda para la próxima corrida (los que sí se "
                "procesaron ya quedaron marcados como vistos)."
            )
            break

        # Checkpoint periódico: guarda el progreso acumulado hasta ahora
        # ANTES de procesar el siguiente ítem, así una corrida larga que
        # se cancela o se cae a mitad de camino no pierde todo lo ya
        # procesado (ver CHECKPOINT_CADA_N_ITEMS arriba).
        if idx > 1 and (idx - 1) % CHECKPOINT_CADA_N_ITEMS == 0:
            guardar_vistos(vistos)

        hash_actual = _hash_contenido(lic)
        previo = vistos.get(lic["id"])
        es_posible_cambio_a_relevante = False

        if previo is not None:
            if previo.get("hash_version") != HASH_CONTENIDO_VERSION:
                # 2026-10-09: ver HASH_CONTENIDO_VERSION arriba — el día del
                # deploy, todo lo que ya estaba en vistos tiene un hash
                # calculado con la fórmula vieja: se migra en silencio al
                # nuevo, sin disparar un falso "cambio detectado" para todo
                # el catálogo existente.
                vistos[lic["id"]]["hash"] = hash_actual
                vistos[lic["id"]]["hash_version"] = HASH_CONTENIDO_VERSION
                continue

            # Corrección del usuario (séptima ronda, punto 2, segunda
            # parte): si esta entrada YA llegó con los reintentos de
            # lectura agotados (estado persistido de una corrida
            # anterior) y notificacion_pendiente sigue activo, no hace
            # falta pagar otra extracción completa (otra lectura real del
            # pliego, otro análisis) solo porque el pendiente siga en
            # True — ya se sabe, desde la corrida anterior, que no se
            # puede reconfirmar. Se resuelve y alerta acá mismo, sin
            # volver a leer ni llamar a es_relevante().
            if previo.get("notificacion_pendiente", False) and (
                previo.get("estado_lectura") == "incompleta"
                and previo.get("intentos_relectura", 0) >= MAX_REINTENTOS_LECTURA_INCOMPLETA
            ):
                print(
                    f"  ⚠️ '{lic['titulo']}': notificación pendiente con los reintentos de "
                    "lectura ya agotados desde una corrida anterior — se resuelve sin otra "
                    "extracción, y se alerta para revisión manual."
                )
                vistos[lic["id"]]["notificacion_pendiente"] = False
                _enviar_alerta_operativa(
                    f"⚠️ Monitor de licitaciones: notificación pendiente sin confirmar — {lic['titulo']!r}",
                    f"'{lic['titulo']}' ({lic.get('url_ficha') or lic.get('url', '')}) tenía una "
                    "notificación pendiente de un envío anterior que falló, y los "
                    f"{MAX_REINTENTOS_LECTURA_INCOMPLETA} reintentos de lectura incompleta ya "
                    "estaban agotados desde una corrida anterior "
                    f"({', '.join(previo.get('detalle_lectura_incompleta') or []) or 'sin detalle'}).\n\n"
                    "Se cancela el pendiente para no reprocesarlo. Si sigue siendo relevante, "
                    "revisar el pliego manualmente — para forzar un nuevo intento automático hay "
                    "que borrar su entrada en data/licitaciones_vistas.json."
                )
                continue

            # Etapa 1 (ESPECIFICACION_IMPLEMENTACION.md, Hallazgo 3 + 9):
            # dos motivos para reevaluar un id ya visto AUNQUE el hash no
            # haya cambiado — ambos tienen prioridad sobre la comparación
            # de hash de más abajo (pedido explícito del usuario): una
            # lectura de pliego que quedó incompleta en una corrida
            # anterior (ver _estado_lectura()/parser._extraer_pdf), o una
            # notificación que se decidió mandar pero cuyo envío real
            # (enviar_email()) todavía no se confirmó exitoso (ver el
            # bloque de reconciliación al final de main() — reusa este
            # mismo camino de reevaluación en vez de un mecanismo aparte de
            # "reconstruir el lic desde vistos", evitando tener que
            # persistir descripción/documentos en vistos antes de la
            # Etapa 2). Antes, un hash idéntico cortaba el procesamiento
            # (rama "else: continue") sin mirar ninguna de las dos cosas.
            necesita_reevaluacion = (
                previo.get("estado_lectura") == "incompleta"
                and previo.get("intentos_relectura", 0) < MAX_REINTENTOS_LECTURA_INCOMPLETA
            ) or previo.get("notificacion_pendiente", False)
            if necesita_reevaluacion:
                es_posible_cambio_a_relevante = True
                # NO se hace "continue" acá aunque el hash no haya cambiado
                # — se re-evalúa más abajo exactamente como si fuera un
                # cambio detectado por hash.
            elif previo.get("hash") and previo["hash"] != hash_actual:
                era_relevante = previo.get("relevante_la_ultima_vez", previo.get("notificaciones", 0) > 0)
                if era_relevante:
                    lic["keyword"] = "(título/descripción cambió desde la última revisión)"
                    lic["fuente"] = "cambio detectado"
                    modificadas.append(lic)
                    catalogo.registrar_modificacion(lic)
                    vistos[lic["id"]]["hash"] = hash_actual
                    # Hallazgo 9: ya NO se incrementa "notificaciones" acá —
                    # se marca pendiente y recién se confirma si
                    # enviar_email() tiene éxito (ver el bloque de
                    # reconciliación al final de main()), para no perder la
                    # notificación si falla el envío real.
                    #
                    # Corrección del usuario (octava ronda): acá NO se activa
                    # "notificacion_pendiente" de forma incondicional. Antes
                    # se forzaba a True sin mirar enviar_email_flag ni si
                    # realmente había intención de enviar — el mismo riesgo
                    # que ya se había cerrado para "nuevas_para_mail" en la
                    # séptima ronda (punto 1), pero sin cerrarlo acá: una
                    # "modificada" recién detectada en una corrida --sin-
                    # email podía quedar persistida como pendiente por el
                    # checkpoint intra-loop (que sigue corriendo siempre,
                    # ver CHECKPOINT_CADA_N_ITEMS) si el proceso se
                    # interrumpía antes de la reconciliación de más abajo —
                    # dejando un pendiente "falso" (nunca hubo intención real
                    # de enviarlo) que una corrida normal futura reenviaría.
                    # Ahora se preserva el valor heredado y la activación
                    # real queda diferida al mismo bloque gateado por
                    # enviar_email_flag de más abajo, que ahora también
                    # recorre "modificadas" además de "nuevas_para_mail".
                    pendiente_heredado[lic["id"]] = previo.get("notificacion_pendiente", False)
                    vistos[lic["id"]]["notificacion_pendiente"] = pendiente_heredado[lic["id"]]
                    continue
                # 2026-10-09: pedido explícito del usuario, caso real de
                # auditoría — hasta ahora, un llamado marcado NO relevante
                # en su primera lectura nunca se volvía a evaluar, ni
                # aunque una aclaración/ajuste posterior agregara justo el
                # ítem/producto que lo hacía relevante (ej. una aclaración
                # que agrega "piso vinílico" a la lista de ítems pedidos).
                # Acá se detecta ese cambio por hash y se lo vuelve a
                # evaluar más abajo exactamente como si fuera nuevo (lectura
                # de pliego, scoring, catálogo, email), conservando la
                # fecha original de primera_deteccion.
                es_posible_cambio_a_relevante = True
            else:
                continue

        if _es_backlog_viejo(lic) and not recuperando_de_caida and not es_posible_cambio_a_relevante:
            vistos[lic["id"]] = {
                "titulo": lic["titulo"],
                "hash": hash_actual,
                "hash_version": HASH_CONTENIDO_VERSION,
                "primera_deteccion": datetime.now().isoformat(),
                "notificaciones": 0,
            }
            continue

        relevante, kw, fuente, texto_pliego, estado_lectura, detalle_lectura_incompleta = es_relevante(lic)

        # Etapa 1 (Hallazgo 3): estado explícito en vez de heurística de
        # longitud de texto — ver _estado_lectura().
        incompleta = estado_lectura == "incompleta"
        intentos_previos = (previo or {}).get("intentos_relectura", 0)
        # Corrección del usuario (segunda ronda): el intento ORIGINAL que
        # recién queda incompleto no cuenta todavía como un "reintento" —
        # antes, la primerísima lectura fallida ya dejaba intentos_relectura
        # en 1, así que MAX_REINTENTOS_LECTURA_INCOMPLETA=3 solo permitía 2
        # reintentos reales después de esa primera falla, no 3. Ahora
        # intentos_relectura cuenta exclusivamente reintentos (corridas en
        # las que YA se venía de estado_lectura=="incompleta"), así que el
        # tope de 3 permite exactamente 3 reintentos tras el intento
        # original (4 intentos en total) antes de dejar de insistir.
        fue_reintento_de_lectura_incompleta = incompleta and (previo or {}).get("estado_lectura") == "incompleta"
        # Corrección del usuario (séptima ronda, punto 2): "agota_reintentos"
        # tiene que reflejar el contador RESULTANTE de este mismo intento, no
        # el contador previo (de antes de esta corrida). Si intentos_previos
        # vale 2 y este es el 3er reintento (también incompleto), el nuevo
        # contador pasa a 3 — justo el tope — y YA debe tratarse como
        # agotado en esta misma corrida (cancelar pendiente + alertar más
        # abajo), no recién en la corrida siguiente. Usar intentos_previos
        # acá dejaba una corrida de más: necesita_reevaluacion seguía
        # disparándose por notificacion_pendiente una vez más, aunque la
        # lectura ya hubiera agotado sus reintentos.
        intentos_actual = (
            0 if not fue_reintento_de_lectura_incompleta
            else min(intentos_previos + 1, MAX_REINTENTOS_LECTURA_INCOMPLETA)
        )
        agota_reintentos = intentos_actual >= MAX_REINTENTOS_LECTURA_INCOMPLETA

        # Corrección del usuario (segunda ronda): si la lectura de ESTA
        # corrida quedó incompleta Y el resultado fue "no relevante", ese
        # resultado no es confiable — podría ser que el texto que faltó
        # leer fuera justo el que mencionaba el producto. Si el llamado ya
        # era relevante antes (notificado), NO se pisa ese antecedente con
        # un "no relevante" de una lectura a medias — se preserva el último
        # estado conocido, para que una relectura posterior exitosa que
        # vuelva a confirmar relevancia no dispare un email duplicado
        # (es_cambio_notificable de más abajo usa justo este campo).
        if incompleta and not relevante:
            relevante_la_ultima_vez_a_guardar = (previo or {}).get("relevante_la_ultima_vez", False)
        else:
            relevante_la_ultima_vez_a_guardar = relevante

        # Etapa 1 (Hallazgo 7): reemplaza la inferencia implícita
        # "era_relevante = notificaciones > 0" por una decisión explícita de
        # si ESTE resultado amerita mandar un mail nuevo — primera vez que
        # se ve, pasó de no-relevante a relevante, el contenido cambió de
        # verdad, o había una notificación pendiente de un envío que antes
        # falló (ver Hallazgo 9) y se está reintentando el envío, no la
        # evaluación de relevancia.
        es_cambio_notificable = relevante and (
            previo is None
            or not previo.get("relevante_la_ultima_vez", False)
            or hash_actual != previo.get("hash")
            or previo.get("notificacion_pendiente", False)
        )

        # Corrección del usuario (segunda ronda, punto 1): "notificacion_
        # pendiente" NO se marca True acá todavía — recién se confirma más
        # abajo, DESPUÉS de aplicar los filtros de antigüedad/techo del
        # email (nuevas_para_mail), para que solo represente una
        # notificación que de verdad quedó seleccionada para el envío. Acá
        # solo se conserva el valor previo (ni se activa ni se apaga), y se
        # deja registrado en pendiente_heredado para la reconciliación.
        _pendiente_previo = (previo or {}).get("notificacion_pendiente", False)
        pendiente_heredado[lic["id"]] = _pendiente_previo

        # Corrección del usuario (sexta ronda, puntos 2 y 3): hasta acá, si
        # ya había una notificación pendiente de antes, se la volvía a
        # guardar tal cual (línea de arriba) sin mirar el resultado de ESTA
        # reevaluación. Dos agujeros reales:
        #   - Si la reevaluación, con lectura CONFIABLE, confirma que el
        #     llamado YA NO es relevante, el pendiente quedaba "True"
        #     colgado para siempre: como relevante=False corta el flujo
        #     más abajo ANTES de llegar a nuevas/modificadas, ese pendiente
        #     nunca pasaba por la reconciliación de después de
        #     enviar_email() — quedaba activo en silencio, disparando
        #     necesita_reevaluacion en cada corrida futura sin ningún
        #     propósito (nada que enviar).
        #   - Si la lectura sigue incompleta corrida tras corrida (ej. un
        #     pliego permanentemente roto), lo mismo pasaba sin límite: el
        #     tope de reintentos de lectura (MAX_REINTENTOS_LECTURA_
        #     INCOMPLETA) no alcanzaba a cortar necesita_reevaluacion
        #     mientras notificacion_pendiente siguiera en True — un ciclo
        #     de reprocesamiento sin fin, sin ninguna señal de que algo
        #     está atascado.
        notificacion_pendiente_a_guardar = _pendiente_previo
        if _pendiente_previo and not relevante:
            if not incompleta:
                # Lectura confiable confirma que ya no es relevante: se
                # resuelve el pendiente EXPLÍCITAMENTE acá — no hay nada
                # que enviar, así que no tiene sentido seguir
                # arrastrándolo. Se loguea para que quede visible, nunca
                # se cancela en silencio.
                print(
                    f"  ℹ️ '{lic['titulo']}': tenía una notificación pendiente de un envío "
                    "anterior, pero la relectura (con lectura completa) confirma que ya no es "
                    "relevante — se cancela el pendiente, no hay nada que enviar."
                )
                notificacion_pendiente_a_guardar = False
            elif agota_reintentos:
                # Lectura sigue incompleta y ya se agotaron los
                # MAX_REINTENTOS_LECTURA_INCOMPLETA reintentos — no se
                # puede reconfirmar relevancia, pero tampoco se puede
                # seguir reintentando para siempre (eso sería el ciclo
                # infinito). Se resuelve el pendiente para que
                # necesita_reevaluacion deje de dispararse por este motivo,
                # y se alerta para revisión manual — mismo criterio ya
                # usado para otros reintentos agotados (ver
                # _ITEMS_SIN_ENRIQUECER más arriba): no se reintenta solo
                # de nuevo, hay que borrar la entrada en
                # data/licitaciones_vistas.json para forzar un reintento.
                print(
                    f"  ⚠️ '{lic['titulo']}': notificación pendiente sin poder reconfirmarse — "
                    f"se agotaron los {MAX_REINTENTOS_LECTURA_INCOMPLETA} reintentos de lectura "
                    "incompleta. Se cancela el pendiente y se alerta para revisión manual."
                )
                notificacion_pendiente_a_guardar = False
                _enviar_alerta_operativa(
                    f"⚠️ Monitor de licitaciones: notificación pendiente sin confirmar — {lic['titulo']!r}",
                    f"'{lic['titulo']}' ({lic.get('url_ficha') or lic.get('url', '')}) tenía una "
                    "notificación pendiente de un envío anterior que falló, pero no se pudo "
                    "reconfirmar su relevancia: la lectura del pliego sigue incompleta después de "
                    f"{MAX_REINTENTOS_LECTURA_INCOMPLETA} reintentos "
                    f"({', '.join(detalle_lectura_incompleta) or 'sin detalle'}).\n\n"
                    "Se cancela el pendiente para no reprocesarlo en cada corrida indefinidamente. "
                    "Si sigue siendo relevante, revisar el pliego manualmente — para forzar un nuevo "
                    "intento automático hay que borrar su entrada en data/licitaciones_vistas.json."
                )
            # else: sigue incompleta pero todavía quedan reintentos — se
            # preserva el pendiente tal cual (notificacion_pendiente_a_
            # guardar ya vale _pendiente_previo) y se reintenta en una
            # corrida futura si/cuando la lectura se resuelva.

        vistos[lic["id"]] = {
            "titulo": lic["titulo"],
            "hash": hash_actual,
            "hash_version": HASH_CONTENIDO_VERSION,
            "primera_deteccion": (previo or {}).get("primera_deteccion") or datetime.now().isoformat(),
            # Hallazgo 9: ya NO se incrementa acá — se confirma recién si
            # enviar_email() tiene éxito (ver el bloque de reconciliación al
            # final de main()), para no perder la notificación si el envío
            # real falla.
            "notificaciones": (previo or {}).get("notificaciones", 0),
            "relevante_la_ultima_vez": relevante_la_ultima_vez_a_guardar,
            "estado_lectura": estado_lectura,
            "detalle_lectura_incompleta": detalle_lectura_incompleta,
            "intentos_relectura": intentos_actual,
            "notificacion_pendiente": notificacion_pendiente_a_guardar,
        }

        if not relevante:
            if es_posible_cambio_a_relevante:
                print(
                    f"  '{lic['titulo']}': aclaración/ajuste detectado, pero sigue sin ser "
                    "relevante tras la re-evaluación."
                )
            continue

        lic["keyword"] = kw
        lic["fuente"] = fuente
        if es_posible_cambio_a_relevante:
            print(f"  '{lic['titulo']}' pasó a ser relevante tras una aclaración/ajuste.")

        # es_relevante() ya leyó el pliego (ver _texto_pliego_enriquecido(),
        # 2026-10-08) y deja el resultado completo cacheado en
        # lic["_pliego_leido"] para no volver a descargarlo acá — solo se
        # necesita releer si, por lo que sea, no quedó nada cacheado (ej.
        # el llamado no tenía ningún documento adjunto ni ficha legible).
        pliego_cacheado = lic.pop("_pliego_leido", None)
        if pliego_cacheado is not None:
            errores = [d.nombre for d in pliego_cacheado.documentos_con_error]
        elif not texto_pliego:
            pliego = _leer_pliego(lic)
            texto_pliego = pliego.texto_completo
            errores = [d.nombre for d in pliego.documentos_con_error]
        else:
            errores = []

        texto_para_informe = texto_pliego or (lic["titulo"] + "\n" + lic["descripcion"])
        informe = report_mod.analizar_licitacion(
            lic["titulo"], lic.get("url_ficha") or lic["url"], texto_para_informe, errores,
            codigos_articulo=lic.get("codigos_articulo"),
            items_pliego=lic.get("items_pliego"),
        )
        ruta_informe = report_mod.guardar_informe(lic["titulo"], informe.markdown)
        print(f"  Informe generado: {ruta_informe} ({informe.clasificacion.simbolo} score {informe.clasificacion.puntaje})")

        # Se registra en el catálogo del visor web SIEMPRE que el llamado
        # pasó el filtro de relevancia, sin importar el score — el filtro de
        # score mínimo (más abajo) decide qué llega por mail, no qué aparece
        # en el visor. Ver docstring de catalogo.registrar_llamado().
        catalogo.registrar_llamado(lic, informe)

        # Misma clasificación, historial y cierre que quedan en el informe
        # guardado — nunca se recalculan por separado con menos datos
        # (evita que el email muestre una estrella, o un "ya adjudicaste
        # antes", distinto al del informe real).
        _enriquecer_lic_con_informe(lic, informe)
        # Histórico: entre 2026-08-31 y 2026-10-08 había un filtro acá que
        # omitía del email los llamados con score < SCORE_MINIMO_EMAIL
        # (default 45) — salvo código de artículo/alerta total. Motivo
        # original (evidencia real, corrida #241): sin piso, llegaban
        # matches genéricos de una sola palabra (ej. "PVC" de un ducto
        # eléctrico) con score 1/100 o 23/100, puro ruido.
        #
        # 2026-10-08: eliminado a pedido explícito del usuario. Motivo: el
        # fix de la misma fecha (ver es_relevante()/_texto_pliego_
        # enriquecido()) ya evita que un match real por título/descripción
        # se quede sin leer el pliego — pero aun con el pliego leído, un
        # llamado real puede seguir sacando poco score si el pliego no
        # tiene mucha info extraíble (caso real: Compra Directa 161/2026,
        # Secretaría Nacional del Deporte, score 26/100, pliego real y
        # coincidencia real con "piso de goma"/Tatami). El usuario prefiere
        # ver todo lo relevante en el email — cada ítem ya muestra su
        # score y su resumen ("qué es"), así que puede descartar él mismo
        # lo que no le interese en vez de que el filtro lo esconda del
        # todo. El score mínimo sigue existiendo como criterio de
        # ORDEN/clasificación (ver estrellas/simbolo), solo dejó de decidir
        # qué entra o no al email.

        if not es_cambio_notificable:
            # Etapa 1 (Hallazgo 7): reprocesado (ej. tras una lectura
            # incompleta) pero el resultado confirma exactamente lo mismo
            # que ya se había notificado antes — no se duplica el email.
            # Ya quedó registrado en el catálogo del visor arriba
            # (catalogo.registrar_llamado), eso no depende de esto.
            print(
                f"  '{lic['titulo']}': relevante, pero ya se había notificado antes sin cambios — "
                "no se duplica el email."
            )
            continue

        nuevas.append(lic)

    # 2026-10-09: se stampea SOLO acá, al llegar al final de la corrida sin
    # excepciones — ver recuperando_de_caida arriba. Una corrida que se cae
    # o se cancela a mitad de camino (ya sea por el checkpoint periódico de
    # más arriba o por una excepción no capturada) NO actualiza este valor,
    # así que la próxima corrida exitosa va a ver el gap real y va a tratar
    # ese período como una recuperación de caída.
    print(f"  Nuevas relevantes: {len(nuevas)} · Modificadas: {len(modificadas)}")

    # Licitaciones marcadas a mano para seguimiento (ver seguimiento.py y
    # docs/index.html) — se revisan SIEMPRE, sin importar si hubo nuevas o
    # modificadas arriba, y nunca deben tirar abajo el resto de la
    # corrida si algo falla (ej. el feed RSS no responde).
    seguimiento_datos = seguimiento_mod.cargar()
    novedades_seguimiento: list[dict] = []
    if seguimiento_datos:
        try:
            novedades_seguimiento = seguimiento_mod.revisar(seguimiento_datos)
        except Exception as e:  # noqa: BLE001
            print(f"  Seguimiento: error inesperado revisando la lista de seguimiento: {e}")
        if novedades_seguimiento:
            seguimiento_mod.guardar(seguimiento_datos)
            print(f"  Seguimiento: {len(novedades_seguimiento)} novedad(es) en licitaciones seguidas.")

    # Corrección del usuario (sexta ronda, punto 1): una notificación que
    # YA estaba "notificacion_pendiente" antes de esta corrida (reintento
    # de un envío que falló por SMTP, o de un guardado intermedio
    # interrumpido — ver pendiente_heredado más arriba) tiene PRIORIDAD
    # sobre los dos filtros de abajo. Sin esto, un pendiente real podía
    # quedar postergado para siempre: con el paso de los días se vuelve
    # "viejo" para el filtro de antigüedad, o el techo de una corrida
    # concreta se llena con detecciones más nuevas y lo deja afuera otra
    # vez — en ambos casos seguiría nunca enviándose pese a que ya estaba
    # confirmado y seleccionado. Se separa "nuevas" en dos grupos: lo que
    # ya venía pendiente (bypassa ambos filtros, se reintenta siempre) y
    # lo detectado recién en ESTA corrida (sigue los dos filtros de
    # siempre, sin cambios).
    nuevas_pendientes_de_antes = [lic for lic in nuevas if pendiente_heredado.get(lic["id"], False)]
    nuevas_recien_detectadas = [lic for lic in nuevas if not pendiente_heredado.get(lic["id"], False)]

    # El email es para "acción rápida" (pedido explícito del usuario
    # 2026-08-19) — no un volcado de todo lo relevante que haya en
    # vistos. Dos filtros antes de armar el mail (el catálogo del visor
    # NO pasa por ninguno de los dos, sigue mostrando todo), aplicados
    # solo a lo recién detectado (ver arriba):
    #   1. Solo lo publicado hace poco (DIAS_MAX_PARA_ALERTA_POR_MAIL) —
    #      backlog viejo que recién se termina de procesar ahora no es
    #      una "novedad del día".
    #   2. Techo defensivo (MAX_ALERTAS_POR_EMAIL) — si aun así quedan
    #      demasiadas, se manda solo las de mayor score y se avisa cuántas
    #      quedaron afuera (siguen en el catálogo del visor).
    nuevas_para_mail_filtradas = [lic for lic in nuevas_recien_detectadas if _es_publicacion_reciente(lic)]
    omitidas_por_antiguedad = len(nuevas_recien_detectadas) - len(nuevas_para_mail_filtradas)
    if omitidas_por_antiguedad:
        print(
            f"  {omitidas_por_antiguedad} relevante(s) publicada(s) hace más de "
            f"{DIAS_MAX_PARA_ALERTA_POR_MAIL} día(s) — quedan en el catálogo del visor "
            "pero no se incluyen en el email del día."
        )

    omitidas_por_techo = 0
    if len(nuevas_para_mail_filtradas) > MAX_ALERTAS_POR_EMAIL:
        nuevas_para_mail_filtradas.sort(key=lambda lic: lic["clasificacion"].puntaje, reverse=True)
        omitidas_por_techo = len(nuevas_para_mail_filtradas) - MAX_ALERTAS_POR_EMAIL
        nuevas_para_mail_filtradas = nuevas_para_mail_filtradas[:MAX_ALERTAS_POR_EMAIL]
        print(
            f"  {omitidas_por_techo} relevante(s) más publicada(s) recientemente, pero por "
            f"encima del techo de {MAX_ALERTAS_POR_EMAIL}/email — se mandan las de mayor "
            "score, el resto queda en el catálogo del visor."
        )

    if nuevas_pendientes_de_antes:
        print(
            f"  {len(nuevas_pendientes_de_antes)} notificación(es) pendiente(s) de un envío "
            "anterior que falló — se reintentan con prioridad, sin pasar por el filtro de "
            "antigüedad ni por el techo del email."
        )
    nuevas_para_mail = nuevas_pendientes_de_antes + nuevas_para_mail_filtradas

    hay_contenido_para_mail = bool(nuevas_para_mail or modificadas or novedades_seguimiento)

    # Corrección del usuario (séptima ronda, punto 1; extendida en la
    # octava ronda a "modificadas"): activar y persistir
    # "notificacion_pendiente" para ítems NUEVOS o MODIFICADOS (recién
    # seleccionados en ESTA corrida, no heredados de antes) solo tiene
    # sentido si de verdad se va a intentar enviar el email. Antes, este
    # bloque corría SIEMPRE que hubiera contenido, sin mirar
    # enviar_email_flag — si la corrida era --sin-email y se interrumpía
    # DESPUÉS de este guardado intermedio pero ANTES de la reconciliación
    # de abajo (que recién ahí resolvía notificacion_pendiente=False para
    # lo nuevo, ver resultado_envio == "no_intentado"), el disco quedaba
    # con un pendiente "falso": nunca hubo intención real de mandarlo esta
    # corrida, pero una corrida normal futura lo vería pendiente y lo
    # mandaría igual. La rama "modificadas" (más arriba, donde se detecta
    # el cambio de hash) ya NO fuerza notificacion_pendiente=True por su
    # cuenta — solo preserva el valor heredado — así que la activación
    # real para "modificadas" también depende de este bloque.
    #
    # Los pendientes HEREDADOS (de una corrida anterior que sí intentó
    # enviar y falló) no dependen de este bloque — ya quedaron en True
    # desde el bloque de escritura de vistos de más arriba (ver
    # pendiente_heredado/notificacion_pendiente_a_guardar), sin importar
    # enviar_email_flag, y se persisten igual con el guardado final de
    # cierre — eso no cambia, se preservan en --sin-email como siempre.
    if enviar_email_flag and hay_contenido_para_mail:
        # Corrección del usuario (segunda ronda, punto 1; extendida en la
        # octava ronda a "modificadas"): "notificacion_pendiente" recién
        # se activa ACÁ — nunca antes. Para "nuevas_para_mail" esto es
        # una vez aplicados los filtros de antigüedad/techo: un ítem que
        # es_cambio_notificable decidió incluir en "nuevas" pero que
        # quedó afuera de nuevas_para_mail (omitidas_por_antiguedad/
        # omitidas_por_techo) NO debe quedar marcado pendiente: nunca se
        # intentó mandarlo, así que no hay nada que reintentar — antes,
        # estos quedaban "pendientes" para siempre y se reprocesaban en
        # cada corrida sin necesidad. "modificadas" no tiene filtro de
        # antigüedad/techo (se incluyen todas), así que acá se activan
        # directamente.
        for _lic_seleccionada in nuevas_para_mail + modificadas:
            _entrada_sel = vistos.get(_lic_seleccionada["id"])
            if _entrada_sel is not None:
                _entrada_sel["notificacion_pendiente"] = True

        # Corrección del usuario (quinta ronda): persistir ACÁ,
        # inmediatamente después de activar notificacion_pendiente y
        # ANTES de intentar enviar_email() — no alcanza con que quede en
        # memoria hasta el guardado final de abajo. El checkpoint
        # periódico intra-corrida (CHECKPOINT_CADA_N_ITEMS, ver más
        # arriba) solo corre DENTRO del loop principal de procesamiento,
        # que ya terminó en este punto — nada vuelve a persistir vistos
        # entre acá y el guardado final de cierre. Si el proceso se
        # interrumpe (timeout del workflow, SIGKILL, lo que sea) después
        # de este punto pero antes de ese guardado final, sin este
        # guardado intermedio el disco quedaría con hash_actual y
        # relevante_la_ultima_vez=True ya actualizados (eso sí lo
        # persistió el checkpoint del loop) pero notificacion_pendiente=
        # False (el valor heredado, de antes de activarlo acá) — la
        # próxima corrida vería el mismo hash, no detectaría ningún
        # pendiente, y la notificación se perdería en silencio para
        # siempre (nunca se llegó a enviar ni queda ninguna señal en
        # disco de que falta enviarla). Se persiste ahora, ANTES del
        # intento de envío, para que ese escenario deje notificacion_
        # pendiente=True en disco de todas formas — la próxima corrida la
        # reintenta por el mismo mecanismo que ya existe para un envío
        # que falló (ver necesita_reevaluacion/pendiente_heredado).
        #
        # No se toca acá el stamp "_meta.ultima_corrida_exitosa" — ese
        # sigue escribiéndose solo en el guardado final, después de
        # confirmar el envío y la reconciliación, para que una corrida
        # interrumpida en cualquier punto posterior a este guardado
        # intermedio siga detectándose como una caída real en la próxima
        # corrida.
        guardar_vistos(vistos)

    # Hallazgo 9 (ESPECIFICACION_IMPLEMENTACION.md): el envío real se
    # intenta ACÁ, y recién después se confirma en vistos qué se notificó
    # de verdad. resultado_envio distingue 3 casos, no solo éxito/fracaso:
    #   "enviado"      — enviar_email() se llamó y devolvió True.
    #   "fallo"        — enviar_email() se llamó y devolvió False (SMTP
    #                     caído, credenciales rechazadas, etc.) — NO se
    #                     pierde: notificacion_pendiente queda True y la
    #                     próxima corrida reintenta el ENVÍO (ver
    #                     necesita_reevaluacion más arriba).
    #   "no_intentado" — no había nada para mandar, o enviar_email_flag es
    #                     False (--sin-email, debug local): supresión
    #                     deliberada, no una falla — se resuelve
    #                     notificacion_pendiente=False pero SIN contar
    #                     "notificaciones" (pedido explícito del usuario:
    #                     el contador debe reflejar correos efectivamente
    #                     enviados, no simplemente intentados/generados).
    if hay_contenido_para_mail and enviar_email_flag:
        resultado_envio = "enviado" if enviar_email(
            nuevas_para_mail,
            modificadas,
            omitidas_por_techo + omitidas_por_antiguedad,
            novedades_seguimiento,
        ) else "fallo"
    elif hay_contenido_para_mail and not enviar_email_flag:
        resultado_envio = "no_intentado"
        print("  --sin-email: no se intenta enviar (debug local) — no se cuenta como notificación enviada.")
    else:
        resultado_envio = "no_intentado"
        print("  Sin novedades para el email del día.")

    # Reconciliación: "notificaciones" y "notificacion_pendiente" solo se
    # confirman acá, y solo para lo que de verdad pasó por esta decisión de
    # envío (nuevas_para_mail + modificadas — lo que quedó afuera por
    # antigüedad/techo nunca llegó a marcarse "notificacion_pendiente",
    # ver más arriba, así que el loop de abajo no les hace nada).
    for _lic_notificada in nuevas_para_mail + modificadas:
        _entrada = vistos.get(_lic_notificada["id"])
        if not _entrada or not _entrada.get("notificacion_pendiente"):
            continue
        if resultado_envio == "enviado":
            _entrada["notificaciones"] = _entrada.get("notificaciones", 0) + 1
            _entrada["notificacion_pendiente"] = False
        elif resultado_envio == "no_intentado":
            # Corrección del usuario (segunda ronda, punto 2): si este ítem
            # YA venía pendiente de una corrida anterior por una falla real
            # de SMTP (pendiente_heredado), una corrida de --sin-email NO
            # debe cancelar esa notificación — sigue genuinamente pendiente
            # de un envío real. Solo se resuelve sin contar cuando el
            # pendiente es nuevo de ESTA corrida (nunca hubo un intento real
            # de enviarlo, ni en esta corrida ni en ninguna anterior).
            if not pendiente_heredado.get(_lic_notificada["id"], False):
                _entrada["notificacion_pendiente"] = False
        # resultado_envio == "fallo": se deja notificacion_pendiente=True
        # sin tocar "notificaciones" — se reintenta la próxima corrida.
    if resultado_envio == "fallo":
        print(
            "  ⚠️ El envío de email falló — las notificaciones de esta corrida quedan "
            "pendientes (notificacion_pendiente=True en vistos) y se reintentan en la "
            "próxima corrida, no se pierden."
        )

    # 2026-10-09: se stampea SOLO acá, al llegar al final de la corrida sin
    # excepciones — ver recuperando_de_caida arriba. Una corrida que se cae
    # o se cancela a mitad de camino (ya sea por el checkpoint periódico de
    # más arriba o por una excepción no capturada) NO actualiza este valor,
    # así que la próxima corrida exitosa va a ver el gap real y va a tratar
    # ese período como una recuperación de caída.
    #
    # Hallazgo 9: este stamp y guardar_vistos() se relocalizaron acá,
    # DESPUÉS de intentar el envío de email y de la reconciliación de
    # arriba — antes estaban ANTES de enviar_email(), así que
    # "notificaciones" y el resto del estado de "vistos" quedaban
    # persistidos aunque el envío real fallara.
    vistos["_meta"] = {"ultima_corrida_exitosa": datetime.now().isoformat()}
    guardar_vistos(vistos)


def auditar() -> None:
    """Modo de solo lectura para verificar CON EVIDENCIA que cada
    licitación marcada relevante realmente menciona un producto de
    Metropolitana — no confiar solo en el score.

    A diferencia de main(), no toca data/licitaciones_vistas.json (evalúa
    TODAS las licitaciones del feed, no solo las nuevas) ni envía email:
    solo imprime, para cada una marcada relevante, el término que la
    disparó y el fragmento real de texto donde aparece — para que una
    persona pueda confirmar de un vistazo si es un producto real o un
    falso positivo del filtro amplio (ver knowledge/keywords.yaml).

    Uso: python monitor.py --auditoria
    """
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] Auditoría de relevancia (solo lectura, no modifica estado ni envía email)...")

    licitaciones = obtener_todas_las_fuentes()
    print(f"  Total obtenidas: {len(licitaciones)}")

    relevantes = 0
    for lic in licitaciones:
        relevante, kw, fuente, texto_pliego, _estado_lectura, _detalle_lectura_incompleta = es_relevante(lic)
        if not relevante:
            continue
        relevantes += 1

        lic.pop("_pliego_leido", None)
        if not texto_pliego:
            # Matcheó por título/descripción: igual leemos el pliego para
            # poder mostrar los fragmentos de producto, si los hay.
            texto_pliego = _leer_pliego(lic).texto_completo

        print(f"\n=== {lic['titulo']} ===")
        print(f"  Coincidencia inicial: {kw!r} (fuente: {fuente})")

        productos = analyzer.identificar_productos(texto_pliego) if texto_pliego else []
        if not productos:
            if fuente == FUENTE_CODIGO_ARTICULO:
                # No hace falta texto del pliego para confiar en este match:
                # el código de artículo del ítem pedido coincide EXACTO con
                # uno que Metropolitana ya facturó (ver kw, con los nombres
                # de producto del historial).
                print("  ✓ Match por código de artículo — no requiere confirmación por texto del pliego.")
                continue
            print("  ⚠️  Sin productos identificables en el texto del pliego (matcheó por título/descripción "
                  "o el pliego no se pudo leer) — VERIFICAR MANUALMENTE antes de confiar en este match.")
            continue

        for p in productos[:10]:
            etiqueta = settings.etiqueta_categoria(p.categoria)
            print(f"  ✓ [{etiqueta}] \"{p.termino_encontrado}\" — ...{p.fragmento}...")
        if len(productos) > 10:
            print(f"  ... y {len(productos) - 10} coincidencia(s) más de producto.")

    print(f"\n  Total evaluadas: {len(licitaciones)} · Marcadas relevantes: {relevantes}")


def enviar_email_de_prueba() -> None:
    """Manda un mail de prueba sin depender de encontrar una licitación
    real — para verificar GMAIL_USER/GMAIL_APP_PASSWORD/EMAIL_DESTINO
    (`python monitor.py --test-email`).
    """
    lic_prueba = {
        "titulo": "[PRUEBA] Verificación de configuración de email",
        "descripcion": "Este mail no corresponde a una licitación real. Se generó manualmente para confirmar que GMAIL_USER/GMAIL_APP_PASSWORD/EMAIL_DESTINO están bien configurados, y que el link va al PDF del pliego (no al JSON crudo).",
        "fecha": datetime.now().strftime("%Y-%m-%d"),
        "url": "https://www.comprasestatales.gub.uy",
        "keyword": "(prueba manual, no es una coincidencia real)",
        "fuente": "prueba",
        "documentos": ["https://www.comprasestatales.gub.uy/Pliegos/pedido_1354522.pdf"],
        "que_es": "Esto es un mail de prueba — no corresponde a una licitación real.",
        "organismo": "Organismo de prueba",
        "categorias": ["Prueba"],
    }
    enviar_email([lic_prueba], [])


def _fecha_lic_a_iso(fecha_cruda: str) -> str | None:
    """lic['fecha'] sale de obtener_licitaciones() ya normalizada a
    'YYYY-MM-DD' cuando el feed OCDS responde (rel['date'][:10]), pero si
    se cayó al fallback RSS es un pubDate RFC822 crudo (ej. 'Wed, 13 Aug
    2026 10:00:00 GMT') que nunca se normalizó en obtener_licitaciones()
    porque esa función solo lo usa para mostrarlo tal cual en el email.
    Acá sí hace falta compararlo contra un rango/fecha de hoy, así que se
    intentan ambos formatos en vez de asumir uno. Usado tanto por
    --test-rango-fechas como por main() (ver _es_publicacion_reciente(),
    filtro de qué entra al email del día).
    """
    if not fecha_cruda:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", fecha_cruda):
        return fecha_cruda[:10]
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(fecha_cruda).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _es_backlog_viejo(lic: dict) -> bool:
    """True si lic['fecha'] cae fuera de la ventana de
    DIAS_MAX_BACKLOG_SIN_ANALIZAR (ver arriba) — se usa para saltear SIN
    analizar (sin descargar pliego, sin llamar al analyzer) cualquier
    llamado que no sea reciente, por pedido explícito del usuario de no
    revisar el histórico. Fail-open si no se puede parsear la fecha: NO
    se saltea, se prefiere analizar de más a arriesgarse a perder un
    llamado real por un pubDate raro.
    """
    fecha_iso = _fecha_lic_a_iso(lic.get("fecha", ""))
    if not fecha_iso:
        return False
    try:
        fecha_pub = datetime.strptime(fecha_iso, "%Y-%m-%d")
    except ValueError:
        return False
    return (datetime.now() - fecha_pub).days > DIAS_MAX_BACKLOG_SIN_ANALIZAR


def _es_publicacion_reciente(lic: dict, max_dias: int = DIAS_MAX_PARA_ALERTA_POR_MAIL) -> bool:
    """True si lic['fecha'] cae dentro de los últimos `max_dias` días (o si
    no se pudo parsear la fecha — fail-open: mejor una alerta de más que
    perder silenciosamente un llamado nuevo real por un pubDate raro).

    Usado en main() para decidir qué llamados relevantes entran al email
    del día — ver MAX_ALERTAS_POR_EMAIL y DIAS_MAX_PARA_ALERTA_POR_MAIL
    arriba. El catálogo del visor (catalogo.registrar_llamado()) NO pasa
    por este filtro: se sigue registrando todo lo relevante, esto solo
    decide qué es urgente para el email.
    """
    fecha_iso = _fecha_lic_a_iso(lic.get("fecha", ""))
    if not fecha_iso:
        return True
    try:
        fecha_pub = datetime.strptime(fecha_iso, "%Y-%m-%d")
    except ValueError:
        return True
    return (datetime.now() - fecha_pub).days <= max_dias


def enviar_email_de_prueba_rango_fechas(desde: str, hasta: str) -> None:
    """Corre el pipeline real (fetch a ARCE + filtro de relevancia +
    lectura de pliego + análisis) pero restringido a licitaciones cuya
    fecha de publicación cae en [desde, hasta] (inclusive, 'YYYY-MM-DD'),
    y manda el resultado por email — para revisar con datos reales cómo
    se ve el mail (incluye "Ya adjudicaste antes" / "Cierra en N días")
    sin esperar a que aparezca un llamado nuevo hoy.

    A diferencia de main(): es de solo lectura. No toca
    data/licitaciones_vistas.json ni docs/data/llamados.json/docs/informes
    — así no interfiere con el estado real ("ya visto") que usa el cron
    de producción, y no hace falta limpiarlo después de probar.

    Uso: python monitor.py --test-rango-fechas 2026-08-13:2026-08-14
    """
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] Test con licitaciones publicadas entre {desde} y {hasta} (solo lectura, no modifica estado ni el catálogo del visor)...")

    licitaciones = obtener_todas_las_fuentes()
    print(f"  Total obtenidas: {len(licitaciones)}")

    en_rango = [lic for lic in licitaciones if (_fecha_lic_a_iso(lic.get("fecha", "")) or "") and desde <= _fecha_lic_a_iso(lic["fecha"]) <= hasta]
    print(f"  Publicadas entre {desde} y {hasta}: {len(en_rango)}")

    nuevas: list[dict] = []
    for lic in en_rango:
        relevante, kw, fuente, texto_pliego, _estado_lectura, _detalle_lectura_incompleta = es_relevante(lic)
        if not relevante:
            continue
        lic["keyword"] = kw
        lic["fuente"] = fuente

        pliego_cacheado = lic.pop("_pliego_leido", None)
        if pliego_cacheado is not None:
            errores = [d.nombre for d in pliego_cacheado.documentos_con_error]
        elif not texto_pliego:
            pliego = _leer_pliego(lic)
            texto_pliego = pliego.texto_completo
            errores = [d.nombre for d in pliego.documentos_con_error]
        else:
            errores = []

        texto_para_informe = texto_pliego or (lic["titulo"] + "\n" + lic["descripcion"])
        informe = report_mod.analizar_licitacion(
            lic["titulo"], lic.get("url_ficha") or lic["url"], texto_para_informe, errores,
            codigos_articulo=lic.get("codigos_articulo"),
            items_pliego=lic.get("items_pliego"),
        )
        print(f"  Relevante: {lic['titulo'][:70]!r} — {informe.clasificacion.simbolo} score {informe.clasificacion.puntaje}")

        _enriquecer_lic_con_informe(lic, informe)

        # 2026-10-08: ya no se omite por score mínimo — ver el comentario
        # largo en main(), misma fecha. Este test debe reflejar lo que
        # realmente manda producción.
        nuevas.append(lic)

    print(f"  Relevantes que entrarían al email: {len(nuevas)}")
    if not nuevas:
        print("  Ninguna licitación relevante en ese rango de fechas — no se manda email (para no mandar uno vacío).")
        return
    enviar_email(nuevas, [])


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sin-email", action="store_true", help="No enviar email (para debug local)")
    ap.add_argument("--test-email", action="store_true", help="Mandar un email de prueba y salir, sin correr el monitoreo")
    ap.add_argument(
        "--auditoria", action="store_true",
        help="Solo lectura: evalúa todo el feed actual y muestra el término + fragmento que dispara "
        "cada match, sin tocar data/licitaciones_vistas.json ni enviar email (ver monitor.auditar()).",
    )
    ap.add_argument(
        "--test-rango-fechas", metavar="DESDE:HASTA",
        help="Solo lectura: manda un email con las licitaciones relevantes publicadas entre DESDE y HASTA "
        "(inclusive, formato YYYY-MM-DD:YYYY-MM-DD), sin tocar data/licitaciones_vistas.json ni el catálogo "
        "del visor (ver monitor.enviar_email_de_prueba_rango_fechas()). Ej.: --test-rango-fechas 2026-08-13:2026-08-14",
    )
    args = ap.parse_args()
    if args.test_email:
        enviar_email_de_prueba()
    elif args.auditoria:
        auditar()
    elif args.test_rango_fechas:
        try:
            desde, hasta = args.test_rango_fechas.split(":", 1)
        except ValueError:
            ap.error("--test-rango-fechas espera el formato YYYY-MM-DD:YYYY-MM-DD, ej. 2026-08-13:2026-08-14")
        else:
            enviar_email_de_prueba_rango_fechas(desde, hasta)
    else:
        try:
            main(enviar_email_flag=not args.sin_email)
        except Exception as e:  # noqa: BLE001
            # 2026-10-13: pedido explícito del usuario — que le avisen si el
            # sistema falla, aunque sea que esté caído por horas. Esto NO
            # reemplaza que la corrida siga fallando a los ojos de GitHub
            # Actions (se vuelve a lanzar la excepción abajo): solo asegura
            # que el aviso llegue por mail también, sin depender de que
            # alguien mire la pestaña Actions del repo.
            _enviar_alerta_operativa(
                "🔴 Monitor de licitaciones: la corrida falló",
                "La corrida de monitor.py terminó con un error y no se completó:\n\n"
                f"{type(e).__name__}: {e}\n\n"
                "No se actualizó licitaciones_vistas.json con esta corrida — la próxima corrida "
                "exitosa va a detectar el gap de tiempo y recuperar el backlog acumulado "
                "automáticamente (ver HORAS_GAP_PARA_RECUPERACION_DE_CAIDA)."
            )
            raise
