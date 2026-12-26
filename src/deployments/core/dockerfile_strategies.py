"""Platform-registry-driven Dockerfile rendering strategies."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Protocol
from .dockerfile_renderers.generic import _render_generic
from .dockerfile_renderers.node import _render_node_family
from .dockerfile_renderers.php import _render_php
from .dockerfile_renderers.python import _render_django, _render_flask_or_python

@dataclass(frozen=True)
class DockerfileRenderContext:
    platform: str
    template: str
    archive: Any
    config: Any = None
    logger: Any = None

class DockerfileStrategy(Protocol):
    def render(self, context: DockerfileRenderContext) -> str: ...

class DjangoDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        return _render_django(context.template, context.archive, context.config, context.logger)

class PythonDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        return _render_flask_or_python(context.platform, context.template, context.archive, context.config, context.logger)

class FlaskDockerfileStrategy(PythonDockerfileStrategy):
    """Flask uses the shared Python renderer but remains separately registered."""

class FastAPIDockerfileStrategy(PythonDockerfileStrategy):
    """FastAPI uses the shared Python renderer but remains separately registered."""

class NodeDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        return _render_node_family(context.platform, context.template, context.archive, context.config, context.logger)

class PHPDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        return _render_php(context.template, context.archive, context.config, context.logger)

class LaravelDockerfileStrategy(PHPDockerfileStrategy):
    """Laravel uses PHP rendering with app-root and frontend build handling."""

class GenericDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        return _render_generic(context.platform, context.template, context.archive, context.config, context.logger)

_STRATEGIES = {
    "django": DjangoDockerfileStrategy(),
    "python": PythonDockerfileStrategy(),
    "flask": FlaskDockerfileStrategy(),
    "fastapi": FastAPIDockerfileStrategy(),
    "node": NodeDockerfileStrategy(),
    "php": PHPDockerfileStrategy(),
    "laravel": LaravelDockerfileStrategy(),
    "generic": GenericDockerfileStrategy(),
}

def strategy_for_platform(platform: str) -> DockerfileStrategy:
    from .platforms.registry import PlatformRegistry
    family = PlatformRegistry.dockerfile_family_for(platform)
    return _STRATEGIES.get(family, _STRATEGIES["generic"])
