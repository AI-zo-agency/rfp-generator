import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.models.rfp import (
    ActivityItem,
    CurrentProposalItem,
    DashboardResponse,
    GeneratedLastWeekItem,
    ManualRfpCreate,
    RfpRecord,
)
from app.services import supabase_db as sb
from app.services.go_no_go_service import GoNoGoError, analyze_rfp
from app.services.proposal_repository import (
    list_proposal_draft_summaries,
    list_proposals_generated_last_week,
)
from app.services.rfp_repository import (
    TERMINAL_STATUSES,
    clear_go_no_go_analysis,
    compute_stats,
    delete_rfp,
    get_rfp,
    get_rfp_pdf_path,
    insert_manual_rfp,
    list_rfps,
    mark_rfp_go,
    save_go_no_go_analysis,
    save_manual_pdf,
    save_rfp_bid_scope,
    update_rfp_pdf_path,
    upsert_rfp,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/rfps", tags=["rfps"])


def _optional_form_int(value: object | None) -> int | None:
    if value is None or value == "":
        return None
    return int(str(value))


def _validate_manual_payload(payload: ManualRfpCreate) -> None:
    if len(payload.title.strip()) < 3:
        raise HTTPException(status_code=400, detail="Title must be at least 3 characters")
    if not payload.client.strip():
        raise HTTPException(status_code=400, detail="Client is required")
    if not payload.due_date.strip():
        raise HTTPException(status_code=400, detail="dueDate is required")


@router.get("", response_model=list[RfpRecord])
def get_rfps() -> list[RfpRecord]:
    return list_rfps()


def _rfp_lookup(all_rfps: list[RfpRecord]) -> dict[str, RfpRecord]:
    by_key: dict[str, RfpRecord] = {}
    for rfp in all_rfps:
        by_key[rfp.id] = rfp
        if rfp.external_id:
            by_key[rfp.external_id] = rfp
    return by_key


def _build_current_proposals(
    all_rfps: list[RfpRecord],
    summaries: list[dict] | None = None,
) -> tuple[list[CurrentProposalItem], CurrentProposalItem | None]:
    by_key = _rfp_lookup(all_rfps)
    items: list[CurrentProposalItem] = []
    if summaries is None:
        try:
            summaries = list_proposal_draft_summaries()
        except Exception as exc:
            logger.warning("list_proposal_draft_summaries failed: %s", exc)
            summaries = []

    for summary in summaries:
        rfp = by_key.get(str(summary.get("rfp_id") or ""))
        if not rfp:
            continue
        if rfp.status in TERMINAL_STATUSES:
            continue
        filled = int(summary.get("filled_count") or 0)
        if filled <= 0:
            continue
        items.append(
            CurrentProposalItem(
                rfpId=rfp.id,
                rfpTitle=rfp.title,
                client=rfp.client,
                updatedAt=str(summary.get("updated_at") or rfp.last_activity or ""),
                filledCount=filled,
                sectionCount=int(summary.get("section_count") or 0),
                stage=rfp.stage,
                lastActivityNote=rfp.last_activity_note or "",
            )
        )
        if len(items) >= 8:
            break

    latest = items[0] if items else None
    return items, latest


def _short_activity_action(note: str, *, fallback: str) -> str:
    text = (note or "").strip()
    if not text:
        return fallback
    lower = text.casefold()
    if "go/no-go" in lower or "go / no-go" in lower:
        # Prefer the first clause before the essay summary starts.
        head = text.split(". ", 1)[0].strip()
        if len(head) > 90:
            head = head[:87].rstrip() + "…"
        return head
    if text.startswith("Key Personas selected"):
        count = text.count(",") + 1 if ":" in text else 0
        return f"Key personas selected{f' · {count}' if count else ''}"
    if "proposal draft updated" in lower:
        return text if len(text) <= 80 else text[:77].rstrip() + "…"
    if len(text) > 88:
        return text[:85].rstrip() + "…"
    return text


def _build_recent_activity(
    all_rfps: list[RfpRecord],
    current_proposals: list[CurrentProposalItem],
) -> list[ActivityItem]:
    items: list[ActivityItem] = []
    proposal_ids = {p.rfp_id for p in current_proposals}

    for proposal in current_proposals[:4]:
        action = (
            f"Draft updated · {proposal.filled_count}/"
            f"{proposal.section_count} sections"
        )
        items.append(
            ActivityItem(
                id=f"proposal-{proposal.rfp_id}-{proposal.updated_at}",
                rfpId=proposal.rfp_id,
                rfpTitle=proposal.rfp_title,
                action=action,
                actor="Proposal",
                timestamp=proposal.updated_at,
            )
        )

    for rfp in all_rfps:
        ts = (rfp.last_activity or "").strip()
        note = (rfp.last_activity_note or "").strip()
        if not ts or not note:
            continue
        # Draft updates already represented above — skip duplicate noise.
        if rfp.id in proposal_ids and "proposal draft updated" in note.casefold():
            continue
        actor = "System"
        lower_note = note.casefold()
        if "go/no-go" in lower_note or "marked as go" in lower_note:
            actor = "Go/No-Go"
        elif "persona" in lower_note or "draft" in lower_note:
            actor = "Proposal"
        items.append(
            ActivityItem(
                id=f"rfp-{rfp.id}-{ts}",
                rfpId=rfp.id,
                rfpTitle=rfp.title,
                action=_short_activity_action(note, fallback="Pipeline update"),
                actor=actor,
                timestamp=ts,
            )
        )

    def _ts_key(item: ActivityItem) -> float:
        try:
            return datetime.fromisoformat(
                item.timestamp.replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            return 0.0

    items.sort(key=_ts_key, reverse=True)
    seen: set[tuple[str, str]] = set()
    deduped: list[ActivityItem] = []
    for item in items:
        key = (item.rfp_id, item.action)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
        if len(deduped) >= 8:
            break
    return deduped


@router.get("/dashboard", response_model=DashboardResponse)
def get_dashboard() -> DashboardResponse:
    all_rfps = list_rfps()
    active = [r for r in all_rfps if r.status not in TERMINAL_STATUSES]
    try:
        draft_summaries = list_proposal_draft_summaries()
    except Exception as exc:
        logger.warning("list_proposal_draft_summaries failed: %s", exc)
        draft_summaries = []
    current_proposals, latest_proposal = _build_current_proposals(
        all_rfps, draft_summaries
    )
    recent_activity = _build_recent_activity(all_rfps, current_proposals)
    by_key = _rfp_lookup(all_rfps)
    generated_rows = list_proposals_generated_last_week(draft_summaries)
    generated_last_week: list[GeneratedLastWeekItem] = []
    for summary in generated_rows:
        rfp = by_key.get(str(summary.get("rfp_id") or ""))
        if not rfp:
            continue
        generated_last_week.append(
            GeneratedLastWeekItem(
                rfpId=rfp.id,
                rfpTitle=rfp.title,
                client=rfp.client,
                generatedAt=str(summary.get("generated_at") or ""),
                filledCount=int(summary.get("filled_count") or 0),
                sectionCount=int(summary.get("section_count") or 0),
            )
        )
    stats = compute_stats(all_rfps)
    stats.proposals_generated_last_week = len(generated_last_week)
    return DashboardResponse(
        rfps=active,
        allRfps=all_rfps,
        stats=stats,
        recentActivity=recent_activity,
        currentProposals=current_proposals,
        latestProposal=latest_proposal,
        generatedLastWeek=generated_last_week,
    )


@router.put("/upsert")
def upsert_rfp_endpoint(record: RfpRecord) -> dict[str, bool]:
    """JustWin sync — upsert by external_id."""
    upsert_rfp(record)
    try:
        from app.services.user_activity import emit_activity

        emit_activity(
            workspace="rfp",
            action="rfp.justwin_upserted",
            summary=f"JustWin upsert “{(record.title or record.id)[:80]}”",
            entity_type="rfp",
            entity_id=record.id,
            entity_label=(record.title or record.id)[:300],
            metadata={
                "external_id": getattr(record, "external_id", None),
                "source": "justwin",
            },
        )
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@router.get("/{rfp_id}", response_model=RfpRecord)
def get_rfp_by_id(rfp_id: str) -> RfpRecord:
    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")
    return rfp


@router.delete("/{rfp_id}")
async def delete_rfp_endpoint(rfp_id: str) -> dict[str, object]:
    rfp = delete_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    logger.info("Deleted RFP %s (%r)", rfp.id, rfp.title)
    try:
        from app.services.user_activity import emit_activity

        emit_activity(
            workspace="rfp",
            action="rfp.deleted",
            summary=f"Deleted RFP “{(rfp.title or rfp.id)[:80]}”",
            entity_type="rfp",
            entity_id=rfp.id,
            entity_label=(rfp.title or rfp.id)[:300],
            outcome="completed",
        )
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "deletedId": rfp.id}


@router.post("/extract-due-date")
async def extract_due_date_from_pdf(request: Request) -> dict[str, str | None]:
    """Parse an uploaded solicitation PDF and return a detected due date (ISO)."""
    content_type = request.headers.get("content-type", "")
    content: bytes | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        pdf_file = form.get("pdf")
        if pdf_file and hasattr(pdf_file, "read"):
            content = await pdf_file.read()
    else:
        content = await request.body()

    if not content:
        raise HTTPException(status_code=400, detail="PDF file is required")

    if not content.startswith(b"%PDF"):
        raise HTTPException(status_code=400, detail="File must be a PDF")

    from app.services.rfp_due_date import extract_due_date_from_pdf_bytes

    due_date = extract_due_date_from_pdf_bytes(content)
    return {"dueDate": due_date}


@router.post("", response_model=RfpRecord, status_code=201)
async def create_manual_rfp(request: Request) -> RfpRecord:
    content_type = request.headers.get("content-type", "")

    if "multipart/form-data" in content_type:
        form = await request.form()
        payload = ManualRfpCreate(
            title=str(form.get("title", "")),
            client=str(form.get("client", "")),
            location=str(form.get("location", "")),
            sector=str(form.get("sector", "Public Sector")),
            dueDate=str(form.get("dueDate", "")),
            description=str(form.get("description", "")) or None,
            pageLimit=_optional_form_int(form.get("pageLimit")),
            estimatedValue=_optional_form_int(form.get("estimatedValue")),
            priority=str(form.get("priority", "medium")),  # type: ignore[arg-type]
        )
        pdf_file = form.get("pdf")
    else:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail="Expected JSON or multipart form data for manual RFP create.",
            ) from exc
        payload = ManualRfpCreate.model_validate(body)
        pdf_file = None

    _validate_manual_payload(payload)
    record = insert_manual_rfp(payload)

    if pdf_file and hasattr(pdf_file, "read"):
        content = await pdf_file.read()
        try:
            pdf_path = save_manual_pdf(record.id, content)
            update_rfp_pdf_path(record.id, pdf_path)
            refreshed = get_rfp(record.id)
            if refreshed:
                record = refreshed
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        from app.services.user_activity import emit_activity

        emit_activity(
            workspace="rfp",
            action="rfp.created_manual",
            summary=f"Created manual RFP “{record.title}”",
            entity_type="rfp",
            entity_id=record.id,
            entity_label=(record.title or record.id)[:300],
        )
    except Exception:  # noqa: BLE001
        pass
    return record


