"""File fixing inside the portal.

Runs the same code as the public app (github.com/nivsade/lyn-xml-validator),
downloaded from its main branch, so a change there shows up in both places.
Inside the portal, downloading the fixed file also saves the fixed file under the employer and salary month, and marks "טעינת קובץ" in the
monthly tracking. The public app keeps working without a login and saves nothing.
"""
from __future__ import annotations

import hashlib
import io
import runpy
import sys
import tempfile
import urllib.request
import uuid
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import streamlit as st

from lyn_aka import aka_rates_for, save_aka_alerts
from lyn_feedback import norm, pages

VALIDATOR_ZIP = 'https://codeload.github.com/nivsade/lyn-xml-validator/zip/refs/heads/main'
VALIDATOR_MODULES = ('account_lookup', 'aka_service', 'excel_service', 'merge_service', 'negative_service', 'receipt_service', 'xml_service', 'portal_hook')
BUCKET = 'xml-files'
KIND_ORIGINAL, KIND_FIXED = 'מקורי', 'מתוקן'
SAVED_KEY = '_lyn_fixer_saved'


@st.cache_resource(show_spinner='טוען את מערכת תיקון הקבצים...', ttl=6 * 3600)
def _validator_dir() -> str:
    """Download the validator's main branch once and refresh it every few hours."""
    with urllib.request.urlopen(VALIDATOR_ZIP, timeout=60) as response:
        data = response.read()
    target = Path(tempfile.mkdtemp(prefix='lyn_validator_'))
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        zf.extractall(target)
    root = next(p for p in target.iterdir() if p.is_dir())
    if not (root / 'app.py').exists() or not (root / 'portal_hook.py').exists():
        raise RuntimeError('גרסת מערכת התיקון אינה תומכת בשמירה בפורטל.')
    return str(root)


def _activate(path: str) -> None:
    """Put this validator version first on the import path, dropping modules of an older one."""
    if sys.path and sys.path[0] == path:
        return
    sys.path[:] = [p for p in sys.path if 'lyn_validator_' not in p]
    sys.path.insert(0, path)
    for name in VALIDATOR_MODULES:
        sys.modules.pop(name, None)


def _month(value: str) -> str | None:
    value = (value or '').strip()
    if len(value) >= 7 and value[4] == '-':
        try:
            return date(int(value[:4]), int(value[5:7]), 1).isoformat()
        except ValueError:
            return None
    return None


def _find_employer(db, numbers: list[str]) -> tuple[dict | None, str]:
    wanted = {norm(n) for n in numbers if n}
    if not wanted:
        return None, 'לא זוהה מספר מעסיק בקובץ.'
    found = {}
    for e in pages(db.table('employers').select('id,name,employer_number,active'), 'id'):
        if norm(e.get('employer_number')) in wanted:
            found[e['id']] = e
    if not found:
        links = [(d['employer_id'], d.get('employer_identifier'))
                 for d in pages(db.table('lyn_employer_details').select('employer_id,employer_identifier'), 'employer_id')]
        try:  # other numbers saved on an employer (merge / team-sheet sync)
            links += [(a['employer_id'], a.get('alias_number'))
                      for a in pages(db.table('lyn_employer_aliases').select('employer_id,alias_number'), 'employer_id')]
        except Exception:
            pass
        for eid, number in links:
            if number and norm(number) in wanted:
                rows = db.table('employers').select('id,name,employer_number,active').eq('id', eid).execute().data
                for e in rows or []:
                    found[e['id']] = e
    if len(found) == 1:
        return next(iter(found.values())), ''
    if not found:
        return None, f'מעסיק {", ".join(sorted(wanted))} לא קיים בפורטל.'
    return None, f'מספר המעסיק {", ".join(sorted(wanted))} מופיע אצל יותר ממעסיק אחד בפורטל.'


def _as_bytes(value) -> bytes:
    return value if isinstance(value, (bytes, bytearray)) else str(value).encode('utf-8')


def _mark_file_loaded(db, employer_id: str, month: str, profile: dict) -> None:
    rows = (db.table('lyn_monthly_tracking').select('employer_id,file_loaded_on')
            .eq('employer_id', employer_id).eq('salary_month', month).execute().data or [])
    now = datetime.now(timezone.utc).isoformat()
    today = date.today().isoformat()
    if rows:
        if not rows[0].get('file_loaded_on'):
            (db.table('lyn_monthly_tracking').update({'file_loaded_on': today, 'updated_by': profile['id'], 'updated_at': now})
             .eq('employer_id', employer_id).eq('salary_month', month).execute())
    else:
        db.table('lyn_monthly_tracking').insert({'employer_id': employer_id, 'salary_month': month, 'file_loaded_on': today,
                                                 'status': 'טרם דווח', 'updated_by': profile['id'], 'updated_at': now}).execute()


