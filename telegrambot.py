import os
import re
import html
import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

import mysql.connector
import dateparser
import unicodedata
from dateutil.relativedelta import relativedelta
from weatherAPI import format_tomorrow_7am_forecast, format_tomorrow_day_forecast, format_weather_info
from lunarcalendar import solar_to_lunar, lunar_to_solar
from llm_service import parse_with_gemini
from dictionary_parser import (
    parse_with_dictionary, contains_time_expression, has_explicit_clock_time,
    shift_bare_hour_to_pm, classify_intent, get_intent, load_intents, apply_intent_period_time,
    parse_labeled_fields,
)


from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
BOT_TOKEN = None
TIME_INFORMATION = None
WEATHER_INFORMATION_TIMEZONE = None
db = None
cursor = None
logger = logging.getLogger(__name__)


def init():
    global BOT_TOKEN, TIME_INFORMATION, WEATHER_INFORMATION_TIMEZONE, db, cursor

    load_dotenv()

    BOT_TOKEN = os.getenv("BOT_TOKEN")
    TIME_INFORMATION = os.getenv("TIME_INFORMATION")
    WEATHER_INFORMATION_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")

    db = mysql.connector.connect(
        host=os.getenv("DB_HOST", "db"),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "reminder_db"),
    )

    cursor = db.cursor(dictionary=True)
    migrate()


def migrate():
    """Tự động thêm cột lunar / intent nếu chưa có, tương thích MySQL không hỗ trợ IF NOT EXISTS."""
    migrations = [
        ("is_lunar", "BOOLEAN DEFAULT FALSE"),
        ("lunar_day", "TINYINT UNSIGNED DEFAULT NULL"),
        ("lunar_month", "TINYINT UNSIGNED DEFAULT NULL"),
        ("lunar_year", "SMALLINT UNSIGNED DEFAULT NULL"),
        ("lunar_leap", "BOOLEAN DEFAULT FALSE"),
        ("intent", "VARCHAR(20) DEFAULT NULL"),
    ]
    c = db.cursor()
    try:
        for column_name, column_definition in migrations:
            c.execute(
                """
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = DATABASE()
                  AND table_name = 'reminders'
                  AND column_name = %s
                LIMIT 1
                """,
                (column_name,),
            )
            if not c.fetchone():
                c.execute(f"ALTER TABLE reminders ADD COLUMN {column_name} {column_definition}")
                logger.info("migration_column_added column=%s", column_name)
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("migration_failed")
        raise
    finally:
        c.close()

    logger.info("migration_completed")


def ensure_connection():
    """Ping DB và tạo lại cursor. Raise exception nếu không kết nối được."""
    global cursor
    db.ping(reconnect=True, attempts=3, delay=2)
    cursor = db.cursor(dictionary=True)


# =========================
# REPEAT
# =========================
def normalize_repeat(text):
    text = text.lower().strip()
    mapping = {
        "daily": "daily",
        "weekly": "weekly",
        "monthly": "monthly",
        "yearly": "yearly",
        "hàng ngày": "daily",
        "hang ngay": "daily",
        "hàng tuần": "weekly",
        "hang tuan": "weekly",

        "hàng tháng": "monthly",
        "hang thang": "monthly",
        "hàng năm": "yearly",
        "hang nam": "yearly",
        "weekday": "weekday",
        "ngày thường": "weekday",
        "ngay thuong": "weekday",
        "các ngày trong tuần": "weekday",
        "cac ngay trong tuan": "weekday",
        "weekend": "weekend",
        "cuối tuần": "weekend",
        "cuoi tuan": "weekend",
    }
    return mapping.get(text, None)

# =========================
# CUSTOM INTERVAL REPEAT
# =========================
_CUSTOM_REPEAT_RE = re.compile(
    r"(?:lặp\s+lại\s+|lap\s+lai\s+)?(?:repeat\s+)?(?:mỗi|moi|every)\s+(\d+)\s*"
    r"(ngày|ngay|tuần|tuan|tháng|thang|năm|nam|days?|weeks?|months?|years?)",
    re.IGNORECASE,
)
_INTERVAL_UNIT_MAP = {
    "ngày": "d", "ngay": "d", "day": "d", "days": "d",
    "tuần": "w", "tuan": "w", "week": "w", "weeks": "w",
    "tháng": "m", "thang": "m", "month": "m", "months": "m",
    "năm": "y",  "nam": "y",  "year": "y", "years": "y",
}


def extract_custom_repeat(text):
    """Trích xuất 'mỗi N <đơn vị>' / 'every N <unit>' từ text.
    Trả về (encoded_type, cleaned_text) hoặc (None, text).
    Encoded format: every_Nd / every_Nw / every_Nm / every_Ny"""
    m = _CUSTOM_REPEAT_RE.search(text)
    if not m:
        return None, text
    n = int(m.group(1))
    unit = _INTERVAL_UNIT_MAP.get(m.group(2).lower())
    if not unit or n < 1:
        return None, text
    encoded = f"every_{n}{unit}"
    cleaned = (text[: m.start()] + text[m.end() :]).strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return encoded, cleaned


def decode_interval(repeat_type):
    """Giải mã every_Nd → 'mỗi N ngày'. Trả None nếu không phải custom interval."""
    m = re.fullmatch(r"every_(\d+)([dwmy])", repeat_type)
    if not m:
        return None
    n, u = int(m.group(1)), m.group(2)
    unit_vi = {"d": "ngày", "w": "tuần", "m": "tháng", "y": "năm"}[u]
    return f"mỗi {n} {unit_vi}"


def format_repeat_type(repeat_type):
    """Chuyển repeat_type sang chuỗi tiếng Việt để hiển thị."""
    _MAP = {
        "none":    "không lặp",
        "daily":   "hàng ngày",
        "weekly":  "hàng tuần",
        "monthly": "hàng tháng",
        "yearly":  "hàng năm",
        "weekday": "ngày trong tuần (T2–T6)",
        "weekend": "cuối tuần (T7–CN)",
    }
    if repeat_type in _MAP:
        return _MAP[repeat_type]
    decoded = decode_interval(repeat_type)
    return decoded if decoded else repeat_type


# =========================
# INTENT: nhắc thêm theo loại việc (intents.json → behavior)
# =========================
def build_intent_reminders(message, remind_time, repeat_type, intent, minute_alerts=True, now=None,
                           alert_minutes=None):
    """Lịch đúng giờ + các lịch nhắc thêm theo hành vi của intent:
    - alerts_before_minutes (họp 15/5 phút, mời ăn 45/30 phút): chỉ khi minute_alerts=True
      (người dùng ghi giờ cụ thể). Mốc đã trôi qua thì bỏ, trừ lịch lặp.
      alert_minutes (nếu truyền) thay cho phút của intent — vd email có dòng nhãn luôn nhắc 15/5 phút.
    - alert_before_days (deadline, thanh toán, sự kiện): nhắc trước N ngày khi lịch không lặp
      và còn hơn only_if_lead_hours_over giờ nữa mới tới.
    Trả về [(message, remind_at, repeat_type)], phần tử đầu là lịch chính."""
    now = now or datetime.now()
    rtype = repeat_type or "none"
    reminders = [(message, remind_time, repeat_type)]
    if intent is None:
        return reminders
    if minute_alerts:
        for minutes in (alert_minutes if alert_minutes is not None else intent.alerts_before_minutes):
            alert_at = remind_time - timedelta(minutes=minutes)
            if rtype != "none" or alert_at > now:
                reminders.append((f"Nhắc trước {minutes} phút: {message}", alert_at, repeat_type))
    day_rule = intent.alert_before_days
    if day_rule and rtype == "none":
        days = int(day_rule.get("days", 1))
        lead_hours = float(day_rule.get("only_if_lead_hours_over", 24))
        if remind_time - now > timedelta(hours=lead_hours):
            reminders.append((f"Nhắc trước {days} ngày: {message}", remind_time - timedelta(days=days), repeat_type))
    return reminders


def build_meeting_reminders(message, remind_time, repeat_type, now=None):
    """Cuộc họp: lịch đúng giờ + nhắc trước theo intent 'hop' (15 và 5 phút)."""
    return build_intent_reminders(message, remind_time, repeat_type, get_intent("hop"), True, now)


# Tên cũ, giữ để tương thích
build_llm_meeting_reminders = build_meeting_reminders


def minute_alerts_apply(text, repeat_type, is_lunar=False):
    """Rule/Dictionary: nhắc trước theo phút chỉ khi có giờ cụ thể + không lặp + dương lịch.
    Giờ tự đặt (không ghi giờ) không phải giờ hẹn thật nên không tạo nhắc trước."""
    if is_lunar or (repeat_type or "none") != "none":
        return False
    try:
        return has_explicit_clock_time(text)
    except Exception:
        logger.exception("explicit_time_detect_failed")
        return False


def detect_intent(text):
    try:
        return classify_intent(text)
    except Exception:
        logger.exception("intent_classify_failed")
        return get_intent(None)


def intent_from_llm(item, fallback_text):
    """Intent LLM trả về (nếu thuộc danh sách), không có thì tự phân loại; is_meeting cũ → 'hop'."""
    item = item or {}
    iid = item.get("intent")
    try:
        if iid and iid in load_intents().defs:
            return get_intent(iid)
    except Exception:
        logger.exception("intent_load_failed")
    intent = detect_intent(fallback_text)
    if item.get("is_meeting") and intent.id != "hop":
        intent = get_intent("hop")
    return intent


def format_alert_line(reminders):
    """Dòng xác nhận các mốc nhắc thêm thực sự được tạo."""
    alerts = [m for m, _, _ in reminders[1:]]
    if not alerts:
        return ""
    parts = [a.split(":", 1)[0].replace("Nhắc ", "") for a in alerts]
    return "\n🔔 <b>Nhắc thêm:</b> " + ", ".join(parts) + " và đúng giờ"


format_meeting_alert_line = format_alert_line

_REPEAT_HINT = {"monthly": "hàng tháng", "yearly": "hàng năm", "weekly": "hàng tuần", "daily": "hàng ngày"}


def format_intent_lines(intent, repeat_type):
    """Dòng 'Loại' + gợi ý lặp (nếu intent có suggest_repeat và người dùng chưa đặt lặp)."""
    try:
        if intent is None or intent.id == load_intents().fallback:
            return ""
    except Exception:
        return ""
    out = f"\n🗂 <b>Loại:</b> {intent.display}"
    hint = _REPEAT_HINT.get(intent.suggest_repeat or "")
    if hint and (repeat_type or "none") == "none":
        out += f"\n💡 <i>Muốn nhắc lặp lại, thêm \"{hint}\" vào tin nhắn.</i>"
    return out


def intent_badge(intent_id):
    """' · 👥 Họp' cho danh sách lịch; rỗng nếu không có intent hoặc 'khac'."""
    if not intent_id:
        return ""
    try:
        if intent_id == load_intents().fallback:
            return ""
        return f" · {get_intent(intent_id).display}"
    except Exception:
        return ""


# Nguồn đã nhận diện thời gian, hiển thị trong tin nhắn xác nhận
PARSE_SOURCE_RULE = "Rule"
PARSE_SOURCE_DICTIONARY = "Dictionary"
PARSE_SOURCE_LLM = "LLM"
PARSE_SOURCE_DEFAULT = "Default"


# Câu bắt đầu bằng số trần ("10 người", "15 phút nữa", "2 giờ chiều") không phải cú pháp
# giờ-đứng-đầu đã định nghĩa (luôn có h / : / . như "14.00", "10h T3").
_BARE_NUMBER_START_RE = re.compile(r"^\s*\d{1,2}\s+")


# ---------------------------------------------------------------------------
# QUYẾT ĐỊNH THIẾT KẾ (chủ dự án chốt 25/12/2026) — KHÔNG GHI ĐÈ KHI CHƯA HỎI LẠI:
# Câu có từ khoá 'at / lúc / vào / @' thì TIN RULE HOÀN TOÀN. Cắt ở từ khoá phải nhất:
# bên trái là nội dung nhắc, bên phải là thời gian. Chỉ kiểm tra bên phải; đọc được
# chính xác thì nhận, KHÔNG xét bên trái còn chữ giống thời gian ('đầu năm', '2h', 'thứ 4').
# Bên phải không đọc được chính xác → chạy tiếp Dictionary → LLM.
# NGOẠI LỆ (bên trái là thông tin đặt lịch, Rule không đọc được, tin Rule sẽ sai lịch):
#   1. chữ lặp lại ('mỗi thứ 2', '3 ngày 1 lần'); 2. từ 2 thứ/ngày trở lên ('t2 t4 t6');
#   3. ngày tháng ghi rõ ('20/11', 'ngày 20 tháng sau', '4 tháng 1 năm 2027').
# Đã chấp nhận: 'Họp thứ 4 lúc 9h' không lấy 'thứ 4' làm ngày.
# ---------------------------------------------------------------------------
_RULE_SEP_RE = re.compile(r"\s(?:at|lúc|luc|vao|vào|@)\s", re.IGNORECASE)
_RULE_TIME_TOKENS = [
    ("relative", r"\d+\s*(?:phút|phut|p|'|giờ|gio|h)\s*nữa"),
    ("date", r"(?:ngày\s*)?\d{1,2}/\d{1,2}(?:/\d{4})?"),
    ("weekday", r"thứ\s*[2-7]|t[2-7]|chủ nhật"),
    ("week", r"tuần (?:sau|tới|này)"),
    ("day", r"hôm nay|mai"),
    ("period", r"sáng|trưa|chiều|tối"),
    ("clock", r"\d{1,2}(?:\s*giờ(?:\s*\d{1,2}(?:\s*phút)?)?|\s*[h:.]\s*\d{0,2})?"),
]
_RULE_TIME_TOKEN_RE = re.compile(
    "|".join(rf"(?P<{name}>(?:{src})(?![\w/]))" for name, src in _RULE_TIME_TOKENS)
)


