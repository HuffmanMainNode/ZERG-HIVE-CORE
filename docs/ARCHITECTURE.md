# Hive Core Architecture

## Responsibility

Hive Core owns durable local orchestration state: task readiness, dependency graphs, worker registry, leases, scheduling admission, cancellation requests, and recovery authorization. It does not own model inference, OS security, or verification truth.

## Implemented local runtime

The Python package provides a SQLite WAL scheduler with transactional state changes, worker registration, role/adapter matching, dependency cycle detection, lease issuance and heartbeat, expiration quarantine, manual recovery, pre-dispatch write-path checks, conflict prevention, and signed verification-receipt acceptance.

Each concurrent caller opens its own HiveEngine database connection. SQLite BEGIN IMMEDIATE serializes claims so two independent scheduler connections cannot lease the same ready task.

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
