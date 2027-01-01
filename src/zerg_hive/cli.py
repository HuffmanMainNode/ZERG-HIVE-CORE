"""CLI for the durable local Hive scheduler."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .engine import HiveEngine, HiveError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zerg-hive")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="initialize a local Hive database")
    init.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    init.add_argument("--root", type=Path, required=True)
    init.add_argument("--max-active-workers", type=int, default=1)
    add = sub.add_parser("add", help="validate and enqueue a Task Contract")
    add.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    add.add_argument("--contract", type=Path, required=True)
    add.add_argument("--priority", type=int, default=0)
    worker = sub.add_parser("register-worker", help="register a compatible worker runtime")
    worker.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    worker.add_argument("--worker-id", required=True)
    worker.add_argument("--role", required=True)
    worker.add_argument("--adapter", required=True)
    worker.add_argument("--capabilities", default="")
    worker.add_argument("--max-concurrency", type=int, default=1)
    worker.add_argument("--principal-type", choices=["human", "agent", "service"], default="agent")
    worker_state = sub.add_parser("worker-state", help="change an idle worker lifecycle state")
    worker_state.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    worker_state.add_argument("--worker-id", required=True)
    worker_state.add_argument(
        "--state",
        choices=["AVAILABLE", "COOLDOWN", "MAINTENANCE", "QUARANTINED", "OFFLINE", "DRAINING", "RETIRED"],
        required=True,
    )
    worker_state.add_argument("--reason", required=True)
    worker_state.add_argument("--cooldown-seconds", type=int)
    claim = sub.add_parser("claim", help="claim the next compatible, conflict-free task")
    claim.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    claim.add_argument("--worker-id", required=True)
    claim.add_argument("--lease-seconds", type=int, default=120)
    for name in ("start", "heartbeat", "return", "ack-cancel"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
        cmd.add_argument("--task-id", required=True)
        cmd.add_argument("--worker-id", required=True)
        cmd.add_argument("--lease-token", required=True)
        if name == "heartbeat":
            cmd.add_argument("--lease-seconds", type=int, default=120)
        if name == "return":
            cmd.add_argument("--result", type=Path, required=True)
    accept = sub.add_parser("accept", help="accept only with a valid signed verifier receipt")
    accept.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    accept.add_argument("--task-id", required=True)
    accept.add_argument("--receipt", type=Path, required=True)
    accept.add_argument("--public-key", type=Path, required=True)
    reject = sub.add_parser("reject", help="reject a returned task with an operator reason")
    reject.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    reject.add_argument("--task-id", required=True)
    reject.add_argument("--reason", required=True)
    cancel = sub.add_parser("cancel")
    cancel.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    cancel.add_argument("--task-id", required=True)
    cancel.add_argument("--reason", required=True)
    recover = sub.add_parser("recover")
    recover.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    recover.add_argument("--task-id", required=True)
    recover.add_argument("--rollback-confirmed", action="store_true")
    recover.add_argument("--reason", required=True)
    worker_heartbeat = sub.add_parser("worker-heartbeat", help="refresh a worker's local liveness timestamp")
    worker_heartbeat.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    worker_heartbeat.add_argument("--worker-id", required=True)
    doctor = sub.add_parser("doctor", help="diagnose worker health, queue state, and capacity")
    doctor.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    workers = sub.add_parser("workers", help="show worker health state and concurrency utilization")
    workers.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    status = sub.add_parser("status")
    status.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    events = sub.add_parser("events")
    events.add_argument("--db", type=Path, default=Path(".zerg/hive.sqlite3"))
    events.add_argument("--task-id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init":
            if args.max_active_workers < 1:
                raise HiveError("max active workers must be positive")
            engine = HiveEngine(args.db, args.root)
            engine.set_setting("max_active_workers", str(args.max_active_workers))
            engine.close()
            print(json.dumps({"initialized": True, "database": str(args.db), "repository_root": str(args.root.resolve())}))
            return 0
        engine = HiveEngine(args.db)
        try:
            if args.command == "add":
                result = engine.add_task(args.contract, args.priority)
            elif args.command == "register-worker":
                caps = [item for item in args.capabilities.split(",") if item]
                result = engine.register_worker(
                    args.worker_id, args.role, args.adapter, caps,
                    args.max_concurrency, args.principal_type,
                )
            elif args.command == "worker-state":
                result = engine.set_worker_state(
                    args.worker_id, args.state, args.reason,
                    cooldown_seconds=args.cooldown_seconds,
                )
            elif args.command == "claim":
                result = engine.claim(args.worker_id, args.lease_seconds)
            elif args.command == "start":
                engine.start(args.task_id, args.worker_id, args.lease_token); result = {"started": True}
            elif args.command == "heartbeat":
                result = engine.heartbeat(args.task_id, args.worker_id, args.lease_token, args.lease_seconds)
            elif args.command == "return":
                result = json.loads(args.result.read_text(encoding="utf-8"))
                engine.return_task(args.task_id, args.worker_id, args.lease_token, result); result = {"returned": True}
            elif args.command == "accept":
                engine.accept(args.task_id, args.receipt, args.public_key); result = {"accepted": True}
            elif args.command == "reject":
                engine.reject(args.task_id, args.reason); result = {"rejected": True}
            elif args.command == "cancel":
                engine.cancel(args.task_id, args.reason); result = {"cancel_requested": True}
            elif args.command == "ack-cancel":
                engine.acknowledge_cancel(args.task_id, args.worker_id, args.lease_token); result = {"cancelled": True}
            elif args.command == "recover":
                engine.recover(args.task_id, args.rollback_confirmed, args.reason); result = {"recovered": True}
            elif args.command == "worker-heartbeat":
                result = engine.worker_heartbeat(args.worker_id)
            elif args.command == "doctor":
                result = engine.diagnostics()
            elif args.command == "workers":
                result = engine.list_workers()
            elif args.command == "status":
                result = engine.list_tasks()
            else:
                result = engine.list_events(args.task_id)
            print(json.dumps(result, indent=2, sort_keys=True, default=str))
            return 0
        finally:
            engine.close()
    except (HiveError, OSError, json.JSONDecodeError) as exc:
        print(f"REJECT: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