@router.post("/{rfp_id}/go")
def mark_go(rfp_id: str) -> dict[str, str]:
    if not mark_rfp_go(rfp_id):
        raise HTTPException(status_code=404, detail="RFP not found")
    try:
        from app.services.user_activity import emit_activity

        rfp = get_rfp(rfp_id)
        emit_activity(
            workspace="rfp",
            action="rfp.marked_go",
            summary="Marked RFP as Go",
            entity_type="rfp",
            entity_id=rfp_id,
            entity_label=((rfp.title if rfp else None) or rfp_id)[:300],
        )
    except Exception:  # noqa: BLE001
        pass
    return {"ok": "true", "goNoGo": "go"}


class BidScopeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    selected_tracks: list[str] = Field(alias="selectedTracks")
    invalidate_artifacts: bool = Field(default=True, alias="invalidateArtifacts")


async def _invalidate_proposal_artifacts(rfp_id: str) -> None:
    """Lazy import — proposals module pulls LangChain and is heavy for unit tests."""
    from app.api.v1.proposals import clear_proposal_artifacts_for_rfp

    await clear_proposal_artifacts_for_rfp(rfp_id)


@router.put("/{rfp_id}/bid-scope", response_model=RfpRecord)
async def put_bid_scope(rfp_id: str, body: BidScopeRequest) -> RfpRecord:
    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    selected: list[str] = []
    seen: set[str] = set()
    for t in body.selected_tracks:
        label = (t or "").strip()
        if not label or label in seen:
            continue
        seen.add(label)
        selected.append(label)
    if not selected:
        raise HTTPException(
            status_code=400, detail="Select at least one track (or all tracks)."
        )

    locked_at = datetime.now(timezone.utc).isoformat()
    updated = save_rfp_bid_scope(rfp_id, selected, locked_at=locked_at)
    if updated is None:
        raise HTTPException(status_code=404, detail="RFP not found")

    if body.invalidate_artifacts:
        await _invalidate_proposal_artifacts(rfp_id)
        refreshed = get_rfp(rfp_id)
        if refreshed:
            return refreshed
    return updated


