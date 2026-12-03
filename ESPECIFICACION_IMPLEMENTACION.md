# Especificación de implementación — correcciones monitor.py / parser.py

Estado: **Etapa 1 implementada, con tests en verde (295 passed) y APROBADA por el usuario tras la octava ronda — autorizada la subida al repo.** Código y tests ya aplicados localmente sobre el clon de trabajo; esta sesión no tiene acceso directo de push, así que la subida real al repo queda a cargo del usuario a partir del diff entregado. Esta especificación incorpora las 8 observaciones del usuario sobre la segunda revisión técnica, más verificación contra datos reales de ARCE (hecha hoy, no asumida) para el punto de aclaraciones, más una tercera ronda de correcciones del usuario sobre el diff ya entregado de la Etapa 1 (4 problemas puntuales + semántica de reintentos + primera revisión de `server.sendmail()`), más una cuarta ronda que corrigió el tratamiento del rechazo parcial de `server.sendmail()`, más una quinta ronda que corrigió una ventana de pérdida de notificación entre la activación de `notificacion_pendiente` y el guardado final (y corrigió la redacción de una conclusión sobreafirmada en `parser.py`), más una sexta ronda que resolvió explícitamente tres comportamientos de `notificacion_pendiente` (prioridad sobre los filtros de antigüedad/techo, cancelación explícita si la reevaluación confirma no-relevancia, y resolución sin ciclo infinito si la lectura sigue incompleta), más una séptima ronda con dos casos límite (el guardado intermedio no debe activar pendientes nuevos en `--sin-email`, y el agotamiento de reintentos para un pendiente debe calcularse con el contador resultante del intento actual, no con el previo), más una octava y última ronda que corrigió la rama `modificadas`, que seguía activando `notificacion_pendiente` sin mirar `enviar_email_flag` (ver sección "Octava ronda" más abajo) — con esto el usuario dio por aprobada la Etapa 1.

Implementación por etapas, en este orden (ya acordado): **Etapa 1** (Hallazgo 3 + 7 + 8 + 9) → **Etapa 2** (Hallazgos 4 + 5 + 6) → **Etapa 3** (Hallazgo 1) → **Etapa 4** (Hallazgo 2).

---

## Precisiones del usuario antes de arrancar Etapa 1 (2026-12-01, segunda ronda)

El usuario aprobó la arquitectura completa y el uso de `tender.id` (en vez de parsear el GUID), y pidió incorporar 3 precisiones antes de empezar a implementar:

**1. OCR en Etapa 1 — no esperar a la Etapa 3.** El diseño original de `estado_lectura` (Hallazgo 3 más abajo) dependía, en su redacción inicial, de la estructura `DocumentoExtraido.paginas`/`EstadoPagina` que recién se construye en la Etapa 3 (Hallazgo 1). El usuario pidió explícitamente que un fallo de OCR pueda marcar la lectura como incompleta **ya en la Etapa 1**, sin esperar ese rediseño por página.

Solución adoptada (mínima, de bajo riesgo, sin estructuras nuevas): en `parser.py::_extraer_pdf()`, el fallback de OCR dejó de degradarse en silencio a texto vacío cuando no devuelve ningún texto reconocible — ahora **relanza una excepción** (`RuntimeError`). Esa excepción sube un nivel y la captura el `except Exception` genérico, ya existente, de `extraer_archivo_local()`, que la convierte en un `DocumentoExtraido(error=str(e))` normal — exactamente la misma vía por la que hoy se reportan errores de descarga o de extensión no soportada. `PliegoExtraido.documentos_con_error` (también ya existente) la recoge sin ningún cambio de estructura. El helper nuevo `_estado_lectura(pliego)` (ver Hallazgo 3) consume directamente `documentos_con_error` — así que un fallo de OCR hoy mismo (Etapa 1) deja `estado_lectura="incompleta"`, cumpliendo el pedido del usuario sin necesitar `EstadoPagina` todavía. La Etapa 3 (Hallazgo 1) sigue planeada tal cual estaba: cuando se implemente, pasa a dar granularidad por página (qué página específica falló) en vez de "al menos un documento falló" — un refinamiento, no un prerrequisito.

**2. Aclaraciones en Etapa 2 — no marcar `release_id` como procesado antes de incorporarlo con éxito.** Se agrega una condición explícita al paso 5 del flujo de aclaraciones (sección Hallazgo 4+5+6 más abajo): el `release_id` se agrega a `releases_amendment_vistos` **solo después de** que la descarga de su(s) documento(s) nuevo(s) y el merge al `lic` original terminaron sin error. Si la descarga de un documento del release falla (red, formato no soportado, OCR, lo que sea), ese `release_id` **no** se marca como visto — queda pendiente, y la próxima corrida lo vuelve a intentar (mismo mecanismo de "no hay tope de reintentos para esto" que ya existe para los 3 reintentos de red del feed principal — acá no hace falta un tope adicional porque, a diferencia de la lectura de pliego que sí tiene `MAX_REINTENTOS_LECTURA_INCOMPLETA`, un release de aclaración sigue existiendo indefinidamente en el feed, así que seguir reintentándolo en cada corrida hasta que funcione no tiene costo de "¿cuándo dejo de insistir?" — el feed no cambia de contenido bajo el pie, solo puede fallar por una falla de red transitoria).

**3. Notificaciones — el contador y el estado deben reflejar correos efectivamente enviados.** Se agrega el **Hallazgo 9** (nueva sección, Etapa 1, ver más abajo): hoy `vistos[id]["notificaciones"]` se incrementa y `guardar_vistos()` persiste ese incremento **antes** de que `enviar_email()` se intente siquiera — y `enviar_email()` no le informa a su llamador si el envío realmente tuvo éxito (hoy no tiene ningún `return` explícito, siempre es `None` implícito, incluso cuando el SMTP falla con una excepción no capturada por sus dos `except` internos). Si Gmail está caído o rechaza el envío con algo no cubierto por esos dos `except`, la notificación se pierde para siempre: `vistos` ya quedó persistido como "notificado", así que ninguna corrida futura la va a reintentar. El Hallazgo 9 corrige el orden: `notificaciones` solo se incrementa, y `guardar_vistos()` solo persiste el run, **después** de confirmar (vía un valor de retorno nuevo de `enviar_email()`) que el correo efectivamente se envió — o de confirmar explícitamente que no se intentó enviar por una razón legítima (filtro de antigüedad/techo, o `--sin-email`), que es distinto de "se intentó y falló".

---

## Correcciones del usuario sobre el primer diff entregado (2026-12-01, tercera ronda)

El usuario revisó el diff completo de la Etapa 1 ya implementada y encontró 4 problemas concretos, más una pregunta sobre la semántica de `MAX_REINTENTOS_LECTURA_INCOMPLETA`. Los 4 problemas ya están corregidos en el código; esta sección documenta el diseño corregido (las secciones de Hallazgo 3/9 más abajo se actualizaron en el mismo sentido).

**Problema 1 — `notificacion_pendiente` se activaba antes de los filtros de antigüedad/techo.** La implementación original marcaba `notificacion_pendiente=True` en el momento de decidir `es_cambio_notificable`, dentro del loop principal — ANTES de que `nuevas_para_mail` aplicara los filtros de antigüedad (`DIAS_MAX_PARA_ALERTA_POR_MAIL`) y techo (`MAX_ALERTAS_POR_EMAIL`). Un ítem que terminaba excluido por cualquiera de los dos quedaba, de todas formas, con `notificacion_pendiente=True` persistido — y como `necesita_reevaluacion` (ver Hallazgo 3) dispara una reevaluación completa mientras ese campo sea `True`, el ítem se reprocesaba en cada corrida futura sin necesidad, indefinidamente. **Corrección**: `notificacion_pendiente` ya NO se toca en el loop principal (solo se preserva el valor anterior, ver `pendiente_heredado` abajo) — se activa en un paso nuevo, después de calcular `nuevas_para_mail` (ya filtrada), iterando solo sobre los ítems que de verdad quedaron seleccionados para el envío. Un ítem excluido por antigüedad o techo nunca pasa por ese paso, así que nunca queda marcado pendiente.

**Problema 2 — `--sin-email` podía cancelar un pendiente heredado de una falla real.** La rama `resultado_envio == "no_intentado"` resolvía `notificacion_pendiente=False` para TODO lo que estuviera en `nuevas_para_mail`/`modificadas`, sin distinguir por qué quedó pendiente: podía ser (a) recién decidido en esta misma corrida (nunca se intentó, nada que perder) o (b) ya venía pendiente de una corrida anterior donde `enviar_email()` real falló (SMTP caído). Si se corre `--sin-email` mientras (b) está en curso, la implementación original cancelaba esa notificación genuinamente pendiente sin haberla enviado nunca. **Corrección**: se agrega `pendiente_heredado: dict[str, bool]`, poblado en el loop principal con el valor de `notificacion_pendiente` que tenía el registro ANTES de esta corrida (tanto en la rama de `es_relevante()` como en la rama de "modificadas"). En la reconciliación, `resultado_envio == "no_intentado"` solo resuelve `notificacion_pendiente=False` si `pendiente_heredado` para ese id es `False` — si ya venía pendiente de antes, se deja intacto (sigue pendiente de un envío real).

**Problema 3 — una relectura incompleta con resultado negativo pisaba el antecedente de "ya notificado".** `vistos[id]["relevante_la_ultima_vez"]` se sobrescribía siempre con el `relevante` de la corrida actual, incluso cuando `estado_lectura=="incompleta"` y el resultado de ESA corrida daba `False` — un resultado no confiable (la parte del documento que no se pudo leer podría ser justo la que mencionaba el producto). Si el llamado ya era relevante y notificado antes, este `False` espurio borraba el antecedente; una relectura posterior exitosa que volviera a confirmar relevancia entonces se veía, incorrectamente, como "pasó de no-relevante a relevante" (`es_cambio_notificable`) y disparaba un email duplicado. **Corrección**: si `estado_lectura=="incompleta"` y `relevante` es `False` en esta corrida, se preserva el `relevante_la_ultima_vez` previo en vez de pisarlo con `False`. Cuando la lectura es confiable (`estado_lectura=="ok"`) o el resultado es positivo, se sigue guardando el valor fresco con normalidad.

**Problema 4 — verificación de que `lic["_pliego_leido"]` efectivamente se asigna.** Confirmado: `_texto_pliego_enriquecido()` (función interna de `es_relevante()`) hace `lic["_pliego_leido"] = pliego` inmediatamente después de `_leer_pliego(lic)`, y cada uno de los 4 puntos de retorno de `es_relevante()` que leen el pliego llama a `_estado_lectura(lic.get("_pliego_leido"))` justo después — la cadena completa (fallo de OCR → `DocumentoExtraido.error` → `PliegoExtraido.documentos_con_error` → `estado_lectura="incompleta"`) ya estaba correctamente conectada en el diff original; lo que faltaba era un test que lo probara de punta a punta en vez de confiar en la lectura del diff. Se agregó (`TestEsRelevanteDevuelveEstadoDeLecturaIncompleta`, 2 tests).

**Pregunta sobre `MAX_REINTENTOS_LECTURA_INCOMPLETA` — semántica corregida.** La implementación original incrementaba `intentos_relectura` ya en la primerísima corrida en la que la lectura quedaba incompleta — es decir, el intento ORIGINAL ya consumía un "reintento" del contador. Con `MAX=3`, esto permitía solo 2 reintentos reales después del intento original (3 intentos en total), no 3 como sugiere el nombre de la constante. **Confirmado que NO era el comportamiento deseado** — se corrigió para que `intentos_relectura` cuente exclusivamente reintentos (corridas en las que YA se venía de `estado_lectura=="incompleta"` en la corrida anterior): el intento original dejó de incrementar el contador. Con `MAX=3`, ahora se permiten exactamente 3 reintentos tras el original (4 intentos en total) antes de dejar de insistir.

Tests nuevos agregados para las 4 correcciones + la pregunta de reintentos (ver `tests/test_monitor.py`, clases `TestEsRelevanteDevuelveEstadoDeLecturaIncompleta` y `TestEtapa1CorreccionesSegundaRonda`): exclusión por antigüedad sin generar pendiente, exclusión por techo sin generar pendiente, secuencia SMTP-fallido → `--sin-email` → corrida normal (el pendiente sobrevive hasta el envío real), relectura incompleta con resultado negativo que preserva el antecedente y no duplica el email, reintento de un aviso de "modificada" que conserva su clasificación real, y la secuencia completa de 5 corridas que confirma la semántica corregida de `MAX_REINTENTOS_LECTURA_INCOMPLETA`.

