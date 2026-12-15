from types import SimpleNamespace

import pytest

from tools.test_harness import runner


def harness_for(tmp_path, process):
    harness = runner.Harness.__new__(runner.Harness)
    harness.root = tmp_path
    harness.python = tmp_path / ".venv-kr" / "Scripts" / "python.exe"
    harness.gui_pid = 1234
    harness.psutil = SimpleNamespace(Process=lambda pid: process)
    return harness


def status_for(root):
    return {
        "cwd": str(root),
        "app": str(root / "app.py"),
        "executable": str(root / ".venv-kr" / "Scripts" / "python.exe"),
        "task_interface": str(root / "app" / "task_interface.py"),
    }


def test_gui_launch_verifies_process_without_blocked_windows_cwd_query(tmp_path):
    command = [str(tmp_path / ".venv-kr" / "Scripts" / "python.exe"),
               str(tmp_path / "app.py"), "--no-silent"]

    class Process:
        def create_time(self):
            return 1234.0

        def cmdline(self):
            return command

        def cwd(self):
            pytest.fail("the harness must not query a protected process cwd")

    status = status_for(tmp_path)
    result = harness_for(tmp_path, Process()).verify_gui_process(status)

    assert result["command_line"] == command
    assert result["process_cwd"] == str(tmp_path)
    assert result["process_cwd_source"] == "gui_status_os_getcwd"


@pytest.mark.parametrize("status_change,command", [
    ({"cwd": "wrong-root"}, None),
    ({}, ["other-python.exe", "other-app.py"]),
])
def test_gui_launch_rejects_mismatched_runtime_paths(tmp_path, status_change, command):
    expected = [str(tmp_path / ".venv-kr" / "Scripts" / "python.exe"),
                str(tmp_path / "app.py"), "--no-silent"]
    status = status_for(tmp_path)
    status.update(status_change)
    process = SimpleNamespace(create_time=lambda: 1234.0, cmdline=lambda: command or expected)

    with pytest.raises(runner.Blocked):
        harness_for(tmp_path, process).verify_gui_process(status)
