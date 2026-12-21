"""LYN internal operations screens. Only call for admin/referent profiles."""
import streamlit as st
import pandas as pd
from lyn_receipts import receipt_history
from lyn_monthly import monthly_page, monthly_history
from lyn_management import activity_card
from lyn_feedback import import_page, feedback_view
from lyn_unmatched_board import unmatched_board
from lyn_debts import debts_tab

INTERNAL = {'admin', 'referent'}

def _guard(profile):
    if profile.get('role') not in INTERNAL or not profile.get('active'):
        st.error('אין הרשאה לצפות בנתונים תפעוליים.')
        st.stop()

def _records(db, table, employer_id=None):
    q = db.table(table).select('*')
    if employer_id:
        q = q.eq('employer_id', employer_id)
    return q.limit(1000).execute().data or []

def _show(rows, columns):
    if rows:
        df = pd.DataFrame(rows)
        st.dataframe(df[[c for c in columns if c in df.columns]], hide_index=True, use_container_width=True)
    else:
        st.info('אין עדיין נתונים להצגה.')

def _employer_files(db, eid):
    files = sorted(_records(db, 'uploads', eid), key=lambda r: (r.get('report_month') or '', r.get('uploaded_at') or ''), reverse=True)
    if not files:
        st.info('עדיין לא נשמרו קבצים למעסיק. קבצים נשמרים מ"תיקון קבצים" או מ"העלאת קובץ".')
        return
    def when(v):
        try: return pd.Timestamp(v).tz_convert('Asia/Jerusalem').strftime('%d/%m/%Y %H:%M')
        except Exception: return v or ''
    def month(v): return f'{v[5:7]}/{v[:4]}' if v else ''
    st.dataframe(pd.DataFrame([{'חודש שכר': month(r.get('report_month')), 'סוג': r.get('file_kind') or 'העלאה',
                                'שם קובץ': r.get('file_name'), 'נשמר בתאריך': when(r.get('uploaded_at')), 'הערה': r.get('notes') or ''}
                               for r in files]), hide_index=True, use_container_width=True)
    chosen = st.selectbox('בחירת קובץ להורדה', files, key=f'card_file_{eid}',
                          format_func=lambda r: f"{month(r.get('report_month'))} | {r.get('file_kind') or 'העלאה'} | {r.get('file_name')}")
    try:
        content = db.storage.from_('xml-files').download(chosen['storage_path'])
        st.download_button('⬇️ הורדת הקובץ', content, file_name=chosen['file_name'], mime='application/xml',
                           key=f"card_dl_{chosen['id']}", type='primary')
    except Exception as ex:
        st.error(f'לא ניתן להוריד את הקובץ: {ex}')

