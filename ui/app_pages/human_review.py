"""Human review and metadata verification (planned): check, correct and approve what the model extracted."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import components, data
from core.components import Capability

components.page_header(
    "Human review",
    ":material/fact_check:",
    "Verify extracted metadata against the source document, then approve or correct it",
)
docs = components.side_docs(components.load())

def age_text(age: pd.Timedelta | None) -> str:
    if age is None or pd.isna(age):
        return "—"
    hours = int(age.total_seconds() // 3600)
    if hours < 1:
        return "Under an hour"
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{age.days:,} days"


flagged = docs[docs["needs_review"]]
queue = data.review_queue(docs)
top = queue.sort_values("documents", ascending=False, kind="stable").head(1)
waiting = pd.Timestamp.now(tz="UTC") - flagged["uploaded_at"].min() if len(flagged) else None
with st.container(horizontal=True, gap="small"):
    st.metric("Awaiting review", f"{len(flagged):,}", icon=":material/pending_actions:", border=True)
    st.metric("Review items", f"{int(flagged['review_reasons'].map(len).sum()):,}", icon=":material/checklist:",
              border=True, help="A document can have several items to check")
    st.metric("Largest queue", f"{int(top['documents'].iloc[0]):,}" if len(top) else "—",
              top["category"].iloc[0] if len(top) else None,
              delta_color="off", delta_arrow="off", icon=":material/inbox:", border=True,
              help="Documents in the review category with the most documents")
    st.metric("Oldest waiting", age_text(waiting), icon=":material/hourglass_top:", border=True,
              help="Time since the oldest flagged document was uploaded")

components.planned_module(
    "A workspace where reviewers check each flagged document against its source, fix what the model got wrong "
    "and clear the exception queues. The figures above are live from BigQuery.",
    [
        Capability(":material/picture_as_pdf:", "Side-by-side verification",
                   "The source PDF next to the extracted fields, with the supporting evidence highlighted."),
        Capability(":material/speed:", "Confidence at a glance",
                   "Each field's confidence and page reference, with the least certain values first."),
        Capability(":material/task_alt:", "Approve, correct or re-extract",
                   "One action per field or per document, with re-extraction for misread files."),
        Capability(":material/history_edu:", "Audit trail",
                   "Every correction recorded with who, when and why, and written back to BigQuery."),
        Capability(":material/link:", "Resolve relationships",
                   "Confirm ambiguous parent agreements and attach the ones the linker could not find."),
        Capability(":material/assignment_ind:", "Work queues",
                   "The dashboard's exception queues, assigned to reviewers and tracked to completion."),
    ],
)
