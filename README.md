# Contract metadata pipeline

One command takes the contracts in the contracts bucket (`CONTRACTS_BUCKET`) through the Cotality LiteLLM proxy (Gemini)
and into BigQuery:

```
gs://<bucket>/<side>_data/<files> --extract--> output/results --link--> BigQuery tables --export--> output/reports
                                   (classify +                  (document table, clients,
                                    Job Aid metadata +           relationships, contract hierarchy)
                                    relationship fields)
```

A run extracts **every Job Aid field** (42 sell-side, 19 buy-side) into `sell_side_contract_metadata` and
`vendor_contract_metadata`, plus the classification, execution status, identifiers and the agreements each document
cites, and the linker turns these into contract families (`document_relationships`, `document_hierarchy`). The Job Aid
values come from the contract team's metadata extraction (`prompts/metadata_seller.txt`, `prompts/metadata_vendor.txt`,
used verbatim), which reads the whole document. See [What each step does](#what-each-step-does).

Every document belongs to a **client** (the customer on the sell side, the supplier on the vendor side: UWM, JPMorgan
Chase, NTT DATA, Oracle, ...), and contract families are built per client: a parent and all its children have the same
client. See [Clients](#clients).

## Layout

| Path | Contents |
| --- | --- |
| `run_pipeline.py` | Entry point. |
| `contract_pipeline/` | The pipeline package (see below). |
| `prompts/*.txt` | Prompt templates (`${name}` placeholders, Python `string.Template`). `metadata_seller.txt` and `metadata_vendor.txt` are the contract team's Job Aid extraction prompts, sent as they are (no placeholders). |
| `config/seller.json`, `config/vendor.json` | Document types, fields (Job Aid), field sets, the metadata prompt and how its answers map to the columns, review rules: the single source of truth for columns, prompts and response schemas. |
| `config/clients.json` | Registered clients: client_id, code, legal name and the names the documents use. |
| `sql/tables.sql`, `sql/graph.sql` | BigQuery DDL: the six tables, then the views and the property graph over them. |
| `ui/` | Contract Intelligence, the Streamlit UI over the BigQuery data (see [User interface](#user-interface)). |
| `DATA_DICTIONARY.md` | What every BigQuery table, view and column holds, why it is there and how it is filled. |
| `data/seller/`, `data/vendor/` | Optional local input folders, read only with `--source local` (not in source control). The contracts, with their subfolders, are in `gs://clgx-docintdisco-app-reg-uc238/contract-metadata/seller_data/` and `.../vendor_data/`, which the pipeline and the UI read. |
| `output/` | Generated: results, reports, logs, LiteLLM spend ledger. |
| `archive/` | Earlier designs (`design`, `design_v2`, `design_v3`) and reference documents. Not used by the pipeline. |

`contract_pipeline/` modules:

| Module | Role |
| --- | --- |
| `cli.py` | Command line, logging, runs the steps. |
| `pipeline.py` | The extract and link steps for one side. |
| `parse.py` | File bytes to page texts and identifiers (PDF, Word, Outlook emails with their attachments, and images as a scanned page per frame); finds each document's introduction and slices the leading pages for first-page runs. |
| `outlook.py` | Reads Outlook `.msg` files (with `olefile`): sender, recipients, date, subject, the body (plain text, HTML or compressed RTF) and the attachments, including attached emails. |
| `prompts.py` | Renders `prompts/*.txt`; `PROMPT_VERSION`. |
| `metadata.py` | The Job Aid metadata call: its prompt and answer template, and the mapping of its answer to the columns. |
| `llm.py` | LiteLLM client, transcription of scanned documents too large to attach, and the ledger of cost and tokens (`SpendLedger`). |
| `extractor.py` | One file to one result row (classification, Job Aid metadata, relationship fields, client name, citations). |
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

The tables, views and graph already exist in `clgx-docintdisco-app-reg-79bd.contract_metadata` (copied with every row
from `clgx-agfinanceag-app-dev-88a5.contract_metadata`, which still exists but is no longer updated by the pipeline; the
`seller_extraction` and `vendor_extraction` tables in the same dataset are not used by the pipeline). For a new dataset,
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
| `--pages first\|all` | `first` | Pages the classification and relationship-field calls read: page 1 of each file (or up to its introduction when that starts on a later page), or every page. The metadata call always reads every page. |
| `--fields` | `all` | `all`: every Job Aid field (the metadata call plus the relationship-field call). Or a field set from the config's `field_sets` (e.g. `relationship`): only its fields, from the relationship-field call, no metadata call. |
| `--source bucket\|local` | `bucket` when `CONTRACTS_BUCKET` is set, else `local` | Extract: read the files from the contracts bucket (`<CONTRACTS_BUCKET>/<side>_data/`), or from the local input folders (`SELLER_INPUT_DIR`, `VENDOR_INPUT_DIR`). |
| `--only TEXT` | | Only files whose path (relative to the side's folder) contains TEXT. |
| `--limit N` | | At most N files per side. |
| `--workers N` | `4` | Parallel LLM requests. |
| `--reasoning-effort` | `LITELLM_REASONING_EFFORT` or `medium` | Passed to the model (`none` to omit). |
| `--force` | | Re-extract files that already have an up-to-date result. |
| `--reload` | | Link: reload every stored result, not only new ones (e.g. after the tables were reset). |
| `--env-file PATH` | `.env` | Settings file; environment variables override it. |

Exit code: 0 success, 1 some files failed or a step raised an error (see the log),
2 configuration error, 130 interrupted (Ctrl+C).

## User interface

*Contract Intelligence* is a Streamlit app over the tables the pipeline writes. It reads BigQuery with the same `.env`
settings and credentials as the pipeline. Application Default Credentials are the most reliable for it, because the
gcloud CLI token expires after about an hour.

```powershell
.venv\Scripts\python -m pip install -r requirements-ui.txt
gcloud auth application-default login
.venv\Scripts\streamlit run ui/streamlit_app.py    # from the project folder; opens http://localhost:8501
```

| Page | What it is for |
| --- | --- |
| Operations dashboard | Headline figures with trends, document intake over time, pipeline coverage, the client portfolio and mix, the document mix and the exception queue. Each exception category opens its documents, with a CSV download and a button that starts reviewing them. |
| Document repository | Every contract file, with search and filters (type, status, client, a date range, execution, family role, latest versions, scanned). Preview a document's metadata, versions and links, and see every Job Aid field extracted from it (42 sell-side, 18 vendor) with its value, where it was found, the confidence and the evidence, downloadable as CSV; read the file page by page; upload new files (see below). |
| Contract relationships | The contract families of a client, a document or the whole portfolio as an interactive graph, including agreements that are cited but not uploaded. Click a document or a link to see its metadata and evidence, then open it for review; a link between two uploaded documents also shows what changed between them. |
| Contract changes | What changed between a client's documents, as judged by the LLM only: no rule-based comparison. The model (`assistant_model`, prompt `prompts/document_changes.txt`) reads both documents in full, with scanned pages transcribed, plus their extracted fields as a guide. It lists each change in substance (changed, added or removed) with the earlier and later value, its significance, an explanation and the page and quote where it appears. Checks run only when you press **Check changes with AI**, are kept in `output/change_checks/`, and are checked again automatically once either document is re-extracted, or on **Check again**. Cost goes to `output/assistant_spend.json`. **Versions of a document** (the default view): for one client, the documents that have more than one version, meaning documents joined by `VERSION_OF` (an earlier draft or partially signed copy and the latest copy) and, optionally, `AMENDS_AND_RESTATES` (on by default), `RENEWS` or `AMENDS`. Pick a document to see its versions side by side, version 1 first, each with its file, type, dates, execution status, how it links to the earlier version and what the AI found changed from version 1. Three views follow: **What changed (AI)**, version 1 compared with each later version, as a CSV download; **Fields side by side**, the extracted fields of every version, with the fields the AI found changed highlighted; and **Pages**, the same page of each file side by side. **All related documents**: every pair of uploaded documents the pipeline linked, as Document · relationship · Related document with the stored relationship (`ISSUED_UNDER`, `RELATED_TO`, `ADDENDUM_TO`, `AMENDS`, `AMENDS_AND_RESTATES`, `TERMINATES`, `RENEWS`, `VERSION_OF`; for example SOW 1 `VERSION_OF` SOW 2), and what the AI finds changed from the earlier document of the pair to the later one. A document status table shows, for every document, whether a later document amended, amended and restated, renewed, terminated or superseded it (Amended, Amended and restated, Renewed, Terminated, Superseded or Current), by which documents and when it was last updated. On Contract relationships, a selected link's **What changed** shows the same AI check. |
| Human review | Work through a review queue: check each value against the highlighted evidence on its page, correct fields, the client, the document type and the parent link, then approve, reject or request re-extraction. |
| AI contract assistant | Chat about the contracts. The assistant answers from read-only SQL over BigQuery, full-text search of the contract pages and the contract families, and cites the documents and pages it used. |

The sidebar filters every page by contract side, and pages link to each other (for example from a graph node to its
review). Data is cached for 15 minutes; **Refresh data** reloads it. Times are shown in the browser's time zone. The
**Manual upload** switch in the sidebar's bottom-left corner swaps the six pages for the manual upload page (see
below) and back; the dashboard page you were on and its contract side are kept.

UI settings, in `.env` (see `.env.example`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `CONTRACTS_BUCKET` | (empty) | `gs://bucket` or `gs://bucket/folder`: where the contract files are, as `<location>/<side>_data/<file name>` (`seller_data/` or `vendor_data/`). The UI reads the original files from it and uploads new files to it (Document repository and manual upload page), and the pipeline extracts from it. Uploading and processing are disabled while it is empty. Needs the Storage Object Creator and Storage Object Viewer roles on the bucket. |
| `ASSISTANT_MODEL` | `LITELLM_MODEL` | Model of the AI assistant, through the same LiteLLM proxy. Without a LiteLLM key the assistant answers with the best matching passages instead. |

Notes:

- **Uploads.** The repository lists files in `CONTRACTS_BUCKET` that are not in BigQuery yet as *waiting for the
  pipeline*. Process them from the manual upload page, or with `run_pipeline.py`.
- **Manual upload.** Add sell-side and vendor contracts (PDF, Word, Outlook `.msg` emails, and TIFF, PNG, JPEG, GIF,
  BMP or WebP images) by selecting files, selecting a folder or
  typing the path of a folder on the machine running the UI; folders are read with their subfolders. The page checks
  each file before **Upload**: a file whose name or content (MD5) is already in the bucket, or that repeats another
  selected file, is not uploaded, and no file in the bucket is ever replaced. **Start processing** runs the pipeline on
  the bucket's `seller_data/` and `vendor_data/` folders in the background: it extracts the new files with LiteLLM
  (`LITELLM_API_BASE` and `LITELLM_API_KEY` must be set), links their
  relationships and writes both to BigQuery, as `--steps extract,link` does. A file is skipped when its document
  (side and path in the folder) is already in BigQuery or has a stored result, or when a processed file of the same
  side has the same content, so nothing is processed twice. Documents whose extraction failed are retried only when
  **Retry documents that failed before** is ticked. One run at a time; the page shows its progress (with the LiteLLM
  cost and tokens so far), can stop it after the files in progress, and summarises the result, including the run's
  LiteLLM cost, input, output and reasoning tokens and calls, in total and per document. The log is
  `output/logs/ui_ingest_<timestamp>.log`.
- **Reading files.** Every page reads the original files from Cloud Storage only, never from local folders: page
  images, the highlighted evidence, the reader, downloads and the assistant's page search use the document's `gs://`
  URI or, for a document stored with another URI (such as `file:///` from a `--source local` run),
  `<CONTRACTS_BUCKET>/<side>_data/<file name>`. Emails and images are shown page by page as the PDF the pipeline
  read (an email's own pages, then its attachments); downloads are the original file.
- **Review decisions.** Corrections are written to the document and relationship tables as `MANUAL` values (which
  later runs keep), the affected contract family is relinked, and each decision is appended to `review_decisions`.
  The UI creates that table on the first decision if it does not exist. Saving is refused while a pipeline run is
  linking the same side; try again when it has finished. *Re-extract* runs `run_pipeline.py --source bucket` for the
  one file, which needs the LiteLLM key and the file in the contracts bucket.
- The UI's theme and the Cotality logos are in `ui/.streamlit/config.toml` and `ui/assets/`.

## What each step does

1. **extract**: for every file of the side's folder, `<CONTRACTS_BUCKET>/<side>_data/` (or `data/<side>` with
   `--source local`; recursive), three model calls:
   - *classification* of page 1 (or of the pages up to the introduction, see below; every page with `--pages all`):
     document type and subtype;
   - *Job Aid metadata* of the **whole document**: the contract team's prompt (`prompts/metadata_<side>.txt`, used
     verbatim) answers every Job Aid field with its value, evidence, page and confidence. `metadata` entries in
     `config/<side>.json` map answer keys to columns where the names or shapes differ (for example the vendor
     `contract_acv` and `total_contract_value` answers fill `contract_value`);
   - *relationship fields* of the same pages as the classification: execution status, identifiers, the agreements the
     document cites, the client's name, and the fields the linker relies on (agreement id and name, counterparty,
     effective and executed dates) as a fallback.

   **Pages read for classification and relationships.** A contract's introduction is the opening paragraph that names
   the document and its parties, or the agreement it is issued under ("This Amendment No. 2 is made by and between
   ...", "WHEREAS ...", "This SOW is issued under the Master Services Agreement dated ...", "Applicable Agreement:
   ..."). When page 1 holds it, only page 1 is read. When page 1 is a cover page, a table of contents, an e-signature
   certificate, a cover letter or an order summary, the pipeline looks for the introduction on the next pages (up to
   page 20) and reads page 1 up to that page, so the client and the cited parent agreement come from the introduction.
   A document without a recognisable introduction (a letter, a scan) is read from page 1 only.

   **File types.** The format is detected from the file's content (`file_type`), so a misnamed file is still read. A
   PDF is read as it is, a `.docx` as its text (one page); a legacy `.doc` is converted to PDF with LibreOffice
   (`soffice` on `PATH`). An image (`.tif`, `.tiff`, `.png`, `.jpg`, `.jpeg`, `.gif`, `.bmp`, `.webp`) becomes a PDF
   with a scanned page per frame (every page of a multi-page TIFF such as a fax; the first frame of the other formats),
   which the model reads as images. An Outlook email (`.msg`) is one document with its attachments: the email itself
   (From, Sent, To, Cc, Subject, its attachments with the pages they are on, then the body) as text pages, followed by
   the pages of each attachment: PDF, Word, image, text, HTML and RTF files, and attached emails (up to three levels
   deep). Logos and other small images (a shorter side under 300 px, or under 600 px for a picture in the body) are
   left out; other files (spreadsheets, presentations, archives, S/MIME `smime.p7m`) are listed in the email with the
   reason they were not read. An email's introduction is looked for in its attachments, so a first-page run reads the
   email and its attachments up to the introduction (at least the first attachment page). `.eml` files are not read.

   The metadata answer wins for every field it answers, including a deliberate null (for example an amendment's
   `agreement_id` when only the parent's number appears); the relationship-field call fills a field only when the
   metadata answer leaves it out. An empty `agreement_type` (sell side) takes the classification's label. Scanned
   pages are sent as the PDF so the model reads the images; a scanned document
   too large to attach even re-rendered (over 3 MiB; the gateway drops requests over about 8 MB) is first transcribed
   in chunks of up to 12 pages, and the metadata call reads the transcription (cached in `output/transcripts/`, so a
   rerun does not transcribe again). Evidence quotes are checked against the text layer (`quote_verified`); quotes
   from scanned pages are not checked. A metadata answer whose evidence is not found word for word is not a review
   reason: the contract team's prompt often explains a derived value (a total, a signature summary) instead of
   quoting it.
   The LiteLLM gateway's Model Armor filter refuses a request that contains a number it takes for a card or social
   security number (for example a county recording number or a company's tax id). The pipeline therefore never sends
   card-like numbers of file names, and when a request is refused it replaces the flagged kind of number in the text
   with `[number]` and sends it once more. Numbers inside an attached scanned PDF cannot be masked; such a file gets a
   `FAILED` row.
   The result is written to `output/results/<side>/pending/<document_id>.json`. A file that already has a successful
   result for the same prompts, pages and field set is skipped, so an interrupted run continues where it stopped. A
   file that cannot be read or is rejected by the model gets a `FAILED` row with the reason in `error_message`.
2. **link**: loads the pending results into BigQuery: the side's document table (with each document's client),
   `document_relationships` (one row per citation and parent link), `document_hierarchy` (each document's parent, root
   and depth in its contract family) and the `clients` table. Loaded results move to `output/results/<side>/loaded/`.
3. **export**: writes `output/reports/`: one CSV per table, `clients.csv` (documents and families of each client),
   `family_trees.txt` (readable contract families, grouped by client) and `summary.json`.

`document_id` is a UUIDv5 of `<side>/<path relative to the side's folder>` (the same in the bucket and in a local input
folder), so rerunning a file updates its rows instead
of adding new ones. A file that is renamed or moved gets a new `document_id`; delete the old row in BigQuery.

`prompt_version` on every row records the prompt wording, the pages read and the field set, for example
`v6-first-page-all` (v3 added the Job Aid metadata call; v4 reads up to the introduction when page 1 does not hold it;
v5 added the `SCHEDULE` document type; v6 the Salesforce and vendor picklist document types and the `TERMINATES`
relationship). After changing a prompt template (including `prompts/metadata_*.txt`) or the
document types in `config/*.json`, bump `PROMPT_VERSION` in `contract_pipeline/prompts.py` so the next run
re-extracts every file.

## Clients

Every document belongs to one client: the company Cotality contracts with (the customer on the sell side, the supplier
on the vendor side). The linker links documents of the same client only, so a contract family (a root and all its
descendants, at any depth) has one client, and agreements of two clients never end up in one tree, even when they cite
the same agreement number or share a DocuSign envelope.

- **The name** (`client_name`) is extracted as written in the parties clause of the introduction ("... between
  CoreLogic Solutions, LLC and United Wholesale Mortgage, LLC ..."; on page 1, or on a later page after a cover page),
  otherwise from the opening block of page 1 (letterhead, company name, a "Customer:" field); `client_name_source`
  says which. Signature blocks, notice addresses, pages after the introduction, file names and folder names are never
  used (documents will be uploaded to GCS without a folder structure), and Cotality/CoreLogic entities are never the
  client.
- **The client** (`client_id`, `client_match`) is set by the linker:
  `REGISTRY` the name, or a former or d/b/a name it states, matches a client of `config/clients.json`;
  `AUTO` an unregistered name: the pipeline creates the client (`registered = false`, client_id = UUIDv5 of the
  normalised name, so it never changes);
  `FAMILY` the document names no client (or an unregistered one that differs): it takes its family's client;
  `MANUAL` set by a reviewer (Human review page, or in BigQuery); the pipeline keeps it.
- **No client:** when neither the document (its introduction or page 1) nor the contract family names a client (for
  example an NDA that names the other party only in its signature block), `client_id` is NULL and the row gets the
  review reason "client: no client named in the introduction ...". A reviewer sets the client on the Human review page
  of the UI, or in BigQuery (`client_id`, and `client_match = 'MANUAL'`).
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

`config/<side>.json` holds every Job Aid field under `fields` and named subsets under `field_sets`. The default field
set `all` extracts every field (metadata call plus relationship-field call). A named set (`--fields relationship`)
extracts and writes only its columns, with the relationship-field call alone; the classification, identifiers,
citations and review columns are always written. Results must be linked with the field set they were extracted with;
the link step stops with an error otherwise.

To map a metadata answer to a column, give the field a `metadata` entry: `{"key": "<answer key>"}` when the names
differ, `{"keys": {"<sub-field>": "<answer key>", ...}}` to compose a struct from several answers, and `"transform"`
(`days_notice`, `join`, `name_title`, `percent_text`, `yes_no`; see `contract_pipeline/metadata.py`) to convert the
value. Without an entry a field takes the answer key of its own name.

## Cost and spend

With the metadata call, a document costs about 5 to 10 cents; a large scanned document that has to be transcribed
costs about $1 (the 108-page Wells Fargo MSA). There is no spend cap: the cost of every call, as the proxy reports it
(or the worst-case estimate for a request that failed without an answer), and its tokens are recorded in
`output/litellm_spend.json` (totals) and `output/litellm_spend_calls.jsonl` (one line per call). Each run logs its
cost, calls and tokens. The LiteLLM key is shared: `output/key_spend_snapshots.jsonl` records the key's total spend
before and after each run.

## Outputs

| Path | Contents |
| --- | --- |
| `output/results/<side>/pending/`, `loaded/` | One JSON result per document, before and after the link step. |
| `output/reports/` | `<table>.csv`, `clients.csv`, `family_trees.txt`, `summary.json`. |
| `output/logs/run_<timestamp>.log` | Full log of each run. |
| `output/transcripts/<sha256>.json` | Model transcriptions of scanned documents too large to attach (reused by later runs). |
| `output/litellm_spend.json`, `litellm_spend_calls.jsonl`, `key_spend_snapshots.jsonl` | LiteLLM cost and tokens. |
| `output/assistant_spend.json`, `assistant_spend_calls.jsonl` | The UI's AI assistant and AI change checks cost and tokens. |
| `output/change_checks/<sha256>.json` | AI change checks between two documents (Contract changes), reused until either document is re-extracted. |
| `output/logs/review_rerun_<timestamp>_<id>.log` | Re-extractions started from the Human review page. |
| `output/logs/ui_ingest_<timestamp>.log` | Processing runs started from the UI's manual upload page. |

## BigQuery objects

| Object | Contents |
| --- | --- |
| `sell_side_contract_metadata`, `vendor_contract_metadata` | One row per document, with its client. |
| `clients` | One row per client of either side: registered (`config/clients.json`) or created by the pipeline. |
| `document_relationships` | Links between documents of the same side and client (citations and parent links). |
| `document_hierarchy` | One row per document: client, parent, root, depth, family size and role. |
| `review_decisions` | Reviewers' decisions from the UI's Human review page (append-only audit trail). |
| `documents`, `document_clients` (views) | Both sides' documents in one view (with `client_code`); each document's client. |
| `contract_graph` | Property graph (GQL) over the documents, clients and links; a link's type is its `relationship` property. |

Every table, view and column, with its purpose, codes and example queries: [DATA_DICTIONARY.md](DATA_DICTIONARY.md).

## Not yet done

Unit tests (pytest) will be added once the whole pipeline is in place. So far `tests/` covers the Contract changes
page's links, versions and AI change check (model mocked): `.venv\Scripts\python -m pytest tests`.
