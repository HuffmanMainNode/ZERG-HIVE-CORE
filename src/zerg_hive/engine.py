"""Durable local task queue, worker registry, leases, and signed acceptance."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

try:
    from zerg_contracts.validation import ContractError as ContractValidationError
    from zerg_contracts.validation import validate_file as validate_contract_file
    from zerg_contracts.validation import validate_receipt_file
    from zerg_contracts.conflicts import check_conflicts as check_contract_conflicts
except ImportError:
    ContractValidationError = Exception
    validate_contract_file = None
    validate_receipt_file = None
    check_contract_conflicts = None


class HiveError(ValueError):
    """Raised when a task or worker operation violates scheduler policy."""


def canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HiveError(f"invalid canonical JSON value: {exc}") from exc


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _contract_fields(contract: dict[str, Any]) -> tuple[str, str, list[str], int]:
    version = contract.get("contract_version")
    if version == "0.1.0":
        role, adapter = contract.get("worker_role"), "*"
        dependencies = contract.get("dependencies", [])
        max_runtime = contract.get("resource_budget", {}).get("max_runtime_seconds", 0)
    elif version == "0.2.0":
        role, adapter = contract.get("role"), contract.get("runtime_adapter")
        dependencies = contract.get("dependencies", [])
        max_runtime = contract.get("budgets", {}).get("max_wall_seconds", 0)
    else:
        raise HiveError(f"unsupported contract version: {version!r}")
    if not isinstance(role, str) or not role or not isinstance(adapter, str) or not adapter:
        raise HiveError("contract role or runtime adapter is missing")
    if not isinstance(dependencies, list) or not all(isinstance(item, str) and item for item in dependencies):
        raise HiveError("contract dependencies must be non-empty task IDs")
    return role, adapter, dependencies, int(max_runtime)


class HiveEngine:
    """SQLite WAL scheduler. Each concurrent caller should open its own instance."""

    def __init__(self, database: str | Path, repository_root: str | Path | None = None):
        self.database = Path(database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.executescript("""
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS workers(
            worker_id TEXT PRIMARY KEY, principal_type TEXT NOT NULL DEFAULT 'agent',
            role TEXT NOT NULL, adapter_id TEXT NOT NULL,
            capabilities_json TEXT NOT NULL, status TEXT NOT NULL,
            max_concurrency INTEGER NOT NULL CHECK(max_concurrency > 0), registered_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL DEFAULT '', cooldown_until REAL
        );
        CREATE TABLE IF NOT EXISTS tasks(
            task_id TEXT PRIMARY KEY, contract_version TEXT NOT NULL, contract_json TEXT NOT NULL,
            role TEXT NOT NULL, adapter_id TEXT NOT NULL, status TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0, attempt_count INTEGER NOT NULL DEFAULT 0,
            result_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_reason TEXT
        );
        CREATE TABLE IF NOT EXISTS dependencies(
            task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
            depends_on TEXT NOT NULL, PRIMARY KEY(task_id,depends_on)
        );
        CREATE TABLE IF NOT EXISTS leases(
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
            lease_id TEXT NOT NULL UNIQUE, worker_id TEXT NOT NULL REFERENCES workers(worker_id),
            token_hash TEXT NOT NULL, expires_at REAL NOT NULL, state TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, task_id TEXT,
            event_type TEXT NOT NULL, actor_id TEXT NOT NULL, occurred_at TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tasks_ready ON tasks(status,priority DESC,created_at);
        CREATE INDEX IF NOT EXISTS idx_leases_expiry ON leases(expires_at,state);
        """)
        worker_columns = {
            row["name"] for row in self.connection.execute("PRAGMA table_info(workers)")
        }
        if "last_seen_at" not in worker_columns:
            self.connection.execute(
                "ALTER TABLE workers ADD COLUMN last_seen_at TEXT NOT NULL DEFAULT ''"
            )
        if "principal_type" not in worker_columns:
            self.connection.execute(
                "ALTER TABLE workers ADD COLUMN principal_type TEXT NOT NULL DEFAULT 'agent'"
            )
        if "cooldown_until" not in worker_columns:
            self.connection.execute(
                "ALTER TABLE workers ADD COLUMN cooldown_until REAL"
            )
        if repository_root is not None:
            self.set_setting("repository_root", str(Path(repository_root).resolve(strict=True)))

    def close(self) -> None:
        self.connection.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def set_setting(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def _event(self, task_id: str | None, event_type: str, actor: str, payload: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT INTO events(event_id,task_id,event_type,actor_id,occurred_at,payload_json) VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()), task_id, event_type, actor, utc_now(), canonical_json(payload).decode("utf-8")),
        )

    def _validate_contract(self, path: Path) -> dict[str, Any]:
        if not callable(validate_contract_file):
            raise HiveError("zerg-contracts package is not installed; contract admission fails closed")
        try:
            contract, errors = validate_contract_file(path)
        except ContractValidationError as exc:
            raise HiveError(f"contract validation rejected: {exc}") from exc
        if errors:
            raise HiveError(f"contract validation rejected: {errors[0]}")
        if not isinstance(contract, dict):
            raise HiveError("contract root must be an object")
        return contract

    def add_task(self, contract_path: str | Path, priority: int = 0, actor: str = "operator") -> dict[str, Any]:
        path = Path(contract_path).resolve(strict=True)
        contract = self._validate_contract(path)
        task_id = contract.get("task_id") if contract.get("contract_version") == "0.1.0" else contract.get("contract_id")
        if not isinstance(task_id, str) or not task_id:
            raise HiveError("contract has no task identifier")
        role, adapter, dependencies, _ = _contract_fields(contract)
        configured_root = self.get_setting("repository_root")
        declared = contract.get("repository")
        if declared and configured_root and Path(declared.get("root", "")).resolve(strict=False) != Path(configured_root):
            raise HiveError("contract repository.root does not match this Hive instance")
        if not isinstance(priority, int) or isinstance(priority, bool):
            raise HiveError("task priority must be an integer")
        if task_id in dependencies:
            raise HiveError("task cannot depend on itself")
        now = utc_now()
        with self.transaction():
            if self.connection.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
                raise HiveError(f"duplicate task_id: {task_id}")
            initial = "READY" if not dependencies else "BLOCKED"
            self.connection.execute(
                "INSERT INTO tasks(task_id,contract_version,contract_json,role,adapter_id,status,priority,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (task_id, contract["contract_version"], canonical_json(contract).decode(), role, adapter, initial, priority, now, now),
            )
            self.connection.executemany("INSERT INTO dependencies(task_id,depends_on) VALUES(?,?)", [(task_id, dep) for dep in dependencies])
            self._assert_acyclic()
            self._refresh_readiness()
            self._event(task_id, "TASK_ADDED", actor, {"status": initial, "dependencies": dependencies, "priority": priority})
        return self.get_task(task_id)

    def _assert_acyclic(self) -> None:
        graph: dict[str, list[str]] = {}
        for row in self.connection.execute("SELECT task_id,depends_on FROM dependencies"):
            graph.setdefault(row["task_id"], []).append(row["depends_on"])
        visiting: set[str] = set()
        visited: set[str] = set()
        def visit(node: str) -> None:
            if node in visiting:
                raise HiveError(f"dependency cycle detected at {node}")
            if node in visited:
                return
            visiting.add(node)
            for dep in graph.get(node, []):
                if dep in graph:
                    visit(dep)
            visiting.remove(node)
            visited.add(node)
        for node in graph:
            visit(node)

    def _refresh_readiness(self) -> None:
        rows = self.connection.execute("SELECT task_id FROM tasks WHERE status IN ('BLOCKED','READY')").fetchall()
        for row in rows:
            pending = self.connection.execute(
                "SELECT COUNT(*) FROM dependencies d LEFT JOIN tasks t ON t.task_id=d.depends_on WHERE d.task_id=? AND (t.task_id IS NULL OR t.status!='ACCEPTED')",
                (row["task_id"],),
            ).fetchone()[0]
            status = "BLOCKED" if pending else "READY"
            self.connection.execute("UPDATE tasks SET status=?,updated_at=? WHERE task_id=?", (status, utc_now(), row["task_id"]))

    def register_worker(self, worker_id: str, role: str, adapter_id: str,
                        capabilities: list[str] | None = None, max_concurrency: int = 1,
                        principal_type: str = "agent") -> dict[str, Any]:
        if not worker_id or not role or not adapter_id or max_concurrency < 1:
            raise HiveError("worker identity, role, adapter, and positive concurrency are required")
        if principal_type not in ("human", "agent", "service"):
            raise HiveError("principal_type must be human, agent, or service")
        if capabilities is not None and (
            not isinstance(capabilities, list)
            or not all(isinstance(item, str) and item for item in capabilities)
            or len(set(capabilities)) != len(capabilities)
        ):
            raise HiveError("worker capabilities must be a list of unique non-empty strings")
        if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int):
            raise HiveError("worker max_concurrency must be an integer")
        with self.transaction():
            self._expire_leases(time.time())
            active = self.connection.execute(
                "SELECT 1 FROM leases WHERE worker_id=? AND state IN ('LEASED','RUNNING')", (worker_id,)
            ).fetchone()
            if active:
                raise HiveError("cannot change a worker registration while it owns an active lease")
            existing = self.connection.execute(
                "SELECT principal_type FROM workers WHERE worker_id=?", (worker_id,)
            ).fetchone()
            if existing and existing["principal_type"] != principal_type:
                raise HiveError(
                    "principal_type is immutable for an existing worker_id; register a new identity"
                )
            self.connection.execute(
                "INSERT INTO workers(worker_id,principal_type,role,adapter_id,capabilities_json,status,max_concurrency,registered_at,last_seen_at) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(worker_id) DO UPDATE SET role=excluded.role,adapter_id=excluded.adapter_id,capabilities_json=excluded.capabilities_json,max_concurrency=excluded.max_concurrency,last_seen_at=excluded.last_seen_at",
                (worker_id, principal_type, role, adapter_id, canonical_json(capabilities or []).decode(), "AVAILABLE", max_concurrency, utc_now(), utc_now()),
            )
            self._event(None, "WORKER_REGISTERED", worker_id, {"principal_type": principal_type, "role": role, "adapter_id": adapter_id, "max_concurrency": max_concurrency})
        return dict(self.connection.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone())

    def worker_heartbeat(self, worker_id: str) -> dict[str, Any]:
        now = utc_now()
        with self.transaction():
            cursor = self.connection.execute(
                "UPDATE workers SET last_seen_at=? WHERE worker_id=?",
                (now, worker_id),
            )
            if cursor.rowcount != 1:
                raise HiveError(f"unknown worker: {worker_id}")
        return {"worker_id": worker_id, "last_seen_at": now}

    def set_worker_state(
        self, worker_id: str, state: str, reason: str, actor: str = "operator",
        cooldown_seconds: int | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "AVAILABLE", "COOLDOWN", "MAINTENANCE", "QUARANTINED",
            "OFFLINE", "DRAINING", "RETIRED",
        }
        if state not in allowed:
            raise HiveError(f"unsupported worker state: {state}")
        if not isinstance(reason, str) or not reason.strip():
            raise HiveError("worker state changes require a non-empty reason")
        if cooldown_seconds is not None and (
            isinstance(cooldown_seconds, bool) or not isinstance(cooldown_seconds, int)
            or cooldown_seconds < 1 or cooldown_seconds > 86400
        ):
            raise HiveError("cooldown_seconds must be an integer between 1 and 86400")
        if cooldown_seconds is not None and state != "COOLDOWN":
            raise HiveError("cooldown_seconds is valid only with COOLDOWN state")
        cooldown_until = time.time() + cooldown_seconds if cooldown_seconds is not None else None
        with self.transaction():
            worker = self.connection.execute(
                "SELECT * FROM workers WHERE worker_id=?", (worker_id,)
            ).fetchone()
            if not worker:
                raise HiveError(f"unknown worker: {worker_id}")
            active = self.connection.execute(
                "SELECT COUNT(*) FROM leases WHERE worker_id=? AND state IN ('LEASED','RUNNING')",
                (worker_id,),
            ).fetchone()[0]
            if active:
                raise HiveError(
                    "worker owns active leases; finish or safely recover them before changing state"
                )
            previous = worker["status"]
            self.connection.execute(
                "UPDATE workers SET status=?,cooldown_until=? WHERE worker_id=?",
                (state, cooldown_until, worker_id)
            )
            self._event(
                None, "WORKER_STATE_CHANGED", actor,
                {"worker_id": worker_id, "previous_state": previous,
                 "new_state": state, "reason": reason.strip(),
                 "cooldown_until": cooldown_until},
            )
        return dict(
            self.connection.execute(
                "SELECT * FROM workers WHERE worker_id=?", (worker_id,)
            ).fetchone()
        )

    def _expire_leases(self, now: float) -> None:
        rows = self.connection.execute(
            "SELECT task_id,worker_id,lease_id FROM leases WHERE expires_at<=? AND state IN ('LEASED','RUNNING')", (now,)
        ).fetchall()
        for row in rows:
            self.connection.execute("UPDATE leases SET state='EXPIRED' WHERE task_id=?", (row["task_id"],))
            self.connection.execute(
                "UPDATE tasks SET status='EXPIRED',updated_at=?,last_reason='lease expired; rollback and termination must be confirmed before recovery' WHERE task_id=?",
                (utc_now(), row["task_id"]),
            )
            self.connection.execute(
                "UPDATE workers SET status='AVAILABLE' WHERE worker_id=? AND NOT EXISTS "
                "(SELECT 1 FROM leases WHERE worker_id=? AND state IN ('LEASED','RUNNING'))",
                (row["worker_id"], row["worker_id"]),
            )
            self._event(row["task_id"], "LEASE_EXPIRED", "zerg-hive", {"worker_id": row["worker_id"], "lease_id": row["lease_id"]})

    def _validate_write_paths(self, candidate: dict[str, Any], root: str) -> None:
        if not callable(check_contract_conflicts):
            raise HiveError("zerg-contracts conflict checker is unavailable; dispatch fails closed")
        empty = {"permissions": {"write_paths": []}} if candidate.get("contract_version") == "0.1.0" else {"allowed_write_paths": []}
        with tempfile.TemporaryDirectory(prefix="zerg-hive-path-check-") as folder:
            candidate_path, empty_path = Path(folder) / "candidate.json", Path(folder) / "empty.json"
            candidate_path.write_bytes(canonical_json(candidate))
            empty_path.write_bytes(canonical_json(empty))
            try:
                check_contract_conflicts(candidate_path, empty_path, root)
            except ContractValidationError as exc:
                raise HiveError(f"candidate write paths rejected: {exc}") from exc

    def _conflict(self, candidate: dict[str, Any], active: dict[str, Any], root: str) -> bool:
        if not callable(check_contract_conflicts):
            raise HiveError("zerg-contracts conflict checker is unavailable; dispatch fails closed")
        with tempfile.TemporaryDirectory(prefix="zerg-hive-conflict-") as folder:
            a, b = Path(folder) / "candidate.json", Path(folder) / "active.json"
            a.write_bytes(canonical_json(candidate))
            b.write_bytes(canonical_json(active))
            try:
                return bool(check_contract_conflicts(a, b, root))
            except ContractValidationError as exc:
                raise HiveError(f"write-conflict analysis failed closed: {exc}") from exc

    def claim(self, worker_id: str, lease_seconds: int = 120) -> dict[str, Any] | None:
        if lease_seconds < 5:
            raise HiveError("lease duration must be at least five seconds")
        root = self.get_setting("repository_root")
        if not root:
            raise HiveError("repository_root is not configured; initialize Hive with --root")
        now = time.time()
        with self.transaction():
            self._expire_leases(now)
            worker = self.connection.execute("SELECT * FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
            if not worker:
                raise HiveError(f"unknown worker: {worker_id}")
            if worker["status"] == "COOLDOWN" and worker["cooldown_until"] is not None and worker["cooldown_until"] <= now:
                self.connection.execute(
                    "UPDATE workers SET status='AVAILABLE',cooldown_until=NULL WHERE worker_id=?",
                    (worker_id,),
                )
                self._event(None, "WORKER_COOLDOWN_COMPLETED", "zerg-hive", {
                    "worker_id": worker_id, "previous_cooldown_until": worker["cooldown_until"]
                })
                worker = self.connection.execute(
                    "SELECT * FROM workers WHERE worker_id=?", (worker_id,)
                ).fetchone()
            if worker["status"] not in ("AVAILABLE", "BUSY"):
                return None
            active = self.connection.execute(
                "SELECT COUNT(*) FROM leases WHERE state IN ('LEASED','RUNNING') AND expires_at>?", (now,)
            ).fetchone()[0]
            try:
                max_active = int(self.get_setting("max_active_workers", "1"))
            except (TypeError, ValueError) as exc:
                raise HiveError("configured max_active_workers is invalid") from exc
            if max_active < 1:
                raise HiveError("configured max_active_workers must be positive")
            if active >= max_active:
                return None
            worker_active = self.connection.execute(
                "SELECT COUNT(*) FROM leases WHERE worker_id=? AND state IN ('LEASED','RUNNING') AND expires_at>?",
                (worker_id, now),
            ).fetchone()[0]
            if worker_active >= worker["max_concurrency"]:
                return None
            self._refresh_readiness()
            candidates = self.connection.execute(
                "SELECT * FROM tasks WHERE status='READY' AND role=? AND (adapter_id='*' OR adapter_id=?) "
                "ORDER BY (priority + CAST((julianday('now') - julianday(created_at)) * 24 AS INTEGER)) DESC,created_at ASC",
                (worker["role"], worker["adapter_id"]),
            ).fetchall()
            active_contracts = [
                json.loads(row["contract_json"])
                for row in self.connection.execute(
                    "SELECT t.contract_json FROM tasks t JOIN leases l ON l.task_id=t.task_id "
                    "WHERE l.state IN ('LEASED','RUNNING') AND l.expires_at>?", (now,)
                )
            ]
            for task in candidates:
                contract = json.loads(task["contract_json"])
                required_capabilities = contract.get("required_capabilities", [])
                worker_capabilities = set(json.loads(worker["capabilities_json"]))
                if not set(required_capabilities).issubset(worker_capabilities):
                    continue
                self._validate_write_paths(contract, root)
                if any(self._conflict(contract, active_contract, root) for active_contract in active_contracts):
                    continue
                token = secrets.token_urlsafe(32)
                lease_id = str(uuid.uuid4())
                expires = now + lease_seconds
                attempt = int(task["attempt_count"]) + 1
                self.connection.execute(
                    "INSERT INTO leases(task_id,lease_id,worker_id,token_hash,expires_at,state) VALUES(?,?,?,?,?,'LEASED')",
                    (task["task_id"], lease_id, worker_id, hashlib.sha256(token.encode()).hexdigest(), expires),
                )
                self.connection.execute(
                    "UPDATE tasks SET status='LEASED',attempt_count=?,updated_at=?,last_reason=NULL WHERE task_id=?",
                    (attempt, utc_now(), task["task_id"]),
                )
                self.connection.execute("UPDATE workers SET status='BUSY' WHERE worker_id=?", (worker_id,))
                self._event(task["task_id"], "TASK_LEASED", worker_id, {"lease_id": lease_id, "attempt": attempt, "expires_at": expires})
                return {
                    "task_id": task["task_id"], "contract": contract, "worker_id": worker_id,
                    "lease_id": lease_id, "lease_token": token, "expires_at": expires, "attempt": attempt,
                }
            return None

    def _lease(self, task_id: str, worker_id: str, token: str) -> sqlite3.Row:
        row = self.connection.execute("SELECT * FROM leases WHERE task_id=?", (task_id,)).fetchone()
        if not row or row["worker_id"] != worker_id or row["state"] not in ("LEASED", "RUNNING"):
            raise HiveError("no active lease matches this task and worker")
        if not secrets.compare_digest(row["token_hash"], hashlib.sha256(token.encode()).hexdigest()):
            raise HiveError("lease token rejected")
        if row["expires_at"] <= time.time():
            raise HiveError("lease has expired; task is quarantined until explicit recovery")
        return row

    def start(self, task_id: str, worker_id: str, token: str) -> None:
        with self.transaction():
            self._lease(task_id, worker_id, token)
            task = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task["status"] != "LEASED":
                raise HiveError(f"task cannot start from state {task['status']}")
            self.connection.execute("UPDATE leases SET state='RUNNING' WHERE task_id=?", (task_id,))
            self.connection.execute("UPDATE tasks SET status='RUNNING',updated_at=? WHERE task_id=?", (utc_now(), task_id))
            self._event(task_id, "TASK_STARTED", worker_id, {})

    def heartbeat(self, task_id: str, worker_id: str, token: str, lease_seconds: int = 120) -> dict[str, Any]:
        if lease_seconds < 5:
            raise HiveError("lease duration must be at least five seconds")
        with self.transaction():
            lease = self._lease(task_id, worker_id, token)
            task = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task["status"] == "CANCEL_REQUESTED":
                return {"cancel_requested": True, "expires_at": lease["expires_at"]}
            expires = time.time() + lease_seconds
            self.connection.execute("UPDATE leases SET expires_at=? WHERE task_id=?", (expires, task_id))
            self._event(task_id, "LEASE_HEARTBEAT", worker_id, {"expires_at": expires})
            return {"cancel_requested": False, "expires_at": expires}

    def return_task(self, task_id: str, worker_id: str, token: str, result: dict[str, Any]) -> None:
        digest = result.get("patch_sha256") if isinstance(result, dict) else None
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise HiveError("result must include a lowercase 64-character patch_sha256")
        with self.transaction():
            self._lease(task_id, worker_id, token)
            current = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if current["status"] not in ("LEASED", "RUNNING"):
                raise HiveError(f"task cannot be returned from state {current['status']}")
            self.connection.execute(
                "UPDATE tasks SET status='REVIEW_PENDING',result_json=?,updated_at=? WHERE task_id=?",
                (canonical_json(result).decode(), utc_now(), task_id),
            )
            self.connection.execute("UPDATE leases SET state='RETURNED' WHERE task_id=?", (task_id,))
            self.connection.execute(
                "UPDATE workers SET status=CASE WHEN EXISTS (SELECT 1 FROM leases WHERE worker_id=? AND state IN ('LEASED','RUNNING')) THEN 'BUSY' ELSE 'AVAILABLE' END WHERE worker_id=?",
                (worker_id, worker_id),
            )
            self._event(task_id, "TASK_RETURNED", worker_id, {"patch_sha256": digest})

    def accept(self, task_id: str, receipt_path: str | Path, public_key_path: str | Path, actor: str = "operator") -> None:
        if not callable(validate_receipt_file):
            raise HiveError("canonical verification receipt validator is unavailable; acceptance fails closed")
        try:
            receipt, schema_errors = validate_receipt_file(receipt_path)
        except ContractValidationError as exc:
            raise HiveError(f"verification receipt schema validation failed: {exc}") from exc
        if schema_errors:
            raise HiveError(f"verification receipt schema validation failed: {schema_errors[0]}")
        if not isinstance(receipt, dict):
            raise HiveError("verification receipt must be an object")
        required_fields = {
            "schema_version", "receipt_id", "contract_id", "patch_sha256", "status",
            "verified_at", "verifier_id", "gate_results", "signature_algorithm",
            "signing_key_id", "signature",
        }
        if not required_fields.issubset(receipt):
            raise HiveError("verification receipt is missing required fields")
        signature_text = receipt.get("signature")
        if not isinstance(signature_text, str) or receipt.get("signature_algorithm") != "Ed25519":
            raise HiveError("verification receipt requires an Ed25519 signature")
        if receipt.get("schema_version") != "0.1.0":
            raise HiveError("verification receipt schema version is invalid")
        try:
            uuid.UUID(receipt.get("receipt_id", ""))
            verified_at = datetime.fromisoformat(receipt.get("verified_at", "").replace("Z", "+00:00"))
            if verified_at.tzinfo is None:
                raise ValueError("timestamp must include timezone")
        except (ValueError, TypeError) as exc:
            raise HiveError("verification receipt ID or timestamp is invalid") from exc
        if not isinstance(receipt.get("verifier_id"), str) or not receipt["verifier_id"].strip():
            raise HiveError("verification receipt verifier identity is missing")
        if not isinstance(receipt.get("signing_key_id"), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["signing_key_id"]):
            raise HiveError("verification receipt signing key ID is invalid")
        if not isinstance(receipt.get("patch_sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", receipt["patch_sha256"]):
            raise HiveError("verification receipt patch digest is invalid")
        unsigned = {key: value for key, value in receipt.items() if key != "signature"}
        try:
            key = serialization.load_pem_public_key(Path(public_key_path).read_bytes())
            if not isinstance(key, Ed25519PublicKey):
                raise HiveError("receipt key must be Ed25519")
            key_der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            key_id = hashlib.sha256(key_der).hexdigest()
            if receipt.get("signing_key_id") != key_id:
                raise HiveError("verification receipt signing key ID does not match trusted key")
            key.verify(base64.b64decode(signature_text, validate=True), canonical_json(unsigned))
        except (OSError, ValueError, InvalidSignature) as exc:
            raise HiveError("verification receipt signature rejected") from exc
        with self.transaction():
            task = self.connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task or task["status"] != "REVIEW_PENDING":
                raise HiveError("task is not awaiting review")
            result = json.loads(task["result_json"] or "{}")
            if receipt.get("contract_id") != task_id or receipt.get("patch_sha256") != result.get("patch_sha256"):
                raise HiveError("receipt contract or patch digest does not match returned task")
            if receipt.get("status") != "VERIFIED":
                raise HiveError("receipt status is not VERIFIED")
            gates = receipt.get("gate_results")
            if not isinstance(gates, list) or not gates:
                raise HiveError("receipt contains no verification gates")
            gate_ids: set[str] = set()
            for gate in gates:
                if (
                    not isinstance(gate, dict) or not isinstance(gate.get("gate_id"), str)
                    or not gate["gate_id"] or gate["gate_id"] in gate_ids
                    or not isinstance(gate.get("passed"), bool) or not isinstance(gate.get("exit_code"), int)
                    or isinstance(gate.get("exit_code"), bool)
                    or not isinstance(gate.get("output_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", gate["output_sha256"])
                    or not isinstance(gate.get("stdout_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", gate["stdout_sha256"])
                    or not isinstance(gate.get("stderr_sha256"), str)
                    or not re.fullmatch(r"[0-9a-f]{64}", gate["stderr_sha256"])
                ):
                    raise HiveError("receipt contains malformed or failed verification gates")
                gate_ids.add(gate["gate_id"])
            contract = json.loads(task["contract_json"])
            if contract.get("contract_version") == "0.2.0":
                contract_gates = {gate["gate_id"]: gate for gate in contract.get("verification_gates", [])}
                required = {gate_id for gate_id, gate in contract_gates.items() if gate.get("required") is True}
                if not required.issubset(gate_ids):
                    raise HiveError("receipt omits one or more required verification gates")
                for gate in gates:
                    expected = contract_gates.get(gate["gate_id"])
                    if expected is None:
                        raise HiveError(f"receipt contains unknown contract gate {gate['gate_id']}")
                    if expected.get("required") is True and (
                        not gate["passed"]
                        or gate["exit_code"] not in expected["expected_exit_codes"]
                    ):
                        raise HiveError("required verification gate failed")
            elif any(gate["exit_code"] != 0 or not gate["passed"] for gate in gates):
                raise HiveError("legacy contract receipt contains a failed verification gate")
            self.connection.execute(
                "UPDATE tasks SET status='ACCEPTED',updated_at=?,last_reason='accepted with signed verification receipt' WHERE task_id=?",
                (utc_now(), task_id),
            )
            self._event(task_id, "TASK_ACCEPTED", actor, {
                "receipt_id": receipt.get("receipt_id"), "patch_sha256": result["patch_sha256"],
                "signing_key_id": receipt.get("signing_key_id"), "verifier_id": receipt.get("verifier_id"),
            })
            self._refresh_readiness()

    def reject(self, task_id: str, reason: str, actor: str = "operator") -> None:
        if not reason.strip():
            raise HiveError("rejection requires a reason")
        with self.transaction():
            task = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task or task["status"] != "REVIEW_PENDING":
                raise HiveError("only REVIEW_PENDING tasks can be rejected")
            self.connection.execute(
                "UPDATE tasks SET status='REJECTED',updated_at=?,last_reason=? WHERE task_id=?",
                (utc_now(), reason, task_id),
            )
            self._event(task_id, "TASK_REJECTED", actor, {"reason": reason})

    def cancel(self, task_id: str, reason: str, actor: str = "operator") -> None:
        if not reason.strip():
            raise HiveError("cancellation requires a reason")
        with self.transaction():
            task = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                raise HiveError(f"unknown task: {task_id}")
            if task["status"] in ("LEASED", "RUNNING"):
                status = "CANCEL_REQUESTED"
            elif task["status"] in ("READY", "BLOCKED"):
                status = "CANCELLED"
            else:
                raise HiveError(f"cannot cancel task in state {task['status']}")
            self.connection.execute("UPDATE tasks SET status=?,updated_at=?,last_reason=? WHERE task_id=?", (status, utc_now(), reason, task_id))
            self._event(task_id, "TASK_CANCEL_REQUESTED", actor, {"reason": reason})

    def acknowledge_cancel(self, task_id: str, worker_id: str, token: str, reason: str = "worker acknowledged cancellation") -> None:
        with self.transaction():
            self._lease(task_id, worker_id, token)
            task = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if task["status"] != "CANCEL_REQUESTED":
                raise HiveError("task has no pending cancellation request")
            self.connection.execute("UPDATE tasks SET status='CANCELLED',updated_at=?,last_reason=? WHERE task_id=?", (utc_now(), reason, task_id))
            self.connection.execute("UPDATE leases SET state='CANCELLED' WHERE task_id=?", (task_id,))
            self.connection.execute(
                "UPDATE workers SET status=CASE WHEN EXISTS (SELECT 1 FROM leases WHERE worker_id=? AND state IN ('LEASED','RUNNING')) THEN 'BUSY' ELSE 'AVAILABLE' END WHERE worker_id=?",
                (worker_id, worker_id),
            )
            self._event(task_id, "TASK_CANCELLED", worker_id, {"reason": reason})

    def recover(self, task_id: str, rollback_confirmed: bool, reason: str, actor: str = "operator") -> None:
        if not reason.strip():
            raise HiveError("recovery requires a reason")
        if not rollback_confirmed:
            raise HiveError("recovery requires explicit confirmation that workspace rollback and process termination are complete")
        with self.transaction():
            task = self.connection.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task or task["status"] not in ("EXPIRED", "FAILED", "REJECTED"):
                raise HiveError("only EXPIRED, FAILED, or REJECTED tasks can be recovered")
            self.connection.execute("DELETE FROM leases WHERE task_id=?", (task_id,))
            self.connection.execute("UPDATE tasks SET status='READY',updated_at=?,last_reason=? WHERE task_id=?", (utc_now(), reason, task_id))
            self._event(task_id, "TASK_RECOVERED", actor, {"reason": reason, "rollback_confirmed": True})

    def list_workers(self) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            "SELECT w.*, "
            "(SELECT COUNT(*) FROM leases l WHERE l.worker_id=w.worker_id "
            "AND l.state IN ('LEASED','RUNNING') AND l.expires_at>?) AS active_leases, "
            "CASE WHEN w.last_seen_at='' THEN NULL "
            "ELSE CAST((julianday('now') - julianday(w.last_seen_at)) * 86400 AS INTEGER) END AS heartbeat_age_seconds "
            
            "FROM workers w ORDER BY w.worker_id",
            (time.time(),),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["capabilities"] = json.loads(item.pop("capabilities_json"))
            item["max_concurrency"] = int(item["max_concurrency"])
            item["active_leases"] = int(item["active_leases"])
            age = item["heartbeat_age_seconds"]
            item["health_state"] = (
                "UNKNOWN" if age is None else "STALE" if age > 120 else "HEALTHY"
            )
            deadline = item.get("cooldown_until")
            item["cooldown_remaining_seconds"] = (
                max(0, int(deadline - time.time()))
                if item["status"] == "COOLDOWN" and deadline is not None else None
            )
            item["available_slots"] = max(
                0, item["max_concurrency"] - item["active_leases"]
            ) if item["status"] in ("AVAILABLE", "BUSY") else 0
            result.append(item)
        return result

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self.connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if not row:
            raise HiveError(f"unknown task: {task_id}")
        result = dict(row)
        result["contract"] = json.loads(result.pop("contract_json"))
        result["result"] = json.loads(result.pop("result_json")) if result.get("result_json") else None
        return result

    def list_tasks(self) -> list[dict[str, Any]]:
        return [self.get_task(row["task_id"]) for row in self.connection.execute("SELECT task_id FROM tasks ORDER BY created_at")]

    def diagnostics(self) -> dict[str, Any]:
        workers = self.list_workers()
        tasks = self.list_tasks()
        worker_states: dict[str, int] = {}
        health_states: dict[str, int] = {}
        task_states: dict[str, int] = {}
        attention: list[dict[str, Any]] = []
        for worker in workers:
            state = worker["status"]
            health = worker["health_state"]
            worker_states[state] = worker_states.get(state, 0) + 1
            health_states[health] = health_states.get(health, 0) + 1
            if health == "STALE":
                attention.append({
                    "code": "STALE_WORKER",
                    "worker_id": worker["worker_id"],
                    "heartbeat_age_seconds": worker["heartbeat_age_seconds"],
                })
        for task in tasks:
            state = task["status"]
            task_states[state] = task_states.get(state, 0) + 1
            if state == "EXPIRED":
                attention.append({
                    "code": "EXPIRED_TASK_REQUIRES_RECOVERY",
                    "task_id": task["task_id"],
                })
        ready_count = task_states.get("READY", 0)
        healthy_capacity = sum(
            worker["available_slots"]
            for worker in workers
            if worker["health_state"] == "HEALTHY"
        )
        if ready_count and healthy_capacity == 0:
            attention.append({
                "code": "READY_TASKS_WITHOUT_HEALTHY_CAPACITY",
                "ready_tasks": ready_count,
            })
        review_count = task_states.get("REVIEW_PENDING", 0)
        if review_count:
            attention.append({
                "code": "REVIEW_BACKLOG",
                "review_pending_tasks": review_count,
            })
        return {
            "worker_count": len(workers),
            "worker_states": worker_states,
            "worker_health": health_states,
            "task_states": task_states,
            "active_leases": sum(worker["active_leases"] for worker in workers),
            "available_slots": sum(worker["available_slots"] for worker in workers),
            "attention": attention,
            "automatic_remediation": False,
        }

    def list_events(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id:
            rows = self.connection.execute("SELECT * FROM events WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
        else:
            rows = self.connection.execute("SELECT * FROM events ORDER BY seq").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result
