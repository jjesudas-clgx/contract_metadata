"""Side configuration (seller / vendor) loaded from config/<side>.json.

The JSON config is the single source of truth: the table columns, the LLM response schemas, the prompts'
field list, normalisation and inheritance all derive from it. A config's "field_sets" name subsets of its fields
(e.g. "relationship"); "all" is every field. With "all", the Job Aid metadata call (prompts/<metadata_prompt>.txt,
see metadata.py) reads the whole document for every field, and the extraction call only asks for the
"relationship" fields (plus the client name, identifiers and citations used for linking).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .settings import CONFIG_DIR

ALL_FIELDS = "all"
RELATIONSHIP_FIELDS = "relationship"  # the fields the extraction call asks for when the metadata call runs

# Relationships that make the referenced document the *parent* of the citing document,
# in priority order (immediate parent first). RELATED_TO is informational only.
PARENT_RELATIONSHIPS = ["AMENDS", "AMENDS_AND_RESTATES", "RENEWS", "TERMINATES", "ADDENDUM_TO", "ISSUED_UNDER"]


@dataclass(frozen=True)
class FieldSpec:
    no: str
    name: str
    label: str
    type: str  # string | date | integer | number | boolean | string_list | struct | struct_list
    scope: str  # DOCUMENT | DEAL
    inherit: bool
    description: str
    instructions: str
    default: Any = None
    source_system: str | None = None
    from_classification: bool = False
    struct_fields: tuple[tuple[str, str], ...] = ()
    struct_field_descriptions: tuple[tuple[str, str], ...] = ()  # (sub-field name, description)
    # where the metadata call's answer comes from: {"key": k} (default: the field name), {"keys": {sub-field: k}}
    # for a struct composed of several keys, plus an optional "transform" (see metadata.TRANSFORMS)
    metadata: dict | None = None


@dataclass(frozen=True)
class SideConfig:
    side: str
    table: str
    job_aid: str
    counterparty_field: str
    counterparty_fallback_field: str | None
    cluster_by: tuple[str, ...]
    document_types: tuple[dict, ...]
    relationship_types: tuple[str, ...]
    fields: tuple[FieldSpec, ...]
    not_applicable: dict[str, tuple[str, ...]] = field(default_factory=dict)
    review_rules: dict[str, Any] = field(default_factory=dict)
    own_entities: tuple[str, ...] = ()  # our own company names: never a counterparty alias (CoreLogic's own renames)
    field_set: str = ALL_FIELDS  # which subset of the config's fields this run extracts and writes
    metadata_prompt: str | None = None  # prompts/<name>.txt: system prompt of the Job Aid metadata call
    relationship_fields: tuple[str, ...] = ()  # the config's "relationship" field set

    @property
    def metadata_call(self) -> bool:
        """Whether this run makes the Job Aid metadata call (the full field set only)."""
        return self.field_set == ALL_FIELDS and bool(self.metadata_prompt)

    def extraction_fields(self) -> list[FieldSpec]:
        """Fields the extraction call asks for: the relationship fields when the metadata call fills the rest, else
        every field of the run; never the fields taken from the classification."""
        keep = set(self.relationship_fields) if self.metadata_call else None
        return [f for f in self.fields if not f.from_classification and (keep is None or f.name in keep)]

    @property
    def doc_type_codes(self) -> list[str]:
        return [d["code"] for d in self.document_types]

    def doc_type_label(self, code: str | None) -> str | None:
        for d in self.document_types:
            if d["code"] == code:
                return d["label"]
        return None

    def field(self, name: str) -> FieldSpec:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(name)

    def not_applicable_for(self, doc_type: str | None) -> set[str]:
        return set(self.not_applicable.get(doc_type or "", ()))


def load_side(side: str, field_set: str = ALL_FIELDS, config_dir: Path | None = None) -> SideConfig:
    """Load config/<side>.json, keeping only the fields of field_set (in config order)."""
    raw = json.loads((Path(config_dir or CONFIG_DIR) / f"{side}.json").read_text(encoding="utf-8"))
    fields = tuple(
        FieldSpec(
            no=f["no"], name=f["name"], label=f["label"], type=f["type"], scope=f["scope"],
            inherit=bool(f.get("inherit")), description=f["description"], instructions=f.get("instructions", ""),
            default=f.get("default"), source_system=f.get("source_system"),
            from_classification=bool(f.get("from_classification")),
            struct_fields=tuple((s["name"], s["type"]) for s in f.get("struct_fields", [])),
            struct_field_descriptions=tuple((s["name"], s["description"]) for s in f.get("struct_fields", [])
                                            if s.get("description")),
            metadata=f.get("metadata"),
        )
        for f in raw["fields"]
    )
    names = [f.name for f in fields]
    if len(names) != len(set(names)):
        raise ValueError(f"duplicate field names in {side} config")
    sets = raw.get("field_sets", {})
    if field_set != ALL_FIELDS:
        if field_set not in sets:
            raise ValueError(f"unknown field set {field_set!r} for {side}; choose from: "
                             f"{', '.join([ALL_FIELDS, *sets])}")
        unknown = set(sets[field_set]) - set(names)
        if unknown:
            raise ValueError(f"field set {field_set!r} of {side} names unknown fields: {sorted(unknown)}")
        fields = tuple(f for f in fields if f.name in sets[field_set])
    return SideConfig(
        side=raw["side"], table=raw["table"], job_aid=raw["job_aid"],
        counterparty_field=raw["counterparty_field"],
        counterparty_fallback_field=raw.get("counterparty_fallback_field"),
        cluster_by=tuple(raw["cluster_by"]), document_types=tuple(raw["document_types"]),
        relationship_types=tuple(raw["relationship_types"]), fields=fields,
        not_applicable={k: tuple(v) for k, v in raw.get("not_applicable", {}).items()},
        review_rules=raw.get("review_rules", {}),
        own_entities=tuple(raw.get("own_entities", [])),
        field_set=field_set,
        metadata_prompt=raw.get("metadata_prompt"),
        relationship_fields=tuple(sets.get(RELATIONSHIP_FIELDS, ())),
    )
