#!/usr/bin/env python3
"""Read-only evidence for the 35 tasks submitted on 2026-12-07.

Run inside the installed app container. No install, task submission, recovery,
OCR/LLM, authentication, API POSTs, or writes to business storage.
"""
import hashlib
import json
import re
import signal
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

VERSION = "pending-sources-evidence-20261207-1"
TASKS = (('kirov', '0872565c-5c23-4043-b25e-f5de82ecf1b2'), ('axion', 'c8e702f2-44f7-4494-96ac-a606941c4ff2'), ('zakazrf', 'a634baa1-131f-493f-a583-6d7ddac69517'), ('tmk', 'ecb66008-cfff-4403-9da5-174b6ea9a99f'), ('alrosa', 'b2aa64d3-0378-4c40-adb2-7582fc053795'), ('etp_mir', '933edd11-ed76-4c1d-ab88-3a14475eebb2'), ('spetstender', '31c72f9e-e886-451b-9dd4-59067b5d8601'), ('torgi82', '286d0d82-92d0-416e-b329-e4c6ea241f94'), ('alfalot', '033ebf08-7bec-4df2-aaff-27e51d34802a'), ('vladzakupki', '96e55ca3-588e-4023-a1de-965b1b93069c'), ('region', '41d8dd1d-b11b-43a6-9efc-98cd9e0d5e45'), ('zakupki21', '4727801c-97a2-4831-accb-373dc00470fe'), ('eltorg', '38ef790a-3312-4a29-a5a5-48c20783480c'), ('comita', 'f53e7673-83f1-45d7-9cd3-21563272fc27'), ('rusal', '2dfd714d-655c-4c9a-ac81-b0b9e978002b'), ('pik', '67eb6f7d-8d04-4921-8946-91ef9661227d'), ('akvilon', '02be8c80-e00b-4b1d-b675-9bcf3829d879'), ('level', 'ab85d135-cce3-4646-abf3-a300139f2ac2'), ('rad', 'f5f0a7b6-1e7e-465e-ae0a-79186e1cf5b3'), ('estp', 'd0e4ab11-2669-4862-9a65-3b0c95538d61'), ('lukoil', '7cdc169e-baf5-477b-8668-e7d507490557'), ('nornickel', 'cfb034b4-4f0f-4e27-81da-98e9b19735d2'), ('brusnika', '64ade3a8-33a6-450d-b22a-04cd73812731'), ('b2b_center', '3dcfec85-cd83-4b40-840c-1f995df4c3f9'), ('tender_pro', '3013529a-2278-4dab-bafb-c0626ebce80b'), ('sberbank_ast', 'f8b652b4-92fb-48af-b090-89de5b08be80'), ('rts_tender', 'a6a265ee-0b71-4cc1-ad7a-318ce8f0279b'), ('tatneft', '955f0158-6c74-4a20-966d-f752c4f070ca'), ('surgutneftegas', 'a65f7310-674b-4865-94c3-1fadff5eed0e'), ('gazprom_neft', '36abde8e-71e4-4277-80b9-4757798e3ffb'), ('sminex', '757fe4c9-932a-40e7-a5ae-01398e948498'), ('supplier_portal', '96ca05ba-4fb2-4435-ace8-32d5f9acac89'), ('eat', '9e1993ae-1216-4922-856f-6d2124259e84'), ('torgi223', '310ab451-ab79-4dea-a048-3ec4a4f3c422'), ('etpzakaz', '92ed800d-3dea-4a95-bb2d-7b9dbf950bad'))
TARGETS = (
    ("rad", "gpmslt19718u80000q43ak5unicoknhs"),
    ("rad", "gpmslt19718u80000q4do4snapgvpuvs"),
    ("rad", "gpmslt19718ug0000q3tr2ef66flpjeo"),
    ("bidzaar", "01a24139-cf25-79cb-a009-8ea4953b228c"),
)
CARD = "https://utp.sberbank-ast.ru/Transneft/NBT/PurchaseView/5/0/0/4296387"
NUMBER = "SBR043-2611190008.100256888"


def show(check, **values):
    print(json.dumps(dict(check=check, **values), ensure_ascii=False, default=str), flush=True)


def text(value, limit=1800):
    from app.workers.failure_details import safe_error
    return safe_error(str(value or ""))[:limit]


def enum_value(value):
    return getattr(value, "value", value)


