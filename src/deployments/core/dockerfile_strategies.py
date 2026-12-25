"""Framework-family strategies for Dockerfile rendering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class DockerfileRenderContext:
    platform: str
    template: str
    archive: Any
    config: Any = None
    logger: Any = None


class DockerfileStrategy(Protocol):
    def render(self, context: DockerfileRenderContext) -> str: ...


class PythonDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        from .dockerfile import _render_django, _render_flask_or_python

        if context.platform == "django":
            return _render_django(
                context.template, context.archive, context.config, context.logger
            )
        return _render_flask_or_python(
            context.platform, context.template, context.archive,
            context.config, context.logger,
        )


class NodeDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        from .dockerfile import _render_node_family

        return _render_node_family(
            context.platform, context.template, context.archive,
            context.config, context.logger,
        )


class PHPDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        from .dockerfile import _render_php

        return _render_php(
            context.template, context.archive, context.config, context.logger
        )


class GenericDockerfileStrategy:
    def render(self, context: DockerfileRenderContext) -> str:
        from .dockerfile import _render_generic

        return _render_generic(
            context.platform, context.template, context.archive,
            context.config, context.logger,
        )


_STRATEGIES = {
    "python": PythonDockerfileStrategy(),
    "node": NodeDockerfileStrategy(),
    "php": PHPDockerfileStrategy(),
    "generic": GenericDockerfileStrategy(),
}


def strategy_for_platform(platform: str) -> DockerfileStrategy:
    from .platforms.registry import PlatformRegistry

    family = PlatformRegistry.dockerfile_family_for(platform)
    return _STRATEGIES.get(family, _STRATEGIES["generic"])
