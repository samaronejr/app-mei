---
version: alpha
name: app-mei
description: The existing visual system of the accounting product. One stylesheet, two layers - the MEI-era layer and the R1 layer behind the cycles_r1 flag.
colors:
  # Aliases for this file only. The stylesheet has no "primary" token.
  primary:
    mei: "{colors.accent-600}"
    r1: "{colors.brand-700}"
  # Shared by both layers.
  surface: oklch(1 0 0)
  surface-sunken: oklch(0.984 0.003 250)
  ink-50: oklch(0.985 0.002 250)
  ink-100: oklch(0.967 0.003 250)
  ink-200: oklch(0.925 0.005 250)
  ink-300: oklch(0.86 0.008 250)
  ink-400: oklch(0.7 0.012 250)
  ink-500: oklch(0.57 0.014 250)
  ink-600: oklch(0.45 0.016 250)
  ink-700: oklch(0.36 0.018 250)
  ink-800: oklch(0.26 0.018 250)
  ink-900: oklch(0.19 0.017 250)
  ink-950: oklch(0.13 0.015 250)
  # MEI-era layer.
  accent-50: oklch(0.97 0.02 175)
  accent-100: oklch(0.94 0.04 175)
  accent-200: oklch(0.88 0.07 175)
  accent-400: oklch(0.72 0.12 175)
  accent-500: oklch(0.63 0.13 175)
  accent-600: oklch(0.54 0.12 175)
  accent-700: oklch(0.45 0.1 175)
  accent-900: oklch(0.3 0.07 175)
  ok-soft: oklch(0.95 0.04 160)
  ok-ink: oklch(0.42 0.11 160)
  ok-line: oklch(0.85 0.07 160)
  warn-soft: oklch(0.96 0.05 85)
  warn-ink: oklch(0.45 0.11 68)
  warn-line: oklch(0.87 0.09 85)
  over-soft: oklch(0.95 0.045 45)
  over-ink: oklch(0.46 0.15 38)
  over-line: oklch(0.86 0.09 45)
  late-soft: oklch(0.95 0.035 20)
  late-ink: oklch(0.46 0.16 22)
  late-line: oklch(0.86 0.08 20)
  info-soft: oklch(0.95 0.04 175)
  info-ink: oklch(0.42 0.11 175)
  info-line: oklch(0.85 0.07 175)
  # R1 layer.
  brand-50: oklch(0.975 0.012 200)
  brand-100: oklch(0.945 0.025 200)
  brand-200: oklch(0.89 0.04 200)
  brand-600: oklch(0.5 0.08 200)
  brand-700: oklch(0.42 0.08 200)
  brand-800: oklch(0.35 0.07 200)
  state-confirmed: oklch(0.44 0.1 155)
  state-confirmed-soft: oklch(0.96 0.035 155)
  state-confirmed-line: oklch(0.84 0.07 155)
  state-manual: oklch(0.45 0.12 265)
  state-manual-soft: oklch(0.96 0.025 265)
  state-manual-line: oklch(0.85 0.05 265)
  state-pending: oklch(0.47 0.1 65)
  state-pending-soft: oklch(0.965 0.05 85)
  state-pending-line: oklch(0.86 0.09 85)
  state-unknown: oklch(0.45 0.016 250)
  state-unknown-soft: oklch(0.967 0.003 250)
  state-unknown-line: oklch(0.86 0.008 250)
  state-stale: oklch(0.46 0.06 60)
  state-stale-soft: oklch(0.965 0.015 70)
  state-stale-line: oklch(0.84 0.04 70)
  state-blocked: oklch(0.48 0.14 45)
  state-blocked-soft: oklch(0.955 0.04 50)
  state-blocked-line: oklch(0.86 0.08 50)
  state-danger: oklch(0.47 0.17 25)
  state-danger-soft: oklch(0.95 0.035 20)
  state-danger-line: oklch(0.85 0.08 20)
