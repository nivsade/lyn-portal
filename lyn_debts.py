"""Past debts per employer and insurance company (חובות עבר)."""
from datetime import datetime, timezone

import pandas as pd
import streamlit as st

COMPANIES = ['הראל', 'מגדל', 'כלל', 'הפניקס', 'מנורה מבטחים', 'אלטשולר שחם', 'מיטב', 'מור',
             'אנליסט', 'אינפיניטי', 'ילין לפידות', 'הכשרה', 'איילון', 'פסגות']
STATUSES = ['', 'אין חוב', 'יש חוב', 'נשלח למעסיק', 'בהסדר', 'שולם']


def _date(v):
    return None if v is None or v == '' or (isinstance(v, float) and pd.isna(v)) or pd.isna(v) else pd.Timestamp(v).date()


def debts_tab(profile, db, employer_id):
    st.caption('חוב לכל חברת ביטוח: סכום, סטטוס, מתי עודכן ומתי נשלח. ממלאים בטבלה ולוחצים שמירה. אפשר להוסיף שורה לחברה שלא ברשימה.')
    try:
        saved = db.table('lyn_debts').select('*').eq('employer_id', employer_id).execute().data or []
    except Exception:
        st.warning('טבלת חובות העבר עדיין לא הותקנה. יש להריץ ב-Supabase את migrations/2026-12-debts.sql.')
        return
    by_company = {r['insurance_company']: r for r in saved}
    companies = COMPANIES + [c for c in by_company if c not in COMPANIES]
    df = pd.DataFrame([{
        'חברת ביטוח': c,
        'סכום חוב (₪)': by_company.get(c, {}).get('amount'),
        'סטטוס': by_company.get(c, {}).get('status') or '',
        'עודכן בתאריך': _date(by_company.get(c, {}).get('updated_on')),
        'נשלח בתאריך': _date(by_company.get(c, {}).get('sent_on')),
        'הערות': by_company.get(c, {}).get('notes') or '',
    } for c in companies])
    total = sum(float(r.get('amount') or 0) for r in saved)
    open_count = sum(1 for r in saved if float(r.get('amount') or 0) > 0 and r.get('status') != 'שולם')
    a, b = st.columns(2)
    a.metric('סה״כ חוב', f'₪{total:,.0f}')
    b.metric('חברות עם חוב פתוח', open_count)
    edited = st.data_editor(
        df, hide_index=True, use_container_width=True, num_rows='dynamic', key=f'debts_{employer_id}',
        column_config={
            'חברת ביטוח': st.column_config.TextColumn(required=True),
            'סכום חוב (₪)': st.column_config.NumberColumn(min_value=0, step=1, format='₪%.0f'),
            'סטטוס': st.column_config.SelectboxColumn(options=STATUSES),
            'עודכן בתאריך': st.column_config.DateColumn(format='DD/MM/YYYY'),
            'נשלח בתאריך': st.column_config.DateColumn(format='DD/MM/YYYY'),
            'הערות': st.column_config.TextColumn(width='large'),
        },
    )
    if not st.button('שמירת חובות עבר', type='primary', key=f'debts_save_{employer_id}'):
        return
    now = datetime.now(timezone.utc).isoformat()
    upserts, deletes = [], []
    for _, r in edited.iterrows():
        company = str(r['חברת ביטוח'] or '').strip()
        if not company:
            continue
        amount = None if pd.isna(r['סכום חוב (₪)']) else float(r['סכום חוב (₪)'])
        updated, sent = _date(r['עודכן בתאריך']), _date(r['נשלח בתאריך'])
        status, notes = str(r['סטטוס'] or ''), str(r['הערות'] or '').strip()
        if amount is None and not (updated or sent or status or notes):
            if company in by_company:
                deletes.append(company)
            continue
        upserts.append({'employer_id': employer_id, 'insurance_company': company, 'amount': amount, 'status': status or None,
                        'updated_on': updated.isoformat() if updated else None, 'sent_on': sent.isoformat() if sent else None,
                        'notes': notes or None, 'changed_by': profile['id'], 'changed_at': now})
    try:
        if upserts:
            db.table('lyn_debts').upsert(upserts, on_conflict='employer_id,insurance_company').execute()
        for company in deletes:
            db.table('lyn_debts').delete().eq('employer_id', employer_id).eq('insurance_company', company).execute()
        st.success('חובות העבר נשמרו.')
        st.rerun()
    except Exception as ex:
        st.error(f'השמירה נכשלה: {ex}')