def task_results():
    from app.workers.celery_app import celery_app
    backend = celery_app.backend
    # Reading Redis task metadata does not consume task messages. Do not use
    # RPC/event backends, wait(), get(), forget(), revoke(), or queue inspection.
    if not type(backend).__module__.startswith("celery.backends.redis"):
        raise RuntimeError("redis_result_backend_required")
    counts = Counter()
    for source, task_id in TASKS:
        try:
            meta = backend.get_task_meta(task_id)
            state = str(meta.get("status", "PENDING"))
            result = meta.get("result")
            row = dict(source=source, task_id=task_id, task_state=state,
                       completed_at=meta.get("date_done"))
            counts[state] += 1
            if isinstance(result, dict):
                keys = ("status", "pipeline_status", "found_count", "candidate_count",
                        "queued_count", "items_saved", "backlog_pending", "requests")
                row["collection_result"] = {
                    k: text(result[k], 250) if isinstance(result[k], str) else result[k]
                    for k in keys if k in result and isinstance(result[k], (str, int, float, bool, type(None)))
                }
                if isinstance(result.get("errors"), list):
                    row["error_count"] = len(result["errors"])
                if isinstance(result.get("result"), dict):
                    row["marketplace_results"] = {
                        s: {k: v[k] for k in ("status", "discovered", "candidates", "queued")
                            if k in v and isinstance(v[k], (str, int, bool, type(None)))}
                        for s, v in list(result["result"].items())[:10] if isinstance(v, dict)
                    }
            elif result is not None:
                row["result_type"] = type(result).__name__
            if state == "PENDING":
                row["meaning"] = "unknown_or_expired_result_not_proof_of_queued_or_failed"
            show("exact_search_task", **row)
        except TimeoutError:
            raise
        except Exception as error:
            counts["READ_ERROR"] += 1
            show("exact_search_task", source=source, task_id=task_id,
                 task_state="READ_ERROR", error_type=type(error).__name__)
    show("exact_search_task_summary", expected=len(TASKS), counts=dict(counts),
         note="SUCCESS means task returned; inspect collection_result. It does not certify dashboard eligibility.")
    return counts.get("READ_ERROR", 0) == 0


def saved_tenders():
    from sqlalchemy import select, text as sql_text, func
    from app.db.session import SyncSessionLocal
    from app.models.database import Tender, Document
    from app.reports.manual_analysis import rows
    from app.reports.review_dismissals import is_dismissed
    from app.ocr.quality import review_reason

    manual = rows()  # Read-only SQLite URI in the installed implementation.
    show("manual_selection_inventory", stored_records=len(manual),
         sources=dict(Counter(r.get("source") for r in manual)),
         scope="stored_manual_selections_not_all_collected_tenders")
    with SyncSessionLocal() as db:
        db.execute(sql_text("SET TRANSACTION READ ONLY"))
        db.execute(sql_text("SET LOCAL statement_timeout = '15000'"))
        for source, external_id in TARGETS:
            tender = db.execute(select(Tender).where(
                Tender.source == source, Tender.external_id == external_id
            )).scalar_one_or_none()
            if tender is None:
                show("saved_tender", source=source, external_id=external_id, state="not_in_database")
                continue
            raw = tender.raw_payload if isinstance(tender.raw_payload, dict) else {}
            failure = raw.get("analysis_failure") or {}
            quality = raw.get("document_quality") or {}
            failure = failure if isinstance(failure, dict) else {}
            quality = quality if isinstance(quality, dict) else {}
            quality_rows = quality.get("documents") or []
            by_id = {str(d.get("document_id")): d for d in quality_rows if isinstance(d, dict)}
            documents = db.execute(select(
                Document.id, Document.filename, Document.ocr_status,
                func.length(Document.extracted_text), Document.pages_count
            ).where(Document.tender_id == tender.id).order_by(Document.filename)).all()
            selected = next((r for r in manual if r.get("source") == source
                             and str(r.get("external_id")) == external_id), None)
            show("saved_tender", source=source, external_id=external_id,
                 title=text(tender.title, 600), processing=enum_value(tender.processing_status),
                 analysis_done=bool(tender.analysis_done), decision=enum_value(tender.status),
                 active=tender.is_active, deadline_as_stored=tender.submission_deadline,
                 updated_at_as_stored=tender.updated_at,
                 manually_dismissed=is_dismissed(source, external_id),
                 manual_state=selected.get("state") if selected else None,
                 manual_stage=selected.get("stage") if selected else None,
                 manual_error=text(selected.get("error")) if selected else None,
                 failure_code=text(failure.get("code"), 200),
                 failure_message=text(failure.get("message")),
                 retryable=failure.get("retryable") if type(failure.get("retryable")) is bool else None,
                 document_quality=quality.get("state"),
                 document_review_reason=text(review_reason(tender, db, ""), 6000),
                 documents_total=len(documents), documents_truncated=len(documents) > 30,
                 documents=[dict(name=text(name, 400), status=enum_value(status),
                                 characters=length or 0, pages=pages,
                                 saved_error=text(by_id.get(str(uid), {}).get("error")),
                                 saved_reasons=text(by_id.get(str(uid), {}).get("reasons")))
                            for uid, name, status, length, pages in documents[:30]])
    return True


