# Home Energy

Reports on one home's electricity: daily consumption, tomorrow's prices, and what charging the car cost. FusionSolar supplies consumption and ENTSO-E the Belgian day-ahead prices. PostgreSQL stores them per day, FastAPI builds the reports, and n8n sends them to Discord.

[Architecture](docs/architecture.md) explains the data, the code and what to change when moving house.

## Setup

Requires Python 3.10+, uv and Docker. Copy `.env.example` to `.env` and fill in PostgreSQL, `ENTSOE_API_KEY` and the FusionSolar login. [`home.py`](src/home_energy/home.py) selects the plant.

```powershell
uv sync --locked
docker compose up -d --build --wait
```

Open the [API documentation](http://localhost:8000/docs). The API creates its tables at startup. It has no authentication, so keep it on a trusted LAN.

For development without the app container, run `docker compose up -d --wait db` and `uv run home-energy init-db`.

## Reports

| POST endpoint | Request | Result |
| --- | --- | --- |
| `/api/v1/reports/day-ahead` | `{"date":"2026-10-12"}` | High-price ranges, Dutch warning and PNG |
| `/api/v1/reports/usage/daily` | `{"date":"2026-10-10"}`, or `{}` for two days ago | Consumption, daily total, EV charging and PNG |
| `/api/v1/reports/ev/monthly` | `{"month":"2026-10","include_pdf":true}` | What EV charging added to the bill, per session, with an optional PDF |

**Day-ahead.** Accepts dates through tomorrow, once published. A warning needs a price above `threshold_eur_per_mwh` (328). The range then extends in both directions while prices stay above the threshold minus `hysteresis_eur_per_mwh` (90; use 0 for strict ranges). The chart shows the estimated household price in EUR/kWh, without capacity, fixed costs or the welcome discount; dates outside the known tariffs use the nearest one.

**Daily usage.** Accepts dates at least two days ago, because EV detection also needs the day after. EV charging is consumption above 2.159 kW for at least two hours, counted at [the month's measured EV power](docs/ev-estimation.md). `ev` is `null` for a home without EV charging.

**Monthly EV cost.** Needs a finished month with known tariffs. See [the method and its accuracy](docs/ev-cost.md).

Errors are `{status, error, code, retryable}`: 422 for invalid input, 502 for a provider or its data, 503 for missing prices, an incomplete month or the database, and 500 for configuration or processing.

## Commands

```powershell
uv run home-energy fill usage 2026-10-10
uv run home-energy fill prices 2026-10-08 --end-date 2026-10-10
uv run home-energy chart prices 2026-10-10 --output outputs/prices.png
uv run home-energy cost 2026-10
uv run home-energy ev-cost 2026-10 --output outputs/ev-cost-2026-10
```

`fill` stores missing days and skips stored ones. `chart` reads stored prices only. `cost` and `ev-cost` store nothing; [their options](docs/ev-cost.md#commands) cover invoices and capacity.

## Deployment

Push to `main`; the rest is automatic:

1. [GitHub Actions](.github/workflows/deploy.yml) runs the tests, builds and smoke-tests the image, and publishes it to `ghcr.io/daans8/home-energy`. Documentation-only pushes are skipped.
2. It then points the `deploy` branch at that image. Portainer polls the branch and redeploys the stack.
3. Once the app is healthy, `n8n-sync` overwrites the n8n workflows from [deploy/n8n](deploy/n8n), matched by name. To rename one, set `renamedFrom` to its old name in the template. New workflows are activated; existing ones stay on or off.

The repository is the source of truth: edits made in n8n are lost at the next deployment. Workflows removed from the repository must be deleted in n8n by hand.

### One-time setup

- GitHub: in the `home-energy` package settings, under **Manage Actions access**, give this repository the **Write** role.
- Portainer: create the stack from this Git repository with reference `refs/heads/deploy`, Compose path `deploy/compose.portainer.yaml` and **GitOps updates** by polling. Set `PGUSER`, `PGPASSWORD`, `ENTSOE_API_KEY`, `FUSIONSOLAR_USERNAME`, `FUSIONSOLAR_PASSWORD` and `N8N_API_KEY`. The defaults for the other variables are in the Compose file.
- n8n: keep one Discord bot credential.

### Discord messages

| Workflow | Schedule (Brussels) | Channel |
| --- | --- | --- |
| Day-ahead prices | 19:00, for tomorrow | `daily-energy-digest`; high prices also go to `home-alerts` |
| Daily energy usage | 08:00, for two days ago | channel `1563919880233689248` |
| Monthly EV cost | 2nd of the month at 08:00, for last month | channel `1587558040419303608`, with a PDF |

Failures go to `admin` after up to six attempts, ten minutes apart. `admin` is also the test channel.

Running a workflow manually sends its messages. A manual daily usage run publishes every day from `start_date` through two days ago; set `test_date` to send one day.

### Test locally

```powershell
docker compose --profile n8n up -d --build --wait
```

Open http://localhost:5678, create the owner account, a Discord bot credential and an API key, and put the key in `.env` as `N8N_LOCAL_API_KEY`. Then load the workflows:

```powershell
docker compose run --rm --build n8n-sync
```

Locally, every message goes to `admin` without role mentions, and schedules stay off. Use **Run manually** in n8n.

## Checks

```powershell
uv run --locked python -m unittest discover -s tests
node tests/test_n8n_workflows.mjs
```

Set `HOMEENERGY_TEST_DATABASE=1` with PostgreSQL running to include the database tests. [tests/README.md](tests/README.md) says what is worth testing, and [deploy/smoke_test.py](deploy/smoke_test.py) tests the built image.
