"""Apache ECharts option builders for the dashboard.

Charts read a dataframe from ``dataset.source`` where they can, which Streamlit sends as Arrow and shows under
**Show data** in the chart toolbar. Colors that carry meaning (outcomes, sides, document types) are fixed here so a
filter never repaints the remaining series.
"""
from __future__ import annotations

from typing import Any

import pandas as pd

from core import data

PALETTE = ["#0B6FC1", "#077982", "#EC7346", "#4C32DF", "#287A4D", "#F0B113", "#BD26B3", "#D82D41"]
MUTED = "#B8B0A3"
ALERT = "#E5737F"
INK = "#1E1405"
SIDE_COLORS = {"Sell-side": "#0B6FC1", "Vendor": "#077982"}
OUTCOME_COLORS = {"Straight-through": "#0B6FC1", data.STATUS_REVIEWED: "#077982", data.STATUS_REVIEW: "#F0B113",
                  data.STATUS_FAILED: "#D82D41", data.STATUS_REJECTED: "#8E8576"}
RUNNING_TOTAL_COLOR = "#4C32DF"
TYPE_COLORS = {
    "MSA": "#0B6FC1",
    "MLA": "#148DEF",
    "Master portal/platform agreement": "#08508C",
    "Service agreement": "#5AA9F0",
    "Agreement for service": "#2F5D9E",
    "License agreement": "#7FB8E8",
    "Software license": "#8805CB",
    "Subscription agreement": "#4C32DF",
    "End user agreement": "#9C8BF0",
    "Strategic alliance": "#1B3F73",
    "MSA + SOW": "#0E5F66",
    "AFS + SOW": "#3A8F96",
    "SOW": "#077982",
    "Work order": "#55B8BE",
    "Schedule": "#14A9B0",
    "Order form": "#287A4D",
    "Government purchase order": "#4FA374",
    "Change request": "#F29A73",
    "Amendment": "#EC7346",
    "Addendum": "#BD26B3",
    "Exhibit": "#D65FCE",
    "Appendix": "#8C1C85",
    "Evaluation agreement": "#B37A00",
    "NDA": "#F0B113",
    "MNDA (master NDA)": "#C98F00",
    "MNDA + evaluation": "#F5C94F",
    "Certificate of destruction": "#8A6A1E",
    "Letter of understanding": "#A35A3C",
    "Letter (other)": "#C98468",
    "Termination letter": "#D82D41",
    "Not a contract (NA)": "#6E6659",
    "Other": "#8E8576",
    data.UNCLASSIFIED: MUTED,
}
MATCH_COLORS = {
    "Registered client": "#0B6FC1",
    "Auto-created client": "#077982",
    "Inherited from family": "#4C32DF",
    "Set by a reviewer": "#F0B113",
    data.NO_CLIENT: ALERT,
}
# Streamlit color names (badges) -> hex (table chips), in the theme's light palette.
NAMED_COLORS: dict[data.BadgeColor, str] = {
    "red": "#D82D41",
    "orange": "#EC7346",
    "yellow": "#F0B113",
    "green": "#287A4D",
    "blue": "#0B6FC1",
    "violet": "#7A2FD0",
    "gray": "#8E8576",
}
STATUS_COLORS: dict[str, data.BadgeColor] = {
    data.STATUS_PROCESSED: "green", data.STATUS_REVIEWED: "blue", data.STATUS_REVIEW: "orange",
    data.STATUS_FAILED: "red", data.STATUS_REJECTED: "gray"}
LINK_STATUS_COLORS: dict[str, data.BadgeColor] = {
    data.LINK_MATCHED: "green", data.LINK_AMBIGUOUS: "orange", data.LINK_UNRESOLVED: "red"}

_LEGEND = {"top": 0, "left": 0, "icon": "roundRect", "itemWidth": 10, "itemHeight": 10}
_GRID = {"left": 4, "right": 12, "top": 36, "bottom": 4}


def intake(timeline: pd.DataFrame) -> dict[str, Any]:
    """Documents uploaded per time bucket, stacked by outcome, with the running total on a second axis."""
    many = len(timeline) > 30
    bars = [
        {
            "name": outcome,
            "type": "bar",
            "stack": "intake",
            "barMaxWidth": 34,
            "itemStyle": {"color": OUTCOME_COLORS[outcome]},
            "emphasis": {"focus": "series"},
            "encode": {"x": "bucket", "y": outcome},
        }
        for outcome in data.INTAKE_SERIES
        if outcome in timeline.columns
    ]
    running = {
        "name": "Total to date",
        "type": "line",
        "yAxisIndex": 1,
        "smooth": 0.3,
        "symbol": "circle",
        "symbolSize": 6,
        "lineStyle": {"width": 2},
        "itemStyle": {"color": RUNNING_TOTAL_COLOR},
        "encode": {"x": "bucket", "y": "Total to date"},
    }
    spec: dict[str, Any] = {
        "dataset": {"source": timeline},
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}, "valueFormatter": "%,d"},
        "legend": _LEGEND,
        "grid": {**_GRID, "top": 44, "bottom": 44 if many else 4},
        "xAxis": {"type": "category", "axisTick": {"show": False}},
        "yAxis": [
            {"type": "value", "minInterval": 1, "splitLine": {"lineStyle": {"opacity": 0.6}}},
            {"type": "value", "minInterval": 1, "splitLine": {"show": False}},
        ],
        "series": [*bars, running],
    }
    if many:
        spec["dataZoom"] = [{"type": "inside"}, {"type": "slider", "height": 18, "bottom": 8}]
    return spec


