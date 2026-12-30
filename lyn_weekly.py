"""Weekly status: a 15-minute meeting screen for a referent and the manager.

Top: the referent's numbers, taken live from the existing screens (monthly
tracking and unmatched cases) with the same definitions. Then open tasks
carried over from earlier weeks, then the meeting summary and up to three
priority tasks for the coming week.

One summary per referent per week. Saving a summary stores the numbers as they
were shown, so an earlier week always shows its own snapshot.

Access: a referent sees only her own status; an admin may pick any referent.
The same check runs for links (?rep=...&week=...) and for every save.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

from lyn_management import month_shift
from lyn_monthly import default_period, fetch, monthly_stats
from lyn_names import display_name

SUMMARIES = 'lyn_weekly_summaries'
TASKS = 'lyn_weekly_tasks'
TASK_STATES = ['פתוחה', 'בטיפול', 'הושלמה']
TASK_DONE = 'הושלמה'
MAX_NEW_TASKS = 3
NO_DATA = 'אין נתון'
NO_EMPLOYERS = 'אין מעסיקים למדידה'
LINK_NONE = ''


# ---------- dates ----------

def today_il() -> date:
    return datetime.now(ZoneInfo('Asia/Jerusalem')).date()


def week_start(d: date) -> date:
    """Israeli week: Sunday to Saturday."""
    return d - timedelta(days=(d.weekday() + 1) % 7)


def week_label(start: date) -> str:
    end = start + timedelta(days=6)
    return f'{start:%d/%m} – {end:%d/%m/%Y}'


def month_label(iso: str) -> str:
    return f'{iso[5:7]}/{iso[:4]}'


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _in_week(iso: str | None, start: date) -> bool:
    if not iso:
        return False
    d = date.fromisoformat(iso[:10])
    return start <= d <= start + timedelta(days=6)


# ---------- who may see what ----------

def staff_list(db) -> dict[str, dict]:
    rows = (db.table('profiles').select('id,full_name,email,role,active').in_('role', ['admin', 'referent'])
            .eq('active', True).execute().data or [])
    return {r['id']: r for r in rows}


def referent_employers(db, referent_id: str) -> list[dict]:
    """Employers linked to the referent (user_employers), active in the portal."""
    links = db.table('user_employers').select('employer_id').eq('user_id', referent_id).execute().data or []
    ids = [x['employer_id'] for x in links]
    out = []
    for i in range(0, len(ids), 80):
        out += db.table('employers').select('*').in_('id', ids[i:i + 80]).eq('active', True).execute().data or []
    return sorted(out, key=lambda e: e.get('name') or '')


def allowed_referents(profile: dict, staff: dict[str, dict]) -> list[str]:
    if profile.get('role') == 'admin':
        return list(staff)
    return [profile['id']] if profile['id'] in staff else []


def can_view(profile: dict, referent_id: str | None, staff: dict[str, dict]) -> bool:
    return bool(referent_id) and referent_id in allowed_referents(profile, staff)


# ---------- metrics ----------

def month_metric(db, employers: list[dict], period: date, current: date) -> dict:
    """Completion for one salary month, as the monthly screen counts it."""
    reporting = month_shift(period, 1)
    base = {'period': period.isoformat(), 'reporting': reporting.isoformat()}
    if not employers:
        return {**base, 'state': 'empty'}
    try:
        s = monthly_stats(db, employers, period.isoformat(), current)
    except Exception:
        return {**base, 'state': 'missing'}
    if not s['eligible']:
        return {**base, 'state': 'empty', 'total': s['total'], 'exempt': s['exempt']}
    return {**base, 'state': 'ok', 'reported': s['reported'], 'eligible': s['eligible'],
            'total': s['total'], 'exempt': s['exempt'], 'open_ids': s['open_ids'],
            'pct': round(100 * s['reported'] / s['eligible'], 1)}


def unmatched_metrics(data: dict | None, referent_id: str, start: date) -> dict:
    """Open now, opened this week and closed this week, for cases the referent is responsible for
    (the same cases the board shows her under "המקרים שלי")."""
    from lyn_unmatched_board import DONE
    if data is None:
        return {'state': 'missing'}
    key = lambda c: f'{c["employer_id"]}|{c["case_key"]}'
    mine = [c for c in data['cases'] if referent_id in c['owners']]
    gone = [c for c in data['gone'] if referent_id in c['owners']]
    open_now = [c for c in mine if c['status'] != DONE]
    opened = [c for c in mine if _in_week(c.get('opened_at'), start)]
    opened_gone = [c for c in gone if _in_week(c.get('opened_at'), start)]
    closed = [c for c in mine if c['status'] == DONE and _in_week(c.get('closed_at'), start)]
    closed_gone = [c for c in gone if _in_week(c.get('closed_at'), start)]
    return {'state': 'ok',
            'open': len(open_now), 'open_keys': [key(c) for c in open_now],
            'opened': len(opened) + len(opened_gone), 'opened_keys': [key(c) for c in opened],
            'closed': len(closed) + len(closed_gone), 'closed_keys': [key(c) for c in closed],
            'closed_by_report': len(closed_gone)}


def load_cases(db) -> dict | None:
    from lyn_unmatched_board import collect_cases
    try:
        return collect_cases(db)
    except Exception:
        return None


def live_metrics(db, referent_id: str, start: date, data: dict | None, employers: list[dict]) -> dict:
    ref = min(today_il(), start + timedelta(days=6))
    current = default_period(ref)
    return {'computed_at': _now(), 'week_start': start.isoformat(),
            'employers': len(employers),
            'months': [month_metric(db, employers, current, current),
                       month_metric(db, employers, month_shift(current, -1), current)],
            'unmatched': unmatched_metrics(data, referent_id, start)}


# ---------- storage ----------

def load_summary(db, referent_id: str, start: date) -> dict | None:
    rows = (db.table(SUMMARIES).select('*').eq('referent_id', referent_id)
            .eq('week_start', start.isoformat()).limit(1).execute().data or [])
    return rows[0] if rows else None


def load_tasks(db, referent_id: str) -> list[dict]:
    return db.table(TASKS).select('*').eq('referent_id', referent_id).order('created_at').execute().data or []


def tasks_for_week(tasks: list[dict], start: date) -> tuple[list[dict], list[dict]]:
    """(carried over from earlier weeks and not done by then, created in this week).
    A task is one row: it shows in every later week until it is done, never copied."""
    s = start.isoformat()
    earlier = [t for t in tasks if t['week_start'] < s and
               (t['status'] != TASK_DONE or (t.get('completed_at') or '')[:10] >= s)]
    this_week = [t for t in tasks if t['week_start'] == s]
    return earlier, this_week


def overdue(t: dict, today: date) -> bool:
    return t['status'] != TASK_DONE and bool(t.get('due_date')) and t['due_date'] < today.isoformat()


# ---------- navigation to the source screens ----------

def _open_monthly(period: str, ids: list[str], label: str) -> None:
    st.session_state['monthly_preset'] = {'period': period, 'scope': {'ids': ids, 'label': label}}
    st.session_state['ops_mode'] = 'מעקב חודשי'
    st.session_state['nav_target'] = 'לקוחות'
    st.rerun()


def _open_cases(keys: list[str], label: str) -> None:
    st.session_state['unmatched_preset'] = {'keys': keys, 'label': label}
    st.session_state['nav_target'] = 'אי־שיוכים'
    st.rerun()


def _open_employer(employer: dict) -> None:
    st.session_state['ops_target'] = f"{employer['name']} · {employer.get('employer_number') or ''}"
    st.session_state['nav_target'] = 'לקוחות'
    st.rerun()


# ---------- page ----------

def _metric_tiles(m: dict, name: str, live: bool, key: str) -> None:
    st.markdown('#### נתונים מרכזיים')
    cols = st.columns(5)
    for i, mm in enumerate(m.get('months') or []):
        col = cols[i]
        title = ('אחוז ביצוע · חודש נוכחי' if i == 0 else 'אחוז ביצוע · חודש קודם')
        col.caption(f'{title}\n\nחודש דיווח {month_label(mm["reporting"])} (שכר {month_label(mm["period"])})')
        if mm['state'] == 'missing':
            col.metric(title, NO_DATA, label_visibility='collapsed')
        elif mm['state'] == 'empty':
            col.metric(title, '—', label_visibility='collapsed')
            col.caption(NO_EMPLOYERS)
        else:
            col.metric(title, f'{mm["pct"]:.1f}%', label_visibility='collapsed')
            col.caption(f'{mm["reported"]} מתוך {mm["eligible"]} מעסיקים'
                        + (f' · {mm["exempt"]} לא נדרשו לדווח' if mm.get('exempt') else ''))
            left = len(mm.get('open_ids') or [])
            if col.button(f'פתוחים לדיווח ({left})', key=f'{key}_m{i}', disabled=not left):
                _open_monthly(mm['period'], mm['open_ids'], f'{name}, חודש שכר {month_label(mm["period"])}, דיווח פתוח')
    u = m.get('unmatched') or {}
    labels = [('open', 'אי־שיוכים פתוחים', 'נכון לעכשיו' if live else 'במועד השמירה'),
              ('opened', 'נפתחו בשבוע', ''), ('closed', 'נסגרו בשבוע', '')]
    for j, (k, title, sub) in enumerate(labels, start=2):
        col = cols[j]
        col.caption(f'{title}\n\n{sub or "לפי תאריכי הדוחות והסטטוסים"}')
        if u.get('state') != 'ok':
            col.metric(title, NO_DATA, label_visibility='collapsed')
            continue
        col.metric(title, u[k], label_visibility='collapsed')
        if k == 'closed' and u.get('closed_by_report'):
            col.caption(f'מהם {u["closed_by_report"]} נקלטו בדוח חדש ואינם ברשימה')
        keys = u.get(f'{k}_keys') or []
        if col.button(f'הצגת המקרים ({len(keys)})', key=f'{key}_u{k}', disabled=not keys):
            _open_cases(keys, f'{name} · {title}')


def _task_table(db, rows: list[dict], referent_id: str, owners: dict[str, str], employers: dict,
                cases: dict, me: str, today: date, key: str, editable: bool) -> None:
    if not rows:
        st.caption('אין משימות.')
        return
    df = pd.DataFrame([{
        'id': t['id'],
        'סימון': '⚠️ באיחור' if overdue(t, today) else ('✅' if t['status'] == TASK_DONE else ''),
        'משימה': t['description'],
        'אחראי': owners.get(t.get('owner_id'), 'לא ידוע'),
        'תאריך יעד': date.fromisoformat(t['due_date']) if t.get('due_date') else None,
        'סטטוס': t['status'],
        'קישור': (employers.get(t.get('employer_id'), {}).get('name') or '') +
                 (f' · מקרה: {cases[t["case_key"]]}' if t.get('case_key') in cases else (' · מקרה' if t.get('case_key') else '')),
        'נפתחה בשבוע': week_label(date.fromisoformat(t['week_start'])),
    } for t in rows]).set_index('id')
    edited = st.data_editor(
        df, hide_index=True, use_container_width=True, key=key, num_rows='fixed',
        disabled=[c for c in df.columns if not editable or c not in ('משימה', 'אחראי', 'תאריך יעד', 'סטטוס')],
        column_config={
            'סטטוס': st.column_config.SelectboxColumn(options=TASK_STATES, required=True, width='small'),
            'אחראי': st.column_config.SelectboxColumn(options=list(owners.values()), required=True, width='small'),
            'תאריך יעד': st.column_config.DateColumn(format='DD/MM/YYYY'),
            'משימה': st.column_config.TextColumn(width='large', max_chars=200),
            'סימון': st.column_config.TextColumn(width='small'),
        })
    by_name = {v: k for k, v in owners.items()}
    changed = [i for i in df.index if any(str(df.at[i, c]) != str(edited.at[i, c])
                                          for c in ('משימה', 'אחראי', 'תאריך יעד', 'סטטוס'))]
    if editable and changed and st.button(f'שמירת שינויים במשימות ({len(changed)})', key=key + '_save', type='primary'):
        old = {t['id']: t for t in rows}
        try:
            for i in changed:
                status = edited.at[i, 'סטטוס']
                due = edited.at[i, 'תאריך יעד']
                patch = {'description': str(edited.at[i, 'משימה'] or '').strip() or old[i]['description'],
                         'owner_id': by_name.get(edited.at[i, 'אחראי'], old[i].get('owner_id')),
                         'due_date': None if pd.isna(due) or not due else pd.Timestamp(due).date().isoformat(),
                         'status': status, 'updated_by': me, 'updated_at': _now()}
                if status == TASK_DONE and old[i]['status'] != TASK_DONE:
                    patch['completed_at'] = _now()
                elif status != TASK_DONE:
                    patch['completed_at'] = None
                # Scoped to the referent as well: a task id from another referent changes nothing.
                db.table(TASKS).update(patch).eq('id', i).eq('referent_id', referent_id).execute()
            st.session_state['weekly_notice'] = 'המשימות עודכנו.'
            st.rerun()
        except Exception as ex:
            st.error(f'השמירה נכשלה. ({ex})')
    links = [t for t in rows if t.get('employer_id') in employers or t.get('case_key') in cases]
    if links:
        c1, c2 = st.columns([3, 1])
        pick = c1.selectbox('פתיחת מעסיק או מקרה מקושר', links, key=key + '_link',
                            format_func=lambda t: f'{t["description"][:60]} · ' +
                            (cases.get(t.get('case_key')) or employers.get(t.get('employer_id'), {}).get('name', '')))
        c2.write('')
        if c2.button('פתיחה', key=key + '_open'):
            if pick.get('case_key') in cases:
                _open_cases([f'{pick["employer_id"]}|{pick["case_key"]}'], pick['description'][:60])
            else:
                _open_employer(employers[pick['employer_id']])


def weekly_page(profile: dict, db, viewer_employers: list[dict]) -> None:
    if profile.get('role') not in ('admin', 'referent') or not profile.get('active'):
        st.error('אין הרשאה.')
        return
    st.title('סטטוס שבועי')
    me = profile['id']
    is_admin = profile['role'] == 'admin'
    today = today_il()
    try:
        staff = staff_list(db)
    except Exception as ex:
        st.error(f'טעינת המשתמשים נכשלה. ({ex})')
        return
    names = {k: display_name(v.get('full_name'), v.get('email')) for k, v in staff.items()}
    allowed = allowed_referents(profile, staff)

    # Links: ?rep=<profile id>&week=YYYY-MM-DD, checked like any other choice.
    qp = st.query_params
    if 'weekly_rep' not in st.session_state and qp.get('rep'):
        if not can_view(profile, qp.get('rep'), staff):
            st.error('אין הרשאה לסטטוס הזה.')
            return
        st.session_state['weekly_rep'] = qp.get('rep')
    if 'weekly_week' not in st.session_state and qp.get('week'):
        try:
            st.session_state['weekly_week'] = week_start(date.fromisoformat(qp.get('week'))).isoformat()
        except ValueError:
            pass

    if is_admin:
        # Referents with employers first; the manager may also be a referent.
        counts = {}
        for pid in allowed:
            counts[pid] = len(db.table('user_employers').select('employer_id').eq('user_id', pid).execute().data or [])
        options = sorted(allowed, key=lambda p: (-(counts[p] > 0), names[p]))
        options = [p for p in options if counts[p] > 0 or staff[p]['role'] == 'referent'] or options
        if st.session_state.get('weekly_rep') not in options:
            st.session_state['weekly_rep'] = me if me in options and counts.get(me) else options[0]
        c1, c2 = st.columns(2)
        rep = c1.selectbox('רפרנטית', options, key='weekly_rep',
                           format_func=lambda p: f'{names[p]} ({counts[p]} מעסיקים)')
    else:
        rep = me
        c1, c2 = st.columns(2)
        c1.markdown(f'**רפרנטית:** {names.get(me, "")}')
    if not can_view(profile, rep, staff):
        st.error('אין הרשאה לסטטוס הזה.')
        return

    current = week_start(today)
    try:
        saved_weeks = {r['week_start'] for r in (db.table(SUMMARIES).select('week_start').eq('referent_id', rep).execute().data or [])}
        tasks = load_tasks(db, rep)
    except Exception as ex:
        st.error('הטבלאות של הסטטוס השבועי עדיין לא הותקנו. יש להריץ את הקובץ migrations/2026-12-weekly-status.sql '
                 f'ב־Supabase > SQL Editor. ({ex})')
        return
    weeks = sorted({current.isoformat(), *[(current - timedelta(weeks=i)).isoformat() for i in range(1, 9)], *saved_weeks},
                   reverse=True)
    weeks = [w for w in weeks if w <= current.isoformat()]
    if st.session_state.get('weekly_week') not in weeks:
        st.session_state['weekly_week'] = current.isoformat()
    w = c2.selectbox('שבוע', weeks, key='weekly_week',
                     format_func=lambda x: week_label(date.fromisoformat(x)) + (' · השבוע' if x == current.isoformat() else '')
                     + (' · נשמר סיכום' if x in saved_weeks else ''))
    start = date.fromisoformat(w)
    st.query_params.update({'page': 'weekly', 'rep': rep, 'week': w})
    is_current = start == current
    name = names.get(rep, '')
    if notice := st.session_state.pop('weekly_notice', None):
        st.success(notice)

    summary = load_summary(db, rep, start)
    employers_list = referent_employers(db, rep)
    with st.spinner('טוען נתונים...'):
        data = load_cases(db)
    viewer_ids = {e['id'] for e in viewer_employers}
    # Links open only what the viewer may open in the source screens.
    employers = {e['id']: e for e in employers_list if is_admin or e['id'] in viewer_ids}

    # ---- 1. numbers ----
    if summary and summary.get('metrics') and not is_current:
        metrics, live = summary['metrics'], False
        st.caption(f'תמונת המצב שנשמרה ב־{summary["saved_at"][:16].replace("T", " ")} (UTC). '
                   'לחיצה על מדד פותחת את המקרים שנשמרו בה, כפי שהם היום.')
    else:
        metrics, live = live_metrics(db, rep, start, data, employers_list), True
        st.caption(f'נתונים עדכניים ממסכי המקור · {len(employers_list)} מעסיקים משויכים ל{name}.'
                   + ('' if is_current or summary else ' לשבוע הזה לא נשמר סיכום.'))
    _metric_tiles(metrics, name, live, f'wk_{rep}_{w}')

    # ---- 2. tasks ----
    from lyn_unmatched_board import DONE
    case_rows = [c for c in (data or {}).get('cases', []) if rep in c['owners'] and c['status'] != DONE]
    cases = {c['case_key']: f'{c["employer_name"]} · {c["fund"]}' for c in case_rows}
    owners = {rep: names.get(rep, '')}
    owners.update({k: names[k] for k, v in staff.items() if v['role'] == 'admin'})
    earlier, this_week = tasks_for_week(tasks, start)
    late = sum(overdue(t, today) for t in earlier)
    st.markdown(f'#### משימות פתוחות משבועות קודמים ({len(earlier)})' + (f' · ⚠️ {late} באיחור' if late else ''))
    _task_table(db, earlier, rep, owners, employers, cases, me, today, f'wk_tasks_old_{rep}_{w}', editable=True)

    # ---- 3. meeting summary ----
    st.divider()
    st.markdown(f'#### סיכום הפגישה · {week_label(start)}')
    if summary:
        who = names.get(summary.get('saved_by'), '')
        st.caption(f'נשמר לאחרונה ב־{summary["saved_at"][:16].replace("T", " ")} (UTC){" על ידי " + who if who else ""}.')
    with st.form(f'weekly_summary_{rep}_{w}'):
        progress = st.text_area('מה התקדם', (summary or {}).get('progress') or '', height=90)
        blockers = st.text_area('מה מעכב את הטיפול', (summary or {}).get('blockers') or '', height=90)
        decisions = st.text_area('מה הוחלט', (summary or {}).get('decisions') or '', height=90)
        keep = bool(summary and summary.get('metrics')) and not is_current
        st.caption('בשמירה נשמרים גם הנתונים שמוצגים למעלה ותאריך השמירה.' if not keep else
                   'הנתונים שנשמרו לשבוע הזה יישארו כפי שהיו. רק הטקסט יתעדכן.')
        if st.form_submit_button('שמירת הסיכום', type='primary'):
            if not can_view(profile, rep, staff):
                st.error('אין הרשאה.')
            else:
                row = {'referent_id': rep, 'week_start': w, 'progress': progress.strip(), 'blockers': blockers.strip(),
                       'decisions': decisions.strip(), 'saved_by': me, 'saved_at': _now(),
                       'metrics': summary['metrics'] if keep else metrics}
                try:
                    db.table(SUMMARIES).upsert(row, on_conflict='referent_id,week_start').execute()
                    st.session_state['weekly_notice'] = 'הסיכום נשמר.'
                    st.rerun()
                except Exception as ex:
                    st.error(f'השמירה נכשלה. ({ex})')

    st.markdown(f'##### משימות בעדיפות לשבוע הקרוב ({len(this_week)} מתוך {MAX_NEW_TASKS})')
    _task_table(db, this_week, rep, owners, employers, cases, me, today, f'wk_tasks_new_{rep}_{w}', editable=True)
    if len(this_week) < MAX_NEW_TASKS:
        with st.form(f'weekly_task_{rep}_{w}', clear_on_submit=True):
            st.caption('משימה חדשה')
            a, b, c = st.columns([3, 1.2, 1])
            desc = a.text_input('תיאור קצר', max_chars=200)
            owner = b.selectbox('אחראי לביצוע', list(owners), format_func=lambda k: owners[k])
            due = c.date_input('תאריך יעד', value=start + timedelta(days=11), format='DD/MM/YYYY')
            d1, d2 = st.columns(2)
            emp = d1.selectbox('מעסיק (לא חובה)', [LINK_NONE] + list(employers),
                               format_func=lambda k: employers[k]['name'] if k else '—')
            case = d2.selectbox('מקרה אי־שיוך (לא חובה)', [LINK_NONE] + list(cases),
                                format_func=lambda k: cases[k] if k else '—')
            if st.form_submit_button('הוספת משימה'):
                fresh = [t for t in load_tasks(db, rep) if t['week_start'] == w]
                if not desc.strip():
                    st.error('יש לכתוב תיאור.')
                elif len(fresh) >= MAX_NEW_TASKS:
                    st.error(f'לשבוע הזה כבר יש {MAX_NEW_TASKS} משימות בעדיפות.')
                elif not can_view(profile, rep, staff) or owner not in owners:
                    st.error('אין הרשאה.')
                else:
                    case_employer = next((x['employer_id'] for x in case_rows if x['case_key'] == case), None)
                    try:
                        db.table(TASKS).insert({
                            'referent_id': rep, 'week_start': w, 'description': desc.strip(), 'owner_id': owner,
                            'due_date': due.isoformat() if due else None, 'status': TASK_STATES[0],
                            'employer_id': emp or case_employer, 'case_key': case or None,
                            'created_by': me, 'updated_by': me, 'updated_at': _now(),
                        }).execute()
                        st.session_state['weekly_notice'] = 'המשימה נוספה.'
                        st.rerun()
                    except Exception as ex:
                        st.error(f'השמירה נכשלה. ({ex})')

    with st.expander('היסטוריית פגישות'):
        try:
            hist = (db.table(SUMMARIES).select('*').eq('referent_id', rep).order('week_start', desc=True).execute().data or [])
        except Exception:
            hist = []
        if not hist:
            st.caption('עדיין לא נשמרו סיכומים.')
        else:
            def pct(m, i):
                mm = ((m or {}).get('months') or [{}, {}])[i]
                return f'{mm["pct"]:.1f}% ({mm["reported"]}/{mm["eligible"]})' if mm.get('state') == 'ok' else (
                    NO_EMPLOYERS if mm.get('state') == 'empty' else NO_DATA)
            st.dataframe(pd.DataFrame([{
                'שבוע': week_label(date.fromisoformat(h['week_start'])),
                'נשמר': (h.get('saved_at') or '')[:10],
                'חודש נוכחי': pct(h.get('metrics'), 0),
                'חודש קודם': pct(h.get('metrics'), 1),
                'אי־שיוכים פתוחים': ((h.get('metrics') or {}).get('unmatched') or {}).get('open', NO_DATA),
                'מה הוחלט': h.get('decisions') or '',
            } for h in sorted(hist, key=lambda h: h['week_start'], reverse=True)]), hide_index=True, use_container_width=True)
