"""LYN unmatched-deposit workflow: draft-only, no external mail sending."""
import re
from urllib.parse import quote
import streamlit as st

# Collection addresses per institution and product, from the LYN guide (מיילים_גבייה.xlsx).
# 'כללי' is the institution's general operator address, used when no product address is listed.
# 'סיום העסקה' is used when the error is about unpaid leave / end of employment.
GUIDE = 'לפי מדריך LYN'
GENERAL = 'כתובת כללית של הגוף – אין במדריך כתובת גבייה ייעודית למוצר'
PRODUCTS = ['פנסיה', 'ביטוח מנהלים', 'גמל', 'השתלמות']
ROUTES = {
    'כלל': {'פנסיה': 'takanotpensia@clal-ins.co.il, sherutmetafel@clal-ins.co.il', 'ביטוח מנהלים': 'takanotha@clal-ins.co.il',
            'גמל': 'takanotgemel@clal-ins.co.il, sherutmetafel@clal-ins.co.il',
            'השתלמות': 'takanotgemel@clal-ins.co.il, sherutmetafel@clal-ins.co.il',
            'כללי': 'sherutmetafel@clal-ins.co.il'},
    'מגדל': {'פנסיה': 'maslekashirut@migdal.co.il', 'ביטוח מנהלים': 'mislaka@migdal.co.il, sherutmasleka@migdal.co.il',
             'גמל': 'metafelgemel3@migdal.co.il', 'השתלמות': 'metafelgemel3@migdal.co.il',
             'כללי': 'metafel@migdal.co.il'},
    'הראל': {'פנסיה': 'memshakpens@harel-ins.co.il', 'גמל': 'memshakpens@harel-ins.co.il',
             'השתלמות': 'memshakpens@harel-ins.co.il', 'ביטוח מנהלים': 'vikin@harel-ins.co.il, gviahaim@harel-ins.co.il',
             'סיום העסקה': 'syum-haasaka@harel-ins.co.il'},
    'הפניקס': {'פנסיה': 'Gmerkazi@fnx.co.il', 'השתלמות': 'AmitL3@fnx.co.il', 'גמל': 'gemel-mtf@fnx.co.il',
               'ביטוח מנהלים': 'mtf@fnx.co.il'},
    'מנורה': {'פנסיה': 'gmetafel@menoramivt.co.il', 'ביטוח מנהלים': 'moked-maasik@menora.co.il'},
    'מור': {'פנסיה': 'Gemel.Gvia@more.co.il', 'גמל': 'Gemel.Gvia@more.co.il', 'השתלמות': 'Gemel.Gvia@more.co.il',
            'כללי': 'masikim@more.co.il'},
    'אלטשולר שחם': {'כללי': 'maasikim@altshul.co.il'},
    'ילין לפידות': {'כללי': 'maasikxml@yl-invest.co.il'},
    'אינפיניטי': {'פנסיה': 'pensya@infinity.co.il', 'כללי': 'infinity@infinity.co.il'},
    'אנליסט': {'גמל': 'mgemel@analyst.co.il', 'השתלמות': 'mgemel@analyst.co.il', 'כללי': 'likuimmaasikim@analyst.co.il'},
    'מיטב': {'גמל': 'gemel@meitav.co.il', 'השתלמות': 'gemel@meitav.co.il', 'כללי': 'metafelim@meitav.co.il',
             'סיום העסקה': 'Siyomavoda@Meitav.co.il'},
}
# How the institution may be written in reports (checked in this order).
INSURER_NAMES = [('הראל', 'הראל'), ('מגדל', 'מגדל'), ('מקפת', 'מגדל'), ('כלל', 'כלל'), ('פניקס', 'הפניקס'),
                 ('מנורה', 'מנורה'), ('מבטחים', 'מנורה'), ('אלטשולר', 'אלטשולר שחם'), ('ילין', 'ילין לפידות'),
                 ('אינפיניטי', 'אינפיניטי'), ('אנליסט', 'אנליסט'), ('מיטב', 'מיטב'), ('מור', 'מור')]
END_OF_WORK = ('סיום העסקה', 'סיום עבודה', 'חל"ת', 'חל״ת', 'היעדר שכר', '161')


