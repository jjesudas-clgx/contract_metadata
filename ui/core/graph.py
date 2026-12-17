"""The contract knowledge graph: what is in scope, the filters, and the ECharts graph option.

A view is one client's documents, one document's contract family, or the whole portfolio, always extended by the
documents one relationship away so a family is never cut in half. Documents are drawn as nodes in one color per
document type (`type_colors`, so every type in a view has a color of its own) and a shape per kind of type
(`TYPE_GROUPS`), and citations of agreements that were not uploaded as red "not uploaded" nodes, one per distinct
citation.

Two layouts draw the same nodes. The network graph draws every relationship as an arrow from the citing document to
the agreement it cites, placed by a force layout. The family tree puts each document on its own row, indented under
the agreement it belongs to (its parent link) with a tag naming the relationship, like folders in a file browser;
other references curve along the left margin.

The legend (`LegendRow`) names only what a view draws. Picking entries in it (`Filters.emphasis`) highlights the
documents and links they stand for and fades the rest.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from core import data
from core.charts import INK, MUTED

FOCUS_CLIENT = "Client"
FOCUS_DOCUMENT = "Document"
FOCUS_PORTFOLIO = "Portfolio"
FOCUS_OPTIONS = [FOCUS_CLIENT, FOCUS_DOCUMENT, FOCUS_PORTFOLIO]
LAYOUT_NETWORK = "Network graph"
LAYOUT_TREE = "Family tree"
LAYOUT_OPTIONS = [LAYOUT_NETWORK, LAYOUT_TREE]
MAX_TREE_ROWS = 300  # taller family trees are drawn as a network: about 9,000 px is as tall as a canvas safely gets


@dataclass(frozen=True)
class TypeGroup:
    """Document types drawn in the same shape, a second clue to a document's type besides its color."""
    name: str
    symbol: str  # an ECharts symbol
    clip: str  # the same shape as a CSS clip-path, for the legend
    scale: float  # so every shape looks about as big as a circle of the same size
    types: tuple[str, ...]


_HEXAGON = "polygon(50% 0, 93% 25%, 93% 75%, 50% 100%, 7% 75%, 7% 25%)"
_PENTAGON = "polygon(50% 0, 100% 38%, 81% 100%, 19% 100%, 0 38%)"
# A new document type belongs in one of these groups; types in none of them are drawn like "Letter or other".
TYPE_GROUPS = (
    TypeGroup("Master agreement", "circle", "circle(50%)", 1.0,
              ("MSA", "MLA", "Master portal/platform agreement", "Strategic alliance", "MSA + SOW")),
    TypeGroup("Service, license or NDA", "path://M50,0 L93,25 L93,75 L50,100 L7,75 L7,25 Z", _HEXAGON, 1.06,
              ("Service agreement", "Agreement for service", "License agreement", "Software license",
               "Subscription agreement", "End user agreement", "AFS + SOW", "Evaluation agreement", "NDA",
               "MNDA (master NDA)", "MNDA + evaluation")),
    TypeGroup("Order or SOW", "rect", "none", 0.86,
              ("SOW", "Work order", "Schedule", "Order form", "Government purchase order")),
    TypeGroup("Amendment or change", "triangle", "polygon(50% 0, 100% 100%, 0 100%)", 1.2,
              ("Amendment", "Addendum", "Change request")),
    TypeGroup("Exhibit or appendix", "diamond", "polygon(50% 0, 100% 50%, 50% 100%, 0 50%)", 1.12,
              ("Exhibit", "Appendix")),
    TypeGroup("Letter or other", "path://M50,0 L100,38 L81,100 L19,100 L0,38 Z", _PENTAGON, 1.06,
              ("Letter of understanding", "Letter (other)", "Termination letter", "Certificate of destruction",
               "Not a contract (NA)", "Other", data.UNCLASSIFIED)),
)
_GROUP_OF = {t: group for group in TYPE_GROUPS for t in group.types}
_GROUP_RANK = {group.name: rank for rank, group in enumerate(TYPE_GROUPS)}


def type_group(type_label: str) -> TypeGroup:
    return _GROUP_OF.get(type_label, TYPE_GROUPS[-1])


# Colors that are easy to tell apart, most distinct first, and neither too dark for the dark theme nor too pale for
# the light one. None is the red of "not uploaded" agreements or the violet of clients.
TYPE_PALETTE = (
    "#1F6FD1", "#F28E2B", "#2E9E44", "#B5179E", "#17A2B8", "#8C564B", "#E6B800", "#9467BD", "#8FD14F", "#E377C2",
    "#7F7F7F", "#00897B", "#66A3FF", "#FFB07C", "#A6761D", "#6D8C00", "#C2185B", "#4CAF93", "#5C6BC0", "#BAB0AC",
)


def type_colors(type_labels: Any) -> dict[str, str]:
    """A color for each document type in a view: no two alike for up to 20 types. Types take the palette in
    `data.TYPE_ORDER`, so a view's most important types get its most distinct colors."""
    present = set(type_labels)
    ordered = [t for t in data.TYPE_ORDER if t in present] + sorted(present - set(data.TYPE_ORDER))
    return {t: TYPE_PALETTE[i % len(TYPE_PALETTE)] for i, t in enumerate(ordered)}


