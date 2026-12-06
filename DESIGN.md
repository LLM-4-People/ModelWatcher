---
name: ModelWatcher
description: Live endpoint telemetry for LLM APIs, read at a glance.
colors:
  console-blue: "#3b82f6"
  console-blue-strong: "#2563eb"
  radar-cyan: "#0891b2"
  pulse-aqua: "#0d9488"
  signal-green: "#15803d"
  signal-amber: "#b45309"
  signal-red: "#b91c1c"
  signal-red-critical: "#991b1b"
  field-navy: "#0c1220"
  raised-navy: "#141c2b"
  overlay-navy: "#1e293b"
  paper: "#f8fafc"
  raised-paper: "#ffffff"
  overlay-paper: "#f1f5f9"
  text-strong-light: "#0f172a"
  text-secondary-light: "#334155"
  text-muted-light: "#55606f"
  text-strong-dark: "#e2e8f0"
  text-secondary-dark: "#cbd5e1"
  text-muted-dark: "#94a3b8"
  text-faint-light: "#5b6676"
  text-faint-dark: "#93a2b5"
  signal-red-critical-dark: "#ff5c5c"
  border-light: "#cbd5e1"
  border-dark: "#475569"
typography:
  headline:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "18px"
    fontWeight: 600
    lineHeight: 1.56
    letterSpacing: "-0.025em"
  title:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "16px"
    fontWeight: 600
    lineHeight: 1.5
  body:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.43
  label:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "10px"
    fontWeight: 500
    lineHeight: 1.5
    letterSpacing: "0.05em"
  micro:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "11px"
    fontWeight: 400
    lineHeight: 1.4
  control:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "13px"
    fontWeight: 500
    lineHeight: 1.5
  mono:
    fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.333
  data:
    fontFamily: "Inter, Inter Fallback, system-ui, sans-serif"
    fontSize: "16px"
    fontWeight: 700
    lineHeight: 1.5
    fontFeature: "tabular-nums"
rounded:
  micro: "4px"
  chip: "6px"
  control: "8px"
  card: "12px"
  dialog: "16px"
  sheet: "24px"
  pill: "999px"
spacing:
  hairline: "2px"
  tight: "4px"
  compact: "8px"
  card-gap: "10px"
  card-padding: "12px"
  section: "8px"
components:
  card-model:
    backgroundColor: "{colors.raised-paper}"
    textColor: "{colors.text-strong-light}"
    rounded: "{rounded.card}"
    padding: "12px 12px 0"
  card-model-dark:
    backgroundColor: "{colors.raised-navy}"
    textColor: "{colors.text-strong-dark}"
    rounded: "{rounded.card}"
    padding: "12px 12px 0"
  chip-notification:
    backgroundColor: "{colors.overlay-paper}"
    textColor: "{colors.text-secondary-light}"
    rounded: "{rounded.pill}"
    padding: "3px 10px"
  button-primary:
    backgroundColor: "{colors.console-blue-strong}"
    textColor: "#ffffff"
    rounded: "{rounded.chip}"
    padding: "8px 14px"
  label-metric:
    textColor: "{colors.text-muted-light}"
    typography: "{typography.label}"
    padding: "0"
---

# Design System: ModelWatcher

## Overview

**Creative North Star: "The Radar Room"**

The product is an instrument, not a magazine. It should feel like a quiet control room
at night: dark field, a few precise lights, every number legible at arm's length, and
nothing on screen competing with the measurement. The neon eye and radar sweep in the
mark are the origin of the whole language — dark surfaces, cyan and aqua signals,
thin structure lines, and glow used only where something is live.

Density is deliberate. This is an Operate surface: the operator scans dozens of models
per visit, so the card is a compact readout (name, id, four metrics, a sparkline) and
the modal is the only place detail expands. Expression lives in precision: tabular
numerals, exact units, tier colors that mean the same thing everywhere, and one
authored motion moment (the testing pulse) rather than entrance effects on every block.

Light mode is a first-class theme, not an inversion: paper-white surfaces, darker
status hues that hold AA contrast on white, and the same tier semantics. Nothing in the
UI may be understandable only by hue; every status carries a glyph or a word.

