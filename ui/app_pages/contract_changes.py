"""Contract changes: a client's documents that have more than one version, every version side by side with what the
LLM finds changed in each later version from version 1; and every relationship between the client's documents
(ISSUED_UNDER, AMENDS, VERSION_OF, ...) with what the LLM finds changed across each pair. Only the LLM decides what
changed: it reads both documents in full (core/ai_changes.py). A check runs when asked and is kept, so each pair of
documents is paid for once."""
from __future__ import annotations

import hashlib

import pandas as pd
import streamlit as st

from core import ai_changes, changes, charts, components, data, documents, graph, review
from core.ai_changes import Check
from core.components import card_header, date_text, facts, md

VIEW_VERSIONS = "Versions of a document"
VIEW_RELATED = "All related documents"
SHOW_CHANGES = "What changed (AI)"
SHOW_FIELDS = "Fields side by side"
SHOW_PAGES = "Pages"
NOT_CHECKED = "Not checked yet"
MAX_SIDE_BY_SIDE = 4
VERSIONS_TABLE_HEIGHT = 300
FIELDS_HEIGHT = 600
TABLE_HEIGHT = 560
DETAIL_HEIGHT = 720
STATUS_HEIGHT = 360
QUOTE_CHARS = 200
CHANGED_STYLE = "background-color: rgba(255, 164, 33, 0.28); font-weight: 600"
VERSIONS_TABLE_KEY = "chg_versions_table"
VERSIONS_SELECTED_KEY = "chg_versions_selected"
TABLE_KEY = "chg_table"
SELECTED_KEY = "chg_selected"
KIND_BADGES = {ai_changes.CHANGED: "orange", ai_changes.ADDED: "green", ai_changes.REMOVED: "red"}
LEVEL_BADGES = {ai_changes.HIGH: "red", ai_changes.MEDIUM: "orange", ai_changes.LOW: "gray"}
STATUS_BADGES = {changes.NOT_UPDATED: "green", "Amended": "orange", "Amended and restated": "violet",
                 "Renewed": "blue", "Terminated": "red", "Superseded": "gray"}


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'s' if count != 1 else ''}"


def keep_selection(keys: list[str], table_key: str, selected_key: str) -> None:
    """Keep the selected row selected when the rows change, or select the first row when it is gone."""
    signature_key = f"{table_key}_signature"
    signature = hashlib.sha1("\x1f".join(keys).encode()).hexdigest()
    if st.session_state.get(signature_key) == signature and table_key in st.session_state:
        return
    st.session_state[signature_key] = signature
    if keys:
        selected = st.session_state.get(selected_key)
        row = keys.index(selected) if selected in keys else 0
        st.session_state[table_key] = {"selection": {"rows": [row], "columns": [], "cells": []}}


def doc_text(doc: pd.Series) -> str:
    """'SOW 2 (SOW, effective 01 Jan 2024)'."""
    when = date_text(doc["agreement_effective_date"])
    return f"{doc['display_name']} ({doc['type_label']}{', effective ' + when if when else ', undated'})"


# ------------------------------------------------------------------ LLM checks
def value_cell(text: str) -> str:
    return md(text) if text else ":gray[Not stated]"


def evidence_cell(change: ai_changes.AIChange, earlier: str, later: str) -> str:
    pages = [f"{earlier} p. {change.earlier_page}" if change.earlier_page else None,
             f"{later} p. {change.later_page}" if change.later_page else None]
    where = ", ".join(p for p in pages if p)
    quote = f"“{md(data.truncate(change.quote, QUOTE_CHARS))}”" if change.quote else ""
    return ": ".join(p for p in (where, quote) if p)


def check_table(check: Check, earlier: str, later: str) -> pd.DataFrame:
    items = check.changes
    return pd.DataFrame({
        "What changed": [md(c.topic) for c in items],
        "Change": [f":{KIND_BADGES[c.kind]}-badge[{c.kind}]" for c in items],
        "Significance": [f":{LEVEL_BADGES[c.significance]}-badge[{c.significance}]" for c in items],
        earlier: [value_cell(c.earlier) for c in items],
        later: [value_cell(c.later) for c in items],
        "What it means": [md(c.explanation) for c in items],
        "Evidence": [evidence_cell(c, earlier, later) for c in items],
    })


