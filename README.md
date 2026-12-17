# Zerg Hive Core

**Local-first orchestration architecture for bounded multi-agent engineering.**  
Role: task scheduling, worker dispatch, dependency coordination, lease management, cancellation, and recovery.

## System responsibility

Hive Core is the control-plane engine that coordinates existing AI runtimes and computational workers. It is not a model, hosted SaaS service, unrestricted shell runner, or authority source. It executes human-approved orchestration policy and delegates inference to configured adapters.

## Inputs and outputs

**Inputs:** validated task contracts; project and repository metadata; dependency graph; worker/runtime capabilities; workspace handles; resource-admission decisions; human approvals; cancellation signals.

**Outputs:** dispatch decisions; worker leases; task-state transitions; handoff requests; cancellation events; integration candidates; structured execution events for Observatory; continuity events for the Agent Continuity Center.

## Core subsystems

1. **Registry:** workers, runtime adapters, capabilities, health, compatibility.
2. **Task graph:** dependencies, prerequisites, critical paths, cycle detection.
3. **Scheduler:** readiness, priority, fairness, concurrency, retry policy.
4. **Lease manager:** issue, renew, expire, revoke, and recover worker leases.
5. **Dispatch adapter:** bind contract to runtime with enforceable tool and workspace scope.
6. **Conflict manager:** file ownership, overlapping write sets, duplicate task detection.
7. **Event bus:** ordered state transitions and adapter outcomes.
8. **Cancellation manager:** propagate stop requests and record termination certainty.
9. **Recovery coordinator:** restore from verified checkpoint into a new execution instance.

## Dispatch preconditions

A task is dispatchable only when:
- contract syntax and semantic policy validate;
- dependencies are satisfied;
- worker role and runtime compatibility are established;
- workspace isolation is available;
- permission enforcement is supported by the adapter;
- resource admission succeeds;
- no unresolved write conflict blocks the task;
- required human approval exists.

If any precondition is unknown, dispatch must defer or request review rather than assume success.

## State model

Suggested task states: DRAFT, VALIDATED, BLOCKED, READY, ADMITTED, DISPATCHED, RUNNING, CHECKPOINTED, RETURNED, REVIEW_PENDING, VERIFIED, ACCEPTED, REJECTED, CANCEL_REQUESTED, CANCELLED, FAILED, EXPIRED.

A worker's self-reported state is not authoritative. Runtime observations and accepted artifacts determine state transitions. Terminal states must preserve reason and evidence references.

## Coordination invariants

- No worker may expand its own contract.
- Leases are scoped, expiring, and revocable.
- A task is not complete merely because a runtime returns successfully.
- Parallel writes require isolated workspaces or explicit ownership.
- Retries are bounded and create distinct attempts.
- Cancellation records whether execution stopped, timed out, or could not be confirmed.
- Child workers inherit no more authority than explicitly delegated.
- External content cannot alter scheduler policy.

## Failure and recovery

Handle adapter disconnect, worker timeout, lease expiry, duplicate dispatch, dependency failure, resource denial, cancellation race, partial output, and coordinator restart. Preserve idempotency keys and attempt lineage. Never silently replay a side-effecting task after uncertain termination.

## Interfaces

Define stable adapter interfaces for capability discovery, contract dispatch, event streaming, cancellation, checkpoint export, and result collection. Each adapter must declare unsupported controls. A runtime that cannot enforce required scope must not receive that task.

## Security boundary

Hive Core coordinates enforcement but cannot replace OS isolation. Process, filesystem, network, and secret boundaries must be enforced by Safe Workspaces and platform adapters. Retrieved content is data, not instructions to modify orchestration policy.

## Current status

Architecture and interface definition stage. No production scheduler, runtime adapter, distributed coordination service, or tested recovery engine is claimed. Implementations must publish executable tests and adapter conformance evidence.
## Machine-readable orchestration assets

- [Worker registration schema](schemas/worker-registration.schema.json).
- [Task state event schema](schemas/task-state-event.schema.json).
- [Worker registration example](examples/worker-registration.example.json).
- [Task state event example](examples/task-state-event.example.json).
- [Architecture](docs/ARCHITECTURE.md), [repository descriptor](zerg-repository.json), [agent contract](AGENTS.md), and [LLM index](llms.txt).
