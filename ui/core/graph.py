"""The contract knowledge graph: what is in scope, the filters, and the ECharts graph option.

A view is one client's documents, one document's contract family, or the whole portfolio, always extended by the
documents one relationship away so a family is never cut in half. Documents are drawn as nodes colored by type,
relationships as arrows from the citing document to the agreement it cites, and citations of agreements that were
not uploaded as red "cited, not uploaded" nodes, one per distinct citation.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from core import data
from core.charts import INK, MUTED, TYPE_COLORS

FOCUS_CLIENT = "Client"
FOCUS_DOCUMENT = "Document"
FOCUS_PORTFOLIO = "Portfolio"
FOCUS_OPTIONS = [FOCUS_CLIENT, FOCUS_DOCUMENT, FOCUS_PORTFOLIO]

CLIENT_CATEGORY = "Client"
CITATION_CATEGORY = "Cited, not uploaded"
CLIENT_COLOR = "#4C32DF"
CITATION_COLOR = "#D82D41"
LINK_COLORS = {
    data.LINK_MATCHED: "#7A7062",
    data.LINK_AMBIGUOUS: "#D69A00",
    data.LINK_UNRESOLVED: CITATION_COLOR,
}
_STATUS_RANK = {data.LINK_MATCHED: 0, data.LINK_AMBIGUOUS: 1, data.LINK_UNRESOLVED: 2}
CLIENT_LINK_COLOR = "#CFC7BA"
_SIZES = {"ROOT": 46, "CHILD": 30, "STANDALONE": 34}
_FOCUS_SIZE = 58
# How strongly a link pulls its two nodes together in the layout.
_PULL_PARENT, _PULL_CITATION, _PULL_OTHER, _PULL_CLIENT = 1.0, 0.9, 0.5, 0.35


@dataclass(frozen=True)
class Filters:
    types: tuple[str, ...] = ()  # empty shows every type
    relationships: tuple[str, ...] = ()  # empty shows every relationship
    min_confidence: float = 0.0
    citations: bool = True
    versions: bool = True
    clients: bool = True
    labels: bool = False
    highlight: str = ""


@dataclass(frozen=True)
class NodeRef:
    kind: str  # "document", "client" or "citation"
    key: str  # document_id, client_label or citation_key


@dataclass(frozen=True)
class LinkRef:
    kind: str  # "relationship" or "client"
    key: str  # relationship_id, or the document_id a client link points to


@dataclass
class GraphView:
    spec: dict[str, Any]
    nodes: list[NodeRef]
    links: list[LinkRef]
    docs: pd.DataFrame  # documents drawn
    rels: pd.DataFrame  # relationships drawn, to documents and to citations
    citations: pd.DataFrame  # one row per "cited, not uploaded" node
    focus_id: str | None
    core_ids: frozenset[str]
    filtered_out: int  # documents in scope hidden by the filters


# ------------------------------------------------------------------ scope
def client_options(docs: pd.DataFrame) -> list[str]:
    """Clients with the most documents first; documents without a client last."""
    counts = docs.groupby("client_label").size()
    named = sorted((c for c in counts.index if c != data.NO_CLIENT), key=lambda c: (-counts[c], c))
    return named + ([data.NO_CLIENT] if data.NO_CLIENT in counts.index else [])


def document_options(docs: pd.DataFrame) -> tuple[list[str], int]:
    """Document labels in alphabetical order, and the position of the largest family's root."""
    if docs.empty:
        return [], 0
    options = sorted(docs["doc_option"], key=str.lower)
    roots = docs[docs["family_role"].eq("ROOT")]
    best = (roots if len(roots) else docs).sort_values(["family_size", "doc_option"], ascending=[False, True])
    return options, options.index(best["doc_option"].iloc[0])


def scope(docs: pd.DataFrame, rels: pd.DataFrame, focus: str, selection: str | None
          ) -> tuple[set[str], set[str], str | None]:
    """(documents in view, documents the view is about, focus document) for a focus and its selection."""
    focus_id = None
    if focus == FOCUS_CLIENT:
        core = docs[docs["client_label"] == selection]
    elif focus == FOCUS_DOCUMENT:
        chosen = docs[docs["doc_option"] == selection]
        if chosen.empty:
            core = chosen
        else:
            doc = chosen.iloc[0]
            focus_id = str(doc["document_id"])
            core = docs[(docs["root_document_id"] == doc["root_document_id"]) & (docs["side"] == doc["side"])]
    else:
        core = docs
    core_ids = set(core["document_id"])
    near = rels[rels["from_document_id"].isin(core_ids) | rels["to_document_id"].isin(core_ids)]
    ids = core_ids | set(near["from_document_id"]) | set(near["to_document_id"].dropna())
    return ids & set(docs["document_id"]), core_ids, focus_id