CLIENT_CATEGORY = "Client"
CITATION_CATEGORY = "Not uploaded"
CLIENT_COLOR = "#4C32DF"
CITATION_COLOR = "#D82D41"
PARENT_LINK_COLOR = "#5C5346"
OTHER_LINK_COLOR = "#A39A8C"
AMBIGUOUS_COLOR = "#D69A00"
CLIENT_LINK_COLOR = "#CFC7BA"
_STATUS_RANK = {data.LINK_MATCHED: 0, data.LINK_AMBIGUOUS: 1, data.LINK_UNRESOLVED: 2}
# Legend picks: how faint what they do not highlight gets, how much thicker a picked kind of link gets, and how few
# highlighted documents get every name shown in a network.
_FADED = 0.15
_PICKED_WIDTH = 1.2
_FEW_LABELS = 15
_SIZES = {"ROOT": 46, "CHILD": 30, "STANDALONE": 34}
_FOCUS_SIZE = 58
# How strongly a link pulls its two nodes together in the layout.
_PULL_PARENT, _PULL_CITATION, _PULL_OTHER, _PULL_CLIENT = 1.0, 0.9, 0.5, 0.35


def _line_style(status: str, relationship: str, parent: bool) -> dict[str, Any]:
    """How a relationship is drawn: the link a document belongs by solid and dark, other references solid and light,
    "related to" dotted, ambiguous matches amber and dashed, citations of agreements not uploaded red and dashed."""
    if status == data.LINK_UNRESOLVED:
        return {"color": CITATION_COLOR, "width": 1.4, "type": "dashed"}
    if status == data.LINK_AMBIGUOUS:
        return {"color": AMBIGUOUS_COLOR, "width": 1.8 if parent else 1.4, "type": "dashed"}
    if relationship == "RELATED_TO":
        return {"color": OTHER_LINK_COLOR, "width": 1.4, "type": "dotted"}
    if parent:
        return {"color": PARENT_LINK_COLOR, "width": 2.2, "type": "solid"}
    return {"color": OTHER_LINK_COLOR, "width": 1.3, "type": "solid"}


def link_kind(status: str, relationship: str, parent: bool) -> str:
    """Which of the legend's links a relationship is drawn as, told apart in the same order as `_line_style`."""
    if status == data.LINK_UNRESOLVED:
        return "unresolved"
    if status == data.LINK_AMBIGUOUS:
        return "ambiguous"
    if relationship == "RELATED_TO":
        return "related"
    return "parent" if parent else "other"


@dataclass(frozen=True)
class Filters:
    types: tuple[str, ...] = ()  # empty shows every type
    relationships: tuple[str, ...] = ()  # empty shows every relationship
    min_confidence: float = 0.0
    citations: bool = True
    versions: bool = True
    clients: bool = True
    labels: bool = True
    highlight: str = ""
    layout: str = LAYOUT_NETWORK
    emphasis: tuple[str, ...] = ()  # legend entries to highlight (`LegendItem.id`); empty highlights nothing


@dataclass(frozen=True)
class NodeRef:
    kind: str  # "document", "client" or "citation"
    key: str  # document_id, client_label or citation_key


@dataclass(frozen=True)
class LinkRef:
    kind: str  # "relationship", "client", or "tree" for a family tree line that stands for no relationship
    key: str  # relationship_id, or the document_id a client link points to


@dataclass(frozen=True)
class LegendItem:
    """A legend entry. Picking one highlights every document or link it stands for; one without an id is a note."""
    id: str  # "type:<type label>", "client", "citation", "link:<link_kind>" or "mark:<earlier|failed|context>"
    label: str
    swatch: str  # HTML drawing it as the graph does; empty for a note


@dataclass(frozen=True)
class LegendRow:
    title: str
    items: tuple[LegendItem, ...]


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
    layout: str  # the layout drawn, which is the network when a family tree would be too tall
    height: int  # the chart's height in pixels: a family tree grows with its rows
    legend: tuple[LegendRow, ...]  # the shapes, colors and lines in this view
    emphasis: frozenset[str]  # the legend entries highlighted: those of `Filters.emphasis` in this view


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
    for restyle in ("labels", "highlight", "emphasis"):
        values.pop(restyle)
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
CHART_HEIGHT = 584
_MARGINS = {"top": 10, "bottom": 34, "left": 8, "right": 8}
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


