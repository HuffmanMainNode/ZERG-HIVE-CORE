from __future__ import annotations

from pathlib import Path

from zerg_contracts.rusty_adapter import export_rusty_task

from zerg_hive.engine import HiveEngine

RUSTY_TASK = """[task]
id = "basecamp-research-001"
title = "Inspect a local library"
objective = "Produce an evidence-backed capability summary."
status = "draft"

[scope]
workspace = "./workspace"
allowed_paths = ["./workspace", "./workspace/docs"]
denied_paths = ["/etc", "~/.ssh"]
authorized_targets = ["local-library"]
network = false

[execution]
assigned_agent = "researcher"
allowed_tools = []
max_runtime_seconds = 600
max_output_bytes = 1048576
human_approval_required = true

[acceptance]
checks = ["Claims have evidence references.", "Tests pass."]
deliverables = ["Capability report.", "Validation summary."]
"""


def test_rusty_exported_contract_is_admitted_to_local_hive(tmp_path: Path) -> None:
    task_source = tmp_path / "task.toml"
    task_source.write_text(RUSTY_TASK, encoding="utf-8")
    contract_path = tmp_path / "task.contract.json"
    export_rusty_task(task_source, contract_path)

    engine = HiveEngine(tmp_path / "hive.sqlite3", tmp_path)
    try:
        task = engine.add_task(contract_path, priority=3)
        assert task["task_id"] == "basecamp-research-001"
        assert task["status"] == "READY"
        assert task["role"] == "researcher"
        assert task["adapter_id"] == "*"
        assert task["contract_version"] == "0.1.0"
    finally:
        engine.close()
