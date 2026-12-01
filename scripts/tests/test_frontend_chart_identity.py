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

    assert "initChart('modal-chart', buckets, true, requestedView, modelId, false)" in ranges
    assert "initChart('modal-chart', _healthBuckets, true, 'health', modelId, false)" in ranges
    assert "initChart('modal-chart', getHealthBuckets(), true, 'health', openId, false)" in modal
    assert "initChart('modal-chart', _modalBuckets, true, newView, openId, false)" in modal

    # A raw model-less call would silently reintroduce the defect.
    for source in (ranges, modal):
        for line in source.splitlines():
            if "initChart('modal-chart'" in line:
                assert "''" not in line, f"model-less modal chart: {line.strip()}"