def is_exact_time_phrase(phrase):
    """True nếu CẢ cụm chỉ gồm từ chỉ thời gian mà Rule đọc đúng (không thừa chữ nào)."""
    phrase = normalize(phrase).rstrip(" .!,;")
    kinds, pos = [], 0
    while pos < len(phrase):
        m = _RULE_TIME_TOKEN_RE.match(phrase, pos)
        if not m:
            return False
        kinds.append(m.lastgroup)
        pos = m.end()
        while pos < len(phrase) and phrase[pos] in " ,":
            pos += 1
    found = set(kinds)
    if len(found) != len(kinds) or not found & {"relative", "date", "weekday", "day", "clock"}:
        return False
    # Rule chỉ đọc được 1 loại mốc ngày; trộn 'thứ 5 ngày 3/12' thì nó bỏ mất một phần
    if len(found & {"date", "weekday", "day"}) > 1:
        return False
    return "week" not in found or "weekday" in found


_LEFT_REPEAT_RE = re.compile(
    r"\bmỗi\s+(?:ngày|tuần|tháng|năm|sáng|trưa|chiều|tối|thứ|t[2-7]\b|chủ nhật|\d)"
    r"|\bhằng\s+(?:ngày|tuần|tháng|năm)\b"
    r"|\d+\s*(?:ngày|tuần|tháng|năm)\s*(?:1|một)\s*lần"
)
_LEFT_DATE_RE = re.compile(
    r"(?<![\w/])(?!24/7)(?:0?[1-9]|[12]\d|3[01])/(?:0?[1-9]|1[0-2])(?!\d)"
    r"|(?<![\w/])\d{1,2}\s+tháng\s+\d{1,2}\b"
    r"|\bngày\s+\d{1,2}\s+tháng\s+(?:sau|tới|này)\b"
)


def left_has_schedule_info(left):
    """True nếu phần nội dung (bên trái từ khoá) còn thông tin đặt lịch mà Rule sẽ làm mất."""
    left = normalize(left)
    return bool(
        _LEFT_REPEAT_RE.search(left)
        or _LEFT_DATE_RE.search(left)
        or len(_WEEKDAY_MULTI_RE.findall(left)) >= 2
    )


def rule_keyword_time_is_exact(text):
    """Cắt ở từ khoá thời gian phải nhất: bên phải phải là thời gian chính xác,
    bên trái không chứa thông tin đặt lịch (lặp, nhiều thứ/ngày, ngày tháng rõ ràng)."""
    custom, rest = extract_custom_repeat(text)
    if not custom:
        rest = re.sub(
            r"(repeat\s+)?(hàng ngày|hang ngay|daily|hàng tuần|hang tuan|weekly|hàng tháng|hang thang|"
            r"monthly|hàng năm|hang nam|yearly|ngày thường|ngay thuong|weekday|cuối tuần|cuoi tuan|weekend)",
            "", text, flags=re.IGNORECASE,
        )
    seps = list(_RULE_SEP_RE.finditer(rest))
    if not seps:
        return False
    left = rest[:seps[-1].start()].strip()
    if not left or left_has_schedule_info(left):
        return False
    return is_exact_time_phrase(rest[seps[-1].end():])


def rule_result_is_trustworthy(text, rule_messages, multi=False):
    """Rule khớp sai thì coi như không khớp, để rơi xuống Dictionary.
    CHỈ dùng cho câu KHÔNG được cắt bằng từ khoá (xem quyết định thiết kế phía trên) và lịch nhiều mốc.

    Sai khi: câu bắt đầu bằng số trần; tách nhiều lịch từ tin nhiều dòng;
    hoặc nội dung Rule trả về (dòng đầu) vẫn còn mốc thời gian mà Rule đã bỏ qua
    (VD 'Họp thứ 4 lúc 9h' → Rule bỏ qua 'thứ 4').
    """
    if _BARE_NUMBER_START_RE.match(text):
        return False
    if multi and "\n" in text.strip():
        return False
    for msg in rule_messages:
        first_line = (msg or "").strip().split("\n", 1)[0]
        if contains_time_expression(first_line):
            return False
    return True


def format_parse_source(source: str) -> str:
    return f"🏷 <b>Nhận diện bởi:</b> <code>{source}</code>"


def dictionary_items_via_rule(dict_res):
    """Dictionary chỉ DỊCH câu tự nhiên → cú pháp chuẩn; Rule (parse_message) mới TÍNH datetime.
    Giống luồng LLM: mọi nguồn đều đổ về cùng 1 parser, sửa cú pháp/chức năng chỉ ở 1 nơi.
    Nếu Rule không parse được cú pháp chuẩn (không được xảy ra) → dùng giá trị Dictionary và log cảnh báo."""
    items = []
    for std, dict_item in zip(dict_res.syntaxes, dict_res.items):
        rule_res = parse_message(std)
        if not rule_res:
            logger.warning("dictionary_syntax_rule_failed std=%r", std)
            items.append(dict_item)
            continue
        if (rule_res[1].replace(second=0, microsecond=0) != dict_item[1].replace(second=0, microsecond=0)
                or (rule_res[2] or None) != (dict_item[2] or None)):
            logger.warning("dictionary_rule_mismatch std=%r dict=%r rule=%r", std, dict_item, rule_res[:3])
        items.append((rule_res[0], rule_res[1], rule_res[2]))
    return items


class _InsertedList(list):
    """List lịch chính đã chèn, kèm số lịch nhắc thêm (.alerts) và dòng mô tả (.alert_line)."""
    alerts = 0
    alert_line = ""
    intent = None


def _insert_many_reminders(user_id, items, fw_prefix="", source_text=None):
    """Chèn nhiều lịch dương lịch, bỏ qua lịch trùng. Trả về (inserted, skipped).
    source_text: tin gốc, dùng để phân loại intent → mỗi lịch có thêm nhắc trước theo intent.
    inserted chỉ chứa lịch chính; số nhắc thêm nằm trong thuộc tính .alerts của list."""
    inserted = []
    skipped = 0
    alerts = 0
    alert_line = ""
    intent = detect_intent(source_text) if source_text else None
    for (m_msg, m_time, m_rtype) in items:
        m_msg = fw_prefix + m_msg
        cursor.execute(
            "SELECT id FROM reminders WHERE user_id=%s AND message=%s AND remind_at=%s AND is_active=TRUE",
            (user_id, m_msg, m_time),
        )
        if cursor.fetchone():
            skipped += 1
            continue
        to_add = build_intent_reminders(
            m_msg, m_time, m_rtype, intent,
            minute_alerts=bool(source_text) and minute_alerts_apply(source_text, m_rtype),
        )
        for r_msg, r_time, r_rtype in to_add:
            cursor.execute(
                "INSERT INTO reminders (user_id, message, remind_at, repeat_type, is_lunar, lunar_day, lunar_month, lunar_year, lunar_leap, intent)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (user_id, r_msg, r_time, r_rtype, False, None, None, None, False, intent.id if intent else None),
            )
        alerts += len(to_add) - 1
        alert_line = alert_line or format_alert_line(to_add)
        inserted.append((m_msg, m_time, m_rtype))
    db.commit()
    inserted = _InsertedList(inserted)
    inserted.alerts = alerts
    inserted.alert_line = alert_line
    inserted.intent = intent
    return inserted, skipped


def format_many_reminders_reply(inserted, source):
    lines = [f"✅ <b>Đã thêm {len(inserted)} lịch:</b>"]
    for (m_msg, m_time, m_rtype) in inserted:
        wd = weekday_vi(m_time)
        rt_str = format_repeat_type(m_rtype) if m_rtype != "none" else "1 lần"
        lines.append(f"• {wd}, {m_time.strftime('%d-%m-%Y %H:%M')} — {html.escape(m_msg)} ({rt_str})")
    intent = getattr(inserted, "intent", None)
    if intent is not None:
        extra = format_intent_lines(intent, inserted[0][2] if inserted else "none")
        if extra:
            lines.append(extra.lstrip("\n"))
    if getattr(inserted, "alerts", 0) and getattr(inserted, "alert_line", ""):
        lines.append(inserted.alert_line.lstrip("\n") + " (mỗi lịch)")
    lines.append(format_parse_source(source))
    return "\n".join(lines)


def _display_name(first_name=None, last_name=None, title=None, username=None):
    name = title or " ".join(p for p in (first_name, last_name) if p)
    return name or (f"@{username}" if username else None)


def get_forward_sender_name(message):
    """Trả về tên người/kênh gốc của tin nhắn được forward, None nếu không phải tin forward.

    Hỗ trợ cả field cũ (forward_from...) lẫn forward_origin (Bot API 7.0+, PTB 20.7
    chưa map nên nằm trong api_kwargs).
    """
    name = None
    origin = getattr(message, "forward_origin", None) or (message.api_kwargs or {}).get("forward_origin")
    if origin:
        if not isinstance(origin, dict):
            origin = origin.to_dict()
        user = origin.get("sender_user") or {}
        chat = origin.get("sender_chat") or origin.get("chat") or {}
        name = (
            _display_name(user.get("first_name"), user.get("last_name"), username=user.get("username"))
            or origin.get("sender_user_name")  # người gửi ẩn tài khoản khi forward
            or _display_name(title=chat.get("title"), username=chat.get("username"))
            or origin.get("author_signature")
        )
    else:
        user = getattr(message, "forward_from", None)
        chat = getattr(message, "forward_from_chat", None)
        if user:
            name = _display_name(user.first_name, user.last_name, username=user.username)
        elif getattr(message, "forward_sender_name", None):
            name = message.forward_sender_name
        elif chat:
            name = _display_name(title=chat.title, username=chat.username)
        elif getattr(message, "forward_date", None) is None:
            return None

    name = re.sub(r"[<>&]", "", name or "").strip()
    return name or "người khác"


# =========================
# LUNAR CALENDAR
# =========================
LUNAR_KEYWORDS_RE = re.compile(r'lịch\s*âm|âm\s*lịch', re.IGNORECASE)


def _extract_lunar_date_parts(text_norm):
    """Trích xuất (ngay, thang, chuỗi_khớp) từ text âm lịch đã normalize. Trả None nếu không tìm thấy."""
    # rằm tháng X (X = số hoặc giêng)
    m = re.search(r'rằm\s+tháng\s+(giêng|\d{1,2})', text_norm)
    if m:
        month = 1 if 'giêng' in m.group(1) else int(m.group(1))
        return 15, month, m.group(0)

    # [ngày/mùng/mung] DD tháng [giêng/MM]
    m = re.search(r'(?:(?:ngày|mùng|mung)\s+)?(\d{1,2})\s+tháng\s+(giêng|\d{1,2})', text_norm)
    if m:
        month = 1 if 'giêng' in m.group(2) else int(m.group(2))
        return int(m.group(1)), month, m.group(0)

    # DD/MM[/YYYY]
    m = re.search(r'\b(\d{1,2})/(\d{1,2})(?:/\d{4})?\b', text_norm)
    if m:
        return int(m.group(1)), int(m.group(2)), m.group(0)

    return None


