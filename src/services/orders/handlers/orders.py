"""API pedidos — Cognito; listar, ver, intervenir (PENDING)."""
from __future__ import annotations

import sys
from pathlib import Path

from aws_lambda_powertools import Logger, Tracer
from aws_lambda_powertools.event_handler import APIGatewayHttpResolver
from aws_lambda_powertools.event_handler.exceptions import (
    BadRequestError,
    ForbiddenError,
    InternalServerError,
    NotFoundError,
    UnauthorizedError,
)
from aws_lambda_powertools.utilities.typing import LambdaContext

service_root = Path(__file__).resolve().parent.parent
if str(service_root) not in sys.path:
    sys.path.insert(0, str(service_root))

lambda_root = "/var/task"
if lambda_root not in sys.path:
    sys.path.insert(0, lambda_root)

possible_shared_paths = [
    Path("/var/task/shared"),
    service_root / "shared",
]
for path in possible_shared_paths:
    if path.exists() and (path / "database").exists():
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
        break

from services.order_service import (  # noqa: E402
    apply_order_updates,
    fulfill_order,
    get_line_item_featured_images_for_order,
    get_order_for_user,
    get_order_payments_for_user,
    get_order_stats_for_user,
    list_orders_for_user,
    mark_order_ready_for_pickup,
    send_order_invoice,
)
from utils.cognito_order_access import (  # noqa: E402
    INTERVENTION_ROLES,
    READ_ROLES,
    get_user_by_cognito_access_token,
    parse_bearer_authorization,
)

logger = Logger()
tracer = Tracer()
app = APIGatewayHttpResolver()
def _headers_dict() -> dict[str, str]:
    raw = app.current_event.headers
    if not raw:
        return {}
    return {str(k): (v if v is not None else "") for k, v in raw.items()}


def _require_reader() -> dict:
    h = _headers_dict()
    token = parse_bearer_authorization(h)
    if not token:
        raise UnauthorizedError("Se requiere Authorization: Bearer con access token")
    try:
        user = get_user_by_cognito_access_token(token)
    except PermissionError as e:
        raise UnauthorizedError(str(e))
    if user.get("role") not in READ_ROLES:
        raise UnauthorizedError("Sin permisos para ver pedidos")
    return user


@app.get("/api/v1/orders")
@tracer.capture_method
def list_orders():
    try:
        user = _require_reader()
        params = app.current_event.query_string_parameters or {}
        try:
            limit = int(params.get("limit", "50"))
            offset = int(params.get("offset", "0"))
        except ValueError as e:
            raise BadRequestError("limit y offset deben ser enteros") from e
        status = params.get("status")
        if status and status not in ("PENDING", "CLOSED"):
            raise ValueError("status debe ser PENDING o CLOSED")
        # Alcance: usuario Cognito + user_companies (user["order_company_ids"]).
        # company_id en query es opcional (refinar); no hace falta para filtrar por empresas asignadas.
        company_id = params.get("company_id")
        q_text = params.get("q")
        # ?pickup_date=AAAA-MM-DD → retiros de ese día; ?pickup_date=any → todos los retiros.
        pickup_date = params.get("pickup_date")
        data = list_orders_for_user(
            user,
            limit=limit,
            offset=offset,
            status=status,
            company_id=company_id,
            q_text=q_text,
            pickup_date=pickup_date,
            source=params.get("source"),
        )
        return {"statusCode": 200, "message": "OK", "data": data}
    except UnauthorizedError:
        raise
    except ValueError as e:
        raise BadRequestError(str(e))
    except Exception:
        logger.exception("Error listando pedidos")
        raise InternalServerError("Error listando pedidos")


@app.get("/api/v1/orders/stats")
@tracer.capture_method
def order_stats():
    try:
        user = _require_reader()
        data = get_order_stats_for_user(user)
        return {"statusCode": 200, "message": "OK", "data": data}
    except UnauthorizedError:
        raise
    except Exception:
        logger.exception("Error obteniendo estadísticas de pedidos")
        raise InternalServerError("Error obteniendo estadísticas de pedidos")


@app.get("/api/v1/orders/<order_id>/line-images")
@tracer.capture_method
def order_line_images(order_id: str):
    try:
        user = _require_reader()
        data = get_line_item_featured_images_for_order(user, order_id)
        if data is None:
            raise NotFoundError("Pedido no encontrado")
        return {"statusCode": 200, "message": "OK", "data": data}
    except UnauthorizedError:
        raise
    except NotFoundError:
        raise
    except Exception:
        logger.exception("Error obteniendo imágenes de líneas")
        raise InternalServerError("Error obteniendo imágenes de líneas")


@app.get("/api/v1/orders/<order_id>/payments")
@tracer.capture_method
def order_payments(order_id: str):
    try:
        user = _require_reader()
        data = get_order_payments_for_user(user, order_id)
        if data is None:
            raise NotFoundError("Pedido no encontrado")
        return {"statusCode": 200, "message": "OK", "data": data}
    except (UnauthorizedError, NotFoundError):
        raise
    except Exception:
        logger.exception("Error obteniendo los pagos del pedido")
        raise InternalServerError("Error obteniendo los pagos del pedido")


