from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from comm_radar.evaluate import EvalError, deadline_ok, fold, keywords_match, load_cases, render_report, run_eval
from tests.test_pipeline import fake_llm

CASES_DIR = Path(__file__).resolve().parents[2] / "eval" / "cases"


def _item(**kw):
    base = {"action": "new_task", "title": "", "requester": "", "assignee_is_me": "yes", "deadline": None,
            "urgency": "medium", "confidence": 0.9, "exact_quote": "", "quote_ref": 1, "source_refs": [1],
            "domain_tag": "work", "matched_task_id": None}
    base.update(kw)
    return base


def _write(tmp_path: Path, body: str) -> Path:
    f = tmp_path / "cases.yaml"
    f.write_text(body, encoding="utf-8")
    return f


CASES = """
defaults: {date: "2026-12-03", me: {aliases: ["Tài"]}}
cases:
  - id: co-viec
    chat: {platform: zalo, id: u1, name: Anh Hùng, type: dm, domain: work}
    messages:
      - {from: Anh Hùng, at: "09:10", text: "Tài ơi gửi anh bảng lãi lỗ danh mục trước 3h chiều nay nhé"}
    expect:
      new: [{keywords: ["lai lo|danh muc"], deadline: "2026-12-03 15:00", kind: requested}]
  - id: khong-viec
    chat: {platform: zalo, id: g1, name: Hội bạn, type: group}
    messages:
      - {from: Tuấn, at: "17:30", text: "Tối nay làm vài ly không"}
    expect: {}
  - id: doi-han
    chat: {platform: zalo, id: u2, name: Anh Hùng, type: dm, domain: work}
    open_tasks:
      - {ref: T1, title: "Gửi bảng lãi lỗ cho anh Hùng", deadline: "2026-12-03 15:00"}
    messages:
      - {from: Anh Hùng, at: "11:30", text: "Bảng lãi lỗ em gửi trước 11h sáng mai cũng được"}
    expect:
      updated: [{task: T1, deadline: "2026-12-04 11:00"}]
"""


def test_real_case_files_load():
    cases = load_cases([CASES_DIR])
    assert len(cases) >= 30 and len({c.id for c in cases}) == len(cases)
    assert sum(c.negative for c in cases) >= 10                     # đủ ca không có việc để đo báo nhầm


def test_helpers():
    assert fold("Đặt lịch Tái Khám") == "dat lich tai kham"
    assert keywords_match(["lãi lỗ|danh mục", "tháng 11"], "Gửi bảng danh muc thang 11")
    assert not keywords_match(["HPG"], "Mua VNM")
    from tests.conftest import make_settings
    s = make_settings(Path("/tmp"))
    assert deadline_ok("2026-12-03 15:00", "2026-12-03T08:00:00+00:00", s)
    assert deadline_ok("2026-12-03", "2026-12-03T08:00:00+00:00", s)
    assert deadline_ok(["2026-12-31", "2026-12-30"], "2026-12-30T10:00:00+00:00", s)
    assert not deadline_ok("2026-12-04", "2026-12-03T08:00:00+00:00", s)
    assert deadline_ok(None, None, s) and not deadline_ok(None, "2026-12-03T08:00:00+00:00", s)


def test_run_eval_scores_pipeline_output(tmp_path, settings):
    cases = load_cases([_write(tmp_path, CASES)])
    responses = [
        # co-viec: đúng việc, sai hạn (16:00 thay vì 15:00)
        {"items": [_item(title="Gửi bảng lãi lỗ danh mục cho anh Hùng", deadline="2026-12-03 16:00",
                         exact_quote="gửi anh bảng lãi lỗ danh mục trước 3h chiều nay")]},
        # khong-viec: LLM bịa việc → báo nhầm
        {"items": [_item(title="Đi nhậu với Tuấn", exact_quote="Tối nay làm vài ly không", domain_tag="personal")]},
        # doi-han: cập nhật đúng việc T1 (id 1 trong DB tạm của ca) với hạn mới
        {"items": [_item(action="update_task", matched_task_id=1, deadline="2026-12-04 11:00",
                         exact_quote="Bảng lãi lỗ em gửi trước 11h sáng mai cũng được")]},
    ]
    summary = asyncio.run(run_eval(cases, settings, fake_llm(settings, responses)))
    by_id = {r.case.id: r for r in summary.results}
    co = by_id["co-viec"]
    assert co.tallies["new"].tp == 1 and co.field_checks["deadline_bad"] == 1 and co.field_checks["kind_ok"] == 1
    assert not co.passed and "hạn sai" in co.problems[0]
    assert by_id["khong-viec"].tallies["new"].fp == 1 and summary.negatives == (1, 1)
    dh = by_id["doi-han"]
    assert dh.passed and dh.tallies["updated"].tp == 1 and dh.field_checks["deadline_ok"] == 1
    total = summary.tally()
    assert (total.tp, total.fp, total.fn) == (2, 1, 0)
    report = render_report(summary, settings, started=datetime(2026, 12, 3, 9, 0, tzinfo=settings.tz))
    assert "Precision (mọi loại) | 67%" in report and "| `khong-viec` | ✗ |" in report
    assert "Hạn đúng | 50% (1/2)" in report and "Đầu ra LLM của các ca chưa đạt" in report