def parse_lunar_reminder(original_text):
    """
    Parse câu lệnh có chứa 'lịch âm' / 'âm lịch'.
    Trả về (message, remind_time, repeat_type, lunar_day, lunar_month, lunar_year, lunar_leap)
    hoặc None nếu không parse được.
    """
    lines = [l.strip() for l in original_text.splitlines() if l.strip()]
    first_line = lines[0] if lines else original_text
    extra_lines = lines[1:]

    # 1. Tách repeat type
    repeat_type = "none"
    _custom, first_line = extract_custom_repeat(first_line)
    if _custom:
        repeat_type = _custom
    else:
        repeat_match = re.search(
            r"(repeat\s+)?(hàng ngày|hang ngay|daily|hàng tuần|hang tuan|weekly|hàng tháng|hang thang|monthly|hàng năm|hang nam|yearly|ngày thường|ngay thuong|weekday|cuối tuần|cuoi tuan|weekend)",
            first_line, re.IGNORECASE)
        if repeat_match:
            repeat_type = normalize_repeat(repeat_match.group(2))
            first_line = first_line.replace(repeat_match.group(0), "").strip()

    # 2. Xóa lunar keyword
    first_line = LUNAR_KEYWORDS_RE.sub(' ', first_line).strip()

    # 3. Normalize để tìm kiếm
    first_norm = normalize(first_line)

    # 4. Trích xuất ngày âm lịch
    date_result = _extract_lunar_date_parts(first_norm)
    if not date_result:
        return None
    lunar_day, lunar_month, _date_matched = date_result

    # 5. Xác định năm âm lịch
    now = datetime.now()
    m_year = re.search(r'năm\s+(\d{4})', first_norm)
    if m_year:
        lunar_year = int(m_year.group(1))
    else:
        _, _, lunar_year, _ = solar_to_lunar(now.day, now.month, now.year)

    # 6. Xóa date/năm khỏi first_line để lấy giờ + message
    stripped = first_line
    stripped = re.sub(r'rằm\s+tháng\s+(?:giêng|\d{1,2})', ' ', stripped, flags=re.IGNORECASE)
    stripped = re.sub(r'(?:ngày\s+|mùng\s+|mung\s+)?\d{1,2}\s+tháng\s+(?:giêng|\d{1,2})', ' ', stripped, flags=re.IGNORECASE)
    stripped = re.sub(r'\b\d{1,2}/\d{1,2}(?:/\d{4})?\b', ' ', stripped)
    stripped = re.sub(r'năm\s+\d{4}', ' ', stripped, flags=re.IGNORECASE)
    stripped = re.sub(r'\bngày\b', ' ', stripped, flags=re.IGNORECASE)
    stripped = stripped.strip()

    # 7. Trích giờ từ phần còn lại
    hour, minute = extract_time(normalize(stripped)) if re.search(r'\d', stripped) else (9, 0)

    # 8. Xóa giờ và giới từ để lấy message
    msg = re.sub(r'\b\d{1,2}(?:[:.h]\d{0,2})?\s*(?:giờ(?:\s+\d{1,2})?)?\s*(?:sáng|chiều|tối)?\b', ' ', stripped, flags=re.IGNORECASE)
    msg = re.sub(r'\b(?:lúc|luc|vào|vao|at)\b', ' ', msg, flags=re.IGNORECASE)
    msg = re.sub(r'\s+', ' ', msg).strip()

    if extra_lines:
        msg = msg + '\n' + '\n'.join(extra_lines)

    if not msg:
        return None

    # 9. Convert âm → dương
    sol_d, sol_m, sol_y = lunar_to_solar(lunar_day, lunar_month, lunar_year)
    if sol_d == 0:
        return None

    remind_time = datetime(sol_y, sol_m, sol_d, hour, minute, 0)
    if remind_time <= now:
        sol_d2, sol_m2, sol_y2 = lunar_to_solar(lunar_day, lunar_month, lunar_year + 1)
        if sol_d2 > 0:
            remind_time = datetime(sol_y2, sol_m2, sol_d2, hour, minute, 0)
            lunar_year += 1

    # Xác nhận lại thông tin âm lịch từ ngày dương vừa tính
    act_d, act_m, act_y, act_leap = solar_to_lunar(remind_time.day, remind_time.month, remind_time.year)

    return msg, remind_time, repeat_type, act_d, act_m, act_y, act_leap


# =========================
# TIME PARSER
# =========================
WEEKDAY_MAP = {
    "thứ 2": 0,
    "thứ 3": 1,
    "thứ 4": 2,
    "thứ 5": 3,
    "thứ 6": 4,
    "thứ 7": 5,
    "chủ nhật": 6,
    "t2": 0,
    "t3": 1,
    "t4": 2,
    "t5": 3,
    "t6": 4,
    "t7": 5,
}

_MULTI_WEEKDAY_MAP = {
    "thứ 2": 0, "thứ2": 0, "t2": 0,
    "thứ 3": 1, "thứ3": 1, "t3": 1,
    "thứ 4": 2, "thứ4": 2, "t4": 2,
    "thứ 5": 3, "thứ5": 3, "t5": 3,
    "thứ 6": 4, "thứ6": 4, "t6": 4,
    "thứ 7": 5, "thứ7": 5, "t7": 5,
    "chủ nhật": 6, "chủnhật": 6,
}

_WEEKDAY_MULTI_RE = re.compile(
    r'\b(thứ\s*[2-7]|chủ\s*nhật|t[2-7])\b',
    re.IGNORECASE,
)


def _tok_to_weekday(tok):
    """Chuyển weekday token → int (Thứ 2=0 … Chủ nhật=6) hoặc None."""
    t = re.sub(r'\s+', ' ', tok.strip().lower())
    if t in _MULTI_WEEKDAY_MAP:
        return _MULTI_WEEKDAY_MAP[t]
    return _MULTI_WEEKDAY_MAP.get(re.sub(r'\s+', '', t))


# =========================
# NORMALIZE
# =========================
def normalize(text):
    text = unicodedata.normalize("NFKC", text)
    text = text.lower().strip()
    text = re.sub(r"\s+", " ", text)
    return text

# =========================
# EXTRACT TIME
# =========================
def extract_time(text):
    m = re.search(r"(\d{1,2})(?:[:h](\d{1,2}))?", text)
    if not m:
        return 9, 0

    hour = int(m.group(1))
    minute = int(m.group(2) or 0)

    # Ưu tiên dạng "X giờ Y" — phải parse trước AM/PM adjustment
    m2 = re.search(r"(\d{1,2})\s*giờ\s*(\d{1,2})?", text)
    if m2:
        hour = int(m2.group(1))
        minute = int(m2.group(2) or 0)

    # sáng / chiều / tối (áp dụng sau khi đã có giờ cuối cùng)
    if "chiều" in text or "tối" in text:
        if hour < 12:
            hour += 12

    if "sáng" in text and hour == 12:
        hour = 0

    return hour, minute


def get_weekday(base, weekday, offset):
    start = base - timedelta(days=base.weekday())
    return start + timedelta(days=weekday + 7 * offset)


WEEKDAY_VI = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "Chủ nhật"]

def weekday_vi(dt: datetime) -> str:
    return WEEKDAY_VI[dt.weekday()]


def format_reminder_listing(rows, title):
    grouped_rows = {}
    for reminder in rows:
        normalized_message = " ".join(reminder["message"].split()).casefold()
        key = (normalized_message, reminder["repeat_type"])
        grouped_rows.setdefault(key, []).append(reminder)

    msg = f"{title}:\n\n"
    for reminders in grouped_rows.values():
        if len(reminders) == 1:
            reminder = reminders[0]
            lunar_line = ""
            if reminder.get("is_lunar") and reminder.get("lunar_day"):
                lunar_label = f"tháng {reminder['lunar_month']}" + (" nhuận" if reminder.get("lunar_leap") else "")
                lunar_line = f"\n🌙 Âm lịch: ngày {reminder['lunar_day']} {lunar_label} năm {reminder['lunar_year']} {reminder['remind_at'].strftime('%H:%M')}"
            wd = weekday_vi(reminder["remind_at"])
            msg += f"""ID: {reminder['id']}{intent_badge(reminder.get('intent'))}
⏰ {wd}, {reminder['remind_at'].strftime('%d-%m-%Y %H:%M')}{lunar_line}
📌 {reminder['message']}
🔁 {format_repeat_type(reminder['repeat_type'])}

"""
            continue

        first_reminder = reminders[0]
        msg += f"📌 {first_reminder['message']}{intent_badge(first_reminder.get('intent'))}\n🔁 {format_repeat_type(first_reminder['repeat_type'])}\n"
        for reminder in reminders:
            wd = weekday_vi(reminder["remind_at"])
            msg += f"⏰ {wd}, {reminder['remind_at'].strftime('%d-%m-%Y %H:%M')} — ID: {reminder['id']}\n"
            if reminder.get("is_lunar") and reminder.get("lunar_day"):
                lunar_label = f"tháng {reminder['lunar_month']}" + (" nhuận" if reminder.get("lunar_leap") else "")
                msg += f"🌙 Âm lịch: ngày {reminder['lunar_day']} {lunar_label} năm {reminder['lunar_year']} {reminder['remind_at'].strftime('%H:%M')}\n"
        msg += "\n"
    return msg


def get_default_remind_time() -> datetime:
    """Thời gian nhắc mặc định khi không xác định được thời gian: 9h sáng gần nhất.
    - Trước 9h → 9h hôm nay
    - Từ 9h    → 9h sáng hôm sau
    """
    now = datetime.now()
    if now.hour < 9:
        return now.replace(hour=9, minute=0, second=0, microsecond=0)
    return (now + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)

# =========================
# EXTRACT TIME (xịn)
# =========================
def extract_time_advanced(text):
    text = text.lower()

    match = re.search(r"(\d{1,2})(?:[:h](\d{1,2}))?", text)
    if not match:
        return 9, 0  # default

    hour = int(match.group(1))
    minute = int(match.group(2) or 0)

    # xử lý sáng / chiều / tối
    if "chiều" in text or "tối" in text:
        if hour < 12:
            hour += 12

    if "sáng" in text:
        if hour == 12:
            hour = 0

    return hour, minute




# =========================
# MAIN PARSER
# =========================
def parse_time(text):
    try:
        text = normalize(text)
        now = datetime.now()
        print("Now:", now, flush=True)
        print("PARSING:", text, flush=True)

        # =========================
        # 1. RELATIVE TIME
        # =========================
        m = re.search(r"(\d+)\s*(phút|phut|p|')\s*nữa", text)
        if m:
            return now + timedelta(minutes=int(m.group(1)))

        m = re.search(r"(\d+)\s*(giờ|gio|h)\s*nữa", text)
        if m:
            return now + timedelta(hours=int(m.group(1)))

        # =========================
        # 2. EXTRACT TIME
        # =========================
        hour, minute = extract_time(text)

        # =========================
        # 3. TODAY / TOMORROW
        # =========================
        if "hôm nay" in text:
            return now.replace(hour=hour, minute=minute, second=0, microsecond=0)

        if "mai" in text:
            return (now + timedelta(days=1)).replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )

        # =========================
        # 4. WEEKDAY
        # =========================
        for k, v in WEEKDAY_MAP.items():
            if k in text:
                # Tách weekday token ra trước khi extract giờ để tránh "t6" → hour=6
                time_only = text.replace(k, "").strip()
                hour, minute = extract_time(time_only) if re.search(r'\d', time_only) else (9, 0)

                if "tuần tới" in text or "tuần sau" in text:
                    dt = get_weekday(now, v, 1)
                elif "tuần này" in text:
                    dt = get_weekday(now, v, 0)
                else:
                    dt = get_weekday(now, v, 0)
                    dt = dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
                    if dt <= now:
                        dt += timedelta(days=7)
                    return dt

                return dt.replace(hour=hour, minute=minute, second=0, microsecond=0)

        # =========================
        # 5. ONLY TIME (CHỈ KHI TEXT NGẮN)
        # =========================
        
        if re.fullmatch(r"^\d{1,2}(?:[:h]\d{0,2})?$", text):
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            print("ONLY TIME PARSED:", dt, flush=True)
            if dt <= now:
                dt += timedelta(days=1)
                print("ADJUSTED TO TOMORROW:", dt, flush=True)
            print("FINAL ONLY TIME:", dt, flush=True)
            return dt

        # =========================
        #  dạng "14 giờ 30" hoặc "14 giờ"
        # =========================
        m = re.fullmatch(r"(\d{1,2})\s*giờ(?:\s*(\d{1,2}))?", text)
        if m:
            hour = int(m.group(1))
            minute = int(m.group(2) or 0)
            dt = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
            return dt

        # =========================
        # 6. FALLBACK
        # =========================
        print("FALLBACK PARSE Text:", text, flush=True)
        text = re.sub(r"(\d{1,2})\s*h\s*(\d{1,2})", r"\1:\2", text)
        text = re.sub(r"(\d{1,2})\s*h\b", r"\1:00", text)
        print("FALLBACK PARSE Text after:", text, flush=True)
        
        dt = dateparser.parse(
            text,
            languages=["vi", "en"],
            settings={
                "TIMEZONE": "Asia/Ho_Chi_Minh",
                "PREFER_DATES_FROM": "future",
                "DATE_ORDER": "DMY",
            },
        )

        print("FALLBACK PARSED:", dt, flush=True)
        # Nếu dateparser không tìm thấy giờ → trả về 00:00, chuẩn hóa về 09:00
        if dt and dt.hour == 0 and dt.minute == 0:
            # Kiểm tra text gốc có chứa thông tin giờ không
            if not re.search(r'\d{1,2}\s*(?:h|giờ|gio|:|\.)\s*\d{0,2}|\b0\d\b', text):
                dt = dt.replace(hour=9, minute=0, second=0)
        return dt

    except Exception as e:
        print("PARSE ERROR:", e, flush=True)
        return None


