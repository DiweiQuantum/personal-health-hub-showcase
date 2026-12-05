# Personal Health Hub — Data Contract v0

## Provenance invariants

Every imported or derived record must carry:

- `source_system` and `source_category`
- `source_record_id` where supplied
- `source_fetched_at`
- `source_revision` or content hash
- `schema_version` and parser/calculation version
- `quality_flags` and explicit missingness

Raw provider payloads are append-only. Normalized rows may be superseded by a newer source revision but are never silently overwritten without a lineage record.

## Metric identity

A health metric is identified by:

```text
(date_or_timestamp, metric_name, unit, source_system, source_device, aggregation)
```

`source_device` and `aggregation` are mandatory when meaningful. HRV metrics such as RMSSD and SDNN remain separate metric names. Sleep stages remain source-specific until a documented mapping is approved.

## Activity identity and deduplication

Preferred key:

```text
(source_system, source_record_id)
```

Fallback key, only when a provider ID is absent:

```text
(source_system, normalized_start_time, activity_type, duration_seconds, distance_meters)
```

Fallback matches must be marked as uncertain and reviewed; they must not cause source data deletion.

## Time and units

- Store timestamps in UTC plus the original local timezone/offset when supplied.
- Store duration in seconds, distance in metres, power in watts, heart rate in bpm, cadence in rpm, and temperature in Celsius.
- Preserve the provider unit and raw value when conversion is applied.
- Do not infer a value from a missing field.

## Metric calculation requirements

A derived metric must declare:

- formula and version;
- required fields and minimum coverage;
- source/provider precedence;
- time window and timezone rule;
- quality thresholds;
- uncertainty or inapplicability conditions.

Initial examples: FTP/eFTP, TSS, CTL, ATL, TSB, IF, NP, power zones, power-duration curve, HR drift, and time-in-zone. Provider-computed values take precedence when their provenance is available; locally computed values are labelled `derived_local`.

## AI evidence contract

Each AI report must reference:

- report date and data cutoff;
- exact metric/date evidence IDs;
- source and calculation versions;
- missingness and uncertainty;
- actionable recommendation;
- non-medical disclaimer when appropriate.

The context builder must omit raw GPS, raw FIT payloads, direct identifiers, and unrelated health records by default. An explicit local setting disables third-party AI transmission.
