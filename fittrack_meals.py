"""FitTrack: connect a meal report to the Make automation."""
import html
import json
import math
import os
import re
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlsplit

import streamlit as st

from fittrack.database import get_profile
from fittrack.pages import GOAL_LABELS


class MealResponseError(ValueError):
    """Make did not return a complete, recognized result."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid_webhook(url):
    try:
        parsed = urlsplit(url)
        return (
            parsed.scheme == "https"
            and bool(re.fullmatch(r"hook(?:\.[a-z0-9-]+)?\.make\.com", parsed.hostname or ""))
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and bool(parsed.path.strip("/"))
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def parse_response(body):
    normalized = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    header, marker, reply = normalized.partition("---REPLY---")
    if not marker:
        raise MealResponseError("incomplete_response")
    fields = {}
    for line in header.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fields[key.strip().upper()] = value.strip()
    status = fields.get("STATUS")
    if status == "missing_weight":
        return {"status": status}
    if status != "ok":
        raise MealResponseError("unknown_status")

    food = fields.get("FOOD", "")
    if not food or len(food) > 500:
        raise MealResponseError("invalid_food")
    result = {"status": "ok", "food": food}
    for key in ("WEIGHT", "CALORIES", "PROTEIN", "REMAINING"):
        try:
            value = float(fields[key])
        except (KeyError, ValueError):
            raise MealResponseError("invalid_numbers") from None
        if not math.isfinite(value) or (key != "REMAINING" and value < 0):
            raise MealResponseError("invalid_numbers")
        if key == "WEIGHT" and value == 0:
            raise MealResponseError("invalid_weight")
        result[key.lower()] = value
    reply = reply.strip()
    if not reply or len(reply) > 12000:
        raise MealResponseError("invalid_reply")
    result["reply"] = reply
    return result


def send_meal(url, payload):
    if not valid_webhook(url):
        raise ValueError("invalid_webhook")
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8", "Accept": "text/plain"},
        method="POST",
    )
    # One POST only. Retrying after a timeout can insert duplicate rows in Sheets.
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(request, timeout=190) as response:
        if response.status != 200:
            raise MealResponseError("unexpected_http_status")
        raw = response.read(65537)
    if len(raw) > 65536:
        raise MealResponseError("response_too_large")
    return parse_response(raw.decode("utf-8-sig"))


def fmt(value):
    return f"{value:,.1f}".rstrip("0").rstrip(".") if value % 1 else f"{value:,.0f}"


def page_meals():
    st.subheader("דיווח ארוחה חכם")
    st.write("כתבו מה אכלתם ובאיזו כמות בגרמים. המערכת תנתח את הדיווח באמצעות Make ו-Gemini ותחזיר הערכה תזונתית.")
    profile = get_profile()
    if not profile:
        st.warning("לפני הדיווח, מלאו ושמרו פרופיל בעמוד ״פרופיל״.")
        return

    url = os.environ.get("MAKE_WEBHOOK_URL", "").strip()
    configured = valid_webhook(url)
    if not configured:
        st.info("החיבור ל-Make עדיין לא מוגדר. יש להגדיר MAKE_WEBHOOK_URL בסביבת השרת.")

    goal = GOAL_LABELS.get(profile["goal"], "כושר כללי")
    target = int(profile["calorie_target"])
    profile_stamp = profile.get("updated_at")
    if st.session_state.get("meal_profile_stamp") != profile_stamp:
        st.session_state.pop("meal_result", None)
        st.session_state["meal_profile_stamp"] = profile_stamp
    if "meal_alias" not in st.session_state:
        st.session_state["meal_alias"] = "FitTrack-" + uuid.uuid4().hex[:10]

    left, right = st.columns(2)
    left.metric("המטרה שלך", goal)
    right.metric("יעד קלורי שמור", f"{target:,} קק״ל")

    st.caption(
        "הדיווח, כינוי אקראי, המטרה והיעד הקלורי יועברו ל-Make ול-Gemini ועשויים להישמר "
        "בגיליון Google Sheets של צוות הפרויקט. אין להזין שמות, פרטי קשר או מידע רפואי. "
        "התוצאה היא הערכה, לא המלצה להגבלה או לשינוי צריכת מזון."
    )
    with st.form("meal_report_form"):
        meal = st.text_area(
            "מה אכלתם?", placeholder="לדוגמה: אכלתי 200 גרם חזה עוף", max_chars=500
        )
        consent = st.checkbox("אני מאשר/ת שליחת דיווח ללא פרטים מזהים ושמירתו בגיליון הצוות.")
        submit = st.form_submit_button("ניתוח ארוחה", disabled=not configured)

    if submit:
        st.session_state.pop("meal_result", None)
        if not meal.strip() or not consent:
            st.warning("יש להזין דיווח ולאשר את שליחתו.")
        else:
            payload = {
                "name": st.session_state["meal_alias"],
                "goal": goal,
                "calorie_target": str(target),
                "meal_text": meal.strip(),
            }
            log = {
                "run_id": str(uuid.uuid4()),
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "input": payload,
                "status": "error",
            }
            started = time.monotonic()
            try:
                with st.spinner("מנתחים את הארוחה..."):
                    result = send_meal(url, payload)
                log.update(status=result["status"], output=result)
                st.session_state["meal_result"] = result
            except urllib.error.HTTPError as exc:
                log["error"] = f"HTTP {exc.code}"
                st.error(f"השירות החזיר שגיאה ({exc.code}). בדקו את החיבור ב-Make.")
                st.caption("ייתכן שהדיווח כבר נשמר. בדקו את היסטוריית ההרצות לפני שליחה חוזרת.")
            except (urllib.error.URLError, TimeoutError, OSError):
                log["error"] = "network_or_timeout"
                st.error("לא התקבל מענה בזמן. ייתכן שהדיווח כבר נשמר; בדקו את Make לפני שליחה חוזרת.")
            except (ValueError, UnicodeError):
                log["error"] = "invalid_response"
                st.error("Make לא החזיר תוצאה מלאה. בדקו את היסטוריית ההרצות לפני ניסיון חוזר.")
            finally:
                log["duration_seconds"] = round(time.monotonic() - started, 2)
                st.session_state.setdefault("meal_runs", []).append(log)
                st.session_state["meal_runs"] = st.session_state["meal_runs"][-50:]

    result = st.session_state.get("meal_result")
    if result and result["status"] == "missing_weight":
        st.warning("לא צוין משקל מפורש בגרמים. אפשר לדווח שוב, למשל: 200 גרם חזה עוף.")
    elif result and result["status"] == "ok":
        st.success("התקבלה תוצאה מ-Make.")
        st.markdown("### תוצאות הניתוח")
        st.write("המזון שזוהה:")
        st.text(result["food"])
        c1, c2, c3 = st.columns(3)
        c1.metric("כמות", f"{fmt(result['weight'])} גרם")
        c2.metric("קלוריות בארוחה", f"{fmt(result['calories'])} קק״ל")
        c3.metric("חלבון בארוחה", f"{fmt(result['protein'])} גרם")
        st.write(f"הפרש חשבוני בין היעד השמור לארוחה: {fmt(result['remaining'])} קק״ל")
        st.caption("הנתונים מתייחסים לדיווח הנוכחי בלבד, ולא לסך האכילה היום. ההפרש אינו יתרה יומית אמיתית.")
        with st.expander("משוב אוטומטי מהמערכת"):
            st.caption("טקסט שנוצר במערכת חיצונית ועלול לכלול טעויות; אין להשתמש בו כהנחיה תזונתית.")
            st.markdown(
                '<div style="direction:rtl;text-align:right;white-space:pre-wrap;'
                'background:#e6f4ee;border:1px solid #cfdfd6;border-radius:14px;'
                'padding:18px;color:#17362f;overflow-wrap:anywhere">'
                + html.escape(result["reply"]) + "</div>",
                unsafe_allow_html=True,
            )

    logs = st.session_state.get("meal_runs", [])
    if logs:
        st.download_button(
            "הורדת לוג דיווחי ארוחות (JSON)",
            json.dumps(logs, ensure_ascii=False, indent=2),
            file_name="meal_runs.json", mime="application/json",
        )
        st.caption("לוג זה זמין בשימוש הנוכחי בלבד; השמירה בגיליון החיצוני נפרדת.")
