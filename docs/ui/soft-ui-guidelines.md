# Fulcrum UI guidelines

This is the visual and interaction contract for tenant and platform administration,
authentication and public pages. Use it with [the shared development contract](../../AGETNS-DEV.md).
The current design uses a compact **Glisse-derived Liquid Glass** interface (ported from
the MIT-licensed Apple iOS 26 / macOS Tahoe Liquid Glass architecture to Jinja2 SSR and
vanilla CSS/JS): layered atmospheric backdrops, translucent frosted surfaces, optical
specular rims, capsule controls, automatic Light/Dark mode (`prefers-color-scheme` +
`data-theme`) and restrained indigo brand accents.

**Avoid unnecessary secondary labels and descriptions. Let the layout do the explaining.**

Use grouping, alignment, spacing and hierarchy to communicate relationships.
Remove redundant subtitles, badges, English kickers and helper text. Keep essential
field labels, status/error feedback and warnings for consequential actions.

## Shared implementation

| Need | Existing component |
| --- | --- |
| Tenant / platform page | [base.html](../../app/templates/base.html) / [platform_base.html](../../app/templates/platform_base.html) |
| Authentication | [auth_base.html](../../app/templates/auth_base.html), [_auth_fields.html](../../app/templates/_auth_fields.html) |
| Public marketing | [marketing_base.html](../../app/templates/marketing_base.html), [marketing_home.html](../../app/templates/marketing_home.html) |
| Plugin settings | [_plugin_config_form.html](../../app/templates/_plugin_config_form.html) |
| Group configuration | [_config_card.html](../../app/templates/_config_card.html), [_chatroom_plugin_card.html](../../app/templates/_chatroom_plugin_card.html) |
| Liquid Glass optical engine | [glisse-engine.js](../../app/static/js/glisse-engine.js) (specular rims, Chromium Snell refraction, spring press, sliding segment indicator, theme manager) |
| Toasts and dialogs | [toast.js](../../app/static/js/toast.js) (`appToast`), [dialog.js](../../app/static/js/dialog.js) (`appDialog`, `data-confirm-*`) |
| Switches, selects and pending actions | [switches.js](../../app/static/js/switches.js), [select.js](../../app/static/js/select.js), [action-feedback.js](../../app/static/js/action-feedback.js) |
| Tokens and component styles | [glisse.css](../../app/static/css/glisse.css), [style.css](../../app/static/css/style.css), [icons.css](../../app/static/css/icons.css), [fonts.css](../../app/static/css/fonts.css) |

Use existing `btn`, `ui-switch`, `lg-glass`, configuration, table, status and modal classes.
Add necessary styles beside their component rules, scoped to that component.
Do not append permanent override layers, reintroduce old style aliases, add a
second navigation system or install another UI/chart framework. Browser-native
`alert`, `confirm` and `prompt` are replaced by the shared dialog controls.
A settings-only plugin uses the generated form rather than a separate page.

### Three-tier Liquid Glass hierarchy

- **L1 Optical Glass (`.lg-glass` + `glisse-engine.js`)**: Floating topbar capsules, popovers, dropdown menus, native `<dialog>` modals/alerts, floating toasts, circular icon controls and marketing hero lenses. Receives Canvas specular rim maps (`--lg-rim`), Chromium live-backdrop Snell refraction with chromatic dispersion (`--lg-filter`), and damped-spring press feedback (`--lg-x`/`--lg-y`).
- **L2 Frosted Surface (`.page-section`, `.panel`, `.metric-band`, `.plugin-card`, `.gf-card`)**: Translucent `--lg-surface` frost (`blur(16–18px) saturate(1.45)`) with hairline borders and top specular highlight. Stays still while reading; never stacks heavy glass inside glass (`[data-within]` flattens nested controls automatically).
- **L3 High-Legibility Content**: Dense tables, code blocks, logs (dark monospace canvas) and scannable graphics. **QR codes, payment codes and CAPTCHA images MUST preserve solid `#ffffff` backgrounds and exact aspect ratios in both Light and Dark modes.**

