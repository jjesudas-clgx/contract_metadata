"""Table schemas + LLM response schemas, generated from the side configs.

One document table per side, one row per uploaded file. Column groups:
  1. file / provenance + client   2. classification   3. Job Aid fields (one column per field)
  4. identifiers            5. field provenance + review    6. run metadata
Relationships are not document columns. Three tables shared by both sides hold them:
  clients                 the companies Cotality contracts with; every document, link and tree belongs to one
  document_relationships  the edges: one row per link (every citation, matched or not, and every parent link)
  document_hierarchy      the trees: one row per document with its parent, root, depth and root-first ancestor path
  review_decisions        the reviewers' audit trail: one row per decision made in the UI's Human review page
Contract trees are per client: a family has one client and documents of different clients are never linked.
"""
from __future__ import annotations

from .clients import CLIENT_NAME_SOURCES
from .config import SideConfig

CLIENT_TABLE = "clients"
RELATIONSHIP_TABLE = "document_relationships"
HIERARCHY_TABLE = "document_hierarchy"
REVIEW_TABLE = "review_decisions"
REVIEW_DECISIONS = ["APPROVED", "REJECTED", "CORRECTED", "REEXTRACT_REQUESTED", "REOPENED"]
EXECUTION_STATUSES = ["FULLY_EXECUTED", "PARTIALLY_SIGNED", "UNSIGNED", "UNKNOWN"]
PROVENANCE_SOURCES = ["DOCUMENT", "INHERITED", "DEFAULT", "NOT_FOUND", "NOT_APPLICABLE", "CLASSIFICATION", "MANUAL"]

_BQ_SCALAR = {"string": "STRING", "date": "DATE", "integer": "INT64", "number": "NUMERIC", "boolean": "BOOL"}
_JSON_TYPE = {"STRING": "STRING", "DATE": "DATE", "INT64": "INTEGER", "NUMERIC": "NUMERIC", "BOOL": "BOOLEAN",
              "FLOAT64": "FLOAT", "TIMESTAMP": "TIMESTAMP", "STRUCT": "RECORD"}
_GEMINI_SCALAR = {"string": "STRING", "date": "STRING", "integer": "INTEGER", "number": "NUMBER", "boolean": "BOOLEAN"}


def col(name, type_, description="", mode="NULLABLE", fields=None):
    return {"name": name, "type": type_, "mode": mode, "description": description, "fields": fields or []}