def insurer_of(text: str) -> str | None:
    """Institution named in the text. Short names must be whole words ("מסלול כללי" is not כלל)."""
    words = set(re.findall(r'[\w"״׳\']+', text or ''))
    for word, insurer in INSURER_NAMES:
        if word in ('כלל', 'מור'):
            if word in words:
                return insurer
        elif word in (text or ''):
            return insurer
    return None


def product_of(fund_name: str) -> str:
    if 'פנסי' in fund_name or 'מקפת' in fund_name:
        return 'פנסיה'
    if 'השתלמות' in fund_name:
        return 'השתלמות'
    if any(w in fund_name for w in ('גמל', 'תגמולים', 'פיצויים')):
        return 'גמל'
    return 'ביטוח מנהלים'


def route(insurer: str | None, product: str, error: str = '') -> tuple[str, str]:
    """(addresses, why). Addresses may be several, comma separated."""
    routes = ROUTES.get(insurer or '', {})
    if not routes:
        return '', 'הגוף לא נמצא במדריך'
    if any(w in (error or '') for w in END_OF_WORK) and routes.get('סיום העסקה'):
        return routes['סיום העסקה'], f'{insurer} · סיום העסקה / חל״ת · {GUIDE}'
    if routes.get(product):
        return routes[product], f'{insurer} · גבייה {product} · {GUIDE}'
    if routes.get('כללי'):
        return routes['כללי'], f'{insurer} · {GENERAL}'
    return '', f'{insurer} · אין במדריך כתובת ל{product}'


ISSUES = {
    'שגיאה 43 – קליטת הפקדה': {
        'steps': [
            'בדרך כלל מדובר בשיוך ידני שביצעה חברת הביטוח או בדיווח כפול. זו השערת עבודה, לא אישור שהכסף שויך.',
            'אתרי את חודש השכר, שם העובד, תעודת הזהות ושם קובץ הדיווח.',
            'שלחי לחברה מייל קצר: "היי, מדוע לא שויך?" ואחריו חודש, שם, ת.ז. ושם קובץ.',
            'המתיני לתשובה ובדקי שיוך בפועל. אין צורך לשדר שוב רק בגלל שגיאה 43 ללא בירור.',
        ],
        'ask': 'מדוע לא שויך?',
    },
    'השבת כספים יזומה': {
        'steps': ['בדקי אילו חודשים הוחזרו והאם יש החזרים גם בחודשים האחרונים.', 'בדקי אם קיימת כיום קרן פעילה; אם לא, בקשי מהמעסיק/סוכן הביטוח להסדיר.', 'לאחר אישור הקרן והסדרת הכספים, הכיני דיווח רטרואקטיבי לחודשים הרלוונטיים ובדקי קליטה.'],
        'ask': 'מהי סיבת ההחזר, אילו חודשים הוחזרו והאם קיימת קרן פעילה לקליטת הפקדות?',
    },
    'אי-השלמת מסמכים': {
        'steps': ['בדקי אילו מסמכים חסרים ואם הקרן פעילה.', 'פני למעסיק כדי שישלים פתיחה/מסמכים מול הסוכן או הגוף המוסדי.', 'לאחר אישור קליטה, בדקי את ההפקדות שלא נקלטו.'],
        'ask': 'אילו מסמכים חסרים והאם הפוליסה פעילה ומוכנה לקליטת הפקדות?',
    },
    'חוסר תשלום / אכ״ע': {
        'steps': ['בדקי בפרטים הנוספים במסלקה את אחוז אכ״ע שדווח.', 'בררי מול הודיה או חברת הביטוח את האחוז הנכון בפוליסה.', 'העבירי לחשבת השכר את השיעור המאומת לתיקון להבא; בדקי אם נדרשת השלמה לחודש הנוכחי.'],
        'ask': 'מהו שיעור אכ״ע הנדרש לפי הפוליסה, ומהו ההפרש הכספי הנדרש אם קיים?',
    },
    'אי התאמה לחוקת הפיצול – תיקון קובץ': {
        'steps': [
            'פתחי את קובץ ה-XML המקורי במערכת התיקון והכיני עותק עבודה; שמרי את המקור ללא שינוי.',
            'הסירי מעותק הדיווח המיועד לשידור חוזר את כל הקופות שאינן קשורות לשגיאה, והשאירי רק את הקופה הנוכחית.',
            'בדקי את רכיבי ההפקדה: תגמולי עובד 6%–7%, תגמולי מעסיק 6.5%–7.5%, פיצויים 6%–8.33% – אלה הטווחים בנוהל LYN, בכפוף להסכם, לסוג המוצר ולדין החל.',
            'בדקי אם סטייה נגרמה מעיגול של סכומים קטנים. אם נדרש תיקון חלוקה, התאימי אותו רק לפי שיעורי ההפקדה המחייבים בפועל ולא באופן שרירותי.',
            'ודאי שסכום ההפקדה הכולל לפני ואחרי התיקון זהה, שכל רכיב תואם את החבות ושאין שינוי בהפקדות של קופות אחרות.',
            'העלי מחדש למסלקה את הקובץ המתוקן של הקופה הרלוונטית בלבד, לאחר אישור הנתונים, ובדקי היזון חוזר ושיוך בפועל.',
        ],
        'ask': 'נא לפרט מה אינו תואם בחוקת הפיצול ואילו שיעורים נדרשים לפי תנאי הקופה.',
    },
    'שגיאה 19 – תקרת הפקדה': {
        'steps': [
            'הבחיני בין שגיאת תקרת הפקדה לפי תקנה 19 לבין שגיאת חוקת הפיצול – אלו אינן בהכרח אותה שגיאה.',
            'בדקי את פירוט השגיאה, המוצר, סכומי ההפקדה והוראות הגוף המוסדי.',
            'אל תתקני אחוזי פיצול כפתרון אוטומטי לשגיאת תקרה; בקשי הבהרה מהגוף במקרה הצורך.',
        ],
        'ask': 'מהי תקרת ההפקדה הרלוונטית ומה בדיוק נדרש לתיקון הדיווח?',
    },
    'אחר / טרם אומת נוהל': {
        'steps': ['בדקי פירוט השגיאה במסלקה, קובץ מקורי ואסמכתת תשלום.', 'פני לחברה לקבלת סיבה ופעולה מתקנת מדויקת.', 'אל תבצעי תיקון כספי לפני אישור הנתונים.'],
        'ask': 'האם הכספים שויכו בפועל? אם לא, מה סיבת הדחייה המדויקת ואיזו פעולה נדרשת?',
    },
}