# Go/No-Go "can take a few minutes"; past this, a still-"running" signal is a
# zombie (dead run's persisted note or an orphaned job lock), not a live job.
_GO_NO_GO_STALE_RUNNING_SEC = 20 * 60


def _go_no_go_lock_key(rfp_id: str) -> str:
    # Independent of the proposal-pipeline lock (proposal_job_runner.py
    # defaults to lock_key=rfp_id for those 7 phases) — Go/No-Go and proposal
    # generation have always been able to run concurrently on the same RFP,
    # tracked in separate dicts before this migration; this key preserves
    # that instead of accidentally coupling them under one lock.
    return f"{rfp_id}:go-no-go"


@router.post("/{rfp_id}/analyze")
async def analyze_go_no_go(rfp_id: str) -> dict[str, object]:
    """Start Go/No-Go in the background and return immediately.

    Long LLM calls (60–120s+) used to hold the Next.js proxy open until the
    connection died ("Could not reach" / "Invalid JSON"). Clients poll
    GET /{id}/analyze/status instead.

    Dispatched through the same job tracker the proposal pipeline uses
    (proposal_job_runner.py) — Celery/Redis in production, in-process
    asyncio locally without Redis — instead of a second, separate in-memory
    dict that could get orphaned on a restart.
    """
    from app.services.monthly_llm_budget import raise_http_if_monthly_budget_blocked
    from app.services.proposal_job_runner import get_proposal_job, start_proposal_job

    raise_http_if_monthly_budget_blocked()

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    lock_key = _go_no_go_lock_key(rfp_id)
    existing = await get_proposal_job(rfp_id, lock_key=lock_key)
    if existing and existing.status == "running":
        return {
            "ok": True,
            "status": "running",
            "rfpId": rfp_id,
            "message": "Go/No-Go analysis already running",
        }

    # Drop stale Stage 1 results so re-runs never show the prior GO panel.
    clear_go_no_go_analysis(rfp_id)

    from app.services.llm_call_context import get_llm_user_email

    user_email = get_llm_user_email()

    from app.services.activity_runs import emit_gonogo_outcome, ledger_run_scope, new_ledger_run_id

    # One click = one ledger run. The worker gets the id and the owner explicitly.
    ledger_run_id = new_ledger_run_id()

    async def _run_inner(llm_run_id: str) -> None:
        from app.services.llm_call_context import llm_call_context

        try:
            current = get_rfp(rfp_id)
            if not current:
                raise GoNoGoError("RFP not found", status_code=404)
            with llm_call_context(
                rfp_id=rfp_id,
                run_id=llm_run_id,
                node_name="go_no_go",
                user_email=user_email or None,
            ):
                analysis = await analyze_rfp(current)
            updated = save_go_no_go_analysis(rfp_id, analysis)
            if not updated:
                raise GoNoGoError("RFP not found after save", status_code=404)
            logger.info("Go/No-Go background job completed for %s", rfp_id)
            emit_gonogo_outcome(
                rfp_id,
                title=current.title or rfp_id,
                ok=True,
                recommendation=getattr(analysis, "recommendation", None),
            )
        except GoNoGoError as exc:
            logger.error("Go/No-Go failed for %s: %s", rfp_id, exc)
            _mark_analyze_failed(rfp_id, str(exc))
            emit_gonogo_outcome(rfp_id, title=rfp.title or rfp_id, ok=False, error=str(exc))
            raise
        except Exception as exc:
            logger.exception("Go/No-Go unexpected failure for %s", rfp_id)
            _mark_analyze_failed(rfp_id, f"Go/No-Go analysis failed: {exc}")
            emit_gonogo_outcome(rfp_id, title=rfp.title or rfp_id, ok=False, error=str(exc))
            raise

    async def _run() -> None:
        import uuid

        llm_run_id = str(uuid.uuid4())
        with ledger_run_scope(
            ledger_run_id=ledger_run_id, owner_email=user_email or "", llm_run_id=llm_run_id
        ):
            await _run_inner(llm_run_id)

    def _celery_dispatch() -> object:
        from app.celery_app import run_go_no_go_task

        return run_go_no_go_task.delay(rfp_id, user_email, ledger_run_id)

    await start_proposal_job(
        rfp_id,
        "go-no-go",
        _run,
        celery_dispatch=_celery_dispatch,
        lock_key=lock_key,
    )
    try:
        from app.services.user_activity import emit_activity

        emit_activity(
            workspace="rfp",
            action="rfp.gonogo_started",
            summary=f"Started Go/No-Go analysis",
            entity_type="rfp",
            entity_id=rfp_id,
            entity_label=(rfp.title or rfp_id)[:300],
            run_id=ledger_run_id,
            outcome="started",
        )
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "status": "running",
        "rfpId": rfp_id,
        "message": "Go/No-Go analysis started",
    }


