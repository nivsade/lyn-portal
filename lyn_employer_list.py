"""Compare a master list of employers (name + company number / ID number) with the portal and fix it.

Finds, for every employer in the list: the portal employer it is (by number, any of its
other numbers, or name), employers that exist twice in the portal, a number to replace
(a company number starting with 51 always wins over an ID number), and employers missing
from the portal. Nothing changes until the admin approves the actions.
"""
from __future__ import annotations

import io
import re
from collections import defaultdict

import pandas as pd
import streamlit as st

from lyn_employer_match import (SUGGEST_FROM, add_alias, clean_name, label, load_aliases, merge_employers,
                                name_map, number_map, suggest)
from lyn_feedback import norm, pages

OK, NUMBER, DUPLICATE, MAYBE, MISSING, NAME = (
    '✅ תקין', '🔢 מספר לעדכון', '👥 כפול בפורטל', '❓ אולי קיים בשם אחר', '➕ חסר בפורטל', '🔤 שם שונה')
DO_NUMBER, DO_MERGE, DO_LINK, DO_CREATE, DO_NAME, SKIP = (
    'לעדכן מספר', 'לאחד', 'לשייך למעסיק המוצע', 'ליצור מעסיק', 'לעדכן שם לפי הרשימה', 'לא עכשיו')
ACTIONS = {NUMBER: [DO_NUMBER, SKIP], DUPLICATE: [DO_MERGE, SKIP], MAYBE: [DO_LINK, DO_CREATE, SKIP],
           MISSING: [DO_CREATE, SKIP], NAME: [DO_NAME, SKIP]}
ORDER = [DUPLICATE, NUMBER, MAYBE, MISSING, NAME]


# ---------------------------------------------------------------- numbers

def number_rank(number: str | None) -> int:
    """Lower is preferred: company number (51...) > other corporate numbers (5...) > ID number."""
    n = norm(number)
    if not n.isdigit():
        return 9
    if n.startswith('51'):
        return 0
    if len(n) == 9 and n[0] == '5':
        return 1
    return 2


def best_number(numbers) -> str | None:
    found = [norm(n) for n in numbers if n and norm(n).isdigit()]
    return min(found, key=number_rank) if found else None


def valid_check_digit(number: str | None) -> bool:
    """Israeli ID / company number check digit."""
    n = norm(number)
    if not (n.isdigit() and len(n) == 9):
        return False
    total = 0
    for i, ch in enumerate(n):
        d = int(ch) * (1 if i % 2 == 0 else 2)
        total += d - 9 if d > 9 else d
    return total % 10 == 0


# ---------------------------------------------------------------- the list

def _cells_to_entry(cells: list) -> dict | None:
    cells = [str(c).strip() if c is not None else '' for c in cells]
    cells = [c[:-2] if re.fullmatch(r'\d+\.0', c) else c for c in cells]
    numbers = [c for c in cells if re.fullmatch(r'\d{5,9}', c)]
    if not numbers:
        return None
    names = [c for c in cells if c and not re.fullmatch(r'[\d.\s-]*', c)]
    name = names[0] if names else ''
    return {'name': name, 'number': norm(numbers[-1])}


def parse_list(text: str = '', raw: bytes | None = None, filename: str = '') -> list[dict]:
    rows = []
    if raw is not None:
        if filename.lower().endswith('.csv'):
            table = pd.read_csv(io.BytesIO(raw), header=None, dtype=str).fillna('').values.tolist()
        else:
            table = pd.read_excel(io.BytesIO(raw), header=None, dtype=str).fillna('').values.tolist()
    else:
        table = [re.split(r'\t|\s{3,}', line) for line in text.splitlines() if line.strip()]
    for cells in table:
        e = _cells_to_entry(cells)
        if e:
            rows.append(e)
    return rows


