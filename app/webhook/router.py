import logging

from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.messaging_window import process_customer_windows
from app.queue.tasks import buffer_inbound
from app.webhook.normalize import extract_text_messages
from app.webhook.receipts import process_opt_out, process_receipts
from app.webhook.signature import is_valid_signature

logger = logging.getLogger(__name__)
router = APIRouter()
MAX_WEBHOOK_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 64


def _within_depth_limit(payload) -> bool:
    # Iterative validation also works on Python versions whose JSON parser
    # accepts nesting deeper than the normal Python recursion limit.
    stack = [(payload, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            return False
        if isinstance(value, dict):
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)
    return True


@router.get("/webhook")
def verify(request: Request) -> Response:
    settings = get_settings()
    params = request.query_params
    if (
        params.get("hub.mode") == "subscribe"
        and bool(params.get("hub.challenge"))
        and params.get("hub.verify_token") == settings.meta_webhook_verify_token
    ):
        return Response(content=params.get("hub.challenge", ""), media_type="text/plain")
    return Response(status_code=403)


@router.post("/webhook")
async def receive(request: Request) -> Response:
    """Valida la firma y encola. No llama al LLM acá — ver docs/01-arquitectura.md
    sobre por qué la separación receptor/worker no es opcional."""
    settings = get_settings()
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_WEBHOOK_BYTES:
            return Response(status_code=413)
        chunks.append(chunk)
    raw_body = b"".join(chunks)
    signature = request.headers.get("x-hub-signature-256")

    if not is_valid_signature(raw_body, signature, settings.meta_app_secret):
        logger.warning("firma inválida en webhook entrante")
        return Response(status_code=401)

    try:
        import json

        payload = json.loads(raw_body)
    except (ValueError, RecursionError):
        logger.warning("payload JSON inválido en webhook")
        return Response(status_code=400)
    if not isinstance(payload, dict) or not _within_depth_limit(payload):
        return Response(status_code=400)
    await run_in_threadpool(process_receipts, payload)
    await run_in_threadpool(process_opt_out, payload)
    await run_in_threadpool(process_customer_windows, payload)
    for message in extract_text_messages(
        payload, phone_number_id=settings.whatsapp_phone_number_id
    ):
        await run_in_threadpool(
            buffer_inbound,
            message["wa_id"],
            message["message_id"],
            message["text"],
            kind=message.get("kind", "text"),
        )

    return Response(status_code=200)
