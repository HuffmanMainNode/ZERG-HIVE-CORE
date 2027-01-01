# Rusty task admission into ZERG Hive

This is the first executable cross-repository integration path:

1. Base Camp Rusty creates and validates a local task TOML file.
2. ZERG Task Contracts imports it with `zerg-contract import-rusty`.
3. The adapter validates the generated JSON against the canonical task schema.
4. ZERG Hive validates the contract again and admits it into its local SQLite queue with a durable event.

Example:

```bash
zerg-contract import-rusty tasks/research-task.toml --output tasks/research-task.contract.json
zerg-contract validate tasks/research-task.contract.json
zerg-hive add --db .zerg/hive.sqlite3 --contract tasks/research-task.contract.json --priority 3
zerg-hive status --db .zerg/hive.sqlite3
zerg-hive events --db .zerg/hive.sqlite3 --task-id research-001
```

This integration currently proves format compatibility, schema validation and local queue admission. It does not start a worker, invoke a model, execute commands, grant filesystem write access, enable network access, or create a sandbox. Hive's existing lease/worker lifecycle remains separately operated and must be connected to an independently reviewed worker runtime before task execution is claimed.