def group_list(rows: list[dict]) -> list[dict]:
    """One employer per number; rows with the same name and different numbers are one employer too."""
    groups: list[dict] = []
    by_number, by_name = {}, {}
    for r in rows:
        key = clean_name(r['name']) if clean_name(r['name']) not in ('', '0') else None
        g = by_number.get(r['number']) or (by_name.get(key) if key else None)
        if not g:
            g = {'names': [], 'numbers': [], 'lines': 0}
            groups.append(g)
        g['lines'] += 1
        if r['name'] and r['name'] not in g['names'] and clean_name(r['name']) != '0':
            g['names'].append(r['name'])
        if r['number'] not in g['numbers']:
            g['numbers'].append(r['number'])
        by_number[r['number']] = g
        if key:
            by_name[key] = g
    for g in groups:
        g['name'] = max(g['names'], key=len) if g['names'] else ''
        g['best'] = best_number(g['numbers'])
    return groups


# ---------------------------------------------------------------- comparison

def compare(groups: list[dict], employers: list[dict], aliases: list[dict], by_number: dict, linked: set) -> tuple[list[dict], list[dict]]:
    by_id = {e['id']: e for e in employers}
    names = name_map(employers, aliases)
    seen, out = set(), []
    for g in groups:
        ids = set()
        for n in g['numbers']:
            ids |= by_number.get(n, set())
        if g['name'] and clean_name(g['name']) not in ('', '0'):
            ids |= names.get(clean_name(g['name']), set())
        ids = {i for i in ids if i in by_id}
        seen |= ids
        row = {'group': g, 'portal': [by_id[i] for i in ids], 'target': None, 'score': None}
        if not ids:
            best, score = suggest(g['name'], g['best'], employers, aliases) if g['name'] else (None, 0)
            if best and score >= SUGGEST_FROM:
                row.update(state=MAYBE, target=best, score=score)
                seen.add(best['id'])
            else:
                row['state'] = MISSING
        elif len(ids) > 1:
            # keep the employer with the best number, then the one with referents
            keep = min(row['portal'], key=lambda e: (number_rank(e.get('employer_number')), e['id'] not in linked))
            row.update(state=DUPLICATE, target=keep)
        else:
            e = row['portal'][0]
            row['target'] = e
            wanted = best_number(g['numbers'] + [e.get('employer_number')])
            unknown = [n for n in g['numbers'] if e['id'] not in by_number.get(n, set())]
            if (wanted and wanted != norm(e.get('employer_number'))) or unknown:
                row['state'] = NUMBER
            elif g['name'] and clean_name(g['name']) != clean_name(e.get('name')):
                row['state'] = NAME
            else:
                row['state'] = OK
        out.append(row)
    extra = [e for e in employers if e['id'] not in seen]
    return out, extra


def _apply(db, me, row: dict, action: str, by_number: dict) -> str | None:
    """Returns a problem, or None."""
    g, target = row['group'], row['target']
    if action == SKIP:
        return None
    if action == DO_CREATE:
        number = g['best']
        if by_number.get(number):
            return f'המספר {number} כבר קיים בפורטל'
        db.table('employers').insert({'name': g['name'] or number, 'employer_number': number, 'active': True}).execute()
        created = db.table('employers').select('id').eq('employer_number', number).execute().data or []
        if created:
            by_number[number] = {created[0]['id']}
        for n in g['numbers']:
            if n != number and created:
                add_alias(db, created[0]['id'], n, None, me)
                by_number[n] = {created[0]['id']}
        return None
    if action == DO_MERGE:
        for other in row['portal']:
            if other['id'] == target['id']:
                continue
            problems = merge_employers(db, other, target, me)
            if problems:
                return '; '.join(problems)
            for ids in by_number.values():
                if other['id'] in ids:
                    ids.discard(other['id'])
                    ids.add(target['id'])
        target = dict(target)  # the kept employer may now need the better number
    if action in (DO_MERGE, DO_NUMBER, DO_LINK):
        current = norm(target.get('employer_number')) if target.get('employer_number') else None
        others = [n for n in g['numbers'] if n != current]
        wanted = best_number(g['numbers'] + ([current] if current else []))
        if wanted and wanted != current:
            owner = by_number.get(wanted, set()) - {target['id']}
            if owner and action != DO_MERGE:
                return f'המספר {wanted} שייך למעסיק אחר בפורטל; צריך לאחד קודם'
            # free the number first if it was saved as an alias, then make it the main number
            db.table('lyn_employer_aliases').delete().eq('alias_number', wanted).execute()
            db.table('employers').update({'employer_number': wanted}).eq('id', target['id']).execute()
            by_number[wanted] = {target['id']}
            if current:
                add_alias(db, target['id'], current, target.get('name'), me)
        for n in others:
            if n != wanted:
                add_alias(db, target['id'], n, g['name'] or None, me)
                by_number[n] = {target['id']}
        return None
    if action == DO_NAME:
        db.table('employers').update({'name': g['name']}).eq('id', target['id']).execute()
        add_alias(db, target['id'], None, target.get('name'), me)
        return None
    return None


