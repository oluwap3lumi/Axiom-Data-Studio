"""Two Pydantic models with the same class name in different modules make FastAPI emit
module-qualified schema names, which silently breaks the generated TypeScript types."""

from __future__ import annotations

from axiom_api.main import create_app
from axiom_api.settings import Settings


def test_openapi_schema_names_are_unique(tmp_path) -> None:  # type: ignore[no-untyped-def]
    app = create_app(Settings(home=tmp_path / "h", service_token="t" * 40))
    names = app.openapi()["components"]["schemas"]
    clashes = sorted(n for n in names if "__" in n)
    assert clashes == [], f"rename one of the models behind: {clashes}"
