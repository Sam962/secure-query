"""The approved join path between two tables, from the catalog's join keys.

A row filter on one table reaches the others along this path. If two shortest paths exist the
relationship is ambiguous (billing or support rep?), and nothing picks one silently.
"""

from __future__ import annotations

from collections import deque

from secure_query.kernel.catalog import Catalog, JoinKey

_Edge = tuple[str, JoinKey]  # (neighbour table, key)


def _graph(catalog: Catalog) -> dict[str, list[_Edge]]:
    graph: dict[str, list[_Edge]] = {}
    for jk in catalog.join_keys:
        if jk.left_table == jk.right_table:
            continue  # a table reaches itself without a join
        graph.setdefault(jk.left_table, []).append((jk.right_table, jk))
        graph.setdefault(jk.right_table, []).append((jk.left_table, jk))
    return graph


def _bfs(
    graph: dict[str, list[_Edge]], starts: set[str] | list[str]
) -> tuple[dict[str, int], dict[str, int], dict[str, tuple[str, JoinKey]]]:
    """Shortest-path BFS from one or more starts. `count[t] > 1` means ambiguous."""
    dist = {t: 0 for t in starts}
    count = {t: 1 for t in starts}
    parent: dict[str, tuple[str, JoinKey]] = {}
    queue = deque(sorted(starts))
    while queue:
        node = queue.popleft()
        for nxt, key in graph.get(node, []):
            if nxt not in dist:
                dist[nxt] = dist[node] + 1
                count[nxt] = count[node]
                parent[nxt] = (node, key)
                queue.append(nxt)
            elif dist[nxt] == dist[node] + 1:
                count[nxt] += count[node]
    return dist, count, parent


def approved_path(catalog: Catalog, start: str, target: str) -> list[tuple[str, str, JoinKey]] | None:
    """The unique shortest join path start → target as (from, to, key) steps.

    None when target is unreachable. Raises ValueError when two shortest paths
    exist: never pick a relationship silently.
    """
    graph = _graph(catalog)
    dist, count, parent = _bfs(graph, {start})
    if target not in dist:
        return None
    if count[target] > 1:
        raise ValueError(f"more than one approved join path from {start} to {target}")
    path = []
    node = target
    while node != start:
        prev, key = parent[node]
        path.append((prev, node, key))
        node = prev
    return list(reversed(path))
