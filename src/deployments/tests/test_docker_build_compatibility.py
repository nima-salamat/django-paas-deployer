import io
import tarfile

import docker
import pytest

from deployments.core.manager import client_manager, image_manager


def _empty_tar():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w"):
        pass
    stream.seek(0)
    return stream


class _FakeSlot:
    def __init__(self, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def assert_owned(self):
        return None


class _FakeImages:
    def __init__(self):
        self.image = type(
            "FakeImage",
            (),
            {
                "id": "sha256:0123456789abcdef",
                "attrs": {"RepoDigests": ["test/repo@sha256:digest"], "Config": {"Labels": {}}},
            },
        )()

    def get(self, ref):
        return self.image


class _FakeDockerClient:
    def __init__(self, api):
        self.api = api
        self.images = _FakeImages()
        self.closed = False

    def ping(self):
        return True

    def version(self):
        return {
            "Version": "29.0.0",
            "ApiVersion": "1.52",
            "MinAPIVersion": "1.40",
            "Os": "linux",
            "Arch": "amd64",
        }

    def close(self):
        self.closed = True


class _UnsupportedBuildOption(docker.errors.APIError):
    @property
    def status_code(self):
        return 400

    def __str__(self):
        return self.args[0] if self.args else "unsupported build option"


def _patch_image_client(monkeypatch, clients):
    iterator = iter(clients)

    def factory(*args, **kwargs):
        return next(iterator)

    monkeypatch.setattr(client_manager, "get_docker_client", factory)
    monkeypatch.setattr(image_manager, "BuildSlot", _FakeSlot)


def test_docker_client_uses_api_version_negotiation(monkeypatch):
    created = []

    class FakeDockerClient:
        def __init__(self, **kwargs):
            created.append(kwargs)

        def ping(self):
            return True

        def close(self):
            return None

    monkeypatch.setattr(client_manager.docker, "DockerClient", FakeDockerClient)
    monkeypatch.setattr(client_manager, "retry_with_backoff", lambda *args, **kwargs: args[0]())

    client_manager.reset_docker_client()
    client_manager.get_docker_client(
        "unix:///var/run/docker.sock",
        cluster="test-cluster",
    )

    assert created
    assert created[0]["version"] == "auto"
    client_manager.reset_docker_client()


def test_revision_build_files_are_materialized_safely(tmp_path):
    files = {
        "passdeployer-wordpress-entrypoint.sh": "#!/bin/sh\necho ready\n",
        "nested/helper.txt": "hello\n",
    }

    image_manager._materialize_build_files(str(tmp_path), files)

    assert (tmp_path / "passdeployer-wordpress-entrypoint.sh").read_text() == "#!/bin/sh\necho ready\n"
    assert (tmp_path / "nested" / "helper.txt").read_text() == "hello\n"


def test_revision_build_files_reject_unsafe_paths(tmp_path):
    with pytest.raises(image_manager.ImageBuildError):
        image_manager._materialize_build_files(
            str(tmp_path),
            {"../escape.txt": "nope"},
        )


def test_build_falls_back_when_engine_rejects_optional_build_controls(monkeypatch):
    class FakeApi:
        def __init__(self):
            self.calls = []

        def build(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                def fail_before_stream():
                    raise _UnsupportedBuildOption("unsupported container_limits parameter")
                    yield  # pragma: no cover
                return fail_before_stream()
            return iter([{"aux": {"ID": "sha256:0123456789abcdef"}}])

        def tag(self, *args, **kwargs):
            return True

    api = FakeApi()
    client = _FakeDockerClient(api)
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )
    image.create()

    assert len(api.calls) == 2
    assert "container_limits" in api.calls[0]
    assert "shmsize" in api.calls[0]
    assert "container_limits" not in api.calls[1]
    assert "shmsize" not in api.calls[1]
    assert "network_mode" not in api.calls[0]
    assert "network_mode" not in api.calls[1]

def test_build_sends_full_repository_and_tag_to_docker_api(monkeypatch):
    class FakeApi:
        def __init__(self):
            self.calls = []

        def build(self, **kwargs):
            self.calls.append(kwargs)
            return iter([{"aux": {"ID": "sha256:0123456789abcdef"}}])

        def tag(self, *args, **kwargs):
            return True

    api = FakeApi()
    client = _FakeDockerClient(api)
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "app/example-service",
        "20261008",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )
    image.create()

    assert api.calls
    assert api.calls[0]["tag"] == "app/example-service:20261008"