# ------------------------------------------------------------------ family tree
_ROW = 30.0  # the height of a family tree row
_INDENT = 34.0  # how far a row is indented under the row it belongs to
_TREE_PAD = 8.0  # the space above the first row and below the last
_ARC_GUTTER = 40.0  # the left margin other references curve into
_TREE_SIZES = {"ROOT": 20, "CHILD": 16, "STANDALONE": 18}
_TREE_FOCUS_SIZE = 24
_CITATION_TREE_SIZE = 15
TREE_LINE_COLOR = "#7A7062"
# A family tree label is a name in one of the first six styles, then a tag in one of the last four naming how the row
# relates to the agreement it is indented under.
_TAG = {"fontSize": 10, "padding": [2, 5], "borderRadius": 3, "lineHeight": 14}
_TREE_RICH = {
    # Names without a color take the theme's text color, so they read in dark mode too.
    "n": {"fontSize": 11},
    "f": {"fontSize": 12, "fontWeight": 700},  # the document in focus
    "h": {"fontSize": 11, "fontWeight": 700},  # found by the highlight
    "o": {"color": "#8E8576", "fontSize": 11},  # from another client or family
    "d": {"color": MUTED, "fontSize": 11},  # dimmed by the highlight
    "c": {"color": CITATION_COLOR, "fontSize": 11},  # cited, not uploaded
    "t": {**_TAG, "color": "#4A4034", "backgroundColor": "#EFEBE4"},
    "ta": {**_TAG, "color": "#7A5300", "backgroundColor": "#FCEFC9"},
    "tc": {**_TAG, "color": "#B0182C", "backgroundColor": "#FBE4E7"},
    "td": {**_TAG, "color": MUTED, "backgroundColor": "#F6F3EE"},
}


def _rich(text: str) -> str:
    """Text that is safe inside an ECharts formatter or rich text segment, which braces would end."""
    return text.replace("{", "(").replace("}", ")")


def _tree_label(name: str, style: str, tag: str, tag_style: str) -> str:
    label = f"{{{style}|{_rich(name)}}}"
    return f"{label}  {{{tag_style}|{_rich(tag)}}}" if tag else label


def _date_key(value: Any) -> str:
    """A date as text that sorts in date order; no date sorts last."""
    return "9999" if value is None or pd.isna(value) or not hasattr(value, "strftime") else value.strftime("%Y-%m-%d")


def _break_cycles(parent_of: dict[int, int]) -> None:
    """Drop a parent link from every loop of parent links, so each node has a top row to hang under."""
    for start in list(parent_of):
        seen: set[int] = set()
        node = parent_of.get(start)
        while node is not None and node not in seen:
            if node == start:
                del parent_of[start]
                break
            seen.add(node)
            node = parent_of.get(node)


def _tree_rows(count: int, parent_of: dict[int, int], keys: list[tuple[Any, ...]]) -> list[tuple[int, int]]:
    """(node, depth) in reading order: each node followed by everything under it, siblings in `keys` order."""
    children: dict[int | None, list[int]] = {}
    for node in range(count):
        children.setdefault(parent_of.get(node), []).append(node)
    for siblings in children.values():
        siblings.sort(key=lambda node: keys[node])
    rows: list[tuple[int, int]] = []
    stack = [(node, 0) for node in reversed(children.get(None, []))]
    while stack:
        node, depth = stack.pop()
        rows.append((node, depth))
        stack.extend((child, depth + 1) for child in reversed(children.get(node, [])))
    return rows


def _arc_curveness(start: tuple[float, float], end: tuple[float, float], apex_x: float) -> float:
    """The curveness that bends a link from `start` to `end` out to `apex_x` halfway along. ECharts puts a curved
    link's control point at its midpoint moved by curveness times the link turned a quarter, and a quadratic curve's
    midpoint lies halfway between the control point and the link's midpoint."""
    (x1, y1), (x2, y2) = start, end
    if y1 == y2:
        return 0.3
    return 2 * ((x1 + x2) / 2 - apex_x) / (y1 - y2)


