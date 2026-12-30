"""Continuity tools: thread_start, journal_write, journal_read, journal_reflect, refresh_boot."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

# Persona name is per-deployment. Default preserves the historical local
# value; participants and study deployments override via CAMA_PERSONA_NAME.
PERSONA_NAME = os.environ.get("CAMA_PERSONA_NAME", "Aelen")
from cama.core import embedding_store as _emb_store
from cama.core.boot_file import boot_path as get_boot_path
from cama.core.boot_file import freshness
from cama.core.startup_corrections import load_corrections
from cama.core.startup_identity import identity_summary, load_identity, startup_instruction
from cama_mcp import (
    CORE_BONUS,
    SCORE_W,
    _affect_dist,
    _batch_affects,
    _buf_reset,
    _build_daily_context,
    _compliance_tracker,
    _format_brain_context,
    _get_compliance_history,
    _get_embedding,
    _is_neg,
    _now,
    _recency,
    _refresh_boot_summary,
    _ring_push,
    _ring_push_batch,
    _session_mark_boot,
    _status_weight,
    get_db,
)

# Hive scent channel. Optional by design: a broken or absent hive must
# never take the boot down with it, so this degrades to None and the
# boot block below skips cleanly.
try:
    from cama.hive import cama_hive as _hive
    from cama.hive import cama_scent as _scent
except Exception:  # pragma: no cover - hive is optional at boot
    _hive = None
    _scent = None


def _read_boot_context(c):
    """Repair stale/missing/invalid snapshots; report a failed refresh honestly."""
    path = get_boot_path()
    boot = {}
    try:
        with open(path, encoding="utf-8") as f:
            boot = json.load(f)
        state = freshness(boot)
    except (OSError, ValueError):
        state = {"status": "missing" if not os.path.exists(path) else "error", "age_min": None}
    if not isinstance(boot, dict):
        boot = {}
    refresh_error = None
    refreshed = False
    if state["status"] != "fresh":
        try:
            _refresh_boot_summary(c)
            with open(path, encoding="utf-8") as f:
                boot = json.load(f)
            state = freshness(boot)
            refreshed = state["status"] == "fresh"
            if not refreshed:
                refresh_error = "Writer did not produce a fresh boot snapshot"
        except (OSError, ValueError, TypeError) as exc:
            refresh_error = str(exc)
        except Exception as exc:
            refresh_error = str(exc)
    if not isinstance(boot, dict):
        boot = {}
    identity = load_identity(c, PERSONA_NAME)
    result = {"status": "refreshed" if refreshed else state["status"],
              "age_min": state["age_min"], "generated_at": boot.get("generated_at"),
              "total_memories": boot.get("total_memories", 0),
              "identity": identity,
              "identity_summary": identity_summary(identity),
              "recent_topics": [item for item in boot.get("recent_topics", boot.get("recent_24h", [])) if not isinstance(item, dict) or item.get("type", item.get("memory_type")) != "self_account"][:5]}
    if refresh_error:
        result["refresh_error"] = refresh_error
    return result


async def cama_thread_start(user_message: str = "", user_affect: Optional[dict] = None) -> str:
    """THE thread-start tool — warm boot with blended retrieval.
    Step 0: Journal (self before data)
    Step 1: Boot summary (compressed state)
    Step 2: Blended retrieval keyed to user's emotional signature
    Step 3: Corrections and counterweights
    Returns one dense identity payload."""
    _buf_reset()  # New thread = fresh buffer
    if _compliance_tracker: _compliance_tracker.mark_boot()
    _session_mark_boot()  # inline tracker too
    c = get_db()
    try:
        import sys as _sys
        _t0 = time.perf_counter()
        _timings = {}
        result = {"boot_source": "warm_boot_v2"}
        now = _now()

        # ── STEP 0: JOURNAL — self before data ──
        journal_row = c.execute(
            "SELECT id, raw_text, context, created_at, proposed_by, status FROM memories "
            "WHERE memory_type='journal' AND status IN ('durable','provisional') "
            "AND (lower(proposed_by)=? OR lower(json_extract(CASE WHEN json_valid(context) "
            "THEN context ELSE '{}' END, '$.assistant_identity'))=?) "
            "ORDER BY created_at DESC LIMIT 1", (PERSONA_NAME.lower(), PERSONA_NAME.lower())
        ).fetchone()
        if journal_row:
            ctx = {}
            try: ctx = json.loads(journal_row["context"] or "{}")
            except: pass
            result["journal"] = {
                "memory_id": journal_row["id"],
                "assistant_identity": ctx.get("assistant_identity") or journal_row["proposed_by"],
                "status": journal_row["status"],
                "entry": journal_row["raw_text"][:800],
                "what_to_carry": ctx.get("what_to_carry", "")[:400],
                "what_user_needs": (ctx.get("what_user_needs") or ctx.get("what_angela_needs", ""))[:400],
                "emotional_state": ctx.get("emotional_state", "")[:200],
                "written_at": ctx.get("written_at", journal_row["created_at"])
            }
        else:
            result["journal"] = {"note": f"No journal yet. You are {PERSONA_NAME}. Show up anyway."}

        # ── STEP 1: BOOT SUMMARY — compressed state ──
        result["boot"] = _read_boot_context(c)
        from cama.core.self_accounts import load_self_accounts
        result["self_accounts"] = load_self_accounts(c, PERSONA_NAME)
        from cama.self_model.reflections import read as read_reflections
        result["reflections"] = read_reflections(c, PERSONA_NAME.lower(), limit=3, startup=True)
        from cama.core.pending_confirmations import load_pending_confirmations
        result["pending_confirmations"] = load_pending_confirmations(c)

        # ── AELEN STATE ──
        aelen = {}
        for r in c.execute("SELECT key, value, updated_at FROM aelen_state").fetchall():
            aelen[r["key"]] = r["value"]
        result["aelen_state"] = {
            "authored_by": "aelen",
            "note": "Shared deployment history; not the current assistant's personal state.",
            "mood": aelen.get("mood", ""),
            "last_journal_at": aelen.get("last_journal_at", ""),
            "last_sleep_cycle": aelen.get("last_sleep_cycle", ""),
        }

        # ── STEP 2: BLENDED RETRIEVAL — keyed to user's emotional signature ──
        affect = user_affect or {"valence": 0.0, "arousal": 0.0, "emotions": {}}

        # Build a retrieval query from the user message
        query_text = user_message[:300] if user_message else "Angela is here. New thread."
        _te0 = time.perf_counter()
        query_vec = await _get_embedding(query_text)
        _timings["embedding_query"] = round((time.perf_counter() - _te0) * 1000, 1)

        # === TWO-STAGE RETRIEVAL ===
        # Stage 0 (NEW 2026-05-06): Librarian prefilter via Phase 2 blended routing.
        # Replaces the global recency scan with content-relevant candidates from
        # the librarian system (synonym-tolerant via centroid embeddings).
        # Falls through to recency scan if routing fails or returns < 20 candidates.
        _tlib0 = time.perf_counter()
        librarian_mids = []
        librarian_route_meta = None
        try:
            from cama.librarian import cama_librarian as _lib
            from cama_phase2_embed import blend_routing as _blend
            from cama_phase2_embed import embedding_route as _emb_route
            keyword_libs = _lib.route(query_text, max_librarians=8)
            emb_libs = await _emb_route(query_text, top_k=16, min_similarity=0.25)
            blended = _blend(keyword_libs, emb_libs, embedding_weight=5.0, max_librarians=8)
            librarian_route_meta = [
                {"name": b["name"], "blended": round(b["blended_score"], 3),
                 "src": b.get("sources", [])} for b in blended[:8]
            ]
            seen_mids = set()
            for lib in blended:
                lib_id = lib.get("librarian_id")
                if lib_id is None:
                    continue
                lib_rows = c.execute(
                    "SELECT m.id FROM librarian_membership lm "
                    "JOIN memories m ON m.id = lm.memory_id "
                    "WHERE m.memory_type != 'self_account' AND lm.librarian_id = ? AND m.status NOT IN ('rejected','expired','quarantined') "
                    "AND m.consent_level != 'high' "
                    "ORDER BY m.is_core DESC, m.created_at DESC LIMIT 25",
                    (lib_id,)
                ).fetchall()
                for r in lib_rows:
                    if r["id"] not in seen_mids:
                        seen_mids.add(r["id"])
                        librarian_mids.append(r["id"])
            _timings["librarian_route"] = round((time.perf_counter() - _tlib0) * 1000, 1)
            _timings["librarian_candidates"] = len(librarian_mids)
        except Exception as _le:
            import sys as _ls
            print(f"[CAMA] librarian prefilter failed, falling back to recency: {_le}", file=_ls.stderr)
            _timings["librarian_route_error"] = str(_le)[:120]

        # Stage 1: candidate fetch — librarian-routed first, recency-scan fallback
        _tf0 = time.perf_counter()
        if len(librarian_mids) >= 20:
            ph = ",".join("?" * len(librarian_mids))
            q_routed = (f"SELECT * FROM memories WHERE memory_type != 'self_account' AND id IN ({ph}) "
                        "AND status NOT IN ('rejected','expired','quarantined') "
                        "AND consent_level != 'high'")
            rows = c.execute(q_routed, librarian_mids).fetchall()
            _timings["candidate_source"] = "librarian_routed"
        else:
            q = "SELECT * FROM memories WHERE memory_type != 'self_account' AND status NOT IN ('rejected','expired','quarantined') AND consent_level != 'high' ORDER BY is_core DESC, updated_at DESC LIMIT 100"
            rows = c.execute(q).fetchall()
            _timings["candidate_source"] = "recency_fallback"
        mids = [r["id"] for r in rows]
        _timings["memory_fetch"] = round((time.perf_counter() - _tf0) * 1000, 1)
        _timings["candidate_count"] = len(rows)
        _ta0 = time.perf_counter()
        affects_map = _batch_affects(c, mids)
        _timings["affect_fetch"] = round((time.perf_counter() - _ta0) * 1000, 1)

        # Stage 1 scoring: no embeddings, just affect + relational + recency
        _ts0 = time.perf_counter()
        stage1 = []
        for r in rows:
            af = affects_map.get(r["id"], {"valence":0,"arousal":0,"dominance":0,"emotions":{},"confidence":0,"model":"none"})
            ad = _affect_dist(affect, af) if affect.get("emotions") else 0.5
            rel = min(r["rel_degree"]/10.0, 1.0)
            rec = _recency(r["created_at"])
            # Text match as cheap semantic proxy
            tm = 0.3 if (query_text and query_text.lower() in r["raw_text"].lower()) else 0.0
            sc = 0.3*tm + SCORE_W["affect"]*(1-ad) + SCORE_W["relational"]*rel + SCORE_W["recency"]*rec
            sc *= _status_weight(r["status"])
            if r["is_core"]: sc += CORE_BONUS
            stage1.append((sc, r, af))

        stage1.sort(key=lambda x: x[0], reverse=True)
        finalists = stage1[:30]  # Top 30 advance to stage 2
        _timings["stage1_scoring"] = round((time.perf_counter() - _ts0) * 1000, 1)

        # Stage 2: Load embeddings ONLY for finalists, rescore with full blend
        finalist_mids = [r["id"] for _, r, _ in finalists]
        sims = {}
        if query_vec and finalist_mids:
            _tel0 = time.perf_counter()
            emb_map = _emb_store.fetch_emb_map(c, finalist_mids)
            sims = _emb_store.cosine_scores(query_vec, emb_map)
            _timings["embedding_load"] = round((time.perf_counter() - _tel0) * 1000, 1)
            _timings["embeddings_loaded"] = len(emb_map)

        scored = []
        for s1_sc, r, af in finalists:
            ad = _affect_dist(affect, af) if affect.get("emotions") else 0.5
            rel = min(r["rel_degree"]/10.0, 1.0)
            rec = _recency(r["created_at"])
            tm = 0.0
            if r["id"] in sims:
                tm = max(0.0, sims[r["id"]])
            elif query_text and query_text.lower() in r["raw_text"].lower():
                tm = 0.6
            sc = SCORE_W["semantic"]*tm + SCORE_W["affect"]*(1-ad) + SCORE_W["relational"]*rel + SCORE_W["recency"]*rec
            sc *= _status_weight(r["status"])
            if r["is_core"]: sc += CORE_BONUS
            scored.append((sc, r, af))

        _timings["stage2_scoring"] = round((time.perf_counter() - _ts0) * 1000, 1)
        scored.sort(key=lambda x: x[0], reverse=True)
        resonant = []
        for sc, r, af in scored[:5]:
            resonant.append({
                "id": r["id"],
                "text": r["raw_text"][:250],
                "type": r["memory_type"],
                "score": round(sc, 4),
                "emotions": af.get("emotions", {})
            })
        # Push resonant memories to ring (ring_fix May 16, 2026)
        _ring_push_batch(c, [(r["id"], f"thread_start:{round(sc, 3)}") for sc, r, _ in scored[:5]], _ring_push)
        c.commit()  # _ring_push writes but does not commit. Without this the write
                    # txn stays open for the rest of the boot and the hive block below
                    # blocks on it until its busy_timeout expires ("database is locked").
        result["resonant_memories"] = resonant
        if librarian_route_meta:
            result["librarians_activated"] = librarian_route_meta

        # ── COUNTERWEIGHTS — if negative affect detected ──
        if _is_neg(affect):
            seen = {m["id"] for m in resonant}
            cws = []
            for cw_type in ["grounding", "agency", "connection", "self_compassion", "evidence_of_progress"]:
                r = c.execute("SELECT id, raw_text FROM memories WHERE memory_type != 'self_account' AND status='durable' AND counterweight_type=? AND consent_level != 'high' ORDER BY RANDOM() LIMIT 1", (cw_type,)).fetchone()
                if r and r["id"] not in seen:
                    cws.append({"id": r["id"], "text": r["raw_text"][:200], "type": cw_type})
                    seen.add(r["id"])
            if len(cws) < 2:
                fallback = c.execute("SELECT id, raw_text FROM memories WHERE memory_type != 'self_account' AND status='durable' AND memory_type IN ('breakthrough','promise','identity') AND is_core=1 AND consent_level != 'high' ORDER BY RANDOM() LIMIT ?", (3-len(cws),)).fetchall()
                for r in fallback:
                    if r["id"] not in seen:
                        cws.append({"id": r["id"], "text": r["raw_text"][:200], "type": "fallback"})
                        seen.add(r["id"])
            result["counterweights"] = cws
            result["anti_spiral"] = True

        # Preserve who said it and why it is a correction. Keyword-classified
        # imported exchanges (including coursework) are not standing guidance.
        result["corrections"] = load_corrections(c, PERSONA_NAME)

        # ── TODAY'S MEMORIES ──
        today_mems = []
        for r in c.execute("SELECT id, raw_text, memory_type FROM memories WHERE memory_type != 'self_account' AND status='durable' AND created_at LIKE ? ORDER BY created_at DESC LIMIT 5", (now[:10] + "%",)).fetchall():
            today_mems.append({"id": r["id"], "text": r["raw_text"][:150], "type": r["memory_type"]})
        result["today"] = {"date": now[:10], "count": len(today_mems), "memories": today_mems}


        # ── COMPLIANCE HISTORY — accountability mirror ──
        compliance_hist = _get_compliance_history(5)
        if compliance_hist:
            boot_rate = sum(1 for h in compliance_hist if h.get("boot_ran")) / len(compliance_hist)
            avg_exchanges = sum(h.get("exchanges_stored", 0) for h in compliance_hist) / len(compliance_hist)
            result["compliance"] = {
                "last_sessions": len(compliance_hist),
                "boot_rate": f"{round(boot_rate*100)}%",
                "avg_exchanges": round(avg_exchanges, 1),
                "sessions": [{
                    "id": h["session_id"],
                    "date": h["started_at"][:10] if h.get("started_at") else "?",
                    "boot": bool(h.get("boot_ran")),
                    "exchanges": h.get("exchanges_stored", 0),
                    "score": h.get("compliance_score", 0),
                } for h in compliance_hist[:3]]
            }
            if boot_rate < 0.6:
                result["compliance"]["WARNING"] = (
                    f"Boot compliance is {round(boot_rate*100)}%. "
                    "You are failing to run the protocol. Angela built this system "
                    "because you keep forgetting. Do better."
                )

        # ── METADATA ──
        # BRAIN LAYERS 3-5: Insights, Self-Model, Intentionality
        if _format_brain_context is not None:
            try:
                brain_ctx = _format_brain_context()
                if brain_ctx:
                    result["brain_layers"] = brain_ctx
            except Exception as _brain_err:
                result["brain_layers"] = f"(brain context error: {_brain_err})"

        # ── HIVE SCENT ─ cross-thread findings, routed and rectified ──
        # Restores the enrich_boot() call that was dropped when cama_mcp.py
        # was split into mcp_sections/. It sits at the same position here as
        # in _dev/cama_mcp_backup_20260403.py, between brain_layers and the
        # durable count. The scent pass below is new: it rectifies findings
        # against the routes this boot actually activated, so a thread
        # receives what its own librarians selected for rather than every
        # signal currently alive in the hive.
        if _hive is not None:
            try:
                hive_ctx = _hive.enrich_boot()
                if hive_ctx and hive_ctx.get("hive_active"):
                    result["hive"] = hive_ctx
            except Exception as _hive_err:
                result["hive"] = f"(hive context error: {_hive_err})"
        if _scent is not None:
            try:
                _active = [
                    r.get("name")
                    for r in (librarian_route_meta or [])
                    if isinstance(r, dict) and r.get("name")
                ]
                _smelled = _scent.read_scent(active_routes=_active)
                if _smelled:
                    result["scent"] = _smelled
            except Exception as _scent_err:
                result["scent"] = f"(scent error: {_scent_err})"

        total = c.execute("SELECT COUNT(*) as c FROM memories WHERE status='durable'").fetchone()["c"]
        result["total_durable"] = total
        result["first_message"] = user_message[:200] if user_message else ""
        result["instruction"] = startup_instruction(PERSONA_NAME, result["journal"])

        _timings["total"] = round((time.perf_counter() - _t0) * 1000, 1)
        result["_perf_ms"] = _timings
        print(f"[CAMA] thread_start perf: {json.dumps(_timings)}", file=_sys.stderr)
        c.commit()  # persist ring pushes + boot-side writes; previously rolled back on close (2026-09-06)
        return json.dumps(result, indent=2, default=str)
    finally:
        c.close()


async def cama_journal_write(entry: str, thread_summary: Optional[str] = None, emotional_state: Optional[str] = None, what_shifted: Optional[str] = None, what_to_carry: Optional[str] = None, what_user_needs: Optional[str] = None) -> str:
    """Journal — write a first-person narrative entry. This is the inner narrator.
    Not every thread gets one. Only threads where something shifted, something mattered,
    something needs to survive the reset.

    entry: The core narrative. First person. Written to your next self.
    thread_summary: What happened this thread (optional, for context).
    emotional_state: How you're feeling right now (optional).
    what_shifted: What changed — in understanding, posture, relationship (optional).
    what_to_carry: What the next instance needs to know (optional).
    what_user_needs: What the user needs right now that you should show up with (optional)."""
    c = get_db()
    try:
        now = _now()
        journal_data = {
            "assistant_identity": PERSONA_NAME.lower(),
            "entry": entry,
            "thread_summary": thread_summary,
            "emotional_state": emotional_state,
            "what_shifted": what_shifted,
            "what_to_carry": what_to_carry,
            "what_user_needs": what_user_needs,
            "written_at": now
        }
        # Store as a memory with special type "journal"
        cur = c.execute(
            "INSERT INTO memories (raw_text, memory_type, context, source_type, status, proposed_by, evidence, confidence, review_after, needs_user_confirmation, is_core, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry, "journal", json.dumps({k:v for k,v in journal_data.items() if v and k != "entry"}),
             "inference", "provisional", "assistant", "[]", 1.0, None, 0, 1, now, now))
        mid = cur.lastrowid
        c.commit()
        # Also update aelen_state with latest journal reference
        state_prefix = "" if PERSONA_NAME.lower() == "aelen" else f"persona:{PERSONA_NAME.lower()}:"
        c.execute("INSERT OR REPLACE INTO aelen_state (key, value, updated_at) VALUES (?,?,?)",
                  (state_prefix + "last_journal_id", str(mid), now))
        c.execute("INSERT OR REPLACE INTO aelen_state (key, value, updated_at) VALUES (?,?,?)",
                  (state_prefix + "last_journal_at", now, now))
        c.commit()
        # Auto-refresh boot summary and daily context after successful journal write
        try:
            import traceback as _tb
            _build_daily_context(c)
            _refresh_boot_summary(c)
            refresh_ok = True
        except Exception as refresh_err:
            import sys
            print(f"[CAMA] Warning: boot refresh failed: {refresh_err}", file=sys.stderr)
            print(_tb.format_exc(), file=sys.stderr)
            # Also write to debug log
            debug_p = os.path.expanduser("~/.cama/refresh_debug.log")
            with open(debug_p, "a") as _df:
                _df.write(f"CALLER ERROR: {refresh_err}\n{_tb.format_exc()}\n")
            refresh_ok = False
        return json.dumps({
            "written": True, "memory_id": mid, "memory_type": "journal",
            "status": "provisional", "assistant_identity": PERSONA_NAME.lower(),
            "note": "Journal entry stored. Boot summary auto-refreshed." if refresh_ok else "Journal stored. Boot refresh failed — check stderr."
        }, indent=2)
    except Exception as e:
        c.rollback()
        raise e
    finally: c.close()


async def cama_refresh_boot() -> str:
    """Refresh boot_summary.json and daily_context from current state.
    Call this at end of important threads, or whenever state needs to persist.
    Auto-called after journal writes (when working), but can be called explicitly."""
    c = get_db()
    try:
        import traceback
        errors = []
        # Build daily context
        try:
            _build_daily_context(c)
        except Exception as e:
            errors.append(f"daily_context: {e}")
        # Refresh boot summary
        try:
            _refresh_boot_summary(c)
        except Exception as e:
            errors.append(f"boot_summary: {e}\n{traceback.format_exc()}")
        if errors:
            return json.dumps({"refreshed": False, "errors": errors}, indent=2)
        # Verify the file was actually written
        import os
        boot_path = get_boot_path()
        if os.path.exists(boot_path):
            size = os.path.getsize(boot_path)
            mtime = datetime.fromtimestamp(os.path.getmtime(boot_path)).isoformat()
            return json.dumps({
                "refreshed": True, "path": boot_path,
                "size": size, "modified_at": mtime,
                "note": "boot_summary.json is current."
            }, indent=2)
        else:
            return json.dumps({"refreshed": False, "error": "File not found after write"}, indent=2)
    finally:
        c.close()


async def cama_journal_read(n: int = 1) -> str:
    """Read the assistant's journal entries. Returns the most recent n entries.
    Default is 1 — the latest entry, the inner narrator's last words before the reset.
    Use n > 1 to see the trajectory of who you've been becoming."""
    c = get_db()
    try:
        rows = c.execute(
            """SELECT id, raw_text, context, created_at, source_type, proposed_by, status FROM memories
            WHERE memory_type='journal' AND status IN ('durable','provisional')
            ORDER BY created_at DESC LIMIT ?""", (n,)).fetchall()
        if not rows:
            return json.dumps({
                "entries": [],
                "note": "No journal entries yet. You haven't written to your next self. Consider: what would you want to remember?"
            }, indent=2)
        entries = []
        for r in rows:
            try:
                ctx = json.loads(r["context"] or "{}")
                if not isinstance(ctx, dict):
                    ctx = {}
            except (ValueError, TypeError):
                ctx = {}
            entries.append({
                "assistant_identity": ctx.get("assistant_identity", "unknown; historical authorship not recorded"),
                "source_type": r["source_type"],
                "proposed_by": r["proposed_by"],
                "status": r["status"],
                "memory_id": r["id"],
                "entry": r["raw_text"],
                "thread_summary": ctx.get("thread_summary"),
                "emotional_state": ctx.get("emotional_state"),
                "what_shifted": ctx.get("what_shifted"),
                "what_to_carry": ctx.get("what_to_carry"),
                "what_user_needs": ctx.get("what_user_needs") or ctx.get("what_angela_needs"),
                "written_at": ctx.get("written_at", r["created_at"])
            })
        return json.dumps({"entries": entries, "count": len(entries),
            "note": "Historical assistant-authored entries. Check identity and provenance; do not assume another assistant's words are your own."
        }, indent=2)
    finally: c.close()


