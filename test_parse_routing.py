"""
Test end-to-end luồng add_reminder(): Rule -> Dictionary -> LLM -> Default.
Dùng DB giả và LLM giả, kiểm tra nhãn nguồn trong tin xác nhận và số lần gọi LLM.
Chạy: python test_parse_routing.py
"""
import asyncio
import io
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import telegrambot
import dictionary_parser
from datetime import date, datetime, timedelta


class _FrozenDatetime(datetime):
    """Cố định 'bây giờ' = 08:00 hôm nay để kết quả không phụ thuộc giờ chạy test
    (vd nhắc trước 15 phút của cuộc họp 14h sẽ bị bỏ nếu chạy test lúc 13h40)."""
    NOW = datetime.combine(date.today(), datetime.min.time()).replace(hour=8)

    @classmethod
    def now(cls, tz=None):
        return cls.NOW if tz is None else cls.NOW.replace(tzinfo=tz)


telegrambot.datetime = _FrozenDatetime
dictionary_parser.datetime = _FrozenDatetime


def _d(days):
    """Ngày DD/MM/YYYY cách hôm nay `days` ngày (dữ liệu LLM giả luôn ở tương lai)."""
    return (date.today() + timedelta(days=days)).strftime("%d/%m/%Y")


class FakeCursor:
    def __init__(self, store):
        self.store = store

    def execute(self, sql, params=None):
        if sql.lstrip().upper().startswith("INSERT"):
            self.store.append(params)

    def fetchone(self):
        return None

    def fetchall(self):
        return []


class FakeDb:
    def __init__(self):
        self.inserted = []

    def ping(self, **kwargs):
        pass

    def cursor(self, **kwargs):
        return FakeCursor(self.inserted)

    def commit(self):
        pass

    def rollback(self):
        pass


class FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    async def __call__(self, text, now):
        self.calls += 1
        return self.response


def _make_update(text):
    replies = []

    async def reply_text(msg, parse_mode=None):
        replies.append(msg)

    message = SimpleNamespace(
        text=text, forward_origin=None, api_kwargs={}, forward_from=None,
        forward_from_chat=None, forward_sender_name=None, forward_date=None,
        reply_text=reply_text,
    )
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=1))
    return update, replies


def run(text, llm_response=None):
    db = FakeDb()
    llm = FakeLLM(llm_response)
    telegrambot.db = db
    telegrambot.WEATHER_INFORMATION_TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
    original_llm = telegrambot.parse_with_gemini
    telegrambot.parse_with_gemini = llm
    try:
        update, replies = _make_update(text)
        asyncio.run(telegrambot.add_reminder(update, None))
    finally:
        telegrambot.parse_with_gemini = original_llm
    return "\n".join(replies), llm.calls, db.inserted


def label(source):
    return telegrambot.format_parse_source(source)


