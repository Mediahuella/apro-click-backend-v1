# Línea de tiempo interna de la cotización

Hilo cronológico, visible solo en el panel (`/quotes`), que mezcla:

- **Comentarios internos** (`COMMENT`): los escribe SALES/ADMIN/SUPERADMIN. Solo su
  autor los edita (queda `edited_at`, el panel muestra «editado»). **No se borran.**
- **Hitos** (`EVENT`): se registran solos cuando cambia una columna seguida de
  `QuoteRequest`, desde cualquier stack (`quotes`, `orders`, scripts).

Tabla `quote_timeline_entries` (migración `037`). Servicio `quotes`.

## Hitos

| `event_type` | Origen | `metadata` |
|---|---|---|
| `quote_created` | derivado de `quote_requests.created_at` (no se guarda) | `{requested_by_name, requested_by_email}` (sin `quote.comment`: SALES lo reescribe como comentario para el cliente) |
| `status_changed` | cambio de `status` | `{from, to}` |
| `apro_ia_status_changed` | cambio de `apro_ia_status` (webhook APRO IA) | `{from, to}` |
| `payment_status_changed` | cambio de `transfer_status` (webhooks de transferencias/créditos) | `{from, to, payment_method}` |
| `draft_order_changed` | cambio de `draft_order_gid` (`to: null` = draft quitado) | `{from, to}` |
| `order_linked` | `order_gid` pasa a tener valor | `{from, to}` |
| `client_comment_sent` | `POST .../comment/send` (se guarda al enviar, con autor) | `{to, message}` |
| `order_linked` (detalle) | además de `{from, to}` trae `order_name` y, si el pedido ya existía al enlazarlo, `financial_status` | |
| `order_payment_changed` | cambio de `shopify_orders.financial_status` del pedido de la cotización (webhooks `orders/*`) | `{order_name, is_pickup, from, to}` |
| `order_fulfillment_changed` | cambio de `shopify_orders.fulfillment_status` (`fulfilled` = despachado o retirado) | `{order_name, is_pickup, from, to}` |
| `order_ready_for_pickup` | `shopify_orders.pickup_ready_at` pasa a tener valor («Listo para retiro») | `{order_name, is_pickup}` |
| `order_snapshot` | derivado: cotización que ya era pedido sin ningún hito de pedido registrado; estado actual del pedido | `{order_name, financial_status, fulfillment_status, is_pickup, pickup_ready_at}` |
| `payment_confirmed` | derivado de `transfer_paid_at`, solo si no hay un `payment_status_changed` registrado (cotizaciones anteriores a la `037`) | `{payment_method}` |

Implementación: listener `before_flush` en `src/shared/database/models/quote_timeline.py`
(`TRACKED_COLUMNS` sobre `QuoteRequest`, `ORDER_TRACKED_COLUMNS` sobre `ShopifyOrder`; el
pedido se asocia a la cotización por `order_gid`, primero en la sesión y si no en la BD). Las columnas seguidas tienen `active_history=True` para conocer
el valor anterior. El autor del hito es el usuario del panel que hizo la acción
(`set_timeline_actor`, que llama `_require_negotiator`); los que vienen de webhooks o
jobs quedan sin autor. Agregar una columna seguida = sumarla a `TRACKED_COLUMNS`,
`active_history=True` en el modelo, `shared:sync` y deploy de `quotes` **y** `orders`.

## Contrato

Todas las rutas: `Authorization: Bearer <access token de Cognito>`, mismo alcance por
empresa que el detalle (un SALES solo ve las cotizaciones de sus empresas; fuera de
ellas, `404`).

### Listar

```
GET /api/v1/quotes/{quote_id}/timeline
Roles:    SUPERADMIN, ADMIN, SALES, KPI_VISUALIZERS
Response: { data: { items: TimelineEntry[] } }   // orden cronológico ascendente
Errores:  401 sin token · 403 rol · 404 cotización inexistente o fuera de alcance
```

```ts
type TimelineEntry = {
  id: string;                    // derivados: "<quote_id>:<event_type>"
  quote_request_id: string;
  kind: "COMMENT" | "EVENT";
  event_type: string | null;     // null en comentarios
  body: string | null;           // texto del comentario
  metadata: Record<string, unknown> | null;
  author: { id: string | null; name: string | null } | null; // null = sistema
  created_at: string;            // ISO 8601
  edited_at: string | null;
  editable: boolean;             // true solo en comentarios del usuario actual
  derived: boolean;              // true = calculado, no guardado
};
```

### Comentar

```
POST /api/v1/quotes/{quote_id}/comments
Roles:    SUPERADMIN, ADMIN, SALES
Payload:  { body: string }        // se recorta; 1–2000 caracteres
Response: 201 { data: TimelineEntry }
Errores:  400 vacío o > 2000 · 401 · 403 · 404
```

### Editar un comentario

```
PATCH /api/v1/quotes/{quote_id}/comments/{comment_id}
Roles:    SUPERADMIN, ADMIN, SALES — y solo el autor del comentario
Payload:  { body: string }
Response: 200 { data: TimelineEntry }  // edited_at se actualiza solo si cambió el texto
Errores:  400 · 401 · 403 (no es el autor) · 404 (comentario inexistente, de otra cotización o es un hito)
```

No hay `DELETE`, por diseño.

### Enviar el comentario para el cliente por correo

```
POST /api/v1/quotes/{quote_id}/comment/send
Roles:    SUPERADMIN, ADMIN, SALES
Payload:  { message: string }     // 1–2000 caracteres; el texto del campo «Comentario para el cliente»
Response: 200 { data: { sent_to: string, entry: TimelineEntry } }
Errores:  400 vacío, > 2000 o sin correo de contacto · 401 · 403 · 404
```

Encola el correo `comentario_cotizacion` (worker `notifications`) a quien pidió la
cotización (`requested_by_email`) o, si no hay —cotización creada desde APRO IA—, al
contacto de la empresa (`_attach_contact`). Lleva el autor, el texto y, si la
cotización ya tiene PDF, el botón al PDF con link firmado. **No** modifica
`quote.comment` ni el PDF (eso sigue siendo «Actualizar cotización»). Cada envío deja
el hito `client_comment_sent`.

## Estado del pedido en el listado y el detalle

`order` del listado/detalle trae además `fulfillment_status`, `is_pickup` y
`pickup_ready_at` (de `shopify_orders`). El panel (`quoteStatusDisplay` en
`lib/utils/quote-status.ts`) muestra en el chip de estado el estado del pedido cuando
la cotización ya lo es: «Pedido por pagar», «Pedido pagado», «Listo para retiro»,
«Despacho parcial», «Pedido despachado»/«Pedido retirado», «Pedido reembolsado» o
«Pedido anulado». «Pago rechazado» (APRO IA) tiene prioridad.
