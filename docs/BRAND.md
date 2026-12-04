# Brand assets

The identity is one mark, one social card, and one README banner. Everything else
in the product is type, color, and measurement.

## The mark

A neon **eye** whose iris is a **radar dial**, drawn in cyan and aqua on deep navy.

- The eye is observation: the product watches endpoints continuously.
- The dial is the scheduled sweep: tests run on a cadence, not on demand.
- The four nodes on the ring are the model inventory: many endpoints, one shared
  measurement.
- The tick wedge in the upper-left is the sweep itself, so the radar is legible
  rather than a smudge behind the pupil.
- The palette is the product's cyan/aqua at icon luminosity: `#22d3ee` (cyan) to
  `#2dd4bf` (aqua) on `#0c1220` (Field Navy). These two values are baked into the
  raster; the UI's darker `radar-cyan`/`pulse-aqua` accents stay in `DESIGN.md`
  and `frontend/tokens.css`. The mark does not mint a CSS token for an image.

The mark contains **no text and no letterform**. Its geometry is an eye 1.82 times
as wide as it is tall, a circular dial about 60% of the eye's height, four filled
nodes at the ring's cardinal points, a three-line tick wedge, and a dark pupil.
The 32 px, 48 px, and 96 px variants are a simplified drawing (outer eye, iris
ring, pupil) without the dial, because the ticks turn to noise at header and
favicon sizes. The 96 px source is the retina (2x) header image for the 48 px
1x asset; the header box is pinned at 32 CSS px, so the 96 px file also covers a
3x device exactly (96 physical px), and it never serves the full dial.

## Files

| File | Size | Role | Source |
|---|---|---|---|
| `frontend/icon-32.png` | 32×32 | Favicon | Simplified drawing |
| `frontend/icon-48.png` | 48×48 | Header logo (rendered at 32 CSS px) | Simplified drawing |
| `frontend/icon-96.png` | 96×96 | Header logo 2x source (32 CSS px box, covers 2x/3x) | Simplified drawing |
| `frontend/icon-192.png` | 192×192 | PWA icon, push notification icon | Master, tiled |
| `frontend/apple-touch-icon-180.png` | 180×180 | iOS home-screen icon (opaque; iOS paints transparency black) | Maskable tile, downscaled |
| `frontend/icon-512.png` | 512×512 | PWA install icon | Master, tiled |
| `frontend/icon-maskable-512.png` | 512×512 | PWA maskable install icon | Master, scaled for the safe circle |
| `frontend/badge-96.png` | 96×96 | Monochrome push badge | Silhouette |
| `frontend/og-image.jpg` | 1200×630 | Open Graph / Twitter card | Composed |
| `docs/assets/mark-source.png` | 1024×1024 | Raw image-model output (navy field) | Ideogram V4.5 |
| `docs/assets/mark-master.png` | 752×414 | Keyed, dilated, transparent mark | Composer |
| `docs/assets/readme-banner.png` | 1280×400 | README banner | Composer |
| `docs/assets/github-social.png` | 1280×640 | GitHub repository social preview | Composer |

`icon-512.png` is the canonical install tile, composed from the master. The two
`docs/assets` marks are the source and the transparent master; they are not served
by the app. The social card is composed rather than generated, so its text is
always typeset and cannot be misspelled.

`scripts/util/check_brand_assets.py` (also run as a pytest via
`scripts/tests/test_brand_assets.py`) enforces the contract: every referenced asset
exists, every `any` icon is a square PNG with fully transparent corners and an
opaque centre, the social card is exactly 1200×630, byte budgets hold, no orphan
PNG ships in `frontend/`, the manifest declares 192, 512, and a maskable icon, every
declared icon exists at its declared pixel size, the maskable icon is opaque and
keeps all of its non-background pixels inside the 80% safe circle, the badge is
96×96, the source/master/banner exist at their documented sizes, the README
references the banner, and the Open Graph tags use absolute URLs.

## Maskable icon

Android masks the launcher icon into a shape of the launcher's choosing. An
`any`-only icon is then letterboxed: the mark shrinks into a plate, and the
installed app no longer reads as the same object as the header.
`icon-maskable-512.png` exists so that cannot happen.

