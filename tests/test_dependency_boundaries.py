"""Offline architecture checks for newly extracted boundaries, not legacy layers."""
import ast
from importlib.util import resolve_name
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "backend" / "app"


def imports(path):
    """Resolve relative imports and include imported members (including aliases)."""
    parts = path.relative_to(ROOT).with_suffix("").parts
    package = ".".join(parts[:-1])
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = resolve_name("." * node.level + module, package)
            yield module
            yield from (f"{module}.{alias.name}" for alias in node.names)


def private_scheduler_calls(source):
    """Catch direct, aliased and getter-returned scheduler private calls."""
    tree = ast.parse(source)
    names = {"scheduler", "get_scheduler"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if "scheduler" in alias.name.lower():
                    names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if "scheduler" in alias.name.lower():
                    names.add(alias.asname or alias.name.split(".")[0])

    def references_scheduler(node):
        return any(isinstance(part, ast.Name) and (
            part.id in names or "scheduler" in part.id.lower()
        ) for part in ast.walk(node))

    # Follow local aliases as well as scheduler = get_scheduler().
    changed = True
    while changed:
        before = set(names)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                if references_scheduler(node.value):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    for target in targets:
                        if isinstance(target, ast.Name):
                            names.add(target.id)
        changed = before != names
    return [node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr.startswith("_")
            and (references_scheduler(node.func.value)
                 or node.func.attr in {"_start_task", "_stop_task"})]


class DependencyBoundaryTests(unittest.TestCase):
    def run_isolated(self, code):
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, capture_output=True,
            text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_domain_is_standard_library_only(self):
        paths = list((APP / "domain").rglob("*.py"))
        self.assertTrue(paths)
        for path in paths:
            for module in imports(path):
                with self.subTest(path=path.name, dependency=module):
                    self.assertIn(module.split(".")[0], sys.stdlib_module_names)

    def test_application_has_no_fastapi_or_concrete_scheduler(self):
        paths = list((APP / "application").rglob("*.py"))
        self.assertTrue(paths)
        for path in paths:
            for module in imports(path):
                with self.subTest(path=path.name, dependency=module):
                    self.assertNotIn(module.split(".")[0], {"fastapi", "starlette", "apscheduler"})
                    self.assertFalse(module == "backend.app.tasks" or module.startswith("backend.app.tasks."))
                    self.assertNotIn("scheduler", module.lower())

    def test_recovery_imports_endpoints_not_login_service(self):
        dependencies = set(imports(APP / "services" / "session_recovery.py"))
        self.assertIn("backend.app.infrastructure.railway.endpoints", dependencies)
        self.assertFalse(any("login_service" in item or "LoginService" in item
                             for item in dependencies))

    def test_order_imports_train_from_domain_not_query_service(self):
        dependencies = set(imports(APP / "services" / "order_service.py"))
        self.assertIn("backend.app.domain.railway.TrainInfo", dependencies)
        self.assertFalse(any("query_service" in item for item in dependencies))

    def test_api_tasks_never_calls_private_scheduler_methods(self):
        source = (APP / "api" / "tasks.py").read_text(encoding="utf-8")
        self.assertEqual(private_scheduler_calls(source), [])

    def test_scheduler_call_detector_catches_aliases_and_getters(self):
        cases = (
            "scheduler._start_task(1)",
            "get_scheduler()._stop_task(1)",
            "from x import get_scheduler as get_runtime\nruntime = get_runtime()\nruntime._private(1)",
            "from x import scheduler as runtime\nother = runtime\nother._private(1)",
        )
        for source in cases:
            with self.subTest(source=source):
                self.assertTrue(private_scheduler_calls(source))
        self.assertEqual(private_scheduler_calls("service._save_session()"), [])

    def test_endpoint_module_is_independent(self):
        for module in imports(APP / "infrastructure" / "railway" / "endpoints.py"):
            self.assertIn(module.split(".")[0], sys.stdlib_module_names)

    def test_import_recovery_does_not_load_login_config_or_crypto(self):
        self.run_isolated("""
import sys
from backend.app.services import session_recovery
for name in ('backend.app.services.login_service', 'backend.app.services.query_service',
             'backend.app.services.order_service', 'backend.app.core.config',
             'backend.app.utils.sm4'):
    assert name not in sys.modules, name
""")

    def test_service_package_is_lazy_and_public_exports_still_work(self):
        self.run_isolated("""
import sys
import backend.app.services as services
assert services.__all__ == ['LoginService', 'QueryService', 'OrderService']
for name in ('login_service', 'query_service', 'order_service'):
    assert 'backend.app.services.' + name not in sys.modules
assert set(services.__all__).issubset(dir(services))
try:
    services.unknown_service
except AttributeError:
    pass
else:
    raise AssertionError('unknown export must raise AttributeError')
from backend.app.services import LoginService, QueryService, OrderService
from backend.app.services.login_service import LoginService as DirectLogin
from backend.app.services.query_service import QueryService as DirectQuery
from backend.app.services.order_service import OrderService as DirectOrder
assert (LoginService, QueryService, OrderService) == (DirectLogin, DirectQuery, DirectOrder)
assert services.LoginService is LoginService
""")

    def test_query_compatibility_and_login_constant_aliases(self):
        from backend.app.domain.railway import Station, TrainInfo
        from backend.app.infrastructure.railway import endpoints
        from backend.app.services import login_service, order_service, query_service

        self.assertIs(query_service.Station, Station)
        self.assertIs(query_service.TrainInfo, TrainInfo)
        self.assertIs(order_service.TrainInfo, TrainInfo)
        station = Station("北京", "BJP", "beijing", "bj")
        self.assertEqual(station.city, "")
        train = TrainInfo(*([""] * 11), can_buy=False, train_date="2027-01-02")
        self.assertEqual(train.to_dict()["second_seat"], "--")
        self.assertFalse(train.to_dict()["can_buy"])
        for name, value in vars(endpoints).items():
            if name.isupper():
                with self.subTest(constant=name):
                    self.assertEqual(getattr(login_service.LoginService, name), value)


if __name__ == "__main__":
    unittest.main()