También se revisó, a pedido del usuario, el valor de retorno de `server.sendmail()`: no solo puede lanzar `SMTPRecipientsRefused`/`SMTPResponseException` — cuando hay más de un destinatario y Gmail acepta a algunos pero rechaza a otros, `sendmail()` no lanza ninguna excepción, devuelve un diccionario `{destinatario_rechazado: (código, error)}` con los que sí fallaron. **Ver la corrección de esto, hecha sobre una observación posterior del usuario, en la sección siguiente.**

---

## Corrección sobre el rechazo parcial de `server.sendmail()` (2026-12-02, cuarta ronda)

El usuario revisó el tratamiento de `server.sendmail()` de la tercera ronda (`enviar_email()` devolviendo `False` ante cualquier dict no vacío) y marcó un problema real: un diccionario de rechazados **no significa que todo el envío falló** — los destinatarios que NO aparecen en ese diccionario sí recibieron el correo. Tratar esto como fallo total haría que la próxima corrida reintente el envío completo y **duplique el correo a quienes ya lo recibieron correctamente**.

**Verificado contra el código fuente de `smtplib` (`inspect.getsource(smtplib.SMTP.sendmail)`)**, no asumido: la función solo llega a su `return senderrs` final (sin excepción) cuando ya pasó esta condición — `if len(senderrs) == len(to_addrs): raise SMTPRecipientsRefused(senderrs)`. Es decir, devuelve un dict (en vez de lanzar) única y exclusivamente cuando el número de rechazados es **menor** al total de destinatarios — por contrato, "alguien sí recibió el correo" ("somebody got our mail", comentario textual del propio código fuente de la librería estándar).

**Corrección aplicada en `enviar_email()`**: ya no se devuelve `False` cuando `rechazados` es un dict no vacío — se loguea con `print(...)` para que quede visible en los logs de la corrida (útil para detectar una dirección mal escrita en `EMAIL_DESTINO`, por ejemplo), y la función sigue devolviendo `True` (el envío se considera exitoso, consistente con que al menos un destinatario sí lo recibió). Esto evita el riesgo de duplicación que señaló el usuario.

**Verificación adicional, siguiendo la segunda alternativa que sugirió el usuario** ("verificar si la configuración permite trabajar con un único destinatario efectivo"): confirmado que, con la configuración actual, este escenario es **estructuralmente inalcanzable**. `config/settings.py::email_destino()` devuelve `os.environ.get("EMAIL_DESTINO") or gmail_user()` — un único string, sin ningún `.split(",")` ni lógica de lista en ningún punto del código. `server.sendmail(gmail_user, dest, msg.as_string())` recibe ese string tal cual; `smtplib` internamente hace `if isinstance(to_addrs, str): to_addrs = [to_addrs]` — lo envuelve en una lista de **un solo elemento**. Con un único destinatario, "ese uno fue rechazado" y "todos fueron rechazados" son la misma condición matemática (`len(senderrs) == len(to_addrs)` con `len(to_addrs) == 1`), así que siempre dispara `SMTPRecipientsRefused` (ya capturado por el `except` existente, que sí devuelve `False` correctamente — ahí no hay riesgo de duplicación porque nadie recibió nada) y nunca llega a devolver un dict parcial no vacío.

Conclusión: el bloque de manejo de rechazo parcial queda en el código como red de seguridad documentada y con un test que la ejercita directamente (mockeando `server.sendmail.return_value` con un dict no vacío), por si en el futuro `EMAIL_DESTINO` pasa a soportar una lista real de múltiples direcciones — pero no se activa con la configuración de hoy. No fue necesario ningún cambio de diseño adicional (como trackear aceptados/rechazados por separado o reintentar solo los rechazados) porque, al no poder ocurrir nunca en la práctica con un solo destinatario, agregar esa complejidad ahora sería prematuro — se deja anotado acá para si el día de mañana se agrega soporte real a múltiples destinatarios.

**Tests** (`tests/test_monitor.py`, clase `TestEnviarEmailDevuelveSiRealmenteSeEnvio`): `test_rechazo_parcial_de_destinatarios_no_se_trata_como_fallo_total` (mockea `server.sendmail.return_value` con un dict no vacío, confirma que `enviar_email()` sigue devolviendo `True`) y `test_dest_se_pasa_como_string_unico_no_como_lista` (confirma, inspeccionando `server.sendmail.call_args`, que `dest` llega como `str`, no como lista — documentando por qué el caso anterior es hoy inalcanzable en producción).

Suite completa tras esta corrección: **286 passed, 0 failed, 0 skipped** (284 + 2 nuevos).

---

## Quinta ronda (2026-12-02): ventana de pérdida entre activar el pendiente y el guardado final + corrección de redacción en parser.py

El usuario aprobó la corrección del rechazo parcial de `server.sendmail()` (ronda anterior) y encontró un último problema antes de aprobar la subida, más un ajuste de redacción en `parser.py`.

### Problema: `notificacion_pendiente=True` podía perderse si el proceso se interrumpía antes del guardado final

El diseño de la cuarta ronda ya activaba `notificacion_pendiente=True` recién después de los filtros de antigüedad/techo (ver Hallazgo 9, paso 2 del Diseño), pero ese cambio solo quedaba **en memoria** hasta `guardar_vistos()` — y ese guardado recién corría al final de `main()`, **después** de intentar `enviar_email()` y de la reconciliación posterior.

El checkpoint periódico intra-corrida (`CHECKPOINT_CADA_N_ITEMS`, ver más abajo) no cubre esta ventana: corre únicamente DENTRO del loop principal de procesamiento (uno de cada N ítems mientras se evalúan), y ese loop ya terminó por completo para cuando se activa `notificacion_pendiente` (que ocurre después, sobre `nuevas_para_mail` ya filtrada). Es decir, entre "se activó el pendiente" y "se guarda al final", no hay ningún punto que vuelva a persistir `vistos`.

**Escenario real que esto dejaba roto**: una licitación nueva y relevante se procesa en el loop (su `hash`, `relevante_la_ultima_vez=True`, etc. ya quedan persistidos en disco por el checkpoint del loop, si tocó caer en uno, o terminan en memoria esperando el guardado final si no). Se filtra y queda seleccionada en `nuevas_para_mail`, así que se activa `notificacion_pendiente=True` — pero solo en memoria. Si el proceso se interrumpe en cualquier punto entre acá y el guardado final (timeout del workflow durante el envío de un email con muchos adjuntos, un `SIGKILL`, lo que sea), lo que queda en disco es: `hash` ya actualizado, `relevante_la_ultima_vez=True`, pero `notificacion_pendiente=False` (el valor heredado de antes de activarlo). La próxima corrida ve el mismo hash, no encuentra ningún pendiente, y **nunca vuelve a intentar enviar esa notificación** — se pierde en silencio, sin ningún rastro en disco de que faltaba enviarla. A diferencia del caso ya cubierto (SMTP falla DESPUÉS de intentar `enviar_email()`, donde si se llega a la reconciliación el pendiente sí queda persistido), acá el problema es que ni siquiera se llega a intentar: el proceso muere antes.

### Corrección aplicada

Se agrega un `guardar_vistos(vistos)` adicional, inmediatamente después del loop que activa `notificacion_pendiente=True` sobre `nuevas_para_mail` (ya filtrada) y **antes** de la llamada a `enviar_email()`:

```python
for lic in nuevas_para_mail:
    entrada = vistos.get(lic["id"])
    if entrada is not None:
        entrada["notificacion_pendiente"] = True

guardar_vistos(vistos)  # NUEVO: persiste el pendiente ANTES de intentar el envío

# ... recién acá se intenta enviar_email() ...
```

Puntos de diseño explícitos:
- **No se toca el stamp `_meta.ultima_corrida_exitosa` en este guardado intermedio** — ese stamp sigue escribiéndose únicamente en el guardado final, después de confirmar el envío y la reconciliación. Así, una corrida interrumpida en cualquier punto posterior a este guardado intermedio (durante el envío, durante la reconciliación, o entre la reconciliación y el guardado final) sigue detectándose correctamente como una caída real en la próxima corrida (ver el mecanismo ya existente de "recuperando de caída", basado en el gap entre `ahora` y `_meta.ultima_corrida_exitosa`).
- **`notificaciones` sigue sin incrementarse en este punto** — eso sigue diferido hasta la reconciliación posterior a `enviar_email()`, sin cambios respecto al diseño de la tercera ronda. Este guardado intermedio solo adelanta la persistencia de `notificacion_pendiente=True`, no toca `notificaciones`.
- **El guardado final de cierre (tras la reconciliación) se mantiene exactamente igual que antes** — sigue siendo el único lugar que confirma `notificaciones`/resuelve `notificacion_pendiente=False` y estampa `_meta.ultima_corrida_exitosa`.
- Si el proceso se interrumpe DESPUÉS de este guardado intermedio pero ANTES de intentar `enviar_email()` (o durante el envío, o durante la reconciliación, o antes del guardado final), el disco ya tiene `notificacion_pendiente=True` para los ítems seleccionados — la próxima corrida los detecta vía `necesita_reevaluacion`/`pendiente_heredado` (mismo mecanismo ya existente para un envío que falló) y reintenta el envío. Ya no hay ninguna ventana en la que la notificación se pierda sin dejar rastro.

**Tests** (`tests/test_monitor.py`, clase nueva `TestEtapa1PersistenciaDePendientesAntesDelEnvio`): `test_pendiente_queda_persistido_antes_de_llamar_a_enviar_email` — mockea `guardar_vistos()` y `enviar_email()` con `side_effect`s que registran el orden de llamadas y, en cada guardado, una copia del valor de `notificacion_pendiente` para la licitación procesada; confirma que `guardar_vistos()` se llama antes que `enviar_email()`, y que en ESE primer guardado (anterior al intento de envío) `notificacion_pendiente` ya es `True`.

**Efecto colateral esperado, ya ajustado**: el test preexistente `test_checkpoint_guarda_vistos_periodicamente_no_solo_al_final` (clase `TestMainFiltraEmailPorFechaYTecho`) esperaba `mock_guardar_vistos.call_count == 3` (2 checkpoints intermedios del loop + 1 guardado final) en un escenario con `2*CHECKPOINT_CADA_N_ITEMS + 1` ítems, todos relevantes y dentro de la ventana de antigüedad. Con el guardado nuevo, ahora son 4 (2 checkpoints + 1 guardado de pendientes antes del envío + 1 guardado final) — se actualizó la aserción y el comentario, no es una regresión.

### Corrección de redacción en `parser.py` (sin cambio de comportamiento ni de alcance)

El usuario marcó que el comentario en `_extraer_pdf()` (rama "sin texto extraíble y sin imagen incrustada detectada") afirmaba una conclusión más fuerte de la que el código realmente puede garantizar: decía textualmente "es un PDF genuinamente en blanco/vacío... Esto SÍ es una conclusión confirmada, no un error." Eso no es correcto — `_tiene_imagenes_incrustadas()` es una señal heurística basada en `reader.pages[i].images` de `pypdf`, que puede dar un falso negativo (no detectar una imagen que sí está presente): encodings de imagen poco comunes, imágenes inline (operadores `BI`/`ID`/`EI`), imágenes anidadas dentro de un Form XObject, o contenido escaneado guardado como gráficos vectoriales en vez de una imagen rasterizada, por ejemplo.

**Corrección**: se reescribió el comentario para dejar de afirmar certeza — ahora documenta explícitamente que esto es una señal heurística que puede fallar, y que el caso queda registrado como limitación conocida, pendiente de resolución en la **Etapa 3** (Hallazgo 1), cuyo diseño ya contempla un estado por página distinto para exactamente este caso (`"sin_texto_sin_imagen_detectada"`, separado de `"ocr_ok"`/`"ocr_fallido"`/`"ocr_pendiente"` — ver "Estructuras de datos nuevas/modificadas" más abajo), que permitirá tratarlo con su propio nivel de confianza en vez de asumirlo como lectura completa. **No se amplía el alcance de la Etapa 1 para resolverlo ahora** — el comportamiento (no intentar OCR, devolver texto vacío como lectura "ok") queda exactamente igual que antes; es un cambio de redacción/documentación únicamente, confirmado sin impacto en ningún test (suite completa sigue en verde).