def show_check(check: Check | None, earlier: str, later: str) -> None:
    """The model's summary and changes, from ``earlier`` (a label such as 'Version 1') to ``later``."""
    if check is None:
        st.caption(f"{NOT_CHECKED}. Press **Check changes with AI** to have the model read both documents and "
                   "find what changed.")
        return
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.badge("Checked by AI", icon=":material/auto_awesome:", color="violet")
        for kind, count in check.counts().items():
            if count:
                st.badge(f"{count} {kind.lower()}", color=KIND_BADGES[kind])
        high = sum(c.significance == ai_changes.HIGH for c in check.changes)
        if high:
            st.badge(f"{high} high significance", color="red")
    if check.summary:
        st.markdown(md(check.summary))
    if check.note:
        st.caption(md(check.note))
    if check.changes:
        st.table(check_table(check, earlier, later), hide_index=True, border="horizontal", height="content",
                 alt=f"What the model found changed from {earlier} to {later}")
    else:
        st.success("The model found no changes in substance.", icon=":material/check_circle:")
    st.caption(f"Checked by {md(check.model)} on {check.checked_at[:16].replace('T', ' ')} UTC. The model can be "
               "wrong: confirm important changes against the files.")


def run_checks(pairs: list[tuple[pd.Series, pd.Series, str, changes.Connection | None, tuple[str, str]]],
               rows: dict[str, dict]) -> bool:
    """Have the model compare each pair (earlier document, later document, relationship, link, labels); True when
    every pair was compared."""
    failed = []
    with st.status(f"The model is comparing {plural(len(pairs), 'pair')} of documents…", expanded=True) as status:
        for before, after, relationship, conn, labels in pairs:
            st.write(f"Reading {md(labels[0])} and {md(labels[1])}: {md(before['display_name'])} → "
                     f"{md(after['display_name'])}")
            try:
                ai_changes.check(before, after, relationship, conn=conn, rows=rows, labels=labels)
            except ai_changes.CheckError as error:
                failed.append(f"{labels[1]}: {error}")
        status.update(label="Compared" if not failed else "Some documents could not be compared",
                      state="complete" if not failed else "error", expanded=bool(failed))
    for message in failed:
        st.warning(md(data.truncate(message, 400)), icon=":material/error:")
    return not failed


def check_buttons(pairs: list, checks: list[Check | None], rows: dict[str, dict], key: str) -> bool:
    """'Check changes with AI' for the pairs not checked yet, and 'Check again' for all; True when every pair asked
    for was compared."""
    todo = [pair for pair, found in zip(pairs, checks) if found is None]
    done = False
    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        if todo and st.button("Check changes with AI", icon=":material/auto_awesome:", type="primary",
                              key=f"{key}_check",
                              help="The model reads both documents in full and lists what changed. Each check is "
                                   "kept, so it runs once per pair of documents."):
            done = run_checks(todo, rows)
        if len(todo) < len(pairs) and st.button(
                "Check again", icon=":material/refresh:", type="tertiary", key=f"{key}_again",
                help="Have the model compare the documents again, replacing the kept result"):
            done = run_checks(pairs, rows)
    return done


# ------------------------------------------------------------------ versions of a document
def version_title(number: int, total: int) -> str:
    return f"Version {number}" + (" (latest)" if number == total else "")


def link_text(conn: changes.Connection, family: changes.Versions) -> str:
    """'Version 1 · VERSION_OF · Version 2 (95%, page 1 match)', as the pipeline links them."""
    extra = [f"{conn.confidence:.0%}" if conn.confidence is not None else None, conn.method]
    extra = [e for e in extra if e]
    return (f"Version {family.number(conn.from_id)} · {conn.relationship} · Version {family.number(conn.to_id)}"
            + (f" ({', '.join(extra)})" if extra else ""))


def replaced_by(doc_id: str, family: changes.Versions) -> list[int]:
    return sorted({family.number(c.after_id) for links in family.links for c in links if c.before_id == doc_id})