def _common_head(counterparty_source: str, party: str) -> list[dict]:
    return [
        # 1. file / provenance + client
        col("document_id", "STRING", "Primary key: UUIDv5 of '<side>/<file_name>' (uuid5(NAMESPACE_URL, ...)), so the same "
            "file always updates the same row, wherever the input folder is.", "REQUIRED"),
        col("client_id", "STRING", f"The client the document belongs to: the company Cotality contracts with (the "
            f"{party}). Key of the clients table. Set by the linker from client_name (see client_match). Every document "
            "of a contract family gets the same client and the linker never links documents of different clients; only "
            "a reviewer's MANUAL client or parent link can break this (a MANUAL parent of another client is flagged for "
            "review). NULL when neither the document nor its family names a client."),
        col("client_name", "STRING", "The client's legal name exactly as the document writes it, from the parties clause "
            "of its introduction (the first paragraph: on page 1, or on a later page after a cover page or e-signature "
            "certificate), otherwise from the opening block of page 1 (see client_name_source). Never taken from "
            "signature blocks, notice addresses, pages after the introduction or the folder. NULL when neither names "
            "the client."),
        col("client_name_source", "STRING", "Where client_name was found: PARTIES_CLAUSE (the parties clause of the "
            "introduction) | OPENING_BLOCK (letterhead, company name or a labelled field such as 'Customer:' at the "
            "top of page 1; used when the introduction has no parties clause or names the client only by role) | "
            "NULL (no name)."),
        col("client_match", "STRING", "How client_id was set: REGISTRY (client_name, or a former or d/b/a name it states, "
            "matches a client in config/clients.json) | AUTO (an unregistered name: the pipeline created the client) | "
            "FAMILY (no usable client_name, or a different one: the client of the document's contract family) | MANUAL "
            "(set by a reviewer; kept on relink and re-extraction; client_id NULL = no client) | NULL (no client)."),
        col("file_name", "STRING", "Path of the file relative to the side's input folder."),
        col("gcs_uri", "STRING", "URI of the original file (file:/// for local input)."),
        col("file_type", "STRING", "The format, detected from the file's content: pdf | docx | doc | msg (an Outlook "
            "email, read with its attachments) | tiff | png | jpeg | gif | bmp | webp (an image: a scanned page per "
            "frame)."),
        col("file_size_bytes", "INT64", "Size of the uploaded file in bytes."),
        col("page_count", "INT64", "Pages of the original file (a legacy .doc is converted to PDF first). A .docx counts "
            "as 1 page because Word files have no fixed pages. An Outlook email counts the pages of its text and of its "
            "attachments; an image counts a page per frame (only a TIFF has several). First-page runs (prompt_version "
            "'*-first-page-*') read page 1 only, or from v4 up to the introduction when it starts on a later page (e.g. "
            "after a cover page); an email's first-page run reads its own pages and its attachments up to the "
            "introduction (at least their first page)."),
        col("ocr_used", "BOOL", "True when one or more pages were scans (no text layer, or a page image under only the "
            "text an e-signature tool adds) and Gemini read the page images (or a Gemini transcription of them, for "
            "scans too large to attach)."),
        col("uploaded_at", "TIMESTAMP", "Last-modified time of the original file."),
        col("first_page_text", "STRING", "Text of page 1 (classification audit and version matching)."),
        col("document_text_uri", "STRING", "gs:// URI of the page-tagged text extracted by the cloud pipeline; NULL for "
            "local runs."),
        # 2. classification
        col("document_type", "STRING", "Classification code from the config enum (e.g. MSA, SOW, AMENDMENT). A reviewer's "
            "correction has a field_provenance entry document_type with source MANUAL and is kept on relink and "
            "re-extraction."),
        col("document_subtype", "STRING", "Finer free-text type from the classifier (e.g. Amended and Restated SOW)."),
        col("classification_confidence", "FLOAT64", "Classifier confidence (0-1). A low value adds a classification: "
            "review reason."),
        col("classification_reason", "STRING", "The classifier's short explanation of document_type."),
        col("execution_status", "STRING", "FULLY_EXECUTED | PARTIALLY_SIGNED | UNSIGNED | UNKNOWN"),
        col("counterparty_key", "STRING", f"Normalised {counterparty_source}: lower case, without legal suffixes or d/b/a "
            "names (e.g. 'Guy Carpenter & Company, LLC' -> 'guy carpenter'). Used for clustering and relationship matching."),
        col("counterparty_aliases", "STRING", "Other names of the same counterparty, normalised like counterparty_key: "
            "former, d/b/a and predecessor names stated on page 1 or in the counterparty or legal entity name (e.g. "
            "'united shore financial services' for United Wholesale Mortgage, LLC f/k/a United Shore Financial "
            "Services, LLC). Recomputed by the linker; documents of renamed counterparties are matched through it.",
            "REPEATED"),
    ]


def _identifier_cols() -> list[dict]:
    id_fields = [
        col("agreement_numbers", "STRING", "Agreement, Salesforce AR and legacy license numbers from the file name and "
            "text (e.g. 00137796.0, 10341.01), plus agreement_id on the sell side.", "REPEATED"),
        col("docusign_envelope_ids", "STRING", "DocuSign envelope ids (upper case).", "REPEATED"),
        col("template_ids", "STRING", "Conga template ids (CLv...), plus template_id on the sell side. Not used for "
            "linking: templates are shared across customers.", "REPEATED"),
        col("other_ids", "STRING", "Other reference numbers, e.g. ServiceNow SR numbers and Adobe Sign document refs.",
            "REPEATED"),
    ]
    return [col("identifiers", "STRUCT", "Identifiers found in the document (AR numbers, DocuSign envelopes, Conga "
                "templates). The linker matches citations and envelopes on them.", fields=id_fields)]


