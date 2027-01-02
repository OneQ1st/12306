"""The static inventory must not execute application modules."""
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('dependency_report', ROOT / 'tools/dependency_report.py')
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


class DependencyReportTests(unittest.TestCase):
    def test_scc_detects_cycles_but_not_diamonds(self):
        self.assertEqual(report.cycles({'a': {'b', 'c'}, 'b': {'d'}, 'c': {'d'}, 'd': set()}), [])
        self.assertEqual(report.cycles({'a': {'b'}, 'b': {'a', 'c'}, 'c': set()}), [['a', 'b']])
        self.assertEqual(report.cycles({}), [])

    def test_relative_imports_and_isolated_domain_are_reported(self):
        graph, external = report.build_graph()
        self.assertIn('app.ports.task_runtime', graph['app.application.task_commands'])
        self.assertIn('app.domain.railway', graph['app.services.order_service'])
        self.assertEqual(graph['app.domain.railway'], set())
        self.assertIn('sqlalchemy', external)
        self.assertTrue(all(target in graph for edges in graph.values() for target in edges))


if __name__ == '__main__':
    unittest.main()
