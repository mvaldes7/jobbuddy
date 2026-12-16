"""Job Buddy chat delivery queue (Dec 16 2026).

Recommendations no longer go to Telegram (TELEGRAM_SENDS defaults to false). CI leaves ready applications in
'tailored'. The daily routine shows them to Mike in the Job Buddy chat and records his replies here.

  chat-pending                 list ready apps (and manual-apply leads) not yet shown; mark them shown
  chat-pending --dry-run       list only, write nothing
  chat-decide --approve 28 --reject 29

Shown  = tailored -> sent_to_user, the same transition the Telegram send made, with notified_at set and an
         application_events row (actor 'chat'). The dashboard's "Sent matches" keeps working.
Approve = application_events row event_type 'chat_decision', payload {"decision": "approve"}; status unchanged
         (sent_to_user), exactly like today's flow where Mike applies himself. Nothing is submitted.
Reject  = applications.status -> 'skipped' (allowed from tailored and sent_to_user) plus a 'chat_decision' event.
         This is what the old Telegram Skip tap did once reconciled.
Uses the raw-SQL transport (neon_http on the box). No schema change.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from jobbuddy.db.transport import SqlTransport, as_json, cast

DECISION_EVENT = "chat_decision"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _score_sql() -> str:
    return ("(SELECT s.llm_score FROM job_scores s WHERE s.job_id = j.id AND s.llm_score IS NOT NULL "
            "ORDER BY s.id DESC LIMIT 1)")


def _reasons_sql() -> str:
    return ("(SELECT s.llm_reasons FROM job_scores s WHERE s.job_id = j.id AND s.llm_score IS NOT NULL "
            "ORDER BY s.id DESC LIMIT 1)")


def _why(reasons: Any) -> str:
    reasons = as_json(reasons) or {}
    if isinstance(reasons, dict):
        for key in ("reasons", "strengths"):
            items = reasons.get(key) or []
            if isinstance(items, list) and items:
                return str(items[0]).strip()[:300]
    return ""


def _date(v: Any) -> str | None:
    return str(v)[:10] if v else None


def _has_cover_letter(t: SqlTransport, app_id: int, text: Any) -> bool:
    if text:
        return True
    row = t.query("SELECT id FROM candidate_documents WHERE kind = 'cover_letter' AND application_id = $1 LIMIT 1",
                  [app_id]).first()
    return row is not None


def pending(t: SqlTransport, threshold: int, *, dry_run: bool = False, max_leads: int = 15) -> dict[str, Any]:
    """Ready apps not yet shown to Mike. Marks them shown (tailored -> sent_to_user) unless dry_run."""
    rows = t.query(
        "SELECT a.id, a.status, a.cover_letter_text, j.company_name, j.title, j.location, j.posted_at, "
        "COALESCE(j.url, j.apply_url) AS link, " + _score_sql() + " AS score, " + _reasons_sql() + " AS reasons "
        "FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.status = 'tailored' ORDER BY a.id").dicts()
    apps: list[dict[str, Any]] = []
    waiting: list[dict[str, Any]] = []
    for r in rows:
        score = int(r["score"]) if r["score"] not in (None, "") else None
        if score is None or score < threshold:
            continue  # below threshold: CI never sent these either
        if not _has_cover_letter(t, int(r["id"]), r["cover_letter_text"]):
            waiting.append({"app_id": int(r["id"]), "reason": "no cover letter yet"})
            continue
        apps.append({"app_id": int(r["id"]), "company": r["company_name"], "role": r["title"], "score": score,
                     "link": r["link"], "posted": _date(r["posted_at"]), "location": r["location"],
                     "why": _why(r["reasons"])})
    apps.sort(key=lambda a: (-a["score"], a["app_id"]))

    leads: list[dict[str, Any]] = []
    for r in t.query("SELECT id, company_name, title, location, posted_at, url, lead_meta FROM jobs "
                     "WHERE status = 'manual_apply' ORDER BY id").dicts():
        meta = as_json(r["lead_meta"]) or {}
        if isinstance(meta, dict) and meta.get("digest_sent"):
            continue
        leads.append({"job_id": int(r["id"]), "company": r["company_name"], "role": r["title"],
                      "link": r["url"], "posted": _date(r["posted_at"]), "location": r["location"],
                      "meta": meta if isinstance(meta, dict) else {}})
    leads = leads[:max_leads]

    marked = {"apps": [], "leads": []}
    if not dry_run:
        now = _now()
        for a in apps:
            res = t.transaction([
                ("UPDATE applications SET status = 'sent_to_user', notified_at = CURRENT_TIMESTAMP, "
                 "updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND status = 'tailored'", [a["app_id"]]),
                ("INSERT INTO application_events (application_id, from_status, to_status, event_type, actor, note, "
                 "payload, created_at) SELECT $1, 'tailored', 'sent_to_user', 'transition', 'chat', $2, $3, "
                 "CURRENT_TIMESTAMP WHERE EXISTS (SELECT 1 FROM applications WHERE id = $1 AND status = 'sent_to_user') "
                 "AND NOT EXISTS (SELECT 1 FROM application_events e WHERE e.application_id = $1 "
                 "AND e.to_status = 'sent_to_user')".replace("$3", cast(t, "$3", "JSONB")),
                 [a["app_id"], "listing shown to Mike in the Job Buddy chat (Telegram sends off)",
                  json.dumps({"score": a["score"], "from": "tailored", "channel": "chat"})]),
            ])
            if res[0].row_count:
                marked["apps"].append(a["app_id"])
        for ld in leads:
            meta = {**ld["meta"], "digest_sent": True, "digest_sent_at": now, "digest_channel": "chat"}
            res = t.query("UPDATE jobs SET lead_meta = " + cast(t, "$2", "JSONB") + " WHERE id = $1 AND status = 'manual_apply'",
                          [ld["job_id"], json.dumps(meta)])
            marked["leads"].append(ld["job_id"])
    for ld in leads:
        ld.pop("meta", None)
    return {"dry_run": dry_run, "threshold": threshold, "count": len(apps) + len(leads),
            "apps": apps, "manual_apply_leads": leads, "not_ready": waiting,
            "marked_shown": marked if not dry_run else None}


def decide(t: SqlTransport, approve: list[int], reject: list[int]) -> dict[str, Any]:
    out: dict[str, Any] = {"approved": [], "rejected": [], "errors": []}
    overlap = set(approve) & set(reject)
    for app_id in approve:
        if app_id in overlap:
            out["errors"].append({"app_id": app_id, "error": "listed as both approve and reject"})
            continue
        row = t.query("SELECT status FROM applications WHERE id = $1", [app_id]).first()
        if row is None:
            out["errors"].append({"app_id": app_id, "error": "no such application"})
            continue
        status = row["status"]
        if status not in ("tailored", "sent_to_user"):
            out["errors"].append({"app_id": app_id, "error": f"status is {status}; not awaiting a decision"})
            continue
        stmts: list[tuple[str, list[Any]]] = []
        if status == "tailored":  # decided before it was listed: same shown transition
            stmts += [
                ("UPDATE applications SET status = 'sent_to_user', notified_at = COALESCE(notified_at, CURRENT_TIMESTAMP), "
                 "updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND status = 'tailored'", [app_id]),
                ("INSERT INTO application_events (application_id, from_status, to_status, event_type, actor, note, "
                 "created_at) VALUES ($1, 'tailored', 'sent_to_user', 'transition', 'chat', $2, CURRENT_TIMESTAMP)",
                 [app_id, "shown to Mike in the Job Buddy chat"]),
            ]
        stmts.append(
            ("INSERT INTO application_events (application_id, from_status, to_status, event_type, actor, note, payload, "
             "created_at) VALUES ($1, 'sent_to_user', 'sent_to_user', $2, 'mike', $3, " + cast(t, "$4", "JSONB")
             + ", CURRENT_TIMESTAMP)",
             [app_id, DECISION_EVENT, "approved by Mike in the Job Buddy chat; he applies himself",
              json.dumps({"decision": "approve", "via": "chat"})]))
        t.transaction(stmts)
        out["approved"].append({"app_id": app_id, "status": "sent_to_user"})
    for app_id in reject:
        if app_id in overlap:
            continue
        row = t.query("SELECT status FROM applications WHERE id = $1", [app_id]).first()
        if row is None:
            out["errors"].append({"app_id": app_id, "error": "no such application"})
            continue
        status = row["status"]
        if status not in ("tailored", "sent_to_user"):
            out["errors"].append({"app_id": app_id, "error": f"status is {status}; not awaiting a decision"})
            continue
        t.transaction([
            ("UPDATE applications SET status = 'skipped', updated_at = CURRENT_TIMESTAMP "
             "WHERE id = $1 AND status = $2", [app_id, status]),
            ("INSERT INTO application_events (application_id, from_status, to_status, event_type, actor, note, "
             "created_at) VALUES ($1, $2, 'skipped', 'transition', 'mike', $3, CURRENT_TIMESTAMP)",
             [app_id, status, "rejected by Mike in the Job Buddy chat"]),
            ("INSERT INTO application_events (application_id, from_status, to_status, event_type, actor, note, payload, "
             "created_at) VALUES ($1, $2, 'skipped', $3, 'mike', $4, " + cast(t, "$5", "JSONB")
             + ", CURRENT_TIMESTAMP)",
             [app_id, status, DECISION_EVENT, "rejected by Mike in the Job Buddy chat",
              json.dumps({"decision": "reject", "via": "chat"})]),
        ])
        out["rejected"].append({"app_id": app_id, "status": "skipped"})
    return out


def decisions(t: SqlTransport) -> list[dict[str, Any]]:
    """Recorded chat decisions, newest last (read-only)."""
    return t.query("SELECT application_id, payload, created_at FROM application_events WHERE event_type = $1 "
                   "ORDER BY id", [DECISION_EVENT]).dicts()