**Key Characteristics:**
- Deep navy field with paper-white counterpart; both at equal fidelity.
- Cyan/aqua as signal color, never as decoration.
- Four-metric card rhythm; detail only on demand.
- Tabular numerals and explicit units on every value.
- One live-state animation; everything else is instant.

## Colors

A restrained instrument palette: one blue for action, cyan/aqua for data, and three
semantic status hues that are re-tuned per theme for contrast.

### Primary
- **Console Blue** (`#3b82f6`, strong `#2563eb`): focus rings, links, primary buttons,
  selected states. Used sparingly so it always means "interactive".
- **Selected pair** (`--color-selected-bg` / `--color-selected-text`, `#2563eb` /
  `#ffffff`): every inverted surface-on-brand pair — calendar range endpoints,
  primary buttons, unread/notification badges. Text on a brand surface never
  names its own `white`; the pair is AA in both themes (5.17:1).

### Secondary
- **Radar Cyan** (`#0891b2` light, `#06b6d4` dark): the TPS series, throughput labels,
  and the mark's beam. Data, not chrome.
- **Tier zero** (`#0e7490` light, `#22d3ee` dark): the best tier wears the text-safe
  measurement cyan, never the action blue. `accent-400` survives only as the config
  key in `color_thresholds.tiers`; the token it resolves to is measurement, so a
  "clickable" hue never appears on a reading.

### Severity cue
Tiers are ordered, not merely coloured. Each metric tile carries a five-step meter
whose filled count is the tier index, and its accessible name is the printed value
followed by the tier word ("TPS 104.6 t/s, Good"). Critical keeps its underline as a
second cue. The meter is what makes the scale survive grayscale and protanopia, where
five hues collapse to two or three; see **The No-Color-Only Rule**.

### Tertiary
- **Pulse Aqua** (`#0d9488` light, `#14b8a6` dark): batching series, cache/teal tier,
  "added" notifications. The second data voice.

### Neutral
- **Field Navy** (`#0c1220`) / **Paper** (`#f8fafc`): page backgrounds.
- **Raised Navy** (`#141c2b`) / **Raised Paper** (`#ffffff`): cards and panels.
- **Overlay Navy** (`#1e293b`) / **Overlay Paper** (`#f1f5f9`): table headers, inset
  tiles, hover surfaces.
- **Slate text ramp**: strong, secondary, muted, faint in both themes (`#0f172a` /
  `#334155` / `#55606f` / `#5b6676` light; `#e2e8f0` / `#cbd5e1` / `#94a3b8` /
  `#93a2b5` dark). Faint is for units and timestamps only, never for body copy.
  Every step is at least 4.5:1 on all four surfaces in its own theme.
- **Signal green / amber / red** (`#15803d`, `#b45309`, `#b91c1c` light; `#86efac`,
  `#fde68a`, `#fca5a5` dark): online, degraded, offline (the `error` state). Critical
  severity uses `#991b1b` light and `#ff5c5c` dark, so the worst tier is distinct from
  the bad tier — on navy, severity escalates by heat (brighter, more saturated red),
  because darkening red would drop it under 4.5:1.

### Named Rules
**The Signal Rarity Rule.** Cyan, aqua, and blue are reserved for measurement and
interaction. If a surface is colored and nothing is being measured or clicked, it is
wrong.

**The Two-Theme Rule.** Every color decision is made twice and verified in both themes.
A token that only works on navy is unfinished.

**The No-Faded-Text Rule.** Text is dimmed by choosing a different color token, never by
`opacity`. Opacity multiplies a descendant's text color against whatever surface sits
behind it and silently breaks AA; the archived-provider header and the disabled filter
option both shipped that bug. Dimming state that is still information uses a muted token
plus a non-color affordance (dashed outline), not a fade.

### Token Architecture

`frontend/tokens.css` is the single owner of every `--color-*` and `--chart-*` value.
It declares `:root` (light) first and `.dark` (overrides) second, in that order; equal
specificity means source order makes `.dark` win in dark mode. No token value may be
declared anywhere else.