def _tail_cols() -> list[dict]:
    prov_fields = [
        col("field_name", "STRING", "The Job Aid column this entry describes."),
        col("source", "STRING", "DOCUMENT | INHERITED | DEFAULT | NOT_FOUND | NOT_APPLICABLE | CLASSIFICATION | MANUAL "
                                "(MANUAL = reviewer correction; kept on relink and re-extraction)"),
        col("source_document_id", "STRING", "Document the value came from (differs from document_id when INHERITED)."),
        col("page", "INT64", "Page of the evidence (1-based)."),
        col("evidence_quote", "STRING", "Verbatim text from the source document that supports the value."),
        col("confidence", "FLOAT64", "Confidence in the value (0-1); copied from the source document when INHERITED."),
        col("quote_verified", "BOOL", "Evidence quote found in the text layer: verbatim ignoring whitespace/case/punctuation, "
                                      "or its words in order with small gaps (table columns interleaved by the text layer)."),
    ]
    return [
        col("field_provenance", "STRUCT", "One entry per Job Aid field, plus client_name (and document_type when a "
            "reviewer corrected it): where the value came from and the evidence.", "REPEATED", prov_fields),
        col("extraction_confidence", "FLOAT64", "Mean confidence of the fields found in the document."),
        col("needs_review", "BOOL", "True when review_reasons is not empty or processing failed."),
        col("review_reasons", "STRING", "Why the row needs review, one entry per reason, each starting with "
            "classification:, client:, field:, missing:, link: or processing:.", "REPEATED"),
        col("pipeline_version", "STRING", "Version of the pipeline code that produced the row."),
        col("model_name", "STRING", "Gemini models used: <classification model>+<extraction model>."),
        col("prompt_version", "STRING", "Version of the classification, extraction and Job Aid metadata prompts, the "
            "pages read and the field set, e.g. v5-first-page-all."),
        col("processing_status", "STRING", "SUCCESS | FAILED"),
        col("error_message", "STRING", "Why processing failed (processing_status = FAILED); NULL otherwise."),
        col("extracted_at", "TIMESTAMP", "When stage 1 classified and extracted the file."),
        col("row_updated_at", "TIMESTAMP", "When the linker last wrote the row: a new result, or a change from relinking "
            "(e.g. a newly inherited value)."),
    ]


def field_column(f) -> dict:
    desc = f"Job Aid #{f.no} {f.label} [{f.scope}{', inherits from parent' if f.inherit else ''}"
    desc += f"{', default ' + str(f.default) if f.default is not None else ''}"
    desc += f"{', system of record: ' + f.source_system if f.source_system else ''}]. {f.description}"
    if f.type in _BQ_SCALAR:
        return col(f.name, _BQ_SCALAR[f.type], desc)
    if f.type == "string_list":
        return col(f.name, "STRING", desc, "REPEATED")
    notes = dict(f.struct_field_descriptions)
    sub = [col(n, _BQ_SCALAR[t], notes.get(n, "")) for n, t in f.struct_fields]
    return col(f.name, "STRUCT", desc, "REPEATED" if f.type == "struct_list" else "NULLABLE", sub)


def table_columns(cfg: SideConfig) -> list[dict]:
    source = cfg.counterparty_field
    if cfg.counterparty_fallback_field:
        source += f" (or {cfg.counterparty_fallback_field} when empty)"
    party = {"seller": "customer", "vendor": "supplier"}.get(cfg.side, "counterparty")
    return _common_head(source, party) + [field_column(f) for f in cfg.fields] + _identifier_cols() + _tail_cols()


