# State Machine and Lease Semantics

States: CREATED, VALIDATED, QUEUED, LEASED, RUNNING, BLOCKED, CHECKPOINTED, RETURNED, REVIEW_PENDING, VERIFIED, REJECTED, CANCEL_REQUESTED, CANCELLED, FAILED, EXPIRED.

Transitions are explicit and event-recorded. Workers cannot mark their own output VERIFIED. CANCEL_REQUESTED is distinct from CANCELLED; runtime confirmation is required. Expired leases trigger reassessment, not blind duplicate execution. Inspect checkpoints and side effects before reassignment.