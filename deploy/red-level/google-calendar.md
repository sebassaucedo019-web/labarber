# Google Calendar para Red Level Barber

Usa un calendario normal dedicado al negocio. PostgreSQL mantiene las citas
y el worker publica sus cambios en Google. Una edición en Google no cambia
las reservas ni bloquea horarios en WhatsApp. Todas las personas que tengan
acceso a los detalles podrán ver las citas de todos los barberos. Los colores
solo distinguen a cada uno visualmente.

## Preparación de Google

1. Desde la cuenta del negocio, abre [Google Calendar](https://calendar.google.com/).
   En **Otros calendarios**, pulsa **+** y **Crear un calendario**. Usa el nombre
   **Red Level Barber** y selecciona la zona horaria confirmada de la sucursal.
   Si ya existe un calendario exclusivo, revisa su nombre y reutiliza su ID.
   Mantén desactivado el acceso público. [Ayuda de Google](https://support.google.com/calendar/answer/37095?hl=es).
2. En el proyecto de Google Cloud exclusivo de Red Level, habilita la
   [API de Google Calendar](https://console.cloud.google.com/apis/library/calendar-json.googleapis.com).
   Crea una [cuenta de servicio](https://console.cloud.google.com/iam-admin/serviceaccounts)
   para el bot sin roles administrativos ni delegación de dominio.
3. En **Configuración y uso compartido** del calendario, comparte únicamente
   ese calendario con el correo de la cuenta de servicio. Elige **Hacer cambios y
   ver todos los detalles de los eventos** o su equivalente de edición de eventos
   privados. No hace falta permitir que gestione el uso compartido.
   [Guía de permisos de Google](https://support.google.com/calendar/answer/37082?hl=es).
4. En **Integrar el calendario** copia el ID del calendario. Evita la URL pública,
   el correo personal y la dirección privada iCal. Guarda el JSON de la cuenta
   de servicio como secreto en Railway. Usa el flujo de
   [claves de servicio de Google](https://docs.cloud.google.com/iam/docs/keys-create-delete)
   solo si tu organización lo permite. Mantén la clave fuera del repositorio,
   los chats, las capturas, las líneas de comandos y los registros.

## Variables de Railway

Aplica la misma configuración al web y al worker del proyecto de Red Level.
Conserva `GOOGLE_CALENDAR_ENABLED=false` y `AUTOMATIC_NOTICES_ENABLED=false` durante las pruebas.

| Variable | Valor |
| --- | --- |
| `BUSINESS_NAME` | Red Level Barber. El nombre del calendario debe coincidir para autorizar la escritura. |
| `GOOGLE_CALENDAR_ID` | ID del calendario dedicado. |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | JSON completo y válido de la cuenta de servicio como secreto. Conserva las secuencias de escape de la clave. |
| `BUSINESS_TIMEZONE` | Zona IANA confirmada de la barbería. |
| `BARBERS` | Personal y turnos confirmados según la [guía de despliegue](README.md). |
| `GOOGLE_CALENDAR_COLORS` | Objeto JSON con los nombres exactos de BARBERS y valores de texto distintos del 1 al 11. Ejemplo de formato ficticio `{"Persona A":"7","Persona B":"11"}`. |

## Comprobación antes de activar

Desde el entorno del worker ejecuta por orden los siguientes comandos.
No cargan el archivo local `.env` ni necesitan credenciales de Meta, OpenAI o PostgreSQL.

```sh
python -m app.google_calendar_sync --check-config
python -m app.google_calendar_sync --check-read
python -m app.google_calendar_sync --test-write
```

- El primero revisa la estructura local. Si faltan nombres o colores, puedes
  probar los permisos mientras los confirmas. No actives aún la sincronización.
- El segundo pide solo metadatos. Comprueba `role=writer`, `name_matches_business=true`
  y `timezone_matches=true`. Si la zona aún no se configuró, el valor será `null`.
- El último crea, cambia y borra un evento temporal privado que deja la hora libre,
  sin invitados ni recordatorios. Comprueba `test_event_deleted=true`.
  Si aparece `test_event_cleanup_failed`, revisa manualmente el evento de prueba.

## Activación

Una vez validados el negocio, los permisos y los colores, habilita
`GOOGLE_CALENDAR_ENABLED=true` en ambos servicios con el mismo commit.
La atención requiere además la configuración comercial confirmada.
Con una cita de prueba autorizada, comprueba fecha, duración y color en Google.
Reagenda la misma cita y confirma que solo queda un evento. Cancélala desde
el bot y verifica que desaparece. Mantén los avisos automáticos apagados.

Usa `python -m app.google_calendar_sync --status` para revisar los trabajos.
Si existen citas futuras anteriores a la activación, ejecuta
`python -m app.google_calendar_sync --enqueue-existing` en el proyecto de Red Level.
Tras corregir un fallo de permisos usa `python -m app.google_calendar_sync --retry-failed`.
Nunca cambies el ID para reenviar citas de otro negocio.
