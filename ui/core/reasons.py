"""Why a document needs human review, explained for the Human review page.

The pipeline records terse review reasons such as ``field: low confidence agreement_name (0.6)`` or
``link: ambiguous parent match - more than one agreement fits the citation``. ``concerns`` groups a document's reasons
by category and explains each group from the document's fields, relationships and decisions: what was found, the
evidence behind it (a quote and the page it is on) and what the reviewer should do about it. The patterns below follow
the wording of contract_pipeline.extractor, linker and clients; a reason they don't recognise is still listed, in the
words of ``data.parse_reason``.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pandas as pd

from core import data, review
from core.components import local_time, md
from contract_pipeline.config import PARENT_RELATIONSHIPS, FieldSpec  # noqa: E402 - core.data sets up the path

QUOTE_LIMIT = 300
VALUE_LIMIT = 120
NOTE_LIMIT = 400
_CHANGE_LABELS = {"client_id": "Client", "parent_document_id": "Parent agreement",
                  "parent_relationship": "Relationship", "document_type": "Document type"}

# The reasons' wording after their prefix.
_INVALID_TYPE = re.compile(r"invalid type (?P<v>.*)")
_LOW_TYPE = re.compile(r"low confidence \((?P<c>[^)]*)\)")
_OTHER_TYPE = re.compile(r"document type OTHER")
_NO_CLIENT = re.compile(r"no client named.*")
_FAMILY_CLIENT = re.compile(r"the document names (?P<q>['\"])(?P<n>.*?)(?P=q) \((?P<c>[^)]*)\) but its contract "
                            r"family belongs to (?P<f>[^;]+);.*")
_PARENT_CLIENT = re.compile(r"the parent set by a reviewer belongs to another client \((?P<c>[^)]*)\)")
_SEVERAL_CLIENTS = re.compile(r"name matches more than one registered client \((?P<c>[^)]*)\)")
_AMBIGUOUS = re.compile(r"ambiguous parent match.*")
_CYCLE = re.compile(r"candidate parent rejected because it would create a cycle")
_OTHER_FAMILY = re.compile(r"candidate parent rejected because its family belongs to another client \((?P<c>[^)]*)\)")
_FIT = re.compile(r"(?P<n>\d+) documents fit within [\d.]+; best matched on (?P<why>.+)")
_FIELD_NAME = re.compile(r"\w+")
_LOW_FIELD = re.compile(r"low confidence (?P<f>\w+) \((?P<c>[^)]*)\)")
_UNVERIFIED = re.compile(r"evidence quote not found in document text for (?P<f>\w+)")
_IGNORED = re.compile(r"client_name (?P<q>['\"])(?P<n>.*)(?P=q) ignored: (?P<why>.*)")
_FOUND_ON = re.compile(r"found on page (?P<p>\d+)")


@dataclass(frozen=True)
class Finding:
    """One fact behind a concern, as Markdown, with the evidence that shows it."""
    text: str
    quote: str | None = None  # the words the fact rests on, as plain text
    page: int | None = None  # the page of the source file that shows them
    field: str | None = None  # the field whose quote the viewer highlights on that page
    help: str | None = None


@dataclass(frozen=True)
class Concern:
    """A reason the document needs review: its category, what was found and what the reviewer should do."""
    category: data.ReviewCategory
    headline: str  # Markdown
    phrase: str  # Markdown that completes 'It needs review because …'
    findings: tuple[Finding, ...]
    action: str  # Markdown
    note: str | None = None  # Markdown
    error: str | None = None  # the processing error, for support: shown only under Technical details


@dataclass(frozen=True)
class _Doc:
    """What the explanations draw on."""
    rv: review.Review
    views: dict[str, review.FieldView]
    state: review.ParentState
    dataset: data.Dataset
    names: dict[str, str]  # document id -> name
    tz: str

    @property
    def links(self) -> pd.DataFrame:
        """The document's relationship rows: one per citation, plus its parent link."""
        rels, doc = self.dataset.rels, self.rv.doc
        return rels[rels["side"].eq(doc["side"]) & rels["from_document_id"].eq(doc["document_id"])]


