"""Tests of the Contract changes comparison (ui/core/changes.py), on synthetic documents and stored rows."""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))

from core import ai_changes, changes, data  # noqa: E402


def doc(doc_id: str, name: str, doc_type: str = "SOW", effective: date | None = None, *, side: str = "seller",
        client: str = "c1", parent: str | None = None, latest: bool = True, status: str = "SUCCESS") -> dict:
    return {
        "document_id": doc_id, "side": side, "client_id": client, "client_label": "Acme", "document_type": doc_type,
        "type_label": doc_type, "processing_status": status, "agreement_effective_date": effective,
        "fully_executed_date": None, "uploaded_at": pd.Timestamp("2024-06-01", tz="UTC"),
        "row_updated_at": "2024-06-01T00:00:00", "is_latest_version": latest, "parent_document_id": parent,
        "display_name": name,
    }


def rel(rel_id: str, source: str, target: str, relationship: str, *, parent: bool = True,
        status: str = data.LINK_MATCHED, confidence: float = 0.9) -> dict:
    return {
        "relationship_id": rel_id, "side": "seller", "from_document_id": source, "to_document_id": target,
        "relationship": relationship, "is_parent_link": parent, "link_confidence": confidence, "status": status,
        "relationship_label": data.RELATIONSHIP_LABELS[relationship], "method_label": "Cited in the document",
    }


def docs_frame(*rows: dict) -> pd.DataFrame:
    return pd.DataFrame(list(rows))


def rels_frame(*rows: dict) -> pd.DataFrame:
    columns = ["relationship_id", "side", "from_document_id", "to_document_id", "relationship", "is_parent_link",
               "link_confidence", "status", "relationship_label", "method_label"]
    return pd.DataFrame(list(rows), columns=columns)


def stored(doc_type: str = "SOW", **values) -> dict:
    """A stored row whose values were all extracted from the document, with evidence on page 2."""
    prov = [{"field_name": name, "source": "DOCUMENT", "page": 2, "evidence_quote": f"quote of {name}"}
            for name in values if name != "execution_status"]
    return {"document_type": doc_type, "field_provenance": prov, **values}


@pytest.fixture(scope="module")
def seller():
    from core import review
    return review.side_config("seller")


def test_sow_1_updated_to_sow_2_shows_the_version_relationship():
    docs = docs_frame(doc("s2", "SOW 2", effective=date(2024, 1, 1)),
                      doc("s1", "SOW 1", effective=date(2023, 1, 1), latest=False, parent="s2"))
    conns = changes.connections(docs, rels_frame(rel("r1", "s1", "s2", "VERSION_OF")))
    assert [(c.from_id, c.relationship, c.to_id, c.before_id, c.after_id) for c in conns] == [
        ("s1", "VERSION_OF", "s2", "s1", "s2")]


def test_only_matched_links_with_a_known_relationship_connect_documents():
    docs = docs_frame(doc("s1", "SOW 1", effective=date(2023, 1, 1)), doc("s2", "SOW 2", effective=date(2024, 1, 1)),
                      doc("s3", "SOW 3", effective=date(2025, 1, 1)))
    assert changes.connections(docs, rels_frame()) == []  # documents of the same type are not paired by date
    rels = rels_frame(rel("r1", "s2", "s1", "AMENDS", status="Ambiguous"), rel("r2", "s3", "missing", "AMENDS"),
                      {**rel("r3", "s3", "s1", "RELATED_TO"), "relationship": "SUPERSEDES"})
    assert changes.connections(docs, rels) == []


@pytest.mark.parametrize("relationship", changes.RELATIONSHIPS)
def test_every_relationship_is_shown_as_stored(relationship):
    docs = docs_frame(doc("a", "Doc A", effective=date(2024, 1, 1)), doc("b", "Doc B", effective=date(2020, 1, 1)))
    [conn] = changes.connections(docs, rels_frame(rel("r", "a", "b", relationship)))
    assert (conn.from_id, conn.relationship, conn.to_id) == ("a", relationship, "b")
    assert conn.label == data.RELATIONSHIP_LABELS[relationship]
    # the earlier document of the pair comes first
    assert (conn.before_id, conn.after_id) == (("a", "b") if relationship == "VERSION_OF" else ("b", "a"))


