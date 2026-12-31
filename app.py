from __future__ import annotations
from lyn_writing import writing_page, WRITING_RULES

import calendar
import hashlib
import io
import re
import secrets
import string
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import streamlit as st
from dateutil.relativedelta import relativedelta
from supabase import Client, create_client
from lyn_operations import operations_page
from lyn_management import management_page
from lyn_receipts import upload_receipts, receipt_history
from lyn_unmatched import unmatched_page, ai_knowledge_context
from lyn_knowledge import knowledge_page, faq_context
from lyn_unmatched_board import unmatched_board
from lyn_names import display_name
from lyn_weekly import weekly_page

st.set_page_config(page_title="פורטל לין", page_icon="logo.png" if Path("logo.png").exists() else "📁", layout="wide")

MONTHS_HE = {
    1: "ינואר", 2: "פברואר", 3: "מרץ", 4: "אפריל", 5: "מאי", 6: "יוני",
    7: "יולי", 8: "אוגוסט", 9: "ספטמבר", 10: "אוקטובר", 11: "נובמבר", 12: "דצמבר"
}
ROLES_HE = {"admin": "מנהל מערכת", "referent": "רפרנטית", "payroll": "חשבת שכר"}

st.markdown("""
<style>
html, body, [class*="css"] { direction: rtl; text-align: right; }
[data-testid="stSidebar"] { direction: rtl; }
.status-ok {background:#e8f5e9;border:1px solid #9bd3a1;padding:8px;border-radius:8px;text-align:center;font-weight:700;color:#176b2c}
.status-missing {background:#ffebee;border:1px solid #ef9a9a;padding:8px;border-radius:8px;text-align:center;font-weight:700;color:#a61b29}
.small-muted {color:#6b7280;font-size:.85rem}
</style>
""", unsafe_allow_html=True)


def _secret_value(*names: str):
    """Read a secret from top-level Streamlit secrets, a [supabase] section, or env vars."""
    import os

    for name in names:
        value = st.secrets.get(name)
        if value:
            return str(value).strip()

    section = st.secrets.get("supabase", {})
    for name in names:
        short_name = name.removeprefix("SUPABASE_")
        value = section.get(name) or section.get(short_name) or section.get(short_name.lower())
        if value:
            return str(value).strip()

    for name in names:
        value = os.getenv(name)
        if value:
            return value.strip()
    return None


def require_secrets() -> None:
    url = _secret_value("SUPABASE_URL", "URL")
    public_key = _secret_value("SUPABASE_PUBLISHABLE_KEY", "SUPABASE_KEY", "SUPABASE_ANON_KEY")
    secret_key = _secret_value("SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SERVICE_ROLE_KEY")

    missing = []
    if not url:
        missing.append("SUPABASE_URL")
    if not public_key:
        missing.append("SUPABASE_PUBLISHABLE_KEY")
    if not secret_key:
        missing.append("SUPABASE_SECRET_KEY")

    if missing:
        st.error("חסרים פרטי חיבור ל-Supabase: " + ", ".join(missing))
        st.info("יש להזין את הערכים ב-Streamlit: Manage app → Settings → Secrets, לשמור ולבצע Reboot.")
        st.stop()


@st.cache_resource
def admin_client() -> Client:
    url = _secret_value("SUPABASE_URL", "URL")
    secret_key = _secret_value("SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SERVICE_ROLE_KEY")
    return create_client(url, secret_key)


def auth_client() -> Client:
    url = _secret_value("SUPABASE_URL", "URL")
    public_key = _secret_value("SUPABASE_PUBLISHABLE_KEY", "SUPABASE_KEY", "SUPABASE_ANON_KEY")
    return create_client(url, public_key)

def normalize_email(value: str) -> str:
    return value.strip().lower()


def safe_filename(name: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name)
    return clean[:150] or "upload.xml"


def is_xml_file(filename: str, content: bytes) -> bool:
    if Path(filename).suffix.lower() not in {".xml", ".dat"}:
        return False
    head = content.lstrip()[:100].lower()
    return head.startswith(b"<?xml") or head.startswith(b"<")


def login_screen() -> None:
    st.title("פורטל לין")
    st.caption("חשבות שכר ורפרנטיות רואות רק את המעסיקים ששויכו אליהן.")
    with st.form("login"):
        email = st.text_input("דוא״ל")
        password = st.text_input("סיסמה", type="password")
        submitted = st.form_submit_button("כניסה", use_container_width=True)
    if submitted:
        try:
            result = auth_client().auth.sign_in_with_password({"email": normalize_email(email), "password": password})
            st.session_state.user_id = str(result.user.id)
            st.session_state.user_email = result.user.email
            st.rerun()
        except Exception:
            st.error("פרטי הכניסה אינם נכונים או שהמשתמש אינו פעיל.")


def get_profile(user_id: str) -> dict | None:
    rows = admin_client().table("profiles").select("*").eq("id", user_id).limit(1).execute().data
    return rows[0] if rows else None


def all_rows(make_query, *order: str) -> list[dict]:
    """Every row of a query. Supabase returns at most 1000 rows per request, so read in pages."""
    out: list[dict] = []
    step = 500
    for start in range(0, 500_000, step):
        query = make_query()
        for column in order or ("id",):
            query = query.order(column)
        batch = query.range(start, start + step - 1).execute().data or []
        out += batch
        if len(batch) < step:
            break
    return out


def employers_by_ids(db, ids: list[str]) -> list[dict]:
    rows: list[dict] = []
    for i in range(0, len(ids), 150):  # keep the request URL short
        rows += db.table("employers").select("*").in_("id", ids[i:i + 150]).eq("active", True).execute().data or []
    return sorted(rows, key=lambda e: (e.get("name") or ""))


