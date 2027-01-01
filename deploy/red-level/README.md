# Preparación del despliegue de Red Level Barber

Según el reporte del operador, Railway ya tiene PostgreSQL/Redis nuevos, pero
**el funcionamiento del despliegue no está verificado desde este entorno**.
La sincronización bot → Google Calendar ya está en el código local, pero sigue
desactivada y no está conectada ni probada con un calendario real. Solo está
confirmado el nombre del negocio.
No registrar todavía el webhook de sus clientes.

## Versiones verificadas

- Base de la auditoría en `main`:
  [`ee8b0d87a751c173396a1137923f54a9be4b0e58`](https://github.com/sebassaucedo019-web/labarber/commit/ee8b0d87a751c173396a1137923f54a9be4b0e58),
  «Prepara Red Level Barber para Railway». Ya retira la agenda web.
- Las correcciones de configuración, precios, Calendar y webhook están en la
  rama independiente `red-level-revival`. No están en `ee8b0d8`.
- No hay un commit desplegado ni un dominio de Red Level verificados.

Antes de publicar en `main`, comprobar si el proyecto anterior tiene autodeploys
desde esa rama. Un proyecto nuevo no impide que un push despliegue también el
anterior. No cambiar ese servicio: coordinar su independencia antes del push.
No hacer `git add .` sin revisar todos los cambios pendientes y los secretos.

## Infraestructura independiente

Crear el proyecto `Red Level Barber`, con ambiente `production`, sin clonar
servicios, volúmenes, variables o datos del proyecto anterior. Crear PostgreSQL
y Redis nuevos, con sus volúmenes persistentes, preferentemente en la misma región.
Usar red privada para las conexiones; no hacen falta dominios ni proxies públicos
para las bases. Configurar respaldos y comprobar el procedimiento de restauración.

Los JSON de esta carpeta configuran servicios existentes; **no crean** el proyecto,
las bases, los volúmenes, las variables ni los dominios. Se seleccionan explícitamente
en Railway, por eso no se agregó un `railway.json` en la raíz del repositorio.

| Ajuste | red-level-web | red-level-worker |
| --- | --- | --- |
| Repositorio | `sebassaucedo019-web/labarber`, rama `red-level-revival` hasta integrar los cambios en `main` | El mismo |
| Commit | Una versión revisada de Red Level | Exactamente la misma versión |
| Root Directory | Raíz del repositorio | Raíz del repositorio |
| Config File | `/deploy/red-level/railway.web.json` | `/deploy/red-level/railway.worker.json` |
| Build | `DOCKERFILE`, `Dockerfile` | `DOCKERFILE`, `Dockerfile` |
| Arranque | CMD del Dockerfile; quitar cualquier override del dashboard | `python -m app.queue.worker` |
| Healthcheck | `/health`, timeout 120 s | Ninguno HTTP |
| Réplicas / suspensión | 1 / desactivada | 1 / desactivada |
| Red pública | Un dominio HTTPS, puerto efectivo de Uvicorn | Ninguna |

El Dockerfile ejecuta Uvicorn mediante `sh -c`, escuchando `0.0.0.0` y el `PORT`
que aporta Railway. No fijar otro puerto ni pasar `$PORT` literalmente al ejecutable.
Verificar el puerto en logs y en el destino del dominio.

Puede prepararse primero PostgreSQL/Redis y dejar web/worker sin desplegar hasta
contar con la versión y las variables correctas. No iniciar un contenedor con
secretos vacíos para hacerlo aparecer como configurado.

## Variables verificadas contra app/config.py local

Copiar `variables.example` en ambos servicios nuevos. Las referencias requieren
que las bases nuevas se llamen `Postgres` y `Redis`; si se renombran, ajustar los
nombres de las referencias. La versión local normaliza `postgresql://` y
`postgres://` a `postgresql+psycopg://`, compatible con `psycopg[binary]`.

Ingresar directamente en Railway Variables, con valores propios de Red Level:

| Variable | Uso / estado |
| --- | --- |
| `META_APP_SECRET` | Firma de los webhooks de la aplicación Meta correspondiente. Pendiente. |
| `META_WEBHOOK_VERIFY_TOKEN` | Valor privado elegido para verificar el webhook; idéntico en Meta y Railway. Pendiente. |
| `WHATSAPP_PHONE_NUMBER_ID` | Identificador del número de WhatsApp del nuevo bot. Pendiente. |
| `WHATSAPP_ACCESS_TOKEN` | Credencial con permisos para ese número. Pendiente. |
| `OPENAI_API_KEY` | Credencial del nuevo despliegue, ingresada como secreto. Pendiente. |
| `OPENAI_MODEL` | Conservar la elección del usuario: `gpt-6-luna`; acceso real pendiente de verificar. No sustituir silenciosamente. |
| `OWNER_WA_ID` | Número confirmado del nuevo dueño; no copiar el de BARBER CG. Pendiente. |
| `BARBERS` | JSON con nombres, teléfonos y turnos confirmados de Red Level. Pendiente. |
| `SERVICES` | JSON por nombre de servicio, con `price_mxn` y `duration_minutes`. Pendiente. |
| `BUSINESS_TIMEZONE` | Zona IANA confirmada de la barbería. Pendiente. |
| `CANCELLATION_NOTICE_MINUTES` | Anticipación confirmada para cancelaciones/cambios del cliente; `0` permite cambios hasta la cita. Pendiente. |
| `BUSINESS_CONFIG_CONFIRMED` | Mantener `false` hasta confirmar los datos y políticas; después `true` en ambos servicios. |
| `GOOGLE_CALENDAR_ENABLED` | `false` hasta verificar acceso de escritura al calendario dedicado. Opcional. |
| `GOOGLE_CALENDAR_ID` | ID del calendario dedicado; no usar el alias `primary`. |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | JSON íntegro de la cuenta de servicio; secreto solo en Railway. |
| `GOOGLE_CALENDAR_COLORS` | JSON `{"Nombre confirmado":"1","Otro nombre":"2"}`, ID distinto (1–11) por barbero. |

`BARBERS` sí está soportada. **Omitirla o usar `[]` deja el equipo vacío y pausa
la atención**; no activa contactos heredados. Cada entrada usa `name`, `phone` y `hours`.
`hours` mapea días `0` (lunes) a `6` (domingo) a intervalos de minutos desde
medianoche, en múltiplos de 30. Los días omitidos están cerrados;
omitir `hours` deja la configuración incompleta. No inventar
nombres, teléfonos ni turnos para completar el JSON.

Las variables heredadas `BARBER_OBED_WA_ID`, `BARBER_JESUS_WA_ID`
y `BARBER_YADIER_WA_ID` ya no se consumen; usar `BARBERS` completo y confirmado.
No copiar `.env`, claves, contactos, URLs de escalado o webhooks CRM anteriores.
No imprimir las variables resueltas ni guardarlas en Git o en este documento.

`SERVICES` acepta esta estructura, usando datos reales confirmados en lugar
de los marcadores: `{"<nombre>": {"price_mxn": "<precio MXN>", "duration_minutes": <minutos>}}`.
El precio admite dos decimales y la duración bloques de 30 minutos, de 30 a 720.
`SERVICE_DURATIONS` es una compatibilidad opcional para ajustar duraciones de
nombres ya presentes en `SERVICES`; se recomienda definirlas en un solo lugar.
No hay catálogo ni tarifas implícitas.

Cuando faltan esos datos o la confirmación, el worker devuelve un aviso de
configuración pendiente, no llama al modelo ni registra/cambia citas y no despacha
avisos pendientes. Las bajas `BAJA`/`STOP` y recibos de Meta siguen procesándose.
`/health` puede devolver 200 mientras `/ready` devuelve 503. El estado
`configuration_pending` indica que faltan datos o confirmación, o que no hay
ningún turno configurado. Si el perfil está completo y no aparece un worker
con actividad reciente en `agente-whatsapp`, se obtiene `worker_unavailable`.
`unavailable` indica un error al consultar las dependencias. Revisar las
referencias a Redis y PostgreSQL en ambos servicios y los logs del worker.
La clave de OpenAI y los otros secretos requeridos siguen siendo necesarios
para arrancar; esta pausa no sustituye las credenciales.

`AUTOMATIC_NOTICES_ENABLED=false` mantiene apagados los recordatorios automáticos,
pero **no** impide las respuestas normales ni todos los avisos de citas. Por eso
se mantiene desconectado el webhook hasta terminar la adaptación.
`APPOINTMENT_TEMPLATE_NAME`, `SUPPORT_TEMPLATE_NAME`, `REMINDER_TEMPLATE_NAME`
y `TURN_TEMPLATE_NAME` requieren plantillas reales aprobadas para sus usos;
no rellenarlas con nombres inventados. No hace falta configurar Groq para este paso.

## Bloqueos de negocio antes de conectar WhatsApp

- Confirmar catálogo, precios y duración en `SERVICES`. Las citas nuevas guardan
  su precio acordado; cambiar el catálogo no cambia precios de citas existentes.
- Confirmar ciudad y `BUSINESS_TIMEZONE`. Una variable `TZ` del contenedor no
  sustituye esta configuración. La base conserva UTC.
- Confirmar turnos, dueño/barberos, anticipación y reglas de cancelación/cambio.
  Configurar `CANCELLATION_NOTICE_MINUTES`; revisar `BOOKING_MIN_NOTICE_MINUTES`
  (predeterminado 0) y `BOOKING_MAX_ADVANCE_DAYS` (sin límite si se omite).
- Completar ubicación, pagos y aviso de privacidad de Red Level en el brief.
- Poner `BUSINESS_CONFIG_CONFIRMED=true` solo después de revisar lo anterior,
  con el mismo perfil en web y worker. No copiar la configuración sintética de tests.

El arranque agrega `appointments.price_mxn` si falta, sin borrar tablas ni
inventar precios para filas históricas. Estas conservan precio desconocido (`NULL`).

Para la nueva base vacía, dejar `CALENDAR_UTC_MIGRATION_ENABLED=false`:
el código local la inicializa directamente en UTC. No importar datos de BARBER CG
ni habilitar una migración de su base. Véase `docs/12-correcciones-auditoria.md`
si en otro trabajo se necesita migrar datos históricos.

## Google Calendar: sincronización bot → calendario

La integración ya está en el código, pero **no se ha conectado ni probado
con un calendario real**. PostgreSQL sigue siendo la fuente de verdad. Al crear,
mover o cancelar una cita, guarda un trabajo durable en la misma transacción. El
worker envía cambios en orden por cita, con ID de evento estable y reintentos
limitados. Cada barbero tiene un color. No se incluyen teléfonos ni se invita a
clientes. Editar un evento en Google no cambia ni bloquea citas del bot.

Para activarla en Railway, configura en ambos servicios el mismo calendario,
ID, cuenta de servicio y colores. Sigue la [guía de conexión](google-calendar.md).
La cuenta de servicio necesita poder editar el calendario y ver los eventos privados.
Guarda el JSON de la cuenta únicamente como secreto en Railway. Mantén
`GOOGLE_CALENDAR_ENABLED=false` hasta verificar permisos.

Los colores deben tener las llaves exactas de `BARBERS` y un ID de color
distinto entre 1 y 11 por persona. No renombres barberos ya sincronizados sin
plan para migrar sus eventos.

Comandos operativos, desde el worker y con las mismas variables:

- `python -m app.google_calendar_sync --check-config` revisa los parámetros de
  Calendar sin contactar a Google. Los tres comandos de comprobación usan
  variables de entorno explícitas y omiten el archivo local `.env`.
- `python -m app.google_calendar_sync --check-read` comprueba nombre, permisos
  y zona horaria sin solicitar detalles de citas.
- `python -m app.google_calendar_sync --test-write` crea, modifica y elimina un
  evento privado temporal del calendario dedicado.
- `python -m app.google_calendar_sync --enqueue-existing`: encola citas futuras
  activas que existían antes de habilitar Calendar.
- `python -m app.google_calendar_sync --status`: muestra conteos de trabajos.
- `python -m app.google_calendar_sync --retry-failed`: reintenta fallos tras
  corregir su causa. Los eventos borrados manualmente requieren revisión.

Los trabajos guardan el calendario original; si cambia `GOOGLE_CALENDAR_ID`,
se detienen en vez de redirigirse a otro calendario. No hay sincronización de
Google hacia el bot.

Primera etapa: bot → Google Calendar. Editar en Google no modificará reservas
ni bloqueará horarios en el bot hasta implementar expresamente esa dirección.
Un solo calendario compartido muestra todas sus citas a quienes tienen acceso;
los colores no crean permisos por barbero.

## Prueba aislada en Linux

La acción `Red Level Docker` construye una sola imagen por subida a
`red-level-revival`. Usa `compose.smoke.yml` con datos ficticios, una red
interna sin puertos publicados y bases temporales. Verifica el puerto 8765,
las dos rutas de salud, el challenge, la firma del webhook y un trabajo
sin mensajes pendientes. No necesita secretos ni acceso a servicios externos.
El resultado corresponde al commit probado y no acredita el entorno de Railway.

## Verificación de un despliegue futuro

Los resultados de la revisión local y sus límites están registrados en
`docs/13-auditoria-red-level.md`. No sustituyen las siguientes pruebas de despliegue:

- Ejecutar `python -m pytest -q` y revisar `docs/06-checklist-pre-lanzamiento.md`.
  Registrar las limitaciones; los tests con SQLite/fakeredis no prueban los
  servicios reales ni el acceso al modelo.
- Comprobar build Docker con Python 3.11 y arranque sin errores de configuración.
- Crear tablas en la base nueva mediante el arranque existente; no agregar
  comandos de borrado ni una migración histórica al pre-deploy.
- Confirmar SHA idéntico en web/worker, `GET /health` 200, `GET /ready` 200
  y worker escuchando `agente-whatsapp` sin errores de PostgreSQL/Redis.
- Mantener HMAC en `/webhook`: una petición sin firma debe rechazarse. El GET
  de verificación debe devolver el challenge con el verify token correcto.
  Evitar que el token de esa comprobación termine en capturas o logs compartidos.
- Con la adaptación y secretos terminados, usar el dominio real del servicio
  web y registrar `https://<dominio-real>/webhook` en la aplicación Meta correcta.
- Comprobar recepción, ejecución de cola y respuesta con destinatarios de prueba
  autorizados para Red Level. No reutilizar los números de prueba del negocio anterior.
- Verificar Calendar por separado con `--check-read`, después `--test-write`
  en el calendario dedicado, y revisar `--status`. HTTP 200 en `/health` no
  demuestra sincronización de citas ni entrega de WhatsApp.

## Referencias de configuración

- [Railway: archivos por servicio](https://docs.railway.com/config-as-code)
- [Railway: campos y precedencia](https://docs.railway.com/config-as-code/reference)
- [Railway: esquema JSON](https://railway.com/railway.schema.json)
- [Google: crear eventos e IDs para evitar duplicados](https://developers.google.com/workspace/calendar/api/guides/create-events)