def unmatched_page(profile):
    st.title('טיפול באי־שיוכים')
    st.caption('מדריך תפעולי ויצירת טיוטות. אין שליחת מייל אוטומטית.')
    c1, c2 = st.columns(2)
    with c1:
        insurer = st.selectbox('חברה מוסדית', list(ROUTES))
        product = st.selectbox('סוג מוצר', PRODUCTS)
        issue = st.selectbox('סוג שגיאה', list(ISSUES))
    with c2:
        employer = st.text_input('שם המעסיק *')
        hp = st.text_input('ח.פ. / מזהה מעסיק *')
        month = st.text_input('חודש שכר (MMYYYY או MM/YYYY)', placeholder='072026')
    c3, c4 = st.columns(2)
    with c3:
        insured = st.text_input('שם המבוטח')
        insured_id = st.text_input('ת.ז. המבוטח')
        filename = st.text_input('שם קובץ הדיווח')
    with c4:
        amount = st.text_input('סכום הפקדה (אם ידוע)')
        transfer = st.text_input('פרטי אסמכתת העברה (אם קיימת)')
    with st.expander('מה עושים במקרה הזה?', expanded=True):
        for i, step in enumerate(ISSUES[issue]['steps'], 1):
            st.write(f'{i}. {step}')
    address, status = route(insurer, product, issue)
    st.write('**כתובת לפנייה:**', address or 'אין במדריך כתובת למוצר זה')
    st.caption(f'ניתוב: {status}.')
    if not employer.strip() or not hp.strip():
        st.info('יש למלא שם מעסיק ומספר ח.פ./מזהה כדי ליצור טיוטה.')
        return
    if not re.fullmatch(r'[0-9]{8,9}', hp.strip()):
        st.warning('מספר המעסיק צריך להכיל 8–9 ספרות. בדקי את המספר לפני שימוש.')
        return
    clean_month = re.sub(r"[^0-9]", "", month.strip())
    if month.strip() and not re.fullmatch(r"(0[1-9]|1[0-2])20[0-9]{2}", clean_month):
        st.warning('יש להזין חודש שכר בפורמט 072026 או 07/2026.')
        return
    subject = f'{employer.strip()} – ח.פ. {hp.strip()} – {issue}' + (f' – שכר {clean_month}' if clean_month else '')
    if issue == 'שגיאה 43 – קליטת הפקדה':
        if not (clean_month and insured.strip() and re.fullmatch(r"[0-9]{8,9}", insured_id.strip()) and filename.strip()):
            st.info('לנוסח שגיאה 43 יש למלא חודש שכר, שם מבוטח, ת.ז. ושם קובץ בנוסף לשם המעסיק ולח.פ.')
            return
        body = f'היי,\n\nמדוע לא שויך?\n\nחודש {clean_month} {insured.strip()} {insured_id.strip()}\n\n{filename.strip()}'
    else:
        body = '\n'.join([
            'היי,', '',
            f'מעסיק: {employer.strip()} | ח.פ.: {hp.strip()}',
            f'נושא: {issue}',
            f'מוצר: {product}',
            f'חודש שכר: {clean_month or "[להשלמה]"}',
            f'מבוטח: {insured.strip() or "[להשלמה]"}',
            f'ת.ז.: {insured_id.strip() or "[להשלמה]"}',
            f'שם קובץ: {filename.strip() or "[להשלמה]"}',
            f'סכום: {amount.strip() or "[אם רלוונטי]"}',
            f'אסמכתת העברה: {transfer.strip() or "[יש לצרף אם רלוונטי]"}', '',
            ISSUES[issue]['ask'],
        ])
    st.subheader('טיוטת הודעה')
    st.text_input('נושא', subject)
    st.text_area('תוכן ההודעה', body, height=310)
    st.download_button('הורדת טיוטת מייל', data=f'אל: {address or "[כתובת לא מאומתת]"}\nנושא: {subject}\n\n{body}', file_name='lyn_unmatched_email.txt', mime='text/plain')
    if address:
        mailto = f'mailto:{quote(address)}?subject={quote(subject)}&body={quote(body)}'
        st.link_button('פתיחת טיוטה בתוכנת המייל', mailto)
    st.caption('לפני השליחה: בדקי את כתובת החברה, את פרטי העובד, את שם הקובץ ואת האסמכתאות. אין לשלוח פרטים שאינם נחוצים.')