@app.get("/api/v1/orders/<order_id>")
@tracer.capture_method
def get_order(order_id: str):
    try:
        user = _require_reader()
        data = get_order_for_user(user, order_id)
        if not data:
            raise NotFoundError("Pedido no encontrado")
        return {"statusCode": 200, "message": "OK", "data": data}
    except UnauthorizedError:
        raise
    except NotFoundError:
        raise
    except Exception:
        logger.exception("Error obteniendo pedido")
        raise InternalServerError("Error obteniendo pedido")


@app.patch("/api/v1/orders/<order_id>")
@tracer.capture_method
def patch_order(order_id: str):
    try:
        user = _require_reader()
        body = app.current_event.json_body
        if not isinstance(body, dict):
            body = {}
        data = apply_order_updates(user, order_id, body)
        return {"statusCode": 200, "message": "OK", "data": data}
    except LookupError as e:
        raise NotFoundError(str(e))
    except PermissionError as e:
        raise ForbiddenError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    except UnauthorizedError:
        raise
    except Exception:
        logger.exception("Error en intervención")
        raise InternalServerError("Error en intervención")


@app.post("/api/v1/orders/<order_id>/send-invoice")
@tracer.capture_method
def send_invoice(order_id: str):
    """Dispara ``orderInvoiceSend`` en Shopify para el pedido dado.

    - Roles: ``SUPERADMIN`` / ``ADMIN`` / ``SALES`` (no ``KPI_VISUALIZERS``).
    - Solo si ``internal_status === 'PENDING'``.
    - Cuerpo opcional ``{ email: { to, from, subject, customMessage, bcc, replyTo } }``
      (todos los campos opcionales). Sin cuerpo, Shopify usa el email del pedido y
      la plantilla por defecto.
    """
    try:
        user = _require_reader()
        if user.get("role") not in INTERVENTION_ROLES:
            raise ForbiddenError("Sin permiso para enviar la factura del pedido")
        body = app.current_event.json_body
        email_payload: dict | None = None
        if isinstance(body, dict):
            raw_email = body.get("email")
            if isinstance(raw_email, dict):
                email_payload = {
                    k: v
                    for k, v in raw_email.items()
                    if k in ("to", "from", "subject", "customMessage", "bcc", "replyTo")
                    and v not in (None, "")
                }
                if not email_payload:
                    email_payload = None
        data = send_order_invoice(user, order_id, email=email_payload)
        return {"statusCode": 200, "message": "OK", "data": data}
    except LookupError as e:
        raise NotFoundError(str(e))
    except PermissionError as e:
        raise ForbiddenError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    except UnauthorizedError:
        raise
    except ForbiddenError:
        raise
    except Exception:
        logger.exception("Error enviando invoice del pedido")
        raise InternalServerError("Error enviando invoice del pedido")


@app.post("/api/v1/orders/<order_id>/fulfill")
@tracer.capture_method
def fulfill(order_id: str):
    """Prepara el pedido: crea un fulfillment en Shopify para todos los FulfillmentOrders abiertos."""
    try:
        user = _require_reader()
        if user.get("role") not in INTERVENTION_ROLES:
            raise ForbiddenError("Sin permiso para preparar el pedido")
        body = app.current_event.json_body
        notify_customer = False
        if isinstance(body, dict):
            nc = body.get("notify_customer")
            if isinstance(nc, bool):
                notify_customer = nc
        data = fulfill_order(user, order_id, notify_customer=notify_customer)
        return {"statusCode": 200, "message": "OK", "data": data}
    except LookupError as e:
        raise NotFoundError(str(e))
    except PermissionError as e:
        raise ForbiddenError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    except UnauthorizedError:
        raise
    except ForbiddenError:
        raise
    except Exception:
        logger.exception("Error preparando pedido")
        raise InternalServerError("Error preparando pedido")


@app.post("/api/v1/orders/<order_id>/ready-for-pickup")
@tracer.capture_method
def ready_for_pickup(order_id: str):
    """Retiro en tienda: marca el pedido como listo para retirar (Shopify avisa al cliente)."""
    try:
        user = _require_reader()
        if user.get("role") not in INTERVENTION_ROLES:
            raise ForbiddenError("Sin permiso para preparar el pedido")
        data = mark_order_ready_for_pickup(user, order_id)
        return {"statusCode": 200, "message": "OK", "data": data}
    except LookupError as e:
        raise NotFoundError(str(e))
    except PermissionError as e:
        raise ForbiddenError(str(e))
    except ValueError as e:
        raise BadRequestError(str(e))
    except UnauthorizedError:
        raise
    except ForbiddenError:
        raise
    except Exception:
        logger.exception("Error marcando el pedido como listo para retiro")
        raise InternalServerError("Error marcando el pedido como listo para retiro")


def lambda_handler(event: dict, context: LambdaContext):
    return app.resolve(event, context)
