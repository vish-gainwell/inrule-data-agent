# InRule Data Agent

Generates parameterized SQL queries (QueryText + QueryParams) for InRule pharmacy claim-edit rules.

Part of a two-agent pipeline: the **Criteria Analyzer** (another team) breaks ADO rule logic into steps and flags which steps need data queries. This agent handles those steps.

## How it works

```
Criteria Analyzer output (requires_data_query = true steps)
    ↓
POST /generate_query_params
    { "dataQueryName": "DiagnosisRequired", "businessMeaning": "...", "environment": "prod" }
    ↓
{ "sourceTemplate": "...", "columnI": "<QueryText>", "columnJ": "<QueryParams JSON>", "validation": {...} }
```

- `dataQueryName` — authoritative name from Column H of the ground truth spreadsheet
- `businessMeaning` — plain-English step description from Criteria Analyzer output

## Layout

```
src/inrules_data_agent/
├── app.py                  FastAPI app — /health + /generate_query_params
├── partb/generate.py       Core logic: dataQueryName → template → QueryText + QueryParams
├── registry/               Template provider + runtime variable registry
├── fixtures/templates/     Named SQL templates (JSON)
├── validate/               S2 placeholder/param validation
├── catalog/                Schema catalog from DDL files
└── llm/                    OpenAI client (reserved for future LLM path)

cc-bridge/
├── ARCHITECTURE.md         Architecture reference — read this first
├── groundtruth_spreadsheet_export.json
└── derived_schema_ddls/    Real table schemas
```

## Running locally

```bash
cd inrules-data-agent
uv run uvicorn inrules_data_agent.app:app --app-dir src --reload
```

Health check: `GET /health`

## Query generation providers

`ENVIRONMENT` is required and matched case-insensitively. It selects the query-generation
provider; request jurisdiction selects the Bedrock project where applicable.

| `ENVIRONMENT` | Provider | Jurisdictions | Runtime restriction |
| --- | --- | --- | --- |
| `LOCAL` | OpenAI-compatible | IL, LA, BASE | Prohibited in Kubernetes |
| `DEV` | Bedrock | IL, MO, LA, BASE | Deployed environments only |
| `SIT` | Bedrock | IL, MO, LA, BASE | Deployed environments only |
| `UAT` | Bedrock | IL, MO, LA, BASE | Deployed environments only |
| `PROD` | Bedrock | IL, MO, LA, BASE | Deployed environments only |

For `LOCAL`, set `OPENAI_API_KEY`. `OPENAI_MODEL`, `OPENAI_BASE_URL` (or the legacy
`OPENAI_API_BASE`), `OPENAI_TIMEOUT_SECONDS`, and `OPENAI_VERIFY_SSL` may override their
built-in defaults. LOCAL requests fail closed for MO and whenever
`KUBERNETES_SERVICE_HOST` indicates Kubernetes. IL, LA and BASE are supported in LOCAL mode.

For Bedrock environments, set `BEDROCK_PROJECT_IL` for IL requests,
`BEDROCK_PROJECT_MO` for MO, `BEDROCK_PROJECT_LA` for LA, and
`BEDROCK_PROJECT_BASE` for BASE requests; each jurisdiction requires its own project.
`BEDROCK_MODEL` and `BEDROCK_REGION` select the model and AWS region, with defaults of
`openai.gpt-5.5` and `us-east-1`. Missing or unsupported `ENVIRONMENT` values fail closed,
as does a request whose jurisdiction-specific Bedrock project is not configured.

Example local configuration (placeholder values only):

```dotenv
ENVIRONMENT=LOCAL
OPENAI_API_KEY=your-local-api-key
OPENAI_MODEL=your-openai-compatible-model
OPENAI_BASE_URL=https://your-openai-compatible-endpoint.example/v1
```

Example deployed configuration (placeholder values only):

```dotenv
ENVIRONMENT=DEV
BEDROCK_MODEL=your-bedrock-model
BEDROCK_REGION=your-aws-region
BEDROCK_PROJECT_IL=your-il-project-id
BEDROCK_PROJECT_MO=your-mo-project-id
```

Provider calls are mocked in unit tests; a live SIT or UAT smoke test is still required
before relying on deployed provider connectivity.

## Architecture reference

The Claim Edit lifecycle architecture is included below for GitHub and documentation readers:

![Claim Edit lifecycle architecture](docs/architecture/claim-edit-architecture-with-alm.png)

The image is documentation only. It is not part of the deployed application and is not required at runtime.

## Local DataQuery reuse catalog

Reuse matching reads a local, read-only SQLite catalog first. This lets normal
ADO/Data Agent runs validate exact reusable DataQuery templates without SQL
Server credentials or a live ClaimEngine connection.