typography:
  # Role names are local to this file; the class for each is in the Typography section.
  metric-value:
    fontFamily: &sans 'ui-sans-serif, "Segoe UI Variable Text", "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", "Noto Sans", sans-serif'
    fontSize: 1.875rem
    fontWeight: 600
    lineHeight: 2.25rem
    letterSpacing: -0.025em
  page-title:
    fontFamily: *sans
    fontSize: 1.5rem
    fontWeight: 600
    lineHeight: 2rem
    letterSpacing: -0.025em
  section-title:
    fontFamily: *sans
    fontSize: 1.25rem
    fontWeight: 600
    lineHeight: 1.75rem
  overlay-title:
    fontFamily: *sans
    fontSize: 1rem
    fontWeight: 600
    lineHeight: 1.5rem
  body:
    fontFamily: *sans
    fontSize: 0.875rem
    fontWeight: 400
    lineHeight: 1.25rem
  control:
    fontFamily: *sans
    fontSize: 0.875rem
    fontWeight: 500
    lineHeight: 1.25rem
  dense:
    fontFamily: *sans
    fontSize: 0.8125rem
    fontWeight: 400
    lineHeight: 1.25rem
  caption:
    fontFamily: *sans
    fontSize: 0.75rem
    fontWeight: 500
    lineHeight: 1rem
  metric-label:
    fontFamily: *sans
    fontSize: 0.75rem
    fontWeight: 500
    lineHeight: 1rem
    letterSpacing: 0.025em
rounded:
  card: 0.75rem
  control: 0.5rem
  panel: 0.375rem
  field: 0.25rem
spacing:
  base: 0.25rem
  firm-gutter: 1.5rem
  portal-gutter: 1.25rem
  firm-max-width: 80rem
  portal-max-width: 48rem
  entrance-max-width: 28rem
motion:
  state-change-mei:
    duration: 150ms
    timingFunction: cubic-bezier(0.4, 0, 0.2, 1)
  state-change-r1:
    duration: 150ms
    timingFunction: cubic-bezier(0.2, 0, 0, 1)
components:
  # MEI-era layer.
  btn-primary:
    backgroundColor: "{colors.accent-600}"
    textColor: "{colors.surface}"
    typography: "{typography.control}"
    rounded: "{rounded.control}"
  btn-primary-hover:
    backgroundColor: "{colors.accent-700}"
    textColor: "{colors.surface}"
  btn-quiet:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink-700}"
    typography: "{typography.control}"
    rounded: "{rounded.control}"
  btn-danger:
    backgroundColor: "{colors.late-soft}"
    textColor: "{colors.late-ink}"
    typography: "{typography.control}"
    rounded: "{rounded.control}"
  btn-danger-hover:
    backgroundColor: "{colors.late-ink}"
    textColor: "{colors.surface}"
  nav-link-current:
    backgroundColor: "{colors.accent-50}"
    textColor: "{colors.accent-700}"
    rounded: "{rounded.control}"
  card:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.card}"
  field-input:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink-900}"
    rounded: "{rounded.control}"
  badge-ok:
    backgroundColor: "{colors.ok-soft}"
    textColor: "{colors.ok-ink}"
    typography: "{typography.caption}"
  badge-warn:
    backgroundColor: "{colors.warn-soft}"
    textColor: "{colors.warn-ink}"
    typography: "{typography.caption}"
  badge-over:
    backgroundColor: "{colors.over-soft}"
    textColor: "{colors.over-ink}"
    typography: "{typography.caption}"
  badge-late:
    backgroundColor: "{colors.late-soft}"
    textColor: "{colors.late-ink}"
    typography: "{typography.caption}"
  badge-neutral:
    backgroundColor: "{colors.ink-100}"
    textColor: "{colors.ink-600}"
    typography: "{typography.caption}"
  notice-info:
    backgroundColor: "{colors.info-soft}"
    textColor: "{colors.info-ink}"
    typography: "{typography.body}"
    rounded: "{rounded.control}"
  # R1 layer.
  ui-btn-primary:
    backgroundColor: "{colors.brand-700}"
    textColor: "{colors.surface}"
    typography: "{typography.control}"
    rounded: "{rounded.field}"
  ui-btn-primary-hover:
    backgroundColor: "{colors.brand-800}"
    textColor: "{colors.surface}"
  ui-btn-quiet:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink-700}"
    typography: "{typography.control}"
    rounded: "{rounded.field}"
  shell-link-current:
    backgroundColor: "{colors.brand-50}"
    textColor: "{colors.brand-700}"
    rounded: "{rounded.field}"
  ui-panel:
    backgroundColor: "{colors.surface}"
    rounded: "{rounded.panel}"
  ui-field-input:
    backgroundColor: "{colors.surface}"
    textColor: "{colors.ink-900}"
    rounded: "{rounded.field}"
  ui-table-header:
    backgroundColor: "{colors.surface-sunken}"
    textColor: "{colors.ink-600}"
  ui-table-cell:
    textColor: "{colors.ink-800}"
    typography: "{typography.dense}"
  status-confirmed:
    backgroundColor: "{colors.state-confirmed-soft}"
    textColor: "{colors.state-confirmed}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
  status-manual:
    backgroundColor: "{colors.state-manual-soft}"
    textColor: "{colors.state-manual}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
  status-pending:
    backgroundColor: "{colors.state-pending-soft}"
    textColor: "{colors.state-pending}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
  status-unknown:
    backgroundColor: "{colors.state-unknown-soft}"
    textColor: "{colors.state-unknown}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
  status-stale:
    backgroundColor: "{colors.state-stale-soft}"
    textColor: "{colors.state-stale}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
  status-blocked:
    backgroundColor: "{colors.state-blocked-soft}"
    textColor: "{colors.state-blocked}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
  status-danger:
    backgroundColor: "{colors.state-danger-soft}"
    textColor: "{colors.state-danger}"
    typography: "{typography.caption}"
    rounded: "{rounded.field}"