def test_a_pair_linked_twice_is_one_connection_its_parent_link():
    docs = docs_frame(doc("msa", "MSA", "MSA", effective=date(2020, 1, 1)),
                      doc("amd", "Amendment 1", "AMENDMENT", effective=date(2024, 1, 1), parent="msa"))
    rels = rels_frame(rel("r1", "amd", "msa", "AMENDS"),
                      rel("r2", "msa", "amd", "RELATED_TO", parent=False, confidence=0.99))
    [conn] = changes.connections(docs, rels)
    assert (conn.key, conn.from_id, conn.relationship, conn.to_id) == ("r1", "amd", "AMENDS", "msa")
    assert (conn.before_id, conn.after_id) == ("msa", "amd")


def test_the_earlier_document_gets_the_status_and_update_fields_of_each_later_document():
    docs = docs_frame(
        doc("msa", "MSA", "MSA", effective=date(2020, 1, 1)),
        doc("a1", "Amendment 1", "AMENDMENT", effective=date(2021, 1, 1)),
        doc("ren", "Renewal", "AMENDMENT", effective=date(2023, 1, 1)),
        doc("a2", "Amendment 2", "AMENDMENT", effective=date(2022, 1, 1)),
        doc("s1", "SOW 1", effective=date(2021, 6, 1), latest=False),
        doc("s2", "SOW 2", effective=date(2022, 6, 1)),
        doc("old", "Order 1", "ORDER_FORM", effective=date(2020, 6, 1)),
        doc("end", "Termination notice", "AMENDMENT", effective=None),
    )
    rels = rels_frame(rel("r1", "a1", "msa", "AMENDS"), rel("r2", "ren", "msa", "RENEWS"),
                      rel("r3", "a2", "msa", "AMENDS"), rel("r4", "s1", "s2", "VERSION_OF"),
                      rel("r5", "s2", "msa", "ISSUED_UNDER"), rel("r6", "end", "old", "TERMINATES"))
    status = changes.document_status(docs, changes.connections(docs, rels)).set_index("document_id")

    msa = status.loc["msa"]
    assert (msa["status"], msa["last_updated"], msa["updates"]) == ("Renewed", date(2023, 1, 1), 3)
    assert msa["amends"] == "Amendment 1 (01 Jan 2021); Amendment 2 (01 Jan 2022)"
    assert msa["renews"] == "Renewal (01 Jan 2023)"
    assert msa["latest_update"] == "Renewed by Renewal on 01 Jan 2023"
    assert (status.loc["s1", "status"], status.loc["s1", "version_of"]) == ("Superseded", "SOW 2 (01 Jun 2022)")
    assert status.loc["s2", "status"] == changes.NOT_UPDATED  # ISSUED_UNDER does not update the MSA
    assert (status.loc["old", "status"], status.loc["old", "latest_update"]) == (
        "Terminated", "Terminated by Termination notice")
    assert status.loc["a1", "status"] == changes.NOT_UPDATED and pd.isna(status.loc["a1", "amends"])


def test_a_termination_decides_the_status_over_a_later_amendment():
    items = [changes.Update("TERMINATES", "t", "Notice", date(2022, 1, 1)),
             changes.Update("AMENDS", "a", "Amendment", date(2023, 1, 1))]
    status, deciding = changes.status_of(items)
    assert (status, deciding.by_id) == ("Terminated", "t")

# ------------------------------------------------------------------ versions
def test_versions_chain_a_draft_its_signed_copy_and_a_restatement_in_order():
    docs = docs_frame(doc("d", "MSA draft", "MSA", date(2023, 1, 1)), doc("s", "MSA", "MSA", date(2023, 1, 1)),
                      doc("r", "Amended and restated MSA", "MSA", date(2024, 1, 1)),
                      doc("sow", "SOW 1", effective=date(2023, 6, 1)))
    rels = rels_frame(rel("r1", "d", "s", "VERSION_OF"), rel("r2", "r", "s", "AMENDS_AND_RESTATES"),
                      rel("r3", "sow", "s", "ISSUED_UNDER"))

    [family] = changes.versions(docs, rels)
    assert family.ids == ("d", "s", "r") and family.key == "r"
    assert [[c.relationship for c in links] for links in family.links] == [[], ["VERSION_OF"],
                                                                         ["AMENDS_AND_RESTATES"]]
    assert [f.ids for f in changes.versions(docs, rels, ["VERSION_OF"])] == [("d", "s")]
    assert changes.versions(docs, rels, []) == []