def concerns(rv: review.Review, views: list[review.FieldView], state: review.ParentState, dataset: data.Dataset,
             names: dict[str, str], tz: str) -> list[Concern]:
    """Why the document needs review: its review reasons by category, most severe first, then a reviewer's decision
    that left the review open."""
    grouped: dict[str, list[str]] = {}
    for raw in rv.row.get("review_reasons") or []:
        prefix, _, rest = str(raw).partition(":")
        if prefix.strip() in _BUILDERS:
            grouped.setdefault(prefix.strip(), []).append(rest.strip())
        else:
            grouped.setdefault("", []).append(str(raw))
    doc = _Doc(rv, {v.name: v for v in views}, state, dataset, names, tz)
    out = [concern for prefix, build in _BUILDERS.items() if prefix in grouped
           for concern in build(doc, grouped[prefix])]
    if rv.doc["decision"] in data.PENDING_DECISIONS:
        out.append(_reviewer(doc))
    if "" in grouped:
        out.append(_other(grouped[""]))
    return out


def summary(items: list[Concern]) -> str:
    """The concerns' phrases as one clause: 'the document type is uncertain and the agreement name is missing'."""
    phrases = [c.phrase for c in items]
    return phrases[0] if len(phrases) == 1 else ", ".join(phrases[:-1]) + " and " + phrases[-1]


# ------------------------------------------------------------------ helpers
def _percent(value: Any) -> str | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if number != number else f"{number:.0%}"


def _lower(text: str) -> str:
    """'Agreement name' -> 'agreement name'; a leading acronym such as 'MSA' keeps its case."""
    return text[:1].lower() + text[1:] if text[1:2].islower() else text


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'s' if count != 1 else ''}"


def _text(value: Any) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


def _page(value: Any) -> int | None:
    try:
        return None if value is None or pd.isna(value) else int(value)
    except (TypeError, ValueError):
        return None


def _quote(value: Any) -> str | None:
    text = _text(value)
    return data.truncate(" ".join(text.split()), QUOTE_LIMIT) if text else None


def _spec(rv: review.Review, name: str) -> FieldSpec | None:
    """The field's spec in the document's field set, else in the side's full config."""
    if name == review.CLIENT_NAME.name:
        return review.CLIENT_NAME
    for cfg in (rv.cfg, review.side_config(rv.side)):
        try:
            return cfg.field(name)
        except KeyError:
            continue
    return None


def _label(doc: _Doc, name: str) -> str:
    """The field's label as the schema shows it (plain text)."""
    view = doc.views.get(name)
    if view is not None:
        return view.label
    spec = _spec(doc.rv, name)
    return review.sentence_case(spec.label) if spec else data.humanize_field(name).capitalize()


def _name(doc: _Doc, document_id: Any) -> str:
    """A document's name in bold, with its file name when it is named like the document under review."""
    name = doc.names.get(document_id) if isinstance(document_id, str) else None
    if not name:
        return "an agreement that is no longer available"
    if document_id != doc.rv.doc_id and name == doc.rv.doc["display_name"]:
        docs = doc.dataset.docs
        files = docs.loc[docs["document_id"].eq(document_id), "file_label"]
        if len(files):
            return f"**{md(name)}** (the file {md(files.iloc[0])})"
    return f"**{md(name)}**"


def _client(doc: _Doc, code: str) -> str:
    """A client named by its code (or id) in a reason: its name in bold, then its code."""
    code = code.strip()
    if not code or code == "None":
        return "a client with no code"
    clients = doc.dataset.clients
    hit = clients[clients["client_code"].eq(code) | clients["client_id"].eq(code)]
    if hit.empty:
        return f"**{md(code)}**"
    name, short = hit["client_name"].iloc[0], hit["client_code"].iloc[0]
    return f"**{md(name)}** ({md(short)})" if isinstance(short, str) and short else f"**{md(name)}**"


def _category(prefix: str) -> data.ReviewCategory:
    return data.REVIEW_CATEGORIES[prefix]


def _unknown(prefix: str, reason: str) -> Concern:
    """A reason whose wording this module doesn't know, in the words of data.parse_reason."""
    category = _category(prefix)
    detail = md(data.parse_reason(f"{prefix}: {reason}")[2])
    return Concern(category, detail, f"a {category.label.lower()} flagged it", (Finding(detail),), category.action)


