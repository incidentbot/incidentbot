"""
Every direct ``requests`` call in incidentbot must pass ``timeout=``.

Without one, a stalled upstream (Phare, Statuspage, Zoom, Slack file
downloads, ...) blocks the handling thread indefinitely.
"""
import ast
from pathlib import Path

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "request"}


def test_all_requests_calls_set_a_timeout():
    package = Path(__file__).resolve().parents[1] / "incidentbot"
    missing = []
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "requests"
                and node.func.attr in HTTP_METHODS
                and not any(kw.arg == "timeout" for kw in node.keywords)
            ):
                missing.append(f"{path.relative_to(package.parent)}:{node.lineno}")
    assert not missing, "requests calls without timeout: " + ", ".join(missing)