- Safe zone: a centred circle of diameter 80% of the icon (radius 40%, 204.8 px at
  512). The launcher guarantees that circle survives; everything outside it may be
  cropped.
- The variant is **derived, never redrawn**: the master is scaled until its
  farthest opaque pixel sits inside the circle, then centred.
- The composer scales the composite until its **visible** extent (the eye tips,
  not the alpha bbox's faint glow corners) sits 4 px inside the circle. The
  visible mark is 401 px wide (78% of the canvas), and its farthest pixel is
  200.6 px from centre, 4.2 px inside the safe radius.
- Background: the Field Navy field, fully opaque RGB, so there is no alpha fringe
  at the mask edge. The checker measures every pixel that differs from the corner
  colour; one pixel outside 204.8 px fails. Scale, do not crop.

## Social card

- 1200×630, JPEG (the flat field compresses well and every crawler accepts JPEG).
- Left: the mark, the wordmark, a short cyan rule, and the tagline. Right: a radar
  field — concentric arcs, tick marks, a sweep and a bright blip — that echoes the
  iris instead of the generic node network it replaced.
- Tagline: "Live stats & benchmarks for AI models". The string is owned once, by
  the `TAGLINE` constant in `scripts/util/compose_brand.py`; this line quotes it
  and `check_brand_assets.py` fails if the two disagree. It is deliberately not
  `app.description`: the deployment's meta/manifest description is a separate,
  plainer string (`config/app.yaml`), and the card copy does not follow it.
- Text is typeset in the self-hosted Inter, converted to static instances at
  compose time. Text sits inside a 44 px margin and stays above 90% width safety
  for card cropping.
- `routes.index()` appends the image's content hash (`?v=`) to `__OG_IMAGE_URL__`,
  so a changed card is a changed URL and social crawlers refetch it.

## README banner

- 1280×400 PNG, same lockup and radar field, used at the top of `README.md`.
- It is documentation, not an app asset; the app never serves it.

## GitHub social preview

- 1280×640 PNG (`docs/assets/github-social.png`), the size GitHub uses for the
  repository social card. Same lockup, taller field.
- Upload it once under **Settings → General → Social preview**; GitHub has no API
  for this setting. Re-upload after regenerating the mark.
- The Open Graph card (`og-image.jpg`) remains the one crawlers fetch from the
  site; the GitHub card is only for repository links.

## Regenerating

`docs/assets/mark-source.png` is the raw generated art. The composer owns every
derived file:

```bash
python3 scripts/util/compose_brand.py                 # master + icons + card + banner
python3 scripts/util/compose_brand.py --only icons    # one group
```

It keys the navy field out of the source (alpha from the field distance), applies
one modest dilation to restore the stroke weight, crops to the mark, writes the
master with a provenance text chunk, then derives the tiles, the maskable scale,
the badge, the card, and the banner. It uses Pillow for raster work and `numpy`
for the keying/maskable maths; the card additionally needs `fontTools` +
`brotli` to instantiate the WOFF2. `numpy`, `fontTools`, and `brotli` are
build/test-only and live in `requirements-dev.txt`; Pillow is a runtime
dependency (`requirements.txt`) because the favicon pipeline also uses it, so the
composer and the checker run wherever the app itself can.

The checker is the gate. `check_brand_assets.py` (also executed by
`scripts/tests/test_brand_assets.py`) regenerates every derived asset from the
source into a temporary tree and compares **decoded pixels**, not just size,
format, or file presence, so a recoloured or hand-edited image fails even when
its metadata and references are valid. There is no script that rewrites these
files silently outside the composer, and no hand-edited PNG ships.

## Using the mark

- Place it on the deep navy tile or on a surface at least as dark. Do not place it
  on white; the glow disappears.
- Keep the 22% corner radius. The tile edge is part of the mark.
- Do not add a drop shadow, bevel, outline, or text lockup. The header already
  pairs the mark with the app name in Inter.
- Do not recolor it. Cyan/aqua is the measurement voice of the product.
- Minimum size is 16 px; at 96 px and below use the simplified 32/48/96 drawing,
  never the full dial. The full dial is the 192/512 px app and install mark.