def _cited(link: pd.Series) -> tuple[str, str | None, int | None]:
    """'It cites **title** on page 3' (without a full stop), with the citation's quote and page."""
    page = _page(link["evidence_page"])
    text = f"It cites **{md(link['citation'])}**" + (f" on page {page}" if page else "")
    return text, _quote(link["evidence_quote"]), page


def _descendants(docs: pd.DataFrame, doc: pd.Series) -> set[str]:
    """The documents under ``doc`` in its contract family, at any depth."""
    same = docs[docs["side"].eq(doc["side"])]
    children: dict[str, list[str]] = {}
    for child, parent in zip(same["document_id"], same["parent_document_id"]):
        if isinstance(parent, str):
            children.setdefault(parent, []).append(child)
    found: set[str] = set()
    todo = [str(doc["document_id"])]
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in found:
                found.add(child)
                todo.append(child)
    return found


# ------------------------------------------------------------------ categories
def _processing(doc: _Doc, reasons: list[str]) -> list[Concern]:
    error = _text(doc.rv.row.get("error_message")) or ""
    stage = match.group(1).lower() if (match := re.match(r"(\w+):", error)) else ""
    failed = "so nothing was extracted and the document can't be approved."
    if stage == "parse":
        headline = "The file could not be read"
        text = f"The file could not be opened, or its text could not be read, {failed}"
        action = ("Check that the file opens and is a complete contract. If it is, select **Request re-extraction**; "
                  "if the file is damaged or isn't a contract, **Reject** it and say why in the comment.")
    elif "blocked" in error.lower():
        headline = "The AI service's safety filter blocked the file"
        text = f"The AI service's safety filter blocked this file, {failed}"
        action = ("Check that the file is a contract. If it is, select **Request re-extraction**; if it is blocked "
                  "again, **Reject** it and say why in the comment.")
    else:
        headline = "The AI service could not process the file"
        text = f"The AI service could not process this file, {failed}"
        action = ("Select **Request re-extraction**: this is often a one-off. If it fails again, **Reject** it and say "
                  "why in the comment.")
    return [Concern(_category("processing"), headline, "processing failed, so nothing was extracted",
                    (Finding(text),), action,
                    note="If it keeps failing, share the technical details with your support team." if error else None,
                    error=error or None)]


def _classification(doc: _Doc, reasons: list[str]) -> list[Concern]:
    rv, row = doc.rv, doc.rv.row
    invalid = next((m for r in reasons if (m := _INVALID_TYPE.fullmatch(r))), None)
    low = next((m for r in reasons if (m := _LOW_TYPE.fullmatch(r))), None)
    other = any(_OTHER_TYPE.fullmatch(r) for r in reasons)
    rest = [r for r in reasons if not (_INVALID_TYPE.fullmatch(r) or _LOW_TYPE.fullmatch(r) or _OTHER_TYPE.fullmatch(r))]
    if not (invalid or low or other):
        return [_unknown("classification", r) for r in rest]

    label = md(review.type_label(rv.doc_type))
    subtype = _text(row.get("document_subtype"))
    percent = _percent(row.get("classification_confidence"))
    text = f"It was classified as **{label}**" + (f" ({md(subtype)})" if subtype else "")
    if low:
        text += (f" with **{percent}** confidence, below the {rv.min_classification:.0%} needed" if percent
                 else " without a confidence score")
    elif percent:
        text += f" with {percent} confidence"
    findings = [Finding(text + ".", page=1)]
    if invalid:
        answer = invalid["v"].strip().strip("'\"")
        findings.append(Finding(
            "The AI gave no document type, so it was set to Other." if answer in ("", "None") else
            f"The AI answered **{md(answer)}**, which is not one of the {data.SIDES[rv.side].lower()} document "
            "types, so it was set to Other."))
    elif other:
        findings.append(Finding("Other means none of the listed document types fits, so documents classified as "
                                "Other are always reviewed."))
    if reasoning := _text(row.get("classification_reason")):
        findings.append(Finding(f"The AI's reasoning: _{md(data.truncate(reasoning, NOTE_LIMIT))}_"))
    findings += [Finding(md(data.parse_reason(f"classification: {r}")[2])) for r in rest]

    if invalid:
        headline, phrase = "The AI gave an unknown document type", "the AI gave an unknown document type"
    elif other:
        headline, phrase = "Classified as Other: no listed type fits", "it was classified as Other"
    else:
        headline = (f"Classified as {label} with only {percent} confidence" if percent
                    else f"Classified as {label} without a confidence score")
        phrase = "its document type is uncertain"
    if invalid or other:
        action = ("Read the first pages. If one of the listed types fits, pick it in **Document type**: the type "
                  "decides which fields apply. If none fits, Other is right, so approve it as it is.")
    else:
        action = ("Read the first pages. If the type is right, nothing needs changing; otherwise pick the right one in "
                  "**Document type**, which decides which fields apply.")
    return [Concern(_category("classification"), headline, phrase, tuple(findings), action)]


