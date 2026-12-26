"""Stable helper functions shared by deployment execution stages."""
from __future__ import annotations

import re

from deployments.common.docker_identity import canonical_image_tag
from deployments.common.exceptions import DeploymentValidationError
from deployments.core.types import EndpointSpec

def _merge_revision_runtime_environment(
    graph_environment: dict[str, str] | None,
    materialized_environment: dict[str, str] | None,
    secret_refs: list[dict] | None,
) -> dict[str, str]:
    """Restore versioned runtime secrets omitted by the non-secret graph snapshot.

    ServiceRuntimeGraph intentionally contains only non-secret environment
    values. The materialized revision config separately resolves the exact
    secret versions selected by this immutable revision. Merge only runtime
    secret references from that materialized config so no secret is required
    in the graph snapshot and build-only secrets never enter the container.
    """
    merged = {str(key): str(value) for key, value in (graph_environment or {}).items()}
    materialized = {
        str(key): str(value)
        for key, value in (materialized_environment or {}).items()
    }
    for ref in secret_refs or []:
        if not isinstance(ref, dict):
            continue
        path = str(ref.get("path") or "")
        scope = str(ref.get("scope") or "runtime").lower()
        if not path.startswith("env.") or scope not in {"runtime", "both"}:
            continue
        key = path[4:]
        if key in materialized:
            merged[key] = materialized[key]
    return merged

def _docker_tag_from_deploy(version) -> str:
    """Resolve the canonical Docker image tag for a Deploy.version value."""
    return canonical_image_tag(version)

def _native_swarm_image_tag(version, release_id) -> str:
    """Create an immutable runtime tag for one native Swarm artifact.

    Deploy.version remains a compatibility/display version such as ``1.00``.
    Native Swarm tasks must never reuse that mutable tag because Docker Swarm
    may keep resolving an older image digest associated with the same tag.
    """
    base = _docker_tag_from_deploy(version)
    release_token = str(getattr(release_id, "hex", release_id) or "").replace("-", "")
    release_token = re.sub(r"[^0-9A-Fa-f]", "", release_token)[:12].lower()
    if not release_token:
        raise DeploymentValidationError(
            "Native Swarm deployments require a release identity before image build.",
            stage="image_build",
            code="SWARM_RELEASE_ID_MISSING",
            user_message="The deployment could not create an immutable runtime image identity.",
        )
    return canonical_image_tag(f"{base}-r{release_token}")

def _enforce_catalog_dockerfile_entrypoint_contract(
    cfg: dict,
    runtime_options: dict,
    *,
    source_kind: str,
    dockerfile_text: str,
    entry_point,
):
    """Make catalog Dockerfile ENTRYPOINT ownership explicit before rendering."""
    if (
        str(source_kind or "").strip().lower() == "catalog"
        and re.search(
            r"^\s*ENTRYPOINT\s+",
            dockerfile_text,
            flags=re.MULTILINE | re.IGNORECASE,
        )
    ):
        runtime_options["catalog_managed"] = True
        runtime_options["image_entrypoint_owned"] = True
        cfg.pop("entry_point", None)
        runtime_options.pop("entry_point", None)
        runtime_options.pop("entrypoint", None)
        return None
    return entry_point

def _preserve_revision_build_files(
    build_options: dict[str, Any] | None,
    revision_snapshot: dict[str, Any] | None,
) -> dict[str, Any]:
    """Carry immutable catalog build files into the actual image-build options."""
    result = dict(build_options or {})
    snapshot = revision_snapshot if isinstance(revision_snapshot, dict) else {}
    source_kind = str(snapshot.get("source_kind") or "").strip().lower()
    if source_kind != "catalog":
        return result

    build = snapshot.get("build")
    if not isinstance(build, dict):
        return result
    files = build.get("files")
    if not isinstance(files, dict) or not files:
        return result

    result["revision_build_files"] = {
        str(name): str(value)
        for name, value in files.items()
        if str(name).strip()
    }
    return result

def _apply_explicit_docker_source_process_override(
    cfg: dict,
    runtime_options: dict,
    docker_runtime_source: dict,
) -> None:
    """Apply only explicit Docker-source process commands to the runtime graph.

    The immutable ServiceRevision remains authoritative when a Dockerfile does
    not declare a runtime command. A stale compatibility start_command must
    never be promoted into runtime_options["processes"].
    """
    source = dict(docker_runtime_source or {})
    source_entrypoint = source.get("entrypoint")
    source_command = source.get("command")
    if source_entrypoint and source_command:
        source_command = f"{source_entrypoint} {source_command}".strip()
    else:
        source_command = source_entrypoint or source_command
    if not source_command:
        return
    source_command = str(source_command)

    cfg["processes"] = [{
        "name": "web",
        "process_type": "web",
        "command": source_command,
        "entrypoint": None,
        "replicas": 1,
        "enabled": True,
        "environment": {},
    }]
    runtime_options["processes"] = list(cfg["processes"])

def _ensure_legacy_app_public_endpoint(
    endpoints,
    *,
    runtime_graph,
    plan_type: str,
    port: int | None,
):
    """Restore the historical public web route for APP revisions without endpoint rows.

    An empty endpoint snapshot means this revision predates declarative
    ServiceEndpoint publication. For APP plans with an enabled web process,
    preserve the platform's default public HTTP port. An explicit endpoint
    (including an internal-only endpoint) always remains authoritative.
    """
    resolved_endpoints = list(endpoints or ())
    if resolved_endpoints:
        return resolved_endpoints

    if str(plan_type or "").strip().upper() not in {"APP", "APPLICATION"}:
        return resolved_endpoints

    try:
        target_port = int(port or 0)
    except (TypeError, ValueError):
        target_port = 0
    if target_port < 1 or target_port > 65535:
        return resolved_endpoints

    processes = list(getattr(runtime_graph, "processes", ()) or ())
    # SwarmRuntime.apply_processes() creates a default enabled "web"
    # process when the revision has no process snapshot at all.
    has_enabled_web = not processes or any(
        str(getattr(process, "name", "") or "").strip().lower() == "web"
        and bool(getattr(process, "enabled", True))
        for process in processes
    )
    if not has_enabled_web:
        return resolved_endpoints

    return [
        EndpointSpec(
            name="http",
            target_port=target_port,
            published_port=None,
            protocol="http",
            exposure="public",
            hostname="",
            path="",
            tls=False,
            enabled=True,
            process="web",
            metadata={"compatibility": "legacy-app-default-http"},
        )
    ]

_docker_safe_tag = _docker_tag_from_deploy

__all__ = [
    "_merge_revision_runtime_environment",
    "_docker_tag_from_deploy",
    "_native_swarm_image_tag",
    "_enforce_catalog_dockerfile_entrypoint_contract",
    "_preserve_revision_build_files",
    "_apply_explicit_docker_source_process_override",
    "_ensure_legacy_app_public_endpoint",
    "_docker_safe_tag",
]
