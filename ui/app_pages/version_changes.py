"""Version changes: what changed between two versions of the same document, such as a draft and its signed copy. The
summary says what changed in plain words; the tabs show the Job Aid fields side by side, the wording that was added
or removed, and the two versions' pages next to each other with the changed wording highlighted."""
from __future__ import annotations

import pandas as pd
import streamlit as st

from core import components, data, documents, review, versions
from core.components import card_header, date_text, facts, md
from core.versions import listing, plural

DOCUMENT_KEY = "vc_document"
SYNCED_KEY = "vc_synced"  # the page's query parameter as the page last wrote it
TAB_KEY = "vc_tab"
TAB_FIELDS, TAB_WORDING, TAB_PAGES = "Field changes", "Wording changes", "Pages side by side"
TABS = [TAB_FIELDS, TAB_WORDING, TAB_PAGES]
PAGE_KEYS = ("vc_page_before", "vc_page_after")
FOCUS_KEY = "vc_focus"  # the change chosen on the wording tab: (quote before, quote after, page before, page after)
SAME_KEY = "vc_same"
WHERE_KEY = "vc_where"
MAX_HUNKS = 50
ALL_PAGES = 0
EXECUTION_COLORS: dict[str, data.BadgeColor] = {"FULLY_EXECUTED": "green", "PARTIALLY_SIGNED": "orange",
                                                "UNSIGNED": "gray"}
LEGEND = ":red-background[~~Removed~~] :green-background[**Added**]"
WORD_KINDS = ("doc", "docx")  # files with no fixed pages


# ------------------------------------------------------------------ callbacks
def swap(keys: tuple[str, str]) -> None:
    first, second = keys
    st.session_state[first], st.session_state[second] = st.session_state[second], st.session_state[first]


def show_pages(hunk: versions.Hunk) -> None:
    """Open the pages of a change on the pages tab, with its wording highlighted."""
    st.session_state[PAGE_KEYS[0]] = hunk.page_before or 1
    st.session_state[PAGE_KEYS[1]] = hunk.page_after or 1
    st.session_state[FOCUS_KEY] = (hunk.find_before[0] if hunk.find_before else None,
                                   hunk.find_after[0] if hunk.find_after else None, hunk.page_before, hunk.page_after)
    st.session_state[TAB_KEY] = TAB_PAGES


# ------------------------------------------------------------------ choosing the versions
def choose_document(docs: pd.DataFrame, groups: dict[str, list[str]]) -> str:
    """The document whose versions are compared, as its latest copy's id. A link can name any of its versions
    (``components.open_versions``): an earlier copy is compared with the latest."""
    option_of = dict(zip(docs["document_id"], docs["doc_option"]))
    by_option = {option: doc for doc, option in option_of.items()}
    member_of = {doc: top for top, members in groups.items() for doc in members}
    tops = sorted(groups, key=lambda top: option_of[top].casefold())
    asked = st.query_params.get(components.VERSIONS_PARAM)
    if asked and (asked != st.session_state.get(SYNCED_KEY) or DOCUMENT_KEY not in st.session_state):
        doc = by_option.get(asked)
        if doc in member_of:
            top = member_of[doc]
            st.session_state[DOCUMENT_KEY] = top
            if doc != top:
                st.session_state[f"vc_from_{top}"], st.session_state[f"vc_to_{top}"] = doc, top
    if st.session_state.get(DOCUMENT_KEY) not in groups:
        st.session_state[DOCUMENT_KEY] = tops[0]
    top = st.selectbox(
        "Document", tops, key=DOCUMENT_KEY, width=640,
        format_func=lambda top: f"{option_of[top]} · {len(groups[top])} versions",
        help="Documents with more than one version, named after their latest version. Type to search by name or "
             "client.")
    st.query_params[components.VERSIONS_PARAM] = st.session_state[SYNCED_KEY] = option_of[top]
    return top


def choose_versions(top: str, members: list[str], by_id: pd.DataFrame) -> tuple[str, str]:
    keys = (f"vc_from_{top}", f"vc_to_{top}")
    for key, default in zip(keys, (members[0], members[-1])):
        if st.session_state.get(key) not in members:
            st.session_state[key] = default
    number = {doc: i for i, doc in enumerate(members, start=1)}

    def label(doc: str) -> str:
        return versions.version_label(by_id.loc[doc], number[doc], doc == top)

    with st.container(horizontal=True, vertical_alignment="bottom", gap="small"):
        before = st.selectbox("From version", members, key=keys[0], format_func=label,
                              help="The version to start from, usually the first draft")
        st.button("Swap", icon=":material/swap_horiz:", key="vc_swap", on_click=swap, args=(keys,),
                  help="Compare the versions the other way round")
        after = st.selectbox("To version", members, key=keys[1], format_func=label,
                             help="The version to compare it with, usually the latest")
    return before, after


