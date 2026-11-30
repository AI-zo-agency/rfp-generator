import asyncio
import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, TypeVar

import httpx

from app.models.proposal import ProposalDraft, ProposalResearchCache
from app.services import supabase_db as sb
from app.services.proposal_tweaks import begin_tweak_capture
from app.services.rfp_repository import _connect, init_db as init_rfp_db

logger = logging.getLogger(__name__)
T = TypeVar("T")
_SUPABASE_READ_RETRIES = 6
_SUPABASE_WRITE_RETRIES = 6
_RETRY_BACKOFF_SEC = (0.25, 0.6, 1.2, 2.0, 3.0, 4.5)
_TRANSIENT_EXC = (httpx.HTTPError, OSError, ConnectionError, TimeoutError)

# The proposal-workspace UI polls GET /{rfp_id}/proposal on a fixed interval,
# from every open tab independently, and that handler reads both the draft
# and the research cache on every tick. This short TTL collapses concurrent
# polls for the same rfp_id (any number of tabs) into a single Supabase read
# per window — invalidated immediately on write so a save is never served
# stale. Kept well under the poll interval so it's invisible to users, only
# absorbing near-simultaneous duplicate reads.
_DRAFT_READ_CACHE_TTL_SECONDS = 1.5
_draft_read_cache: dict[str, tuple[float, ProposalDraft | None]] = {}
_draft_read_cache_lock = threading.Lock()
_research_read_cache: dict[str, tuple[float, ProposalResearchCache | None]] = {}
_research_read_cache_lock = threading.Lock()


def _cache_get(cache: dict, lock: threading.Lock, key: str):
    with lock:
        entry = cache.get(key)
        if entry is None:
            return False, None
        stored_at, value = entry
        if time.monotonic() - stored_at > _DRAFT_READ_CACHE_TTL_SECONDS:
            del cache[key]
            return False, None
        return True, value.model_copy(deep=True) if value is not None else None


def _cache_set(cache: dict, lock: threading.Lock, key: str, value) -> None:
    with lock:
        cache[key] = (time.monotonic(), value)


def _cache_invalidate(cache: dict, lock: threading.Lock, key: str) -> None:
    with lock:
        cache.pop(key, None)


def _use_supabase() -> bool:
    return sb.use_supabase_db()


def _with_supabase_retry(
    op_name: str,
    fn: Callable[[], T],
    *,
    retries: int,
) -> T:
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            return fn()
        except _TRANSIENT_EXC as exc:
            last_exc = exc
            if attempt >= retries - 1:
                raise
            if _use_supabase():
                sb.reset_supabase_client()
            delay = _RETRY_BACKOFF_SEC[min(attempt, len(_RETRY_BACKOFF_SEC) - 1)]
            logger.warning(
                "Supabase transient failure in %s (attempt %d/%d): %s",
                op_name,
                attempt + 1,
                retries,
                exc,
            )
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


_MAX_ARCHIVES_PER_RFP = 20


