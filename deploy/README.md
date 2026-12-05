# Health Hub production release artifacts

These files are templates and operator tools only. This branch does not install,
load, start, stop, or modify the production `18432` service.

## Intended layout

```text
/Users/example/Library/Application Support/PersonalHealthHub/releases/<sha>/
  backend/
  venv/
  deploy/healthkit_service_wrapper.sh
/Users/example/Library/Application Support/PersonalHealthHub/current -> releases/<sha>
/Users/example/Library/Application Support/PersonalHealthHub/secrets/healthkit-origin-token
/Users/example/Library/Logs/PersonalHealthHub/
```

The release root must not be a Git worktree. The secret file is read at runtime,
never put in `ProgramArguments`, Git, Dropbox or ordinary logs. The launchd plist
is a template with placeholders and is not installed by this branch.

`backup_sqlite.py` uses a read-only source connection and SQLite Backup API. Its
output is a protected snapshot plus a value-free manifest. `preflight.sh` is
static/runtime metadata validation only. `release_switch.sh` and `rollback.sh`
require explicit confirmation variables and are not run by the H8.1 exercise.