def view_key(prefix: str, *parts: Any) -> str:
    """A widget key that changes with the graph's contents, so a new graph starts without a stale selection."""
    digest = hashlib.sha1(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()[:12]
    return f"{prefix}_{digest}"


def layout_key(filters: Filters) -> dict[str, Any]:
    """The filters that change which nodes and links are drawn (labels and highlighting only restyle them)."""
    values = asdict(filters)
    values.pop("labels")
    values.pop("highlight")
    return values


# ------------------------------------------------------------------ tooltips
def _esc(value: Any) -> str:
    # ECharts reads {...} in a formatter as a placeholder.
    return html.escape(str(value)).replace("{", "&#123;").replace("}", "&#125;")


def _muted(text: str) -> str:
    return f'<span style="opacity:0.7">{text}</span>'


def _tooltip(*lines: str) -> dict[str, str]:
    body = "<br/>".join(line for line in lines if line)
    return {"formatter": f'<div style="max-width:340px;white-space:normal;line-height:1.45">{body}</div>'}


def _date(value: Any) -> str:
    return value.strftime("%d %b %Y") if hasattr(value, "strftime") else "no date"


def _doc_tooltip(doc: pd.Series) -> dict[str, str]:
    issues = len(doc["issues"])
    status = doc["status"] + (f" · {issues} review item{'s' if issues != 1 else ''}" if issues else "")
    return _tooltip(
        f"<b>{_esc(doc['display_name'])}</b>",
        _muted(_esc(f"{doc['type_label']} · {doc['side_label']} · {doc['role_label']}")),
        f"Client: {_esc(doc['client_label'])}",
        f"Effective {_esc(_date(doc['agreement_effective_date']))} · {_esc(doc['execution_label'])}",
        _esc(status),
        "" if doc["is_latest_version"] else _muted("Superseded by a later version"),
    )


def _link_tooltip(rel: pd.Series) -> dict[str, str]:
    target = rel["to_name"] if isinstance(rel["to_name"], str) else f"{rel['citation']} (not uploaded)"
    confidence = rel["link_confidence"]
    scored = f" · {confidence:.0%} confidence" if pd.notna(confidence) else ""
    return _tooltip(
        f"<b>{_esc(rel['from_name'])}</b>",
        f"{_esc(rel['relationship_label'].lower())} <b>{_esc(target)}</b>",
        _muted(_esc(f"{rel['status']} · {rel['method_label']}{scored}")),
    )


# ------------------------------------------------------------------ layout
# The graph is laid out in screen pixels on a frame the size of the graph panel's chart (on a 1600 px wide window)
# less the series margins. Invisible anchors pin the frame's corners, so ECharts draws the layout 1:1 instead of
# stretching or squeezing it to fill the chart: nodes keep their spacing and their labels keep their room.
CHART_HEIGHT = 624
_MARGINS = {"top": 44, "bottom": 40, "left": 8, "right": 8}
FRAME_WIDTH = 600.0
FRAME_HEIGHT = float(CHART_HEIGHT - _MARGINS["top"] - _MARGINS["bottom"])
LABEL_WIDTH = 124  # node labels longer than this are truncated
_LABEL_DROP = 19.0  # the height a node label takes up below its node
_GAP = 10.0  # the least space between two nodes, labels included
_LABEL_FILL = 0.7  # the share of the frame nodes and their labels may cover
_GOLDEN_ANGLE = math.pi * (3 - math.sqrt(5))
# Relationship labels as the series' edgeLabel style draws them: 10 px text with 5 px padding either side, its
# bottom 5 px (ECharts' default distance) above the middle of the link, turned along the link.
_EDGE_FONT = 10.0
_EDGE_PADDING = 5.0
_EDGE_HALF_HEIGHT = 8.0
_EDGE_DISTANCE = 5.0
_CURVE_STEP = 0.4  # how much further each extra link between the same two nodes bends


def _label_half_width(text: str, font_size: float = 11.0) -> float:
    """Half a node label's width, roughly: the average glyph is a little over half the font size wide."""
    return min(len(text) * font_size * 0.56 + 4, LABEL_WIDTH) / 2


def _edge_label_half_width(text: str) -> float:
    """Half a relationship label's length along its arrow, padding included."""
    return len(text) * _EDGE_FONT * 0.58 / 2 + _EDGE_PADDING


def _seed_order(n: int, edges: tuple[tuple[int, int, float], ...], hub: int | None) -> list[int]:
    """Nodes breadth-first from the hub (or the best-connected node), one connected group after another, so nodes
    that are linked start out next to each other."""
    neighbours: list[list[int]] = [[] for _ in range(n)]
    for source, target, _ in edges:
        neighbours[source].append(target)
        neighbours[target].append(source)
    degree = [len(linked) for linked in neighbours]
    seen = [False] * n
    groups: list[list[int]] = []
    for start in ([hub] if hub is not None else []) + sorted(range(n), key=lambda i: -degree[i]):
        if seen[start]:
            continue
        seen[start] = True
        group = [start]
        for node in group:  # the group grows while it is walked
            for linked in sorted(neighbours[node], key=lambda i: -degree[i]):
                if not seen[linked]:
                    seen[linked] = True
                    group.append(linked)
        groups.append(group)
    groups.sort(key=lambda group: (group[0] != hub, -len(group)))
    return [node for group in groups for node in group]


def _fit_labels(extents: list[tuple[float, float, float]], priorities: list[float], gap: float) -> set[int]:
    """The nodes whose labels there is room for: the most important first, while nodes and labels cover at most
    `_LABEL_FILL` of the frame (force layouts pack loosely, so a fuller frame means labels on top of nodes)."""
    def area(extent: tuple[float, float, float], labelled: bool) -> float:
        half_width = max(extent[0], extent[2]) if labelled else extent[0]
        height = 2 * extent[1] + (_LABEL_DROP if labelled else 0.0)
        return (2 * half_width + gap) * (height + gap)

    used = sum(area(extent, False) for extent in extents)
    room = _LABEL_FILL * FRAME_WIDTH * FRAME_HEIGHT
    kept: set[int] = set()
    for i in sorted((i for i, e in enumerate(extents) if e[2] > 0), key=lambda i: -priorities[i]):
        extra = area(extents[i], True) - area(extents[i], False)
        if used + extra <= room or not kept:
            kept.add(i)
            used += extra
    return kept


def _box_is_clear(box: np.ndarray, boxes: np.ndarray, circles: np.ndarray, pad: float) -> bool:
    """Whether a box (centre, unit axis along, unit axis across, half length, half height) is at least `pad` from
    every circle (centre, radius) and every other box."""
    centre, along, across, half_along, half_across = box[:2], box[2:4], box[4:6], box[6], box[7]
    offset = circles[:, :2] - centre
    out_along = np.maximum(np.abs(offset @ along) - half_along, 0.0)
    out_across = np.maximum(np.abs(offset @ across) - half_across, 0.0)
    if (np.hypot(out_along, out_across) < circles[:, 2] + pad).any():
        return False
    # Two boxes overlap unless one of their four axes separates them.
    offset = boxes[:, :2] - centre
    other_along, other_across, other_half_along, other_half_across = (
        boxes[:, 2:4], boxes[:, 4:6], boxes[:, 6], boxes[:, 7])
    hit = np.ones(len(boxes), dtype=bool)
    for axis, half in ((along, half_along), (across, half_across)):
        reach = half + other_half_along * np.abs(other_along @ axis) + other_half_across * np.abs(other_across @ axis)
        hit &= np.abs(offset @ axis) < reach + pad
    for axes, halves in ((other_along, other_half_along), (other_across, other_half_across)):
        reach = halves + half_along * np.abs(axes @ along) + half_across * np.abs(axes @ across)
        hit &= np.abs(np.einsum("ij,ij->i", offset, axes)) < reach + pad
    return not hit.any()


def _fit_edge_labels(points: tuple[tuple[float, float], ...], extents: list[tuple[float, float, float]],
                     links: list[tuple[int, int, str, float]], pad: float = 2.0) -> dict[int, str]:
    """The links, in the order given, whose labels there is room for, each with the ECharts label position that
    has room. A label goes in the middle of its arrow, else near its start, else near its end, above the arrow or
    else below it; it must lie between the two nodes, inside the frame and clear of every node, node label and label
    placed before it. `links` are (source, target, label, curveness); boxes are worked out as ECharts draws them."""
    xy = np.asarray(points, dtype=float).reshape(-1, 2)
    ext = np.asarray(extents, dtype=float).reshape(-1, 3)
    round_node = ext[:, 0] <= ext[:, 1] + 0.5
    circles = np.column_stack([xy[round_node], ext[round_node, 1]])
    level = [1.0, 0.0, 0.0, 1.0]  # axes of a box that is not turned
    chips = [[x, y, *level, half_width, half_height]
             for (x, y), (half_width, half_height, _) in zip(xy[~round_node], ext[~round_node])]
    # A node label's text starts 4 px below its node and is about 15 px tall.
    labels = [[x, y + half_height + _LABEL_DROP / 2 + 2, *level, half_label, _LABEL_DROP / 2 - 2]
              for (x, y), (_, half_height, half_label) in zip(xy, ext) if half_label > 0]
    boxes = np.asarray(chips + labels, dtype=float).reshape(-1, 8)
    frame = np.array([FRAME_WIDTH / 2, FRAME_HEIGHT / 2]) + 6.0
    lift = _EDGE_DISTANCE + _EDGE_HALF_HEIGHT

    placed: dict[int, str] = {}
    for i, (source, target, text, curveness) in enumerate(links):
        start, end = xy[source], xy[target]
        chord = end - start
        length = float(np.hypot(*chord))
        half_along = _edge_label_half_width(text)
        # Between the two nodes. The line itself starts under the source node's centre and stops at the target's
        # edge, where the arrowhead is.
        visible = length - ext[source, 1] - ext[target, 1]
        if visible < 2 * half_along + 4:
            continue
        along = chord / length
        up = np.array([along[1], -along[0]])
        if up[1] > 0:
            up = -up
        drawn = length - ext[target, 1]
        spots = {"Middle": start + along * drawn / 2 + 0.5 * curveness * np.array([chord[1], -chord[0]])}
        if not curveness and visible >= 2 * (half_along + _EDGE_DISTANCE):
            spots["Start"] = start + along * (ext[source, 1] + _EDGE_DISTANCE + half_along)
            spots["End"] = start + along * (drawn - _EDGE_DISTANCE - half_along)
        for where, spot in spots.items():
            for side, centre in (("Top", spot + up * lift), ("Bottom", spot - up * lift)):
                reach = half_along * np.abs(along) + _EDGE_HALF_HEIGHT * np.abs(up)
                if (np.abs(centre) + reach > frame).any():
                    continue
                box = np.array([*centre, *along, *up, half_along, _EDGE_HALF_HEIGHT])
                if _box_is_clear(box, boxes, circles, pad):
                    placed[i] = f"inside{where}{side}"
                    boxes = np.vstack([boxes, box])
                    break
            if i in placed:
                break
    return placed


def _separate(pos: np.ndarray, half_width: np.ndarray, above: np.ndarray, below: np.ndarray, bounds: np.ndarray,
              hub: int | None, gap: float, rounds: int) -> None:
    """Push apart nodes whose boxes (symbol and label) overlap, each along the axis that needs the smaller move."""
    n = len(pos)
    order = np.arange(n)
    tie = np.sign(order[:, None] - order[None, :])  # which way two nodes at the same spot part
    reach_x = half_width[:, None] + half_width[None, :] + gap
    for _ in range(rounds):
        x, y = pos[:, 0], pos[:, 1]
        dx = x[:, None] - x[None, :]
        overlap_x = reach_x - np.abs(dx)
        top, bottom = y - above, y + below
        overlap_y = np.minimum(bottom[:, None], bottom[None, :]) - np.maximum(top[:, None], top[None, :]) + gap
        hit = (overlap_x > 0) & (overlap_y > 0)
        np.fill_diagonal(hit, False)
        if not hit.any():
            return
        middle = (top + bottom) / 2
        dy = middle[:, None] - middle[None, :]
        along_x = hit & (overlap_x <= overlap_y)
        along_y = hit & ~along_x
        pos[:, 0] += 0.45 * (np.where(dx == 0, tie, np.sign(dx)) * overlap_x * along_x).sum(axis=1)
        pos[:, 1] += 0.45 * (np.where(dy == 0, tie, np.sign(dy)) * overlap_y * along_y).sum(axis=1)
        if hub is not None:
            pos[hub] = 0.0
        np.clip(pos, bounds[0], bounds[1], out=pos)


@lru_cache(maxsize=64)
def _layout(extents: tuple[tuple[float, float, float], ...], edges: tuple[tuple[int, int, float], ...],
            hub: int | None, gap: float = _GAP, gravity: float = 2.0,
            rests: tuple[float, ...] = ()) -> tuple[tuple[float, float], ...]:
    """Node centres in pixels from the frame's centre (y grows downwards), identical for an identical graph.

    `extents` are each node's half width, half height and half label width (0 without a label); `edges` are
    (source, target, pull), and `rests` the length each edge would rather not be shorter than (a label on it needs
    the room), if any. A force-directed pass (Fruchterman-Reingold) finds the shape: nodes repel each other,
    links pull their ends together and a weak gravity keeps separate families in view. Labels make nodes wide, so the
    pass runs on a frame squeezed sideways, which spaces nodes further apart side by side than above each other. Then
    nodes whose boxes still overlap are pushed apart, labels first and symbols last. Every node stays inside the frame
    with room for its label; the `hub` stays at the centre.
    """
    n = len(extents)
    if n == 0:
        return ()
    ext = np.asarray(extents, dtype=float).reshape(n, 3)
    labelled = ext[:, 2] > 0
    half_width = np.maximum(ext[:, 0], ext[:, 2])
    above = ext[:, 1]
    below = above + np.where(labelled, _LABEL_DROP, 0.0)
    bounds = np.stack([
        np.column_stack([half_width - FRAME_WIDTH / 2, above - FRAME_HEIGHT / 2]),
        np.column_stack([FRAME_WIDTH / 2 - half_width, FRAME_HEIGHT / 2 - below]),
    ])
    bounds[1] = np.maximum(bounds[1], bounds[0])

    # Squeeze by how much wider than tall the boxes are, but only as far as the frame is crowded: a sparse graph has
    # room for its labels anyway and keeps its natural shape.
    boxes = (2 * half_width + gap) * (above + below + gap)
    crowding = float(np.clip((boxes.sum() / (FRAME_WIDTH * FRAME_HEIGHT) - 0.15) / 0.35, 0.0, 1.0))
    aspect = float(np.clip(np.mean((2 * half_width + gap) / (above + below + gap)), 1.0, 2.5))
    squeeze = 1.0 + (aspect - 1.0) * crowding
    stretch = np.array([squeeze, 1.0])
    squeezed = bounds / stretch
    usable = float(np.mean(np.prod(squeezed[1] - squeezed[0], axis=1)))
    k = min(0.85 * math.sqrt(max(usable, 1.0) / n), 120.0)  # the distance linked nodes settle at
    # Repulsion piles nodes against the frame unless a spring pulls each node to the centre: per axis, so the nodes
    # settle in an ellipse that fits the frame.
    half_frame = (squeezed[1] - squeezed[0]).mean(axis=0) / 2
    pull_in = gravity * math.sqrt(half_frame[0] * half_frame[1]) / half_frame

    rng = np.random.default_rng(int(hashlib.sha1(repr((extents, edges, hub)).encode()).hexdigest()[:8], 16))
    slots = np.arange(n)
    pos = np.empty((n, 2))
    pos[_seed_order(n, edges, hub)] = (
        np.column_stack([np.cos(slots * _GOLDEN_ANGLE), np.sin(slots * _GOLDEN_ANGLE)])
        * (0.55 * k * np.sqrt(slots + 0.5))[:, None]
    )
    pos += rng.normal(scale=0.05 * k, size=pos.shape)
    links = np.asarray(edges, dtype=float).reshape(-1, 3)
    source, target, pull = links[:, 0].astype(int), links[:, 1].astype(int), links[:, 2]
    # Squeezed like the frame: a link's rest length is measured on the frame as drawn.
    rest = (np.asarray(rests, dtype=float) if rests else np.zeros(len(links))) / squeeze

    steps = 300 if n <= 100 else 200
    temperature = 0.12 * FRAME_WIDTH / squeeze
    cooling = 0.01 ** (1 / steps)
    x, y = pos[:, 0], pos[:, 1]  # views: updating them updates pos
    for _ in range(steps):
        dx = x[:, None] - x[None, :]
        dy = y[:, None] - y[None, :]
        push = dx * dx + dy * dy
        np.fill_diagonal(push, np.inf)
        push = (k * k) / np.maximum(push, 1.0)
        move_x, move_y = (dx * push).sum(axis=1), (dy * push).sum(axis=1)
        if len(source):
            vx, vy = x[source] - x[target], y[source] - y[target]
            # Shorter than its rest length, a link pushes its ends apart instead of pulling them together.
            strength = (np.sqrt(vx * vx + vy * vy) - rest) * pull / k
            move_x += np.bincount(target, vx * strength, n) - np.bincount(source, vx * strength, n)
            move_y += np.bincount(target, vy * strength, n) - np.bincount(source, vy * strength, n)
        move_x -= x * pull_in[0]
        move_y -= y * pull_in[1]
        length = np.sqrt(move_x * move_x + move_y * move_y) + 1e-9
        step = np.minimum(length, temperature) / length
        x += move_x * step
        y += move_y * step
        if hub is not None:
            pos[hub] = 0.0
        np.clip(pos, squeezed[0], squeezed[1], out=pos)
        temperature *= cooling

    pos *= stretch
    _separate(pos, half_width, above, below, bounds, hub, gap, 150)
    _separate(pos, ext[:, 0], ext[:, 1], ext[:, 1], bounds, hub, min(gap, 4.0), 60)
    return tuple((round(float(x), 1), round(float(y), 1)) for x, y in pos)


# ------------------------------------------------------------------ graph
def build(docs: pd.DataFrame, rels: pd.DataFrame, focus: str, selection: str | None, filters: Filters) -> GraphView:
    in_scope, core_ids, focus_id = scope(docs, rels, focus, selection)
    scoped = docs[docs["document_id"].isin(in_scope)]
    keep = pd.Series(True, index=scoped.index)
    if filters.types:
        keep &= scoped["type_label"].isin(filters.types)
    if not filters.versions:
        keep &= scoped["is_latest_version"]
    if focus_id:
        keep |= scoped["document_id"].eq(focus_id)
    shown = scoped[keep].sort_values(["depth", "display_name"])
    shown_ids = set(shown["document_id"])

    links = rels[rels["from_document_id"].isin(shown_ids)]
    if filters.relationships:
        links = links[links["relationship_label"].isin(filters.relationships)]
    links = links[links["link_confidence"].isna() | (links["link_confidence"] >= filters.min_confidence)]
    to_docs = links[links["to_document_id"].isin(shown_ids) & links["status"].isin(
        [data.LINK_MATCHED, data.LINK_AMBIGUOUS])]
    to_citations = links[links["status"].eq(data.LINK_UNRESOLVED)] if filters.citations else links.iloc[0:0]
    drawn = pd.concat([to_docs, to_citations]).sort_values(["status", "relationship_label"])

    citations = (
        to_citations.groupby("citation_key", sort=True)
        .agg(citation=("citation", lambda s: max(s, key=len)), cited_by=("from_document_id", lambda s: sorted(set(s))),
             relationship=("relationship_label", "first"), title=("referenced_title", "first"),
             cited_type=("referenced_document_type", "first"), cited_date=("referenced_date", "first"),
             identifier=("referenced_identifier", "first"))
        .reset_index()
    )
    citations["count"] = citations["cited_by"].map(len)

    # The whole portfolio is dense: smaller nodes, compact client chips and less space between them.
    portfolio = focus == FOCUS_PORTFOLIO
    scale, gap = (0.6, 6.0) if portfolio else (1.0, _GAP)
    query = filters.highlight.strip().lower()

    type_names = [t for t in data.TYPE_ORDER if t in set(shown["type_label"])]
    client_names = sorted({c for c in shown["client_label"] if c != data.NO_CLIENT}) if filters.clients else []
    categories = [{"name": t, "itemStyle": {"color": TYPE_COLORS.get(t, MUTED)}} for t in type_names]
    if client_names:
        categories.append({"name": CLIENT_CATEGORY, "itemStyle": {"color": CLIENT_COLOR}})
    if len(citations):
        categories.append({"name": CITATION_CATEGORY, "itemStyle": {"color": CITATION_COLOR}})
    category_index = {c["name"]: i for i, c in enumerate(categories)}

    nodes: list[dict[str, Any]] = []
    refs: list[NodeRef] = []
    extents: list[tuple[float, float, float]] = []
    priorities: list[float] = []
    haystacks: list[str] = []
    position: dict[tuple[str, str], int] = {}

    def add(ref: NodeRef, node: dict[str, Any], haystack: str, extent: tuple[float, float, float],
            priority: float = 0.0) -> None:
        """Add a node. `extent` is its half width, half height and half label width (0 for no label below it);
        labels with a higher `priority` are kept first when there is not room for them all."""
        position[(ref.kind, ref.key)] = len(nodes)
        refs.append(ref)
        nodes.append(node)
        extents.append((round(float(extent[0]), 1), round(float(extent[1]), 1), round(float(extent[2]), 1)))
        priorities.append(priority)
        haystacks.append(haystack.lower())

    for client in client_names:
        short = data.short_company(client)
        font, height = (10, 22) if portfolio else (11, 30)
        width = int(min(max(len(short) * font * 0.6 + 26, 64 if portfolio else 86), 120 if portfolio else 210))
        add(NodeRef("client", client), {
            "id": f"client:{client}",
            "name": short,
            "category": category_index[CLIENT_CATEGORY],
            "symbol": "roundRect",
            "symbolSize": [width, height],
            "itemStyle": {"color": CLIENT_COLOR},
            "label": {"show": True, "position": "inside", "color": "#FFFFFF", "fontWeight": 600, "fontSize": font,
                      "width": width - 14, "overflow": "truncate"},
            "tooltip": _tooltip(f"<b>{_esc(client)}</b>", _muted("Client")),
        }, client, (width / 2, height / 2, 0))

    for doc in shown.itertuples(index=False):
        row = pd.Series(doc._asdict())
        is_focus = row["document_id"] == focus_id
        size = _FOCUS_SIZE if is_focus else _SIZES.get(row["family_role"], 32) * scale
        style: dict[str, Any] = {}
        if not row["is_latest_version"]:
            style.update(opacity=0.6, borderType="dashed", borderColor=INK, borderWidth=1.5)
        if row["document_id"] not in core_ids:
            style["opacity"] = 0.5
        if row["status"] == data.STATUS_FAILED:
            style.update(borderColor=CITATION_COLOR, borderWidth=3)
        if is_focus:
            style.update(borderColor=INK, borderWidth=3, shadowBlur=16, shadowColor="rgba(30, 20, 5, 0.35)")
        labelled = not portfolio or row["family_role"] == "ROOT" or is_focus
        role_priority = {"ROOT": 300, "STANDALONE": 200}.get(row["family_role"], 100 - int(row["depth"]))
        add(NodeRef("document", row["document_id"]), {
            "id": f"doc:{row['document_id']}",
            "name": row["short_name"],
            "category": category_index[row["type_label"]],
            "symbolSize": round(size, 1),
            "itemStyle": style,
            "label": {"show": True, **({"fontWeight": 700, "fontSize": 12} if is_focus else {})},
            "tooltip": _doc_tooltip(row),
        }, f"{row['display_name']} {row['file_label']} {row['client_label']}",
            (size / 2, size / 2, _label_half_width(row["short_name"], 12 if is_focus else 11) if labelled else 0),
            (1000 if is_focus else role_priority + min(int(row["family_size"]), 50)
             + (20 if row["document_id"] in core_ids else 0)))

    for cited in citations.itertuples(index=False):
        cited_size = round(22 * scale + min(int(cited.count), 8), 1)
        name = data.truncate(str(cited.citation), 34)
        add(NodeRef("citation", cited.citation_key), {
            "id": f"cited:{cited.citation_key}",
            "name": name,
            "category": category_index[CITATION_CATEGORY],
            "symbol": "circle",
            "symbolSize": cited_size,
            "itemStyle": {"color": "rgba(216, 45, 65, 0.14)", "borderColor": CITATION_COLOR, "borderType": "dashed",
                          "borderWidth": 1.5},
            "label": {"show": True, "color": CITATION_COLOR},
            "tooltip": _tooltip(
                f"<b>{_esc(cited.citation)}</b>",
                _muted("Cited, but not uploaded"),
                f"Cited by {int(cited.count)} document{'s' if cited.count != 1 else ''}",
            ),
        }, str(cited.citation), (cited_size / 2, cited_size / 2, 0 if portfolio else _label_half_width(name)),
            150 + min(int(cited.count), 8))

    # Keep the labels there is room for; the rest show when their node, or a node linked to it, is hovered.
    labelled_nodes = _fit_labels(extents, priorities, gap)
    for i, node in enumerate(nodes):
        if node["label"].get("position") == "inside":
            continue
        if i not in labelled_nodes:
            extents[i] = (extents[i][0], extents[i][1], 0.0)
            node["label"]["show"] = False
            node["emphasis"] = {"label": {"show": True}}
    if query:
        for node, haystack in zip(nodes, haystacks):
            style = node.setdefault("itemStyle", {})
            if query in haystack:
                style.update(borderColor=INK, borderWidth=3)
                node["label"] = {**node["label"], "show": True, "fontWeight": 600}
            else:
                style["opacity"] = 0.2
                node["label"] = {**node["label"], "show": False}
    link_items: list[dict[str, Any]] = []
    link_refs: list[LinkRef] = []
    pulls: list[tuple[int, int, float]] = []
    # Relationship labels to fit once the layout is known: (link, source, target, label, rank).
    named: list[tuple[int, int, int, str, tuple[int, int]]] = []
    label_counts = drawn["relationship_label"].value_counts()
    for rel in drawn.itertuples(index=False):
        row = pd.Series(rel._asdict())
        source = position[("document", row["from_document_id"])]
        if row["status"] == data.LINK_UNRESOLVED:
            target = position[("citation", row["citation_key"])]
            pull = _PULL_CITATION
        else:
            target = position[("document", row["to_document_id"])]
            pull = _PULL_PARENT if row["is_parent_link"] else _PULL_OTHER
        line: dict[str, Any] = {
            "color": LINK_COLORS[row["status"]],
            "width": 2.2 if row["is_parent_link"] else 1.3,
            "type": "solid",
        }
        if row["status"] != data.LINK_MATCHED:
            line.update(type="dashed", width=1.4)
        elif row["relationship"] == "RELATED_TO":
            line["type"] = "dotted"
        named.append((len(link_items), source, target, str(row["relationship_label"]),
                      (_STATUS_RANK.get(row["status"], len(_STATUS_RANK)),
                       int(label_counts[row["relationship_label"]]))))
        link_items.append({
            "source": source,
            "target": target,
            "lineStyle": line,
            # Hovering or selecting a link names the relationship, even when its label is hidden.
            "label": {"show": False, "formatter": _esc(row["relationship_label"])},
            "emphasis": {"label": {"show": True}},
            "select": {"label": {"show": True}},
            "tooltip": _link_tooltip(row),
        })
        link_refs.append(LinkRef("relationship", row["relationship_id"]))
        pulls.append((source, target, pull))

    if client_names:
        has_parent = set(to_docs.loc[to_docs["is_parent_link"], "from_document_id"])
        entries = shown[shown["client_label"].isin(client_names) & ~shown["document_id"].isin(has_parent)]
        for doc_id, client in zip(entries["document_id"], entries["client_label"]):
            source, target = position[("client", client)], position[("document", doc_id)]
            link_items.append({
                "source": source,
                "target": target,
                "symbol": ["none", "none"],
                "lineStyle": {"color": CLIENT_LINK_COLOR, "width": 1, "type": "solid"},
                "label": {"show": False},
                "emphasis": {"label": {"show": False}},
                "select": {"label": {"show": False}},
                "tooltip": _tooltip(_muted("Client of this document")),
            })
            link_refs.append(LinkRef("client", doc_id))
            pulls.append((source, target, _PULL_CLIENT))

    if focus == FOCUS_CLIENT:
        hub = position.get(("client", selection or ""))
    elif focus == FOCUS_DOCUMENT:
        hub = position.get(("document", focus_id or ""))
    else:
        hub = None
    # With relationship labels on, links leave room for their label between their nodes.
    rests = [0.0] * len(pulls)
    if filters.labels:
        for index, source, target, label, _ in named:
            rests[index] = extents[source][1] + extents[target][1] + 2 * _edge_label_half_width(label) + 12
    points = _layout(tuple(extents), tuple(pulls), hub, gap, rests=tuple(rests) if any(rests) else ())
    for node, (x, y) in zip(nodes, points):
        node["x"], node["y"] = x, y

    # Links between the same two nodes bend apart instead of drawing over each other.
    pairs: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for item in link_items:
        pairs.setdefault((min(item["source"], item["target"]), max(item["source"], item["target"])), []).append(item)
    for (first, _), shared in pairs.items():
        for slot, item in enumerate(shared):
            bend = (slot - (len(shared) - 1) / 2) * _CURVE_STEP
            item["lineStyle"]["curveness"] = bend if item["source"] == first else -bend
    if filters.labels and named:
        # Label the most telling relationships first: matched before ambiguous before cited, rare kinds before common
        # ones, and long arrows, which have the most room, before short ones.
        named.sort(key=lambda link: (*link[4], -math.dist(points[link[1]], points[link[2]])))
        fitted = _fit_edge_labels(points, extents, [
            (source, target, label, link_items[index]["lineStyle"]["curveness"])
            for index, source, target, label, _ in named
        ])
        for i, (index, source, *_) in enumerate(named):
            label = link_items[index]["label"]
            label["show"] = i in fitted
            if i in fitted:
                label["position"] = fitted[i]
                if fitted[i].startswith("insideStart"):
                    # The line starts under the source node's centre: start the label clear of the node.
                    label["distance"] = [extents[source][1] + _EDGE_DISTANCE, _EDGE_DISTANCE]
    for corner, (x, y) in enumerate([(-FRAME_WIDTH / 2, -FRAME_HEIGHT / 2), (FRAME_WIDTH / 2, FRAME_HEIGHT / 2)]):
        nodes.append({"id": f"frame:{corner}", "name": "", "x": x, "y": y, "symbolSize": 0,
                      "itemStyle": {"opacity": 0}, "label": {"show": False}, "tooltip": {"show": False},
                      "emphasis": {"disabled": True}, "select": {"disabled": True}})

    spec = {
        "tooltip": {"trigger": "item", "confine": True},
        "legend": {
            "type": "scroll",
            "top": 0,
            "left": "center",
            "icon": "circle",
            "itemWidth": 9,
            "itemHeight": 9,
            "itemGap": 14,
            "data": [c["name"] for c in categories],
        },
        "toolbox": {
            "left": 0,
            "bottom": 0,
            "itemSize": 14,
            "feature": {
                "restore": {"title": "Reset view"},
                "saveAsImage": {"title": "Save as image", "name": "contract-graph", "pixelRatio": 2},
            },
        },
        "series": [{
            "name": "Contracts",
            "type": "graph",
            # Positions come from _layout; the frame anchors make ECharts draw them 1:1 inside these margins.
            "layout": "none",
            **_MARGINS,
            "roam": True,
            "draggable": True,
            "scaleLimit": {"min": 0.3, "max": 6},
            "categories": categories,
            "data": nodes,
            "links": link_items,
            "edgeSymbol": ["none", "arrow"],
            "edgeSymbolSize": [0, 8],
            "label": {"show": True, "position": "bottom", "distance": 4, "formatter": "{b}", "fontSize": 11,
                      "color": INK, "width": LABEL_WIDTH, "overflow": "truncate"},
            # No labelLayout.hideOverlap: _fit_labels and _fit_edge_labels already pick the labels there is room
            # for, and ECharts' overlap pass runs before relationship labels are placed, so it would hide them all.
            "edgeLabel": {"fontSize": _EDGE_FONT, "distance": _EDGE_DISTANCE, "padding": [2, _EDGE_PADDING],
                          "color": INK, "backgroundColor": "rgba(255, 255, 255, 0.92)", "borderRadius": 4},
            "lineStyle": {"opacity": 0.9},
            "emphasis": {"focus": "adjacency", "lineStyle": {"width": 3}},
            "selectedMode": "single",
            "select": {
                "itemStyle": {"borderColor": INK, "borderWidth": 3},
                "lineStyle": {"width": 3.5, "color": INK},
                "label": {"show": True, "fontWeight": 600},
            },
        }],
    }
    return GraphView(
        spec=spec,
        nodes=refs,
        links=link_refs,
        docs=shown,
        rels=drawn,
        citations=citations,
        focus_id=focus_id,
        core_ids=frozenset(core_ids),
        filtered_out=len(scoped) - len(shown),
    )


def selected(view: GraphView, selection: Any) -> NodeRef | LinkRef | None:
    """The node or link clicked in the chart, if its index is still valid for this view."""
    for group in getattr(selection, "selected", None) or []:
        indices = group.get("data_indices") or []
        if not indices:
            continue
        index = int(indices[0])
        if group.get("data_type") == "edge" and index < len(view.links):
            return view.links[index]
        if group.get("data_type") in ("node", "main") and index < len(view.nodes):
            return view.nodes[index]
    return None


def relationship_table(view: GraphView) -> pd.DataFrame:
    """The drawn relationships as rows: who cites what, how it was found and the supporting evidence."""
    rels = view.rels
    target = rels["to_name"].where(rels["to_name"].notna(), "Not uploaded: " + rels["citation"].astype(object))
    return pd.DataFrame({
        "From": rels["from_name"],
        "Relationship": rels["relationship_label"],
        "To": target,
        "Status": rels["status"],
        "Confidence": rels["link_confidence"],
        "Found by": rels["method_label"],
        "Page": rels["evidence_page"],
        "Evidence": rels["evidence_quote"],
    }).reset_index(drop=True)
