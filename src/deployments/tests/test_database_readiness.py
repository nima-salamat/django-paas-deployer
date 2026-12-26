"""Regression tests for MySQL/MariaDB readiness probing."""

from deployments.core.db_deployer import (
    _mysql_admin_ping,
    _mysql_exec,
    _mysql_password_auth_clause,
    _reconcile_mysql_credentials,
    _mysql_logs_show_final_server_without_temp,
)


class FakeContainer:
    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []

    def exec_run(self, command, environment=None, user=None):
        executable = command[0]
        self.calls.append((executable, command, environment))
        return self.responses[executable]


def test_mariadb_prefers_mariadb_admin():
    container = FakeContainer({
        "mariadb-admin": (0, b"mysqld is alive"),
        "mysqladmin": (0, b"mysqld is alive"),
    })

    ready, output, executable = _mysql_admin_ping(
        container,
        platform="mariadb",
        password="secret",
    )

    assert ready is True
    assert output == "mysqld is alive"
    assert executable == "mariadb-admin"
    assert [call[0] for call in container.calls] == ["mariadb-admin"]
    assert container.calls[0][2] == {"MYSQL_PWD": "secret"}


def test_mariadb_falls_back_when_primary_admin_client_is_missing():
    container = FakeContainer({
        "mariadb-admin": (
            127,
            b'OCI runtime exec failed: exec failed: unable to start container process: exec: "mariadb-admin": executable file not found in $PATH',
        ),
        "mysqladmin": (0, b"mysqld is alive"),
    })

    ready, output, executable = _mysql_admin_ping(
        container,
        platform="mariadb",
        password="secret",
    )

    assert ready is True
    assert output == "mysqld is alive"
    assert executable == "mysqladmin"
    assert [call[0] for call in container.calls] == ["mariadb-admin", "mysqladmin"]


def test_mysql_falls_back_to_mariadb_admin_when_mysqladmin_is_missing():
    container = FakeContainer({
        "mysqladmin": (
            127,
            b'exec: "mysqladmin": executable file not found in $PATH',
        ),
        "mariadb-admin": (0, b"mysqld is alive"),
    })

    ready, output, executable = _mysql_admin_ping(
        container,
        platform="mysql",
        password="secret",
    )

    assert ready is True
    assert output == "mysqld is alive"
    assert executable == "mariadb-admin"
    assert [call[0] for call in container.calls] == ["mysqladmin", "mariadb-admin"]


def test_mariadb_sql_exec_prefers_mariadb_client():
    container = FakeContainer({
        "mariadb": (0, b"1"),
        "mysql": (0, b"1"),
    })

    ok, output = _mysql_exec(
        container,
        "SELECT 1;",
        password="secret",
        platform="mariadb",
    )

    assert ok is True
    assert output == "1"
    assert [call[0] for call in container.calls] == ["mariadb"]
    assert container.calls[0][1][1] == "-uroot"


def test_mariadb_sql_exec_falls_back_to_mysql_when_mariadb_client_is_missing():
    container = FakeContainer({
        "mariadb": (
            127,
            b'exec: "mariadb": executable file not found in $PATH',
        ),
        "mysql": (0, b"1"),
    })

    ok, output = _mysql_exec(
        container,
        "SELECT 1;",
        password="secret",
        platform="mariadb",
    )

    assert ok is True
    assert output == "1"
    assert [call[0] for call in container.calls] == ["mariadb", "mysql"]


def test_mysql_sql_exec_prefers_mysql_client():
    container = FakeContainer({
        "mysql": (0, b"1"),
        "mariadb": (0, b"1"),
    })

    ok, output = _mysql_exec(
        container,
        "SELECT 1;",
        password="secret",
        platform="mysql",
    )

    assert ok is True
    assert output == "1"
    assert [call[0] for call in container.calls] == ["mysql"]


def test_mariadb_password_auth_uses_native_compatible_identified_by_syntax():
    assert (
        _mysql_password_auth_clause("mariadb", "escaped")
        == "IDENTIFIED BY 'escaped'"
    )


def test_mysql_password_auth_keeps_mysql_native_password_syntax():
    assert (
        _mysql_password_auth_clause("mysql", "escaped")
        == "IDENTIFIED WITH mysql_native_password BY 'escaped'"
    )


def test_db_deployer_reconciliation_has_no_direct_hardcoded_mysql_exec():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "database" / "mysql.py"
    ).read_text(encoding="utf-8")
    reconciliation = source.split(
        "def _reconcile_mysql_credentials(", 1
    )[1].split(
        "__all__ =",
        1,
    )[0]
    assert 'container.exec_run(' not in reconciliation
    assert "_mysql_exec(" in reconciliation
    assert "platform=platform" in reconciliation


