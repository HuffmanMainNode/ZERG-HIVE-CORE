# Hive Core Architecture

## Responsibility

Hive Core owns durable local orchestration state: task readiness, dependency graphs, worker registry, leases, scheduling admission, cancellation requests, and recovery authorization. It does not own model inference, OS security, or verification truth.

## Implemented local runtime

The Python package provides a SQLite WAL scheduler with transactional state changes, worker registration, role/adapter and required-capability matching, per-worker/global concurrency limits, queue aging, worker heartbeat/roster diagnostics, manual or time-bounded cooldown, maintenance/quarantine/offline lifecycle states, dependency cycle detection, lease issuance and heartbeat, expiration quarantine, manual recovery, pre-dispatch write-path checks, conflict prevention, and signed verification-receipt acceptance.

Each concurrent caller opens its own HiveEngine database connection. SQLite BEGIN IMMEDIATE serializes claims so two independent scheduler connections cannot lease the same ready task.

## Worker principal identity

Worker registration distinguishes HUMAN, AGENT, and SERVICE principal types. The type is displayed in the roster and is immutable for a given worker ID; changing principal type requires a new worker identity. Re-registration updates worker metadata but preserves lifecycle state, so it cannot silently clear COOLDOWN or QUARANTINED. These labels are attribution metadata in the local scheduler, not cryptographic authentication. Identity proof, key binding, authorization, and revocation remain separate integration requirements.

## Worker lifecycle and cooldown

Worker lifecycle states are explicit and operator-attributed. COOLDOWN can be indefinite (manual hold) or time-bounded. A time-bounded cooldown is reactivated on the next claim after its deadline and emits a completion event. The CLI bounds the configured duration to 1–86,400 seconds. MAINTENANCE, QUARANTINED, OFFLINE, DRAINING, and RETIRED are not cleared by the cooldown timer. This is scheduling policy, not an adaptive health or fatigue model.

## Dispatch boundary

Hive does not launch arbitrary commands. A worker adapter claims a contract and is responsible for calling the workspace and resource enforcement layers before execution. Missing contract validation or path-conflict tooling causes admission to fail closed.

## State transitions

BLOCKED -> READY -> LEASED -> RUNNING -> REVIEW_PENDING -> ACCEPTED

Other explicit paths include EXPIRED, CANCEL_REQUESTED, CANCELLED, and REJECTED. An expired lease is never silently retried. Operator recovery requires confirmation that the process has stopped and its workspace has been rolled back.

## Signed acceptance

Hive accepts only an Ed25519-signed receipt whose contract ID and patch digest match the returned task, whose signing-key fingerprint matches the supplied public key, and whose required gates pass. Hive verifies the signature and receipt structure; it does not run the tests itself. The independent verifier must be a separate component and identity.

## Audit and limitations

The current local SQLite events table records operational transitions but is not tamper-evident. Observatory integration is pending. Worker runtime adapters, autonomous daemon service, OS sandboxing, resource enforcement integration, and independent verification are not yet implemented here.

A Git worktree is not a sandbox. A lease is not process termination. A signed receipt is not proof that the verifier itself is trustworthy unless its key and execution boundary are independently governed.


## Worker organization and observability

Worker registrations disclose a principal type: human, agent, or service. This is classification metadata, not authentication or proof of identity. Distributed identity, enrollment, trust, and authorization remain separate concerns.

Workers declare capability identifiers. Task Contract 0.2.0 may require a set of capabilities; Hive checks that every required identifier is present before leasing. A declaration is not evidence of competence or permission. Hourly queue aging gives long-waiting tasks increasing effective priority to reduce starvation.

Operator-controlled worker states include AVAILABLE, COOLDOWN, MAINTENANCE, QUARANTINED, OFFLINE, DRAINING, and RETIRED. State changes require an auditable reason and are rejected while active leases remain. The worker roster reports capability declarations, active leases, concurrency limits, available slots, and heartbeat-derived HEALTHY/STALE/UNKNOWN liveness. The local worker-heartbeat API/CLI updates the liveness timestamp; Hive does not host a worker daemon.

The doctor command provides a non-mutating diagnostic summary of worker health, queue state, capacity, expired tasks requiring recovery, and review backlog. It reports attention items only; it does not restart workers, modify tasks, or remediate automatically.

These features improve local scheduling visibility and operator control. They do not implement automated wellness scoring, skill certification, autonomous cooldown scheduling, human identity verification, distributed worker trust, or remote worker management.
