# Zerg Hive Core

Local-first orchestration engine for Zerg Coding.

Hive Core coordinates existing AI runtimes and computational workers. It is not an LLM, model provider, hosted SaaS, or unrestricted shell runner.

## Responsibilities

- Worker and runtime registry
- Task graph scheduling and dependency resolution
- Lease issuance, renewal, expiry, and recovery
- Bounded parallel dispatch
- Duplicate-work and conflicting-scope detection
- Handoff and reassignment
- Local event bus
- Cancellation propagation
- Provider/runtime adapter interfaces

## Dispatch rule

A task is dispatchable only when its contract validates, dependencies are satisfied, resource admission succeeds, and the selected execution adapter can enforce its permissions.

Worker output enters a pending state. It is not merged into shared project state merely because a worker reports success.

## Status

Architecture and interface definition stage. No production orchestration capability is claimed.