## Visual values

Reference `--lg-*` and bridged Fulcrum CSS variables instead of copying literal colors into new styles.

| Role | Light / Dark tokens (`glisse.css`) |
| --- | --- |
| Ambient canvas & backdrop | `.lg-ambient-backdrop[data-glisse-backdrop]` over `--bg` (`#eef2fa` light / `#0c101b` dark) |
| L1 / L2 translucent glass | `--lg-glass`, `--lg-surface`, `--lg-surface-elevated`, `--lg-field-glass`, `--lg-within` |
| Heading / body / supporting text | `--text` (`#162033` / `#f1f5ff`), `--text-soft`, `--muted` (`--lg-muted`) |
| Brand / primary action / switch on | `--lg-fill` / `--primary` (`#5558ee` / `#7c82ff`), `--lg-on` (`#34c759` / `#30d158`), `--lg-destructive` (`#dc354b` / `#ff4f64`) |
| Hairline borders & specular rims | `--border` / `--lg-edge`, `--border-strong`, `--lg-surface-edge`, `--lg-rim-shine` |
| Status | `--success`, `--info`, `--warning`, `--danger` with translucent `-soft` surfaces calibrated for both themes |
| Surface / control / pill radii | `--radius-xl` 26px / `--radius-lg` 22px / `--radius-md` 16px / `--radius-sm` 12px / `999px` capsules |
| Elevation / motion / focus | `--shadow-card`, `--shadow-soft`, `--ease-out` `cubic-bezier(0.22, 1, 0.36, 1)`, `--lg-ring` |
| Admin content width | `--content-width` 1600px; desktop side padding 24px |

Appearance follows `prefers-color-scheme` by default and supports explicit switching via
`data-theme="light" | "dark"` persisted in `localStorage("fulcrum-theme")` with a pre-paint
inline script in `<head>`. Under `prefers-reduced-transparency: reduce` and
`prefers-contrast: more`, glass degrades automatically to solid opaque surfaces with high-contrast outlines.

Use the self-hosted Albert Sans / Noto Sans SC fonts. Chinese body weight is 400;
headings use 600–680 with `-0.02em` tracking. Prefer `tabular-nums` for comparable numbers. Do not fetch
remote fonts or shrink body text to create density; keep console above-the-fold text at `>= 13px`.

| Text | Desktop | Mobile |
| --- | --- | --- |
| Admin page title | 28px | 24px |
| Section title | 17px | 17px |
| Key metric | 32px | 26px |
| Body | 14px, line-height 1.6 | 15px, line-height 1.6 |
| Field/table label & meta | 13px | 13–14px |
| Supporting information | 12–13px | 12–13px |
| Login title | 30px | 26px |
| Marketing title | 64px | 44–48px |

Use the stronger primary color for white-text actions. Status and chart legends
need text as well as color. Target at least 4.5:1 contrast for ordinary text.
Keep data surfaces still; interactive controls use explicit property transitions
(`160ms–200ms` `--ease-out`, never `transition: all`) and may rise at most 1–2px on hover,
with active/focus/disabled states and no layout shift. Respect reduced motion.

## Layout and content

- Prefer 16–20px section gaps and 18–20px surface padding. Form fields use
  14–16px gaps and 6px between label and input. Public sections may use about
  64px spacing; public content width is 1200px and the auth shell about 1040px.
- Keep the floating glass top bar (`min-height: 58px` capsule with a prominent brand wordmark `700`, theme toggle button and account menu), one page `h1` without decorative eyebrow/kicker prefixes, nearby primary action or plain `.page-meta`, and about 20px before the content.
  Secondary navigation uses a capsule segmented control (`.section-tabs`) with a spring-gliding indicator that wraps naturally without horizontal scrolling. Platform and tenant navigation retain their distinct responsibilities.
