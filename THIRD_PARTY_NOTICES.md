# Third-party notices

Axiom Data Studio is licensed under the Apache License 2.0 (`LICENSE`). **No third-party source code is vendored in this repository.** Dependencies are resolved from PyPI and npm at install time (pinned by `uv.lock` and `pnpm-lock.yaml`) and remain under their own licenses; Axiom does not relicense them.

## Policy (enforced in CI by `pnpm check:licenses`)

- **Allowed:** MIT, BSD-2/3-Clause, Apache-2.0, ISC, 0BSD, PSF/Python-2.0, CC0-1.0, Unlicense, BlueOak-1.0.0.
- **Allowed with note (used unmodified, not redistributed in our source):** MPL-2.0 (file-level weak copyleft), CC-BY-4.0 (attribution for data).
- **Denied unless an explicit exception below:** GPL, AGPL, LGPL, SSPL, BUSL, Commons Clause, unknown licenses.

## Notable dependencies

| Dependency | License | Use | Note |
|---|---|---|---|
| DuckDB | MIT | analytical engine | |
| FastAPI, Starlette, Pydantic, SQLAlchemy, Alembic, uvicorn | MIT / BSD-3-Clause | API, metadata | |
| anthropic | Apache-2.0 | optional AI copilot (P7.3) | imported only when the copilot is turned on |
| PyJWT | MIT | ID token verification in server mode (P8.1) | |
| cryptography (with cffi, pycparser) | Apache-2.0 OR BSD-3-Clause (cffi MIT-0, pycparser BSD-3-Clause) | signature checks for PyJWT (P8.1) | wheels bundle OpenSSL (Apache-2.0) |
| httpx | BSD-3-Clause | calls to the sign-in provider (P8.1) | |
| pg8000 (with scramp, asn1crypto, python-dateutil) | BSD-3-Clause (scramp MIT-0, asn1crypto MIT, python-dateutil BSD-3-Clause) | PostgreSQL metadata in server deployments (P8.2) | chosen over the LGPL psycopg drivers |
| python-tds | MIT | read-only SQL Server connector (P8.4) | chosen over the LGPL pymssql; no ODBC driver needed |
| pyOpenSSL | Apache-2.0 | TLS for python-tds (P8.4) | uses `cryptography` |
| boto3, botocore, s3transfer (with jmespath, urllib3) | Apache-2.0 (jmespath MIT, urllib3 MIT) | S3-compatible object storage (P8.2) | |
| PostgreSQL container image (`postgres:18.7`) | PostgreSQL License | test database (`deploy/test/compose.yaml`) | pulled for tests only; not distributed |
| SeaweedFS container image (`chrislusf/seaweedfs:4.59`) | Apache-2.0 | test S3-compatible object storage | pulled for tests only; not distributed |
| PostgreSQL container image (`postgres:18.7`, service `source-postgres`) | PostgreSQL License | test source database for connectors (P8.4) | pulled for tests only; not distributed |
| Microsoft SQL Server Developer edition image (`mcr.microsoft.com/mssql/server:2025-CU11-ubuntu-24.04`) | Microsoft licence terms (proprietary) | test source database for connectors (P8.4) | **test only**: the owner accepted its terms for testing (`ACCEPT_EULA=Y` in `deploy/test/compose.yaml` and the Linux CI services job); never shipped, bundled or used outside tests |
| Keycloak container image | Apache-2.0 | test identity provider (`deploy/test/compose.yaml`) | pulled for tests only; not distributed |
| tzdata | Apache-2.0 | time zones for schedules (P7.2) | |
| openpyxl, defusedxml | MIT, PSF | XLSX ingestion | |
| SQLGlot | MIT | SQL workspace policy | |
| NumPy, SciPy, statsmodels, pandas | BSD-3-Clause | statistical methods (`stats` extra) | NumPy/SciPy wheels bundle OpenBLAS (BSD-3) and runtime libraries under their own permissive licenses |
| scikit-learn, joblib, threadpoolctl, cloudpickle | BSD-3-Clause | predictive models (`ml` extra, P4) | scikit-learn wheels bundle OpenMP runtime libraries under their own permissive licenses |
| networkx | BSD-3-Clause | causal graph algorithms (d-separation; `causal` extra, P5A) | pure Python |
| Hypothesis | MPL-2.0 | property-based tests | unmodified, dev only |
| Next.js, React | MIT | UI | |
| @xyflow/react (React Flow) | MIT | workflow canvas | |
| Apache ECharts, zrender | Apache-2.0, BSD-3-Clause | charts | |
| TanStack Query / Table | MIT | UI state, tables | |
| certifi, pathspec | MPL-2.0 | certifi: CA bundle for httpx and connector TLS (runtime since P8.1); pathspec: dev (mypy) | unmodified |
| axe-core | MPL-2.0 | lint-time accessibility rules and page scans in browser tests | unmodified, dev only |
| lightningcss | MPL-2.0 | build-time CSS processing | unmodified, build only |
| caniuse-lite | CC-BY-4.0 | build-time browser data (browserslist) | attribution: caniuse.com |

## Exceptions

| Package | License | Rationale |
|---|---|---|
| `@img/sharp-*` (incl. bundled libvips) | Apache-2.0 AND LGPL-3.0-or-later | Optional native dependency of Next.js for image optimisation; Axiom does not use `next/image` optimisation. Installed at build time, never committed. **If a packaged desktop distribution (P7) ships it, LGPL obligations (source availability / relinking) must be met or the package excluded.** |

A full inventory is printed by `corepack pnpm check:licenses`. Vulnerability scanning: `pip-audit` (Python) and `pnpm audit --prod` (JavaScript) run in CI.
