# Health Hub staging process

These scripts manage only the disposable loopback staging server. They do not install launchd jobs and do not touch production services.

From this directory's parent (`projects/personal-health-hub`):

```sh
export HEALTHKIT_INGESTION_TOKEN='inject-from-a-local-secret-store'
./scripts/staging_start.sh
curl http://127.0.0.1:28432/health
./scripts/staging_stop.sh
```

`staging_start.sh` explicitly sets `PERSONAL_HEALTH_HUB_ENABLE_RAW=true`, uses the project `.venv`, binds `127.0.0.1`, and defaults to the canonical synthetic database at `~/.hermes/cache/scratch/healthkit-staging/healthkit-staging.sqlite3` (with PID/log files in the same staging directory). Override only with environment variables when needed:

- `PERSONAL_HEALTH_HUB_STAGING_DIR`
- `PERSONAL_HEALTH_HUB_DB`
- `PERSONAL_HEALTH_HUB_STAGING_HOST`
- `PERSONAL_HEALTH_HUB_STAGING_PORT`
- `PERSONAL_HEALTH_HUB_STAGING_VENV`

The token is never stored by these scripts. The start script refuses to run unless `HEALTHKIT_INGESTION_TOKEN` is already present in the environment. The H6 test reads it from the environment inside Python; it is not passed as a positional argument or in the `env` command's argument vector. The stop script refuses to kill an unrelated process and will not automatically use `SIGKILL`.

## MacBook SSH tunnel

Run on the MacBook, using the existing SSH host alias or Tailscale address for the Mac mini:

```sh
ssh -N -T -o ExitOnForwardFailure=yes -L 28432:127.0.0.1:28432 <mac-mini-host-or-tailscale-name>
```

In another MacBook terminal:

```sh
curl --fail --silent --show-error http://127.0.0.1:28432/health
```

The tunnel protects the development HTTP hop. It is not an iPhone transport and does not replace native HTTPS, ATS, or Cloudflare Access validation.

## MacBook credential handoff without displaying the token

The current staging token is not in a dedicated macOS Keychain item. Until a
new token is deliberately provisioned, the secure H6 helper reads the existing
process credential over the authenticated SSH connection and injects it into
the test process without printing it:

```sh
./scripts/macbook_h6_secure_token_test.sh 100.64.0.10
```

Run this on the MacBook after checking out the backend branch. The helper first
tries the dedicated Keychain service
`personal-health-hub.healthkit.staging.origin-token`; if unavailable, it uses
the explicitly configured staging PID (`75899`) as a temporary fallback. It
does not write a Keychain item, restart Uvicorn, log the token, or place it in
an argument. The PID fallback is for isolated synthetic staging only and is
not a production authentication mechanism. After a dedicated Keychain item
has been provisioned, the same helper will prefer it automatically.

## Offline score and check-in reports

Use a private, self-contained SQLite snapshot (no WAL sidecars), never the live hub database. Both scripts open the input read-only.

```sh
python scripts/compare_scores_v1_v2.py /private/snapshot.sqlite --end YYYY-MM-DD --csv /private/scores.csv
python scripts/calibration_report.py --db /private/snapshot.sqlite --days 365
```

The comparison prints a JSON summary and, if requested, creates a new CSV with all 60 calendar days (including gaps), with separate v1 and v2 recovery, sleep and load columns. These outputs can contain personal health data; keep them private and out of Git. The calibration report uses only persisted v2 scores and exact calendar-day pairs, reports each metric and lag separately, and is descriptive, not a validation of the scores.

## Offline training load and resting-HR provenance

Run against a private, self-contained SQLite `.backup` copy, never the live hub database:

```sh
python scripts/training_load_audit.py /private/snapshot.sqlite --end YYYY-MM-DD \
  --suspect YYYY-MM-DD --revision "$(git rev-parse HEAD)" > /private/audit.md
```

The inclusive Hong Kong cutoff covers 90 calendar days. Repeat `--suspect` for each date designated before the audit; omit it to report training/health without targeted substitutions. The input is opened in SQLite read-only and query-only modes. Candidate v2 recovery and sleep are verified against its batch writer using isolated in-memory databases. Counterfactuals do not correct or label Apple samples as invalid. The report contains personal day/week aggregates; never commit it or the snapshot. No API, job, or deployment is involved.