RECEIPTS_BUCKET = 'lyn-bank-receipts'


def _save_receipts(db, profile: dict, employer: dict, receipts: list) -> int:
    """Receipts uploaded with the file go to the employer's receipts (אסמכתאות), once each."""
    saved = 0
    for r in receipts or []:
        content = _as_bytes(r['bytes'])
        months = sorted(r.get('months') or [])
        kinds = {b'%PDF-': ('pdf', 'application/pdf'), b'\x89PNG': ('png', 'image/png'), b'\xff\xd8\xff': ('jpg', 'image/jpeg')}
        ext, mime = next((v for k, v in kinds.items() if content.startswith(k)), (None, None))
        if not months or not ext:
            continue
        month = months[-1]
        name = Path(r['name']).name
        try:
            dup = (db.table('lyn_bank_receipts').select('id').eq('employer_id', employer['id'])
                   .eq('salary_month', month).eq('file_name', name).eq('file_size', len(content)).limit(1).execute().data)
            if dup:
                continue
            path = f'{employer["id"]}/{month[:4]}/{month[5:7]}/{uuid.uuid4()}.{ext}'
            db.storage.from_(RECEIPTS_BUCKET).upload(path, content, {'content-type': mime, 'upsert': 'false'})
            label = ', '.join(m[5:7] + '/' + m[:4] for m in months)
            notes = f'נשמר מתיקון קבצים · אסמכתא {r.get("reference") or "?"} · {r.get("amount") or "?"} ₪ · חודשים {label}'
            try:
                db.table('lyn_bank_receipts').insert(dict(employer_id=employer['id'], salary_month=month, file_name=name,
                                                          storage_path=path, uploaded_by=profile['id'], file_size=len(content),
                                                          notes=notes)).execute()
            except Exception:
                db.storage.from_(RECEIPTS_BUCKET).remove([path])
                raise
            saved += 1
        except Exception:
            continue
    return saved


def save_fixed_files(db, profile: dict, info: dict) -> dict:
    """Save the fixed file for the employer and month found in the file. Returns a result for display."""
    employer, problem = _find_employer(db, info.get('employer_ids') or [])
    if not employer:
        return {'ok': False, 'message': f'הקובץ ירד למחשב אבל לא נשמר בפורטל: {problem}'}
    months = sorted({m for m in (_month(v) for v in info.get('salary_months') or []) if m})
    if not months:
        return {'ok': False, 'message': 'הקובץ ירד למחשב אבל לא נשמר בפורטל: לא זוהה חודש שכר בקובץ.'}
    month = months[-1]
    fixed = _as_bytes(info['fixed_bytes'])
    digest = hashlib.sha256(fixed).hexdigest()
    try:
        existing = (db.table('uploads').select('id').eq('employer_id', employer['id'])
                    .eq('content_hash', digest).limit(1).execute().data)
    except Exception:
        return {'ok': False, 'message': 'הקובץ ירד למחשב אבל לא נשמר בפורטל: יש להריץ קודם את migrations/2026-12-xml-fixer.sql ב-Supabase.'}
    result = {'ok': True, 'employer': employer, 'month': month, 'months': months}
    receipts = info.get('receipts') or []
    if existing:
        result['receipts'] = _save_receipts(db, profile, employer, receipts)
        result['message'] = (f'הקובץ המתוקן כבר שמור בפורטל עבור {employer["name"]}.' + _receipts_note(result['receipts'], receipts)
                             + _aka_note(db, profile, employer, info))
        return result
    batch = uuid.uuid4().hex[:8]
    # Only the fixed file is kept; the original is not saved.
    files = [(KIND_FIXED, info['fixed_name'], fixed, digest)]
    saved_paths, saved_rows = [], []
    try:
        for kind, name, content, content_hash in files:
            safe = ''.join(c for c in Path(name).name if c.isalnum() or c in '._-') or 'file.dat'
            path = f'{employer["id"]}/{month[:4]}/{month[5:7]}/{batch}_{"fixed" if kind == KIND_FIXED else "original"}_{safe}'
            db.storage.from_(BUCKET).upload(path, content, {'content-type': 'application/xml', 'upsert': 'false'})
            saved_paths.append(path)
            row_id = str(uuid.uuid4())
            db.table('uploads').insert({
                'id': row_id,
                'employer_id': employer['id'], 'report_month': month, 'file_name': Path(name).name,
                'storage_path': path, 'uploaded_by': profile['id'], 'file_size': len(content),
                'file_kind': kind, 'content_hash': content_hash, 'salary_months': ', '.join(m[5:7] + '/' + m[:4] for m in months),
                'notes': 'נשמר מתיקון קבצים' + (' (איחוד קבצים)' if info.get('merged') else ''),
            }).execute()
            saved_rows.append(row_id)
    except Exception as ex:
        try:
            for row_id in saved_rows:
                db.table('uploads').delete().eq('id', row_id).execute()
            if saved_paths:
                db.storage.from_(BUCKET).remove(saved_paths)
        except Exception:
            pass
        text = str(ex)
        hint = ' יש להריץ את migrations/2026-12-xml-fixer.sql ב-Supabase.' if 'content_hash' in text or 'file_kind' in text or 'duplicate key' in text else ''
        return {'ok': False, 'message': f'הקובץ ירד למחשב אבל השמירה בפורטל נכשלה: {text}.{hint}'}
    try:
        _mark_file_loaded(db, employer['id'], month, profile)
        result['tracking'] = True
    except Exception:
        result['tracking'] = False
    result['receipts'] = _save_receipts(db, profile, employer, receipts)
    result['message'] = (f'נשמר בפורטל: {employer["name"]}, חודש שכר {month[5:7]}/{month[:4]} (הקובץ המתוקן).'
                         + _receipts_note(result['receipts'], receipts) + _aka_note(db, profile, employer, info))
    return result