def version_pair(family: changes.Versions, number: int, by_id: pd.DataFrame
                 ) -> tuple[pd.Series, pd.Series, str, changes.Connection | None, tuple[str, str]]:
    """Version 1 and version ``number`` as a pair for the model: the relationship that makes ``number`` a new
    version, and the link itself when it joins the two directly."""
    links = family.links[number - 1]
    first = family.ids[0]
    direct = next((c for c in links if c.before_id == first), None)
    relationship = (direct or links[0]).relationship if links else "VERSION_OF"
    return (by_id.loc[first], by_id.loc[family.ids[number - 1]], relationship, direct,
            ("Version 1", f"Version {number}"))


def cached_check(pair) -> Check | None:
    before, after, relationship, _, _ = pair
    return ai_changes.cached(before, after, relationship)


def versions_table(families: list[changes.Versions], by_id: pd.DataFrame, latest: list[Check | None]
                   ) -> pd.DataFrame:
    def linked_by(family: changes.Versions) -> list[str]:
        found = {c.relationship for links in family.links for c in links}
        return [code for code in changes.VERSION_LINKS if code in found]

    first = [by_id.loc[f.ids[0]] for f in families]
    last = [by_id.loc[f.ids[-1]] for f in families]
    return pd.DataFrame({
        "document": [d["display_name"] for d in last],
        "type": [d["type_label"] for d in last],
        "versions": [len(f.ids) for f in families],
        "linked_by": [linked_by(f) for f in families],
        "first": [d["agreement_effective_date"] for d in first],
        "latest": [d["agreement_effective_date"] for d in last],
        "count": [len(c.changes) if c else None for c in latest],
        "summary": [c.headline() if c else NOT_CHECKED for c in latest],
    })


def version_card(family: changes.Versions, number: int, doc: pd.Series, check: Check | None) -> None:
    total = len(family.ids)
    doc_id = str(doc["document_id"])
    with st.container(border=True, height="stretch"):
        with st.container(horizontal=True, gap="small"):
            st.badge(f"Version {number}", icon=":material/description:", color="blue" if number == 1 else "orange")
            if number == total:
                st.badge("Latest", color="green")
            if number == 1:
                st.badge("Compared against", color="gray")
        st.markdown(f"**{md(doc['display_name'])}**")
        later = replaced_by(doc_id, family)
        changed = None
        if number > 1:
            changed = NOT_CHECKED if check is None else \
                f"{plural(len(check.changes), 'change')} found by AI" if check.changes else "No changes (AI)"
        facts({
            "File": doc["file_label"],
            "Type": doc["type_label"],
            "Effective": date_text(doc["agreement_effective_date"]) or "Undated",
            "Fully executed": date_text(doc.get("fully_executed_date")),
            "Execution": doc["execution_label"],
            "Follows": "; ".join(link_text(c, family) for c in family.links[number - 1]) or None,
            "Status": ("Latest version" if number == total else
                       "Replaced by " + ", ".join(f"version {k}" for k in later) if later else None),
            "Changed from version 1": changed,
        })
        if st.button("Review", icon=":material/rate_review:", key=f"chg_version_review_{doc_id}",
                     help=f"Open {doc['display_name']} in Human review"):
            components.open_review(doc)


