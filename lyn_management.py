from datetime import date, datetime
from zoneinfo import ZoneInfo
import io
import pandas as pd
import streamlit as st

STATES = ['פעיל', 'מוקפא', 'סיים התקשרות']

def month_shift(d, n):
    y,m=divmod(d.year*12+d.month-1+n,12)
    return date(y,m+1,1)

def activity_at(events, eid, period):
    applicable=[e for e in events.get(eid,[]) if e['effective_month']<=period]
    return max(applicable,key=lambda e:(e['effective_month'],e['created_at']))['status'] if applicable else STATES[0]

def load_activity(db, ids):
    from lyn_monthly import fetch
    events={}
    for e in fetch(db,'lyn_activity_events',ids):
        events.setdefault(e['employer_id'],[]).append(e)
    return events

def activity_form(profile,db,ids,key):
    with st.form('activity_'+key):
        status=st.selectbox('סטטוס פעילות',STATES)
        effective=st.date_input('בתוקף מחודש שכר',value=month_shift(datetime.now(ZoneInfo('Asia/Jerusalem')).date(),-1))
        note=st.text_input('הערה (אופציונלי)')
        if st.form_submit_button('שמירת סטטוס'):
            if not ids:
                st.warning('יש לבחור מעסיקים'); return
            try:
                db.table('lyn_activity_events').insert([dict(employer_id=i,status=status,effective_month=effective.replace(day=1).isoformat(),note=note,changed_by=profile['id']) for i in ids]).execute()
                st.rerun()
            except Exception:
                st.error('שמירת הסטטוס נכשלה. יש לוודא שהטבלה הותקנה.')

def activity_card(profile,db,eid):
    try:
        events=load_activity(db,[eid])
    except Exception:
        st.info('סטטוס פעילות יהיה זמין לאחר התקנת עדכון מסד הנתונים.'); return
    period=month_shift(datetime.now(ZoneInfo('Asia/Jerusalem')).date(),-1).isoformat()
    st.write('סטטוס לחודש השכר האחרון: '+activity_at(events,eid,period))
    activity_form(profile,db,[eid],str(eid))
    if events.get(eid):
        with st.expander('היסטוריית סטטוסים'):
            st.dataframe(pd.DataFrame(events[eid])[['effective_month','status','note','changed_by','created_at']],hide_index=True)

def reported(r):
    return r.get('status')!='לא נדרש דיווח' and (bool(r.get('reported_on')) or str(r.get('reporting_status') or '').strip() in ('בוצע','דווח','שויך','שיוך מלא','כן') or r.get('status') in ('ממתין להיזון','אי־שיוכים','שיוך מלא'))

def management_page(profile,db,employers):
    if profile.get('role')!='admin' or not profile.get('active'): return
    from lyn_monthly import fetch
    st.title('בקרה ניהולית')
    ids=[e['id'] for e in employers]
    today=datetime.now(ZoneInfo('Asia/Jerusalem')).date()
    period=st.date_input('חודש שכר',month_shift(today,-1)).replace(day=1)
    months=[month_shift(period,-i).isoformat() for i in range(3)]
    try:
        events=load_activity(db,ids)
        history=fetch(db,'lyn_monthly_tracking',ids)
        profiles=db.table('profiles').select('id,full_name').eq('role','referent').eq('active',True).execute().data or []
        links=fetch(db,'user_employers',ids)
    except Exception:
        st.error('טעינת הבקרה נכשלה. יש לוודא שהותקן עדכון מסד הנתונים.'); return
    names={p['id']:p['full_name'] for p in profiles}
    owners={}
    for l in links:
        if l['user_id'] in names: owners.setdefault(l['employer_id'],[]).append(names[l['user_id']])
    records={(r['employer_id'],r['salary_month']):r for r in history}
    last={}
    for r in history:
        if r['salary_month']<=months[0] and reported(r):
            k=r['employer_id']; last[k]=max(last.get(k,''),r['salary_month'])
    rows=[]
    for e in employers:
        k=e['id']; state=activity_at(events,k,months[0]); streak=0
        cells=[]
        for m in months:
            r=records.get((k,m))
            cell='לא נדרש' if activity_at(events,k,m)!=STATES[0] or (r and r.get('status')=='לא נדרש דיווח') else 'אין מידע' if r is None else 'דווח' if reported(r) else 'ללא דיווח מאומת'
            cells.append(cell)
        for c in cells:
            if c!='ללא דיווח מאומת': break
            streak+=1
        rows.append({'id':k,'מעסיק':e['name'],'סטטוס':state,'רפרנטית':', '.join(sorted(set(owners.get(k,[])))) or 'לא משויך','דיווח אחרון':last.get(k,'אין תיעוד'),'רצף ללא דיווח מאומת':streak,**{m[:7]:c for m,c in zip(months,cells)}})
    if not rows: st.info('אין מעסיקים'); return
    df=pd.DataFrame(rows)
    active=df['סטטוס']==STATES[0]
    filters={'הכל':pd.Series(True,index=df.index),'ללא דיווח מאומת החודש':active & (df[months[0][:7]]=='ללא דיווח מאומת'),'חודשיים רצופים':active & (df['רצף ללא דיווח מאומת']>=2),'שלושה חודשים רצופים':active & (df['רצף ללא דיווח מאומת']>=3),'ללא היסטוריית דיווח':active & (df['דיווח אחרון']=='אין תיעוד'),'ללא רפרנטית':active & (df['רפרנטית']=='לא משויך'),'מוקפאים':df['סטטוס']==STATES[1],'סיימו התקשרות':df['סטטוס']==STATES[2],'אין מידע החודש':active & (df[months[0][:7]]=='אין מידע')}
    for group in [list(filters)[1:5],list(filters)[5:]]:
        for col,label in zip(st.columns(len(group)),group): col.metric(label,int(filters[label].sum()))
    choice=st.selectbox('סוג חריג',list(filters))
    view=df[filters[choice]]
    rep=st.selectbox('רפרנטית',['הכל','לא משויך']+sorted(set(names.values())))
    if rep!='הכל': view=view[view['id'].map(lambda k: rep in owners.get(k,[]) if rep!='לא משויך' else not owners.get(k))]
    st.caption('אין מידע אינו הוכחה שלא דווח. הבקרה מבוססת על הרשומות שנקלטו בפורטל.')
    st.dataframe(view.drop(columns='id'),hide_index=True,use_container_width=True)
    st.download_button('ייצוא לאקסל (CSV)',view.drop(columns='id').to_csv(index=False).encode('utf-8-sig'),'management.csv','text/csv')
    labels=dict(zip(view['id'],view['מעסיק']))
    selected=st.multiselect('בחירת מעסיקים לעדכון',list(labels),format_func=lambda k:labels[k])
    activity_form(profile,db,selected,'bulk')
    if profiles:
        target=st.selectbox('הוספת שיוך לרפרנטית',list(names),format_func=lambda k:names[k])
        if st.button('הוספת שיוך למעסיקים שנבחרו'):
            existing={(l['user_id'],l['employer_id']) for l in links}
            payload=[dict(user_id=target,employer_id=k) for k in selected if (target,k) not in existing]
            if payload:
                try: db.table('user_employers').insert(payload).execute(); st.rerun()
                except Exception: st.error('השיוך נכשל')
            else: st.info('אין שיוכים חדשים להוספה')
    if selected:
        if st.button('פתיחת כרטיס המעסיק הראשון'):
            e=next(e for e in employers if e['id']==selected[0])
            st.session_state['ops_target']=f"{e['name']} · {e.get('employer_number') or ''}"
            st.session_state['nav_target']='לקוחות'
            st.rerun()
