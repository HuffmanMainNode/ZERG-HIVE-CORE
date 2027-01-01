# Zerg Hive Core Runtime

A durable local scheduler for bounded, contract-governed worker execution.

## Install

Hive declares ZERG-TASK-CONTRACTS as a direct dependency pinned to an audited Git commit in `pyproject.toml`. Install Hive and its contract engine together:

```bash
python -m pip install .
```

## Initialize a project

```bash
zerg-hive init --root /path/to/repository --db .zerg/hive.sqlite3 --max-active-workers 4
```

## Register a worker and enqueue a contract

```bash
zerg-hive register-worker --worker-id worker-01 --role implementer --adapter codex-cli --principal-type agent --capabilities python.test,git.patch
zerg-hive workers
zerg-hive doctor
zerg-hive worker-heartbeat --worker-id worker-01
zerg-hive worker-state --worker-id worker-01 --state COOLDOWN --reason scheduled-recovery-interval --cooldown-seconds 900
zerg-hive add --contract task.json
zerg-hive claim --worker-id worker-01 --lease-seconds 120
```

A claim returns the contract, a one-time lease token, a lease ID, and expiry. Only the token hash is stored. The worker calls start, renews with heartbeat, and returns a result containing a lowercase SHA-256 patch digest.

## Acceptance and recovery

Returned tasks enter REVIEW_PENDING. They become ACCEPTED only when an Ed25519-signed verification receipt matches the task ID and patch digest, its signing-key fingerprint matches the supplied public key, and every required contract gate is present and successful. The worker cannot accept its own result. Hive validates receipt structure against the packaged canonical schema in ZERG-TASK-CONTRACTS before checking the Ed25519 signature.

Expired leases become EXPIRED, not automatically requeued. Recovery requires explicit operator confirmation that the process has stopped and the workspace has been rolled back. Cancellation is cooperative: workers receive the cancellation request on heartbeat and must acknowledge only after stopping.

## Implemented scheduler capabilities

- SQLite WAL persistence with transactional state transitions.
- Worker registration explicitly distinguishes human, agent, and service principals; role/adapter matching, required-capability matching for Task Contract 0.2.0, and concurrency limits.
- Queue aging adds one effective priority point per hour waited, reducing starvation of long-waiting lower-priority tasks; task ordering remains deterministic for a fixed queue state.
- Worker lifecycle states include AVAILABLE, COOLDOWN, MAINTENANCE, QUARANTINED, OFFLINE, DRAINING, and RETIRED. State changes require an operator reason and are rejected while the worker owns active leases. COOLDOWN may be manual (no automatic expiry) or time-bounded with `--cooldown-seconds` (1–86,400 seconds); the next claim after expiry reactivates the worker and records a completion event. Other lifecycle states are never auto-cleared by the cooldown timer.
- Worker roster reports declared capabilities, active leases, concurrency limits, available slots, and heartbeat-derived HEALTHY/STALE/UNKNOWN liveness. A worker must call worker-heartbeat periodically; the CLI does not itself host a daemon.
- The non-mutating doctor report summarizes worker states, liveness, task states, active leases, capacity, stale workers, expired tasks, and review backlog. It reports attention items only; it does not restart workers, alter tasks, or remediate automatically.
- Existing Hive databases are migrated to include worker liveness timestamps.
- Dependency graph cycle detection and dependency-based readiness.
- Lease tokens, expiry, heartbeat, and attempt lineage.
- Pre-dispatch write-path validation and active write-conflict prevention through ZERG-TASK-CONTRACTS.
- Cancellation, explicit recovery, and signed verification-receipt acceptance.
- Local operational event history.

## Security and completion boundaries

Hive does not start arbitrary worker commands. Runtime adapters must claim tasks and execute them through Safe Workspaces and Resource Governor.

Hive does not provide OS filesystem/network isolation, provider token/cost metering, an autonomous worker daemon, or an independent verification engine. The local SQLite event table is not a tamper-evident Observatory ledger. Signed receipt acceptance verifies a receipt; it does not itself perform the verification. Those distinctions are intentional and remain release blockers.

## Current status

The scheduler library and CLI are implemented. Capability-aware dispatch, hourly queue aging, auditable worker lifecycle states, worker roster/utilization, and CLI controls passed all six Linux/Windows Python 3.11–3.13 jobs on exact-head run [#53088340325](https://github.com/HuffmanMainNode/ZERG-HIVE-CORE/actions/runs/53088340325). Cooldown and quarantine are operator-controlled lifecycle states; heartbeat-based stale detection is observational only, not a full health diagnosis or automatic recovery. Automated wellness scoring, adaptive workload policy, and independent competence verification are not implemented. Worker capability declarations are operator-provided matching metadata, not proof of competence or permission. This is not a v1.0 or ZCS-3 release claim.


## Base Camp Rusty task admission

The first cross-repository task path is now tested:

1. Base Camp Rusty creates and validates task TOML.
2. ZERG Task Contracts imports it with `zerg-contract import-rusty` and validates the JSON schema.
3. Hive validates the contract again and admits it to the local SQLite queue with a durable event.

```bash
zerg-contract import-rusty tasks/research-task.toml --output tasks/research-task.contract.json
zerg-hive add --db .zerg/hive.sqlite3 --contract tasks/research-task.contract.json --priority 3
zerg-hive status --db .zerg/hive.sqlite3
```

The consumer-side integration test passed on the Linux/Windows Python 3.11–3.13 matrix ([run 53095610731](https://github.com/HuffmanMainNode/ZERG-HIVE-CORE/actions/runs/53095610731)); the independent package, SBOM and checksum build passed ([run 53095610742](https://github.com/HuffmanMainNode/ZERG-HIVE-CORE/actions/runs/53095610742)).

This is queue admission only. Hive does not start a worker, execute commands, invoke a model, or grant runtime capabilities. Runtime adapters must separately enforce the contract through Safe Workspaces and Resource Governor.