# ------------------------------------------------------------------ cards
def version_card(doc: pd.Series, name: str, latest: bool, tz: str) -> None:
    ref = documents.FileRef.of(doc)
    with st.container(border=True):
        controls = card_header(name, md(ref.name))
        if controls.button("Review", key=f"vc_review_{doc['document_id']}", icon=":material/rate_review:",
                           help=f"Check the metadata of {name.lower()} in Human review"):
            components.open_review(doc)
        with st.container(horizontal=True, gap="xsmall"):
            st.badge(doc["execution_label"], icon=":material/draw:",
                     color=EXECUTION_COLORS.get(doc["execution_status"], "gray"))
            if latest:
                st.badge("Latest version", icon=":material/new_releases:", color="blue")
            else:
                st.badge("Superseded", icon=":material/history:", color="gray")
            if doc["ocr_used"]:
                st.badge("Scanned", icon=":material/document_scanner:", color="gray")
        pages = pd.to_numeric(doc["page_count"], errors="coerce")
        confidence = pd.to_numeric(doc["extraction_confidence"], errors="coerce")
        facts({
            "Uploaded": components.local_time(doc["uploaded_at"], tz),
            "Effective": date_text(doc["agreement_effective_date"]) or "Not stated",
            "Fully executed": date_text(doc["fully_executed_date"]),
            "Pages": f"{int(pages):,}" if pd.notna(pages) else None,
            "Confidence": f"{confidence:.0%}" if pd.notna(confidence) else None,
        })


def wording_note(refs: tuple[documents.FileRef, documents.FileRef], names: tuple[str, str],
                 diff: versions.TextDiff | None) -> str | None:
    """Why the wording can't be compared, or None when it can."""
    if diff is None:
        return "The wording can't be compared because the files couldn't be read from storage right now."
    if diff.readable:
        return None
    words = (diff.words_before, diff.words_after)
    missing = [name for ref, name in zip(refs, names) if not documents.available(ref)]
    if missing:
        return f"The wording can't be compared because the file of {listing(missing)} isn't available."
    scanned = [name for name, count in zip(names, words) if count < versions.MIN_WORDS]
    verb = "is a scanned copy" if len(scanned) == 1 else "are scanned copies"
    return (f"The wording can't be compared because {listing(scanned)} {verb}. Compare the pages on the "
            f"**{TAB_PAGES}** tab.")


# ------------------------------------------------------------------ tabs
def value_cells(change: versions.FieldChange) -> tuple[str, str]:
    """The two values as Markdown table cells, with what changed highlighted."""
    def cell(text: str | None) -> str:
        if text is None:
            return ":gray[Not read]"
        return md(text) if text else ":gray[Not stated]"

    before, after = cell(change.before), cell(change.after)
    if change.change == versions.ADDED and change.after:
        after = f":green-background[**{md(change.after)}**]"
    elif change.change == versions.REMOVED and change.before:
        before = f":red-background[~~{md(change.before)}~~]"
    elif change.change == versions.CHANGED and change.before and change.after and not (
            change.removed_items or change.added_items):
        before, after = versions.inline_diff(change.before, change.after)
    return before, after


