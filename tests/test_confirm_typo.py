# -*- coding: utf-8 -*-
"""confirm 拼写近似告警（2026-12-08 实踩：正文写「comnfirm」整封静默漏掉）。

口径：只检测+告警，绝不自动按结算邮件处理（防把普通邮件误判成结算）；
不写表、不进游标——每轮 sync 持续提醒直到邮件被处理。
"""
from conftest import FakeTransport, att, make_service, msg
from lark_mail_sync.parser import confirm_typo_words


def _seed(t: FakeTransport, messages) -> None:
    t.pages = [[m["message_id"] for m in messages]]
    for m in messages:
        t.messages[m["message_id"]] = m


# ---------- parser：编辑距离≤1 近似词检测 ----------

def test_typo_words_detected_and_deduped():
    text = "Invoice 1201 comnfirm. Please confrim. comnfirm again"
    assert confirm_typo_words(text) == ["comnfirm", "confrim"]


def test_real_hits_not_flagged():
    # 含关键词本体的词=真命中（is_confirm 已触发），不算拼写问题
    assert confirm_typo_words("Confirmed. CONFIRMATION. confirm") == []


def test_far_words_not_flagged():
    # 距离 >1 的常见词不误报
    assert confirm_typo_words("consumer confit content confirm123") == []


def test_transposition_and_real_word_flagged():
    # confrim=相邻换位；conform=真英文词但只差一个字母——都提示，人工判
    assert confirm_typo_words("please confrim / conform") == \
        ["confrim", "conform"]


def test_case_insensitive():
    assert confirm_typo_words("Comnfirm COMNFRIM") == ["comnfirm"]


def test_non_ascii_keyword_noop():
    assert confirm_typo_words("确认 郷认", "确认") == []
    assert confirm_typo_words("comnfirm", "") == []


# ---------- sync：告警但不处理 ----------

def test_typo_settlement_email_warns_not_records(tmp_path):
    """正文写 comnfirm 的结算式邮件：告警可见，但不录行、不进游标。"""
    t = FakeTransport()
    _seed(t, [msg("c1", "Fw: Invoice 1201 from ABC Inc",
                  body="HI Invoice 1201 comnfirm. 附件为拆分明细。")])
    svc, t, state = make_service(tmp_path, t)
    logs = []
    svc.log = logs.append
    stats = svc.run(incremental=False)
    assert t.records == {}                      # 绝不代处理
    assert "c1" not in state.processed          # 不进游标：每轮持续提醒
    assert len(stats.typo_warnings) == 1
    assert any("拼写" in x for x in logs)


def test_typo_with_attachment_gate(tmp_path):
    """主题不含 invoice 也能靠附件特征告警。"""
    t = FakeTransport()
    _seed(t, [msg("c1", "拆分明细", body="已 comnfirm 请查收",
                  attachments=[att("x1", "detail.xlsx")])])
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert len(stats.typo_warnings) == 1


def test_typo_ordinary_email_silent(tmp_path):
    """普通邮件含近似词但无结算特征（无 invoice/无 TK/无附件）：不打扰。"""
    t = FakeTransport()
    _seed(t, [msg("n1", "Weekly update",
                  body="our process should conform to the standard")])
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.typo_warnings == []


def test_real_confirm_no_typo_warning(tmp_path):
    """正常 confirm 邮件照常录入，拼写告警不触发。"""
    t = FakeTransport()
    _seed(t, [msg("c1", "Confirm X",
                  body="Confirmed. TESTU0000001 TK-26000001 Total 100.00")])
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.typo_warnings == []
    assert len(t.records) == 1


def test_processed_typo_email_not_warned_again(tmp_path):
    """已处理过的邮件（含曾特跑录入的）不再提醒。"""
    t = FakeTransport()
    _seed(t, [msg("c1", "Fw: Invoice 1201 from ABC Inc", body="comnfirm please")])
    svc, t, state = make_service(tmp_path, t)
    state.mark_processed("c1")
    stats = svc.run(incremental=False)
    assert stats.typo_warnings == []


def test_typo_warning_in_dry_run_too(tmp_path):
    t = FakeTransport()
    _seed(t, [msg("c1", "Fw: Invoice 1201 from ABC Inc", body="comnfirm please")])
    svc, t, _ = make_service(tmp_path, t, dry_run=True)
    stats = svc.run(incremental=False)
    assert len(stats.typo_warnings) == 1
    assert t.records == {}