def parse_time_new(text):
    try:
        text = normalize(text)
        now = datetime.now()
        print("Now(new):", now, flush=True)
        print("PARSING(new):", text, flush=True)

        m = re.match(
            r"^(thứ\s*[2-7]|t[2-7]|chủ nhật)\s*[,\-]?\s*(\d{1,2}(?:[.:h]\d{1,2})?)\s*$",
            text,
            re.IGNORECASE,
        )
        if not m:
            return None

        weekday_text = normalize(m.group(1))
        time_text = m.group(2)

        weekday_map = {
            "thứ 2": 0,
            "thứ 3": 1,
            "thứ 4": 2,
            "thứ 5": 3,
            "thứ 6": 4,
            "thứ 7": 5,
            "chủ nhật": 6,
            "t2": 0,
            "t3": 1,
            "t4": 2,
            "t5": 3,
            "t6": 4,
            "t7": 5,
        }

        weekday = weekday_map.get(weekday_text)
        if weekday is None:
            return None

        time_norm = re.sub(r"\s*[.:h]\s*", ":", time_text)
        hour, minute = extract_time(time_norm)
        # remind_before = timedelta(minutes=15)
        dt = get_weekday(now, weekday, 0)
        dt = dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=7)
        # dt -= remind_before
        return dt

    except Exception as e:
        print("PARSE NEW ERROR:", e, flush=True)
        return None
# =========================
# PARSE MESSAGE
# =========================
def parse_message(text):
    try:
        repeat_type = "none"

        _custom, text = extract_custom_repeat(text)
        if _custom:
            repeat_type = _custom
        else:
            repeat_match = re.search(
                r"(repeat\s+)?(hàng ngày|hang ngay|daily|hàng tuần|hang tuan|weekly|hàng tháng|hang thang|monthly|hàng năm|hang nam|yearly|ngày thường|ngay thuong|weekday|cuối tuần|cuoi tuan|weekend)",
                text,
                re.IGNORECASE,
            )
            if repeat_match:
                repeat_type = normalize_repeat(repeat_match.group(2))
                text = text.replace(repeat_match.group(0), "")

        _SEP_RE = re.compile(r"\s(at|lúc|luc|vao|vào|@)\s", re.IGNORECASE)

        # Thử tách từ separator phải nhất sang trái để lấy đúng phần thời gian
        # VD: "Hôm đó vào một ngày đẹp trời, đi hóng mát vào 17h T2"
        #     → tách trên "vào" cuối → message = "Hôm đó vào một ngày đẹp trời, đi hóng mát"
        _sep_matches = list(_SEP_RE.finditer(text))
        parts = []
        for _sm in reversed(_sep_matches):
            _candidate_time = text[_sm.end():].strip()
            _candidate_msg  = text[:_sm.start()].strip()
            if _candidate_msg and (parse_time(_candidate_time) or parse_time_new(_candidate_time)):
                parts = [_candidate_msg, _sm.group(1), _candidate_time]
                break
        if not parts:
            parts = _SEP_RE.split(text, maxsplit=1)

        # Xử lý edge case: sau khi strip repeat, separator lúc/at/vào còn đứng đầu text
        if len(parts) < 3:
            text2 = re.sub(r"^(?:lúc|luc|vào|vao|at)\s+", "", text.strip(), flags=re.IGNORECASE)
            if text2 != text:
                _sep_matches2 = list(_SEP_RE.finditer(text2))
                for _sm in reversed(_sep_matches2):
                    _candidate_time = text2[_sm.end():].strip()
                    _candidate_msg  = text2[:_sm.start()].strip()
                    if _candidate_msg and (parse_time(_candidate_time) or parse_time_new(_candidate_time)):
                        parts = [_candidate_msg, _sm.group(1), _candidate_time]
                        break
                if len(parts) < 3:
                    parts = _SEP_RE.split(text2, maxsplit=1)
                if len(parts) < 3:
                    text = text2  # cập nhật text cho timefirst fallback

        if len(parts) < 3:
            result = parse_message_timefirst(text)
            if result and repeat_type != "none":
                return result[0], result[1], repeat_type
            return result

        message = parts[0].strip()
        time_part = parts[2].strip()
        remind_time = parse_time(time_part) or parse_time_new(time_part)
        if not remind_time:
            result = parse_message_timefirst(text)
            if result and repeat_type != "none":
                return result[0], result[1], repeat_type
            return result

        return message, remind_time, repeat_type or "none"

    except Exception as e:
        print("PARSE ERROR:", e, flush=True)
        return None


def parse_message_timefirst(text):
    try:
        repeat_type = "none"
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return None

        first_line = lines[0]
        extra_lines = lines[1:]

        # Dạng: "{giờ} {thứ} {nội dung}" - VD: "10h T3 Họp với đối tác"
        m_tw = re.match(
            r"^(\d{1,2}(?:h\d{0,2}|[.:]\d{1,2}))\s+(thứ\s*[2-7]|t[2-7]|chủ nhật)\s+(.+)$",
            first_line,
            re.IGNORECASE,
        )
        if m_tw:
            time_text = m_tw.group(1)
            weekday_text = m_tw.group(2)
            message = m_tw.group(3).strip()
            if extra_lines:
                message = message + "\n" + "\n".join(extra_lines)
            time_part = f"{weekday_text} {time_text}"
            remind_time = parse_time(time_part)
            if not remind_time:
                return None
            print("time-weekday-first parse:", message, "time part:", time_part, "remind_time:", remind_time, flush=True)
            remind_before = timedelta(minutes=15)
            remind_time -= remind_before
            return message, remind_time, repeat_type or "none"

        # Dạng: "14.00 nội dung..." hoặc "Thứ 4, 14.00 nội dung..."
        m = re.match(
            r"^(?:(thứ\s*[2-7]|t[2-7]|chủ nhật)\s*[,\-]?\s*)?(\d{1,2}(?:[.:h]\d{1,2})?)\s+(.*)$",
            first_line,
            re.IGNORECASE,
        )

        if m:
            prefix = m.group(1) or ""
            time_text = m.group(2)
            message = m.group(3).strip()

            if extra_lines:
                message = message + "\n" + "\n".join(extra_lines)

            time_part = f"{prefix} {time_text}".strip()
            remind_time = parse_time_new(time_part) or parse_time(time_part)
            if not remind_time:
                return None
            print("new parse message:", message, "time part:", time_part, "remind_time:", remind_time, flush=True)
            remind_before = timedelta(minutes=15)
            remind_time -= remind_before
            return message, remind_time, repeat_type or "none"

        return None

    except Exception as e:
        print("PARSE ERROR:", e, flush=True)
        return None


# =========================
# MULTI-SCHEDULE PARSER
# =========================
def parse_multi_reminder(original_text):
    """
    Parse câu lệnh chứa nhiều thứ trong tuần (T2,T4,T6) hoặc nhiều ngày.
    Trả về list[(message, remind_time, repeat_type)] nếu ≥2 thời điểm, else None.
    """
    text = normalize(original_text)

    if LUNAR_KEYWORDS_RE.search(text):
        return None

    # 1. Tách repeat type
    repeat_type = "none"
    _custom, text = extract_custom_repeat(text)
    if _custom:
        repeat_type = _custom
    else:
        repeat_match = re.search(
            r"(repeat\s+)?(hàng ngày|hang ngay|daily|hàng tuần|hang tuan|weekly|"
            r"hàng tháng|hang thang|monthly|hàng năm|hang nam|yearly|"
            r"ngày thường|ngay thuong|weekday|cuối tuần|cuoi tuan|weekend)",
            text, re.IGNORECASE,
        )
        if repeat_match:
            repeat_type = normalize_repeat(repeat_match.group(2))
            text = text.replace(repeat_match.group(0), "").strip()
    text = re.sub(r'\s+', ' ', text).strip()

    # 2. Tách message / time_and_days qua separator lúc/vào/at
    parts = re.split(r"\s(?:at|lúc|luc|vào|vao|@)\s", text, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) >= 2:
        message_part = parts[0].strip()
        time_and_days = parts[1].strip()
    else:
        message_part = None
        time_and_days = text

    def _strip_time(s):
        s = re.sub(
            r'\b\d{1,2}(?:[:.h]\d{0,2})?\s*(?:giờ(?:\s*\d{1,2})?)?\s*(?:sáng|chiều|tối)?\b',
            ' ', s, flags=re.IGNORECASE,
        )
        s = re.sub(r'\b(?:lúc|luc|vào|vao|at)\b', ' ', s, flags=re.IGNORECASE)
        return re.sub(r'\s+', ' ', s).strip()

    # 3a. Nhiều thứ trong tuần (VD: T2, T4, T6)
    wd_tokens = _WEEKDAY_MULTI_RE.findall(time_and_days)
    weekday_ints = []
    seen_wd = set()
    for tok in wd_tokens:
        d = _tok_to_weekday(tok)
        if d is not None and d not in seen_wd:
            seen_wd.add(d)
            weekday_ints.append(d)

    if len(weekday_ints) >= 2:
        time_clean = _WEEKDAY_MULTI_RE.sub(' ', time_and_days)
        time_clean = re.sub(r',\s*', ' ', time_clean)
        time_clean = re.sub(r'\s+', ' ', time_clean).strip()
        hour, minute = extract_time(time_clean) if re.search(r'\d', time_clean) else (9, 0)
        msg = message_part if message_part else _strip_time(time_clean)
        if not msg:
            return None
        now = datetime.now()
        results = []
        for wd in weekday_ints:
            dt = get_weekday(now, wd, 0)
            dt = dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=7)
            results.append((msg, dt, repeat_type))
        return results

    # 3b. Nhiều ngày dạng DD/MM (VD: ngày 20/6, 25/7)
    ddmm_list = re.findall(r'\b(\d{1,2})/(\d{1,2})\b', time_and_days)
    if len(ddmm_list) >= 2:
        time_clean = re.sub(r'\b\d{1,2}/\d{1,2}\b', ' ', time_and_days)
        time_clean = re.sub(r'\b(?:ngày|ngay)\b', ' ', time_clean, flags=re.IGNORECASE)
        time_clean = re.sub(r',\s*', ' ', time_clean)
        time_clean = re.sub(r'\s+', ' ', time_clean).strip()
        hour, minute = extract_time(time_clean) if re.search(r'\d', time_clean) else (9, 0)
        msg = message_part if message_part else _strip_time(time_clean)
        if not msg:
            return None
        now = datetime.now()
        results = []
        for day_s, mon_s in ddmm_list:
            d, m = int(day_s), int(mon_s)
            try:
                dt = datetime(now.year, m, d, hour, minute, 0)
                if dt <= now:
                    if repeat_type == "yearly":
                        dt = dt.replace(year=now.year + 1)
                    elif repeat_type == "monthly":
                        dt = dt + relativedelta(months=1)
                    else:
                        dt = dt.replace(year=now.year + 1)
            except ValueError:
                continue
            results.append((msg, dt, repeat_type))
        if len(results) >= 2:
            return results

    # 3c. Nhiều ngày trong tháng (VD: ngày 5, 10, 20 — chỉ số ngày, không có /MM)
    m_days = re.search(
        r'\b(?:ngày|ngay)\s+((?:\d{1,2}\s*,\s*)+\d{1,2})(?!\s*/)',
        time_and_days,
    )
    if m_days:
        day_nums = [int(x) for x in re.findall(r'\d{1,2}', m_days.group(1)) if 1 <= int(x) <= 31]
        if len(day_nums) >= 2:
            time_clean = time_and_days.replace(m_days.group(0), ' ')
            time_clean = re.sub(r',\s*', ' ', time_clean)
            time_clean = re.sub(r'\s+', ' ', time_clean).strip()
            hour, minute = extract_time(time_clean) if re.search(r'\d', time_clean) else (9, 0)
            msg = message_part if message_part else _strip_time(time_clean)
            if not msg:
                return None
            now = datetime.now()
            results = []
            for day in day_nums:
                try:
                    dt = now.replace(day=day, hour=hour, minute=minute, second=0, microsecond=0)
                except ValueError:
                    first_next = (now + relativedelta(months=1)).replace(day=1)
                    try:
                        dt = first_next.replace(day=day, hour=hour, minute=minute, second=0, microsecond=0)
                    except ValueError:
                        continue
                if dt <= now:
                    try:
                        dt = (dt + relativedelta(months=1)).replace(
                            day=day, hour=hour, minute=minute, second=0, microsecond=0
                        )
                    except ValueError:
                        continue
                results.append((msg, dt, repeat_type))
            if len(results) >= 2:
                return results

    return None