def _family_tree(nodes: list[dict[str, Any]], refs: list[NodeRef], extents: list[tuple[float, float, float]],
                 keys: list[tuple[Any, ...]], styles: list[str], position: dict[tuple[str, str], int],
                 drawn: pd.DataFrame, client_of: dict[str, str],
                 link_state: Callable[[LinkRef], str] = lambda ref: "kept",
                 ) -> tuple[list[dict[str, Any]], list[LinkRef], list[dict[str, Any]], float]:
    """Lay the nodes out as an indented tree and draw its lines: (links, what each link stands for, the invisible
    points the lines bend at, the frame's height).

    A document goes under the agreement its parent link points to; failing that, under an agreement it cites that
    was not uploaded (showing what is missing); failing that, under its client. Any other "not uploaded" agreement
    goes under the first document citing it. Rows are `_ROW` apart and indented `_INDENT` a level. A vertical line runs
    down from each node with a short line across to each row under it, as in a file browser, and the tag after each
    name says how the row relates to the row it is under. Relationships the tree does not show curve along the left
    margin as arrows. `client_of` maps the documents whose client is drawn to that client, and `link_state` says how
    the legend picks draw a line (see `_emphasize`).
    """
    count = len(refs)
    ordered = drawn.sort_values(["status", "relationship_id"],
                                key=lambda s: s.map(_STATUS_RANK) if s.name == "status" else s)
    rels = [pd.Series(record) for record in ordered.to_dict("records")]
    parent_of: dict[int, int] = {}
    via: dict[int, pd.Series] = {}  # the relationship joining a row to the row it is under
    for rel in rels:
        if rel["status"] != data.LINK_UNRESOLVED and rel["is_parent_link"]:
            child = position[("document", rel["from_document_id"])]
            if child not in parent_of:
                parent_of[child] = position[("document", rel["to_document_id"])]
                via[child] = rel
    _break_cycles(parent_of)
    via = {child: rel for child, rel in via.items() if child in parent_of}
    adopted: dict[int, int] = {}  # "not uploaded" agreements with documents under them -> the first of those
    for rel in rels:
        if rel["status"] == data.LINK_UNRESOLVED and rel["relationship"] != "RELATED_TO":
            child = position[("document", rel["from_document_id"])]
            if child not in parent_of:
                parent_of[child] = position[("citation", rel["citation_key"])]
                via[child] = rel
                adopted.setdefault(parent_of[child], child)
    for rel in rels:
        if rel["status"] == data.LINK_UNRESOLVED:
            cited = position[("citation", rel["citation_key"])]
            if cited not in adopted and cited not in parent_of:
                parent_of[cited] = position[("document", rel["from_document_id"])]
                via[cited] = rel
    for node, ref in enumerate(refs):
        if node in parent_of or ref.kind == "client":
            continue
        client = client_of.get(ref.key if ref.kind == "document" else refs[adopted[node]].key)
        if client is not None:
            parent_of[node] = position[("client", client)]

    rows = _tree_rows(count, parent_of, keys)
    shown_ids = {rel["relationship_id"] for rel in via.values()}
    others = [rel for rel in rels if rel["relationship_id"] not in shown_ids]
    left = -FRAME_WIDTH / 2 + (_ARC_GUTTER if others else 4.0)
    height = max(len(rows) * _ROW + 2 * _TREE_PAD, 160.0)
    top = -height / 2 + _TREE_PAD
    trunk_x: dict[int, float] = {}
    for row, (node, depth) in enumerate(rows):
        anchor = left + depth * _INDENT + 12
        kind = refs[node].kind
        x = anchor - 12 + extents[node][0] if kind == "client" else anchor
        y = top + row * _ROW + _ROW / 2
        nodes[node]["x"], nodes[node]["y"] = round(x, 1), round(y, 1)
        trunk_x[node] = anchor
        if kind == "client":
            continue
        tag, tag_style = "", "t"
        if kind == "citation":
            tag, tag_style = "Not uploaded", "tc"
        elif node in via:
            rel = via[node]
            tag = str(rel["relationship_label"]) + ("?" if rel["status"] == data.LINK_AMBIGUOUS else "")
            tag_style = {data.LINK_AMBIGUOUS: "ta", data.LINK_UNRESOLVED: "tc"}.get(rel["status"], "t")
        nodes[node]["label"] = {
            "show": True,
            "formatter": _tree_label(nodes[node]["name"], styles[node], tag, "td" if styles[node] == "d" else tag_style),
            "width": round(max(FRAME_WIDTH / 2 - x - extents[node][0] - 10, 120.0)),
            "overflow": "truncate",
        }

    links: list[dict[str, Any]] = []
    link_refs: list[LinkRef] = []
    bends: list[dict[str, Any]] = []

    def bend(x: float, y: float) -> int:
        bends.append({"id": f"bend:{len(bends)}", "name": "", "x": round(x, 1), "y": round(y, 1), "symbolSize": 0,
                      "itemStyle": {"opacity": 0}, "label": {"show": False}, "tooltip": {"show": False},
                      "emphasis": {"disabled": True}, "select": {"disabled": True}})
        return count + len(bends) - 1

    def line(source: int, target: int, style: dict[str, Any], ref: LinkRef, tooltip: dict[str, Any],
             arrow: bool = False, label: str = "", state: str | None = None) -> None:
        """A tree line, thicker when hovered. Hovering a curved arrow (one with a `label`) also fades everything but
        it and the two documents it joins; a row's lines would come apart if they faded."""
        links.append({
            "source": source,
            "target": target,
            "lineStyle": style,
            **({"symbol": ["none", "arrow"], "symbolSize": [0, 7]} if arrow else {}),
            "label": {"show": False, **({"formatter": _rich(label)} if label else {})},
            "emphasis": {"label": {"show": bool(label)}, **({"focus": "adjacency"} if label else {})},
            "select": {"label": {"show": bool(label)}},
            "tooltip": tooltip,
        })
        link_refs.append(ref)
        _emphasize(links[-1], link_state(ref) if state is None else state)

    children: dict[int, list[int]] = {}
    for node, _ in rows:
        if node in parent_of:
            children.setdefault(parent_of[node], []).append(node)
    for parent, below in children.items():
        x = trunk_x[parent]
        from_client = refs[parent].kind == "client"
        trunk = ({"color": CLIENT_LINK_COLOR, "width": 1.2, "type": "solid"} if from_client
                 else {"color": TREE_LINE_COLOR, "width": 1.5, "type": "solid"})
        joins: list[tuple[int, LinkRef, dict[str, Any], dict[str, Any]]] = []
        for child in below:
            rel = via.get(child)
            if rel is None:
                is_document = refs[child].kind == "document"
                ref = LinkRef("client", refs[child].key) if is_document else LinkRef("tree", "")
                tooltip = _tooltip(_muted("Client of this document" if is_document else
                                          "Client of the documents that cite it"))
                across = dict(trunk)
            else:
                ref = LinkRef("relationship", str(rel["relationship_id"]))
                tooltip = _link_tooltip(rel)
                across = (dict(trunk) if rel["status"] == data.LINK_MATCHED
                          else {**_line_style(rel["status"], rel["relationship"], True), "width": 1.5})
            joins.append((child, ref, tooltip, across))
        # The trunk stays bright down to the last row under it whose line the legend picks keep.
        last = max((k for k, (_, ref, _, _) in enumerate(joins) if link_state(ref) != "faded"), default=-1)
        previous = bend(x, float(nodes[parent]["y"]) + extents[parent][1])
        for k, (child, ref, tooltip, across) in enumerate(joins):
            corner = bend(x, float(nodes[child]["y"]))
            line(previous, corner, dict(trunk), ref, tooltip, state="kept" if k <= last else "faded")
            # An arrow points to a "not uploaded" agreement drawn under the document citing it.
            line(corner, child, across, ref, tooltip, arrow=refs[child].kind == "citation")
            previous = corner

    for rel in others:
        source = position[("document", rel["from_document_id"])]
        target = (position[("citation", rel["citation_key"])] if rel["status"] == data.LINK_UNRESOLVED
                  else position[("document", rel["to_document_id"])])
        start = (float(nodes[source]["x"]), float(nodes[source]["y"]))
        end = (float(nodes[target]["x"]), float(nodes[target]["y"]))
        # The more rows an arc spans the further left it bulges, so arcs nest instead of crossing each other.
        span = abs(start[1] - end[1]) / _ROW
        apex = max(min(start[0], end[0]) - 12 - 4 * span, -FRAME_WIDTH / 2 + 3)
        style = {**_line_style(rel["status"], rel["relationship"], False),
                 "curveness": round(_arc_curveness(start, end, apex), 3)}
        line(source, target, style, LinkRef("relationship", str(rel["relationship_id"])), _link_tooltip(rel),
             arrow=True, label=str(rel["relationship_label"]))
    return links, link_refs, bends, height


