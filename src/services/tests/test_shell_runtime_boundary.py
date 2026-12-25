from services import shell


class _ExecResult:
    exit_code = 3
    output = (b"out", b"err")


class _Container:
    def __init__(self):
        self.calls = []

    def exec_run(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return _ExecResult()


def test_shell_facade_keeps_container_execution_compatibility():
    container = _Container()

    code, stdout, stderr = shell._run_argv(
        container, ["python", "manage.py", "check"], "/app"
    )

    assert (code, stdout, stderr) == (3, b"out", b"err")
    assert container.calls == [
        (
            ["python", "manage.py", "check"],
            {"workdir": "/app", "stdout": True, "stderr": True, "demux": True, "tty": False},
        )
    ]
