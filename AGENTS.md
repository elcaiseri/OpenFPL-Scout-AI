# OpenFPL Scout AI

## Setup and checks

Run commands from the repository root. Use Python 3.12 and `uv sync --locked`
to create or update `.venv`. CI runs both suites, using Node.js 22 for the
dashboard tests.

```sh
uv run python -m unittest discover -s tests
node --test tests/frontend_loading.test.cjs
```

For local development, run `uv run --all-groups uvicorn main:app --reload`;
`--all-groups` adds the libraries the saved models need. The app does not start
without model files at the paths in `config/config.yaml`. Keep generated models,
data and local `.env` credentials out of Git. Use fixtures and mocked FPL
responses for repeatable tests.

## Where to make changes

- Update routes in `main.py` and response schemas in `src/models.py`. Check
  `static/script.js` for consumers when changing the API.
- Keep official FPL data handling in `src/official_fpl.py`. Optional enrichment
  in `src/fpl_data_inference.py` may fill missing stats only. Preserve the
  official-only fallback when enrichment fails.
- Keep the feature contract in `src/features.py` aligned with the saved models.
  Exclude future matches from historical features. Coordinate changes to the
  model library pins in `pyproject.toml` with retraining.
- Scout selection in `src/scout.py` enforces positional and club limits without
  a budget. Manager transfer suggestions in `src/transfers.py` must be affordable.
  Cover changes to these rules with focused tests under `tests/`.

CI handles patch releases on `main`. For an intentional minor or major release,
use `uv version --bump minor` or `uv version --bump major` to keep the lockfile
and project version in sync.