def fields_tab(details: list[versions.FieldChange], fields: list[versions.FieldChange], names: tuple[str, str],
               failed: list[str]) -> None:
    rows = details + fields
    differing = [c for c in rows if c.change in versions.DIFFERENT]
    with st.container(horizontal=True, vertical_alignment="center"):
        st.caption(f"{plural(len(differing), 'difference')} in {plural(len(rows), 'field')}. {LEGEND}. Values are "
                   "compared ignoring capital letters, spacing and closing punctuation.")
        show_same = st.toggle("Show unchanged fields", key=SAME_KEY, persist_state="session")
    if failed:
        st.warning(f"The Job Aid fields of {listing(failed)} can't be compared because it has no metadata yet: "
                   "it wasn't processed successfully.", icon=":material/warning:")
    shown = [c for c in rows if show_same or c.change != versions.SAME]
    if not shown:
        st.success("Every field has the same value in both versions.", icon=":material/check_circle:")
        return
    order = [versions.DETAILS_SECTION, *review.SECTIONS, review.OTHER_SECTION]
    for section in order:
        changes = [c for c in shown if c.section == section]
        if not changes:
            continue
        st.markdown(f"**{section}**")
        cells = [value_cells(c) for c in changes]
        table = pd.DataFrame({
            "Field": [md(c.label) for c in changes],
            names[0]: [before for before, _ in cells],
            names[1]: [after for _, after in cells],
            "Change": [versions.CHANGE_BADGES[c.change] for c in changes],
        })
        st.table(table, hide_index=True, border="horizontal",
                 alt=f"{section}: each field's value in {names[0]} and {names[1]}, and whether it changed")
    for change in (c for c in shown if c.removed_items or c.added_items):
        st.markdown(f"**{md(change.label)}: items that changed**")
        st.markdown("\n".join([f"- :red-badge[Removed] {md(item)}" for item in change.removed_items]
                              + [f"- :green-badge[Added] {md(item)}" for item in change.added_items]))


def wording_tab(diff: versions.TextDiff | None, note: str | None, names: tuple[str, str],
                refs: tuple[documents.FileRef, documents.FileRef]) -> None:
    if diff is None or not diff.readable:
        st.info(note or "The wording can't be compared.", icon=":material/document_scanner:")
        return
    if not diff.hunks:
        st.success("The wording is the same in both versions.", icon=":material/check_circle:")
        return
    with st.container(horizontal=True, vertical_alignment="bottom"):
        st.caption(f"{plural(len(diff.hunks), 'change')}: {plural(diff.removed, 'word')} removed and "
                   f"{diff.added:,} added. {LEGEND}. Capital letters, quote styles, line breaks and e-signature "
                   "stamps are ignored.")
        pages = sorted({h.page_after for h in diff.hunks if h.page_after})
        if len(pages) > 1:
            where = st.selectbox(
                "Show changes on", [ALL_PAGES, *pages], key=WHERE_KEY, width=220,
                format_func=lambda p: "All pages" if p == ALL_PAGES else f"Page {p} of {names[1].lower()}")
        else:
            where = ALL_PAGES
    paged = all(ref.kind not in WORD_KINDS for ref in refs)
    numbered = [(i, h) for i, h in enumerate(diff.hunks, start=1) if where == ALL_PAGES or h.page_after == where]
    for number, hunk in numbered[:MAX_HUNKS]:
        with st.container(border=True):
            spots = [f"{name} page {page}" for name, page, ref in zip(names, (hunk.page_before, hunk.page_after), refs)
                     if page and ref.kind not in WORD_KINDS]
            counts = [plural(hunk.removed, "word") + " removed"] * bool(hunk.removed) + \
                     [plural(hunk.added, "word") + " added"] * bool(hunk.added)
            controls = card_header(f"Change {number}", " · ".join(spots + counts))
            if paged:
                controls.button("View pages", key=f"vc_hunk_{number}", icon=":material/compare:", type="tertiary",
                                on_click=show_pages, args=(hunk,),
                                help="See this change on the two versions' pages, side by side")
            st.markdown(hunk.markdown)
    if len(numbered) > MAX_HUNKS:
        st.caption(f"Showing the first {MAX_HUNKS} of {len(numbered):,} changes. Choose a page above to see the rest.")


def page_number(key: str, count: int, label: str) -> int:
    st.session_state[key] = min(max(int(st.session_state.get(key, 1)), 1), count)
    return int(st.number_input(label, min_value=1, max_value=count, step=1, key=key,
                               help=f"{plural(count, 'page')}"))