class FakeMariaDBCredentialContainer:
    def __init__(self):
        self.calls = []
        self.password_configured = False

    def exec_run(self, command, environment=None, user=None):
        self.calls.append((command, environment, user))
        executable = command[0]
        if executable != "mariadb":
            return 127, b'exec: "mariadb": executable file not found in $PATH'

        protocol = "socket"
        if "--protocol=tcp" in command:
            protocol = "tcp"

        sql = command[-1]
        if protocol == "tcp" and sql == "SELECT 1;" and environment == {"MYSQL_PWD": "new-secret"}:
            if self.password_configured:
                return 0, b"1"
            return 1045, b"ERROR 1045 (28000): Access denied for user 'root'@'localhost' (using password: YES)"

        if protocol == "socket" and sql == "SELECT 1;" and environment is None:
            return 0, b"1"

        if protocol == "socket" and (
            "SET PASSWORD FOR 'root'@'localhost'" in sql
            or "ALTER USER 'root'@'localhost'" in sql
        ):
            self.password_configured = True
            return 0, b""

        return 0, b"1"


def test_mariadb_reconcile_uses_socket_auth_when_configured_password_is_rejected():
    container = FakeMariaDBCredentialContainer()

    ok, message = _reconcile_mysql_credentials(
        client=None,
        container_name="app-mariadb-mariadb",
        root_password="new-secret",
        platform="mariadb",
        container_obj=container,
    )

    assert ok is True, message
    first_command, first_env, first_user = container.calls[0]
    assert first_command[0] == "mariadb"
    assert first_command[1] == "-uroot"
    assert "--protocol=tcp" in first_command
    assert first_env == {"MYSQL_PWD": "new-secret"}
    assert first_user is None
    assert any(
        command[0] == "mariadb"
        and "--protocol=socket" in command
        and command[-1] == "SELECT 1;"
        and environment is None
        for command, environment, _user in container.calls
    )
    assert any(
        "--protocol=socket" in command
        and "CREATE USER IF NOT EXISTS 'root'@'localhost'" in command[-1]
        and environment is None
        and user == "root"
        for command, environment, user in container.calls
    )
    assert any(
        "--protocol=tcp" in command
        and command[-1] == "SELECT 1;"
        and environment == {"MYSQL_PWD": "new-secret"}
        for command, environment, _user in container.calls[1:]
    )


def test_mariadb_reconcile_does_not_use_admin_ping_as_password_proof():
    source = __import__("pathlib").Path(__file__).resolve().parents[1].joinpath("database", "mysql.py").read_text(encoding="utf-8")
    reconciliation = source.split("def _reconcile_mysql_credentials(", 1)[1].split(
        "__all__ =",
        1,
    )[0]
    first_probe = reconciliation.split("if not root_password_works:", 1)[0]
    assert "root_password_works, root_auth_output = _mysql_exec(" in first_probe
    assert 'protocol="tcp"' in first_probe
    assert 'host="127.0.0.1"' in first_probe
    assert "_mysql_ping_with_password(" not in first_probe


def test_mariadb_root_bootstrap_uses_set_password_and_privileged_socket():
    source = __import__("pathlib").Path(__file__).resolve().parents[1].joinpath("core", "db_deployer.py").read_text(encoding="utf-8")
    reconciliation = source.split("def _reconcile_mysql_credentials(", 1)[1].split(
        "# ============================================================================",
        1,
    )[0]
    assert "SET PASSWORD FOR 'root'@'localhost'" in reconciliation
    assert "SET PASSWORD FOR 'root'@'%'" in reconciliation
    assert 'exec_user="root"' in reconciliation


class FakeMariaDBTransportContainer:
    def __init__(self):
        self.calls = []
        self.auth_failure = False

    def exec_run(self, command, environment=None, user=None):
        self.calls.append((command, environment, user))
        if command[0] != "mariadb":
            return 127, b'exec: "mariadb": executable file not found in $PATH'
        if "--protocol=tcp" in command:
            if not self.auth_failure:
                return 2002, b"ERROR 2002 (HY000): Can't connect to server on '127.0.0.1' (115)"
            return 1045, b"ERROR 1045 (28000): Access denied for user 'root'@'localhost' (using password: YES)"

        return 0, b"1"


