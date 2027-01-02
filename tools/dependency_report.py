#!/usr/bin/env python3
"""Report backend static imports without importing application code.

Includes imports inside functions and TYPE_CHECKING blocks. Dynamic imports,
implicit package initialization and runtime object relationships are excluded.
"""
import ast
from collections import Counter
from importlib.util import resolve_name
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / 'backend' / 'app'


def build_graph():
    modules = {}
    for path in sorted(APP.rglob('*.py')):
        parts = list(path.relative_to(ROOT / 'backend').with_suffix('').parts)
        if parts[-1] == '__init__':
            parts.pop()
        modules['.'.join(parts)] = path
    graph = {name: set() for name in modules}
    external = Counter()
    for name, path in modules.items():
        package = name if path.name == '__init__.py' else name.rpartition('.')[0]
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            candidates = []
            if isinstance(node, ast.Import):
                candidates = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ''
                if node.level:
                    base = resolve_name('.' * node.level + base, package)
                candidates = [base] + [base + '.' + alias.name for alias in node.names]
            for candidate in candidates:
                target = candidate
                while target and target not in modules:
                    target = target.rpartition('.')[0]
                if target:
                    if target != name:
                        graph[name].add(target)
                elif candidate and candidate.split('.')[0] != 'app':
                    # Count only module roots, not imported symbol candidates.
                    if isinstance(node, ast.Import) or candidate == base:
                        external[candidate.split('.')[0]] += 1
    return graph, external


def cycles(graph):
    """Tarjan SCCs; only multi-module components represent import cycles."""
    serial = 0
    indices, low = {}, {}
    stack, active, result = [], set(), []

    def visit(node):
        nonlocal serial
        indices[node] = low[node] = serial
        serial += 1
        stack.append(node)
        active.add(node)
        for target in sorted(graph[node]):
            if target not in indices:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in active:
                low[node] = min(low[node], indices[target])
        if low[node] == indices[node]:
            component = []
            while True:
                item = stack.pop()
                active.remove(item)
                component.append(item)
                if item == node:
                    break
            if len(component) > 1:
                result.append(sorted(component))

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return sorted(result)


def main():
    graph, external = build_graph()
    inbound = Counter(target for edges in graph.values() for target in edges)
    report = {
        'scope': 'backend/app/**/*.py; explicit static imports only',
        'module_count': len(graph),
        'edge_count': sum(map(len, graph.values())),
        'cycles': cycles(graph),
        'outbound_hotspots': sorted(
            [{'module': name, 'dependencies': len(edges)} for name, edges in graph.items()],
            key=lambda item: (-item['dependencies'], item['module']))[:10],
        'inbound_hotspots': [{'module': name, 'dependents': count}
                             for name, count in sorted(inbound.items(), key=lambda x: (-x[1], x[0]))[:10]],
        'external_import_roots': dict(sorted(external.items())),
        'edges': {name: sorted(edges) for name, edges in sorted(graph.items())},
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