def pages_tab(refs: tuple[documents.FileRef, documents.FileRef], names: tuple[str, str],
              diff: versions.TextDiff | None) -> None:
    focus = st.session_state.get(FOCUS_KEY)
    hunks = diff.hunks if diff is not None and diff.readable else ()
    if hunks:
        st.caption(":material/ink_highlighter: Changed wording is highlighted in yellow, and the change you chose on "
                   f"the **{TAB_WORDING}** tab in green. The numbers in the margin are the changes' numbers on that "
                   "tab.")
    columns = st.columns(2, gap="small")
    for side, (column, ref, name, key) in enumerate(zip(columns, refs, names, PAGE_KEYS)):
        with column, st.container(border=True):
            st.markdown(f"**{name}**")
            with st.spinner("Loading the pages…"):
                count = documents.page_count(ref) if ref.kind not in WORD_KINDS else 0
            if not count:
                st.info(f"{name} is a Word file, which has no fixed pages. Its wording is compared on the "
                        f"**{TAB_WORDING}** tab." if ref.kind in WORD_KINDS else f"The file of {name.lower()} "
                        "isn't available.", icon=":material/description:")
                continue
            page = page_number(key, count, f"Page of {name.lower()}")
            changed = sorted({(h.page_before, h.page_after)[side] or 0 for h in hunks} - {0})
            if changed:
                st.caption(f"Changes on {versions.page_list(changed)}")
            tags: dict[str, str] = {}  # each changed quote on the page (or spilling onto it), and its change's number
            for number, hunk in enumerate(hunks, start=1):
                if (hunk.page_before, hunk.page_after)[side] in (page - 1, page):
                    for text in (hunk.find_before, hunk.find_after)[side]:
                        tags.setdefault(text, str(number))
            quote = focus[side] if focus and focus[2 + side] == page else None
            with st.spinner("Drawing the page…"):
                image = documents.render_page(ref, page, quote=quote, marks=tuple(tags), labels=tuple(tags.values()))
            if image is None:
                st.warning("This page can't be shown.", icon=":material/broken_image:")
            else:
                st.image(image.png, width="stretch",
                         alt=f"Page {page} of {name.lower()}, with its changed wording highlighted")


# ------------------------------------------------------------------ page
tz = components.display_tz()
components.page_header(
    "Version changes",
    ":material/difference:",
    "See what changed between versions of the same document, such as a draft and its signed copy",
)
dataset = components.load()
docs = components.side_docs(dataset)
groups = data.version_groups(docs)
if not groups:
    st.info("No document has more than one version yet. When a draft and its signed copy, say, are both processed, "
            "they appear here.", icon=":material/difference:")
    st.stop()

by_id = docs.set_index("document_id", drop=False)
with st.container(border=True):
    card_header("Choose the versions",
                f"{plural(len(groups), 'document')} {'has' if len(groups) == 1 else 'have'} more than one version. "
                "Versions are copies of the same document, numbered from the earliest draft to the latest signed "
                "copy.")
    top = choose_document(docs, groups)
    members = groups[top]
    before_id, after_id = choose_versions(top, members, by_id)
if before_id == after_id:
    st.warning("Choose two different versions to compare.", icon=":material/compare_arrows:")
    st.stop()

number = {doc: i for i, doc in enumerate(members, start=1)}
docs_ab = (by_id.loc[before_id], by_id.loc[after_id])
names = (f"Version {number[before_id]}", f"Version {number[after_id]}")
refs = (documents.FileRef.of(docs_ab[0]), documents.FileRef.of(docs_ab[1]))
left, right = st.columns(2, gap="small")
with left:
    version_card(docs_ab[0], names[0], before_id == top, tz)
with right:
    version_card(docs_ab[1], names[1], after_id == top, tz)

with st.spinner("Comparing the two versions…", show_time=True):
    reviews = (review.open_review(docs_ab[0]), review.open_review(docs_ab[1]))
    fields = versions.field_changes(*reviews)
    details = versions.detail_changes(*docs_ab)
    try:
        diff: versions.TextDiff | None = versions.text_diff(*refs)
    except Exception:  # noqa: BLE001 - storage unavailable: compare the metadata only
        diff = None
note = wording_note(refs, names, diff)
failed = [name for name, rv in zip(names, reviews) if rv is None or rv.failed]

with st.container(border=True):
    card_header("What changed", f"From {names[0].lower()} to {names[1].lower()}")
    st.markdown("\n".join(f"- {line}" for line in versions.summary(names[0], names[1], details, fields, diff, note)))

tabs = st.tabs(TABS, key=TAB_KEY, on_change="rerun")
for name, tab in zip(TABS, tabs):
    if not tab.open:
        continue
    with tab:
        if name == TAB_FIELDS:
            fields_tab(details, fields, names, failed)
        elif name == TAB_WORDING:
            wording_tab(diff, note, names, refs)
        else:
            pages_tab(refs, names, diff)