def test_missing_and_llm_error(tmp_path, settings):
    cases = load_cases([_write(tmp_path, CASES)])[:1]
    summary = asyncio.run(run_eval(cases, settings, fake_llm(settings, [{"items": []}])))
    r = summary.results[0]
    assert r.tallies["new"].fn == 1 and "thiếu việc mới" in r.problems[0]
    summary = asyncio.run(run_eval(cases, settings, fake_llm(settings, [{"__status": 500}] * 5)))
    assert summary.results[0].error


@pytest.mark.parametrize("body, msg", [
    ("cases: [{id: a, date: '2026-12-03', chat: {platform: zalo}, messages: []}]", "ít nhất 1 tin"),
    ("cases: [{id: a, date: '3/12', chat: {platform: zalo}, messages: [{text: x}]}]", "YYYY-MM-DD"),
    ("cases: [{id: a, date: '2026-12-03', chat: {platform: zalo}, messages: [{text: x}], expect: {done: [T9]}}]",
     "không có trong open_tasks"),
    ("cases: [{id: a, date: '2026-12-03', chat: {platform: zalo}, messages: [{text: x}], expect: {news: []}}]", "khoá lạ"),
    ("cases: [{id: a, date: '2026-12-03', chat: {platform: zalo}, messages: [{text: x}]},"
     " {id: a, date: '2026-12-03', chat: {platform: zalo}, messages: [{text: x}]}]", "trùng"),
])
def test_bad_cases_rejected(tmp_path, body, msg):
    with pytest.raises(EvalError, match=msg):
        load_cases([_write(tmp_path, body)])


OPEN = """
defaults: {date: "2026-12-03"}
cases:
  - id: mo
    chat: {platform: zalo, id: g1, name: Nhóm, type: group, domain: work}
    open_tasks:
      - {ref: T1, title: "Đặt mua 2.000 HPG giá 26.5 cho chị Mai", deadline: "2026-12-03 15:00"}
    messages:
      - {from: Chị Mai, at: "10:20", text: "Tài ơi lệnh HPG chị đổi thành 3.000 cổ giá 26.2 nhé"}
    expect:
      updated: [{task: T1, deadline: 2026-12-04 11:00, keywords: ["3.000", "26.2"]}]
"""


def test_update_scored_on_notices(tmp_path, settings):
    cases = load_cases([_write(tmp_path, OPEN)])
    assert cases[0].expect["updated"][0]["deadline"] == "2026-12-04 11:00"        # YAML không bọc ngoặc vẫn chuẩn hoá
    # bỏ sót: chỉ tính FN, không cộng "hạn sai" oan
    miss = asyncio.run(run_eval(cases, settings, fake_llm(settings, [{"items": []}]))).results[0]
    assert miss.tallies["updated"].fn == 1 and not miss.field_checks
    upd = _item(action="update_task", matched_task_id=1, title="Đặt mua 3.000 HPG giá 26.2 cho chị Mai",
                deadline="2026-12-04 11:00", exact_quote="lệnh HPG chị đổi thành 3.000 cổ giá 26.2")
    hit = asyncio.run(run_eval(cases, settings, fake_llm(settings, [{"items": [upd]}]))).results[0]
    assert hit.passed and hit.field_checks["detail_ok"] == 1 and hit.field_checks["deadline_ok"] == 1
    # "xong" chấm theo thông báo phát ra trong lượt chạy
    done = _item(action="likely_completed", matched_task_id=1, exact_quote="lệnh HPG chị đổi thành 3.000 cổ giá 26.2")
    r = asyncio.run(run_eval(cases, settings, fake_llm(settings, [{"items": [done]}]))).results[0]
    assert r.tallies["done"].fp == 1 and r.tallies["updated"].fn == 1


@pytest.mark.parametrize("expect, msg", [
    ("{new: [{keywords: HPG}]}", "danh sách chuỗi"),
    ("{new: [{keywords: [HPG], urgency_min: urgent}]}", "urgency_min"),
    ("{new: [{keywords: [HPG], deadline: '2026-12-03 9:00'}]}", "giờ 2 chữ số"),
])
def test_bad_expectations_rejected(tmp_path, expect, msg):
    body = f"cases: [{{id: a, date: '2026-12-03', chat: {{platform: zalo}}, messages: [{{text: x}}], expect: {expect}}}]"
    with pytest.raises(EvalError, match=msg):
        load_cases([_write(tmp_path, body)])


def test_load_errors_are_eval_errors(tmp_path):
    with pytest.raises(EvalError, match="không đọc được"):
        load_cases([tmp_path / "khong-co.yaml"])
    with pytest.raises(EvalError, match="mapping"):
        load_cases([_write(tmp_path, "- 1\n- 2\n")])
