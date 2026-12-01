from typing import Optional, List
import uuid
import json
from datetime import datetime
import httpx
from fastapi import APIRouter, Depends, HTTPException, Header
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, or_
from db.session import get_db
from core.config import settings
from models.event import Event
from models.entity import Entity
from models.relationship import Relationship
from models.note import Note
from models.flagged_event import FlaggedEvent
from models.evidence_file import EvidenceFile
from models.investigation import Investigation
from schemas.event import EventOut, TimelineOut, ConfidenceOut, EventLabelUpdate
from schemas.entity import EntityOut, GraphOut, RelationshipOut
from schemas.workspace import NoteCreate, NoteOut, FlagCreate, FlagOut
from temporal_engine.temporal import detect_conflicts
from temporal_engine.gaps import detect_gaps
from temporal_engine.confidence import compute_confidence
from relationship_engine.resolver import resolve_entities
from reporting.exporter import build_export, render_text_report


class ChatMessage(BaseModel):
    role: str
    content: str

class ChatRequest(BaseModel):
    message: str
    history: List[ChatMessage] = []

router = APIRouter()

# ── Events ──────────────────────────────────────────────────────────────────

@router.get("/{investigation_id}/events", response_model=list[EventOut])
async def list_events(
    investigation_id: uuid.UUID,
    source: Optional[str] = None,
    actor: Optional[str] = None,
    severity: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    q = select(Event).where(Event.investigation_id == investigation_id)
    if source:
        q = q.where(Event.source == source)
    if actor:
        q = q.where(Event.actor == actor)
    if severity:
        q = q.where(Event.severity == severity)
    q = q.order_by(Event.timestamp.asc().nullslast())
    result = await db.execute(q)
    return result.scalars().all()

# ── Timeline ────────────────────────────────────────────────────────────────

@router.get("/{investigation_id}/timeline", response_model=TimelineOut)
async def get_timeline(
    investigation_id: uuid.UUID,
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    q = select(Event).where(Event.investigation_id == investigation_id)
    if start_time:
        try:
            q = q.where(Event.timestamp >= datetime.fromisoformat(start_time))
        except ValueError:
            raise HTTPException(400, "Invalid start_time; use ISO 8601")
    if end_time:
        try:
            q = q.where(Event.timestamp <= datetime.fromisoformat(end_time))
        except ValueError:
            raise HTTPException(400, "Invalid end_time; use ISO 8601")
    q = q.order_by(Event.timestamp.asc().nullslast())
    result = await db.execute(q)
    events = result.scalars().all()
    conflicts = detect_conflicts(events)
    return TimelineOut(events=events, conflicts=conflicts, total=len(events))

# ── Confidence score ─────────────────────────────────────────────────────────

@router.get("/{investigation_id}/confidence", response_model=ConfidenceOut)
async def get_confidence(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    events_result = await db.execute(
        select(Event)
        .where(Event.investigation_id == investigation_id)
        .order_by(Event.timestamp.asc().nullslast())
    )
    events = events_result.scalars().all()

    files_result = await db.execute(
        select(EvidenceFile).where(EvidenceFile.investigation_id == investigation_id)
    )
    evidence_files = files_result.scalars().all()

    conflicts = detect_conflicts(events)
    gaps = detect_gaps(events)
    result = compute_confidence(events, evidence_files, conflicts, gaps)

    return ConfidenceOut(
        overall=result.overall,
        label=result.label,
        summary=result.summary,
        dimensions=[
            {"name": d.name, "score": d.score, "weight": d.weight, "detail": d.detail, "penalty": d.penalty}
            for d in result.dimensions
        ],
        gaps=result.gaps,
    )

# ── Evidence gaps ─────────────────────────────────────────────────────────────

@router.get("/{investigation_id}/gaps")
async def get_gaps(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Event)
        .where(Event.investigation_id == investigation_id)
        .order_by(Event.timestamp.asc().nullslast())
    )
    events = result.scalars().all()
    gaps = detect_gaps(events)
    return {"gaps": gaps, "total": len(gaps)}

# ── Event label (hypothesis pinning) ─────────────────────────────────────────

@router.patch("/{investigation_id}/events/{event_id}/label", response_model=EventOut)
async def label_event(
    investigation_id: uuid.UUID,
    event_id: uuid.UUID,
    payload: EventLabelUpdate,
    db: AsyncSession = Depends(get_db),
):
    event = await db.get(Event, event_id)
    if not event or event.investigation_id != investigation_id:
        raise HTTPException(404, "Event not found")
    valid = {None, "fact", "inference", "hypothesis"}
    if payload.label_type not in valid:
        raise HTTPException(400, f"label_type must be one of: {valid - {None}}")
    event.label_type = payload.label_type
    await db.commit()
    await db.refresh(event)
    return event

# ── AI Event explanation ─────────────────────────────────────────────────────

@router.post("/{investigation_id}/events/{event_id}/explain")
async def explain_event(
    investigation_id: uuid.UUID,
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    event = await db.get(Event, event_id)
    if not event or event.investigation_id != investigation_id:
        raise HTTPException(404, "Event not found")

    api_key = settings.ANTHROPIC_API_KEY
    if not api_key:
        raise HTTPException(422, "No Anthropic API key configured. Set ANTHROPIC_API_KEY in .env.")

    parts = []
    if event.timestamp:
        parts.append(f"Timestamp: {event.timestamp.isoformat()}")
    if event.severity:
        parts.append(f"Severity: {event.severity}")
    if event.actor:
        parts.append(f"Actor: {event.actor}")
    if event.action:
        parts.append(f"Action: {event.action}")
    if event.object:
        parts.append(f"Object/Target: {event.object}")
    if event.source:
        parts.append(f"Source file: {event.source.split('/')[-1]}")
    if event.raw:
        parts.append(f"Raw log entry:\n{event.raw}")

    prompt = f"""You are a security analyst and incident responder. Explain the following event from an investigation log.

{chr(10).join(parts)}

Provide:
1. What this event means (1-2 sentences)
2. Why it may be significant in a security investigation
3. What to look for next

Be concise and direct. Use plain text, no markdown headers."""

    payload = {
        "model": settings.ANTHROPIC_MODEL,
        "max_tokens": 512,
        "messages": [{"role": "user", "content": prompt}],
    }

    base_url = settings.ANTHROPIC_BASE_URL.rstrip("/")
    async with httpx.AsyncClient(timeout=60) as client:
        try:
            resp = await client.post(
                f"{base_url}/v1/messages",
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
            )
        except httpx.RequestError as exc:
            raise HTTPException(502, f"Could not reach LLM endpoint: {exc}")

    if resp.status_code == 401:
        raise HTTPException(401, "Invalid API key.")
    if resp.status_code == 429:
        raise HTTPException(429, "Rate limit exceeded.")
    if resp.status_code != 200:
        raise HTTPException(502, f"LLM API error {resp.status_code}: {resp.text[:200]}")

    explanation = resp.json()["content"][0]["text"]
    return {"explanation": explanation}


# ── AI Investigation chat ─────────────────────────────────────────────────────

@router.post("/{investigation_id}/chat")
async def chat_investigation(
    investigation_id: uuid.UUID,
    payload: ChatRequest,
    db: AsyncSession = Depends(get_db),
):
    inv = await db.get(Investigation, investigation_id)
    if not inv:
        raise HTTPException(404, "Investigation not found")

    api_key = settings.ANTHROPIC_API_KEY
    if not api_key:
        raise HTTPException(422, "No Anthropic API key configured. Set ANTHROPIC_API_KEY in .env.")

    events_result = await db.execute(
        select(Event)
        .where(Event.investigation_id == investigation_id)
        .order_by(Event.timestamp.asc().nullslast())
        .limit(60)
    )
    events = events_result.scalars().all()

    event_lines = []
    for ev in events:
        parts = []
        if ev.timestamp:
            parts.append(ev.timestamp.strftime("%Y-%m-%d %H:%M:%S"))
        if ev.severity and ev.severity != "info":
            parts.append(f"[{ev.severity.upper()}]")
        if ev.actor:
            parts.append(f"actor={ev.actor}")
        if ev.action:
            parts.append(f"action={ev.action.replace('_', ' ')}")
        if ev.object:
            parts.append(f"object={ev.object}")
        if ev.raw and not ev.action:
            parts.append(ev.raw[:100])
        event_lines.append(" | ".join(parts))

    system_prompt = f"""You are an AI assistant helping investigate an incident titled "{inv.title}".
{f'Description: {inv.description}' if inv.description else ''}

Timeline of {len(events)} events (chronological):
{chr(10).join(f'  {i+1}. {line}' for i, line in enumerate(event_lines))}

Answer questions about this investigation based solely on the evidence above. Be concise and direct. \
Cite specific events by number when relevant. If asked about something not in the evidence, say so."""

    messages = [{"role": m.role, "content": m.content} for m in payload.history]
    messages.append({"role": "user", "content": payload.message})

    llm_payload = {
        "model": settings.ANTHROPIC_MODEL,
        "max_tokens": 1024,
        "system": system_prompt,
        "messages": messages,
    }

    base_url = settings.ANTHROPIC_BASE_URL.rstrip("/")
    async with httpx.AsyncClient(timeout=60) as client:
        try:
            resp = await client.post(
                f"{base_url}/v1/messages",
                json=llm_payload,
                headers={
                    "Content-Type": "application/json",
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                },
            )
        except httpx.RequestError as exc:
            raise HTTPException(502, f"Could not reach LLM endpoint: {exc}")

    if resp.status_code == 401:
        raise HTTPException(401, "Invalid API key.")
    if resp.status_code == 429:
        raise HTTPException(429, "Rate limit exceeded.")
    if resp.status_code != 200:
        raise HTTPException(502, f"LLM API error {resp.status_code}: {resp.text[:200]}")

    reply = resp.json()["content"][0]["text"]
    return {"reply": reply}

@router.post("/{investigation_id}/entities/resolve", response_model=dict)
async def trigger_resolve(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    return await resolve_entities(investigation_id, db)


@router.get("/{investigation_id}/graph", response_model=GraphOut)
async def get_graph(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    nodes_result = await db.execute(
        select(Entity).where(Entity.investigation_id == investigation_id)
    )
    edges_result = await db.execute(
        select(Relationship).where(Relationship.investigation_id == investigation_id)
    )
    return GraphOut(
        nodes=nodes_result.scalars().all(),
        edges=edges_result.scalars().all(),
    )

# ── Notes ───────────────────────────────────────────────────────────────────

@router.post("/{investigation_id}/notes", response_model=NoteOut, status_code=201)
async def create_note(investigation_id: uuid.UUID, payload: NoteCreate, db: AsyncSession = Depends(get_db)):
    note = Note(investigation_id=investigation_id, **payload.model_dump())
    db.add(note)
    await db.commit()
    await db.refresh(note)
    return note

@router.get("/{investigation_id}/notes", response_model=list[NoteOut])
async def list_notes(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Note).where(Note.investigation_id == investigation_id).order_by(Note.created_at.asc())
    )
    return result.scalars().all()

@router.patch("/{investigation_id}/notes/{note_id}", response_model=NoteOut)
async def update_note(investigation_id: uuid.UUID, note_id: uuid.UUID, payload: NoteCreate, db: AsyncSession = Depends(get_db)):
    note = await db.get(Note, note_id)
    if not note or note.investigation_id != investigation_id:
        raise HTTPException(404, "Note not found")
    note.content = payload.content
    await db.commit()
    await db.refresh(note)
    return note

@router.delete("/{investigation_id}/notes/{note_id}", status_code=204)
async def delete_note(investigation_id: uuid.UUID, note_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    note = await db.get(Note, note_id)
    if not note or note.investigation_id != investigation_id:
        raise HTTPException(404, "Note not found")
    await db.delete(note)
    await db.commit()

# ── Flags ───────────────────────────────────────────────────────────────────

@router.post("/{investigation_id}/flags", response_model=FlagOut, status_code=201)
async def flag_event(investigation_id: uuid.UUID, payload: FlagCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(FlaggedEvent).where(
            FlaggedEvent.investigation_id == investigation_id,
            FlaggedEvent.event_id == payload.event_id,
        )
    )
    existing = result.scalar_one_or_none()
    if existing:
        existing.label = payload.label
        await db.commit()
        await db.refresh(existing)
        return existing
    flag = FlaggedEvent(investigation_id=investigation_id, **payload.model_dump())
    db.add(flag)
    await db.commit()
    await db.refresh(flag)
    return flag

@router.get("/{investigation_id}/flags", response_model=list[FlagOut])
async def list_flags(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(FlaggedEvent).where(FlaggedEvent.investigation_id == investigation_id).order_by(FlaggedEvent.flagged_at.asc())
    )
    return result.scalars().all()

@router.delete("/{investigation_id}/flags/{flag_id}", status_code=204)
async def delete_flag(investigation_id: uuid.UUID, flag_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    flag = await db.get(FlaggedEvent, flag_id)
    if not flag or flag.investigation_id != investigation_id:
        raise HTTPException(404, "Flag not found")
    await db.delete(flag)
    await db.commit()

# ── Export ──────────────────────────────────────────────────────────────────

@router.get("/{investigation_id}/export/json")
async def export_json(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    data = await build_export(investigation_id, db)
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    return Response(
        content=payload,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="blackbox-{investigation_id}.json"'},
    )

@router.get("/{investigation_id}/export/report")
async def export_report(investigation_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    data = await build_export(investigation_id, db)
    report = render_text_report(data)
    return Response(
        content=report,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="blackbox-report-{investigation_id}.txt"'},
    )

# ── Global evidence library ──────────────────────────────────────────────────

global_router = APIRouter()

@global_router.get("/evidence", response_model=list[dict])
async def list_all_evidence(
    db: AsyncSession = Depends(get_db),
    x_user_email: Optional[str] = Header(default=None),
):
    q = (
        select(EvidenceFile, Investigation.title)
        .join(Investigation, EvidenceFile.investigation_id == Investigation.id)
        .order_by(EvidenceFile.uploaded_at.desc())
    )
    if x_user_email:
        q = q.where(Investigation.owner_email == x_user_email)
    result = await db.execute(q)
    rows = result.all()
    return [
        {
            "id": str(ev.id),
            "investigation_id": str(ev.investigation_id),
            "investigation_title": title,
            "original_name": ev.original_name,
            "file_type": ev.file_type,
            "file_size": ev.file_size,
            "sha256": ev.sha256,
            "status": ev.status,
            "uploaded_at": ev.uploaded_at.isoformat() if ev.uploaded_at else None,
        }
        for ev, title in rows
    ]

@global_router.get("/search")
async def global_search(
    q: str = "",
    db: AsyncSession = Depends(get_db),
    x_user_email: Optional[str] = Header(default=None),
):
    if len(q) < 2:
        return {"events": [], "evidence": [], "entities": [], "total": 0}

    pattern = f"%{q}%"

    ev_q = (
        select(Event, Investigation.title)
        .join(Investigation, Event.investigation_id == Investigation.id)
        .where(or_(
            Event.raw.ilike(pattern),
            Event.action.ilike(pattern),
            Event.actor.ilike(pattern),
            Event.object.ilike(pattern),
        ))
        .limit(10)
    )
    if x_user_email:
        ev_q = ev_q.where(Investigation.owner_email == x_user_email)
    ev_rows = (await db.execute(ev_q)).all()
    events_out = [
        {
            "id": str(ev.id),
            "investigation_id": str(ev.investigation_id),
            "investigation_title": title,
            "action": ev.action,
            "actor": ev.actor,
            "raw": (ev.raw or "")[:80],
            "timestamp": ev.timestamp.isoformat() if ev.timestamp else None,
            "severity": ev.severity,
        }
        for ev, title in ev_rows
    ]

    file_q = (
        select(EvidenceFile, Investigation.title)
        .join(Investigation, EvidenceFile.investigation_id == Investigation.id)
        .where(EvidenceFile.original_name.ilike(pattern))
        .limit(5)
    )
    if x_user_email:
        file_q = file_q.where(Investigation.owner_email == x_user_email)
    file_rows = (await db.execute(file_q)).all()
    evidence_out = [
        {
            "id": str(ef.id),
            "investigation_id": str(ef.investigation_id),
            "investigation_title": title,
            "original_name": ef.original_name,
            "status": ef.status,
        }
        for ef, title in file_rows
    ]

    ent_q = (
        select(Entity, Investigation.title)
        .join(Investigation, Entity.investigation_id == Investigation.id)
        .where(or_(
            Entity.name.ilike(pattern),
            Entity.canonical_name.ilike(pattern),
        ))
        .limit(5)
    )
    if x_user_email:
        ent_q = ent_q.where(Investigation.owner_email == x_user_email)
    ent_rows = (await db.execute(ent_q)).all()
    entities_out = [
        {
            "id": str(ent.id),
            "investigation_id": str(ent.investigation_id),
            "investigation_title": title,
            "name": ent.name,
            "entity_type": ent.entity_type,
        }
        for ent, title in ent_rows
    ]

    total = len(events_out) + len(evidence_out) + len(entities_out)
    return {"events": events_out, "evidence": evidence_out, "entities": entities_out, "total": total}


@global_router.get("/workspaces", response_model=list[dict])
async def list_all_workspaces(
    db: AsyncSession = Depends(get_db),
    x_user_email: Optional[str] = Header(default=None),
):
    q = select(Investigation).order_by(Investigation.created_at.desc())
    if x_user_email:
        q = q.where(Investigation.owner_email == x_user_email)
    result = await db.execute(q)
    investigations = result.scalars().all()

    out = []
    for inv in investigations:
        notes_result = await db.execute(
            select(Note).where(Note.investigation_id == inv.id).order_by(Note.created_at.asc())
        )
        notes = notes_result.scalars().all()

        flags_result = await db.execute(
            select(FlaggedEvent).where(FlaggedEvent.investigation_id == inv.id)
        )
        flags = flags_result.scalars().all()

        evidence_result = await db.execute(
            select(EvidenceFile).where(EvidenceFile.investigation_id == inv.id)
        )
        evidence = evidence_result.scalars().all()

        out.append({
            "id": str(inv.id),
            "title": inv.title,
            "description": inv.description,
            "status": inv.status,
            "created_at": inv.created_at.isoformat() if inv.created_at else None,
            "updated_at": inv.updated_at.isoformat() if inv.updated_at else None,
            "note_count": len(notes),
            "flag_count": len(flags),
            "evidence_count": len(evidence),
            "notes": [
                {
                    "id": str(n.id),
                    "content": n.content,
                    "author": n.author,
                    "created_at": n.created_at.isoformat() if n.created_at else None,
                }
                for n in notes
            ],
        })
    return out
