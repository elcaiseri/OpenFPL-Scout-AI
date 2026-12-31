# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

OpenFPL predicts Fantasy Premier League points per Gameweek and picks a 15-player squad. It is one FastAPI service (`main.py` + `src/`) that also serves a build-free vanilla JS dashboard (`static/`), deployed to Cloud Run on every push to `main`.

## Commands

Python 3.12 and [uv](https://docs.astral.sh/uv/). No linter or formatter is configured.

```bash
uv sync                                          # app + test dependencies
uv sync --all-groups                             # also scikit-learn/xgboost/catboost, needed to load the real models
uv run --all-groups uvicorn main:app --reload    # http://localhost:8000, Swagger at /docs

uv run python -m unittest discover -s tests      # all Python tests
uv run python -m unittest tests.test_scout       # one module; append .Class.test_name for one test
node --test tests/frontend_loading.test.cjs      # all frontend tests
node --test --test-name-pattern="squad" tests/frontend_loading.test.cjs

uv run --with weasyprint python -m scripts.build_report_pdf   # rebuild static/report/*.pdf
```

- The server does not start without the four model files at the `models.*.path` entries of `config/config.yaml`. `models/`, `data/` and `trainer*.py` are gitignored, so a fresh clone cannot run the app. The tests need neither models nor network: they inject fakes through `FPLScout`'s constructor (`model_loader`, `official_client`, `fpl_data_provider`, `data_archive`) or replace `main.scout`.
- Bearer-protected routes read `VALID_API_KEYS` (comma-separated) from the environment or `.env`.

## Prediction pipeline

`FPLScout` (`src/scout.py`) is built once in the FastAPI lifespan as the global `main.scout`. `get_official_predictions(gameweek)` is the entry point for every prediction route:

1. **Deadline passed:** `DataArchive.frozen_forecast` returns the archived pre-deadline forecast unchanged. A closed Gameweek without one is predicted once and frozen on that first recall.
2. **Still open:** `_live_predictions` serves a per-Gameweek in-memory cache, and concurrent requests share one prediction. A cached forecast is dropped early if official availability changes.
3. **Predicting** (`_predict_live`): official history (`src/official_fpl.py`) → optional FPL Data enrichment (`src/fpl_data_inference.py`) → `prepare_recent_player_features` (`src/features.py`) → ensemble → archive (`src/data_archive.py`).

The model predicts one row per *fixture*. Rows are clipped, summed per player (double Gameweeks add up, blanks give 0), then scaled by `availability_factor`. GW1 without usable history uses an ownership-based cold start instead of the models.

`select_optimal_team` is greedy by expected points, within position quotas and three players per club, and deliberately ignores price. `src/team_rating.py` scores a manager's picks against that squad, and `src/transfers.py` suggests swaps, which *do* respect the manager's bank.

Metadata (`gameweek`, `frozen`, `refresh_due`, `inference`, `source`, `app_version`, ...) travels in `DataFrame.attrs`. Keep it intact when transforming a predictions frame, because `main.py` builds responses from it.

## Constraints that span files

- **Nothing runs outside a request.** Cloud Run only gives CPU during requests, so there are no background tasks. The public `/api/scout` may return a stale forecast with `refresh_due: true`; the page then calls `POST /api/scout/refresh`, and `POST /api/scout/sync-results` after rendering a frozen squad.
- **One service instance.** The archive orders writes with an in-process lock.
- **Frozen forecasts never change**, and forecast files are written only before the deadline, by every live prediction. Match history is saved after each deadline until it is complete (nobody skipped, results final, enrichment applied), then not again before the next one; the open Gameweek's metadata file, always written last, lists what is still missing in `history_archive.pending`.
- **Official FPL is authoritative.** Enrichment only fills missing values, only for the configured season (player IDs are reassigned every season), and falls back to official-only on failure. The archive also fails open: neither may break a prediction.
- **Feature contract.** Models whose `feature_names_in_` differs from `MODEL_FEATURES` in `src/features.py` are rejected at startup, so changing features or their order requires a retrain. `inference.history_window` (3) must match training; the default of 5 in code is not what production uses.
- **Pinned model libraries.** The `[tool.uv]` constraints and `xgboost-cpu` in `pyproject.toml` match the versions that saved the models. Move them only together with a retrain.
- **Team names** are mapped to the training labels by `TEAM_NAME_ALIASES` in `features.py`; promoted clubs may need an entry.

## API and frontend

- `/api` is generated from the registered routes, grouped by `OPENAPI_TAGS`; a route needs one of those tags to be listed. Blocking calls go through `run_in_threadpool`, and official-data routes through `_official_call`, which maps upstream errors to 404/502.
- `static/script.js` is a single file of object modules (`dataLoader`, `dashboardRenderer`, `gameweekManager`, `teamRating`, `festive`, ...) exposed as `window.FPLScoutApp`. The frontend tests run it in a Node `vm` with a minimal fake DOM, so new DOM APIs may need adding to the fakes.
- `main.py` adds content hashes to the exact quoted paths in `VERSIONED_ASSETS` when serving `index.html`. Register a new stylesheet or script there. `/assets` images are cached for a day, so give a changed image a new file name.

## Versioning

The version lives only in `[project] version` in `pyproject.toml`. After a merge to `main` that changes the app, CI raises the patch version itself (`.github/scripts/auto-version.sh`). Bump by hand only for a larger step, in the pull request: `uv version --bump minor`.

`README.md` covers configuration, archive layout and deployment in detail; `Docs.md` covers API responses, and `Official-FPL-API-Kit.md` the route map.
