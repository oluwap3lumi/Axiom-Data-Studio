# Workflow export and import (P7.1)

Code lives in `packages/engine/src/axiom_engine/compiler/bundle.py` (bundle), `packages/engine/src/axiom_engine/sdk.py` (runtime used by the exported code) and `apps/api/src/axiom_api/routes/exports.py`.

| Interface | How |
|---|---|
| UI | Workflow editor → **Export code**; tick *Include data* to add the input snapshots |
| API | `POST /api/v1/workflow-revisions/{id}/exports` with `{"include_data": false}` returns a zip |
| CLI | `uv run axiom export manifest.json --out bundle/` (or `--out bundle.zip`); `--include-input <version>=<file.parquet>` opts in to data |
| Import | `POST /api/v1/projects/{id}/workflow-imports` with the manifest, a name, and a mapping from each manifest input to a dataset version in this project |

## Bundle contents

| File | Contents |
|---|---|
| `workflow.manifest.json` | The P2.5 portable manifest: graph with every source pinned, input sha256 and schema, engine environment. No data, paths or credentials. |
| `run.py` | Entry script. Runs every node in the planner's deterministic order through `axiom_engine.sdk.Workflow` (the app's executor) and writes `outputs/<node>.<port>.<ext>`. |
| `workflow.ipynb` | Notebook: setup cell, then a markdown cell showing each node's configuration followed by a code cell `wf.run("<node>")`, in execution order. Ancestors are reused from the cache. Axiom never executes it. |
| `queries/<node>.sql` | DuckDB SQL for nodes in the supported relational subset, produced by the same SQL builders the executor uses. Input paths are relative to the bundle. |
| `capabilities.json` | Per node: Python, notebook and SQL support, with blockers and limitations. Statistical, model and quality nodes, for example, are not expressible in SQL. |
| `requirements.txt` | Exact installed versions of the engine's dependency closure (`axiom-engine[stats,ml,causal]`) at export time |
| `README.md` | Files, setup, run commands, inputs and digests, SQL coverage, reproducibility statement |
| `data/<version>.parquet` | Input snapshots, only on explicit opt-in |

**Setup:** the scripts need `axiom-engine`, which is not published to PyPI. Use a checkout of the Axiom repository at the recorded engine version with `uv sync --locked`, then `uv run python run.py --out outputs`.

**Inputs** are checked against the pinned sha256. A mismatch stops the run unless `--allow-digest-mismatch` is given.

## Safety

- Node ids match a strict identifier pattern. Every other user value (workflow name, configurations) reaches generated files only as JSON data, escaped markdown or a single-line comment. Code reads configurations from the manifest at run time. A test feeds a workflow name and a filter value containing Python and checks, through the syntax tree, that no extra imports or calls appear.
- Bundles are deterministic for a given manifest: sorted entries and fixed zip timestamps.
- Data is excluded unless requested. Manifests hold no credentials.

## Import into another workspace

Each manifest input must map to a dataset version in the target project whose sha256 equals the pinned digest: the approved fixtures.
- Importing the same files gives the same normalized sha256, so the mapping is exact.
- A different snapshot is accepted only with `allow_digest_mismatch` **and** an identical schema. The substitution is written into the workflow description.
- The imported workflow gets revision 1 with sources remapped. Nothing else changes.

## Validation (`tests/integration/test_api_exports.py`)

| P7 gate requirement | Evidence |
|---|---|
| Re-import into a clean workspace with approved fixtures | A second workspace (separate database and store) imports the same CSVs. The mapping is exact, and the re-imported run's output has the **same sha256** as the original. A wrong or incomplete mapping is refused. |
| Run the exported Python and notebook in the documented locked environment; compare outputs | `run.py` runs as a fresh process. The notebook's code cells run in order as a fresh process. Relational outputs are row-for-row identical to the app's run; the statistical summary tables are identical. |
| Supported SQL matches the engine; unsupported nodes flagged | `queries/by_segment.sql` run in DuckDB returns the engine's rows. The summary node is flagged with a blocker in `capabilities.json` and the README. |
| No code injection; deterministic; no data by default | Syntax-tree checks of `run.py` and the notebook cells; identical zips from the same manifest; no `data/` without opt-in. |
| CLI parity | `axiom export` writes the same `run.py`, notebook, capability map and requirements as the API. |
