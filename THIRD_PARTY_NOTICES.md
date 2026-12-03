# Third-party notices

ModelWatcher is released under the [MIT License](LICENSE). This file is the notice for the components the repository redistributes directly: the self-hosted frontend assets and the production npm tree (`package-lock.json` is the authoritative inventory, checked by `scripts/tests/test_third_party_notices.py`). The container image additionally installs Python dependencies from `requirements.lock` and serves the compiled Tailwind bundle; each carries its own license metadata in the image and lock files, and `pip`/npm retain their license files in the installed trees.

## Inter

- **Files**: `frontend/fonts/inter-latin-wght-normal.woff2` (variable weight, latin subset)
- **Copyright**: Copyright 2016 The Inter Project Authors (https://github.com/rsms/inter)
- **License**: SIL Open Font License 1.1. The full text is in [frontend/fonts/OFL.txt](frontend/fonts/OFL.txt).
- **Used by**: the self-hosted dashboard font (`@font-face` in `frontend/index.html`) and the brand card renderer (`scripts/util/compose_brand.py`).

## Chart.js

- **Files**: `frontend/js/vendor/chart.umd.min.js`, which also bundles `@kurkle/color`
- **Copyright**: (c) 2024 Chart.js Contributors. The bundled `@kurkle/color` is (c) 2023 Jukka Kurkela.
- **License**: MIT (text below)
- **Used by**: every dashboard chart (`frontend/js/chart.js` and helpers).

## chartjs-adapter-date-fns

- **Files**: `frontend/js/vendor/chartjs-adapter-date-fns.bundle.min.js`
- **Copyright**: (c) 2022 chartjs-adapter-date-fns Contributors
- **License**: MIT (text below)
- **Used by**: the Chart.js time scale and its tick formatting (`frontend/js/chart.js`).

## date-fns

- **Files**: bundled inside `frontend/js/vendor/chartjs-adapter-date-fns.bundle.min.js`
- **Copyright**: Copyright (c) 2021 Sasha Koss and Lesha Koss https://kossnocorp.mit-license.org
- **License**: MIT (text below)
- **Used by**: date parsing, formatting, and tooltip labels on the chart time axis.

## Audit runner packages (npm)

The audit runner is a production dependency, so `npm ci --omit=dev` installs it and its dependency tree into the image. Every package below except the runner itself publishes its own `LICENSE` file inside `node_modules`; that file is the copy that travels with the package.

| Package | License | Copyright / notice |
|---------|---------|--------------------|
| `@syntheticlab/synbad` | MIT | Copyright (c) the `@syntheticlab/synbad` authors (package author: `@reissbaker`). The published package carries no license file, so the MIT text below is its notice. |
| `commander`, `@commander-js/extra-typings`, `structural` | MIT | Each ships its own `LICENSE` in `node_modules`. |
| `openai` | Apache-2.0 | Ships its own `LICENSE` in `node_modules` (nested under the audit runner), unmodified. |
| `typescript` | Apache-2.0 | Ships its own `LICENSE` in `node_modules`, unmodified. |

## MIT License

The permission notice below applies to Chart.js, @kurkle/color, chartjs-adapter-date-fns, date-fns, `@syntheticlab/synbad`, `commander`, `@commander-js/extra-typings`, and `structural`, each with the copyright line recorded above.

```text
MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
