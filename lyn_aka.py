"""Loss of work capacity (א.כ.ע) rates from the response reports, and alerts for referents.

- aka_rates_for: the latest AKA rate the insurer reported per employee / fund / policy,
  read from the imported response reports (lyn_feedback_rows). The file fixer uses it to
  correct the AKA contribution before the file is sent.
- save_aka_alerts: each correction made while fixing a file is saved as an alert.
- aka_alerts_banner: referents see new alerts for their employers on every page.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import streamlit as st

from lyn_feedback import AKA_CURRENT, AKA_DATE, AKA_FUTURE, AKA_REASON, FUND, POLICY, pages

EMPLOYEE = 'מספר מזהה עובד'
KIND = 'סוג הפרשה'


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def aka_rates_for(db, employer_id: str) -> list[dict]:
    """Latest reported AKA rate per (employee, fund, policy) for one employer."""
    batch_rows = pages(db.table('lyn_feedback_batches').select('id,created_at,filename').eq('complete', True), 'id')
    batches = {b['id']: b['created_at'] for b in batch_rows}
    names = {b['id']: b.get('filename') for b in batch_rows}
    rows = pages(db.table('lyn_feedback_rows').select('row_key,batch_id,salary_month,kind,payload')
                 .eq('employer_id', employer_id).eq('kind', 'movement'), 'row_key')
    latest: dict[tuple, tuple] = {}
    for r in rows:
        p = r.get('payload') or {}
        if 'א.כ.ע' not in str(p.get(KIND) or '') or r.get('batch_id') not in batches:
            continue
        current, future = _num(p.get(AKA_CURRENT)), _num(p.get(AKA_FUTURE))
        if not (current and current > 0) and not (future and future > 0):
            continue  # e.g. "תום הסכם מפעלי" – no rate to apply
        key = (str(p.get(EMPLOYEE) or ''), str(p.get(FUND) or ''), str(p.get(POLICY) or ''))
        order = (batches[r['batch_id']], r.get('salary_month') or '')
        if key not in latest or order > latest[key][0]:
            latest[key] = (order, r, p)
    out = []
    for (employee, fund, policy), (_, r, p) in latest.items():
        reason = str(p.get(AKA_REASON) or '')
        out.append({
            'employee_id': employee, 'fund_code': fund, 'policy': policy,
            'current_rate': p.get(AKA_CURRENT), 'future_rate': p.get(AKA_FUTURE),
            'future_date': str(p.get(AKA_DATE) or '')[:10], 'reason': reason,
            'report': names.get(r['batch_id']) or 'דוח מענים',
            # End of a collective agreement can change the rate a lot: alert only, a person decides.
            'fix': 'תום הסכם' not in reason,
        })
    return out


def save_aka_alerts(db, profile: dict, employer: dict, corrections: list[dict], file_name: str) -> int:
    rows = []
    for c in corrections or []:
        month = str(c.get('חודש שכר') or '')
        rows.append(dict(
            employer_id=employer['id'],
            salary_month=f'{month[3:7]}-{month[:2]}-01' if len(month) == 7 else None,
            employee_id=c.get('ת.ז'), employee_name=c.get('עובד'),
            fund_name=c.get('קופה'), fund_code=c.get('קוד קופה'),
            old_rate=c.get('שיעור בקובץ'), new_rate=c.get('שיעור נכון'),
            old_amount=c.get('סכום לפני'), new_amount=c.get('סכום אחרי'),
            status=c.get('סטטוס') or '', source=c.get('מקור'), reason=c.get('סיבה'),
            file_name=file_name, created_by=profile['id'],
        ))
    if not rows:
        return 0
    db.table('lyn_aka_alerts').upsert(
        rows, on_conflict='employer_id,salary_month,employee_id,fund_code,new_rate').execute()
    return len(rows)


def aka_alerts_banner(profile: dict, db, employers: list[dict]) -> None:
    """New AKA corrections for the user's employers, with 'mark as handled'."""
    if profile.get('role') not in ('admin', 'referent') or not employers:
        return
    names = {e['id']: e['name'] for e in employers}
    try:
        open_rows = []
        ids = list(names)
        for i in range(0, len(ids), 100):
            open_rows += (db.table('lyn_aka_alerts').select('*').in_('employer_id', ids[i:i + 100])
                          .is_('seen_at', 'null').order('created_at', desc=True).limit(500).execute().data or [])
    except Exception:
        return  # table not installed yet (migrations/2026-12-aka-alerts.sql)
    if not open_rows:
        return
    employers_count = len({r['employer_id'] for r in open_rows})
    with st.expander(f'⚠️ {len(open_rows)} תיקוני אובדן כושר עבודה חדשים אצל {employers_count} מעסיקים', expanded=False):
        st.caption('בתיקון הקבצים שיעור אובדן הכושר עודכן לפי דוח המענים, כי החשבות שלחה שיעור ישן. '
                   'כדאי לעדכן את החשבות בשיעור הנכון, כדי שבחודש הבא הקובץ יגיע תקין.')
        table = pd.DataFrame([{
            'מעסיק': names.get(r['employer_id'], ''),
            'עובד': r.get('employee_name'), 'ת.ז': r.get('employee_id'),
            'חודש שכר': (r.get('salary_month') or '')[5:7] + '/' + (r.get('salary_month') or '')[:4],
            'קופה': r.get('fund_name'), 'שיעור בקובץ': r.get('old_rate'), 'שיעור נכון': r.get('new_rate'),
            'סכום לפני': r.get('old_amount'), 'סכום אחרי': r.get('new_amount'),
            'סטטוס': r.get('status'), 'סיבה': r.get('reason'),
        } for r in open_rows])
        st.dataframe(table, hide_index=True, use_container_width=True)
        options = {f"{names.get(e, '')}": e for e in sorted({r['employer_id'] for r in open_rows}, key=lambda x: names.get(x, ''))}
        chosen = st.multiselect('מעסיקים שהחשבות שלהם עודכנה', list(options), key='aka_alerts_done')
        if st.button('סימון כטופל', key='aka_alerts_mark', disabled=not chosen):
            now = datetime.now(timezone.utc).isoformat()
            for label in chosen:
                (db.table('lyn_aka_alerts').update({'seen_by': profile['id'], 'seen_at': now})
                 .eq('employer_id', options[label]).is_('seen_at', 'null').execute())
            st.success('סומן כטופל.')
            st.rerun()
