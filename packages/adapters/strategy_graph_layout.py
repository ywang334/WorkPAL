"""Compact, obstacle-aware diagram routing without an external layout service."""

import heapq
from itertools import pairwise


def layout(diagram):
    columns = min(3, len(diagram.nodes))
    nodes = [
        {
            "id": node.id,
            "label": node.label,
            "x": 45 + i % columns * 320,
            "y": 45 + i // columns * 205,
            "width": 245,
            "height": 100,
        }
        for i, node in enumerate(diagram.nodes)
    ]
    width = max(n["x"] + n["width"] for n in nodes) + 60
    height = max(n["y"] + n["height"] for n in nodes) + 65
    boxes = [(n["x"] - 12, n["y"] - 12, n["x"] + 257, n["y"] + 112) for n in nodes]
    xs = sorted(
        {
            18,
            width - 18,
            *(v for a, _, c, _ in boxes for v in (a, c)),
            *(n["x"] + 122.5 for n in nodes),
        }
    )
    ys = sorted(
        {
            18,
            height - 18,
            *(v for _, b, _, d in boxes for v in (b, d)),
            *(n["y"] + 50 for n in nodes),
        }
    )

    # Multiple lanes separate edges within each free corridor.
    xs = sorted({*xs, *((a + b) / 2 for a, b in pairwise(xs) if b - a > 28)})
    ys = sorted({*ys, *((a + b) / 2 for a, b in pairwise(ys) if b - a > 28)})

    def clear(a, b):
        if a[0] == b[0]:
            return not any(
                x1 < a[0] < x2 and max(min(a[1], b[1]), y1) < min(max(a[1], b[1]), y2)
                for x1, y1, x2, y2 in boxes
            )
        return not any(
            y1 < a[1] < y2 and max(min(a[0], b[0]), x1) < min(max(a[0], b[0]), x2)
            for x1, y1, x2, y2 in boxes
        )

    links = {}
    for i, x in enumerate(xs):
        for j, y in enumerate(ys):
            if any(a < x < c and b < y < d for a, b, c, d in boxes):
                continue
            links[x, y] = [
                (xs[ii], ys[jj])
                for ii, jj in ((i - 1, j), (i + 1, j), (i, j - 1), (i, j + 1))
                if 0 <= ii < len(xs) and 0 <= jj < len(ys) and clear((x, y), (xs[ii], ys[jj]))
            ]

    def ports(n):
        x, y, w, h = (n[k] for k in ("x", "y", "width", "height"))
        return [
            ((x - 12, y + h / 2), (x, y + h / 2), 0),
            ((x + w + 12, y + h / 2), (x + w, y + h / 2), 0),
            ((x + w / 2, y - 12), (x + w / 2, y), 1),
            ((x + w / 2, y + h + 12), (x + w / 2, y + h), 1),
        ]

    used, label_positions, edges = {}, [], []
    lookup = {n["id"]: n for n in nodes}
    for index, edge in enumerate(diagram.edges, 1):
        source, target = lookup[edge.source], lookup[edge.target]
        starts, goals = ports(source), ports(target)
        goal_ports = {point: (boundary, direction) for point, boundary, direction in goals}
        distance, parent, origin, queue = {}, {}, {}, []
        for point, boundary, direction in starts:
            state = point, direction
            distance[state], parent[state], origin[state] = 0, None, boundary
            heapq.heappush(queue, (0, state))
        winner, best_cost = None, float("inf")
        while queue:
            cost, state = heapq.heappop(queue)
            if cost != distance[state] or cost > best_cost:
                continue
            point, previous_direction = state
            if point in goal_ports:
                final_cost = cost + 45 * (previous_direction != goal_ports[point][1])
                # A self-loop must actually travel around its own box.
                if final_cost < best_cost and (source != target or parent[state] is not None):
                    winner, best_cost = state, final_cost
            for following in links[point]:
                direction = int(point[0] == following[0])
                segment = tuple(sorted((point, following)))
                next_cost = (
                    cost
                    + abs(point[0] - following[0])
                    + abs(point[1] - following[1])
                    + 45 * (direction != previous_direction)
                    + used.get(segment, 0) * 60
                )
                next_state = following, direction
                if next_cost < distance.get(next_state, float("inf")):
                    distance[next_state], parent[next_state] = next_cost, state
                    origin[next_state] = origin[state]
                    heapq.heappush(queue, (next_cost, next_state))
        if winner is None:
            raise ValueError("No diagram route between validated nodes")
        path, state = [], winner
        while state is not None:
            path.append(state[0])
            state = parent[state]
        path.reverse()
        for a, b in pairwise(path):
            segment = tuple(sorted((a, b)))
            used[segment] = used.get(segment, 0) + 1
        path = [origin[winner], *path, goal_ports[winner[0]][0]]
        points = [path[0]]
        for i, point in enumerate(path[1:-1], 1):
            before, after = path[i - 1], path[i + 1]
            if not (before[0] == point[0] == after[0] or before[1] == point[1] == after[1]):
                points.append(point)
        points.append(path[-1])
        candidates = [
            (
                a[0] + (b[0] - a[0]) * fraction,
                a[1] + (b[1] - a[1]) * fraction,
                abs(a[0] - b[0]) + abs(a[1] - b[1]),
            )
            for a, b in pairwise(points)
            for fraction in (0.5, 0.25, 0.75)
        ]
        label = max(
            candidates,
            key=lambda p: (
                p[2] - sum(100 for x, y in label_positions if abs(p[0] - x) + abs(p[1] - y) < 40)
            ),
        )[:2]
        label_positions.append(label)
        edges.append(
            {
                "source": edge.source,
                "target": edge.target,
                "label": f"E{index}",
                "points": points,
                "label_at": label,
            }
        )
    return {
        "nodes": nodes,
        "edges": edges,
        "font_size": 18,
        "edge_font_size": 16,
        "width": width,
        "height": height,
    }