# ------------------------------------------------------------------ legend
# The legend is drawn above the chart (see core/legend.py), so it wraps to the page's width and uses the page's text
# color; these draw each entry's swatch as HTML.
def _swatch(css: str) -> str:
    return f'<span style="display:inline-block;flex:none;{css}"></span>'


def _tag(text: str, style: str) -> str:
    colors = _TREE_RICH[style]
    return (f'<span style="flex:none;font-size:11px;line-height:15px;padding:0 5px;border-radius:3px;'
            f'color:{colors["color"]};background:{colors["backgroundColor"]}">{html.escape(text)}</span>')


def _line_swatch(color: str, kind: str = "solid", width: float = 2.0) -> str:
    return _swatch(f"width:24px;height:0;border-top:{width}px {kind} {color}")


def _arc_swatch(kind: str = "solid") -> str:
    return _swatch(f"width:10px;height:16px;border:1.5px {kind} {OTHER_LINK_COLOR};border-right:none;"
                   "border-radius:10px 0 0 10px")


def _legend(colors: dict[str, str], clients: bool, citations: bool, tree: bool, shown: pd.DataFrame,
            core_ids: set[str], drawn: pd.DataFrame) -> tuple[LegendRow, ...]:
    """What the shapes, colors, lines and tags in this view mean: only those in it, each shown as it is drawn."""
    documents = []
    for type_label, color in colors.items():
        clip = type_group(type_label).clip
        shape = "width:11px;height:11px" if clip == "none" else f"width:13px;height:13px;clip-path:{clip}"
        documents.append(LegendItem(f"type:{type_label}", type_label, _swatch(f"{shape};background:{color}")))
    if clients:
        documents.append(LegendItem("client", "Client", _swatch(
            f"width:22px;height:12px;border-radius:4px;background:{CLIENT_COLOR}")))
    if citations:
        documents.append(LegendItem("citation", "Cited but not uploaded", _swatch(
            f"width:11px;height:11px;border-radius:50%;border:1.5px dashed {CITATION_COLOR};"
            "background:rgba(216,45,65,0.14)")))

    if tree:
        elbow = _swatch(f"width:12px;height:9px;margin-bottom:7px;border-left:1.5px solid {TREE_LINE_COLOR};"
                        f"border-bottom:1.5px solid {TREE_LINE_COLOR}")
        entries = {
            "parent": ("Indented under the agreement it belongs to; the tag says how", elbow + _tag("Amends", "t")),
            "other": ("Also refers to another document (curved arrow)", _arc_swatch()),
            "related": ("Related to (dotted curved arrow)", _arc_swatch("dotted")),
            "ambiguous": ("Ambiguous match, worth checking", _tag("Amends?", "ta")),
            "unresolved": ("Refers to an agreement that was not uploaded", _tag("Not uploaded", "tc")),
        }
    else:
        entries = {
            "parent": ("Belongs to", _line_swatch(PARENT_LINK_COLOR, width=2.5)),
            "other": ("Also refers to", _line_swatch(OTHER_LINK_COLOR, width=1.5)),
            "related": ("Related to", _line_swatch(OTHER_LINK_COLOR, "dotted")),
            "ambiguous": ("Ambiguous match", _line_swatch(AMBIGUOUS_COLOR, "dashed")),
            "unresolved": ("Refers to an agreement that was not uploaded", _line_swatch(CITATION_COLOR, "dashed")),
        }
    kinds = {link_kind(status, relationship, bool(parent)) for status, relationship, parent
             in zip(drawn["status"], drawn["relationship"], drawn["is_parent_link"])}
    links = [LegendItem(f"link:{kind}", label, swatch) for kind, (label, swatch) in entries.items() if kind in kinds]
    if links and not tree:
        links.append(LegendItem("", "Arrows point to the agreement referred to", ""))

    markers = []
    if not shown["is_latest_version"].all():
        markers.append(LegendItem("mark:earlier", "Earlier version", _swatch(
            "width:11px;height:11px;border-radius:50%;border:1.5px dashed currentColor;opacity:0.6")))
    if shown["status"].eq(data.STATUS_FAILED).any():
        markers.append(LegendItem("mark:failed", "Could not be read", _swatch(
            f"width:9px;height:9px;border-radius:50%;border:2.5px solid {CITATION_COLOR}")))
    if not shown["document_id"].isin(core_ids).all():
        markers.append(LegendItem("mark:context", "Faded: another client or family, shown for context", _swatch(
            "width:11px;height:11px;border-radius:50%;background:currentColor;opacity:0.35")))

    rows = [LegendRow("Documents", tuple(documents)), LegendRow("Links", tuple(links)),
            LegendRow("Markers", tuple(markers))]
    return tuple(row for row in rows if row.items)


