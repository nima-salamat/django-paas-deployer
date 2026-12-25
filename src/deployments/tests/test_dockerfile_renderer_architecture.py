from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _source(*parts: str) -> str:
    return ROOT.joinpath(*parts).read_text(encoding="utf-8")


def test_framework_renderer_implementations_are_outside_the_legacy_facade():
    facade = _source("core", "dockerfile.py")
    for renderer in (
        "_render_django",
        "_render_flask_or_python",
        "_render_node_family",
        "_render_php",
        "_render_generic",
    ):
        assert f"def {renderer}(" not in facade


def test_renderer_modules_do_not_import_the_legacy_facade():
    for module in ("common.py", "python.py", "node.py", "php.py", "generic.py"):
        source = _source("core", "dockerfile_renderers", module)
        assert "from ..dockerfile import" not in source
        assert "from .dockerfile import" not in source


def test_legacy_renderer_names_are_reexported_from_their_new_modules():
    from deployments.core import dockerfile
    from deployments.core.dockerfile_renderers import generic, node, php, python

    assert dockerfile._render_django is python._render_django
    assert dockerfile._render_flask_or_python is python._render_flask_or_python
    assert dockerfile._render_node_family is node._render_node_family
    assert dockerfile._render_php is php._render_php
    assert dockerfile._render_generic is generic._render_generic