def init_proposal_db() -> None:
    init_rfp_db()
    if _use_supabase():
        return
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS proposal_research (
                rfp_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS proposal_drafts (
                rfp_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS proposal_draft_archives (
                id TEXT PRIMARY KEY,
                rfp_id TEXT NOT NULL,
                archived_at TEXT NOT NULL,
                reason TEXT NOT NULL,
                label TEXT,
                section_count INTEGER NOT NULL DEFAULT 0,
                filled_count INTEGER NOT NULL DEFAULT 0,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_proposal_draft_archives_rfp_archived
                ON proposal_draft_archives (rfp_id, archived_at DESC);
            CREATE TABLE IF NOT EXISTS llm_call_log (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                rfp_id TEXT NOT NULL DEFAULT '',
                node_name TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                tier TEXT NOT NULL DEFAULT '',
                provider TEXT NOT NULL DEFAULT '',
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cost_usd REAL NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                tokens_estimated INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_llm_call_log_run_id ON llm_call_log (run_id);
            CREATE INDEX IF NOT EXISTS idx_llm_call_log_rfp_id ON llm_call_log (rfp_id);
            """
        )


def get_research_cache(rfp_id: str) -> ProposalResearchCache | None:
    hit, cached = _cache_get(_research_read_cache, _research_read_cache_lock, rfp_id)
    if hit:
        return cached

    if _use_supabase():
        result = _with_supabase_retry(
            "get_research_cache",
            lambda: sb.get_research_cache(rfp_id),
            retries=_SUPABASE_READ_RETRIES,
        )
    else:
        with _connect() as conn:
            row = conn.execute(
                "SELECT payload FROM proposal_research WHERE rfp_id = ?",
                (rfp_id,),
            ).fetchone()
        result = (
            ProposalResearchCache.model_validate(json.loads(row["payload"]))
            if row
            else None
        )
    _cache_set(_research_read_cache, _research_read_cache_lock, rfp_id, result)
    return result


def save_research_cache(cache: ProposalResearchCache) -> None:
    from app.services.proposal_research_merge import merge_research_preserve_audit_fields

    existing = get_research_cache(cache.rfp_id)
    cache = merge_research_preserve_audit_fields(cache, existing)

    if _use_supabase():
        _with_supabase_retry(
            "save_research_cache",
            lambda: sb.save_research_cache(cache),
            retries=_SUPABASE_WRITE_RETRIES,
        )
    else:
        now = datetime.now(timezone.utc).isoformat()
        cache.updated_at = now
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO proposal_research (rfp_id, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(rfp_id) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (cache.rfp_id, cache.model_dump_json(by_alias=True), now),
            )
    _cache_invalidate(_research_read_cache, _research_read_cache_lock, cache.rfp_id)


def get_proposal_draft(rfp_id: str) -> ProposalDraft | None:
    hit, cached = _cache_get(_draft_read_cache, _draft_read_cache_lock, rfp_id)
    if hit:
        return cached

    if _use_supabase():
        result = _with_supabase_retry(
            "get_proposal_draft",
            lambda: sb.get_proposal_draft(rfp_id),
            retries=_SUPABASE_READ_RETRIES,
        )
    else:
        with _connect() as conn:
            row = conn.execute(
                "SELECT payload FROM proposal_drafts WHERE rfp_id = ?",
                (rfp_id,),
            ).fetchone()
        result = ProposalDraft.model_validate(json.loads(row["payload"])) if row else None
    _cache_set(_draft_read_cache, _draft_read_cache_lock, rfp_id, result)
    return result


def _preserve_selected_key_personas(draft: ProposalDraft) -> None:
    """Carry the user's Key Persona picks across draft rebuilds.

    Generation rebuilds ProposalDraft from scratch at several points
    (sections 1-3, phase 3 partials, budget merge) and those constructors
    omit selectedKeyPersonas (None). An explicit ``[]`` means the user cleared
    the selection (or Reset) and must NOT be overwritten with the previous pick.
    """
    # None = unset (generation rebuild) → preserve. [] / [ids] = explicit → keep.
    if getattr(draft, "selected_key_personas", None) is not None:
        return
    try:
        existing = get_proposal_draft(draft.rfp_id)
    except Exception:  # pragma: no cover - never block a save on this
        return
    previous = getattr(existing, "selected_key_personas", None) if existing else None
    if previous:
        draft.selected_key_personas = list(previous)
        logger.info(
            "preserved %d selected key persona(s) across draft rebuild for %s",
            len(previous),
            draft.rfp_id,
        )


def _carry_voice_state(draft: ProposalDraft, existing: ProposalDraft | None) -> None:
    """Copy voice state from the stored draft when the incoming one has none.

    Generation rebuilds ProposalDraft from scratch and the UI autosave sends a fixed
    field list, so both arrive without it. Findings that no longer match the text
    are ignored by the reader, so carrying a stale one is harmless.
    """
    if existing is None:
        return
    if not draft.voice_reviewed:
        draft.voice_reviewed = list(existing.voice_reviewed)
    if not draft.voice_findings:
        draft.voice_findings = list(existing.voice_findings)


def _preserve_voice_state(draft: ProposalDraft) -> None:
    try:
        existing = get_proposal_draft(draft.rfp_id)
    except Exception:  # noqa: BLE001 - never block a save on voice-state carry-over
        return
    _carry_voice_state(draft, existing)


def _stamp_voice_rev(draft: ProposalDraft) -> None:
    """Pin the proposal to a standards revision the first time it is saved.

    Generation rebuilds ProposalDraft and the UI autosave drops unknown fields, so
    both arrive without the pin: take it from the stored draft. Never overwrites a pin.
    """
    if draft.voice_rev_id:
        return
    try:
        existing = get_proposal_draft(draft.rfp_id)
    except Exception:  # noqa: BLE001 - never block a save on the pin
        existing = None
    if existing is not None and existing.voice_rev_id:
        draft.voice_rev_id = existing.voice_rev_id
        return
    try:
        from app.services.brand_voice_revisions import BUILTIN_ID, active_revision, enabled

        rev = active_revision()
        if enabled() and rev.id == BUILTIN_ID:
            return  # no stored default yet: stay unpinned and follow the default, never pin the stub
        draft.voice_rev_id = rev.id
    except Exception as exc:  # noqa: BLE001 - never block a save on the pin
        logger.warning("voice revision pin skipped for %s: %s", draft.rfp_id, str(exc)[:200])


def _repair_markdown_tables_in_draft(draft: ProposalDraft) -> None:
    """Keep stored section markdown as real tables, never one flattened line."""
    from app.services.proposal_manuscript import repair_flattened_markdown_tables

    for section in draft.sections or []:
        content = section.content or ""
        if "|" not in content:
            continue
        repaired = repair_flattened_markdown_tables(content)
        if repaired != content:
            section.content = repaired


def get_proposal_draft_fresh(rfp_id: str) -> ProposalDraft | None:
    """Read straight from the store, skipping the short poll cache."""
    _cache_invalidate(_draft_read_cache, _draft_read_cache_lock, rfp_id)
    return get_proposal_draft(rfp_id)


def save_proposal_draft(draft: ProposalDraft) -> None:
    _preserve_selected_key_personas(draft)
    _preserve_voice_state(draft)
    _stamp_voice_rev(draft)
    _repair_markdown_tables_in_draft(draft)
    # Only a person's request yields a capture (see proposal_tweaks); pipelines get None.
    capture = begin_tweak_capture(draft.rfp_id)
    _persist_proposal_draft(draft)
    if capture is not None:
        capture.finish(draft)


def _ensure_generated_at(draft: ProposalDraft) -> None:
    """Keep first-create time; stamp it once when content first appears."""
    if (draft.generated_at or "").strip():
        return
    existing = get_proposal_draft(draft.rfp_id)
    if existing and (existing.generated_at or "").strip():
        draft.generated_at = existing.generated_at
        return
    filled = sum(1 for s in (draft.sections or []) if (s.content or "").strip())
    if filled > 0:
        draft.generated_at = datetime.now(timezone.utc).isoformat()


def _persist_proposal_draft(draft: ProposalDraft) -> None:
    try:
        _ensure_generated_at(draft)
        if _use_supabase():
            _with_supabase_retry(
                "save_proposal_draft",
                lambda: sb.save_proposal_draft(draft),
                retries=_SUPABASE_WRITE_RETRIES,
            )
            return
        now = datetime.now(timezone.utc).isoformat()
        draft.updated_at = now
        with _connect() as conn:
            conn.execute(
                """
                INSERT INTO proposal_drafts (rfp_id, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(rfp_id) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = excluded.updated_at
                """,
                (draft.rfp_id, draft.model_dump_json(by_alias=True), now),
            )
            sections = draft.sections or []
            filled = sum(1 for s in sections if (s.content or "").strip())
            if filled > 0:
                note = f"Proposal draft updated — {filled}/{len(sections)} sections filled"
                conn.execute(
                    """
                    UPDATE rfps
                    SET last_activity = ?, last_activity_note = ?
                    WHERE id = ? OR external_id = ?
                    """,
                    (now, note[:250], draft.rfp_id, draft.rfp_id),
                )
    finally:
        _cache_invalidate(_draft_read_cache, _draft_read_cache_lock, draft.rfp_id)


async def aget_research_cache(rfp_id: str) -> ProposalResearchCache | None:
    return await asyncio.to_thread(get_research_cache, rfp_id)


async def asave_research_cache(cache: ProposalResearchCache) -> None:
    await asyncio.to_thread(save_research_cache, cache)


async def aget_proposal_draft(rfp_id: str) -> ProposalDraft | None:
    return await asyncio.to_thread(get_proposal_draft, rfp_id)


async def asave_proposal_draft(draft: ProposalDraft) -> None:
    await asyncio.to_thread(save_proposal_draft, draft)


def list_google_doc_urls() -> dict[str, str]:
    """Map rfp_id → Google Doc URL from saved proposal drafts."""
    if _use_supabase():
        return _with_supabase_retry(
            "list_google_doc_urls",
            lambda: sb.list_google_doc_urls(),
            retries=_SUPABASE_READ_RETRIES,
        )
    out: dict[str, str] = {}
    with _connect() as conn:
        rows = conn.execute("SELECT rfp_id, payload FROM proposal_drafts").fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except Exception:
            continue
        url = payload.get("googleDocUrl") or payload.get("google_doc_url")
        if isinstance(url, str) and url.strip():
            out[str(row["rfp_id"])] = url.strip()
    return out


def list_proposal_draft_summaries() -> list[dict]:
    """Return draft summaries sorted newest-first for the dashboard."""
    if _use_supabase():
        return _with_supabase_retry(
            "list_proposal_draft_summaries",
            lambda: sb.list_proposal_draft_summaries(),
            retries=_SUPABASE_READ_RETRIES,
        )
    out: list[dict] = []
    with _connect() as conn:
        rows = conn.execute(
            "SELECT rfp_id, updated_at, payload FROM proposal_drafts ORDER BY updated_at DESC"
        ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        sections = payload.get("sections") or []
        if not isinstance(sections, list):
            sections = []
        filled = sum(
            1
            for s in sections
            if isinstance(s, dict) and str(s.get("content") or "").strip()
        )
        generated = (
            payload.get("generatedAt")
            or payload.get("generated_at")
            or ""
        )
        out.append(
            {
                "rfp_id": str(row["rfp_id"]),
                "updated_at": str(row["updated_at"] or ""),
                "generated_at": str(generated or ""),
                "filled_count": filled,
                "section_count": len(sections),
            }
        )
    return out


def _parse_iso_utc(raw: str) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def _mon_sun_week_window(
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """
    Monday–Sunday week window covering last week and this week so far.

    Start = previous Monday 00:00 UTC
    End   = next Monday 00:00 UTC (exclusive)
    """
    now_utc = now or datetime.now(timezone.utc)
    this_monday = (now_utc - timedelta(days=now_utc.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    prev_monday = this_monday - timedelta(days=7)
    next_monday = this_monday + timedelta(days=7)
    return prev_monday, next_monday


def list_proposals_generated_last_week(
    summaries: list[dict] | None = None, *, days: int | None = None
) -> list[dict]:
    """Drafts Ralph first generated in the Mon–Sun week window, newest first.

    Created time = payload ``generatedAt`` when present; otherwise the earliest
    proposal-draft LLM stamp (not Go/No-Go, not later edit ``updated_at``).
    """
    from app.services.llm_call_log import first_proposal_generation_times

    rows = summaries if summaries is not None else list_proposal_draft_summaries()
    if days is not None:
        # Legacy rolling window (tests / callers); prefer Mon–Sun when omitted.
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        window_start, window_end = cutoff, datetime.now(timezone.utc) + timedelta(days=1)
    else:
        window_start, window_end = _mon_sun_week_window()

    missing_ids = [
        str(row.get("rfp_id") or "")
        for row in rows
        if int(row.get("filled_count") or 0) > 0
        and not str(row.get("generated_at") or "").strip()
        and str(row.get("rfp_id") or "").strip()
    ]
    llm_created = (
        first_proposal_generation_times(missing_ids) if missing_ids else {}
    )

    matched: list[tuple[float, dict]] = []
    for row in rows:
        if int(row.get("filled_count") or 0) <= 0:
            continue
        rid = str(row.get("rfp_id") or "").strip()
        # Never use updated_at (modified/view) — created time only.
        raw = str(row.get("generated_at") or "").strip() or llm_created.get(rid, "")
        stamp = _parse_iso_utc(raw)
        if stamp is None:
            continue
        if stamp < window_start or stamp >= window_end:
            continue
        matched.append(
            (
                stamp.timestamp(),
                {
                    **row,
                    "generated_at": raw,
                },
            )
        )
    matched.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in matched]


def count_proposals_generated_last_week(
    summaries: list[dict] | None = None, *, days: int | None = None
) -> int:
    """Count drafts Ralph first generated in the Mon–Sun week window."""
    return len(list_proposals_generated_last_week(summaries, days=days))


def delete_proposal_draft(rfp_id: str) -> None:
    """Hard-delete the proposal draft from DB so Reset starts completely fresh."""
    capture = begin_tweak_capture(rfp_id)
    try:
        _delete_proposal_draft_row(rfp_id)
    finally:
        # A deleted draft must not be served from the short poll cache.
        _cache_invalidate(_draft_read_cache, _draft_read_cache_lock, rfp_id)
    if capture is not None:
        capture.finish(None)


def _delete_proposal_draft_row(rfp_id: str) -> None:
    if _use_supabase():
        _with_supabase_retry(
            "delete_proposal_draft",
            lambda: sb.delete_proposal_draft(rfp_id),
            retries=_SUPABASE_WRITE_RETRIES,
        )
        return
    with _connect() as conn:
        conn.execute("DELETE FROM proposal_drafts WHERE rfp_id = ?", (rfp_id,))


def delete_research_cache(rfp_id: str) -> None:
    """Hard-delete the research cache (pipeline checkpoint, evidence, etc.) from DB."""
    if _use_supabase():
        _with_supabase_retry(
            "delete_research_cache",
            lambda: sb.delete_research_cache(rfp_id),
            retries=_SUPABASE_WRITE_RETRIES,
        )
        return
    with _connect() as conn:
        conn.execute("DELETE FROM proposal_research WHERE rfp_id = ?", (rfp_id,))


async def adelete_proposal_draft(rfp_id: str) -> None:
    await asyncio.to_thread(delete_proposal_draft, rfp_id)


async def adelete_research_cache(rfp_id: str) -> None:
    await asyncio.to_thread(delete_research_cache, rfp_id)


def _archive_counts(draft: ProposalDraft) -> tuple[int, int]:
    sections = draft.sections or []
    section_count = len(sections)
    filled_count = sum(1 for s in sections if (s.content or "").strip())
    return section_count, filled_count


def _prune_archives_sqlite(conn: sqlite3.Connection, rfp_id: str) -> None:
    rows = conn.execute(
        """
        SELECT id FROM proposal_draft_archives
        WHERE rfp_id = ?
        ORDER BY archived_at DESC
        """,
        (rfp_id,),
    ).fetchall()
    if len(rows) <= _MAX_ARCHIVES_PER_RFP:
        return
    drop_ids = [str(r["id"]) for r in rows[_MAX_ARCHIVES_PER_RFP:]]
    conn.executemany(
        "DELETE FROM proposal_draft_archives WHERE id = ?",
        [(i,) for i in drop_ids],
    )


def save_proposal_draft_archive(
    *,
    rfp_id: str,
    reason: str,
    label: str | None,
    payload: ProposalDraft,
) -> str:
    """Persist a full draft payload to the archive table. Returns archive id."""
    if _use_supabase():
        return _with_supabase_retry(
            "save_proposal_draft_archive",
            lambda: sb.save_proposal_draft_archive(
                rfp_id=rfp_id,
                reason=reason,
                label=label,
                payload=payload,
                max_per_rfp=_MAX_ARCHIVES_PER_RFP,
            ),
            retries=_SUPABASE_WRITE_RETRIES,
        )
    import uuid

    now = datetime.now(timezone.utc).isoformat()
    archive_id = str(uuid.uuid4())
    section_count, filled_count = _archive_counts(payload)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO proposal_draft_archives (
                id, rfp_id, archived_at, reason, label,
                section_count, filled_count, payload
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                archive_id,
                rfp_id,
                now,
                reason,
                label,
                section_count,
                filled_count,
                payload.model_dump_json(by_alias=True),
            ),
        )
        _prune_archives_sqlite(conn, rfp_id)
    return archive_id


def list_proposal_draft_archives(rfp_id: str) -> list[dict]:
    """Return archive metadata newest-first (no payloads)."""
    if _use_supabase():
        return _with_supabase_retry(
            "list_proposal_draft_archives",
            lambda: sb.list_proposal_draft_archives(rfp_id),
            retries=_SUPABASE_READ_RETRIES,
        )
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT id, rfp_id, archived_at, reason, label, section_count, filled_count
            FROM proposal_draft_archives
            WHERE rfp_id = ?
            ORDER BY archived_at DESC
            """,
            (rfp_id,),
        ).fetchall()
    return [
        {
            "id": str(row["id"]),
            "rfp_id": str(row["rfp_id"]),
            "archived_at": str(row["archived_at"]),
            "reason": str(row["reason"]),
            "label": row["label"],
            "section_count": int(row["section_count"] or 0),
            "filled_count": int(row["filled_count"] or 0),
        }
        for row in rows
    ]


def get_proposal_draft_archive(rfp_id: str, archive_id: str) -> ProposalDraft | None:
    if _use_supabase():
        return _with_supabase_retry(
            "get_proposal_draft_archive",
            lambda: sb.get_proposal_draft_archive(rfp_id, archive_id),
            retries=_SUPABASE_READ_RETRIES,
        )
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT payload FROM proposal_draft_archives
            WHERE rfp_id = ? AND id = ?
            """,
            (rfp_id, archive_id),
        ).fetchone()
    if not row:
        return None
    return ProposalDraft.model_validate(json.loads(row["payload"]))


def restore_proposal_draft_archive(rfp_id: str, archive_id: str) -> ProposalDraft:
    archived = get_proposal_draft_archive(rfp_id, archive_id)
    if archived is None:
        raise KeyError(f"Archive {archive_id} not found for {rfp_id}")
    # Ensure restored draft points at this RFP and gets a fresh updatedAt via save.
    restored = archived.model_copy(update={"rfp_id": rfp_id})
    save_proposal_draft(restored)
    return get_proposal_draft(rfp_id) or restored


async def asave_proposal_draft_archive(
    *,
    rfp_id: str,
    reason: str,
    label: str | None,
    payload: ProposalDraft,
) -> str:
    return await asyncio.to_thread(
        save_proposal_draft_archive,
        rfp_id=rfp_id,
        reason=reason,
        label=label,
        payload=payload,
    )


async def alist_proposal_draft_archives(rfp_id: str) -> list[dict]:
    return await asyncio.to_thread(list_proposal_draft_archives, rfp_id)


async def aget_proposal_draft_archive(
    rfp_id: str, archive_id: str
) -> ProposalDraft | None:
    return await asyncio.to_thread(get_proposal_draft_archive, rfp_id, archive_id)


async def arestore_proposal_draft_archive(
    rfp_id: str, archive_id: str
) -> ProposalDraft:
    return await asyncio.to_thread(restore_proposal_draft_archive, rfp_id, archive_id)