Suite completa tras esta quinta ronda: **287 passed, 0 failed, 0 skipped** (286 + 1 nuevo).

---

## Sexta ronda (2026-12-02): resolución explícita de `notificacion_pendiente` en tres escenarios

El usuario pidió resolver explícitamente tres comportamientos de `notificacion_pendiente` que, hasta esta ronda, quedaban implícitos o directamente sin resolver.

### Punto 1 — prioridad sobre los filtros de antigüedad/techo

**Problema**: un ítem con `notificacion_pendiente=True` heredado de una corrida anterior (SMTP falló, o la corrida se interrumpió después del guardado intermedio de la quinta ronda pero antes de confirmar el envío) vuelve a pasar por `es_relevante()` y, si sigue siendo relevante, reingresa a `nuevas`. Pero de ahí en más seguía los mismos dos filtros que cualquier detección nueva: antigüedad (`DIAS_MAX_PARA_ALERTA_POR_MAIL`) y techo (`MAX_ALERTAS_POR_EMAIL`). Con el paso de los días, su `fecha` de publicación original se vuelve "vieja" para el filtro de antigüedad; o, en una corrida puntual con muchas detecciones nuevas de mayor score, el techo lo puede dejar afuera. En cualquiera de los dos casos, una notificación ya confirmada y seleccionada podía quedar postergada indefinidamente sin ninguna falla de SMTP de por medio — el propio pipeline la autopostergaba.

**Corrección**: en `main()`, justo antes de aplicar los dos filtros, `nuevas` se separa en dos grupos usando `pendiente_heredado` (ya existente, ver quinta ronda): `nuevas_pendientes_de_antes` (lo que ya tenía `notificacion_pendiente=True` ANTES de esta corrida) y `nuevas_recien_detectadas` (todo lo demás). Los dos filtros de antigüedad/techo se aplican únicamente a `nuevas_recien_detectadas` — sin cambios respecto a antes. `nuevas_pendientes_de_antes` se antepone sin filtrar: `nuevas_para_mail = nuevas_pendientes_de_antes + nuevas_para_mail_filtradas`. Esto puede hacer que una corrida puntual mande por encima del techo nominal de `MAX_ALERTAS_POR_EMAIL` — es intencional: el techo protege contra una avalancha de detecciones nuevas en un solo día, no contra un pendiente real que ya estaba confirmado.

### Punto 2 — cancelación explícita si la reevaluación confirma no-relevancia

**Problema**: hasta esta ronda, el valor de `notificacion_pendiente` a persistir se calculaba siempre como `pendiente_heredado[id]` (el valor previo, sin mirar el resultado de esta corrida). Si la reevaluación completa, con lectura CONFIABLE (`estado_lectura=="ok"`), confirmaba que el llamado **ya no** es relevante, igual se volvía a guardar `notificacion_pendiente=True` — y como `relevante=False` corta el flujo antes de llegar a `nuevas`/`modificadas`, ese pendiente nunca llegaba a la reconciliación posterior al envío (que es el único lugar que lo resolvía hasta ahora). Quedaba `True` colgado para siempre, disparando `necesita_reevaluacion` en cada corrida futura sin ningún propósito real (no hay nada que enviar).

**Corrección**: en el bloque que arma `vistos[lic["id"]]`, se agrega una resolución explícita: si había un pendiente previo (`_pendiente_previo`) y el resultado de esta corrida es `relevante=False` con lectura confiable (`not incompleta`), se cancela el pendiente (`notificacion_pendiente_a_guardar = False`) y se loguea con un `print()` — nunca en silencio.

```python
if _pendiente_previo and not relevante:
    if not incompleta:
        print(f"  ℹ️ '{lic['titulo']}': ... se cancela el pendiente, no hay nada que enviar.")
        notificacion_pendiente_a_guardar = False
    elif agota_reintentos:
        ...  # ver punto 3
    # else: sigue incompleta con reintentos disponibles — se preserva (punto 3)
```

### Punto 3 — resolución sin ciclo infinito cuando la lectura sigue incompleta

**Problema**: si la lectura seguía dando `estado_lectura=="incompleta"` corrida tras corrida (ej. un pliego permanentemente roto, un servidor de OCR caído de forma persistente), el `notificacion_pendiente=True` heredado tampoco se resolvía nunca — y a diferencia del mecanismo de reintentos de lectura (`MAX_REINTENTOS_LECTURA_INCOMPLETA`, que sí tiene un tope), la cláusula `previo.get("notificacion_pendiente", False)` de `necesita_reevaluacion` no tiene ningún límite propio: seguía forzando una reevaluación completa en cada corrida futura, para siempre, sin ninguna señal de que algo está atascado.

**Corrección**: se reutiliza el tope YA existente (`agota_reintentos = intentos_previos >= MAX_REINTENTOS_LECTURA_INCOMPLETA`, calculado para el mecanismo de reintentos de lectura) para decidir cuándo dejar de insistir también con el pendiente. Si había un pendiente previo, el resultado de esta corrida sigue siendo `incompleta`, Y además ya se agotaron los reintentos: se cancela el pendiente (`notificacion_pendiente_a_guardar = False`, rompiendo la cláusula de `necesita_reevaluacion` para las corridas futuras) y se emite una **alerta operativa** (`_enviar_alerta_operativa()`, mismo mecanismo ya usado para otros reintentos agotados — ver `_ITEMS_SIN_ENRIQUECER`) para que quede visible y accionable manualmente, en vez de perderse en los logs. El mensaje de la alerta deja explícito que no se va a reintentar solo de nuevo, y que hace falta borrar la entrada en `data/licitaciones_vistas.json` para forzar un nuevo intento automático si corresponde — mismo criterio ya establecido en el proyecto para este tipo de situación.

Si todavía quedan reintentos disponibles (`not agota_reintentos`), no se hace nada distinto: se preserva el pendiente tal cual (`notificacion_pendiente_a_guardar` sigue valiendo `_pendiente_previo`, es decir `True`) y se reintenta en una corrida futura — este caso, acotado por el tope existente, no es el ciclo infinito que preocupaba al usuario.

### Archivos/funciones (sexta ronda)

`monitor.py`: `main()` — la construcción de `nuevas_para_mail` (separación en `nuevas_pendientes_de_antes`/`nuevas_recien_detectadas`, filtros aplicados solo al segundo grupo) y el bloque de escritura de `vistos[lic["id"]]` (resolución explícita de `notificacion_pendiente_a_guardar` en los dos casos nuevos, antes de construir el dict). No se agregó ningún campo nuevo a `vistos[id]` — se reutilizan `notificacion_pendiente`, `estado_lectura` e `intentos_relectura`, ya existentes.

### Tests (sexta ronda)

`tests/test_monitor.py`, clase nueva `TestEtapa1SextaRondaResolucionDePendientes` (3 tests, uno por punto):
- `test_pendiente_previo_tiene_prioridad_sobre_antiguedad_y_techo`: `MAX_ALERTAS_POR_EMAIL` detecciones nuevas llenan el techo exactamente, más un pendiente viejo (fecha fuera de la ventana de antigüedad, score más bajo de todos) — confirma que el pendiente igual se manda, por encima del techo nominal y sin que le aplique el filtro de antigüedad, y que `notificaciones`/`notificacion_pendiente` se resuelven correctamente tras el envío.
- `test_pendiente_se_cancela_explicitamente_si_reevaluacion_confirma_no_relevante`: `es_relevante()` mockeado para devolver `(False, ..., "ok", [])` sobre un ítem con pendiente previo — confirma `notificacion_pendiente=False` en el guardado y que no se intenta ningún envío.
- `test_pendiente_se_cancela_y_alerta_al_agotar_reintentos_de_lectura_incompleta`: `previo` con `estado_lectura="incompleta"` e `intentos_relectura` ya en el tope, `es_relevante()` mockeado para seguir devolviendo incompleta — confirma que se cancela el pendiente, que `intentos_relectura` no sigue subiendo, que `_enviar_alerta_operativa()` se llama exactamente una vez (con el título de la licitación en el asunto), y que no se intenta ningún envío.

Suite completa tras esta sexta ronda: **290 passed, 0 failed, 0 skipped** (287 + 3 nuevos).

---

## Séptima ronda (2026-12-02), última: dos casos límite — tras esta ronda el usuario da por aprobada la Etapa 1

El usuario revisó el diff de la sexta ronda, confirmó que la arquitectura general ya está cerrada, y encontró dos últimos casos límite. Indicó explícitamente que, si estos dos puntos quedan correctamente resueltos y la suite pasa, se da por **aprobada** la Etapa 1 (sin ampliar más el alcance).

### Punto 1 — `--sin-email` y el guardado intermedio

**Problema**: el guardado intermedio de la quinta ronda (`guardar_vistos(vistos)`, justo después de activar `notificacion_pendiente=True` sobre `nuevas_para_mail`) corría SIEMPRE que hubiera contenido para mandar, sin mirar `enviar_email_flag`. Si una corrida `--sin-email` se interrumpía DESPUÉS de ese guardado intermedio pero ANTES de la reconciliación (que recién ahí resuelve `notificacion_pendiente=False` para lo nuevo, en la rama `resultado_envio == "no_intentado"`), el disco quedaba con un pendiente **falso**: nunca hubo intención real de mandarlo en esa corrida, pero una corrida normal futura lo vería pendiente (con prioridad, por el punto 1 de la sexta ronda) y lo mandaría sin que nadie lo haya decidido de verdad.

**Corrección**: se mueve el cálculo de `hay_contenido_para_mail` antes del bloque de activación, y todo el bloque (activación de `notificacion_pendiente=True` sobre `nuevas_para_mail` + el `guardar_vistos()` intermedio) queda condicionado a `enviar_email_flag and hay_contenido_para_mail`:

```python
hay_contenido_para_mail = bool(nuevas_para_mail or modificadas or novedades_seguimiento)

if enviar_email_flag and hay_contenido_para_mail:
    for lic in nuevas_para_mail:
        entrada = vistos.get(lic["id"])
        if entrada is not None:
            entrada["notificacion_pendiente"] = True
    guardar_vistos(vistos)  # guardado intermedio — solo cuando de verdad se va a intentar enviar
```

Los pendientes **heredados** (de una corrida anterior que sí intentó enviar y falló) no dependen de este bloque: ya quedaron en `True` desde el bloque de escritura de `vistos` del loop principal (`notificacion_pendiente_a_guardar`, ver sexta ronda), sin importar `enviar_email_flag` — y se persisten igual con el guardado FINAL de cierre, que no cambió. Es decir: en `--sin-email`, un pendiente heredado sigue sobreviviendo exactamente igual que antes; lo único que cambia es que un pendiente **nuevo** (recién activado en esta misma corrida) ya no se persiste de forma intermedia cuando no hay intención real de enviar.

**Test** (`tests/test_monitor.py`, clase nueva `TestEtapa1SeptimaRondaCasosLimite`): `test_sin_email_no_persiste_pendiente_nuevo_en_el_guardado_intermedio` — corre `main(enviar_email_flag=False)` con un ítem nuevo (sin pendiente previo) y uno heredado, capturando **todas** las instantáneas de `vistos` en cada llamada a `guardar_vistos()` (no solo la última). Confirma que el ítem nuevo NUNCA aparece con `notificacion_pendiente=True` en ninguna de esas instantáneas (simulando una interrupción justo después de cualquiera de los guardados) y que el heredado sigue en `True` hasta el final.

### Punto 2 — off-by-one en los reintentos de un pendiente

**Problema**: `agota_reintentos` (usado para decidir si cancelar un pendiente cuando la lectura sigue incompleta, ver sexta ronda) se calculaba con `intentos_previos` — el contador de ANTES de esta corrida, no el resultante de este mismo intento. Ejemplo concreto del usuario: `intentos_previos=2`, `MAX_REINTENTOS_LECTURA_INCOMPLETA=3`. Si el 3er reintento (de esta corrida) también termina incompleto, el nuevo contador pasa a 3 (justo el tope) — pero como la decisión de cancelar el pendiente usaba el valor VIEJO (`2 >= 3` → `False`), el pendiente se preservaba igual, dejándolo para "la corrida siguiente". Como `notificacion_pendiente=True` por sí solo sigue forzando `necesita_reevaluacion` (clase 2 de esa condición, sin tope propio), la corrida siguiente hacía una lectura adicional — una de más por encima del límite real.