def assigned_employers(profile: dict) -> list[dict]:
    db = admin_client()
    if profile["role"] == "admin":
        return all_rows(lambda: db.table("employers").select("*").eq("active", True), "name", "id")
    links = all_rows(lambda: db.table("user_employers").select("employer_id").eq("user_id", profile["id"]), "employer_id")
    ids = list(dict.fromkeys(x["employer_id"] for x in links))
    if not ids:
        return []
    return employers_by_ids(db, ids)


def month_start(year: int, month: int) -> str:
    return date(year, month, 1).isoformat()


def upload_map(employer_ids: list[str], year: int) -> dict[tuple[str, int], dict]:
    if not employer_ids:
        return {}
    start = date(year, 1, 1).isoformat()
    end = date(year + 1, 1, 1).isoformat()
    rows = (admin_client().table("uploads").select("*")
            .in_("employer_id", employer_ids).gte("report_month", start).lt("report_month", end)
            .execute().data)
    return {(r["employer_id"], int(r["report_month"][5:7])): r for r in rows}


def dashboard(profile: dict) -> None:
    employers = assigned_employers(profile)
    st.title("סטטוס קבצים לפי מעסיק")
    if not employers:
        st.warning("עדיין לא שויכו אליך מעסיקים. יש לפנות למנהל המערכת.")
        return

    current = date.today()
    c1, c2, c3 = st.columns([1, 1, 2])
    with c1:
        year = st.selectbox("שנת דיווח", list(range(current.year - 2, current.year + 2)), index=2)
    with c2:
        months_count = st.selectbox("חודשים להצגה", [6, 12], index=1)
    with c3:
        search = st.text_input("חיפוש מעסיק")

    selected_months = list(range(1, 13))[-months_count:]
    employers = [e for e in employers if search.lower() in e["name"].lower()]
    uploads = upload_map([e["id"] for e in employers], year)

    header = st.columns([2.4] + [1] * len(selected_months))
    header[0].markdown("**מעסיק**")
    for col, m in zip(header[1:], selected_months):
        col.markdown(f"**{MONTHS_HE[m]}**")

    for employer in employers:
        row = st.columns([2.4] + [1] * len(selected_months))
        row[0].markdown(f"**{employer['name']}**  \n<span class='small-muted'>{employer.get('employer_number') or ''}</span>", unsafe_allow_html=True)
        for col, m in zip(row[1:], selected_months):
            item = uploads.get((employer["id"], m))
            if item:
                when = datetime.fromisoformat(item["uploaded_at"].replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M")
                col.markdown(f"<div class='status-ok'>✓<br><small>{when}</small></div>", unsafe_allow_html=True)
            else:
                col.markdown("<div class='status-missing'>חסר</div>", unsafe_allow_html=True)
        st.divider()


def upload_page(profile: dict) -> None:
    st.title("העלאת קבצים")
    employers = assigned_employers(profile)
    if not employers:
        st.warning("לא שויכו אליך מעסיקים.")
        return
    employer_by_name = {f"{e['name']} ({e.get('employer_number') or 'ללא מספר'})": e for e in employers}
    current = date.today().replace(day=1) - relativedelta(months=1)

    kind = st.radio("סוג העלאה", ["קובצי שכר (XML/DAT)", "אסמכתאות העברה בנקאית"], horizontal=True)
    if kind == "אסמכתאות העברה בנקאית":
        upload_receipts(profile, admin_client(), employers, current, MONTHS_HE)
        return

    with st.form("upload_form", clear_on_submit=True):
        employer_label = st.selectbox("מעסיק", list(employer_by_name))
        c1, c2 = st.columns(2)
        year = c1.selectbox("שנה", list(range(date.today().year - 2, date.today().year + 2)), index=2)
        month = c2.selectbox("חודש", list(MONTHS_HE), index=current.month - 1, format_func=lambda x: MONTHS_HE[x])
        uploaded_file = st.file_uploader("קובץ XML או DAT", type=["xml", "dat"])
        notes = st.text_input("הערה (לא חובה)")
        replace = st.checkbox("החלפת קובץ שכבר הועלה לאותו חודש")
        submit = st.form_submit_button("העלאה", use_container_width=True)

    if submit:
        if uploaded_file is None:
            st.error("יש לבחור קובץ.")
            return
        content = uploaded_file.getvalue()
        if len(content) > 10 * 1024 * 1024:
            st.error("הקובץ גדול מ-10MB.")
            return
        if not is_xml_file(uploaded_file.name, content):
            st.error("הקובץ אינו נראה כקובץ XML/DAT תקין.")
            return

        employer = employer_by_name[employer_label]
        report_month = month_start(year, month)
        db = admin_client()
        existing = (db.table("uploads").select("*").eq("employer_id", employer["id"])
                    .eq("report_month", report_month).limit(1).execute().data)
        if existing and not replace:
            st.error("כבר קיים קובץ למעסיק ולחודש שנבחרו. סמנו 'החלפת קובץ' כדי לעדכן.")
            return

        digest = hashlib.sha256(content).hexdigest()[:12]
        storage_path = f"{employer['id']}/{year}/{month:02d}/{uuid.uuid4()}_{digest}_{safe_filename(uploaded_file.name)}"
        try:
            db.storage.from_("xml-files").upload(storage_path, content, {"content-type": "application/xml", "upsert": "false"})
            payload = {
                "employer_id": employer["id"], "report_month": report_month,
                "file_name": uploaded_file.name, "storage_path": storage_path,
                "uploaded_by": profile["id"], "file_size": len(content), "notes": notes or None,
            }
            if existing:
                old = existing[0]
                db.table("uploads").update(payload).eq("id", old["id"]).execute()
                try:
                    db.storage.from_("xml-files").remove([old["storage_path"]])
                except Exception:
                    pass
            else:
                db.table("uploads").insert(payload).execute()
            st.success(f"הקובץ של {employer['name']} לחודש {MONTHS_HE[month]} {year} הועלה בהצלחה.")
        except Exception as exc:
            st.error(f"ההעלאה נכשלה: {exc}")


def history_page(profile: dict) -> None:
    st.title("היסטוריית העלאות")
    kind = st.radio("סוג קובץ", ["קובצי שכר", "אסמכתאות העברה בנקאית"], horizontal=True, key="history_kind")
    if kind == "אסמכתאות העברה בנקאית":
        receipt_history(admin_client(), assigned_employers(profile), "history_receipts")
        return
    employers = assigned_employers(profile)
    ids = [e["id"] for e in employers]
    if not ids:
        return
    names = {e["id"]: e["name"] for e in employers}
    db = admin_client()
    rows = (db.table("uploads").select("*").in_("employer_id", ids)
            .order("uploaded_at", desc=True).limit(500).execute().data or [])
    if not rows:
        st.info("עדיין לא הועלו קבצים.")
        return
    df = pd.DataFrame(rows)
    df["מעסיק"] = df["employer_id"].map(names)
    df["חודש דיווח"] = pd.to_datetime(df["report_month"]).dt.strftime("%m/%Y")
    df["הועלה בתאריך"] = pd.to_datetime(df["uploaded_at"], utc=True).dt.tz_convert("Asia/Jerusalem").dt.strftime("%d/%m/%Y %H:%M")
    df["סוג"] = df["file_kind"] if "file_kind" in df else "העלאה"
    df = df.rename(columns={"file_name": "שם קובץ", "notes": "הערה"})
    st.dataframe(df[["מעסיק", "חודש דיווח", "סוג", "שם קובץ", "הועלה בתאריך", "הערה"]], use_container_width=True, hide_index=True)
    selected = st.selectbox("בחירת קובץ", rows, format_func=lambda r: f"{names[r['employer_id']]} | {r['report_month'][5:7]}/{r['report_month'][:4]} | {r.get('file_kind') or 'העלאה'} | {r['file_name']}")
    if selected:
        try:
            content = db.storage.from_("xml-files").download(selected["storage_path"])
            st.download_button("⬇️ הורדה", content, file_name=selected["file_name"], mime="application/xml")
        except Exception as exc:
            st.error(f"לא ניתן להוריד את הקובץ: {exc}")
        st.divider()
        st.subheader("מחיקת קובץ")
        st.warning("מחיקה קבועה של הקובץ והרשומה שלו. אין אפשרות לשחזר דרך הפורטל.")
        confirm = st.checkbox("אני מאשר/ת את מחיקת הקובץ", key=f"del_{selected['id']}")
        if st.button("🗑️ מחיקת הקובץ", disabled=not confirm):
            try:
                # Delete database metadata only after Storage confirms removal.
                result = db.storage.from_("xml-files").remove([selected["storage_path"]])
                if isinstance(result, list) and any(isinstance(x,dict) and x.get('error') for x in result):
                    raise RuntimeError(str(result))
                db.table("uploads").delete().eq("id", selected["id"]).eq("employer_id", selected["employer_id"]).execute()
                st.rerun()
            except Exception as exc:
                st.error(f"המחיקה נכשלה; בדוק את Storage ואת הרשומה: {exc}")



def _clean_text(value) -> str:
    if value is None or pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "null"} else text


