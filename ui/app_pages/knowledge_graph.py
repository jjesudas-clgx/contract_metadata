"""Contract relationships (the knowledge graph explorer): how a client's contracts, or one contract family, fit
together."""
from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

from core import ai_changes, changes, charts, components, data, graph
from core.components import bullet_list, card_header, date_text, facts, md

PANEL_HEIGHT = 720
TABLE_HEIGHT = 330
CHANGES_SHOWN = 6
FILTER_DEFAULTS: dict[str, Any] = {
    "graph_types": [],
    "graph_relationships": [],
    "graph_confidence": 0.0,
    "graph_citations": True,
    "graph_versions": True,
    "graph_clients": True,
    "graph_labels": False,
    "graph_highlight": "",
}
# Non-breaking spaces keep each symbol with its words when the line wraps.
LEGEND = " · ".join(item.replace(" ", "\u00a0") for item in [
    ":gray[━━] Matched",
    ":gray[┈┈] Related to",
    ":orange[╍╍] Ambiguous match",
    ":red[╌╌] Cites a document not uploaded",
    ":gray[◌] Earlier version",
    ":red[◯] Processing failed",
])


# ------------------------------------------------------------------ callbacks
def focus_client(client: str) -> None:
    st.session_state["focus"] = graph.FOCUS_CLIENT
    st.session_state["client"] = client


def focus_family(option: str) -> None:
    st.session_state["focus"] = graph.FOCUS_DOCUMENT
    st.session_state["document"] = option


def reset_filters() -> None:
    for key, value in FILTER_DEFAULTS.items():
        st.session_state[key] = value


# ------------------------------------------------------------------ details panel
def document_panel(doc: pd.Series, focus: str, selection: str | None, tz: str) -> None:
    st.markdown(f"**{md(doc['display_name'])}**")
    with st.container(horizontal=True, gap="small"):
        st.badge(doc["type_label"], icon=":material/description:", color="blue")
        st.badge(doc["side_label"], color="gray")
        st.badge(doc["status"], color=charts.STATUS_COLORS[doc["status"]])
        if not doc["is_latest_version"]:
            st.badge("Superseded", icon=":material/history:", color="gray")
    confidence = doc["extraction_confidence"]
    size = int(doc["family_size"])
    facts({
        "Client": doc["client_label"],
        "File": doc["file_label"],
        "Effective": date_text(doc["agreement_effective_date"]) or "Not stated",
        "Execution": doc["execution_label"],
        "Family": doc["role_label"] if size <= 1 else f"{doc['role_label']} of {size} documents",
        "Confidence": f"{confidence:.0%}" if pd.notna(confidence) else "—",
        "Uploaded": components.local_time(doc["uploaded_at"], tz),
    })
    if isinstance(doc["error_short"], str):
        st.error(md(doc["error_short"]), icon=":material/error:")
    if doc["issues"]:
        st.markdown("**Review items**")
        bullet_list(doc["issues"])
    with st.container(horizontal=True, gap="small"):
        if not (focus == graph.FOCUS_DOCUMENT and selection == doc["doc_option"]):
            st.button("Explore family", icon=":material/account_tree:", on_click=focus_family,
                      args=(doc["doc_option"],), help="Show this document's whole contract family")
        if not (focus == graph.FOCUS_CLIENT and selection == doc["client_label"]):
            st.button("Client view", icon=":material/domain:", on_click=focus_client, args=(doc["client_label"],),
                      help="Show every contract of this document's client")
    if st.button("Review document", icon=":material/rate_review:", width="stretch",
                 help="Open this document in Human review to check its metadata and parent agreement"):
        components.open_review(doc)


def client_panel(client: str, docs: pd.DataFrame, clients: pd.DataFrame, focus: str, selection: str | None) -> None:
    mine = docs[docs["client_label"] == client]
    entry = clients[clients["client_name"] == client]
    st.markdown(f"**{md(client)}**")
    with st.container(horizontal=True, gap="small"):
        st.badge("Client", icon=":material/domain:", color="violet")
        if not entry.empty:
            registered = bool(entry["registered"].iloc[0])
            st.badge("Registered" if registered else "Auto-created", color="blue" if registered else "gray")
    facts({
        "Code": entry["client_code"].iloc[0] if not entry.empty else None,
        "Documents": f"{len(mine):,}",
        "Contract families": f"{int(mine['family_role'].eq('ROOT').sum()):,}",
        "Needs review": f"{int(mine['needs_review'].sum()):,}",
        "Contracts": " and ".join(sorted(mine["side_label"].unique())),
    })
    aliases = entry["name_aliases"].iloc[0] if not entry.empty else []
    if aliases:
        st.caption("Also written as " + ", ".join(md(a) for a in aliases))
    if not (focus == graph.FOCUS_CLIENT and selection == client):
        st.button("Client view", icon=":material/domain:", on_click=focus_client, args=(client,),
                  help="Show every contract of this client")
    if st.button("Contract changes", icon=":material/difference:", width="stretch",
                 help="See what changes from one document to the next across this client's contracts"):
        components.open_changes(client)


