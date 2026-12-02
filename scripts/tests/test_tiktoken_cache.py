"""The tiktoken encoding must be a cache, not a startup network dependency.

tiktoken fetches an uncached encoding with no timeout, so importing
``backend.streaming`` on a cold cache used to download ``o200k_base.tiktoken``
and fail (or hang) offline. The contracts here are:

* the image pre-seeds the cache at build time and points ``TIKTOKEN_CACHE_DIR``
  at it (checked against the Dockerfile text);
* a bare-metal run without the variable gets a persistent per-user cache, with
  the environment variable still authoritative;
* a cold cache plus a failing transport logs one remedy and falls back to chunk
  counts instead of aborting the process, while a warm cache uses the real
  encoder.

No test here touches the network: the cold case replaces tiktoken's file reader
with a raising stand-in, and the warm case copies an existing cache file.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import site
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
ENCODING_URL = "https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken"
ENCODING_KEY = hashlib.sha1(ENCODING_URL.encode()).hexdigest()
REMEDY = "Pre-seed it on offline hosts"

COLD_SCRIPT = """
import json
import backend.streaming as s
from backend import state as st
st.c.stall_visible_ms = 1000
st.c.stall_hiccup_ms = 1000
st.c.hiccup_multiplier = 3
result = s.compute_stream_metrics(
    "probe", False, 100, 10.0, 10.3, 10.0, 10.2,
    [10.0, 10.1, 10.2], [s._count_tokens(t) for t in ("a", "bb", "ccc")],
    3, 0, 3, 0,
    None, None, "stop", None, None, 200, False, None, None, None, [],
    test_type="health",
)
print(json.dumps({
    "encoder": s._enc is not None,
    "count": s._count_tokens("hello world"),
    "token_count": result.get("token_count"),
    "completion_tokens": result.get("completion_tokens"),
    "chunk_token_ratio": result.get("chunk_token_ratio"),
    "tps": result.get("tps"),
}))
"""

WARM_SCRIPT = """
import json
import backend.streaming as s
print(json.dumps({"encoder": s._enc is not None,
                  "count": s._count_tokens("hello world"),
                  "empty": s._count_tokens("")}))