def fields_side_by_side(cfg, numbers: list[int], rows: list[dict], checks: dict[int, Check | None],
                        total: int) -> None:
    """The extracted values of each version; values of fields the model found changed are highlighted."""
    grid = changes.version_fields(cfg, rows)
    labels = [version_title(k, total) for k in numbers]
    changed = {k: (checks[k].fields() if checks.get(k) else set()) for k in numbers[1:]}
    checked = [k for k in numbers[1:] if checks.get(k)]
    flagged = [any(r.column in changed[k] for k in numbers[1:]) for r in grid]
    with st.container(horizontal=True, vertical_alignment="center", gap="medium"):
        only = st.toggle("Only fields the AI found changed", value=bool(checked), key="chg_only_changed",
                         disabled=not checked,
                         help="Hide the fields the model did not report as changed in any version")
        if checked:
            st.caption(f":orange-background[Highlighted]: fields the model found changed from version 1 "
                       f"({plural(sum(flagged), 'field')}). Values are as extracted.")
        else:
            st.caption("The values as extracted. Check the changes with AI to highlight what changed.")
    frame = pd.DataFrame({
        "Field": [r.label for r in grid],
        "Section": [r.section for r in grid],
        **{label: [r.values[i] or "—" for r in grid] for i, label in enumerate(labels)},
    })
    mask = pd.DataFrame({label: [i > 0 and r.column in changed[numbers[i]] for r in grid]
                         for i, label in enumerate(labels)}, index=frame.index)
    if only and checked:
        frame, mask = frame[flagged], mask[flagged]
    if frame.empty:
        st.caption("None of the fields the model found changed are extracted fields; see What changed (AI)."
                   if only and checked else "The versions state no extracted fields.")
        return
    styled = frame.style.apply(lambda part: mask.loc[part.index, part.columns].map(
        lambda hit: CHANGED_STYLE if hit else ""), axis=None, subset=labels)
    st.dataframe(
        styled,
        column_config={
            "Field": st.column_config.TextColumn("Field", pinned=True, width=220),
            "Section": st.column_config.TextColumn("Section", width=110),
            **{label: st.column_config.TextColumn(label, width="large") for label in labels},
        },
        hide_index=True,
        height=min(FIELDS_HEIGHT, 38 + 35 * len(frame)),
        alt=f"Extracted fields of {plural(len(numbers), 'version')} side by side",
    )


def pages_side_by_side(docs: list[pd.Series], numbers: list[int], total: int) -> None:
    refs = [documents.FileRef.of(doc) for doc in docs]
    try:
        with st.spinner("Reading the files…", show_time=True):
            counts = [documents.page_count(ref) if documents.available(ref) else 0 for ref in refs]
    except Exception as error:  # noqa: BLE001 - a Cloud Storage failure leaves the pages unshown
        st.warning(f"The files could not be read: {md(data.truncate(str(error), 300))}", icon=":material/cloud_off:")
        return
    most = max(counts)
    if not most:
        st.info("None of the versions' files can be shown.", icon=":material/hide_image:")
        return
    page = st.number_input("Page", min_value=1, max_value=most, value=1, step=1, key="chg_version_page", width=160,
                           help="The same page of every version, side by side")
    for column, k, ref, count in zip(st.columns(len(docs), gap="small"), numbers, refs, counts):
        with column:
            st.markdown(f"**{version_title(k, total)}** · {plural(count, 'page')}" if count else
                        f"**{version_title(k, total)}**")
            if not count:
                st.caption(documents.missing_note(ref))
            elif page > count:
                st.caption(f"Version {k} has no page {page}.")
            else:
                try:
                    image = documents.render_page(ref, int(page))
                except Exception as error:  # noqa: BLE001
                    image = None
                    st.caption(md(data.truncate(str(error), 200)))
                if image is not None:
                    st.image(image.png, width="stretch")


def version_detail(family: changes.Versions, by_id: pd.DataFrame, rows: dict[str, dict]) -> None:
    total = len(family.ids)
    latest = by_id.loc[family.key]
    numbers = list(range(1, total + 1))
    if total > MAX_SIDE_BY_SIDE:
        later = numbers[1:]
        picked = st.multiselect(
            "Compare version 1 with", later, default=later[-(MAX_SIDE_BY_SIDE - 1):],
            format_func=lambda k: version_title(k, total), max_selections=MAX_SIDE_BY_SIDE - 1,
            key=f"chg_versions_pick_{family.key}")
        numbers = [1, *sorted(picked)]
    docs = [by_id.loc[family.ids[k - 1]] for k in numbers]
    pairs = {k: version_pair(family, k, by_id) for k in numbers[1:]}

    card_header(f"{md(latest['display_name'])} · {plural(total, 'version')}",
                "Each version side by side, version 1 (the earliest) first. The model reads version 1 and each later "
                "version in full and reports what changed.")
    if check_buttons(list(pairs.values()), [cached_check(p) for p in pairs.values()], rows,
                     f"chg_versions_{family.key}"):
        st.rerun()  # the tables above show the new checks too
    checks = {k: cached_check(pair) for k, pair in pairs.items()}
    for column, k, doc in zip(st.columns(len(numbers), gap="small"), numbers, docs):
        with column:
            version_card(family, k, doc, checks.get(k))

    show = st.segmented_control(
        "Show", [SHOW_CHANGES, SHOW_FIELDS, SHOW_PAGES], default=SHOW_CHANGES, key="chg_version_show",
        persist_state="session",
        help="What changed (AI): what the model found changed in each later version from version 1. Fields side by "
             "side: the extracted values of each version, with the fields the model found changed highlighted. "
             "Pages: the files' pages side by side.") or SHOW_CHANGES
    if show == SHOW_PAGES:
        pages_side_by_side(docs, numbers, total)
        return
    if show == SHOW_FIELDS:
        stored = [rows.get(family.ids[k - 1]) for k in numbers]
        known = [(k, row) for k, row in zip(numbers, stored) if row is not None]
        if stored[0] is None or len(known) < 2:
            st.warning("The versions' extracted fields are not in BigQuery.", icon=":material/cloud_off:")
            return
        fields_side_by_side(review.side_config(family.side), [k for k, _ in known], [row for _, row in known],
                            checks, total)
        return
    for k in numbers[1:]:
        st.markdown(f"**{version_title(k, total)} compared with version 1**")
        show_check(checks[k], "Version 1", f"Version {k}")
    found = [(by_id.loc[family.ids[0]]["display_name"], by_id.loc[family.ids[k - 1]]["display_name"], checks[k])
             for k in numbers[1:] if checks[k]]
    if found:
        st.download_button("Download CSV", data=lambda: data.to_csv(ai_changes.frame(found)),
                           file_name="version_changes.csv", mime="text/csv", icon=":material/download:",
                           on_click="ignore", type="tertiary", help="The changes the model found, as CSV")