def _normalize_match(value) -> str:
    text = _clean_text(value).lower()
    return re.sub(r"[\s\-_.\"'׳״()]+", "", text)


def _normalize_employer_number(value) -> str | None:
    text = _clean_text(value)
    if not text:
        return None
    if text.endswith(".0"):
        text = text[:-2]
    digits = re.sub(r"\D", "", text)
    return digits or text


def _valid_email(value) -> bool:
    email = normalize_email(_clean_text(value))
    return bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email))


def _temporary_password(length: int = 14) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#%"
    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in password)
                and any(c.isupper() for c in password)
                and any(c.isdigit() for c in password)):
            return password


def _read_import_workbook(uploaded_file) -> tuple[pd.DataFrame, pd.DataFrame]:
    content = uploaded_file.getvalue()
    workbook = pd.ExcelFile(io.BytesIO(content))

    if "מעסיקים לייבוא" not in workbook.sheet_names:
        raise ValueError("חסר גיליון בשם 'מעסיקים לייבוא'. יש להשתמש בקובץ הייבוא שהוכן למערכת.")
    if "משתמשי משרדים" not in workbook.sheet_names:
        raise ValueError("חסר גיליון בשם 'משתמשי משרדים'.")

    employers_df = pd.read_excel(
        io.BytesIO(content), sheet_name="מעסיקים לייבוא", dtype=str
    ).fillna("")
    users_df = pd.read_excel(
        io.BytesIO(content), sheet_name="משתמשי משרדים", dtype=str
    ).fillna("")

    required_employer_cols = {"שם מעסיק", "ח.פ./מזהה", "משרד רו״ח"}
    required_user_cols = {"משרד רו״ח", "מייל חשבת שכר"}
    missing_e = required_employer_cols - set(employers_df.columns)
    missing_u = required_user_cols - set(users_df.columns)
    if missing_e:
        raise ValueError("חסרות עמודות בגיליון מעסיקים: " + ", ".join(sorted(missing_e)))
    if missing_u:
        raise ValueError("חסרות עמודות בגיליון משתמשים: " + ", ".join(sorted(missing_u)))

    return employers_df, users_df


