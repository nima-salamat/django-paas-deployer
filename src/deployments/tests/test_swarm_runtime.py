from dataclasses import replace
import docker
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from django.test import override_settings

from deployments.common.exceptions import DeploymentError
from deployments.core.swarm import (
    SwarmRuntime,
    _external_service_matches,
    compile_compose_service,
    _process_resource_limits,
    _validate_replicas,
)
from deployments.core.types import DeploymentConfig, NetworkSpec, EndpointSpec, VolumeSpec


class _FakeService:
    def __init__(self, *, image, tasks, update_state=None, update_message=None, version=7):
        self.id = "service-id"
        self.name = "demo"
        self.version = version
        self.attrs = {
            "Version": {"Index": version},
            "Spec": {
                "Mode": {"Replicated": {"Replicas": 1}},
                "TaskTemplate": {
                    "ContainerSpec": {"Image": image},
                },
            },
        }
        if update_state:
            self.attrs["UpdateStatus"] = {
                "State": update_state,
                "Message": update_message or "",
            }
        self._tasks = list(tasks)
        self._logs = [b"application traceback\n"]
        self.removed = False

    def reload(self):
        return self

    def tasks(self, filters=None):
        return list(self._tasks)

    def logs(self, **kwargs):
        return iter(self._logs)

    def remove(self):
        self.removed = True


class _FakeServices:
    def __init__(self, service):
        self.service = service

    def get(self, name):
        return self.service