def relationship_columns() -> list[dict]:
    """document_relationships: one row per link, for both sides. Rewritten by the linker, except MANUAL parent links,
    which reviewers write here and the linker keeps."""
    citation = "Citations only (NULL otherwise): "
    return [
        col("relationship_id", "STRING", "<side>:<from_document_id>:citation:<n> for the n-th citation, or "
            "<side>:<from_document_id>:parent for a parent found without a citation (envelope, version) or set by a "
            "reviewer (MANUAL).", "REQUIRED"),
        col("side", "STRING", "seller | vendor: the document table both documents are in.", "REQUIRED"),
        col("client_id", "STRING", "The client of the link (clients.client_id): the from-document's client, or the "
            "to-document's when the from-document has none. The linker never links documents of different clients; a "
            "reviewer's MANUAL parent of another client is kept and flagged for review. NULL when neither document has "
            "a client."),
        col("from_document_id", "STRING", "The document that has the relationship (the amendment, SOW, draft, ...).", "REQUIRED"),
        col("from_file_name", "STRING", "file_name of the from-document."),
        col("from_document_type", "STRING", "document_type of the from-document."),
        col("relationship", "STRING", "from --relationship--> to: AMENDS | AMENDS_AND_RESTATES | RENEWS | TERMINATES | "
            "ADDENDUM_TO | ISSUED_UNDER | VERSION_OF | RELATED_TO"),
        col("to_document_id", "STRING", "The related document. NULL when the cited agreement has not been uploaded (UNMATCHED)."),
        col("to_file_name", "STRING", "file_name of the to-document (copied in, so most questions need no join)."),
        col("to_document_type", "STRING", "document_type of the to-document."),
        col("is_parent_link", "BOOL", "True for the one link chosen as the from-document's parent "
            "(document_hierarchy.parent_document_id). At most one per document."),
        col("link_method", "STRING", "REFERENCE_MATCH (a citation in the text) | ENVELOPE | VERSION_MATCH | MANUAL (a "
            "reviewer's parent link, kept by the linker; to_document_id NULL = the document has no parent)"),
        col("match_status", "STRING", citation + "MATCHED | AMBIGUOUS (more than one document fits; the best is used) | "
            "UNMATCHED (not uploaded yet; matched automatically when it arrives)."),
        col("link_confidence", "FLOAT64", "Strength of the link (0-1): the citation match score (0.5 or more to match), the "
            "first-page similarity for VERSION_MATCH, 0.75 or 0.8 for ENVELOPE, as entered for MANUAL. NULL when "
            "UNMATCHED."),
        col("link_reason", "STRING", "Evidence that matched, or why nothing matched."),
        col("citation_index", "INT64", citation + "position of the citation in the from-document (0-based). Citation rows "
            "are the stored copy of what a document cites; the linker re-matches them on every run."),
        col("referenced_document_type", "STRING", citation + "how the from-document describes the cited agreement."),
        col("referenced_title", "STRING", citation + "title of the cited agreement as written."),
        col("referenced_date", "DATE", citation + "date the from-document gives for the cited agreement."),
        col("referenced_identifier", "STRING", citation + "number of the cited agreement (agreement, SOW or license "
            "number) as written."),
        col("evidence_quote", "STRING", citation + "text in the from-document that states the relationship."),
        col("evidence_page", "INT64", citation + "page of evidence_quote (1-based)."),
        col("linked_at", "TIMESTAMP", "When the linker last changed this row."),
    ]


def hierarchy_columns() -> list[dict]:
    """document_hierarchy: one row per document, for both sides: its place in its contract tree. Derived by the linker
    from the parent links, so a whole tree (any depth) is queried without recursive SQL."""
    return [
        col("document_id", "STRING", "The document (document_id in the side's document table).", "REQUIRED"),
        col("side", "STRING", "seller | vendor", "REQUIRED"),
        col("client_id", "STRING", "The document's client (clients.client_id, copied in). One client per contract family: "
            "every document of a tree has the client of the tree, unless a reviewer set another client (client_match "
            "MANUAL) or a parent of another client (link_method MANUAL; flagged for review)."),
        col("file_name", "STRING", "file_name of the document (copied in)."),
        col("document_type", "STRING", "document_type of the document (copied in)."),
        col("root_document_id", "STRING", "Top of the tree; identifies the contract family (the same for the root and all "
            "its descendants). A standalone document is its own root.", "REQUIRED"),
        col("parent_document_id", "STRING", "Immediate parent: to_document_id of this document's is_parent_link row in "
            "document_relationships. NULL for a root or standalone document."),
        col("parent_relationship", "STRING", "This document --relationship--> parent: AMENDS | AMENDS_AND_RESTATES | "
            "RENEWS | TERMINATES | ADDENDUM_TO | ISSUED_UNDER | VERSION_OF"),
        col("depth", "INT64", "0 = root or standalone, 1 = child of the root, 2 = grandchild, ..."),
        col("ancestor_document_ids", "STRING", "Root-first path from the root down to the parent (the document itself "
            "excluded). Descendants of X: WHERE X IN UNNEST(ancestor_document_ids).", "REPEATED"),
        col("family_role", "STRING", "STANDALONE (no parent, no children) | ROOT (no parent, has children) | CHILD"),
        col("family_size", "INT64", "Number of documents with this root_document_id."),
        col("is_latest_version", "BOOL", "False for an earlier copy (draft, partially signed) superseded by a later version."),
        col("superseded_by_document_id", "STRING", "The latest copy of the same document when is_latest_version is false."),
        col("updated_at", "TIMESTAMP", "When the linker last changed this row."),
    ]