def citation_panel(cited: pd.Series, docs: pd.DataFrame) -> None:
    st.markdown(f"**{md(cited['citation'])}**")
    st.badge("Cited, not uploaded", icon=":material/link_off:", color="red")
    kind = cited["cited_type"]
    facts({
        "Cited as": cited["relationship"],
        "Type": data.TYPE_LABELS.get(kind, kind) if isinstance(kind, str) else None,
        "Dated": date_text(cited["cited_date"]),
        "Number": cited["identifier"] if isinstance(cited["identifier"], str) else None,
    })
    names = docs.set_index("document_id")["display_name"].reindex(cited["cited_by"]).dropna().tolist()
    st.markdown(f"**Cited by {len(names)} document{'s' if len(names) != 1 else ''}**")
    bullet_list(names)
    st.caption("Upload this agreement to the contracts bucket. The next pipeline run links the documents that cite "
               "it automatically.")


def what_changed(rel: pd.Series, docs: pd.DataFrame) -> None:
    """What the LLM finds changed from the earlier linked document to the later one, once it has compared them."""
    conn = changes.for_relationship(rel, docs)
    if conn is None:
        return
    by_id = docs.set_index("document_id", drop=False)
    before, after = by_id.loc[conn.before_id], by_id.loc[conn.after_id]
    st.markdown("**What changed**",
                help=f"What the AI finds changed from {before['display_name']} to {after['display_name']}, reading "
                     "both documents")
    check = ai_changes.cached(before, after, conn.relationship)
    if check is None:
        if st.button("Check changes with AI", icon=":material/auto_awesome:", width="stretch",
                     key=f"ai_changes_{conn.key}",
                     help="The model reads both documents in full and lists what changed. The result is kept."):
            try:
                rows = changes.load_rows(docs, {conn.before_id, conn.after_id})
            except Exception:  # noqa: BLE001 - the extracted fields are only a guide to the model
                rows = {}
            try:
                with st.spinner("The model is comparing the documents…", show_time=True):
                    ai_changes.check(before, after, conn.relationship, conn=conn, rows=rows)
            except ai_changes.CheckError as error:
                st.caption(md(data.truncate(str(error), 300)))
                return
            st.rerun()
        st.caption("Not checked yet.")
    elif not check.changes:
        st.caption("The AI found no changes in substance.")
    else:
        if check.summary:
            st.caption(md(check.summary))
        lines = []
        for change in check.changes[:CHANGES_SHOWN]:
            earlier = md(change.earlier) if change.earlier else "*not stated*"
            later = md(change.later) if change.later else "*not stated*"
            lines.append(f"- **{md(change.topic)}** ({change.kind.lower()}): {earlier} → {later}")
        more = len(check.changes) - CHANGES_SHOWN
        if more > 0:
            lines.append(f"- *and {more} more*")
        st.markdown("\n".join(lines))
    client = by_id["client_label"].get(conn.after_id)
    if isinstance(client, str) and st.button(
            "All changes for this client", icon=":material/difference:", width="stretch",
            key=f"changes_{conn.key}", help=f"See every connected document of {client} on Contract changes"):
        components.open_changes(client)


def relationship_panel(rel: pd.Series, docs: pd.DataFrame) -> None:
    st.markdown("**Relationship details**")
    target = rel["to_name"] if isinstance(rel["to_name"], str) else f"{rel['citation']} (not uploaded)"
    confidence = rel["link_confidence"]
    page = rel["evidence_page"]
    source_file = docs.set_index("document_id")["file_label"].get(rel["from_document_id"], "")
    facts({
        "Source": rel["from_name"],
        "Target": target,
        "Type": rel["relationship_label"],
        "Confidence": f"{confidence:.0%}" if pd.notna(confidence) else "Not scored",
        "Found in": f"{source_file}, page {page}" if pd.notna(page) else source_file,
        "Discovery": rel["method_label"],
        "Status": rel["status"],
    })
    quote = rel["evidence_quote"]
    if isinstance(quote, str) and quote.strip():
        st.markdown("**Evidence**")
        st.markdown(f"> {md(quote.strip())}")
    reason = rel["link_reason"]
    if isinstance(reason, str) and reason.strip():
        st.caption(md(reason.strip()))
    what_changed(rel, docs)
    source = docs[docs["document_id"] == rel["from_document_id"]]
    if not source.empty:
        parent = bool(rel["is_parent_link"])
        if st.button(
            "Review link" if parent else "Review citing document", icon=":material/rate_review:", width="stretch",
            help=f"Open {rel['from_name']} in Human review, where you keep, change or remove the agreement it "
                 "belongs to" + ("" if parent else ". This link is a citation, not its parent link."),
        ):
            components.open_review(source.iloc[0])