class _FakeAPI:
    def __init__(self):
        self.calls = []

    def _url(self, path, resource):
        return path.format(resource)

    def _post_json(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return object()

    def _result(self, response, json=False):
        return {"Warnings": []}


class _FakeClient:
    def __init__(self, service):
        self.services = _FakeServices(service)
        self.api = _FakeAPI()



def _config(**overrides):
    base = DeploymentConfig(
        name="demo",
        tag="r1",
        zip_path="/tmp/demo.zip",
        dockerfile_template="FROM python:3.12",
        max_cpu=1.0,
        max_ram=512,
        networks=[NetworkSpec(name="net-demo", driver="overlay", internal=True, attachable=True)],
        volumes=[VolumeSpec(source="vol-demo", target="/data")],
        port=8000,
        read_only=False,
        platform="python",
        platform_type="app",
        start_command="python app.py",
        environment={"APP_ENV": "production"},
        resource_limits={"cpu": 1.0, "memory_mb": 512},
        runtime_options={"placement_constraints": ["node.labels.region == eu"]},
        labels={"service.id": "svc-1", "deployment.id": "dep-1", "process.name": "web"},
        public_host="demo.deploy.example.com",
        endpoints=[
            EndpointSpec(
                name="http",
                target_port=8000,
                exposure="public",
                protocol="http",
                hostname="demo.deploy.example.com",
            )
        ],
    )
    return replace(base, **overrides)


class ContainerRuntimeEnvironmentTests(unittest.TestCase):
    def test_host_config_applies_limits_and_only_allowed_overrides(self):
        from unittest.mock import patch
        from deployments.core.manager.container_manager import Container

        with patch("deployments.core.manager.client_manager.get_docker_client"):
            container = Container(
                name="host-config-limits",
                resource_limits={"cpu": 1.5, "memory_mb": 256, "pids_limit": 128},
                extra_host_config={"pids_limit": 64, "tmpfs": {"/tmp": "rw"}, "privileged": True},
            )

        config = container._host_config_kwargs()
        self.assertEqual(config["nano_cpus"], 1500000000)
        self.assertEqual(config["mem_limit"], 256 * 1024 * 1024)
        self.assertEqual(config["memswap_limit"], config["mem_limit"])
        self.assertEqual(config["pids_limit"], 64)
        self.assertEqual(config["tmpfs"], {"/tmp": "rw"})
        self.assertEqual(config["security_opt"], ["no-new-privileges:true"])
        self.assertNotIn("privileged", config)

    def test_host_config_passes_only_prevalidated_volume_binds(self):
        from unittest.mock import patch
        from deployments.core.manager.container_manager import Container

        binds = {
            "managed-volume-123": {"bind": "/data", "mode": "rw"},
        }
        untrusted_bind = {
            "/var/run/docker.sock": {"bind": "/host-docker.sock", "mode": "rw"},
        }
        with patch("deployments.core.manager.client_manager.get_docker_client"):
            container = Container(
                name="host-config-managed-volumes",
                volumes=binds,
                extra_host_config={"binds": untrusted_bind},
            )
            no_volumes = Container(name="host-config-no-volumes")

        # Only the VolumeMountManager-produced map is allowed through.
        self.assertEqual(container._host_config_kwargs()["binds"], binds)
        self.assertNotIn("binds", no_volumes._host_config_kwargs())

    def test_host_config_publishes_explicit_localhost_port_binding(self):
        from unittest.mock import patch
        from deployments.core.manager.container_manager import Container

        binding = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18765"}]}
        with patch("deployments.core.manager.client_manager.get_docker_client"):
            container = Container(
                name="host-config-port-binding",
                exposed_ports={"8000/tcp": {}},
                port_bindings=binding,
            )

        self.assertEqual(container._host_config_kwargs()["port_bindings"], binding)

    def test_host_config_forwards_normalized_restart_policy(self):
        from unittest.mock import patch
        from deployments.core.manager.container_manager import Container

        with patch("deployments.core.manager.client_manager.get_docker_client"):
            defaulted = Container(name="host-config-restart-default")
            explicit = Container(
                name="host-config-restart-explicit",
                restart_policy={"Name": "on-failure", "MaximumRetryCount": 4},
            )

        self.assertEqual(
            defaulted._host_config_kwargs()["restart_policy"],
            {"Name": "unless-stopped"},
        )
        self.assertEqual(
            explicit._host_config_kwargs()["restart_policy"],
            {"Name": "on-failure", "MaximumRetryCount": 4},
        )

    def test_docker_container_defaults_xdg_runtime_dir_to_writable_tmp(self):
        from unittest.mock import patch
        from deployments.core.manager.container_manager import Container

        with patch("deployments.core.manager.client_manager.get_docker_client"):
            container = Container(name="runtime-env-default")
            custom = Container(
                name="runtime-env-custom",
                environment={"XDG_RUNTIME_DIR": "/run/user/1000"},
            )

        self.assertEqual(container.environment["XDG_RUNTIME_DIR"], "/tmp")
        self.assertEqual(custom.environment["XDG_RUNTIME_DIR"], "/run/user/1000")
        self.assertIn("/tmp", container._host_config_kwargs()["tmpfs"])




class SwarmRuntimeCompilerTests(unittest.TestCase):
    def test_compiler_reexport_preserves_contract_after_extraction(self):
        from deployments.core import swarm_compiler

        self.assertIs(compile_compose_service, swarm_compiler.compile_compose_service)
        spec = compile_compose_service(_config(), image_ref="demo:r1")
        service = spec["services"]["demo"]
        self.assertEqual(service["deploy"]["resources"]["limits"], {
            "cpus": "1.0",
            "memory": "512M",
        })
        self.assertEqual(service["deploy"]["placement"]["constraints"], [
            "node.labels.region == eu",
        ])

    def test_compiles_one_replica_stack_shape(self):
        spec = compile_compose_service(_config(), image_ref="demo:r1")
        service = spec["services"]["demo"]
        self.assertEqual(service["deploy"]["replicas"], 1)
        self.assertEqual(
            service["deploy"]["restart_policy"],
            {
                "condition": "on-failure",
                "delay": 5_000_000_000,
                "max_attempts": 5,
                "window": 60_000_000_000,
            },
        )
        self.assertEqual(service["deploy"]["placement"]["constraints"], ["node.labels.region == eu"])
        self.assertEqual(service["image"], "demo:r1")
        self.assertEqual(service["environment"], ["APP_ENV=production", "XDG_RUNTIME_DIR=/tmp"])
        self.assertEqual(service["volumes"], ["vol-demo:/data:rw"])
        labels = service["deploy"]["labels"]
        self.assertEqual(labels["passdeployer.service"], "svc-1")
        self.assertEqual(labels["passdeployer.process"], "web")
        self.assertEqual(labels["traefik.swarm.network"], "proxy_net")
        self.assertEqual(
            labels["traefik.http.services.demo-http.loadbalancer.server.port"],
            "8000",
        )
        self.assertEqual(
            labels["traefik.http.middlewares.demo-http-https.headers.customrequestheaders.X-Forwarded-Proto"],
            "https",
        )
        self.assertEqual(
            labels["traefik.http.routers.demo-http.middlewares"],
            "demo-http-https",
        )


    def test_compile_accepts_requested_replica_count(self):
        spec = compile_compose_service(_config(), image_ref="demo:r1", replicas=3)
        self.assertEqual(spec["services"]["demo"]["deploy"]["replicas"], 3)

    def test_apply_forwards_requested_replica_count_to_compiler(self):
        client = MagicMock()
        client.networks.get.return_value.attrs = {"Driver": "overlay"}
        client.services.get.side_effect = docker.errors.NotFound("missing")
        client.services.create.return_value = MagicMock()
        runtime = SwarmRuntime(client)
        # This test exercises replica propagation, not registry-backed volume
        # provisioning. Keep it independent from Service UUID/Volume rows.
        config = _config(networks=[], endpoints=[], volumes=[])

        with patch.object(runtime, "assert_active"), \
             patch.object(runtime, "prepare_image", return_value="demo:r1"), \
             patch.object(runtime, "inspect_service", return_value=SimpleNamespace(service_image="demo:r1", update_state=None)), \
             patch.object(runtime, "wait_ready", return_value=SimpleNamespace(replicas_desired=3)), \
             patch.object(runtime, "_create_kwargs", return_value={"name": "demo"}), \
             patch("deployments.core.swarm.compile_compose_service", wraps=compile_compose_service) as compiler:
            runtime.apply(config, image_ref="demo:r1", replicas=3)

        compiler.assert_called_once()
        self.assertEqual(compiler.call_args.kwargs["replicas"], 3)

    def test_existing_service_forces_new_task_generation_on_update(self):
        client = MagicMock()
        client.networks.get.return_value.attrs = {"Driver": "overlay"}
        service = MagicMock()
        service.attrs = {
            "Spec": {
                # Updating an existing Swarm service requires positive proof
                # that it is owned by the Service under test.
                "Labels": {
                    "managed-by": "django-paas-deployer",
                    "passdeployer.service": "svc-1",
                },
                "TaskTemplate": {
                    "ForceUpdate": 7,
                },
            },
        }
        service.name = "demo"
        service.reload.return_value = service
        client.services.get.return_value = service
        runtime = SwarmRuntime(client)
        # This test verifies ForceUpdate handling, not persistent-volume
        # registry validation. It should not need a Service or Volume row.
        config = _config(networks=[], endpoints=[], volumes=[])

        with patch.object(runtime, "assert_active"), \
             patch.object(runtime, "prepare_image", return_value="demo:r1"), \
             patch.object(runtime, "inspect_service", return_value=SimpleNamespace(service_image="demo:r1", update_state=None)), \
             patch.object(runtime, "_create_kwargs", return_value={"name": "demo"}):
            runtime.apply(
                config,
                image_ref="demo:r1",
                wait_for_ready=False,
            )

        service.update.assert_called_once()
        self.assertEqual(service.update.call_args.kwargs["force_update"], 8)

    def test_compiles_healthcheck_resource_and_process_placement(self):
        config = _config(
            runtime_options={
                "healthcheck": {
                    "test": "python -c 'print(1)'",
                    "interval": "10s",
                    "timeout": "4s",
                    "retries": 5,
                    "start_period": "15s",
                },
                "placement_constraints": ["node.labels.region == eu"],
            },
            resource_limits={"cpu": 1.5, "memory_mb": 768},
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        service = spec["services"]["demo"]
        self.assertEqual(
            service["healthcheck"],
            {
                "test": ["CMD-SHELL", "python -c 'print(1)'"],
                "interval": 10_000_000_000,
                "timeout": 4_000_000_000,
                "retries": 5,
                "start_period": 15_000_000_000,
            },
        )
        self.assertEqual(
            service["deploy"]["resources"]["limits"],
            {"cpus": "1.5", "memory": "768M"},
        )
        self.assertEqual(
            service["deploy"]["placement"]["constraints"],
            ["node.labels.region == eu"],
        )

    def test_read_only_swarm_service_gets_writable_runtime_tmpfs(self):
        spec = compile_compose_service(
            _config(read_only=True), image_ref="demo:r1"
        )
        self.assertEqual(
            spec["services"]["demo"]["tmpfs"],
            [
                {"target": "/tmp", "size": 64 * 1024 * 1024, "mode": 0o1777},
                {"target": "/var/tmp", "size": 32 * 1024 * 1024, "mode": 0o1777},
                {"target": "/run", "size": 16 * 1024 * 1024, "mode": 0o1777},
            ],
        )

    def test_writable_swarm_service_gets_php_upload_tmpfs(self):
        spec = compile_compose_service(
            _config(read_only=False), image_ref="demo:r1"
        )
        service = spec["services"]["demo"]
        self.assertFalse(service["read_only"])
        tmpfs_mounts = {mount["target"]: mount for mount in service["tmpfs"]}
        self.assertEqual(set(tmpfs_mounts), {"/tmp", "/var/tmp"})
        self.assertEqual(tmpfs_mounts["/tmp"]["size"], 64 * 1024 * 1024)
        self.assertEqual(tmpfs_mounts["/tmp"]["mode"], 0o1777)
        self.assertEqual(tmpfs_mounts["/var/tmp"]["size"], 32 * 1024 * 1024)
        # Writable database images must retain image-owned paths such as
        # /run/mysqld; a tmpfs over /run would hide them.
        self.assertNotIn("/run", tmpfs_mounts)

    def test_process_resources_cannot_exceed_plan_cpu_or_memory(self):
        with self.assertRaises(Exception):
            _process_resource_limits(
                {"cpu": 1.0, "memory_mb": 512},
                {"cpu": 2.0},
            )
        with self.assertRaises(Exception):
            _process_resource_limits(
                {"cpu": 1.0, "memory_mb": 512},
                {"memory_mb": 1024},
            )

    def test_process_resources_can_refine_plan_within_ceiling(self):
        limits = _process_resource_limits(
            {"cpu": 2.0, "memory_mb": 1024},
            {"cpu": 1.5, "memory_mb": 768},
        )
        self.assertEqual(limits["cpu"], 1.5)
        self.assertEqual(limits["memory_mb"], 768)

    def test_create_kwargs_builds_endpoint_ports_with_supported_sdk_shape(self):
        config = _config(
            endpoints=[
                EndpointSpec(
                    name="https",
                    target_port=8443,
                    published_port=18443,
                    exposure="public",
                    protocol="tcp",
                )
            ]
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        runtime = SwarmRuntime.__new__(SwarmRuntime)

        with patch.dict("os.environ", {"LOG_INGEST_ENABLED": "0"}, clear=False), \
             patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="demo:r1",
                compose_spec=spec,
            )

        self.assertEqual(
            kwargs["endpoint_spec"]["Ports"],
            [
                {
                    "TargetPort": 8443,
                    "PublishedPort": 18443,
                    "Protocol": "tcp",
                    "PublishMode": "ingress",
                }
            ],
        )

    def test_primary_task_container_uses_inspected_task_snapshot(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        task = SimpleNamespace(
            task_id="task-1",
            state="running",
            desired_state="running",
            node_id="node-1",
            container_id="container-task-1",
        )
        state = SimpleNamespace(tasks=(task,))
        container = MagicMock()
        container.status = "running"
        runtime.client.info.return_value = {"Swarm": {"NodeID": "node-1"}}
        runtime.client.containers.get.return_value = container

        with patch.object(runtime, "inspect_service", return_value=state) as inspect:
            result = runtime.primary_task_container("demo")

        self.assertIs(result, container)
        inspect.assert_called_once_with("demo")
        runtime.client.services.get.assert_not_called()
        runtime.client.containers.get.assert_called_once_with("container-task-1")

    def test_primary_task_container_finds_local_task_by_swarm_labels_when_container_id_missing(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime.client.info.return_value = {"Swarm": {"NodeID": "node-1"}}
        task = SimpleNamespace(
            task_id="task-1",
            state="running",
            desired_state="running",
            node_id="node-1",
            container_id=None,
        )
        container = MagicMock()
        container.status = "running"
        container.labels = {
            "com.docker.swarm.task.id": "task-1",
            "com.docker.swarm.service.id": "service-1",
            "com.docker.swarm.node.id": "node-1",
        }
        runtime.client.containers.list.return_value = [container]

        with patch.object(
            runtime,
            "inspect_service",
            return_value=SimpleNamespace(service_id="service-1", tasks=(task,)),
        ):
            result = runtime.primary_task_container("demo")

        self.assertIs(result, container)
        runtime.client.containers.list.assert_called_once_with(
            all=True,
            filters={"label": "com.docker.swarm.task.id=task-1"},
        )

    def test_primary_task_container_finds_local_task_by_service_name_fallback(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime.client.info.return_value = {"Swarm": {"NodeID": "node-1"}}
        task = SimpleNamespace(
            task_id="task-3",
            state="running",
            desired_state="running",
            node_id="node-1",
            container_id=None,
        )
        container = MagicMock()
        container.id = "container-by-service-name"
        container.status = "running"
        container.labels = {
            "com.docker.swarm.service.name": "exact-service",
            "com.docker.swarm.task.id": "task-3",
            "com.docker.swarm.node.id": "node-1",
        }
        runtime.client.containers.list.side_effect = [[], [], [container]]

        with patch.object(
            runtime,
            "inspect_service",
            return_value=SimpleNamespace(
                service_id="service-3",
                name="exact-service",
                tasks=(task,),
            ),
        ):
            result = runtime.primary_task_container("exact-service")

        self.assertIs(result, container)
        self.assertEqual(
            [call.kwargs["filters"] for call in runtime.client.containers.list.call_args_list],
            [
                {"label": "com.docker.swarm.task.id=task-3"},
                {"label": "com.docker.swarm.service.id=service-3"},
                {"label": "com.docker.swarm.service.name=exact-service"},
            ],
        )

    def test_primary_task_container_rejects_task_label_from_another_service(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime.client.info.return_value = {"Swarm": {"NodeID": "node-1"}}
        task = SimpleNamespace(
            task_id="task-2",
            state="running",
            desired_state="running",
            node_id="node-1",
            container_id=None,
        )
        wrong = MagicMock()
        wrong.status = "running"
        wrong.labels = {
            "com.docker.swarm.task.id": "task-2",
            "com.docker.swarm.service.id": "other-service",
            "com.docker.swarm.node.id": "node-1",
        }
        runtime.client.containers.list.return_value = [wrong]

        with patch.object(
            runtime,
            "inspect_service",
            return_value=SimpleNamespace(service_id="wanted-service", tasks=(task,)),
        ):
            result = runtime.primary_task_container("demo")

        self.assertIsNone(result)

    def test_primary_task_container_skips_tasks_on_other_nodes(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime.client.info.return_value = {"Swarm": {"NodeID": "local-node"}}
        remote = SimpleNamespace(
            state="running",
            desired_state="running",
            node_id="remote-node",
            container_id="remote-container",
        )
        local = SimpleNamespace(
            state="running",
            desired_state="running",
            node_id="local-node",
            container_id="local-container",
        )
        container = MagicMock()
        container.status = "running"
        runtime.client.containers.get.return_value = container

        with patch.object(
            runtime, "inspect_service", return_value=SimpleNamespace(tasks=(remote, local))
        ):
            result = runtime.primary_task_container("demo")

        self.assertIs(result, container)
        self.assertEqual(
            [call.args[0] for call in runtime.client.containers.get.call_args_list],
            ["local-container"],
        )

    def test_apply_processes_preserves_top_level_healthcheck_for_default_web_process(self):
        healthcheck = {
            "test": ["CMD-SHELL", "curl -fsS http://127.0.0.1:8000/health"],
            "interval": 3,
            "timeout": 2,
            "retries": 4,
        }
        config = _config(runtime_options={"healthcheck": healthcheck})
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime._last_apply_operation = None
        runtime._last_apply_recovery = {}
        runtime.assert_active = MagicMock()
        runtime.service_names_for_service = MagicMock(return_value=[])
        captured = {}

        def fake_apply(process_config, *, image_ref, **kwargs):
            captured.update(process_config.runtime_options)
            return SimpleNamespace(
                name=process_config.name,
                service_id="service-1",
                replicas_desired=1,
                replicas_running=1,
                tasks=(),
                service_image=image_ref,
            )

        runtime.apply = fake_apply
        runtime.apply_processes(config, image_ref="demo:r1")

        self.assertEqual(captured["healthcheck"], healthcheck)

    def test_apply_processes_allows_explicit_process_healthcheck_override(self):
        global_healthcheck = {"test": "exit 1", "interval": 1}
        process_healthcheck = {"test": "exit 0", "interval": 2}
        config = _config(
            runtime_options={
                "healthcheck": global_healthcheck,
                "processes": [
                    {
                        "name": "web",
                        "enabled": True,
                        "healthcheck": process_healthcheck,
                    }
                ],
            }
        )
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime._last_apply_operation = None
        runtime._last_apply_recovery = {}
        runtime.assert_active = MagicMock()
        runtime.service_names_for_service = MagicMock(return_value=[])
        captured = {}

        def fake_apply(process_config, *, image_ref, **kwargs):
            captured.update(process_config.runtime_options)
            return SimpleNamespace(
                name=process_config.name,
                service_id="service-1",
                replicas_desired=1,
                replicas_running=1,
                tasks=(),
                service_image=image_ref,
            )

        runtime.apply = fake_apply
        runtime.apply_processes(config, image_ref="demo:r1")

        self.assertEqual(captured["healthcheck"], process_healthcheck)

    def test_create_kwargs_use_fluent_bit_driver_by_default(self):
        config = _config()
        spec = compile_compose_service(config, image_ref="demo:r1")
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        env = {
            "LOG_INGEST_ENABLED": "1",
            "LOG_FORWARD_SOCKET_PATH": "/run/passdeployer-logs/forward.sock",
            "LOG_FLUENTD_BUFFER_LIMIT": "256",
            "LOG_DOCKER_BUFFER_SIZE": "128k",
        }
        with patch.dict("os.environ", env, clear=False), \
             patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(config, image_ref="demo:r1", compose_spec=spec)

        self.assertEqual(kwargs["log_driver"], "fluentd")
        self.assertEqual(
            kwargs["log_driver_options"]["fluentd-address"],
            "unix:///run/passdeployer-logs/forward.sock",
        )
        self.assertEqual(kwargs["log_driver_options"]["fluentd-buffer-limit"], "256")
        self.assertEqual(kwargs["log_driver_options"]["max-buffer-size"], "128k")
        self.assertEqual(kwargs["log_driver_options"]["mode"], "non-blocking")

    def test_create_kwargs_can_disable_fluent_bit_driver_for_rollback(self):
        config = _config()
        spec = compile_compose_service(config, image_ref="demo:r1")
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        with patch.dict("os.environ", {"LOG_INGEST_ENABLED": "0"}, clear=False), \
             patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(config, image_ref="demo:r1", compose_spec=spec)

        self.assertNotIn("log_driver", kwargs)
        self.assertNotIn("log_driver_options", kwargs)

    def test_create_kwargs_materialize_read_only_runtime_tmpfs(self):
        config = _config(read_only=True)
        spec = compile_compose_service(config, image_ref="demo:r1")
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(config, image_ref="demo:r1", compose_spec=spec)
        self.assertIn("XDG_RUNTIME_DIR=/tmp", kwargs["env"])
        tmpfs_mounts = {
            mount["Target"]: mount
            for mount in kwargs["mounts"]
            if mount.get("Type") == "tmpfs"
        }
        self.assertEqual(
            {
                target: mount["TmpfsOptions"]["SizeBytes"]
                for target, mount in tmpfs_mounts.items()
            },
            {
                "/tmp": 64 * 1024 * 1024,
                "/var/tmp": 32 * 1024 * 1024,
                "/run": 16 * 1024 * 1024,
            },
        )

    def test_create_kwargs_adds_ready_app_service_dns_alias(self):
        config = _config(
            labels={
                "service.id": "svc-1",
                "deployment.id": "dep-1",
                "process.name": "web",
                "application.id": "app-1",
                "application.service": "mariadb",
            }
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        runtime = SwarmRuntime.__new__(SwarmRuntime)

        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="demo:r1",
                compose_spec=spec,
            )

        aliases_by_network = {
            attachment["Target"]: attachment["Aliases"]
            for attachment in kwargs["networks"]
        }
        self.assertEqual(aliases_by_network["net-demo"], ["mariadb"])
        self.assertEqual(aliases_by_network.get("proxy_net", []), [])

    def test_create_kwargs_adds_ready_app_database_dns_alias(self):
        config = _config(
            labels={
                "service.id": "svc-1",
                "deployment.id": "dep-1",
                "process.name": "database",
                "application.id": "app-1",
                "application.service": "mariadb",
            }
        )
        spec = compile_compose_service(config, image_ref="mariadb:11.8.9")
        runtime = SwarmRuntime.__new__(SwarmRuntime)

        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="mariadb:11.8.9",
                compose_spec=spec,
            )

        aliases_by_network = {
            attachment["Target"]: attachment["Aliases"]
            for attachment in kwargs["networks"]
        }
        self.assertEqual(aliases_by_network["net-demo"], ["mariadb"])
        self.assertEqual(aliases_by_network.get("proxy_net", []), [])

    def test_create_kwargs_keeps_mariadb_image_run_directory_visible(self):
        config = _config(
            read_only=False,
            platform="mariadb",
            platform_type="DB",
            labels={
                "service.id": "svc-db",
                "deployment.id": "dep-db",
                "process.name": "database",
                "application.id": "app-1",
                "application.service": "mariadb",
            },
        )
        spec = compile_compose_service(config, image_ref="mariadb:11.8.9")
        runtime = SwarmRuntime.__new__(SwarmRuntime)

        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="mariadb:11.8.9",
                compose_spec=spec,
            )

        tmpfs_targets = {
            mount["Target"]
            for mount in kwargs["mounts"]
            if mount.get("Type") == "tmpfs"
        }
        self.assertEqual(tmpfs_targets, {"/tmp", "/var/tmp"})
        self.assertNotIn("/run", tmpfs_targets)

    def test_create_kwargs_keeps_ready_app_alias_off_proxy_network(self):
        config = _config(
            labels={
                "service.id": "svc-1",
                "deployment.id": "dep-1",
                "process.name": "web",
                "application.id": "app-1",
                "application.service": "wordpress",
            },
        )
        config = replace(
            config,
            networks=[
                NetworkSpec(name="net-demo", driver="overlay", internal=True, attachable=True),
                NetworkSpec(name="proxy_net", driver="overlay", internal=False, attachable=True),
            ],
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        runtime = SwarmRuntime.__new__(SwarmRuntime)

        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="demo:r1",
                compose_spec=spec,
            )

        aliases_by_network = {
            attachment["Target"]: attachment["Aliases"]
            for attachment in kwargs["networks"]
        }
        self.assertEqual(aliases_by_network["net-demo"], ["wordpress"])
        self.assertEqual(aliases_by_network["proxy_net"], [])

    def test_image_owned_entrypoint_uses_swarm_args_instead_of_command(self):
        config = _config(
            entry_point=None,
            start_command="/usr/local/bin/passdeployer-wordpress-entrypoint.sh /usr/local/bin/apache2-foreground",
            runtime_options={
                "placement_constraints": ["node.labels.region == eu"],
                "image_entrypoint_owned": True,
            },
        )
        spec = compile_compose_service(config, image_ref="wordpress:test")
        service_doc = spec["services"]["demo"]

        self.assertIsNone(service_doc["command"])
        self.assertEqual(
            service_doc["args"],
            [
                "/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
                "/usr/local/bin/apache2-foreground",
            ],
        )

        runtime = SwarmRuntime.__new__(SwarmRuntime)
        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="wordpress:test",
                compose_spec=spec,
            )

        self.assertIsNone(kwargs["command"])
        self.assertEqual(
            kwargs["args"],
            [
                "/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
                "/usr/local/bin/apache2-foreground",
            ],
        )

    def test_catalog_managed_dockerfile_entrypoint_is_inferred_at_swarm_boundary(self):
        config = _config(
            entry_point="/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
            start_command="/usr/local/bin/passdeployer-wordpress-entrypoint.sh /usr/local/bin/apache2-foreground",
            dockerfile_template=(
                "FROM wordpress:7.1.2-php8.4-apache\n"
                'ENTRYPOINT ["/usr/local/bin/docker-ensure-installed.sh"]\n'
                'CMD ["/usr/local/bin/passdeployer-wordpress-entrypoint.sh", "/usr/local/bin/apache2-foreground"]\n'
            ),
            runtime_options={
                "catalog_managed": True,
            },
        )
        spec = compile_compose_service(config, image_ref="wordpress:test")
        service_doc = spec["services"]["demo"]

        self.assertIsNone(service_doc["command"])
        self.assertIsNone(service_doc["entrypoint"])
        self.assertEqual(
            service_doc["args"],
            [
                "/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
                "/usr/local/bin/apache2-foreground",
            ],
        )

        runtime = SwarmRuntime.__new__(SwarmRuntime)
        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="wordpress:test",
                compose_spec=spec,
            )

        self.assertIsNone(kwargs["command"])
        self.assertEqual(
            kwargs["args"],
            [
                "/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
                "/usr/local/bin/apache2-foreground",
            ],
        )

    def test_image_owned_entrypoint_ignores_stale_config_entry_point(self):
        config = _config(
            entry_point="/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
            start_command="/usr/local/bin/passdeployer-wordpress-entrypoint.sh /usr/local/bin/apache2-foreground",
            runtime_options={
                "placement_constraints": ["node.labels.region == eu"],
                "image_entrypoint_owned": True,
            },
        )
        spec = compile_compose_service(config, image_ref="wordpress:test")
        service_doc = spec["services"]["demo"]

        # The image's ENTRYPOINT must be inherited; a stale compatibility
        # value must not replace it with /bin/sh -lc at the Swarm boundary.
        self.assertIsNone(service_doc["command"])
        self.assertIsNone(service_doc["entrypoint"])
        self.assertEqual(
            service_doc["args"],
            [
                "/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
                "/usr/local/bin/apache2-foreground",
            ],
        )

        runtime = SwarmRuntime.__new__(SwarmRuntime)
        with patch.object(runtime, "_apply_local_volume_pin", return_value=[]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="wordpress:test",
                compose_spec=spec,
            )

        self.assertIsNone(kwargs["command"])
        self.assertEqual(
            kwargs["args"],
            [
                "/usr/local/bin/passdeployer-wordpress-entrypoint.sh",
                "/usr/local/bin/apache2-foreground",
            ],
        )

    def test_create_kwargs_preserve_effective_start_command(self):
        config = _config(
            entry_point="python app.py --port 8000",
            start_command="ignored start command",
        )
        spec = compile_compose_service(config, image_ref="demo:r1")

        runtime = SwarmRuntime.__new__(SwarmRuntime)
        with patch.object(runtime, "_apply_local_volume_pin", return_value=["node.labels.region == eu"]):
            kwargs = runtime._create_kwargs(
                config,
                image_ref="demo:r1",
                compose_spec=spec,
            )

        self.assertNotIn("entrypoint", kwargs)
        self.assertEqual(kwargs["command"], ["/bin/sh", "-lc", "python app.py --port 8000"])
        self.assertIsNone(kwargs["args"])

    def test_ensure_network_creates_overlay_when_swarm_is_active(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {
                "LocalNodeState": "active",
                "ControlAvailable": True,
                "NodeID": "node-1",
            }
        }
        network = MagicMock()
        network.attrs = {"Driver": "overlay"}
        network.id = "network-1"
        client.networks.get.side_effect = docker.errors.NotFound("missing")
        client.networks.create.return_value = network

        runtime = SwarmRuntime(client)
        self.assertEqual(runtime.ensure_network("net-demo"), "network-1")
        client.networks.create.assert_called_once_with(
            "net-demo",
            driver="overlay",
            attachable=True,
            internal=False,
            labels={"managed-by": "django-paas-deployer"},
            check_duplicate=True,
        )

    def test_ensure_network_migrates_empty_owned_legacy_bridge_network(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {
                "LocalNodeState": "active",
                "ControlAvailable": True,
                "NodeID": "node-1",
            }
        }
        legacy = MagicMock()
        legacy.attrs = {
            "Driver": "bridge",
            "Labels": {"managed-by": "django-paas-deployer"},
            "Containers": {},
        }
        migrated = MagicMock()
        migrated.id = "network-overlay-1"
        migrated.attrs = {"Driver": "overlay"}
        client.networks.get.return_value = legacy
        client.networks.create.return_value = migrated

        runtime = SwarmRuntime(client)
        self.assertEqual(runtime.ensure_network("net-demo"), "network-overlay-1")
        legacy.remove.assert_called_once()
        client.networks.create.assert_called_once_with(
            "net-demo",
            driver="overlay",
            attachable=True,
            internal=False,
            labels={"managed-by": "django-paas-deployer"},
            check_duplicate=True,
        )

    def test_ensure_network_migrates_empty_bridge_without_dropping_test_run_label(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {"LocalNodeState": "active", "ControlAvailable": True, "NodeID": "node-1"}
        }
        run_id = "database-e2e-run-123"
        legacy = MagicMock()
        legacy.attrs = {
            "Driver": "bridge",
            "Labels": {
                "managed-by": "django-paas-deployer",
                "passdeployer.test_run": run_id,
            },
            "Containers": {},
        }
        migrated = MagicMock()
        migrated.id = "network-overlay-owned"
        migrated.attrs = {"Driver": "overlay", "Labels": {}}
        client.networks.get.return_value = legacy
        client.networks.create.return_value = migrated

        runtime = SwarmRuntime(client)
        self.assertEqual(runtime.ensure_network("net-db-demo"), "network-overlay-owned")
        client.networks.create.assert_called_once_with(
            "net-db-demo",
            driver="overlay",
            attachable=True,
            internal=False,
            labels={
                "managed-by": "django-paas-deployer",
                "passdeployer.test_run": run_id,
            },
            check_duplicate=True,
        )
        legacy.remove.assert_called_once()

    def test_ensure_network_creates_overlay_with_requested_test_ownership_labels(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {"LocalNodeState": "active", "ControlAvailable": True, "NodeID": "node-1"}
        }
        network = MagicMock()
        network.attrs = {
            "Driver": "overlay",
            "Labels": {
                "managed-by": "django-paas-deployer",
                "passdeployer.test_run": "framework-e2e-run-123",
            },
        }
        network.id = "network-test-owned"
        client.networks.get.side_effect = docker.errors.NotFound("missing")
        client.networks.create.return_value = network

        runtime = SwarmRuntime(client)
        self.assertEqual(
            runtime.ensure_network(
                "net-framework-demo",
                labels={"passdeployer.test_run": "framework-e2e-run-123"},
            ),
            "network-test-owned",
        )
        client.networks.create.assert_called_once_with(
            "net-framework-demo",
            driver="overlay",
            attachable=True,
            internal=False,
            labels={
                "passdeployer.test_run": "framework-e2e-run-123",
                "managed-by": "django-paas-deployer",
            },
            check_duplicate=True,
        )

    def test_ensure_network_rejects_existing_overlay_with_wrong_test_owner(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {"LocalNodeState": "active", "ControlAvailable": True, "NodeID": "node-1"}
        }
        existing = MagicMock()
        existing.attrs = {
            "Driver": "overlay",
            "Labels": {"managed-by": "django-paas-deployer", "passdeployer.test_run": "another-run"},
            "Containers": {},
        }
        existing.id = "network-existing"
        client.networks.get.return_value = existing

        with self.assertRaises(DeploymentError) as ctx:
            SwarmRuntime(client).ensure_network(
                "net-demo",
                labels={"passdeployer.test_run": "this-run"},
            )
        self.assertEqual(ctx.exception.code, "SWARM_NETWORK_OWNERSHIP_MISMATCH")
        existing.remove.assert_not_called()
        client.networks.create.assert_not_called()

    def test_ensure_network_never_migrates_shared_proxy_bridge(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {"LocalNodeState": "active", "ControlAvailable": True, "NodeID": "node-1"}
        }
        network = MagicMock()
        network.id = "existing-proxy-network-id"
        network.attrs = {
            "Driver": "bridge",
            "Labels": {"managed-by": "django-paas-deployer"},
            "Containers": {},
        }
        client.networks.get.return_value = network
        original_id = network.id
        original_driver = network.attrs["Driver"]

        with self.assertRaises(DeploymentError) as ctx:
            SwarmRuntime(client).ensure_network("proxy_net")

        self.assertEqual(ctx.exception.code, "SWARM_NETWORK_DRIVER_MISMATCH")
        self.assertEqual(network.id, original_id)
        self.assertEqual(network.attrs["Driver"], original_driver)
        network.remove.assert_not_called()
        client.networks.create.assert_not_called()

    def test_ensure_network_refuses_attached_legacy_bridge_network(self):
        client = MagicMock()
        client.info.return_value = {
            "Swarm": {
                "LocalNodeState": "active",
                "ControlAvailable": True,
                "NodeID": "node-1",
            }
        }
        legacy = MagicMock()
        legacy.attrs = {
            "Driver": "bridge",
            "Labels": {"managed-by": "django-paas-deployer"},
            "Containers": {"container-1": {}},
        }
        client.networks.get.return_value = legacy

        runtime = SwarmRuntime(client)
        with self.assertRaises(DeploymentError) as ctx:
            runtime.ensure_network("net-demo")
        self.assertEqual(ctx.exception.code, "SWARM_NETWORK_DRIVER_MISMATCH")
        legacy.remove.assert_not_called()

    def test_local_volume_pin_obeys_operator_setting(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        config = _config()

        with override_settings(SWARM_LOCAL_VOLUME_PIN=False):
            result = runtime._apply_local_volume_pin(
                config,
                ["node.labels.region == eu"],
            )

        self.assertEqual(result, ["node.labels.region == eu"])
        runtime.client.nodes.list.assert_not_called()

    def test_local_volume_pin_adds_manager_node_constraint_when_enabled(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = MagicMock()
        runtime.client.nodes.list.return_value = [object(), object()]
        config = _config()

        with override_settings(SWARM_LOCAL_VOLUME_PIN=True), patch.object(
            runtime, "_local_manager_node_id", return_value="node-1"
        ):
            result = runtime._apply_local_volume_pin(config, [])

        self.assertEqual(result, ["node.id == node-1"])

    def test_accepts_up_to_eight_replicas(self):
        self.assertEqual(_validate_replicas(1), 1)
        self.assertEqual(_validate_replicas(8), 8)

    def test_rejects_more_than_eight_replicas(self):
        with self.assertRaises(Exception):
            _validate_replicas(9)

    @override_settings(DEPLOYMENT_DOMAIN="deploy.echonode.website")
    def test_legacy_port_without_endpoint_gets_public_route_and_proxy_network(self):
        config = _config(public_host=None, endpoints=[])
        spec = compile_compose_service(config, image_ref="demo:r1")
        service = spec["services"]["demo"]
        labels = service["deploy"]["labels"]
        self.assertEqual(labels["traefik.http.routers.demo-http.rule"], "Host(`demo.deploy.echonode.website`)")
        self.assertIn("proxy_net", service["networks"])

    @override_settings(DEPLOYMENT_DOMAIN="deploy.echonode.website")
    def test_swarm_public_endpoint_uses_canonical_host_and_web_entrypoint(self):
        config = _config(
            public_host=None,
            endpoints=[EndpointSpec(
                name="http", target_port=8000, exposure="public", protocol="https", hostname="", tls=True
            )],
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        labels = spec["services"]["demo"]["deploy"]["labels"]
        self.assertEqual(
            labels["traefik.http.routers.demo-http.rule"],
            "Host(`demo.deploy.echonode.website`)",
        )
        self.assertEqual(labels["traefik.http.routers.demo-http.entrypoints"], "web")
        self.assertEqual(
            labels["traefik.http.services.demo-http.loadbalancer.server.port"],
            "8000",
        )

    @override_settings(DEPLOYMENT_DOMAIN="deploy.echonode.website")
    def test_public_endpoint_without_hostname_uses_canonical_service_host(self):
        config = _config(public_host=None, endpoints=[EndpointSpec(
            name="http", target_port=8000, exposure="public", protocol="http", hostname=""
        )])
        spec = compile_compose_service(config, image_ref="demo:r1")
        labels = spec["services"]["demo"]["deploy"]["labels"]
        self.assertEqual(labels["traefik.http.routers.demo-http.rule"], "Host(`demo.deploy.echonode.website`)")

    def test_compiles_multiple_public_http_endpoints(self):
        config = _config(
            endpoints=[
                EndpointSpec(
                    name="web",
                    target_port=8000,
                    exposure="public",
                    protocol="http",
                    hostname="demo.deploy.example.com",
                ),
                EndpointSpec(
                    name="api",
                    target_port=9000,
                    exposure="public",
                    protocol="http",
                    hostname="api.demo.deploy.example.com",
                    path="/v1",
                ),
            ]
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        labels = spec["services"]["demo"]["deploy"]["labels"]
        self.assertEqual(
            labels["traefik.http.services.demo-web.loadbalancer.server.port"],
            "8000",
        )
        self.assertEqual(
            labels["traefik.http.services.demo-api.loadbalancer.server.port"],
            "9000",
        )
        self.assertIn(
            "PathPrefix(` /v1 `)".replace(" ", ""),
            labels["traefik.http.routers.demo-api.rule"],
        )

    def test_compiles_udp_public_port(self):
        config = _config(
            endpoints=[
                EndpointSpec(
                    name="dns",
                    target_port=53,
                    published_port=3053,
                    exposure="public",
                    protocol="udp",
                )
            ]
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        self.assertEqual(
            spec["services"]["demo"]["ports"],
            [{"target": 53, "published": 3053, "protocol": "udp", "mode": "ingress"}],
        )



class SwarmRuntimeCleanupTests(unittest.TestCase):
    def test_remove_service_group_removes_drained_task_container_references(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)

        task = {
            "ID": "task-1",
            "Status": {
                "DesiredState": "shutdown",
                "State": "shutdown",
                "ContainerStatus": {"ContainerID": "container-1"},
            },
        }

        service = _FakeService(image="app:image", tasks=[SimpleNamespace(
            task_id="task-1",
            state="shutdown",
            desired_state="shutdown",
        )])
        service.attrs["Spec"]["Labels"] = {
            "managed-by": "django-paas-deployer",
            "passdeployer.service": "svc-1",
        }
        service.tasks = lambda filters=None: [task]

        container = MagicMock()
        container.status = "exited"
        container.attrs = {"Image": "sha256:image"}
        container.id = "container-1"

        from docker.errors import NotFound
        client = MagicMock()
        client.services = _FakeServices(service)
        client.api.containers.return_value = []
        client.containers.get.side_effect = [container, NotFound("container removed")]

        runtime.client = client
        runtime.service_names_for_service = MagicMock(side_effect=[["demo"], []])
        runtime.remove = MagicMock()

        runtime.remove_service_group("svc-1")

        runtime.remove.assert_called_once_with("demo", service_id="svc-1")
        container.remove.assert_called_once_with(force=True)

    def test_remove_service_group_handles_container_removed_after_engine_summary(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        service = _FakeService(image="app:image", tasks=[])
        service.attrs["Spec"]["Labels"] = {
            "managed-by": "django-paas-deployer",
            "passdeployer.service": "svc-1",
        }
        service.tasks = lambda filters=None: []

        from docker.errors import NotFound
        client = MagicMock()
        client.services = _FakeServices(service)
        client.api.containers.side_effect = [
            [
                {
                    "Id": "raced-container",
                    "Labels": {
                        "managed-by": "django-paas-deployer",
                        "passdeployer.service": "svc-1",
                    },
                }
            ],
            [],
            [],
        ]
        client.containers.get.side_effect = NotFound("container removed after summary")
        runtime.client = client
        runtime.service_names_for_service = MagicMock(side_effect=[["demo"], []])
        runtime.remove = MagicMock()

        runtime.remove_service_group("svc-1")

        runtime.remove.assert_called_once_with("demo", service_id="svc-1")
        client.containers.get.assert_called_once_with("raced-container")

    def test_remove_service_group_discovers_owned_local_container_when_swarm_omits_task_id(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        service = _FakeService(image="app:image", tasks=[])
        service.attrs["Spec"]["Labels"] = {
            "managed-by": "django-paas-deployer",
            "passdeployer.service": "svc-1",
        }
        service.tasks = lambda filters=None: []

        container = MagicMock()
        container.id = "orphaned-container"
        container.status = "running"
        container.labels = {
            "managed-by": "django-paas-deployer",
            "passdeployer.service": "svc-1",
        }

        from docker.errors import NotFound
        client = MagicMock()
        client.services = _FakeServices(service)
        client.api.containers.side_effect = [
            [
                {
                    "Id": "orphaned-container",
                    "Labels": {
                        "managed-by": "django-paas-deployer",
                        "passdeployer.service": "svc-1",
                    },
                }
            ],
            [],
            [],
        ]
        client.containers.get.side_effect = [container, NotFound("container removed")]
        runtime.client = client
        runtime.service_names_for_service = MagicMock(side_effect=[["demo"], []])
        runtime.remove = MagicMock()

        runtime.remove_service_group("svc-1")

        runtime.remove.assert_called_once_with("demo", service_id="svc-1")
        container.remove.assert_called_once_with(force=True)



class SwarmRuntimeStopWaitTests(unittest.TestCase):
    def test_wait_group_requires_desired_replicas_to_reach_zero(self):
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.service_names_for_service = MagicMock(return_value=["demo-web"])
        runtime.inspect_service = MagicMock(
            return_value=SimpleNamespace(replicas_desired=1, replicas_running=0)
        )

        with patch("deployments.core.swarm.time.monotonic", side_effect=[1.0, 2.0]):
            self.assertFalse(
                runtime.wait_service_group_stopped("service-1", timeout=0.0)
            )


class SwarmLegacyOwnershipAndTaskCleanupTests(unittest.TestCase):
    def test_legacy_passdeployer_labels_are_accepted_only_for_exact_service_owner(self):
        self.assertTrue(
            SwarmRuntime.is_owned_service_labels(
                {"managed-by": "passdeployer", "service.id": "svc-1"},
                "svc-1",
            )
        )
        self.assertTrue(
            SwarmRuntime.is_owned_service_labels(
                {
                    "managed-by": "django-paas-deployer",
                    "passdeployer.service": "svc-1",
                },
                "svc-1",
            )
        )
        self.assertFalse(
            SwarmRuntime.is_owned_service_labels(
                {"managed-by": "passdeployer", "service.id": "svc-other"},
                "svc-1",
            )
        )
        self.assertFalse(
            SwarmRuntime.is_owned_service_labels(
                {"managed-by": "unknown", "service.id": "svc-1"},
                "svc-1",
            )
        )

    def test_service_discovery_includes_legacy_exact_owner_label(self):
        service = _FakeService(image="app:image", tasks=[])
        service_id = "2d1f6510-52cc-4f1e-9a7f-8c2931a4b724"
        service.attrs["Spec"]["Labels"] = {
            "managed-by": "passdeployer",
            "service.id": service_id,
        }
        client = MagicMock()
        client.services.list.side_effect = [
            [],
            [service],
            [],
        ]

        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = client

        with patch("services.models.Service.objects.filter") as service_query:
            service_query.return_value.first.return_value = None
            self.assertEqual(runtime.service_names_for_service(service_id), ["demo"])
        self.assertEqual(client.services.list.call_count, 3)

    def test_managed_service_labels_include_legacy_container_spec_ownership(self):
        service = SimpleNamespace(
            attrs={
                "Spec": {
                    "Labels": {},
                    "TaskTemplate": {
                        "ContainerSpec": {
                            "Labels": {
                                "managed-by": "django-paas-deployer",
                                "passdeployer.service": "svc-1",
                            }
                        }
                    },
                }
            }
        )

        labels = SwarmRuntime._managed_service_labels(service)

        self.assertTrue(SwarmRuntime.is_owned_service_labels(labels, "svc-1"))

    def test_service_discovery_falls_back_to_deterministic_name_for_legacy_labels(self):
        service = _FakeService(image="app:image", tasks=[])
        service.attrs["Spec"]["Labels"] = {}
        service.attrs["Spec"]["TaskTemplate"]["ContainerSpec"] = {
            "Labels": {
                "managed-by": "django-paas-deployer",
                "passdeployer.service": "svc-1",
            }
        }

        client = MagicMock()
        client.services.list.return_value = [service]
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = client

        with patch("services.models.Service.objects.filter") as service_query:
            service_query.return_value.first.return_value = SimpleNamespace(
                get_docker_service_name=lambda: "demo"
            )
            self.assertEqual(runtime.service_names_for_service("svc-1"), ["demo"])

        client.services.list.assert_called_once_with(filters={"name": "demo"})

    def test_service_discovery_fails_closed_for_unlabelled_deterministic_name(self):
        service = _FakeService(image="app:image", tasks=[])
        service.attrs["Spec"]["Labels"] = {}
        service.attrs["Spec"]["TaskTemplate"]["ContainerSpec"] = {"Labels": {}}

        client = MagicMock()
        client.services.list.return_value = [service]
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = client

        with patch("services.models.Service.objects.filter") as service_query:
            service_query.return_value.first.return_value = SimpleNamespace(
                get_docker_service_name=lambda: "demo"
            )
            with self.assertRaises(DeploymentError) as exc_info:
                runtime.service_names_for_service("svc-1")

        client.services.list.assert_called_once_with(filters={"name": "demo"})
        self.assertEqual(exc_info.exception.code, "SWARM_RESOURCE_OWNERSHIP_UNKNOWN")

    def test_cleanup_removes_only_old_exited_containers_for_shutdown_tasks(self):
        from datetime import timedelta
        from django.utils import timezone

        now = timezone.now()
        old = (now - timedelta(hours=2)).isoformat()
        recent = (now - timedelta(seconds=30)).isoformat()
        tasks = [
            {
                "ID": "old-shutdown",
                "DesiredState": "shutdown",
                "UpdatedAt": old,
                "Status": {
                    # A failed task whose desired state is shutdown is
                    # historical and safe to remove after the diagnostic grace period.
                    "State": "failed",
                    "ContainerStatus": {"ContainerID": "container-old"},
                },
            },
            {
                "ID": "recent-shutdown",
                "DesiredState": "shutdown",
                "UpdatedAt": recent,
                "Status": {
                    "State": "failed",
                    "ContainerStatus": {"ContainerID": "container-recent"},
                },
            },
            {
                "ID": "failed-but-still-desired",
                "DesiredState": "running",
                "UpdatedAt": old,
                "Status": {
                    "State": "failed",
                    "ContainerStatus": {"ContainerID": "container-restarting"},
                },
            },
        ]
        service = _FakeService(image="app:image", tasks=[])
        service.attrs["Spec"]["Labels"] = {
            "managed-by": "passdeployer",
            "service.id": "svc-1",
        }
        service.tasks = lambda filters=None: tasks

        old_container = MagicMock()
        old_container.status = "exited"
        client = MagicMock()
        client.services = _FakeServices(service)
        client.containers.get.return_value = old_container

        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = client
        runtime.service_names_for_service = MagicMock(return_value=["demo"])

        with patch("deployments.core.swarm.timezone.now", return_value=now):
            result = runtime.cleanup_stopped_task_containers("svc-1")

        self.assertEqual(result, {"seen": 3, "removed": 1, "skipped": 2, "failed": 0})
        client.containers.get.assert_called_once_with("container-old")
        old_container.remove.assert_called_once_with(force=True)


class SwarmExternalImageTimeoutTests(unittest.TestCase):
    def _runtime_with_existing_service(self, update_side_effect):
        labels = {
            "managed-by": "passdeployer",
            "service.id": "svc-1",
        }
        service = MagicMock()
        service.name = "db-demo"
        service.attrs = {
            "Spec": {
                "Labels": dict(labels),
                "TaskTemplate": {
                    "ContainerSpec": {
                        "Image": "mariadb:10",
                        "Env": [],
                    }
                },
            }
        }
        service.update.side_effect = update_side_effect(service, labels)

        client = MagicMock()
        client.services.get.return_value = service
        runtime = SwarmRuntime.__new__(SwarmRuntime)
        runtime.client = client
        runtime.assert_active = MagicMock()
        runtime.ensure_network = MagicMock()
        runtime._apply_local_volume_pin = MagicMock(return_value=[])
        def build_kwargs(config, *, image_ref, compose_spec):
            update_doc = compose_spec["services"]["db-demo"]["deploy"]["update_config"]
            return {
                "name": "db-demo",
                "update_config": {"Order": update_doc["order"]},
            }

        runtime._create_kwargs = MagicMock(side_effect=build_kwargs)
        runtime.inspect_service = MagicMock(
            return_value=SimpleNamespace(
                update_state=None,
                service_image="mariadb:11",
            )
        )
        runtime.wait_ready = MagicMock(return_value=SimpleNamespace(name="db-demo"))
        runtime.cleanup_stopped_task_containers = MagicMock(
            return_value={"seen": 0, "removed": 0, "skipped": 0, "failed": 0}
        )
        return runtime, service, labels

    def test_manager_deadline_after_commit_does_not_send_duplicate_update(self):
        def update_behavior(service, labels):
            def update(**kwargs):
                container_spec = service.attrs["Spec"]["TaskTemplate"]["ContainerSpec"]
                container_spec["Image"] = kwargs["image"]
                container_spec["Env"] = ["MARIADB_ROOT_PASSWORD=secret"]
                task_template = service.attrs["Spec"]["TaskTemplate"]
                task_template["UpdateConfig"] = dict(kwargs.get("update_config") or {})
                service.attrs["Spec"]["Labels"] = dict(labels)
                raise docker.errors.APIError(
                    "rpc error: code = DeadlineExceeded desc = context deadline exceeded"
                )
            return update

        runtime, service, labels = self._runtime_with_existing_service(update_behavior)
        result = runtime.apply_external_image_service(
            name="db-demo",
            image_ref="mariadb:11",
            environment={"MARIADB_ROOT_PASSWORD": "secret"},
            labels=labels,
        )

        self.assertEqual(result.name, "db-demo")
        service.update.assert_called_once()
        self.assertTrue(runtime._last_apply_operation["mutation_succeeded"])
        runtime.wait_ready.assert_called_once()
        runtime.cleanup_stopped_task_containers.assert_called_once_with("svc-1")

    def test_manager_deadline_before_commit_retries_once_after_rereading(self):
        def update_behavior(service, labels):
            calls = {"count": 0}

            def update(**kwargs):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise docker.errors.APIError(
                        "rpc error: code = DeadlineExceeded desc = context deadline exceeded"
                    )
                container_spec = service.attrs["Spec"]["TaskTemplate"]["ContainerSpec"]
                container_spec["Image"] = kwargs["image"]
                container_spec["Env"] = ["MARIADB_ROOT_PASSWORD=secret"]
                task_template = service.attrs["Spec"]["TaskTemplate"]
                task_template["UpdateConfig"] = dict(kwargs.get("update_config") or {})
                service.attrs["Spec"]["Labels"] = dict(labels)
            return update

        runtime, service, labels = self._runtime_with_existing_service(update_behavior)
        with patch("deployments.core.swarm.time.sleep"):
            result = runtime.apply_external_image_service(
                name="db-demo",
                image_ref="mariadb:11",
                environment={"MARIADB_ROOT_PASSWORD": "secret"},
                labels=labels,
            )

        self.assertEqual(result.name, "db-demo")
        self.assertEqual(service.update.call_count, 2)
        self.assertTrue(runtime._last_apply_operation["mutation_succeeded"])
        runtime.client.services.get.assert_called()


class SwarmExternalImageSpecMatchingTests(unittest.TestCase):
    def test_swarm_manager_commit_detection_ignores_only_docker_default_path(self):
        service = SimpleNamespace(
            attrs={
                "Spec": {
                    "Labels": {
                        "managed-by": "passdeployer",
                        "service.id": "svc-1",
                    },
                    "TaskTemplate": {
                        "ContainerSpec": {
                            "Image": "mariadb:11",
                            "Env": [
                                "MARIADB_ROOT_PASSWORD=secret",
                                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                            ],
                        }
                    },
                }
            }
        )

        self.assertTrue(
            _external_service_matches(
                service,
                image_ref="mariadb:11",
                labels={
                    "managed-by": "passdeployer",
                    "service.id": "svc-1",
                },
                environment={"MARIADB_ROOT_PASSWORD": "secret"},
            )
        )

    def test_swarm_manager_commit_detection_rejects_environment_mismatch(self):
        service = SimpleNamespace(
            attrs={
                "Spec": {
                    "Labels": {
                        "managed-by": "passdeployer",
                        "service.id": "svc-1",
                    },
                    "TaskTemplate": {
                        "ContainerSpec": {
                            "Image": "mariadb:11",
                            "Env": ["MARIADB_ROOT_PASSWORD=old"],
                        }
                    },
                }
            }
        )

        self.assertFalse(
            _external_service_matches(
                service,
                image_ref="mariadb:11",
                labels={
                    "managed-by": "passdeployer",
                    "service.id": "svc-1",
                },
                environment={"MARIADB_ROOT_PASSWORD": "new"},
            )
        )


    def test_gunicorn_control_socket_uses_writable_tmpfs_runtime_directory(self):
        config = _config(
            read_only=True,
            start_command="gunicorn app:application --bind 0.0.0.0:8000",
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        service = spec["services"]["demo"]
        environment = dict(
            item.split("=", 1) for item in service["environment"]
        )

        self.assertEqual(environment["XDG_RUNTIME_DIR"], "/tmp")
        self.assertIn(
            {"target": "/tmp", "size": 64 * 1024 * 1024, "mode": 0o1777},
            service["tmpfs"],
        )

    def test_wrapped_gunicorn_can_use_the_default_xdg_runtime_directory(self):
        config = _config(
            start_command="python /app/start-server.py",
            dockerfile_template="FROM python:3.12\\nCMD [\"/app/entrypoint.sh\"]",
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        environment = dict(
            item.split("=", 1)
            for item in spec["services"]["demo"]["environment"]
        )

        self.assertEqual(environment["XDG_RUNTIME_DIR"], "/tmp")

    def test_gunicorn_runtime_preserves_explicit_xdg_runtime_dir(self):
        config = _config(
            start_command="gunicorn app:application --bind 0.0.0.0:8000",
            environment={
                "APP_ENV": "production",
                "XDG_RUNTIME_DIR": "/run/my-app",
            },
        )
        spec = compile_compose_service(config, image_ref="demo:r1")
        environment = dict(
            item.split("=", 1)
            for item in spec["services"]["demo"]["environment"]
        )

        self.assertEqual(environment["XDG_RUNTIME_DIR"], "/run/my-app")

    def test_wrapped_or_non_gunicorn_runtime_gets_writable_xdg_runtime_directory(self):
        # The actual image ENTRYPOINT may launch Gunicorn from a script, so
        # detection based only on the stored start command is insufficient.
        config = _config(start_command="python app.py")
        spec = compile_compose_service(config, image_ref="demo:r1")
        service = spec["services"]["demo"]
        environment = dict(
            item.split("=", 1)
            for item in service["environment"]
        )

        self.assertEqual(environment["XDG_RUNTIME_DIR"], "/tmp")
        self.assertIn(
            {"target": "/tmp", "size": 64 * 1024 * 1024, "mode": 0o1777},
            service["tmpfs"],
        )