@router.get("/{rfp_id}/analyze/status")
async def analyze_go_no_go_status(rfp_id: str) -> dict[str, object]:
    from app.services.proposal_job_runner import get_proposal_job

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    job = await get_proposal_job(rfp_id, lock_key=_go_no_go_lock_key(rfp_id))
    if job and job.status == "running":
        # Guard against an orphaned job lock (e.g. a Redis lock that outlived its
        # dead worker across a redeploy) reporting "running" indefinitely.
        from app.services.proposal_job_runner import _iso_age_sec

        age = _iso_age_sec(job.started_at)
        if age is None or age < _GO_NO_GO_STALE_RUNNING_SEC:
            return {
                "status": "running",
                "rfpId": rfp_id,
                "startedAt": job.started_at,
            }
        # Stale lock — free it so the UI unsticks and a re-run is possible.
        try:
            from app.services.proposal_job_runner import cancel_proposal_job

            await cancel_proposal_job(rfp_id, lock_key=_go_no_go_lock_key(rfp_id))
        except Exception:  # noqa: BLE001 — best-effort; status below still unsticks
            logger.warning("Could not clear stale Go/No-Go job lock for %s", rfp_id)
    if job and job.status == "failed":
        return {
            "status": "failed",
            "rfpId": rfp_id,
            "error": job.error or "Go/No-Go analysis failed",
        }
    if rfp.go_no_go_analysis:
        return {
            "status": "completed",
            "rfpId": rfp_id,
            "recommendation": rfp.go_no_go,
        }
    if job and job.status == "completed":
        return {"status": "completed", "rfpId": rfp_id}

    note = (rfp.last_activity_note or "").lower()
    if "go/no-go analysis failed" in note:
        return {
            "status": "failed",
            "rfpId": rfp_id,
            "error": rfp.last_activity_note,
        }
    if "re-run in progress" in note or "analysis in progress" in note:
        # Only trust this persisted note while it is RECENT. It survives backend
        # restarts/redeploys, so a run that died without marking itself failed
        # (crash, OOM, worker killed, redeploy mid-run) would otherwise report
        # "running" forever. Past the stale window with no live job, the run is
        # gone — report idle so the UI unsticks and the user can re-run.
        from app.services.proposal_job_runner import _iso_age_sec

        age = _iso_age_sec(rfp.last_activity)
        if age is None or age < _GO_NO_GO_STALE_RUNNING_SEC:
            return {"status": "running", "rfpId": rfp_id}
        return {"status": "idle", "rfpId": rfp_id, "stale": True}

    return {"status": "idle", "rfpId": rfp_id}