def coverage(stages: pd.DataFrame) -> dict[str, Any]:
    """How far documents got through the pipeline, as bars against the ingested total."""
    total = int(stages["documents"].iloc[0]) if len(stages) else 0
    last = len(stages) - 1
    return {
        "tooltip": {"trigger": "item", "formatter": "{b}<br/>Documents: {c}"},
        "grid": {"left": 4, "right": 76, "top": 4, "bottom": 4},
        "xAxis": {"type": "value", "max": max(total, 1), "show": False},
        "yAxis": {
            "type": "category",
            "inverse": True,
            "data": stages["stage"].tolist(),
            "axisTick": {"show": False},
            "axisLine": {"show": False},
        },
        "series": [
            {
                "name": "Documents",
                "type": "bar",
                "barWidth": "56%",
                "showBackground": True,
                "backgroundStyle": {"color": "rgba(142, 133, 118, 0.12)", "borderRadius": 4},
                "itemStyle": {"borderRadius": 4},
                "label": {"show": True, "position": "right", "fontWeight": 600},
                "data": [
                    {
                        "value": int(n),
                        "itemStyle": {"color": "#287A4D" if i == last else PALETTE[0]},
                        "label": {"formatter": text},
                    }
                    for i, (n, text) in enumerate(zip(stages["documents"], stages["label"]))
                ],
            }
        ],
    }


def mix_colors(mix: pd.DataFrame, by: str) -> list[str]:
    if by == data.MIX_BY_MATCH:
        return [MATCH_COLORS.get(s, MUTED) for s in mix["slice"]]
    palette = iter(PALETTE)
    special = {data.OTHER_CLIENTS: MUTED, data.NO_CLIENT: ALERT}
    return [special.get(s) or next(palette, MUTED) for s in mix["slice"]]


def client_donut(mix: pd.DataFrame, by: str, total: int, caption: str) -> dict[str, Any]:
    """Selectable donut of documents per client (or per identification method), with the total in the center."""
    return {
        "dataset": {"source": mix[["name", "documents"]]},
        "tooltip": {"trigger": "item", "formatter": "{b}<br/><b>{@documents}</b> documents ({d}%)"},
        "legend": {
            "type": "scroll",
            "orient": "vertical",
            "right": 0,
            "top": "middle",
            "icon": "circle",
            "itemWidth": 8,
            "itemHeight": 8,
            "itemGap": 9,
            "textStyle": {"width": 170, "overflow": "truncate"},
        },
        "title": {
            "text": f"{total:,}",
            "subtext": caption,
            "left": "29%",
            "top": "40%",
            "textAlign": "center",
            "textStyle": {"fontSize": 24, "fontWeight": 600},
            "subtextStyle": {"fontSize": 12},
            "itemGap": 2,
        },
        "series": [
            {
                "name": by,
                "type": "pie",
                "radius": ["54%", "80%"],
                "center": ["30%", "50%"],
                "padAngle": 1.5,
                "minAngle": 3,
                "itemStyle": {"borderRadius": 5},
                "label": {"show": False},
                "selectedMode": "single",
                "selectedOffset": 8,
                "color": mix_colors(mix, by),
                "encode": {"itemName": "name", "value": "documents"},
            }
        ],
    }


def document_mix(mix: pd.DataFrame) -> dict[str, Any]:
    """Horizontal bars of documents per category, stacked by contract side."""
    sides = [c for c in mix.columns if c != "category"]
    return {
        "dataset": {"source": mix},
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "shadow"}, "valueFormatter": "%,d"},
        "legend": _LEGEND,
        "grid": {**_GRID, "top": 32},
        "xAxis": {"type": "value", "minInterval": 1, "splitLine": {"lineStyle": {"opacity": 0.6}}},
        "yAxis": {"type": "category", "inverse": True, "axisTick": {"show": False}},
        "series": [
            {
                "name": side,
                "type": "bar",
                "stack": "side",
                "barMaxWidth": 20,
                "itemStyle": {"color": SIDE_COLORS.get(side, MUTED)},
                "emphasis": {"focus": "series"},
                "encode": {"y": "category", "x": side},
            }
            for side in sides
        ],
    }