Two consumers load the one file:
- `frontend/input.css` imports it once (`@import "./tokens.css";`) so a Tailwind v4
  build bundles the values, then keeps only the `@theme inline` utility mapping.
- `frontend/index.html` links it as a stylesheet after `tailwind.min.css`, so runtime
  values are correct even when the deployed bundle is stale. The one token a stale
  bundle can still inject is the retired `--color-base`; the file declares a
  runtime alias beside its text tokens that gives that declaration the primary
  text colour, outside `@theme` so no utility is generated from it.

`scripts/tests/test_design_tokens.py` enforces single ownership, the `:root` → `.dark`
order, 4.5:1 for every text token pair in both themes, the no-opacity rule, and this
file's frontmatter palette against `tokens.css` (the frontmatter is documentation, never
a second owner).

**Bootstrap exceptions.** `index.html`'s pre-paint block repeats the page field and
strong text colours (`html` / `html.dark`), and the routes bootstrap paints the bell's
FOUC state with the accent pair (`--color-accent-600` / `--color-accent-400`). A
stylesheet cannot be read before it loads, and a wrong field colour for one frame is the
flash that block exists to prevent. The gate pins those literals to the same tokens, so
they cannot drift; every other colour is declared once, here.

**One chart exception.** `state.js`'s `CC` seed is a module-load fallback for an
unstyled canvas. `theme.js` overwrites every field from the `--chart-cc-*` tokens before
the first chart is built and on each theme switch, so the seed is not a second palette.

**Language names are not token names.** "Radar Cyan" and "Pulse Aqua" name the data
voices in this document; the CSS tokens are `--chart-cc-tps` / `--chart-cc-batching`
(and their `--chart-label-cc-*` text variants). Grep the tokens, not the prose.

## Typography

**Display Font:** Inter (self-hosted variable, latin subset)
**Body Font:** Inter
**Label Font:** Inter, uppercase at 10 px for metric labels

**Character:** A working sans with a tall x-height and true tabular figures. It reads
as instrumentation because of consistency, not because it is condensed or monospaced.

**Loading contract:** `font-display: optional` with a preloaded latin woff2. A cold
load either paints Inter or keeps the declared fallback for the whole view; it never
swaps the header after first paint. `'Inter Fallback'` is the declared
metric-compatible face (`size-adjust: 107.40%`, Inter's ascent/descent/line-gap
overrides), and its `src` names both `local('Arial')` and `local('Liberation
Sans')`, the metric clone that exists on the Linux render hosts, so the face
resolves instead of silently falling through to `system-ui`.

### Hierarchy
- **Headline** (600, 18 px, 1.56, -0.025em): app name and modal model name. Never
  larger; the data is the hero. Below 640 px the app name drops to 16 px/1.5
  (`.float-bar h1`) so the action row stays on one line.
- **Title** (600, 16 px, 1.5): the model card name. It inherits the 16 px title
  size and takes its 600 weight from the `font-semibold` utility; `.card-open` sets
  family/size/line-height only, because a `font:` shorthand would reset both the
  weight and the size.
- **Section head** (600, 14 px): provider names are uppercase 14 px/600 with a
  20 px line box (`text-sm font-semibold`); panel titles are 14 px/600/21 px
  (`.help-header h2`, `.notif-panel-title`). A deliberate step below the card
  name, so a provider heading never competes with the model it contains.
- **Body** (400, 14 px, 1.43): the default body role. Shipped dense controls
  name their own size: the filter search is 13 px/1.4 (14 px/1.4 compact), and
  settings and help descriptions use the denser Micro role below.
- **Label** (500, 10 px, 0.05em, uppercase): metric labels. Table headers and
  day separators are the denser variant (700, 10 px, 0.06em). Always paired with
  a value directly below or beside it.
- **Data** (700, 16 px, tabular): every number that can change. Units render one step
  smaller and in the faint color, never at full strength.
- **Micro** (400, 11 px, 1.4): settings descriptions and notification bodies.
  Help descriptions, audit output, filter chips, and secondary chips keep the
  11 px size with 1.5 leading (16.5 px); capability chips add the 500 weight.
