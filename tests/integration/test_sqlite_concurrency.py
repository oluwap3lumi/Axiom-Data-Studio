"""Concurrent read-then-write transactions must wait (busy timeout), never fail as 'locked'.

Deferred transactions that read and later write get SQLITE_BUSY immediately in WAL mode when
another connection committed in between; write transactions therefore use BEGIN IMMEDIATE.
"""

from __future__ import annotations

import threading

from sqlalchemy import func, select

from axiom_api.persistence.db import new_id, session_scope
from axiom_api.persistence.models import Project
from axiom_api.state import AppState


def test_concurrent_read_then_write_transactions_do_not_fail(state: AppState) -> None:
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        for i in range(15):
            try:
                with session_scope(state.sessions) as s:
                    s.scalar(select(func.count()).select_from(Project))  # read first...
                    s.add(
                        Project(id=new_id(), name=f"p{n}-{i}", name_key=f"p{n}-{i}")
                    )  # ...then write
                    s.commit()
                    # a second read-then-write transaction in the same session after commit
                    s.scalar(select(func.count()).select_from(Project))
                    s.add(Project(id=new_id(), name=f"q{n}-{i}", name_key=f"q{n}-{i}"))
            except BaseException as exc:  # noqa: BLE001 - collected and asserted below
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, f"{len(errors)} failures, first: {errors[0]!r}"
    with session_scope(state.sessions) as s:
        assert s.scalar(select(func.count()).select_from(Project)) == 240
