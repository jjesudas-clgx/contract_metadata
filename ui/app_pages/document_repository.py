"""Document repository and ingestion (planned): every contract file with its metadata, versions and links."""
from __future__ import annotations

import streamlit as st

from core import components
from core.components import Capability

components.page_header(
    "Document repository",
    ":material/folder_open:",
    "Every contract file in Cloud Storage with its extracted metadata, versions and linked documents",
)
docs = components.side_docs(components.load())

size_mb = docs["file_size_bytes"].sum() / 1_000_000
with st.container(horizontal=True, gap="small"):
    st.metric("Files", f"{len(docs):,}", icon=":material/description:", border=True)
    st.metric("Pages", f"{int(docs['page_count'].sum()):,}", icon=":material/auto_stories:", border=True)
    st.metric("Scanned (OCR)", f"{int(docs['ocr_used'].sum()):,}", icon=":material/document_scanner:", border=True)
    st.metric("Storage", f"{size_mb:,.1f} MB", icon=":material/cloud:", border=True)
    st.metric("Clients", f"{docs.loc[docs['client_id'].notna(), 'client_id'].nunique():,}",
              icon=":material/domain:", border=True)

components.planned_module(
    "A searchable library of every contract, where documents are uploaded, tracked through processing and opened "
    "beside their metadata. The figures above are live from BigQuery.",
    [
        Capability(":material/manage_search:", "Search and filter",
                   "Find documents by client, type, side, status, effective date or any extracted field."),
        Capability(":material/cloud_upload:", "Upload and batch tracking",
                   "Upload files straight to the contracts bucket and follow each batch through processing."),
        Capability(":material/preview:", "Document preview",
                   "Read the PDF beside its extracted metadata, page by page."),
        Capability(":material/history:", "Version history",
                   "See which version supersedes which, and what changed between them."),
        Capability(":material/account_tree:", "Linked documents",
                   "Open each document's contract family, one click from the knowledge graph."),
        Capability(":material/download:", "Export",
                   "Download the selected documents and their metadata as CSV or Excel."),
    ],
)
