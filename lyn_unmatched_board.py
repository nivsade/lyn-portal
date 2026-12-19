"""Unmatched-contributions board: one clear table per responsible person.

Cases come from the clearing-house feedback reports already imported into
lyn_feedback_rows. Rows are grouped like the team's working sheet: one case per
employer + fund + error type + report file, with the affected employees listed
together. Each case is assigned to a responsible person:

1. a manual override saved on the case (assignee_id), else
2. an admin-defined rule matching the error text (e.g. missing documents or
   disability insurance go to the person handling errors), else
3. the referent(s) linked to the employer.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import quote

import pandas as pd
import streamlit as st

import io
import re

from openpyxl import load_workbook

from lyn_feedback import CASE, ERROR, FILE, FUND, ID, STATUS, digest, load, norm, pages
from lyn_names import display_name
from lyn_unmatched import ROUTES

OPEN, IN_PROGRESS, DONE = 'פתוח', 'בטיפול', 'בוצע'
STATES = [OPEN, IN_PROGRESS, DONE]
COLORS = {OPEN: '', IN_PROGRESS: '#ffd8a8', DONE: '#c3e6cb'}
CHIPS = {OPEN: '⚪ פתוח', IN_PROGRESS: '🟠 בטיפול', DONE: '🟢 בוצע'}
# Older statuses saved before the three-colour scheme.
LEGACY = {'טופל': DONE, 'טופל ידנית': DONE}


def norm_status(value: str | None) -> str:
    value = (value or '').strip()
    if value in STATES:
        return value
    if value in LEGACY:
        return LEGACY[value]
    return IN_PROGRESS if value else OPEN


def absorbed(status: str | None) -> bool:
    """True when the clearing house reports the movement as absorbed (נקלטה)."""
    s = (status or '').strip()
    return 'נקלט' in s and 'לא' not in s
UNASSIGNED = 'לא משויך'
ERROR_43 = 'שדה 43'

# Suggested keywords for the first rules. The admin picks who handles them.
SUGGESTED_KEYWORDS = ['השלמת מסמכים', 'אובדן כושר', 'אכ״ע', 'אכ"ע']


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _employees(rows: list[dict]) -> list[tuple[str, str]]:
    seen = {}
    for r in rows:
        p = r['payload']
        name = ' '.join(x for x in [str(p.get('שם פרטי') or '').strip(), str(p.get('שם משפחה') or '').strip()] if x)
        ident = str(p.get('מספר מזהה עובד') or '').strip()
        if name or ident:
            seen.setdefault((name, ident), None)
    return list(seen)


def _product(fund_name: str) -> str:
    if 'פנסי' in fund_name:
        return 'פנסיה'
    if 'השתלמות' in fund_name or 'גמל' in fund_name:
        return 'גמל והשתלמות'
    return 'ביטוח מנהלים'


def _route_email(company: str, fund_name: str) -> str:
    text = f'{company} {fund_name}'
    for insurer, products in ROUTES.items():
        if insurer in text:
            return products.get(_product(fund_name), ('', ''))[0]
    return ''


def _month_label(iso: str | None) -> str:
    return f'{iso[5:7]}/{iso[:4]}' if iso else ''


def build_cases(rows: list[dict]) -> list[dict]:
    """Group open movement errors into cases, one per employer/fund/error/file."""
    groups = defaultdict(list)
    for r in rows:
        if r['kind'] != 'movement' or absorbed(r['payload'].get(STATUS)):
            continue
        p = r['payload']
        key = 'g2:' + digest([r['employer_id'], p.get(FUND) or p.get('שם קופה'), p.get(ERROR) or p.get(STATUS), p.get(FILE)])
        groups[(r['employer_id'], key)].append(r)
    cases = []
    for (eid, key), items in groups.items():
        p = items[0]['payload']
        months = sorted({r['salary_month'] for r in items if r['salary_month']})
        cases.append({
            'employer_id': eid,
            'case_key': key,
            'employer_name': p.get('שם מעסיק') or '',
            'employer_number': p.get(ID) or '',
            'company': p.get('שם חברה מנהלת') or '',
            'fund': p.get('שם קופה') or '',
            'movement_status': p.get(STATUS) or '',
            'error': p.get(ERROR) or p.get(STATUS) or '',
            'employees': _employees(items),
            'months': months,
            'file': p.get(FILE) or '',
            'case_number': p.get(CASE) or '',
            'rows': items,
        })
    return cases


def _load_cases_meta(db, employer_ids: list[str]) -> dict:
    meta = {}
    for i in range(0, len(employer_ids), 80):
        chunk = employer_ids[i:i + 80]
        for r in pages(db.table('lyn_feedback_cases').select('*').in_('employer_id', chunk), 'case_key'):
            meta[(r['employer_id'], r['case_key'])] = r
    return meta


def _load_rules(db) -> list[dict] | None:
    try:
        return db.table('lyn_unmatched_rules').select('*').order('keyword').execute().data or []
    except Exception:
        return None


def _staff(db) -> dict[str, str]:
    rows = (db.table('profiles').select('id,full_name,email,role').in_('role', ['admin', 'referent'])
            .eq('active', True).order('full_name').execute().data or [])
    return {r['id']: display_name(r.get('full_name'), r.get('email')) for r in rows}


def _referents_by_employer(db, employer_ids: list[str], staff: dict[str, str]) -> dict[str, list[str]]:
    out = defaultdict(list)
    for i in range(0, len(employer_ids), 80):
        links = (db.table('user_employers').select('user_id,employer_id')
                 .in_('employer_id', employer_ids[i:i + 80]).execute().data or [])
        for link in links:
            if link['user_id'] in staff:
                out[link['employer_id']].append(link['user_id'])
    return out


def _details(db, employer_ids: list[str]) -> dict[str, dict]:
    out = {}
    for i in range(0, len(employer_ids), 80):
        for d in (db.table('lyn_employer_details').select('*')
                  .in_('employer_id', employer_ids[i:i + 80]).execute().data or []):
            out[d['employer_id']] = d
    return out


def responsible_for(case: dict, meta: dict, rules: list[dict], referents: dict, staff: dict) -> tuple[list[str], str]:
    """Return (profile ids responsible, why)."""
    override = meta.get('assignee_id')
    if override and override in staff:
        return [override], 'שיוך ידני'
    text = case['error']
    for rule in rules:
        if rule['keyword'] and rule['keyword'] in text and rule['assignee_id'] in staff:
            return [rule['assignee_id']], f'כלל: {rule["keyword"]}'
    ids = referents.get(case['employer_id'], [])
    return ids, 'רפרנטית המעסיק' if ids else UNASSIGNED


def _rules_admin(db, rules: list[dict] | None, staff: dict[str, str]) -> None:
    with st.expander('⚙️ כללי אחריות לפי סוג שגיאה (מנהל)'):
        if rules is None:
            st.warning('טבלת הכללים עדיין לא הותקנה. יש להריץ ב-Supabase את migrations/2026-12-unmatched-board.sql.')
            return
        st.caption('שגיאה שהטקסט שלה כולל את מילת המפתח תשויך לאחראית שנבחרה, במקום לרפרנטית של המעסיק. '
                   'לדוגמה: "השלמת מסמכים" ו"אובדן כושר" להודיה.')
        if rules:
            st.dataframe(pd.DataFrame([{'מילת מפתח': r['keyword'], 'אחראית': staff.get(r['assignee_id'], 'משתמש לא פעיל')} for r in rules]),
                         hide_index=True, use_container_width=True)
        else:
            st.info('אין כללים עדיין. מוצעות מילות מפתח: ' + ', '.join(SUGGESTED_KEYWORDS))
        if not staff:
            return
        with st.form('unmatched_rule_add', clear_on_submit=True):
            c1, c2 = st.columns(2)
            keyword = c1.text_input('מילת מפתח בסוג השגיאה')
            who = c2.selectbox('אחראית', list(staff), format_func=lambda k: staff[k])
            if st.form_submit_button('הוספת כלל'):
                if not keyword.strip():
                    st.error('יש להזין מילת מפתח.')
                else:
                    try:
                        db.table('lyn_unmatched_rules').upsert({'keyword': keyword.strip(), 'assignee_id': who}, on_conflict='keyword').execute()
                        st.rerun()
                    except Exception as ex:
                        st.error(f'שמירת הכלל נכשלה: {ex}')
        if rules:
            c1, c2 = st.columns([3, 1])
            drop = c1.selectbox('מחיקת כלל', rules, format_func=lambda r: f'{r["keyword"]} → {staff.get(r["assignee_id"], "?")}', key='unmatched_rule_drop')
            if c2.button('מחיקה', key='unmatched_rule_drop_btn'):
                try:
                    db.table('lyn_unmatched_rules').delete().eq('id', drop['id']).execute()
                    st.rerun()
                except Exception as ex:
                    st.error(f'המחיקה נכשלה: {ex}')


def _draft(case: dict, email: str) -> None:
    hp = case['employer_number']
    months = ''.join(c for c in (_month_label(case['months'][-1]) if case['months'] else '') if c.isdigit())
    is_43 = ERROR_43 in case['error']
    title = 'שגיאה 43' if is_43 else 'בירור שיוך'
    subject = f'{case["employer_name"]} – ח.פ. {hp} – {title}' + (f' – שכר {months}' if months else '')
    people = '\n'.join(f'חודש {months or "[להשלמה]"} {name} {ident}'.strip() for name, ident in case['employees'])
    if is_43:
        body = f'היי,\n\nמדוע לא שויך?\n\n{people}\n\n{case["file"]}'
    else:
        body = (f'היי,\n\nמעסיק: {case["employer_name"]} | ח.פ.: {hp}\nקופה: {case["fund"]}\n'
                f'שגיאה: {case["error"]}\n\n{people}\n\nקובץ: {case["file"]}\n\n'
                'נבקש לבדוק מדוע הרשומה לא נקלטה ומה נדרש לתיקון.')
    st.text_input('אל', email or '[לא ידועה כתובת – יש להשלים]', key='unmatched_draft_to_' + case['case_key'])
    st.text_input('נושא', subject, key='unmatched_draft_subject_' + case['case_key'])
    st.text_area('תוכן', body, height=220, key='unmatched_draft_body_' + case['case_key'])
    if email:
        st.link_button('פתיחת הטיוטה בתוכנת המייל', f'mailto:{quote(email)}?subject={quote(subject)}&body={quote(body)}')


def _fill_status(cell) -> str:
    """Team sheet colours: green = done, yellow/orange (any other colour) = in progress, none = open."""
    try:
        fill = cell.fill
        if not fill or fill.fill_type in (None, 'none'):
            return OPEN
        rgb = fill.start_color.rgb if fill.start_color is not None else None
    except Exception:
        return OPEN
    if not isinstance(rgb, str) or len(rgb) < 6:
        return OPEN
    r, g, b = (int(rgb[-6:][i:i + 2], 16) for i in (0, 2, 4))
    if r > 245 and g > 245 and b > 245:
        return OPEN
    if g > r + 15 and g > b + 15:
        return DONE
    return IN_PROGRESS


def read_team_sheet(raw: bytes) -> list[dict]:
    wb = load_workbook(io.BytesIO(raw), data_only=True)
    out = []
    try:
        for ws in wb.worksheets:
            header_row, cols = None, {}
            for row in ws.iter_rows(min_row=1, max_row=10):
                names = [str(c.value or '').strip() for c in row]
                if 'שם מעסיק' in names:
                    header_row, cols = row[0].row, {n: i for i, n in enumerate(names) if n}
                    break
            if not header_row:
                continue
            col_hp = next((i for n, i in cols.items() if n.startswith('ח.פ')), None)
            col_file = next((i for n, i in cols.items() if 'שם הקובץ' in n), None)
            if col_hp is None or col_file is None:
                continue
            col_notes, col_owner = cols.get('הערות טיפול'), cols.get('אחראית')
            col_emp = next((i for n, i in cols.items() if 'עובד' in n and 'ז' in n), None)
            for row in ws.iter_rows(min_row=header_row + 1):
                hp = norm(row[col_hp].value)
                files = [f.strip() for f in str(row[col_file].value or '').split('|') if f.strip()]
                if not hp or not files:
                    continue
                emp_text = str(row[col_emp].value or '') if col_emp is not None else ''
                out.append({
                    'line': row[0].row,
                    'employer': str(row[cols['שם מעסיק']].value or ''),
                    'employer_number': hp,
                    'files': files,
                    'ids': {norm(x) for x in re.findall(r'\d{5,9}', emp_text)},
                    'status': _fill_status(row[0]),
                    'notes': str(row[col_notes].value or '').strip() if col_notes is not None else '',
                    'owner': str(row[col_owner].value or '').strip() if col_owner is not None else '',
                })
    finally:
        wb.close()
    return out


def match_team_sheet(sheet_rows: list[dict], cases: list[dict]) -> tuple[dict, list[dict]]:
    """Map case -> merged sheet info. A case split over several sheet rows keeps the least advanced status."""
    by_file = defaultdict(list)
    for c in cases:
        by_file[(norm(c['employer_number']), c['file'])].append(c)
    order = {OPEN: 0, IN_PROGRESS: 1, DONE: 2}
    matched, missing = {}, []
    for r in sheet_rows:
        found = []
        for f in r['files']:
            candidates = by_file.get((r['employer_number'], f), [])
            narrowed = [c for c in candidates if r['ids'] & {norm(i) for _, i in c['employees']}]
            found += narrowed or candidates
        if not found:
            missing.append(r)
            continue
        for c in found:
            k = (c['employer_id'], c['case_key'])
            m = matched.setdefault(k, {'case': c, 'status': r['status'], 'notes': [], 'owner': r['owner']})
            if order[r['status']] < order[m['status']]:
                m['status'] = r['status']
            if r['notes'] and r['notes'] not in m['notes']:
                m['notes'].append(r['notes'])
            m['owner'] = m['owner'] or r['owner']
    return matched, missing


def _team_sheet_import(db, cases: list[dict], meta: dict, staff: dict[str, str], me: str) -> None:
    with st.expander('📥 ייבוא סטטוסים מטבלת הצוות (מנהל)'):
        st.caption('מורידים את הטבלה מ-Google Sheets כקובץ Excel (קובץ > הורדה > Microsoft Excel) ומעלים כאן. '
                   'שורה ירוקה תסומן "בוצע", צהובה/כתומה "בטיפול", ללא צבע "פתוח". '
                   'ההערות והאחראית מהטבלה יועתקו. ההתאמה לפי ח.פ ושם הקובץ מהמסלקה.')
        f = st.file_uploader('טבלת אי־שיוכים (XLSX)', type=['xlsx'], key='team_sheet_upload')
        if not f:
            return
        try:
            sheet_rows = read_team_sheet(f.getvalue())
        except Exception as ex:
            st.error(f'לא ניתן לקרוא את הקובץ: {ex}')
            return
        matched, missing = match_team_sheet(sheet_rows, cases)
        id_by_name = {name: pid for pid, name in staff.items()}
        counts = defaultdict(int)
        for m in matched.values():
            counts[m['status']] += 1
        st.write(f'שורות בטבלה: {len(sheet_rows)} · מקרים שהותאמו: {len(matched)} '
                 f'({CHIPS[DONE]} {counts[DONE]}, {CHIPS[IN_PROGRESS]} {counts[IN_PROGRESS]}, {CHIPS[OPEN]} {counts[OPEN]})')
        if missing:
            st.warning(f'{len(missing)} שורות לא נמצאו בדוחות ההיזונים שנקלטו. ייתכן שכבר נקלטו או שהדוח שלהן לא נטען לפורטל.')
            st.dataframe(pd.DataFrame([{'שורה': r['line'], 'מעסיק': r['employer'], 'ח.פ': r['employer_number'],
                                        'קובץ': ' | '.join(r['files']), 'אחראית': r['owner']} for r in missing]),
                         hide_index=True, use_container_width=True)
        if matched and st.button('אישור ייבוא הסטטוסים', type='primary', key='team_sheet_confirm'):
            payload = []
            for (eid, key), m in matched.items():
                old = meta.get((eid, key), {})
                owner = id_by_name.get(m['owner'])
                payload.append({
                    'employer_id': eid, 'case_key': key, 'status': m['status'],
                    'notes': '\n'.join(m['notes']) or old.get('notes') or '',
                    'assignee_id': owner or old.get('assignee_id'),
                    'contact_email': old.get('contact_email'),
                    'updated_by': me, 'updated_at': _now(),
                })
            try:
                for i in range(0, len(payload), 200):
                    db.table('lyn_feedback_cases').upsert(payload[i:i + 200], on_conflict='employer_id,case_key').execute()
                st.success(f'עודכנו {len(payload)} מקרים.')
                st.rerun()
            except Exception as ex:
                st.error(f'הייבוא נכשל: {ex}')


def _count_check(db, rows: list[dict], cases: list[dict], view: list[dict]) -> None:
    """Shows where report rows turn into the cases on screen, so a low count can be explained."""
    with st.expander(f'🔎 בדיקת ספירה: איך הגענו ל-{len(view)} מקרים'):
        try:
            batches = pages(db.table('lyn_feedback_batches').select('id,filename,created_at,complete'), 'id')
        except Exception:
            batches = []
        movements = [r for r in rows if r['kind'] == 'movement']
        open_rows = [r for r in movements if not absorbed(r['payload'].get(STATUS))]
        by_status = defaultdict(int)
        for r in movements:
            by_status[(r['payload'].get(STATUS) or 'ללא סטטוס').strip()] += 1
        counts = defaultdict(int)
        for c in cases:
            counts[c['status']] += 1
        months = sorted({r['salary_month'] for r in open_rows if r['salary_month']})
        st.markdown(
            f"""