ROUTING_CASES = [
    # (text, llm_response, nguồn kỳ vọng, số lần gọi LLM, số lịch được insert)

    # ----- toàn bộ ví dụ trong tin help: phải vẫn đi qua Rule -----
    # Rule không đọc được "3h chiều" (parse_time trả None, kể cả trước khi có Dictionary) → Dictionary bắt
    ("Họp với team lúc 3h chiều hàng ngày", None, "Dictionary", 0, 1),
    ("14.00 Họp giao ban", None, "Rule", 0, 3),
    ("Thứ 4, 14.00 Họp giao ban", None, "Rule", 0, 3),
    ("T4 14.00 Họp giao ban", None, "Rule", 0, 3),
    ("T4-14.00 Họp giao ban", None, "Rule", 0, 1),
    ("10h T3 Họp với đối tác", None, "Rule", 0, 3),
    ("T4, 14.00 A.XYZ họp rà soát Kế hoạch", None, "Rule", 0, 3),
    ("Làm dự toán vào 8h ngày 02/05/2027 hàng tháng", None, "Rule", 0, 1),
    ("Khám định kỳ lúc 9h ngày 15/07/2027 mỗi 6 tháng", None, "Rule", 0, 1),
    ("Uống thuốc lúc 8h hôm nay mỗi 3 ngày", None, "Rule", 0, 1),
    ("Gia hạn domain lúc 9h ngày 05/06/2027 mỗi 2 năm", None, "Rule", 0, 1),
    ("Họp lúc 9h T2, T4, T6 hàng tuần", None, "Rule", 0, 3),
    ("Họp lúc 9h T2, T4, T6", None, "Rule", 0, 9),
    ("Nộp BC lúc 17h ngày 5, 20 hàng tháng", None, "Rule", 0, 2),
    ("Nộp BC lúc 17h ngày 5, 20", None, "Rule", 0, 4),  # deadline: + nhắc trước 1 ngày mỗi lịch
    ("Kỷ niệm lúc 8h ngày 20/6, 25/7 hàng năm", None, "Rule", 0, 2),
    ("Kỷ niệm lúc 8h ngày 20/6, 25/7", None, "Rule", 0, 4),  # sự kiện: + nhắc trước 1 ngày
    ("Giỗ ông nội lúc 8h ngày 15/3 âm lịch hàng năm", None, "Rule", 0, 1),
    ("Cúng rằm tháng 7 lúc 9h âm lịch hàng năm", None, "Rule", 0, 1),
    ("Mùng 1 tháng giêng 8h Chúc tết âm lịch", None, "Rule", 0, 2),
    ("Giỗ cụ lúc 8h ngày 10/2 âm lịch mỗi 1 năm", None, "Rule", 0, 1),
    ("14.00 Họp giao ban\nChuẩn bị số liệu ngày 20/11", None, "Rule", 0, 3),

    # ----- TIN RULE 100% khi cắt được ở từ khoá lúc/vào (chủ dự án chốt, không đổi khi chưa hỏi) -----
    # Bên trái còn chữ giống thời gian vẫn là nội dung; chỉ bên phải quyết định giờ
    ("Làm báo cáo thành tích 9 tháng đầu năm vào 17h", None, "Rule", 0, 1),
    ("Họp với Trọng 2h vào 13h30", None, "Rule", 0, 3),
    ("Họp thứ 4 lúc 9h", None, "Rule", 0, 3),  # đã chấp nhận: không lấy 'thứ 4' làm ngày

    # ----- Rule từng bắt nhầm → giờ bị chặn, chuyển xuống Dictionary -----
    # Ngày tương đối: ngày cố định sẽ trôi về quá khứ và mất nhắc trước 15/5 phút
    ("họp tổng kết {} tháng {} năm {} lúc 14h".format(*(int(x) for x in _d(10).split("/"))),
     None, "Dictionary", 0, 3),
    ("15 phút nữa gọi lại khách", None, "Dictionary", 0, 1),
    ("2 giờ chiều mai đi khám", None, "Dictionary", 0, 1),
    ("10 người đi ăn tối mai", None, "Dictionary", 0, 3),  # mời ăn buổi tối → 18:00 + nhắc 45/30 phút
    ("họp mỗi thứ 2 lúc 8h", None, "Dictionary", 0, 1),
    ("Backup dữ liệu 3 ngày 1 lần lúc 23h", None, "Dictionary", 0, 1),
    ("Tập gym t2 t4 t6 lúc 18h", None, "Dictionary", 0, 3),
    ("trực ca 20/11, 25/11 và 30/11 lúc 7h", None, "Dictionary", 0, 3),
    ("Họp với chị Mai lúc 9h", None, "Rule", 0, 3),
    # Câu chat tự nhiên: Dictionary phải giữ nguyên văn
    ("việc này chuyển sang chiều mai 4h 30 cả nhóm lên phòng nhé", None, "Dictionary", 0, 3),  # "lên phòng" → họp
    ("Mai e email cho đối tác nhé", None, "Dictionary", 0, 1),
    ("chiều nay khoảng 4h 30 cả nhóm hội ý tiếp, cố gắng rút ngắn thời gian còn 2h",
     None, "Dictionary", 0, 3),
    ("Ngày mai Văn An email cho Phòng Nhân sự về việc nghỉ phép", None, "Dictionary", 0, 1),

    ("Họp giao ban lúc 9h mai", None, "Rule", 0, 3),
    ("Tập gym lúc 18h T2,T4,T6", None, "Rule", 0, 3),
    ("Giỗ ông nội lúc 8h ngày 15/3 âm lịch", None, "Rule", 0, 2),  # 1 lần → + nhắc trước 1 ngày
    ("mai 9h họp", None, "Dictionary", 0, 3),
    ("Họp chiều mai 3h", None, "Dictionary", 0, 3),
    ("gọi điện cho mẹ 30p nữa", None, "Dictionary", 0, 1),
    # Intent: mời ăn nhắc trước 45/30 phút; deadline còn > 1 ngày nhắc trước 1 ngày; sức khoẻ chỉ đúng giờ
    ("tối mai 7h mời đối tác ăn tối", None, "Dictionary", 0, 3),
    # Email có dòng nhãn: giờ lấy từ "Thời gian dự kiến:", giữ nguyên văn, nhắc trước 15/5 phút, không gọi LLM
    ("Kính đề nghị các anh cử cán bộ phụ trách tham gia họp để phân định trách nhiệm triển khai dự án."
     " Dự kiến họp xong sẽ có biên bản làm rõ các ý kiến.\n\nThời gian dự kiến: 14h ngày " + _d(3)[:5]
     + "\nPhòng họp: em sẽ thông báo sau tại mail loop này.", None, "Dictionary", 0, 3),
    ("Đề nghị các đơn vị gửi báo cáo tổng kết năm.\nHạn: " + _d(5)[:5] + "\nĐầu mối: chị Lan", None, "Dictionary", 0, 2),
    ("trưa mai ctay ông ở quán làm chén nha", None, "Dictionary", 0, 3),  # chỉ ghi buổi trưa → vẫn nhắc 45/30 phút
    ("tối mai mời đối tác ăn tối", None, "Dictionary", 0, 3),             # tối → 18:00 + nhắc 45/30 phút
    ("thứ 6 tuần sau nộp báo cáo", None, "Dictionary", 0, 2),
    ("chiều nay nộp báo cáo", None, "Dictionary", 0, 1),  # còn < 24h → chỉ đúng giờ
    ("8h tối mai uống thuốc", None, "Dictionary", 0, 1),
    ("ngày 20 tháng sau đóng tiền nhà", None, "Dictionary", 0, 2),
    # ----- cuộc họp: nhắc trước 15p, 5p và đúng giờ -----
    ("meeting với khách 10h sáng mai", None, "Dictionary", 0, 3),
    ("hội ý dự án 2 tiếng nữa", None, "Dictionary", 0, 3),
    ("họp 10 phút nữa", None, "Dictionary", 0, 2),        # mốc trước 15p đã qua → bỏ
    ("họp mai", None, "Dictionary", 0, 1),                # không ghi giờ → không nhắc trước
    ("Họp lúc chiều mai", None, "Rule", 0, 1),            # Rule tự đặt giờ, không có giờ cụ thể
    ("họp mỗi thứ 2 lúc 8h30", None, "Dictionary", 0, 1), # lặp lại → không nhắc trước
    ("Gọi cho khách lúc 9h mai", None, "Rule", 0, 1),     # không phải họp
    ("Sinh nhật vợ 20/12", None, "Dictionary", 0, 2),
    ("Trung thu mua bánh", None, "Dictionary", 0, 2),
    ("học tiếng anh thứ ba và thứ năm 20h", None, "Dictionary", 0, 2),
    ("đi chơi cuối tuần này", None, "Dictionary", 0, 1),
    (
        "Thông báo: tuần này có buổi giao ban tại phòng họp lớn, mọi người chuẩn bị nhé",
        {"is_reminder": True, "reminders": [{
            "clean_message": "Giao ban", "standard_syntax": "Giao ban lúc 09:00 ngày 20/11/2026",
            "has_explicit_time": False, "is_meeting": False, "suggested_slot": "morning_9h",
            "repeat_type": "none", "is_lunar": False}], "reply_text": None},
        "LLM", 1, 1,
    ),
    (
        "Sinh nhật: Nguyễn A mùng 3 tháng 2, Trần B ngày 15 tháng 7",
        {"is_reminder": True, "reminders": [
            {"clean_message": "Sinh nhật Nguyễn A", "standard_syntax": "Sinh nhật Nguyễn A lúc 09:00 ngày 03/02/2027 hàng năm",
             "has_explicit_time": False, "is_meeting": False, "repeat_type": "yearly", "is_lunar": False},
            {"clean_message": "Sinh nhật Trần B", "standard_syntax": "Sinh nhật Trần B lúc 09:00 ngày 15/07/2027 hàng năm",
             "has_explicit_time": False, "is_meeting": False, "repeat_type": "yearly", "is_lunar": False},
        ], "reply_text": None},
        "LLM", 1, 2,
    ),
    ("viết tài liệu kiến trúc hệ thống", None, "Default", 1, 1),
    ("hôm nay trời đẹp quá", {"is_reminder": False, "reminders": [], "reply_text": "Dạ đúng rồi ạ!"}, None, 1, 0),
    (
        "Lịch họp tuần:\n- T2 9h họp giao ban\n- T4 14h họp dự án\n- T6 10h review",
        {"is_reminder": True, "reminders": [
            {"clean_message": "Họp giao ban", "standard_syntax": f"Họp giao ban lúc 09:00 ngày {_d(2)}",
             "has_explicit_time": True, "is_meeting": True, "repeat_type": "none", "is_lunar": False},
            {"clean_message": "Họp dự án", "standard_syntax": f"Họp dự án lúc 14:00 ngày {_d(3)}",
             "has_explicit_time": True, "is_meeting": True, "repeat_type": "none", "is_lunar": False},
            {"clean_message": "Review", "standard_syntax": f"Review lúc 10:00 ngày {_d(4)}",
             "has_explicit_time": True, "is_meeting": True, "repeat_type": "none", "is_lunar": False},
        ], "reply_text": None},
        "LLM", 1, 9,  # 3 cuộc họp x (lịch chính + nhắc trước 15p + 5p)
    ),
]