def operations_page(profile, db, employers):
    _guard(profile)
    st.title('LYN | לקוחות')
    if not employers:
        st.info('אין מעסיקים משויכים.'); return
    target = st.session_state.pop("ops_target", None)
    if target is not None:
        st.session_state["ops_mode"]="כרטיס לקוח"
        st.session_state["ops_employer"]=target
    mode = st.radio("תצוגה", ["מעקב חודשי", "כרטיס לקוח", "היזונים מהמסלקה", "אי־שיוכים מהמסלקה"], horizontal=True, key="ops_mode")
    if mode in ("היזונים מהמסלקה", "אי־שיוכים מהמסלקה"):
        if mode == "אי־שיוכים מהמסלקה":
            unmatched_board(profile, db, employers)
            return
        import_page(profile, db, employers)
        feedback_view(profile, db, employers)
        return
    if mode == "מעקב חודשי":
        monthly_page(profile, db, employers)
        return
    choices = {f"{e['name']} · {e.get('employer_number') or ''}": e for e in employers}
    selected = choices[st.selectbox('בחר מעסיק', list(choices), key='ops_employer')]
    eid = selected['id']
    st.subheader(selected['name'])
    st.caption(f"מזהה מעסיק: {selected.get('employer_number') or 'לא הוזן'}")
    tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(['כרטיס מעסיק','ייפויי כוח','אי־שיוכים','חובות עבר','משימות','קבצים','אסמכתאות'])
    with tab1:
        activity_card(profile, db, eid)
        monthly_history(db, eid)
        details = _records(db, 'lyn_employer_details', eid)
        old = details[0] if details else {}
        with st.form('employer_details_form_' + str(eid)):
            office = st.text_input('משרד רו״ח', old.get('accounting_office') or '')
            payroll = st.text_input('מייל חשבת שכר', old.get('payroll_contact_email') or '')
            payroll_phone = st.text_input('טלפון חשבת שכר', old.get('payroll_contact_phone') or '')
            contact = st.text_input('מייל איש קשר', old.get('employer_contact_email') or '')
            phone = st.text_input('טלפון מעסיק', old.get('employer_phone') or '')
            contact_name = st.text_input('שם איש קשר', old.get('employer_contact_name') or '')
            owner = st.text_input('אחראית LYN', old.get('lyn_owner_name') or '')
            agent = st.text_input('סוכן ביטוח', old.get('insurance_agent') or '')
            notes = st.text_area('הערות', old.get('notes') or '')
            if st.form_submit_button('שמירת פרטי מעסיק'):
                payload = dict(employer_id=eid, employer_identifier=selected.get('employer_number'), accounting_office=office, payroll_contact_email=payroll, employer_contact_email=contact, lyn_owner_name=owner, notes=notes, employer_phone=phone.strip() or None, employer_contact_name=contact_name.strip() or None)
                if agent.strip() or old.get('insurance_agent'): payload['insurance_agent'] = agent.strip() or None
                if payroll_phone.strip() or old.get('payroll_contact_phone'): payload['payroll_contact_phone'] = payroll_phone.strip() or None
                try:
                    db.table('lyn_employer_details').upsert(payload, on_conflict='employer_id').execute()
                    st.success('פרטי המעסיק נשמרו.')
                except Exception as ex:
                    if 'payroll_contact_phone' in str(ex):
                        st.error('חסרה עמודת "טלפון חשבת שכר" במסד הנתונים. יש להריץ את migrations/2026-12-payroll-phone.sql ב-Supabase.')
                    else:
                        st.error(f'שמירה נכשלה: {ex}')
    with tab2:
        _show(_records(db, 'lyn_powers_of_attorney', eid), ['insurance_company','sent_status','handling_status','sent_at','notes'])
        with st.form('new_poa'):
            company = st.text_input('חברת ביטוח')
            status = st.selectbox('סטטוס', ['טרם נשלח','נשלח','חסר מסמך','אושר','נדחה'])
            notes = st.text_area('הערות לייפוי כוח')
            if st.form_submit_button('הוספת ייפוי כוח'):
                if not company.strip(): st.error('יש להזין חברת ביטוח.')
                else:
                    try:
                        db.table('lyn_powers_of_attorney').insert({'employer_id':eid,'insurance_company':company.strip(),'handling_status':status,'notes':notes}).execute()
                        st.success('נוסף בהצלחה.'); st.rerun()
                    except Exception as ex: st.error(str(ex))
    with tab3:
        _show(_records(db, 'lyn_unmatched_cases', eid), ['employee_identifier','employee_first_name','employee_last_name','fund_name','report_month','error_type','error_detail','handling_status','reported_contributions'])
        feedback_view(profile, db, [selected], key='client_feedback', only_issues=True)
    with tab4:
        debts_tab(profile, db, eid)
    with tab5:
        tasks = _records(db, 'lyn_tasks', eid)
        _show(tasks, ['title','status','priority','due_date','description'])
        with st.form('new_task'):
            title = st.text_input('שם משימה')
            description = st.text_area('תיאור')
            priority = st.selectbox('עדיפות', ['רגילה','גבוהה','דחופה'])
            due = st.date_input('תאריך יעד', value=None)
            if st.form_submit_button('הוספת משימה'):
                if not title.strip(): st.error('יש להזין שם משימה.')
                else:
                    try:
                        db.table('lyn_tasks').insert({'employer_id':eid,'title':title.strip(),'description':description,'priority':priority,'due_date':due.isoformat() if due else None}).execute()
                        st.success('המשימה נוספה.'); st.rerun()
                    except Exception as ex: st.error(str(ex))
        open_tasks = [t for t in tasks if t.get('status') != 'הושלמה']
        if open_tasks:
            chosen = st.selectbox('סימון משימה כהושלמה', open_tasks, format_func=lambda t: t['title'], key='task_complete')
            if st.button('סמן כהושלמה'):
                try:
                    db.table('lyn_tasks').update({'status':'הושלמה'}).eq('id',chosen['id']).eq('employer_id',eid).execute()
                    st.rerun()
                except Exception as ex: st.error(str(ex))
    with tab6:
        _employer_files(db, eid)

    with tab7:
        receipt_history(db, [selected], "client_receipts")