- **Control** (500, 13 px, 1.5): settings labels. One step above the dense chips,
  so a labelled setting reads as the row's subject.
- **Dense control** (500, 11 px, 1.5): filter spec buttons and tier options; 12 px
  at compact widths. The operator scans many chips per row, so the control text
  sits one step under Control rather than at it.
- **Chart pill** (400, 10 px, 1): chart view and range pills; 11 px/1 at compact
  widths, where the pill also grows to a 32 px touch target.
- **Table** (400, 12 px, 1.5): history cells and the model-info grid. The header
  above a table cell stays at the 10 px Label scale.
- **Mono** (400, 12 px, 16 px line box / 1.333): machine identifiers - model ids. The provider
  request-id sub-line inside the modal's error box is the same mono face at
  10 px/1.5, one step below the role: it is metadata about a single record, not
  an identifier the reader compares across rows. Not a costume for "technical";
  audit output is Micro above.
- **Sort indicator** (0.65 em of its 10 px header, 6.5 px): the asc/desc arrow glyph in
  sortable table headers. It is an icon-sized mark, not body text, so it scales with the
  header instead of joining the type ramp.

### Shipped role scale
The dense operator scale is deliberate: each surface keeps the size its job needs
instead of every row claiming the generic Body step. These are the shipped
triplets; `test_design_tokens.py::test_type_scale_role_surfaces` reads the same
owners and fails when one drifts.

| Surface | Role | Size / weight / leading | Owner |
|---|---|---|---|
| Provider name | Section head | 14 / 600 / 20 uppercase | `.provider-link` on the provider link (or its fallback span), with `text-sm font-semibold`, inside `.provider-heading` |
| Panel and section titles | Section head | 14 / 600 / 21 | `.help-header h2`, `.notif-panel-title` |
| Model card name | Title | 16 / 600 / 24 | `.card-open` + `font-semibold` |
| Modal model name | Headline | 18 / 600 / 28 | `#modal-title` (`text-lg font-semibold`) |
| Metric value | Data | 16 / 700 / 24 tabular | card and modal metric cells |
| Settings label | Control | 13 / 500 / 19.5 | `.notif-setting-label` |
| Settings description | Micro | 11 / 400 / 15.4 | `.notif-setting-desc` |
| Help description | Micro | 11 / 400 / 16.5 | `.help-item-desc` |
| Filter and tier options | Dense control | 11 / 500 / 16.5 (12 / 500 / 18 compact) | `.filter-specs-btn`, `.tier-seg-opt` |
| Chart view and range pills | Chart pill | 10 / 400 / 10 (11 / 400 / 11 compact) | `.chart-view-pill` |
| History cell | Table | 12 / 400 / 18 | `.hist-table td` |
| Model-info row | Table | 12 / 400 / 18 | `.kv-grid` |
| Model id line | Mono | 12 / 400 / 16 | `text-xs font-mono font-normal` on the id line |

### Named Rules
**The Unit Always Shows Rule.** A bare number is a bug. `45.2` is not TPS; `45.2 t/s`
is. Units attach to the value, not to the label.

**The Tabular Rule.** Any number rendered in a list, card, or table uses tabular
figures, so updates never shift layout.

## Layout

A sticky header and footer frame a scrolling field of provider sections. Cards flow in
a `repeat(auto-fill, minmax(340px, 1fr))` grid with a 10 px gap; below the compact
breakpoint (`--bp-sm`, 640 px) the grid collapses to one column. Secondary chrome
adapts rather than shrinking: the history table's column toggle gives way to the
mobile accordion, while composite C/S/R scores stay visible at every width and wrap
inside the card. Provider sections are separated by a 3 px inset accent rail, not by
boxes inside boxes.

The compact breakpoint (`--bp-sm`) and the date popover's width (`--date-popover-w`,
268 px) are declared once, in `index.html`'s inline `:root`. Media queries cannot read a
custom property, so the declaration is the record and a contract test enforces that
every layout `@media` width in `index.html` and `input.css`, and every JavaScript
consumer, agrees with it; the card tile steps are root-relative container queries
(`21.5rem` two-up, `9rem` one-up), the capability-badge query stays `420px`, the two
component widths are `420/480px`, and these are named, test-pinned exceptions; a second
owner of a layout breakpoint is a defect.