def public_code(value, limit):
    # Source code is public. Mask literal credential values if any are embedded.
    value = re.sub(
        r"(?i)([\"']?(?:access_token|refresh_token|password|authorization|cookie|client_secret)[\"']?\s*[:=]\s*)([\"'])(.*?)\2",
        lambda m: m[1] + m[2] + "[redacted]" + m[2], value,
    )
    return dict(code=value[:limit], characters=len(value), truncated=len(value) > limit)


def sber_loader():
    from bs4 import BeautifulSoup
    from app.sources.sber_purchase import Reader, allowed, check_html
    reader = Reader(CARD, NUMBER)
    try:
        html = reader.get(CARD)["body"]
        check_html(html)
        soup = BeautifulSoup(html, "html.parser")
        linked = {urlsplit(urljoin(CARD, t["src"])).path: urljoin(CARD, t["src"])
                  for t in soup.select("script[src]")}
        paths = ("/CoreApl/core.js", "/js/apl/aplFormScript.js")
        if not all(p in linked and allowed(linked[p]) for p in paths):
            raise RuntimeError("observed_public_scripts_missing")
        reader.asset_urls.update(linked[p] for p in paths)
        core = reader.get(linked[paths[0]], limit=8_000_000)["body"].decode("utf-8-sig")
        form = reader.get(linked[paths[1]], limit=500_000)["body"].decode("utf-8-sig")
        tag = soup.find("a-form", attrs={"ref": "form"})
        show("sber_form_binding", tag=str(tag)[:5000].split(">", 1)[0] + ">" if tag else None)
        show("sber_form_loader_source", **public_code(form, 30000))
        binding = re.search(r'name:"AForm2023"\},\{props:\{\.\.\.([A-Za-z_$][\w$]*)', core)
        if not binding:
            raise RuntimeError("modern_form_binding_changed")
        declaration = re.search(r"\b" + re.escape(binding[1]) + r"=\{", core)
        if not declaration:
            raise RuntimeError("modern_form_props_missing")
        show("sber_modern_form_properties", offset=declaration.start(),
             **public_code(core[declaration.start():declaration.start()+7500], 7500))
        # Anchor on the actual form component, rather than chart-library getData.
        offset = max(0, binding.start() - 500)
        show("sber_modern_form_component", offset=offset,
             **public_code(core[offset:offset+50000], 50000))
        scripts = [s.get_text() for s in soup.select("script:not([src])")
                   if "xmlRootName" in s.get_text() and "documentSchema" in s.get_text()]
        if len(scripts) != 1:
            raise RuntimeError("purchase_inline_script_count_changed")
        inline = scripts[0]
        # Structural schema can occupy tens of kB; retain the lifecycle tail
        # where the public page sets options and triggers loading.
        tail = inline[-24000:]
        show("sber_purchase_inline_tail", total_characters=len(inline),
             starts_at=max(0, len(inline)-24000), **public_code(tail, 24000))
        show("sber_loader_complete", status="public_source_captured",
             source_sha256=hashlib.sha256(core.encode()).hexdigest(),
             javascript_executed=False, api_posts=0, purchase_data_verified=False)
        return True
    finally:
        reader.close()
        show("sber_loader_requests", requests=reader.requests,
             anonymous_session_closed=reader._client is None, api_posts=0)


def timeout_handler(*_):
    raise TimeoutError("section_time_limit")


def main():
    show("evidence_begin", version=VERSION,
         checked_at=datetime.now(timezone.utc).isoformat(), read_only=True)
    old = signal.signal(signal.SIGALRM, timeout_handler)
    completed, failed = [], []
    try:
        for name, callback, seconds in (
            ("exact_task_results", task_results, 60),
            ("saved_tenders", saved_tenders, 60),
            ("sber_loader", sber_loader, 190),
        ):
            signal.alarm(seconds)
            try:
                if callback():
                    completed.append(name)
                else:
                    failed.append(name)
            except Exception as error:
                failed.append(name)
                show("section_error", section=name, error_type=type(error).__name__,
                     reason=text(error, 500))
            finally:
                signal.alarm(0)
    finally:
        signal.signal(signal.SIGALRM, old)
    show("evidence_finished", status="partial" if failed else "completed",
         completed_sections=completed, incomplete_sections=failed,
         database_updated=False, analysis_started=False, tasks_submitted=0)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
