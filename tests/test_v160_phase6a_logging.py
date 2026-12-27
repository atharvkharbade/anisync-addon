import tests  # noqa: F401  isort: skip

import ast
import unittest
from pathlib import Path

ROOT_CALLS = {
    "basicConfig", "critical", "debug", "error", "exception", "fatal", "info", "log", "warn", "warning",
    "getLogger", "Logger", "RootLogger",
}
BOOTSTRAP_CALLS = {
    "get_logger": {"logging.getLogger(f'anisync.{area}')"},
    "setup_logging": {
        "logging.getLogger()", "logging.getLogger('pymongo.command')",
        "logging.getLogger(name)", "logging.getLogger('uvicorn.access')",
    },
}


def logging_violations(tree, *, bootstrap=False):
    modules = {"logging"}
    direct_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "logging")
        elif isinstance(node, ast.ImportFrom) and node.module == "logging":
            direct_imports.update(alias.asname or alias.name for alias in node.names if alias.name in ROOT_CALLS)
            if any(alias.name == "*" for alias in node.names):
                yield node

    calls = {node.func for node in ast.walk(tree) if isinstance(node, ast.Call)}
    exemptions = set()
    if bootstrap:
        for function in tree.body:
            if isinstance(function, ast.FunctionDef) and function.name in BOOTSTRAP_CALLS:
                exemptions.update(
                    node.func for node in ast.walk(function)
                    if isinstance(node, ast.Call) and ast.unparse(node) in BOOTSTRAP_CALLS[function.name]
                )

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in direct_imports:
            yield node
        if not isinstance(node, ast.Attribute) or not isinstance(node.value, ast.Name):
            continue
        if node.value.id not in modules or node.attr not in ROOT_CALLS:
            continue
        if node in exemptions or (node.attr in {"Logger", "RootLogger"} and node not in calls):
            continue
        yield node


class TestApplicationLoggers(unittest.TestCase):
    def test_application_loggers_use_get_logger(self):
        app = Path(__file__).resolve().parents[1] / "app"
        violations = [
            f"{path.relative_to(app)}:{node.lineno}"
            for path in sorted(app.rglob("*.py"))
            for node in logging_violations(ast.parse(path.read_text()), bootstrap=path == app / "lib/log.py")
        ]
        self.assertEqual([], violations)

    def test_detector_catches_aliases_and_logger_references(self):
        tree = ast.parse(
            "import logging as logs\nfrom logging import getLogger as make, info as emit\n"
            "logs.warning('root')\nmake(__name__)\nemit('root')\nlogs.getLogger('anisync')\n"
            "get = logs.getLogger\nget('app')\n"
        )
        self.assertEqual([3, 4, 5, 6, 7], sorted(node.lineno for node in logging_violations(tree)))
