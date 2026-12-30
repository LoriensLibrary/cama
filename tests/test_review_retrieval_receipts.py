"""Synthetic review receipts; regressions for findings C-1, C-2 and C-3."""
import asyncio
import json

import pytest

from cama.sleep import cama_consolidate
from mcp_sections import retrieval


@pytest.fixture
def isolated(fresh_db, monkeypatch):
    c, m = fresh_db
    monkeypatch.setattr(retrieval, "_session_tick", lambda: None)
    monkeypatch.setattr(retrieval, "_buf_track", lambda *a: None)
    monkeypatch.setattr(retrieval, "_buf_flush_if_ready", lambda: None)
    return c, m


def add(c, sensitive=False):
    mid = c.execute("INSERT INTO memories(raw_text,memory_type,source_type,status,proposed_by,consent_level,is_core,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    ("synthetic orchard", "exchange", "exchange", "durable", "system", "high" if sensitive else "low", 1,
                     "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00")).lastrowid
    c.commit()
    return mid


def test_default_search_respects_consent(isolated):
    c, _ = isolated
    add(c, sensitive=True)
    assert json.loads(asyncio.run(retrieval.cama_search("orchard")))["results"] == []


def test_default_core_respects_consent(isolated):
    c, _ = isolated
    add(c, sensitive=True)
    assert json.loads(asyncio.run(retrieval.cama_get_core()))["core"] == []


def test_stale_consolidation_report_cannot_copy_sensitive_text(isolated, monkeypatch):
    c, m = isolated
    mid = add(c)
    report = {"generated_at": "synthetic", "clusters": [
        {"exemplar_id": mid, "member_ids": [mid], "size": 1}]}
    c.execute("UPDATE memories SET consent_level='high' WHERE id=?", (mid,))
    c.commit()
    monkeypatch.setattr(cama_consolidate, "DB_PATH", m.DB_PATH)
    cama_consolidate.apply_report(report)
    assert c.execute("SELECT COUNT(*) FROM memories WHERE memory_type='schema'").fetchone()[0] == 0


def test_ring_failure_does_not_discard_results(isolated, monkeypatch):
    c, m = isolated
    mid = add(c)

    async def no_embedding(*args):
        return []

    def failed_ring(*args):
        raise OSError("synthetic ring failure")

    monkeypatch.setattr(retrieval, "_get_embedding", no_embedding)
    monkeypatch.setattr(retrieval, "_ring_push", failed_ring)
    result = json.loads(asyncio.run(retrieval.cama_query_memories(m.QueryInput(
        query_text="orchard", include_counterweight=False))))
    assert result["results"][0]["id"] == mid


def test_sensitive_rows_come_back_only_when_asked_for(isolated):
    c, m = isolated
    mid = add(c, sensitive=True)
    m._ring_push(c, mid, "synthetic")
    c.commit()
    ring = json.loads(asyncio.run(retrieval.cama_get_ring()))
    assert ring["ring"] == [] and ring["sensitive_withheld"] == 1
    assert json.loads(asyncio.run(retrieval.cama_get_core()))["sensitive_withheld"] == 1
    for out, key in ((retrieval.cama_get_ring(include_sensitive=True), "ring"),
                     (retrieval.cama_get_core(include_sensitive=True), "core"),
                     (retrieval.cama_search("orchard", include_sensitive=True), "results")):
        assert [r["id"] for r in json.loads(asyncio.run(out))[key]] == [mid]


def test_read_room_pending_list_respects_consent(isolated):
    c, m = isolated
    mid = add(c, sensitive=True)
    c.execute("UPDATE memories SET status='provisional', needs_user_confirmation=1 WHERE id=?", (mid,))
    c.commit()
    out = asyncio.run(retrieval.cama_read_room(m.ReadRoomInput(current_affect={"valence": 0.1})))
    assert "synthetic orchard" not in out


def test_consolidation_rechecks_members_and_carries_their_consent(isolated, monkeypatch):
    c, m = isolated
    monkeypatch.setattr(cama_consolidate, "DB_PATH", m.DB_PATH)
    a, b, x, y = add(c), add(c), add(c), add(c)
    c.execute("UPDATE memories SET consent_level='high' WHERE id=?", (b,))
    c.execute("UPDATE memories SET consent_level='medium' WHERE id=?", (y,))
    c.commit()
    out = cama_consolidate.apply_report({"generated_at": "synthetic", "clusters": [
        {"exemplar_id": a, "member_ids": [a, b], "size": 2},
        {"exemplar_id": x, "member_ids": [x, y], "size": 2}]})
    assert (out["schema_nodes_created"], out["clusters_skipped_stale"]) == (1, 1)
    assert c.execute("SELECT consent_level FROM memories WHERE memory_type='schema'").fetchone()[0] == "medium"
    assert c.execute("SELECT is_core FROM memories WHERE id=?", (a,)).fetchone()[0] == 1


def test_ring_batch_undoes_only_its_own_partial_writes(isolated):
    c, m = isolated
    one, two = add(c), add(c)
    c.execute("UPDATE memories SET context='kept' WHERE id=?", (one,))

    def second_fails(conn, mid, reason):
        if mid == two:
            raise OSError("synthetic")
        m._ring_push(conn, mid, reason)

    assert m._ring_push_batch(c, [(one, "r"), (two, "r")], second_fails) is False
    c.commit()
    assert c.execute("SELECT COUNT(*) FROM ring").fetchone()[0] == 0
    assert c.execute("SELECT context FROM memories WHERE id=?", (one,)).fetchone()[0] == "kept"
    assert m._ring_push_batch(c, [(one, "r"), (two, "r")]) is True
    assert c.execute("SELECT COUNT(*) FROM ring").fetchone()[0] == 2