1. דוחות היזונים שנקלטו לפורטל: **{sum(1 for b in batches if b.get('complete'))}**
2. תנועות בדוחות (העדכנית לכל תנועה): **{len(movements)}**
3. מתוכן לא נקלטו במסלקה: **{len(open_rows)}** תנועות של **{len({(r['employer_id'], r['payload'].get('מספר מזהה עובד')) for r in open_rows})}** עובדים אצל **{len({r['employer_id'] for r in open_rows})}** מעסיקים
4. אחרי איחוד לפי מעסיק + קופה + שגיאה + קובץ: **{len(cases)}** מקרים
5. לפי סטטוס: {CHIPS[OPEN]} {counts[OPEN]} · {CHIPS[IN_PROGRESS]} {counts[IN_PROGRESS]} · {CHIPS[DONE]} {counts[DONE]}
6. מוצגים אחרי הסינון (ובלי מה שבוצע, אם לא סימנת להציג): **{len(view)}**
""")
        if months:
            st.caption('חודשי משכורת של תנועות שלא נקלטו: ' + ', '.join(_month_label(m) for m in months))
        st.markdown('**התפלגות סטטוס התנועה בדוחות**')
        st.dataframe(pd.DataFrame([{'סטטוס תנועה': k, 'תנועות': v, 'נחשב לא נקלט': '✔' if not absorbed(k) else ''}
                                   for k, v in sorted(by_status.items(), key=lambda kv: -kv[1])]), hide_index=True, use_container_width=True)
        if batches:
            st.markdown('**הדוחות שנקלטו**')
            st.dataframe(pd.DataFrame([{'קובץ': b.get('filename'), 'נקלט בתאריך': (b.get('created_at') or '')[:10],
                                        'הושלם': '✔' if b.get('complete') else '✘ (קליטה לא הושלמה)'}
                                       for b in sorted(batches, key=lambda b: b.get('created_at') or '', reverse=True)]),
                         hide_index=True, use_container_width=True)
        st.caption('אם חסרים מקרים: ודאו שכל דוחות המענים הרלוונטיים נקלטו (לקוחות ← היזונים מהמסלקה). '
                   'דוח של חודש אחד מכיל רק את התנועות של אותו דוח, וטבלת הצוות מצטברת מכמה חודשים.')


def unmatched_board(profile: dict, db, my_employers: list[dict]) -> None:
    if profile.get('role') not in ('admin', 'referent') or not profile.get('active'):
        st.error('אין הרשאה.')
        return
    st.title('אי־שיוכים')
    st.caption('המקרים נבנים מדוחות ההיזונים שנקלטו מהמסלקה. מקרה נעלם מהרשימה כשדוח חדש מראה שהרשומה נקלטה.')
    is_admin = profile['role'] == 'admin'
    me = profile['id']

    try:
        staff = _staff(db)
        # Every employer, active or not: an unabsorbed contribution still needs handling.
        all_employers = pages(db.table('employers').select('id,name,employer_number,active'), 'id')
        all_ids = [e['id'] for e in all_employers]
        rows = load(db, all_ids)
        meta = _load_cases_meta(db, all_ids)
        referents = _referents_by_employer(db, all_ids, staff)
        details = _details(db, all_ids)
    except Exception as ex:
        st.error(f'טעינת אי־השיוכים נכשלה. יש לוודא שעדכוני מסד הנתונים הותקנו. ({ex})')
        return
    rules = _load_rules(db)
    if is_admin:
        _rules_admin(db, rules, staff)

    cases = build_cases(rows)
    if is_admin and cases:
        _team_sheet_import(db, cases, meta, staff, me)
    if not cases:
        st.success('אין אי־שיוכים פתוחים בדוחות שנקלטו.')
        return

    my_employer_ids = {e['id'] for e in my_employers}
    table = []
    for c in cases:
        m = meta.get((c['employer_id'], c['case_key']), {})
        owners, why = responsible_for(c, m, rules or [], referents, staff)
        d = details.get(c['employer_id'], {})
        if not owners and d.get('lyn_owner_name'):
            owner_names = d['lyn_owner_name']
        else:
            owner_names = ', '.join(staff[o] for o in owners) or UNASSIGNED
        email = m.get('contact_email') or _route_email(c['company'], c['fund'])
        c.update(owners=owners, owner_names=owner_names, why=why, email=email, meta=m,
                 status=norm_status(m.get('status')), notes=m.get('notes') or '',
                 agent=d.get('insurance_agent') or '')
        # Referents see cases they are responsible for and all cases of their employers.
        if is_admin or me in owners or c['employer_id'] in my_employer_ids:
            table.append(c)

    # ---- filters ----
    st.markdown('#### סינון')
    f1, f2, f3, f4 = st.columns([1.3, 1, 1, 1.4])
    if is_admin:
        people = ['הכל'] + sorted({c['owner_names'] for c in table})
        who = f1.selectbox('אחראית', people)
    else:
        who = f1.radio('הצגה', ['המקרים שלי', 'כל המעסיקים שלי'], horizontal=True)
    months = sorted({m for c in table for m in c['months']}, reverse=True)
    month = f2.selectbox('חודש משכורת', ['הכל'] + months, format_func=lambda m: m if m == 'הכל' else _month_label(m))
    kinds = sorted({c['error'] for c in table})
    kind = f3.selectbox('סוג שגיאה', ['הכל'] + kinds, format_func=lambda k: k if len(k) < 45 else k[:45] + '…')
    search = f4.text_input('חיפוש מעסיק / עובד / ת״ז').strip().casefold()
    show_closed = st.checkbox('הצג גם מה שבוצע (ירוק)', value=False)

    view = []
    for c in table:
        if is_admin and who != 'הכל' and c['owner_names'] != who:
            continue
        if not is_admin and who == 'המקרים שלי' and me not in c['owners']:
            continue
        if month != 'הכל' and month not in c['months']:
            continue
        if kind != 'הכל' and c['error'] != kind:
            continue
        if not show_closed and c['status'] == DONE:
            continue
        hay = ' '.join([c['employer_name'], c['employer_number'], c['fund']] + [f'{n} {i}' for n, i in c['employees']]).casefold()
        if search and search not in hay:
            continue
        view.append(c)

    if is_admin:
        _count_check(db, rows, cases, view)

    # ---- summary per responsible ----
    if is_admin:
        st.markdown('#### תמונת מצב לפי אחראית')
        summary = defaultdict(lambda: {OPEN: 0, IN_PROGRESS: 0, DONE: 0, 'מעסיקים': set()})
        for c in table:
            s = summary[c['owner_names']]
            s[c['status']] += 1
            if c['status'] != DONE:
                s['מעסיקים'].add(c['employer_id'])
        st.dataframe(pd.DataFrame([{'אחראית': k, CHIPS[OPEN]: v[OPEN], CHIPS[IN_PROGRESS]: v[IN_PROGRESS], CHIPS[DONE]: v[DONE],
                                    'מעסיקים פתוחים': len(v['מעסיקים'])}
                                   for k, v in sorted(summary.items(), key=lambda kv: -(kv[1][OPEN] + kv[1][IN_PROGRESS]))]),
                     hide_index=True, use_container_width=True)
    else:
        mine = [c for c in table if me in c['owners']]
        a, b, c3 = st.columns(3)
        a.metric(CHIPS[OPEN], sum(c['status'] == OPEN for c in mine))
        b.metric(CHIPS[IN_PROGRESS], sum(c['status'] == IN_PROGRESS for c in mine))
        c3.metric(CHIPS[DONE], sum(c['status'] == DONE for c in mine))

    st.markdown(f'#### רשימת מקרים ({len(view)})')
    if not view:
        st.info('אין מקרים שתואמים לסינון.')
        return
    view.sort(key=lambda c: (c['owner_names'], c['employer_name'], c['fund']))

    id_by_name = {name: pid for pid, name in staff.items()}
    assign_options = [''] + list(id_by_name)
    df = pd.DataFrame([{
        'key': f'{c["employer_id"]}|{c["case_key"]}',
        'סטטוס טיפול': c['status'],
        'אחראית': c['owner_names'],
        'שם מעסיק': c['employer_name'],
        'ח.פ / מזהה': c['employer_number'],
        'שם קופה': c['fund'],
        'סטטוס תנועה': c['movement_status'],
        'סוג שגיאה': c['error'],
        'עובדים': '\n'.join(f'{n} — {i}' if n and i else n or i for n, i in c['employees']),
        'מס׳ עובדים': len(c['employees']),
        'חודש משכורת': ', '.join(_month_label(m) for m in c['months']),
        'שם קובץ': c['file'],
        'סוכן ביטוח': c['agent'],
        'דוא״ל לפנייה': c['email'],
        'הערות טיפול': c['notes'],
        'העברה לאחראית': staff.get(c['meta'].get('assignee_id') or '', ''),
        'עודכן': (c['meta'].get('updated_at') or '')[:10],
    } for c in view]).set_index('key')

    st.caption('צבע השורה לפי סטטוס הטיפול: ' + ' · '.join(CHIPS.values()) +
               '. לשינוי הצבע בחרי סטטוס אחר בעמודה "סטטוס טיפול" ולחצי שמירה.')

    def paint(row):
        color = COLORS.get(row['סטטוס טיפול'], '')
        return [f'background-color: {color}' if color else ''] * len(row)

    try:
        shown = df.style.apply(paint, axis=1)
    except Exception:  # pandas styling needs jinja2; the table still works without colours
        shown = df
    edited = st.data_editor(
        shown,
        hide_index=True,
        use_container_width=True,
        key='unmatched_editor',
        disabled=[col for col in df.columns if col not in ('סטטוס טיפול', 'הערות טיפול', 'דוא״ל לפנייה', 'העברה לאחראית')],
        column_config={
            'סטטוס טיפול': st.column_config.SelectboxColumn(options=STATES, required=True, width='small'),
            'הערות טיפול': st.column_config.TextColumn(width='large'),
            'העברה לאחראית': st.column_config.SelectboxColumn(
                options=assign_options, help='השאירי ריק כדי שהאחריות תיקבע לפי הכללים ולפי רפרנטית המעסיק.',
            ),
            'סוג שגיאה': st.column_config.TextColumn(width='medium'),
            'עובדים': st.column_config.TextColumn(width='medium'),
        },
    )

    changed = [k for k in df.index if any(str(df.at[k, col]) != str(edited.at[k, col])
                                           for col in ('סטטוס טיפול', 'הערות טיפול', 'דוא״ל לפנייה', 'העברה לאחראית'))]
    s1, s2 = st.columns([1, 3])
    if s1.button(f'שמירת שינויים ({len(changed)})', type='primary', disabled=not changed):
        by_key = {f'{c["employer_id"]}|{c["case_key"]}': c for c in view}
        payload = []
        for k in changed:
            c = by_key[k]
            default_email = _route_email(c['company'], c['fund'])
            email = str(edited.at[k, 'דוא״ל לפנייה'] or '').strip()
            payload.append({
                'employer_id': c['employer_id'], 'case_key': c['case_key'],
                'status': edited.at[k, 'סטטוס טיפול'], 'notes': edited.at[k, 'הערות טיפול'] or '',
                'contact_email': email if email and email != default_email else None,
                'assignee_id': id_by_name.get(edited.at[k, 'העברה לאחראית'] or ''),
                'updated_by': me, 'updated_at': _now(),
            })
        try:
            db.table('lyn_feedback_cases').upsert(payload, on_conflict='employer_id,case_key').execute()
            st.success('השינויים נשמרו.')
            st.rerun()
        except Exception as ex:
            st.error(f'השמירה נכשלה. ייתכן שעדכון מסד הנתונים לא הותקן. ({ex})')
    export = edited.reset_index(drop=True).drop(columns=['העברה לאחראית'])
    s2.download_button('ייצוא לאקסל (CSV)', export.to_csv(index=False).encode('utf-8-sig'), 'unmatched.csv', 'text/csv')

    # ---- single case: details and draft ----
    st.divider()
    st.markdown('#### טיפול במקרה')
    labels = {f'{c["employer_id"]}|{c["case_key"]}': c for c in view}
    chosen = st.selectbox('בחירת מקרה', list(labels),
                          format_func=lambda k: f'{labels[k]["employer_name"]} | {labels[k]["fund"]} | {len(labels[k]["employees"])} עובדים | {labels[k]["owner_names"]}',
                          key='unmatched_case_pick')
    c = labels[chosen]
    st.caption(f'אחריות: {c["owner_names"]} ({c["why"]})')
    with st.expander('שורות המקור מהדוח'):
        st.dataframe(pd.DataFrame([r['payload'] for r in c['rows']]), hide_index=True, use_container_width=True)
    _draft(c, c['email'])
    def set_status(status: str) -> None:
        try:
            db.table('lyn_feedback_cases').upsert({
                'employer_id': c['employer_id'], 'case_key': c['case_key'], 'status': status,
                'notes': c['notes'], 'assignee_id': c['meta'].get('assignee_id'), 'contact_email': c['meta'].get('contact_email'),
                'updated_by': me, 'updated_at': _now(),
            }, on_conflict='employer_id,case_key').execute()
            st.rerun()
        except Exception as ex:
            st.error(f'השמירה נכשלה: {ex}')

    b1, b2, b3 = st.columns(3)
    if b1.button('🟠 סימון בטיפול', key='unmatched_mark_progress', disabled=c['status'] == IN_PROGRESS):
        set_status(IN_PROGRESS)
    if b2.button('🟢 סימון בוצע', key='unmatched_mark_done', disabled=c['status'] == DONE):
        set_status(DONE)
    if b3.button('⚪ החזרה לפתוח', key='unmatched_mark_open', disabled=c['status'] == OPEN):
        set_status(OPEN)