Both anchored overlays share one placement rule. The panel keeps an 8 px viewport
margin; the date picker may flip above its trigger when the measured panel does not fit
below, while the notification popover stays below its trigger and caps its height to
the room that remains. A landscape phone (wide but short) therefore shrinks the panel
instead of losing its bottom edge off-screen.

On an installed phone the shell respects the displayed cutouts (`env(safe-area-inset-*)`):
the four inset values are declared once as `--safe-top/right/bottom/left` on `:root`, and
each surface applies `max(<design value>, var(--safe-*))` at its own containing block.
The sticky header adds the top inset, the footer bar adds the bottom inset, and the
modal's padding uses the inset as a floor while its panel cap subtracts the same
top/bottom pads, so a notch, a rounded corner, or the home indicator never covers a
control or the last line of a table. The scrolling main field
is the third inset surface: its mobile gutters are 0 left / 0.375rem right and its
`sm` gutter is 1.5rem, each used as a `max()` minimum so a landscape cutout cannot
cover the filter, the provider controls, a card title, or the second card column. The
compact notification and date-range sheets are body-level fixed children, so each
pads its own content box by the side insets while its background keeps painting under
the cutout. The date-range sheet also floors its top padding at `--safe-top`: its
measured height cap can leave the month header under a landscape cutout. The Help side sheet is a fixed child of `<body>`, so it carries its own
top/right/bottom insets; its compact bottom-sheet form keeps the side and bottom insets
and sets `padding-top: 0`, because the top inset cannot matter there. The toast tray's
side edges are `max(16px, var(--safe-left/right))`, so a landscape cutout cannot cover
a toast. Its desktop anchor is `calc(70px + var(--safe-top))` and its cap is
`calc(100dvh - 70px - var(--safe-top) - max(16px, var(--safe-bottom)))`,
so the vertical insets are reserved too; the compact tray is anchored above the measured footer (`bottom: calc(max(2rem, var(--footer-h, 4rem)) + 8px)`) and capped by the measured header and footer (`max-height: calc(100dvh - var(--header-h, 6.5rem) - max(2rem, var(--footer-h, 4rem)) - 16px)`), with no second `--safe-bottom` term because the footer measurement already includes it. The stack
scrolls with `overscroll-behavior: contain`, so the oldest toast stays reachable instead
of growing over the header, while only toasts take pointer events and the gaps stay
click-through.

The detail dialog is capped at 56 rem (896 px at the default 16 px root) and 300 px chart height, with an eight-column
metric grid on desktop, four at `sm`, two on phones while the modal body's content box
fits the root-relative `52rem/27rem/14rem` track thresholds. At 200 % text the row
steps down with the tracks instead of spilling values across tile borders, preserving
the same 8/4/2 split at the default root. The rem cap is intentional for text zoom:
it grows with the root so the panel keeps its character measure, while `896 px` is
only the measured width at the default root. Layout spacing is a compact 2 px
base: 4/6/8 px intra-group steps, 10 px between cards, 8 px between tiles, 8 px between provider
sections, and 16–20 px between modal blocks, with a single 56 px block for the filter empty state and a
root-relative close-button clearance (`calc(2.75rem + 0.75rem)`: 56 px at the default
root, 84 px at a 24 px root, 112 px at a 32 px root). Values outside that set are
control geometry (1/3/5/7/9 px hairlines and icon insets), not layout rhythm. More
space above a heading than below it, always.

## Elevation & Depth

Depth is tonal first and shadow second. Cards sit on a raised surface with a soft
two-layer shadow (ambient + contact) and no border; hover lifts them with a wider,
softer shadow. Nothing uses a hard offset or a colored halo as decoration. Live state
adds an inset glow keyed to status (green, amber, red, aqua) plus the testing pulse
ring; those are the only glows in the system, and each one maps to a real condition.