---

# app-mei design

This file describes the design that already ships; it does not propose a new one. The
values are copied from `@assets/css/app.css`, which wins if the two disagree. Change
both in the same pull request. For the build, CSP, Alpine, HTMX, icons and partial
contracts, read `@docs/frontend.md`.

## Overview

A pt-BR work tool for accounting firms, plus a portal for their clients. It is quiet
and dense: cool neutrals carry the page, one teal marks actions, and stronger colour is
kept for status. There is one light theme and no dark one.

The stylesheet holds two layers.

| | MEI-era layer | R1 layer |
| --- | --- | --- |
| Classes | `.btn`, `.card`, `.badge`, `.data-table`, `.field-*`, `.notice` | `.ui-*`, `.shell-*`, `.status-*`, `.overlay-*`, `.toast` |
| Action colour | `accent` | `brand` |
| Corners | `card`, `control` | `panel`, `field` |
| Depth | card shadow | border; shadow on overlays only |
| Partials | `templates/partials/pure/` | `templates/partials/ui/` |

**Which one to use**

- **A new firm screen behind `cycles_r1`:** R1, starting from the partials in
  `templates/partials/ui/`.
- **An existing screen:** the layer it already uses. The flag swaps the header for the
  whole firm app, but not the page under it: the client list and the team page, for
  example, still use `.card` and `.btn` inside the R1 shell.
- **Sign-in and public pages, and the portal:** MEI-era. The portal has its own layout
  and never gets the R1 shell, even with the flag on.
- **Without the flag, a firm's existing pages must not change.** Do not retune a
  MEI-era token or class to suit an R1 screen.

Some screens already mix the layers, such as the portal's cycle and publication pages and
the connections panel. The refusal pages use R1 pieces with no flag. These are
exceptions, not a pattern to extend.

## Colors

Name colours by token, never by hex or by a stock Tailwind hue.

- **Ink:** the only grey ramp, for text, borders and hover washes. The page sits on
  `surface-sunken`; cards and panels sit on `surface`.
- **Accent (MEI-era):** 600 fills the primary action; 700 is its hover and the link
  colour. The focus ring is `accent-600` in both layers.
- **Brand (R1):** 700 is the wordmark, primary action and links; 800 is hover; 50 is the
  current navigation item.
- **Domain status (MEI-era):** `ok`, `warn`, `over`, `late`, plus `info` for guidance.
  Each has a `-soft` fill, an `-ink` text and a `-line` border.
- **Evidence state (R1):** seven states that must not be confused. The bare name is the
  text, with `-soft` and `-line` beside it. In badges, green means `confirmed` and
  nothing else. An unrecognised state is drawn as `unknown`.

Secondary text needs care. `ink-500` is 4.46:1 on white, under WCAG AA. Under
`.shell-r1` the same token is redefined as `oklch(0.52 0.014 250)`, which is 5.50:1; the
token block cannot express a scoped value, so it lists the base one. For new text
outside the R1 shell, use `ink-600`.

A firm may set its own portal header colour. `@apps/tenants/branding.py` picks white or
`ink-900` text for it and refuses a colour on which neither reaches 4.5:1.

## Typography

System fonts only; no web font is loaded. The mono stack (`--font-mono`) is for
technical codes, such as the digest on the approval card.

| Role | Class | Where |
| --- | --- | --- |
| `metric-value` | `.metric-value` | MEI-era dashboard figures |
| `page-title` | `text-2xl` | The page's one `h1` in the firm app and the portal |
| `section-title` | `text-xl` | Main headings inside a page |
| `overlay-title` | `text-base` | Dialog and drawer titles |
| `body`, `control` | `text-sm` | Text; buttons, links and labels |
| `dense` | `text-dense` | R1 tables, field labels and hints |
| `caption` | `text-xs` | Badges, help and metadata |
| `metric-label` | `.metric-label` | Uppercase MEI-era label |

The R1 scale is 12, 13, 14, 16, 20 and 24px. MEI-era screens also use 18px (`text-lg`)
for section headings and 30px for metrics. Weights are 400, 500 and 600.

