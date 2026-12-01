"""Export the API's OpenAPI document (Pydantic models are the source of truth).

Usage: uv run python scripts/export_openapi.py <output.json>
Builds the app against a throwaway workspace; no server is started.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from axiom_api.main import create_app
from axiom_api.settings import Settings


def main() -> None:
    out = Path(sys.argv[1])
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(home=Path(tmp), service_token="openapi-export-" + "0" * 32)
        app = create_app(settings)
        spec = app.openapi()
        app.state.axiom.engine.dispose()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