def ai_knowledge_context() -> str:
    """Curated internal SOP and routing hints; no live email access."""
    lines = ["ידע תפעולי פנימי של LYN בנושא אי־שיוכים; יש לוודא נתונים מול הגוף המוסדי:"]
    for issue, info in ISSUES.items():
        lines.append(f"סוג: {issue}. שלבים: " + " ".join(info["steps"]))
    lines.append("ניתוב כתובות לפי גוף ומוצר; דרוש אימות פירושו שאין להמליץ על כתובת כמאומתת:")
    for insurer, products in ROUTES.items():
        for product, address in products.items():
            lines.append(f"{insurer} / {product}: {address}")
    lines.append('בשגיאה 43 יש לנסח מייל קצר בדיוק במבנה: היי, / מדוע לא שויך? / חודש MMYYYY שם עובד ת.ז. / שם קובץ. ללא פירוט מיותר בגוף המייל. שם המעסיק והח.פ. חובה בכותרת.')
    lines.append('בשגיאת חוקת הפיצול: להעלות מחדש קובץ XML, להשאיר רק את הקופה הנוכחית, לבדוק שיעורים 6–7, 6.5–7.5, 6–8.33 ולשמור סך הפקדה זהה; לבצע רק תיקון שתואם חבות אמיתית. אין לבלבל עם שגיאת תקרת הפקדה 19.')
    lines.append("בכל טיוטת פנייה נושא המייל חייב לכלול שם מעסיק וח.פ.; אם חסרים יש לבקש אותם בלשונית הטיפול. אין לשדר דיווח כפול או לשנות רכיבי הפרשה ללא אימות.")
    return "\n".join(lines)
