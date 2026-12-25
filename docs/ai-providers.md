# AI providers and model selection

Tenant administrators manage AI connections in **AI 供应商**. Use a service
template or choose one of the three compatible templates for your own API root.
There are four text protocols available: OpenAI Chat Completions, OpenAI
Responses, Anthropic Messages, and Google Gemini. Enter an API root such as
`https://models.example.com/v1`. The connection section shows the full request
paths. Image generation and editing use the provider's OpenAI Images endpoints.

## Connections and models

- Add multiple instances of a template, choose a region where offered, rename a
  provider in its title, duplicate its configuration, or set its icon. The
  bundled names, model metadata, and routes are from the MIT-licensed
  `@oh-my-pi/pi-catalog` 18.14.0 snapshot. To refresh it, extract the npm package
  and run `node scripts/import-ai-provider-catalog.mjs <package-directory>`.
- Enter the key, then leave the field or press Enter to save it. The model
  directory initially uses the built-in catalog when available and attempts its
  first external fetch when the new connection is ready. **重新拉取** retries or
  updates the list. The status shows its source, last update, and whether
  connection changes require a refresh. A failed refresh retains the saved
  list. Directory requests do not generate model completions.
- In **管理模型**, add or remove models from the list. An unclassified upstream
  model requires explicit addition. New models with no context window require
  a context value before enabling. Existing connections keep their imported
  model behavior. **设置** edits the display name, series, limits,
  capabilities, prices, history budget, and model request headers. Template
  values are shown alongside edits and can be restored by field. Add, update,
  or remove model request headers individually under **高级**. Leaving a saved
  header value blank preserves that value.
- **检测协议** tries all four formats against the saved base address, with one
  request per format. Change the detection model ID if needed. You can adopt a
  successful format while its connection version matches. **检测全部** sends one
  request per enabled model, with at most four running concurrently. Lists of
  more than 20 models require confirmation. Cancellation stops unsent checks.
  In-flight requests may have reached the provider and may incur charges.
- **全部模型** lists enabled models by provider and supports editing and search.
  The **AI 助手** page binds provider/model pairs independently for conversation,
  [vision](ai-vision.md), and [drawing](ai-drawing.md). Groups can override the
  conversation pair. Typed aliases remain supported for existing integrations.
  The provider page lists the capabilities and group overrides that reference
  the connection. Confirming deletion clears and disables the affected
  bindings in the same transaction.

## Credentials and access

Keys and custom request header values are encrypted at rest. A blank key keeps
the stored key at the same API base. Changing the base clears the old key and
custom request headers. To use a deployment-provided environment secret, enter
`env:EXAMPLE`. The deployment process must set
`FULCRUM_AI_PROVIDER_KEY_<tenant_id>_EXAMPLE` for that tenant. The same syntax
works in custom header values. Model-level headers override matching provider
headers. The saved values are never sent back to the browser.

Tenant-owned provider requests validate public HTTP(S) destinations and reject
redirects. Proxy choices use the platform's outbound configuration and approval
rules. The platform should apply public egress rules at any configured forward
proxy. Tenant administrator writes and tests require tenant scope, CSRF, and an
active subscription. A disabled or missing selection cannot borrow another
connection's credentials.

## Upgrade

Back up the database and apply the standard Alembic upgrade before starting
the application. Revision `20261204_0051` adds nullable provider settings
columns and preserves existing encrypted keys, URLs, model lists, and
capability bindings. Downgrading this revision removes the new metadata,
icons, custom headers, and protocol preferences.