def versions_view(client: str, client_docs: pd.DataFrame, rels: pd.DataFrame, actions) -> None:
    kinds = st.pills(
        "Count as a new version", changes.VERSION_LINKS, selection_mode="multi",
        default=changes.DEFAULT_VERSION_LINKS, key="chg_version_links", persist_state="session",
        help="The relationships that make a document a new version of another. VERSION_OF: an earlier copy (draft or "
             "partially signed) and the latest copy. AMENDS_AND_RESTATES: replaces all the terms. RENEWS: renews or "
             "extends. AMENDS: changes some terms.")
    families = changes.versions(client_docs, rels, kinds or [])
    by_id = client_docs.set_index("document_id", drop=False)
    latest = [cached_check(version_pair(f, len(f.ids), by_id)) for f in families]

    actions.badge(plural(len(families), "document") + " with versions", icon=":material/library_books:",
                  color="gray")
    with st.grid(4, gap="small"):
        st.metric("Documents", f"{len(client_docs):,}", border=True)
        st.metric("Documents with versions", f"{len(families):,}", border=True,
                  help="Documents with more than one version, counted once however many versions they have")
        st.metric("Versions", f"{sum(len(f.ids) for f in families):,}", border=True,
                  help="Every version of those documents")
        st.metric("Checked by AI", f"{sum(c is not None for c in latest):,} of {len(families):,}", border=True,
                  help="Documents whose latest version the model has compared with version 1")
    if not kinds:
        st.info("Pick at least one relationship to count as a new version.", icon=":material/filter_alt:")
        return
    if not families:
        st.info(f"None of {md(client)}'s documents have more than one version linked by "
                f"{', '.join(kinds)}. Try counting more relationships as a new version, or see All related documents.",
                icon=":material/layers_clear:")
        return

    table = versions_table(families, by_id, latest)
    keep_selection([f.key for f in families], VERSIONS_TABLE_KEY, VERSIONS_SELECTED_KEY)
    picked: changes.Versions | None = None
    with st.container(border=True):
        card_header("Documents with versions", "Select a document to see its versions side by side and what the model "
                                               "finds changed from version 1")
        linked = [code for code in changes.VERSION_LINKS if any(code in v for v in table["linked_by"])]
        event = st.dataframe(
            table,
            key=VERSIONS_TABLE_KEY,
            on_select="rerun",
            selection_mode="single-row-required",
            column_config={
                "document": st.column_config.TextColumn("Document (latest version)", pinned=True, width=220),
                "type": st.column_config.TextColumn("Type", width=110),
                "versions": st.column_config.NumberColumn("Versions", format="%d", width=70),
                "linked_by": st.column_config.MultiselectColumn(
                    "Linked by", options=linked, width=170, color=[charts.NAMED_COLORS["blue"]] * len(linked)),
                "first": st.column_config.DateColumn("Version 1 effective", format="D MMM YYYY", width=110),
                "latest": st.column_config.DateColumn("Latest effective", format="D MMM YYYY", width=110),
                "count": st.column_config.NumberColumn(
                    "Changes (AI)", format="%d", width=90,
                    help="Changes the model found from version 1 to the latest version"),
                "summary": st.column_config.TextColumn("What changed from version 1 to the latest (AI)",
                                                       width="large"),
            },
            hide_index=True,
            height=min(VERSIONS_TABLE_HEIGHT, 38 + 35 * len(table)),
            placeholder="—",
            alt=f"{plural(len(table), 'document')} of {client} with versions",
        )
        selected = event.selection.rows
        if selected and 0 <= selected[0] < len(families):
            picked = families[selected[0]]
            st.session_state[VERSIONS_SELECTED_KEY] = picked.key
    if picked is None:
        return
    try:
        with st.spinner("Loading the versions' extracted fields…", show_time=True):
            rows = changes.load_rows(client_docs, set(picked.ids))
    except Exception as error:  # noqa: BLE001 - the model reads the files; the extracted fields are only a guide
        st.caption(md(f"The extracted fields could not be loaded from BigQuery: {type(error).__name__}"))
        rows = {}
    with st.container(border=True):
        version_detail(picked, by_id, rows)


