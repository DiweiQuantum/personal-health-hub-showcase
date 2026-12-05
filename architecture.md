# Personal Health Hub — Architecture and Directory Plan

## Runtime boundary

- Backend: Python 3.12+ target, FastAPI, Pydantic, SQLAlchemy/SQLModel only if justified by the schema.
- Frontend: React + TypeScript + Tailwind CSS; Chinese-first labels and responsive layout.
- Storage: one independent SQLite database in a runtime-only directory, not Git or ordinary Dropbox project documents.
- Deployment: Docker Compose definition prepared after the local MVP works; initial service binds to `127.0.0.1` only.
- External reads: Intervals.icu REST API and approved Apple Health import path. No provider writes in Phase 1.
- AI: deterministic metrics first; LLM receives a minimized, redacted aggregate context and can be disabled.

## Components

```text
source adapters -> sync engine -> raw immutable store -> normalizer -> SQLite
                                                        -> metric engine -> API -> web UI
                                                        -> AI context builder -> LLM adapter
```

### Source adapters

- `intervals_icu`: Athlete, Activities, Wellness, Fitness, Power Curves, Calendar.
- `garmin_fit`: optional local read-only importer for existing FIT archive; never deletes or rewrites source files.
- `apple_health_import`: explicit user-provided export or future iPhone bridge; schema records source and metric definition.

### Sync engine

- Cursor per source/category/date range.
- Idempotency key: `(source, source_record_id, source_revision)` where available.
- Raw payloads append-only, content-hashed, redacted from logs.
- Retry with bounded exponential backoff; classify authentication, rate-limit, transport, schema, and decode errors.
- A run ledger records start/end, counts, cursor, error class, and parser version.

### Metric engine

Prefer provider-computed values when present. Every derived metric stores `definition_id`, formula/version, input coverage, and calculation timestamp. FTP and athlete settings are temporal records, not mutable singletons.

### API and UI

Read endpoints are separated from sync-control endpoints. UI shows data provenance and a visible real/example-data badge. No UI action can mutate the source platform in Phase 1.

## Proposed directory

```text
projects/personal-health-hub/
  backend/
    app/
      api/                 # read-only HTTP routes and health checks
      config/              # typed settings; no secrets committed
      db/                  # models, migrations, repositories
      sources/             # Intervals.icu, Garmin FIT, Apple Health adapters
      sync/                # cursors, run ledger, retries, dedupe
      metrics/             # deterministic formulas and provenance
      coach/               # context minimization and AI adapters
    tests/
      unit/
      contract/
      integration_readonly/
  frontend/
    src/
      pages/               # dashboard, analysis, recovery, coach, calendar, settings
      components/
      api/
      charts/
      i18n/
  deploy/
    compose.yaml           # prepared, not activated in Phase 0
    env.example            # names/placeholders only
    healthcheck.sh
    logrotate.conf
  docs/
    data-contract.md
    threat-model.md
    backup-and-rollback.md
    operations.md
  scripts/
    audit/                 # aggregate-only probes; never commit raw health data
  .gitignore
```

## Initial SQLite entities

- `source_payloads`: source, category, remote ID, fetched timestamp, content hash, schema version, encrypted/raw-storage reference.
- `sync_runs`: source/category, requested range, cursor, status, counts, error class, timestamps.
- `activities`: canonical activity identity, type, start/end, summary, source references, duplicate group.
- `activity_streams`: activity, stream name/unit, time basis, values stored outside ordinary logs, source reference.
- `wellness_daily`: date, metric name, value/unit, source device, aggregation, quality flags.
- `fitness_daily`: date, provider values, source and definition version.
- `athlete_settings_history`: FTP/weight/zones, effective-from/to, source and confidence.
- `calendar_events`: planned sessions and external references, read-only initially.
- `metric_definitions`: name, formula, version, prerequisites, applicability.
- `ai_reports`: report type/date, evidence references, model metadata, uncertainty, user-visible text.

## Port and process plan

- Development backend candidate: `127.0.0.1:18432`, re-probe immediately before use.
- Frontend development port: choose at launch after probe; never assume 5173 is free.
- No binding to `0.0.0.0` in Phase 1.
- Do not create a LaunchAgent, restart Hermes, alter Cloudflare, alter Tailscale, or alter SSH without separate approval.