def client_link_panel(doc: pd.Series) -> None:
    st.markdown("**How the client was identified**")
    source = doc["client_name_source"]
    facts({
        "Document": doc["display_name"],
        "Client": doc["client_label"],
        "Identified by": doc["match_label"],
        "Named in": data.SOURCE_LABELS.get(source, source) if isinstance(source, str) else None,
        "Name as written": doc["client_name"] if isinstance(doc["client_name"], str) else None,
    })


def overview_panel(view: graph.GraphView) -> None:
    st.markdown("**In this view**")
    rels = view.rels
    with st.grid(2, gap="small"):
        st.metric("Documents", f"{len(view.docs):,}")
        st.metric("Families", f"{int(view.docs['family_role'].eq('ROOT').sum()):,}")
        st.metric("Linked", f"{int(rels['status'].eq(data.LINK_MATCHED).sum()):,}",
                  help="Relationships between two uploaded documents")
        st.metric("Not uploaded", f"{len(view.citations):,}", help="Agreements that are cited but not uploaded")
    ambiguous = int(rels["status"].eq(data.LINK_AMBIGUOUS).sum())
    notes = []
    if ambiguous:
        notes.append(f":orange[{ambiguous} ambiguous match{'es' if ambiguous != 1 else ''}] to confirm")
    if view.filtered_out:
        notes.append(f"{view.filtered_out} document{'s' if view.filtered_out != 1 else ''} hidden by the filters")
    if notes:
        st.markdown("  \n".join(notes))
    st.caption(":material/touch_app: Click a document, client, citation or relationship to see its details. "
               "Hover a document or an arrow to see its name. Drag to rearrange, scroll to zoom.")


# ------------------------------------------------------------------ page
tz = components.display_tz()
actions = components.page_header(
    "Contract relationships",
    ":material/hub:",
    "How contracts amend, extend and supersede each other, and which cited agreements are missing",
)
dataset = components.load()
docs = components.side_docs(dataset)
rels = dataset.rels

with st.container(horizontal=True, vertical_alignment="bottom", gap="medium"):
    focus = st.segmented_control(
        "Explore by",
        graph.FOCUS_OPTIONS,
        default=graph.FOCUS_CLIENT,
        required=True,
        key="focus",
        bind="query-params",
        help="A client's contracts, one document's contract family, or the whole portfolio. Every view adds the "
             "documents one relationship away.",
    ) or graph.FOCUS_CLIENT
    selection: str | None = None
    if focus == graph.FOCUS_CLIENT:
        selection = st.selectbox(
            "Client", graph.client_options(docs), key="client", bind="query-params", width=420,
            help="Clients with the most documents first")
    elif focus == graph.FOCUS_DOCUMENT:
        options, default = graph.document_options(docs)
        selection = st.selectbox(
            "Document", options, index=default, key="document", bind="query-params", width=600,
            help="Shows the document's contract family. Type to search by name or client.")

in_scope, _, _ = graph.scope(docs, rels, focus, selection)
scoped = docs[docs["document_id"].isin(in_scope)]
type_options = [t for t in data.TYPE_ORDER if t in set(scoped["type_label"])]
scoped_rels = rels[rels["from_document_id"].isin(in_scope)]
relationship_options = [r for r in data.RELATIONSHIP_LABELS.values() if r in set(scoped_rels["relationship_label"])]

filter_col, graph_col, detail_col = st.columns([1.1, 3.2, 1.5], gap="small")
with filter_col.container(border=True, height=PANEL_HEIGHT):
    with st.container(horizontal=True, vertical_alignment="center"):
        st.markdown("**Filters**")
        st.button("Reset", icon=":material/restart_alt:", type="tertiary", on_click=reset_filters,
                  help="Show everything again")
    types = st.pills("Document type", type_options, selection_mode="multi", key="graph_types",
                     persist_state="session", help="Show only these types. Leave empty to show all.")
    relationships = st.pills("Relationship", relationship_options, selection_mode="multi",
                             key="graph_relationships", persist_state="session",
                             help="Show only these relationships. Leave empty to show all.")
    min_confidence = st.slider(
        "Minimum link confidence", 0.0, 1.0, 0.0, 0.05, format="percent", key="graph_confidence",
        persist_state="session",
        help="Hides links the linker scored below this. Citations of agreements that are not uploaded have no score "
             "and stay visible.")
    citations = st.toggle("Cited, not uploaded", value=True, key="graph_citations", persist_state="session")
    versions = st.toggle("Earlier versions", value=True, key="graph_versions", persist_state="session")
    client_nodes = st.toggle("Client nodes", value=True, key="graph_clients", persist_state="session")
    labels = st.toggle("Relationship labels", value=False, key="graph_labels", persist_state="session",
                       help="Name every relationship on its arrow. Easiest to read with one family in focus; "
                            "hovering an arrow names it anyway.")
    highlight = st.text_input("Highlight", key="graph_highlight", placeholder="Find a document",
                              icon=":material/search:", persist_state="session")