**Corrección (primera parte)**: se calcula el contador resultante de ESTE intento una sola vez, y `agota_reintentos` se deriva de ÉL, no del valor previo:

```python
intentos_actual = (
    0 if not fue_reintento_de_lectura_incompleta
    else min(intentos_previos + 1, MAX_REINTENTOS_LECTURA_INCOMPLETA)
)
agota_reintentos = intentos_actual >= MAX_REINTENTOS_LECTURA_INCOMPLETA
```

`intentos_relectura` en `vistos[id]` pasa a guardarse directamente como `intentos_actual` (antes era un `if`/`else` redundante sobre el mismo cálculo, ahora unificado en una sola fuente de verdad que alimenta tanto el campo persistido como la decisión de cancelar el pendiente). Con esto, si el 3er reintento de esta corrida también sale incompleto, `intentos_actual` pasa a 3 YA en esta corrida, `agota_reintentos` da `True`, y el pendiente se cancela (con la alerta operativa de la sexta ronda) en la MISMA corrida — no en la siguiente.

**Corrección (segunda parte)**: si una entrada YA llega con `intentos_relectura == MAX_REINTENTOS_LECTURA_INCOMPLETA` (agotado desde una corrida anterior — por ejemplo, datos ya persistidos antes de este fix) y `notificacion_pendiente` sigue activo, no tiene sentido pagar otra extracción completa (otra lectura real del pliego, otro `es_relevante()`) solo porque el pendiente siga en `True` — ya se sabe, desde la corrida anterior, que no se puede reconfirmar. Se agrega un chequeo temprano, ANTES de `necesita_reevaluacion` y de la comparación de hash, que resuelve y alerta directamente sin entrar al resto del pipeline:

```python
if previo.get("notificacion_pendiente", False) and (
    previo.get("estado_lectura") == "incompleta"
    and previo.get("intentos_relectura", 0) >= MAX_REINTENTOS_LECTURA_INCOMPLETA
):
    vistos[lic["id"]]["notificacion_pendiente"] = False
    _enviar_alerta_operativa(...)
    continue
```

**Tests** (`tests/test_monitor.py`, misma clase `TestEtapa1SeptimaRondaCasosLimite`):
- `test_tercer_reintento_incompleto_cancela_pendiente_en_la_misma_corrida`: `previo.intentos_relectura=2`, 3er reintento de esta corrida también incompleto — confirma `intentos_relectura` pasa a 3 Y `notificacion_pendiente=False` en la MISMA corrida (`guardar_vistos` se llama una sola vez para esta corrida), con `es_relevante()` sí llamado (todavía quedaba un reintento disponible al entrar) y la alerta operativa disparada.
- `test_limite_ya_agotado_no_dispara_otra_extraccion`: `previo.intentos_relectura == MAX_REINTENTOS_LECTURA_INCOMPLETA` ya de entrada — confirma `es_relevante()` NO se llama, `notificacion_pendiente` se resuelve a `False`, `intentos_relectura` queda sin cambios, y la alerta operativa se dispara igual.

### Archivos/funciones (séptima ronda)

`monitor.py`: `main()` — reordenamiento de `hay_contenido_para_mail` y condición nueva sobre el bloque de activación/guardado intermedio (punto 1); cálculo de `intentos_actual`/`agota_reintentos` unificado (punto 2, primera parte); nuevo chequeo temprano dentro del `if previo is not None:` antes de `necesita_reevaluacion` (punto 2, segunda parte). No se agregó ningún campo nuevo a `vistos[id]`.

Suite completa tras esta séptima ronda: **293 passed, 0 failed, 0 skipped** (290 + 3 nuevos).

---

## Octava ronda (2026-12-02), ajuste final: la rama `modificadas` activaba `notificacion_pendiente` sin mirar `enviar_email_flag`

El usuario aprobó el resto de la Etapa 1 (manejo de reintentos, cancelación de pendientes agotados, prioridad sobre los filtros, persistencia previa al envío) y pidió corregir únicamente la rama `modificadas`, sin ampliar más el alcance: si quedaba resuelta y la suite daba verde, la Etapa 1 queda **aprobada** para subir al repo.

**Problema**: la rama `modificadas` (cambio de hash detectado sobre un llamado ya visto que ya era relevante, en el loop principal de `main()`) seguía activando `vistos[lic["id"]]["notificacion_pendiente"] = True` de forma incondicional, sin mirar `enviar_email_flag` ni si de verdad había intención de enviar — exactamente el mismo riesgo que la séptima ronda (punto 1) ya había cerrado para `nuevas_para_mail`, pero sin cerrarlo acá, porque esa corrección solo tocó el bloque de activación posterior (gateado por `enviar_email_flag`), no la rama `modificadas`, que fija el valor directamente en el loop principal, antes de llegar a ese bloque.

Como el bloque de activación/guardado intermedio de la séptima ronda ya está gateado por `enviar_email_flag`, el guardado dedicado post-loop también se salta para `modificadas` en `--sin-email` — pero eso no alcanza, porque la rama `modificadas` ya había dejado `notificacion_pendiente=True` en memoria ANTES de llegar a ese bloque, directamente en el loop principal. El único punto donde ese valor podía llegar a persistirse en disco durante una corrida `--sin-email`, antes de la reconciliación final (que si corre sin caídas ya lo resuelve bien), es el checkpoint periódico intra-loop (`CHECKPOINT_CADA_N_ITEMS=25`, ver Hallazgo 9 más abajo): si la corrida se interrumpía justo después de ese checkpoint y antes de la reconciliación, el disco quedaba con un pendiente **falso** para la `modificada` — nunca hubo intención real de mandarla esa corrida, pero una corrida normal futura la vería pendiente y la reenviaría.

**Corrección**: la rama `modificadas` deja de forzar `True` — preserva el valor heredado (igual que ya hacía el camino de `nuevas` desde la sexta ronda), y la activación real se difiere al mismo bloque gateado por `enviar_email_flag` de más abajo, que ahora también recorre `modificadas` además de `nuevas_para_mail`:

```python
# Rama "modificadas", dentro del loop principal:
pendiente_heredado[lic["id"]] = previo.get("notificacion_pendiente", False)
vistos[lic["id"]]["notificacion_pendiente"] = pendiente_heredado[lic["id"]]  # ya NO fuerza True acá
continue

# ...

# Bloque de activación gateado (séptima ronda), ahora también sobre modificadas:
if enviar_email_flag and hay_contenido_para_mail:
    for lic in nuevas_para_mail + modificadas:
        entrada = vistos.get(lic["id"])
        if entrada is not None:
            entrada["notificacion_pendiente"] = True
    guardar_vistos(vistos)
```

La reconciliación final (`for _lic_notificada in nuevas_para_mail + modificadas: ...`) ya incluía `modificadas` desde rondas anteriores y no cambió — sigue resolviendo correctamente `notificacion_pendiente` según `resultado_envio`, ahora también para el caso en que la activación de `modificadas` nunca llegó a ocurrir (`--sin-email`).

Nota: en la práctica, un pendiente heredado (`previo.notificacion_pendiente=True`) nunca llega a esta rama — `necesita_reevaluacion` (que mira `previo.notificacion_pendiente` antes que el hash) tiene prioridad y desvía ese caso al camino general de reevaluación (`es_relevante()`), como ya se decidió en la sexta ronda (punto 1, prioridad sobre los filtros). Por eso `pendiente_heredado[lic["id"]]` dentro de la rama `modificadas` en la práctica siempre parte de `False`; se preserva igual por consistencia con el mismo patrón ya usado en el camino de `nuevas`.

**Tests** (`tests/test_monitor.py`, clase nueva `TestEtapa1OctavaRondaRamaModificadas`):
- `test_sin_email_modificada_nueva_no_persiste_pendiente_en_ningun_guardado`: corre `main(enviar_email_flag=False)` con una `modificada` nueva (sin pendiente previo) seguida de 30 ítems de relleno (para forzar que el checkpoint periódico de `CHECKPOINT_CADA_N_ITEMS=25` se dispare al menos una vez dentro de la misma corrida), capturando **todas** las instantáneas de `vistos` en cada llamada a `guardar_vistos()`. Confirma que la `modificada` nunca aparece con `notificacion_pendiente=True` en ninguna instantánea, ni siquiera en el checkpoint intermedio. Se verificó manualmente que este test falla contra el código sin el fix (revirtiendo solo la línea de la rama `modificadas` a `= True`) y pasa con el fix aplicado.
- `test_modificada_se_activa_y_persiste_antes_del_envio_en_corrida_normal`: corre `main(enviar_email_flag=True)` (corrida normal) con una `modificada` nueva, y confirma que `notificacion_pendiente=True` SÍ queda persistido en el guardado intermedio ANTES de llamar a `enviar_email()` (mismo criterio de persistencia previa al envío de la quinta ronda, ahora también cubierto para `modificadas`), y que la reconciliación final confirma el envío (`notificaciones` pasa de 1 a 2, `notificacion_pendiente=False`).

### Archivos/funciones (octava ronda)

`monitor.py`: `main()` — rama `modificadas` (ya no fuerza `notificacion_pendiente=True`, preserva el heredado) y bloque de activación gateado por `enviar_email_flag` (ahora itera `nuevas_para_mail + modificadas` en vez de solo `nuevas_para_mail`). No se agregó ningún campo nuevo a `vistos[id]`, ni se tocó la reconciliación final (ya cubría `modificadas`).

Suite completa tras esta octava ronda: **295 passed, 0 failed, 0 skipped** (293 + 2 nuevos).

**Estado**: el usuario condicionó la aprobación final de la Etapa 1 a que este ajuste quedara resuelto y la suite en verde. Con la corrección aplicada y los 295 tests pasando, la Etapa 1 queda **aprobada** y autorizada para subir al repo (ver nota de entrega al usuario: esta sesión no tiene acceso directo de push, el diff se entrega para que el usuario lo suba manualmente).

---

## Verificación con datos reales (observación 5 del usuario)

Antes de diseñar la parte de aclaraciones, bajé el feed RSS real de hoy (`https://www.comprasestatales.gub.uy/ocds/rss/2026/12`) y releases individuales reales, para no asumir el formato.

**Hallazgo crítico que invalida mi propuesta anterior**: había propuesto extraer el id_compra con una regex sobre el GUID (`aclar_llamado-1391170-1` → `1391170`). Eso funciona por casualidad para `aclar_llamado`, pero es **falso para `ajuste_llamado`/`ajuste_adjudicacion`**: confirmé un release real `ajuste_llamado-51274` cuyo GUID no tiene ninguna relación numérica con su id_compra real (1388252) — "51274" es un contador interno propio de "ajustes", no el id de la compra. Si hubiera implementado la regex sobre el GUID, el sistema habría vinculado la aclaración al llamado EQUIVOCADO para este tipo de release.

**La forma correcta y verificada**: cada release trae el id_compra en dos lugares estructurados y confiables — `releases[0].tender.id` (string, ej. `"1388252"`) y `releases[0].ocid` (ej. `"ocds-yfs5dr-1388252"`, mismo patrón que ya usa el código existente en la rama OCDS principal con `ocid.split('-')[-1]`). Se debe usar **`tender.id`**, no parsear nada del GUID ni del título.

**Categorías reales observadas** (campo `<category>` del RSS / `tag` del JSON):
| category RSS | tag JSON | significa |
|---|---|---|
| `tender` | `tender` | llamado nuevo (ya procesado) |
| `award` | `award` | adjudicación (no se procesa hoy, fuera de alcance de esta ronda) |
| `tenderUpdate` | `tenderUpdate` | **aclaración** (`aclar_llamado-<id>-<n>`) |
| `tenderAmendment` | `tenderAmendment` | **ajuste formal del llamado** (`ajuste_llamado-<contador>`) — plazos, fechas, a veces documentos |
| `awardUpdate` | `awardUpdate` | ajuste de una adjudicación ya hecha — fuera de alcance de esta ronda (afecta seguimiento post-adjudicación, no detección de relevancia) |

