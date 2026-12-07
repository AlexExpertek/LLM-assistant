"""Read-only RAD rendering diagnosis for installed v44. No OCR, LLM or jobs."""
import hashlib
import json
import re
import shutil
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace
from collections import Counter

VERSION = 'rad-render-diagnostic-20261207-1'


def show(row):
    print(json.dumps(row, ensure_ascii=False, default=str), flush=True)


def examine(path, info, label, w):
    with w.rendered_pdf(path) as pdf:
        pages, repairs = w.corrected_render(info['native_text'], w.pdf_texts(pdf, 100),
            info.get('note_markers', ()), info.get('double_note_markers', ()))
        joined = '\n'.join(pages)
        wanted, got = w.tokens(info['native_text']), w.tokens(joined)
        missing = wanted-got
        coverage, numeric = w.native_coverage(info['native_text'], joined)
        candidates = {}
        for key in list(missing)[:40]:
            similar = [token for token in got if token != key and key in token and len(token) <= 80]
            if similar: candidates[key] = similar[:8]
        import fitz
        with fitz.open(pdf) as doc:
            layout = [{'page':i, 'images':len(page.get_image_info()),
                'drawings':len(page.get_drawings()), 'annotations':page.first_annot is not None,
                'widgets':page.first_widget is not None} for i,page in enumerate(doc,1)]
        result = {'phase':label,'pages':len(pages),'coverage':round(coverage,6),
            'numeric_loss':numeric,'all_native_tokens_present':not missing,
            'missing_tokens':dict(list(missing.items())[:40]),'missing_truncated':len(missing)>40,
            'joined_token_candidates':candidates,'text_only_pages':sorted(w.text_only_pdf_pages(pdf,100)),
            'ruled_pages':sorted(w.ruled_native_pdf_pages(pdf,100)),
            'repairs':repairs[:30],'repairs_truncated':len(repairs)>30,'layout':layout}
        return result


def main():
    from sqlalchemy import select, text
    from app.db.session import SyncSessionLocal
    from app.models.database import Tender, Document
    from app.core.config import settings
    from app.sources.rad_word_check import verified_path, SOURCE, NUMBER
    from app.ocr import word_visual as w
    from app.ocr.equation3 import readable_equations
    from app.workers.failure_details import safe_error
    if w.VERSION != 'word-visual-pages-20261207-44':
        raise SystemExit('DIAGNOSTIC_REQUIRES_INSTALLED_V44')
    program=shutil.which('libreoffice') or shutil.which('soffice')
    version=subprocess.run([program,'--version'],capture_output=True,text=True,timeout=15,check=True)
    environment={'check':VERSION,'reader':w.VERSION,'office':version.stdout.strip()[:200],
        'read_only':True,'ocr_started':False,'analysis_started':False}
    font=shutil.which('fc-match')
    if font:
        environment['fonts']={name:subprocess.run([font,name],capture_output=True,text=True,
            timeout=10,check=True).stdout.strip()[:200] for name in ('Times New Roman','Arial','Calibri')}
    show(environment)
    with SyncSessionLocal() as db:
        db.execute(text('SET TRANSACTION READ ONLY'))
        db.execute(text("SET LOCAL statement_timeout = '10000'"))
        tender=db.execute(select(Tender).where(Tender.source==SOURCE,Tender.external_id==NUMBER)).scalar_one_or_none()
        if tender is None: raise SystemExit('SAVED_RAD_TENDER_MISSING')
        tender_id=str(tender.id)
        documents=db.execute(select(Document).where(Document.tender_id==tender.id)).scalars().all()
        selected=[d for d in documents if d.filename in ('1_ЗК-МСП.docx','6_Приложение №2 - проект Договора.docx')]
        if len(selected)!=2: raise SystemExit('EXPECTED_TWO_SAVED_WORD_FILES')
        snapshots=[SimpleNamespace(filename=d.filename,storage_uri=d.storage_uri,file_hash=d.file_hash) for d in selected]
    failures=0
    for document in snapshots:
        show({'name':document.filename,'phase':'starting'})
        try:
            path=verified_path(document,settings.storage_path,tender_id)
            before=hashlib.sha256(path.read_bytes()).hexdigest()
            with readable_equations(path) as (prepared,equations):
                info=w.package_info(prepared)
                show({'name':document.filename,'source_sha256':before,'phase':'source',
                    **{k:v for k,v in info.items() if k!='native_text'},
                    'equations_decoded':len(equations['equations']) if equations else 0})
                show({'name':document.filename,**examine(prepared,info,'original_layout',w)})
                with w.reflowed_tables(prepared) as (reflow,evidence):
                    if reflow is not None:
                        show({'name':document.filename,**examine(reflow,info,'temporary_table_reflow',w),
                            'reflow_evidence':evidence})
            verified_path(document,settings.storage_path,tender_id)
            if hashlib.sha256(path.read_bytes()).hexdigest()!=before: raise ValueError('original_changed')
        except Exception as exc:
            failures+=1
            show({'name':document.filename,'phase':'diagnostic_error','error_type':type(exc).__name__,
                  'reason':safe_error(exc)})
    show({'check':'rad_render_diagnostic_complete','checked':len(snapshots),'failures':failures,
          'database_updated':False,'analysis_started':False,'dismissal_changed':False})
    if failures:raise SystemExit(1)


if __name__=='__main__':
    def stop(*_):raise SystemExit('RAD_RENDER_DIAGNOSTIC_TIME_LIMIT')
    signal.signal(signal.SIGALRM,stop);signal.alarm(480)
    try:main()
    finally:signal.alarm(0)