def _clients(doc: _Doc, reasons: list[str]) -> list[Concern]:
    rv, category = doc.rv, _category("client")
    out = []
    for reason in reasons:
        if _NO_CLIENT.fullmatch(reason):
            out.append(Concern(
                category, "No client could be identified", "no client could be identified",
                (Finding("No client is named in the introduction or the opening block of page 1, and its contract "
                         "family has no client to take it from.", page=1),),
                "Find the client on the first pages and pick it in **Client**, or enter the name in **Client name as "
                "written** so it can be matched to a client. If the document names no client, approve it as it is."))
        elif match := _FAMILY_CLIENT.fullmatch(reason):
            own = match["c"].strip()
            findings = [Finding(f"The document names **{md(match['n'])}**"
                                + (f" (client {md(own)})" if own and own != "None" else "")
                                + f", but its contract family belongs to {_client(doc, match['f'])}.")]
            root = rv.doc["root_document_id"]
            if isinstance(root, str) and root != rv.doc_id:
                findings.append(Finding(f"The family's top agreement is {_name(doc, root)}."))
            if rv.row.get("client_match") == "FAMILY":
                findings.append(Finding(f"So its client was set to the family's, **{md(rv.doc['client_label'])}**."))
            view = doc.views.get(review.CLIENT_NAME.name)
            if view is not None and view.quote:
                source = data.SOURCE_LABELS.get(rv.row.get("client_name_source") or "")
                findings.append(Finding(
                    f"The name was read from {'the ' + _lower(source) if source else 'the document'}"
                    + (f" on page {view.page}" if view.page else "") + ":",
                    quote=_quote(view.quote), page=view.page if view.has_evidence(rv.doc_id) else None,
                    field=view.name))
            out.append(Concern(
                category, "The client it names differs from its contract family's",
                "the client it names differs from its contract family's", tuple(findings),
                "If both names are the same company, the client is right: approve it as it is. Otherwise pick the "
                "right **Client**, or fix **Parent agreement** if the document sits in the wrong contract family."))
        elif match := _SEVERAL_CLIENTS.fullmatch(reason):
            codes = [c.strip() for c in match["c"].split(",") if c.strip()]
            written = _text(rv.row.get("client_name"))
            out.append(Concern(
                category, "The client name matches more than one client", "its client name matches more than one client",
                (Finding(("The name " + (f"**{md(written)}** " if written else "")
                          + f"matches {len(codes)} registered clients: " + ", ".join(_client(doc, c) for c in codes)
                          + "."), page=1),),
                "Pick the right client in **Client**."))
        elif match := _PARENT_CLIENT.fullmatch(reason):
            out.append(Concern(
                category, "The chosen parent belongs to another client", "its parent agreement belongs to another client",
                (Finding(f"A reviewer set its parent agreement to {_name(doc, doc.state.current)}, which belongs to "
                         f"{_client(doc, match['c'])}, but this document's client is "
                         f"**{md(rv.doc['client_label'])}**."),),
                "A contract family has one client. Check **Parent agreement** and **Client**, and correct whichever is "
                "wrong."))
        else:
            out.append(_unknown("client", reason))
    return out