@router.post("/{rfp_id}/analyze/stop")
async def stop_go_no_go_analysis(rfp_id: str) -> dict[str, object]:
    """Stop a running Go/No-Go analysis: cancel the job and clear the running
    signal so the UI unsticks immediately (no wait for the stale-window guard)."""
    from app.services.proposal_generation_cancel import request_generation_cancel
    from app.services.proposal_job_runner import cancel_proposal_job

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    request_generation_cancel(rfp_id)
    try:
        await cancel_proposal_job(rfp_id, lock_key=_go_no_go_lock_key(rfp_id))
    except Exception:  # noqa: BLE001 — still clear the persisted running signal
        logger.warning("cancel_proposal_job failed for Go/No-Go %s", rfp_id)
    # Overwrite the persisted "in progress" note so GET /analyze/status reports
    # idle on the next poll (the message avoids the "failed" keyword on purpose).
    _mark_analyze_failed(rfp_id, "Go/No-Go analysis stopped by user.")
    try:
        from app.services.user_activity import emit_activity

        emit_activity(
            workspace="rfp",
            action="rfp.gonogo_stopped",
            summary="Go/No-Go stopped by user",
            entity_type="rfp",
            entity_id=rfp_id,
            entity_label=(rfp.title or rfp_id)[:300],
            outcome="cancelled",
        )
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "status": "idle",
        "rfpId": rfp_id,
        "message": "Go/No-Go analysis stopped.",
    }