# =========================
# HELPER: CẮT TIN NHẮN DÀI
# =========================
def split_message_chunks(text: str, max_length: int = 3800) -> list[str]:
    """Cắt tin nhắn thành các phần nhỏ hơn max_length (Telegram limit 4096), ưu tiên theo paragraph."""
    if len(text) <= max_length:
        return [text]

    chunks = []
    current_chunk = ""

    paragraphs = text.split("\n\n")
    for para in paragraphs:
        candidate = f"{current_chunk}\n\n{para}" if current_chunk else para
        if len(candidate) <= max_length:
            current_chunk = candidate
        else:
            if current_chunk:
                chunks.append(current_chunk)
                current_chunk = ""
            if len(para) > max_length:
                lines = para.split("\n")
                sub_chunk = ""
                for line in lines:
                    sub_candidate = f"{sub_chunk}\n{line}" if sub_chunk else line
                    if len(sub_candidate) <= max_length:
                        sub_chunk = sub_candidate
                    else:
                        if sub_chunk:
                            chunks.append(sub_chunk)
                            sub_chunk = ""
                        while len(line) > max_length:
                            chunks.append(line[:max_length])
                            line = line[max_length:]
                        sub_chunk = line
                if sub_chunk:
                    current_chunk = sub_chunk
            else:
                current_chunk = para

    if current_chunk:
        chunks.append(current_chunk)

    return chunks


async def send_split_message(update: Update, text: str, parse_mode: str | None = None):
    """Gửi tin nhắn reply an toàn, tự động chia nhỏ nếu vượt quá giới hạn Telegram."""
    chunks = split_message_chunks(text)
    for i, chunk in enumerate(chunks):
        try:
            await update.message.reply_text(chunk, parse_mode=parse_mode)
        except Exception:
            await update.message.reply_text(chunk)
        if i < len(chunks) - 1:
            await asyncio.sleep(0.3)


async def send_bot_split_message(bot, chat_id: int, text: str, parse_mode: str | None = None):
    """Gửi tin nhắn từ bot an toàn, tự động chia nhỏ nếu vượt quá giới hạn Telegram."""
    chunks = split_message_chunks(text)
    for i, chunk in enumerate(chunks):
        try:
            await bot.send_message(chat_id=chat_id, text=chunk, parse_mode=parse_mode)
        except Exception:
            await bot.send_message(chat_id=chat_id, text=chunk)
        if i < len(chunks) - 1:
            await asyncio.sleep(0.3)


# =========================
# HANDLER
# =========================
async def send_help(update: Update):
    await update.message.reply_text(
         "<b>📌 Cách dùng</b>\n\n"
            "1. <b>Thêm reminder</b>\n"
            "   Dạng đầy đủ: <code>Nội dung at/lúc/vào thời gian [repeat tần suất]</code>\n"
            "   Dạng nhanh — thời gian đứng đầu:\n"
            "   • <code>14.00 Nội dung</code>\n"
            "   • <code>Thứ 4, 14.00 Nội dung</code>\n"
            "   • <code>T4 14.00 Nội dung</code>  |  <code>T4, 14.00 Nội dung</code>  |  <code>T4-14.00 Nội dung</code>\n"
            "   • <code>10h T3 Nội dung</code>  — giờ trước, thứ sau (VD: <code>10h T3 Họp với đối tác</code>)\n"
            "   Hỗ trợ T2 T3 T4 T5 T6 T7 và Thứ 2 … Thứ 7\n"
            "   Nếu không nhập giờ, mặc định nhắc lúc <b>9:00</b>\n\n"
            "   <b>Tần suất lặp cố định:</b> <code>hàng ngày</code> | <code>hàng tuần</code> | <code>hàng tháng</code> | <code>hàng năm</code> | <code>ngày thường</code> | <code>cuối tuần</code>\n"
            "   <b>Tần suất lặp tuỳ ý:</b> <code>mỗi N ngày</code> | <code>mỗi N tuần</code> | <code>mỗi N tháng</code> | <code>mỗi N năm</code>\n"
            "   Ví dụ:\n"
            "   • <code>Họp với team lúc 3h chiều hàng ngày</code>\n"
            "   • <code>T4, 14.00 A.XYZ họp rà soát Kế hoạch</code>\n"
            "   • <code>Làm dự toán vào 8h ngày 02/05/2026 hàng tháng</code>\n"
            "   • <code>Khám định kỳ lúc 9h ngày 15/07/2026 mỗi 6 tháng</code>\n"
            "   • <code>Uống thuốc lúc 8h hôm nay mỗi 3 ngày</code>\n"
            "   • <code>Gia hạn domain lúc 9h ngày 05/06/2027 mỗi 2 năm</code>\n\n"
            "   <b>📅 Nhiều ngày/thứ cùng lúc</b> — 1 lệnh tạo nhiều lịch:\n"
            "   <i>Nhiều thứ trong tuần:</i>\n"
            "   • <code>Họp lúc 9h T2, T4, T6 hàng tuần</code>  — lặp mỗi tuần vào T2, T4, T6\n"
            "   • <code>Họp lúc 9h T2, T4, T6</code>  — gửi 1 lần vào T2/T4/T6 gần nhất\n"
            "   <i>Nhiều ngày trong tháng (chỉ số ngày):</i>\n"
            "   • <code>Nộp BC lúc 17h ngày 5, 20 hàng tháng</code>  — lặp ngày 5 và 20 mỗi tháng\n"
            "   • <code>Nộp BC lúc 17h ngày 5, 20</code>  — gửi 1 lần vào ngày 5 và 20 tới\n"
            "   <i>Nhiều ngày DD/MM (có tháng cụ thể):</i>\n"
            "   • <code>Kỷ niệm lúc 8h ngày 20/6, 25/7 hàng năm</code>  — lặp 20/6 và 25/7 mỗi năm\n"
            "   • <code>Kỷ niệm lúc 8h ngày 20/6, 25/7</code>  — gửi 1 lần vào 20/6 và 25/7\n\n"
            "   <b>🌙 Lịch âm</b> — thêm <code>âm lịch</code> hoặc <code>lịch âm</code> vào cuối:\n"
            "   • <code>Giỗ ông nội lúc 8h ngày 15/3 âm lịch hàng năm</code>\n"
            "   • <code>Cúng rằm tháng 7 lúc 9h âm lịch hàng năm</code>\n"
            "   • <code>Mùng 1 tháng giêng 8h Chúc tết âm lịch</code>\n"
            "   Bot tự convert sang dương lịch, nhắc đúng theo âm lịch mỗi chu kỳ.\n"
            "   Tần suất tuỳ ý cũng áp dụng cho lịch âm:\n"
            "   • <code>Giỗ cụ lúc 8h ngày 10/2 âm lịch mỗi 1 năm</code>\n"
            "   • <code>Cúng tổ lúc 9h ngày 15/3 âm lịch mỗi 3 năm</code>\n"
            "   • <code>Cúng mùng 1 lúc 6h tháng giêng âm lịch mỗi 6 tháng</code>\n"
            "   Lịch <b>hàng tháng / hàng năm</b> và <b>mỗi N tháng / mỗi N năm</b> sẽ được nhắc thêm <b>trước 1 ngày</b> cùng giờ.\n\n"
            "2. <b>Xem reminder:</b> <code>ls</code> — xem tất cả\n"
            "   Lọc theo loại: <code>ls none</code> | <code>ls daily</code> | <code>ls weekly</code> | <code>ls monthly</code> | <code>ls yearly</code> | <code>ls weekday</code> | <code>ls weekend</code>\n"
            "   Lọc theo thời gian: <code>ls today</code> hoặc <code>ls hôm nay</code> — hôm nay, chưa nhắc\n"
            "                       <code>ls week</code> hoặc <code>ls tuần</code> — lịch tuần này\n"
            "                       <code>ls month</code> hoặc <code>ls tháng</code> — lịch tháng này\n"
            "   Tìm kiếm: <code>ls từ khoá</code>\n"
            "   Reminder âm lịch hiển thị thêm dòng ngày tháng âm lịch tương ứng.\n\n"
            "3. <b>Xoá reminder:</b> <code>del ID</code> hoặc <code>delete ID</code>\n"
            "   ID lấy từ lệnh xem reminder\n\n"
            "4. <b>Tra cứu lịch âm/dương:</b>\n"
            "   • <code>al</code> — ngày âm lịch hôm nay\n"
            "   • <code>al 15/3/2026</code> — dương → âm\n"
            "   • <code>dl 15/3/2026</code> — âm → dương\n\n"
            "5. <b>Thời tiết hiện tại:</b> <code>weather</code> hoặc <code>wt</code> hoặc <code>tt</code>\n\n"
            "6. <b>Thời tiết theo thành phố:</b> <code>wt {tên thành phố}</code>\n"
            "   Ví dụ: <code>wt Bac Ninh</code>, <code>wt Ha Noi</code>, <code>wt Singapore</code>\n"
            "   Bot gửi thời tiết hiện tại + dự báo cả ngày mai.\n"
            "   Ngoài ra bot tự động gửi dự báo thời tiết vào giờ TIME_INFORMATION trong .env.",
        parse_mode="HTML",
    )


