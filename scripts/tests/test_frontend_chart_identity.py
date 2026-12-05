"""The modal chart carries the model key its data belongs to.

Regression: ``modal.js`` and ``modal-ranges.js`` initialized the modal chart
with ``''``, so ``chart._modelId`` was always empty. Tooltips already read
``chart._buckets``, which made the defect latent, but per-chart identity (the
cleanup re-init path, cached reloads, and any future consumer) was untruthful.
The initializer owns the assignment; these are its only two call sites.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
JS = ROOT / "frontend" / "js"


def test_modal_chart_receives_the_open_model_key():
    ranges = (JS / "modal-ranges.js").read_text(encoding="utf-8")
    modal = (JS / "modal.js").read_text(encoding="utf-8")

    assert "initChart('modal-chart', buckets, true, requestedView, modelId, false, modalChartFocusFallback)" in ranges
    assert "initChart('modal-chart', _healthBuckets, true, 'health', modelId, false, modalChartFocusFallback)" in ranges
    assert "initChart('modal-chart', getHealthBuckets(), true, 'health', openId, false, modalChartFocusFallback)" in modal
    assert "initChart('modal-chart', _modalBuckets, true, newView, openId, false, modalChartFocusFallback)" in modal

    # A raw model-less call would silently reintroduce the defect.
    for source in (ranges, modal):
        for line in source.splitlines():
            if "initChart('modal-chart'" in line:
                assert "''" not in line, f"model-less modal chart: {line.strip()}"


def test_pending_chart_queue_is_a_map_and_is_cleared_with_the_observer():
    """Lazy chart state is keyed by canvas id, not a growing counter list.

    Instrumentation showed the pending set cycling 16 -> 14 -> 16 with no
    growth. This locks the two properties that make that true: the queue is a
    `Map` keyed by canvas id, and tearing down the observer clears it, so a
    future refactor to an array/counter cannot leak one entry per render.
    """
    from _frontend_harness import brace_body

    chart = (JS / "chart.js").read_text(encoding="utf-8")
    assert "const _pendingCharts = new Map();" in chart, (
        "the pending chart queue must stay a Map keyed by canvas id"
    )
    assert "_pendingCharts.length" not in chart, (
        "an array-style length read on the Map would silently be undefined"
    )
    start = chart.index("export function disconnectLazyChartObserver()")
    body = brace_body(chart, chart.index("{", start))
    assert "_pendingCharts.clear();" in body, (
        "disconnecting the lazy observer must release every pending canvas"
    )
    assert "_stopCleanupTimer();" in body