# ------------------------------------------------------------------ all related documents
def related_pair(conn: changes.Connection, by_id: pd.DataFrame):
    return (by_id.loc[conn.before_id], by_id.loc[conn.after_id], conn.relationship, conn,
            ("Earlier", "Later"))


def connection_rows(conns: list[changes.Connection], by_id: pd.DataFrame, checks: list[Check | None]
                    ) -> pd.DataFrame:
    return pd.DataFrame({
        "document": [by_id.loc[c.from_id, "display_name"] for c in conns],
        "relationship": [c.relationship for c in conns],
        "related": [by_id.loc[c.to_id, "display_name"] for c in conns],
        "date": [by_id.loc[c.after_id, "agreement_effective_date"] for c in conns],
        "count": [len(c.changes) if c else None for c in checks],
        "summary": [c.headline() if c else NOT_CHECKED for c in checks],
    })


def status_text(doc_id: str, found: dict[str, list[changes.Update]]) -> str:
    """'Amended: Amended by Amendment No 1 on 01 Jun 2024 (2 updates)', or 'Current: not updated'."""
    items = found.get(doc_id, [])
    status, deciding = changes.status_of(items)
    if deciding is None:
        return f"{status}: not amended, restated, renewed, terminated or superseded"
    return f"{status}: {deciding.text}" + (f" ({plural(len(items), 'update')})" if len(items) > 1 else "")


def document_status_card(status: pd.DataFrame) -> None:
    """Each document's status after the later documents that amend, restate, renew, terminate or supersede it."""
    statuses = [s for s in STATUS_BADGES if s in set(status["status"])]
    used = [code for code in changes.UPDATE_STATUS if status[code.lower()].notna().any()]
    with st.container(border=True):
        controls = card_header(
            "Document status",
            "Whether a later document amended, amended and restated, renewed, terminated or superseded each "
            "document, and by which document")
        controls.download_button(
            "CSV", data=lambda: data.to_csv(status), file_name="document_status.csv", mime="text/csv",
            icon=":material/download:", on_click="ignore", type="tertiary",
            help="Every document's status and updates as CSV")
        st.dataframe(
            status.assign(status=status["status"].map(lambda s: [s])),
            column_order=["document", "type", "effective", "status", "last_updated",
                          *(code.lower() for code in used), "latest_update"],
            column_config={
                "document": st.column_config.TextColumn("Document", pinned=True, width=200),
                "type": st.column_config.TextColumn("Type", width=110),
                "effective": st.column_config.DateColumn("Effective", format="D MMM YYYY", width=90),
                "status": st.column_config.MultiselectColumn(
                    "Status", options=statuses, color=[charts.NAMED_COLORS[STATUS_BADGES[s]] for s in statuses],
                    width=150, help="Current: no later document updates it. Otherwise how it was last updated; a "
                                    "termination or a newer version decides it whatever else happened."),
                "last_updated": st.column_config.DateColumn(
                    "Last updated", format="D MMM YYYY", width=100,
                    help="The effective date of the latest document that updates it"),
                **{code.lower(): st.column_config.TextColumn(
                    changes.UPDATED_BY[code], width=200,
                    help=f"Documents linked to it by {code}, with their effective dates") for code in used},
                "latest_update": st.column_config.TextColumn("Latest update", width="large"),
            },
            hide_index=True,
            height=min(STATUS_HEIGHT, 38 + 35 * len(status)),
            placeholder="—",
            alt=f"Status of {plural(len(status), 'document')}",
        )


