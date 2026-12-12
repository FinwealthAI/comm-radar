"""Bộ phân loại chạy thử (classifier.py): model giả, dữ liệu giả. Không cần gói gliclass."""

from __future__ import annotations

import asyncio
import dataclasses

from comm_radar import classifier, repo

from tests.test_approval import _candidate


class FakeBackend:
    """Trả điểm cố định theo từ khoá trong câu, như một model thật."""

    name = "fake-model"

    def __init__(self, fail_on: str = "") -> None:
        self.calls: list[str] = []
        self.fail_on = fail_on

    def score(self, text: str, labels: list[str]) -> dict[str, float]:
        self.calls.append(text)
        if self.fail_on and self.fail_on in text:
            raise RuntimeError("model hỏng")
        order = "mua" in text
        out = {lbl: 0.05 for lbl in labels}
        out[classifier.TASK_LABEL] = 0.92 if order else 0.2
        out[classifier.URGENT_LABEL] = 0.8 if "gấp" in text else 0.1
        out[classifier.KINDS["order" if order else "care"]] = 0.88
        return out


def test_classify_maps_labels():
    r = classifier.classify(FakeBackend(), {"exact_quote": "em mua giúp anh 1.000 MÃ-A gấp nhé", "title": "x"})
    assert r["is_task"] == 0.92 and r["urgent"] == 0.8 and r["top_kind"] == "order" and r["top_score"] == 0.88
    assert set(r["kinds"]) == set(classifier.KINDS)
    assert classifier.classify(FakeBackend(), {"exact_quote": "", "title": ""}) is None
    # không có câu trích thì chấm tiêu đề
    assert classifier.text_of({"exact_quote": "", "title": "Chúc mừng sinh nhật"}) == "Chúc mừng sinh nhật"


def test_scan_scores_once_and_never_changes_tasks(watched):
    a = _candidate(watched, exact_quote="em mua giúp anh MÃ-A nhé")
    b = _candidate(watched, exact_quote="chúc em cuối tuần vui")
    before = {t: dict(repo.get_task(watched, t)) for t in (a, b)}
    backend = FakeBackend()
    assert asyncio.run(classifier.scan_once(watched, backend)) == 2
    assert asyncio.run(classifier.scan_once(watched, backend)) == 0      # không chấm lại
    assert len(backend.calls) == 2
    rows = {r["task_id"]: r for r in watched.all("SELECT * FROM classifier_scores")}
    assert rows[a]["top_kind"] == "order" and rows[b]["top_kind"] == "care" and rows[a]["model"] == "fake-model"
    for t in (a, b):                                                    # chỉ ghi điểm, việc giữ nguyên
        assert dict(repo.get_task(watched, t)) == before[t]


def test_model_error_is_recorded_not_retried(watched):
    bad = _candidate(watched, exact_quote="câu làm model lỗi")
    asyncio.run(classifier.scan_once(watched, FakeBackend(fail_on="lỗi")))
    row = watched.one("SELECT * FROM classifier_scores WHERE task_id = ?", (bad,))
    assert row["error"] == "RuntimeError" and row["is_task"] is None
    assert classifier.pending(watched) == []


def test_report_compares_with_manual_review(watched):
    good = [_candidate(watched, exact_quote=f"em mua giúp anh MÃ-{i}", confidence=0.6) for i in range(3)]
    bad = _candidate(watched, exact_quote="em mua thử cho vui thôi", confidence=0.95)
    _candidate(watched, exact_quote="chúc mừng em")                     # chưa duyệt
    for t in good:
        repo.update_task(watched, t, {"status": "open", "feedback": "accepted"})
    repo.update_task(watched, bad, {"status": "dismissed", "feedback": "wrong"})
    asyncio.run(classifier.scan_once(watched, FakeBackend()))
    r = classifier.report(watched, 30)
    assert r["scored"] == 5 and r["reviewed"] == 4
    at90 = next(c for c in r["classifier"] if c["threshold"] == 0.9)
    assert at90["n"] == 4 and at90["good"] == 3 and at90["precision"] == 0.75
    llm90 = next(c for c in r["llm"] if c["threshold"] == 0.9)
    assert llm90["n"] == 1 and llm90["precision"] == 0.0                 # LLM tự tin nhất lại là việc sai
    assert r["chats"][0]["n"] == 4 and r["kinds"]["order"] == 4


def test_disabled_without_model(settings):
    assert classifier.backend_from(settings) is None
    b = classifier.backend_from(dataclasses.replace(settings, classifier_model="mo-hinh/gia"))
    assert isinstance(b, classifier.GliClassBackend) and b.name == "mo-hinh/gia" and b._pipe is None   # nạp lười


def test_web_page(watched, svc):
    from starlette.testclient import TestClient

    from tests.test_approval import _app
    from tests.test_web import AUTH, BASE
    _candidate(watched, exact_quote="em mua giúp anh MÃ-A")
    asyncio.run(classifier.scan_once(watched, FakeBackend()))
    with TestClient(_app(watched, svc, classifier_model="mo-hinh/gia"), base_url=BASE) as client:
        page = client.get("/classifier", auth=AUTH)
        assert page.status_code == 200 and "mo-hinh/gia" in page.text and "Đặt lệnh" in page.text
        assert "/classifier" in client.get("/more", auth=AUTH).text


def test_missing_package_raises_import_error(watched):
    """Chưa cài gliclass: scan_once ném ImportError để engine tắt bộ phân loại, không ghi điểm lỗi cho từng việc."""
    import importlib.util

    import pytest
    if importlib.util.find_spec("gliclass") is not None:
        pytest.skip("máy này đã cài gliclass")
    _candidate(watched, exact_quote="em mua giúp anh MÃ-A")
    with pytest.raises(ImportError):
        asyncio.run(classifier.scan_once(watched, classifier.GliClassBackend("mo-hinh/gia")))
    assert watched.scalar("SELECT COUNT(*) FROM classifier_scores") == 0
