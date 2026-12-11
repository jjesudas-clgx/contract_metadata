# Contract metadata pipeline

One command takes the contracts in `data/` through the Cotality LiteLLM proxy (Gemini) and into BigQuery:

```
data/<side>/*.pdf|docx|doc --extract--> output/results --link--> BigQuery tables --export--> output/reports
                            (classify +                  (document table, clients,
                             extract fields)              relationships, contract hierarchy)
```

For now the pipeline extracts the **relationship** field set: the fields the linker needs to group documents into
contract families (agreement name, counterparty, dates, agreement id, ...) plus the classification, execution status,
identifiers and the agreements each document cites. Other Job Aid columns stay as they are (NULL for new rows).

Every document belongs to a **client** (the customer on the sell side, the supplier on the vendor side: UWM, JPMorgan
Chase, NTT DATA, Oracle, ...), and contract families are built per client: a parent and all its children have the same
client. See [Clients](#clients).

## Layout

| Path | Contents |
| --- | --- |
| `run_pipeline.py` | Entry point. |
| `contract_pipeline/` | The pipeline package (see below). |
| `prompts/*.txt` | Prompt templates (`${name}` placeholders, Python `string.Template`). |
| `config/seller.json`, `config/vendor.json` | Document types, fields (Job Aid), field sets, review rules: the single source of truth for columns, prompts and response schemas. |
| `config/clients.json` | Registered clients: client_id, code, legal name and the names the documents use. |
| `sql/tables.sql`, `sql/graph.sql` | BigQuery DDL: the five tables, then the views and the property graph over them. |
| `DATA_DICTIONARY.md` | What every BigQuery table, view and column holds, why it is there and how it is filled. |
| `data/seller/`, `data/vendor/` | Input contracts (local only, not in source control). |
| `output/` | Generated: results, reports, logs, LiteLLM spend ledger. |
| `archive/` | Earlier designs (`design`, `design_v2`, `design_v3`) and reference documents. Not used by the pipeline. |

`contract_pipeline/` modules:

| Module | Role |
| --- | --- |
| `cli.py` | Command line, logging, runs the steps. |
| `pipeline.py` | The extract and link steps for one side. |
| `parse.py` | File bytes to page texts and identifiers; first-page slicing. |
| `prompts.py` | Renders `prompts/*.txt`; `PROMPT_VERSION`. |
| `llm.py` | LiteLLM client and the hard spend cap (`BudgetLedger`). |
| `extractor.py` | One file to one result row (classification, fields, client name, citations). |
| `linker.py` | Results to BigQuery rows: each document's client, `document_relationships` and `document_hierarchy`. |
| `clients.py` | Client registry (`config/clients.json`), client name to client, rows of the `clients` table. |
| `normalize.py` | Value normalisation (dates, counterparty names, currency, ...). |
| `schema.py` | BigQuery and LLM response schemas, derived from the config. |
| `config.py`, `settings.py` | `config/<side>.json` and `.env` loading. |
| `store.py` | Local result store and BigQuery access. |
| `export.py` | CSV reports, the clients report and the family trees by client. |

## Setup (once)

Python 3.11 or newer (tested with 3.14), from the project folder in PowerShell:

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env      # then set LITELLM_API_BASE and LITELLM_API_KEY in .env
gcloud auth login                # BigQuery access
```

BigQuery credentials are taken from, in order: `GOOGLE_OAUTH_ACCESS_TOKEN`, Application Default Credentials
(`gcloud auth application-default login`), then the gcloud CLI login (`gcloud auth print-access-token`). With user
credentials, google-auth warns "authenticated using end user credentials ... without a quota project"; BigQuery works
without one (jobs are billed to `BQ_PROJECT`). `gcloud auth application-default set-quota-project <project>` removes the
warning, but applies to every program that uses your Application Default Credentials.

The tables, views and graph already exist in `clgx-agfinanceag-app-dev-88a5.contract_metadata`. For a new dataset,
have it created first (`CREATE SCHEMA` needs `bigquery.datasets.create`), then run `sql/tables.sql` and then
`sql/graph.sql` (see the header of each file). `CREATE TABLE IF NOT EXISTS` does not change
an existing table: to add new columns (such as the client columns) to a dataset created earlier, drop the graph and
then the tables, run both files again and rerun the pipeline (rows written by reviewers in BigQuery are lost).

## Run

```powershell
.venv\Scripts\python run_pipeline.py                            # both sides: extract, link, export
.venv\Scripts\python run_pipeline.py --side vendor --limit 1    # try one file
.venv\Scripts\python run_pipeline.py --steps link,export        # no LLM calls: load new results, refresh reports
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--side seller\|vendor\|both` | `both` | Sides to extract and link (export always covers both). |
| `--steps` | `extract,link,export` | Comma-separated subset of the steps. |
| `--pages first\|all` | `first` | Read only page 1 of each PDF, or every page. |
| `--fields` | `relationship` | Field set from the config's `field_sets`, or `all` for every Job Aid field. |
| `--only TEXT` | | Only files whose path (relative to the input folder) contains TEXT. |
| `--limit N` | | At most N files per side. |
| `--workers N` | `4` | Parallel LLM requests. |
| `--budget USD` | `LITELLM_BUDGET_USD` or 50 | Hard cap on the cumulative LiteLLM spend. |
| `--reasoning-effort` | `LITELLM_REASONING_EFFORT` or `low` | Passed to the model (`none` to omit). |
| `--force` | | Re-extract files that already have an up-to-date result. |
| `--reload` | | Link: reload every stored result, not only new ones (e.g. after the tables were reset). |
| `--env-file PATH` | `.env` | Settings file; environment variables override it. |

Exit code: 0 success, 1 some files failed, the budget cap stopped the run or a step raised an error (see the log),
2 configuration error, 130 interrupted (Ctrl+C).

## What each step does

1. **extract**: for every file of `data/<side>` (recursive), sends page 1 (or every page) to the model twice:
   classification, then extraction of the field set and the client's name. Scanned pages are sent as the PDF so the
   model reads the image.
   The result is written to `output/results/<side>/pending/<document_id>.json`. A file that already has a successful
   result for the same prompts, pages and field set is skipped, so an interrupted run continues where it stopped. A
   file that cannot be read or is rejected by the model gets a `FAILED` row with the reason in `error_message`.
2. **link**: loads the pending results into BigQuery: the side's document table (with each document's client),
   `document_relationships` (one row per citation and parent link), `document_hierarchy` (each document's parent, root
   and depth in its contract family) and the `clients` table. Loaded results move to `output/results/<side>/loaded/`.
3. **export**: writes `output/reports/`: one CSV per table, `clients.csv` (documents and families of each client),
   `family_trees.txt` (readable contract families, grouped by client) and `summary.json`.

`document_id` is a UUIDv5 of `<side>/<path relative to the input folder>`, so rerunning a file updates its rows instead
of adding new ones. A file that is renamed or moved gets a new `document_id`; delete the old row in BigQuery.

`prompt_version` on every row records the prompt wording, the pages read and the field set, for example
`v2-first-page-relationship` (v2 added the client name; results of v1 are re-extracted on the next run). After
changing a prompt template, bump `PROMPT_VERSION` in `contract_pipeline/prompts.py` so the next run re-extracts every
file.

## Clients

Every document belongs to one client: the company Cotality contracts with (the customer on the sell side, the supplier
on the vendor side). The linker links documents of the same client only, so a contract family (a root and all its
descendants, at any depth) has one client, and agreements of two clients never end up in one tree, even when they cite
the same agreement number or share a DocuSign envelope.

- **The name** (`client_name`) is extracted as written in the parties clause of the first paragraph ("... between
  CoreLogic Solutions, LLC and United Wholesale Mortgage, LLC ..."), otherwise from the opening block of page 1
  (letterhead, company name, a "Customer:" field); `client_name_source` says which. Signature blocks, notice
  addresses, later pages, file names and folder names are never used (documents will be uploaded to GCS without a
  folder structure), and Cotality/CoreLogic entities are never the client.
- **The client** (`client_id`, `client_match`) is set by the linker:
  `REGISTRY` the name, or a former or d/b/a name it states, matches a client of `config/clients.json`;
  `AUTO` an unregistered name: the pipeline creates the client (`registered = false`, client_id = UUIDv5 of the
  normalised name, so it never changes);
  `FAMILY` the document names no client (or an unregistered one that differs): it takes its family's client;
  `MANUAL` set by a reviewer in BigQuery; the pipeline keeps it.
- **No client:** when neither page 1 nor the contract family names a client (for example an NDA that names the other
  party only in its signature block), `client_id` is NULL and the row gets the review reason
  "client: no client named in the first paragraph ...". A reviewer sets the client in BigQuery (`client_id`, and
  `client_match = 'MANUAL'`).
- Conflicts get a `client:` review reason, for example a document that names another client than its family's, or a
  name that matches two registered clients. A parent candidate of another client is rejected (`link:` reason).

To register a client, add it to `config/clients.json`:

```json
{"client_id": "<a new UUID; never change or reuse it>", "client_code": "UWM",
 "client_name": "United Wholesale Mortgage, LLC", "aliases": ["united wholesale mortgage", "united shore financial services"]}
```

Aliases are compared after normalisation (lower case, without punctuation and legal suffixes such as LLC, Inc., N.A.);
`name*` also matches every name that starts with it. To register a client the pipeline created, use its client_id from
the `clients` table so its rows keep their id. A change to the file needs no LLM calls: the next link run relinks every
stored result (`--steps link,export`).

One client's contract trees, in SQL (depth-first) and GQL (parent links):

```sql
SELECT h.side, h.depth, h.file_name, h.document_type, h.parent_relationship, h.root_document_id
FROM `contract_metadata.document_hierarchy` AS h
JOIN `contract_metadata.clients` AS c USING (client_id)
WHERE c.client_code = 'UWM'
ORDER BY h.side, h.root_document_id, ARRAY_TO_STRING(ARRAY_CONCAT(h.ancestor_document_ids, [h.document_id]), '/');

GRAPH `contract_metadata.contract_graph`
MATCH (c:Client {client_code: 'UWM'})<-[:BELONGS_TO]-(child:Document)-[l:LINKS_TO WHERE l.is_parent_link]->(parent:Document)
RETURN parent.file_name AS parent, l.relationship, child.file_name AS child
ORDER BY parent, child;
```

## Field sets

`config/<side>.json` holds every Job Aid field under `fields` and named subsets under `field_sets`. A run extracts and
writes only its field set's columns; the classification, identifiers, citations and review columns are always
written. To add a field to the relationship set, add its name to `field_sets.relationship` and rerun with `--force`.
Results must be linked with the field set they were extracted with; the link step stops with an error otherwise.

## Cost and spend cap

Page 1 costs about one cent per document (the current 137 files: about $1.70). Every call first reserves its
worst-case cost against the cap, and the actual cost reported by the proxy is recorded afterwards, so the cumulative
spend never exceeds `LITELLM_BUDGET_USD` (or `--budget`). The ledger is `output/litellm_spend.json`, with one line per
call in `output/litellm_spend_calls.jsonl`. When the cap is reached the run stops and reports it; raise the cap to
continue. The LiteLLM key is shared: `output/key_spend_snapshots.jsonl` records the key's total spend before and after
each run.

## Outputs

| Path | Contents |
| --- | --- |
| `output/results/<side>/pending/`, `loaded/` | One JSON result per document, before and after the link step. |
| `output/reports/` | `<table>.csv`, `clients.csv`, `family_trees.txt`, `summary.json`. |
| `output/logs/run_<timestamp>.log` | Full log of each run. |
| `output/litellm_spend.json`, `litellm_spend_calls.jsonl`, `key_spend_snapshots.jsonl` | LiteLLM spend. |

## BigQuery objects

| Object | Contents |
| --- | --- |
| `sell_side_contract_metadata`, `vendor_contract_metadata` | One row per document, with its client. |
| `clients` | One row per client of either side: registered (`config/clients.json`) or created by the pipeline. |
| `document_relationships` | Links between documents of the same side and client (citations and parent links). |
| `document_hierarchy` | One row per document: client, parent, root, depth, family size and role. |
| `documents`, `document_clients` (views) | Both sides' documents in one view (with `client_code`); each document's client. |
| `contract_graph` | Property graph (GQL) over the documents, clients and links; a link's type is its `relationship` property. |

Every table, view and column, with its purpose, codes and example queries: [DATA_DICTIONARY.md](DATA_DICTIONARY.md).

## Not yet done

Unit tests (pytest) will be added once the whole pipeline is in place.