def test_version_fields_lays_out_each_versions_values(seller):
    rows = [stored(agreement_name="MSA", agreement_effective_date="2023-01-01", payment_terms="Net 30",
                   annual_fee_increase={"percent": "3", "description": "CPI"}, execution_status="PARTIALLY_SIGNED"),
            stored(agreement_name="MSA", agreement_effective_date="2024-01-01",
                   annual_fee_increase={"percent": "5"}, execution_status="FULLY_EXECUTED")]
    grid = {r.field: r for r in changes.version_fields(seller, rows)}

    assert grid["agreement_effective_date"].values == ("01 Jan 2023", "01 Jan 2024")
    assert grid["payment_terms"].values == ("Net 30", "")
    assert grid["annual_fee_increase.percent"].values == ("3", "5")
    assert grid["annual_fee_increase.percent"].column == "annual_fee_increase"
    assert grid["annual_fee_increase.description"].values == ("CPI", "")
    assert grid["execution_status"].values == ("Partially signed", "Fully executed")


# ------------------------------------------------------------------ the LLM check
def test_the_models_answer_is_cleaned_and_most_significant_first():
    answer = {"summary": " Signed  copy. ", "changes": [
        {"topic": "Notice address", "field": "made_up_field", "kind": "changed", "significance": "LOW",
         "explanation": "Moved.", "earlier": "A St", "later": "B St", "earlier_page": "2", "later_page": 0},
        {"topic": "Annual fee increase", "field": "annual_fee_increase.percent", "kind": "CHANGED",
         "significance": "HIGH", "explanation": "Higher.", "earlier": "3%", "later": "5%", "later_quote": "5 %"},
        {"topic": "", "kind": "ADDED", "significance": "HIGH", "explanation": "no topic: dropped"},
        "not a change",
    ]}
    summary, found = ai_changes.parse_answer(answer, {"annual_fee_increase"})

    assert summary == "Signed copy."
    assert [(c.topic, c.field, c.kind, c.significance) for c in found] == [
        ("Annual fee increase", "annual_fee_increase", ai_changes.CHANGED, ai_changes.HIGH),
        ("Notice address", None, ai_changes.CHANGED, ai_changes.LOW)]
    assert (found[1].earlier_page, found[1].later_page, found[0].quote) == (2, None, "5 %")


def test_check_asks_the_model_to_read_both_documents_and_keeps_its_answer(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from contract_pipeline import llm

    monkeypatch.setattr(data, "settings", lambda: SimpleNamespace(
        assistant_model="model-x", output_dir=tmp_path, litellm_api_base="http://proxy", litellm_api_key="key",
        reasoning_effort=None, assistant_ledger_path=tmp_path / "spend.json", transcripts_dir=tmp_path / "t"))
    texts = {"v1": "<<PAGE 1>>\nFees are due in 30 days.", "v2": "<<PAGE 1>>\nFees are due in 45 days. [signature]"}
    monkeypatch.setattr(ai_changes, "_text", lambda client, d: (texts[d["document_id"]], None))
    sent = []

    def call(self, kind, prompt, doc, response_format, max_tokens, **kwargs):
        sent.append(prompt)
        return {"summary": "Payment terms changed.", "changes": [
            {"topic": "Payment terms", "field": "payment_terms", "kind": "CHANGED", "significance": "HIGH",
             "explanation": "Paid later.", "earlier": "Net 30", "later": "Net 45", "earlier_page": 1,
             "later_page": 1, "later_quote": "Fees are due in 45 days."}]}

    monkeypatch.setattr(llm.LiteLLMClient, "_call", call)
    extra = {"file_label": "sow.pdf"}
    v1 = pd.Series({**doc("v1", "SOW draft"), **extra})
    v2 = pd.Series({**doc("v2", "SOW"), **extra})
    rows = {"v1": stored(payment_terms="Net 30"), "v2": stored(payment_terms="Net 45")}

    assert ai_changes.cached(v1, v2, "VERSION_OF") is None
    found = ai_changes.check(v1, v2, "VERSION_OF", rows=rows, labels=("version 1", "version 2"))

    [prompt] = sent
    assert texts["v1"] in prompt and texts["v2"] in prompt
    assert ai_changes.GUIDANCE["VERSION_OF"] in prompt and "- payment_terms: Net 45" in prompt
    assert [(c.field, c.earlier, c.later) for c in found.changes] == [("payment_terms", "Net 30", "Net 45")]
    assert found.fields() == {"payment_terms"} and found.model == "model-x"
    assert found.headline() == "Payment terms: Net 30 → Net 45"
    assert ai_changes.cached(v1, v2, "VERSION_OF") == found  # kept: the model is not asked again
    v2["row_updated_at"] = "2024-07-01T00:00:00"
    assert ai_changes.cached(v1, v2, "VERSION_OF") is None  # a re-extracted document is checked again
