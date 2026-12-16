-- Contract metadata: one document table per side + shared clients, document_relationships, document_hierarchy and
-- review_decisions tables. Every document, relationship and contract tree belongs to one client.
-- Columns from config/*.json; descriptions as in contract_pipeline/schema.py. Run once per dataset:
--   bq query --use_legacy_sql=false --project_id=<project> < sql/tables.sql
-- then sql/graph.sql. A table created earlier keeps its columns: change it with ALTER TABLE.
-- The dataset must exist. Creating it needs bigquery.datasets.create, which BigQuery checks even when it exists, so a
-- new dataset is created separately (by someone with that permission), not by this script:
--   CREATE SCHEMA IF NOT EXISTS `contract_metadata` OPTIONS(location="US");

-- Clients: the companies Cotality contracts with (the customer on the sell side, the supplier on the vendor side).
-- Shared by both sides. Rewritten by the pipeline after each link run from config/clients.json and the
-- unregistered clients the documents name.
CREATE TABLE IF NOT EXISTS `contract_metadata.clients` (
  client_id STRING NOT NULL OPTIONS(description="Primary key. A registered client keeps the UUID given in config/clients.json; a client created from an unregistered name gets UUIDv5 of 'client/<normalised name>' (uuid5(NAMESPACE_URL, ...)), so the same name always gets the same id, also after it is registered."),
  client_code STRING OPTIONS(description="Short readable code, e.g. UWM, JPMORGAN_CHASE, NTT_DATA. An unregistered client's code is its normalised name in upper case (e.g. BRIGHT_AV)."),
  client_name STRING OPTIONS(description="Legal name: as registered in config/clients.json, else the name most of the client's documents use."),
  registered BOOL OPTIONS(description="True for clients in config/clients.json. False for a client the pipeline created from an unregistered name; register it by adding it to config/clients.json with this client_id."),
  name_aliases ARRAY<STRING> OPTIONS(description="Normalised names (lower case, without punctuation and legal suffixes) that resolve to this client; a trailing * also matches every name that starts with it."),
  updated_at TIMESTAMP OPTIONS(description="When the pipeline last changed this row."),
  PRIMARY KEY (client_id) NOT ENFORCED
)
OPTIONS(description="Clients (customers and suppliers) of both sides. Every document, relationship and contract tree has a client_id. Registered clients come from config/clients.json; the others are created from the client names in the documents (registered = false).");

-- Sell-side contracts: one row per uploaded document. Columns from config/seller.json.
CREATE TABLE IF NOT EXISTS `contract_metadata.sell_side_contract_metadata` (
  document_id STRING NOT NULL OPTIONS(description="Primary key: UUIDv5 of '<side>/<file_name>' (uuid5(NAMESPACE_URL, ...)), so the same file always updates the same row, wherever the input folder is."),
  client_id STRING OPTIONS(description="The client the document belongs to: the company Cotality contracts with (the customer). Key of the clients table. Set by the linker from client_name (see client_match). Every document of a contract family gets the same client and the linker never links documents of different clients; only a reviewer's MANUAL client or parent link can break this (a MANUAL parent of another client is flagged for review). NULL when neither the document nor its family names a client."),
  client_name STRING OPTIONS(description="The client's legal name exactly as the document writes it, from the parties clause of the first paragraph, otherwise from the opening block of page 1 (see client_name_source). Never taken from signature blocks, notice addresses, later pages or the folder. NULL when neither names the client."),
  client_name_source STRING OPTIONS(description="Where client_name was found: PARTIES_CLAUSE (the parties clause of the first paragraph) | OPENING_BLOCK (letterhead, company name or a labelled field such as 'Customer:' at the top of page 1; used when the first paragraph has no parties clause or names the client only by role) | NULL (no name)."),
  client_match STRING OPTIONS(description="How client_id was set: REGISTRY (client_name, or a former or d/b/a name it states, matches a client in config/clients.json) | AUTO (an unregistered name: the pipeline created the client) | FAMILY (no usable client_name, or a different one: the client of the document's contract family) | MANUAL (set by a reviewer; kept on relink and re-extraction; client_id NULL = no client) | NULL (no client)."),
  file_name STRING OPTIONS(description="Path of the file relative to the side's input folder."),
  gcs_uri STRING OPTIONS(description="URI of the original file (file:/// for local input)."),
  file_type STRING OPTIONS(description="The format, detected from the file's content: pdf | docx | doc | msg (an Outlook email, read with its attachments) | tiff | png | jpeg | gif | bmp | webp (an image: a scanned page per frame)."),
  file_size_bytes INT64 OPTIONS(description="Size of the uploaded file in bytes."),
  page_count INT64 OPTIONS(description="Pages of the original file (a legacy .doc is converted to PDF first). A .docx counts as 1 page because Word files have no fixed pages. First-page runs (prompt_version '*-first-page-*') read only page 1."),
  ocr_used BOOL OPTIONS(description="True when one or more pages had no text layer and Gemini read the page images (or a Gemini transcription of them, for scans too large to attach)."),
  uploaded_at TIMESTAMP OPTIONS(description="Last-modified time of the original file."),
  first_page_text STRING OPTIONS(description="Text of page 1 (classification audit and version matching)."),
  document_text_uri STRING OPTIONS(description="gs:// URI of the page-tagged text extracted by the cloud pipeline; NULL for local runs."),
  document_type STRING OPTIONS(description="Classification code from the config enum (e.g. MSA, SOW, AMENDMENT). A reviewer's correction has a field_provenance entry document_type with source MANUAL and is kept on relink and re-extraction."),
  document_subtype STRING OPTIONS(description="Finer free-text type from the classifier (e.g. Amended and Restated SOW)."),
  classification_confidence FLOAT64 OPTIONS(description="Classifier confidence (0-1). A low value adds a classification: review reason."),
  classification_reason STRING OPTIONS(description="The classifier's short explanation of document_type."),
  execution_status STRING OPTIONS(description="FULLY_EXECUTED | PARTIALLY_SIGNED | UNSIGNED | UNKNOWN"),
  counterparty_key STRING OPTIONS(description="Normalised account (or customer_legal_entity_name when empty): lower case, without legal suffixes or d/b/a names (e.g. 'Guy Carpenter & Company, LLC' -> 'guy carpenter'). Used for clustering and relationship matching."),
  counterparty_aliases ARRAY<STRING> OPTIONS(description="Other names of the same counterparty, normalised like counterparty_key: former, d/b/a and predecessor names stated on page 1 or in the counterparty or legal entity name (e.g. 'united shore financial services' for United Wholesale Mortgage, LLC f/k/a United Shore Financial Services, LLC). Recomputed by the linker; documents of renamed counterparties are matched through it."),
  agreement_id STRING OPTIONS(description="Job Aid #1 Agreement ID / AR Number [DOCUMENT]. Unique system-generated identifier or legacy reference number for the contract record."),
  agreement_name STRING OPTIONS(description="Job Aid #2 Agreement Name [DOCUMENT]. Descriptive title used to identify the specific contract or deal."),
  agreement_type STRING OPTIONS(description="Job Aid #3 Agreement Type [DOCUMENT]. Category of the document: a Salesforce Agreement Type (Master Service Agreement, SOW (Statement of Work), Amendment, MNDA (Master NDA), ...)."),
  account STRING OPTIONS(description="Job Aid #4 Account [DEAL, inherits from parent]. Client/customer legal entity associated with the agreement."),
  bu_code STRING OPTIONS(description="Job Aid #5 BU Code [DEAL, inherits from parent, system of record: Salesforce AR]. Internal Business Unit identifier responsible for the contract, product or revenue."),
  agreement_effective_date DATE OPTIONS(description="Job Aid #6 Agreement Effective Date [DOCUMENT]. Official start date when the terms become active."),
  fully_executed_date DATE OPTIONS(description="Job Aid #7 Fully Executed Date [DOCUMENT]. Date when all required parties have signed."),
  term_months INT64 OPTIONS(description="Job Aid #8 Term (months) [DOCUMENT]. Total duration of the initial contract period in months."),
  perpetual BOOL OPTIONS(description="Job Aid #9 Perpetual [DEAL, inherits from parent]. Contract remains in effect indefinitely without a fixed end date."),
  auto_renew BOOL OPTIONS(description="Job Aid #10 Auto Renew [DEAL, inherits from parent]. Contract automatically extends for a new term upon expiration."),
  auto_renewal_term STRING OPTIONS(description="Job Aid #11 Auto-Renewal Term [DEAL, inherits from parent]. Length of each automatic renewal (e.g. 12 months)."),
  annual_fee_increase STRUCT<percent NUMERIC OPTIONS(description="Fixed yearly increase as a fraction (5% = 0.05). NULL when the increase is not a fixed percentage."), description STRING OPTIONS(description="The increase as written, e.g. CPI-linked or conditional wording.")> OPTIONS(description="Job Aid #12 Annual Fee Increase [DEAL, inherits from parent]. Predefined percentage or method by which fees rise each year."),
  agreement_line_items ARRAY<STRUCT<product_or_service STRING OPTIONS(description="Product, service or SKU name as written in the fee table."), description STRING OPTIONS(description="Further detail printed for the line."), period_label STRING OPTIONS(description="Period the line covers as written, e.g. Year 1 or 2025-2026."), quantity NUMERIC OPTIONS(description="Number of units."), unit_of_measure STRING OPTIONS(description="Unit the quantity and unit price refer to, e.g. user, seat, report or month."), unit_price NUMERIC OPTIONS(description="Price per unit."), total_price NUMERIC OPTIONS(description="Line total as stated."), billing_frequency STRING OPTIONS(description="How often the line is billed, e.g. Monthly, Annually or One-time.")>> OPTIONS(description="Job Aid #13 Agreement Line Items [DOCUMENT]. Individual products, services or SKUs listed in the fee table."),
  currency STRING OPTIONS(description="Job Aid #14 Currency [DEAL, inherits from parent]. Legal tender used for all financial values."),
  total_contract_value NUMERIC OPTIONS(description="Job Aid #15 Total Contract Value [DOCUMENT]. Estimated total gross revenue over the entire life of the contract."),
  contract_acv NUMERIC OPTIONS(description="Job Aid #16 Contract ACV [DOCUMENT]. Annual Contract Value (revenue over a 12-month period)."),
  payment_terms STRING OPTIONS(description="Job Aid #17 Payment Terms [DEAL, inherits from parent, default Net 30]. Agreed timeframe for the client to remit payment (e.g. Net 30)."),
  notes STRING OPTIONS(description="Job Aid #18 Notes / Add'l Info [DOCUMENT]. Free text for unique details not covered by standard fields."),
  brand_pillar STRING OPTIONS(description="Job Aid #19 Brand Pillar [DEAL, inherits from parent, system of record: Salesforce AR]. Internal classification aligning the contract with Cotality brand segments."),
  record_type STRING OPTIONS(description="Job Aid #20 Record Type [DEAL, inherits from parent, system of record: Salesforce AR]. Salesforce setting that determines page layout and picklists."),
  subtype STRING OPTIONS(description="Job Aid #21 Subtype [DEAL, inherits from parent]. Secondary classification of the specific nature of the Agreement Type."),
  status_category STRING OPTIONS(description="Job Aid #22 Status Category [DOCUMENT, system of record: Salesforce AR]. High-level lifecycle stage (In Effect, Expired, In Authoring)."),
  status STRING OPTIONS(description="Job Aid #23 Status [DOCUMENT, system of record: Salesforce AR]. Current state of the agreement (Request, Negotiating, Activated)."),
  type_of_paper STRING OPTIONS(description="Job Aid #24 Type of Paper [DOCUMENT]. Whether executed on Cotality's standard templates or the client's paper."),
  awt STRING OPTIONS(description="Job Aid #25 AWT [DOCUMENT, system of record: Salesforce AR]. Accounting classification assigned by the accounting team."),
  corelogic_legal_entity STRING OPTIONS(description="Job Aid #26 CoreLogic Legal Entity [DOCUMENT, inherits from parent]. The Cotality/CoreLogic legal entity entering into the agreement."),
  client_termination_rights BOOL OPTIONS(description="Job Aid #27 Client Termination Rights [DEAL, inherits from parent]. Whether the client can end the contract before the term expires."),
  client_termination_notice_days INT64 OPTIONS(description="Job Aid #28 Client Termination Notice (days) [DEAL, inherits from parent]. Days of advance notice the client must give to cancel."),
  price_increase_notification STRING OPTIONS(description="Job Aid #29 Price Increase Notification [DEAL, inherits from parent]. Requirement and timeframe to notify the client before raising fees."),
  minimums STRING OPTIONS(description="Job Aid #30 Minimums [DEAL, inherits from parent]. Lowest guaranteed payment or volume commitment."),
  ramp_up_pricing BOOL OPTIONS(description="Job Aid #31 Ramp-Up Pricing [DOCUMENT]. Costs gradually increase over time as services or volumes scale."),
  setup_implementation_fees STRING OPTIONS(description="Job Aid #32 Setup / Implementation Fees [DOCUMENT]. One-time charges for onboarding or configuration."),
  tiered_pricing BOOL OPTIONS(description="Job Aid #33 Tiered Pricing [DEAL, inherits from parent]. Unit cost changes by term year, volume, seats or licenses."),
  sla_with_monetary_impact BOOL OPTIONS(description="Job Aid #34 SLA w/ Monetary Impact [DEAL, inherits from parent]. Service levels that trigger penalties, credits or refunds if missed."),
  template_id STRING OPTIONS(description="Job Aid #35 Template ID [DOCUMENT]. Conga template identifier used to generate the contract."),
  expiration_date DATE OPTIONS(description="Job Aid #36 Expiration Date [DOCUMENT]. Final calendar day the contract is legally in effect."),
  expiration_notice STRING OPTIONS(description="Job Aid #37 Expiration Notice [DEAL, inherits from parent]. Lead time required to inform a party the contract will not renew."),
  offshore_notification STRING OPTIONS(description="Job Aid #38 Offshore Notification [DEAL, inherits from parent]. Requirement to inform the client if work is performed outside the domestic country."),
  offshore_restriction BOOL OPTIONS(description="Job Aid #39 Offshore Restriction [DEAL, inherits from parent]. Prohibitions against performing services or storing data internationally."),
  subcontract_restriction BOOL OPTIONS(description="Job Aid #40 Subcontract Restriction [DEAL, inherits from parent]. Limitations or approval requirements for using third-party subcontractors."),
  customer_legal_entity_name STRING OPTIONS(description="Job Aid #41 Customer Legal Entity Name [DEAL, inherits from parent]. Client's legal name."),
  price_increase_frequency STRING OPTIONS(description="Job Aid #42 Price Increase Frequency [DEAL, inherits from parent]. How often a price uplift is applied."),
  identifiers STRUCT<agreement_numbers ARRAY<STRING> OPTIONS(description="Agreement, Salesforce AR and legacy license numbers from the file name and text (e.g. 00137796.0, 10341.01), plus agreement_id on the sell side."), docusign_envelope_ids ARRAY<STRING> OPTIONS(description="DocuSign envelope ids (upper case)."), template_ids ARRAY<STRING> OPTIONS(description="Conga template ids (CLv...), plus template_id on the sell side. Not used for linking: templates are shared across customers."), other_ids ARRAY<STRING> OPTIONS(description="Other reference numbers, e.g. ServiceNow SR numbers and Adobe Sign document refs.")> OPTIONS(description="Identifiers found in the document (AR numbers, DocuSign envelopes, Conga templates). The linker matches citations and envelopes on them."),
  field_provenance ARRAY<STRUCT<field_name STRING OPTIONS(description="The Job Aid column this entry describes."), source STRING OPTIONS(description="DOCUMENT | INHERITED | DEFAULT | NOT_FOUND | NOT_APPLICABLE | CLASSIFICATION | MANUAL (MANUAL = reviewer correction; kept on relink and re-extraction)"), source_document_id STRING OPTIONS(description="Document the value came from (differs from document_id when INHERITED)."), page INT64 OPTIONS(description="Page of the evidence (1-based)."), evidence_quote STRING OPTIONS(description="Verbatim text from the source document that supports the value."), confidence FLOAT64 OPTIONS(description="Confidence in the value (0-1); copied from the source document when INHERITED."), quote_verified BOOL OPTIONS(description="Evidence quote found in the text layer: verbatim ignoring whitespace/case/punctuation, or its words in order with small gaps (table columns interleaved by the text layer).")>> OPTIONS(description="One entry per Job Aid field, plus client_name (and document_type when a reviewer corrected it): where the value came from and the evidence."),
  extraction_confidence FLOAT64 OPTIONS(description="Mean confidence of the fields found in the document."),
  needs_review BOOL OPTIONS(description="True when review_reasons is not empty or processing failed."),
  review_reasons ARRAY<STRING> OPTIONS(description="Why the row needs review, one entry per reason, each starting with classification:, client:, field:, missing:, link: or processing:."),
  pipeline_version STRING OPTIONS(description="Version of the pipeline code that produced the row."),
  model_name STRING OPTIONS(description="Gemini models used: <classification model>+<extraction model>."),
  prompt_version STRING OPTIONS(description="Version of the classification, extraction and Job Aid metadata prompts, the pages read and the field set, e.g. v3-first-page-all."),
  processing_status STRING OPTIONS(description="SUCCESS | FAILED"),
  error_message STRING OPTIONS(description="Why processing failed (processing_status = FAILED); NULL otherwise."),
  extracted_at TIMESTAMP OPTIONS(description="When stage 1 classified and extracted the file."),
  row_updated_at TIMESTAMP OPTIONS(description="When the linker last wrote the row: a new result, or a change from relinking (e.g. a newly inherited value)."),
  PRIMARY KEY (document_id) NOT ENFORCED
)
CLUSTER BY client_id, counterparty_key, document_type
OPTIONS(description="Sell-side contract metadata (42 Job Aid fields) with client, classification, identifiers and review columns. Relationships are in document_relationships and document_hierarchy, clients in clients. Source: Job Aid Metadata Validation Descriptions and Source of Truth (1JUN26)");

-- Vendor-side contracts: one row per uploaded document. Columns from config/vendor.json.
CREATE TABLE IF NOT EXISTS `contract_metadata.vendor_contract_metadata` (
  document_id STRING NOT NULL OPTIONS(description="Primary key: UUIDv5 of '<side>/<file_name>' (uuid5(NAMESPACE_URL, ...)), so the same file always updates the same row, wherever the input folder is."),
  client_id STRING OPTIONS(description="The client the document belongs to: the company Cotality contracts with (the supplier). Key of the clients table. Set by the linker from client_name (see client_match). Every document of a contract family gets the same client and the linker never links documents of different clients; only a reviewer's MANUAL client or parent link can break this (a MANUAL parent of another client is flagged for review). NULL when neither the document nor its family names a client."),
  client_name STRING OPTIONS(description="The client's legal name exactly as the document writes it, from the parties clause of the first paragraph, otherwise from the opening block of page 1 (see client_name_source). Never taken from signature blocks, notice addresses, later pages or the folder. NULL when neither names the client."),
  client_name_source STRING OPTIONS(description="Where client_name was found: PARTIES_CLAUSE (the parties clause of the first paragraph) | OPENING_BLOCK (letterhead, company name or a labelled field such as 'Customer:' at the top of page 1; used when the first paragraph has no parties clause or names the client only by role) | NULL (no name)."),
  client_match STRING OPTIONS(description="How client_id was set: REGISTRY (client_name, or a former or d/b/a name it states, matches a client in config/clients.json) | AUTO (an unregistered name: the pipeline created the client) | FAMILY (no usable client_name, or a different one: the client of the document's contract family) | MANUAL (set by a reviewer; kept on relink and re-extraction; client_id NULL = no client) | NULL (no client)."),
  file_name STRING OPTIONS(description="Path of the file relative to the side's input folder."),
  gcs_uri STRING OPTIONS(description="URI of the original file (file:/// for local input)."),
  file_type STRING OPTIONS(description="The format, detected from the file's content: pdf | docx | doc | msg (an Outlook email, read with its attachments) | tiff | png | jpeg | gif | bmp | webp (an image: a scanned page per frame)."),
  file_size_bytes INT64 OPTIONS(description="Size of the uploaded file in bytes."),
  page_count INT64 OPTIONS(description="Pages of the original file (a legacy .doc is converted to PDF first). A .docx counts as 1 page because Word files have no fixed pages. First-page runs (prompt_version '*-first-page-*') read only page 1."),
  ocr_used BOOL OPTIONS(description="True when one or more pages had no text layer and Gemini read the page images (or a Gemini transcription of them, for scans too large to attach)."),
  uploaded_at TIMESTAMP OPTIONS(description="Last-modified time of the original file."),
  first_page_text STRING OPTIONS(description="Text of page 1 (classification audit and version matching)."),
  document_text_uri STRING OPTIONS(description="gs:// URI of the page-tagged text extracted by the cloud pipeline; NULL for local runs."),
  document_type STRING OPTIONS(description="Classification code from the config enum (e.g. MSA, SOW, AMENDMENT). A reviewer's correction has a field_provenance entry document_type with source MANUAL and is kept on relink and re-extraction."),
  document_subtype STRING OPTIONS(description="Finer free-text type from the classifier (e.g. Amended and Restated SOW)."),
  classification_confidence FLOAT64 OPTIONS(description="Classifier confidence (0-1). A low value adds a classification: review reason."),
  classification_reason STRING OPTIONS(description="The classifier's short explanation of document_type."),
  execution_status STRING OPTIONS(description="FULLY_EXECUTED | PARTIALLY_SIGNED | UNSIGNED | UNKNOWN"),
  counterparty_key STRING OPTIONS(description="Normalised vendor_name: lower case, without legal suffixes or d/b/a names (e.g. 'Guy Carpenter & Company, LLC' -> 'guy carpenter'). Used for clustering and relationship matching."),
  counterparty_aliases ARRAY<STRING> OPTIONS(description="Other names of the same counterparty, normalised like counterparty_key: former, d/b/a and predecessor names stated on page 1 or in the counterparty or legal entity name (e.g. 'united shore financial services' for United Wholesale Mortgage, LLC f/k/a United Shore Financial Services, LLC). Recomputed by the linker; documents of renamed counterparties are matched through it."),
  agreement_name STRING OPTIONS(description="Job Aid #1 Agreement Name [DOCUMENT]. Descriptive title identifying the vendor contract, master agreement, SOW or deal."),
  subtype STRING OPTIONS(description="Job Aid #2 Subtype [DEAL, inherits from parent]. Functional nature of the vendor agreement."),
  vendor_name STRING OPTIONS(description="Job Aid #3 Vendor Name [DEAL, inherits from parent]. Vendor (supplier) legal name."),
  location ARRAY<STRING> OPTIONS(description="Job Aid #3 Location [DEAL, inherits from parent]. All jurisdictions where services are delivered, software is accessed or CoreLogic data is processed/stored."),
  agreement_effective_date DATE OPTIONS(description="Job Aid #4 Agreement Effective Date [DOCUMENT]. Official commencement date of the vendor contract."),
  agreement_end_date DATE OPTIONS(description="Job Aid #5 Agreement End Date [DOCUMENT]. Final calendar day of the term (Expiration Date)."),
  auto_renewal_term STRING OPTIONS(description="Job Aid #6 Auto-Renewal Term [DEAL, inherits from parent]. Length of each automatic extension."),
  fully_executed_date DATE OPTIONS(description="Job Aid #7 Fully Executed Date [DOCUMENT]. Date when both CoreLogic and the vendor have signed."),
  expiration_notice STRING OPTIONS(description="Job Aid #8 Expiration Notice [DEAL, inherits from parent]. Advance notice CoreLogic must give to opt out of renewal or terminate."),
  contract_value STRUCT<acv NUMERIC OPTIONS(description="Annual Contract Value: spend over 12 months (equal to tcv for terms of 12 months or less)."), tcv NUMERIC OPTIONS(description="Total Contract Value: total committed spend over the term.")> OPTIONS(description="Job Aid #9 ACV / Contract Value [DOCUMENT]. Annual Contract Value (12-month spend) and Total Contract Value (total committed spend)."),
  currency STRING OPTIONS(description="Job Aid #10 Currency [DEAL, inherits from parent]. Currency for pricing, invoicing and settlement."),
  fee_type STRING OPTIONS(description="Job Aid #11 Fee Type [DEAL, inherits from parent]. Pricing structure / payment model."),
  requestor STRING OPTIONS(description="Job Aid #12 Requestor [DEAL, inherits from parent, system of record: Coupa / Procurement intake]. Internal CoreLogic user who initiated the request and owns the budget."),
  vendor_signatory_email STRING OPTIONS(description="Job Aid #13 Email of Vendor Signatory [DOCUMENT]. Business email of the vendor's authorised signer."),
  corelogic_signatory STRUCT<name STRING OPTIONS(description="Full name of the CoreLogic signer."), title STRING OPTIONS(description="Job title of the CoreLogic signer.")> OPTIONS(description="Job Aid #14 CoreLogic Signatory [DOCUMENT]. CoreLogic officer executing the agreement."),
  bu_code_cost_centre STRUCT<bu_code STRING OPTIONS(description="Business unit code funding the spend."), cost_centre STRING OPTIONS(description="Cost centre charged.")> OPTIONS(description="Job Aid #15 BU Code & Cost Centre [DEAL, inherits from parent, system of record: Coupa / ERP]. Accounting identifiers funding the expenditure."),
  bu_poc STRING OPTIONS(description="Job Aid #16 BU POC [DEAL, inherits from parent, system of record: Procurement intake]. Primary internal operational contact / vendor manager."),
  ai_approval_ticket STRING OPTIONS(description="Job Aid #17 AI Approval / Ticket Number [DEAL, inherits from parent, system of record: ServiceNow / Archer / AI Governance]. Architecture/InfoSec/Privacy/AI governance approval ticket."),
  pr_number STRING OPTIONS(description="Job Aid #18 PR # [DEAL, inherits from parent, system of record: Coupa / Oracle ERP]. Purchase Request / requisition number authorising the spend."),
  identifiers STRUCT<agreement_numbers ARRAY<STRING> OPTIONS(description="Agreement, Salesforce AR and legacy license numbers from the file name and text (e.g. 00137796.0, 10341.01), plus agreement_id on the sell side."), docusign_envelope_ids ARRAY<STRING> OPTIONS(description="DocuSign envelope ids (upper case)."), template_ids ARRAY<STRING> OPTIONS(description="Conga template ids (CLv...), plus template_id on the sell side. Not used for linking: templates are shared across customers."), other_ids ARRAY<STRING> OPTIONS(description="Other reference numbers, e.g. ServiceNow SR numbers and Adobe Sign document refs.")> OPTIONS(description="Identifiers found in the document (AR numbers, DocuSign envelopes, Conga templates). The linker matches citations and envelopes on them."),
  field_provenance ARRAY<STRUCT<field_name STRING OPTIONS(description="The Job Aid column this entry describes."), source STRING OPTIONS(description="DOCUMENT | INHERITED | DEFAULT | NOT_FOUND | NOT_APPLICABLE | CLASSIFICATION | MANUAL (MANUAL = reviewer correction; kept on relink and re-extraction)"), source_document_id STRING OPTIONS(description="Document the value came from (differs from document_id when INHERITED)."), page INT64 OPTIONS(description="Page of the evidence (1-based)."), evidence_quote STRING OPTIONS(description="Verbatim text from the source document that supports the value."), confidence FLOAT64 OPTIONS(description="Confidence in the value (0-1); copied from the source document when INHERITED."), quote_verified BOOL OPTIONS(description="Evidence quote found in the text layer: verbatim ignoring whitespace/case/punctuation, or its words in order with small gaps (table columns interleaved by the text layer).")>> OPTIONS(description="One entry per Job Aid field, plus client_name (and document_type when a reviewer corrected it): where the value came from and the evidence."),
  extraction_confidence FLOAT64 OPTIONS(description="Mean confidence of the fields found in the document."),
  needs_review BOOL OPTIONS(description="True when review_reasons is not empty or processing failed."),
  review_reasons ARRAY<STRING> OPTIONS(description="Why the row needs review, one entry per reason, each starting with classification:, client:, field:, missing:, link: or processing:."),
  pipeline_version STRING OPTIONS(description="Version of the pipeline code that produced the row."),
  model_name STRING OPTIONS(description="Gemini models used: <classification model>+<extraction model>."),
  prompt_version STRING OPTIONS(description="Version of the classification, extraction and Job Aid metadata prompts, the pages read and the field set, e.g. v3-first-page-all."),
  processing_status STRING OPTIONS(description="SUCCESS | FAILED"),
  error_message STRING OPTIONS(description="Why processing failed (processing_status = FAILED); NULL otherwise."),
  extracted_at TIMESTAMP OPTIONS(description="When stage 1 classified and extracted the file."),
  row_updated_at TIMESTAMP OPTIONS(description="When the linker last wrote the row: a new result, or a change from relinking (e.g. a newly inherited value)."),
  PRIMARY KEY (document_id) NOT ENFORCED
)
CLUSTER BY client_id, counterparty_key, document_type
OPTIONS(description="Vendor-side contract metadata (19 Job Aid fields) with classification, identifiers and review columns. Relationships are in document_relationships and document_hierarchy. Source: Vendor Contract Metadata Extraction & Source of Truth Job Aid (Rev 1.0, 07-AUG-2026)");

-- Links between documents of the same side: one row per citation (matched or not) and per parent link.
-- Shared by both sides (column side).
CREATE TABLE IF NOT EXISTS `contract_metadata.document_relationships` (
  relationship_id STRING NOT NULL OPTIONS(description="<side>:<from_document_id>:citation:<n> for the n-th citation, or <side>:<from_document_id>:parent for a parent found without a citation (envelope, version) or set by a reviewer (MANUAL)."),
  side STRING NOT NULL OPTIONS(description="seller | vendor: the document table both documents are in."),
  client_id STRING OPTIONS(description="The client of the link (clients.client_id): the from-document's client, or the to-document's when the from-document has none. The linker never links documents of different clients; a reviewer's MANUAL parent of another client is kept and flagged for review. NULL when neither document has a client."),
  from_document_id STRING NOT NULL OPTIONS(description="The document that has the relationship (the amendment, SOW, draft, ...)."),
  from_file_name STRING OPTIONS(description="file_name of the from-document."),
  from_document_type STRING OPTIONS(description="document_type of the from-document."),
  relationship STRING OPTIONS(description="from --relationship--> to: AMENDS | AMENDS_AND_RESTATES | RENEWS | TERMINATES | ADDENDUM_TO | ISSUED_UNDER | VERSION_OF | RELATED_TO"),
  to_document_id STRING OPTIONS(description="The related document. NULL when the cited agreement has not been uploaded (UNMATCHED)."),
  to_file_name STRING OPTIONS(description="file_name of the to-document (copied in, so most questions need no join)."),
  to_document_type STRING OPTIONS(description="document_type of the to-document."),
  is_parent_link BOOL OPTIONS(description="True for the one link chosen as the from-document's parent (document_hierarchy.parent_document_id). At most one per document."),
  link_method STRING OPTIONS(description="REFERENCE_MATCH (a citation in the text) | ENVELOPE | VERSION_MATCH | MANUAL (a reviewer's parent link, kept by the linker; to_document_id NULL = the document has no parent)"),
  match_status STRING OPTIONS(description="Citations only (NULL otherwise): MATCHED | AMBIGUOUS (more than one document fits; the best is used) | UNMATCHED (not uploaded yet; matched automatically when it arrives)."),
  link_confidence FLOAT64 OPTIONS(description="Strength of the link (0-1): the citation match score (0.5 or more to match), the first-page similarity for VERSION_MATCH, 0.75 or 0.8 for ENVELOPE, as entered for MANUAL. NULL when UNMATCHED."),
  link_reason STRING OPTIONS(description="Evidence that matched, or why nothing matched."),
  citation_index INT64 OPTIONS(description="Citations only (NULL otherwise): position of the citation in the from-document (0-based). Citation rows are the stored copy of what a document cites; the linker re-matches them on every run."),
  referenced_document_type STRING OPTIONS(description="Citations only (NULL otherwise): how the from-document describes the cited agreement."),
  referenced_title STRING OPTIONS(description="Citations only (NULL otherwise): title of the cited agreement as written."),
  referenced_date DATE OPTIONS(description="Citations only (NULL otherwise): date the from-document gives for the cited agreement."),
  referenced_identifier STRING OPTIONS(description="Citations only (NULL otherwise): number of the cited agreement (agreement, SOW or license number) as written."),
  evidence_quote STRING OPTIONS(description="Citations only (NULL otherwise): text in the from-document that states the relationship."),
  evidence_page INT64 OPTIONS(description="Citations only (NULL otherwise): page of evidence_quote (1-based)."),
  linked_at TIMESTAMP OPTIONS(description="When the linker last changed this row."),
  PRIMARY KEY (relationship_id) NOT ENFORCED
)
CLUSTER BY side, client_id, from_document_id, to_document_id
OPTIONS(description="Document relationships (edges) for both sides, maintained by the linker, which never links documents of different clients. Reviewers correct a parent with a '<side>:<document_id>:parent' row and link_method = 'MANUAL', which the linker keeps.");

-- Contract trees: one row per document (both sides) with its parent, root, depth and root-first ancestor path.
-- Derived by the linker from the parent links in document_relationships.
CREATE TABLE IF NOT EXISTS `contract_metadata.document_hierarchy` (
  document_id STRING NOT NULL OPTIONS(description="The document (document_id in the side's document table)."),
  side STRING NOT NULL OPTIONS(description="seller | vendor"),
  client_id STRING OPTIONS(description="The document's client (clients.client_id, copied in). One client per contract family: every document of a tree has the client of the tree, unless a reviewer set another client (client_match MANUAL) or a parent of another client (link_method MANUAL; flagged for review)."),
  file_name STRING OPTIONS(description="file_name of the document (copied in)."),
  document_type STRING OPTIONS(description="document_type of the document (copied in)."),
  root_document_id STRING NOT NULL OPTIONS(description="Top of the tree; identifies the contract family (the same for the root and all its descendants). A standalone document is its own root."),
  parent_document_id STRING OPTIONS(description="Immediate parent: to_document_id of this document's is_parent_link row in document_relationships. NULL for a root or standalone document."),
  parent_relationship STRING OPTIONS(description="This document --relationship--> parent: AMENDS | AMENDS_AND_RESTATES | RENEWS | TERMINATES | ADDENDUM_TO | ISSUED_UNDER | VERSION_OF"),
  depth INT64 OPTIONS(description="0 = root or standalone, 1 = child of the root, 2 = grandchild, ..."),
  ancestor_document_ids ARRAY<STRING> OPTIONS(description="Root-first path from the root down to the parent (the document itself excluded). Descendants of X: WHERE X IN UNNEST(ancestor_document_ids)."),
  family_role STRING OPTIONS(description="STANDALONE (no parent, no children) | ROOT (no parent, has children) | CHILD"),
  family_size INT64 OPTIONS(description="Number of documents with this root_document_id."),
  is_latest_version BOOL OPTIONS(description="False for an earlier copy (draft, partially signed) superseded by a later version."),
  superseded_by_document_id STRING OPTIONS(description="The latest copy of the same document when is_latest_version is false."),
  updated_at TIMESTAMP OPTIONS(description="When the linker last changed this row."),
  PRIMARY KEY (document_id) NOT ENFORCED
)
CLUSTER BY side, client_id, root_document_id
OPTIONS(description="Place of every document in its contract tree (parent, root, depth, ancestors, versions) for both sides, maintained by the linker. One client per tree.");

-- Reviewer decisions from the UI's Human review page: one row per decision (both sides), append-only.
-- The corrections themselves are written to the tables above as MANUAL values. The UI creates this table on the
-- first decision when it does not exist.
CREATE TABLE IF NOT EXISTS `contract_metadata.review_decisions` (
  decision_id STRING NOT NULL OPTIONS(description="Primary key: UUIDv4 of the decision."),
  side STRING NOT NULL OPTIONS(description="seller | vendor: the document table of the document."),
  document_id STRING NOT NULL OPTIONS(description="The reviewed document (document_id in the side's document table)."),
  client_id STRING OPTIONS(description="The document's client after the decision (clients.client_id, copied in)."),
  file_name STRING OPTIONS(description="file_name of the document (copied in)."),
  decision STRING NOT NULL OPTIONS(description="APPROVED (the metadata is correct, after the corrections in changes) | REJECTED (not usable as extracted; see comment) | CORRECTED (corrections saved, review not finished) | REEXTRACT_REQUESTED (the file should be extracted again) | REOPENED (back to the review queue). The latest decision sets the document's review status in the UI until the file is extracted again."),
  reviewer STRING OPTIONS(description="Who decided: the signed-in user's email, else the account running the UI."),
  comment STRING OPTIONS(description="The reviewer's note; required for REJECTED."),
  changes ARRAY<STRUCT<field_name STRING OPTIONS(description="What changed: a Job Aid column, client_name, client_id, document_type, parent_document_id or parent_relationship."), old_value STRING OPTIONS(description="Value before the change, as text (JSON for lists and structs); NULL when empty."), new_value STRING OPTIONS(description="Value after the change, as text (JSON for lists and structs); NULL when cleared, '(automatic)' when the reviewer handed client_id or the parent back to the linker.")>> OPTIONS(description="Corrections saved with the decision, one entry per changed value. They are written to the document tables as MANUAL values (field_provenance.source, client_match, link_method)."),
  extracted_at TIMESTAMP OPTIONS(description="extracted_at of the document when it was reviewed: the extraction the decision is about."),
  decided_at TIMESTAMP NOT NULL OPTIONS(description="When the decision was recorded."),
  PRIMARY KEY (decision_id) NOT ENFORCED
)
CLUSTER BY side, document_id
OPTIONS(description="Audit trail of the reviewers' decisions (approve, reject, correct, re-extract, reopen) for both sides. The latest decision per document sets its review status in the UI until the file is extracted again.");
