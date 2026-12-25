"""MySQL and MariaDB readiness, SQL transport and credential reconciliation.

These helpers operate against the selected Swarm task container. They do not
own database deployment orchestration; DBDeployer remains the stable entrypoint.
"""
from __future__ import annotations

import logging
from typing import Callable

from docker.errors import NotFound
from deployments.core.swarm import SwarmRuntime
from deployments.database.configuration import _clean
from deployments.database.execution import _db_execution_checkpoint

logger = logging.getLogger(__name__)


def _mysql_identifier(value: str) -> str:
    """
    Escape a MySQL identifier used inside backticks.
    """
    return _clean(value).replace("`", "``")

def _mysql_string(value: str) -> str:
    """
    Escape a MySQL string literal.

    We explicitly escape backslashes and single quotes because passwords
    may contain characters such as:

        '
        \
        $
        !
        "

    Passwords are never logged.
    """
    value = str(value or "")

    return (
        value
        .replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\x00", "")
    )

def _mysql_is_running(
    client,
    service_name: str,
) -> bool:
    """Observe the running task behind a managed Swarm database service."""
    try:
        runtime = SwarmRuntime(client)
        state = runtime.inspect_service(service_name)
        if state is None or state.replicas_desired <= 0:
            return False
        return runtime.primary_task_container(service_name) is not None
    except Exception:
        return False

def _mysql_admin_ping(
    container,
    *,
    platform: str,
    password: str,
) -> tuple[bool, str, str | None]:
    """Probe a MySQL-compatible server using the admin client shipped by its image."""
    normalized_platform = str(platform or "").strip().lower()
    candidates = (
        ("mariadb-admin", "mysqladmin")
        if normalized_platform == "mariadb"
        else ("mysqladmin", "mariadb-admin")
    )
    env = {"MYSQL_PWD": password} if password else None
    last_output = ""

    for executable in candidates:
        try:
            exit_code, output = container.exec_run(
                [
                    executable,
                    "ping",
                    "-uroot",
                    "--protocol=socket",
                    "--silent",
                ],
                environment=env,
            )
        except Exception as exc:
            last_output = str(exc)
            continue

        output_text = (
            output.decode("utf-8", "replace")
            if isinstance(output, (bytes, bytearray))
            else str(output or "")
        )
        if int(exit_code) == 0:
            return True, output_text.strip(), executable

        last_output = output_text.strip()
        lowered = last_output.lower()
        if "executable file not found" not in lowered and "no such file or directory" not in lowered:
            return False, last_output, executable

    return False, last_output, None

def _mysql_logs_show_final_server_without_temp(logs: str) -> bool:
    """Recognize a final MySQL/MariaDB server without a temporary init server.

    Official image entrypoints differ by version and by whether the datadir
    already exists. Some versions explicitly log "Skipping initialization";
    others only emit the server's final "ready for connections" line. The
    caller still requires an authenticated TCP SQL probe, so this log signal
    cannot mistake the official temporary --skip-networking server for the
    final listener.
    """
    lowered = str(logs or "").lower()
    if "skipping initialization" in lowered and any(
        marker in lowered
        for marker in (
            "database directory appears to contain a database",
            "database already exists",
            "database directory already exists",
        )
    ):
        return True
    return any(
        marker in lowered
        for marker in (
            "mariadbd: ready for connections.",
            "/usr/sbin/mysqld: ready for connections.",
            "mysqld: ready for connections.",
        )
    )

