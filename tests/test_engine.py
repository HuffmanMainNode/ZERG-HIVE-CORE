import base64
import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from zerg_hive.engine import HiveEngine, HiveError, canonical_json


def contract(task_id, dependencies=None, write_paths=None):
    return {
        "contract_version": "0.1.0", "task_id": task_id, "parent_task_id": None,
        "objective": f"Implement {task_id}", "worker_role": "implementer",
        "inputs": [], "dependencies": dependencies or [],
        "permissions": {"read_paths": ["src/"], "write_paths": write_paths or [f"src/{task_id}.py"],
                        "network": "deny", "shell": "restricted", "secrets": "none"},
        "outputs": [{"kind": "patch", "description": "candidate patch", "path": None}],
        "acceptance_criteria": ["tests pass"],
        "resource_budget": {"max_runtime_seconds": 60, "max_parallel_children": 0, "max_cost_usd": 0},
        "status_policy": "review_required", "cancellation_token_ref": None,
        "created_at": "2026-12-17T00:00:00Z",
    }


def runtime_contract(task_id):
    return {
        "contract_version": "0.2.0", "contract_id": task_id, "parent_intent_id": None,
        "objective": "Implement a bounded runtime task", "role": "implementer", "runtime_adapter": "codex-cli",
        "dependencies": [], "allowed_read_paths": ["src"], "allowed_write_paths": [f"src/{task_id}.py"],
        "forbidden_paths": [".git", ".env"], "network_policy": {"mode": "deny_all", "allowlist": []},
        "budgets": {"max_wall_seconds": 60, "max_tokens_in": 1000, "max_tokens_out": 1000, "max_usd": 1.0, "max_spawned_children": 0},
        "verification_gates": [{"gate_id": "unit", "argv": ["python", "-m", "pytest", "-q"], "expected_exit_codes": [0], "required": True}],
    }


def save_contract(root: Path, data: dict) -> Path:
    path = root / f"{data.get('task_id', data.get('contract_id'))}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def make_engine(tmp_path: Path, max_active=2):
    root = tmp_path / "repo"
    root.mkdir()
    engine = HiveEngine(tmp_path / "hive.sqlite3", root)
    engine.set_setting("max_active_workers", str(max_active))
    return engine, root


def register(engine, worker_id="w1", capabilities=None):
    engine.register_worker(worker_id, "implementer", "codex-cli", capabilities=capabilities or [])