def related_detail(conn: changes.Connection, by_id: pd.DataFrame, found: dict[str, list[changes.Update]],
                   client_docs: pd.DataFrame) -> None:
    source, target = by_id.loc[conn.from_id], by_id.loc[conn.to_id]
    before, after = by_id.loc[conn.before_id], by_id.loc[conn.after_id]
    card_header(f"{md(source['display_name'])} · {md(conn.relationship)} · {md(target['display_name'])}",
                f"What the model finds changed from {md(before['display_name'])} (earlier) to "
                f"{md(after['display_name'])} (later)")
    with st.container(horizontal=True, gap="small"):
        st.badge(conn.relationship, icon=":material/link:", color="blue")
        if conn.relationship in changes.UPDATE_STATUS:
            st.badge(f"Earlier document {changes.UPDATE_STATUS[conn.relationship].lower()}", icon=":material/update:",
                     color=STATUS_BADGES[changes.UPDATE_STATUS[conn.relationship]])
    facts({
        "Document": doc_text(source),
        "Relationship": f"{conn.relationship} ({conn.label.lower()})",
        "Related document": doc_text(target),
        "Earlier document": doc_text(before),
        "Later document": doc_text(after),
        "Earlier document status": status_text(conn.before_id, found),
        "Later document status": status_text(conn.after_id, found),
        "Found by": conn.method,
        "Link confidence": f"{conn.confidence:.0%}" if conn.confidence is not None else None,
    })
    pair = related_pair(conn, by_id)
    try:
        rows = changes.load_rows(client_docs, {conn.before_id, conn.after_id})
    except Exception:  # noqa: BLE001 - the model reads the files; the extracted fields are only a guide
        rows = {}
    if check_buttons([pair], [cached_check(pair)], rows, f"chg_pair_{conn.key}"):
        st.rerun()
    show_check(cached_check(pair), "Earlier", "Later")
    with st.container(horizontal=True, gap="small"):
        if st.button("Review document", icon=":material/rate_review:", key=f"chg_review_{conn.key}",
                     help=f"Open {source['display_name']} in Human review, where you keep, change or remove its "
                          "link and check its values against the file"):
            components.open_review(source)
        if st.button("Explore family", icon=":material/account_tree:", key=f"chg_family_{conn.key}",
                     help="Show the document's contract family on the Contract relationships page"):
            components.open_family(source)


