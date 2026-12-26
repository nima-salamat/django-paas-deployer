"""Swarm image publication, validation, and local-volume placement."""
from __future__ import annotations

import logging
import os
import shlex
from typing import Any, Callable, Mapping

import docker
from django.conf import settings

from deployments.common.docker_identity import canonical_remote_image_ref
from deployments.common.exceptions import DeploymentError, FailureCertainty
from deployments.runtime.execution_contract import RuntimeExecutionContract

logger = logging.getLogger(__name__)


def _registry() -> str:
    return str(
        getattr(settings, "SWARM_IMAGE_REGISTRY", "")
        or os.environ.get("SWARM_IMAGE_REGISTRY", "")
    ).strip().rstrip("/")

def _namespace() -> str:
    value = str(
        getattr(settings, "SWARM_IMAGE_NAMESPACE", "")
        or os.environ.get("SWARM_IMAGE_NAMESPACE", "passdeployer")
    ).strip().strip("/")
    return value or "passdeployer"

def _service_image_name(service_name: str, tag: str) -> str:
    return canonical_remote_image_ref(
        service_name,
        tag,
        registry=_registry(),
        namespace=_namespace(),
    )



class SwarmImageOperations:
    """Own image preparation and artifact checks before service mutation."""


    def __init__(
        self,
        client,
        *,
        local_manager_node_id: Callable[[], str | None] | None = None,
    ):
        self.client = client
        self._local_manager_node_id_callback = local_manager_node_id


    def _local_manager_node_id(self) -> str | None:
        try:
            info = self.client.info()
            node_id = str((info.get("Swarm") or {}).get("NodeID") or "")
            if node_id:
                return node_id
            local_name = str(info.get("Name") or "")
            for node in self.client.nodes.list():
                attrs = node.attrs or {}
                if str((attrs.get("Description") or {}).get("Hostname") or "") == local_name:
                    return str(node.id)
        except Exception:
            pass
        return None

    def prepare_image(self, local_image_ref: str, service_name: str, tag: str) -> str:
        nodes = self.client.nodes.list()
        if len(nodes) <= 1:
            return local_image_ref
        registry = _registry()
        if not registry:
            raise DeploymentError(
                "A multi-node Swarm requires SWARM_IMAGE_REGISTRY.",
                stage="image_publish",
                code="SWARM_REGISTRY_REQUIRED",
                user_message=(
                    "Configure SWARM_IMAGE_REGISTRY before deploying to a multi-node Swarm."
                ),
            )
        remote_ref = _service_image_name(service_name, tag)
        repository, remote_tag = remote_ref.rsplit(":", 1)
        try:
            username = str(os.environ.get("SWARM_IMAGE_REGISTRY_USERNAME") or "").strip()
            password = os.environ.get("SWARM_IMAGE_REGISTRY_PASSWORD")
            if username and password:
                self.client.login(
                    username=username,
                    password=password,
                    registry=registry,
                )
            image = self.client.images.get(local_image_ref)
            image.tag(repository, tag=remote_tag)
            response = self.client.images.push(
                repository, tag=remote_tag, decode=True
            )
            if isinstance(response, (str, bytes, bytearray)):
                text = response.decode() if isinstance(response, (bytes, bytearray)) else response
                if "error" in text.lower():
                    raise DeploymentError(
                        text,
                        stage="image_publish",
                        code="SWARM_IMAGE_PUSH_FAILED",
                    )
            for row in response or ():
                if isinstance(row, dict) and row.get("error"):
                    raise DeploymentError(
                        str(row["error"]),
                        stage="image_publish",
                        code="SWARM_IMAGE_PUSH_FAILED",
                    )
            return remote_ref
        except DeploymentError:
            raise
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to publish image {remote_ref}: {exc}",
                stage="image_publish",
                code="SWARM_IMAGE_PUSH_FAILED",
                recoverable=True,
            ) from exc

    def _validate_image_artifact(
        self,
        image_ref: str,
        *,
        contract: RuntimeExecutionContract,
        provenance: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate image metadata and required executable files before Swarm mutation."""
        provenance = dict(provenance or {})
        try:
            image = self.client.images.get(image_ref)
            attrs = getattr(image, "attrs", {}) or {}
        except docker.errors.DockerException as exc:
            raise DeploymentError(
                f"Unable to inspect runtime artifact {image_ref!r} before Swarm startup.",
                stage="image_validation",
                code="RUNTIME_ARTIFACT_INSPECTION_FAILED",
                recoverable=True,
                details={
                    **provenance,
                    "image_ref": image_ref,
                    "error": str(exc),
                    "error_type": type(exc).__name__,
                },
            ) from exc

        image_config = dict(attrs.get("Config") or {})
        observed_entrypoint = tuple(str(item) for item in (image_config.get("Entrypoint") or ()))
        observed_cmd = tuple(str(item) for item in (image_config.get("Cmd") or ()))
        required_executables = list(dict.fromkeys(
            [
                *contract.required_executables,
                (
                    str(contract.args[0])
                    if contract.entrypoint_source == "IMAGE"
                    and contract.args
                    and str(contract.args[0]).startswith("/")
                    else ""
                ),
            ]
        ))
        required_executables = [value for value in required_executables if value]
        image_entrypoint_executable = (
            str(contract.image_entrypoint[0]).strip()
            if contract.entrypoint_source == "IMAGE" and contract.image_entrypoint
            else ""
        )
        diagnostics = {
            **provenance,
            "image_ref": image_ref,
            "image_digest": (
                next(
                    (
                        str(value)
                        for value in (getattr(image, "attrs", {}) or {}).get("RepoDigests") or ()
                        if str(value).strip()
                    ),
                    str(getattr(image, "id", "") or ""),
                )
            ),
            "image_entrypoint": list(observed_entrypoint),
            "image_cmd": list(observed_cmd),
            "os": str(attrs.get("Os") or ""),
            "architecture": str(attrs.get("Architecture") or ""),
            "expected_entrypoint": list(contract.image_entrypoint),
            "expected_cmd": list(contract.image_cmd),
            "required_executables": required_executables,
            "image_entrypoint_executable": image_entrypoint_executable,
            "contract_hash": contract.contract_hash(),
        }
        if contract.entrypoint_source == "IMAGE" and contract.image_entrypoint:
            if observed_entrypoint != contract.image_entrypoint:
                raise DeploymentError(
                    "The built runtime artifact does not preserve its image-owned ENTRYPOINT.",
                    stage="image_validation",
                    code="RUNTIME_ARTIFACT_ENTRYPOINT_MISMATCH",
                    user_message="The application artifact has invalid executable metadata and was stopped before Swarm startup.",
                    certainty=FailureCertainty.OBSERVED,
                    details=diagnostics | {
                        "failure_reason": "image_entrypoint_mismatch",
                        "observed_entrypoint": list(observed_entrypoint),
                    },
                )
            if contract.catalog_managed and contract.image_cmd and observed_cmd != contract.image_cmd:
                raise DeploymentError(
                    "The built catalog artifact does not preserve its Dockerfile CMD.",
                    stage="image_validation",
                    code="RUNTIME_ARTIFACT_CMD_MISMATCH",
                    user_message="The application image does not contain the expected startup command and was stopped before Swarm startup.",
                    certainty=FailureCertainty.OBSERVED,
                    details=diagnostics | {
                        "failure_reason": "image_cmd_mismatch",
                        "observed_cmd": list(observed_cmd),
                    },
                )

        def _validate_runtime_executable(executable: str, *, role: str = "executable") -> None:
            container = None
            absolute = executable.startswith("/")
            probe_name = f"passdeployer-runtime-preflight-{os.getpid()}-{abs(hash((role, executable))) % 100000}"
            try:
                if absolute:
                    resolve_expr = f"target={shlex.quote(executable)}"
                else:
                    resolve_expr = (
                        f"target={shlex.quote(executable)}; "
                        'target=$(command -v "$target" 2>/dev/null || true); '
                        'if [ -z "$target" ]; then exit 44; fi'
                    )

                probe_script = (
                    f"{resolve_expr}; "
                    'if [ ! -f "$target" ]; then exit 41; fi; '
                    'if [ ! -x "$target" ]; then exit 42; fi; '
                    'shebang=$(head -n 1 "$target" 2>/dev/null || true); '
                    'case "$shebang" in '
                    "'#!'*) "
                    "interpreter=$(printf '%s\\n' \"$shebang\" | awk '{print $1}' | sed 's/^#!//'); "
                    'if [ "$interpreter" = "/usr/bin/env" ]; then '
                    "interpreter_name=$(printf '%s\\n' \"$shebang\" | awk '{print $2}'); "
                    '[ -n "$interpreter_name" ] && command -v "$interpreter_name" >/dev/null 2>&1 || exit 43; '
                    'elif [ -n "$interpreter" ]; then '
                    'case "$interpreter" in '
                    '/*) [ -x "$interpreter" ] || exit 43;; '
                    '*) command -v "$interpreter" >/dev/null 2>&1 || exit 43;; '
                    'esac; else exit 43; fi;; '
                    'esac'
                )

                probe = self.client.containers.create(
                    image_ref,
                    command=["-lc", probe_script],
                    entrypoint=["/bin/sh"],
                    name=probe_name,
                )
                container = probe
                container.start()
                result = container.wait(timeout=15)
                status_code = (
                    int(result.get("StatusCode", 1))
                    if isinstance(result, dict)
                    else int(result or 1)
                )
                if status_code == 41:
                    raise RuntimeError("runtime file missing")
                if status_code == 42:
                    raise RuntimeError("runtime executable is not executable")
                if status_code == 43:
                    raise RuntimeError("runtime executable interpreter is invalid or missing")
                if status_code == 44:
                    raise RuntimeError("runtime entrypoint is not resolvable in PATH")
                if status_code != 0:
                    raise RuntimeError(
                        f"runtime executable probe failed with status {status_code}"
                    )
                diagnostics.setdefault(
                    "validated_executables" if role == "executable" else "validated_entrypoints",
                    [],
                ).append(executable)
            except DeploymentError:
                raise
            except Exception as exc:
                message = str(exc).lower()
                from deployments.common.exceptions import FailureCertainty
                if "not resolvable in path" in message:
                    code = "RUNTIME_ARTIFACT_ENTRYPOINT_NOT_FOUND"
                    certainty = FailureCertainty.OBSERVED
                elif "file missing" in message:
                    code = "RUNTIME_ARTIFACT_FILE_MISSING"
                    certainty = FailureCertainty.OBSERVED
                elif "not executable" in message:
                    code = "RUNTIME_ARTIFACT_EXECUTION_PERMISSION_DENIED"
                    certainty = FailureCertainty.OBSERVED
                elif "interpreter is invalid or missing" in message:
                    code = "RUNTIME_ARTIFACT_INTERPRETER_INVALID"
                    certainty = FailureCertainty.OBSERVED
                else:
                    code = "RUNTIME_ARTIFACT_EXECUTION_INVALID"
                    certainty = FailureCertainty.UNKNOWN
                raise DeploymentError(
                    (
                        f"Required runtime {role} {executable!r} could not be "
                        "validated in the built artifact."
                    ),
                    stage="image_validation",
                    code=code,
                    user_message=(
                        "The application artifact is missing or has an invalid "
                        "runtime executable."
                    ),
                    certainty=certainty,
                    details={
                        **diagnostics,
                        "executable": executable,
                        "role": role,
                        "inspection_error": str(exc),
                    },
                ) from exc
            finally:
                if container is not None:
                    try:
                        container.remove(force=True)
                    except Exception:
                        pass

        for executable in required_executables:
            _validate_runtime_executable(executable)

        if (
            image_entrypoint_executable
            and image_entrypoint_executable not in required_executables
        ):
            _validate_runtime_executable(
                image_entrypoint_executable,
                role="image ENTRYPOINT",
            )

        logger.info(
            "runtime artifact preflight: image=%s digest=%s entrypoint=%r cmd=%r "
            "os=%s arch=%s required_executables=%r contract_hash=%s",
            image_ref,
            diagnostics["image_digest"],
            diagnostics["image_entrypoint"],
            diagnostics["image_cmd"],
            diagnostics["os"],
            diagnostics["architecture"],
            diagnostics["required_executables"],
            diagnostics["contract_hash"],
        )
        return diagnostics

    def _apply_local_volume_pin(self, config, constraints: list[str]) -> list[str]:
        if not config.volumes or not bool(
            getattr(settings, "SWARM_LOCAL_VOLUME_PIN", True)
        ):
            return constraints
        if len(self.client.nodes.list()) <= 1:
            return constraints

        node_id = (
            self._local_manager_node_id_callback()
            if self._local_manager_node_id_callback is not None
            else self._local_manager_node_id()
        )
        explicit_ids = [
            item for item in constraints if item.startswith("node.id ")
        ]
        local_managed = [
            volume for volume in (config.volumes or ())
            if str(getattr(volume, "mount_type", "volume") or "volume").lower() == "volume"
            and str(getattr(volume, "driver", "local") or "local").lower() == "local"
        ]
        if local_managed and len(self.client.nodes.list()) > 1 and not node_id:
            raise DeploymentError(
                "Cannot determine the Docker node that owns the local volume.",
                stage="swarm_validation",
                code="SWARM_LOCAL_VOLUME_NODE_UNKNOWN",
                user_message=(
                    "PassDeployer cannot safely place this service because the "
                    "node-local volume owner could not be determined."
                ),
                details={
                    "volume_scope": "local",
                    "requested_constraints": explicit_ids,
                },
            )
        if local_managed and explicit_ids:
            expected = f"node.id == {node_id}" if node_id else ""
            if expected and any(item != expected for item in explicit_ids):
                raise DeploymentError(
                    "A local managed volume is provisioned on the Docker manager node, "
                    "but the deployment requests a different Swarm node.",
                    stage="swarm_validation",
                    code="SWARM_LOCAL_VOLUME_NODE_MISMATCH",
                    user_message=(
                        "This service uses node-local persistent storage. "
                        "Its Swarm placement must stay on the volume's node."
                    ),
                    details={
                        "volume_scope": "local",
                        "volume_node_id": node_id,
                        "requested_constraints": explicit_ids,
                    },
                )
        if node_id and not explicit_ids:
            constraints.append(f"node.id == {node_id}")
        return constraints
