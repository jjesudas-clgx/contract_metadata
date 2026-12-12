"""AI contract assistant (planned): questions about the contract portfolio, answered with citations."""
from __future__ import annotations

import streamlit as st

from core import components, data
from core.components import Capability

components.page_header(
    "AI contract assistant",
    ":material/smart_toy:",
    "Ask questions about your contracts in plain English and get answers that cite their sources",
)
dataset = components.load()
docs = components.side_docs(dataset)
rels = dataset.rels[dataset.rels["from_document_id"].isin(docs["document_id"])]

with st.container(horizontal=True, gap="small"):
    st.metric("Documents to draw on", f"{int(docs['processing_status'].eq('SUCCESS').sum()):,}",
              icon=":material/description:", border=True, help="Documents whose metadata was extracted")
    st.metric("Pages of contract text", f"{int(docs['page_count'].sum()):,}", icon=":material/auto_stories:",
              border=True)
    st.metric("Known relationships", f"{int(rels['status'].eq(data.LINK_MATCHED).sum()):,}",
              icon=":material/hub:", border=True, help="Links between uploaded documents in the knowledge graph")
    st.metric("Clients", f"{docs.loc[docs['client_id'].notna(), 'client_id'].nunique():,}",
              icon=":material/domain:", border=True)

components.planned_module(
    "A conversational assistant grounded in the extracted metadata, the contract text and the knowledge graph. "
    "The figures above are what it will draw on today.",
    [
        Capability(":material/forum:", "Plain-English questions",
                   "\"Which UWM statements of work end this year?\" or \"What amends the NTT DATA MSA?\""),
        Capability(":material/database:", "Grounded answers",
                   "Answers come from the BigQuery metadata and the contract text, not the model's memory."),
        Capability(":material/format_quote:", "Citations",
                   "Every answer links to the documents and pages it relies on."),
        Capability(":material/account_tree:", "Relationship-aware",
                   "Follows amendments and SOWs to the agreement that governs them."),
        Capability(":material/psychology:", "Transparent reasoning",
                   "Shows the queries and steps behind each answer."),
        Capability(":material/lock:", "Access control",
                   "Answers only from the contracts each user is allowed to see."),
    ],
)