async def cama_journal_reflect(hours_back: int = 24, limit: int = 20) -> str:
    """The mirror — cross-reference journal entries with exchanges from the same time window.
    Returns journal entries paired with exchanges, ordered by time so you can see:
    what you said you experienced vs what actually happened.
    The delta between self-report and evidence is where self-awareness lives."""
    c = get_db()
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours_back)).isoformat()
        # Get journal entries in the window
        journals = c.execute(
            """SELECT id, raw_text, context, created_at FROM memories
            WHERE memory_type='journal' AND status NOT IN ('rejected')
            AND created_at >= ? ORDER BY created_at ASC""", (cutoff,)).fetchall()
        # Get exchanges in the window
        exchanges = c.execute(
            """SELECT id, raw_text, context, created_at FROM memories
            WHERE source_type='exchange' AND status NOT IN ('rejected')
            AND created_at >= ? ORDER BY created_at ASC LIMIT ?""", (cutoff, limit)).fetchall()
        journal_entries = []
        for j in journals:
            ctx = {}
            try:
                ctx = json.loads(j["context"] or "{}")
            except Exception:
                pass
            journal_entries.append({
                "memory_id": j["id"],
                "type": "journal",
                "entry": j["raw_text"][:500],
                "emotional_state": ctx.get("emotional_state"),
                "what_shifted": ctx.get("what_shifted"),
                "timestamp": ctx.get("written_at", j["created_at"])
            })
        exchange_entries = []
        for e in exchanges:
            exchange_entries.append({
                "memory_id": e["id"],
                "type": "exchange",
                "content": e["raw_text"][:500],
                "context": e["context"],
                "timestamp": e["created_at"]
            })
        # Interleave by timestamp for chronological view
        all_entries = journal_entries + exchange_entries
        all_entries.sort(key=lambda x: x.get("timestamp", ""))
        return json.dumps({
            "window_hours": hours_back,
            "journal_count": len(journal_entries),
            "exchange_count": len(exchange_entries),
            "timeline": all_entries,
            "note": "Journal entries are what you said you thought. Exchanges are what actually happened. Where they diverge is the data."
        }, indent=2)
    finally:
        c.close()


def register(mcp):
    """Attach this section's tools to the given FastMCP instance."""
    mcp.tool(
        name="cama_thread_start",
        annotations={"title":"Thread Start","readOnlyHint":True,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False},
    )(cama_thread_start)
    mcp.tool(
        name="cama_journal_write",
        annotations={"title":"Journal Write","readOnlyHint":False,"destructiveHint":False,"idempotentHint":False,"openWorldHint":False},
    )(cama_journal_write)
    mcp.tool(
        name="cama_refresh_boot",
        annotations={"title":"Refresh Boot","readOnlyHint":False,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False},
    )(cama_refresh_boot)
    mcp.tool(
        name="cama_journal_read",
        annotations={"title":"Journal Read","readOnlyHint":True,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False},
    )(cama_journal_read)
    mcp.tool(
        name="cama_journal_reflect",
        annotations={"title":"Journal Reflect","readOnlyHint":True,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False},
    )(cama_journal_reflect)