def test_docker_api_error_surfaces_daemon_explanation_as_user_message(monkeypatch):
    class FakeApi:
        def build(self, **kwargs):
            def fail_before_stream():
                response = type("Response", (), {"status_code": 400, "reason": "Bad Request", "url": "/build"})()
                error = docker.errors.APIError(
                    "Bad Request",
                    response=response,
                    explanation='dockerfile parse error on line 2: Unknown type "CMD-SHELL" in HEALTHCHECK (try CMD)',
                )
                raise error
                yield  # pragma: no cover
            return fail_before_stream()

    api = FakeApi()
    client = _FakeDockerClient(api)
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nHEALTHCHECK CMD-SHELL true",
        _empty_tar(),
    )

    with pytest.raises(image_manager.DockerClientError) as exc_info:
        image.create()

    assert 'Unknown type "CMD-SHELL"' in exc_info.value.user_message
    assert exc_info.value.details["docker_explanation"].startswith("dockerfile parse error")
    assert exc_info.value.details["http_status"] == 400
    assert exc_info.value.recoverable is False


def test_transient_registry_stream_error_keeps_retryability_and_root_cause(monkeypatch):
    message = (
        "Error from registry: UNKNOWN: Get "
        "https://registry.example/v2/runtime/manifests/latest: "
        "connection reset by peer"
    )

    class FakeApi:
        def build(self, **kwargs):
            return iter([{"error": message}])

    client = _FakeDockerClient(FakeApi())
    _patch_image_client(monkeypatch, [client])
    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM registry.example/runtime:latest\nCMD [\"true\"]",
        _empty_tar(),
    )

    with pytest.raises(image_manager.ImageBuildError) as exc_info:
        image.create()

    assert exc_info.value.recoverable is True
    assert exc_info.value.code == "TRANSIENT_REGISTRY_BUILD_ERROR"
    assert exc_info.value.technical_message == "Docker build stream failed."
    assert message not in repr(exc_info.value.details)
    assert exc_info.value.details["build_error_message"] == "Docker build stream reported an error."
    assert exc_info.value.details["registry_error_code"] == "UNKNOWN"

def test_http_400_build_request_is_retried_with_minimal_profile(monkeypatch):
    class FakeApi:
        def __init__(self):
            self.calls = []

        def build(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                def fail_before_stream():
                    response = type("Response", (), {"status_code": 400, "reason": "Bad Request", "url": "/build"})()
                    error = docker.errors.APIError("Bad parameter", response=response)
                    raise error
                    yield  # pragma: no cover
                return fail_before_stream()
            return iter([{"aux": {"ID": "sha256:0123456789abcdef"}}])

        def tag(self, *args, **kwargs):
            return True

    api = FakeApi()
    client = _FakeDockerClient(api)
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )
    image.create()

    assert len(api.calls) == 2
    assert "container_limits" in api.calls[0]
    assert "shmsize" in api.calls[0]
    assert "container_limits" not in api.calls[1]
    assert "shmsize" not in api.calls[1]

