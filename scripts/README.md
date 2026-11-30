# scripts/

Developer tooling for the ModelWatcher backend. The test suite, its isolation model, and the CI gates are documented in [docs/DEVELOPMENT.md#testing](../docs/DEVELOPMENT.md#testing); this page only covers what is unique to this directory.

## Structure

| Directory | Purpose |
|-----------|---------|
| `tests/` | The repository's pytest suite. Run it with `npm test` or `python3 -m pytest scripts/tests/ -v`; the linked testing section lists every suite and the invariant it protects. It opens a real temporary SQLite database through the `fresh_db` fixture, so "isolated" does not mean database-free. |
| `util/` | Standalone gates and generators. Each exits non-zero on failure, so CI and the tests can invoke them directly. |

## Utilities

| Script | Purpose | Run |
|--------|---------|-----|
| `util/_check_imports.py` | Import-graph gate: no import cycle, leaf modules stay leaves, nothing imports `main`, and domain modules never import a transport module (`routes`, `push_routes`, `http_utils`, `middleware`). | `python3 scripts/util/_check_imports.py [backend-dir]` |
| `util/check_built_css.py` | Release gate: the built/served Tailwind bundle defines every utility the frontend uses, and its banner version equals `package-lock.json`'s resolved `tailwindcss`. `--url` checks the exact file a deployment serves. | `python3 scripts/util/check_built_css.py [path]` or `--url URL` |
| `util/check_brand_assets.py` | Brand gate: icons, maskable scale, push badge, social cards, and the `__OG_IMAGE_URL__` / `__SITE_URL__` absolute-URL contract. | `python3 scripts/util/check_brand_assets.py` |
| `util/scale_test_db.py` | Generates a synthetic SQLite database plus matching `config/*-scale-test.yaml` for scale testing. `--data-dir` / `--config-dir` redirect every output so a run never touches the deployment tree. | `python3 scripts/util/scale_test_db.py --help` |
| `util/sync_github_tree.sh` | Rebuilds the public mirror's orphan branch from `main`'s tree, deletions included, in a throwaway worktree. Maintainers only; see the script header. | `scripts/util/sync_github_tree.sh [--dry-run] ["commit message"]` |