def _chunks(items: list[dict], size: int = 300):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _valid_uuid(value) -> bool:
    """Return True only for a real UUID value."""
    if value is None:
        return False
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan", "null"}:
        return False
    try:
        uuid.UUID(text)
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def import_excel_data(uploaded_file, create_users: bool) -> dict:
    employers_df, users_df = _read_import_workbook(uploaded_file)
    db = admin_client()

    # ---------- Clean workbook data ----------
    employers_df["שם מעסיק"] = employers_df["שם מעסיק"].map(_clean_text)
    employers_df["ח.פ./מזהה"] = employers_df["ח.פ./מזהה"].map(_normalize_employer_number)
    employers_df["משרד רו״ח"] = employers_df["משרד רו״ח"].map(_clean_text)

    if "רפרנטית LYN" not in employers_df.columns:
        employers_df["רפרנטית LYN"] = ""
    employers_df["רפרנטית LYN"] = employers_df["רפרנטית LYN"].map(_clean_text)

    employers_df = employers_df[employers_df["שם מעסיק"] != ""].copy()

    users_df["משרד רו״ח"] = users_df["משרד רו״ח"].map(_clean_text)
    users_df["מייל חשבת שכר"] = users_df["מייל חשבת שכר"].map(
        lambda value: normalize_email(_clean_text(value))
    )
    users_df = users_df[
        (users_df["משרד רו״ח"] != "")
        & users_df["מייל חשבת שכר"].map(_valid_email)
    ].drop_duplicates(subset=["משרד רו״ח", "מייל חשבת שכר"])

    # ---------- Employers ----------
    existing_employers = (
        all_rows(lambda: db.table("employers").select("*"), "id")
    )

    by_number = {
        str(item["employer_number"]): item
        for item in existing_employers
        if item.get("employer_number")
    }
    by_name = {
        _normalize_match(item.get("name")): item
        for item in existing_employers
        if item.get("name")
    }

    inserted_count = 0
    new_employers: list[dict] = []
    seen_keys: set[str] = set()

    for _, row in employers_df.iterrows():
        name = _clean_text(row["שם מעסיק"])
        number = _normalize_employer_number(row["ח.פ./מזהה"])
        normalized_name = _normalize_match(name)

        unique_key = f"number:{number}" if number else f"name:{normalized_name}"
        if unique_key in seen_keys:
            continue
        seen_keys.add(unique_key)

        existing = by_number.get(number) if number else by_name.get(normalized_name)

        if existing:
            existing_id = existing.get("id")
            if _valid_uuid(existing_id):
                update_data = {
                    "name": name,
                    "active": True,
                }
                if number:
                    update_data["employer_number"] = number

                (
                    db.table("employers")
                    .update(update_data)
                    .eq("id", str(existing_id))
                    .execute()
                )
            continue

        new_employers.append(
            {
                "name": name,
                "employer_number": number,
                "active": True,
            }
        )

    for chunk in _chunks(new_employers, 150):
        response = db.table("employers").insert(chunk).execute()
        inserted_count += len(response.data or [])

    # Reload from Supabase, so every employer now has a real UUID.
    all_employers = all_rows(lambda: db.table("employers").select("*"), "id")

    by_number = {
        str(item["employer_number"]): item
        for item in all_employers
        if item.get("employer_number") and _valid_uuid(item.get("id"))
    }
    by_name = {
        _normalize_match(item.get("name")): item
        for item in all_employers
        if item.get("name") and _valid_uuid(item.get("id"))
    }

    # ---------- Payroll users ----------
    profiles = all_rows(lambda: db.table("profiles").select("*"), "id")
    profile_by_email = {
        normalize_email(item.get("email", "")): item
        for item in profiles
        if item.get("email") and _valid_uuid(item.get("id"))
    }

    new_credentials: list[dict] = []
    user_errors: list[str] = []
    office_users: dict[str, list[dict]] = {}

    for _, row in users_df.iterrows():
        office = _clean_text(row["משרד רו״ח"])
        email = normalize_email(_clean_text(row["מייל חשבת שכר"]))
        profile = profile_by_email.get(email)

        if profile is None and create_users:
            temporary_password = _temporary_password()

            try:
                created = db.auth.admin.create_user(
                    {
                        "email": email,
                        "password": temporary_password,
                        "email_confirm": True,
                        "user_metadata": {
                            "full_name": email.split("@")[0]
                        },
                    }
                )

                created_user = getattr(created, "user", None)
                user_id = getattr(created_user, "id", None)

                if not _valid_uuid(user_id):
                    raise ValueError(
                        "Supabase לא החזיר מזהה משתמש תקין."
                    )

                profile_data = {
                    "id": str(user_id),
                    "full_name": email.split("@")[0],
                    "email": email,
                    "role": "payroll",
                    "office_name": office,
                    "active": True,
                }

                (
                    db.table("profiles")
                    .upsert(profile_data, on_conflict="id")
                    .execute()
                )

                profile = profile_data
                profile_by_email[email] = profile

                new_credentials.append(
                    {
                        "משרד רו״ח": office,
                        "מייל": email,
                        "סיסמה זמנית": temporary_password,
                    }
                )

            except Exception as exc:
                # A user may already exist in Auth but not in profiles.
                # We keep the error visible instead of inserting a fake UUID.
                user_errors.append(f"{email}: {exc}")
                continue

        elif profile is not None:
            profile_id = profile.get("id")

            if not _valid_uuid(profile_id):
                user_errors.append(
                    f"{email}: למשתמש קיים מזהה לא תקין."
                )
                continue

            update_data = {
                "role": "payroll",
                "office_name": office,
                "active": True,
            }

            (
                db.table("profiles")
                .update(update_data)
                .eq("id", str(profile_id))
                .execute()
            )
            profile.update(update_data)

        if profile and _valid_uuid(profile.get("id")):
            office_key = _normalize_match(office)
            office_users.setdefault(office_key, []).append(profile)

    # Add every existing active payroll user to the office map.
    refreshed_profiles = (
        db.table("profiles")
        .select("*")
        .eq("active", True)
        .execute()
        .data
        or []
    )

    for item in refreshed_profiles:
        if (
            item.get("role") == "payroll"
            and item.get("office_name")
            and _valid_uuid(item.get("id"))
        ):
            office_key = _normalize_match(item["office_name"])
            office_users.setdefault(office_key, []).append(item)

    # Remove duplicate users inside each office.
    for office_key, office_profiles in list(office_users.items()):
        unique_profiles = {}
        for item in office_profiles:
            profile_id = str(item.get("id", ""))
            if _valid_uuid(profile_id):
                unique_profiles[profile_id] = item
        office_users[office_key] = list(unique_profiles.values())

    referents = {
        _normalize_match(item.get("full_name")): item
        for item in refreshed_profiles
        if (
            item.get("role") == "referent"
            and item.get("full_name")
            and _valid_uuid(item.get("id"))
        )
    }

    # ---------- User ↔ employer links ----------
    links_to_add: set[tuple[str, str]] = set()
    unmatched_offices: set[str] = set()
    unmatched_referents: set[str] = set()

    for _, row in employers_df.iterrows():
        employer_number = _normalize_employer_number(row["ח.פ./מזהה"])
        employer_name = _clean_text(row["שם מעסיק"])

        employer = (
            by_number.get(employer_number)
            if employer_number
            else by_name.get(_normalize_match(employer_name))
        )

        if not employer or not _valid_uuid(employer.get("id")):
            continue

        employer_id = str(employer["id"])
        office_name = _clean_text(row["משרד רו״ח"])
        office_key = _normalize_match(office_name)
        payroll_profiles = office_users.get(office_key, [])

        if office_name and not payroll_profiles:
            unmatched_offices.add(office_name)

        for payroll_profile in payroll_profiles:
            user_id = payroll_profile.get("id")
            if _valid_uuid(user_id):
                links_to_add.add((str(user_id), employer_id))

        referent_name = _clean_text(row.get("רפרנטית LYN", ""))
        if referent_name:
            referent = referents.get(_normalize_match(referent_name))

            if referent and _valid_uuid(referent.get("id")):
                links_to_add.add(
                    (str(referent["id"]), employer_id)
                )
            else:
                unmatched_referents.add(referent_name)

    existing_links = all_rows(
        lambda: db.table("user_employers").select("user_id,employer_id"), "user_id", "employer_id"
    )

    existing_link_set = {
        (str(item["user_id"]), str(item["employer_id"]))
        for item in existing_links
        if (
            _valid_uuid(item.get("user_id"))
            and _valid_uuid(item.get("employer_id"))
        )
    }

    new_links = [
        {
            "user_id": user_id,
            "employer_id": employer_id,
        }
        for user_id, employer_id in sorted(links_to_add)
        if (
            _valid_uuid(user_id)
            and _valid_uuid(employer_id)
            and (user_id, employer_id) not in existing_link_set
        )
    ]

    links_added = 0
    for chunk in _chunks(new_links, 250):
        response = db.table("user_employers").insert(chunk).execute()
        links_added += len(response.data or [])

    return {
        "employers_in_file": len(employers_df),
        "employers_added": inserted_count,
        "users_in_file": len(users_df),
        "users_created": len(new_credentials),
        "links_added": links_added,
        "credentials": new_credentials,
        "unmatched_offices": sorted(unmatched_offices),
        "unmatched_referents": sorted(unmatched_referents),
        "user_errors": user_errors,
    }