def client_columns() -> list[dict]:
    """clients: one row per client, for both sides. Written by the pipeline after each link run from
    config/clients.json and the clients the documents name."""
    return [
        col("client_id", "STRING", "Primary key. A registered client keeps the UUID given in config/clients.json; a "
            "client created from an unregistered name gets UUIDv5 of 'client/<normalised name>' "
            "(uuid5(NAMESPACE_URL, ...)), so the same name always gets the same id, also after it is registered.",
            "REQUIRED"),
        col("client_code", "STRING", "Short readable code, e.g. UWM, JPMORGAN_CHASE, NTT_DATA. An unregistered client's "
            "code is its normalised name in upper case (e.g. BRIGHT_AV)."),
        col("client_name", "STRING", "Legal name: as registered in config/clients.json, else the name most of the "
            "client's documents use."),
        col("registered", "BOOL", "True for clients in config/clients.json. False for a client the pipeline created "
            "from an unregistered name; register it by adding it to config/clients.json with this client_id."),
        col("name_aliases", "STRING", "Normalised names (lower case, without punctuation and legal suffixes) that "
            "resolve to this client; a trailing * also matches every name that starts with it.", "REPEATED"),
        col("updated_at", "TIMESTAMP", "When the pipeline last changed this row."),
    ]


def review_decision_columns() -> list[dict]:
    """review_decisions: one row per reviewer decision, for both sides; an append-only audit trail written by the UI's
    Human review page. The corrections themselves are in the document and relationship tables as MANUAL values."""
    change_fields = [
        col("field_name", "STRING", "What changed: a Job Aid column, client_name, client_id, document_type, "
            "parent_document_id or parent_relationship."),
        col("old_value", "STRING", "Value before the change, as text (JSON for lists and structs); NULL when empty."),
        col("new_value", "STRING", "Value after the change, as text (JSON for lists and structs); NULL when cleared, "
            "'(automatic)' when the reviewer handed client_id or the parent back to the linker."),
    ]
    return [
        col("decision_id", "STRING", "Primary key: UUIDv4 of the decision.", "REQUIRED"),
        col("side", "STRING", "seller | vendor: the document table of the document.", "REQUIRED"),
        col("document_id", "STRING", "The reviewed document (document_id in the side's document table).", "REQUIRED"),
        col("client_id", "STRING", "The document's client after the decision (clients.client_id, copied in)."),
        col("file_name", "STRING", "file_name of the document (copied in)."),
        col("decision", "STRING", "APPROVED (the metadata is correct, after the corrections in changes) | REJECTED (not "
            "usable as extracted; see comment) | CORRECTED (corrections saved, review not finished) | REEXTRACT_REQUESTED "
            "(the file should be extracted again) | REOPENED (back to the review queue). The latest decision sets the "
            "document's review status in the UI until the file is extracted again.", "REQUIRED"),
        col("reviewer", "STRING", "Who decided: the signed-in user's email, else the account running the UI."),
        col("comment", "STRING", "The reviewer's note; required for REJECTED."),
        col("changes", "STRUCT", "Corrections saved with the decision, one entry per changed value. They are written to "
            "the document tables as MANUAL values (field_provenance.source, client_match, link_method).", "REPEATED",
            change_fields),
        col("extracted_at", "TIMESTAMP", "extracted_at of the document when it was reviewed: the extraction the decision "
            "is about."),
        col("decided_at", "TIMESTAMP", "When the decision was recorded.", "REQUIRED"),
    ]