def test_exact_time_phrase():
    exact = ["17h", "13h30", "14.00", "14 giờ 30", "9h thứ 5", "thứ 5 tuần sau 14h", "9h ngày 24/12",
             "8h sáng mai", "chiều mai", "15 phút nữa", "9h hôm nay"]
    not_exact = ["một ngày đẹp trời", "phòng 5 gặp chị Mai", "10h ngày 5 tháng sau", "9h rồi về",
                 "9h thứ 5 ngày 3/12", "9h tuần sau", "cuối tháng"]
    wrong = [p for p in exact if not telegrambot.is_exact_time_phrase(p)]
    wrong += [p for p in not_exact if telegrambot.is_exact_time_phrase(p)]
    assert not wrong, f"is_exact_time_phrase sai: {wrong}"


def test_rule_keyword_trust():
    trusted = ["Làm báo cáo 9 tháng đầu năm vào 17h", "Họp với Trọng 2h vào 13h30", "Họp thứ 4 lúc 9h",
               "Kiểm tra hệ thống 24/7 vào 9h", "Nộp quỹ mỗi người 50k vào 9h"]
    not_trusted = ["họp mỗi thứ 2 lúc 8h", "Backup dữ liệu 3 ngày 1 lần lúc 23h", "Tập gym t2 t4 t6 lúc 18h",
                   "trực ca 20/11, 25/11 và 30/11 lúc 7h", "họp tổng kết 4 tháng 1 năm 2027 lúc 14h",
                   "đóng tiền ngày 20 tháng sau lúc 9h", "Đi hóng mát vào một ngày đẹp trời"]
    wrong = [t for t in trusted if not telegrambot.rule_keyword_time_is_exact(t)]
    wrong += [t for t in not_trusted if telegrambot.rule_keyword_time_is_exact(t)]
    assert not wrong, f"rule_keyword_time_is_exact sai: {wrong}"


