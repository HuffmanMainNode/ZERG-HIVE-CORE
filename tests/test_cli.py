from zerg_hive.cli import build_parser


def test_worker_state_cli_parses_cooldown():
    args = build_parser().parse_args([
        "worker-state",
        "--worker-id", "worker-01",
        "--state", "COOLDOWN",
        "--reason", "scheduled recovery interval",
    ])
    assert args.command == "worker-state"
    assert args.worker_id == "worker-01"
    assert args.state == "COOLDOWN"
    assert args.reason == "scheduled recovery interval"


def test_worker_state_cli_parses_timed_cooldown():
    args = build_parser().parse_args([
        "worker-state",
        "--worker-id", "worker-01",
        "--state", "COOLDOWN",
        "--reason", "scheduled rest",
        "--cooldown-seconds", "900",
    ])
    assert args.cooldown_seconds == 900


def test_worker_state_cli_rejects_unknown_state():
    parser = build_parser()
    try:
        parser.parse_args([
            "worker-state",
            "--worker-id", "worker-01",
            "--state", "SMOKING",
            "--reason", "invalid state",
        ])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("unsupported worker state was accepted")


def test_workers_command_is_available():
    args = build_parser().parse_args(["workers"])
    assert args.command == "workers"


def test_worker_heartbeat_command_is_available():
    args = build_parser().parse_args(["worker-heartbeat", "--worker-id", "worker-01"])
    assert args.command == "worker-heartbeat"
    assert args.worker_id == "worker-01"


def test_doctor_command_is_available():
    args = build_parser().parse_args(["doctor"])
    assert args.command == "doctor"


def test_register_worker_accepts_explicit_human_principal_type():
    args = build_parser().parse_args([
        "register-worker",
        "--worker-id", "reviewer-01",
        "--role", "reviewer",
        "--adapter", "local",
        "--principal-type", "human",
    ])
    assert args.principal_type == "human"
