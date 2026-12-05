# Personal Health Hub

A self-hosted hub that pulls my training and health data from several sources into one place, computes evidence-based metrics, and serves them to a web dashboard and an iOS app. It runs 24/7 on a home Mac mini.

> This is a public, sanitized mirror of a private repository. It is updated automatically: every change passes a privacy/secret scan before it is published here. No personal health data is included; fixtures and tests use synthetic data.

## What it does

- **Ingestion** from Intervals.icu, Garmin FIT files, Nightscout / CGM, and Apple HealthKit (via the companion iOS app), with idempotent, append-only raw storage and per-source cursors.
- **Analytics** (`backend/app/hubanalytics/`): training load, readiness and recovery from HRV baselines, efficiency-factor trends, glucose time-in-range and GMI, fueling guidance, energy-aware route suggestions. Each metric cites its source literature and records its definition version.
- **Coach**: daily and weekly reviews built from a minimized, redacted context; LLM provider is pluggable and can be disabled.
- **Web UI** (`backend/app/web/`): Chinese-first responsive dashboard with route maps.
- **iOS bridge** (`ios/HealthKitBridge*`): SwiftUI app that reads HealthKit with anchored queries, queues batches in SQLite (WAL), and uploads them over authenticated HTTPS with durable ACKs.
- **Operations**: launchd jobs for ingest, backups, archive and push notifications; release/rollback scripts; zero-trust access via Cloudflare Access and a private tailnet.

## Architecture

```text
Intervals.icu ─┐
Garmin FIT  ───┤                      ┌─> metrics / analytics ─> FastAPI ─> web UI
Nightscout  ───┼─> source adapters ─> raw store ─> SQLite                └─> iOS app
iOS HealthKit ─┘   (cursors, retries,  (append-only,       └─> coach context ─> LLM (optional)
                    dedupe)             hashed)
```

See [architecture.md](architecture.md), [data-contract.md](data-contract.md) and [HUB_CLIENT_CONTRACT.md](HUB_CLIENT_CONTRACT.md).

## Run locally

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # placeholders only
python -m pytest -q           # ~660 tests, synthetic data
python -B -m synthetic_p0.verify
```

## Tech

Python 3.12, FastAPI, SQLite, vanilla JS, SwiftUI + HealthKit, launchd, Cloudflare Access, Tailscale.

## License

MIT. See [LICENSE](LICENSE).