def test_routing():
    failures = []
    for text, llm_response, source, llm_calls, n_insert in ROUTING_CASES:
        reply, calls, inserted = run(text, llm_response)
        problems = []
        if source and label(source) not in reply:
            problems.append(f"thiếu nhãn {source}")
        if source is None and "Nhận diện bởi" in reply:
            problems.append("không phải lịch nhưng vẫn có nhãn")
        if calls != llm_calls:
            problems.append(f"gọi LLM {calls} lần (kỳ vọng {llm_calls})")
        if len(inserted) != n_insert:
            problems.append(f"insert {len(inserted)} lịch (kỳ vọng {n_insert})")
        # Dictionary: nội dung lưu phải là nguyên văn tin gốc (không cắt phần thời gian)
        if source == "Dictionary":
            wrong = [p[1] for p in inserted if p[1] != text and not p[1].startswith("Nhắc trước")]
            if wrong:
                problems.append(f"nội dung bị cắt: {wrong[0]!r}")
        if problems:
            failures.append(text)
            print(f"❌ {text[:60]!r}: {', '.join(problems)}\n   reply: {reply!r}")
        else:
            print(f"✅ {text[:60]!r} -> {source or 'không tạo lịch'} (LLM={calls}, insert={len(inserted)})")
    assert not failures, f"{len(failures)} case sai"


if __name__ == "__main__":
    test_exact_time_phrase()
    test_rule_keyword_trust()
    test_routing()
    print("\n🎉 Luồng Rule -> Dictionary -> LLM -> Default đúng")
