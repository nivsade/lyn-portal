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

import hashlib
import io
import re
from datetime import date

from openpyxl import load_workbook

from lyn_feedback import CASE, ERROR, FILE, FUND, ID, STATUS, digest, load, load_history, norm, pages
from lyn_employer_match import (CREATE, NO_LINK, SUGGEST_FROM, add_alias, clean_name, label,
                                 load_aliases, merge_screen, name_map, number_map, suggest)
from lyn_names import display_name
from lyn_unmatched import insurer_of, product_of, route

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


def route_for(company: str, fund_name: str, error: str = '') -> tuple[str, str]:
    """Collection address for a case: institution from the company/fund name, product from the fund name."""
    insurer = insurer_of(company) or insurer_of(fund_name)
    return route(insurer, product_of(fund_name or ''), error)


def _route_email(company: str, fund_name: str, error: str = '') -> str:
    return route_for(company, fund_name, error)[0]


def _month_label(iso: str | None) -> str:
    return f'{iso[5:7]}/{iso[:4]}' if iso else ''


def _prev_month(iso: str | None) -> str | None:
    if not iso:
        return None
    d = date.fromisoformat(iso[:10])
    return date(d.year - (d.month == 1), 12 if d.month == 1 else d.month - 1, 1).isoformat()


def salary_month(r: dict) -> str | None:
    """Salary month of a row. Team-sheet rows often have only the reporting month,
    and salary is usually the month before it."""
    p = r.get('payload') or {}
    if p.get('_source') == TEAM_SOURCE and not _sheet_month(p.get('חודש משכורת')):
        return _prev_month(_sheet_month(p.get('חודש דיווח'))) or r.get('salary_month')
    return r.get('salary_month')


def case_key(employer_id: str, p: dict) -> str:
    return 'g2:' + digest([employer_id, p.get(FUND) or p.get('שם קופה'), p.get(ERROR) or p.get(STATUS), p.get(FILE)])


