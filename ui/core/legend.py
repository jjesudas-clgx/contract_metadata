"""The contract relationships legend: what the shapes, colors and lines in the graph stand for, each entry a toggle
that highlights what it stands for in the graph (`graph.Filters.emphasis`). A custom component, because the entries
are drawn exactly as the graph draws them, which a pill's text label cannot do."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict

import streamlit as st

from core.graph import LegendRow

_HTML = """
<div class="legend">
  <div class="head">
    <span class="hint">Click an entry to highlight it in the graph, and again to undo.</span>
    <button type="button" class="clear" hidden>Clear highlights</button>
  </div>
  <div class="rows"></div>
</div>
"""

_CSS = """
.legend {
  font-family: var(--st-font);
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--st-text-color);
}
.head { display: flex; align-items: center; gap: 12px; margin-bottom: 4px; }
.hint { opacity: 0.7; }
.clear {
  font: inherit;
  color: var(--st-primary-color);
  background: none;
  border: none;
  padding: 0 4px;
  cursor: pointer;
}
.clear:hover { text-decoration: underline; }
.row { display: flex; align-items: flex-start; gap: 12px; margin: 2px 0; }
.title { flex: none; width: 80px; font-weight: 600; padding-top: 2px; }
.items { display: flex; flex-wrap: wrap; align-items: center; gap: 2px 4px; }
.item, .note {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
  padding: 1px 9px;
  border: 1px solid transparent;
  border-radius: 999px;
}
.item {
  font: inherit;
  color: inherit;
  background: none;
  cursor: pointer;
  transition: opacity 0.15s, background-color 0.15s;
}
.item:hover { background: var(--st-secondary-background-color); }
.item[aria-pressed="true"] {
  border-color: var(--st-primary-color);
  background: color-mix(in srgb, var(--st-primary-color) 12%, transparent);
}
.picking .item[aria-pressed="false"] { opacity: 0.55; }
.picking .item[aria-pressed="false"]:hover { opacity: 0.9; }
.item:focus-visible, .clear:focus-visible { outline: 2px solid var(--st-primary-color); outline-offset: 1px; }
.note { opacity: 0.7; }
.swatch { display: inline-flex; align-items: center; gap: 4px; }
"""

_JS = """
export default function (component) {
  const { data, parentElement, setTriggerValue } = component
  const root = parentElement.querySelector(".legend")
  if (!root) return
  const rows = data?.rows ?? []
  const offered = new Set(rows.flatMap(row => row.items.map(item => item.id)).filter(Boolean))
  const picks = new Set((data?.picks ?? []).filter(id => offered.has(id)))
  const focused = parentElement.activeElement?.dataset?.id
  const body = root.querySelector(".rows")
  const clear = root.querySelector(".clear")

  const refresh = () => {
    root.classList.toggle("picking", picks.size > 0)
    clear.hidden = picks.size === 0
    for (const button of body.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(picks.has(button.dataset.id)))
    }
  }
  const send = () => {
    refresh()
    setTriggerValue("picks", [...picks])
  }

  body.replaceChildren(...rows.map(row => {
    const group = document.createElement("div")
    group.className = "row"
    group.setAttribute("role", "group")
    group.setAttribute("aria-label", row.title)
    const title = document.createElement("span")
    title.className = "title"
    title.textContent = row.title
    const items = document.createElement("div")
    items.className = "items"
    for (const item of row.items) {
      const entry = document.createElement(item.id ? "button" : "span")
      entry.className = item.id ? "item" : "note"
      if (item.swatch) {
        const swatch = document.createElement("span")
        swatch.className = "swatch"
        swatch.setAttribute("aria-hidden", "true")
        swatch.innerHTML = item.swatch
        entry.append(swatch)
      }
      const text = document.createElement("span")
      text.textContent = item.label
      entry.append(text)
      if (item.id) {
        entry.type = "button"
        entry.dataset.id = item.id
        entry.onclick = () => {
          if (picks.has(item.id)) picks.delete(item.id)
          else picks.add(item.id)
          send()
        }
      }
      items.append(entry)
    }
    group.append(title, items)
    return group
  }))
  clear.onclick = () => {
    picks.clear()
    send()
  }
  refresh()
  if (focused) body.querySelector(`button[data-id="${CSS.escape(focused)}"]`)?.focus()
}
"""

_LEGEND = st.components.v2.component("contract_graph_legend", html=_HTML, css=_CSS, js=_JS)


def graph_legend(rows: Sequence[LegendRow], picks: Iterable[str], picks_key: str) -> None:
    """Draw the legend with the `picks` entries pressed. Clicking entries stores the ids of those pressed in
    `st.session_state[picks_key]`, for the next run's `Filters.emphasis`."""
    key = f"{picks_key}_legend"

    def picked() -> None:
        value = st.session_state[key].get("picks")
        if isinstance(value, list):
            st.session_state[picks_key] = [str(pick) for pick in value]

    _LEGEND(key=key, data={"rows": [asdict(row) for row in rows], "picks": sorted(picks)}, on_picks_change=picked)