**Contenido real de un release `tenderUpdate`** (ejemplo real, ASSE, id_compra 1386001):
```json
"tender": {
  "id": "1386001",
  "hasEnquiries": true,
  "documents": [{"id": "aclar-llamado-14", "documentType": "clarifications",
                 "url": "http://.../aclar_llamado_1386001_14.pdf", ...}],
  "amendments": [{"id": "aclar_llamado-1386001-14", "amendsReleaseID": "aclar_llamado-1386001-12",
                  "releaseID": "aclar_llamado-1386001-14"}]
}
```
Es un release **delta**: no repite título/descripción originales, solo trae el/los documento(s) NUEVO(s) de ese paso puntual. `amendsReleaseID` encadena con el release anterior de la misma secuencia — útil para no tener que reconstruir todo el historial, alcanza con llevar registro de qué `releaseID` ya se procesó.

**Contenido real de un release `tenderAmendment`** (ejemplo real, ANCAP, id_compra 1388252):
```json
"tender": {
  "id": "1388252",
  "submissionMethodDetails": "Fecha solicitud de prorroga: 2026-12-14...",
  "tenderPeriod": {"endDate": "2026-12-21T11:00:00Z"},
  "enquiryPeriod": {"endDate": "2026-12-11T00:00:00Z"},
  "amendments": [{"id": "ajuste_llamado-51274", "amendsReleaseID": "aclar_llamado-1388252-1", ...}]
}
```
Este ejemplo real **no trae ningún documento nuevo** — solo cambió fechas (prórroga del plazo). Esto es importante: **un `ajuste_llamado` puede no tocar `documentos` en absoluto**, así que el mecanismo de hash existente (que solo mira título/descripción/documentos/items) nunca lo va a detectar aunque sea un cambio real con impacto comercial (una prórroga de plazo es exactamente el tipo de cosa que le importa a Metropolitana). Confirma que la detección de aclaraciones/ajustes debe ser un mecanismo **independiente** del hash, no una forma de "forzar" el hash a cambiar.

Un mismo id_compra puede acumular muchas aclaraciones (confirmé un caso real, id 1386001, con `aclar_llamado-1386001-10` hasta `-14` en una sola ventana de una hora) — el diseño tiene que tolerar procesar varias por corrida para el mismo id sin duplicar trabajo ni notificaciones.

---

## Estructuras de datos nuevas/modificadas

### `vistos[id]` (hoy en `data/licitaciones_vistas.json`)

Esquema actual:
```python
{"titulo": str, "hash": str, "hash_version": int, "primera_deteccion": str, "notificaciones": int}
```

Esquema propuesto (todos los campos nuevos son **opcionales con default seguro** vía `.get(clave, default)` — ningún registro existente necesita migración activa, mismo patrón que ya usa `hash_version`):

```python
{
    "titulo": str,
    "hash": str,
    "hash_version": int,
    "primera_deteccion": str,
    "notificaciones": int,              # CAMBIA DE SIGNIFICADO, ver abajo

    # --- nuevos, Etapa 1 ---
    "relevante_la_ultima_vez": bool,        # reemplaza la inferencia "notificaciones > 0"
    "estado_lectura": str,                  # "ok" | "incompleta" — reemplaza cualquier heurística de longitud de texto
    "detalle_lectura_incompleta": list[str],# nombres de documentos con error / OCR fallido / timeout, para diagnóstico
    "intentos_relectura": int,              # tope de reintentos, ver Hallazgo 3
    "notificacion_pendiente": bool,          # ver Hallazgo 9 — True si se decidió notificar pero el envío real (enviar_email()) todavía no se confirmó exitoso

    # --- nuevos, Etapa 2 ---
    "releases_amendment_vistos": list[str], # ["aclar_llamado-1386001-12", "aclar_llamado-1386001-14", ...]
    "fingerprint_documentos": dict,         # {url: {"etag": str|None, "last_modified": str|None, "content_length": int|None}}

    # --- metadata de corrida, ya existe a nivel raíz, sin cambios ---
}
```

**Por qué `notificaciones` cambia de significado, no de nombre**: hoy sirve para dos cosas a la vez — contar cuántas veces se mandó email Y decidir `era_relevante = notificaciones > 0` (line 1556). Esa inferencia implícita es fruto de una decisión más vieja y ya no alcanza (ver Hallazgo 7). Se mantiene `notificaciones` con su significado actual (contador de emails mandados — no se renombra para no romper ningún consumidor externo que lea el JSON), pero se agrega `relevante_la_ultima_vez` como la fuente de verdad explícita, y el código dejar de inferir desde `notificaciones`.

### `parser.py::DocumentoExtraido` (nuevo campo)

```python
@dataclass
class DocumentoExtraido:
    nombre: str
    url: str
    tipo: str
    texto: str = ""
    paginas_leidas: int = 0
    error: Optional[str] = None
    paginas: list["EstadoPagina"] = field(default_factory=list)  # NUEVO, solo poblado por _extraer_pdf

@dataclass
class EstadoPagina:              # NUEVO
    indice: int
    estado: str   # "nativo" | "ocr_ok" | "ocr_fallido" | "ocr_pendiente" | "sin_texto_sin_imagen_detectada"
    texto: str = ""
```

`paginas` queda vacío (lista vacía) para todo documento que no sea PDF, o para un PDF 100% con texto nativo donde nunca se evaluó por-página (ver más abajo — no hace falta construir esta estructura si nunca se entra a la rama de posible-escaneo, por costo). `DocumentoExtraido.ok` no cambia de definición.

### `monitor.py` — nueva constante y helper

```python
RELEASE_TYPES_AMENDMENT = {"tenderUpdate": "aclar_llamado", "tenderAmendment": "ajuste_llamado"}
MAX_REINTENTOS_LECTURA_INCOMPLETA = 3
```

---

## Hallazgo 3 + 7 (Etapa 1): descarte permanente + separar procesamiento de notificación

### Flujo ANTES

```
relevante, kw, fuente, texto_pliego = es_relevante(lic)
vistos[id] = {hash, notificaciones: prev+(1 if relevante else 0), ...}
if not relevante: continue
```
Un error de lectura se ve exactamente igual que "no relevante" — se guarda con el mismo hash y nunca se reintenta.

### Flujo DESPUÉS

**Nota (corrección de la tercera ronda, ver "Correcciones del usuario sobre el primer diff entregado" más arriba):** el bloque de abajo refleja el diseño ya corregido — `intentos_relectura` cuenta solo reintentos reales (no el intento original), `relevante_la_ultima_vez` se preserva en vez de pisarse cuando la lectura de esta corrida quedó incompleta y dio negativo, y `notificaciones`/`notificacion_pendiente` ya NO se deciden en este bloque: eso se difiere al paso de reconciliación post-envío del Hallazgo 9 (para que un ítem excluido después por antigüedad/techo nunca quede marcado pendiente, y para que `--sin-email` no cancele un pendiente heredado de una falla real — ver Hallazgo 9 abajo).

```python
relevante, kw, fuente, texto_pliego, estado_lectura, detalle_incompleta = es_relevante(lic)
# es_relevante() ahora también devuelve si la lectura fue completa, ver abajo

incompleta = estado_lectura == "incompleta"
intentos_previos = (previo or {}).get("intentos_relectura", 0)
# Solo cuenta como "reintento" si la corrida ANTERIOR ya venía incompleta —
# el intento original que recién queda incompleto todavía no es un reintento.
fue_reintento_de_lectura_incompleta = incompleta and (previo or {}).get("estado_lectura") == "incompleta"
agota_reintentos = intentos_previos >= MAX_REINTENTOS_LECTURA_INCOMPLETA

# Si la lectura de ESTA corrida quedó incompleta Y el resultado dio negativo,
# no es un resultado confiable: se preserva el antecedente en vez de pisarlo
# (evita perder el "ya era relevante y notificado" de una licitación que
# venía confirmada, solo porque una relectura parcial falló).
if incompleta and not relevante:
    relevante_la_ultima_vez_a_guardar = (previo or {}).get("relevante_la_ultima_vez", False)
else:
    relevante_la_ultima_vez_a_guardar = relevante

# notificacion_pendiente: se PRESERVA el valor previo acá (no se decide
# True/False en este punto) — ver pendiente_heredado en Hallazgo 9.
pendiente_heredado[id] = (previo or {}).get("notificacion_pendiente", False)

vistos[id] = {
    ...,
    "notificaciones": (previo or {}).get("notificaciones", 0),  # se incrementa recién tras el envío real, ver Hallazgo 9
    "relevante_la_ultima_vez": relevante_la_ultima_vez_a_guardar,
    "estado_lectura": estado_lectura,
    "detalle_lectura_incompleta": detalle_incompleta,
    "intentos_relectura": (
        0 if not fue_reintento_de_lectura_incompleta
        else (intentos_previos + 1 if not agota_reintentos else intentos_previos)
    ),
    "notificacion_pendiente": pendiente_heredado[id],
}
```

Y en la decisión de "¿reproceso este id ya visto?" (hoy: `if previo.get("hash") and previo["hash"] != hash_actual: ... else: continue`), la condición de reintento por lectura incompleta se chequea **antes y con prioridad sobre** la comparación de hash (pedido explícito del usuario, observación 4):

```python
if previo is not None:
    if previo.get("hash_version") != HASH_CONTENIDO_VERSION:
        ...  # sin cambios
    lectura_incompleta_pendiente = (
        previo.get("estado_lectura") == "incompleta"
        and previo.get("intentos_relectura", 0) < MAX_REINTENTOS_LECTURA_INCOMPLETA
    )
    if lectura_incompleta_pendiente:
        es_posible_cambio_a_relevante = True
        # NO se hace "continue" aunque el hash no haya cambiado — esto es
        # lo que faltaba: hoy el hash idéntico corta el procesamiento ANTES
        # de llegar a mirar si la lectura anterior estaba incompleta.
    elif previo.get("hash") and previo["hash"] != hash_actual:
        ...  # rama existente, sin cambios de lógica
    else:
        continue
```

**Por qué NO usar longitud de texto como criterio de incompletitud** (observación del usuario): `estado_lectura` se deriva de señales estructurales explícitas, nunca de `len(texto)`:
- `PliegoExtraido.documentos_con_error` no vacío (descarga falló, extensión no soportada, excepción cualquiera).
- Algún `DocumentoExtraido.paginas` (ver Hallazgo 1) tiene una página en estado `ocr_fallido` u `ocr_pendiente`.
- La respuesta HTTP de `extraer_pliego()`/`descargar_y_extraer()` fue un error de red (ya se captura como `error`, cae en el primer punto).

Un pliego que se leyó 100% bien y da `texto=""` porque genuinamente no tiene nada que decir (ej. un PDF en blanco real, sin imágenes) **no** es `incompleta` — es una lectura completa con resultado vacío. Esto distingue "no sé si es relevante" de "sé que no es relevante".

### `es_relevante()` — firma nueva

```python
def es_relevante(lic: dict) -> tuple[bool, str | None, str | None, str, str, list[str]]:
    # (relevante, keyword, fuente, texto_pliego, estado_lectura, detalle_lectura_incompleta)
```
Todos los `return` existentes ganan dos valores más al final (`"ok", []` en los casos donde nunca se lee pliego — alquiler de inmueble, alerta total/código sin lectura —, y el resultado real de `_texto_pliego_enriquecido()` en los casos donde sí se lee). Esto rompe la firma para cualquier caller existente — los 3 callers (`main()`, `auditar()`, `enviar_email_de_prueba_rango_fechas()`) deben actualizarse en el mismo cambio.

### Hallazgo 7 — separar "se reprocesó" de "se notificó"

**Problema real**: si simplemente reprocesamos un id con lectura incompleta y ahora da `relevante=True` por primera vez, eso debe notificar (nueva oportunidad real). Pero si dos corridas seguidas reprocesan el mismo id porque `estado_lectura` sigue dando `"incompleta"` (ej. el servidor de ARCE sigue caído), **no** debe mandar nada hasta que se resuelva o se agoten los reintentos — y tampoco debe mandar un mail nuevo si la relectura confirma lo mismo que ya se había notificado antes (ej. seguía siendo relevante y sigue siendo relevante, sin ítems/plazos nuevos).

