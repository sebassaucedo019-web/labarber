# Red Level Barber WhatsApp Bot

Agente de WhatsApp para atender clientes, consultar servicios, gestionar citas,
reagendar y aplicar la política de cancelación configurada.

Adaptación en curso para **Red Level Barber**. El nombre está confirmado;
catálogo, precios, ubicación, horarios, equipo, contactos y reglas del nuevo
negocio están pendientes. El motor ya no hereda equipo, tarifas ni horarios:
la atención permanece pausada hasta completar y confirmar su configuración.
Los cambios locales no actualizan Railway hasta publicarlos y desplegarlos.

Configurar `BARBERS` (con `hours` explícito), `SERVICES` (precio MXN y duración),
`BUSINESS_TIMEZONE` y `CANCELLATION_NOTICE_MINUTES`; después habilitar
`BUSINESS_CONFIG_CONFIRMED=true`. Antes de eso, el bot devuelve un aviso de
configuración y no usa IA, no registra citas ni despacha avisos del outbox.
`/health` comprueba que el servidor responde. `/ready` exige PostgreSQL, Redis,
el perfil del negocio y un worker activo en la cola `agente-whatsapp`.
Consulta la [guía de despliegue](deploy/red-level/README.md) para interpretar
un 503 y probar la imagen sin contactos ni credenciales del negocio.

`BUSINESS_NAME` controla la marca en saludos, instrucciones del agente,
confirmaciones, avisos al equipo y la página de privacidad.

La interfaz web propia de agenda fue retirada, incluidos panel, acceso web del equipo
y enlaces temporales. El código local ya puede exportar cambios de citas a Google
Calendar desde el worker, pero requiere calendario, permisos y credenciales del
negocio; todavía no está conectado ni verificado en producción.

Se conservan las reservas, roles, horarios, resúmenes del equipo por WhatsApp y
datos existentes, sin borrar tablas. El outbox opera cuando el negocio está configurado;
los recordatorios y avisos de próximo turno mantienen
`AUTOMATIC_NOTICES_ENABLED=false` por defecto.

Configuración y límites actuales: [Operación de citas](docs/waia-integracion.md).