def excel_import_tab() -> None:
    st.subheader("ייבוא מעסיקים ומשתמשים מאקסל")
    st.write(
        "העלה את הקובץ **LYN_ייבוא_מעסיקים_ומשרדים.xlsx**. "
        "המערכת תוסיף מעסיקים, תיצור חשבות שכר חדשות ותשייך לכל חשבת את כל המעסיקים של משרד רואי החשבון שלה."
    )
    st.warning("מומלץ לבצע את הייבוא פעם אחת בלבד. הרצה חוזרת לא אמורה ליצור כפילויות, אלא להשלים נתונים חסרים.")

    import_file = st.file_uploader(
        "בחירת קובץ Excel",
        type=["xlsx"],
        key="excel_import_file",
    )
    create_users = st.checkbox(
        "ליצור אוטומטית משתמשים לחשבות שכר שלא קיימות",
        value=True,
        help="לכל משתמש חדש תיווצר סיסמה זמנית שניתן להוריד בסיום.",
    )

    if import_file is not None:
        try:
            employers_df, users_df = _read_import_workbook(import_file)
            c1, c2 = st.columns(2)
            c1.metric("מעסיקים בקובץ", len(employers_df))
            c2.metric("חשבונות חשבות שכר בקובץ", len(users_df))
        except Exception as exc:
            st.error(str(exc))
            return

    if st.button(
        "ייבוא הכול למערכת",
        type="primary",
        use_container_width=True,
        disabled=import_file is None,
    ):
        with st.spinner("מייבא מעסיקים, משתמשים ושיוכים... זה עשוי לקחת כמה דקות."):
            try:
                result = import_excel_data(import_file, create_users=create_users)
                st.session_state["last_import_result"] = result
                st.success("הייבוא הסתיים בהצלחה.")
            except Exception as exc:
                st.error(f"הייבוא נכשל: {exc}")

    result = st.session_state.get("last_import_result")
    if result:
        c1, c2, c3 = st.columns(3)
        c1.metric("מעסיקים חדשים", result["employers_added"])
        c2.metric("משתמשים חדשים", result["users_created"])
        c3.metric("שיוכים חדשים", result["links_added"])

        if result["credentials"]:
            credentials_df = pd.DataFrame(result["credentials"])
            st.warning("הורד ושמור את הסיסמאות הזמניות עכשיו. הן אינן נשמרות להצגה חוזרת.")
            st.dataframe(credentials_df, use_container_width=True, hide_index=True)
            st.download_button(
                "הורדת משתמשים וסיסמאות",
                credentials_df.to_csv(index=False).encode("utf-8-sig"),
                file_name="LYN_משתמשים_וסיסמאות_זמניות.csv",
                mime="text/csv",
                use_container_width=True,
            )

        if result["unmatched_offices"]:
            with st.expander("משרדים ללא משתמש חשבת שכר"):
                st.write(result["unmatched_offices"])
        if result["unmatched_referents"]:
            with st.expander("רפרנטיות שלא נמצאה להן התאמה"):
                st.write(result["unmatched_referents"])
        if result["user_errors"]:
            with st.expander("שגיאות ביצירת משתמשים"):
                st.write(result["user_errors"])

