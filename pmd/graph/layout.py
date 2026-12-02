"""Deterministic column layout and SVG for GitHub work and its links."""

from __future__ import annotations

from collections import defaultdict, deque
from html import escape
from typing import NamedTuple
from urllib.parse import urlsplit

NODE_WIDTH = 216
NODE_HEIGHT = 58
ITEM_LABEL_LIMIT = 25  # Fits between the node's margins at 12px monospace.
COLUMN_STEP = 390
ROW_STEP = 104
PADDING = 24
LEFT_TARGET = {"CLOSES", "DEPENDS_ON", "STACKED_ON"}
COLUMN_PRIORITY = {"CLOSES": 0, "PARENT_OF": 1, "DEPENDS_ON": 2, "STACKED_ON": 2}
STATE_ICON = {"OPEN": "○", "IDLE": "○", "MERGED": "●", "CLOSED": "●", "CONFLICT": "⚡", "NEEDS_YOU": "⚑",
              "PR_OPEN": "⇄", "READY_TO_MERGE": "✓", "WAITING_REVIEW": "⧗", "CHECKS_FAILING": "✕",
              "AGENT_WORKING": "⟳", "NEW_INPUT": "✎", "DRAFT": "◌", "NEW": "○", "IN_WORK": "⟳",
              "NOT_FOR_AGENT": "◌"}


class Layout(NamedTuple):
    positions: dict
    width: int
    height: int


def _node_key(node):
    return (node.get("repository", "").casefold(), node.get("number", 0), node.get("kind", ""), repr(node["id"]))


def _components(nodes, adjacent):
    remaining = set(nodes)
    for key in sorted(nodes, key=lambda key: _node_key(nodes[key])):
        if key not in remaining:
            continue
        component = {key}
        remaining.remove(key)
        pending = [key]
        while pending:
            for other in adjacent[pending.pop()] & remaining:
                remaining.remove(other)
                component.add(other)
                pending.append(other)
        yield component


def _columns(component, constraints, order):
    """Ignore a constraint that would make the left-to-right relation cyclic."""
    right = defaultdict(set)
    incoming = dict.fromkeys(component, 0)

    def reaches(start, target):
        pending, visited = [start], set()
        while pending:
            key = pending.pop()
            if key == target:
                return True
            if key not in visited:
                visited.add(key)
                pending.extend(right[key] - visited)
        return False

    for left, target in constraints:
        if left in component and target not in right[left] and not reaches(target, left):
            right[left].add(target)
            incoming[target] += 1
    pending = deque(sorted((key for key in component if not incoming[key]), key=order))
    columns = dict.fromkeys(component, 0)
    while pending:
        left = pending.popleft()
        for target in sorted(right[left], key=order):
            columns[target] = max(columns[target], columns[left] + 1)
            incoming[target] -= 1
            if incoming[target] == 0:
                pending.append(target)
    return columns


def layout(nodes, links, *, selected=None, one_step=True):
    """Place selected nodes plus their one-step neighbours, returning top-left positions and SVG size."""
    nodes = {node["id"]: node for node in nodes}
    included = set(nodes) if selected is None else set(selected) & nodes.keys()
    links = [edge for edge in links if edge["source"] in nodes and edge["target"] in nodes]
    if one_step and selected is not None:
        neighbours = {key for edge in links if {edge["source"], edge["target"]} & included
                      for key in (edge["source"], edge["target"])}
        included.update(neighbours)
    nodes = {key: nodes[key] for key in included}

    def order(key):
        return _node_key(nodes[key])

    adjacent = defaultdict(set)
    constraints = {}
    for edge in links:
        a, b = edge["source"], edge["target"]
        if a not in nodes or b not in nodes:
            continue
        adjacent[a].add(b)
        adjacent[b].add(a)
        kind = edge["kind"]
        if kind in COLUMN_PRIORITY:
            pair = (b, a) if kind in LEFT_TARGET else (a, b)
            priority = COLUMN_PRIORITY[kind]
            constraints[pair] = min(priority, constraints.get(pair, priority))
    constraints = sorted(constraints, key=lambda pair: (constraints[pair], order(pair[0]), order(pair[1])))
    components = list(_components(nodes, adjacent))
    components.sort(key=lambda keys: max((nodes[key].get("changed_at", "") for key in keys if nodes[key].get("owner")),
                                         default=""), reverse=True)
    positions = {}
    y = PADDING
    width = 2 * PADDING
    for component in components:
        columns = _columns(component, constraints, order)
        by_column = defaultdict(list)
        for key in sorted(component, key=order):
            by_column[columns[key]].append(key)
        col_numbers = sorted(by_column)
        row_numbers = {key: i for keys in by_column.values() for i, key in enumerate(keys)}

        def barycentre(key, neighbour_column):
            ranks = [row_numbers[other] for other in adjacent[key] if columns[other] == neighbour_column]
            return (sum(ranks) / len(ranks) if ranks else float("inf"), order(key))

        for pass_columns, delta in ((col_numbers[1:], -1), (reversed(col_numbers[:-1]), 1)):
            for col in pass_columns:
                keys = by_column[col]
                keys.sort(key=lambda key: barycentre(key, col + delta))
                row_numbers.update({key: i for i, key in enumerate(keys)})
        for key in sorted(component, key=lambda key: (columns[key], row_numbers[key], order(key))):
            positions[key] = (PADDING + columns[key] * COLUMN_STEP, y + row_numbers[key] * ROW_STEP)
        y += max(len(keys) for keys in by_column.values()) * ROW_STEP
        width = max(width, 2 * PADDING + NODE_WIDTH + col_numbers[-1] * COLUMN_STEP)
    height = y + PADDING - (ROW_STEP - NODE_HEIGHT if positions else 0)
    return Layout(positions, width, height)