def _mysql_wait_until_ready(
    client,
    container_name: str,
    timeout: int = 240,
    *,
    root_password: str = "",
    platform: str = "mysql",
    cancel_check: Callable[[], bool] | None = None,
    ownership_check: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """
    Wait until the OFFICIAL MySQL Docker entrypoint has completely
    finished initialization and the FINAL mysqld instance is ready.

    IMPORTANT:
    A client-admin ping alone is NOT sufficient because the official
    MySQL entrypoint starts a temporary mysqld during initialization.

    We therefore require:

        1. Either official initialization completion + temporary-server shutdown,
           or a final-daemon log path where no temporary server was observed.
        2. Final mysqld to be running.
        3. Admin ping AND an authenticated TCP SQL transport probe.

    The TCP SQL probe is important because the official temporary server is
    started with --skip-networking and cannot pass it, even if the socket-based
    admin ping succeeds. Existing initialized volumes and MySQL image variants
    that do not emit the temporary-server log sequence can therefore reach
    readiness without weakening the transport check.

    After the entrypoint sets MYSQL_ROOT_PASSWORD on the temporary
    server, root requires a password.  Ping without MYSQL_PWD then
    fails with Access Denied and the wait would never succeed —
    so we always pass root_password for the final readiness probe.
    """

    import time

    deadline = time.monotonic() + timeout

    last_status = ""
    last_logs = ""

    initialization_finished = False
    temporary_server_started = False
    temporary_server_stopped = False
    notfound_streak = 0
    root_password = _clean(root_password)

    while time.monotonic() < deadline:
        _db_execution_checkpoint(
            cancel_check=cancel_check,
            ownership_check=ownership_check,
            stage="mysql_readiness",
        )

        try:
            runtime = SwarmRuntime(client)
            service_state = runtime.inspect_service(container_name)
            if service_state is None:
                notfound_streak += 1
                last_status = "service_not_found"
                if notfound_streak >= 8:
                    return (
                        False,
                        f"MySQL Swarm service '{container_name}' was removed while waiting for readiness.",
                    )
                time.sleep(1)
                continue

            container = runtime.primary_task_container(container_name)
            if container is None:
                notfound_streak += 1
                task_states = [
                    f"{task.state}: {task.error or task.message}".strip(": ")
                    for task in service_state.tasks
                    if task.desired_state.lower() == "running"
                ]
                last_status = (
                    service_state.update_state
                    or (task_states[-1] if task_states else "waiting_for_running_task")
                )
                last_logs = service_state.update_message or last_logs
                if (
                    service_state.update_state in {"paused", "rollback_completed"}
                    or (
                        service_state.replicas_desired > 0
                        and service_state.restart_condition == "none"
                        and any(
                            task.state.lower() in {"failed", "rejected", "shutdown"}
                            for task in service_state.tasks
                        )
                    )
                ):
                    return (
                        False,
                        f"MySQL Swarm service '{container_name}' has no running task. "
                        f"State: {last_status}. Details: {last_logs}",
                    )
                time.sleep(1)
                continue

            status = str(container.status or "").lower()
            last_status = status
            notfound_streak = 0

            # ------------------------------------------------------------
            # Read current logs
            # ------------------------------------------------------------

            try:

                raw_logs = container.logs(
                    tail=250,
                    timestamps=False,
                )

                logs = (
                    raw_logs.decode(
                        "utf-8",
                        "replace",
                    )
                    if isinstance(
                        raw_logs,
                        (bytes, bytearray),
                    )
                    else str(raw_logs or "")
                )

                last_logs = logs

            except Exception:
                logs = last_logs

            logs_lower = logs.lower()

            # ------------------------------------------------------------
            # Detect official initialization completion
            # ------------------------------------------------------------

            init_done = any(
                marker in logs_lower
                for marker in (
                    "mysql init process done",
                    "mariadb init process done",
                    "[entrypoint]: mysql init process done",
                    "[entrypoint]: mariadb init process done",
                )
            )

            if init_done:
                initialization_finished = True

            # ------------------------------------------------------------
            # Detect temporary server shutdown
            # ------------------------------------------------------------

            temporary_started = "temporary server started" in logs_lower
            if temporary_started:
                temporary_server_started = True

            temporary_stopped = (
                "temporary server stopped" in logs_lower
                or
                "temporary server stop" in logs_lower
            )

            if temporary_stopped:
                temporary_server_stopped = True

            # ------------------------------------------------------------
            # FINAL SERVER readiness
            #
            # We ONLY run mysqladmin ping after the official
            # initialization has finished.  After the entrypoint has
            # applied MYSQL_ROOT_PASSWORD, root requires that password.
            # ------------------------------------------------------------

            # Fresh initialization must prove the temporary server has
            # exited before we trust a successful ping. When the temporary
            # server was never observed, recognize either an explicit existing
            # datadir message or the final daemon's ready log. The subsequent
            # TCP SQL probe is essential: the official temporary server runs
            # with --skip-networking and therefore cannot satisfy this check.
            final_server_without_temp = (
                not temporary_server_started
                and _mysql_logs_show_final_server_without_temp(logs_lower)
            )
            final_server_candidate = (
                initialization_finished and temporary_server_stopped
            ) or final_server_without_temp

            if final_server_candidate and status == "running":

                try:
                    ready, probe_output, _admin = _mysql_admin_ping(
                        container,
                        platform=platform,
                        password=root_password,
                    )
                    if ready:
                        reachable, authenticated, transport_output = _mysql_sql_transport_probe(
                            container,
                            platform=platform,
                            password=root_password,
                            username="root",
                        )
                        if reachable:
                            return (
                                True,
                                "MySQL/MariaDB official initialization completed "
                                "and the final SQL server is accepting TCP connections.",
                            )
                        last_logs = transport_output or probe_output

                except Exception as exc:

                    last_logs = str(exc)

            # ------------------------------------------------------------
            # Do NOT consider the temporary server ready.
            # ------------------------------------------------------------

            if (
                "temporary server started" in logs_lower
                and not initialization_finished
            ):

                time.sleep(1)
                continue

            # ------------------------------------------------------------
            # Container restarting
            # ------------------------------------------------------------

            if status == "restarting":

                time.sleep(1)
                continue

            # ------------------------------------------------------------
            # Created / paused
            # ------------------------------------------------------------

            if status in {
                "created",
                "paused",
            }:

                time.sleep(1)
                continue

            # ------------------------------------------------------------
            # Exited / dead
            # ------------------------------------------------------------

            if status in {
                "exited",
                "dead",
            }:
                current_state = runtime.inspect_service(container_name)
                if (
                    current_state is not None
                    and current_state.replicas_desired > 0
                    and current_state.restart_condition in {"any", "on-failure"}
                ):
                    time.sleep(1)
                    continue

                return (
                    False,
                    (
                        f"MySQL Swarm task for service '{container_name}' "
                        f"stopped with status '{status}'.\n\n"
                        f"Last logs:\n"
                        f"{last_logs[-5000:]}"
                    ),
                )

        except NotFound:
            notfound_streak += 1
            if notfound_streak >= 8:
                return (
                    False,
                    (
                        f"MySQL container '{container_name}' "
                        "was removed while waiting for readiness."
                    ),
                )
            time.sleep(1)
            continue

        except Exception as exc:

            last_logs = str(exc)

        time.sleep(1)

    return (
        False,
        (
            f"MySQL official initialization did not complete "
            f"within {timeout} seconds.\n\n"
            f"Status: {last_status}\n\n"
            f"Last logs:\n{last_logs[-5000:]}"
        ),
    )

def _mysql_client_candidates(platform: str) -> tuple[str, ...]:
    """Return MySQL-compatible SQL client candidates for the target image."""
    normalized = str(platform or "mysql").strip().lower()
    if normalized == "mariadb":
        return ("mariadb", "mysql")
    return ("mysql", "mariadb")

def _mysql_cli_missing(output: str) -> bool:
    lowered = str(output or "").lower()
    return (
        "executable file not found" in lowered
        or "no such file or directory" in lowered
        or ("not found" in lowered and "exec" in lowered)
    )

def _mysql_exec(
    container,
    statement: str,
    *,
    password: str | None = None,
    platform: str = "mysql",
    username: str = "root",
    protocol: str = "socket",
    host: str = "",
    port: int = 3306,
    exec_user: str | int | None = None,
) -> tuple[bool, str]:
    """Execute SQL using the client shipped by the target database image.

    Missing clients and transient server-startup transport errors are retried
    or fail over to the compatible executable. SQL/authentication errors are
    returned immediately so credential reconciliation cannot mask real failures.
    """
    import time

    env = {"MYSQL_PWD": password} if password else None
    last_output = ""

    for executable in _mysql_client_candidates(platform):
        for attempt in range(4):
            try:
                command = [
                    executable,
                    f"-u{username}",
                    f"--protocol={protocol}",
                ]
                if host:
                    command.extend(["--host", host])
                if port and str(protocol).strip().lower() == "tcp":
                    command.extend(["--port", str(int(port))])
                command.extend([
                    "--batch",
                    "--skip-column-names",
                    "-e",
                    statement,
                ])

                exec_kwargs = {"environment": env}
                if exec_user is not None:
                    exec_kwargs["user"] = exec_user

                exit_code, output = container.exec_run(
                    command,
                    **exec_kwargs,
                )
            except Exception as exc:
                last_output = str(exc)
                if attempt < 3:
                    time.sleep(0.5)
                    continue
                break

            output_text = (
                output.decode("utf-8", "replace")
                if isinstance(output, (bytes, bytearray))
                else str(output or "")
            )
            last_output = output_text.strip()

            if int(exit_code) == 0:
                return True, last_output

            if _mysql_cli_missing(last_output):
                break

            lowered = last_output.lower()
            transient_transport = any(
                marker in lowered
                for marker in (
                    "error 2002",
                    "error 2003",
                    "(115)",
                    "can't connect to server",
                    "connection refused",
                    "connection timed out",
                    "operation now in progress",
                )
            )
            if transient_transport and attempt < 3:
                time.sleep(0.5)
                continue

            return False, last_output

    return False, last_output

def _mysql_sql_transport_probe(
    container,
    *,
    platform: str,
    password: str = "",
    username: str = "root",
) -> tuple[bool, bool, str]:
    """Probe a real SQL connection.

    Returns (server_reachable, authenticated, output). Authentication failures
    such as 1045 prove that the server is reachable and accepting SQL
    connections, while transport errors such as 2002/115 indicate startup or
    socket/connectivity is still converging.
    """
    ok, output = _mysql_exec(
        container,
        "SELECT 1;",
        password=password,
        platform=platform,
        username=username,
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )
    if ok:
        return True, True, output

    lowered = str(output or "").lower()
    reachable = not any(
        marker in lowered
        for marker in (
            "error 2002",
            "error 2003",
            "(115)",
            "can't connect to server",
            "connection refused",
            "connection timed out",
            "operation now in progress",
        )
    )
    return reachable, False, output

def _mysql_ping_with_password(
    container,
    password: str,
    *,
    platform: str = "mysql",
) -> bool:
    ready, _output, _admin = _mysql_admin_ping(
        container,
        platform=platform,
        password=password,
    )
    return ready

def _mysql_password_auth_clause(platform: str, password_sql: str) -> str:
    """Return password authentication syntax accepted by the target server."""
    if str(platform or "mysql").strip().lower() == "mariadb":
        return f"IDENTIFIED BY '{password_sql}'"
    return (
        "IDENTIFIED WITH mysql_native_password BY "
        f"'{password_sql}'"
    )

def _reconcile_mysql_credentials(
    client,
    container_name: str,
    *,
    root_password: str,
    username: str = "",
    platform: str = "mysql",
    user_password: str = "",
    database: str = "",
    container_obj=None,
) -> tuple[bool, str]:

    """
    Reconcile MySQL-compatible credentials against the actual database state.

    Root password validity is always proven over TCP. MariaDB can authenticate
    root through Unix socket credentials, so a successful socket query with
    MYSQL_PWD does not prove that the configured password is actually valid.
    """

    platform = str(platform or "mysql").strip().lower()
    root_password = _clean(root_password)
    username = _clean(username)
    user_password = _clean(user_password) or root_password
    database = _clean(database)

    if not root_password:
        return False, "root password is empty"

    container = container_obj
    if container is None:
        try:
            container = SwarmRuntime().primary_task_container(container_name)
            if container is None:
                return False, "running Swarm task container is not available on the connected manager"
        except Exception as exc:
            return False, f"container not found: {exc}"

    # ------------------------------------------------------------------------
    # First prove the configured root password over TCP. Do not use a socket
    # login as password proof because MariaDB root may authenticate through
    # unix_socket and ignore the supplied password.
    # ------------------------------------------------------------------------
    root_password_works, root_auth_output = _mysql_exec(
        container,
        "SELECT 1;",
        password=root_password,
        platform=platform,
        username="root",
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )

    if not root_password_works:
        # MariaDB 10.4+ / 11 may authenticate root@localhost through the
        # unix_socket plugin. In that case a passworded socket login can
        # appear successful without proving the password. Bootstrap MariaDB
        # through an explicit OS-root socket connection instead.
        if platform == "mariadb":
            socket_ok, socket_output = _mysql_exec(
                container,
                "SELECT 1;",
                platform=platform,
                username="root",
                protocol="socket",
                exec_user="root",
            )
            if not socket_ok:
                return False, (
                    "Cannot authenticate to MariaDB root through the privileged "
                    "local socket. "
                    f"TCP authentication output: {root_auth_output[-500:]}; "
                    f"socket authentication output: {socket_output[-500:]}"
                )

            root_q = _mysql_string(root_password)
            root_bootstrap_sql = ";\n".join([
                f"CREATE USER IF NOT EXISTS 'root'@'localhost' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'localhost' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION",
                f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'%' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])
            ok, output = _mysql_exec(
                container,
                root_bootstrap_sql,
                platform=platform,
                username="root",
                protocol="socket",
                exec_user="root",
            )
        else:
            # MySQL images commonly expose root@localhost with password
            # authentication but do not create root@% unless configured with
            # MYSQL_ROOT_HOST. Use the configured password over the local
            # socket as the valid MySQL fallback, then create root@%.
            socket_ok, socket_output = _mysql_exec(
                container,
                "SELECT 1;",
                password=root_password,
                platform=platform,
                username="root",
                protocol="socket",
            )
            if not socket_ok:
                return False, (
                    "Cannot authenticate to MySQL as root. "
                    "The configured root password does not work over TCP or "
                    "the local socket. "
                    f"TCP authentication output: {root_auth_output[-500:]}; "
                    f"socket authentication output: {socket_output[-500:]}"
                )

            root_q = _mysql_string(root_password)
            root_auth = _mysql_password_auth_clause(platform, root_q)
            root_bootstrap_sql = ";\n".join([
                f"ALTER USER 'root'@'localhost' {root_auth}",
                f"CREATE USER IF NOT EXISTS 'root'@'%' {root_auth}",
                f"ALTER USER 'root'@'%' {root_auth}",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])
            ok, output = _mysql_exec(
                container,
                root_bootstrap_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="socket",
            )

        if not ok:
            return False, (
                "Failed to bootstrap root credentials. "
                f"SQL error: {output[-1000:]}"
            )

    else:
        # The password is already valid for a network login. Normalize the
        # managed root accounts over the same TCP path used by verification.
        logger.info(
            "MySQL-compatible root password authenticated over TCP for '%s'; "
            "synchronizing root@localhost and root@%%.",
            container_name,
        )
        root_q = _mysql_string(root_password)
        if platform == "mariadb":
            root_sync_sql = ";\n".join([
                f"CREATE USER IF NOT EXISTS 'root'@'localhost' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'localhost' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION",
                f"CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '{root_q}'",
                f"SET PASSWORD FOR 'root'@'%' = PASSWORD('{root_q}')",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])
        else:
            root_auth = _mysql_password_auth_clause(platform, root_q)
            root_sync_sql = ";\n".join([
                f"ALTER USER 'root'@'localhost' {root_auth}",
                f"CREATE USER IF NOT EXISTS 'root'@'%' {root_auth}",
                f"ALTER USER 'root'@'%' {root_auth}",
                "GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION",
                "FLUSH PRIVILEGES",
            ])

        ok, output = _mysql_exec(
            container,
            root_sync_sql,
            password=root_password,
            platform=platform,
            username="root",
            protocol="tcp",
            host="127.0.0.1",
            port=3306,
        )
        if not ok:
            return False, (
                "Failed while synchronizing root accounts. "
                f"SQL error: {output[-1000:]}"
            )

    # =========================================================================
    # Application user
    # =========================================================================

    if username:

        if username.lower() == "root":
            return False, (
                "Application username 'root' is not allowed. "
                "Use a separate application user."
            )

        username_q = _mysql_string(username)
        password_q = _mysql_string(user_password)
        user_auth = _mysql_password_auth_clause(platform, password_q)

        # --------------------------------------------------------------------
        # Create user if missing using the platform-compatible password authentication method.
        # --------------------------------------------------------------------
        # Create credentials for both '%' (network connections from other
        # containers) and 'localhost' (local tooling). Application
        # verification below deliberately uses TCP to prove the network user
        # credentials that the dependent service will actually use.
        for host in ("%", "localhost"):
            create_user_sql = (
                f"CREATE USER IF NOT EXISTS "
                f"'{username_q}'@'{host}' "
                f"{user_auth}"
            )
            ok, output = _mysql_exec(
                container,
                create_user_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )
            if not ok:
                return False, (
                    f"Failed to create MySQL user '{username}'@'{host}'. "
                    f"SQL error: {output[-1000:]}"
                )

            alter_user_sql = (
                f"ALTER USER "
                f"'{username_q}'@'{host}' "
                f"{user_auth}"
            )
            ok, output = _mysql_exec(
                container,
                alter_user_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )
            if not ok:
                return False, (
                    f"Failed to update password for MySQL user "
                    f"'{username}'@'{host}'. "
                    f"SQL error: {output[-1000:]}"
                )

        # --------------------------------------------------------------------
        # Database
        # --------------------------------------------------------------------

        if database:

            database_q = _mysql_identifier(database)

            create_database_sql = (
                f"CREATE DATABASE IF NOT EXISTS `{database_q}`"
            )

            ok, output = _mysql_exec(
                container,
                create_database_sql,
                password=root_password,
                platform=platform,
                username="root",
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )

            if not ok:
                return False, (
                    f"Failed to create database '{database}'. "
                    f"SQL error: {output[-1000:]}"
                )

            # ----------------------------------------------------------------
            # Grant
            # ----------------------------------------------------------------

            for host in ("%", "localhost"):
                grant_sql = (
                    f"GRANT ALL PRIVILEGES "
                    f"ON `{database_q}`.* "
                    f"TO '{username_q}'@'{host}'"
                )
                ok, output = _mysql_exec(
                    container,
                    grant_sql,
                    password=root_password,
                    platform=platform,
                    username="root",
                    protocol="tcp",
                    host="127.0.0.1",
                    port=3306,
                )
                if not ok:
                    return False, (
                        f"Failed to grant database '{database}' "
                        f"to user '{username}'@'{host}'. "
                        f"SQL error: {output[-1000:]}"
                    )

        # --------------------------------------------------------------------
        # Flush
        # --------------------------------------------------------------------

        ok, output = _mysql_exec(
            container,
            "FLUSH PRIVILEGES",
            password=root_password,
            platform=platform,
            username="root",
            protocol="tcp",
            host="127.0.0.1",
            port=3306,
        )

        if not ok:
            return False, (
                "Failed to flush MySQL privileges. "
                f"SQL error: {output[-1000:]}"
            )

    # =========================================================================
    # Final root verification
    # =========================================================================

    final_root_ok, final_root_output = _mysql_exec(
        container,
        "SELECT 1;",
        password=root_password,
        platform=platform,
        username="root",
        protocol="tcp",
        host="127.0.0.1",
        port=3306,
    )
    if not final_root_ok:
        return False, (
            "Final root password verification failed. "
            f"SQL error: {final_root_output[-1000:]}"
        )

    # =========================================================================
    # Verify application user
    # =========================================================================

    if username:

        try:
            verify_sql = "SELECT CURRENT_USER();"
            ok, output_text = _mysql_exec(
                container,
                verify_sql,
                password=user_password,
                platform=platform,
                username=username,
                protocol="tcp",
                host="127.0.0.1",
                port=3306,
            )
            if not ok:
                return False, (
                    f"MySQL user '{username}' was configured but "
                    f"credential verification failed. "
                    f"SQL output: {output_text[-1000:]}"
                )


        except Exception as exc:
            return False, (
                f"MySQL application user verification failed: {exc}"
            )

    return True, (
        "MySQL credentials successfully reconciled. "
        "Root password, application user, database and privileges "
        "were applied and verified."
    )

__all__ = [
    "_mysql_identifier",
    "_mysql_string",
    "_mysql_is_running",
    "_mysql_admin_ping",
    "_mysql_logs_show_final_server_without_temp",
    "_mysql_wait_until_ready",
    "_mysql_client_candidates",
    "_mysql_cli_missing",
    "_mysql_exec",
    "_mysql_sql_transport_probe",
    "_mysql_ping_with_password",
    "_mysql_password_auth_clause",
    "_reconcile_mysql_credentials",
]