The sign-in `h1` is smaller: `text-xl`, 20px.

Money and dates use tabular numerals: automatic in `td` and `time`, `tabular-nums`
elsewhere. Numeric columns in R1 tables align right with `.numeric`.

## Layout

The spacing unit is 4px, and small gaps also use half steps, such as `gap-1.5` (6px). The
firm app is a centred column of `firm-max-width`, the portal of `portal-max-width`, and
sign-in is one card of `entrance-max-width`.

- **Phone:** the menu becomes a native disclosure below `md`, and the portal's
  navigation is pinned to the bottom edge.
- **Tables:** always inside `.table-wrap`, so the table scrolls and the page does not.
  R1 cells do not wrap. MEI-era tables may use `.row-stack`, which needs a `data-label`
  on every cell.
- **Target size:** these are minimum heights, and content may grow past them: 44px for
  `.btn-lg` and portal navigation, 40px for R1 navigation, 36px for R1 buttons and
  fields. Only the R1 icon button is fixed, at 32px. The token block has no field for a
  minimum height, so none is listed there.

## Elevation & Depth

The token block has no field for shadows. They are CSS variables:

- `--shadow-card` and `--shadow-raised`: MEI-era. Cards at rest; metrics on hover and
  the portal's bottom bar on a phone.
- `--shadow-overlay`: R1's only shadow, for the dialog, drawer and toast. Every other R1
  surface is flat, with a border.

The dialog and drawer backdrop is `ink-900` at 32%.

## Shapes

MEI-era cards use `card` and its controls use `control`. R1 surfaces use `panel` and its
controls and badges use `field`. The MEI-era `.badge` is a pill (`rounded-full`); R1
badges are not.

A dashed border has a meaning in R1: `stale`, or an empty state. In the MEI-era layer it
marks the upload area.

## Motion

Transitions give feedback on a state change and last 150ms. R1 uses `ease-standard`;
MEI-era classes use Tailwind's default curve. The HTMX loading indicator fades with
`ease-in`. Under `prefers-reduced-motion` the stylesheet cuts all of it to almost zero,
so never rely on movement to say something.

## Voice & Content Strategy

The interface is in pt-BR. `@docs/product/vocabulary.md` holds the status words, the
rules for success claims and the forbidden wording; read it before writing any status,
notice or email. Say only what the system knows: "Aceita pelo servidor de e-mail" is not
"entregue".

Button labels name the action ("Exportar clientes", "Tentar novamente"). An empty state
says what is missing and what to do next. A failure never looks like an empty list.

## Components

The token block gives the fill, text and corner of the main pieces. It has no field for
borders, so they are here:

- **Quiet buttons, cards and panels:** `ink-200`.
- **Inputs:** `ink-300`, then `ink-400` on hover. Invalid is `late-line` (MEI-era) or
  `state-danger` (R1), always with a written error.
- **Badges and notices:** the `-line` of their own ramp. `.badge-neutral` has no ramp and
  uses `ink-200`.

Use what exists before writing markup:

- **Forms:** `@templates/partials/pure/field.html` for a Django form field;
  `@templates/partials/ui/field.html` for a control with no form behind it.
- **R1 status:** `@templates/partials/ui/status_badge.html`. It always draws colour,
  glyph and word together.
- **R1 tables and filters:** `@templates/partials/ui/table.html` and
  `@templates/partials/ui/filter_bar.html`. Rows are dense by default.
- **R1 overlays:** `@templates/partials/ui/drawer.html` for a quick look,
  `@templates/partials/ui/dialog.html` for a modal. A consequential decision gets a full
  page, not a drawer.
- **R1 feedback:** `@templates/partials/ui/toast.html` for something that just happened;
  `@templates/partials/ui/state_error.html` where content failed to load.
- **Destructive action:** `.btn-danger` is soft at rest and solid on hover. R1 has no
  danger button.
- **Icons:** the committed Lucide partials in `templates/partials/pure/icons/`, sized
  and coloured by the text beside them.

## Do's and Don'ts

- Do keep colour, a word and, in R1, a glyph on every status.
- Do keep the focus ring visible on every control.
- Do underline links inside text; colour alone is not enough.
- Do give an icon-only control a name with `.visually-hidden` text.
- Do check each screen at 1440x900 and 390x844, the sizes the browser tests use.
- Don't add a colour, font, radius or shadow in a template. If one is missing, propose
  it here and in the stylesheet together.
- Don't use green on an R1 status that nobody verified.
- Don't mark status with a coloured side stripe.
- Don't build a class name from a variable; Tailwind only finds whole names.