### Shadow Vocabulary
- **Card at rest** (`0 1px 3px rgba(0,0,0,.06), 0 1px 2px rgba(0,0,0,.04)`): every
  model card and static panel.
- **Card hover** (`0 8px 30px rgba(0,0,0,.12)`): pointer hover only, with a 150 ms
  ease-out.
- **Floating panel** (`0 16px 48px var(--color-panel-shadow)`): the notification
  sheet and the date-range popover.
- **Transient overlay** (`0 8px 24px var(--color-panel-shadow)`): toasts and tooltips.
- **Help drawer** (`-8px 0 32px var(--color-panel-shadow)`): the side panel;
  below 640 px the same panel becomes a bottom sheet with `0 -8px 32px`, the
  upward mirror of the same elevation.
- **Modal**: no shadow; the opaque dialog separates from the page through the
  `--color-overlay-bg` backdrop, so it does not need a second elevation cue.

### Named Rules
**The Earned Glow Rule.** A glow means something is happening: online, degraded,
error, archived, or testing. If the state is not live, the surface is flat.

## Shapes

Corners are soft but not playful: 4 px for inline marks, 6 px for chips, 8 px for
controls and inputs, 12 px for cards and tiles, 16 px for dialogs, 24 px for the mobile
sheet's top corners, fully round for status dots, toggles, and the notification badge.
Focus-ring corners follow the control's own radius: rectangular controls —
chart-view buttons and the history table's sort and day buttons — use `rounded.micro`
(4 px), the card shell follows the card's 12 px radius (only its no-`:has()` button
fallback uses the 4 px corner), and round controls keep theirs. No radius outside
the scale (the retired 3 px ring) is allowed. UI chrome, inputs, and chips use 1 px hairlines at low opacity;
cards carry no border. The only thicker line is the 3 px provider rail. No clipping
paths, no skewed panels, no nested card stacks.

## Components

### Cards (model)
- **Shape:** 12 px radius, no border, raised surface, 12 px padding, zero bottom
  padding, so the sparkline is inset 12 px above the card's bottom edge. State is
  carried by the status glow (and the testing ring), never by a border: on a full page
  of cards a frame around each one would read as a grid of boxes and out-shout the glow
  that is the actual state signal.
- **Structure:** a reserved heading slot (name + model id + optional metadata and up
  to two badge rows), a reserved score line (the C/S/R group and its `Since …` line),
  four metric tiles (TTFT, TPS, P99 ITL, Uptime) in one equal-height row while a track
  fits the longest label, switching to two equal rows below `21.5rem` of card content
  (and to one full-width track below `9rem`), then a 144 px chart.
- **States:** online/degraded/error/archived glows, testing ring, hover lift, keyboard
  focus ring. A failed benchmark shows em dashes, never stale values.
- **Rule:** tiles never reflow. Missing values keep the tile height and show `—`. The
  heading, score, value, and tier-meter lines are reserved by `.card-head`,
  `.card-scores`, and `.card-stats` (the `--card-*` heights in `:root`), so a model
  without metadata/scores, or with a longer value, cannot move its measures above or
  below its neighbours' at any viewport or zoom. The tile grid owns equal tracks
  (`grid-auto-rows: 1fr`) and switches to two columns by a container query, never by a
  viewport guess.
- **Tier cue:** a five-step meter beside the value (filled steps = tier index). The
  tier word lives in the modal tile's accessible name and in the card description. The
  modal's tiles are focusable and show the tier-scale tooltip on focus; the card's tiles
  are not, because the model-name button is the card's single keyboard stop and carries
  the same four readings (label, value, unit, tier) in its description. The card tile
  row is therefore `aria-hidden`: a readout is announced once, from the description.
  An archived card is the exception: its four tiles show em dashes, its composite
  C/S/R score line is retired (the reserved score slot stays empty), and its
  description names the archive state (manual or automatic) and whether rows
  exist, never a retired metric. Retained measurements are inspected in the
  modal and history table, not on the card, so a retired reading cannot be
  mistaken for a current one.