def build_cases(rows: list[dict]) -> list[dict]:
    """Group open movement errors into cases, one per employer/fund/error/file."""
    groups = defaultdict(list)
    for r in rows:
        if r['kind'] != 'movement' or absorbed(r['payload'].get(STATUS)):
            continue
        p = r['payload']
        key = case_key(r['employer_id'], p)
        groups[(r['employer_id'], key)].append(r)
    cases = []
    for (eid, key), items in groups.items():
        p = items[0]['payload']
        months = sorted({m for m in map(salary_month, items) if m})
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
    per_person = defaultdict(set)
    for r in case.get('rows') or []:
        pl = r['payload']
        name = ' '.join(x for x in [str(pl.get('שם פרטי') or '').strip(), str(pl.get('שם משפחה') or '').strip()] if x)
        m = salary_month(r)
        if m:
            per_person[(name, str(pl.get('מספר מזהה עובד') or '').strip())].add(m)
    def month_of(key):
        ms = sorted(per_person.get(key) or [])
        return ', '.join(_month_label(m).replace('/', '') for m in ms) if ms else (months or '[להשלמה]')
    people = '\n'.join(f'חודש שכר {month_of((name, ident))} {name} {ident}'.strip() for name, ident in case['employees'])
    if is_43:
        body = f'היי,\n\nמדוע לא שויך?\n\n{people}\n\n{case["file"]}'
    else:
        body = (f'היי,\n\nמעסיק: {case["employer_name"]} | ח.פ.: {hp}\nקופה: {case["fund"]}\n'
                f'שגיאה: {case["error"]}\n\n{people}\n\nקובץ: {case["file"]}\n\n'
                'נבקש לבדוק מדוע הרשומה לא נקלטה ומה נדרש לתיקון.')
    if case.get('meta', {}).get('contact_email'):
        st.caption('כתובת שהוזנה ידנית במקרה הזה.')
    else:
        st.caption('כתובת: ' + route_for(case['company'], case['fund'], case['error'])[1])
    email = st.text_input('אל', email or '', placeholder='לא ידועה כתובת – יש להשלים',
                          key='unmatched_draft_to_' + case['case_key']).strip()
    st.text_input('נושא', subject, key='unmatched_draft_subject_' + case['case_key'])
    st.text_area('תוכן', body, height=220, key='unmatched_draft_body_' + case['case_key'])
    if email:
        to = ','.join(x.strip() for x in email.replace(';', ',').split(',') if x.strip())
        st.link_button('פתיחת הטיוטה בתוכנת המייל', f'mailto:{quote(to, safe="@,")}?subject={quote(subject)}&body={quote(body)}')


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
            if col_hp is None:
                continue
            col_notes, col_owner = cols.get('הערות טיפול'), cols.get('אחראית')
            col_emp = next((i for n, i in cols.items() if 'עובד' in n and 'ז' in n), None)
            for row in ws.iter_rows(min_row=header_row + 1):
                hp = norm(row[col_hp].value)
                files = [f.strip() for f in str(row[col_file].value or '').split('|') if f.strip()] if col_file is not None else []
                if not hp:
                    continue
                emp_text = str(row[col_emp].value or '') if col_emp is not None else ''
                raw_values = {n: row[i].value for n, i in cols.items() if i < len(row)}
                out.append({
                    'raw': raw_values,
                    'emp_text': emp_text,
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


def match_team_sheet(sheet_rows: list[dict], cases: list[dict], ids_by_number: dict | None = None) -> tuple[dict, list[dict]]:
    """Map case -> merged sheet info. A case split over several sheet rows keeps the least advanced status.
    ids_by_number lets a sheet number find the employer through its other numbers (card, aliases)."""
    by_file, by_eid = defaultdict(list), defaultdict(list)
    for c in cases:
        by_file[(norm(c['employer_number']), c['file'])].append(c)
        by_eid[(c['employer_id'], c['file'])].append(c)
    order = {OPEN: 0, IN_PROGRESS: 1, DONE: 2}
    matched, missing = {}, []
    for r in sheet_rows:
        found = []
        for f in r['files'] or ['']:
            candidates = list(by_file.get((r['employer_number'], f), []))
            for eid in (ids_by_number or {}).get(r['employer_number'], ()):
                candidates += [c for c in by_eid.get((eid, f), []) if c not in candidates]
            narrowed = [c for c in candidates if r['ids'] & {norm(i) for _, i in c['employees']}]
            if not f:
                # Rows without a file name only match cases from the same table row type: same employees and error.
                error = _sheet_text(r.get('raw', {}).get('סוג שגיאה'))
                narrowed = [c for c in narrowed if not error or c['error'] == error]
                found += narrowed
                continue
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


TEAM_SOURCE = 'team_sheet'


def _sheet_month(value) -> str | None:
    if value is None or value == '':
        return None
    if hasattr(value, 'year') and hasattr(value, 'month'):
        return date(value.year, value.month, 1).isoformat()
    m = re.search(r'(0?[1-9]|1[0-2])\s*/\s*(20\d{2})', str(value))
    if m:
        return date(int(m.group(2)), int(m.group(1)), 1).isoformat()
    return None


def _sheet_text(value) -> str:
    if value is None:
        return ''
    if hasattr(value, 'strftime'):
        return value.strftime('%m/%Y')
    return str(value).strip()


def _sheet_people(text: str) -> list[tuple[str, str, str]]:
    """'שם פרטי שם משפחה — ת"ז' per line -> (first, last, id)."""
    people = []
    for line in str(text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        name, _, ident = line.rpartition('—') if '—' in line else (line, '', '')
        name = name.strip() or line
        first, _, last = name.partition(' ')
        people.append((first, last, ident.strip()))
    return people or [('', '', '')]


def team_rows_to_feedback(sheet_row: dict, employer_id: str, batch_id: str) -> list[dict]:
    """Turn a team-sheet row that is not in any loaded report into report-like rows, one per employee."""
    raw = sheet_row['raw']
    get = lambda *names: next((raw.get(n) for n in names if raw.get(n) not in (None, '')), None)
    month = _sheet_month(get('חודש משכורת')) or _prev_month(_sheet_month(get('חודש דיווח')))
    out = []
    for first, last, ident in _sheet_people(sheet_row['emp_text']):
        payload = {
            ID: sheet_row['employer_number'],
            'שם מעסיק': sheet_row['employer'],
            'שם חברה מנהלת': _sheet_text(get('שם קופה')),
            'שם קופה': _sheet_text(get('שם קופה')),
            'סוג קופה': _sheet_text(get('סוג קופה')),
            STATUS: _sheet_text(get('סטטוס תנועה נוכחי')) or 'מטבלת הצוות',
            ERROR: _sheet_text(get('סוג שגיאה')),
            'פירוט שגיאה': _sheet_text(get('פירוט שגיאה / שדה חסר', 'פירוט שגיאה')),
            'מספר מזהה עובד': norm(ident) if ident.isdigit() else ident,
            'שם פרטי': first, 'שם משפחה': last,
            FILE: ' | '.join(sheet_row['files']),
            'חודש דיווח': _sheet_text(get('חודש דיווח')),
            'חודש משכורת': _sheet_text(get('חודש משכורת')),
            'סוכן ביטוח': _sheet_text(get('סוכן ביטוח')),
            '_source': TEAM_SOURCE,
            '_line': sheet_row['line'],
        }
        key = digest([sheet_row['employer_number'], payload[FILE], payload['מספר מזהה עובד'], payload[ERROR], payload['שם קופה'],
                      payload['חודש דיווח'], payload['חודש משכורת']])[:24]
        out.append({'batch_id': batch_id, 'employer_id': employer_id, 'kind': 'movement',
                    'row_key': f'team:{key}', 'salary_month': month, 'payload': payload})
    return out


def drop_replaced_team_rows(rows: list[dict]) -> list[dict]:
    """A team-sheet row disappears once a clearing-house report has the same movement (absorbed or not)."""
    real = set()
    for r in rows:
        p = r['payload']
        if p.get('_source') != TEAM_SOURCE:
            real.add((r['employer_id'], p.get(FILE), norm(p.get('מספר מזהה עובד'))))
    kept = []
    for r in rows:
        p = r['payload']
        if p.get('_source') == TEAM_SOURCE:
            files = [f.strip() for f in str(p.get(FILE) or '').split('|') if f.strip()]
            if any((r['employer_id'], f, norm(p.get('מספר מזהה עובד'))) in real for f in files):
                continue
        kept.append(r)
    return kept


def _employer_map(db) -> dict[str, set]:
    return number_map(db)


def _team_sheet_import(db, cases: list[dict], meta: dict, staff: dict[str, str], me: str) -> None:
    with st.expander('🔄 סנכרון טבלת אי־השיוכים של הצוות (מנהל)'):
        st.caption('מורידים את הטבלה מ-Google Sheets כקובץ Excel (קובץ > הורדה > Microsoft Excel) ומעלים כאן. '
                   'ירוק = טופל (לא נכנס, ומקרה קיים מסומן "בוצע"). צהוב/כתום/אדום = בטיפול, עם ההערה מהטבלה. ללא צבע = פתוח. '
                   'שורות שכבר קיימות בדוחות המסלקה מתעדכנות; שורות שאינן בדוחות נוספות כמקרים חדשים. '
                   'אפשר לסנכרן שוב בכל פעם שהטבלה מתעדכנת.')
        f = st.file_uploader('טבלת אי־שיוכים (XLSX)', type=['xlsx'], key='team_sheet_upload')
        if not f:
            return
        raw_file = f.getvalue()
        try:
            sheet_rows = read_team_sheet(raw_file)
        except Exception as ex:
            st.error(f'לא ניתן לקרוא את הקובץ: {ex}')
            return
        aliases = load_aliases(db)
        if aliases is None:
            st.warning('לפני הסנכרון צריך להריץ ב-Supabase את migrations/2026-12-employer-aliases.sql '
                       '(שמות ומספרים נוספים של מעסיק).')
            return
        employers = pages(db.table('employers').select('id,name,employer_number,active'), 'id')
        mapping = number_map(db, aliases)
        names = name_map(employers, aliases)
        matched, missing = match_team_sheet(sheet_rows, cases, mapping)
        new_rows = [r for r in missing if r['status'] != DONE]
        green_skipped = len(missing) - len(new_rows)
        # Employers the sheet names by a number the portal does not know: same cleaned name -> same employer.
        resolved, unknown = {}, {}
        for r in new_rows:
            k = r['employer_number']
            if mapping.get(k) or k in resolved or k in unknown:
                continue
            by_name = names.get(clean_name(r['employer']), set())
            if len(by_name) == 1:
                resolved[k] = next(iter(by_name))
            else:
                unknown[k] = r['employer']
        ambiguous = {r['employer_number']: r['employer'] for r in new_rows if len(mapping.get(r['employer_number'], ())) > 1}
        counts = defaultdict(int)
        for m in matched.values():
            counts[m['status']] += 1
        new_counts = defaultdict(int)
        for r in new_rows:
            new_counts[r['status']] += 1
        st.markdown(
            f"- שורות בטבלה: **{len(sheet_rows)}**\n"
            f"- קיימות בפורטל ויתעדכנו: **{len(matched)}** מקרים ({CHIPS[DONE]} {counts[DONE]} · {CHIPS[IN_PROGRESS]} {counts[IN_PROGRESS]} · {CHIPS[OPEN]} {counts[OPEN]})\n"
            f"- חדשות שייכנסו: **{len(new_rows)}** שורות ({CHIPS[IN_PROGRESS]} {new_counts[IN_PROGRESS]} · {CHIPS[OPEN]} {new_counts[OPEN]})\n"
            f"- ירוקות שלא קיימות בפורטל ולא ייכנסו: **{green_skipped}**")
        if resolved:
            st.caption(f'{len(resolved)} מעסיקים מהטבלה זוהו לפי השם (הח.פ בטבלה שונה מזה שבפורטל), והח.פ יישמר אצלם כמספר נוסף.')
        choice = {}
        if unknown:
            st.warning(f'{len(unknown)} מעסיקים מהטבלה לא נמצאו בפורטל לפי ח.פ או שם. '
                       'בחר לכל אחד לאיזה מעסיק קיים הוא שייך. ח.פ שתשייך יישמר אצל המעסיק כמספר נוסף, '
                       'כך שבפעם הבאה הוא יזוהה לבד. מעסיק חדש נוצר רק אם תבחר "ליצור מעסיק חדש".')
            targets = sorted(employers, key=lambda e: clean_name(e.get('name')))
            labels = {label(e): e for e in targets}
            rows_per = defaultdict(int)
            for r in new_rows:
                rows_per[r['employer_number']] += 1
            data = []
            for k, n in sorted(unknown.items(), key=lambda kv: clean_name(kv[1])):
                best, score = suggest(n, k, targets, aliases)
                data.append({'ח.פ בטבלה': k, 'מעסיק בטבלה': n, 'שורות': rows_per[k],
                             'לשייך אל': label(best) if best and score >= SUGGEST_FROM else NO_LINK,
                             'התאמה': f'{round(score * 100)}%' if best else ''})
            edited = st.data_editor(
                pd.DataFrame(data).set_index('ח.פ בטבלה'), key='team_sheet_link', use_container_width=True,
                disabled=['מעסיק בטבלה', 'שורות', 'התאמה'],
                column_config={'לשייך אל': st.column_config.SelectboxColumn(
                    'לשייך אל', options=[NO_LINK, CREATE] + list(labels), required=True, width='large')})
            for k, row in edited.iterrows():
                choice[k] = labels.get(row['לשייך אל']) or row['לשייך אל']
            skipped = sum(rows_per[k] for k, v in choice.items() if v == NO_LINK)
            if skipped:
                st.caption(f'{skipped} שורות של מעסיקים שלא שויכו לא ייכנסו בסנכרון הזה.')
        if ambiguous:
            st.warning('מספר מעסיק שמופיע אצל יותר ממעסיק אחד בפורטל; השורות שלו לא ייכנסו עד תיקון הכפילות: ' + ', '.join(sorted(ambiguous.values())))
        if not (matched or new_rows) or not st.button('אישור סנכרון', type='primary', key='team_sheet_confirm'):
            return
        id_by_name = {name: pid for pid, name in staff.items()}
        order = {OPEN: 0, IN_PROGRESS: 1, DONE: 2}
        try:
            # 1. employers named by another number/name: remember it; new employers only when asked
            for k, eid in resolved.items():
                add_alias(db, eid, k, None, me)
            for k, target in choice.items():
                if target == NO_LINK:
                    continue
                if target == CREATE:
                    db.table('employers').insert(dict(name=unknown[k] or k, employer_number=k, active=True)).execute()
                else:
                    add_alias(db, target['id'], k, unknown[k], me)
            if resolved or choice:
                mapping = number_map(db)
            # 2. team rows that are in no report -> report-like rows in their own batch
            batch_id = 'team-' + hashlib.sha256(raw_file).hexdigest()
            synthetic, by_line, by_key = [], {}, {}
            for r in new_rows:
                ids = mapping.get(r['employer_number'], set())
                if len(ids) != 1:
                    continue
                by_line[r['line']] = r
                for row in team_rows_to_feedback(r, next(iter(ids)), batch_id):
                    # the same employee can appear twice in the sheet; the database takes one row per key
                    first = by_key.get(row['row_key'])
                    if first:
                        first['payload'].setdefault('_lines', [first['payload']['_line']]).append(r['line'])
                        continue
                    by_key[row['row_key']] = row
                    synthetic.append(row)
            if synthetic:
                db.table('lyn_feedback_batches').upsert(dict(id=batch_id, filename=f'טבלת הצוות: {f.name}', uploaded_by=me, complete=False)).execute()
                for i in range(0, len(synthetic), 200):
                    db.table('lyn_feedback_rows').upsert(synthetic[i:i + 200]).execute()
                db.table('lyn_feedback_batches').update({'complete': True}).eq('id', batch_id).execute()
            # 3. colour, note, responsible and e-mail for every case
            updates = {}
            for (eid, key), m in matched.items():
                updates[(eid, key)] = {'status': m['status'], 'notes': m['notes'], 'owner': m['owner'], 'email': ''}
            for c in build_cases(synthetic):
                for row in c['rows']:
                    for line in row['payload'].get('_lines') or [row['payload'].get('_line')]:
                        sr = by_line.get(line)
                        if not sr:
                            continue
                        u = updates.setdefault((c['employer_id'], c['case_key']), {'status': sr['status'], 'notes': [], 'owner': sr['owner'], 'email': ''})
                        if order[sr['status']] < order[u['status']]:
                            u['status'] = sr['status']
                        if sr['notes'] and sr['notes'] not in u['notes']:
                            u['notes'].append(sr['notes'])
                        u['owner'] = u['owner'] or sr['owner']
                        u['email'] = u['email'] or _sheet_text(sr['raw'].get('דוא״ל חברה מנהלת'))
            payload = []
            for (eid, key), u in updates.items():
                old = meta.get((eid, key), {})
                payload.append({
                    'employer_id': eid, 'case_key': key, 'status': u['status'],
                    'notes': '\n'.join(u['notes']) or old.get('notes') or '',
                    'assignee_id': id_by_name.get(u['owner']) or old.get('assignee_id'),
                    'contact_email': u['email'] or old.get('contact_email'),
                    'updated_by': me, 'updated_at': _now(),
                })
            for i in range(0, len(payload), 200):
                db.table('lyn_feedback_cases').upsert(payload[i:i + 200], on_conflict='employer_id,case_key').execute()
            st.success(f'הסנכרון הושלם: {len(matched)} מקרים עודכנו, {len(synthetic)} שורות עובדים חדשות נוספו.')
            st.rerun()
        except Exception as ex:
            st.error(f'הסנכרון נכשל: {ex}')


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
        months = sorted({m for m in map(salary_month, open_rows) if m})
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


def case_timeline(history: dict) -> dict:
    """When each case was first seen in a report, and when a later report showed all
    of its rows absorbed. (employer_id, case_key) -> {'opened': iso, 'absorbed': iso | None}."""
    out = {}
    for obs in history.values():
        for i, (when, r) in enumerate(obs):
            if r['kind'] != 'movement' or absorbed(r['payload'].get(STATUS)):
                continue
            k = (r['employer_id'], case_key(r['employer_id'], r['payload']))
            t = out.setdefault(k, {'opened': when, 'absorbed': '', 'open_rows': 0,
                                   'error': r['payload'].get(ERROR) or r['payload'].get(STATUS) or ''})
            t['opened'] = min(t['opened'], when)
            if i == len(obs) - 1:
                t['open_rows'] += 1
            else:
                later = next((w for w, x in obs[i + 1:] if x['kind'] == 'movement' and absorbed(x['payload'].get(STATUS))), None)
                if later is None:
                    t['open_rows'] += 1
                else:
                    t['absorbed'] = max(t['absorbed'], later)
    for t in out.values():
        if t['open_rows'] or not t['absorbed']:
            t['absorbed'] = None
    return out


def collect_cases(db) -> dict:
    """Every case with its responsible people, status and dates. Shared by the board and the weekly status."""
    staff = _staff(db)
    # Every employer, active or not: an unabsorbed contribution still needs handling.
    all_employers = pages(db.table('employers').select('id,name,employer_number,active'), 'id')
    all_ids = [e['id'] for e in all_employers]
    rows, history = load_history(db, all_ids)
    meta = _load_cases_meta(db, all_ids)
    referents = _referents_by_employer(db, all_ids, staff)
    details = _details(db, all_ids)
    rules = _load_rules(db)
    rows = drop_replaced_team_rows(rows)
    cases = build_cases(rows)
    timeline = case_timeline(history)
    portal = {e['id']: e for e in all_employers}
    for c in cases:
        # Show the employer as the portal knows it, not as the report or sheet spelled it.
        e = portal.get(c['employer_id']) or {}
        c['employer_name'] = e.get('name') or c['employer_name']
        c['employer_number'] = e.get('employer_number') or c['employer_number']
        m = meta.get((c['employer_id'], c['case_key']), {})
        owners, why = responsible_for(c, m, rules or [], referents, staff)
        d = details.get(c['employer_id'], {})
        if not owners and d.get('lyn_owner_name'):
            owner_names = d['lyn_owner_name']
        else:
            owner_names = ', '.join(staff[o] for o in owners) or UNASSIGNED
        email = m.get('contact_email') or _route_email(c['company'], c['fund'], c['error'])
        status = norm_status(m.get('status'))
        t = timeline.get((c['employer_id'], c['case_key']), {})
        c.update(owners=owners, owner_names=owner_names, why=why, email=email, meta=m,
                 status=status, notes=m.get('notes') or '',
                 opened_at=(t.get('opened') or m.get('created_at') or '')[:10] or None,
                 closed_at=(m.get('updated_at') or '')[:10] or None if status == DONE else None,
                 agent=d.get('insurance_agent') or c['rows'][0]['payload'].get('סוכן ביטוח') or '')
    # Cases that left the list because a later report showed them absorbed.
    live = {(c['employer_id'], c['case_key']) for c in cases}
    gone = []
    for k, t in timeline.items():
        if k in live or not t.get('absorbed'):
            continue
        m = meta.get(k, {})
        owners, _ = responsible_for({'employer_id': k[0], 'error': t.get('error') or ''}, m, rules or [], referents, staff)
        gone.append({'employer_id': k[0], 'case_key': k[1], 'owners': owners,
                     'opened_at': t['opened'][:10], 'closed_at': t['absorbed'][:10], 'status': DONE})
    return dict(staff=staff, all_employers=all_employers, rows=rows, cases=cases, meta=meta,
                rules=rules, gone=gone)


def visible_cases(profile: dict, cases: list[dict], my_employer_ids: set) -> list[dict]:
    """Referents see cases they are responsible for and all cases of their employers."""
    me = profile['id']
    if profile.get('role') == 'admin':
        return list(cases)
    return [c for c in cases if me in c['owners'] or c['employer_id'] in my_employer_ids]


def unmatched_board(profile: dict, db, my_employers: list[dict]) -> None:
    if profile.get('role') not in ('admin', 'referent') or not profile.get('active'):
        st.error('אין הרשאה.')
        return
    st.title('אי־שיוכים')
    st.caption('המקרים נבנים מדוחות ההיזונים שנקלטו מהמסלקה. מקרה נעלם מהרשימה כשדוח חדש מראה שהרשומה נקלטה.')
    is_admin = profile['role'] == 'admin'
    me = profile['id']

    try:
        data = collect_cases(db)
    except Exception as ex:
        st.error(f'טעינת אי־השיוכים נכשלה. יש לוודא שעדכוני מסד הנתונים הותקנו. ({ex})')
        return
    staff, rows, cases, meta, rules = data['staff'], data['rows'], data['cases'], data['meta'], data['rules']
    if is_admin:
        _rules_admin(db, rules, staff)
        _team_sheet_import(db, cases, meta, staff, me)
        merge_screen(db, me)
    if not cases:
        st.success('אין אי־שיוכים פתוחים בדוחות שנקלטו.')
        return

    my_employer_ids = {e['id'] for e in my_employers}
    table = visible_cases(profile, cases, my_employer_ids)

    # Opened from the weekly status (or a link): only the chosen cases, and only those this user may see.
    preset = st.session_state.get('unmatched_preset')
    if preset:
        keys = set(preset.get('keys') or [])
        allowed = [c for c in table if f'{c["employer_id"]}|{c["case_key"]}' in keys]
        p1, p2 = st.columns([4, 1])
        p1.info(f'מוצגים {len(allowed)} מקרים: {preset.get("label") or ""}')
        if p2.button('הצגת כל המקרים', key='unmatched_preset_clear'):
            st.session_state.pop('unmatched_preset', None)
            st.rerun()
        table = allowed

    # ---- filters ----
    st.markdown('#### סינון')
    f1, f2, f3, f4 = st.columns([1.3, 1, 1, 1.4])
    if is_admin:
        people = ['הכל'] + sorted({c['owner_names'] for c in table})
        who = f1.selectbox('אחראית', people)
    else:
        who = f1.radio('הצגה', ['המקרים שלי', 'כל המעסיקים שלי'], horizontal=True, index=1 if preset else 0)
    months = sorted({m for c in table for m in c['months']}, reverse=True)
    month = f2.selectbox('חודש משכורת', ['הכל'] + months, format_func=lambda m: m if m == 'הכל' else _month_label(m))
    kinds = sorted({c['error'] for c in table})
    kind = f3.selectbox('סוג שגיאה', ['הכל'] + kinds, format_func=lambda k: k if len(k) < 45 else k[:45] + '…')
    search = f4.text_input('חיפוש מעסיק / עובד / ת״ז').strip().casefold()
    show_closed = st.checkbox('הצג גם מה שבוצע (ירוק)', value=bool(preset))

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
            default_email = _route_email(c['company'], c['fund'], c['error'])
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
