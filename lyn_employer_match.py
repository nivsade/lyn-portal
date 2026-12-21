"""Employer identity: extra numbers/names (aliases), name similarity and merging duplicates.

The same business can reach the portal under another name or another employer number
(a team sheet, a clearing-house report, a payroll file). An alias stores that other
number/name on the real employer, so every import finds it next time.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher

import streamlit as st

from lyn_feedback import digest, norm, pages

ALIASES = 'lyn_employer_aliases'
MIGRATION = 'migrations/2026-12-employer-aliases.sql'
NOT_NOW, MERGE, KEEP = 'לא עכשיו', 'לאחד', 'להשאיר כמעסיק נפרד'
NO_LINK, CREATE = '— לא לשייך —', '➕ ליצור מעסיק חדש'
SUGGEST_FROM = 0.82  # name similarity from which a match is pre-selected

# Tables whose rows belong to an employer and move with it on a merge.
MOVE_TABLES = ['lyn_feedback_rows', 'uploads', 'lyn_monthly_tracking', 'lyn_debts', 'lyn_tasks',
               'lyn_powers_of_attorney', 'lyn_unmatched_cases', 'lyn_bank_receipts', 'lyn_activity_events']

_LEGAL = re.compile(r'בע["\'״׳,.\s]*מ|ע["\'״׳]ר|\(?חל["\'״׳]צ\)?|בעמ|ltd\.?|inc\.?', re.IGNORECASE)


def clean_name(name: str | None) -> str:
    s = _LEGAL.sub(' ', str(name or ''))
    s = re.sub(r'[^\w\s]', ' ', s)
    return ' '.join(s.casefold().split())


def similarity(a: str | None, b: str | None) -> float:
    x, y = clean_name(a), clean_name(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    score = SequenceMatcher(None, x, y).ratio()
    if len(x) >= 4 and len(y) >= 4 and (x in y or y in x):
        score = max(score, 0.9)
    return score


def _number_close(a: str | None, b: str | None) -> bool:
    """Two employer numbers that differ by one digit (a typo) or only by a check digit."""
    x, y = norm(a), norm(b)
    if not (x.isdigit() and y.isdigit()) or len(x) != len(y) or x == y:
        return False
    return sum(1 for i, j in zip(x, y) if i != j) == 1 or x[:-1] == y[:-1]


def _missing_table(ex: Exception) -> bool:
    text = str(ex)
    return 'PGRST205' in text or '42P01' in text or 'does not exist' in text or 'schema cache' in text


def load_aliases(db) -> list[dict] | None:
    """None when the aliases table was not created yet."""
    try:
        return pages(db.table(ALIASES).select('employer_id,alias_number,alias_name'), 'employer_id')
    except Exception as ex:
        if _missing_table(ex):
            return None
        raise


def number_map(db, aliases: list[dict] | None = None) -> dict[str, set]:
    """Employer number -> employer ids, over the employer, its card and its aliases."""
    mapping = defaultdict(set)
    for e in pages(db.table('employers').select('id,employer_number'), 'id'):
        if e.get('employer_number'):
            mapping[norm(e['employer_number'])].add(e['id'])
    for d in pages(db.table('lyn_employer_details').select('employer_id,employer_identifier'), 'employer_id'):
        if d.get('employer_identifier'):
            mapping[norm(d['employer_identifier'])].add(d['employer_id'])
    for a in (load_aliases(db) if aliases is None else aliases) or []:
        if a.get('alias_number'):
            mapping[norm(a['alias_number'])].add(a['employer_id'])
    return mapping


def name_map(employers: list[dict], aliases: list[dict] | None) -> dict[str, set]:
    """Cleaned name -> employer ids, over employer names and alias names."""
    mapping = defaultdict(set)
    for e in employers:
        if clean_name(e.get('name')):
            mapping[clean_name(e['name'])].add(e['id'])
    for a in aliases or []:
        if clean_name(a.get('alias_name')):
            mapping[clean_name(a['alias_name'])].add(a['employer_id'])
    return mapping


def suggest(name: str, number: str, candidates: list[dict], aliases: list[dict] | None = None) -> tuple[dict | None, float]:
    """The existing employer most likely to be this name/number, and how sure we are (0-1)."""
    alias_names = defaultdict(list)
    for a in aliases or []:
        if a.get('alias_name'):
            alias_names[a['employer_id']].append(a['alias_name'])
    best, best_score = None, 0.0
    for e in candidates:
        score = max([similarity(name, e.get('name'))] + [similarity(name, n) for n in alias_names[e['id']]])
        if number and _number_close(number, e.get('employer_number')):
            score = max(score, 0.75) + 0.1
        if score > best_score:
            best, best_score = e, score
    return best, min(best_score, 1.0)


def label(e: dict) -> str:
    return f"{e.get('name') or ''} · {e.get('employer_number') or 'ללא מספר'}"


def add_alias(db, employer_id: str, number: str | None, name: str | None, me: str | None) -> None:
    number = norm(number) if number else None
    if number:
        db.table(ALIASES).upsert({'employer_id': employer_id, 'alias_number': number, 'alias_name': name or None,
                                  'created_by': me}, on_conflict='alias_number').execute()
    elif name:
        db.table(ALIASES).insert({'employer_id': employer_id, 'alias_name': name, 'created_by': me}).execute()


# ---------------------------------------------------------------- merge

def _case_key(employer_id: str, payload: dict) -> str:
    from lyn_unmatched_board import case_key
    return case_key(employer_id, payload)


def merge_employers(db, src: dict, dst: dict, me: str | None) -> list[str]:
    """Moves everything of src to dst, records src's number and name as dst aliases and deletes src.
    Returns problems; src is deleted only when there are none."""
    problems = []
    sid, did = src['id'], dst['id']
    add_alias(db, did, src.get('employer_number'), src.get('name'), me)

    # Case statuses/notes are keyed by a digest that includes the employer id: re-key them for dst.
    rows = pages(db.table('lyn_feedback_rows').select('*').eq('employer_id', sid), 'row_key')
    new_key = {}
    for r in rows:
        if r.get('kind') == 'movement':
            new_key[_case_key(sid, r['payload'])] = _case_key(did, r['payload'])
    src_meta = db.table('lyn_feedback_cases').select('*').eq('employer_id', sid).execute().data or []
    dst_meta = {m['case_key']: m for m in (db.table('lyn_feedback_cases').select('*').eq('employer_id', did).execute().data or [])}
    payload = []
    for m in src_meta:
        key = new_key.get(m['case_key'], m['case_key'])
        old = dst_meta.get(key)
        merged = {k: v for k, v in m.items() if k not in ('id', 'created_at')}
        merged.update(employer_id=did, case_key=key, updated_by=me, updated_at=datetime.now(timezone.utc).isoformat())
        if old:  # the case already has a status at dst: keep the more advanced one, add notes that are missing
            from lyn_unmatched_board import DONE, IN_PROGRESS, norm_status
            rank = {DONE: 2, IN_PROGRESS: 1}
            merged['status'] = max([old.get('status'), m.get('status')], key=lambda v: rank.get(norm_status(v), 0)) or ''
            notes = [n for n in [old.get('notes'), m.get('notes')] if n]
            merged['notes'] = '\n'.join(dict.fromkeys(notes))
            for k in ('assignee_id', 'contact_email'):
                merged[k] = old.get(k) or m.get(k)
        payload.append(merged)
    try:
        if payload:
            db.table('lyn_feedback_cases').upsert(payload, on_conflict='employer_id,case_key').execute()
        db.table('lyn_feedback_cases').delete().eq('employer_id', sid).execute()
    except Exception as ex:
        problems.append(f'סטטוסים של אי־שיוכים: {ex}')

    for table in MOVE_TABLES:
        try:
            db.table(table).update({'employer_id': did}).eq('employer_id', sid).execute()
        except Exception as ex:
            if not _missing_table(ex):
                problems.append(f'{table}: {ex}')

    try:  # referents of src also become referents of dst
        links = db.table('user_employers').select('user_id').eq('employer_id', sid).execute().data or []
        if links:
            db.table('user_employers').upsert([{'user_id': l['user_id'], 'employer_id': did} for l in links],
                                              on_conflict='user_id,employer_id').execute()
    except Exception as ex:
        problems.append(f'user_employers: {ex}')

    try:  # card details move only when dst has none
        src_details = db.table('lyn_employer_details').select('*').eq('employer_id', sid).execute().data or []
        dst_details = db.table('lyn_employer_details').select('employer_id').eq('employer_id', did).execute().data or []
        if src_details and not dst_details:
            d = {k: v for k, v in src_details[0].items() if k not in ('id', 'created_at')}
            d.update(employer_id=did, employer_identifier=dst.get('employer_number') or d.get('employer_identifier'))
            db.table('lyn_employer_details').upsert(d, on_conflict='employer_id').execute()
    except Exception as ex:
        problems.append(f'lyn_employer_details: {ex}')

    if not problems:
        try:
            db.table('employers').delete().eq('id', sid).execute()
        except Exception as ex:
            problems.append(f'מחיקת הכפול: {ex}')
    return problems


def keep_separate(db, employer: dict) -> None:
    """Marks a suspected duplicate as a real employer, so it leaves the list."""
    db.table('lyn_employer_details').upsert({'employer_id': employer['id'],
                                             'employer_identifier': employer.get('employer_number')},
                                            on_conflict='employer_id').execute()


def suspected_duplicates(db, employers: list[dict]) -> list[dict]:
    """Employers that only exist because a team-sheet sync created them: no referent, no file,
    no card details, and every feedback row of theirs comes from the team sheet."""
    linked = {r['employer_id'] for r in pages(db.table('user_employers').select('employer_id,user_id'), 'employer_id')}
    with_files = {r['employer_id'] for r in pages(db.table('uploads').select('employer_id,id'), 'id')}
    with_card = {r['employer_id'] for r in pages(db.table('lyn_employer_details').select('employer_id'), 'employer_id')}
    team, real = defaultdict(int), set()
    for r in pages(db.table('lyn_feedback_rows').select('employer_id,batch_id,row_key'), 'row_key'):
        if str(r.get('batch_id') or '').startswith('team-'):
            team[r['employer_id']] += 1
        else:
            real.add(r['employer_id'])
    out = []
    for e in employers:
        eid = e['id']
        if eid in team and eid not in real and eid not in linked and eid not in with_files and eid not in with_card:
            out.append(dict(e, team_rows=team[eid]))
    return out


def merge_screen(db, me: str | None) -> None:
    """Admin screen: merge employers that were created twice into the real one."""
    with st.expander('🧩 איחוד מעסיקים כפולים (מנהל)'):
        aliases = load_aliases(db)
        if aliases is None:
            st.warning(f'צריך להריץ קודם ב-Supabase את {MIGRATION} (טבלת מספרים ושמות נוספים של מעסיק).')
            return
        employers = pages(db.table('employers').select('id,name,employer_number,active'), 'id')
        by_id = {e['id']: e for e in employers}
        suspects = suspected_duplicates(db, employers)
        suspect_ids = {s['id'] for s in suspects}
        targets = sorted((e for e in employers if e['id'] not in suspect_ids), key=lambda e: clean_name(e.get('name')))
        target_labels = {label(e): e for e in targets}

        st.caption('מעסיקים שנוצרו בסנכרון טבלת הצוות ואין להם רפרנטית, קבצים או פרטי כרטיס. '
                   'לכל אחד מוצע המעסיק הקיים הדומה לו ביותר. באיחוד האי־שיוכים עוברים למעסיק הקיים, '
                   'השם והח.פ של הכפול נשמרים אצלו כ"שם/מספר נוסף" (כך שבפעם הבאה הוא יזוהה לבד), והכפול נמחק.')
        if not suspects:
            st.success('לא נמצאו מעסיקים כפולים מהסנכרון.')
        else:
            import pandas as pd
            data = []
            for s in sorted(suspects, key=lambda s: clean_name(s.get('name'))):
                best, score = suggest(s.get('name'), s.get('employer_number'), targets, aliases)
                data.append({
                    'id': s['id'],
                    'פעולה': MERGE if best and score >= SUGGEST_FROM else NOT_NOW,
                    'מעסיק שנוסף': s.get('name') or '',
                    'ח.פ שנוסף': s.get('employer_number') or '',
                    'שורות': s['team_rows'],
                    'לאחד אל המעסיק': label(best) if best else None,
                    'התאמה': f'{round(score * 100)}%' if best else '',
                })
            df = pd.DataFrame(data).set_index('id')
            st.markdown(f'**{len(suspects)}** מעסיקים חשודים ככפולים. בדוק את העמודה "לאחד אל המעסיק" ותקן אם צריך.')
            edited = st.data_editor(
                df, key='merge_editor', use_container_width=True,
                disabled=['מעסיק שנוסף', 'ח.פ שנוסף', 'שורות', 'התאמה'],
                column_config={
                    'פעולה': st.column_config.SelectboxColumn('פעולה', options=[MERGE, KEEP, NOT_NOW], required=True),
                    'לאחד אל המעסיק': st.column_config.SelectboxColumn('לאחד אל המעסיק', options=list(target_labels), width='large'),
                })
            todo = edited[edited['פעולה'] != NOT_NOW]
            n_merge = int((todo['פעולה'] == MERGE).sum())
            n_keep = int((todo['פעולה'] == KEEP).sum())
            st.caption(f'יבוצע: איחוד {n_merge} · השארה כמעסיק נפרד {n_keep}')
            if st.button('ביצוע', type='primary', key='merge_run', disabled=todo.empty):
                _run(db, me, todo, by_id, target_labels)

        st.markdown('---')
        st.markdown('**איחוד ידני של שני מעסיקים** (לכל מעסיק, גם כזה שלא ברשימה)')
        all_labels = {label(e): e for e in sorted(employers, key=lambda e: clean_name(e.get('name')))}
        c1, c2 = st.columns(2)
        src = c1.selectbox('המעסיק הכפול (יימחק)', [''] + list(all_labels), key='merge_src')
        dst = c2.selectbox('המעסיק שנשאר', [''] + list(all_labels), key='merge_dst')
        if src and dst and src != dst:
            st.caption(f'כל הנתונים של "{src}" יעברו אל "{dst}", והשם והמספר שלו יישמרו אצלו כשם/מספר נוסף.')
            if st.button('איחוד', key='merge_manual'):
                problems = merge_employers(db, all_labels[src], all_labels[dst], me)
                if problems:
                    st.error('האיחוד לא הושלם, המעסיק הכפול לא נמחק:\n\n' + '\n'.join(problems))
                else:
                    st.success('המעסיקים אוחדו.')
                    st.rerun()


def _run(db, me, todo, by_id, target_labels) -> None:
    done, kept, failed = 0, 0, []
    for eid, row in todo.iterrows():
        src = by_id.get(eid)
        if not src:
            continue
        try:
            if row['פעולה'] == KEEP:
                keep_separate(db, src)
                kept += 1
                continue
            dst = target_labels.get(row['לאחד אל המעסיק'])
            if not dst:
                failed.append(f"{src.get('name')}: לא נבחר מעסיק לאיחוד")
                continue
            problems = merge_employers(db, src, dst, me)
            if problems:
                failed.append(f"{src.get('name')}: " + '; '.join(problems))
            else:
                done += 1
        except Exception as ex:
            failed.append(f"{src.get('name')}: {ex}")
    if failed:
        st.error(f'אוחדו {done}, הושארו {kept}. לא הושלמו:\n\n' + '\n'.join(f'- {f}' for f in failed))
    else:
        st.success(f'אוחדו {done} מעסיקים, הושארו {kept} כמעסיקים נפרדים.')
        st.rerun()
