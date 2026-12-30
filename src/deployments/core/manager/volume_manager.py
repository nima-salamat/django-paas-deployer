import logging
import os
import json
import uuid
import threading

import docker

from .client_manager import Client
from deployments.core.exceptions import VolumeError

logger = logging.getLogger(__name__)


# Docker driver capabilities are intentionally conservative.
#
# Volume.size_mb is logical allocation metadata. It is never converted
# into a Docker driver option merely because a driver name appears on an
# allow-list: accepting a size option does not prove that a backend
# physically enforces a persistent capacity. Trusted operator/catalog
# definitions may still provide explicitly validated driver_opts.


# Minimum free space (MB) that must remain on the Docker root filesystem
# after allocating a new volume. Prevents the host from filling up.
_MIN_FREE_AFTER_MB = 512

# Keep the latest probe failure per worker thread for structured deployment logs.
_SPACE_CHECK_DIAGNOSTICS = threading.local()


class Volume(Client):
    def __init__(
        self,
        name: str,
        size_mb: int = None,
        driver: str = "local",
        driver_opts: dict = None,
        require_managed: bool = False,
        service_id: str | None = None,
        volume_id: str | None = None,
        user_id: str | None = None,
        application_id: str | None = None,
        deployment_id: str | None = None,
        test_run_id: str | None = None,
        require_provenance: bool = False,
    ):
        super().__init__()
        self.name = name
        self.driver = (driver or "local").strip() or "local"
        self.size_mb = size_mb
        self.driver_opts = dict(driver_opts or {})
        self.require_managed = bool(require_managed)
        self.service_id = str(service_id or "").strip()
        self.volume_id = str(volume_id or "").strip()
        self.user_id = str(user_id or "").strip()
        self.application_id = str(application_id or "").strip()
        self.deployment_id = str(deployment_id or "").strip()
        self.test_run_id = str(test_run_id or "").strip()
        self.require_provenance = bool(require_provenance)

    def _validate_existing_identity(self, volume):
        has_identity = bool(self.volume_id or self.user_id)
        if not self.require_managed and not has_identity and not self.test_run_id and not self.require_provenance:
            return
        if self.require_managed and not (self.volume_id and self.user_id):
            raise VolumeError(
                f"Refusing to manage Docker volume '{self.name}' without registry volume and user IDs.",
                details={"volume": self.name},
            )
        if has_identity and not (self.volume_id and self.user_id):
            raise VolumeError(
                f"Refusing to manage Docker volume '{self.name}' with incomplete registry identity.",
                details={"volume": self.name},
            )
        labels = dict((getattr(volume, "attrs", {}) or {}).get("Labels") or {})
        if labels.get("managed-by") != "django-paas-deployer":
            raise VolumeError(
                f"Docker volume '{self.name}' exists but is not owned by PassDeployer.",
                details={"volume": self.name, "labels": labels},
            )

        expected_identity = {
            **({"passdeployer.volume": self.volume_id} if self.volume_id else {}),
            **({"passdeployer.user": self.user_id} if self.user_id else {}),
        }
        mismatched = {
            key: {"expected": value, "actual": labels.get(key)}
            for key, value in expected_identity.items()
            if labels.get(key) != value
        }
        missing_provenance = [
            key
            for key, value in (
                ("passdeployer.service", self.service_id),
                ("passdeployer.application", self.application_id),
            )
            if value and not labels.get(key)
        ]
        if self.test_run_id and labels.get("passdeployer.test_run") != self.test_run_id:
            mismatched["passdeployer.test_run"] = {
                "expected": self.test_run_id,
                "actual": labels.get("passdeployer.test_run"),
            }
        if mismatched or missing_provenance:
            raise VolumeError(
                f"Docker volume '{self.name}' is not proven to belong to this registry owner.",
                details={
                    "volume": self.name,
                    "mismatched_labels": mismatched,
                    "missing_provenance_labels": missing_provenance,
                },
            )
        if self.require_provenance and not any(
            labels.get(key)
            for key in ("passdeployer.service", "passdeployer.application")
        ):
            raise VolumeError(
                f"Docker volume '{self.name}' has no valid ownership provenance history.",
                details={
                    "volume": self.name,
                    "required_any_label": ["passdeployer.service", "passdeployer.application"],
                },
            )

    def _options(self) -> dict:
        """
        Build operator/catalog-controlled driver options for volumes.create().

        ``size_mb`` is application-level logical capacity metadata. It is never
        inferred into a driver option from a driver name. Explicit backend
        options remain trusted configuration and are not treated as proof of
        physical quota enforcement.
        """
        opts = dict(self.driver_opts)

        # Explicit driver options are trusted operator/catalog configuration
        # only. size_mb itself is never translated into a driver option.
        # Accepting an option does not prove physical enforcement.
        if any(k.lower() in ("size", "size_mb", "capacity") for k in opts):
            logger.debug(
                "Using explicit storage capacity option for volume '%s' "
                "(driver=%s); physical enforcement remains backend-specific.",
                self.name,
                self.driver,
            )
        return opts

    @staticmethod
    def check_host_space(required_mb: int | None = None) -> tuple[bool, int]:
        """
        Return (ok, free_mb) measured on the Docker daemon host.

        When ``required_mb`` is given we also require that after allocation
        at least ``_MIN_FREE_AFTER_MB`` remains. DockerRootDir and
        DOCKER_HOST_STORAGE_PATH are daemon paths, so the check runs inside a
        short-lived, read-only, network-isolated container created by that
        daemon. The client process filesystem is never used as a proxy.
        """
        root = "<unresolved>"
        image = "<unresolved>"
        probe = None
        _SPACE_CHECK_DIAGNOSTICS.last_error = None
        try:
            from django.conf import settings
            from .client_manager import Client as _C

            client = _C().client
            info = client.info()
            configured_root = os.environ.get("DOCKER_HOST_STORAGE_PATH", "").strip()
            root = configured_root or str(info.get("DockerRootDir") or "").strip()
            image = str(
                getattr(settings, "DOCKER_STORAGE_PROBE_IMAGE", "")
                or os.environ.get("DOCKER_STORAGE_PROBE_IMAGE", "python:3.11-slim")
            ).strip()
            if not root or not image:
                raise RuntimeError("Docker storage path or probe image is not configured.")

            # Match the operator's Docker Hub mirror for unqualified image
            # references. Database/app images already use DOCKER_MIRROR; the
            # storage helper must not bypass that network path.
            mirror = str(os.environ.get("DOCKER_MIRROR", "docker.io") or "docker.io").strip()
            mirror = mirror.removeprefix("https://").removeprefix("http://").rstrip("/")
            if mirror and mirror != "docker.io":
                image_without_digest = image.split("@", 1)[0]
                has_path = "/" in image_without_digest
                first_component = image_without_digest.split("/", 1)[0]
                if first_component in {"docker.io", "index.docker.io"}:
                    image_path = image.split("/", 1)[1] if "/" in image else ""
                    if image_path.startswith("library/"):
                        image_path = image_path[len("library/"):]
                    image = f"{mirror}/{image_path}"
                elif (
                    not has_path
                    or not ("." in first_component or ":" in first_component or first_component == "localhost")
                ):
                    image = f"{mirror}/{image}"

            # Docker's create-container API does not pull a missing image.
            # Provision the configured helper on this same daemon first.
            try:
                client.images.get(image)
            except docker.errors.ImageNotFound:
                logger.info("Pulling Docker storage preflight image '%s'.", image)
                client.images.pull(image)

            run_id = uuid.uuid4().hex
            probe = client.containers.create(
                image=image,
                command=["python", "-c", (
                    "import json,os; s=os.statvfs('/host-storage'); "
                    "print(json.dumps({'free_bytes':s.f_bavail*s.f_frsize}))"
                )],
                labels={
                    "managed-by": "django-paas-deployer",
                    "passdeployer.purpose": "docker-storage-preflight",
                    "passdeployer.test_run": f"storage-probe-{run_id}",
                },
                volumes={root: {"bind": "/host-storage", "mode": "ro"}},
                network_mode="none",
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                # DockerRootDir is commonly root-owned and not searchable by
                # an arbitrary non-root UID. Run only this fixed statvfs probe
                # as root inside the isolated container; it has no capabilities,
                # network, writable mounts or writable root filesystem.
                user="0:0",
                mem_limit="64m",
                pids_limit=16,
                nano_cpus=100_000_000,
            )
            probe.start()
            result = probe.wait(timeout=20)
            status_code = int(result.get("StatusCode", 1))
            output = probe.logs(stdout=True, stderr=True).decode("utf-8", errors="replace").strip()
            if status_code != 0:
                raise RuntimeError(f"Docker-host storage probe exited {status_code}: {output[:300]}")
            record = json.loads(output.splitlines()[-1])
            free_mb = int(record["free_bytes"]) // (1024 * 1024)
            if required_mb is None or required_mb <= 0:
                return free_mb >= _MIN_FREE_AFTER_MB, free_mb
            needed = int(required_mb) + _MIN_FREE_AFTER_MB
            return free_mb >= needed, free_mb
        except Exception as exc:
            diagnostic = {
                "exception_type": type(exc).__name__,
                "error": str(exc)[:1000],
                "docker_storage_path": root,
                "probe_image": image,
                "docker_host": str(os.environ.get("DOCKER_HOST") or "default"),
                "configured_storage_path": bool(os.environ.get("DOCKER_HOST_STORAGE_PATH", "").strip()),
            }
            _SPACE_CHECK_DIAGNOSTICS.last_error = diagnostic
            logger.warning(
                "Docker-daemon host disk-space check failed for path '%s' using probe image '%s': %s",
                root,
                image,
                exc,
                exc_info=True,
            )
            # Unknown capacity remains a fail-closed condition.
            return False, -1
        finally:
            if probe is not None:
                try:
                    probe.remove(force=True)
                except docker.errors.NotFound:
                    pass
                except Exception:
                    logger.exception("Failed to remove owned Docker storage probe container.")

    def create(self):
        if self.require_managed and not (self.volume_id and self.user_id):
            raise VolumeError(
                f"Refusing to create managed Docker volume '{self.name}' without registry volume and user IDs.",
                details={"volume": self.name},
            )
        if bool(self.volume_id) != bool(self.user_id):
            raise VolumeError(
                f"Refusing to create Docker volume '{self.name}' with incomplete registry identity.",
                details={"volume": self.name},
            )
        opts = self._options()
        # Unknown host capacity remains fail-closed, with the actual daemon
        # probe error attached to the deployment event.
        _SPACE_CHECK_DIAGNOSTICS.last_error = None
        ok, free_mb = self.check_host_space(self.size_mb)
        if not ok:
            if free_mb < 0:
                raise VolumeError(
                    f"Cannot verify Docker-host disk space before creating volume '{self.name}'.",
                    details={
                        "volume": self.name,
                        "free_mb": None,
                        "requested_mb": self.size_mb,
                        "min_reserve_mb": _MIN_FREE_AFTER_MB,
                        "check": "unavailable",
                        "filesystem": "docker-daemon-host",
                        "probe_error": getattr(_SPACE_CHECK_DIAGNOSTICS, "last_error", None),
                    },
                )
            raise VolumeError(
                f"Insufficient host disk space to create volume '{self.name}'. "
                f"Free={free_mb} MB, requested={self.size_mb or '?'} MB "
                f"(minimum reserve {_MIN_FREE_AFTER_MB} MB).",
                details={
                    "volume": self.name,
                    "free_mb": free_mb,
                    "requested_mb": self.size_mb,
                    "min_reserve_mb": _MIN_FREE_AFTER_MB,
                    "check": "best_effort_preflight",
                },
            )
        try:
            labels = {
                "managed-by": "django-paas-deployer",
                "volume.name": self.name,
                **({"passdeployer.service": self.service_id} if self.service_id else {}),
                **({"passdeployer.volume": self.volume_id} if self.volume_id else {}),
                **({"passdeployer.user": self.user_id} if self.user_id else {}),
                **({"passdeployer.application": self.application_id} if self.application_id else {}),
                **({"passdeployer.created_deployment": self.deployment_id} if self.deployment_id else {}),
                **({"passdeployer.test_run": self.test_run_id} if self.test_run_id else {}),
            }
            volume = self.client.volumes.create(
                name=self.name,
                driver=self.driver,
                driver_opts=opts or None,
                labels=labels,
            )
            logger.info(
                "Volume '%s' created with driver '%s' opts=%s (host free ~%s MB)",
                self.name,
                self.driver,
                opts or {},
                free_mb,
            )
            return volume
        except docker.errors.APIError as exc:
            if getattr(exc, "status_code", None) == 409 or "already exists" in str(exc).lower():
                volume = self.client.volumes.get(self.name)
                self._validate_existing_identity(volume)
                return volume
            logger.error(
                "Docker API error creating volume '%s' (driver=%s, opts=%s): %s",
                self.name,
                self.driver,
                opts,
                exc,
            )
            raise VolumeError(
                f"Failed to create Docker volume '{self.name}'.",
                details={
                    "volume": self.name,
                    "driver": self.driver,
                    "driver_opts": opts,
                    "error": str(exc),
                },
            ) from exc
        except docker.errors.DockerException as exc:
            logger.error(
                "Docker error creating volume '%s' (driver=%s): %s",
                self.name,
                self.driver,
                exc,
            )
            raise VolumeError(
                f"Failed to create Docker volume '{self.name}'.",
                details={
                    "volume": self.name,
                    "driver": self.driver,
                    "driver_opts": opts,
                    "error": str(exc),
                },
            ) from exc

    def ensure(self, *, create_if_missing: bool = True):
        """Inspect and validate this volume, optionally refusing implicit creation.

        Tenant mount paths use create_if_missing=False when the deployment
        declares an existing persistent volume. This prevents a missing volume
        from being silently recreated and validates the exact registry identity
        even when the caller did not request creation.
        """
        try:
            volume = self.client.volumes.get(self.name)
            self._validate_existing_identity(volume)
            return volume
        except docker.errors.NotFound as exc:
            if not create_if_missing:
                raise VolumeError(
                    f"Docker volume '{self.name}' is not present on the connected node; "
                    "refusing to attach or recreate an unprovisioned persistent volume.",
                    details={
                        "volume": self.name,
                        "check": "existing_volume_required",
                        "create_if_missing": False,
                    },
                ) from exc
            return self.create()
        except docker.errors.DockerException as exc:
            logger.error(
                "Docker error inspecting volume '%s': %s", self.name, exc
            )
            raise VolumeError(
                f"Failed to inspect Docker volume '{self.name}'.",
                details={"volume": self.name, "error": str(exc)},
            ) from exc

    def remove(self):
        try:
            volume = self.client.volumes.get(self.name)
        except docker.errors.NotFound:
            logger.info("Volume '%s' not found; nothing to remove.", self.name)
            return True

        # Deletion is never a name-only operation. Require either the exact
        # registry volume/user identity or a unique disposable test-run ID,
        # even when this manager was constructed without require_managed.
        # This makes accidental calls such as Volume(name).remove() fail
        # closed instead of deleting a pre-existing or unowned Docker volume.
        has_registry_identity = bool(self.volume_id and self.user_id)
        has_test_run_identity = bool(self.test_run_id)
        if not (has_registry_identity or has_test_run_identity):
            raise VolumeError(
                f"Refusing to remove Docker volume '{self.name}' without an ownership identity.",
                details={
                    "volume": self.name,
                    "required": ["volume_id+user_id", "test_run_id"],
                },
            )
        if bool(self.volume_id) != bool(self.user_id):
            raise VolumeError(
                f"Refusing to remove Docker volume '{self.name}' with incomplete registry identity.",
                details={"volume": self.name},
            )

        self._validate_existing_identity(volume)

        # Inspect all attachments, including stopped containers. The final
        # non-forced remove below also asks the daemon to enforce this
        # invariant atomically with respect to active attachments.
        try:
            attached = self.client.containers.list(all=True, filters={"volume": self.name})
        except Exception as exc:
            raise VolumeError(
                f"Cannot verify container attachments for Docker volume '{self.name}'.",
                details={"volume": self.name, "blocker": "attachment_state_unknown", "error": str(exc)},
            ) from exc
        if attached:
            raise VolumeError(
                f"Refusing to remove Docker volume '{self.name}' while containers are attached.",
                details={
                    "volume": self.name,
                    "blocker": "container_attachments",
                    "containers": [str(getattr(item, "id", "unknown")) for item in attached],
                },
            )
        try:
            volume.remove(force=False)
            logger.info("Volume '%s' deleted.", self.name)
            return True
        except docker.errors.DockerException as exc:
            raise VolumeError(
                f"Failed to remove Docker volume '{self.name}'.",
                details={"volume": self.name, "error": str(exc)},
            ) from exc
