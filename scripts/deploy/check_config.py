#!/usr/bin/env python3
"""Deployment config preflight: validate the mounted config with this image's loader.

Run inside the candidate image (mounted read-only from the deploy checkout) by
``scripts/deploy/update.sh`` before the service is stopped. A release that adds
a required ``config/app.yaml`` key, or ships a document the image's validators
reject, would otherwise fail at import time on the next start and take a
healthy service down; this check refuses the release while the previous
container is still running.

The acceptance rules are the candidate image's own: ``backend.config._load_yaml``
resolves the same ``MW_APP_YAML`` / ``MW_MODELS_YAML`` / ``MW_AUDITS_YAML``
overrides and environment placeholders the server uses, and
``backend.config_validation.validate_documents()`` is the loader's one shared
validation sequence - the same call ``reload_config()`` makes before it mutates
anything. The checker never restates the individual validators, so it cannot
accept a document the server refuses at startup, and a validator added to that
sequence is automatically part of this preflight. This
script performs no reload, opens no database, imports no application entry point,
and starts no scheduler: the only filesystem effect is ``backend.state`` creating
the throwaway ``MW_DATA_DIR`` the caller supplies (which must not already exist,
so it can never be the deployment's own data directory), so the deployment's data
directory, database, and VAPID keys are never touched.

Exit codes: 0 = the config is acceptable to this image; 1 = refused (one
single-line reason on stderr, which the updater bounds before it logs it).
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    # The image's app root is the working directory Compose gives the service -
    # the same anchor its own `uvicorn backend.main:app` command imports from -
    # while this file is mounted at /opt. A script's sys.path[0] is its own
    # directory, so add the working directory before importing the image's
    # modules; no image path is repeated in the deploy script.
    sys.path.insert(0, os.getcwd())

    # backend.state creates MW_DATA_DIR at import, and that is the check's only
    # write. Require a path that does not exist yet: the deployment's data
    # directory (database, VAPID keys) already does, so a compose environment
    # entry that somehow outranked the updater's -e cannot redirect the import
    # at live deployment state.
    data_dir = os.environ.get("MW_DATA_DIR", "")
    if not data_dir:
        raise RuntimeError("MW_DATA_DIR is not set; the preflight needs a throwaway data directory")
    if os.path.exists(data_dir):
        raise RuntimeError(
            f"MW_DATA_DIR {data_dir} already exists; the preflight must not reuse deployment state"
        )

    # Imported after the docstring so a missing/incompatible module is reported
    # as one preflight failure by __main__ below, never as a traceback.
    from backend.config import _load_yaml
    from backend.config_validation import validate_documents

    app_cfg = _load_yaml("app.yaml")
    models_cfg = _load_yaml("models.yaml")

    # audits.yaml is optional; only a missing file selects "auditing disabled",
    # exactly as reload_config() reads it.
    try:
        audits_doc = _load_yaml("audits.yaml", required=False)
    except FileNotFoundError:
        audits_doc = {}

    # The loader's one validation sequence, in the loader's order. Do not call
    # an individual validator here: a restated subset is how this preflight
    # came to accept a document the server refuses at startup.
    validate_documents(app_cfg, models_cfg, audits_doc)

    # The check must stay read-only. Importing the database layer or the app
    # entry point is the drift this guard exists to catch: both would make the
    # preflight depend on deployment state it must not read.
    forbidden = sorted({"backend.main", "backend.db"} & set(sys.modules))
    if forbidden:
        raise RuntimeError(
            "the config loader imported " + ", ".join(forbidden)
            + "; the preflight must run without the application entry point or database"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # one single-line reason, never a traceback
        message = " ".join(f"{type(exc).__name__}: {exc}".split())
        print(f"config preflight failed: {message}", file=sys.stderr)
        raise SystemExit(1) from None
