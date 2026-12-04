#!/usr/bin/env python3
"""Read-only diagnostic for the three blocked RAD DOCX documents.

Run inside the existing app container: docker compose exec -T app python - < this_file
No extraction, conversion, OCR, tasks, document changes or database writes.
"""
import hashlib, json, re, zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


def inspect_word(path):
    from app.ocr.document_formats import validate_document_bytes
    from app.ocr.word_visual import logical_text, tokens, MAX_XML
    validate_document_bytes(path.read_bytes(), '.docx')
    result = {'embedded_files': [], 'objects': [], 'parts': [], 'logical_errors': []}
    used = 0
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        result['macro_present'] = any(n.lower().endswith('vbaproject.bin') for n in names)
        if len(names) != len(set(names)):
            raise ValueError('duplicate_zip_members')
        for name in names:
            if name.startswith('word/embeddings/') and not name.endswith('/'):
                with z.open(name) as stream:
                    head = stream.read(8)
                result['embedded_files'].append({'name': name, 'bytes': z.getinfo(name).file_size,
                    'format': 'OLE' if head == bytes.fromhex('D0CF11E0A1B11AE1') else 'ZIP' if head.startswith(b'PK') else 'unknown'})
            if not (name.endswith('.xml') and name.startswith(('word/document', 'word/header', 'word/footer', 'word/footnotes', 'word/endnotes'))):
                continue
            used += z.getinfo(name).file_size
            if used > MAX_XML:
                raise ValueError('xml_size_limit')
            raw = z.read(name)
            if re.search(br'<!\s*(?:DOCTYPE|ENTITY)\b', raw.replace(b'\0', b''), re.I):
                raise ValueError('xml_declaration_refused')
            root = ET.fromstring(raw)
            symbols, examples = [], []
            for node in root.iter():
                tag = node.tag.rsplit('}', 1)[-1]
                attrs = {k.rsplit('}', 1)[-1]: str(v)[:100] for k, v in node.attrib.items()}
                if tag in ('OLEObject', 'object', 'altChunk'):
                    result['objects'].append({'part': name, 'tag': tag,
                        'attributes': {k: v for k, v in attrs.items() if k in ('ProgID', 'Type', 'DrawAspect', 'id')}})
                if tag == 'sym':
                    symbols.append({k: v for k, v in attrs.items() if k in ('font', 'char')})
                if tag == 'p':
                    try:
                        text = logical_text(node).strip()
                    except ValueError as exc:
                        if len(result['logical_errors']) < 8: result['logical_errors'].append({'part': name, 'reason': str(exc)})
                        continue
                    hits = tokens(text).keys() & {'1', '2', '203a'}
                    if hits and len(examples) < 6:
                        examples.append({'tokens': sorted(hits), 'text': re.sub(r'\s+', ' ', text)[:220]})
            try:
                counts = tokens(logical_text(root))
            except ValueError as exc:
                result['logical_errors'].append({'part': name, 'reason': str(exc)})
                continue
            result['parts'].append({'part': name, 'numeric_tokens': {k: counts[k] for k in ('1', '2', '203a')},
                'blank_line_tokens': sum(v for k, v in counts.items() if re.fullmatch('_+', k)),
                'symbols': symbols[:20], 'examples': examples})
    return result


def main():
    import signal
    from sqlalchemy import select, text
    from app.db.session import SyncSessionLocal
    from app.models.database import Tender, Document
    from app.core.config import settings
    from app.reports.review_dismissals import is_dismissed
    from app.workers.failure_details import safe_error
    signal.signal(signal.SIGALRM, lambda *_: (_ for _ in ()).throw(SystemExit('READ_ONLY_CHECK_TIMEOUT')))
    signal.alarm(45)
    source, number = 'rad', 'gpmslt19718ug0000q4c3mebsm1oa2v4'
    with SyncSessionLocal() as db:
        db.execute(text('SET TRANSACTION READ ONLY'))
        db.execute(text("SET LOCAL statement_timeout = '10000'"))
        tender = db.execute(select(Tender).where(Tender.source == source, Tender.external_id == number)).scalar_one()
        docs = db.execute(select(Document).where(Document.tender_id == tender.id)).scalars().all()
        root = Path(settings.storage_path) / 'tenders' / str(tender.id)
        if root.is_symlink():
            raise ValueError('saved_tender_directory_is_symlink')
        root = root.resolve()
        print(json.dumps({'check': 'rad_word_structure', 'read_only': True, 'diagnostic_version': 'rad-word-structure-20261201-1',
            'manually_dismissed': is_dismissed(source, number), 'documents_total': len(docs)}, ensure_ascii=False), flush=True)
        checked = 0
        for doc in docs:
            status = getattr(doc.ocr_status, 'value', doc.ocr_status)
            if Path(doc.filename).suffix.lower() != '.docx' or status not in ('failed', 'low_confidence'):
                continue
            checked += 1
            result = {'check': 'rad_word_structure', 'name': doc.filename, 'status': status}
            try:
                path = Path(doc.storage_uri or '')
                if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file() or not 0 < path.stat().st_size <= 20*1024*1024:
                    raise ValueError('saved_document_path_or_size_invalid')
                if not doc.file_hash or hashlib.sha256(path.read_bytes()).hexdigest() != doc.file_hash:
                    raise ValueError('saved_document_hash_changed')
                result.update(inspect_word(path))
            except Exception as exc:
                result.update(error_type=type(exc).__name__, reason=safe_error(exc))
            print(json.dumps(result, ensure_ascii=False), flush=True)
        print(json.dumps({'check': 'rad_word_structure_complete', 'checked_docx': checked,
            'status': 'completed' if checked else 'no_matching_saved_docx', 'database_updated': False,
            'analysis_started': False}), flush=True)
    signal.alarm(0)


if __name__ == '__main__':
    main()
