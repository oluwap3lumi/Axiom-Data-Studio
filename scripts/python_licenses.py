"""Print installed third-party Python distributions and their declared licenses as JSON."""

from __future__ import annotations

import json
from importlib.metadata import distributions


def license_of(meta: object) -> str:
    get = getattr(meta, "get", None)
    get_all = getattr(meta, "get_all", None)
    if get is None or get_all is None:
        return "UNKNOWN"
    expr = get("License-Expression")
    if expr:
        return str(expr)
    classifiers = [
        c.split("::")[-1].strip()
        for c in (get_all("Classifier") or [])
        if c.startswith("License ::")
    ]
    if classifiers:
        return "; ".join(classifiers)
    text = (get("License") or "").strip()
    return text.splitlines()[0][:80] if text else "UNKNOWN"


def main() -> None:
    rows = []
    for dist in distributions():
        name = dist.metadata["Name"]
        if name.lower().startswith("axiom-"):
            continue  # first-party workspace packages
        rows.append({"name": name, "version": dist.version, "license": license_of(dist.metadata)})
    print(json.dumps(sorted(rows, key=lambda r: r["name"].lower())))


if __name__ == "__main__":
    main()