"""

STATE_SCRIPT = """
import json
import os
from pathlib import Path
import backend.state as st
path = st.TIKTOKEN_CACHE_DIR
exists = bool(path) and Path(path).is_dir()
print(json.dumps({
    "path": path,
    "env": os.environ.get("TIKTOKEN_CACHE_DIR"),
    "mode": oct(Path(path).stat().st_mode & 0o777) if exists else None,
    "exists": exists,
}))
"""


def _usersite() -> str:
    """Keep the real dependency tree importable when HOME moves to a temp dir."""
    return site.getusersitepackages()


def _env(home: Path | None = None, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    if home is not None:
        env["HOME"] = str(home)
        env["PYTHONPATH"] = os.pathsep.join(
            part for part in (_usersite(), env.get("PYTHONPATH")) if part
        )
    for key in ("TIKTOKEN_CACHE_DIR", "XDG_CACHE_HOME"):
        env.pop(key, None)
    env.update(extra)
    return env


def _run(code: str, env: dict[str, str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
        **kwargs,
    )


def _offline_env(tmp_path: Path, **extra: str) -> tuple[dict[str, str], Path]:
    """Env whose tiktoken lookups raise, so any cold read is a local failure."""
    cache = tmp_path / "cache"
    cache.mkdir()
    offline = tmp_path / "offline"
    offline.mkdir()
    (offline / "sitecustomize.py").write_text(
        "import tiktoken.load\n\n"
        "def _no_network(*args, **kwargs):\n"
        "    raise ConnectionError('network disabled by test')\n\n"
        "tiktoken.load.read_file = _no_network\n",
        encoding="utf-8",
    )
    env = _env(TIKTOKEN_CACHE_DIR=str(cache), **extra)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(offline), env.get("PYTHONPATH")) if part
    )
    return env, cache


def test_cold_cache_falls_back_to_chunk_counts_and_logs_the_remedy(tmp_path):
    env, cache = _offline_env(tmp_path, MW_DATA_DIR=str(tmp_path / "data"))
    result = _run(COLD_SCRIPT, env)

    assert result.returncode == 0, result.stderr
    assert result.stderr.count(REMEDY) == 1, result.stderr
    assert str(cache) in result.stderr
    assert "unavailable" in result.stderr
    assert list(cache.iterdir()) == [], "the failing fetch must not create a cache file"

    observed = json.loads(result.stdout)
    assert observed == {
        "encoder": False,
        "count": 0,
        "token_count": 3,
        "completion_tokens": None,
        "chunk_token_ratio": None,
        "tps": 15.0,
    }


def test_warm_cache_uses_the_real_encoder_without_network(tmp_path):
    candidates = [
        os.environ.get("TIKTOKEN_CACHE_DIR"),
        str(Path(tempfile.gettempdir()) / "data-gym-cache"),
        str(Path.home() / ".cache" / "modelwatcher" / "tiktoken"),
    ]
    source = next(
        (Path(base) / ENCODING_KEY for base in candidates if base and (Path(base) / ENCODING_KEY).is_file()),
        None,
    )
    if source is None:
        _missing_warm_cache()

    cache = tmp_path / "cache"
    cache.mkdir()
    shutil.copyfile(source, cache / ENCODING_KEY)
    env = _env(TIKTOKEN_CACHE_DIR=str(cache), MW_DATA_DIR=str(tmp_path / "data"))
    result = _run(WARM_SCRIPT, env)

    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["encoder"] is True
    assert observed["count"] > 0
    assert observed["empty"] == 0


def _missing_warm_cache() -> None:
    """A missing encoder is a failure unless the run explicitly opts out.

    CI warms ``o200k_base`` in its own step, so a missing cache means the warm
    step was skipped or did not land in ``TIKTOKEN_CACHE_DIR``. Silently
    skipping here removed the real-encoder path from every CI run.
    """
    if os.environ.get("MW_ALLOW_TIKTOKEN_SKIP") == "1":
        pytest.skip("MW_ALLOW_TIKTOKEN_SKIP=1 explicitly allows the real-encoder test to be skipped")
    pytest.fail(
        "no warm o200k_base cache on this host; run "
        "`python -c \"import tiktoken; tiktoken.get_encoding('o200k_base')\"` "
        "with the same TIKTOKEN_CACHE_DIR, or set MW_ALLOW_TIKTOKEN_SKIP=1 to opt out"
    )


def test_missing_encoder_is_a_failure_unless_explicitly_allowed(monkeypatch):
    monkeypatch.delenv("MW_ALLOW_TIKTOKEN_SKIP", raising=False)
    with pytest.raises(pytest.fail.Exception):
        _missing_warm_cache()
    monkeypatch.setenv("MW_ALLOW_TIKTOKEN_SKIP", "1")
    with pytest.raises(pytest.skip.Exception):
        _missing_warm_cache()


def test_ci_warms_the_encoding_before_pytest():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "tiktoken.get_encoding('o200k_base')" in ci
    assert "TIKTOKEN_CACHE_DIR: ${{ runner.temp }}/tiktoken" in ci
    # Ordering is this test's contract; the exact suite flags belong to
    # test_pytest_config.py (one owner for the CI invocation).
    assert ci.index("tiktoken.get_encoding('o200k_base')") < ci.index(
        "python -m pytest scripts/tests/"), (
        "CI must warm the encoding before the suite that needs it")


def test_unset_cache_var_defaults_to_the_shared_per_user_cache(tmp_path):
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    home.mkdir()
    xdg.mkdir()
    result = _run(
        STATE_SCRIPT,
        _env(home, XDG_CACHE_HOME=str(xdg), MW_DATA_DIR=str(tmp_path / "data")),
    )

    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    expected = xdg / "modelwatcher" / "tiktoken"
    assert observed["path"] == str(expected)
    assert observed["env"] == str(expected)
    assert observed["exists"] is True
    assert observed["mode"] == "0o700"


def test_home_is_the_fallback_and_the_env_override_stays_authoritative(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    result = _run(
        STATE_SCRIPT,
        _env(home, MW_DATA_DIR=str(tmp_path / "data")),
    )
    assert result.returncode == 0, result.stderr
    expected = home / ".cache" / "modelwatcher" / "tiktoken"
    assert json.loads(result.stdout)["path"] == str(expected)
    assert expected.is_dir()

    override = tmp_path / "override"
    result = _run(
        STATE_SCRIPT,
        _env(
            home,
            TIKTOKEN_CACHE_DIR=str(override),
            XDG_CACHE_HOME=str(tmp_path / "xdg"),
            MW_DATA_DIR=str(tmp_path / "data2"),
        ),
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["path"] == str(override)
    assert observed["env"] == str(override)
    assert observed["exists"] is False, "state must not replace or pre-create an explicit cache"


def test_missing_home_warns_once_and_leaves_the_default_alone(tmp_path):
    env = _env(MW_DATA_DIR=str(tmp_path / "data"))
    env.pop("HOME", None)
    result = _run(STATE_SCRIPT, env)

    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed == {"path": None, "env": None, "mode": None, "exists": False}
    assert result.stderr.count("neither XDG_CACHE_HOME nor HOME is available") == 1


def test_image_preseed_owns_the_cache_path():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken" in text
    preseed = 'tiktoken.get_encoding(\'o200k_base\')'
    assert preseed in text, "the image must instantiate the encoding at build time"
    env_line = text.index("ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken")
    run_line = text.index(preseed)
    assert env_line < run_line, "the seed must run with the image cache path"
    assert run_line < text.index("USER appuser"), "the seed must run before dropping privileges"
    assert 'test -n "$(ls -A /opt/tiktoken)"' in text, "an empty seed directory must fail the build"
