# Personal Health Hub — HealthKit Bridge Architecture (H0/H1)

- Status: design baseline; no iPhone entitlement, signing, production deployment, or network exposure performed
- Branch: `feat/healthkit-bridge-h2-ingestion`
- Isolation: additive `healthkit_*` tables and standalone ingestion app; Garmin/Intervals modules and production services are not modified

## Findings from H0

The real code repository is `/Users/example/workstation/repos/AI-Workspace`, branch `feat/personal-health-hub-phase1` before this isolated branch. The Dropbox project directory contains prior reports but not executable source. The existing backend is Python/FastAPI with SQLite and a local-only MVP. Current branch had a pre-existing uncommitted modification to `projects/personal-health-hub/tests/test_phase1.py`; it was preserved unchanged.

Xcode is not installed on the Mac mini: `xcode-select` points to CommandLineTools and `xcodebuild` reports that full Xcode is required. Swift 6.2 is available, but iOS compilation and signing are unverified. Tailscale is running; no network or firewall state was changed. Existing listeners occupy several ports; the HealthKit service must use a separately probed loopback/Tailscale endpoint only after approval.

## Boundaries

```text
Apple Watch -> Apple Health -> iPhone HealthKit Bridge
                                  |
                                  | authenticated HTTPS, explicit user action
                                  v
                         standalone HealthKit Ingestion API
                                  |
                    healthkit_* raw + normalized + sync state
                                  |
                         future unified read/query layer
```

The bridge is a separate source adapter. It does not call Garmin or Intervals.icu code, does not reuse their sync cursors, and does not alter their database rows. A HealthKit outage therefore cannot fail either existing source sync.

## HealthKit MVP data model

Each sample carries `source_record_id`, optional source revision, source bundle/device name when HealthKit exposes it, metric type, UTC start/end, original timezone offset, value, unit, metadata, and ingestion timestamps. Point measurements use equal start/end timestamps; interval samples preserve both timestamps.

Sleep stages are represented as separate interval samples with `sleep_stage` metadata. `inBed` is never added to `awake`, `REM`, `core`, `deep`, or `asleep`; duration aggregation must choose one non-overlapping stage policy before calculating totals. HRV remains `heartRateVariabilitySDNN` in `ms` and is never merged with RMSSD or provider-specific HRV.

## Sync state machine

`authorized -> initial_window_selected -> querying -> queued -> uploading -> acknowledged -> checkpointed`.

Failures transition to `queued` with bounded retry metadata. A deletion acknowledgement is independent from sample upload. Anchors are owned per HealthKit object type and persisted only on-device; a full reconciliation is an explicit user action. Background delivery is best-effort and must not be presented as fixed-latency service.

## Security and operations

The iOS credentials are stored in Keychain and sent only over certificate-validated HTTPS. The preferred H4.2 transport is `iPhone -> Cloudflare Access Service Auth -> Cloudflare Tunnel -> 127.0.0.1 FastAPI`; iPhone Tailscale/WARP is not a required dependency. Cloudflare Access authenticates the device with `CF-Access-Client-Id` and `CF-Access-Client-Secret`, while the backend independently verifies `X-HealthKit-Token` using constant-time comparison. Tokens must be independently revocable/rotatable. The existing Hermes Access application and Tunnel ingress are not modified by design; production exposure requires a separate change plan and approval.

Raw health samples are not written to ordinary logs. Database files stay outside the repository and should use restrictive permissions and encrypted backup. Synthetic fixtures are used for tests; real HealthKit data is not copied into Git, Dropbox reports, or chat.

## H4.2 Cloudflare transport boundary

The proposed hostname is `health.example.com`, protected by a separate Cloudflare Access Self-hosted Application and Service Auth policy. The existing `hermes.example.com` application remains unchanged. The existing cloudflared process is token-managed by a root LaunchDaemon; its current Serve/ingress configuration must be read from the Cloudflare dashboard/API before any route is added. A new route must target only `http://127.0.0.1:<approved-port>`, preserve the existing catch-all, and never use Funnel or a public FastAPI bind.

The iOS request carries three independent application headers: `CF-Access-Client-Id`, `CF-Access-Client-Secret`, and `X-HealthKit-Token`. The first two are Cloudflare edge credentials; the third is the origin credential. All three are Keychain-backed, never compiled into Swift source, logs, or reports. A device-specific Access Service Token and origin token are revoked together during unpairing. A failed Access response must not advance HealthKit anchors.

## Deferred iOS work

The iOS project must be created and built on the MacBook with full Xcode. It will request only the MVP read permissions, implement `HKAnchoredObjectQuery`, deletion handling, Keychain-backed configuration, manual sync first, then observer/background delivery. Device entitlement approval, signing, and real iPhone acceptance remain pending.
