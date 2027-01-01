# Auditoría de preparación de Red Level Barber

Revisión: 8–28 de noviembre de 2026. Base revisada:
`ee8b0d87a751c173396a1137923f54a9be4b0e58`.
Las correcciones y la integración de Google Calendar se prepararon en la rama
`red-level-revival`. Su publicación no acredita un despliegue en Railway.

## Fallos corregidos

1. **Datos heredados activados por omisión.** `BARBERS=[]` reactivaba el directorio
   anterior y la ausencia de turnos abría 09:00–20:00. Ahora ambos datos deben
   configurarse explícitamente; las variables de contactos antiguos se ignoran.
2. **Precios y reglas incrustados en herramientas.** Un aviso de «datos pendientes»
   en el prompt no impedía reservar con el catálogo anterior. `SERVICES`,
   `BUSINESS_TIMEZONE` y `CANCELLATION_NOTICE_MINUTES` ahora gobiernan las operaciones.
   `BUSINESS_CONFIG_CONFIRMED=false` mantiene la atención pausada hasta la revisión
   del operador. El control existe tanto en la cola como en las herramientas.
3. **Respuestas y avisos antiguos durante una pausa.** Se evita reenviar una
   confirmación guardada o despachar avisos pendientes mientras falta configuración.
   El cliente recibe un aviso claro, sin consultar al modelo. Las bajas de avisos
   siguen funcionando incluso sin zona horaria configurada.
4. **Precio de citas existentes calculado con el catálogo actual.** Las nuevas
   citas guardan `price_mxn`. Un cambio de precio entre propuesta y aceptación exige
   otra confirmación. Las citas históricas sin precio guardado no muestran un precio
   inventado. La columna se agrega sin borrar filas ni tablas.
5. **Zona horaria fija.** Fecha actual, citas, propuestas y retención usan la zona
   confirmada del negocio, con persistencia UTC. Se rechazan horas locales ambiguas
   o inexistentes y servicios cuya duración cruce un cambio de horario. Se puede
   consultar el día completo aunque la transición ocurra a medianoche.
   La migración histórica sigue interpretando
   los datos antiguos en su zona original, nunca en la del negocio nuevo.
6. **Entradas malformadas que podían provocar errores de webhook.** Se ignoran
   tipos de mensaje inválidos; los identificadores de recibos deben caber en un
   entero de base de datos; se limita explícitamente la profundidad del JSON.
   La firma HMAC y el límite de tamaño siguen activos.
7. **Información de configuración en errores.** Pydantic oculta los valores de
   entrada en su representación de errores y SQLAlchemy oculta parámetros de
   consultas en errores. Esto reduce exposición; no sustituye el manejo seguro de
   secretos ni garantiza que cualquier log de dependencias esté redactado.

## Validación local

- La última revisión con Python 3.11 pasó **439 pruebas en 50.24 s**.
  Incluye confirmaciones según la acción, permisos de Calendar sin exportación,
  horarios vacíos y detección de un worker inactivo.
- Ruff (`ruff check app tests`), formato (`ruff format --check app tests`),
  `uv lock --check`, compilación (`compileall`) y `git diff --check`: aprobados.
- La integración de Calendar tiene pruebas simuladas para alta y cambios,
  cancelación, reintento tras timeout, orden, evento remoto ajeno, rollback y
  prueba temporal de escritura.
- Las pruebas usan SQLite/fakeredis, simulaciones de Google y bloquean HTTP y
  llamadas reales al modelo; no envían mensajes ni crean eventos en calendarios reales.

## Pendientes que estos tests no resuelven

- Build Docker y arranque en Linux: Docker Desktop no tiene daemon
  disponible en este entorno. La prueba de la imagen debe ejecutarse en Railway
  o con Docker operativo antes de habilitar clientes. La suite de Python 3.11
  se ejecutó en Windows; eso no acredita el contenedor ni los servicios remotos.
- Conexiones y concurrencia reales de PostgreSQL/Redis, worker continuo y recepción
  del webhook en el nuevo proyecto. `/ready` verifica dependencias, perfil de
  negocio y señal reciente del worker. La prueba aislada de Docker exige además
  que el worker complete un trabajo. Ninguna acredita la entrega por Meta.
- Credenciales y acceso al modelo elegido. Se conserva `OPENAI_MODEL`; no se
  comprobó su disponibilidad mediante una solicitud facturable.
- Datos confirmados del negocio y canales de atención: turnos, catálogo, duración,
  zona horaria, políticas, contactos, ubicación, pagos y aviso de privacidad.
- Prueba real de WhatsApp con destinatarios autorizados de Red Level. Verificar
  texto, botones, reserva, cambio, cancelación y aviso al barbero; mantener
  `AUTOMATIC_NOTICES_ENABLED=false` hasta comprobar las plantillas necesarias.
- Google Calendar tiene sincronización local bot → Calendar, pero aún no está
  conectada ni probada contra una cuenta real. Faltan permisos, credenciales y
  configuración del calendario dedicado en Railway.
- El envío a Meta no es exactamente una vez: una caída después de la aceptación
  remota y antes de guardar el resultado puede producir duplicados. Los reintentos
  y estados inciertos están cubiertos localmente, pero requieren observación real.
- La clasificación por IA puede equivocarse con lenguaje nuevo. Las pruebas con
  respuestas simuladas comprueban los controles del servidor, no garantizan todas
  las respuestas futuras del modelo. Las acciones conservan autorización y
  confirmación fuera del prompt.

No se modificó `.env` ni se hizo commit, push o despliegue en esta revisión.
Antes de publicar `main`, comprobar que no siga activando despliegues del proyecto
anterior. El proyecto y los datos de Red Level deben permanecer independientes.