def _links(doc: _Doc, reasons: list[str]) -> list[Concern]:
    out = []
    for reason in reasons:
        if _AMBIGUOUS.fullmatch(reason):
            out.append(_ambiguous(doc))
        elif _CYCLE.fullmatch(reason):
            out.append(_cycle(doc))
        elif match := _OTHER_FAMILY.fullmatch(reason):
            out.append(_other_family(doc, [c.strip() for c in match["c"].split(",")]))
        else:
            out.append(_unknown("link", reason))
    return out


def _ambiguous(doc: _Doc) -> Concern:
    links = doc.links
    rows = links[links["status"].eq(data.LINK_AMBIGUOUS)].sort_values("is_parent_link", ascending=False)
    findings, picked = [], None
    if len(rows):
        link = rows.iloc[0]
        text, quote, page = _cited(link)
        findings.append(Finding(text + ".", quote=quote, page=page))
        picked = link["to_document_id"] if isinstance(link["to_document_id"], str) else None
        fit = _FIT.fullmatch(str(link["link_reason"] or ""))
        score = _percent(link["link_confidence"])
        detail = [part for part in (f"{score} match" if score else None,
                                    f"matched on {md(fit['why'])}" if fit else None) if part]
        fits = f"{fit['n']} uploaded agreements fit" if fit else "More than one uploaded agreement fits"
        if picked:
            findings.append(Finding(f"{fits} this citation about equally. The closest was picked automatically: "
                                    f"{_name(doc, picked)}" + (f" ({', '.join(detail)})" if detail else "") + "."))
        else:
            findings.append(Finding(f"{fits} this citation about equally."))
    else:
        findings.append(Finding("More than one uploaded agreement fits the parent agreement it cites."))
    action = (f"Check that {_name(doc, picked)} is the agreement the document cites. If it is, nothing needs "
              "changing; otherwise pick the right one in **Parent agreement**." if picked
              else "Pick the agreement the document cites in **Parent agreement**.")
    return Concern(_category("link"), "More than one agreement fits the cited parent",
                   "more than one agreement fits its cited parent", tuple(findings), action)


def _cycle(doc: _Doc) -> Concern:
    links, below = doc.links, _descendants(doc.dataset.docs, doc.rv.doc)
    candidates = links[~links["is_parent_link"] & links["status"].eq(data.LINK_MATCHED)
                       & links["relationship"].isin(PARENT_RELATIONSHIPS) & links["to_document_id"].isin(below)]
    candidates = candidates.drop_duplicates("to_document_id")
    findings = []
    for _, link in candidates.head(3).iterrows():
        text, quote, page = _cited(link)
        score = _percent(link["link_confidence"])
        findings.append(Finding(
            f"{text}, which matches {_name(doc, link['to_document_id'])}" + (f" ({score} match)" if score else "")
            + ", but that agreement already sits under this one in its contract family, so linking them would make "
              "a loop.", quote=quote, page=page))
    if not findings:
        findings.append(Finding("The agreement it cites already sits under this one in its contract family, so "
                                "linking them would make a loop."))
    if doc.state.current is None:
        findings.append(Finding("So it has no parent agreement now."))
    first = candidates["to_document_id"].iloc[0] if len(candidates) else None
    action = ("Decide which agreement is the parent. "
              + (f"If it is {_name(doc, first)}, that agreement's own parent link is wrong: select it in the document "
                 "list and fix its **Parent agreement** first. " if first else "")
              + "Otherwise pick the right **Parent agreement** here, or **No parent** if this is the top agreement of "
                "its family.")
    return Concern(_category("link"), "The matching parent would create a loop",
                   "its matching parent would create a loop", tuple(findings), action)


