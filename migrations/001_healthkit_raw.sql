
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS healthkit_raw_migrations(version INTEGER PRIMARY KEY,applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE TEMP TABLE healthkit_raw_schema_guard(ok INTEGER NOT NULL CHECK(ok=1));
INSERT INTO healthkit_raw_schema_guard(ok)
SELECT CASE WHEN COALESCE(MAX(version),0) <= 1 THEN 1 ELSE 0 END FROM healthkit_raw_migrations;
DROP TABLE healthkit_raw_schema_guard;
CREATE TABLE IF NOT EXISTS healthkit_raw_samples(type TEXT NOT NULL,uuid TEXT NOT NULL,part INTEGER NOT NULL,hash TEXT NOT NULL,snapshot TEXT NOT NULL,expected INTEGER NOT NULL,body_json TEXT NOT NULL,ingested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid,part,hash));
CREATE TABLE IF NOT EXISTS healthkit_raw_tombstones(type TEXT NOT NULL,uuid TEXT NOT NULL,deleted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,PRIMARY KEY(type,uuid));
CREATE TABLE IF NOT EXISTS healthkit_raw_batches(request TEXT PRIMARY KEY,hash TEXT NOT NULL,ack_json TEXT NOT NULL,committed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
CREATE VIEW IF NOT EXISTS healthkit_raw_complete_snapshots AS
SELECT s.type,s.uuid,s.snapshot,MAX(s.rowid) AS committed_sequence FROM healthkit_raw_samples s
WHERE s.part>=0 AND NOT EXISTS(SELECT 1 FROM healthkit_raw_tombstones t WHERE t.type=s.type AND t.uuid=s.uuid)
GROUP BY s.type,s.uuid,s.snapshot HAVING COUNT(DISTINCT s.part)=MAX(s.expected);
INSERT OR IGNORE INTO healthkit_raw_migrations(version) VALUES(1);
COMMIT;