async def add_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    user_id = update.effective_user.id
    # Tin forward: parse thời gian trên nội dung gốc, sau đó mới gắn tiền tố vào nội dung lịch
    _fw_name = get_forward_sender_name(update.message)
    fw_prefix = f"FW from {_fw_name}: " if _fw_name else ""
    try:
        ensure_connection()
    except Exception as e:
        print("DB RECONNECT ERROR:", e, flush=True)
        await update.message.reply_text("❌ Lỗi kết nối database, vui lòng thử lại sau.")
        return
    text_lower = text.lower()
    if text_lower in ["weather", "wt", "tt"]:
        try:
            weather_text = await asyncio.to_thread(format_weather_info)
            await update.message.reply_text(weather_text)
        except Exception as exc:
            await update.message.reply_text(f"Khong lay duoc thong tin thoi tiet: {exc}")
        return

    if text_lower.startswith("wt "):
        city = text[3:].strip()
        if city:
            try:
                weather_text = await asyncio.to_thread(format_weather_info, city)
                await update.message.reply_text(weather_text)
            except Exception as exc:
                await update.message.reply_text(f"Không lấy được thời tiết hiện tại: {exc}")
            try:
                forecast_text = await asyncio.to_thread(format_tomorrow_day_forecast, city)
                await update.message.reply_text(forecast_text)
            except Exception as exc:
                await update.message.reply_text(f"Không lấy được dự báo ngày mai: {exc}")
            return

    # ====== HELP =====
    if text_lower in ["help", "h", "giúp", "giup"]:
        await send_help(update)
        return

    # ====== AL: dương → âm ======
    if text_lower == "al" or text_lower.startswith("al "):
        arg = text[2:].strip()
        try:
            if arg:
                m = re.fullmatch(r'(\d{1,2})[/\-\.](\d{1,2})(?:[/\-\.](\d{2,4}))?', arg)
                if not m:
                    await update.message.reply_text("❌ Định dạng không hợp lệ. Dùng: <code>al dd/mm/yyyy</code> hoặc <code>al dd/mm/yy</code>", parse_mode="HTML")
                    return
                dd, mm = int(m.group(1)), int(m.group(2))
                yy = int(m.group(3)) if m.group(3) else datetime.now().year
                if yy < 100:
                    yy += 2000
            else:
                now = datetime.now()
                dd, mm, yy = now.day, now.month, now.year
            ld, lm, ly, lleap = solar_to_lunar(dd, mm, yy)
            leap_str = " (nhuận)" if lleap else ""
            await update.message.reply_text(
                f"🗓 <b>{dd:02d}/{mm:02d}/{yy} dương lịch</b>\n"
                f"🌙 Tức ngày <b>{ld} tháng {lm}{leap_str} năm {ly}</b> âm lịch",
                parse_mode="HTML"
            )
        except Exception as e:
            await update.message.reply_text(f"❌ Lỗi: {e}")
        return

    # ====== DL: âm → dương ======
    if text_lower.startswith("dl "):
        arg = text[3:].strip()
        try:
            m = re.fullmatch(r'(\d{1,2})[/\-\.](\d{1,2})(?:[/\-\.](\d{2,4}))?', arg)
            if not m:
                await update.message.reply_text("❌ Định dạng không hợp lệ. Dùng: <code>dl dd/mm/yyyy</code>", parse_mode="HTML")
                return
            ld, lm = int(m.group(1)), int(m.group(2))
            ly = int(m.group(3)) if m.group(3) else solar_to_lunar(datetime.now().day, datetime.now().month, datetime.now().year)[2]
            if ly < 100:
                ly += 2000
            sd, sm, sy = lunar_to_solar(ld, lm, ly)
            if sd == 0:
                await update.message.reply_text("❌ Ngày âm lịch không hợp lệ.")
                return
            await update.message.reply_text(
                f"🌙 <b>{ld} tháng {lm} năm {ly} âm lịch</b>\n"
                f"🗓 Tức ngày <b>{sd:02d}/{sm:02d}/{sy}</b> dương lịch",
                parse_mode="HTML"
            )
        except Exception as e:
            await update.message.reply_text(f"❌ Lỗi: {e}")
        return


    # ===== LIST tự nhiên =====
    _ls_prefixes = ["ls", "list", "xem", "danh sách", "danhsach"]
    _is_ls = (
        text.lower() in _ls_prefixes
        or any(text.lower().startswith(p + " ") for p in _ls_prefixes)
    )
    if _is_ls:
        # Xác định filter
        _filter_type = None   # None = tất cả
        _keyword = None

        # Tách phần sau prefix
        _suffix = ""
        for _p in sorted(_ls_prefixes, key=len, reverse=True):
            if text.lower() == _p:
                _suffix = ""
                break
            if text.lower().startswith(_p + " "):
                _suffix = text[len(_p):].strip()
                break

        _REPEAT_FILTERS = {
            "none": "none",
            "daily": "daily",
            "hàng ngày": "daily",
            "hang ngay": "daily",
            "weekly": "weekly",
            "hàng tuần": "weekly",
            "hang tuan": "weekly",
            "monthly": "monthly",
            "hàng tháng": "monthly",
            "hang thang": "monthly",
            "yearly": "yearly",
            "hàng năm": "yearly",
            "hang nam": "yearly",
            "weekday": "weekday",
            "ngày thường": "weekday",
            "ngay thuong": "weekday",
            "weekend": "weekend",
            "cuối tuần": "weekend",
            "cuoi tuan": "weekend",
        }

        _WEEK_KEYWORDS  = {"week", "tuần", "tuan", "tuần này", "tuan nay"}
        _MONTH_KEYWORDS = {"month", "tháng", "thang", "tháng này", "thang nay"}
        _TODAY_KEYWORDS = {"today", "hôm nay", "hom nay"}

        _suffix_lower = _suffix.lower()

        if _suffix_lower in _TODAY_KEYWORDS:
            # Reminders trong ngày hôm nay chưa được nhắc (remind_at >= now)
            now_local = datetime.now(WEATHER_INFORMATION_TIMEZONE)
            today_end = (now_local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            now_naive = now_local.replace(tzinfo=None)
            today_end_naive = today_end.replace(tzinfo=None)
            cursor.execute(
                """
                SELECT * FROM reminders
                WHERE user_id = %s AND is_active = TRUE
                  AND remind_at >= %s AND remind_at < %s
                ORDER BY remind_at ASC
                """,
                (user_id, now_naive, today_end_naive),
            )
            rows = cursor.fetchall()
            title = f"📅 Lịch hôm nay ({now_local.strftime('%d/%m/%Y')}) — chưa nhắc"

        elif _suffix_lower in _WEEK_KEYWORDS:
            # Reminders trong tuần hiện tại (T2–CN)
            now_local = datetime.now(WEATHER_INFORMATION_TIMEZONE)
            week_start = (now_local - timedelta(days=now_local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
            week_end   = week_start + timedelta(days=7)
            cursor.execute(
                """
                SELECT * FROM reminders
                WHERE user_id = %s AND is_active = TRUE
                  AND remind_at >= %s AND remind_at < %s
                ORDER BY remind_at ASC
                """,
                (user_id, week_start, week_end),
            )
            rows = cursor.fetchall()
            title = f"📅 Lịch tuần {week_start.strftime('%d/%m')}–{(week_end - timedelta(days=1)).strftime('%d/%m/%Y')}"

        elif _suffix_lower in _MONTH_KEYWORDS:
            # Reminders trong tháng hiện tại
            now_local = datetime.now(WEATHER_INFORMATION_TIMEZONE)
            month_start = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            if now_local.month == 12:
                month_end = now_local.replace(year=now_local.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
            else:
                month_end = now_local.replace(month=now_local.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
            cursor.execute(
                """
                SELECT * FROM reminders
                WHERE user_id = %s AND is_active = TRUE
                  AND remind_at >= %s AND remind_at < %s
                ORDER BY remind_at ASC
                """,
                (user_id, month_start, month_end),
            )
            rows = cursor.fetchall()
            title = f"📅 Lịch tháng {now_local.strftime('%m/%Y')}"

        else:
            title = "📋 Reminder"
            if _suffix_lower in _REPEAT_FILTERS:
                _filter_type = _REPEAT_FILTERS[_suffix_lower]
            elif _suffix:
                _keyword = _suffix_lower

            if _filter_type is not None:
                cursor.execute(
                    "SELECT * FROM reminders WHERE user_id=%s AND is_active=TRUE AND repeat_type=%s ORDER BY remind_at DESC",
                    (user_id, _filter_type),
                )
            elif _keyword is not None:
                cursor.execute(
                    "SELECT * FROM reminders WHERE user_id=%s AND is_active=TRUE AND LOWER(message) LIKE %s ORDER BY remind_at DESC",
                    (user_id, f"%{_keyword}%"),
                )
            else:
                cursor.execute(
                    "SELECT * FROM reminders WHERE user_id=%s AND is_active=TRUE ORDER BY remind_at DESC",
                    (user_id,),
                )
            rows = cursor.fetchall()

        if not rows:
            await update.message.reply_text("📭 Dạ anh chưa có lịch gì ạ!")
            return

        msg = format_reminder_listing(rows, title)
        await send_split_message(update, msg)
        return

    # ===== DELETE tự nhiên =====
    match_del = re.match(r"(del|delete|xoá|xoa)\s+(\d+)", text, re.IGNORECASE)
    if match_del:
        rid = match_del.group(2)

        cursor.execute(
            "UPDATE reminders SET is_active=FALSE WHERE id=%s AND user_id=%s",
            (rid, user_id),
        )
        db.commit()

        await update.message.reply_text(f"🗑️ Em đã bỏ {rid} ra khỏi lịch của anh ạ")
        return

    # ===== ADD =====
    is_lunar = bool(LUNAR_KEYWORDS_RE.search(text))
    lunar_day = lunar_month = lunar_year = None
    lunar_leap = False
    _fallback_hint = False
    _llm_auto_slot_note = None
    _llm_intent = None
    _llm_explicit_time = False
    _llm_parsed = False
    _dict_auto_slot_note = None
    _labeled_res = None
    parse_source = None

    # ===== 1. RULE: Thử parse nhiều ngày/thứ trong 1 lệnh =====
    if not is_lunar:
        multi = parse_multi_reminder(text)
        if multi and len(multi) >= 2 and not rule_result_is_trustworthy(text, [multi[0][0]], multi=True):
            print(f"⚠️ RULE MULTI REJECTED: '{text}' -> {multi[0][0]!r}", flush=True)
            multi = None
        if multi and len(multi) >= 2:
            inserted, _ = _insert_many_reminders(user_id, multi, fw_prefix, source_text=text)
            if not inserted:
                await update.message.reply_text("⚠️ Dạ, tất cả lịch này em đã note rồi ạ!")
                return
            await update.message.reply_text(
                format_many_reminders_reply(inserted, PARSE_SOURCE_RULE), parse_mode="HTML"
            )
            return

    # ===== 1. RULE: parser nội bộ =====
    parsed = False
    if is_lunar:
        lunar_parsed = parse_lunar_reminder(text)
        if lunar_parsed:
            message, remind_time, repeat_type, lunar_day, lunar_month, lunar_year, lunar_leap = lunar_parsed
            parsed = True
    else:
        parsed_res = parse_message(text)
        if (parsed_res and not rule_keyword_time_is_exact(text)
                and not rule_result_is_trustworthy(text, [parsed_res[0]])):
            print(f"⚠️ RULE REJECTED: '{text}' -> {parsed_res[0]!r}", flush=True)
            parsed_res = None
        if parsed_res:
            message, remind_time, repeat_type = parsed_res
            # "5h" nhắn lúc chiều (5h sáng đã qua, 17h chưa tới) → 17h hôm nay, không phải 5h sáng mai
            shifted = shift_bare_hour_to_pm(text, remind_time, repeat_type)
            if shifted != remind_time:
                print(f"🕔 BARE HOUR → PM: '{text}' {remind_time:%d/%m %H:%M} -> {shifted:%d/%m %H:%M}", flush=True)
                remind_time = shifted
            parsed = True
    if parsed:
        parse_source = PARSE_SOURCE_RULE

    # ===== 2a. DICTIONARY – DÒNG NHÃN: email/thông báo "Thời gian: 14h thứ 5 ngày 3/12" =====
    # Chạy TRƯỚC Dictionary thường: tin có dòng nhãn thì lấy giờ từ nhãn (nhắc 15/5 phút, cảnh báo thứ/ngày lệch).
    if not parsed and not is_lunar:
        try:
            _labeled_res = parse_labeled_fields(text)
        except Exception:
            logger.exception("labeled_parse_failed")
            _labeled_res = None
        if _labeled_res:
            print(f"🧾 LABELED FIELD: '{_labeled_res.label}' -> '{_labeled_res.standard_syntax}'", flush=True)
            _, remind_time, repeat_type = dictionary_items_via_rule(_labeled_res)[0]
            message = text
            parsed = True
            parse_source = PARSE_SOURCE_DICTIONARY
            if _labeled_res.auto_time:
                _dict_auto_slot_note = (
                    f"\n💡 <i>(Dòng \"{html.escape(_labeled_res.label)}\" không có giờ cụ thể, "
                    f"em đặt lúc {remind_time.strftime('%H:%M')})</i>"
                )

    # ===== 2. DICTIONARY: ánh xạ từ điển (dictionary.json) =====
    if not parsed:
        try:
            dict_res = parse_with_dictionary(text)
        except Exception as exc:
            logger.exception("dictionary_parse_failed")
            dict_res = None

        if dict_res:
            print(f"📖 DICTIONARY CONVERTED: '{text}' -> '{dict_res.standard_syntax}'", flush=True)
            if dict_res.is_lunar:
                lunar_parsed = parse_lunar_reminder(dict_res.standard_syntax)
                if lunar_parsed:
                    message, remind_time, repeat_type, lunar_day, lunar_month, lunar_year, lunar_leap = lunar_parsed
                    is_lunar = True
                    parsed = True
            elif len(dict_res.items) > 1:
                # Giữ nguyên văn bản gốc cho từng lịch, chỉ lấy thời gian/lặp từ kết quả bóc tách
                rule_items = [(text, dt, rtype) for _, dt, rtype in dictionary_items_via_rule(dict_res)]
                inserted, _ = _insert_many_reminders(user_id, rule_items, fw_prefix, source_text=text)
                if not inserted:
                    await update.message.reply_text("⚠️ Dạ, tất cả lịch này em đã note rồi ạ!")
                    return
                await update.message.reply_text(
                    format_many_reminders_reply(inserted, PARSE_SOURCE_DICTIONARY), parse_mode="HTML"
                )
                return
            elif dict_res.items:
                message, remind_time, repeat_type = dictionary_items_via_rule(dict_res)[0]
                parsed = True

            if parsed:
                parse_source = PARSE_SOURCE_DICTIONARY
                if dict_res.auto_time:
                    _dict_auto_slot_note = (
                        f"\n💡 <i>(Không thấy giờ cụ thể, em đặt lúc {remind_time.strftime('%H:%M')} theo ngữ cảnh)</i>"
                    )

    # ===== 3. LLM: chỉ gọi khi Rule và Dictionary đều không nhận diện được =====
    if not parsed:
        now_local = datetime.now(WEATHER_INFORMATION_TIMEZONE)
        try:
            llm_data = await parse_with_gemini(text, now_local)
        except Exception as exc:
            print("LLM CALL ERROR:", exc, flush=True)
            llm_data = None

        if llm_data:
            # 1. Kiểm tra có phải là reminder không
            if not llm_data.get("is_reminder"):
                reply_txt = llm_data.get("reply_text")
                if reply_txt:
                    await update.message.reply_text(reply_txt)
                else:
                    await update.message.reply_text(
                        "Dạ em nghe ạ! Nếu anh muốn đặt lịch nhắc, hãy nhắn nội dung kèm thời gian nhé (hoặc gửi <code>h</code> để xem hướng dẫn).",
                        parse_mode="HTML"
                    )
                return

            items = llm_data.get("reminders") or []
            if not items and llm_data.get("standard_syntax"):
                items = [llm_data]

            # 2a. Trường hợp LLM tách ra NHIỀU lịch (Multi-reminders / Batch)
            if len(items) > 1:
                inserted = []
                skipped_duplicates = 0
                for item in items:
                    std_text = item.get("standard_syntax")
                    if not std_text:
                        continue
                    item_is_lunar = bool(item.get("is_lunar") or LUNAR_KEYWORDS_RE.search(std_text))
                    item_parsed = False
                    if item_is_lunar:
                        lunar_res = parse_lunar_reminder(std_text)
                        if lunar_res:
                            m_msg, m_time, m_rtype, m_ld, m_lm, m_ly, m_leap = lunar_res
                            item_parsed = True
                            m_lunar = True
                    else:
                        parsed_res = parse_message(std_text)
                        if parsed_res:
                            m_msg, m_time, m_rtype = parsed_res
                            item_parsed = True
                            m_lunar, m_ld, m_lm, m_ly, m_leap = False, None, None, None, False

                    if not item_parsed:
                        m_msg = item.get("clean_message") or std_text
                        m_time = parse_time(std_text) or get_default_remind_time()
                        m_rtype = item.get("repeat_type") or "none"
                        m_lunar, m_ld, m_lm, m_ly, m_leap = False, None, None, None, False

                    m_msg = fw_prefix + m_msg
                    item_intent = intent_from_llm(item, item.get("clean_message") or std_text)
                    to_add = build_intent_reminders(
                        m_msg, m_time, m_rtype, item_intent,
                        minute_alerts=bool(item.get("has_explicit_time") or item.get("is_meeting")) and not m_lunar,
                    )

                    # Kiểm tra xem lịch chính đã tồn tại chưa
                    cursor.execute(
                        "SELECT id FROM reminders WHERE user_id=%s AND message=%s AND remind_at=%s AND is_active=TRUE",
                        (user_id, m_msg, m_time),
                    )
                    if cursor.fetchone():
                        skipped_duplicates += 1
                        continue

                    for reminder_message, reminder_at, reminder_repeat_type in to_add:
                        cursor.execute(
                            "SELECT id FROM reminders WHERE user_id=%s AND message=%s AND remind_at=%s AND is_active=TRUE",
                            (user_id, reminder_message, reminder_at),
                        )
                        if cursor.fetchone():
                            continue

                        is_main = reminder_message == m_msg
                        cursor.execute(
                            "INSERT INTO reminders (user_id, message, remind_at, repeat_type, is_lunar, lunar_day, lunar_month, lunar_year, lunar_leap, intent)"
                            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (user_id, reminder_message, reminder_at, reminder_repeat_type,
                             m_lunar if is_main else False, m_ld if is_main else None, m_lm if is_main else None,
                             m_ly if is_main else None, m_leap if is_main else False, item_intent.id),
                        )
                    inserted.append((m_msg, m_time, m_rtype, item_intent, format_alert_line(to_add)))

                db.commit()

                if not inserted:
                    if skipped_duplicates > 0:
                        await update.message.reply_text("⚠️ Dạ, tất cả lịch này trước đó em đã note rồi ạ!")
                    else:
                        await update.message.reply_text("❌ Em không thể tạo được lịch nào từ danh sách này. Vui lòng kiểm tra lại.")
                    return

                lines = [f"✅ <b>Dạ em đã thêm {len(inserted)} lịch nhắc vào danh sách của anh:</b>\n"]
                for (m_msg, m_time, m_rtype, m_intent, m_alert_line) in inserted:
                    wd = weekday_vi(m_time)
                    time_str = f"{wd}, {m_time.strftime('%d-%m-%Y %H:%M')}"
                    rt_str = format_repeat_type(m_rtype) if m_rtype != "none" else "1 lần"
                    badge = intent_badge(m_intent.id)
                    alert_note = ""
                    if m_alert_line:
                        alert_note = " <i>(nhắc " + m_alert_line.split("</b> ", 1)[-1] + ")</i>"
                    lines.append(f"• <b>{html.escape(m_msg)}</b>{badge}\n  ⏰ {time_str} ({rt_str}){alert_note}")

                if skipped_duplicates > 0:
                    lines.append(f"\n<i>(Đã bỏ qua {skipped_duplicates} lịch bị trùng trước đó)</i>")
                lines.append(format_parse_source(PARSE_SOURCE_LLM))

                msg_reply = "\n".join(lines)
                await send_split_message(update, msg_reply, parse_mode="HTML")
                return

            # 2b. Người dùng tạo 1 reminder -> Lấy cú pháp chuẩn đã được LLM convert
            single_item = items[0] if items else llm_data
            std_text = single_item.get("standard_syntax")
            if std_text:
                print(f"🤖 LLM CONVERTED: '{text}' -> '{std_text}'", flush=True)
                is_lunar = bool(LUNAR_KEYWORDS_RE.search(std_text))
                if is_lunar:
                    lunar_parsed = parse_lunar_reminder(std_text)
                    if lunar_parsed:
                        message, remind_time, repeat_type, lunar_day, lunar_month, lunar_year, lunar_leap = lunar_parsed
                        parsed = True
                else:
                    parsed_res = parse_message(std_text)
                    if parsed_res:
                        message, remind_time, repeat_type = parsed_res
                        parsed = True

                # Nếu người dùng không chỉ định giờ, ghi chú nhỏ về giờ gợi ý (9h hoặc 16h)
                if parsed and not single_item.get("has_explicit_time"):
                    slot = single_item.get("suggested_slot")
                    slot_desc = "9h sáng" if slot == "morning_9h" else "16h chiều" if slot == "afternoon_16h" else f"{remind_time.strftime('%H:%M')}"
                    _llm_auto_slot_note = f"\n💡 <i>(Em đã tự động đặt vào lúc {slot_desc} theo ngữ cảnh cho anh)</i>"

                if parsed:
                    _llm_intent = intent_from_llm(single_item, single_item.get("clean_message") or text)
                    _llm_explicit_time = bool(single_item.get("has_explicit_time") or single_item.get("is_meeting"))
                _llm_parsed = parsed
                if parsed:
                    parse_source = PARSE_SOURCE_LLM

    # Fallback cuối cùng nếu cả regex và LLM không parse được
    if not parsed:
        if is_lunar:
            await update.message.reply_text(
                "❌ Em chưa hiểu ngày âm lịch anh nhập ạ!\n"
                "Thử dạng: <code>Giỗ ông nội lúc 8h ngày 15/3 âm lịch</code>\n"
                "hoặc: <code>Rằm tháng Giêng 9h Cúng nhà âm lịch hàng năm</code>\n\n"
                "💡 Gửi <code>h</code> để xem hướng dẫn cú pháp chi tiết.",
                parse_mode="HTML"
            )
            return
        else:
            # Không nhận ra cú pháp → dùng toàn bộ text làm nội dung, thời gian thông minh
            message = text
            remind_time = get_default_remind_time()
            repeat_type = "none"
            _fallback_hint = True
            parse_source = PARSE_SOURCE_DEFAULT

    # Tin forward, tin nhờ Dictionary hoặc LLM: giữ nguyên văn bản gốc, chỉ lấy thời gian từ kết quả bóc tách
    if fw_prefix or _llm_parsed or parse_source == PARSE_SOURCE_DICTIONARY:
        message = fw_prefix + text

    # Intent (loại việc): LLM trả về; Rule/Dictionary/Default phân loại bằng intents.json.
    # Nhắc trước theo phút khi có giờ cụ thể (LLM: has_explicit_time; Rule/Dict: có giờ trong câu),
    # hoặc khi intent cho phép nhắc theo buổi (mời ăn "trưa mai", "tối nay").
    if parse_source == PARSE_SOURCE_LLM and _llm_intent is not None:
        intent = _llm_intent
        minute_alerts = _llm_explicit_time and not is_lunar
    else:
        intent = detect_intent(text)
        minute_alerts = (
            parse_source in (PARSE_SOURCE_RULE, PARSE_SOURCE_DICTIONARY)
            and minute_alerts_apply(text, repeat_type, is_lunar)
        )
    if not is_lunar and not minute_alerts and parse_source != PARSE_SOURCE_DEFAULT and intent.period_times:
        try:
            period_time, period_hit = apply_intent_period_time(text, intent, remind_time, repeat_type)
        except Exception:
            logger.exception("intent_period_time_failed")
            period_time, period_hit = remind_time, False
        if period_time != remind_time:
            print(f"🍽 INTENT PERIOD TIME: '{text}' {remind_time:%d/%m %H:%M} -> {period_time:%d/%m %H:%M}", flush=True)
            remind_time = period_time
            note = f"\n💡 <i>(Không thấy giờ cụ thể, em đặt lúc {remind_time.strftime('%H:%M')} theo giờ {intent.label.lower()})</i>"
            _llm_auto_slot_note, _dict_auto_slot_note = None, note
        minute_alerts = period_hit and intent.alerts_on_period
    # Email/thông báo có dòng nhãn: loại việc theo nhãn (hạn → deadline, phòng họp/họp → họp),
    # có giờ cụ thể → luôn nhắc trước 15 và 5 phút (labeled_fields.alerts_before_minutes)
    alert_minutes = None
    if _labeled_res is not None:
        if _labeled_res.intent_hint:
            intent = get_intent(_labeled_res.intent_hint)
        minute_alerts = bool(_labeled_res.alert_minutes)
        alert_minutes = _labeled_res.alert_minutes

    text_repeat =format_repeat_type(repeat_type) if repeat_type != "none" else ""

    wd = weekday_vi(remind_time)
    solar_str = f"{wd}, {remind_time.strftime('%d-%m-%Y %H:%M')}"
    if is_lunar and lunar_day:
        lunar_label = f"tháng {lunar_month}" + (" nhuận" if lunar_leap else "")
        lunar_str = f"ngày {lunar_day} {lunar_label} năm {lunar_year} âm lịch"
        time_display = f"{solar_str} dương lịch, tức {lunar_str}"
    else:
        time_display = solar_str

    text_reply = (
        f"✅ <b>Dạ em đã thêm vào lịch của anh</b>\n"
        f"🕒 <b>Thời gian:</b> <i>{time_display}</i>\n"
        f"📌 <b>Nội dung:</b> <i>{html.escape(message)}</i>\n"
    )
    if repeat_type != "none":
        text_reply += f"🔁 <b>Tần suất:</b> {text_repeat}"
    if _llm_auto_slot_note:
        text_reply += _llm_auto_slot_note
    if _dict_auto_slot_note:
        text_reply += _dict_auto_slot_note
    reminders_to_add = build_intent_reminders(
        message, remind_time, repeat_type, intent, minute_alerts, alert_minutes=alert_minutes
    )
    is_meeting = intent.id == "hop"
    text_reply += format_intent_lines(intent, repeat_type)
    text_reply += format_alert_line(reminders_to_add)
    if _labeled_res is not None:
        text_reply += f"\n🧾 <b>Lấy giờ từ dòng:</b> {html.escape(_labeled_res.label.capitalize())}"
        if _labeled_res.places:
            text_reply += f"\n📍 <b>Địa điểm:</b> {html.escape(_labeled_res.places[0])}"
        for w in _labeled_res.warnings:
            text_reply += f"\n⚠️ {html.escape(w)}"
    text_reply += "\n" + format_parse_source(parse_source or PARSE_SOURCE_DEFAULT)
    if not is_lunar and _fallback_hint:
        text_reply += "\n\n💡 Gửi <code>h</code> để xem hướng dẫn cú pháp chi tiết."

    cursor.execute(
        "SELECT id FROM reminders WHERE user_id=%s AND message=%s AND remind_at=%s AND is_active=TRUE ORDER BY remind_at DESC",
        (user_id, message, remind_time),
    )

    if cursor.fetchone():
        await update.message.reply_text("⚠️ Dạ, lịch này trước đó em đã note rồi ạ!")
        return

    try:
        for idx, (reminder_message, reminder_at, reminder_repeat_type) in enumerate(reminders_to_add):
            main = idx == 0  # lịch nhắc thêm không mang thông tin âm lịch của lịch chính
            cursor.execute(
                "INSERT INTO reminders (user_id, message, remind_at, repeat_type, is_lunar, lunar_day, lunar_month, lunar_year, lunar_leap, intent)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (user_id, reminder_message, reminder_at, reminder_repeat_type,
                 is_lunar if main else False, lunar_day if main else None, lunar_month if main else None,
                 lunar_year if main else None, lunar_leap if main else False, intent.id),
            )
        db.commit()
    except Exception:
        db.rollback()
        raise

    logger.info(
        "reminder_created user_id=%s reminder_count=%s intent=%s is_meeting=%s source=%s lunar=%s",
        user_id,
        len(reminders_to_add),
        intent.id,
        is_meeting,
        parse_source,
        is_lunar,
    )

    await update.message.reply_text(text_reply, parse_mode="HTML")

# =========================
# COMMANDS
# =========================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_help(update)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_help(update)


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await add_reminder(update, context)

async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("❌ /delete ID")
        return

    rid = context.args[0]

    try:
        ensure_connection()
    except Exception as e:
        print("DB RECONNECT ERROR:", e, flush=True)
        await update.message.reply_text("❌ Lỗi kết nối database, vui lòng thử lại sau.")
        return

    cursor.execute(
        "UPDATE reminders SET is_active=FALSE WHERE id=%s AND user_id=%s",
        (rid, update.effective_user.id),
    )
    db.commit()

    await update.message.reply_text("🗑️ Đã xoá")

# =========================
# WORKER
# =========================
async def worker(app):
    while True:
        now = datetime.now()

        try:
            ensure_connection()
        except Exception as e:
            print("DB RECONNECT ERROR:", e, flush=True)
            await asyncio.sleep(30)
            continue

        cursor.execute(
            "SELECT * FROM reminders WHERE remind_at<=%s AND is_active=TRUE",
            (now,),
        )

        rows = cursor.fetchall()

        # Nhắc trước 1 ngày cho monthly/yearly (chỉ check 1 lần mỗi phút)
        if now.second < 10:
            pre_window_start = now.replace(second=0, microsecond=0) - timedelta(seconds=1)
            pre_window_end   = now.replace(second=0, microsecond=0) + timedelta(seconds=1)
            cursor.execute(
                """
                SELECT * FROM reminders
                WHERE (repeat_type IN ('monthly', 'yearly')
                       OR repeat_type LIKE 'every_%m'
                       OR repeat_type LIKE 'every_%y')
                  AND is_active = TRUE
                  AND DATE_SUB(remind_at, INTERVAL 1 DAY) > %s
                  AND DATE_SUB(remind_at, INTERVAL 1 DAY) <= %s
                """,
                (pre_window_start, pre_window_end),
            )
            pre_rows = cursor.fetchall()
            for r in pre_rows:
                try:
                    remind_date = r["remind_at"].strftime("%d-%m-%Y %H:%M")
                    await app.bot.send_message(
                        chat_id=r["user_id"],
                        text=f"🔔 <b>Nhắc trước 1 ngày</b>\n📌 {r['message']}\n⏰ {remind_date}",
                        parse_mode="HTML",
                    )
                except Exception as e:
                    print("PRE-REMIND ERROR:", e, flush=True)

        for r in rows:
            try:
                _is_repeat = r.get("repeat_type") and r["repeat_type"] != "none"
                _notif_text = f"⏰ {r['message']}"
                if _is_repeat:
                    _notif_text += f"\n<i>· ID {r['id']}</i>"
                await app.bot.send_message(
                    chat_id=r["user_id"],
                    text=_notif_text,
                    parse_mode="HTML",
                )

                if r["repeat_type"] == "daily":
                    next_time = r["remind_at"] + timedelta(days=1)
                    next_lunar_update = {}
                elif r["repeat_type"] == "weekly":
                    next_time = r["remind_at"] + timedelta(days=7)
                    next_lunar_update = {}
                elif r["repeat_type"] == "weekday":
                    # T2-T4(0-3): +1 ngày; T5(4)/T6(5)/CN(6): nhảy về T2
                    _skip = {4: 3, 5: 2, 6: 1}
                    next_time = r["remind_at"] + timedelta(days=_skip.get(r["remind_at"].weekday(), 1))
                    next_lunar_update = {}
                elif r["repeat_type"] == "weekend":
                    # T7(5) → CN(6): +1; CN(6) → T7(5): +6; khác → T7 kế
                    _d = r["remind_at"].weekday()
                    if _d == 5:
                        next_time = r["remind_at"] + timedelta(days=1)
                    elif _d == 6:
                        next_time = r["remind_at"] + timedelta(days=6)
                    else:
                        next_time = r["remind_at"] + timedelta(days=(5 - _d) % 7 or 7)
                    next_lunar_update = {}
                elif r["repeat_type"] == "monthly":
                    if r.get("is_lunar") and r.get("lunar_day"):
                        lm = r["lunar_month"] % 12 + 1
                        ly = r["lunar_year"] + (1 if r["lunar_month"] == 12 else 0)
                        sol_d, sol_m, sol_y = lunar_to_solar(r["lunar_day"], lm, ly, bool(r.get("lunar_leap")))
                        if sol_d > 0:
                            next_time = r["remind_at"].replace(year=sol_y, month=sol_m, day=sol_d)
                            next_lunar_update = {"lunar_month": lm, "lunar_year": ly}
                        else:
                            next_time = r["remind_at"] + relativedelta(months=1)
                            next_lunar_update = {}
                    else:
                        next_time = r["remind_at"] + relativedelta(months=1)
                        next_lunar_update = {}
                elif r["repeat_type"] == "yearly":
                    if r.get("is_lunar") and r.get("lunar_day"):
                        ly = r["lunar_year"] + 1
                        sol_d, sol_m, sol_y = lunar_to_solar(r["lunar_day"], r["lunar_month"], ly, bool(r.get("lunar_leap")))
                        if sol_d > 0:
                            next_time = r["remind_at"].replace(year=sol_y, month=sol_m, day=sol_d)
                            next_lunar_update = {"lunar_year": ly}
                        else:
                            next_time = r["remind_at"] + relativedelta(years=1)
                            next_lunar_update = {}
                    else:
                        next_time = r["remind_at"] + relativedelta(years=1)
                        next_lunar_update = {}
                elif r["repeat_type"] and r["repeat_type"].startswith("every_"):
                    _cm = re.fullmatch(r"every_(\d+)([dwmy])", r["repeat_type"])
                    if _cm:
                        _n, _u = int(_cm.group(1)), _cm.group(2)
                        if _u == "d":
                            next_time = r["remind_at"] + timedelta(days=_n)
                            next_lunar_update = {}
                        elif _u == "w":
                            next_time = r["remind_at"] + timedelta(weeks=_n)
                            next_lunar_update = {}
                        elif _u == "m":
                            if r.get("is_lunar") and r.get("lunar_day"):
                                _total = r["lunar_month"] + _n
                                _new_ly = r["lunar_year"] + (_total - 1) // 12
                                _new_lm = (_total - 1) % 12 + 1
                                sol_d, sol_m, sol_y = lunar_to_solar(r["lunar_day"], _new_lm, _new_ly, bool(r.get("lunar_leap")))
                                if sol_d > 0:
                                    next_time = r["remind_at"].replace(year=sol_y, month=sol_m, day=sol_d)
                                    next_lunar_update = {"lunar_month": _new_lm, "lunar_year": _new_ly}
                                else:
                                    next_time = r["remind_at"] + relativedelta(months=_n)
                                    next_lunar_update = {}
                            else:
                                next_time = r["remind_at"] + relativedelta(months=_n)
                                next_lunar_update = {}
                        elif _u == "y":
                            if r.get("is_lunar") and r.get("lunar_day"):
                                _new_ly = r["lunar_year"] + _n
                                sol_d, sol_m, sol_y = lunar_to_solar(r["lunar_day"], r["lunar_month"], _new_ly, bool(r.get("lunar_leap")))
                                if sol_d > 0:
                                    next_time = r["remind_at"].replace(year=sol_y, month=sol_m, day=sol_d)
                                    next_lunar_update = {"lunar_year": _new_ly}
                                else:
                                    next_time = r["remind_at"] + relativedelta(years=_n)
                                    next_lunar_update = {}
                            else:
                                next_time = r["remind_at"] + relativedelta(years=_n)
                                next_lunar_update = {}
                        else:
                            next_time = None
                            next_lunar_update = {}
                    else:
                        next_time = None
                        next_lunar_update = {}
                else:
                    next_time = None
                    next_lunar_update = {}

                if next_time:
                    if next_lunar_update:
                        if "lunar_month" in next_lunar_update and "lunar_year" in next_lunar_update:
                            cursor.execute(
                                "UPDATE reminders SET lunar_month=%s, lunar_year=%s, remind_at=%s WHERE id=%s",
                                (next_lunar_update["lunar_month"], next_lunar_update["lunar_year"], next_time, r["id"]),
                            )
                        elif "lunar_year" in next_lunar_update:
                            cursor.execute(
                                "UPDATE reminders SET lunar_year=%s, remind_at=%s WHERE id=%s",
                                (next_lunar_update["lunar_year"], next_time, r["id"]),
                            )
                    else:
                        cursor.execute(
                            "UPDATE reminders SET remind_at=%s WHERE id=%s",
                            (next_time, r["id"]),
                        )
                else:
                    cursor.execute(
                        "UPDATE reminders SET is_active=FALSE WHERE id=%s",
                        (r["id"],),
                    )

                db.commit()

            except Exception as e:
                print("SEND ERROR:", e, flush=True)

        await asyncio.sleep(10)


def parse_time_information(value):
    if not value:
        return None

    try:
        return datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError as exc:
        raise ValueError("TIME_INFORMATION must use HH:MM format, for example 21:00") from exc


async def weather_information_worker(app):
    try:
        target_time = parse_time_information(TIME_INFORMATION)
    except ValueError as exc:
        print(f"WEATHER INFO DISABLED: {exc}", flush=True)
        return

    if not target_time:
        print("WEATHER INFO DISABLED: Missing TIME_INFORMATION in .env", flush=True)
        return

    sent_date = None

    while True:
        now = datetime.now(WEATHER_INFORMATION_TIMEZONE)

        if (
            now.hour == target_time.hour
            and now.minute == target_time.minute
            and sent_date != now.date()
        ):
            try:
                cursor.execute("SELECT DISTINCT user_id FROM reminders WHERE user_id IS NOT NULL")
                users = cursor.fetchall()

                if users:
                    weather_7am_text = await asyncio.to_thread(format_tomorrow_7am_forecast)
                    weather_day_text = await asyncio.to_thread(format_tomorrow_day_forecast)

                    for user in users:
                        try:
                            await app.bot.send_message(
                                chat_id=user["user_id"],
                                text=weather_7am_text,
                            )
                            await app.bot.send_message(
                                chat_id=user["user_id"],
                                text=weather_day_text,
                            )
                        except Exception as exc:
                            print(f"WEATHER INFO SEND ERROR user_id={user['user_id']}: {exc}", flush=True)

                sent_date = now.date()
            except Exception as exc:
                sent_date = now.date()
                print("WEATHER INFO ERROR:", exc, flush=True)

        await asyncio.sleep(30)


async def monthly_summary_worker(app):
    sent_month = None

    while True:
        now = datetime.now(WEATHER_INFORMATION_TIMEZONE)

        if now.day == 1 and now.hour == 9 and now.minute == 0 and sent_month != (now.year, now.month):
            try:
                ensure_connection()
                # Tìm các reminder trong tháng hiện tại
                month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                if now.month == 12:
                    month_end = now.replace(year=now.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
                else:
                    month_end = now.replace(month=now.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)

                cursor.execute("SELECT DISTINCT user_id FROM reminders WHERE is_active=TRUE")
                users = cursor.fetchall()

                for user in users:
                    uid = user["user_id"]
                    cursor.execute(
                        """
                        SELECT * FROM reminders
                        WHERE user_id = %s AND is_active = TRUE
                          AND remind_at >= %s AND remind_at < %s
                        ORDER BY remind_at ASC
                        """,
                        (uid, month_start, month_end),
                    )
                    rows = cursor.fetchall()
                    if not rows:
                        continue

                    month_name = now.strftime("%m/%Y")
                    msg = f"📅 <b>Lịch tháng {month_name}</b>\n\n"
                    for r in rows:
                        lunar_line = ""
                        if r.get("is_lunar") and r.get("lunar_day"):
                            lunar_label = f"tháng {r['lunar_month']}" + (" nhuận" if r.get("lunar_leap") else "")
                            lunar_line = f"\n🌙 Âm lịch: ngày {r['lunar_day']} {lunar_label} năm {r['lunar_year']} {r['remind_at'].strftime('%H:%M')}"
                        wd = weekday_vi(r["remind_at"])
                        msg += f"ID: {r['id']}\n"
                        msg += f"⏰ {wd}, {r['remind_at'].strftime('%d-%m-%Y %H:%M')}{lunar_line}\n"
                        msg += f"📌 {r['message']}\n"
                        msg += f"🔁 {format_repeat_type(r['repeat_type'])}\n\n"

                    try:
                        await send_bot_split_message(app.bot, uid, msg, parse_mode="HTML")
                    except Exception as e:
                        print(f"MONTHLY SUMMARY SEND ERROR uid={uid}: {e}", flush=True)

                sent_month = (now.year, now.month)
            except Exception as e:
                print(f"MONTHLY SUMMARY ERROR: {e}", flush=True)

        await asyncio.sleep(30)


async def on_telegram_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Bắt và log lỗi Telegram tránh spam unhandled exception / Bad Gateway."""
    err = context.error
    import telegram.error
    if isinstance(err, (telegram.error.NetworkError, telegram.error.TimedOut)):
        print(f"⚠️ Telegram Network Warning: {err}", flush=True)
    else:
        print(f"❌ Telegram Error: {err}", flush=True)


def run():
    init()
    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .get_updates_connect_timeout(30)
        .get_updates_read_timeout(60)
        .get_updates_write_timeout(60)
        .get_updates_pool_timeout(30)
        .build()
    )

    app.add_error_handler(on_telegram_error)

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler(["list", "ls"], list_cmd))
    app.add_handler(CommandHandler(["delete", "del"], delete_cmd))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, add_reminder))
    # chạy worker nền
    async def start_worker(app):
        await app.bot.set_my_commands([
            ("start", "Hướng dẫn sử dụng"),
            ("help", "Hướng dẫn sử dụng"),
            ("list", "Xem danh sách reminder"),
            ("ls", "Xem nhanh reminder"),
            ("delete", "Xoá reminder theo ID"),
            ("del", "Xoá nhanh reminder theo ID"),
        ])
        asyncio.create_task(worker(app))
        asyncio.create_task(weather_information_worker(app))
        asyncio.create_task(monthly_summary_worker(app))

    app.post_init = start_worker

    print("🚀 Bot started...", flush=True)

    app.run_polling()