# ---------------------------------------------------------------- BigQuery API schemas
def _api_schema(cols: list[dict]) -> list[dict]:
    def conv(c):
        out = {"name": c["name"], "type": _JSON_TYPE[c["type"]], "mode": c["mode"]}
        if c["description"]:
            out["description"] = c["description"][:1024]
        if c["fields"]:
            out["fields"] = [conv(s) for s in c["fields"]]
        return out
    return [conv(c) for c in cols]


def bq_json_schema(cfg: SideConfig) -> list[dict]:
    """Schema in the BigQuery API JSON format (used for the staging-table load job)."""
    return _api_schema(table_columns(cfg))


def relationship_json_schema() -> list[dict]:
    return _api_schema(relationship_columns())


def hierarchy_json_schema() -> list[dict]:
    return _api_schema(hierarchy_columns())


def client_json_schema() -> list[dict]:
    return _api_schema(client_columns())


def review_decision_json_schema() -> list[dict]:
    return _api_schema(review_decision_columns())


# ---------------------------------------------------------------- LLM response schemas (Gemini format; llm.to_json_schema converts)
def classification_response_schema(cfg: SideConfig) -> dict:
    return {
        "type": "OBJECT",
        "properties": {
            "document_type": {"type": "STRING", "enum": cfg.doc_type_codes},
            "document_subtype": {"type": "STRING", "nullable": True},
            "confidence": {"type": "NUMBER"},
            "reason": {"type": "STRING"},
        },
        "required": ["document_type", "confidence", "reason"],
    }


def _gemini_value(f) -> dict:
    if f.type in _GEMINI_SCALAR:
        s = {"type": _GEMINI_SCALAR[f.type], "nullable": True}
        if f.type == "date":
            s["description"] = "YYYY-MM-DD"
        return s
    if f.type == "string_list":
        return {"type": "ARRAY", "items": {"type": "STRING"}, "nullable": True}
    obj = {"type": "OBJECT", "properties": {n: {"type": _GEMINI_SCALAR[t], "nullable": True} for n, t in f.struct_fields}}
    return {"type": "ARRAY", "items": obj, "nullable": True} if f.type == "struct_list" else {**obj, "nullable": True}


def extraction_response_schema(cfg: SideConfig) -> dict:
    extract_fields = cfg.extraction_fields()
    field_props = {
        f.name: {
            "type": "OBJECT",
            "properties": {
                "value": _gemini_value(f),
                "page": {"type": "INTEGER", "nullable": True},
                "quote": {"type": "STRING", "nullable": True},
                "confidence": {"type": "NUMBER"},
            },
            "required": ["value", "confidence"],
        }
        for f in extract_fields
    }
    ref_rels = [r for r in cfg.relationship_types if r != "VERSION_OF"]
    return {
        "type": "OBJECT",
        "properties": {
            "client": {
                "type": "OBJECT",
                "properties": {
                    "name": {"type": "STRING", "nullable": True},
                    "source": {"type": "STRING", "enum": CLIENT_NAME_SOURCES, "nullable": True},
                    "page": {"type": "INTEGER", "nullable": True},
                    "quote": {"type": "STRING", "nullable": True},
                    "confidence": {"type": "NUMBER"},
                },
                "required": ["name", "source", "confidence"],
            },
            "fields": {"type": "OBJECT", "properties": field_props, "required": [f.name for f in extract_fields]},
            "execution_status": {"type": "STRING", "enum": EXECUTION_STATUSES},
            "identifiers": {
                "type": "OBJECT",
                "properties": {k: {"type": "ARRAY", "items": {"type": "STRING"}}
                               for k in ("agreement_numbers", "docusign_envelope_ids", "template_ids", "other_ids")},
            },
            "cited_references": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "relationship": {"type": "STRING", "enum": ref_rels},
                        "referenced_document_type": {"type": "STRING", "enum": cfg.doc_type_codes, "nullable": True},
                        "referenced_title": {"type": "STRING", "nullable": True},
                        "referenced_date": {"type": "STRING", "nullable": True, "description": "YYYY-MM-DD"},
                        "referenced_identifier": {"type": "STRING", "nullable": True},
                        "evidence_quote": {"type": "STRING"},
                        "page": {"type": "INTEGER", "nullable": True},
                    },
                    "required": ["relationship", "evidence_quote"],
                },
            },
        },
        "required": ["client", "fields", "execution_status", "identifiers", "cited_references"],
    }