def test_transient_build_transport_failure_refreshes_client_once(monkeypatch):
    class FailingApi:
        def __init__(self):
            self.calls = 0

        def build(self, **kwargs):
            self.calls += 1
            def fail_before_stream():
                raise ConnectionError("connection reset by peer")
                yield  # pragma: no cover
            return fail_before_stream()

    class WorkingApi:
        def __init__(self):
            self.calls = 0

        def build(self, **kwargs):
            self.calls += 1
            return iter([{"aux": {"ID": "sha256:0123456789abcdef"}}])

        def tag(self, *args, **kwargs):
            return True

    first = _FakeDockerClient(FailingApi())
    second = _FakeDockerClient(WorkingApi())
    _patch_image_client(monkeypatch, [first, second])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )
    image.create()

    assert first.api.calls == 1
    assert second.api.calls == 1
    assert first.closed is True


def test_build_failure_from_stream_is_not_retried_as_transport_failure(monkeypatch):
    class FakeApi:
        def __init__(self):
            self.calls = 0

        def build(self, **kwargs):
            self.calls += 1
            return [{"error": "Dockerfile syntax error"}]

    api = FakeApi()
    client = _FakeDockerClient(api)
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )

    with pytest.raises(image_manager.ImageBuildError) as exc_info:
        image.create()

    assert api.calls == 1
    assert exc_info.value.details["docker_api_reached"] is True


def test_docker_diagnostics_report_client_and_server_api_versions():
    api = type("Api", (), {"_version": "1.52"})()
    client = type(
        "Client",
        (),
        {
            "api": api,
            "version": lambda self: {
                "Version": "29.0.0",
                "ApiVersion": "1.52",
                "MinAPIVersion": "1.40",
                "Os": "linux",
                "Arch": "amd64",
            },
        },
    )()

    result = client_manager.docker_client_diagnostics(client, include_version=True)

    assert result["sdk_version"]
    assert result["client_api_version"] == "1.52"
    assert result["server_version"] == "29.0.0"
    assert result["server_api_version"] == "1.52"
    assert result["server_min_api_version"] == "1.40"


def test_generator_build_request_errors_are_recovered_before_stream(monkeypatch):
    class FakeApi:
        def __init__(self):
            self.calls = []

        def build(self, **kwargs):
            self.calls.append(kwargs)
            def fail_before_stream():
                raise _UnsupportedBuildOption("unsupported shmsize parameter")
                yield  # pragma: no cover
            if len(self.calls) == 1:
                return fail_before_stream()
            return iter([{"aux": {"ID": "sha256:0123456789abcdef"}}])

        def tag(self, *args, **kwargs):
            return True

    api = FakeApi()
    client = _FakeDockerClient(api)
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )

    image.create()

    assert len(api.calls) == 2
    assert "shmsize" in api.calls[0]
    assert "shmsize" not in api.calls[1]


def test_generator_transport_error_is_retried_before_stream(monkeypatch):
    class FailingApi:
        def build(self, **kwargs):
            def fail_before_stream():
                raise ConnectionError("connection reset by peer")
                yield  # pragma: no cover
            return fail_before_stream()

    class WorkingApi:
        def build(self, **kwargs):
            return iter([{"aux": {"ID": "sha256:0123456789abcdef"}}])

        def tag(self, *args, **kwargs):
            return True

    first = _FakeDockerClient(FailingApi())
    second = _FakeDockerClient(WorkingApi())
    _patch_image_client(monkeypatch, [first, second])

    image = image_manager.Image(
        "test/repo",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
    )
    image.create()

    assert first.closed is True


def test_catalog_dockerhub_from_references_use_operator_mirror():
    from deployments.core.dockerfile import _rewrite_dockerhub_from_references

    dockerfile = (
        "FROM wordpress:7.1.2-php8.5-apache\n"
        "FROM --platform=linux/amd64 alpine:3.20 AS builder\n"
        "FROM ghcr.io/example/runtime:1\n"
        "FROM registry.internal:5000/private/runtime:1\n"
        "FROM scratch\n"
        "FROM $BASE_IMAGE\n"
    )

    rendered, rewritten = _rewrite_dockerhub_from_references(
        dockerfile,
        "mirror.example",
    )

    assert rewritten == [
        "wordpress:7.1.2-php8.5-apache",
        "alpine:3.20",
    ]
    assert "FROM mirror.example/wordpress:7.1.2-php8.5-apache\n" in rendered
    assert "FROM --platform=linux/amd64 mirror.example/alpine:3.20 AS builder\n" in rendered
    assert "FROM ghcr.io/example/runtime:1\n" in rendered
    assert "FROM registry.internal:5000/private/runtime:1\n" in rendered
    assert "FROM scratch\n" in rendered
    assert "FROM $BASE_IMAGE\n" in rendered