def _other_family(doc: _Doc, codes: list[str]) -> Concern:
    links = doc.links
    candidates = links[~links["is_parent_link"] & links["status"].eq(data.LINK_MATCHED)
                       & links["relationship"].isin(PARENT_RELATIONSHIPS)].drop_duplicates("to_document_id")
    findings = []
    for _, link in candidates.head(3).iterrows():
        text, quote, page = _cited(link)
        findings.append(Finding(f"{text}, which matches {_name(doc, link['to_document_id'])}.", quote=quote,
                                page=page))
    owners = ", ".join(_client(doc, c) for c in codes if c)
    findings.append(Finding(f"The matching agreement's contract family belongs to {owners or 'another client'}, and "
                            "a contract family has one client, so it was not linked."))
    if doc.state.current is None:
        findings.append(Finding("So it has no parent agreement now."))
    return Concern(_category("link"), "The matching parent belongs to another client",
                   "its matching parent belongs to another client", tuple(findings),
                   "If this document's client is wrong, correct **Client**. If the parent is wrong, pick the right "
                   "**Parent agreement**, or **No parent** if it has none.")


def _missing(doc: _Doc, reasons: list[str]) -> list[Concern]:
    rv, state = doc.rv, doc.state
    names = list(dict.fromkeys(r for r in reasons if _FIELD_NAME.fullmatch(r)))
    out = [_unknown("missing", r) for r in reasons if not _FIELD_NAME.fullmatch(r)]
    if not names:
        return out
    findings = []
    for name in names:
        view = doc.views.get(name)
        spec = view.spec if view is not None else _spec(rv, name)
        label = md(_label(doc, name))
        if view is not None and view.source == "MANUAL":
            text = f"**{label}** was cleared by a reviewer."
        else:
            text = f"**{label}** was not found in the pages the AI read"
            if spec is not None and spec.inherit:
                text += (f", nor in its parent agreement {_name(doc, state.current)}" if state.current
                         else ", and there is no parent agreement to take it from")
            text += "."
        findings.append(Finding(text, help=(spec.description or None) if spec is not None else None))
    if len(names) == 1:
        label = md(_label(doc, names[0]))
        headline, phrase = f"{label} is missing", f"the {_lower(label)} is missing"
        action = (f"Find the value in the document and enter it in **{label}**. If the document doesn't state it, "
                  "leave it empty: you can still approve.")
    else:
        headline = phrase = f"{len(names)} required fields are missing"
        action = ("Find each value in the document and enter it in the schema (**Needs attention** lists them). If the "
                  "document doesn't state one, leave it empty: you can still approve.")
    out.insert(0, Concern(_category("missing"), headline, phrase, tuple(findings), action,
                          note=f"How it was read: {_lower(md(review.scope_text(rv)))}."))
    return out


def _fields(doc: _Doc, reasons: list[str]) -> list[Concern]:
    rv = doc.rv
    low: dict[str, str] = {}
    unverified: set[str] = set()
    order: list[str] = []
    ignored: list[re.Match[str]] = []
    rest: list[str] = []
    for reason in reasons:
        if match := _LOW_FIELD.fullmatch(reason):
            low[match["f"]] = match["c"]
            order.append(match["f"])
        elif match := _UNVERIFIED.fullmatch(reason):
            unverified.add(match["f"])
            order.append(match["f"])
        elif match := _IGNORED.fullmatch(reason):
            ignored.append(match)
        else:
            rest.append(reason)
    names = list(dict.fromkeys(order))
    findings = []
    for name in names:
        view = doc.views.get(name)
        label = md(_label(doc, name))
        value = review.display_value(view.spec, view.value) if view is not None else ""
        text = f"**{label}** was read" + (f" as “{md(data.truncate(value, VALUE_LIMIT))}”" if value else "")
        percent = _percent(low.get(name))
        where = f" of page {view.page}" if view is not None and view.page else ""
        if name in low:
            text += (f" with **{percent}** confidence, below the {rv.min_confidence:.0%} needed" if percent
                     else " with low confidence")
            text += f", and its quote was not found in the text{where}." if name in unverified else "."
        else:
            text += f", but its quote was not found in the text{where}."
        evidence = view is not None and view.has_evidence(rv.doc_id)
        findings.append(Finding(text, quote=_quote(view.quote) if view is not None else None,
                                page=view.page if evidence and view is not None else None,
                                field=name if evidence else None))
    for match in ignored:
        why = match["why"].strip()
        found = _FOUND_ON.search(why)
        text = (f"The AI named the client **{md(match['n'])}**, but the name was ignored because it "
                f"{'was' if why.startswith('found') else 'is'} {md(why)}.")
        if found:
            text += " The client is read only from page 1 or the document's introduction."
        findings.append(Finding(text, page=int(found["p"]) if found else None))
    findings += [Finding(md(data.parse_reason(f"field: {r}")[2])) for r in rest]

    count = len(names) + len(ignored) + len(rest)
    if count == 1 and names:
        name = names[0]
        label = md(_label(doc, name))
        headline = (f"{label} may be wrong" if name in low and name in unverified
                    else f"{label} was read with low confidence" if name in low
                    else f"The quote for the {_lower(label)} was not found in the text")
        phrase = f"the {_lower(label)} may be wrong"
    elif count == 1 and ignored:
        headline, phrase = "The client name it found was ignored", "the client name it found was ignored"
    elif count == 1:
        return [_unknown("field", rest[0])]
    else:
        headline, phrase = f"{count} values need checking against their evidence", f"{count} values may be wrong"
    actions = []
    if names:
        actions.append(("Compare the value with its quote" if len(names) == 1 else "Compare each value with its quote")
                       + " (the page link shows it in the document) and correct it in the schema if it's wrong; if "
                         "it's right, nothing needs changing.")
    if ignored:
        actions.append("If the document names the client on page 1 or in its introduction, pick it in **Client** or "
                       "enter it in **Client name as written**.")
    if rest:
        actions.append(_category("field").action)
    return [Concern(_category("field"), headline, phrase, tuple(findings), " ".join(actions))]


