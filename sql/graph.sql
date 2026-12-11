-- BigQuery Graph over the contract tables: documents and clients are the nodes; document_relationships rows (links
-- between documents) and each document's client (BELONGS_TO) are the edges.
-- Run after sql/tables.sql, in the same dataset:
--   bq query --use_legacy_sql=false --project_id=<project> < sql/graph.sql
-- One graph, contract_graph, for queries and the BigQuery Studio graph view. Every link is a LINKS_TO edge, and its
-- type (AMENDS, RENEWS, VERSION_OF, ...) is the edge's relationship property.
-- Nothing is copied: the views and the graph are definitions over the tables the linker already maintains, so a query
-- always sees the linker's latest rows (no refresh step). A graph stores the column list it was created with, so
-- re-run this file after any column change to these tables: a new column is not a property until then, and a dropped
-- or renamed column makes every query on the graph fail until then.

-- Both sides' documents as one node table. An edge definition references one node table for each end, and the shared
-- document_relationships table holds the links of both sides. With the two document tables as separate node tables the
-- edge table would have to be declared twice (seller and vendor); because those tables declare PRIMARY KEY (NOT
-- ENFORCED), BigQuery skips the edge-to-node join when a query reads only document ids and edge properties, and every
-- edge would come back twice. The view has no key constraint, so the join always happens and an edge is returned only
-- when both of its documents exist (measured in the POC, see archive/design_v3/BIGQUERY_GRAPH_ANALYSIS.md).
-- agreement_display_name is the node's caption in the BigQuery Studio graph view, which shows a node's label and its
-- first property in alphabetical order: the agreement name, else the file name without folder and extension, cut to 60
-- characters. Its name sorts before every other column (agreement_d < agreement_e); keep it first when adding columns.
-- client_code comes from the clients table (the document tables hold only client_id).
CREATE OR REPLACE VIEW `contract_metadata.documents`
OPTIONS(description="Sell-side and vendor documents in one view (common columns, plus the client_code of the document's client): the node table of contract_graph. agreement_display_name is the node caption in the graph view. Other columns: join the side's table on document_id.")
AS
WITH docs AS (
  SELECT
    document_id, 'seller' AS side, client_id, client_name, client_name_source, client_match, file_name, gcs_uri,
    document_type, document_subtype, execution_status, account AS counterparty, counterparty_key, counterparty_aliases,
    agreement_name, agreement_effective_date, fully_executed_date, expiration_date AS end_date, currency, needs_review,
    processing_status, uploaded_at, row_updated_at
  FROM `contract_metadata.sell_side_contract_metadata`
  UNION ALL
  SELECT
    document_id, 'vendor' AS side, client_id, client_name, client_name_source, client_match, file_name, gcs_uri,
    document_type, document_subtype, execution_status, vendor_name AS counterparty, counterparty_key, counterparty_aliases,
    agreement_name, agreement_effective_date, fully_executed_date, agreement_end_date AS end_date, currency, needs_review,
    processing_status, uploaded_at, row_updated_at
  FROM `contract_metadata.vendor_contract_metadata`
)
SELECT
  REGEXP_REPLACE(COALESCE(NULLIF(TRIM(d.agreement_name), ''), REGEXP_EXTRACT(d.file_name, r'([^/]+?)(?:\.\w{2,5})?$')),
                 r'(?s)^(.{57}).{4,}$', r'\1...') AS agreement_display_name,
  d.document_id, d.side, d.client_id, c.client_code, d.* EXCEPT (document_id, side, client_id)
FROM docs AS d
LEFT JOIN `contract_metadata.clients` AS c ON c.client_id = d.client_id;

-- (document)-[BELONGS_TO]->(client): every document with its client. Only documents whose client_id is in the clients
-- table: clients declares PRIMARY KEY (NOT ENFORCED), so BigQuery may skip the edge-to-node join (see above) and would
-- then return an edge to a client that does not exist.
CREATE OR REPLACE VIEW `contract_metadata.document_clients`
OPTIONS(description="Edge table of BELONGS_TO (document -> its client) in contract_graph: one row per document whose client_id is in the clients table. Defined in sql/graph.sql.")
AS
SELECT d.document_id, d.side, d.client_id, d.client_match
FROM `contract_metadata.documents` AS d
JOIN `contract_metadata.clients` AS c ON c.client_id = d.client_id;

-- (child)-[LINKS_TO]->(parent or cited document), one edge per document_relationships row with a to_document_id.
-- Rows with to_document_id NULL (UNMATCHED citations, a reviewer's "no parent" row) are not edges; query them with SQL.
-- The contract tree is the edges with is_parent_link = TRUE (at most one per document); the other edges are citations
-- that were not chosen as the parent (for example an amendment that also cites the MSA) and RELATED_TO links.
-- Filter on the relationship property for one link type: -[l:LINKS_TO WHERE l.relationship = 'AMENDS']->.
-- (document)-[BELONGS_TO]->(client) adds the client, so one client's contract trees are
--   (c:Client {client_code: 'UWM'})<-[:BELONGS_TO]-(d:Document)-[l:LINKS_TO WHERE l.is_parent_link]->(p:Document)
-- Name the edge label in a pattern: an unlabelled -[e]-> also matches BELONGS_TO.
CREATE OR REPLACE PROPERTY GRAPH `contract_metadata.contract_graph`
  NODE TABLES (
    `contract_metadata.documents` AS Document
      KEY (document_id)
      LABEL Document PROPERTIES ARE ALL COLUMNS,
    `contract_metadata.clients` AS Client
      KEY (client_id)
      LABEL Client PROPERTIES ARE ALL COLUMNS
  )
  EDGE TABLES (
    `contract_metadata.document_relationships` AS Relationship
      KEY (relationship_id)
      SOURCE KEY (from_document_id) REFERENCES Document (document_id)
      DESTINATION KEY (to_document_id) REFERENCES Document (document_id)
      LABEL LINKS_TO PROPERTIES ARE ALL COLUMNS,
    `contract_metadata.document_clients` AS BELONGS_TO
      KEY (document_id)
      SOURCE KEY (document_id) REFERENCES Document (document_id)
      DESTINATION KEY (client_id) REFERENCES Client (client_id)
      LABEL BELONGS_TO PROPERTIES ARE ALL COLUMNS
  )
  OPTIONS (description = "Contract documents (label Document), their links (label LINKS_TO, child -> parent or cited document; the relationship property is the link type and the is_parent_link edges form the contract tree) and their clients (label Client, document -[BELONGS_TO]-> client). Defined in sql/graph.sql.");