### Loading, empty, and failed states
The registry region has one load state, owned where the fetch result is known, and the
surface never borrows another state's words. While the first request is in flight the
region renders six skeleton cards from static markup, carries `aria-busy="true"`, and
names itself "Loading models…" for assistive technology. Once the fetch settles, three
facts stay distinct: a failed load names the server ("Can't reach the server" /
"Retrying automatically…") with a retry action, an empty registry says "No models
configured" and points at the configuration file, and a registry with models but no
results says "N models · no results yet". The fleet summary and the empty-state panel
print the same sentences from one owner, so the header and the page below it cannot
describe the same registry two ways.

### Chips and badges
- **Style:** 6 px radius, 1 px border, 11 px medium text, 3×8 px padding. Tier chips
  tint background and border from the tier color at 12–15% opacity.
- **State:** selected chips use the strong border plus tint; capability chips are
  neutral until hovered, with an accessible name on the glyph group. A chip that
  would match zero models keeps its label and value readable in
  `--color-text-muted` (6.39:1 light / 6.65:1 dark on the raised bar), adds a 1 px
  dashed outline, and is announced with `aria-disabled="true"`; it is never faded
  with `opacity`.
- **Status:** degraded and offline badges replace score badges, and capabilities stay
  in the name button's description even when a narrow card hides the secondary
  capability chip. The archive word wins over a stale local status, so the heading
  never stacks a status, capability, and archive chip; two rows is the slot's design
  maximum and the card must still say what the model can do.

### Buttons and controls
- **Shape:** 6–8 px radius, 8×14 px padding, 12–13 px semibold text.
- **Primary:** console blue 600 with white text; hover darkens via brightness, never
  shifts hue.
- **Ghost/secondary:** transparent with hairline border; hover uses the neutral tint.
- **Focus:** 2 px focus ring in `--color-focus-ring` at 1–2 px offset, visible in both
  themes and on every control including icon buttons. Segmented controls inset the
  ring (`outline-offset: -2px`) because their track scrolls and would clip an
  outside ring; the ring clears 3:1 on the chip surface and on every selected
  tier tint in both themes. A card's name button sits inside the card's
  `overflow:hidden` shell, so the **card shell** owns the inset ring
  (`[data-model-key]:has(.card-open:focus-visible)`, `outline-offset: -2px`) and the
  button keeps only a no-`:has()` inset fallback; an outside ring on the button
  painted an L/underline on the two edges that coincide with the card border. A
  full-bleed row uses the inset ring so the ring stays inside its sheet: the Help
  accordion button (`#help-panel .acc-btn:focus-visible`) declares the same 2 px ring
  at `outline-offset: -2px` after the shared rule, while every other control - including
  the Help close button in the padded header - keeps the outside ring.
- **Mobile:** minimum 32 px height for pills, tabs, toggles, and load-more; 38 px
  calendar days; header icon buttons 36 px.

### Inputs
- **Style:** 1 px border, raised surface, 8 px radius, 13 px text, 8×10 px padding.
- **Focus:** border shifts to the focus ring color plus a 1 px ring; no glow.
- **Invalid:** red border and a message that names the field and the fix.

### Navigation and chrome
- **Header:** sticky, translucent page-colored bar with backdrop blur, 1 px bottom
  border, logo + name + schedule line + fleet summary. Icon buttons are 44 px (36 px in
  the compact layout) with accessible labels.
- **Provider sections:** collapsible with a rotating chevron, an inset 3 px accent
  rail, and a per-status count (`●n`, `▲n`) whose accessible name reads the count and
  the state (`"<n> online"`), with an `<n> archived` label whenever the provider has
  archived models (`"<n> archived"` when it has no live count). An archived provider
  dims its header with `--color-text-faint` (5.56:1 light / 7.19:1 dark) and brightens
  to secondary on hover — never with `opacity`.
- **Footer:** sticky, translucent page-color strip with backdrop blur and a 1 px top
  border carrying only the `© <app> — MIT License` line; the schedule lives in the
  header and the legend in the help panel.