def _aka_note(db, profile: dict, employer: dict, info: dict) -> str:
    """Loss of work capacity corrections in the file become alerts for the employer's referents."""
    corrections = info.get('aka_corrections') or []
    if not corrections:
        return ''
    try:
        saved = save_aka_alerts(db, profile, employer, corrections, info.get('fixed_name') or '')
        return f' נשלחה התראה לרפרנטית על {saved} תיקוני אובדן כושר עבודה.'
    except Exception:
        return ' ההתראה על תיקון אובדן הכושר לא נשמרה: יש להריץ את migrations/2026-12-aka-alerts.sql ב-Supabase.'


def _aka_rates_provider(db):
    """Rates for the employer of the file being fixed (by the employer numbers in it)."""
    def provider(numbers: list[str]) -> list[dict]:
        employer, _ = _find_employer(db, numbers)
        return aka_rates_for(db, employer['id']) if employer else []
    return provider


def _receipts_note(saved: int, receipts: list) -> str:
    if not receipts:
        return ''
    if saved == len(receipts):
        return f' גם {saved} אסמכתאות נשמרו באסמכתאות המעסיק.' if saved > 1 else ' גם האסמכתא נשמרה באסמכתאות המעסיק.'
    if saved:
        return f' נשמרו {saved} מתוך {len(receipts)} אסמכתאות (השאר כבר שמורות או שהשמירה נכשלה).'
    return ' האסמכתא כבר שמורה באסמכתאות המעסיק או שלא נשמרה.'


def _saved_panel(db, profile: dict, months_he: dict) -> None:
    result = st.session_state.get(SAVED_KEY)
    if not result:
        return
    if not result['ok']:
        st.warning(result['message'])
        return
    st.success(result['message'] + (' השלב "טעינת קובץ" סומן במעקב החודשי.' if result.get('tracking') else ''))
    employer, month = result['employer'], result['month']
    with st.expander(f'📎 העלאת אסמכתאות העברה עבור {employer["name"]}', expanded=False):
        from lyn_receipts import upload_receipts
        upload_receipts(profile, db, [employer], date.fromisoformat(month), months_he)


def fixer_page(profile: dict, db, months_he: dict) -> None:
    if profile.get('role') not in ('admin', 'referent') or not profile.get('active'):
        st.error('אין הרשאה.')
        return
    st.caption('הקישור החיצוני למערכת התיקון ממשיך לעבוד בלי סיסמה, אבל שם הקבצים לא נשמרים: lyn-xml-validator.streamlit.app')
    _saved_panel(db, profile, months_he)
    try:
        path = _validator_dir()
    except Exception as ex:
        st.error(f'לא ניתן לטעון את מערכת התיקון כרגע: {ex}')
        st.link_button('פתיחת מערכת התיקון בקישור החיצוני', 'https://lyn-xml-validator.streamlit.app/')
        return

    def save(info: dict) -> None:
        st.session_state[SAVED_KEY] = save_fixed_files(db, profile, info)

    st.session_state['_lyn_portal_save'] = save
    st.session_state['_lyn_portal_aka_rates'] = _aka_rates_provider(db)
    _activate(path)
    try:
        runpy.run_path(str(Path(path) / 'app.py'), run_name='lyn_validator_app')
    except ModuleNotFoundError as ex:
        st.error(f'חסרה ספרייה למערכת התיקון ({ex.name}). יש להוסיף אותה ל-requirements.txt של הפורטל ולעשות Reboot app.')
        st.link_button('פתיחת מערכת התיקון בקישור החיצוני', 'https://lyn-xml-validator.streamlit.app/')