def compare_page(db, me: str | None) -> None:
    st.subheader('השוואה לרשימת מעסיקים')
    st.caption('מדביקים את הרשימה (שם מעסיק ומספר, ישירות מ-Excel) או מעלים קובץ. הפורטל מחפש כל מעסיק לפי המספר, '
               'לפי מספרים נוספים שנשמרו אצלו ולפי השם, ומציג מה צריך לעדכן. שום דבר לא משתנה עד שלוחצים "ביצוע". '
               'כשלמעסיק יש גם ח.פ וגם ת.ז, המספר הראשי יהיה הח.פ (מתחיל ב-51), והשני נשמר כמספר נוסף.')
    aliases = load_aliases(db)
    if aliases is None:
        st.warning('צריך להריץ קודם ב-Supabase את migrations/2026-12-employer-aliases.sql.')
        return
    c1, c2 = st.columns([2, 1])
    text = c1.text_area('הדבקת הרשימה', height=160, key='emp_list_text', placeholder='שם מעסיק<TAB>ח.פ')
    f = c2.file_uploader('או קובץ Excel / CSV', type=['xlsx', 'csv'], key='emp_list_file')
    rows = parse_list(raw=f.getvalue(), filename=f.name) if f else parse_list(text)
    if not rows:
        return
    groups = group_list(rows)
    employers = pages(db.table('employers').select('id,name,employer_number,active'), 'id')
    by_number = number_map(db, aliases)
    linked = {r['employer_id'] for r in pages(db.table('user_employers').select('employer_id,user_id'), 'employer_id')}
    # The comparison (name similarity over all employers) is slow; reuse it while nothing changed.
    memo_key = hash((tuple((r['name'], r['number']) for r in rows), tuple(sorted((e['id'], e.get('name') or '', e.get('employer_number') or '') for e in employers)),
                     tuple(sorted((a['employer_id'], a.get('alias_number') or '', a.get('alias_name') or '') for a in aliases))))
    memo = st.session_state.get('_emp_list_memo')
    if memo and memo[0] == memo_key:
        result, extra = memo[1]
    else:
        result, extra = compare(groups, employers, aliases, by_number, linked)
        st.session_state['_emp_list_memo'] = (memo_key, (result, extra))

    count = defaultdict(int)
    for r in result:
        count[r['state']] += 1
    st.markdown(f'ברשימה **{len(rows)}** שורות = **{len(groups)}** מעסיקים · בפורטל **{len(employers)}** מעסיקים')
    cols = st.columns(6)
    for col, state in zip(cols, [OK] + ORDER):
        col.metric(state, count[state])
    repeated = [g for g in groups if g['lines'] > 1 or len(g['numbers']) > 1]
    if repeated:
        st.caption('מעסיקים שמופיעים ברשימה יותר מפעם אחת (אוחדו להשוואה): ' +
                   ' · '.join(f"{g['name'] or '(ללא שם)'} ({', '.join(g['numbers'])})" for g in repeated))
    bad = [n for g in groups for n in g['numbers'] if len(n) == 9 and not valid_check_digit(n)]
    if bad:
        st.caption('מספרים שספרת הביקורת שלהם לא תקינה (כדאי לבדוק): ' + ', '.join(bad))

    todo = [r for r in result if r['state'] != OK]
    todo.sort(key=lambda r: (ORDER.index(r['state']), clean_name(r['group']['name'])))
    if todo:
        data = []
        for i, r in enumerate(todo):
            g = r['group']
            portal = ' | '.join(label(e) for e in r['portal']) or (label(r['target']) + ' (מוצע)' if r['target'] else '')
            wanted = g['best']
            if r['target'] is not None and r['state'] != MISSING:
                wanted = best_number(g['numbers'] + [r['target'].get('employer_number')])
            default = ACTIONS[r['state']][0]
            if r['state'] == MISSING and not g['name']:
                default = SKIP
            if r['state'] == NAME:
                default = SKIP
            data.append({'i': i, 'מצב': r['state'], 'פעולה': default,
                         'ברשימה': g['name'] or '(ללא שם)', 'מספרים ברשימה': ', '.join(g['numbers']),
                         'בפורטל': portal, 'מספר ראשי אחרי העדכון': wanted or '',
                         'התאמה': f"{round(r['score'] * 100)}%" if r['score'] else ''})
        df = pd.DataFrame(data).set_index('i')
        st.markdown('#### מה לעדכן')
        st.caption('בכל שורה בוחרים פעולה. "כפול בפורטל": כל הכפולים מאוחדים למעסיק אחד, עם האי־שיוכים, הקבצים והשיוכים שלהם. '
                   '"שם שונה" מוצג לידיעה, וברירת המחדל היא לא לשנות את השם.')
        edited = st.data_editor(
            df, key='emp_list_editor', use_container_width=True,
            disabled=['מצב', 'ברשימה', 'מספרים ברשימה', 'בפורטל', 'מספר ראשי אחרי העדכון', 'התאמה'],
            column_config={'פעולה': st.column_config.SelectboxColumn(
                'פעולה', options=sorted({a for v in ACTIONS.values() for a in v}), required=True)})
        chosen = {i: a for i, a in edited['פעולה'].items() if a != SKIP and a in ACTIONS[todo[i]['state']]}
        wrong = [i for i, a in edited['פעולה'].items() if a != SKIP and a not in ACTIONS[todo[i]['state']]]
        if wrong:
            st.warning(f'{len(wrong)} שורות עם פעולה שלא מתאימה למצב שלהן; הן לא יבוצעו.')
        summary = defaultdict(int)
        for a in chosen.values():
            summary[a] += 1
        st.caption('יבוצע: ' + (' · '.join(f'{a} {n}' for a, n in summary.items()) or 'כלום'))
        if st.button('ביצוע', type='primary', key='emp_list_run', disabled=not chosen):
            problems = []
            live = number_map(db)
            for i in sorted(chosen, key=lambda i: ORDER.index(todo[i]['state'])):
                try:
                    p = _apply(db, me, todo[i], chosen[i], live)
                except Exception as ex:
                    p = str(ex)
                if p:
                    problems.append(f"{todo[i]['group']['name'] or todo[i]['group']['best']}: {p}")
            if problems:
                st.error(f'בוצעו {len(chosen) - len(problems)} מתוך {len(chosen)}. לא הושלמו:\n\n' +
                         '\n'.join(f'- {p}' for p in problems))
            else:
                st.success(f'בוצעו {len(chosen)} עדכונים.')
                st.rerun()
    else:
        st.success('כל המעסיקים ברשימה תואמים לפורטל.')

    if extra:
        _extra_section(db, me, extra, [r['target'] for r in result if r['target'] and r['state'] != MISSING], aliases)


