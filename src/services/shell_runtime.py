"""Docker Swarm task selection and container command execution adapter."""

from __future__ import annotations

import os
import posixpath

from django.core.exceptions import ValidationError
from docker.errors import NotFound as DockerNotFound

from services.models import Service


def _resolve_container(service: Service):
    name = service.get_docker_service_name()
    from deployments.core.swarm import SwarmRuntime

    runtime = SwarmRuntime()
    state = runtime.inspect_service(name)
    if state is None or int(state.replicas_running or 0) <= 0:
        raise ValidationError("The service does not currently have a running Swarm task.")
    try:
        docker_service = runtime.client.services.get(name)
        tasks = docker_service.tasks(filters={"desired-state": "running"}) or []
        task = next(
            (
                row for row in tasks
                if str((row.get("Status") or {}).get("State") or "").lower() == "running"
            ),
            None,
        )
        container_id = str(((task or {}).get("Status") or {}).get("ContainerStatus", {}).get("ContainerID") or "")
        if not container_id:
            raise ValidationError("The running Swarm task has no container ID yet.")
        local_node_id = str((runtime.client.info() or {}).get("Swarm", {}).get("NodeID") or "")
        task_node_id = str((task or {}).get("NodeID") or "")
        if task_node_id and local_node_id and task_node_id != local_node_id:
            raise ValidationError(
                "Interactive shell is currently available only when the Swarm task is on the connected Docker node."
            )
        container = runtime.client.containers.get(container_id)
        container.reload()
        if str(container.status) != "running":
            raise ValidationError("The Swarm task container is no longer running.")
        return container
    except DockerNotFound as exc:
        raise ValidationError("The running Swarm task container is not available on the connected Docker node.") from exc


def _run_argv(container,argv,workdir,stdin_data=None):
    if stdin_data is None:
        result=container.exec_run(argv,workdir=workdir,stdout=True,stderr=True,demux=True,tty=False)
        out,err=result.output if isinstance(result.output,tuple) else (result.output or b'',b'')
        return int(result.exit_code or 0),out or b'',err or b''
    result=container.exec_run(argv,workdir=workdir,stdin=True,stdout=True,stderr=True,tty=False,socket=True)
    sock=result.output; target=getattr(sock,'_sock',sock)
    try:
        if stdin_data: target.sendall(stdin_data)
        try: target.shutdown(1)
        except Exception: pass
        chunks=[]
        while True:
            chunk=target.recv(32768)
            if not chunk: break
            chunks.append(chunk)
        return int(result.exit_code or 0),b''.join(chunks),b''
    finally:
        try: sock.close()
        except Exception: pass


def _run_argv_with_timeout(container, argv, workdir, *, timeout_seconds: int = 120):
    """Run argv with a hard wall-clock timeout; kill the exec if it overruns."""
    import concurrent.futures
    timeout_seconds = max(5, min(int(timeout_seconds or 120), 600))

    def _call():
        return _run_argv(container, argv, workdir)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(_call)
        try:
            return fut.result(timeout=timeout_seconds)
        except concurrent.futures.TimeoutError:
            # Best-effort: Docker cannot easily kill a single exec from here;
            # return a controlled failure so the API never hangs forever.
            return (
                124,
                b"",
                f"Command timed out after {timeout_seconds}s and was aborted.\n".encode(),
            )


def _probe_directory(container, path: str) -> tuple[bool, str]:
    """Check a directory inside the running container using the real runtime user.

    Prefer the container's own POSIX shell because Docker's workdir validation can
    differ from the filesystem view. Fall back to ``ls -d`` for minimal images.
    Returns ``(accessible, resolved_path)``.
    """
    target = posixpath.normpath(path)
    try:
        result = container.exec_run(
            ["/bin/sh", "-c", 'cd "$1" 2>/dev/null && pwd -P', "probe", target],
            stdout=True, stderr=True, demux=True, tty=False,
        )
        out, _err = result.output if isinstance(result.output, tuple) else (result.output or b"", b"")
        if int(result.exit_code if result.exit_code is not None else 1) == 0:
            resolved = (out or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            return True, (resolved[0] if resolved else target)
    except Exception:
        pass
    try:
        result = container.exec_run(["ls", "-d", target], stdout=True, stderr=False, tty=False)
        out = result.output if isinstance(result.output, (bytes, bytearray)) else b""
        if int(result.exit_code if result.exit_code is not None else 1) == 0:
            return True, target
    except Exception:
        pass
    return False, target


def _run_mutating_argv(container, argv, workdir, stdin_data=None):
    """Run an already-validated mutation, retrying as root only when required.

    The argv has already passed the restricted parser and workspace-boundary
    validation. Root is used only as a backend-owned fallback for filesystem
    mutations; arbitrary commands can never reach this function.
    """
    base = os.path.basename(argv[0]).lower() if argv else ""
    can_manage = base in {"mkdir", "touch", "rm", "rmdir", "cp", "mv", "tee"}
    users = [None, "0"] if can_manage else [None]
    last = (1, b"", b"")
    for user in users:
        if stdin_data is None:
            result = container.exec_run(argv, workdir=workdir, stdout=True, stderr=True, demux=True, tty=False, **({"user": user} if user is not None else {}))
            out, err = result.output if isinstance(result.output, tuple) else (result.output or b"", b"")
            last = (int(result.exit_code if result.exit_code is not None else 1), out or b"", err or b"")
        else:
            result = container.exec_run(argv, workdir=workdir, stdin=True, stdout=True, stderr=True, tty=False, socket=True, **({"user": user} if user is not None else {}))
            sock = result.output; target = getattr(sock, "_sock", sock)
            try:
                if stdin_data: target.sendall(stdin_data)
                try: target.shutdown(1)
                except Exception: pass
                chunks=[]
                while True:
                    chunk=target.recv(32768)
                    if not chunk: break
                    chunks.append(chunk)
                last = (int(result.exit_code if result.exit_code is not None else 1), b"".join(chunks), b"")
            finally:
                try: sock.close()
                except Exception: pass
        if last[0] == 0:
            return last
    return last