def admin_page(profile: dict) -> None:
    if profile["role"] != "admin":
        st.error("אין הרשאה לעמוד זה.")
        return
    st.title("ניהול מערכת")
    db = admin_client()
    tab1, tab2, tab3, tab4, tab5 = st.tabs(["מעסיקים", "משתמשים", "שיוכים", "ייבוא מאקסל", "השוואה לרשימת מעסיקים"])

    with tab1:
        with st.form("new_employer", clear_on_submit=True):
            name = st.text_input("שם מעסיק")
            number = st.text_input("ח.פ./מספר מעסיק")
            if st.form_submit_button("הוספת מעסיק"):
                try:
                    if not name.strip():
                        raise ValueError("חסר שם מעסיק")
                    db.table("employers").insert({"name": name.strip(), "employer_number": number.strip() or None}).execute()
                    st.success(f"המעסיק {name.strip()} נוסף.")
                except Exception as exc:
                    st.error(f"לא ניתן להוסיף: {exc}")
        employers = all_rows(lambda: db.table("employers").select("*"), "name", "id")
        st.caption(f"{len(employers)} מעסיקים")
        st.dataframe(pd.DataFrame(employers), use_container_width=True, hide_index=True)

    with tab2:
        st.info("יצירת משתמש חדש נעשית ב-Supabase: Authentication → Users → Add user. לאחר מכן המשתמש מופיע כאן אוטומטית.")
        profiles = db.table("profiles").select("*").order("full_name").execute().data
        if profiles:
            labels = {f"{p['full_name']} | {p['email']}": p for p in profiles}
            label = st.selectbox("בחירת משתמש לעריכה", list(labels))
            p = labels[label]
            with st.form("edit_user"):
                full_name = st.text_input("שם מלא", p["full_name"])
                role = st.selectbox("תפקיד", list(ROLES_HE), index=list(ROLES_HE).index(p["role"]), format_func=lambda x: ROLES_HE[x])
                office = st.text_input("משרד רו״ח / מחלקה", p.get("office_name") or "")
                active = st.checkbox("פעיל", p["active"])
                if st.form_submit_button("שמירה"):
                    db.table("profiles").update({"full_name": full_name, "role": role, "office_name": office or None, "active": active}).eq("id", p["id"]).execute()
                    st.success("המשתמש עודכן.")
                    st.rerun()

    with tab3:
        profiles = db.table("profiles").select("*").eq("active", True).order("full_name").execute().data
        employers = all_rows(lambda: db.table("employers").select("*").eq("active", True), "name", "id")
        if profiles and employers:
            p_labels = {f"{p['full_name']} ({ROLES_HE[p['role']]})": p for p in profiles}
            selected_p_label = st.selectbox("משתמש", list(p_labels), key="assign_user")
            selected_p = p_labels[selected_p_label]
            current_links = all_rows(
                lambda: db.table("user_employers").select("employer_id").eq("user_id", selected_p["id"]), "employer_id"
            )
            current_ids = {x["employer_id"] for x in current_links}
            # Two employers can share a name: show the number so both can be chosen.
            e_labels: dict[str, dict] = {}
            for e in employers:
                label = e["name"]
                if label in e_labels or any(o["name"] == label for o in employers if o["id"] != e["id"]):
                    label = f"{e['name']} ({e.get('employer_number') or e['id'][:8]})"
                e_labels[label] = e
            chosen = st.multiselect(
                "מעסיקים שיופיעו למשתמש", list(e_labels),
                default=[n for n, e in e_labels.items() if e["id"] in current_ids],
                key=f"assign_employers_{selected_p['id']}",
            )
            st.caption(f"{len(chosen)} מעסיקים משויכים")
            if st.button("שמירת שיוכים", type="primary"):
                chosen_ids = {e_labels[n]["id"] for n in chosen}
                # Only links to employers shown here may be removed (inactive ones stay).
                shown_ids = {e["id"] for e in employers}
                removed = [i for i in current_ids if i in shown_ids and i not in chosen_ids]
                added = [i for i in chosen_ids if i not in current_ids]
                try:
                    for i in range(0, len(removed), 150):
                        db.table("user_employers").delete().eq("user_id", selected_p["id"]).in_("employer_id", removed[i:i + 150]).execute()
                    for i in range(0, len(added), 500):
                        db.table("user_employers").insert(
                            [{"user_id": selected_p["id"], "employer_id": e} for e in added[i:i + 500]]
                        ).execute()
                    st.success(f"השיוכים נשמרו: נוספו {len(added)}, הוסרו {len(removed)}.")
                except Exception as exc:
                    st.error(f"השמירה נכשלה: {exc}")

    with tab4:
        excel_import_tab()

    with tab5:
        from lyn_employer_list import compare_page
        compare_page(db, profile.get("id"))