### Signature: the testing ring
A 2 px conic-gradient ring in aqua rotates around the card's edge while a benchmark
runs, paired with a static "Testing" label and its tooltip. It is the one loop
animation in the product; under reduced motion the rotation stops and the ring renders
as a solid aqua outline.

## Accessibility

The interface is an instrument for everyone who operates it, so its state lives in the
accessibility tree, not only in pixels.

- **One reading, one announcement.** A card announces its four readings once, from the
  model-name button's description; the visual tile row is `aria-hidden`. Selection is
  exposed with `aria-pressed` on every toggle-style option, and status is always a glyph
  plus a word (`HELP.online` says a health check and a benchmark both refresh the
  status, because both do).
- **Layered dialogs hand over control cleanly.** The date-range popover is its own
  `aria-modal` dialog with an accessible name ("Select date range"), rendered as a
  sibling on `<body>`. While it is open the detail dialog's `#modal-panel` is `inert`
  **and** `aria-hidden="true"`; both are restored on every close path (apply, clear,
  Escape, outside click), and focus returns to the popover's trigger only after the
  panel is interactive again; an outside click on a real control the user chose keeps
  the focus it moved, so only a non-focusable surface restores the trigger. A dialog
  underneath therefore never keeps a Tab stop or a
  screen-reader stop while a higher one owns the interaction.
- **Focus returns to the first opener.** The detail dialog remembers the focused control
  that opened it for the dialog's whole lifetime. Opening another model without closing
  the dialog (for example from a notification action) must not recapture it; recapturing
  there would make close try to focus a control inside the hidden dialog. A keyboard
  activation therefore returns to the card button, while a pointer click on the card
  body has no focused opener and returns to the results landmark
  (`#provider-sections`), which is programmatically focusable and never hidden behind
  the dialog. While the dialog is open, the toast layer sits below it
  (`#modal:not(.hidden) ~ #toast-container`, z-index 40 under 50), so a toast can never
  cover the close button or swallow the click aimed at it.
- **Only real controls are controls.** A clean health-history row has nothing to reveal,
  so its mobile accordion row is a plain element: no button semantics, no `tabindex`, no
  `aria-expanded`, no focus key. A row with detail is a real `<button>` with
  `aria-expanded`, and day separators are buttons too. A dead focus stop announced as a
  button is a defect, not a shortcut.
- **One live region per message family.** Filter results are announced from one
  permanent `#filter-status-live` region ("N of M models", zero matches, or cleared), so
  a partial and a zero result are spoken once, not twice and not from a region that was
  just created. The WebSocket status dot carries a text node with the state word
  (`#ws-status-text`, "Connecting", "Connected", "Offline"), so its state is not a class
  name only. Its colours come from the `--color-status-*` tokens, and disconnected/offline
  is an open ring (`box-shadow: inset 0 0 0 2px var(--color-status-error)`) against the
  connected fill, so the states differ by shape at rest, not by hue alone; the 10×10 box
  is fixed at 320 px.
- **State is not colour.** Every status pairs its hue with a glyph and an accessible
  name; the tier meter, tier word, and value share one formatter, so a screen reader
  hears the number the colour was chosen for.

## Do's and Don'ts

### Do:
- **Do** show the unit on every value, styled one step smaller than the number.
- **Do** use tabular numerals for every changing number.
- **Do** keep the four-metric card rhythm; add detail in the modal, not the card.
- **Do** verify both themes and the 360 px layout before calling a UI change done.
- **Do** pair every status color with a glyph and an accessible name.
- **Do** keep primary touch targets at 32 px minimum on touch layouts, every control
  there inside the 24 px AA floor, and dialogs focus-trapped with focus return.

### Don't:
- **Don't** add a second accent hue for decoration; cyan and aqua mean measurement.
- **Don't** use gradient text, glass panels, or colored halos as ornament.
- **Don't** nest cards or wrap a card in another bordered container.
- **Don't** hide a metric tile or collapse its height when a value is missing.
- **Don't** animate entrances on scroll or repeat the same fade on every section.
- **Don't** ship a color-only signal; color blindness and monochrome screens exist.
- **Don't** load fonts or libraries from a third-party CDN; vendor and self-host.