Regla de notificación explícita (reemplaza la inferencia `era_relevante = notificaciones > 0`):

```python
es_cambio_notificable = (
    relevante and (
        previo is None                                        # primera vez que se ve, siempre notifica si es relevante
        or not previo.get("relevante_la_ultima_vez", False)    # pasó de no-relevante a relevante
        or hash_actual != previo.get("hash")                   # contenido textual cambió de verdad
        or previo.get("notificacion_pendiente", False)         # tercera ronda: había quedado pendiente de un envío real que todavía no se concretó (SMTP falló, o reintento de una "modificada") — se reintenta aunque nada más haya cambiado
    )
)
```
Si `relevante=True` pero `es_cambio_notificable=False` (ej. reprocesado tras lectura incompleta, pero termina confirmando exactamente lo mismo que ya se había mandado), se actualiza `vistos` pero no se agrega a `nuevas`/`modificadas` — no se manda mail. Esto es lo que evita duplicados sin bloquear notificaciones de cambios con impacto comercial real. La condición `previo.get("notificacion_pendiente")` es la que permite que un aviso de "modificada" que falló al enviarse se vuelva a ofrecer para envío en la corrida siguiente, aun cuando el hash ya no difiere (porque quedó actualizado la primera vez que se detectó el cambio) — la clasificación/puntaje se recalculan de nuevo en esa segunda pasada, no se reutiliza ningún dato stale del primer intento.

### Archivos/funciones a modificar (Etapa 1)
`monitor.py`: `es_relevante()` (firma + wiring interno), `main()` (bloque 1540-1620, lógica de decisión y escritura de `vistos`), nueva función helper `_estado_lectura(pliego: PliegoExtraido) -> tuple[str, list[str]]`.
`parser.py`: `PliegoExtraido` — ninguna property nueva estrictamente necesaria (el cálculo vive en el helper de monitor.py, que ya puede usar `documentos_con_error` existente).

### Tests (Etapa 1)
- Nuevo: `main()` corrido dos veces seguidas con `_leer_pliego` mockeado para devolver error la primera vez y un resultado relevante la segunda → confirmar que la segunda corrida SÍ reevalúa (hoy fallaría: quedaría descartado para siempre).
- Nuevo: mismo escenario pero la segunda relectura también falla, repetido `MAX_REINTENTOS_LECTURA_INCOMPLETA+1` veces → confirmar que deja de reintentar (no reprocesa indefinidamente un id permanentemente roto).
- Nuevo: un id ya notificado como relevante, reprocesado por lectura incompleta, que **confirma** el mismo resultado → confirmar que NO se agrega a `nuevas` (no duplica email).
- Existentes que deben seguir pasando: todos los de `test_monitor.py` que ejercitan la rama `modificadas`/`es_posible_cambio_a_relevante` (hash v2, aclaración 2026-10-09) — la lógica de esa rama no cambia, solo se le agrega una condición de entrada adicional antes.

---

## Hallazgo 8 (Etapa 1): centralizar fuentes, con filtros propios por modo

```python
def obtener_todas_las_fuentes(vistos: dict | None = None) -> list[dict]:
    """Unión de ambas fuentes, SIN aplicar ningún filtro de modo — cada
    caller sigue aplicando el suyo después (vistos para incrementalidad en
    main(), rango de fechas en enviar_email_de_prueba_rango_fechas(),
    ninguno en auditar())."""
    licitaciones = obtener_licitaciones(vistos)
    licitaciones += _obtener_llamados_sistema_propio_seguro(vistos)
    return licitaciones
```
Reemplaza las 3 llamadas sueltas (`main()` línea 1500-1503, `auditar()` línea 1751, `enviar_email_de_prueba_rango_fechas()` línea 1891). Ningún filtro de modo se mueve a esta función — sigue siendo responsabilidad de cada caller, tal como hoy.

**Archivos/funciones**: `monitor.py` — nueva función + 3 sitios de llamada actualizados.
**Tests**: uno que mockee ambas fuentes por separado y confirme que los 3 modos reciben la unión.
**Riesgo de migración**: ninguno — es un refactor puramente mecánico, mismo comportamiento para `main()`.

---

## Hallazgo 9 (Etapa 1): orden de guardado vs envío de email — no perder notificaciones por falla de SMTP

Precisión del usuario (ver arriba, punto 3). Problema real confirmado con línea exacta: en `main()`, `vistos[id]["notificaciones"]` se incrementa dentro del loop principal (hoy, línea ~1641, `"notificaciones": ((previo or {}).get("notificaciones", 0)) + (1 if relevante else 0)`) y `guardar_vistos(vistos)` corre al final del loop (hoy, línea ~1722) — **ambos antes** de que `enviar_email()` se llame siquiera (hoy, línea ~1771). `enviar_email()` no tiene ningún `return` explícito: siempre es `None`, tanto si el envío salió bien como si salió mal (sus únicos dos `except` internos — `SMTPRecipientsRefused`, `SMTPResponseException` — solo hacen `return` sin relanzar, y cualquier otra excepción de SMTP hoy ni siquiera está cubierta, así que **subiría** y tiraría abajo el resto de `main()` después de que `vistos` ya quedó persistido como "notificado"). En cualquiera de los dos casos, una falla real de envío deja a Metropolitana sin ese correo para siempre, sin ninguna corrida futura que lo reintente.

### Diseño

1. **`enviar_email()` pasa a devolver `bool`** (`True` si `server.sendmail(...)` se ejecutó sin excepción, `False` en cualquier falla — incluidas las dos ya cubiertas por los `except` actuales, que pasan de `return` a `return False`). Se agrega un `except Exception` genérico final (sin relanzar) que también devuelve `False` y loguea, para que una falla de SMTP no prevista no tire abajo el resto de `main()` — consistente con el estilo ya usado en `_enviar_alerta_operativa()` (`except Exception as e: # noqa: BLE001`, misma función, unas líneas arriba). **Corrección de la tercera ronda, ajustada en la cuarta (ver sección "Corrección sobre el rechazo parcial de server.sendmail()" más abajo):** además se captura el valor de retorno de `server.sendmail(...)` (`rechazados = server.sendmail(...)`) — Gmail puede aceptar el envío sin lanzar ninguna excepción pero devolver un diccionario `{destinatario_rechazado: (código, error)}` cuando hay más de un destinatario y solo algunos son rechazados (`SMTPRecipientsRefused` solo se lanza cuando TODOS son rechazados). Si `isinstance(rechazados, dict) and rechazados`, se **loguea pero NO se devuelve `False`** — un dict no vacío, por contrato de `smtplib`, solo ocurre cuando al menos un destinatario sí recibió el correo, así que tratarlo como fallo total duplicaría el envío a quienes ya lo recibieron en el próximo reintento. Se usa `isinstance(..., dict)` en vez de verdad/falsedad simple porque los tests existentes mockean `server.sendmail` con un `MagicMock()` sin configurar su retorno, y ese mock por defecto es verdadero (`bool(MagicMock()) == True`) — una condición de verdad simple habría roto esos tests sin que hubiera ningún rechazo real.
2. **Se separa "decidir notificar" de "confirmar notificado", y la activación de `notificacion_pendiente` se difiere hasta DESPUÉS de los filtros de antigüedad/techo (corrección de la tercera ronda, problema 1 del usuario).** En el loop principal, cuando `es_cambio_notificable` (ver Hallazgo 7) es `True`, el registro en `vistos` **todavía no** marca `notificacion_pendiente=True` ni incrementa `notificaciones` — solo preserva el valor heredado (`pendiente_heredado[id] = (previo or {}).get("notificacion_pendiente", False)`, ver Flujo DESPUÉS más arriba). Recién después de calcular `nuevas_para_mail` (ya filtrada por `DIAS_MAX_PARA_ALERTA_POR_MAIL` y `MAX_ALERTAS_POR_EMAIL`), se activa el pendiente solo para los ítems que de verdad quedaron seleccionados:
   ```python
   for lic in nuevas_para_mail:
       entrada = vistos.get(lic["id"])
       if entrada is not None:
           entrada["notificacion_pendiente"] = True
   ```
   Así, un ítem excluido por antigüedad o techo nunca pasa por este paso y nunca queda marcado pendiente — evita el reproceso indefinido que producía la versión anterior.
3. **Reconciliación después de `enviar_email()`**, antes de `guardar_vistos()` — corregida (tercera ronda, problema 2 del usuario) para no cancelar un pendiente heredado de una falla real cuando se corre `--sin-email`:
   ```python
   envio_ok = True
   intentado = False
   if (nuevas_para_mail or modificadas or novedades_seguimiento) and enviar_email_flag:
       intentado = True
       envio_ok = enviar_email(nuevas_para_mail, modificadas, omitidas_por_techo + omitidas_por_antiguedad, novedades_seguimiento)

   for lic in nuevas_para_mail + modificadas:
       entrada = vistos.get(lic["id"])
       if entrada is None:
           continue
       if intentado and envio_ok:
           entrada["notificaciones"] = entrada.get("notificaciones", 0) + 1
           entrada["notificacion_pendiente"] = False
       elif intentado and not envio_ok:
           pass  # notificacion_pendiente queda True: la próxima corrida reintenta el envío
       else:
           # resultado_envio == "no_intentado" (ej. --sin-email, o nada que mandar):
           # solo se limpia notificacion_pendiente si NO venía ya pendiente de
           # una falla real anterior — un pendiente heredado nunca se cancela
           # por una corrida de debug que no intentó enviar nada.
           if not pendiente_heredado.get(lic["id"], False):
               entrada["notificacion_pendiente"] = False
   ```
   Los ítems que `es_relevante`/el filtro de antigüedad o techo **decidieron no incluir** en el email (`omitidas_por_antiguedad`, `omitidas_por_techo`) nunca llegan a tener `notificacion_pendiente=True` en primer lugar — esa es una supresión intencional, pre-existente, no una falla, y no debe reintentarse solo por eso.
4. **`guardar_vistos()` y el stamp `_meta.ultima_corrida_exitosa` se relocalizan** a después de este bloque de reconciliación (en vez de antes del envío, como hoy) — consistente con el principio ya existente en el proyecto de que el estado persistido solo se escribe al final de una corrida completa (mismo criterio que ya usa `_meta.ultima_corrida_exitosa`, que nunca se escribe si la corrida se cae a mitad de camino). El checkpoint periódico intra-corrida (`CHECKPOINT_CADA_N_ITEMS`) no cambia: sigue guardando el progreso de procesamiento acumulado, pero un ítem recién marcado `notificacion_pendiente=True` en el checkpoint más próximo igual puede quedar con `notificaciones` sin incrementar todavía si la corrida se cae antes de llegar al envío de email — comportamiento correcto: mejor no contar una notificación que nunca se mandó.
5. **Si `envio_ok=False`, queda al menos un `notificacion_pendiente=True` persistido.** La próxima corrida necesita reintentar el ENVÍO (no solo la reevaluación de relevancia, que ya está resuelta) — se agrega, al construir `nuevas_para_mail`/`modificadas` de la corrida siguiente, una reconstrucción de pendientes: cualquier id con `vistos[id].get("notificacion_pendiente")` que no haya vuelto a aparecer como `nuevas`/`modificadas` en esta pasada (porque no cambió nada más) igual se re-agrega a `nuevas_para_mail` usando los datos ya guardados en `vistos[id]` (título/descripción — ver también la nota de Hallazgo 4+5+6 sobre persistir `descripcion`/`url` en `vistos`, que esta reconstrucción también necesita). Esto evita que una falla de SMTP de una corrida se pierda silenciosamente aunque la licitación en sí no vuelva a cambiar.

### Archivos/funciones (Etapa 1, Hallazgo 9)
`monitor.py`: `enviar_email()` (agrega `-> bool`, `except Exception` genérico final), `main()` (difiere el incremento de `notificaciones`, agrega el bloque de reconciliación post-envío, relocaliza `guardar_vistos()`/stamp de `_meta`, agrega reconstrucción de pendientes al armar `nuevas_para_mail`).