def test_mariadb_sql_transport_wait_distinguishes_startup_from_auth_failure():
    from deployments.core.db_deployer import _mysql_sql_transport_probe

    container = FakeMariaDBTransportContainer()

    reachable, authenticated, output = _mysql_sql_transport_probe(
        container,
        platform="mariadb",
        password="secret",
    )
    assert reachable is False
    assert authenticated is False
    assert "(115)" in output

    container.auth_failure = True
    for _ in range(2):
        reachable, authenticated, output = _mysql_sql_transport_probe(
            container,
            platform="mariadb",
            password="secret",
        )

    assert reachable is True
    assert authenticated is False
    assert "1045" in output


def test_swarm_database_deploy_requires_sql_transport_after_admin_ping():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "core" / "db_deployer.py"
    ).read_text(encoding="utf-8")
    swarm_block = source.split(
        "def _deploy_swarm_database(", 1
    )[1].split(
        "    def deploy(", 1
    )[0]
    assert "_mysql_admin_ping(" in swarm_block
    assert "_mysql_sql_transport_probe(" in swarm_block
    assert "SQL transport is not ready yet." in swarm_block


def test_mysql_exec_retries_transient_connection_115_before_failing():
    class FlakyContainer:
        def __init__(self):
            self.calls = 0

        def exec_run(self, command, environment=None, user=None):
            self.calls += 1
            if self.calls < 4:
                return 2002, b"ERROR 2002 (HY000): Can't connect to server on '127.0.0.1' (115)"
            return 0, b"1"

    container = FlakyContainer()
    ok, output = _mysql_exec(
        container,
        "SELECT 1;",
        password="secret",
        platform="mariadb",
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )
    assert ok is True
    assert output == "1"
    assert container.calls == 4


def test_swarm_db_failures_recover_runtime_after_apply():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "core" / "db_deployer.py"
    ).read_text(encoding="utf-8")
    block = source.split(
        "def _deploy_swarm_database(", 1
    )[1].split(
        "    def deploy(", 1
    )[0]
    assert "preexisting_runtime = runtime.inspect_service(container_name) is not None" in block
    assert "def recover_runtime(reason: str)" in block
    assert 'recover_runtime("sql_readiness_timeout")' in block
    assert 'recover_runtime("credential_reconciliation")' in block
    assert "runtime.rollback_service(container_name)" in block
    assert "runtime.remove(container_name)" in block



def test_mysql_existing_datadir_log_allows_final_server_readiness_without_temp_server():
    assert _mysql_logs_show_final_server_without_temp(
        "Database directory appears to contain a database; Skipping initialization"
    )
    assert _mysql_logs_show_final_server_without_temp(
        "[Entrypoint] Database already exists - skipping initialization"
    )


def test_mysql_and_mariadb_final_ready_logs_are_recognized_without_temp_sequence():
    assert _mysql_logs_show_final_server_without_temp(
        "2026-12-17T00:00:00Z 0 [System] /usr/sbin/mysqld: ready for connections. "
        "Version: '8.0.36' port: 3306"
    )
    assert _mysql_logs_show_final_server_without_temp(
        "2026-12-17 00:00:00 0 [Note] mariadbd: ready for connections. "
        "Version: '11.8.10-MariaDB' port: 3306"
    )


def test_mysql_fresh_initialization_logs_do_not_look_like_final_server():
    assert not _mysql_logs_show_final_server_without_temp(
        "Initializing database files\n"
        "Starting temporary server\n"
        "Temporary server started\n"
    )
    assert not _mysql_logs_show_final_server_without_temp(
        "MySQL init process done. Ready for start up."
    )


def test_mysql_helpers_are_implemented_in_database_module_and_reexported_by_db_deployer():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    facade = (root / "core" / "db_deployer.py").read_text(encoding="utf-8")
    mysql = (root / "database" / "mysql.py").read_text(encoding="utf-8")
    execution = (root / "database" / "execution.py").read_text(encoding="utf-8")

    assert "from deployments.database.mysql import (" in facade
    assert "from deployments.database.execution import _db_execution_checkpoint" in facade
    for name in (
        "_mysql_admin_ping",
        "_mysql_wait_until_ready",
        "_mysql_exec",
        "_mysql_sql_transport_probe",
        "_reconcile_mysql_credentials",
    ):
        assert f"    {name}," in facade
        assert f"def {name}(" in mysql
    assert "def _db_execution_checkpoint(" in execution
    assert "_db_execution_checkpoint(" in mysql
    assert "def _mysql_wait_until_ready(" not in facade
    assert "def _reconcile_mysql_credentials(" not in facade