def _mark_analyze_failed(rfp_id: str, error: str) -> None:
    """Persist a failure note so GET /analyze/status has a durable fallback
    signal even if job-tracker state itself is unavailable (matches the
    existing rfp.last_activity_note fallback path above)."""
    try:
        if sb.use_supabase_db():
            now = datetime.now(timezone.utc).isoformat()
            client = sb._get_client()  # noqa: SLF001 — shared Supabase client
            client.table("rfps").update(
                {
                    "last_activity": now,
                    "last_activity_note": error[:500],
                }
            ).or_(f"id.eq.{rfp_id},external_id.eq.{rfp_id}").execute()
    except Exception:  # noqa: BLE001 — status already recorded in memory
        logger.warning("Could not persist Go/No-Go failure note for %s", rfp_id)


@router.post("/{rfp_id}/pdf")
async def upload_rfp_pdf(rfp_id: str, request: Request) -> dict[str, str]:
    """Upload or replace RFP PDF (Supabase bucket when configured)."""
    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    content_type = request.headers.get("content-type", "")
    content: bytes | None = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        pdf_file = form.get("pdf")
        if pdf_file and hasattr(pdf_file, "read"):
            content = await pdf_file.read()
    else:
        content = await request.body()

    if not content:
        raise HTTPException(status_code=400, detail="PDF file is required")

    try:
        pdf_path = save_manual_pdf(rfp_id, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    update_rfp_pdf_path(rfp_id, pdf_path)
    try:
        from app.services.user_activity import emit_activity

        emit_activity(
            workspace="rfp",
            action="rfp.pdf_uploaded",
            summary=f"Uploaded RFP PDF for “{(rfp.title or rfp_id)[:80]}”",
            entity_type="rfp",
            entity_id=rfp_id,
            entity_label=(rfp.title or rfp_id)[:300],
            metadata={"pdf_path": pdf_path[:200] if pdf_path else None},
            outcome="completed",
        )
    except Exception:  # noqa: BLE001
        pass
    return {"ok": "true", "pdfPath": pdf_path}


async def _require_go_no_go_idle(rfp_id: str) -> None:
    """Cite-linked packet changes must not stack a second Fit job.

    Uses the same stale-lock window as GET /analyze/status so a dead worker's
    lock does not block uploads while the UI shows Fit as complete.
    """
    from app.services.proposal_job_runner import (
        _iso_age_sec,
        cancel_proposal_job,
        get_proposal_job,
    )

    lock_key = _go_no_go_lock_key(rfp_id)
    existing = await get_proposal_job(rfp_id, lock_key=lock_key)
    if not existing or existing.status not in ("queued", "running"):
        return

    age = _iso_age_sec(existing.started_at)
    if age is not None and age >= _GO_NO_GO_STALE_RUNNING_SEC:
        try:
            await cancel_proposal_job(rfp_id, lock_key=lock_key)
        except Exception:  # noqa: BLE001
            logger.warning("Could not clear stale Go/No-Go lock before packet upload %s", rfp_id)
        return

    raise HTTPException(
        status_code=409,
        detail="Go/No-Go analysis already running — wait for it to finish, then retry",
    )


async def start_attachment_fit_refresh(
    rfp_id: str,
    *,
    cite_target: str,
    action: str = "upload",
    cite_quote: str = "",
) -> dict[str, object]:
    """Light Fit refresh from one attachment — does not re-judge the whole RFP.

    Reuses the Go/No-Go job lock so the existing analyze/status poll works.
    Keeps prior scores on screen (does not clear analysis) until the refresh saves.
    """
    from app.services.activity_runs import emit_gonogo_outcome, ledger_run_scope, new_ledger_run_id
    from app.services.go_no_go_attachment_refresh import refresh_go_no_go_for_attachment
    from app.services.go_no_go_service import analysis_activity_note
    from app.services.llm_call_context import get_llm_user_email, llm_call_context
    from app.services.monthly_llm_budget import raise_http_if_monthly_budget_blocked
    from app.services.proposal_job_runner import get_proposal_job, start_proposal_job

    raise_http_if_monthly_budget_blocked()

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    lock_key = _go_no_go_lock_key(rfp_id)
    existing = await get_proposal_job(rfp_id, lock_key=lock_key)
    if existing and existing.status == "running":
        return {
            "ok": True,
            "status": "running",
            "rfpId": rfp_id,
            "mode": "attachment",
            "message": "Fit refresh already running",
        }

    user_email = get_llm_user_email()
    ledger_run_id = new_ledger_run_id()
    cite = (cite_target or "").strip()
    act = "delete" if action == "delete" else "upload"
    quote = (cite_quote or "").strip()

    # Mark in-progress without wiping prior Fit (unlike full analyze).
    try:
        if sb.use_supabase_db():
            now = datetime.now(timezone.utc).isoformat()
            client = sb._get_client()  # noqa: SLF001
            client.table("rfps").update(
                {
                    "last_activity": now,
                    "last_activity_note": (
                        f"Attachment Fit refresh in progress ({cite[:80]})…"
                    )[:500],
                }
            ).or_(f"id.eq.{rfp_id},external_id.eq.{rfp_id}").execute()
    except Exception:  # noqa: BLE001
        logger.warning("Could not stamp attachment Fit refresh note for %s", rfp_id)

    async def _run_inner(llm_run_id: str) -> None:
        from app.services.go_no_go_service import GoNoGoError

        try:
            current = get_rfp(rfp_id)
            if not current:
                raise GoNoGoError("RFP not found", status_code=404)
            with llm_call_context(
                rfp_id=rfp_id,
                run_id=llm_run_id,
                node_name="go_no_go_attachment_refresh",
                user_email=user_email or None,
            ):
                analysis = await refresh_go_no_go_for_attachment(
                    current,
                    cite_target=cite,
                    action=act,  # type: ignore[arg-type]
                    cite_quote=quote,
                )
            updated = save_go_no_go_analysis(rfp_id, analysis)
            if not updated:
                raise GoNoGoError("RFP not found after save", status_code=404)
            logger.info(
                "Attachment Fit refresh completed for %s cite=%s",
                rfp_id,
                cite,
            )
            emit_gonogo_outcome(
                rfp_id,
                title=current.title or rfp_id,
                ok=True,
                recommendation=getattr(analysis, "recommendation", None),
            )
            # Stamp a short note that this was attachment-scoped.
            try:
                note = analysis_activity_note(analysis)
                if sb.use_supabase_db():
                    now = datetime.now(timezone.utc).isoformat()
                    client = sb._get_client()  # noqa: SLF001
                    client.table("rfps").update(
                        {
                            "last_activity": now,
                            "last_activity_note": (
                                f"{note} (attachment refresh: {cite[:60]})"
                            )[:500],
                        }
                    ).or_(f"id.eq.{rfp_id},external_id.eq.{rfp_id}").execute()
            except Exception:  # noqa: BLE001
                pass
        except GoNoGoError as exc:
            logger.error("Attachment Fit refresh failed for %s: %s", rfp_id, exc)
            _mark_analyze_failed(rfp_id, str(exc))
            emit_gonogo_outcome(
                rfp_id, title=rfp.title or rfp_id, ok=False, error=str(exc)
            )
            raise
        except Exception as exc:
            logger.exception("Attachment Fit refresh unexpected failure for %s", rfp_id)
            _mark_analyze_failed(rfp_id, f"Attachment Fit refresh failed: {exc}")
            emit_gonogo_outcome(
                rfp_id, title=rfp.title or rfp_id, ok=False, error=str(exc)
            )
            raise

    async def _run() -> None:
        import uuid

        llm_run_id = str(uuid.uuid4())
        with ledger_run_scope(
            ledger_run_id=ledger_run_id, owner_email=user_email or "", llm_run_id=llm_run_id
        ):
            await _run_inner(llm_run_id)

    def _celery_dispatch() -> object:
        from app.celery_app import run_attachment_fit_refresh_task

        return run_attachment_fit_refresh_task.delay(
            rfp_id, cite, act, quote, user_email or "", ledger_run_id
        )

    await start_proposal_job(
        rfp_id,
        "go-no-go-attachment",
        _run,
        celery_dispatch=_celery_dispatch,
        lock_key=lock_key,
    )
    return {
        "ok": True,
        "status": "running",
        "rfpId": rfp_id,
        "mode": "attachment",
        "citeTarget": cite,
        "message": "Attachment Fit refresh started",
    }


@router.get("/{rfp_id}/packet-files")
async def list_rfp_packet_files(rfp_id: str) -> dict[str, object]:
    """List cite-linked supplemental PDFs beside the primary solicitation."""
    from app.services.rfp_packet_files import list_packet_files

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")
    files = list_packet_files(rfp_id)
    return {
        "files": [f.model_dump(by_alias=True) for f in files],
    }


@router.post("/{rfp_id}/packet-files")
async def upload_rfp_packet_file(rfp_id: str, request: Request) -> dict[str, object]:
    """Attach a cite-linked exhibit PDF without starting Fit.

    Operators add every missing file first, then confirm a Go/No-Go update
    from the UI (full analyze) so Fit is not re-run after each upload.
    """
    from app.services.llm_call_context import get_llm_user_email
    from app.services.rfp_packet_files import upsert_packet_file
    from app.services.user_activity import emit_activity

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    await _require_go_no_go_idle(rfp_id)

    form = await request.form()
    cite_target = str(form.get("citeTarget") or form.get("cite_target") or "").strip()
    cite_quote = str(form.get("citeQuote") or form.get("cite_quote") or "").strip()
    pdf_file = form.get("pdf")
    if not cite_target:
        raise HTTPException(status_code=400, detail="citeTarget is required")
    if not pdf_file or not hasattr(pdf_file, "read"):
        raise HTTPException(status_code=400, detail="PDF file is required")

    content = await pdf_file.read()
    filename = str(getattr(pdf_file, "filename", None) or "exhibit.pdf")
    try:
        saved = upsert_packet_file(
            rfp_id,
            cite_target=cite_target,
            cite_quote=cite_quote,
            filename=filename,
            content=content,
            uploaded_by=get_llm_user_email() or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    try:
        emit_activity(
            workspace="rfp",
            action="rfp.packet_file_uploaded",
            summary=(
                f"Uploaded packet file “{cite_target}” for "
                f"“{(rfp.title or rfp_id)[:80]}”"
            ),
            entity_type="rfp",
            entity_id=rfp_id,
            entity_label=(rfp.title or rfp_id)[:300],
            metadata={
                "citeTarget": cite_target[:200],
                "fileId": saved.id,
                "filename": filename[:200],
            },
            outcome="completed",
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "file": saved.model_dump(by_alias=True),
        "analyzeStarted": False,
    }


@router.delete("/{rfp_id}/packet-files/{file_id}")
async def delete_rfp_packet_file_endpoint(
    rfp_id: str, file_id: str
) -> dict[str, object]:
    """Remove a cite-linked exhibit without starting Fit (confirm update in UI)."""
    from app.services.rfp_packet_files import delete_packet_file, get_packet_file
    from app.services.user_activity import emit_activity

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    await _require_go_no_go_idle(rfp_id)

    existing = get_packet_file(rfp_id, file_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Packet file not found")
    cite_target = existing.cite_target

    removed = delete_packet_file(rfp_id, file_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Packet file not found")

    try:
        emit_activity(
            workspace="rfp",
            action="rfp.packet_file_deleted",
            summary=f"Removed packet file for “{(rfp.title or rfp_id)[:80]}”",
            entity_type="rfp",
            entity_id=rfp_id,
            entity_label=(rfp.title or rfp_id)[:300],
            metadata={"fileId": file_id, "citeTarget": cite_target[:200]},
            outcome="completed",
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "ok": True,
        "deleted": True,
        "analyzeStarted": False,
    }


@router.api_route("/{rfp_id}/pdf", methods=["GET", "HEAD"])
def get_rfp_pdf(rfp_id: str, request: Request):
    from fastapi.responses import FileResponse, RedirectResponse, Response

    from app.services.rfp_content import resolve_rfp_pdf_path
    from app.services.rfp_storage import (
        is_supabase_path,
        load_rfp_pdf_bytes,
        resolve_pdf_view_url,
    )

    head_only = request.method == "HEAD"

    rfp = get_rfp(rfp_id)
    if not rfp:
        raise HTTPException(status_code=404, detail="RFP not found")

    pdf_path = rfp.pdf_path or get_rfp_pdf_path(rfp_id)

    if pdf_path and is_supabase_path(pdf_path):
        signed = resolve_pdf_view_url(rfp_id, pdf_path, sign=True)
        if signed and signed.startswith("http"):
            return RedirectResponse(url=signed, status_code=302)

    pdf_bytes = load_rfp_pdf_bytes(rfp_id, pdf_path)
    if pdf_bytes:
        headers = {
            "Content-Disposition": 'inline; filename="rfp.pdf"',
            "Content-Length": str(len(pdf_bytes)),
        }
        if head_only:
            return Response(status_code=200, media_type="application/pdf", headers=headers)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers=headers,
        )

    path = resolve_rfp_pdf_path(rfp_id, pdf_path)
    if not path:
        raise HTTPException(status_code=404, detail="PDF file not found")

    if head_only:
        size = path.stat().st_size
        return Response(
            status_code=200,
            media_type="application/pdf",
            headers={
                "Content-Disposition": 'inline; filename="rfp.pdf"',
                "Content-Length": str(size),
            },
        )

    return FileResponse(
        path,
        media_type="application/pdf",
        filename="rfp.pdf",
        content_disposition_type="inline",
    )
