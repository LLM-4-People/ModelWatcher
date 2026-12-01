# scripts/

Developer tooling for the ModelWatcher backend. The test suite, its isolation model, and the CI gates are documented in [docs/DEVELOPMENT.md#testing](../docs/DEVELOPMENT.md#testing); this page only covers what is unique to this directory.

## Structure

| Directory | Purpose |
|-----------|---------|
| `deploy/` | The zero-touch host updater: a systemd or cron installer and the update cycle it runs. See [docs/DEPLOYMENT.md](../docs/DEPLOYMENT.md). |
| `tests/` | The repository's pytest suite. Run it with `npm test` or `python3 -m pytest scripts/tests/ -v`; the linked testing section lists every suite and the invariant it protects. It opens a real temporary SQLite database through the `fresh_db` fixture, so "isolated" does not mean database-free. |
| `util/` | Standalone gates and generators. Each exits non-zero on failure, so CI and the tests can invoke them directly. |

## Utilities

| Script | Purpose | Run |
|--------|---------|-----|
| `util/_check_imports.py` | Import-graph gate: no import cycle, leaf modules stay leaves, nothing imports `main`, and domain modules never import a transport module (`routes`, `push_routes`, `http_utils`, `http_cache`, `middleware`). | `python3 scripts/util/_check_imports.py [backend-dir]` |
| `util/check_built_css.py` | Release gate: the built/served Tailwind bundle defines every utility the frontend uses, and its banner version equals `package-lock.json`'s resolved `tailwindcss`. `--url` checks the exact file a deployment serves. | `python3 scripts/util/check_built_css.py [path]` or `--url URL` |
| `util/check_brand_assets.py` | Brand gate: icons, maskable scale, push badge, social cards, the `__OG_IMAGE_URL__` / `__SITE_URL__` absolute-URL contract, and a full regeneration from `docs/assets/mark-source.png` compared pixel-for-pixel. | `python3 scripts/util/check_brand_assets.py` |
| `util/check_runtime_lock.py` | Runtime-parity gate: every applicable `requirements.lock` entry is installed at the locked version, so the test environment is the runtime set the image ships. | `python3 scripts/util/check_runtime_lock.py` |
| `util/docker_oci_labels.sh` | One owner for the image's OCI provenance labels (`revision`, `source`, `version`, `title`); both the publish and no-push CI builds consume its `labels` step output. A plain local build uses the Dockerfile defaults instead. | `scripts/util/docker_oci_labels.sh` (CI step; prints `key=value` lines) |
| `util/compose_brand.py` | Regenerates the master mark and every derived brand asset from `docs/assets/mark-source.png`. | `python3 scripts/util/compose_brand.py [--only master,icons,og,banner,social]` |
| `util/pin_structure.py` | Size-ratchet generator: re-pins `FILE_ALLOWLIST` and `FUNCTION_ALLOWLIST` in `scripts/tests/test_structure.py` from the measured tree, importing the test's own counters so every entry is the exact measurement. `--check` (default) exits 1 with a unified diff on drift; `--write` adds entries above a cap, removes entries at/below it, and is idempotent. | `python3 scripts/util/pin_structure.py --check` (default) or `--write` |
| `util/regen_requirements_lock.py` | Regenerates `requirements.lock` from `requirements.txt` with the pinned uv resolution. | `python3 scripts/util/regen_requirements_lock.py` |
| `util/scale_test_db.py` | Generates a synthetic SQLite database plus matching `config/*-scale-test.yaml` for scale testing. `--data-dir` / `--config-dir` redirect every output so a run never touches the deployment tree. | `python3 scripts/util/scale_test_db.py --help` |
| `util/sync_github_tree.sh` | Rebuilds the public mirror's orphan branch from `main`'s tree, deletions included, in a throwaway worktree. Maintainers only; see the script header. | `scripts/util/sync_github_tree.sh [--dry-run] ["commit message"]` |

## Deployment

| Script | Purpose | Run |
|--------|---------|-----|
| `deploy/install.sh` | One-time host setup: `--schedule systemd` (default) writes the service + timer; `--schedule cron` writes one tagged block into the invoking user's crontab (no sudo, refuses root, output appended to `--log PATH`, default `${XDG_STATE_HOME:-$HOME/.local/state}/modelwatcher/update.log`). Both modes run the first update synchronously and leave the schedule re-running `update.sh`. The service runs as the deploying user, not root. | `sudo scripts/deploy/install.sh --compose-file PATH [options]` or `scripts/deploy/install.sh --schedule cron --compose-file PATH [options]` (`--help` lists build/image modes, branch, interval, schedule, log, health URL, and `--uninstall`) |
| `deploy/update.sh` | One update cycle: fast-forwards the checkout and rebuilds (build mode) or pulls the compose service's image and compares its digest (image mode), stops with a 60 s grace, waits for health, and rolls back on a failed start or health check. Driven by the installed timer or cron entry; safe to run by hand. | `scripts/deploy/update.sh` (environment from the unit or cron line; the script header lists `MW_MODE`, `MW_BRANCH`, and friends) |