def test_catalog_dockerhub_from_rewrite_skips_empty_and_invalid_mirrors():
    from deployments.core.dockerfile import _rewrite_dockerhub_from_references

    dockerfile = "FROM wordpress:latest\n"

    assert _rewrite_dockerhub_from_references(dockerfile, "") == (dockerfile, [])
    assert _rewrite_dockerhub_from_references(
        dockerfile,
        "https://mirror.example/path",
    ) == (dockerfile, [])


def test_build_stream_error_does_not_persist_arbitrary_stream_content(monkeypatch):
    secret = "private-build-secret-123"
    message = (
        "unexpected status from HEAD request to "
        "https://registry-1.docker.io/v2/library/wordpress/manifests/test?token="
        f"{secret}: 403 Forbidden"
    )

    class FakeApi:
        def build(self, **kwargs):
            return iter([{"stream": f"failed with token={secret}"}, {"error": message}])

        def tag(self, *args, **kwargs):
            return True

    client = _FakeDockerClient(FakeApi())
    _patch_image_client(monkeypatch, [client])
    image = image_manager.Image(
        "app/wordpress",
        "test",
        "FROM mirror.example/wordpress:test",
        _empty_tar(),
    )

    with pytest.raises(image_manager.ImageBuildError) as exc_info:
        image.create()

    assert exc_info.value.technical_message == "Docker build stream failed."
    assert exc_info.value.details["technical_message"] == "Docker build stream failed."
    assert exc_info.value.details["build_error_message"] == "Docker build stream reported an error."
    assert "build_log" not in exc_info.value.details
    assert secret not in repr(exc_info.value.details)


def test_dockerfile_generator_mirrors_only_catalog_managed_images(monkeypatch):
    from types import SimpleNamespace

    from deployments.core import dockerfile as dockerfile_module

    monkeypatch.setattr(
        dockerfile_module,
        "_resolve_docker_registry_mirror",
        lambda: "mirror.example",
    )
    generator = dockerfile_module.DockerfileGenerator()
    dockerfile = "FROM wordpress:7.1.2-php8.5-apache\n"

    catalog_config = SimpleNamespace(
        runtime_options={"catalog_managed": True},
        entry_point=None,
        port=None,
        base_images={},
    )
    catalog_result = generator.render(
        platform="docker",
        dockerfile_template=dockerfile,
        tar_stream=_empty_tar(),
        config=catalog_config,
    )
    assert catalog_result == "FROM mirror.example/wordpress:7.1.2-php8.5-apache\n"

    tenant_config = SimpleNamespace(
        runtime_options={},
        entry_point=None,
        port=None,
        base_images={},
    )
    tenant_result = generator.render(
        platform="docker",
        dockerfile_template=dockerfile,
        tar_stream=_empty_tar(),
        config=tenant_config,
    )
    assert tenant_result == dockerfile


