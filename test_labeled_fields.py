"""
Test email/thông báo có DÒNG NHÃN ("Thời gian: 14h thứ 5 ngày 3/12", "Hạn: 10/12", "Phòng họp: P301").
Chạy: python test_labeled_fields.py
"""
import io
import sys
from datetime import datetime

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

from dictionary_parser import parse_labeled_fields

NOW = datetime(2026, 12, 1, 10, 0)  # thứ 3

# Email mẫu (đã ẩn danh), cùng cấu trúc email thực tế: đoạn văn dài + 2 dòng nhãn cuối
EMAIL = (
    "Phòng A có tờ trình về phương án triển khai hệ thống mới kèm đề xuất, hiện có một số nội dung có thể trùng lặp "
    "cần phân định lại rõ trách nhiệm trước khi triển khai tiếp. (Em gửi kèm tờ trình và luồng phê duyệt hôm nay). "
    "Do vậy để sớm tập hợp ý kiến giải trình, kính đề nghị các anh cử Lãnh đạo và cán bộ làm trực tiếp mảng này "
    "tham gia họp. Dự kiến họp xong sẽ có biên bản làm rõ các ý kiến.\n\n"
    "Thời gian dự kiến: 14h thứ 5 ngày 3/12\n"
    "Phòng họp: em sẽ thông báo sau tại mail loop này."
)

# (tên, tin, kỳ vọng) — kỳ vọng None: không nhận (để Dictionary thường / LLM)
# hoặc (dd/mm HH:MM, nhãn, intent_hint, có nhắc 15/5 phút, địa điểm đầu tiên hoặc None, có cảnh báo)
CASES = [
    ("email dài", EMAIL, ("03/12 14:00", "thời gian dự kiến", "hop", True, "em sẽ thông báo sau tại mail loop này", False)),
    ("thứ/ngày lệch", "Kính mời các anh chị dự họp.\nThời gian: 14h thứ 4 ngày 3/12\nĐịa điểm: P301",
     ("03/12 14:00", "thời gian", "hop", True, "P301", True)),
    ("khoảng giờ + gạch đầu dòng",
     "- Thời gian: 8h30 - 11h30 ngày 05/12/2026\n- Địa điểm: Hội trường tầng 3\n- Thành phần: Lãnh đạo các phòng",
     ("05/12 08:30", "thời gian", "hop", True, "Hội trường tầng 3", False)),
    ("nhãn cùng dòng", "Thông báo tập huấn an toàn. Thời gian: 14h00 ngày 04/12/2026. Địa điểm: P201",
     ("04/12 14:00", "thời gian", "hop", True, "P201", False)),
    ("in đậm + chú thích", "Lịch làm việc với đối tác\n**Thời gian (dự kiến):** 15h30, 04/12/2026",
     ("04/12 15:30", "thời gian", "hop", True, None, False)),
    ("nhãn có chữ bổ nghĩa", "Thời gian tổ chức hội nghị: 8h ngày 9/12\nĐịa điểm: Hội trường",
     ("09/12 08:00", "thời gian tổ chức", "hop", True, "Hội trường", False)),
    ("hạn không giờ", "Đề nghị các đơn vị gửi báo cáo tổng kết năm.\nHạn: 10/12\nĐầu mối: chị Lan",
     ("10/12 09:00", "hạn", "deadline", False, None, False)),
    ("deadline có giờ", "Nộp hồ sơ dự thầu\nDeadline: 17h ngày 7/12",
     ("07/12 17:00", "deadline", "deadline", True, None, False)),
    # Không nhận → để LLM
    ("2 mốc khác nhau", "Thời gian họp: 9h ngày 4/12\nHạn gửi tài liệu: 17h ngày 3/12", None),
    ("chưa có giờ", "Thời gian: sẽ thông báo sau\nĐịa điểm: P301", None),
    ("chat 1 dòng", "Giờ giấc lộn xộn: mai 9h đi làm", None),
    ("không có nhãn", "thời gian này bận quá", None),
]


def test_labeled_fields():
    failures = []
    for name, text, want in CASES:
        r = parse_labeled_fields(text, now=NOW)
        got = None
        if r:
            got = (r.items[0][1].strftime("%d/%m %H:%M"), r.label, r.intent_hint, bool(r.alert_minutes),
                   r.places[0] if r.places else None, bool(r.warnings))
        if got != want:
            failures.append(name)
            print(f"❌ {name}: kỳ vọng {want}, ra {got}")
        else:
            print(f"✅ {name}: {got}")
    # Nhắc trước khi có giờ cụ thể là 15 và 5 phút
    assert parse_labeled_fields(EMAIL, now=NOW).alert_minutes == [15, 5]
    assert not failures, f"{len(failures)} case sai"


if __name__ == "__main__":
    test_labeled_fields()
    print("\n🎉 Dòng nhãn email/thông báo đều đúng")
