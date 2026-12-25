from deployments.core.dockerfile import (
    _apply_operator_apt_mirror,
    _apply_operator_python_mirror,
    _normalize_dockerfile_healthcheck_syntax,
)
from deployments.core.exceptions import DeploymentValidationError


def test_normalize_compose_cmd_shell_healthcheck_to_dockerfile_cmd():
    source = (
        "FROM wordpress:7.1.2-php8.3-apache\n"
        "HEALTHCHECK --interval=5s --timeout=5s CMD-SHELL test -f /tmp/ready\n"
    )

    assert _normalize_dockerfile_healthcheck_syntax(source) == (
        "FROM wordpress:7.1.2-php8.3-apache\n"
        "HEALTHCHECK --interval=5s --timeout=5s CMD test -f /tmp/ready\n"
    )


def test_normalize_healthcheck_leaves_cmd_form_unchanged():
    source = "HEALTHCHECK --retries=3 CMD [\"curl\", \"-f\", \"http://127.0.0.1/\"]\n"
    assert _normalize_dockerfile_healthcheck_syntax(source) == source



def test_managed_python_mirror_refreshes_stale_index_and_all_stages():
    source = (
        "FROM python:3.11-slim AS builder\n"
        "ENV PIP_INDEX_URL=https://mirror-pypi.runflare.com/simple\n"
        "RUN pip install -i https://mirror-pypi.runflare.com/simple --no-cache-dir pip\n"
        "RUN pip install -i https://mirror-pypi.runflare.com/simple --trusted-host $(echo https://mirror-pypi.runflare.com/simple | sed -E 's|https?://([^/]+).*|\\1|') wheel\n"
        "RUN pip install --no-cache-dir pipenv\n"
        "FROM python:3.11-slim AS runtime\n"
        "RUN pip install --index-url=https://old.example/simple wheel\n"
        "echo 'PassDeployer: configured PyPI mirror failed; retrying pip from https://pypi.org/simple' >&2\n"
        "pip install -i https://pypi.org/simple --no-cache-dir wheel\n"
    )

    rendered = _apply_operator_python_mirror(
        source,
        "https://packages.example/simple",
    )

    assert "runflare" not in rendered
    assert "trusted-host $(echo https://packages.example/simple" in rendered
    assert "old.example" not in rendered
    assert "-i https://packages.example/simple" in rendered
    assert "--index-url=https://packages.example/simple" in rendered
    assert "pip install -i https://pypi.org/simple" in rendered
    assert rendered.count(
        'ENV PIP_INDEX_URL="https://packages.example/simple"'
    ) == 2
    assert "RUN pip install --no-cache-dir pipenv" in rendered


def test_managed_python_mirror_rejects_non_http_urls_and_newlines():
    for value in ("file:///tmp/pypi", "https://example.com/simple\nRUN echo unsafe"):
        try:
            _apply_operator_python_mirror(
                "FROM python:3.11-slim\nRUN pip install wheel\n",
                value,
            )
        except DeploymentValidationError:
            continue
        raise AssertionError(f"unsafe mirror accepted: {value!r}")



def test_managed_python_build_replaces_stale_apt_sources():
    source = (
        "FROM python:3.11-slim\n"
        "RUN rm -f /etc/apt/sources.list.d/*.sources "
        "&& printf '%s\\\\n' "
        "'deb http://deb.debian.org/debian/ trixie main' "
        "'deb http://deb.debian.org/debian/ trixie-updates main' "
        "> /etc/apt/sources.list && apt-get update\n"
    )

    rendered = _apply_operator_apt_mirror(
        source,
        "http://apt-mirror.example/debian/",
    )

    assert "deb http://apt-mirror.example/debian/ trixie main" in rendered
    assert "deb http://apt-mirror.example/debian/ trixie-updates main" in rendered
    assert "deb http://deb.debian.org/debian/" not in rendered



def test_managed_python_apt_mirror_leaves_dockerfile_unchanged_when_empty():
    source = "FROM python:3.11-slim\\nRUN apt-get update\\n"
    assert _apply_operator_apt_mirror(source, "") == source


def test_django_template_includes_mysqlclient_build_prerequisites():
    from core.global_settings.config import Config

    apt_install = Config.django.split("apt-get install", 1)[1].split(
        "&& rm -rf /var/lib/apt/lists/*", 1
    )[0]

    assert "pkg-config" in apt_install
    assert "default-libmysqlclient-dev" in apt_install


def test_dockerfile_strategy_families_follow_registered_platform_plugins():
    from deployments.core.dockerfile_strategies import (
        DjangoDockerfileStrategy,
        FastAPIDockerfileStrategy,
        FlaskDockerfileStrategy,
        GenericDockerfileStrategy,
        LaravelDockerfileStrategy,
        NodeDockerfileStrategy,
        PHPDockerfileStrategy,
        PythonDockerfileStrategy,
        strategy_for_platform,
    )

    assert isinstance(strategy_for_platform("django"), DjangoDockerfileStrategy)
    assert isinstance(strategy_for_platform("python"), PythonDockerfileStrategy)
    assert isinstance(strategy_for_platform("flask"), FlaskDockerfileStrategy)
    assert isinstance(strategy_for_platform("fastapi"), FastAPIDockerfileStrategy)
    assert isinstance(strategy_for_platform("nextjs"), NodeDockerfileStrategy)
    assert isinstance(strategy_for_platform("spa"), NodeDockerfileStrategy)
    assert isinstance(strategy_for_platform("php"), PHPDockerfileStrategy)
    assert isinstance(strategy_for_platform("laravel"), LaravelDockerfileStrategy)
    assert isinstance(strategy_for_platform("generic"), GenericDockerfileStrategy)
