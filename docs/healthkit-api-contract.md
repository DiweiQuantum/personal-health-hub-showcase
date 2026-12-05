# HealthKit Ingestion API Contract v0.1

The API is additive and mounted on the existing Personal Health Hub FastAPI application. It uses the existing runtime database after the HealthKit migration is applied; it does not create a parallel production database. All timestamps are ISO-8601 UTC strings; `timezone` preserves the originating offset or IANA identifier when available.

## Authentication

Every HealthKit endpoint requires `X-HealthKit-Token`. When fronted by Cloudflare Access, requests also require the edge headers `CF-Access-Client-Id` and `CF-Access-Client-Secret`; the FastAPI origin does not trust those headers as a replacement for its own token. The server reads the expected origin token from process configuration; no token belongs in source, Git, logs, or ordinary Dropbox files. Missing or invalid credentials return `401` without revealing which condition occurred. The current repository does not provision a production token; that must use an independently managed, restricted configuration or system secret store.

## `POST /api/v1/healthkit/samples`

Request:

```json
{
  "samples": [
    {
      "source_record_id": "hk-record-1",
      "source_revision": "1",
      "source_bundle_id": "com.apple.health",
      "source_name": "Apple Watch",
      "metric_type": "restingHeartRate",
      "start_time": "2026-10-21T22:00:00Z",
      "end_time": "2026-10-21T22:00:00Z",
      "timezone": "+08:00",
      "value": 52.0,
      "unit": "count/min",
      "metadata": {"aggregation": "sample"}
    }
  ]
}
```

The response contains only counts and identifiers, never sample values:

```json
{"accepted": 1, "duplicates": 0, "rejected": 0, "ids": ["hk-record-1"]}
```

A repeated `(source_record_id, source_revision)` is a duplicate and does not create another normalized row. A changed revision is a new version and remains traceable to the same source record. The server accepts the canonical snake_case names and the H3.2 Swift Codable aliases (`id`, `metricType`, `start`, `end`, `sourceName`, `sourceBundleID`, `deviceName`) for compatibility; new clients should use snake_case.

## `POST /api/v1/healthkit/deletions`

```json
{"source_record_ids": ["hk-record-1"]}
```

The response reports counts only. Deletions are recorded as tombstones; raw rows are not silently removed. A later reconciliation layer may hide tombstoned records from normal queries.

## `GET /api/v1/healthkit/status`

Returns service status, sample/deletion counts, and the last ingestion time. It never returns sample values, metadata, or tokens.

## Validation rules

- MVP metrics: `sleepAnalysis`, `heartRateVariabilitySDNN`, `restingHeartRate`; optional: `heartRate`, `respiratoryRate`, `oxygenSaturation`.
- Values must be finite and units must be non-empty.
- `end_time >= start_time`.
- Sleep samples require a recognized stage metadata value: `inBed`, `awake`, `rem`, `core`, `deep`, or `asleep`.
- Batch size is bounded to protect the local service.