```text
ADO request → local SQLite catalog → deterministic reuse match
```

The catalog contains approved QueryText templates and DataPackage assignment
metadata only; it does not contain claims, members, PHI, credentials, or live
claim data. If no valid local catalog is available, the agent preserves the
existing ClaimEngine lookup fallback. If both sources are unavailable, the API
returns `REUSE_VALIDATION_UNAVAILABLE` rather than claiming a new query is not
reusable.

A controlled user with ClaimEngine access creates the initial static catalog:

```bash
PYTHONPATH=src python scripts/export_dataquery_catalog.py
```

The default output is:

```text
src/inrules_data_agent/retrieval/data/dataquery_reuse_catalog.sqlite3
```

To use a catalog stored elsewhere, set:

```text
DATAQUERY_CATALOG_PATH=C:\path\dataquery_reuse_catalog.sqlite3
```

Catalog export is an explicit maintenance command. It never runs during API
startup or for an individual ADO request.

## Semantic query hints

The packaged catalog at `src/inrules_data_agent/semantic_query_hints/concepts.v1.yaml`
is enabled by default. All requirement-derived required phrases must match the
authoritative atomic business meaning. Zero or multiple matching concepts, disabled or
invalid configuration, and an invalid catalog safely omit the supplemental hint.

## Reviewed golden-set query examples

SQL generation includes up to three relevant reviewed intent/SQL-template pairs
from `src/inrules_data_agent/golden_queries/examples.v1.yaml`. Selection uses the
current atomic query task and requires the example's source tables in the supplied
physical DDL. The example section is capped at 10,000 characters and appears before
the authoritative current task. No Excel file, embeddings, or database connection
is required to load or select these examples at runtime.

Selection keeps only near-best intent matches (at least 90% of the top score),
does not substitute weaker examples when the best match lacks DDL, and separates
explicit adjudication-date requests from date-of-service variants. The configured
maximum is a limit, not a target number of examples.
When the current task explicitly names a physical database/schema/table, examples
from other source tables are excluded even if generic words overlap.

The initial catalog preserves all 60 `Yes` rows from `Review Results` in
`Existing Data Query Intent Review v20261009.xlsx`. Matching explicit column-D
colors form three groups of 6, 3 and 2 source queries; the remaining 49 rows stay
individual, producing 52 entries. Every source name, row, original intent, SQL,
reviewer comment and suggested change remains traceable. Variants retain their
own date and parameter bindings; selection includes at most one variant per group.
The source workbook SHA-256 and cell references are recorded in the YAML.

Review approval is separate from SQL eligibility. `EnrollkeysByEnrollid_116`
(`Review Results!D27`) contains malformed SQL and is retained with an issue but
excluded from prompts until its source is corrected. No SQL is silently repaired.
The other 51 entries are eligible examples when relevant DDL is available.

Examples guide generation only. Current requirements, DDL and consumer contracts
take precedence, and existing SQL validation and deterministic SQLite reuse checks
still run. Dynamic `{{:output}}` projections do not establish a count or output
column. Reviewer comments qualify the intent; an available suggested change is
used as the example wording while preserving the original wording in the catalog.
Examples do not approve execution or turn an approximate intent match into an
exact reuse decision.

Set `GOLDEN_QUERY_EXAMPLES_ENABLED=false` to use generation without golden-set
examples. Missing/invalid catalogs and invalid flag values omit the examples and
emit a sanitized decision log. Selection logs contain selected entry IDs and
context size, not request text, SQL, or credentials.

Regenerate explicitly after reviewing a new source workbook (from `backend/`):

```bash
uv run python scripts/export_golden_queries.py "../project_artifacts/Existing Data Query Intent Review v20261009.xlsx"
uv run python -m pytest tests/test_golden_queries.py -q
```

The exporter only reads the workbook. It filters `Yes`, groups explicit matching
fills, verifies structural equivalence within color groups, and writes YAML.
Unfilled rows are never merged automatically. A conflicting colored group stops
the export. Review generated YAML changes before publishing a new version.

## Tests

Install the project and development tools with `uv`:

```bash
uv sync --all-groups
```

Run the complete backend suite:

```bash
uv run poe test
```

Run the focused fast suite for query generation and deterministic reuse matching:

```bash
uv run poe test-fast
```

Run only query-generation tests:

```bash
uv run poe test-query-generation
```

Run only SQLite-catalog and deterministic reuse tests:

```bash
uv run poe test-query-reuse
```

The upcoming SQL-accuracy regression suite will add the review-workbook issues as permanent test cases. New Data Agent SQL-generation changes must pass the complete suite before they are accepted.
