"""Telegram sends off by default; Job Buddy chat queue (chat-pending / chat-decide)."""
import json

import httpx
import respx

from jobbuddy import pipeline
from jobbuddy.chat_queue import decide, decisions, pending
from jobbuddy.config import Settings
from jobbuddy.db import repository as repo
from jobbuddy.db.models import Application, ApplicationEvent, Job, JobScore
from jobbuddy.db.transport import SqlAlchemyTransport
from jobbuddy.fetchers.base import JobPosting
from jobbuddy.notifiers.base import NullNotifier, build_notifier
from jobbuddy.notifiers.telegram import TelegramNotifier

TOKEN = "123456:TEST_TOKEN_NOT_REAL_abcdefghijklmnop"


class _RT:
    def __init__(self, notifier, tmp_path, settings=None):
        from jobbuddy.config import AppConfig
        self.cfg = AppConfig()
        self.notifier = notifier
        self.workdir = tmp_path
        if settings is not None:
            self.settings = settings


def _app(session, ext, score, status="tailored"):
    job, _ = repo.upsert_job(session, JobPosting(source="greenhouse", external_job_id=ext, title=f"PM {ext}",
                                                 company_name="Acme Health", url=f"https://example.com/jobs/{ext}"))
    session.add(JobScore(job_id=job.id, filter_passed=True, llm_score=score, llm_reasons={"reasons": ["fits"]}))
    app = Application(job_id=job.id, status=status, ats="greenhouse", cover_letter_text="Dear team")
    session.add(app)
    session.flush()
    repo.store_document(session, kind="cover_letter", filename="Cover_Letter.pdf", content=b"%PDF-1.4",
                        application_id=app.id)
    return app


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("TELEGRAM_SENDS", raising=False)
    s = Settings(_env_file=None, telegram_bot_token=TOKEN, telegram_chat_id="777", notifier="telegram")
    assert s.telegram_sends is False
    assert isinstance(build_notifier(s), NullNotifier)
    s_on = s.model_copy(update={"telegram_sends": True})
    assert isinstance(build_notifier(s_on), TelegramNotifier)


def test_send_stage_queues_when_telegram_off(session, tmp_path):
    a = _app(session, "1", 80)
    calls = []
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="api.telegram.org").mock(side_effect=lambda r: calls.append(r) or httpx.Response(200, json={"ok": True}))
        rt = _RT(TelegramNotifier(TOKEN, "777"), tmp_path, Settings(_env_file=None))
        stats = pipeline.stage_send_to_user(session, rt)
    assert calls == []
    assert stats["telegram_sends"] == "disabled" and stats["queued_for_chat"] == 1
    assert a.status == "tailored" and a.notified_at is None


def test_send_stage_sends_when_flag_on(session, tmp_path):
    a = _app(session, "2", 80)
    with respx.mock() as mock:
        mock.route(host="api.telegram.org").mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}))
        rt = _RT(TelegramNotifier(TOKEN, "777"), tmp_path, Settings(_env_file=None, telegram_sends=True))
        stats = pipeline.stage_send_to_user(session, rt)
    assert stats["sent_ids"] == [a.id] and a.status == "sent_to_user"


def test_chat_pending_and_decide(session, db_url):
    hi = _app(session, "10", 80)
    lo = _app(session, "11", 50)
    old = _app(session, "12", 90, status="sent_to_user")
    lead = Job(source="wellfound", external_job_id="wf1", title="AI Architect", status="manual_apply",
               url="https://example.com/lead", lead_meta={})
    session.add(lead)
    session.commit()
    t = SqlAlchemyTransport(db_url)

    dry = pending(t, 65, dry_run=True)
    assert [a["app_id"] for a in dry["apps"]] == [hi.id] and dry["marked_shown"] is None
    assert [l["job_id"] for l in dry["manual_apply_leads"]] == [lead.id]
    session.expire_all()
    assert session.get(Application, hi.id).status == "tailored"

    out = pending(t, 65)
    assert out["marked_shown"] == {"apps": [hi.id], "leads": [lead.id]}
    session.expire_all()
    assert session.get(Application, hi.id).status == "sent_to_user"
    assert session.get(Application, lo.id).status == "tailored"
    ev = session.query(ApplicationEvent).filter_by(application_id=hi.id, to_status="sent_to_user").one()
    assert ev.actor == "chat"
    assert pending(t, 65)["count"] == 0  # shown once

    d = decide(t, approve=[hi.id], reject=[old.id])
    assert d["errors"] == []
    session.expire_all()
    assert session.get(Application, hi.id).status == "sent_to_user"
    assert session.get(Application, old.id).status == "skipped"
    rec = [(int(r["application_id"]), json.loads(r["payload"])["decision"] if isinstance(r["payload"], str) else r["payload"]["decision"])
           for r in decisions(t)]
    assert sorted(rec) == sorted([(hi.id, "approve"), (old.id, "reject")])
    assert decide(t, approve=[old.id], reject=[])["errors"][0]["app_id"] == old.id