def signed_receipt(tmp_path: Path, task_id: str, patch_hash: str, gate_id="pytest", exit_code=0, gate_results=None):
    private = Ed25519PrivateKey.generate()
    public = private.public_key()
    public_path = tmp_path / "reviewer.pub.pem"
    public_path.write_bytes(public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    der = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    unsigned = {
        "schema_version": "0.1.0", "receipt_id": str(uuid.uuid4()), "contract_id": task_id,
        "patch_sha256": patch_hash, "status": "VERIFIED", "verified_at": "2026-12-17T00:00:00Z",
        "verifier_id": "independent-reviewer",
        "gate_results": gate_results or [{"gate_id": gate_id, "passed": exit_code == 0, "exit_code": exit_code, "output_sha256": "a" * 64, "stdout_sha256": "b" * 64, "stderr_sha256": "c" * 64}],
        "signature_algorithm": "Ed25519", "signing_key_id": hashlib.sha256(der).hexdigest(),
    }
    receipt = dict(unsigned)
    receipt["signature"] = base64.b64encode(private.sign(canonical_json(unsigned))).decode("ascii")
    receipt_path = tmp_path / "receipt.json"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    return receipt_path, public_path


def test_add_claim_start_return_and_signed_acceptance(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a")))
        register(engine)
        claim = engine.claim("w1", 30)
        engine.start("task-a", "w1", claim["lease_token"])
        patch = "b" * 64
        engine.return_task("task-a", "w1", claim["lease_token"], {"patch_sha256": patch, "artifact_refs": []})
        receipt, public = signed_receipt(tmp_path, "task-a", patch)
        engine.accept("task-a", receipt, public)
        assert engine.get_task("task-a")["status"] == "ACCEPTED"
    finally:
        engine.close()


def test_dependency_waits_for_signed_acceptance(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-b", ["task-a"])))
        engine.add_task(save_contract(root, contract("task-a")))
        assert engine.get_task("task-b")["status"] == "BLOCKED"
        register(engine)
        claim = engine.claim("w1", 30)
        assert claim["task_id"] == "task-a"
        engine.start("task-a", "w1", claim["lease_token"])
        patch = "c" * 64
        engine.return_task("task-a", "w1", claim["lease_token"], {"patch_sha256": patch})
        receipt, public = signed_receipt(tmp_path, "task-a", patch)
        engine.accept("task-a", receipt, public)
        assert engine.get_task("task-b")["status"] == "READY"
    finally:
        engine.close()


def test_overlapping_writes_prevent_parallel_claim(tmp_path):
    engine, root = make_engine(tmp_path, 2)
    try:
        engine.add_task(save_contract(root, contract("task-a", write_paths=["src/shared.py"])))
        engine.add_task(save_contract(root, contract("task-b", write_paths=["src/shared.py"])))
        register(engine, "w1"); register(engine, "w2")
        assert engine.claim("w1", 30) is not None
        assert engine.claim("w2", 30) is None
    finally:
        engine.close()


def test_expired_lease_requires_rollback_confirmation(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a")))
        register(engine, "w1"); register(engine, "w2")
        engine.claim("w1", 30)
        engine.connection.execute("UPDATE leases SET expires_at=0 WHERE task_id='task-a'")
        assert engine.claim("w2", 30) is None
        assert engine.get_task("task-a")["status"] == "EXPIRED"
        with pytest.raises(HiveError, match="rollback"):
            engine.recover("task-a", False, "not yet rolled back")
        engine.recover("task-a", True, "workspace restored and process stopped")
        assert engine.get_task("task-a")["status"] == "READY"
    finally:
        engine.close()


def test_cancellation_requires_worker_ack(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a"))); register(engine)
        claim = engine.claim("w1", 30)
        engine.start("task-a", "w1", claim["lease_token"])
        engine.cancel("task-a", "operator stop")
        assert engine.heartbeat("task-a", "w1", claim["lease_token"])["cancel_requested"]
        engine.acknowledge_cancel("task-a", "w1", claim["lease_token"])
        assert engine.get_task("task-a")["status"] == "CANCELLED"
    finally:
        engine.close()


def test_rejects_invalid_lease_token(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a"))); register(engine); engine.claim("w1", 30)
        with pytest.raises(HiveError, match="token"):
            engine.start("task-a", "w1", "wrong-token")
    finally:
        engine.close()


def test_rejects_dependency_cycle(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a", ["task-b"])))
        with pytest.raises(HiveError, match="cycle"):
            engine.add_task(save_contract(root, contract("task-b", ["task-a"])))
        with pytest.raises(HiveError, match="unknown task"):
            engine.get_task("task-b")
    finally:
        engine.close()


def test_missing_contract_validator_fails_closed(tmp_path, monkeypatch):
    import zerg_hive.engine as module
    engine, root = make_engine(tmp_path)
    try:
        monkeypatch.setattr(module, "validate_contract_file", None)
        with pytest.raises(HiveError, match="fails closed"):
            engine.add_task(save_contract(root, contract("task-a")))
    finally:
        engine.close()


def test_worker_registration_cannot_change_during_active_lease(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a"))); register(engine); engine.claim("w1", 30)
        with pytest.raises(HiveError, match="active lease"):
            engine.register_worker("w1", "reviewer", "other-adapter")
    finally:
        engine.close()


def test_bad_receipt_signature_rejected(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a"))); register(engine)
        claim = engine.claim("w1", 30); engine.start("task-a", "w1", claim["lease_token"])
        patch = "d" * 64
        engine.return_task("task-a", "w1", claim["lease_token"], {"patch_sha256": patch})
        receipt, public = signed_receipt(tmp_path, "task-a", patch)
        data = json.loads(receipt.read_text()); data["status"] = "REJECTED"; receipt.write_text(json.dumps(data))
        with pytest.raises(HiveError, match="signature rejected"):
            engine.accept("task-a", receipt, public)
        assert engine.get_task("task-a")["status"] == "REVIEW_PENDING"
    finally:
        engine.close()


def test_runtime_contract_v02_and_required_gate(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, runtime_contract("task-v2"))); register(engine)
        claim = engine.claim("w1", 30); assert claim["task_id"] == "task-v2"
        engine.start("task-v2", "w1", claim["lease_token"])
        patch = "e" * 64
        engine.return_task("task-v2", "w1", claim["lease_token"], {"patch_sha256": patch})
        receipt, public = signed_receipt(tmp_path, "task-v2", patch, gate_id="unit")
        engine.accept("task-v2", receipt, public)
        assert engine.get_task("task-v2")["status"] == "ACCEPTED"
    finally:
        engine.close()


def test_write_traversal_rejected_before_lease(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-escape", write_paths=["../outside.txt"])))
        register(engine)
        with pytest.raises(HiveError, match="unsafe"):
            engine.claim("w1", 30)
        assert engine.get_task("task-escape")["status"] == "READY"
    finally:
        engine.close()


def test_symlink_escape_rejected_before_lease(tmp_path):
    engine, root = make_engine(tmp_path)
    outside = tmp_path / "outside"; outside.mkdir()
    try:
        try:
            (root / "escape").symlink_to(outside, target_is_directory=True)
        except OSError:
            pytest.skip("symlink creation unavailable")
        engine.add_task(save_contract(root, contract("task-link", write_paths=["escape/file.py"])))
        register(engine)
        with pytest.raises(HiveError, match="symlink"):
            engine.claim("w1", 30)
    finally:
        engine.close()


def test_v02_receipt_exit_code_must_match_gate(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, runtime_contract("task-v2"))); register(engine)
        claim = engine.claim("w1", 30); engine.start("task-v2", "w1", claim["lease_token"])
        patch = "f" * 64
        engine.return_task("task-v2", "w1", claim["lease_token"], {"patch_sha256": patch})
        receipt, public = signed_receipt(tmp_path, "task-v2", patch, gate_id="unit", exit_code=1)
        with pytest.raises(HiveError, match="required verification gate failed"):
            engine.accept("task-v2", receipt, public)
    finally:
        engine.close()


def test_global_concurrency_limit(tmp_path):
    engine, root = make_engine(tmp_path, 1)
    try:
        engine.add_task(save_contract(root, contract("task-a", write_paths=["src/a.py"])))
        engine.add_task(save_contract(root, contract("task-b", write_paths=["src/b.py"])))
        register(engine, "w1"); register(engine, "w2")
        assert engine.claim("w1", 30) is not None
        assert engine.claim("w2", 30) is None
    finally:
        engine.close()


def test_operator_rejection_and_recovery(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-a"))); register(engine)
        claim = engine.claim("w1", 30); engine.start("task-a", "w1", claim["lease_token"])
        engine.return_task("task-a", "w1", claim["lease_token"], {"patch_sha256": "9" * 64})
        engine.reject("task-a", "review found missing regression test")
        with pytest.raises(HiveError, match="rollback"):
            engine.recover("task-a", False, "not confirmed")
        engine.recover("task-a", True, "workspace reset and process stopped")
        assert engine.get_task("task-a")["status"] == "READY"
    finally:
        engine.close()


def test_separate_scheduler_connections_cannot_double_claim(tmp_path):
    engine, root = make_engine(tmp_path)
    database = tmp_path / "hive.sqlite3"
    try:
        engine.add_task(save_contract(root, contract("task-a")))
        register(engine, "w1"); register(engine, "w2")
        def claim(worker_id):
            connection = HiveEngine(database)
            try:
                return connection.claim(worker_id, 30)
            finally:
                connection.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, ["w1", "w2"]))
        assert sum(result is not None for result in results) == 1
    finally:
        engine.close()


def test_optional_gate_failure_does_not_block_acceptance(tmp_path: Path):
    engine, root = make_engine(tmp_path)
    try:
        data = runtime_contract("task-optional")
        data["verification_gates"].append({"gate_id": "style", "argv": ["style-check"], "expected_exit_codes": [0], "required": False})
        optional_path = root / "task-optional.json"
        optional_path.write_text(json.dumps(data))
        engine.add_task(optional_path)
        register(engine)
        claim = engine.claim("w1", 30)
        engine.start("task-optional", "w1", claim["lease_token"])
        patch = "a" * 64
        engine.return_task("task-optional", "w1", claim["lease_token"], {"patch_sha256": patch})
        receipt, public = signed_receipt(tmp_path, "task-optional", patch, gate_results=[
            {"gate_id": "unit", "passed": True, "exit_code": 0, "output_sha256": "b" * 64, "stdout_sha256": "d" * 64, "stderr_sha256": "e" * 64},
            {"gate_id": "style", "passed": False, "exit_code": 2, "output_sha256": "c" * 64, "stdout_sha256": "f" * 64, "stderr_sha256": "1" * 64},
        ])
        engine.accept("task-optional", receipt, public)
        assert engine.get_task("task-optional")["status"] == "ACCEPTED"
    finally:
        engine.close()


def test_worker_must_have_all_required_task_capabilities(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        data = runtime_contract("task-capability")
        data["required_capabilities"] = ["python.test", "git.patch"]
        engine.add_task(save_contract(root, data))
        register(engine, "w-incomplete", ["python.test"])
        register(engine, "w-qualified", ["python.test", "git.patch"])
        assert engine.claim("w-incomplete", 30) is None
        claim = engine.claim("w-qualified", 30)
        assert claim is not None
        assert claim["task_id"] == "task-capability"
    finally:
        engine.close()


def test_queue_aging_prevents_old_low_priority_task_starvation(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-aged")), priority=0)
        engine.add_task(save_contract(root, contract("task-new-high")), priority=1)
        engine.connection.execute(
            "UPDATE tasks SET created_at=datetime('now','-2 days') WHERE task_id='task-aged'"
        )
        register(engine, "w1")
        claim = engine.claim("w1", 30)
        assert claim is not None
        assert claim["task_id"] == "task-aged"
    finally:
        engine.close()


def test_worker_cooldown_blocks_dispatch_until_operator_reactivates(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-after-break")))
        register(engine, "w1")
        cooled = engine.set_worker_state("w1", "COOLDOWN", "scheduled recovery interval")
        assert cooled["status"] == "COOLDOWN"
        assert engine.claim("w1", 30) is None
        active = engine.set_worker_state("w1", "AVAILABLE", "cooldown complete")
        assert active["status"] == "AVAILABLE"
        assert engine.claim("w1", 30) is not None
    finally:
        engine.close()


def test_timed_worker_cooldown_expires_and_records_completion(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-after-timed-break")))
        register(engine, "w1")
        cooled = engine.set_worker_state(
            "w1", "COOLDOWN", "scheduled rest interval", cooldown_seconds=60
        )
        assert cooled["status"] == "COOLDOWN"
        assert cooled["cooldown_until"] is not None
        assert engine.claim("w1", 30) is None

        engine.connection.execute(
            "UPDATE workers SET cooldown_until=? WHERE worker_id='w1'",
            (0,),
        )
        claim = engine.claim("w1", 30)
        assert claim is not None
        worker = engine.list_workers()[0]
        assert worker["status"] == "BUSY"
        assert worker["cooldown_until"] is None
        assert any(
            event["event_type"] == "WORKER_COOLDOWN_COMPLETED"
            for event in engine.list_events()
        )
    finally:
        engine.close()


def test_manual_cooldown_does_not_auto_resume(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-manual-break")))
        register(engine, "w1")
        engine.set_worker_state("w1", "COOLDOWN", "operator hold")
        assert engine.claim("w1", 30) is None
        assert engine.list_workers()[0]["status"] == "COOLDOWN"
    finally:
        engine.close()


def test_cooldown_duration_is_bounded_and_state_specific(tmp_path):
    engine, _ = make_engine(tmp_path)
    try:
        register(engine, "w1")
        with pytest.raises(HiveError, match="between 1 and 86400"):
            engine.set_worker_state("w1", "COOLDOWN", "bad duration", cooldown_seconds=0)
        with pytest.raises(HiveError, match="only with COOLDOWN"):
            engine.set_worker_state("w1", "AVAILABLE", "invalid duration", cooldown_seconds=5)
    finally:
        engine.close()


def test_worker_state_cannot_change_while_lease_is_active(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-active")))
        register(engine, "w1")
        engine.claim("w1", 30)
        with pytest.raises(HiveError, match="active leases"):
            engine.set_worker_state("w1", "QUARANTINED", "integrity alert")
    finally:
        engine.close()


def test_worker_roster_reports_capacity_and_cooldown_state(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        register(engine, "w1", ["python.test", "git.patch"])
        workers = engine.list_workers()
        assert len(workers) == 1
        assert workers[0]["worker_id"] == "w1"
        assert workers[0]["capabilities"] == ["python.test", "git.patch"]
        assert workers[0]["active_leases"] == 0
        assert workers[0]["available_slots"] == 1
        engine.set_worker_state("w1", "COOLDOWN", "scheduled break")
        cooled = engine.list_workers()[0]
        assert cooled["status"] == "COOLDOWN"
        assert cooled["available_slots"] == 0
    finally:
        engine.close()


def test_worker_heartbeat_marks_stale_worker_healthy_again(tmp_path):
    engine, _ = make_engine(tmp_path)
    try:
        register(engine, "w1")
        assert engine.list_workers()[0]["health_state"] == "HEALTHY"
        engine.connection.execute(
            "UPDATE workers SET last_seen_at=datetime('now','-10 minutes') WHERE worker_id='w1'"
        )
        assert engine.list_workers()[0]["health_state"] == "STALE"
        engine.worker_heartbeat("w1")
        assert engine.list_workers()[0]["health_state"] == "HEALTHY"
    finally:
        engine.close()


def test_existing_worker_database_migrates_heartbeat_column(tmp_path):
    import sqlite3

    database = tmp_path / "legacy.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE workers(worker_id TEXT PRIMARY KEY, role TEXT NOT NULL, "
        "adapter_id TEXT NOT NULL, capabilities_json TEXT NOT NULL, status TEXT NOT NULL, "
        "max_concurrency INTEGER NOT NULL, registered_at TEXT NOT NULL)"
    )
    connection.commit()
    connection.close()

    engine = HiveEngine(database, tmp_path)
    try:
        register(engine, "w-legacy")
        worker = engine.list_workers()[0]
        assert worker["worker_id"] == "w-legacy"
        assert worker["last_seen_at"]
        assert worker["health_state"] == "HEALTHY"
        assert worker["cooldown_until"] is None
    finally:
        engine.close()


def test_doctor_reports_stale_workers_and_capacity_without_remediation(tmp_path):
    engine, root = make_engine(tmp_path)
    try:
        engine.add_task(save_contract(root, contract("task-needs-worker")))
        register(engine, "w-stale")
        engine.connection.execute(
            "UPDATE workers SET last_seen_at=datetime('now','-10 minutes') WHERE worker_id='w-stale'"
        )
        report = engine.diagnostics()
        assert report["worker_health"]["STALE"] == 1
        assert report["task_states"]["READY"] == 1
        codes = {item["code"] for item in report["attention"]}
        assert "STALE_WORKER" in codes
        assert "READY_TASKS_WITHOUT_HEALTHY_CAPACITY" in codes
        assert report["automatic_remediation"] is False
        assert engine.get_task("task-needs-worker")["status"] == "READY"
    finally:
        engine.close()


def test_worker_roster_discloses_human_agent_and_service_principals(tmp_path):
    engine, _ = make_engine(tmp_path)
    try:
        engine.register_worker("human-reviewer", "reviewer", "local", principal_type="human")
        engine.register_worker("agent-coder", "implementer", "local", principal_type="agent")
        engine.register_worker("ci-service", "verifier", "local", principal_type="service")
        roster = {worker["worker_id"]: worker for worker in engine.list_workers()}
        assert roster["human-reviewer"]["principal_type"] == "human"
        assert roster["agent-coder"]["principal_type"] == "agent"
        assert roster["ci-service"]["principal_type"] == "service"
    finally:
        engine.close()


def test_worker_registration_rejects_unknown_principal_type(tmp_path):
    engine, _ = make_engine(tmp_path)
    try:
        with pytest.raises(HiveError, match="principal_type"):
            engine.register_worker("worker-x", "implementer", "local", principal_type="bot")
    finally:
        engine.close()


def test_worker_principal_type_cannot_be_changed_by_reregistration(tmp_path):
    engine, _ = make_engine(tmp_path)
    try:
        engine.register_worker("stable-agent", "implementer", "local", principal_type="agent")
        with pytest.raises(HiveError, match="immutable"):
            engine.register_worker("stable-agent", "reviewer", "local", principal_type="human")
        worker = engine.list_workers()[0]
        assert worker["principal_type"] == "agent"
        assert worker["role"] == "implementer"
    finally:
        engine.close()


def test_reregistration_does_not_clear_quarantine_or_cooldown(tmp_path):
    engine, _ = make_engine(tmp_path)
    try:
        engine.register_worker("guarded-worker", "implementer", "local")
        engine.set_worker_state("guarded-worker", "QUARANTINED", "integrity review")
        engine.register_worker("guarded-worker", "implementer", "local", capabilities=["review"])
        worker = engine.list_workers()[0]
        assert worker["status"] == "QUARANTINED"

        engine.set_worker_state("guarded-worker", "COOLDOWN", "operator rest")
        engine.register_worker("guarded-worker", "implementer", "local")
        worker = engine.list_workers()[0]
        assert worker["status"] == "COOLDOWN"
    finally:
        engine.close()