### Tests (Etapa 1, Hallazgo 9)
- `enviar_email()` mockeado para que `server.sendmail` tire una excepción no cubierta por los `except` actuales → confirma que `enviar_email()` devuelve `False` sin propagar la excepción.
- `main()` con `enviar_email` mockeado para devolver `False` → confirma que `vistos[id]["notificaciones"]` **no** se incrementa y `notificacion_pendiente` queda `True`.
- Misma corrida repetida una segunda vez con `enviar_email` mockeado para devolver `True` esta vez → confirma que la licitación pendiente se vuelve a mandar (no se perdió) y que `notificaciones` se incrementa recién ahí.
- Caso de éxito normal (sin fallas) → confirma que el comportamiento visible (qué se manda, cuántas veces) es idéntico al actual — este hallazgo no debe cambiar nada cuando todo funciona bien, solo agregar la red de seguridad para cuando algo falla.

**Agregados en la tercera ronda** (`tests/test_monitor.py`, clase `TestEtapa1CorreccionesSegundaRonda`):
- `test_excluido_por_antiguedad_no_queda_pendiente_de_reintento` — un ítem relevante pero excluido del mail por `DIAS_MAX_PARA_ALERTA_POR_MAIL` nunca queda con `notificacion_pendiente=True`.
- `test_excluido_por_techo_no_queda_pendiente_de_reintento` — un ítem excluido solo por `MAX_ALERTAS_POR_EMAIL` (no por antigüedad) tampoco queda pendiente.
- `test_pendiente_por_falla_smtp_sobrevive_sin_email_y_se_confirma_en_la_normal_siguiente` — secuencia de 3 corridas (SMTP falla → `--sin-email` → corrida normal exitosa): el pendiente sobrevive intacto a la corrida `--sin-email` y solo se resuelve en la corrida normal.
- `test_relectura_incompleta_con_resultado_negativo_preserva_el_antecedente_y_no_duplica_email` — una relectura incompleta con resultado negativo no pisa `relevante_la_ultima_vez`, y la relectura exitosa posterior no genera un email duplicado.
- `test_reintento_de_aviso_de_modificacion_tras_fallo_de_envio_conserva_clasificacion` — un aviso de "modificada" que falla al enviarse se reintenta en la corrida siguiente con una clasificación recalculada (no stale).
- `test_reintentos_de_lectura_incompleta_permite_exactamente_max_reintentos_tras_el_intento_original` — 5 corridas seguidas con lectura siempre incompleta confirman la secuencia `intentos_relectura = [0, 1, 2, 3]` y que la 5ª corrida ya no vuelve a invocar `es_relevante()` (reintentos agotados).

Y en `TestEsRelevanteDevuelveEstadoDeLecturaIncompleta` (verificación del problema 4 del usuario — la cadena `_pliego_leido`):
- `test_documento_con_error_se_traduce_en_estado_lectura_incompleta` — confirma que `lic["_pliego_leido"]` queda asignado por `_texto_pliego_enriquecido()` y que un `DocumentoExtraido.error` se traduce correctamente en `estado_lectura="incompleta"` con el detalle correspondiente.
- `test_documento_sin_error_se_traduce_en_estado_lectura_ok` — contraparte limpia.

---

## Hallazgo 4 + 5 + 6 (Etapa 2): aclaraciones/ajustes + documentos reemplazados en la misma URL

### Flujo ANTES
`obtener_licitaciones()` filtra `items_llamado = [... category == "llamado"]` — cualquier `aclar_llamado`/`ajuste_llamado` se descarta sin mirar.

### Flujo DESPUÉS

En el mismo recorrido del feed (RSS mensual y fallback plano — la rama OCDS JSON principal se trata aparte, ver nota abajo), además de `items_llamado`, construir:

```python
items_amendment = [it for it in todos_los_items if _tipo_release(it) in ("aclar_llamado", "ajuste_llamado")]
```
(`ajuste_adjudicacion`/`award` quedan fuera de alcance — son post-adjudicación, no afectan detección de relevancia pre-oferta.)

Para cada item de `items_amendment`:
1. Pedir el release individual (mismo mecanismo de reintento 3x que ya existe para `items_llamado`, línea 459-498 — reutilizar, no duplicar).
2. Extraer `id_compra = str(rel["tender"]["id"])` — **no** parsear el GUID ni el `<title>` (verificado: falso para `ajuste_llamado`/`ajuste_adjudicacion`).
3. Si `id_compra` no está en `vistos` → ignorar (es una aclaración de un llamado que el pipeline nunca vio — no hay nada que reevaluar; pasará a verse cuando/si el llamado original aparezca).
4. Si el propio `release_id` (ej. `"aclar_llamado-1386001-14"`) ya está en `vistos[id_compra].get("releases_amendment_vistos", [])` → ya procesado, se omite (evita reprocesar en cada corrida).
5. Si no: 
   - Si trae `tender.documents[]`, agregar esas URLs al `documentos` que se usará para re-armar el `lic` del id original (se mergea con los ya conocidos, no se reemplaza la lista — un pliego puede acumular aclaraciones con documentos de a uno).
   - Si trae `tender.tenderPeriod.endDate`/`enquiryPeriod.endDate`, registrar el nuevo plazo (afecta el cálculo de "cierra en N días" del email, no afecta relevancia).
   - Marcar a ese id_compra con una señal `necesita_reevaluacion = True` (independiente del hash — confirmado con el ejemplo real de ANCAP que un `ajuste_llamado` puede cambiar solo fechas sin tocar ningún campo hasheado).
   - **Agregar el `release_id` a `releases_amendment_vistos` SOLO si los dos pasos anteriores (descarga de `tender.documents[]` nuevos y merge al `lic` original) terminaron sin error** — precisión explícita del usuario (2026-12-01): si la descarga de un documento del release falla, o el merge no se puede completar, ese `release_id` **no** se marca como visto. Queda pendiente y se reintenta en la próxima corrida, sin tope de reintentos (a diferencia de `MAX_REINTENTOS_LECTURA_INCOMPLETA` del Hallazgo 3: acá el release en sí no cambia ni desaparece del feed, así que insistir hasta que la descarga funcione no tiene el mismo riesgo de "reintentar algo permanentemente roto" — una falla acá es casi siempre transitoria, de red).

En `main()`, el loop principal pasa a iterar sobre `obtener_todas_las_fuentes(vistos)` **más** los ids marcados `necesita_reevaluacion` que no vinieron como licitación "nueva" en esta pasada (hay que reconstruir un `lic` sintético para esos: título/descripción del `vistos` existente + `documentos` mergeados — no hace falta re-pedir el release `llamado-<id>` original completo, ya se tiene el título/descripción guardado... **salvo que nunca se haya guardado título/descripción reales** porque el id vino originalmente de la fuente municipal, que hoy no persiste eso en `vistos`. Esto es un caso borde real: hay que persistir `titulo`/`descripcion`/`url`/`url_ficha` de la licitación original en `vistos` — hoy solo se guarda `titulo`, no `descripcion`/`url`. Se agrega `descripcion` y `url`/`url_ficha` a lo que ya se guarda en `vistos[id]`, necesario para poder reconstruir el `lic` sintético en este flujo).

### Documento reemplazado en la misma URL (Hallazgo 6)

Hoy `_hash_contenido()` hashea la lista de URLs — si ARCE resube un PDF corregido en la MISMA URL, el hash no cambia, nunca se detecta. Propuesta: para los ids que entran a la rama "ya visto, hash sin cambios" (es decir, los que de otra forma serían descartados sin reabrir nada), hacer un `HEAD` request liviano (no descarga completa) a cada URL de `documentos`, comparando `ETag`/`Last-Modified`/`Content-Length` contra lo guardado en `fingerprint_documentos`. Si alguno difiere, tratar como `es_posible_cambio_a_relevante=True` igual que una aclaración.

Esto agrega 1 request HTTP liviano por documento por licitación ya vista — para no inflar el costo de cada corrida, se aplica **solo** a licitaciones que ya pasaron el chequeo de "no tiene aclaración/ajuste nuevo pendiente" (es decir, es el último chequeo, el más barato de evitar innecesariamente si ya hay otro motivo para reevaluar). Nota de riesgo: no todos los servidores devuelven `ETag`/`Last-Modified` confiables — si ninguno de los tres campos está presente en la respuesta, no hay forma de detectar este caso y se documenta como limitación aceptada (no se descarga el archivo completo solo para hashear su contenido real, por costo).

### Archivos/funciones (Etapa 2)
`monitor.py`: `obtener_licitaciones()` (agregar `items_amendment` y su procesamiento), nueva función `_procesar_amendments(items_amendment, vistos) -> dict[str, dict]` (id_compra → {documentos_nuevos, nuevo_plazo, necesita_reevaluacion}), `main()` (incorporar los ids marcados), `_hash_contenido()` sin cambios, nueva función `_fingerprint_documento(url) -> dict` (HEAD request).

### Tests (Etapa 2)
- Con un release `tenderUpdate` simulado (estructura real verificada arriba) para un id ya en `vistos` → confirma que se dispara reevaluación y que el documento nuevo se agrega a los ya conocidos (no los reemplaza).
- Con un release `tenderAmendment` simulado que SOLO cambia `tenderPeriod.endDate` (sin documentos) → confirma que igual dispara reevaluación, aunque el hash de título/descripción/documentos no haya cambiado (este es el test que habría fallado con mi diseño anterior basado solo en hash).
- Con el mismo `release_id` de aclaración procesado en dos corridas seguidas → confirma que la segunda vez se omite (no reprocesa).
- Con un id_compra de una aclaración que NUNCA estuvo en `vistos` → confirma que se ignora sin error.
- `_fingerprint_documento`: con HEAD mockeado devolviendo un ETag distinto al guardado → dispara reevaluación; sin ETag/Last-Modified en la respuesta → no rompe, solo no detecta el cambio (degradación documentada, no excepción).
- Con la descarga de un documento de un release simulada para fallar → confirma que el `release_id` **no** se agrega a `releases_amendment_vistos` (precisión del usuario) y que la próxima corrida lo vuelve a intentar en vez de darlo por procesado.

---

## Hallazgo 1 (Etapa 3): OCR por página, con índices correctos y estados explícitos

### Diseño corregido (incorpora las 2 correcciones del usuario)

```python
def _extraer_pdf(path: Path, max_paginas: int = 40) -> tuple[str, int, list[EstadoPagina]]:
    reader = PdfReader(str(path))
    n = min(len(reader.pages), max_paginas)
    estados: list[EstadoPagina] = []
    indices_para_ocr: list[int] = []

    for i in range(n):
        texto_pagina = reader.pages[i].extract_text() or ""
        if texto_pagina.strip():
            estados.append(EstadoPagina(indice=i, estado="nativo", texto=texto_pagina))
        elif _pagina_tiene_imagen(reader.pages[i]):
            estados.append(EstadoPagina(indice=i, estado="ocr_pendiente"))  # se completa abajo
            indices_para_ocr.append(i)
        else:
            # Sin texto Y sin imagen detectada por pypdf. NO se asume que
            # está vacía (pedido explícito: pypdf puede no detectar
            # imágenes en formatos no estándar) — se registra como estado
            # distinguible, no como "blanco confirmado".
            estados.append(EstadoPagina(indice=i, estado="sin_texto_sin_imagen_detectada"))

    if indices_para_ocr:
        resultados_ocr = _ocr_paginas_especificas(path, indices_para_ocr[:MAX_PAGINAS_OCR])
        # resultados_ocr: dict[int, tuple[str, str]] -> {indice: (estado, texto)}
        # estado por página puede ser "ocr_ok" o "ocr_fallido" (NUNCA un
        # except/pass silencioso: cada página procesada reporta su propio
        # resultado, ver _ocr_paginas_especificas más abajo)
        for e in estados:
            if e.indice in resultados_ocr:
                e.estado, e.texto = resultados_ocr[e.indice]
            elif e.estado == "ocr_pendiente":
                # quedó fuera del presupuesto (MAX_PAGINAS_OCR o timeout) —
                # se mantiene "ocr_pendiente", NUNCA se reclasifica como
                # fallida ni se descarta de la lista de estados.
                pass

    texto_completo = "\n".join(e.texto for e in estados if e.texto)
    return texto_completo, n, estados
```