- Public marketing, pricing, developer documentation, and secondary console surfaces share the same Glisse Liquid Glass geometry, `>= 13px` above-the-fold typography, Light/Dark token parity, and `140ms–200ms` `--ease-out` interactive transitions.
- Use plain typographic metadata (`.page-meta`, `.section-meta`, `.ranking-value`)
  for counts, time windows and ranking metrics instead of decorative `chip-outline`
  capsules; reserve `chip-*` and `badge-*` for genuine semantic status cells or controls.
- Prefer compact record lists/tables for business data, with hairline header dividers.
  Put filters near results, wrapping on desktop and collapsing on mobile while
  showing active filters. Use add/edit dialogs for users, tenants and plans rather
  than large inline forms.
- Plugin catalogs use four columns on wide desktop, three on standard desktop,
  two on tablet and one on mobile. Show the full useful description, plain version
  text and configuration entry; retain actionable warnings. Long configuration
  fields take a row; short values fit their content. Each label and field share
  one grid cell.
- Group feature and group plugin configuration pages use a master-detail split
  workbench (`.gf-workbench`) on desktop (`>= 1024px`): a standalone segmented
  mode bar at the top, a single hairline-divided equal-height list rail on the
  left (with inline summary meta and vertically aligned switches), and a focused
  detail panel on the right holding form controls and nested ledgers. Under
  `1024px`, the workbench collapses into a mutually exclusive single-column
  accordion.
- Use a single 1px-bordered raised surface per section, and group top-level KPIs in
  a unified hairline-divided `.metric-band`. Grid items must shrink and stretch
  naturally; avoid nested raised cards, fixed-height clipping and oversized empty
  states. Typical chart height is about 210px. Preserve exact readings in an
  accessible detail view when simplifying a chart.
- Tables, logs and code may scroll within their own containers. Preserve QR and
  payment-code aspect ratios, white backgrounds and content. Decoration must
  not interfere with scanning, input or primary actions.

## Forms, dialogs and permissions

Preserve field names, form actions, validation, autofill and CSRF. Placeholders
are examples, not labels. Escape untrusted values or use `textContent` in browser
code. Server checks enforce tenant membership, role, plugin availability and
resource ownership; hidden controls are not authorization.

Show pending, success and failure states. Prevent double submission, preserve
input on failure, and use shared autosave/recovery behavior. Report a saved state
only after server confirmation. Show default versus group-specific configuration
and use the shared reset action. Secret fields show configured/not-configured
state without exposing the stored value.

Dialogs have a reachable close control, bounded height, internal scrolling,
Escape handling and focus restoration to a visible trigger. When opened from a
collapsed record menu, restore focus to its summary instead of a hidden button.
Custom selects must not resize or scroll other fields when opened. Preserve
accessible names and keyboard operation for icon-only controls.

## Authentication and responsive behavior

- Tenant login, platform login and registration share the visual shell but keep
  distinct account systems and request paths. Preserve all current required
  fields, CAPTCHA, password visibility and validation behavior.
- Authentication errors stay beside the form. Use one form column, a compact
  brand area and a home link; do not invent customer claims or operational metrics.
- Under 820px, collapse primary navigation and stack paired surfaces. On phones,
  reduce branding so login controls remain reachable in the first viewport;
  registration may scroll naturally.
- Under 560px, short metrics can remain in two columns; long labels/content
  metrics may use one. Touch targets must reach 44px. Desktop buttons are usually
  40px and compact filters 36px.
- Keep the skip link, one `h1`, visible labels/focus, meaningful image alternatives
  and announced feedback. Reduced-motion users receive a stable interface.

## Acceptance

Check structure, visual consistency, density, states and responsive behavior for
the changed surface. Use 1440×900, 1024×768 and 390×844 when layout changes. The
root must satisfy `scrollWidth <= clientWidth + 1`; wide content scrolls locally.
Exercise the relevant normal, empty, error, permission, long-content and dialog
states, including actual keyboard/click paths when interactions change.

Select lightweight checks using [the testing guide](../../tests/README.md).
Distinguish source/template checks, browser interaction and production/device
acceptance. Keep execution records, screenshots and raw output in ignored local
directories. Publish only concise results and deliberately selected sanitized
product illustrations; do not maintain a historical page-by-page progress log here.
