# Home Energy

FusionSolar consumption, estimated EV charging and Belgian day-ahead prices from ENTSO-E. PostgreSQL stores source snapshots. FastAPI serves daily and monthly reports to n8n. Dates use **Europe/Brussels**, power uses **kW**, energy uses **kWh** and prices use **EUR/MWh**.

## Setup

Requires Python 3.10+, uv and Docker. Copy `.env.example` to `.env`; configure PostgreSQL, `ENTSOE_API_KEY` and FusionSolar credentials.

Plant identity, timezone, portal hosts and request defaults are shared in [usage/constants.py](src/home_energy/usage/constants.py). Update those constants for another installation; credentials alone do not select a different plant. Requests use the selected day's local midnight and a fresh timestamp. The captured request lives in the test fixtures. Huawei's winter interpretation of `timeZone=2.0` and `X-Timezone-Offset=120` is still unverified.

```powershell
uv sync --locked
docker compose up -d --build --wait
```

The API initializes its database schema at startup. Open [API documentation](http://localhost:8000/docs); `/health/live` checks the process and `/health/ready` checks PostgreSQL. The API is intended for a trusted LAN and has no authentication.

For local Python development, start `docker compose up -d --wait db`, then run `uv run home-energy init-db`.

## Report APIs

| POST endpoint | JSON request | Result |
| --- | --- | --- |
| `/api/v1/reports/ev/daily` | `{"date":"2026-10-10"}` or `{}` | Consumption readings, EV blocks, totals and a base64 PNG with EV blocks overlaid |
| `/api/v1/reports/ev/monthly` | `{"month":"2026-10"}` or `{"month":"2026-10","include_pdf":true}` | Estimated EV bill increase including VAT, charging kWh, average cost and chronological sessions, with an optional Dutch PDF |
| `/api/v1/reports/day-ahead` | `{"date":"2026-10-12","threshold_eur_per_mwh":"328","hysteresis_eur_per_mwh":"90"}` | Price analysis, `success`/`warning`, warning text and a base64 PNG |

Usage accepts dates **at least two days ago**; `{}` selects two days ago in Brussels. EV detection requires **two continuous hours above 2.159 kW**, using two hours of boundary context on each side. The EV power is fixed per calendar month: the median drop at clean charging stops in the two months before it, rounded to 0.001 kW. Daily and monthly reports share it and return it as `ev_model`; see [how we estimate it](docs/ev-estimation.md). No baseload is subtracted. The requested day and both adjacent days must have finished. Missing days are fetched once and stored only when every consumption interval and the daily total are available; stored days are immutable and reused. Successful reports always return `status: "complete"`. Yesterday and today are rejected with 422; incomplete consumption or required context returns 502.

Usage returns Decimal powers/energies as strings and timestamps with Brussels offsets. The daily total comes from FusionSolar's `totalUsePower`; it is separate from integrating the sampled curve. See [EV estimation](docs/ev-estimation.md) for calibration evidence.

Price dates extend through tomorrow once published. The trigger defaults to **328 EUR/MWh** and the nonnegative hysteresis margin to **90 EUR/MWh**, about 0.50 and 0.40 EUR/kWh at the household tariff. A warning region is a contiguous run strictly above trigger minus margin that contains at least one price strictly above the trigger. With the defaults, a peak above 328 colours its neighbouring intervals above 238 red in both directions; 238 breaks a region, and 328 alone does not trigger one. Nearby peaks join while intervening prices stay above 238. Regions are clipped to the requested day.

The chart shows the estimated household price in **EUR/kWh** per interval, from `estimated_import_price()` in [billing/calculation.py](src/home_energy/billing/calculation.py): supplier markup, certificates, distribution, excise and 6% VAT, without capacity, fixed costs or the welcome discount. For December 2026 that is `0.001113 × P + 0.1349` with `P` in EUR/MWh; see [the tariff](docs/ev-cost.md). Dates outside the configured tariffs use the nearest one. The axis runs from 0 to 0.40 EUR/kWh with a tick every 0.10. It extends to 0.05 beyond the highest price when that needs more room, and below 0 only when the household price is negative.

Trigger and margin stay in day-ahead EUR/MWh; the chart legend shows them converted. Red steps, `high_price_ranges`, and the Dutch warning text describe the same regions. The response echoes `threshold_eur_per_mwh` and `hysteresis_eur_per_mwh` as exact Decimal strings. Both settings are optional; existing n8n requests adopt the defaults automatically. Set `hysteresis_eur_per_mwh` to `"0"` for strict threshold ranges. Both report statuses return HTTP 200. Errors use `{status,error,code,retryable}`: 422 invalid input, 502 provider/data failure, 503 unavailable prices/database, or 500 configuration/processing failure. n8n controls scheduling and retries.

Monthly EV reports use the `ev-cost` calculation for completed months covered by the configured tariff. They return the estimated household totals with and without EV charging and their difference, using the same injection credit in both totals. The response gives energy to three decimal places, cost to cents, and both per-kWh rates to four decimal places, as decimal strings. The monthly average is `null` when no charging was detected. With `include_pdf: true`, the same response also contains `pdf` (base64), `pdf_filename` and `pdf_mime_type`. Missing or incomplete usage, boundary context or market prices return HTTP 503 with `code: "incomplete_month"` and `source_issues` entries containing `source` and `day`. [Monthly EV cost method](docs/ev-cost.md)

## CLI and investigation

```powershell
uv run home-energy fill usage 2026-10-10
uv run home-energy fill prices 2026-10-08 --end-date 2026-10-10
uv run home-energy chart prices 2026-10-10 --output outputs/prices.png
uv run home-energy chart prices 2026-10-10 --output outputs/prices-strict.png --threshold 328 --hysteresis 0
uv run --locked home-energy cost 2026-09
uv run --locked home-energy ev-cost 2026-09 --output outputs/ev-cost-2026-09
uv run --locked home-energy investigate ev 2026-09-01 --end-date 2026-10-23 --fetch --output outputs/ev-investigation-2026-09-01_2026-10-23
```

Usage fills accept past days and reject incomplete consumption or missing daily totals before storage. Repeated fills skip stored dates; price charts read stored data. The EV investigation exports real-data graphs, CSV tables, a PDF and an HTML index. Investigation dates must be at least two days ago; both adjacent context days are stored in the database. Omit `--fetch` to reuse stored data.

Price charts and `examples/day_ahead_prices.py` accept `--threshold` (default 328) and `--hysteresis` (default 90), both in EUR/MWh. Zero hysteresis disables range expansion.

The read-only `cost` command calculates EnergyVision electricity charges for a month or billing period. The read-only `ev-cost` command estimates what EV charging added to a Brussels calendar month’s bill and can export sessions and priced quarters. Add `--stored-only` to run without provider access. See the [monthly EV cost method](docs/ev-cost.md).

## Structure

Both report domains follow the same responsibilities: **ingestion service → repository → analysis → report service → HTTP serialization**. Report services orchestrate this flow: first ingest missing dates, then reload committed snapshots, analyse them, and render a PNG. HTTP routes serialize completed reports; they do not fetch providers or construct charts.

```text
src/home_energy/
├── cli.py                   # CLI commands and service wiring
├── filling.py               # Shared range loop, progress, and failures
├── api/
│   ├── app.py               # Dependency wiring and application lifecycle
│   ├── routes.py            # HTTP serialization
│   ├── schemas.py           # Request and response contracts
│   └── errors.py            # Safe HTTP error translation
├── prices/
│   ├── entsoe.py            # Provider access and normalization
│   ├── ingestion.py         # Missing-day ingestion and date policy
│   ├── repository.py        # SQL persistence and snapshot queries
│   ├── analysis.py          # Pure price analysis
│   ├── report.py            # Analysis, warnings, and rendered report
│   ├── chart.py             # Price figure construction
│   └── models.py            # Price snapshot types
├── usage/
│   ├── fusionsolar.py       # Provider access
│   ├── auth.py              # Provider authentication
│   ├── energy_balance.py   # Provider payload parsing
│   ├── ingestion.py         # Missing-day ingestion and date policy
│   ├── repository.py        # SQL persistence and snapshot queries
│   ├── consumption.py       # Consumption validation and context helpers
│   ├── daily.py             # Pure daily usage analysis
│   ├── ev.py                # Shared EV detection
│   ├── calibration.py       # Monthly EV power from clean charging stops
│   ├── report.py            # Daily EV report and PNG rendering
│   ├── chart.py             # EV figure construction
│   ├── models.py            # Usage snapshot and analysis types
│   └── constants.py         # Fixed plant and provider settings
├── database/
│   ├── connection.py        # PostgreSQL connections and configuration
│   ├── schema.py            # Shared repository connections and schema setup
│   └── schema.sql           # Tables and constraints
├── charts/
│   ├── lines.py             # Shared figures, PNG rendering, and exports
│   └── style.py             # Shared chart styling
└── investigations/ev/
    ├── analysis.py          # Offline EV hypotheses
    ├── calibration.py       # Calibration experiments
    └── report.py            # Investigation figures, tables, PDF, and HTML

tests/                       # Unit, HTTP, and database integration tests
examples/                    # Python ingestion and analysis examples
docs/                        # Chart conventions and EV methodology
deploy/                      # Deployment scripts and configuration
└── n8n/                     # Report scheduling and delivery workflows
```

Package `__init__.py` files are omitted from the map. Use this responsibility breakdown when extending the project:

| Change | Where it belongs |
| --- | --- |
| Provider requests, authentication, or payload normalization | Domain provider adapters: `prices/entsoe.py`, `usage/fusionsolar.py`, `usage/auth.py`, `usage/energy_balance.py` |
| Fetch missing dates, manage client lifetime, validate data before storage | Domain `ingestion.py` services; reuse the root `filling.py` loop |
| SQL writes, transactions, queries, and snapshot reconstruction | Domain `repository.py`; shared connection/schema support in `database/` |
| Price rules, consumption analysis, or EV detection | `prices/analysis.py`, `usage/daily.py`, `usage/consumption.py`, `usage/ev.py`; these do not fetch providers or render images |
| Compose a completed report and render its PNG | Domain `report.py`, using domain `chart.py` and shared `charts/` |
| HTTP fields, encoding, or error responses | `api/schemas.py`, `api/routes.py`, `api/errors.py`; wire services in `api/app.py` |
| Offline calibration and investigation exports | `investigations/ev/`; optional fetching uses usage ingestion |

**Prices:** `DayAheadPriceIngestionService.fill()` ensures a stored price day; the repository reloads it; `analyse_prices()` calculates actual-price warnings; `DayAheadReportService` returns `PriceReport` with PNG bytes; the route encodes those bytes and formats the response.

**Usage:** `UsageIngestionService.fill()` ensures complete snapshots for the requested day and both adjacent days; the repository reloads that range; `analyse_daily_usage()` calculates consumption and EV blocks; `EVUsageReportService` returns `EVUsageReport(usage, png)`; the route serializes the analysis and image.

Ingestion opens one provider client only when a date is missing and closes it on success or failure. Existing dates require no provider configuration. Each completed day commits independently; a failed range can resume without refetching earlier days. Repositories retain defensive `save_day()` validation and atomic, immutable inserts. Reports always analyse committed snapshots, including when another ingestion wins a concurrent insert. A rendering failure leaves stored days available for retries.

For Python callers, use ingestion services instead of repository `fill()` methods:

```python
from datetime import date
from home_energy.usage import EnergyBalanceRepository, UsageIngestionService

repository = EnergyBalanceRepository()
UsageIngestionService(repository).fill(date(2026, 10, 10))
day = repository.load_day(date(2026, 10, 10))
```

The price equivalent is `DayAheadPriceIngestionService(repository).fill(...)`. Both report services accept a repository, an optional `ingestion_service` using that repository, and an injectable `now` clock. `create_app()` accepts `report_service` for prices and `ev_report_service` for completed EV reports. `DailyUsageService`, `DataFetcher`, and the old `usage/filling.py` module have been replaced by these services.

See the [chart style guide](docs/chart-style-guide.md), [EV methodology](docs/ev-estimation.md), and [Python examples](examples/).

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
| Electricity and EV usage | 08:00, for two days ago | channel `1563919880233689248` |
| Monthly EV cost | 2nd of the month at 08:00, for last month | channel `1587558040419303608`, with a PDF |

Failures go to `admin` after up to six attempts, ten minutes apart. `admin` is also the test channel.

Running a workflow manually sends its messages. A manual EV run publishes every day from `start_date` through two days ago; set `test_date` to send one day.

### Test locally

```powershell
docker compose --profile n8n up -d --build --wait
```

Open http://localhost:5678, create the owner account, a Discord bot credential and an API key, and put the key in `.env` as `N8N_LOCAL_API_KEY`. Then load the workflows:

```powershell
docker compose run --rm --build n8n-sync
```

Locally, every message goes to `admin` without role mentions, and schedules stay off. Use **Run manually** in n8n.

## Verification

```powershell
uv run --locked python -m unittest discover -s tests
```

Set `HOMEENERGY_TEST_DATABASE=1` to include PostgreSQL integration tests in disposable schemas. Deployment checks are available in [deploy/smoke_test.py](deploy/smoke_test.py).

With Node.js installed, run `node tests/test_n8n_profiles.mjs` to check report selection, retry limits, Discord message splitting, and workflow connections without sending Discord messages.
