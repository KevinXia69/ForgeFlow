"""The formal runtime entry starts, reports, redacts and stops a service group."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "scripts/forgeflow_runtime.py"


def _run(config: Path, action: str) -> dict:
    import subprocess
    proc = subprocess.run([sys.executable, str(RUNTIME), action, "--config", str(config)],
                          capture_output=True, text=True, check=False, timeout=60)
    return json.loads(proc.stdout)


def _config(tmp_path: Path, *, env: dict | None = None) -> Path:
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps({
        "state_dir": str(tmp_path / "state"),
        "services": {"sleeper": {
            "command": [sys.executable, "-c", "import time; time.sleep(120)"],
            "env": env or {}}},
    }), encoding="utf-8")
    return path


def test_start_status_stop_and_restart(tmp_path: Path) -> None:
    config = _config(tmp_path)
    first = _run(config, "start")
    assert first["services"]["sleeper"]["state"] == "started"
    pid = first["services"]["sleeper"]["pid"]
    again = _run(config, "start")
    assert again["services"]["sleeper"] == {"state": "already_running", "pid": pid}
    status = _run(config, "status")
    assert status["ok"] is True and status["services"]["sleeper"]["pid"] == pid
    stopped = _run(config, "stop")
    assert stopped["services"]["sleeper"]["state"] == "stopped"
    assert _run(config, "status")["services"]["sleeper"]["alive"] is False
    assert _run(config, "stop")["services"]["sleeper"]["state"] == "not_running"


def test_diagnose_redacts_secret_values_and_database_credentials(tmp_path: Path) -> None:
    config = _config(tmp_path, env={
        "API_TOKEN": "super-secret-value",
        "FORGEFLOW_CONTROL_DATABASE_URL": "postgresql://user:pw@db.example/control"})
    _run(config, "start")
    try:
        text = json.dumps(_run(config, "diagnose"))
        assert "super-secret-value" not in text
        assert "user:pw@" not in text
        assert "<set>" in text
    finally:
        _run(config, "stop")


def test_previously_shipped_service_group_starts_only_one_dispatcher(tmp_path):
    # Exercise the real PID launcher with harmless executables. Installed JSON
    # is operator-owned and may still contain the former stock worker entry.
    services = json.loads((ROOT / "deploy/runtime.example.json").read_text())["services"]
    assert set(services) == {"api", "supervisor", "docmind"}
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").symlink_to(sys.executable)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run_supervisor.py").write_text("import time; time.sleep(120)")
    (tmp_path / "scripts/run_worker_service.py").write_text("raise SystemExit(1)")
    state = tmp_path / "state"
    path = tmp_path / "runtime.json"
    config = {"state_dir": str(state), "services": {
        "supervisor": {**services["supervisor"], "cwd": str(tmp_path)},
        "worker": {"command": [".venv/bin/python", "scripts/run_worker_service.py"],
                   "cwd": str(tmp_path)},
    }}
    path.write_text(json.dumps(config))
    try:
        assert set(_run(path, "start")["services"]) == {"supervisor"}
        assert set(_run(path, "status")["services"]) == {"supervisor"}
        assert not (state / "worker.pid").exists()
    finally:
        _run(path, "stop")
    # Explicit standalone pools configured for a particular tenant survive.
    config["services"]["worker"]["env"] = {"FORGEFLOW_CONTROL_TENANT_ID": "second-tenant"}
    path.write_text(json.dumps(config))
    try:
        assert set(_run(path, "start")["services"]) == {"supervisor", "worker"}
    finally:
        _run(path, "stop")


def test_template_replacement_drains_original_worker_and_ignores_reused_pid(tmp_path):
    import os
    import subprocess
    import time

    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "runtime.json"
    config.write_text(json.dumps({"state_dir": str(state), "services": {
        "supervisor": {"command": [sys.executable, "scripts/run_supervisor.py"]},
    }}))
    ready = tmp_path / "ready"
    receipt = tmp_path / "completed"
    source = tmp_path / "run_worker_service.py"
    source.write_text(
        "import signal, sys, time\nfrom pathlib import Path\n"
        "def finish(*_):\n"
        "    time.sleep(.1)\n    Path(sys.argv[2]).touch()\n    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, finish)\n"
        "Path(sys.argv[1]).touch()\nsignal.pause()\n"
    )
    # Original launcher started the worker in its own group, with this open log.
    with (state / "worker.log").open("ab") as log:
        previous = subprocess.Popen([sys.executable, str(source), str(ready), str(receipt)],
                                    start_new_session=True, stdout=log, stderr=log)
    pid_file = state / "worker.pid"
    pid_file.write_text(str(previous.pid))
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert ready.exists()
        assert "worker" in _run(config, "status")["services"]
        assert _run(config, "start")["error"] == "stop_previous_runtime_group_before_restart"
        assert _run(config, "stop")["services"]["worker"]["state"] == "stopped"
        assert previous.wait(timeout=5) == 0 and receipt.is_file()
        assert not pid_file.exists()
    finally:
        if previous.poll() is None:
            previous.kill()
        previous.wait()

    # A stale inventory entry must never authorize stopping an unrelated group.
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
    try:
        pid_file.write_text(str(other.pid))
        assert "worker" not in _run(config, "status")["services"]
        assert _run(config, "stop")["ok"] and other.poll() is None
    finally:
        os.kill(other.pid, 15)
        other.wait()
