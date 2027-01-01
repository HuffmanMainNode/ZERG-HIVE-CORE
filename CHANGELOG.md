# Changelog

Repository change history. Entries here do not imply that a release has been published.

## Unreleased

### Added
- Explicit human, agent, and service principal type in worker registration and roster output.
- Immutable principal type per worker ID; re-registration cannot silently impersonate another principal type.
- Re-registration preserves quarantine and cooldown lifecycle states instead of resetting workers to AVAILABLE.
- Time-bounded worker cooldowns through `set_worker_state(..., cooldown_seconds=...)` and CLI `--cooldown-seconds`.
- Automatic cooldown expiry on the next worker claim, with a `WORKER_COOLDOWN_COMPLETED` event.
- Roster output for remaining cooldown time.
- SQLite migration for the `cooldown_until` worker field, preserving existing databases.
- Tests for timed cooldown expiry, indefinite manual cooldown, invalid durations, CLI parsing, and legacy database migration.

### Boundaries
- Cooldown duration is operator-configured and limited to 1–86,400 seconds.
- Indefinite manual cooldown remains available.
- The timer does not clear MAINTENANCE, QUARANTINED, OFFLINE, DRAINING, or RETIRED states.
- This is not adaptive fatigue detection, automated worker health remediation, or a human-wellness claim.
- No release has been published for this change.