def related_view(client: str, client_docs: pd.DataFrame, rels: pd.DataFrame, actions) -> None:
    conns = changes.connections(client_docs, rels)
    found_updates = changes.updates(client_docs, conns)
    status = changes.document_status(client_docs, conns)
    present = [r for r in changes.RELATIONSHIPS if r in {c.relationship for c in conns}]
    picked_relationships = st.pills(
        "Relationship", present, selection_mode="multi", key="chg_relationships",
        help="Show only these relationships. Leave empty to show all. Each pair reads Document · RELATIONSHIP · "
             "Related document, as the pipeline links them: SOW 2 · ISSUED_UNDER · MSA, SOW v1 · VERSION_OF · SOW v2.")
    if picked_relationships:
        conns = [c for c in conns if c.relationship in picked_relationships]
    by_id = client_docs.set_index("document_id", drop=False)
    checks = [cached_check(related_pair(c, by_id)) for c in conns]

    actions.badge(plural(len(conns), "related pair"), icon=":material/link:", color="gray")
    with st.grid(4, gap="small"):
        st.metric("Documents", f"{len(client_docs):,}", border=True)
        st.metric("Related pairs", f"{len(conns):,}", border=True,
                  help="Pairs of this client's uploaded documents that the pipeline linked with a relationship")
        st.metric("Updated documents", f"{int(status['status'].ne(changes.NOT_UPDATED).sum()):,}", border=True,
                  help="Documents a later document amends, amends and restates, renews, terminates or supersedes "
                       "(a newer version)")
        st.metric("Checked by AI", f"{sum(c is not None for c in checks):,} of {len(conns):,}", border=True,
                  help="Pairs the model has compared")

    document_status_card(status)

    if not conns:
        st.info("No related documents to show for this client. Its documents may not be linked to each other yet, "
                "or the filter hides them.", icon=":material/link_off:")
        return

    table = connection_rows(conns, by_id, checks)
    keep_selection([c.key for c in conns], TABLE_KEY, SELECTED_KEY)
    left, right = st.columns([0.45, 0.55], gap="small")
    picked: changes.Connection | None = None
    with left.container(border=True, height=DETAIL_HEIGHT):
        controls = card_header("Related documents", "Each pair as the pipeline links them, by the later document's "
                                                    "date. Select a pair to see what the model finds changed.")
        found = [(by_id.loc[c.before_id, "display_name"], by_id.loc[c.after_id, "display_name"], ch)
                 for c, ch in zip(conns, checks) if ch]
        if found:
            controls.download_button(
                "CSV", data=lambda: data.to_csv(ai_changes.frame(found)), file_name="contract_changes.csv",
                mime="text/csv", icon=":material/download:", on_click="ignore", type="tertiary",
                help="The changes the model found in the checked pairs, as CSV")
        event = st.dataframe(
            table,
            key=TABLE_KEY,
            on_select="rerun",
            selection_mode="single-row-required",
            column_config={
                "document": st.column_config.TextColumn("Document", pinned=True, width=170),
                "relationship": st.column_config.TextColumn(
                    "Relationship", width=150, help="How the document relates to the related document"),
                "related": st.column_config.TextColumn("Related document", width=170),
                "date": st.column_config.DateColumn("Effective", format="D MMM YYYY", width=90,
                                                    help="When the later document of the pair takes effect"),
                "count": st.column_config.NumberColumn("Changes (AI)", format="%d", width=80),
                "summary": st.column_config.TextColumn("What changed, earlier → later (AI)", width="large"),
            },
            hide_index=True,
            height=TABLE_HEIGHT,
            placeholder="—",
            alt=f"{plural(len(table), 'related pair')} of documents of {client}",
        )
        selected = event.selection.rows
        if selected and 0 <= selected[0] < len(conns):
            picked = conns[selected[0]]
            st.session_state[SELECTED_KEY] = picked.key

    with right.container(border=True, height=DETAIL_HEIGHT):
        if picked is None:
            card_header("Changes")
            st.caption("Select a pair to see what changed.")
        else:
            related_detail(picked, by_id, found_updates, client_docs)


# ------------------------------------------------------------------ page
actions = components.page_header(
    "Contract changes",
    ":material/difference:",
    "A document's versions side by side and what the AI finds changed from version 1, and what changed between every "
    "pair of a client's related documents",
)
dataset = components.load()
docs = components.side_docs(dataset)
options = graph.client_options(docs)
if not options:
    st.info("No documents yet. Process contracts with the pipeline to compare them.", icon=":material/inbox:")
    st.stop()

with st.container(horizontal=True, vertical_alignment="bottom", gap="medium"):
    client = st.selectbox("Client", options, key="client", bind="query-params", width=420,
                          help="Clients with the most documents first")
    view = st.segmented_control(
        "View", [VIEW_VERSIONS, VIEW_RELATED], default=VIEW_VERSIONS, key="chg_view", persist_state="session",
        help="Versions of a document: a document's versions side by side and what changed from version 1. All related "
             "documents: every relationship between the client's documents and what changed across it.")

client_docs = docs[docs["client_label"] == client]
actions.badge(plural(len(client_docs), "document"), icon=":material/description:", color="gray")
if view == VIEW_RELATED:
    related_view(client, client_docs, dataset.rels, actions)
else:
    versions_view(client, client_docs, dataset.rels, actions)
