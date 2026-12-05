# Security Controls

- API binds to `127.0.0.1` only in Phase 1.
- Intervals.icu is GET-only; no write methods are implemented or called.
- API key is intended to come from macOS Keychain; it is never stored in source, logs, command-line arguments, or project files.
- Raw FIT, GPX, TCX, SQLite, WAL/SHM, exports, and environment files are ignored by Git.
- API responses omit file-system paths and credentials.
- The database is outside the Git worktree and uses SQLite WAL.
- No third-party LLM receives health data in Phase 1.
- Existing Hermes, Cloudflare, Tailscale, SSH, Token Monitor and WebUI services are outside this project's process/configuration scope.

## Current credential blocker

`security find-generic-password -s personal-health-hub.intervals-icu.api-key -a hub -w` returns exit code 36 while metadata lookup succeeds. This indicates that secret retrieval requires permitted Keychain user interaction in the current execution context. No ACL, system security setting, or Keychain item was changed. The authenticated probe remains blocked.