DEL, INACTIVE, MERGE_TO, KEEP_IT = 'למחוק', 'להפוך ללא פעיל', 'לאחד אל המוצע', 'להשאיר'


def _counts(db, table: str, order: str) -> dict:
    out = defaultdict(int)
    try:
        for r in pages(db.table(table).select(f'employer_id,{order}'), order):
            out[r['employer_id']] += 1
    except Exception:
        pass
    return out


def delete_employer(db, employer: dict) -> None:
    eid = employer['id']
    paths = [u['storage_path'] for u in (db.table('uploads').select('storage_path').eq('employer_id', eid).execute().data or [])
             if u.get('storage_path')]
    for table in ('lyn_feedback_cases', 'lyn_feedback_rows', 'lyn_monthly_tracking', 'lyn_debts', 'uploads'):
        try:
            db.table(table).delete().eq('employer_id', eid).execute()
        except Exception:
            pass
    db.table('employers').delete().eq('id', eid).execute()
    if paths:
        try:
            db.storage.from_('xml-files').remove(paths)
        except Exception:
            pass


def _extra_section(db, me, extra: list[dict], in_list: list[dict], aliases) -> None:
    st.markdown(f'#### מעסיקים בפורטל שלא נמצאו ברשימה ({len(extra)})')
    st.caption('אם הרשימה כוללת את כל המעסיקים, אלה כנראה מיותרים. לכל אחד מוצע המעסיק הדומה לו ביותר מהרשימה. '
               '"לאחד אל המוצע" מעביר אליו את האי־שיוכים והקבצים, ושומר את השם והמספר כשם/מספר נוסף. '
               '"למחוק" מוחק את המעסיק עם כל מה ששמור עליו. מי שיש לו קבצים או רפרנטית מסומן כברירת מחדל "להשאיר".')
    files = _counts(db, 'uploads', 'id')
    rows = _counts(db, 'lyn_feedback_rows', 'row_key')
    links = _counts(db, 'user_employers', 'user_id')
    targets = {t['id']: t for t in in_list}
    data = []
    for e in sorted(extra, key=lambda e: clean_name(e.get('name'))):
        best, score = suggest(e.get('name'), e.get('employer_number'), list(targets.values()), aliases)
        has_data = files[e['id']] or links[e['id']]
        if best and score >= SUGGEST_FROM:
            action = MERGE_TO
        elif has_data:
            action = KEEP_IT
        else:
            action = DEL
        data.append({'id': e['id'], 'פעולה': action, 'מעסיק': e.get('name') or '', 'מספר': e.get('employer_number') or '',
                     'קבצים': files[e['id']], 'שורות אי־שיוך': rows[e['id']], 'רפרנטיות': links[e['id']],
                     'הכי דומה ברשימה': label(best) if best else '', 'התאמה': f'{round(score * 100)}%' if best else '',
                     '_target': best['id'] if best else None})
    df = pd.DataFrame(data).set_index('id')
    edited = st.data_editor(
        df.drop(columns=['_target']), key='emp_extra_editor', use_container_width=True,
        disabled=['מעסיק', 'מספר', 'קבצים', 'שורות אי־שיוך', 'רפרנטיות', 'הכי דומה ברשימה', 'התאמה'],
        column_config={'פעולה': st.column_config.SelectboxColumn('פעולה', options=[DEL, MERGE_TO, INACTIVE, KEEP_IT], required=True)})
    plan = {eid: a for eid, a in edited['פעולה'].items() if a != KEEP_IT}
    n = defaultdict(int)
    for a in plan.values():
        n[a] += 1
    st.caption('יבוצע: ' + (' · '.join(f'{a} {c}' for a, c in n.items()) or 'כלום'))
    risky = [eid for eid, a in plan.items() if a == DEL and (df.at[eid, 'קבצים'] or df.at[eid, 'שורות אי־שיוך'])]
    if risky:
        st.warning(f'{len(risky)} מהמעסיקים למחיקה יש להם קבצים או אי־שיוכים, והם יימחקו יחד איתם.')
    sure = st.checkbox('בדקתי את הרשימה ואני מאשר', key='emp_extra_sure') if n[DEL] else True
    if st.button('ביצוע למעסיקים שלא ברשימה', key='emp_extra_run', disabled=not plan or not sure):
        by_id = {e['id']: e for e in extra}
        problems = []
        for eid, action in plan.items():
            e = by_id[eid]
            try:
                if action == DEL:
                    delete_employer(db, e)
                elif action == INACTIVE:
                    db.table('employers').update({'active': False}).eq('id', eid).execute()
                elif action == MERGE_TO:
                    target = targets.get(df.at[eid, '_target'])
                    if not target:
                        problems.append(f"{e.get('name')}: אין מעסיק מוצע")
                        continue
                    p = merge_employers(db, e, target, me)
                    if p:
                        problems.append(f"{e.get('name')}: " + '; '.join(p))
            except Exception as ex:
                problems.append(f"{e.get('name')}: {ex}")
        if problems:
            st.error('לא הושלמו:\n\n' + '\n'.join(f'- {p}' for p in problems))
        else:
            st.success('בוצע.')
            st.rerun()