**Corrección de índices** (observación 1 del usuario): antes, el código armaba `partes = [...]` y planeaba "saltear" páginas vacías mutando posiciones — eso rompe la correspondencia índice↔página apenas se omite una. Ahora `estados` es una lista de longitud `n` SIEMPRE, un `EstadoPagina` por cada página con su `indice` explícito — nunca se "salta" un índice, una página sin contenido útil simplemente tiene `estado` distinto y `texto=""`, pero sigue ocupando su lugar en la lista. `texto_completo` se arma al final filtrando por `texto` no vacío, no por posición.

**Sin `except: pass` silenciosos** (observación 2): `_ocr_paginas_especificas()` procesa página por página y **siempre** produce un resultado por cada índice que recibió — `"ocr_ok"` con el texto si tesseract no tiró excepción, `"ocr_fallido"` con un log explícito (`print(...)`, consistente con el estilo del resto del archivo) si tesseract o el renderizado de esa página puntual fallan. Un fallo de UNA página no aborta las demás páginas del mismo documento (hoy, un solo `except Exception: return texto_completo, n` global descarta TODO el resultado de OCR si cualquier cosa falla en cualquier parte).

```python
def _ocr_paginas_especificas(path: Path, indices: list[int]) -> dict[int, tuple[str, str]]:
    resultados = {}
    try:
        import pymupdf
        import pytesseract
        from PIL import Image
        import io
    except ImportError as e:
        print(f"  OCR no disponible, faltan dependencias: {e}")
        return {i: ("ocr_fallido", "") for i in indices}

    try:
        doc = pymupdf.open(str(path))
    except Exception as e:
        print(f"  OCR: no se pudo abrir {path.name} para renderizar: {e}")
        return {i: ("ocr_fallido", "") for i in indices}

    for i in indices:
        try:
            pix = doc[i].get_pixmap(dpi=200)
            imagen = Image.open(io.BytesIO(pix.tobytes("png")))
            texto = pytesseract.image_to_string(imagen, lang="spa+eng")
            resultados[i] = ("ocr_ok", texto)
        except Exception as e:
            print(f"  OCR: falló la página {i} de {path.name}: {e}")
            resultados[i] = ("ocr_fallido", "")
    return resultados
```

### Integración con `extraer_archivo_local`/`DocumentoExtraido`
`extraer_archivo_local()` pasa a guardar `doc.paginas = estados` cuando el extractor es `_extraer_pdf` (los demás extractores dejan `paginas=[]`). Esto alimenta directamente `estado_lectura` de la Etapa 1: cualquier `estado in ("ocr_fallido", "ocr_pendiente")` en cualquier documento de la licitación marca `estado_lectura="incompleta"`.

### Archivos/funciones (Etapa 3)
`parser.py`: `_extraer_pdf` (reescribir), nueva `_ocr_paginas_especificas` (reemplaza `_ocr_pdf_escaneado`, que se elimina), `_tiene_imagenes_incrustadas` → se reemplaza por `_pagina_tiene_imagen(pagina) -> bool` (por página, no por rango), `DocumentoExtraido`/`EstadoPagina` (dataclasses nuevas/modificadas), `extraer_archivo_local` (wiring de `doc.paginas`).

### Tests (Etapa 3)
- PDF de 3 páginas (1 nativa, 1 escaneada con imagen, 1 sin texto ni imagen) → confirma 3 `EstadoPagina` en orden correcto, con los estados `nativo`/`ocr_ok`/`sin_texto_sin_imagen_detectada` respectivamente, y que el texto final solo incluye páginas 1 y 2.
- Igual pero con tesseract mockeado para fallar en la página 2 → confirma `estado="ocr_fallido"` en esa página puntual, y que el texto de la página 1 (nativa) sigue presente — hoy este caso haría perder TODO el documento.
- Los 6 tests existentes de `TestOcrPdfEscaneado` deben migrarse (cambian de forma — ya no hay `_ocr_pdf_escaneado`, hay que adaptarlos a `_ocr_paginas_especificas` y al nuevo retorno de 3 valores de `_extraer_pdf`) pero deben seguir verificando las mismas garantías: texto real recuperado, no dispara OCR sin imagen, degrada sin excepción.

---

## Hallazgo 2 (Etapa 4): presupuesto de tiempo multinivel + supervivencia de resultados parciales

### Niveles de presupuesto (pedido explícito: por página, documento, licitación, corrida)

1. **Por página de OCR**: no se propone un timeout individual por página (el timeout duro ya existe a nivel documento y alcanza para abortar un cuelgue real) — lo que se agrega es *medición*, no límite nuevo: cada página OCR exitosa se persiste incrementalmente (ver abajo) para que un corte a nivel documento no pierda las páginas previas ya procesadas.
2. **Por documento descargado**: se mantiene `TIMEOUT_EXTRACCION_SEGUNDOS=120` sin cambios — pero el mecanismo de supervivencia cambia (ver abajo).
3. **Por licitación**: nuevo — `TIMEOUT_POR_LICITACION_SEGUNDOS` (propuesto: 300s), acumulado a través del loop de `extraer_pliego()`/`_leer_pliego()` sobre los hasta 10 documentos. Si se agota, se detiene el loop y se devuelve lo ya extraído (no es un error — se marca igual que cualquier `documentos_con_error` parcial si quedó algún documento sin intentar, vía un `DocumentoExtraido` sintético con `error="presupuesto de licitación agotado, documento no intentado"`).
4. **Por corrida**: ya existe parcialmente (`MAX_ITEMS_POR_CORRIDA`, tope de ítems) pero es un tope de CANTIDAD, no de TIEMPO. Se agrega `TIEMPO_MAXIMO_CORRIDA_SEGUNDOS` (propuesto: 5 horas, dejando margen bajo el límite de 6 horas de GitHub Actions) chequeado en el mismo punto del loop donde ya se chequea `MAX_ITEMS_POR_CORRIDA` — mismo mecanismo de "corta y deja para la próxima corrida", ya probado.

### El problema de fondo que señaló el usuario: `proceso.kill()` destruye resultados en memoria

Confirmado: hoy, si el subproceso se mata con `SIGKILL` antes de terminar, lo único que sobrevive es lo que ya se puso en la `multiprocessing.Queue` — y hoy solo se pone UN mensaje, al final, con el resultado completo. Si OCR llevaba procesadas 4 de 5 páginas cuando se agota el timeout del documento, las 4 páginas ya hechas se pierden enteras.

**Propuesta**: para la extracción de PDF específicamente (no para los demás formatos, que no tienen esta granularidad ni lo necesitan), reemplazar la dependencia de memoria-hasta-el-final por un archivo de progreso en disco:

```python
def _ocr_paginas_especificas_con_progreso(path: Path, indices: list[int], archivo_progreso: Path) -> dict[int, tuple[str, str]]:
    resultados = {}
    ...
    for i in indices:
        try:
            ...
            resultados[i] = ("ocr_ok", texto)
        except Exception as e:
            resultados[i] = ("ocr_fallido", "")
        # Se escribe INMEDIATAMENTE, no al final — así un SIGKILL a mitad
        # de la página i+1 no pierde el resultado ya confirmado de la
        # página i. fsync explícito: un pipe/Queue muere con el proceso,
        # un archivo con fsync ya aplicado sobrevive al kill.
        with open(archivo_progreso, "a") as f:
            f.write(json.dumps({"indice": i, **resultados[i]}) + "\n")
            f.flush()
            os.fsync(f.fileno())
    return resultados
```
El proceso padre, en `ejecutar_con_timeout_duro()`, al detectar que se agotó el timeout y matar el proceso (línea 447-450 actual), en vez de solo devolver `timeout_exitcode_a(None)` vacío, **además** lee `archivo_progreso` (si existe) y reconstruye lo que alcanzó a procesarse antes del kill, componiéndolo en el `DocumentoExtraido` final en vez de descartarlo. Esto es un cambio en `ejecutar_con_timeout_duro()` o en un wrapper específico para la ruta de PDF (se prefiere un wrapper específico — `ejecutar_con_timeout_duro()` es genérico y lo usan otros tipos de archivo que no tienen este concepto de progreso parcial, no vale la pena acoplarlo).

**Riesgo que se documenta, no se resuelve del todo**: un `fsync` reduce mucho la ventana de pérdida pero no la elimina al 100% (un kill exactamente en el instante entre el `write` y el `fsync` todavía podría perder la última línea) — se acepta como mejor-esfuerzo, igual que el resto del manejo de errores del proyecto (nunca peor que el comportamiento actual, que pierde el 100% siempre).

### Archivos/funciones (Etapa 4)
`parser.py`: `_ocr_paginas_especificas` (agregar progreso en disco), `ejecutar_con_timeout_duro` o nuevo wrapper específico (leer progreso parcial tras un kill), `extraer_pliego`/`_leer_pliego` en `monitor.py` (presupuesto por licitación), `main()` (presupuesto por corrida, mismo patrón que `MAX_ITEMS_POR_CORRIDA`).

### Tests (Etapa 4)
- Simular un documento cuyo OCR tarda más que el timeout del documento, con 2 de 5 páginas ya escritas al archivo de progreso antes del kill → confirma que el `DocumentoExtraido` final conserva el texto de esas 2 páginas.
- Simular una licitación con 10 documentos, cada uno tardando 40s (bajo el timeout individual de 120s) → confirma que el presupuesto por licitación corta antes de completar los 10 si excede `TIEMPO_MAXIMO_POR_LICITACION_SEGUNDOS`.
- Test de regresión: el test ya existente `test_mata_proceso_colgado_dentro_del_timeout` (de `TestEjecutarConTimeoutDuro`) debe seguir pasando sin cambios — este hallazgo no debe tocar el comportamiento genérico de timeout para archivos no-PDF.

---

## Compatibilidad con JSON existentes (todas las etapas)

- `data/licitaciones_vistas.json`: todos los campos nuevos son adicionales, leídos con `.get(clave, default)`. Un registro viejo sin estos campos se comporta como si `estado_lectura="ok"`, `intentos_relectura=0`, `releases_amendment_vistos=[]`, `relevante_la_ultima_vez` inferido de `notificaciones>0` SOLO como fallback de migración (una vez, la primera corrida tras el deploy, para no perder continuidad) — después de esa primera escritura, el campo explícito manda. Mismo patrón que ya usa `hash_version` para la migración de 2026-10-09.
- `docs/data/llamados.json` (catálogo del visor web): sin cambios de esquema en esta ronda — ninguno de los campos nuevos de `vistos` se vuelca ahí hoy; si más adelante se quiere mostrar "lectura incompleta" en el visor, es un cambio aparte.
- No se agrega ningún campo a `data/licitaciones_vistas.json` que requiera borrar o resetear el archivo — el deploy puede convivir con el caché ya existente sin pasos manuales.

## Riesgos de migración generales

- El cambio de firma de `es_relevante()` (de 4 a 6 valores de retorno) rompe los 3 callers existentes si no se actualizan en el mismo commit — se incluye en el mismo PR/subida que el cambio de la función, no por separado.
- El primer deploy de Etapa 2 (aclaraciones) va a disparar una ola de reevaluaciones para cualquier aclaración/ajuste real que haya ocurrido entre la última corrida sin este código y la primera con él — comportamiento esperado y deseable (recupera cobertura perdida), pero vale avisar que el primer email tras el deploy puede ser más largo de lo normal.
- La Etapa 3 (OCR por página) cambia la firma interna de `_extraer_pdf` (de 2 a 3 valores de retorno) — cualquier test o código que llame directo a `_extraer_pdf` (no solo a través de `extraer_archivo_local`) necesita actualizarse.
- `enviar_email()` pasa de no tener ningún `return` explícito (`None` implícito siempre) a devolver `bool` (Hallazgo 9) — cualquier código o test que llame a `enviar_email()` e ignore su valor de retorno sigue funcionando sin cambios (Python no obliga a usar un valor de retorno), pero cualquier test que afirme `assertIsNone(enviar_email(...))` dejaría de ser válido y debe actualizarse.
- Ninguna etapa requiere parar el cron ni vaciar el caché de GitHub Actions — todas son compatibles hacia atrás con el estado persistido actual.

## Orden de implementación acordado
1. Etapa 1 (Hallazgo 3 + 7 + 8 + 9) — arranca acá, por pedido explícito del usuario.
2. Etapa 2 (Hallazgo 4 + 5 + 6).
3. Etapa 3 (Hallazgo 1).
4. Etapa 4 (Hallazgo 2).
