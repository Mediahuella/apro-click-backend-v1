# Servicio `mcp` — conector MCP remoto de Apro Click

Servidor MCP en línea para consultar la BD de Apro Click y la tienda Shopify desde
claude.ai, Claude Desktop, Claude Code, Cursor, Codex u otro cliente MCP.

- **Acceso:** usuarios de Cognito de Apro Click con rol **SUPERADMIN, ADMIN o MCP**
  («Conector IA»: solo usa el conector, el panel le niega el login) y estado `ACTIVE` o
  `PENDING`. El resto de los roles no puede iniciar sesión. Desactivar a alguien en el
  panel le corta el acceso en menos de un minuto.
- **Login propio** con la gráfica de los correos de Apro Click (`services/login_page.py`):
  ingresar, crear la clave en el primer ingreso (desafío `NEW_PASSWORD_REQUIRED`, así un
  usuario MCP termina el alta sin pasar por el panel) y restablecer la clave con código
  por correo (`forgot_password` con `ClientMetadata {"origen": "mcp"}`, que el trigger
  CustomMessage del stack `auth` usa para adaptar el texto). Tras el primer ingreso, un
  usuario `PENDING` pasa a `ACTIVE` con la función `mcp_activar_usuario` (ver abajo).
- **Solo lectura:** la BD se consulta con el rol `aproclick_mcp_ro` (solo `SELECT`, sin
  acceso a `shopify_app_installations`) y la Admin API de Shopify solo acepta queries.
- **Producción:** el stage `dev` atiende la tienda y la BD reales.

## Conectarse

URL del endpoint (stage `dev` = producción): **`https://aproclick-api.mediahuella.com/mcp`**
(dominio propio servido por el stack `gateway`, CloudFront). La URL execute-api del
stack sigue respondiendo, pero el `issuer` OAuth es el dominio: conectar siempre por él.
En todos los clientes, al conectar se abre el navegador con el login de Apro Click.

| Cliente | Cómo |
|---|---|
| claude.ai / Claude Desktop | Configuración → Conectores → Agregar conector personalizado → pegar la URL |
| Claude Code | `claude mcp add --transport http aproclick <URL>` y luego `/mcp` → Authenticate |
| Cursor | `~/.cursor/mcp.json`: `{"mcpServers": {"aproclick": {"url": "<URL>"}}}` |
| Codex CLI | `codex mcp add aproclick --url <URL>` y `codex mcp login aproclick` |

## Herramientas

`esquema_bd`, `consultar_sql` (una sola consulta `SELECT`/`WITH`/`EXPLAIN`, máx. 500
filas, 15 s), `buscar_empresas`, `ver_empresa`, `listar_cotizaciones`, `ver_cotizacion`,
`listar_pedidos`, `shopify_graphql` (solo queries), `shopify_buscar_productos`,
`shopify_ver_pedido`, `shopify_ver_empresa`. Código en `services/tools.py`.

## Arquitectura

- Lambda con **AWS Lambda Web Adapter** que corre uvicorn (`run.sh`) con la app ASGI de
  `handlers/app.py` (SDK `mcp`, `FastMCP`, Streamable HTTP sin estado y respuestas JSON).
- **OAuth 2.1 propio** (`services/oauth_provider.py`), porque Cognito no soporta el
  registro dinámico de clientes que usan los clientes MCP: `/register`, `/authorize`,
  `/token`, `/revoke` y `/.well-known/*` los publica el SDK; `/login` es la página propia
  que valida usuario y clave con Cognito (`admin_initiate_auth`, como el panel) y el rol en
  `users`. Los tokens son opacos (access 1 h, refresh 30 días con rotación) y en DynamoDB
  (`apro-click-<stage>-mcp-oauth`, TTL) solo queda su SHA-256.
- **Única escritura en la BD:** `public.mcp_activar_usuario(uuid)` (SECURITY DEFINER,
  creada por `scripts/crear_rol_mcp_readonly.py`): pasa un usuario SUPERADMIN/ADMIN/MCP de
  `PENDING` a `ACTIVE` y nada más. El conector la llama en una transacción propia
  `READ WRITE`; el rol sigue sin `UPDATE` sobre ninguna tabla.
- Auditoría: cada llamada queda en CloudWatch (`tool=… usuario=… args=…`), sin resultados.

## Variables (`backend-v1/.env`)

| Variable | Uso |
|---|---|
| `MCP_DATABASE_URL` | **Obligatoria.** URL con el rol `aproclick_mcp_ro`; la crea `scripts/crear_rol_mcp_readonly.py --apply` |
| `MCP_SHOPIFY_ADMIN_TOKEN` | Recomendada: token de una app personalizada solo con scopes `read_*`. Si falta se usa `SHOPIFY_ADMIN_TOKEN` |
| `SHOPIFY_SHOP`, `SHOPIFY_API_VERSION` | Tienda y versión de la Admin API |
| `MCP_PUBLIC_BASE_URL` | URL pública = `issuer` OAuth: `https://aproclick-api.mediahuella.com` (también el valor por defecto) |

## Deploy y pruebas

```bash
python3 scripts/crear_rol_mcp_readonly.py --apply   # una vez (o para rotar la clave)
python3 scripts/crear_rol_mcp_readonly.py --apply --sin-rotar   # reaplicar permisos/función sin tocar la clave
npm run shared:sync
python3 scripts/deploy_service.py mcp
cd src/services/mcp && uv run --with "mcp>=1.30,<2" --with psycopg2-binary --with pytest --with boto3 python -m pytest tests
```

Al pasar al dominio propio, cambiar `MCP_PUBLIC_BASE_URL` en `.env` y redeployar: es el
`issuer` OAuth y los clientes ya conectados deberán volver a autenticarse.