# ---------- LYN internal tools (admin / referent only) ----------
IMPORTANT_FILES_BUCKET = "lyn-important-files"
XML_VALIDATOR_URL = "https://lyn-xml-validator.streamlit.app/"


def important_files_page(profile: dict) -> None:
    if profile.get("role") not in {"admin", "referent"}:
        st.error("אין הרשאה.")
        return
    st.title("קבצים חשובים")
    st.caption("טפסים, אישורים, מכתבים ונהלי עבודה לשימוש צוות LYN.")
    db = admin_client()
    try:
        db.storage.get_bucket(IMPORTANT_FILES_BUCKET)
        objects = db.storage.from_(IMPORTANT_FILES_BUCKET).list()
    except Exception:
        st.error("לא ניתן לגשת למאגר הקבצים. יש ליצור ב-Supabase Storage באקט פרטי בשם lyn-important-files.")
        return

    if profile["role"] == "admin":
        with st.expander("העלאת קובץ חדש", expanded=False):
            file = st.file_uploader("בחר קובץ", type=["pdf", "docx", "xlsx", "txt", "md", "png", "jpg"])
            display = st.text_input("שם תצוגה לקובץ (אפשר בעברית)", value=Path(file.name).stem if file else "", key=f"important_name_{file.name if file else 'empty'}")
            if st.button("שמירת קובץ", disabled=file is None or not display.strip(), type="primary"):
                if file.size > 15 * 1024 * 1024:
                    st.error("הקובץ גדול מ-15MB.")
                else:
                    try:
                        import mimetypes
                        # Prefix with a UUID to prevent accidental overwriting.
                        import base64
                        suffix = Path(file.name).suffix.lower()
                        title = display.strip()
                        if not title.lower().endswith(suffix):
                            title += suffix
                        if len(title.encode("utf-8")) > 180 or any(c in title for c in ("/", "\\", "\n", "\r")):
                            raise ValueError("שם הקובץ ארוך מדי או כולל תווים אסורים.")
                        encoded = base64.urlsafe_b64encode(title.encode("utf-8")).decode("ascii").rstrip("=")
                        key = f"{uuid.uuid4().hex}__b64__{encoded}{suffix}"
                        db.storage.from_(IMPORTANT_FILES_BUCKET).upload(
                            key, file.getvalue(), {"content-type": mimetypes.guess_type(file.name)[0] or "application/octet-stream", "upsert": "false"}
                        )
                        st.success("הקובץ נשמר.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"העלאה נכשלה: {exc}")

    files = [item for item in objects if item.get("name") and item.get("id")]
    if not files:
        st.info("עדיין לא הועלו קבצים.")
        return
    search = st.text_input("חיפוש קובץ")
    for item in sorted(files, key=lambda x: x["name"].lower()):
        key = item["name"]
        display_name = key.split("__", 1)[-1]
        if display_name.startswith("b64__"):
            try:
                import base64
                encoded = display_name[5:].rsplit(".", 1)[0]
                display_name = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
            except (ValueError, UnicodeError):
                pass
        if search and search.lower() not in display_name.lower():
            continue
        with st.expander(display_name):
            try:
                content = db.storage.from_(IMPORTANT_FILES_BUCKET).download(key)
                st.download_button("הורדת הקובץ", content, file_name=display_name, key=f"get_{key}")
            except Exception as exc:
                st.error(f"ההורדה נכשלה: {exc}")
            if profile["role"] == "admin":
                confirm = st.checkbox("אישור מחיקה", key=f"confirm_{key}")
                if st.button("מחיקת קובץ", key=f"remove_{key}", disabled=not confirm):
                    try:
                        db.storage.from_(IMPORTANT_FILES_BUCKET).remove([key])
                        st.rerun()
                    except Exception as exc:
                        st.error(f"המחיקה נכשלה: {exc}")


def ai_assistant_page(profile: dict) -> None:
    if profile.get("role") not in {"admin", "referent"}:
        st.error("אין הרשאה.")
        return
    st.title("עוזר AI מקצועי")
    st.caption("ייעוץ מקצועי וניסוח פניות לאי־שיוכים. אין שליחה אוטומטית של מיילים.")
    chat_tab, knowledge_tab, workflow_tab, writing_tab = st.tabs(["💬 שאלות לעוזר AI", "📚 מרכז ידע", "📨 טיפול באי־שיוכים וטיוטות מייל", "✍️ ניסוח הודעות ומיילים"])
    with writing_tab:
        writing_page(_secret_value("OPENAI_API_KEY"))
    with knowledge_tab:
        knowledge_page()
    with workflow_tab:
        unmatched_page(profile)
    with chat_tab:
        _ai_chat_content(profile)


def _ai_chat_content(profile: dict) -> None:
    api_key = _secret_value("OPENAI_API_KEY")
    if not api_key:
        st.info("להפעלת הצ'אט, מנהל המערכת צריך להוסיף OPENAI_API_KEY ל-Streamlit Secrets. עד אז הצ'אט אינו פעיל.")
        return
    if "lyn_ai_messages" not in st.session_state:
        st.session_state.lyn_ai_messages = []
    for message in st.session_state.lyn_ai_messages:
        with st.chat_message(message["role"]):
            st.write(message["content"])
    question = st.chat_input("מה תרצי לדעת?")
    if not question:
        return
    if len(question) > 3000:
        st.warning("נא לקצר את השאלה ל-3,000 תווים.")
        return
    st.session_state.lyn_ai_messages.append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.write(question)
    with st.chat_message("assistant"):
        try:
            import json
            from urllib.request import Request, urlopen
            system = ("אתה עוזר מקצועי לצוות תפעול פנסיוני בישראל. ענה בעברית, בקצרה, "
                      "בצורה עניינית ומעשית, עם צעדים ברורים. אל תמציא נהלים או עובדות. "
                      "אם אינך בטוח, ציין מה צריך לבדוק ולמי לפנות. "
                      "אין לך גישה למיילים, לאינטרנט בזמן אמת או למאגר המסמכים, "
                      "ואסור לטעון שבדקת אותם. אל תבקש נתוני עובדים מזהים או מידע אישי רגיש. "
                      "ליצירת טיוטת מייל עם פרטי מעסיק מלאים הפנה ללשונית טיפול באי־שיוכים. "
                      "אין להמציא כתובות מייל או להבטיח שיוך לפני אישור הגוף המוסדי. "
                      + WRITING_RULES + "\n" + ai_knowledge_context() + faq_context() + "\nהפרד בין נוהל LYN שנמסר על ידי המנהל לבין ידע כללי או הצעת AI; סמן תוכן שממתין לאישור במפורש. אל תמציא מספרי חשבונות בנק או שיעורי הפרשה. כאשר חסר מידע, הפנה למקור המתאים.")
            payload = {"model": "gpt-4.1-mini", "messages": [{"role": "system", "content": system}] + st.session_state.lyn_ai_messages[-12:], "temperature": 0.2, "max_tokens": 550}
            req = Request("https://api.openai.com/v1/chat/completions", data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"}, method="POST")
            with urlopen(req, timeout=35) as response:
                answer = json.load(response)["choices"][0]["message"]["content"]
            st.write(answer)
            st.session_state.lyn_ai_messages.append({"role": "assistant", "content": answer})
        except Exception:
            st.error("לא ניתן לקבל תשובה כרגע. בדוק את מפתח ה-API ואת הגישה לשירות.")
            st.session_state.lyn_ai_messages.pop()
    if st.button("ניקוי השיחה"):
        st.session_state.lyn_ai_messages = []
        st.rerun()


def xml_validator_page(profile: dict) -> None:
    if profile.get("role") not in {"admin", "referent"}:
        st.error("אין הרשאה.")
        return
    from lyn_fixer import fixer_page
    fixer_page(profile, admin_client(), MONTHS_HE)


def main() -> None:
    require_secrets()
    if "user_id" not in st.session_state:
        login_screen()
        return
    profile = get_profile(st.session_state.user_id)
    if not profile or not profile.get("active"):
        st.session_state.clear()
        st.error("המשתמש אינו פעיל.")
        return

    with st.sidebar:
        if Path("logo.png").exists():
            st.image("logo.png", width=170)
        else:
            st.subheader("LYN")
        st.write(display_name(profile.get("full_name"), profile.get("email")))
        st.caption(f"{ROLES_HE[profile['role']]} · {profile.get('office_name') or ''}")
        if profile["role"] in {"admin", "referent"}:
            pages = ["לקוחות", "סטטוס שבועי", "תיקון קבצים", "אי־שיוכים", "עוזר AI", "קבצים חשובים", "העלאת קובץ", "היסטוריית קבצים", "סטטוס חודשי"]
        else:
            pages = ["העלאת קובץ", "היסטוריית קבצים", "סטטוס חודשי"]
        if profile["role"] == "admin":
            pages.extend(["בקרה ניהולית", "ניהול מערכת"])
        # A shared link to a weekly status (?page=weekly&rep=...&week=...) opens that screen once.
        if st.query_params.get("page") == "weekly" and not st.session_state.get("qp_nav_done"):
            st.session_state["qp_nav_done"] = True
            st.session_state["nav_target"] = "סטטוס שבועי"
        if st.session_state.get("nav_target") in pages:
            st.session_state["main_nav"]=st.session_state.pop("nav_target")
        page = st.radio("תפריט", pages, key="main_nav")
        if st.button("יציאה"):
            st.session_state.clear()
            st.rerun()

    if profile["role"] in {"admin", "referent"}:
        # תיקוני אובדן כושר עבודה שנעשו בתיקון קבצים – התראה לרפרנטית של המעסיק
        from lyn_aka import aka_alerts_banner
        aka_alerts_banner(profile, admin_client(), assigned_employers(profile))

    if page == "לקוחות" and profile["role"] in {"admin", "referent"}:
        operations_page(profile, admin_client(), assigned_employers(profile))
    elif page == "סטטוס שבועי" and profile["role"] in {"admin", "referent"}:
        weekly_page(profile, admin_client(), assigned_employers(profile))
    elif page == "אי־שיוכים" and profile["role"] in {"admin", "referent"}:
        unmatched_board(profile, admin_client(), assigned_employers(profile))
    elif page == "בקרה ניהולית" and profile["role"] == "admin": management_page(profile, admin_client(), assigned_employers(profile))
    elif page == "עוזר AI": ai_assistant_page(profile)
    elif page == "קבצים חשובים": important_files_page(profile)
    elif page == "תיקון קבצים": xml_validator_page(profile)
    elif page == "העלאת קובץ": upload_page(profile)
    elif page == "היסטוריית קבצים": history_page(profile)
    elif page == "סטטוס חודשי": dashboard(profile)
    elif page == "ניהול מערכת" and profile["role"] == "admin": admin_page(profile)
    else: st.error("אין הרשאה.")


if __name__ == "__main__":
    main()