def _emphasize(link: dict[str, Any], state: str) -> None:
    """Restyle a link for the legend picks (see `build`): thicker when its kind is picked, faded when it is not
    highlighted."""
    if state == "picked":
        style = link["lineStyle"]
        link["lineStyle"] = {**style, "opacity": 1, "width": float(style.get("width", 1.5)) + _PICKED_WIDTH}
    elif state == "faded":
        link["lineStyle"] = {**link["lineStyle"], "opacity": _FADED}
        link["label"] = {**link["label"], "show": False}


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

    client_names = sorted({c for c in shown["client_label"] if c != data.NO_CLIENT}) if filters.clients else []
    tree = filters.layout == LAYOUT_TREE and len(client_names) + len(shown) + len(citations) <= MAX_TREE_ROWS
    # The whole portfolio as a network is dense: smaller nodes, compact client chips and less space between them.
    compact = focus == FOCUS_PORTFOLIO and not tree
    scale, gap = (0.6, 6.0) if compact else (1.0, _GAP)
    query = filters.highlight.strip().lower()

    colors = type_colors(shown["type_label"])
    categories = [{"name": t, "itemStyle": {"color": color}} for t, color in colors.items()]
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
    keys: list[tuple[Any, ...]] = []  # the order of the rows under the same row of a family tree
    styles: list[str] = []  # the style of the name in a family tree row's label (see _TREE_RICH)
    matches: list[frozenset[str]] = []  # the legend entries each node stands for
    position: dict[tuple[str, str], int] = {}

    def add(ref: NodeRef, node: dict[str, Any], haystack: str, extent: tuple[float, float, float],
            priority: float = 0.0, key: tuple[Any, ...] = (), style: str = "n", entries: tuple[str, ...] = ()
            ) -> None:
        """Add a node. `extent` is its half width, half height and half label width (0 for no label below it);
        labels with a higher `priority` are kept first when there is not room for them all."""
        position[(ref.kind, ref.key)] = len(nodes)
        refs.append(ref)
        nodes.append(node)
        extents.append((round(float(extent[0]), 1), round(float(extent[1]), 1), round(float(extent[2]), 1)))
        priorities.append(priority)
        haystacks.append(haystack.lower())
        keys.append(key)
        styles.append(style)
        matches.append(frozenset(entries))

    core_clients = set(shown.loc[shown["document_id"].isin(core_ids), "client_label"])
    for client in client_names:
        short = data.short_company(client)
        font, height = (10, 22) if compact else (11, 22 if tree else 30)
        width = int(min(max(len(short) * font * 0.6 + 26, 64 if compact else 86), 120 if compact else 210))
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
        }, client, (width / 2, height / 2, 0), key=(client not in core_clients, 0, 0, "", client.lower()),
            entries=("client",))

    for doc in shown.itertuples(index=False):
        row = pd.Series(doc._asdict())
        group = type_group(row["type_label"])
        is_focus = row["document_id"] == focus_id
        is_core = row["document_id"] in core_ids
        haystack = f"{row['display_name']} {row['file_label']} {row['client_label']}"
        found = bool(query) and query in haystack.lower()
        if tree:
            size = (_TREE_FOCUS_SIZE if is_focus else _TREE_SIZES.get(row["family_role"], 16)) * group.scale
        else:
            size = (_FOCUS_SIZE if is_focus else _SIZES.get(row["family_role"], 32) * scale) * group.scale
        style: dict[str, Any] = {}
        entries = [f"type:{row['type_label']}"]
        if not row["is_latest_version"]:
            style.update(opacity=0.6, borderType="dashed", borderColor=INK, borderWidth=1.5)
            entries.append("mark:earlier")
        if not is_core:
            style["opacity"] = 0.5
            entries.append("mark:context")
        if row["status"] == data.STATUS_FAILED:
            style.update(borderColor=CITATION_COLOR, borderWidth=3)
            entries.append("mark:failed")
        if is_focus:
            style.update(borderColor=INK, borderWidth=3, shadowBlur=16, shadowColor="rgba(30, 20, 5, 0.35)")
        labelled = not compact or row["family_role"] == "ROOT" or is_focus
        role_priority = {"ROOT": 300, "STANDALONE": 200}.get(row["family_role"], 100 - int(row["depth"]))
        add(NodeRef("document", row["document_id"]), {
            "id": f"doc:{row['document_id']}",
            "name": row["short_name"],
            "category": category_index[row["type_label"]],
            "symbol": group.symbol,
            "symbolSize": round(size, 1),
            "itemStyle": style,
            "label": {"show": True, **({"fontWeight": 700, "fontSize": 12} if is_focus else {})},
            "tooltip": _doc_tooltip(row),
        }, haystack,
            (size / 2, size / 2, _label_half_width(row["short_name"], 12 if is_focus else 11) if labelled else 0),
            (1000 if is_focus else role_priority + min(int(row["family_size"]), 50) + (20 if is_core else 0)),
            key=(not is_core, 1, _GROUP_RANK[group.name], _date_key(row["agreement_effective_date"]),
                 str(row["short_name"]).lower()),
            style="d" if query and not found else "f" if is_focus else "h" if found else "n" if is_core else "o",
            entries=tuple(entries))

    for cited in citations.itertuples(index=False):
        cited_size = _CITATION_TREE_SIZE if tree else round(22 * scale + min(int(cited.count), 8), 1)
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
        }, str(cited.citation), (cited_size / 2, cited_size / 2, 0 if compact else _label_half_width(name)),
            150 + min(int(cited.count), 8), key=(False, 2, len(TYPE_GROUPS), "", name.lower()),
            style="d" if query and query not in str(cited.citation).lower() else "c", entries=("citation",))

    if query:
        for node, haystack in zip(nodes, haystacks):
            style = node.setdefault("itemStyle", {})
            if query in haystack:
                style.update(borderColor=INK, borderWidth=3)
            else:
                style["opacity"] = 0.2

    # Legend picks: a picked kind of document lights its documents; a picked kind of link lights its links and the
    # documents they join. A link between two lit documents stays bright; everything else fades.
    legend = _legend(colors, bool(client_names), bool(len(citations)), tree, shown, core_ids, drawn)
    picks = frozenset(filters.emphasis) & {item.id for row in legend for item in row.items if item.id}
    ends: dict[str, tuple[int, int]] = {}  # each relationship's two nodes
    picked_rels: set[str] = set()
    for record in drawn.to_dict("records"):
        rel_id = str(record["relationship_id"])
        target = (("citation", record["citation_key"]) if record["status"] == data.LINK_UNRESOLVED
                  else ("document", record["to_document_id"]))
        ends[rel_id] = (position[("document", record["from_document_id"])], position[target])
        if f"link:{link_kind(record['status'], record['relationship'], bool(record['is_parent_link']))}" in picks:
            picked_rels.add(rel_id)
    chosen = {i for i, entries in enumerate(matches) if entries & picks}  # nodes lit by a picked kind of node
    lit: set[int] | None = None
    if picks:
        lit = chosen.union(*(ends[rel_id] for rel_id in picked_rels))
        for i, node in enumerate(nodes):
            if i not in lit:
                node.setdefault("itemStyle", {})["opacity"] = _FADED
                styles[i] = "d"
    client_at = {doc_id: position[("client", client)] for doc_id, client
                 in zip(shown["document_id"], shown["client_label"]) if ("client", client) in position}

    def link_state(ref: LinkRef) -> str:
        """How the legend picks draw a link: "picked" for a picked kind of link, "kept" when it joins two documents
        of a picked kind (or nothing is picked), otherwise "faded"."""
        if lit is None:
            return "kept"
        if ref.kind == "relationship":
            if str(ref.key) in picked_rels:
                return "picked"
            pair = ends.get(str(ref.key))
        elif ref.kind == "client":
            pair = (client_at.get(ref.key, -1), position.get(("document", ref.key), -1))
        else:
            pair = None
        return "kept" if pair and pair[0] in chosen and pair[1] in chosen else "faded"

    if tree:
        drawn_clients = set(client_names)
        client_of = {doc_id: client for doc_id, client in zip(shown["document_id"], shown["client_label"])
                     if client in drawn_clients}
        link_items, link_refs, bends, frame_height = _family_tree(
            nodes, refs, extents, keys, styles, position, drawn, client_of, link_state)
        nodes.extend(bends)
    else:
        link_items, link_refs = _network(nodes, refs, extents, priorities, haystacks, position, shown, drawn, to_docs,
                                         client_names, focus, selection, focus_id, filters, query, gap, lit)
        for item, ref in zip(link_items, link_refs):
            _emphasize(item, link_state(ref))
        frame_height = FRAME_HEIGHT
    for corner, (x, y) in enumerate([(-FRAME_WIDTH / 2, -frame_height / 2), (FRAME_WIDTH / 2, frame_height / 2)]):
        nodes.append({"id": f"frame:{corner}", "name": "", "x": x, "y": y, "symbolSize": 0,
                      "itemStyle": {"opacity": 0}, "label": {"show": False}, "tooltip": {"show": False},
                      "emphasis": {"disabled": True}, "select": {"disabled": True}})

    features: dict[str, Any] = {} if tree else {"restore": {"title": "Reset view"}}
    features["saveAsImage"] = {"title": "Save as image", "name": "contract-graph", "pixelRatio": 2}
    spec = {
        "tooltip": {"trigger": "item", "confine": True},
        "toolbox": {"left": 0, "bottom": 0, "itemSize": 14, "feature": features},
        "series": [{
            "name": "Contracts",
            "type": "graph",
            # Positions are worked out here; the frame anchors make ECharts draw them 1:1 inside these margins.
            "layout": "none",
            **_MARGINS,
            # A family tree's rows stay put and the panel scrolls it; a network can be zoomed and rearranged.
            "roam": not tree,
            "draggable": not tree,
            "scaleLimit": {"min": 0.3, "max": 6},
            "categories": categories,
            "data": nodes,
            "links": link_items,
            "edgeSymbol": ["none", "none" if tree else "arrow"],
            "edgeSymbolSize": [0, 8],
            "label": ({"show": True, "position": "right", "distance": 6, "fontSize": 11, "rich": _TREE_RICH} if tree else
                      {"show": True, "position": "bottom", "distance": 4, "formatter": "{b}", "fontSize": 11,
                       "width": LABEL_WIDTH, "overflow": "truncate"}),
            # No labelLayout.hideOverlap: _fit_labels and _fit_edge_labels already pick the labels there is room
            # for, and ECharts' overlap pass runs before relationship labels are placed, so it would hide them all.
            "edgeLabel": {"fontSize": _EDGE_FONT, "distance": _EDGE_DISTANCE, "padding": [2, _EDGE_PADDING],
                          "color": INK, "backgroundColor": "rgba(255, 255, 255, 0.92)", "borderRadius": 4},
            "lineStyle": {"opacity": 0.9},
            # Hovering a node or a link fades everything but it and what it is linked to. A family tree's rows and
            # lines would break apart, so there only its curved arrows do this (see _family_tree).
            "emphasis": {"focus": "none" if tree else "adjacency", "lineStyle": {"width": 4}},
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
        layout=LAYOUT_TREE if tree else LAYOUT_NETWORK,
        height=int(math.ceil(frame_height + _MARGINS["top"] + _MARGINS["bottom"])),
        legend=legend,
        emphasis=picks,
    )


def _network(nodes: list[dict[str, Any]], refs: list[NodeRef], extents: list[tuple[float, float, float]],
             priorities: list[float], haystacks: list[str], position: dict[tuple[str, str], int],
             shown: pd.DataFrame, drawn: pd.DataFrame, to_docs: pd.DataFrame, client_names: list[str], focus: str,
             selection: str | None, focus_id: str | None, filters: Filters, query: str, gap: float,
             lit: set[int] | None = None) -> tuple[list[dict[str, Any]], list[LinkRef]]:
    """Lay the nodes out as a network and draw every relationship as an arrow: (links, what each link stands for).
    Node labels and, with `filters.labels`, relationship labels are kept where there is room for them. With legend
    picks, only the `lit` nodes keep their labels, and all of them show if there are few."""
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
            found = query in haystack
            node["label"] = {**node["label"], "show": found, **({"fontWeight": 600} if found else {})}
    if lit is not None:
        few = len(lit) <= _FEW_LABELS
        for i, node in enumerate(nodes):
            if node["label"].get("position") == "inside":
                continue
            if i not in lit:
                node["label"] = {**node["label"], "show": False}
            elif few and (not query or query in haystacks[i]):
                node["label"] = {**node["label"], "show": True}
    link_items: list[dict[str, Any]] = []
    link_refs: list[LinkRef] = []
    pulls: list[tuple[int, int, float]] = []
    # Relationship labels to fit once the layout is known: (link, source, target, label, rank).
    named: list[tuple[int, int, int, str, tuple[int, int]]] = []
    label_counts = drawn["relationship_label"].value_counts()
    for record in drawn.to_dict("records"):
        row = pd.Series(record)
        source = position[("document", row["from_document_id"])]
        if row["status"] == data.LINK_UNRESOLVED:
            target = position[("citation", row["citation_key"])]
            pull = _PULL_CITATION
        else:
            target = position[("document", row["to_document_id"])]
            pull = _PULL_PARENT if row["is_parent_link"] else _PULL_OTHER
        named.append((len(link_items), source, target, str(row["relationship_label"]),
                      (_STATUS_RANK.get(row["status"], len(_STATUS_RANK)),
                       int(label_counts[row["relationship_label"]]))))
        link_items.append({
            "source": source,
            "target": target,
            "lineStyle": _line_style(row["status"], row["relationship"], bool(row["is_parent_link"])),
            # Hovering or selecting a link names the relationship, even when its label is hidden.
            "label": {"show": False, "formatter": _rich(str(row["relationship_label"]))},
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
    return link_items, link_refs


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