def _reviewer(doc: _Doc) -> Concern:
    rv = doc.rv
    decision = str(rv.doc["decision"])
    name = _text(rv.doc["reviewer"])
    who = f"**{md(name)}**" if name else "A reviewer"
    when = local_time(rv.doc["decided_at"], doc.tz)
    rows = review.history(doc.dataset.decisions, rv.doc)
    rows = rows[rows["decision"].eq(decision)]
    latest = rows.iloc[0] if len(rows) else None
    comment = _text(latest["comment"]) if latest is not None else None
    if decision == "CORRECTED":
        changes = list(latest["changes"]) if latest is not None else []
        labels = list(dict.fromkeys(_CHANGE_LABELS.get(str(c.get("field_name"))) or _label(doc, str(c.get("field_name")))
                                    for c in changes))
        text = (f"{who} saved {_plural(len(labels), 'correction')} on {when}: {', '.join(md(x) for x in labels)}."
                if labels else f"{who} saved corrections on {when}.")
        headline, phrase = "Corrections are waiting for approval", "a reviewer's corrections await approval"
        action = ("Check the values marked **Reviewer** in the schema against the document, then approve it to finish "
                  "the review, or reject it.")
    elif decision == "REOPENED":
        text = f"{who} reopened the review on {when}."
        headline, phrase = "A reviewer reopened the review", "a reviewer reopened it"
        action = ("Check what the comment points to, then approve or reject the document." if comment
                  else "Check the document again, then approve or reject it.")
    else:
        text = f"{who} asked on {when} for the file to be extracted again."
        headline, phrase = "Re-extraction was requested", "a reviewer asked for it to be extracted again"
        action = "Select **Request re-extraction** to process the file again, or approve or reject it as it is."
    findings = [Finding(text)]
    if comment:
        findings.append(Finding(f"Their comment: _{md(data.truncate(comment, NOTE_LIMIT))}_"))
    return Concern(_category("reviewer"), headline, phrase, tuple(findings), action)


def _other(reasons: list[str]) -> Concern:
    category = data.OTHER_CATEGORY
    details = [md(data.parse_reason(r)[2]) for r in reasons]
    headline = details[0] if len(details) == 1 else f"{len(details)} other checks were raised"
    return Concern(category, headline, "another check flagged it", tuple(Finding(d) for d in details),
                   category.action)


# review_reasons prefix -> its explanations, in data.REVIEW_CATEGORIES order (most severe first)
_BUILDERS: dict[str, Callable[[_Doc, list[str]], list[Concern]]] = {
    "processing": _processing,
    "classification": _classification,
    "client": _clients,
    "link": _links,
    "missing": _missing,
    "field": _fields,
}