filters = graph.Filters(
    types=tuple(types),
    relationships=tuple(relationships),
    min_confidence=float(min_confidence),
    citations=citations,
    versions=versions,
    clients=client_nodes,
    labels=labels,
    highlight=highlight or "",
)
view = graph.build(docs, rels, focus, selection, filters)

picked: graph.NodeRef | graph.LinkRef | None = None
with graph_col.container(border=True, height=PANEL_HEIGHT):
    if not view.nodes:
        st.info("No documents match this view. Choose another client or document, or reset the filters.",
                icon=":material/filter_alt_off:")
    else:
        event = st.echarts_chart(
            view.spec,
            height=graph.CHART_HEIGHT,
            on_select="rerun",
            key=graph.view_key("graph", focus, selection, components.current_side(), graph.layout_key(filters)),
            alt=f"Relationship graph of {len(view.docs)} document{'s' if len(view.docs) != 1 else ''}",
        )
        picked = graph.selected(view, event.selection)
        st.caption(LEGEND)

with detail_col.container(border=True, height=PANEL_HEIGHT):
    by_id = view.docs.set_index("document_id")
    if isinstance(picked, graph.NodeRef) and picked.kind == "document" and picked.key in by_id.index:
        document_panel(by_id.loc[picked.key], focus, selection, tz)
    elif isinstance(picked, graph.NodeRef) and picked.kind == "client":
        client_panel(picked.key, docs, dataset.clients, focus, selection)
    elif isinstance(picked, graph.NodeRef) and picked.kind == "citation":
        cited = view.citations[view.citations["citation_key"] == picked.key]
        if not cited.empty:
            citation_panel(cited.iloc[0], docs)
    elif isinstance(picked, graph.LinkRef) and picked.kind == "relationship":
        rel = view.rels[view.rels["relationship_id"] == picked.key]
        if not rel.empty:
            relationship_panel(rel.iloc[0], docs)
    elif isinstance(picked, graph.LinkRef) and picked.kind == "client" and picked.key in by_id.index:
        client_link_panel(by_id.loc[picked.key])
    else:
        overview_panel(view)

matched = int(view.rels["status"].eq(data.LINK_MATCHED).sum())
actions.badge(f"{len(view.docs):,} document{'s' if len(view.docs) != 1 else ''}", icon=":material/description:",
              color="gray")
actions.badge(f"{matched:,} link{'s' if matched != 1 else ''}", icon=":material/link:", color="gray")
if len(view.citations):
    actions.badge(f"{len(view.citations):,} cited, not uploaded", icon=":material/link_off:", color="red")

table = graph.relationship_table(view)
with st.container(border=True):
    controls = card_header(
        "Relationships in view",
        "Each link, how the linker found it, and the evidence quoted from the citing document",
    )
    controls.download_button(
        "CSV",
        data=lambda: data.to_csv(table),
        file_name="contract_relationships.csv",
        mime="text/csv",
        icon=":material/download:",
        on_click="ignore",
        type="tertiary",
    )
    if table.empty:
        st.caption("No relationships in this view.")
    else:
        statuses = list(charts.LINK_STATUS_COLORS)
        st.dataframe(
            table.assign(Status=table["Status"].map(lambda s: [s])),
            column_config={
                "From": st.column_config.TextColumn("From", width=210),
                "Relationship": st.column_config.TextColumn("Relationship", width=110),
                "To": st.column_config.TextColumn("To", width=210),
                "Status": st.column_config.MultiselectColumn(
                    "Status", options=statuses, width=110,
                    color=[charts.NAMED_COLORS[charts.LINK_STATUS_COLORS[s]] for s in statuses]),
                "Confidence": st.column_config.ProgressColumn(
                    "Confidence", min_value=0.0, max_value=1.0, format="percent", width=110),
                "Found by": st.column_config.TextColumn("Found by", width=120),
                "Page": st.column_config.NumberColumn("Page", format="%d", width=56),
                "Evidence": st.column_config.TextColumn("Evidence", width="large"),
            },
            hide_index=True,
            height=TABLE_HEIGHT,
            alt="Relationships drawn in the graph",
        )
