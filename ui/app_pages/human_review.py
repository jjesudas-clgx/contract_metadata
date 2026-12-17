"""Human review: check a document's extracted metadata against its source file, correct it, then approve or reject it.

Corrections are drafts in the session until the reviewer saves or approves them; they are then written to BigQuery as
reviewer (MANUAL) values that the pipeline keeps, and every decision is recorded in review_decisions.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

import pandas as pd
import streamlit as st
from streamlit.errors import StreamlitAPIException

from core import charts, components, data, documents, reasons, review
from core.components import card_header, highlight_text, md

VIEW_HEIGHT = 640
SCHEMA_HEIGHT = 790
ROW = [0.30, 0.40, 0.20, 0.10]  # field label | input | chip | evidence page
COLUMNS = [0.52, 0.48]  # viewer | schema
THUMB_PAGES = 6
MAX_HITS = 12
FILTER_ALL, FILTER_ATTENTION, FILTER_EDITED = "All fields", "Needs attention", "Edited"
EDITED = review.Chip("Edited", "blue", ":material/edit:", "Changed in this review and not saved yet")
STATUS_ICONS = {
    data.STATUS_PROCESSED: ":material/task_alt:",
    data.STATUS_REVIEWED: ":material/verified:",
    data.STATUS_REVIEW: ":material/pending_actions:",
    data.STATUS_FAILED: ":material/error:",
    data.STATUS_REJECTED: ":material/block:",
}
CLIENT_CHIPS = {
    "REGISTRY": review.Chip("Registered", "green", ":material/verified:", "Matched to a registered client"),
    "AUTO": review.Chip("Auto-created", "gray", None,
                        "Not a registered client yet: created from the name on page 1 or in the introduction"),
    "FAMILY": review.Chip("Family", "violet", ":material/subdirectory_arrow_right:",
                          "No client named on page 1 or in the introduction: taken from the contract family"),
    "MANUAL": review.Chip("Reviewer", "blue", ":material/person:", "Set by a reviewer"),
}
DECISION_COLORS: dict[str, data.BadgeColor] = {
    "Approved": "green", "Corrected": "blue", "Rejected": "gray", "Re-extraction requested": "orange",
    "Reopened": "violet"}
CONFIRM = {
    "APPROVED": ("Approve", ":material/check:"),
    "CORRECTED": ("Save corrections", ":material/save:"),
    "REJECTED": ("Reject", ":material/close:"),
    "REOPENED": ("Reopen", ":material/undo:"),
}


@dataclass(frozen=True, eq=False)
class Context:
    """What the decision dialogs need, captured when the reviewer opens one."""
    rv: review.Review
    draft: review.Draft
    state: review.ParentState
    names: dict[str, str]  # document id -> name
    clients: dict[str, str]  # client choice -> label
    next_doc: str | None  # the document to show after an approval or a rejection


def age_text(age: pd.Timedelta | None) -> str:
    if age is None or pd.isna(age):
        return "—"
    hours = int(age.total_seconds() // 3600)
    if hours < 1:
        return "Under an hour"
    if hours < 48:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{age.days:,} days"


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'s' if count != 1 else ''}"


# ------------------------------------------------------------------ callbacks
def set_doc(doc_id: str) -> None:
    st.session_state["doc"] = doc_id


def set_page(key: str, page: int) -> None:
    st.session_state[key] = page


def show_evidence(doc_id: str, name: str, page: int) -> None:
    st.session_state[f"rv_focus_{doc_id}"] = name
    st.session_state[f"rv_page_{doc_id}"] = page
    st.session_state[f"rv_search_{doc_id}"] = ""  # the search highlight would hide the evidence


def jump_to_hit(ref: documents.FileRef, page_key: str, search_key: str) -> None:
    """Show the first page at or after the current one that contains the search term."""
    hits = matching_pages(documents.page_texts(ref), st.session_state.get(search_key) or "")
    if hits:
        current = st.session_state.get(page_key) or 1
        st.session_state[page_key] = next((p for p in hits if p >= current), hits[0])


def finish(message: str, goto: str | None, discard: str | None) -> None:
    """Close the dialog: show the message, move to ``goto`` and drop the saved draft."""
    st.session_state["rv_flash"] = message
    if goto:
        st.session_state["rv_goto"] = goto
    if discard:
        st.session_state["rv_discard"] = discard
    st.rerun()


# ------------------------------------------------------------------ helpers
def matching_pages(texts: list[str], term: str) -> list[int]:
    """1-based pages whose text contains the term, ignoring case and runs of whitespace."""
    needle = " ".join(term.lower().split())
    if len(needle) < 2:
        return []
    return [i for i, text in enumerate(texts, start=1) if needle in " ".join(text.lower().split())]


def following(ids: list[str], current: str) -> str | None:
    """The document after ``current`` in the queue, wrapping around; None when it is the only one."""
    if current not in ids:
        return ids[0] if ids else None
    i = ids.index(current)
    rest = ids[i + 1:] + ids[:i]
    return rest[0] if rest else None


def focus_view(rv: review.Review, views: list[review.FieldView]) -> review.FieldView | None:
    """The field whose evidence the viewer shows: the one the reviewer picked, else review.default_focus."""
    name = st.session_state.get(f"rv_focus_{rv.doc_id}")
    picked = next((v for v in views if v.name == name and v.has_evidence(rv.doc_id)), None)
    return picked or review.default_focus(views, rv.doc_id)


def parent_link(rels: pd.DataFrame, doc: pd.Series) -> pd.Series | None:
    link = rels[rels["side"].eq(doc["side"]) & rels["from_document_id"].eq(doc["document_id"])
                & rels["is_parent_link"]]
    return link.iloc[0] if len(link) else None


def type_chip(rv: review.Review, draft: review.Draft) -> review.Chip:
    if draft.document_type:
        return EDITED
    if rv.manual_type:
        return CLIENT_CHIPS["MANUAL"]
    confidence = rv.row.get("classification_confidence")
    reason = rv.row.get("classification_reason")
    if confidence is None:
        return review.Chip("Unscored", "gray", None, reason or "The AI gave no confidence")
    return review.Chip(f"{confidence:.0%}", review.confidence_color(confidence, rv.min_classification), None,
                       f"Classified with {confidence:.0%} confidence" + (f": {reason}" if reason else ""))


def client_chip(rv: review.Review, draft: review.Draft) -> review.Chip:
    if draft.client is not None:
        return EDITED
    match = rv.row.get("client_match")
    if match in CLIENT_CHIPS:
        chip = CLIENT_CHIPS[match]
        written = rv.row.get("client_name")
        source = data.SOURCE_LABELS.get(rv.row.get("client_name_source") or "")
        if written and source and match != "MANUAL":
            return review.Chip(chip.label, chip.color, chip.icon, f"{chip.help}. Named in the {source.lower()} as "
                                                                  f"“{written}”.")
        return chip
    return review.Chip("None", "orange", ":material/warning:", "No client was identified")


def parent_chip(rv: review.Review, draft: review.Draft, state: review.ParentState,
                link: pd.Series | None) -> review.Chip:
    if draft.parent is not None:
        return EDITED
    if state.choice != review.AUTO:
        return CLIENT_CHIPS["MANUAL"]
    if state.current:
        confidence = link["link_confidence"] if link is not None else None
        scored = confidence is not None and pd.notna(confidence)
        found = f"Found by {state.method.lower()}" if state.method else "Linked automatically"
        return review.Chip(f"{confidence:.0%}" if scored else "Linked",
                           review.confidence_color(confidence, 0.5) if scored else "green", None,
                           found + (f" with {confidence:.0%} confidence" if scored else ""))
    if review.reason_details(rv.row, "link"):
        return review.Chip("Unresolved", "orange", ":material/link_off:", "The cited parent agreement was not linked")
    if state.cited:
        return review.Chip("Not uploaded", "gray", ":material/link_off:",
                           f"Cites {state.cited[0]}, which is not uploaded. It is linked automatically once uploaded.")
    return review.Chip("None", "gray", None, "A standalone agreement: it cites no parent")


def show_chip(column, chip: review.Chip) -> None:
    column.badge(chip.label, color=chip.color, icon=chip.icon, help=chip.help)


def issue(text: str) -> None:
    st.caption(f":orange[:material/warning:] {md(text)}")


def reviewer_input() -> str:
    if "rv_reviewer" not in st.session_state:
        st.session_state["rv_reviewer"] = review.reviewer_default()
    return (st.text_input("Reviewer", key="rv_reviewer", persist_state="session", max_chars=200,
                          help="Recorded with the decision") or "").strip()


# ------------------------------------------------------------------ navigation
def resolve_navigation(docs: pd.DataFrame, options: list[str], labels: dict[str, str]) -> None:
    """Before the queue and document pickers are drawn: open the document a decision or an incoming link asks for,
    switching to a queue that holds it."""
    wanted = st.session_state.pop("rv_goto", None)
    from_url = False
    if wanted not in labels:
        param = st.query_params.get("doc")
        by_label = {label: doc_id for doc_id, label in labels.items()}
        wanted = by_label.get(param) if param and param != st.session_state.get("rv_shown") else None
        from_url = wanted is not None
    if not wanted:
        return
    name = st.query_params.get("queue") if from_url else st.session_state.get("queue")
    name = name if name in options else review.QUEUE_AWAITING
    if wanted not in set(review.queue(docs, name)["document_id"]):
        awaiting = set(review.queue(docs, review.QUEUE_AWAITING)["document_id"])
        target = review.QUEUE_AWAITING if wanted in awaiting else review.QUEUE_ALL
        st.session_state["queue"] = target
        if from_url:
            # When a page loads, the link's queue (even an unknown one) decides the queue picker, so point the link
            # at the new queue and load it again.
            linked = "queue" in st.query_params
            try:
                st.query_params["queue"] = target
            except StreamlitAPIException:  # the picker is drawn already, so the session's queue applies
                linked = False
            if linked:
                st.rerun()
    st.session_state["doc"] = wanted


def queue_bar(docs: pd.DataFrame, labels: dict[str, str]) -> tuple[str, list[str], str | None]:
    """The queue and document pickers; returns (queue, its document ids, the document to review)."""
    options = review.queue_options(docs)
    resolve_navigation(docs, options, labels)
    with st.container(border=True):
        with st.container(horizontal=True, vertical_alignment="bottom", gap="small"):
            name = st.selectbox(
                "Queue", options, key="queue", bind="query-params", width=250,
                help="Awaiting review holds every flagged document, oldest upload first; the queues below it split "
                     "them by reason, as on the dashboard.")
            ids = review.queue(docs, name)["document_id"].tolist()
            if not ids:
                st.space("small")
                return name, ids, None
            doc_id = st.selectbox(
                "Document", ids, format_func=lambda i: labels.get(i, i), key="doc", bind="query-params",
                help="Type to search by name or client")
            pos = ids.index(doc_id) if doc_id in ids else 0
            st.button("", icon=":material/chevron_left:", key="rv_prev_doc", on_click=set_doc,
                      args=(ids[pos - 1],), disabled=pos == 0, help="Previous document in the queue")
            st.button("", icon=":material/chevron_right:", key="rv_next_doc", on_click=set_doc,
                      args=(ids[min(pos + 1, len(ids) - 1)],), disabled=pos >= len(ids) - 1,
                      help="Next document in the queue")
            st.markdown(f":gray[{pos + 1:,} of {len(ids):,}]", width="content")
    return name, ids, doc_id


# ------------------------------------------------------------------ KPIs
def kpi_row(docs: pd.DataFrame, decisions: pd.DataFrame) -> None:
    awaiting = docs[docs["needs_review"]]
    queues = data.review_queue(docs).sort_values("documents", ascending=False, kind="stable")
    approved = int(docs["decision"].eq("APPROVED").sum())
    rejected = int(docs["decision"].eq("REJECTED").sum())
    mine = decisions[decisions["side"].isin(docs["side"].unique()) & decisions["document_id"].isin(docs["document_id"])]
    corrected = int(mine["changes"].map(len).sum()) if len(mine) else 0
    waiting = pd.Timestamp.now(tz="UTC") - awaiting["uploaded_at"].min() if len(awaiting) else None
    with st.container(horizontal=True, gap="small"):
        st.metric("Awaiting review", f"{len(awaiting):,}", icon=":material/pending_actions:", border=True,
                  help="Flagged by the automatic checks or left open by a reviewer, and not yet approved or rejected")
        st.metric("Largest queue", f"{int(queues['documents'].iloc[0]):,}" if len(queues) else "—",
                  queues["category"].iloc[0] if len(queues) else None, delta_color="off", delta_arrow="off",
                  icon=":material/inbox:", border=True,
                  help="The review reason with the most documents waiting. A document can have several reasons.")
        st.metric("Reviewed", f"{approved + rejected:,}", f"{approved:,} approved · {rejected:,} rejected",
                  delta_color="off", delta_arrow="off", icon=":material/task_alt:", border=True,
                  help="Documents whose latest extraction a reviewer approved or rejected")
        st.metric("Values corrected", f"{corrected:,}", icon=":material/edit_note:", border=True,
                  help="Values reviewers changed, across every recorded decision")
        st.metric("Oldest waiting", age_text(waiting), icon=":material/hourglass_top:", border=True,
                  help="Time since the oldest document awaiting review was uploaded")


# ------------------------------------------------------------------ document viewer
@st.fragment
def viewer(rv: review.Review, views: list[review.FieldView]) -> None:
    """The source file page by page with the evidence highlighted (a PDF, or the pages the pipeline made of an email
    and its attachments or of an image), or a Word file as text."""
    focus = focus_view(rv, views)  # here, not passed in: the legend's buttons rerun only this fragment
    ref = documents.FileRef.of(rv.doc)
    with st.container(border=True):
        try:
            with st.spinner("Opening the file…"):
                found = documents.available(ref) and documents.file_bytes(ref) is not None
                pages = documents.page_count(ref) if found else 0
        except Exception as error:  # noqa: BLE001 - a storage or parsing failure leaves the viewer empty
            card_header(md(ref.name), "Original file")
            st.error("The file could not be opened.", icon=":material/error:")
            with st.expander("Error details", icon=":material/bug_report:"):
                st.code(f"{type(error).__name__}: {error}", language=None, wrap_lines=True)
            return
        if not found:
            card_header(md(ref.name), "Original file")
            st.info(f"{documents.missing_note(ref)} It can't be shown.", icon=":material/draft:")
            return
        if pages:
            pdf_view(rv, ref, pages, views, focus)
        else:
            text_view(rv, ref, focus)


def download(controls, ref: documents.FileRef) -> None:
    controls.download_button(
        "Download", data=lambda: documents.file_bytes(ref) or b"", file_name=ref.name,
        mime=documents.CONTENT_TYPES.get(ref.kind, "application/octet-stream"), icon=":material/download:",
        on_click="ignore", type="tertiary", help="Download the original file")


def pdf_view(rv: review.Review, ref: documents.FileRef, pages: int, views: list[review.FieldView],
             focus: review.FieldView | None) -> None:
    doc_id = rv.doc_id
    page_key, search_key = f"rv_page_{doc_id}", f"rv_search_{doc_id}"
    if page_key not in st.session_state:
        st.session_state[page_key] = focus.page if focus is not None and focus.has_evidence(doc_id) else 1
    page = min(max(int(st.session_state[page_key] or 1), 1), pages)
    st.session_state[page_key] = page
    scanned = bool(rv.doc["ocr_used"])
    controls = card_header(md(ref.name), f"{plural(pages, 'page')}" + (" · scanned, read with OCR" if scanned else ""))
    download(controls, ref)

    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.button("", icon=":material/chevron_left:", key=f"rv_page_prev_{doc_id}", on_click=set_page,
                  args=(page_key, page - 1), disabled=page <= 1, help="Previous page")
        st.number_input("Page", min_value=1, max_value=pages, step=1, key=page_key, label_visibility="collapsed",
                        width=90)
        st.markdown(f"of {pages:,}", width="content")
        st.button("", icon=":material/chevron_right:", key=f"rv_page_next_{doc_id}", on_click=set_page,
                  args=(page_key, page + 1), disabled=page >= pages, help="Next page")
        st.space("stretch")
        term = st.text_input(
            "Search the document", key=search_key, type="search", live="400ms", placeholder="Search the document",
            icon=":material/search:", label_visibility="collapsed", on_change=jump_to_hit,
            args=(ref, page_key, search_key), width=250)
    term = (term or "").strip()
    hits = matching_pages(documents.page_texts(ref), term) if term else []
    if term:
        with st.container(horizontal=True, vertical_alignment="center", gap="xsmall"):
            if hits:
                st.caption(f"Found on {plural(len(hits), 'page')}:", width="content")
                for hit in hits[:MAX_HITS]:
                    st.button(str(hit), key=f"rv_hit_{doc_id}_{hit}", type="primary" if hit == page else "tertiary",
                              on_click=set_page, args=(page_key, hit))
                if len(hits) > MAX_HITS:
                    st.caption(f"and {len(hits) - MAX_HITS} more", width="content")
            else:
                st.caption("Not found. " + ("The file is scanned, so its pages have no text to search."
                                            if scanned else "Try a shorter phrase."))

    # Every value read from a page is highlighted on it and numbered, unless a search highlights its matches instead.
    evidence = [v for v in views if v.applicable and v.has_evidence(doc_id)]
    counts = Counter(int(v.page or 0) for v in evidence)
    searching = page in hits
    on_page = [] if searching else [v for v in evidence if v.page == page]
    evidence_here = focus is not None and focus.has_evidence(doc_id) and focus.page == page
    quote = term if searching else focus.quote if evidence_here and focus is not None else None
    with st.container(horizontal=True, gap="small"):
        if pages > 1:
            thumbnails(ref, doc_id, page_key, page, pages, counts)
        with st.container(height=VIEW_HEIGHT, border=False):
            with st.spinner("Drawing the page…"):
                image = documents.render_page(ref, page, quote, documents.PAGE_SCALE,
                                              tuple(str(v.quote) for v in on_page))
            if image is None:
                st.warning("This page could not be drawn.", icon=":material/broken_image:")
            else:
                st.image(image.png, width="stretch", alt=f"Page {page} of {ref.name}")

    if on_page and image is not None:
        evidence_legend(doc_id, page, on_page, focus, image, scanned)
    elif not searching and counts:
        listed = [str(p) for p in sorted(counts)]
        where = listed[0] if len(listed) == 1 else f"{', '.join(listed[:-1])} and {listed[-1]}"
        st.caption(f":material/format_quote: No values were read from this page. They were read from "
                   f"{'page' if len(listed) == 1 else 'pages'} {where}.")
    if focus is None or not focus.has_evidence(doc_id):
        st.caption(":material/touch_app: Select a page link beside a field to see the quote it was read from.")
        return
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.markdown(f":material/format_quote: **{md(focus.label)}** · evidence on page {focus.page}", width="content")
        if focus.page != page:
            st.button(f"Go to page {focus.page}", key=f"rv_page_evidence_{doc_id}", type="tertiary",
                      icon=":material/arrow_forward:", on_click=set_page, args=(page_key, focus.page))
        elif quote == focus.quote and image is not None:
            st.badge("Highlighted" if image.highlighted else "Not located on the page",
                     color="green" if image.highlighted else "orange",
                     help=None if image.highlighted else "The page is scanned, so the quote can't be located on it"
                     if scanned else "The quote doesn't match the page's text exactly: read the page to check it")
    st.caption(f"“{md(focus.quote.strip())}”" if focus.quote else "")


def evidence_legend(doc_id: str, page: int, on_page: list[review.FieldView], focus: review.FieldView | None,
                    image: documents.PageImage, scanned: bool) -> None:
    """The values read from the page, numbered as their highlights are; selecting one highlights it more strongly."""
    with st.container(horizontal=True, vertical_alignment="center", gap="xsmall"):
        st.caption(f"Read from this page · {len(on_page)}", width="content",
                   help="Each highlight on the page is where a value was read from; its number matches the list. "
                        "Select a value to underline its passage and show its quote below.")
        for number, view in enumerate(on_page, start=1):
            located = number in image.marked
            missing = ("The page is scanned, so the quote can't be located on it" if scanned else
                       "The quote doesn't match the page's text exactly: read the page to check it")
            st.button(f"{number} · {md(view.label)}", key=f"rv_mark_{doc_id}_{view.name}",
                      type="primary" if focus is not None and view.name == focus.name else "tertiary",
                      icon=None if located else ":material/location_off:", on_click=show_evidence,
                      args=(doc_id, view.name, page),
                      help=f"Show the quote for {view.label}" if located else missing)


def thumbnails(ref: documents.FileRef, doc_id: str, page_key: str, page: int, pages: int,
               counts: Counter[int]) -> None:
    """A strip of nearby pages; a quote mark on a page's button shows that values were read from it."""
    start = max(1, min(page - THUMB_PAGES // 2, pages - THUMB_PAGES + 1))
    with st.container(width=92, height=VIEW_HEIGHT, gap="xsmall", border=False):
        for number in range(start, min(pages, start + THUMB_PAGES - 1) + 1):
            thumb = documents.render_page(ref, number, None, documents.THUMB_SCALE)
            if thumb is not None:
                st.image(thumb.png, width="stretch", alt=f"Page {number}")
            values = counts.get(number, 0)
            with st.container(horizontal=True, horizontal_alignment="center"):
                st.button(str(number), key=f"rv_thumb_{doc_id}_{number}", on_click=set_page, args=(page_key, number),
                          type="primary" if number == page else "tertiary",
                          icon=":material/format_quote:" if values else None,
                          help=f"Show page {number}" + (f" · {plural(values, 'value')} read from it" if values else ""))


def text_view(rv: review.Review, ref: documents.FileRef, focus: review.FieldView | None) -> None:
    controls = card_header(md(ref.name), "Shown as text: the file has no fixed pages")
    download(controls, ref)
    texts = documents.page_texts(ref)
    if not any(text.strip() for text in texts):
        st.info("The file has no text to show.", icon=":material/draft:")
        return
    quote = focus.quote if focus is not None and focus.has_evidence(rv.doc_id) else None
    with st.container(height=VIEW_HEIGHT + 60, border=False):
        st.markdown(highlight_text("\n\n".join(texts), quote))
    if quote and focus is not None:
        st.caption(f":material/format_quote: **{md(focus.label)}**: “{md(quote.strip())}”")


# ------------------------------------------------------------------ schema
def row(label: str, *, help: str | None = None, required: bool = False):
    """A schema row: the label, then columns for the value, its chip and its evidence link."""
    columns = st.columns(ROW, vertical_alignment="center", gap="xsmall")
    columns[0].markdown(md(label) + (" :red[\\*]" if required else ""), help=help)
    return columns[1], columns[2], columns[3]


def link_rows(rv: review.Review, draft: review.Draft, state: review.ParentState, clients: dict[str, str],
              parents: dict[str, str], link: pd.Series | None, only: set[str] | None = None) -> None:
    """The document type, client and parent rows; ``only`` keeps some of them ('type', 'client', 'parent')."""
    if only is None or "type" in only:
        value, chip, _ = row("Document type", help="What kind of agreement this is. It decides which fields apply.")
        with value:
            review.type_input(rv)
        show_chip(chip, type_chip(rv, draft))
        for detail in review.reason_details(rv.row, "classification"):
            issue(detail)

    if only is None or "client" in only:
        value, chip, _ = row("Client", help="The client the contract is with. Automatic takes it from the client "
                                            "name as written on page 1 or in the introduction, or from the contract "
                                            "family.")
        with value:
            review.client_input(rv, clients)
        show_chip(chip, client_chip(rv, draft))
        for detail in review.reason_details(rv.row, "client"):
            issue(detail)

    if only is None or "parent" in only:
        value, chip, _ = row("Parent agreement", help="The agreement this document belongs under. Automatic picks it "
                                                      "from the agreements the document cites.")
        with value:
            choice = review.parent_input(rv, parents, state)
        show_chip(chip, parent_chip(rv, draft, state, link))
        if choice not in (review.AUTO, review.NONE):
            value, _, _ = row("Relationship", help="How this document relates to its parent agreement")
            with value:
                review.relationship_input(rv, state)
        for detail in review.reason_details(rv.row, "link"):
            issue(detail)


def flagged_links(rv: review.Review) -> set[str]:
    """The link_rows the pipeline flagged: 'type' for a classification reason, 'client' and 'parent' for client and
    link reasons."""
    rows = {"classification": "type", "client": "client", "link": "parent"}
    return {name for prefix, name in rows.items() if review.reason_details(rv.row, prefix)}


def field_row(rv: review.Review, view: review.FieldView, names: dict[str, str], draft: review.Draft) -> None:
    value, chip, evidence = row(view.label, help=view.spec.description or None, required=view.required)
    with value:
        review.field_input(rv, view)
    show_chip(chip, EDITED if view.name in draft.fields else review.chip(view, names, rv.min_confidence))
    if view.has_evidence(rv.doc_id) and view.page:
        evidence.button(f"p.{view.page}", key=rv.key(f"evidence_{view.name}"), type="tertiary",
                        on_click=show_evidence, args=(rv.doc_id, view.name, int(view.page)),
                        help=f"Show the quote on page {view.page}")
    for detail in view.issues:
        issue(detail)
    if view.name in draft.errors:
        st.caption(f":red[:material/error: {md(draft.errors[view.name])}]")


def schema_card(rv: review.Review, views: list[review.FieldView], draft: review.Draft, state: review.ParentState,
                names: dict[str, str], clients: dict[str, str], parents: dict[str, str],
                link: pd.Series | None) -> None:
    # Needs attention: the fields and link rows a review reason is about, required fields left empty and inputs that
    # can't be saved; not fields that are only edited.
    attention = [v for v in views if v.attention or v.name in draft.errors]
    flagged = flagged_links(rv)
    counts = {FILTER_ATTENTION: f"{FILTER_ATTENTION} · {len(attention) + len(flagged)}"}
    with st.container(border=True):
        controls = card_header(
            f"{data.SIDES[rv.side]} schema · {plural(len(views), 'field')}", review.scope_text(rv),
            help="Each value with the AI's confidence and the page it was read from. Edit a value to correct it; "
                 "nothing is saved until you approve or save. Needs attention lists only what a review reason is "
                 "about and required fields that are empty.")
        with controls:
            show = st.segmented_control(
                "Show", [FILTER_ALL, FILTER_ATTENTION, FILTER_EDITED], default=FILTER_ALL, required=True,
                format_func=lambda option: counts.get(option, option), key="rv_filter", persist_state="session",
                label_visibility="collapsed") or FILTER_ALL
        if show == FILTER_ATTENTION:
            shown = attention
        elif show == FILTER_EDITED:
            shown = [v for v in views if v.name in draft.fields or v.name in draft.errors]
        else:
            shown = views
        with st.container(height=SCHEMA_HEIGHT, border=False):
            if show != FILTER_ATTENTION:
                with st.expander("Classification and links", expanded=True, icon=":material/account_tree:"):
                    link_rows(rv, draft, state, clients, parents, link)
            elif flagged:
                with st.expander(f"Classification and links · {len(flagged)}", expanded=True,
                                 icon=":material/account_tree:"):
                    link_rows(rv, draft, state, clients, parents, link, only=flagged)
            for section, items in review.sections(shown):
                with st.expander(f"{section} · {len(items)}", expanded=True, icon=review.SECTION_ICONS[section]):
                    for view in items:
                        field_row(rv, view, names, draft)
            if show == FILTER_ATTENTION and rv.failed:
                st.caption("Processing failed, so nothing was extracted to check. Extract the file again or reject "
                           "it.")
            elif show == FILTER_ATTENTION and not (shown or flagged):
                st.caption("Nothing needs attention: no field was flagged and every required field has a value.")
            elif show == FILTER_EDITED and not shown:
                st.caption("No values edited yet.")
            missing = review.unextracted(rv)
            if missing and show == FILTER_ALL:
                with st.expander(f"Not extracted in this run · {len(missing)}", icon=":material/visibility_off:"):
                    st.caption("This document was processed with fewer fields, so these weren't extracted. To get "
                               "them, ask your support team to process it again with all fields.")
                    st.markdown(" · ".join(md(review.sentence_case(f.label)) for f in missing))
            st.caption(":material/info: Your corrections are saved when you approve or save, and they're kept if the "
                       "file is processed again.")


# ------------------------------------------------------------------ why it needs review, and history
def why_card(rv: review.Review, items: list[reasons.Concern], tz: str) -> None:
    """Why the document needs review: a summary sentence, then a step per reason with the facts and evidence behind
    it and what to do about it."""
    doc = rv.doc
    decided = doc["decision"] in ("APPROVED", "REJECTED")
    with st.container(border=True):
        controls = card_header(
            "Review reasons" if not items else "Why it was flagged" if decided else "Why it needs review",
            "What the automatic checks and reviewers flagged, the evidence behind it and what to do about it",
            help="Page links show the evidence in the document viewer. The schema's Needs attention view lists the "
                 "fields these reasons are about.")
        if not items:
            st.caption(":material/check_circle: Nothing was flagged on this document.")
            return
        controls.badge(plural(len(items), "reason"), color="gray" if decided else "orange", icon=":material/flag:")
        if decided:
            st.caption(f":material/task_alt: {data.DECISION_LABELS[doc['decision']]} by "
                       f"{md(doc['reviewer'] or 'a reviewer')} on {components.local_time(doc['decided_at'], tz)}, so "
                       "these reasons are closed until the file is extracted again.")
        lead = "It was flagged because" if decided else "It needs review because"
        st.markdown(f"**{lead}** {reasons.summary(items)}.")
        paged = documents.FileRef.of(doc).kind not in ("doc", "docx")  # Word files are shown as text, without pages
        for i, item in enumerate(items):
            category = item.category
            with st.expander(f":{category.color}-badge[{category.label}] {item.headline}", expanded=not decided,
                             icon=category.icon, type="step", key=rv.key(f"why_{i}")):
                for j, finding in enumerate(item.findings):
                    finding_row(rv, finding, paged, rv.key(f"why_{i}_{j}"))
                if item.note:
                    st.caption(item.note)
                if item.error:
                    with st.popover("Technical details", type="tertiary", icon=":material/code:",
                                    help="The error as the system recorded it, for your support team"):
                        st.code(item.error, language=None, wrap_lines=True, width=640)
                st.markdown(f":material/arrow_forward: **What to do:** {item.action}")


def finding_row(rv: review.Review, finding: reasons.Finding, paged: bool, key: str) -> None:
    """A fact behind a review reason, with the quote it rests on and a link to its page."""
    # A field's link highlights its quote, also in a Word file; a page alone can only be shown in a paged file.
    page = finding.page if finding.page and (finding.field or paged) else None
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        with st.container(gap=None):
            st.markdown(finding.text, help=finding.help)
            if finding.quote:
                st.caption(f"“{md(finding.quote)}”")
        if page and finding.field:
            st.button(f"p.{page}", key=key, type="tertiary", on_click=show_evidence,
                      args=(rv.doc_id, finding.field, page), help=f"Show the quote on page {page}")
        elif page:
            st.button(f"p.{page}", key=key, type="tertiary", on_click=set_page, args=(f"rv_page_{rv.doc_id}", page),
                      help=f"Show page {page}")


def history_card(decisions: pd.DataFrame, doc: pd.Series, tz: str) -> None:
    rows = review.history(decisions, doc)
    with st.container(border=True):
        controls = card_header("Decision history", "Every decision recorded for this document, newest first")
        if rows.empty:
            st.caption("No decisions yet.")
            return
        controls.badge(plural(len(rows), "decision"), color="gray")
        table = pd.DataFrame({
            "decided": rows["decided_at"].dt.tz_convert(tz),
            "decision": rows["decision_label"].map(lambda d: [d]),
            "reviewer": rows["reviewer"],
            "changes": rows["changes"].map(lambda changes: [data.humanize_field(c["field_name"]) for c in changes]),
            "comment": rows["comment"],
        })
        st.dataframe(
            table,
            column_config={
                "decided": st.column_config.DatetimeColumn("Decided", format="D MMM YYYY, HH:mm", width=140),
                "decision": st.column_config.MultiselectColumn(
                    "Decision", options=list(DECISION_COLORS), width=150,
                    color=[charts.NAMED_COLORS[c] for c in DECISION_COLORS.values()]),
                "reviewer": st.column_config.TextColumn("Reviewer", width=140),
                "changes": st.column_config.ListColumn("Changed", width="medium"),
                "comment": st.column_config.TextColumn("Comment", width="large"),
            },
            hide_index=True,
            placeholder="—",
            alt="Review decisions recorded for this document",
        )


def last_run_panel(doc_id: str) -> None:
    """The outcome of a re-extraction run from this page, until the reviewer moves to another document."""
    last = st.session_state.get("rv_last_run")
    if not last:
        return
    if last["doc"] != doc_id:
        del st.session_state["rv_last_run"]
        return
    if last["ok"]:
        st.success("The file was processed again. The values below are the new results.", icon=":material/check:")
    else:
        st.error("Processing the file again failed. Nothing was changed; the technical log below has the details "
                 "for your support team.", icon=":material/error:")
    with st.expander("Technical log", icon=":material/terminal:", expanded=False):
        st.code("\n".join(last["lines"]) or "(no output)", language=None, wrap_lines=True)
        if last.get("log"):
            st.caption(f"Full log: `{last['log']}`")


# ------------------------------------------------------------------ decisions
def save(ctx: Context, decision: str, comment: str, reviewer: str) -> None:
    rv, draft = ctx.rv, ctx.draft
    try:
        with st.spinner("Saving…", show_time=True):
            review.record(rv, decision, reviewer=reviewer, comment=comment, draft=draft, state=ctx.state)
    except review.ReviewError as error:
        st.error(str(error), icon=":material/error:")
        return
    except Exception as error:  # noqa: BLE001 - shown in the dialog so the reviewer can retry
        st.error("The decision could not be saved. Nothing was recorded.", icon=":material/cloud_off:")
        with st.expander("Error details", icon=":material/bug_report:"):
            st.code(f"{type(error).__name__}: {error}", language=None, wrap_lines=True)
        return
    name = md(rv.doc["display_name"])
    saved = decision in review.APPLYING and draft.changed
    message = {
        "APPROVED": f"Approved {name}" + (f" with {plural(draft.count, 'correction')}" if saved else ""),
        "CORRECTED": f"Saved {plural(draft.count, 'correction')} to {name}",
        "REJECTED": f"Rejected {name}",
        "REOPENED": f"Reopened {name}",
    }[decision]
    finish(message, ctx.next_doc if decision in ("APPROVED", "REJECTED") else rv.doc_id, rv.doc_id)


def decision_form(ctx: Context, decision: str) -> None:
    rv, draft = ctx.rv, ctx.draft
    doc = rv.doc
    st.markdown(f"**{md(doc['display_name'])}**  \n:gray[{md(doc['file_label'])} · {md(doc['client_label'])}]")
    if decision in review.APPLYING and draft.changed:
        st.markdown(f"**{plural(draft.count, 'change')} to save**")
        st.dataframe(review.change_table(rv, draft, ctx.state, ctx.names, ctx.clients), hide_index=True,
                     width="stretch")
        st.caption("Saved as reviewer values, which are kept if the file is processed again. The other agreements in "
                   "its contract family are updated too, so inherited values and links follow the correction.")
    elif decision == "APPROVED":
        st.caption("Confirms the extracted metadata as it is and takes the document out of the review queue.")
    elif decision == "REJECTED":
        st.caption("Marks the extraction as wrong and takes the document out of the review queue. Nothing in the "
                   "document's metadata changes.")
        if draft.changed:
            st.warning(f"Your {plural(draft.count, 'unsaved change')} will be discarded.", icon=":material/warning:")
    elif decision == "REOPENED":
        st.caption("Puts the document back in the review queue.")
    placeholder = "Why is it rejected? (required)" if decision == "REJECTED" else "Optional note for the audit trail"
    comment = st.text_area("Comment", key=f"rv_comment_{decision}", placeholder=placeholder, max_chars=1000,
                           height=90)
    reviewer = reviewer_input()
    label, icon = CONFIRM[decision]
    if st.button(label, type="primary", icon=icon, width="stretch", key=f"rv_confirm_{decision}"):
        if decision == "REJECTED" and not (comment or "").strip():
            st.error("Say why the document is rejected.", icon=":material/edit_note:")
            return
        save(ctx, decision, comment or "", reviewer)


@st.dialog("Approve the document", width="medium", icon=":material/check_circle:")
def approve_dialog(ctx: Context) -> None:
    decision_form(ctx, "APPROVED")


@st.dialog("Save corrections", width="medium", icon=":material/save:")
def save_dialog(ctx: Context) -> None:
    decision_form(ctx, "CORRECTED")


@st.dialog("Reject the document", width="medium", icon=":material/cancel:")
def reject_dialog(ctx: Context) -> None:
    decision_form(ctx, "REJECTED")


@st.dialog("Reopen the review", width="medium", icon=":material/undo:")
def reopen_dialog(ctx: Context) -> None:
    decision_form(ctx, "REOPENED")


@st.dialog("Process the file again", width="large", icon=":material/refresh:", on_dismiss="rerun")
def rerun_dialog(ctx: Context) -> None:
    rv = ctx.rv
    plan = review.rerun_plan(rv)
    st.markdown(f"**{md(rv.doc['display_name'])}**  \n:gray[{md(rv.doc['file_label'])}]")
    st.markdown("The file is read again the same way as before, and its links to related agreements are checked "
                "again. Values a reviewer set are kept.")
    if plan.problem:
        st.warning("The file can't be processed from here right now. Your request is recorded, so your support team "
                   "can process it.", icon=":material/warning:")
    with st.expander("Technical details", icon=":material/terminal:"):
        if plan.problem:
            st.caption(md(plan.problem))
        st.code(plan.command, language="bash", wrap_lines=True)
    run_now = st.toggle("Run it now", value=plan.problem is None, disabled=plan.problem is not None,
                        help="Takes a minute or two.")
    comment = st.text_area("Comment", key="rv_comment_rerun", placeholder="What did the extraction get wrong?",
                           max_chars=1000, height=90)
    reviewer = reviewer_input()
    if not st.button("Run now" if run_now else "Record the request", type="primary", width="stretch",
                     icon=":material/play_arrow:" if run_now else ":material/flag:", key="rv_confirm_rerun"):
        return
    try:
        with st.spinner("Recording the request…"):
            review.record(rv, "REEXTRACT_REQUESTED", reviewer=reviewer, comment=comment)
    except Exception as error:  # noqa: BLE001 - shown in the dialog so the reviewer can retry
        st.error("The request could not be recorded.", icon=":material/cloud_off:")
        with st.expander("Error details", icon=":material/bug_report:"):
            st.code(f"{type(error).__name__}: {error}", language=None, wrap_lines=True)
        return
    name = md(rv.doc["display_name"])
    if not run_now:
        finish(f"Re-extraction requested for {name}", rv.doc_id, rv.doc_id)
    lines: list[str] = []
    with st.status("Processing the file again…", expanded=False) as status:
        output = st.empty()

        def follow(line: str) -> None:
            lines.append(line)
            output.code("\n".join(lines[-25:]), language=None, wrap_lines=True)

        log = None
        try:
            code, log = review.run_rerun(plan, follow)
        except Exception as error:  # noqa: BLE001 - reported with the log
            code = None
            lines.append(f"{type(error).__name__}: {error}")
        ok = code == 0
        status.update(label="Processed again" if ok else "Processing failed", state="complete" if ok else "error")
    st.session_state["rv_last_run"] = {"doc": rv.doc_id, "ok": ok, "lines": lines[-300:],
                                       "log": str(log) if log else None}
    finish(f"Processed {name} again" if ok else f"Processing {name} again failed", rv.doc_id, rv.doc_id)


def header_actions(actions, ctx: Context) -> None:
    """The document's status and the review actions, in the page header."""
    rv, draft = ctx.rv, ctx.draft
    doc = rv.doc
    status = str(doc["status"])
    decided = doc["decision"] in ("APPROVED", "REJECTED")
    opened = None
    with actions:
        st.badge(status, icon=STATUS_ICONS.get(status), color=charts.STATUS_COLORS.get(status, "gray"),
                 help="The document's review status")
        if doc["decision"] in data.PENDING_DECISIONS:
            st.badge(data.DECISION_LABELS[doc["decision"]], icon=":material/rate_review:", color="blue",
                     help=f"By {doc['reviewer'] or 'a reviewer'}: the review stays open until someone approves or "
                          "rejects the document")
        if draft.changed:
            st.badge(plural(draft.count, "unsaved change"), icon=":material/edit:", color="blue")
            st.button("Discard", icon=":material/undo:", type="tertiary", on_click=review.discard, args=(rv.doc_id,),
                      key="rv_discard_button", help="Drop your changes to this document")
            if st.button("Save", icon=":material/save:", disabled=bool(draft.errors), key="rv_save",
                         help="Save your corrections and keep the document in the review queue, for someone to "
                              "approve"):
                opened = save_dialog
        if decided:
            if st.button("Reopen", icon=":material/undo:", key="rv_reopen",
                         help="Put the document back in the review queue"):
                opened = reopen_dialog
        else:
            if st.button("Approve", type="primary", icon=":material/check:", key="rv_approve",
                         disabled=rv.failed or bool(draft.errors),
                         help="Processing failed, so there is nothing to approve: extract the file again or reject "
                              "it" if rv.failed else "Confirm the metadata, with your corrections, and finish the "
                                                     "review"):
                opened = approve_dialog
            if st.button("Reject", icon=":material/close:", key="rv_reject",
                         help="The extraction is wrong and can't be corrected here"):
                opened = reject_dialog
        if st.button("Request re-extraction", icon=":material/refresh:", key="rv_rerun",
                     help="Process this file again"):
            opened = rerun_dialog
    if opened is not None:
        opened(ctx)


# ------------------------------------------------------------------ page
def review_document(dataset: data.Dataset, docs: pd.DataFrame, actions, tz: str) -> None:
    labels = dict(zip(docs["document_id"], docs["doc_option"]))
    name, ids, doc_id = queue_bar(docs, labels)
    if doc_id is None:
        st.session_state["rv_shown"] = None
        if name in (review.QUEUE_AWAITING, *data.CATEGORY_ORDER):
            st.success("Nothing is waiting in this queue.", icon=":material/check_circle:")
        else:
            st.info("No documents in this queue yet.", icon=":material/inbox:")
        return
    st.session_state["rv_shown"] = labels[doc_id]
    doc = docs[docs["document_id"].eq(doc_id)].iloc[0]
    with st.spinner("Loading the document…"):
        rv = review.open_review(doc)
    if rv is None:
        st.warning("This document is no longer available. Select **Refresh data** in the sidebar.",
                   icon=":material/sync_problem:")
        return
    last_run_panel(doc_id)

    names = dict(zip(dataset.docs["document_id"], dataset.docs["display_name"]))
    state = review.parent_state(dataset.rels, rv.doc)
    views = review.field_views(rv, review.draft_type(rv))
    draft = review.read_draft(rv, views, state)
    clients = review.client_choices(dataset.clients, str(rv.doc["client_label"]))
    parents = review.parent_choices(review.parent_candidates(dataset.docs, rv.doc), state, names)
    why_card(rv, reasons.concerns(rv, views, state, dataset, names, tz), tz)

    viewer_col, schema_col = st.columns(COLUMNS, gap="small")
    with viewer_col:
        viewer(rv, views)
    with schema_col:
        schema_card(rv, views, draft, state, names, clients, parents, parent_link(dataset.rels, rv.doc))
    history_card(dataset.decisions, rv.doc, tz)

    leaves = name not in (review.QUEUE_ALL, review.QUEUE_DECIDED)
    header_actions(actions, Context(rv, draft, state, names, clients,
                                    following(ids, doc_id) if leaves else doc_id))


tz = components.display_tz()
actions = components.page_header(
    "Human review",
    ":material/fact_check:",
    "Check extracted metadata against the source document, correct it, then approve or reject it",
)
dataset = components.load()
docs = components.side_docs(dataset)
if discarded := st.session_state.pop("rv_discard", None):
    review.discard(discarded)
if flash := st.session_state.pop("rv_flash", None):
    st.toast(flash, icon=":material/check_circle:")

if docs.empty:
    st.info("No documents have been processed for this contract side yet.", icon=":material/inbox:")
else:
    kpi_row(docs, dataset.decisions)
    review_document(dataset, docs, actions, tz)
