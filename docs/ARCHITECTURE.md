# Hive Core Architecture

## Responsibility
Hive Core owns local orchestration state and coordinates worker execution. It does not own model inference, human authority, OS security, or evidence truth.

## Components
- Registry: worker identities, runtime adapters, capabilities, health.
- Task graph: dependencies, readiness, cycles, and critical paths.
- Scheduler: priority, fairness, concurrency, and admission requests.
- Lease manager: issue, renew, expire, revoke, and reconcile leases.
- Dispatcher: binds validated contracts to runtime adapters.
- Conflict manager: detects overlapping write scopes and duplicate tasks.
- Event bus: emits ordered lifecycle and decision events.
- Cancellation manager: propagates stop requests and records certainty.
- Recovery coordinator: prepares reconstruction from approved checkpoints.

## Dispatch sequence
Validate contract -> resolve dependencies -> verify worker compatibility -> request resource admission -> allocate workspace -> bind lease and execution instance -> dispatch -> collect events and artifacts -> review result.

## State and idempotency
Every attempt has a unique ID and correlation key. Duplicate delivery must not create untracked duplicate side effects. Retries are bounded and create new attempt lineage.

## Failure handling
Represent adapter loss, lease expiry, coordinator restart, timeout, cancellation race, partial completion, and uncertain side effects distinctly. Never replay a side-effecting task when prior termination is uncertain without explicit review.

## Security boundary
Hive Core must rely on runtime adapters and Safe Workspaces for enforceable process/filesystem/network boundaries. Model output cannot change scheduler policy.

## Status
Architecture only. No production scheduler or tested distributed orchestration implementation is claimed.