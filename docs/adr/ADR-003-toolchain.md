# ADR-003: Toolchain and dependency versions

- **Status:** accepted
- **Date:** 2026-12-01

| Tool | Choice | Reason |
|---|---|---|
| Python | 3.11 (uv-managed CPython 3.11.17), `requires-python >=3.11` | Build.md mandates 3.11 initially; system default here is 3.14 |
| Package mgr (Py) | uv 0.13, committed `uv.lock`, build backend `uv_build` | spec |
| Node | 24 LTS (installed 24.20.0), `engines >=22` | current LTS available locally |
| Package mgr (JS) | pnpm 12.25.1 via **corepack** (`packageManager` field) | no global install was performed |
| TypeScript | **5.9.3** (not 7.x) | `openapi-typescript` peer requires `^5.x`; `typescript-eslint` requires `<6.1` |
| Type checker (Py) | mypy (strict) on `axiom_engine`, `axiom_api`, `axiom_runner` | chosen once, per AGENTS.md |
| Lint/format (Py) | Ruff | spec |
| Lint (JS) | ESLint 10 flat config: typescript-eslint strict, react-hooks, jsx-a11y | accessibility linting |
| UI | Next.js 16.4 App Router, React 19.3, Tailwind 4, TanStack Query 5, TanStack Table **9**, ECharts 6 | spec; Table v9 used via `useTable` + `tableFeatures` (read from the package's own docs) |
| Tests | pytest 9, Vitest 5, Playwright 1.65 | spec |

Resolved Python runtime deps: DuckDB 2.0.1, FastAPI 0.165, Starlette 1.10, Pydantic 2.14, SQLAlchemy 2.1, Alembic 1.x, uvicorn 0.55.

Not adopted yet (phase not reached or no need): Polars, PyArrow, openpyxl, SciPy, Statsmodels, scikit-learn, React Flow, SQLGlot, python-multipart.

## Notes

- **DuckDB 2.0 API changes observed:** relations no longer have `fetchone()` (use `connection.execute(...).fetchone()`); `quantile_cont` on `DECIMAL` returns a value rounded to the column scale (we compute on `DOUBLE`); NaN propagates through `stddev_samp`/`quantile_cont`/`corr` (we filter to finite values).
- **Next.js 16.4** auto-writes an `AGENTS.md` under `apps/web` when it detects a coding agent; disabled with `agentRules: false` so the repo's governing `AGENTS.md` remains the single source of instructions.
- pnpm 12 lists `@tanstack/react-table` "skills" (bundled agent documentation folders, no install scripts) as awaiting approval. Not approved; it has no effect on the build.
- `starlette.testclient` emits a deprecation warning recommending `httpx2`; tests still use `httpx` (tracked as debt).
- All adopted packages are MIT, Apache-2.0 or BSD-style. A full third-party notice file is outstanding.
