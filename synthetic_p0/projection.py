"""Read one declared synthetic HealthKit stream from complete raw snapshots."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

from .analytics.robust_baseline import Observation

# Explicit synthetic feed: this marker does not identify a real Apple or Garmin device,
# nor does ingest infer a measurement context from the raw HealthKit type.
SDNN_TYPE = 'HKQuantityTypeIdentifierHeartRateVariabilitySDNN'
SYNTHETIC_BUNDLE = 'example.invalid.phh.synthetic.night-rest'
STORED_IDENTITY = ('SDNN', 'apple_healthkit', 'night_rest')
AS_OF = datetime(2026, 11, 1, 22, tzinfo=timezone.utc)


QUERY = """
WITH ranked AS (
    SELECT uuid, snapshot, ROW_NUMBER() OVER (
        PARTITION BY uuid ORDER BY committed_sequence DESC
    ) AS recency
    FROM healthkit_raw_complete_snapshots WHERE type = :type
)
SELECT sample.uuid, json_extract(body_json, '$.start'), json_extract(body_json, '$.value')
FROM ranked
JOIN healthkit_raw_samples AS sample
  ON sample.type = :type AND sample.uuid = ranked.uuid AND sample.snapshot = ranked.snapshot
WHERE recency = 1 AND sample.part = 0 AND sample.expected = 1
  AND json_extract(body_json, '$.source.bundle') = :bundle
  AND json_extract(body_json, '$.canonicalUnit') = 'ms'
  AND json_type(body_json, '$.start') IN ('integer', 'real')
  AND json_type(body_json, '$.value') IN ('integer', 'real')
  AND json_extract(body_json, '$.value') > 0
"""


def read_sdnn(path: Path) -> tuple[tuple[Observation, ...], bool]:
    """Return UTC-dated committed observations and a future-observation flag."""
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute(QUERY, {'type': SDNN_TYPE, 'bundle': SYNTHETIC_BUNDLE}).fetchall()
    metric, source, context = STORED_IDENTITY
    observations = []
    future = False
    for uuid, start, value in rows:
        if start > AS_OF.timestamp():
            future = True
            continue
        try:
            day = datetime.fromtimestamp(start, tz=timezone.utc).date()
        except (ValueError, OverflowError, OSError):
            continue
        observations.append(Observation(metric=metric, day=day, value=value, source=source,
                                        measurement_context=context, coverage_ratio=1.0, event_id=uuid))
    return tuple(observations), future
