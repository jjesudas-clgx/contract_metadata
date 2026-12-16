# BigQuery tables and columns

What every table, view and column in `clgx-docintdisco-app-reg-79bd.contract_metadata` holds, why it is there and how
it is filled. The `seller_extraction` and `vendor_extraction` tables in the same dataset are not written by the pipeline
and are not described here.

The pipeline ([README.md](README.md)) reads each contract, has Gemini classify it and extract its metadata, works out
which client it belongs to, and links it to the agreements it amends, renews or is issued under. Everything it produces
ends up in these tables.

The short column descriptions are also in BigQuery (each table's **Schema** tab). They are defined in
`contract_pipeline/schema.py` and `sql/tables.sql` (tables) and `sql/graph.sql` (views and graph); the Job Aid columns
come from `config/seller.json` and `config/vendor.json`. Update this page when you change them.

Contents: [Overview](#overview) · [How the objects connect](#how-the-objects-connect) ·
[Before you read the columns](#before-you-read-the-columns) ·
[sell_side_contract_metadata](#sell_side_contract_metadata) · [vendor_contract_metadata](#vendor_contract_metadata) ·
[clients](#clients) · [document_relationships](#document_relationships) · [document_hierarchy](#document_hierarchy) ·
[review_decisions](#review_decisions) · [Views and graph](#views-and-graph) · [Codes](#codes) ·
[Which column to use](#which-column-to-use) · [Example queries](#example-queries)

## Overview

| Object | Kind | One row per | Purpose |
| --- | --- | --- | --- |
| `sell_side_contract_metadata` | Table | Sell-side document (a contract with a customer) | Everything about one document: its client, type, Job Aid fields, identifiers, evidence and review status. |
| `vendor_contract_metadata` | Table | Vendor-side document (a contract with a supplier) | The same for the vendor side, with the vendor Job Aid fields. |
| `clients` | Table | Client | The companies Cotality contracts with, so that every document has a stable `client_id` and a readable `client_code`. |
| `document_relationships` | Table | Link between two documents, or a citation not matched yet | Which document amends, renews or is issued under which: the edges of the contract trees. |
| `document_hierarchy` | Table | Document | Where each document sits in its contract tree: parent, root (the contract family), depth, latest copy. |
| `review_decisions` | Table | Reviewer decision | Who approved, rejected or corrected which document, when, and what they changed: the audit trail of the UI's Human review page. |
| `documents` | View | Document of either side | Both document tables in one, with their common columns and the client's `client_code`. |
| `document_clients` | View | Document that has a client | Document → client pairs for the graph. |
| `contract_graph` | Property graph | – | GQL queries and the BigQuery Studio graph view over documents, clients and links. |

The pipeline's **link** step writes the first five tables. `review_decisions` is written only by the UI (the
[Human review](README.md#user-interface) page), which also writes reviewers' corrections to the other tables. The
views and the graph are definitions over the tables, not copies, so they always show the current rows.

## How the objects connect

```
clients.client_id  <───  client_id in every other table and view

sell_side_contract_metadata ─┐
vendor_contract_metadata    ─┴─ document_id ─┬─ document_hierarchy      document_id, parent_document_id, root_document_id
                                             ├─ document_relationships  from_document_id (child) -> to_document_id (parent)
                                             └─ review_decisions        side + document_id (many decisions per document)
```

| Key | Identifies | Where |
| --- | --- | --- |
| `document_id` | A document | Primary key of both document tables and of `document_hierarchy`. Also `from_document_id` and `to_document_id` in `document_relationships`, `parent_document_id`, `root_document_id`, `ancestor_document_ids`, `superseded_by_document_id` in `document_hierarchy`, and `document_id` in `review_decisions`. |
| `client_id` | A client | Primary key of `clients`; in every other table. |
| `side` | The document table: `seller` = `sell_side_contract_metadata`, `vendor` = `vendor_contract_metadata` | `document_relationships`, `document_hierarchy`, `review_decisions`, `documents`, `document_clients`. |
| `root_document_id` | A contract family (a root document and everything under it) | `document_hierarchy`. |

BigQuery does not enforce these keys (`PRIMARY KEY ... NOT ENFORCED`); the pipeline keeps them consistent. Documents
are only linked to documents of the same side and the same client.

## Before you read the columns

- **What is filled.** A run (default `--fields all`) extracts every Job Aid field with the contract team's metadata
  extraction (`prompts/metadata_seller.txt`, `prompts/metadata_vendor.txt`), which reads the whole document. A field is
  NULL when the document does not state it (source `NOT_FOUND`); fields whose system of record is Salesforce AR, Coupa
  or an ERP are often not printed in the contract. The fields the linker uses to group documents into contract
  families (column *Linker* below) are also read from page 1 (or up to the document's introduction when it starts on a
  later page, e.g. after a cover page) by a second call, which fills them when the metadata answer leaves them out. All
  other columns (client, file, classification, identifiers, links, review) are always filled. A run with a named field
  set (`--fields relationship`) extracts only the *Linker* fields, from the same pages.
- **Job Aid.** The business definition of the contract fields: *Job Aid Metadata Validation Descriptions and Source of
  Truth (1JUN26)* for the sell side (42 fields) and *Vendor Contract Metadata Extraction & Source of Truth Job Aid
  (Rev 1.0, 07-AUG-2026)* for the vendor side (19 fields). Each field is one column.
- **Document and Deal fields.** A *Document* field belongs to that document only (its title, dates, amounts). A *Deal*
  field is the same for every document of the deal (customer, currency, payment terms, ...). When a document does not
  state a field that *inherits*, the linker copies its parent's value and records `INHERITED` in `field_provenance`.
- **Evidence.** Every extracted value has an entry in `field_provenance` with the page and the exact text it came
  from, so a reviewer can check it against the contract.
- **Reviewer corrections are kept.** A reviewer corrects data on the UI's Human review page (or directly in BigQuery)
  and it is marked `MANUAL`: a value through its `field_provenance.source`, the client through `client_match`, a parent
  through `link_method`. Later runs keep it. Each decision made in the UI is also recorded in `review_decisions`.
- **Reruns update rows.** A file always gets the same `document_id`, so a rerun updates its rows instead of adding new
  ones.

## sell_side_contract_metadata

**Purpose:** one row per sell-side document, i.e. a contract between Cotality/CoreLogic and a customer (MSA, SOW,
amendment, NDA, ...). It is the main seller table: what the document is, which client it belongs to, its Job Aid
metadata, where each value came from and whether someone needs to review it.

Primary key `document_id`. Clustered by `client_id`, `counterparty_key`, `document_type`, so filters on these columns
read less data.

### Document and client

| Column | Type | What it holds |
| --- | --- | --- |
| `document_id` | STRING | Unique id of the document, generated from the side and the file's path in the side's folder (UUIDv5), so the same file always updates the same row. A renamed or moved file gets a new id (delete the old row). |
| `client_id` | STRING | The client the document belongs to (`clients.client_id`). All documents of a contract family have the same client, and documents of different clients are never linked. NULL when no client was found (the row is flagged for review). |
| `client_name` | STRING | The client's name exactly as the document writes it: from the parties clause of the introduction ("... between CoreLogic Solutions, LLC and United Wholesale Mortgage, LLC ..."; on page 1, or on a later page after a cover page or e-signature certificate), otherwise from the top of page 1 (letterhead, company name, a "Customer:" field). Never from signature blocks, notice addresses, pages after the introduction, file names or folder names. |
| `client_name_source` | STRING | Where `client_name` was found: `PARTIES_CLAUSE` or `OPENING_BLOCK`. NULL when neither the introduction nor page 1 names a client. |
| `client_match` | STRING | How `client_id` was set: `REGISTRY`, `AUTO`, `FAMILY` or `MANUAL` (see [Codes](#client_match)). NULL when there is no client. |

### File

| Column | Type | What it holds |
| --- | --- | --- |
| `file_name` | STRING | Path of the file relative to the side's folder: `<CONTRACTS_BUCKET>/<side>_data/` (`seller_data/`, `vendor_data/`), or the local input folder for a `--source local` run. |
| `gcs_uri` | STRING | Location of the original file: its `gs://` path in the contracts bucket, from which the UI reads it. A `--source local` run stores a `file:///` path; the UI then reads `<CONTRACTS_BUCKET>/<side>_data/<file_name>`. |
| `file_type` | STRING | The file's format, detected from its content (so a misnamed file gets its real format): `pdf`, `docx`, `doc`, `msg` (an Outlook email, read with its attachments) or an image: `tiff`, `png`, `jpeg`, `gif`, `bmp` or `webp`. |
| `file_size_bytes` | INT64 | Size of the file in bytes. |
| `page_count` | INT64 | Pages in the original file (a `.docx` counts as 1). An Outlook email counts the pages of its text (the header, the list of attachments and the body) followed by the pages of its attachments; an image counts a page per frame (only a TIFF, such as a multi-page fax, has several). First-page runs read page 1, or up to the introduction when it starts on a later page, whatever this number; for an email, its own pages and its attachments up to the introduction (at least their first page). |
| `ocr_used` | BOOL | TRUE when a page that was read is a scan, so the model read the page image (or, for a scan too large to attach, a model transcription of it). A page is a scan when it has (almost) no text layer, or when one image covers at least half of it and its text is short (under 500 characters, e.g. only the signer's name, title and date that DocuSign adds over a scanned page). The metadata extraction reads every page. |
| `uploaded_at` | TIMESTAMP | Last-modified time of the original file. |
| `first_page_text` | STRING | Text of page 1. Kept to audit the classification and to recognise copies of the same document (a draft and the signed copy). NULL when page 1 is a scan without text. |
| `document_text_uri` | STRING | Reserved for the cloud pipeline: `gs://` location of the full extracted text. Always NULL for the current local runs. |

### Classification

| Column | Type | What it holds |
| --- | --- | --- |
| `document_type` | STRING | The type of document as a code, one per Salesforce Agreement Type: `MSA`, `MLA`, `MASTER_PLATFORM`, `SERVICE_AGREEMENT`, `AGREEMENT_FOR_SERVICE`, `LICENSE`, `END_USER_AGREEMENT`, `STRATEGIC_ALLIANCE`, `MSA_SOW`, `AFS_SOW`, `SOW`, `WORK_ORDER`, `SCHEDULE`, `ORDER_FORM`, `GOVERNMENT_PO`, `AMENDMENT`, `ADDENDUM`, `EVALUATION`, `NDA`, `MNDA`, `MNDA_EVAL`, `CERTIFICATE_OF_DESTRUCTION`, `LETTER_OF_UNDERSTANDING`, `LETTER` or `OTHER` (see [Codes](#document_type)). Set by the classifier. It decides which links are expected (an amendment needs a parent) and which fields apply (an NDA has no fees). |
| `document_subtype` | STRING | A finer type in free text, e.g. "Amended and Restated SOW". Optional. |
| `classification_confidence` | FLOAT64 | The classifier's confidence (0–1). Below 0.8 adds a `classification:` review reason. |
| `classification_reason` | STRING | The classifier's short explanation of `document_type`. |
| `execution_status` | STRING | Whether the parties have signed: `FULLY_EXECUTED`, `PARTIALLY_SIGNED`, `UNSIGNED` or `UNKNOWN` (see [Codes](#execution_status)). When there are several copies of a document, the signed one counts as the latest. |

### Counterparty

| Column | Type | What it holds |
| --- | --- | --- |
| `counterparty_key` | STRING | The other party's name in a normalised form: `account` (or `customer_legal_entity_name` when `account` is empty), in lower case, without legal suffixes and d/b/a names ('Guy Carpenter & Company, LLC' → 'guy carpenter'). The linker uses it to find documents of the same counterparty, and the table is clustered by it. |
| `counterparty_aliases` | ARRAY&lt;STRING&gt; | Other names of the same counterparty (former, d/b/a and predecessor names stated in the counterparty name, in `customer_legal_entity_name` or on page 1), normalised the same way, e.g. 'united shore financial services' for "United Wholesale Mortgage, LLC f/k/a United Shore Financial Services, LLC". It lets the linker match documents from before and after a company changed its name. The linker also treats a name and a longer form of it ('convergint' and 'convergint technologies') as one counterparty. |

### Job Aid fields

The 42 sell-side Job Aid fields, in Job Aid order. **Scope**: *Document* or *Deal*; *inherits* means the value is
copied from the parent document when this document does not state it. **Linker**: Yes for the fields the linker uses
to group documents into contract families (the `relationship` field set). A field whose system of record is
Salesforce AR is filled only when the document prints it.

| # | Column | Type | What it holds | Scope | Linker |
| --- | --- | --- | --- | --- | --- |
| 1 | `agreement_id` | STRING | Agreement ID / AR number: the system or legacy reference number of the contract, exactly as printed (e.g. `00093478.0`, `10341.01`, `CW242792`). | Document | Yes |
| 2 | `agreement_name` | STRING | The title of the contract as printed on page 1. | Document | Yes |
| 3 | `agreement_type` | STRING | The category of the document as the metadata extraction reads it: a Salesforce Agreement Type picklist value (Master Service Agreement, SOW (Statement of Work), Amendment, MNDA (Master NDA), ... or Others; the full list is the `label` of each [`document_type`](#document_type) in `config/seller.json`); when it gives none, the label of `document_type` from the classification (e.g. `Amendment` for `AMENDMENT`; source `CLASSIFICATION`). | Document | Yes |
| 4 | `account` | STRING | The customer legal entity of the agreement (never a Cotality/CoreLogic entity). | Deal, inherits | Yes |
| 5 | `bu_code` | STRING | The internal business unit responsible for the contract (system of record: Salesforce AR). | Deal, inherits | |
| 6 | `agreement_effective_date` | DATE | When the terms start. | Document | Yes |
| 7 | `fully_executed_date` | DATE | When the last required party signed. | Document | Yes |
| 8 | `term_months` | INT64 | Length of the initial term in months. | Document | |
| 9 | `perpetual` | BOOL | TRUE when the contract has no fixed end date. | Deal, inherits | |
| 10 | `auto_renew` | BOOL | TRUE when the contract renews automatically at the end of its term. | Deal, inherits | |
| 11 | `auto_renewal_term` | STRING | Length of each automatic renewal, e.g. "12 months". | Deal, inherits | |
| 12 | `annual_fee_increase` | STRUCT | The yearly fee increase: `percent` (a fraction, 5% = 0.05; NULL when it is not a fixed percentage) and `description` (as written, e.g. CPI-linked). | Deal, inherits | |
| 13 | `agreement_line_items` | ARRAY&lt;STRUCT&gt; | One entry per line of the fee table: `product_or_service`, `description`, `period_label`, `quantity`, `unit_of_measure`, `unit_price`, `total_price`, `billing_frequency`. | Document | |
| 14 | `currency` | STRING | Currency of all amounts (ISO code, e.g. USD). | Deal, inherits | |
| 15 | `total_contract_value` | NUMERIC | Estimated total revenue over the life of the contract. | Document | |
| 16 | `contract_acv` | NUMERIC | Annual contract value: revenue over 12 months. | Document | |
| 17 | `payment_terms` | STRING | Time the client has to pay, e.g. "Net 30". Set to "Net 30" when neither the document nor its parent states it. | Deal, inherits | |
| 18 | `notes` | STRING | Free text for details that fit no other field. | Document | |
| 19 | `brand_pillar` | STRING | The Cotality brand segment of the contract (Salesforce AR). | Deal, inherits | |
| 20 | `record_type` | STRING | The Salesforce record type, which sets page layout and picklists (Salesforce AR). | Deal, inherits | |
| 21 | `subtype` | STRING | A secondary classification of the agreement type. | Deal, inherits | |
| 22 | `status_category` | STRING | Lifecycle stage: In Effect, Expired, In Authoring (Salesforce AR). | Document | |
| 23 | `status` | STRING | Current state: Request, Negotiating, Activated (Salesforce AR). | Document | |
| 24 | `type_of_paper` | STRING | Whether the contract is on Cotality's standard template or on the client's paper. | Document | |
| 25 | `awt` | STRING | Accounting classification assigned by the accounting team (Salesforce AR). | Document | |
| 26 | `corelogic_legal_entity` | STRING | The Cotality/CoreLogic legal entity that signs the agreement. | Document, inherits | |
| 27 | `client_termination_rights` | BOOL | TRUE when the client can end the contract before the term ends. | Deal, inherits | |
| 28 | `client_termination_notice_days` | INT64 | Days of notice the client must give to cancel. | Deal, inherits | |
| 29 | `price_increase_notification` | STRING | Whether, and how long in advance, the client must be told before fees go up. | Deal, inherits | |
| 30 | `minimums` | STRING | Minimum guaranteed payment or volume. | Deal, inherits | |
| 31 | `ramp_up_pricing` | BOOL | TRUE when prices rise step by step as services or volumes grow. | Document | |
| 32 | `setup_implementation_fees` | STRING | One-time onboarding or configuration fees. | Document | |
| 33 | `tiered_pricing` | BOOL | TRUE when the unit price depends on the year, volume, seats or licenses. | Deal, inherits | |
| 34 | `sla_with_monetary_impact` | BOOL | TRUE when missed service levels trigger penalties, credits or refunds. | Deal, inherits | |
| 35 | `template_id` | STRING | The Conga template the contract was generated from. | Document | |
| 36 | `expiration_date` | DATE | The last day the contract is in effect. | Document | |
| 37 | `expiration_notice` | STRING | Notice needed to tell the other party the contract will not renew. | Deal, inherits | |
| 38 | `offshore_notification` | STRING | `Yes` when the client must be told when work is done outside the home country; NULL when the document is silent. | Deal, inherits | |
| 39 | `offshore_restriction` | BOOL | TRUE when work or data storage outside the country is prohibited. | Deal, inherits | |
| 40 | `subcontract_restriction` | BOOL | TRUE when subcontractors are restricted or need approval. | Deal, inherits | |
| 41 | `customer_legal_entity_name` | STRING | The client's legal name as the Job Aid defines it. Used for `counterparty_key` when `account` is empty. | Deal, inherits | Yes |
| 42 | `price_increase_frequency` | STRING | How often prices are raised. | Deal, inherits | |

For an NDA, an MNDA and a Certificate of Destruction the 13 fee and pricing fields (`annual_fee_increase`,
`agreement_line_items`, `currency`, `total_contract_value`, `contract_acv`, `payment_terms`,
`price_increase_notification`, `minimums`, `ramp_up_pricing`, `setup_implementation_fees`, `tiered_pricing`,
`sla_with_monetary_impact`, `price_increase_frequency`) do not apply and stay NULL; when they are extracted
(`--fields all`), their `field_provenance` source is `NOT_APPLICABLE`.

### Identifiers, evidence and review

| Column | Type | What it holds |
| --- | --- | --- |
| `identifiers` | STRUCT | Reference numbers found in the file name and the text, in four lists: `agreement_numbers` (agreement, Salesforce AR and license numbers, plus `agreement_id`), `docusign_envelope_ids`, `template_ids` (Conga templates; not used for linking because templates are shared across customers) and `other_ids` (e.g. ServiceNow SR numbers, Adobe Sign references). The linker matches citations and DocuSign envelopes on them. |
| `field_provenance` | ARRAY&lt;STRUCT&gt; | The audit trail: one entry per extracted Job Aid field plus `client_name`, saying where the value came from. `field_name`; `source` (see [Codes](#field_provenancesource)); `source_document_id` (the parent when INHERITED); `page`; `evidence_quote` (the text the value was read from); `confidence` (0–1); `quote_verified` (TRUE when the quote was found in the document's text, word for word apart from spacing, case and punctuation, or as its words in order with small gaps, which allows for table columns that the text layer interleaves; snippets joined with "..." are checked one by one; NULL when it could not be checked, e.g. on a scanned page; FALSE adds a review reason only for values of the relationship-field call, since the Job Aid metadata evidence often explains a derived value instead of quoting it). |
| `extraction_confidence` | FLOAT64 | Average confidence of the values found in this document (0–1). |
| `needs_review` | BOOL | TRUE when the row has at least one review reason or processing failed. Filter on it to get the review queue. |
| `review_reasons` | ARRAY&lt;STRING&gt; | Why the row needs review, one entry per reason, each starting with `classification:`, `client:`, `field:`, `missing:`, `link:` or `processing:` (see [Review reasons](#review-reasons)). |

### Run information

| Column | Type | What it holds |
| --- | --- | --- |
| `pipeline_version` | STRING | Version of the pipeline code that wrote the row, e.g. `3.0.0`. |
| `model_name` | STRING | The models used: `<classification model>+<extraction model>`. |
| `prompt_version` | STRING | Prompt version, pages read and field set, e.g. `v6-first-page-all` (v3: the Job Aid metadata call of the whole document, plus the classification and relationship fields from page 1; v4: those fields from page 1 up to the introduction when it starts on a later page; v5: the `SCHEDULE` document type; v6: the Salesforce and vendor picklist document types and the `TERMINATES` relationship). A run extracts a file again when its `prompt_version` is out of date for the run's prompts, pages and field set (e.g. after a prompt change). |
| `processing_status` | STRING | `SUCCESS` or `FAILED`. |
| `error_message` | STRING | Why processing failed (e.g. the file could not be read, or the model request was blocked). NULL on success. |
| `extracted_at` | TIMESTAMP | When the file was classified and extracted (the LLM step). |
| `row_updated_at` | TIMESTAMP | When the linker last changed the row: a new extraction, or relinking changed something such as an inherited value or the client. |

## vendor_contract_metadata

**Purpose:** one row per vendor-side document, i.e. a contract between Cotality/CoreLogic and a supplier (software
license, SaaS, services, order form, ...). It has the same structure and meaning as `sell_side_contract_metadata`;
only the Job Aid columns differ.

Primary key `document_id`. Clustered by `client_id`, `counterparty_key`, `document_type`.

It has the same columns as the sell side for the document and client, file, classification, counterparty,
identifiers, evidence and review, and run information. The differences:

- The client is the supplier.
- `counterparty_key` is the normalised `vendor_name`.
- `document_type` codes: `MSA`, `SOFTWARE_LICENSE`, `SAAS_SUBSCRIPTION`, `SOW`, `SCHEDULE`, `ORDER_FORM`,
  `CHANGE_REQUEST`, `AMENDMENT`, `ADDENDUM`, `EXHIBIT`, `APPENDIX`, `NDA`, `TERMINATION_LETTER`, `NON_CONTRACT`
  (NA: not a contract) and `OTHER`.
- There is no `agreement_type` column; `document_type` is the type.

### Job Aid fields

The 19 vendor Job Aid fields (the Job Aid numbers two fields #3). Scope and Linker as for the sell side.

| # | Column | Type | What it holds | Scope | Linker |
| --- | --- | --- | --- | --- | --- |
| 1 | `agreement_name` | STRING | Title of the vendor contract, master agreement, SOW or deal. | Document | Yes |
| 2 | `subtype` | STRING | What the agreement is for: Software Licensing, SaaS/Cloud, Professional Services, Staff Augmentation, Hardware, Market Data, Facilities/Construction, Events, Security Services or Other. | Deal, inherits | |
| 3 | `vendor_name` | STRING | The supplier's legal name, with its d/b/a when printed (never a CoreLogic/Cotality entity). | Deal, inherits | Yes |
| 3 | `location` | ARRAY&lt;STRING&gt; | Every country or site where services are delivered, software is used or CoreLogic data is processed or stored; `US Only / None` when domestic only. | Deal, inherits | |
| 4 | `agreement_effective_date` | DATE | When the vendor contract starts. | Document | Yes |
| 5 | `agreement_end_date` | DATE | The last day of the term (expiration date). | Document | |
| 6 | `auto_renewal_term` | STRING | Length of each automatic extension, e.g. "12 months"; "None / Non-Renewing" when it does not renew. | Deal, inherits | |
| 7 | `fully_executed_date` | DATE | When both CoreLogic and the vendor had signed. | Document | Yes |
| 8 | `expiration_notice` | STRING | Notice CoreLogic must give to stop a renewal or terminate, e.g. "30 days prior to expiration". | Deal, inherits | |
| 9 | `contract_value` | STRUCT | `acv` (annual contract value: spend over 12 months) and `tcv` (total committed spend over the term), from the metadata extraction's Contract ACV and Total Contract Value. | Document | |
| 10 | `currency` | STRING | Currency for pricing, invoicing and payment (ISO code). | Deal, inherits | |
| 11 | `fee_type` | STRING | The pricing model: Fixed Fee / Lump Sum, Time & Materials, SaaS / Subscription Recurring, Milestone-based, Tiered, Usage-based, Cost Plus Fee (GMP) or Other; several are joined with "; ". | Deal, inherits | |
| 12 | `requestor` | STRING | The CoreLogic person who requested the purchase and owns the budget (system of record: Coupa / procurement intake). | Deal, inherits | |
| 13 | `vendor_signatory_email` | STRING | Business email of the vendor's signer. | Document | |
| 14 | `corelogic_signatory` | STRUCT | `name` and `title` of the CoreLogic person who signed. | Document | |
| 15 | `bu_code_cost_centre` | STRUCT | `bu_code` (the business unit paying) and `cost_centre` (system of record: Coupa / ERP). | Deal, inherits | |
| 16 | `bu_poc` | STRING | The internal operational contact or vendor manager (procurement intake). | Deal, inherits | |
| 17 | `ai_approval_ticket` | STRING | Architecture, InfoSec, Privacy or AI governance approval ticket (ServiceNow / Archer / AI Governance). | Deal, inherits | |
| 18 | `pr_number` | STRING | Purchase request or requisition number that authorises the spend (Coupa / Oracle ERP). | Deal, inherits | |

For an NDA, `contract_value`, `currency`, `fee_type`, `auto_renewal_term`, `expiration_notice`, `pr_number`,
`ai_approval_ticket` and `bu_code_cost_centre` do not apply and stay NULL (source `NOT_APPLICABLE`, as on the sell
side). For an NA document (`NON_CONTRACT`: not a contract) every field except `agreement_name` and `vendor_name` does
not apply, so it is not flagged for a missing effective date. Fields whose system of record is another system (Coupa,
ERP, ServiceNow, ...) are filled only when the document prints them.

## clients

**Purpose:** the companies Cotality contracts with, customers (sell side) and suppliers (vendor side) in one table. It
gives every document, link and contract tree a stable `client_id` and a short `client_code`, so data can be filtered
and reported per client, and it is how the linker keeps documents of different clients apart. Registered clients come
from `config/clients.json`. For any other client name found in a document the pipeline adds a row itself
(`registered = FALSE`), so no client is left without an id. The link step rewrites the table on every run.

| Column | Type | What it holds |
| --- | --- | --- |
| `client_id` | STRING | Primary key. A registered client keeps the UUID given in `config/clients.json`. A client the pipeline created gets an id computed from its normalised name (UUIDv5), so the same name always gets the same id, also after it is registered. |
| `client_code` | STRING | Short readable code for filters and reports, e.g. `UWM`, `JPMORGAN_CHASE`, `NTT_DATA`. A created client's code is its normalised name in upper case (e.g. `BRIGHT_AV`). |
| `client_name` | STRING | Legal name: as registered, otherwise the name most of the client's documents use. |
| `registered` | BOOL | TRUE for clients in `config/clients.json` (curated). FALSE for a client the pipeline created from a name in a document; to register it, add it to `config/clients.json` with this `client_id`. |
| `name_aliases` | ARRAY&lt;STRING&gt; | The normalised names (lower case, without punctuation and legal suffixes) that resolve to this client, including former and d/b/a names; a trailing `*` also matches every name that starts with it. This is how a document that names "United Shore Financial Services" is assigned to UWM. |
| `updated_at` | TIMESTAMP | When the pipeline last changed the row. |

## document_relationships

**Purpose:** the links between documents, for example "this amendment amends that MSA" or "this SOW is issued under
that MSA". These links are the edges of the contract trees and of `contract_graph`. Both sides are in one table
(`side`); a link never crosses sides or clients.

**One row per citation and per parent link.** A document that cites three agreements gets three citation rows, and
the link chosen as its parent has `is_parent_link = TRUE` (at most one per document). A citation of an agreement that
has not been uploaded yet is kept with `match_status = 'UNMATCHED'` and no `to_document_id`. It is matched
automatically when that agreement arrives, without calling the model again. A parent found another way (same DocuSign
envelope, earlier copy of the same document, a citation in an earlier copy of the document) or set by a reviewer gets
a `:parent` row.

| Column | Type | What it holds |
| --- | --- | --- |
| `relationship_id` | STRING | Primary key: `<side>:<from_document_id>:citation:<n>` for the document's n-th citation, or `<side>:<from_document_id>:parent` for a parent link that is not one of its own citations (envelope, version, an earlier copy's citation or reviewer). |
| `side` | STRING | `seller` or `vendor`: the document table both documents are in. |
| `client_id` | STRING | The link's client: the from-document's client, otherwise the to-document's. |
| `from_document_id` | STRING | The document that has the relationship, i.e. the child (the amendment, SOW, earlier copy, ...). |
| `from_file_name` | STRING | `file_name` of the from-document, copied in so most questions need no join. |
| `from_document_type` | STRING | `document_type` of the from-document. |
| `relationship` | STRING | The type of link, read as *from-document* relationship *to-document*: `AMENDS`, `AMENDS_AND_RESTATES`, `RENEWS`, `TERMINATES`, `ADDENDUM_TO`, `ISSUED_UNDER`, `VERSION_OF` or `RELATED_TO` (see [Codes](#relationship)). |
| `to_document_id` | STRING | The related document: the parent or the cited agreement. NULL when the cited agreement has not been uploaded (`UNMATCHED`), or when a reviewer recorded that the document has no parent. |
| `to_file_name` | STRING | `file_name` of the to-document. |
| `to_document_type` | STRING | `document_type` of the to-document. |
| `is_parent_link` | BOOL | TRUE for the one link chosen as the from-document's parent; these rows build `document_hierarchy`. FALSE for the other citations (e.g. an amendment that also cites the MSA) and for `RELATED_TO` links. |
| `link_method` | STRING | How the link was found: `REFERENCE_MATCH`, `ENVELOPE`, `VERSION_MATCH` or `MANUAL` (see [Codes](#link_method)). |
| `match_status` | STRING | Citation rows only: `MATCHED`, `AMBIGUOUS` or `UNMATCHED` (see [Codes](#match_status)). NULL for `:parent` rows. |
| `link_confidence` | FLOAT64 | Strength of the link (0–1): the citation's match score (0.5 or more to match), the page-1 similarity for `VERSION_MATCH`, 0.75 or 0.8 for `ENVELOPE`, as entered for `MANUAL`. NULL when unmatched. |
| `link_reason` | STRING | The evidence for the link, e.g. "matched on type, title, same counterparty (former or d/b/a name), only such agreement for the counterparty" or "earlier copy of the same document (first-page similarity 0.916)", or why nothing matched ("no uploaded document matches this citation (score >= 0.5 needed)"). |
| `citation_index` | INT64 | Citation rows only: position of the citation in the from-document (0 = first). |
| `referenced_document_type` | STRING | Citation rows only: the type of the cited agreement as the from-document describes it (e.g. `MSA`). |
| `referenced_title` | STRING | Citation rows only: the title of the cited agreement as written. |
| `referenced_date` | DATE | Citation rows only: the date the from-document gives for the cited agreement. |
| `referenced_identifier` | STRING | Citation rows only: the number of the cited agreement (agreement, SOW or license number) as written. |
| `evidence_quote` | STRING | Citation rows only: the text that states the relationship, e.g. "... amends the Master Services Agreement dated ...". |
| `evidence_page` | INT64 | Citation rows only: the page of `evidence_quote` (1 = first page). |
| `linked_at` | TIMESTAMP | When the linker last changed the row. |

The `referenced_*` and `evidence_*` columns are the stored record of what each document cites. The linker matches them
again on every run, which is how a parent uploaded later gets linked without reading the child again.

## document_hierarchy

**Purpose:** the contract trees, ready to query. There is one row per document of either side, with its parent, the
root of its tree (which identifies the contract family), its depth and the path from the root. The linker builds it on
every run from the parent links (`is_parent_link = TRUE`) in `document_relationships`. Use it to list a contract
family, to find everything under an MSA, or to keep only the latest copy of each document.

| Column | Type | What it holds |
| --- | --- | --- |
| `document_id` | STRING | The document (primary key; `document_id` in the side's document table). |
| `side` | STRING | `seller` or `vendor`. |
| `client_id` | STRING | The document's client, copied in. Every document of a tree has the tree's client unless a reviewer set another one. |
| `file_name` | STRING | `file_name` of the document, copied in. |
| `document_type` | STRING | `document_type` of the document, copied in. |
| `root_document_id` | STRING | The top of the tree, which identifies the contract family: the same for the root and everything under it. A standalone document is its own root. Group by it to get the families. |
| `parent_document_id` | STRING | The immediate parent. NULL for a root or standalone document. |
| `parent_relationship` | STRING | How the document relates to its parent: `AMENDS`, `AMENDS_AND_RESTATES`, `RENEWS`, `TERMINATES`, `ADDENDUM_TO`, `ISSUED_UNDER` or `VERSION_OF`. NULL without a parent. |
| `depth` | INT64 | 0 = root or standalone, 1 = child of the root, 2 = grandchild, ... |
| `ancestor_document_ids` | ARRAY&lt;STRING&gt; | The path from the root down to the parent (the document itself excluded). Everything under document X: `WHERE 'X' IN UNNEST(ancestor_document_ids)`. |
| `family_role` | STRING | `STANDALONE` (no parent, no children), `ROOT` (no parent, has children) or `CHILD`. |
| `family_size` | INT64 | Number of documents in the family (rows with the same `root_document_id`). |
| `is_latest_version` | BOOL | FALSE for an earlier copy (draft, partially signed) of a document that also exists as a later or signed copy. Filter on TRUE to count each contract once. |
| `superseded_by_document_id` | STRING | For an earlier copy: the latest copy of the same document. |
| `updated_at` | TIMESTAMP | When the linker last changed the row. |

## review_decisions

**Purpose:** the audit trail of human review: who looked at which document, what they decided, what they changed and
why. The UI's Human review page appends one row per decision (both sides in one table) and never updates or deletes
rows, so the table is the full history. The UI creates it on the first decision when it does not exist yet; until then
there is no review history.

The corrections themselves are not applied from this table. When a reviewer saves a change, the UI writes it straight
to the document and relationship tables as a `MANUAL` value and relinks the document's contract family; the row here
records the change (`changes`) for the audit trail.

**Which decision counts.** A document's latest decision (by `decided_at`) sets its review status in the UI, as long as
it is about the current extraction (`extracted_at` equals the document's `extracted_at`). `APPROVED` and `REJECTED` take
the document out of the review queue; `CORRECTED`, `REEXTRACT_REQUESTED` and `REOPENED` keep it there until someone
approves or rejects it. When the file is extracted again, the document's review starts over from its `needs_review`.

| Column | Type | What it holds |
| --- | --- | --- |
| `decision_id` | STRING | Primary key: a random UUID (v4) per decision. |
| `side` | STRING | `seller` or `vendor`: the document table the document is in. |
| `document_id` | STRING | The reviewed document (`document_id` in the side's document table). |
| `client_id` | STRING | The document's client after the decision, copied in. |
| `file_name` | STRING | `file_name` of the document, copied in so the history reads without a join. |
| `decision` | STRING | `APPROVED`, `REJECTED`, `CORRECTED`, `REEXTRACT_REQUESTED` or `REOPENED` (see [Codes](#decision)). |
| `reviewer` | STRING | Who decided: the page's Reviewer box, which defaults to the signed-in user's email, otherwise the account running the UI. |
| `comment` | STRING | The reviewer's note. Required for `REJECTED`. |
| `changes` | ARRAY&lt;STRUCT&gt; | The corrections saved with the decision, one entry per changed value: `field_name` (a Job Aid column, `client_name`, `client_id`, `document_type`, `parent_document_id` or `parent_relationship`), `old_value` and `new_value` (as text; lists and structs as JSON; NULL when empty or cleared; `(automatic)` when the reviewer handed the client or the parent back to the linker). Empty when nothing was changed. |
| `extracted_at` | TIMESTAMP | `extracted_at` of the document when it was reviewed: the extraction the decision is about. |
| `decided_at` | TIMESTAMP | When the decision was recorded. |

## Views and graph

Defined in `sql/graph.sql`. They hold no data of their own: every query reads the current rows of the tables.

### documents (view)

**Purpose:** both document tables in one place, with the columns they share and the client's `client_code`. It is
also the `Document` node table of `contract_graph`. Use it for questions across both sides; for a side's other Job
Aid columns, join that side's table on `document_id`.

| Column | What it holds |
| --- | --- |
| `agreement_display_name` | A short caption: `agreement_name`, otherwise the file name without folder and extension, cut to 60 characters. The BigQuery Studio graph view shows it as the node's label. |
| `document_id`, `side`, `client_id`, `client_code` | The document, its side (`seller` or `vendor`), its client and the client's code (from `clients`). |
| `client_name`, `client_name_source`, `client_match`, `file_name`, `gcs_uri`, `document_type`, `document_subtype`, `execution_status` | As in the document tables. |
| `counterparty` | `account` (seller) or `vendor_name` (vendor). |
| `counterparty_key`, `counterparty_aliases`, `agreement_name`, `agreement_effective_date`, `fully_executed_date` | As in the document tables. |
| `end_date` | `expiration_date` (seller) or `agreement_end_date` (vendor). |
| `currency`, `needs_review`, `processing_status`, `uploaded_at`, `row_updated_at` | As in the document tables. |

### document_clients (view)

**Purpose:** one row per document whose `client_id` is in `clients`: the "document belongs to client" edges of
`contract_graph`. Columns: `document_id`, `side`, `client_id`, `client_match` (as in the document tables).

### contract_graph (property graph)

**Purpose:** the documents, clients and links as a graph, for GQL queries and for the BigQuery Studio graph view. It
is a definition over the tables and views above, not a copy.

| Element | Label | Built from | Connects | Properties |
| --- | --- | --- | --- | --- |
| Node | `Document` | `documents` view (key `document_id`) | | All columns of the view. |
| Node | `Client` | `clients` table (key `client_id`) | | All columns. |
| Edge | `LINKS_TO` | `document_relationships` rows that have a `to_document_id` (key `relationship_id`) | from-document → to-document | All columns; `relationship` is the link type and `is_parent_link` marks the tree. |
| Edge | `BELONGS_TO` | `document_clients` view (key `document_id`) | document → client | All columns. |

One client's contract trees:

```sql
GRAPH `contract_metadata.contract_graph`
MATCH (c:Client {client_code: 'UWM'})<-[:BELONGS_TO]-(child:Document)-[l:LINKS_TO WHERE l.is_parent_link]->(parent:Document)
RETURN parent.file_name AS parent, l.relationship, child.file_name AS child
ORDER BY parent, child;
```

For a single link type, filter on the property: `-[l:LINKS_TO WHERE l.relationship = 'AMENDS']->`.

## Codes

### document_type

The codes follow the Salesforce Agreement Type picklist (sell side) and the vendor agreement type list; each code's
`label` in `config/<side>.json` is the picklist value (NA is `NON_CONTRACT`).

| Code | Side | Meaning |
| --- | --- | --- |
| `MSA` | both | Master Service Agreement (vendor: MSA): a master agreement that governs later SOWs, schedules, work orders or orders. |
| `MLA` | seller | Master License Agreement: master software or data license agreement. |
| `MASTER_PLATFORM` | seller | Master Portal/Platform Agreement: a master agreement titled as a portal or platform agreement. |
| `SERVICE_AGREEMENT` | seller | Service Agreement: a services agreement not titled as a master agreement or an Agreement for Service (e.g. a Flood Services Agreement). |
| `AGREEMENT_FOR_SERVICE` | seller | Agreement For Service (AFS) that does not also hold a statement of work. |
| `LICENSE` | seller | License Agreement: a standalone (not master) software or data license agreement. |
| `END_USER_AGREEMENT` | seller | End User Agreement: end user license agreement or end user terms. |
| `STRATEGIC_ALLIANCE` | seller | Strategic Alliance: alliance, partner, reseller, referral, distribution or co-marketing agreement. |
| `MSA_SOW` | seller | MSA+SOW: one document holding both a master agreement and a statement of work. |
| `AFS_SOW` | seller | AFS+SOW: one document holding both an Agreement for Service and a statement of work. |
| `SOFTWARE_LICENSE` | vendor | Software license agreement (on-premise or term license). |
| `SAAS_SUBSCRIPTION` | vendor | Subscription Agreement: SaaS, cloud, data or content subscription agreement. |
| `SOW` | both | Statement of work or order issued under a master agreement (vendor: also work and task orders and signed event or project proposals). |
| `WORK_ORDER` | seller | Work Order: a document titled Work Order or Task Order (a government agency's order is `GOVERNMENT_PO`). |
| `SCHEDULE` | both | A document whose own title calls it a Schedule (e.g. "Schedule 9 Insurance Requirements", "Schedule CW507459 to the Master Services Agreement"), issued under or attached to a master agreement. Never `SOW`, `ORDER_FORM` or `ADDENDUM`; an amendment of a schedule is `AMENDMENT`. |
| `ORDER_FORM` | both | Order form, quote or purchase order (seller: not from a government agency). |
| `GOVERNMENT_PO` | seller | Government Purchase Orders: purchase, delivery or task order from a federal, state, county or city agency. |
| `CHANGE_REQUEST` | vendor | Change Request: a document titled change request, change order or CRD that changes a SOW, order or agreement. |
| `AMENDMENT` | both | Amends, extends, renews or amends and restates an earlier agreement, SOW, schedule or order. |
| `ADDENDUM` | both | Addendum or attachment incorporated into another agreement (seller: also exhibits; vendor: also riders, DPAs, BAAs and general conditions). |
| `EXHIBIT` | vendor | Exhibit: a separate document titled Exhibit to another agreement. |
| `APPENDIX` | vendor | Appendix: a separate document titled Appendix or Annex to another agreement. |
| `EVALUATION` | seller | Evaluation Agreement: evaluation, trial, pilot or proof-of-concept agreement. |
| `NDA` | both | Non-disclosure or confidentiality agreement (seller: one-way; vendor: one-way or mutual). |
| `MNDA` | seller | MNDA (Master NDA): mutual or master non-disclosure agreement without evaluation terms. |
| `MNDA_EVAL` | seller | MNDA + Eval: non-disclosure agreement that also grants an evaluation or trial. |
| `CERTIFICATE_OF_DESTRUCTION` | seller | Certificate of Destruction: certifies that confidential information or data was returned or destroyed. |
| `LETTER_OF_UNDERSTANDING` | seller | Letter of Understanding: letter of understanding or intent, or a letter agreement. |
| `LETTER` | seller | Letter (Other): any other letter, e.g. a consent, waiver, notice, termination or non-renewal letter. |
| `TERMINATION_LETTER` | vendor | Termination Letter: letter, notice or short agreement that terminates, cancels or does not renew an agreement, order or service. |
| `NON_CONTRACT` | vendor | NA: not an agreement or part of one (an invoice, certificate of insurance, tax form, audit report, questionnaire or unsigned proposal). Only `agreement_name` and `vendor_name` apply. |
| `OTHER` | both | Others: any other agreement. Always flagged for review. |

### relationship

Used in `document_relationships.relationship` and `document_hierarchy.parent_relationship`. Read as *from-document*
relationship *to-document*.

| Code | Meaning | Can be the parent |
| --- | --- | --- |
| `AMENDS` | Changes some terms of the to-document. | Yes |
| `AMENDS_AND_RESTATES` | Replaces the to-document's terms in full. | Yes |
| `RENEWS` | Renews or extends the to-document. | Yes |
| `TERMINATES` | Terminates, cancels or does not renew the to-document (a termination letter or notice). | Yes |
| `ADDENDUM_TO` | An addendum, exhibit or appendix attached to the to-document. | Yes |
| `ISSUED_UNDER` | A SOW, schedule or order placed under the master agreement. | Yes |
| `VERSION_OF` | An earlier copy (draft, partially signed) of the to-document, which is the latest copy. Found by comparing page 1, never from a citation. | Yes |
| `RELATED_TO` | Mentions the to-document without belonging under it. | No |

### link_method

| Code | Meaning |
| --- | --- |
| `REFERENCE_MATCH` | The from-document cites the to-document (by number, title, date or type) and the linker matched the citation to an uploaded document. On a `:parent` row the citation is in an earlier copy of the from-document (the latest copy's own citations matched nothing, e.g. it cites only "the Agreement dated ..."); `link_reason` names that copy. |
| `ENVELOPE` | No citation gave a parent, but the document (a SOW, work order, schedule, order form, government purchase order, addendum, exhibit or appendix) was signed in the same DocuSign envelope as exactly one possible parent. |
| `VERSION_MATCH` | An earlier copy of the same document: same counterparty (or a longer form of its name) and type, and page 1 at least 85% similar (for scans: the same title and effective date). |
| `MANUAL` | Set by a reviewer; the linker keeps it. |

### match_status

| Code | Meaning |
| --- | --- |
| `MATCHED` | One uploaded document fits the citation (score 0.5 or more). |
| `AMBIGUOUS` | More than one document fits almost equally well; the best one is used, and the document is flagged for review when it becomes its parent. |
| `UNMATCHED` | No uploaded document fits, usually because the cited agreement has not been uploaded. It is matched automatically once it is. Not a review reason. |

### client_match

| Code | Meaning |
| --- | --- |
| `REGISTRY` | `client_name` (or a former or d/b/a name it states) matches a client in `config/clients.json`. |
| `AUTO` | The name matches no registered client, so the pipeline created the client (`clients.registered = FALSE`). |
| `FAMILY` | The document names no client, or an unregistered one that differs from its family's, so it takes the client of its contract family. |
| `MANUAL` | Set by a reviewer; every later run keeps it. With `client_id` NULL it records that the document has no client. |
| NULL | No client: neither the document (its introduction or page 1) nor the contract family names one. Flagged for review. |

### client_name_source

| Code | Meaning |
| --- | --- |
| `PARTIES_CLAUSE` | The parties clause of the introduction, on page 1 or on a later page after a cover page ("This Agreement is entered into by CoreLogic Solutions, LLC and ..."). |
| `OPENING_BLOCK` | The top of page 1 (letterhead, company name, a "Customer:" field). Used when the introduction has no parties clause or names the client only by role. |
| NULL | Neither the introduction nor page 1 names a client. |

### execution_status

| Code | Meaning |
| --- | --- |
| `FULLY_EXECUTED` | All parties have signed. |
| `PARTIALLY_SIGNED` | Some, but not all, parties have signed. |
| `UNSIGNED` | Nobody has signed (e.g. a draft or redline). |
| `UNKNOWN` | Cannot be told. First-page runs only see the signatures when the pages they read (page 1, or up to the introduction) show them (or an e-signature stamp) or the file name says so ("executed", "draft", ...), so this is common today. |

### field_provenance.source

| Code | Meaning |
| --- | --- |
| `DOCUMENT` | Read from this document; `page` and `evidence_quote` show where. |
| `INHERITED` | Not stated in this document; copied from its parent (`source_document_id`). Only for fields that inherit. |
| `DEFAULT` | Not stated in the document or its parent; the Job Aid default was used (`payment_terms` = Net 30). |
| `NOT_FOUND` | Not stated on the pages read. |
| `NOT_APPLICABLE` | The field does not apply to this document type (e.g. the fees of an NDA). |
| `CLASSIFICATION` | Taken from the classification (`agreement_type`, when the document states no agreement type). |
| `MANUAL` | Corrected by a reviewer; every later run keeps it. |

### decision

`review_decisions.decision`: what the reviewer decided. In the UI's queues, the latest decision about the current
extraction counts.

| Code | Meaning | Effect in the UI |
| --- | --- | --- |
| `APPROVED` | The metadata is correct, after the corrections in `changes`. | Leaves the review queue. |
| `REJECTED` | The document is not usable as extracted; `comment` says why. | Leaves the review queue. |
| `CORRECTED` | Corrections were saved but the review is not finished. | Stays in the queue as "Corrections awaiting approval". |
| `REEXTRACT_REQUESTED` | The file should be extracted again (for example with every page). | Stays in the queue as "Re-extraction requested" until the file is extracted again, or someone approves or rejects it. |
| `REOPENED` | A finished review was opened again. | Back in the queue as "Reopened by a reviewer". |

### Review reasons

Each entry in `review_reasons` starts with its category:

| Prefix | Raised when | Example |
| --- | --- | --- |
| `classification:` | The classifier's confidence is below 0.8, it returned an unknown type, or the type is `OTHER`. | `classification: document type OTHER` |
| `client:` | No client was found; the document names another client than its family; a name matches two registered clients; or a reviewer's parent belongs to another client. | `client: no client named in the introduction or the opening block of page 1, nor by its contract family` |
| `field:` | A value's confidence is below 0.7, its quote was not found in the text, or a client name was ignored (found after the introduction's page, a Cotality entity, or not a name). | `field: low confidence agreement_name (0.6)` |
| `missing:` | A required field is empty (seller: `agreement_name`, `account`, `agreement_effective_date`; vendor: `agreement_name`, `vendor_name`, `agreement_effective_date`). | `missing: agreement_effective_date` |
| `link:` | The parent match is ambiguous (more than one uploaded agreement fits the citation), or a candidate parent was rejected (it would create a loop or join two clients). A parent that is not uploaded, or no parent at all, is not a review reason. | `link: ambiguous parent match - more than one agreement fits the citation` |
| `processing:` | The file could not be processed; see `error_message`. | `processing: failed - see error_message` |

The `client:`, `missing:` and `link:` reasons are recomputed on every link run, so they disappear by themselves once
the problem is solved (for example when a reviewer sets the client or picks the parent).

## Which column to use

| Question | Use | Note |
| --- | --- | --- |
| Which client does a document belong to? | `client_id`, with `clients.client_code` or `client_name` | `client_name` in the document tables is the raw text from the document; `account` and `vendor_name` are Job Aid values. |
| Who is the other party, as the Job Aid defines it? | `account` (seller), `vendor_name` (vendor) | The `documents` view has both as `counterparty`. |
| What kind of document is it? | `document_type` | Seller `agreement_type` is the Job Aid category (the classification label when the document gives none), `document_subtype` is free text, and `subtype` is a separate Job Aid field. |
| Which contract family is it in? | `document_hierarchy.root_document_id` | |
| What is its parent? | `document_hierarchy.parent_document_id` | Or `document_relationships` with `is_parent_link = TRUE`. |
| What does it cite? | `document_relationships` rows with its `from_document_id` | Includes agreements not uploaded yet (`UNMATCHED`). |
| When does it start, get signed and end? | `agreement_effective_date`, `fully_executed_date`, `expiration_date` (seller) or `agreement_end_date` (vendor) | `uploaded_at`, `extracted_at` and `row_updated_at` are file and pipeline times, not contract dates. |
| Is it signed? | `execution_status` | |
| Does someone need to look at it? | `needs_review`, `review_reasons` | The UI also takes the latest `review_decisions` row into account (an approved document no longer needs review). |
| Where did a value come from? | `field_provenance` | |
| Who reviewed it, and what did they change? | `review_decisions` with its `side` and `document_id` | Newest first by `decided_at`. |

## Example queries

The review queue of both sides:

```sql
SELECT 'seller' AS side, file_name, review_reasons
FROM `contract_metadata.sell_side_contract_metadata` WHERE needs_review
UNION ALL
SELECT 'vendor', file_name, review_reasons
FROM `contract_metadata.vendor_contract_metadata` WHERE needs_review
ORDER BY side, file_name;
```

Where each value of one document came from:

```sql
SELECT p.field_name, p.source, p.page, p.evidence_quote, p.confidence, p.quote_verified
FROM `contract_metadata.sell_side_contract_metadata` AS d, UNNEST(d.field_provenance) AS p
WHERE d.document_id = '<document_id>';
```

Agreements that documents cite but that have not been uploaded:

```sql
SELECT side, from_file_name, relationship, referenced_document_type, referenced_title, referenced_date
FROM `contract_metadata.document_relationships`
WHERE match_status = 'UNMATCHED'
ORDER BY side, from_file_name;
```

Everything under one agreement (its whole subtree), latest copies only:

```sql
SELECT depth, file_name, document_type, parent_relationship
FROM `contract_metadata.document_hierarchy`
WHERE '<document_id>' IN UNNEST(ancestor_document_ids) AND is_latest_version
ORDER BY depth, file_name;
```

The last 50 review decisions, with every value each one changed:

```sql
SELECT r.decided_at, r.reviewer, r.side, r.file_name, r.decision, r.comment, c.field_name, c.old_value, c.new_value
FROM `contract_metadata.review_decisions` AS r
LEFT JOIN UNNEST(r.changes) AS c
WHERE r.decision_id IN (SELECT decision_id FROM `contract_metadata.review_decisions` ORDER BY decided_at DESC LIMIT 50)
ORDER BY r.decided_at DESC, c.field_name;
```

One client's contract trees in SQL: see [Clients in the README](README.md#clients).