def _safe_url(value):
    if not value or any(ch.isspace() or ord(ch) < 32 for ch in value) or "\\" in value:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if value.startswith("/") and not value.startswith("//") or parts.scheme == "https" and parts.hostname in ("github.com", "api.github.com"):
        return escape(value, quote=True)
    return ""


def _anchor(url, markup, *, label=""):
    href = _safe_url(url)
    name = f' aria-label="{escape(label, quote=True)}"' if label else ""
    return f'<a href="{href}"{name}>{markup}</a>' if href else markup


def _short(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def render_svg(nodes, links, drawing=None):
    """Render an SVG whose classes allow the page theme to style nodes and links."""
    nodes, links = list(nodes), list(links)
    drawing = drawing or layout(nodes, links)
    positions, width, height = drawing
    marks = [
        f'<svg xmlns="http://www.w3.org/2000/svg" class="work-graph" role="group" aria-label="Work graph" '
        f'width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<defs><marker id="work-graph-arrow" viewBox="0 0 9 8" refX="9" refY="4" markerWidth="9" markerHeight="8" '
        'orient="auto"><path d="M0 0 L9 4 L0 8 Z" fill="context-stroke"/></marker>'
        '<clipPath id="work-graph-label"><rect x="14" width="188" height="58"/></clipPath></defs>',
    ]
    pairs = defaultdict(list)
    for edge in sorted(links, key=lambda e: (repr(e["source"]), repr(e["target"]), e["kind"],
                                             e.get("read_by", ""), e.get("src_url") or e.get("source_url") or "")):
        a, b = edge["source"], edge["target"]
        if a in positions and b in positions and a != b:
            pairs[tuple(sorted((a, b), key=repr))].append(edge)
    for edges in pairs.values():
        for index, edge in enumerate(edges):
            (x1, y1), (x2, y2) = positions[edge["source"]], positions[edge["target"]]
            offset = (index - (len(edges) - 1) / 2) * 10
            if x1 == x2:
                x1 = x2 = x1 + NODE_WIDTH // 2 + offset
                y1, y2 = (y1 + NODE_HEIGHT, y2) if y1 < y2 else (y1, y2 + NODE_HEIGHT)
            else:
                x1, x2 = (x1 + NODE_WIDTH, x2) if x1 < x2 else (x1, x2 + NODE_WIDTH)
                y1 += NODE_HEIGHT // 2 + offset
                y2 += NODE_HEIGHT // 2 + offset
            label = escape(edge["kind"]) + (" ᴹ" if edge.get("read_by") == "MODEL" else "")
            css = escape(edge["kind"].lower().replace("_", "-"), quote=True)
            stroke = ' stroke-width="3"' if edge["kind"] in ("DEPENDS_ON", "STACKED_ON") else ""
            if edge["kind"] == "REFERENCES":
                stroke = ' stroke-dasharray="5 4"'
            markup = (f'<g class="graph-edge graph-edge-{css}"><path d="M{x1} {y1} L{x2} {y2}" fill="none" '
                      f'stroke="currentColor"{stroke} marker-end="url(#work-graph-arrow)"/>'
                      f'<text x="{(x1+x2)/2}" y="{(y1+y2)/2-4}" text-anchor="middle">{label}</text></g>')
            marks.append(_anchor(edge.get("src_url") or edge.get("source_url"), markup))
    for node in sorted(nodes, key=_node_key):
        if node["id"] not in positions:
            continue
        x, y = positions[node["id"]]
        kind = node["kind"]
        owner = " graph-node-owner" if node.get("owner") else ""
        colour = f' graph-project-{escape(node["colour"].lower(), quote=True)}' if node.get("colour") and owner else ""
        css = f'graph-node graph-node-{escape(kind.lower(), quote=True)}{owner}{colour}'
        radius = {"ISSUE": NODE_HEIGHT // 2, "GATE": 4}.get(kind, 9)
        repo = node.get("repository", "")
        if kind in ("PR", "ISSUE"):
            number = f"#{node['number']}"
            full_ref = repo + number
            first_line = _short(repo.rsplit("/", 1)[-1], max(1, ITEM_LABEL_LIMIT - len(number))) + number
        else:
            full_ref = (node.get("url") or "") if kind == "OUTSIDE" else repo
            first_line = _short(full_ref, ITEM_LABEL_LIMIT)
        title = node.get("title") or ""
        accessible_label = " · ".join(part for part in (full_ref, title) if part)
        status = node.get("state") or ""
        state_word = "Open" if status == "IDLE" else status.replace("_", " ").capitalize()
        lines = [first_line] if kind == "OUTSIDE" else [
            first_line, _short(title, ITEM_LABEL_LIMIT),
            _short(f"{STATE_ICON.get(status, '·')} {state_word}", ITEM_LABEL_LIMIT) if status else ""]
        attrs = (' stroke-dasharray="5 4"' if kind == "OUTSIDE" else "") + (' stroke-width="3"' if owner else "")
        markup = (f'<g class="{css}" role="group" transform="translate({x} {y})"><title>{escape(accessible_label)}</title>'
                  f'<rect width="{NODE_WIDTH}" height="{NODE_HEIGHT}" rx="{radius}" '
                  f'fill="var(--graph-node-fill, Canvas)" stroke="currentColor"{attrs}/>')
        markup += "".join(f'<text class="graph-node-line-{i}" x="14" y="{16 + i * 16}" clip-path="url(#work-graph-label)">{escape(line)}</text>'
                          for i, line in enumerate(lines) if line)
        marks.append(_anchor(node.get("href") or node.get("url"), markup + "</g>", label=accessible_label))
    return "\n".join([*marks, "</svg>"])