def test_no_cache_application_rebuild_removes_only_the_replaced_dangling_image(monkeypatch):
    old_id = "sha256:old-application-image"
    new_id = "sha256:new-application-image"
    target_ref = "app/example-service:v1"

    class FakeImage:
        def __init__(self, image_id, tags):
            self.id = image_id
            self.tags = list(tags)
            self.attrs = {
                "RepoTags": list(tags),
                "RepoDigests": [],
                "Config": {"Labels": {}},
            }

    old_image = FakeImage(old_id, [target_ref])
    new_image = FakeImage(new_id, [])

    class FakeImages:
        def __init__(self):
            self.by_id = {old_id: old_image, new_id: new_image}
            self.by_ref = {target_ref: old_image}
            self.removals = []

        def get(self, ref):
            if ref in self.by_id:
                return self.by_id[ref]
            if ref in self.by_ref:
                return self.by_ref[ref]
            raise image_manager.ImageNotFound(ref)

        def remove(self, ref, force=False):
            self.removals.append((ref, force))
            self.by_id.pop(ref, None)

        def tag_new(self, image_id, repository, tag):
            ref = f"{repository}:{tag}"
            previous = self.by_ref.get(ref)
            if previous is not None and previous.id != image_id:
                previous.tags = ["<none>:<none>"]
                previous.attrs["RepoTags"] = ["<none>:<none>"]
            image = self.by_id[image_id]
            image.tags = [ref]
            image.attrs["RepoTags"] = [ref]
            self.by_ref[ref] = image

    class FakeApi:
        def __init__(self):
            self.images = None

        def build(self, **kwargs):
            return iter([{"aux": {"ID": new_id}}])

        def tag(self, image_id, repository, tag, force=False):
            self.images.tag_new(image_id, repository, tag)
            return True

    api = FakeApi()
    client = _FakeDockerClient(api)
    images = FakeImages()
    client.images = images
    api.images = images
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "app/example-service",
        "v1",
        "FROM alpine\nCMD [\"true\"]",
        _empty_tar(),
        build_options={"no_cache": True},
    )
    built = image.create()

    assert built.id == new_id
    assert images.removals == [(old_id, False)]


def test_no_cache_base_runtime_build_never_removes_existing_base_image(monkeypatch):
    old_id = "sha256:old-base-image"
    new_id = "sha256:new-base-image"
    target_ref = "paas-base/python-slim:3.11-r1"

    class FakeImage:
        def __init__(self, image_id, tags):
            self.id = image_id
            self.tags = list(tags)
            self.attrs = {
                "RepoTags": list(tags),
                "RepoDigests": [],
                "Config": {"Labels": {}},
            }

    old_image = FakeImage(old_id, [target_ref])
    new_image = FakeImage(new_id, [])

    class FakeImages:
        def __init__(self):
            self.by_id = {old_id: old_image, new_id: new_image}
            self.by_ref = {target_ref: old_image}
            self.removals = []

        def get(self, ref):
            if ref in self.by_id:
                return self.by_id[ref]
            if ref in self.by_ref:
                return self.by_ref[ref]
            raise image_manager.ImageNotFound(ref)

        def remove(self, ref, force=False):
            self.removals.append((ref, force))
            self.by_id.pop(ref, None)

        def tag_new(self, image_id, repository, tag):
            ref = f"{repository}:{tag}"
            previous = self.by_ref.get(ref)
            if previous is not None and previous.id != image_id:
                previous.tags = []
                previous.attrs["RepoTags"] = []
            image = self.by_id[image_id]
            image.tags = [ref]
            image.attrs["RepoTags"] = [ref]
            self.by_ref[ref] = image

    class FakeApi:
        def __init__(self):
            self.images = None

        def build(self, **kwargs):
            return iter([{"aux": {"ID": new_id}}])

        def tag(self, image_id, repository, tag, force=False):
            self.images.tag_new(image_id, repository, tag)
            return True

    api = FakeApi()
    client = _FakeDockerClient(api)
    images = FakeImages()
    client.images = images
    api.images = images
    _patch_image_client(monkeypatch, [client])

    image = image_manager.Image(
        "paas-base/python-slim",
        "3.11-r1",
        "FROM python:3.11-slim\nCMD [\"python\"]",
        _empty_tar(),
        build_options={"no_cache": True},
        build_scope="base_image",
    )
    image.create()

    assert images.removals == []
