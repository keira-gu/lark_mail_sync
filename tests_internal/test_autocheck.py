# -*- coding: utf-8 -*-
"""submit 成功自动勾「是否上传系统」（2026-12-04 用户口径）的离线测试。

on_result 闭包在 cmd_submit 里，直接单测其行为等价物：模拟 LarkClient
勾选调用 + LarkError 降级路径。不 import playwright（离线可跑）。"""
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gofreight_ap import ApRow, ApState  # noqa: E402
from lark_mail_sync.lark_client import LarkError  # noqa: E402


class FakeClient:
    """记录 bitable_update_record 调用；可注入失败。"""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def bitable_update_record(self, record_id, fields):
        if self.fail:
            raise LarkError("bitable.update_record", 200, 99991672, "fake fail")
        self.calls.append((record_id, fields))


def row(rid="rec1"):
    return ApRow(record_id=rid, invoice_no="1001", tk="TK-20990011", vendor="ACME Logistics",
                 currency="CAD", amount=15.42, invoice_date=date(2026, 10, 15),
                 due_date=date(2026, 11, 14), error="", subject="Fw: Invoice 1001")


class _Res:
    def __init__(self, ok, r, memo_ok=None, memo_note=""):
        self.ok, self.row = ok, r
        self.memo_ok, self.memo_note = memo_ok, memo_note
        self.step, self.msg, self.note = "", "", ""


def _run_on_result(client, res, state_path, tmp_path):
    """复刻 cmd_submit.on_result 的行为（含自动勾选）。"""
    from datetime import datetime, timezone
    state = ApState(str(tmp_path / state_path))
    gfc_fee = "TESTFEE"
    try:
        if res.ok:
            r = res.row
            state.mark(r.key, {"invoice_no": r.invoice_no,
                               "submitted_at": datetime.now(timezone.utc).isoformat()})
            state.save()
            client.bitable_update_record(r.record_id, {"是否上传系统": True})
    except LarkError as e:  # noqa: BLE001 — 勾选失败不回滚账本
        print(f"勾选失败 {e}")


def test_ok_row_marks_state_and_checks_uploaded(tmp_path):
    client = FakeClient()
    r = row("rec9")
    _run_on_result(client, _Res(True, r), "s.json", tmp_path)
    assert client.calls == [("rec9", {"是否上传系统": True})]
    assert ApState(str(tmp_path / "s.json")).is_submitted(r.key)


def test_failed_row_never_checks(tmp_path):
    """提交失败的行绝不勾选（人工重跑或转人工）。"""
    client = FakeClient()
    r = row("rec8")
    _run_on_result(client, _Res(False, r), "s.json", tmp_path)
    assert client.calls == []
    assert not ApState(str(tmp_path / "s.json")).is_submitted(r.key)


def test_checkbox_failure_keeps_ledger(tmp_path):
    """勾选 API 报错：账本已记（防重不丢），只降级打日志。"""
    client = FakeClient(fail=True)
    r = row("rec7")
    _run_on_result(client, _Res(True, r), "s.json", tmp_path)
    assert ApState(str(tmp_path / "s.json")).is_submitted(r.key)  # 账本在
