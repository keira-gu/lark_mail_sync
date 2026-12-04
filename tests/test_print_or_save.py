# -*- coding: utf-8 -*-
"""QuickBooks「Print or save」兜底 + Re:/Fw: 前缀同名匹配（2026-12-03 实踩定版）。

实踩背景（QuickBooks 开票供应商两单）：
- confirm 回复主题「Re: Invoice 26101701 …」，发票转发主题「Fw: Invoice 26101701 …」
  → 主题全等匹配落空 → 表里落「同名邮件无附件」；
- QuickBooks 供应商开票邮件正文只有「Print or save」按钮没有附件，
  链接在转发的引用原文里（且 body_html 整段 URL-safe base64，须先解码）。
"""
# -*- 分隔：以下用例全部离线（FakeTransport + monkeypatch fetch_invoice_pdf） -*-
import base64

import lark_mail_sync.sync as sync_mod
from conftest import FakeTransport, att, make_service, msg
from lark_mail_sync.parser import normalize_subject, print_or_save_urls

QB_LINK = "https://links.notification.intuit.com/ss/c/u001.QBTEST/h0/h001.fake"
QB_LINK_ALT = "https://links.notification.intuit.com/ss/c/u001.QBTEST/h1/h001.fake2"
QB_HTML = (
    f'<a href="{QB_LINK}">Print or save</a>'
    f'<a href="{QB_LINK}">Print or save</a>'      # 同链重复出现
    f'<a href="{QB_LINK_ALT}">Print or save</a>'  # view/print 成对的第二条
    '<a href="https://www.acme-global.com">www.acme-global.com</a>'
)
QB_HTML_B64 = base64.urlsafe_b64encode(QB_HTML.encode("utf-8")).decode("ascii")


def _seed(t: FakeTransport, messages):
    t.pages = [[m["message_id"] for m in messages]]
    for m in messages:
        t.messages[m["message_id"]] = m


# ---------- parser：主题归一 / 链接提取 ----------

def test_normalize_subject_strips_re_fw_prefixes():
    assert normalize_subject("Re: Invoice 26101701 from Acme Global Inc.") == \
        "Invoice 26101701 from Acme Global Inc."
    assert normalize_subject("Fw: Invoice 26110502 from Acme Global Inc.") == \
        "Invoice 26110502 from Acme Global Inc."
    assert normalize_subject("Fw: Re: Invoice X") == "Invoice X"
    assert normalize_subject("FW：Invoice X") == "Invoice X"      # 全角冒号
    assert normalize_subject("Regarding: not a prefix") == "Regarding: not a prefix"
    assert normalize_subject("") == ""


def test_print_or_save_urls_base64_html_and_dedup():
    urls = print_or_save_urls({"body_html": QB_HTML_B64})
    assert urls == [QB_LINK, QB_LINK_ALT]
    assert print_or_save_urls({"body_html": QB_HTML}) == [QB_LINK, QB_LINK_ALT]
    assert print_or_save_urls({"body_html": ""}) == []
    # 锚文本不含 print or save 的全不取
    assert print_or_save_urls({"body_html": '<a href="https://x/y">view invoice</a>'}) == []


# ---------- sync：前缀归一取附件（31845 形状：PDF 挂在 Fw: 转发上） ----------

def test_prefix_normalized_attachment_fallback(tmp_path):
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/a1"] = b"PDF"
    _seed(t, [
        msg("c1", "Re: Invoice 31845 from Canadian Boys Transport Ltd",
            body="Confirmed. TESTU0000003 TK-26000003"),
        msg("i1", "Fw: Invoice 31845 from Canadian Boys Transport Ltd",
            attachments=[att("a1", "Inv_31845_from_CBTransport.pdf")]),
    ])
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.attachments_uploaded == 1
    rec = list(t.records.values())[0]
    assert rec["发票"] == [{"file_token": "ft1"}]
    assert rec["发票名称"] == "Inv_31845_from_CBTransport.pdf"
    assert "同名邮件无附件" not in (rec.get("异常报错") or "")


def test_attachment_candidates_exact_then_normalized(tmp_path):
    """精确同名有附件时不扩大到前缀族；落空才按去前缀主题再找。"""
    t = FakeTransport()
    pool = [
        msg("c1", "Re: Invoice X", body="Confirmed. TK-1"),
        msg("i1", "Fw: Invoice X", attachments=[att("a1", "Inv.pdf")]),
    ]
    svc, t, _ = make_service(tmp_path, t)
    m = pool[0]
    assert svc._attachment_candidates(m, pool) == []          # 精确：Re: ≠ Fw:
    got = svc._attachment_candidates(m, pool, normalize=True)
    assert [c["filename"] for c in got] == ["Inv.pdf"]         # 归一兜底才取到
    # 精确族已有附件 → 直接用，不再掺前缀族
    pool.append(msg("i2", "Re: Invoice X", attachments=[att("a2", "Inv2.pdf")]))
    assert [c["filename"] for c in svc._attachment_candidates(m, pool)] == ["Inv2.pdf"]


# ---------- sync：QuickBooks「Print or save」兜底（QuickBooks 链接形态） ----------

def test_print_or_save_fallback_downloads_and_attaches(tmp_path, monkeypatch):
    t = FakeTransport()
    _seed(t, [
        msg("c1", "Re: Invoice 26101701 from Acme Global Inc.",
            body="Confirmed. TESTU0000001 TK-26000001"),
        msg("i1", "Fw: Invoice 26101701 from Acme Global Inc.",
            body="INVOICE 26101701 DETAILS", html=QB_HTML_B64),
    ])
    monkeypatch.setattr(sync_mod, "fetch_invoice_pdf", lambda url: b"%PDF-QB")
    monkeypatch.setattr(sync_mod, "extract_invoice_info", lambda content: {
        "vendor": "Acme Global Inc.", "our_company": "Flow-X International Canada Inc.",
        "currency": "CAD", "invoice_no": "26101701", "amount": "1,930.26"})
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.qb_downloads == 1
    rec = list(t.records.values())[0]
    assert rec["发票"] == [{"file_token": "ft1"}]
    assert rec["发票名称"] == "Invoice_26101701_from_Acme_Global_Inc.pdf"
    assert rec["发票金额"] == 1930.26          # PDF 金额（正文无金额，异常也该清除）
    assert rec["摊分金额"] == 1930.26          # 单 TK 行摊分=全额
    assert rec["服务商名称"] == "Acme Global Inc."
    assert not rec.get("异常报错")


def test_print_or_save_link_tries_next_on_failure(tmp_path, monkeypatch):
    """第一条链接失败自动换下一条（view/print 成对）。"""
    t = FakeTransport()
    _seed(t, [
        msg("c1", "Re: Invoice 26110502 from Acme Global Inc.",
            body="Confirmed. TESTU0000002 TK-26000002"),
        msg("i1", "Fw: Invoice 26110502 from Acme Global Inc.", html=QB_HTML_B64),
    ])
    seen = []

    def fake_fetch(url):
        seen.append(url)
        return None if url == QB_LINK else b"%PDF-ALT"

    monkeypatch.setattr(sync_mod, "fetch_invoice_pdf", fake_fetch)
    monkeypatch.setattr(sync_mod, "extract_invoice_info", lambda content: {"amount": "2,283.11"})
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert seen == [QB_LINK, QB_LINK_ALT]
    assert stats.qb_downloads == 1
    rec = list(t.records.values())[0]
    assert rec["发票"] == [{"file_token": "ft1"}]


def test_print_or_save_all_fail_records_specific_error(tmp_path, monkeypatch):
    t = FakeTransport()
    _seed(t, [
        msg("c1", "Re: Invoice 26101701 from Acme Global Inc.",
            body="Confirmed. TESTU0000001 TK-26000001"),
        msg("i1", "Fw: Invoice 26101701 from Acme Global Inc.", html=QB_HTML_B64),
    ])
    monkeypatch.setattr(sync_mod, "fetch_invoice_pdf", lambda url: None)
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    rec = list(t.records.values())[0]
    assert "QuickBooks「Print or save」链接未取到PDF" in rec["异常报错"]
    assert "同名邮件无附件" not in rec["异常报错"]   # 更具体的错误取代笼统口径
    assert rec.get("发票") is None


def test_no_sibling_no_link_keeps_legacy_error(tmp_path):
    """同主题族既无附件也无链接：维持原「同名邮件无附件」口径。"""
    t = FakeTransport()
    _seed(t, [msg("c1", "Confirm X", body="Confirmed. TK-26000001")])
    svc, t, _ = make_service(tmp_path, t)
    svc.run(incremental=False)
    rec = list(t.records.values())[0]
    assert "同名邮件无附件" in rec["异常报错"]


def test_qb_fallback_dry_run_only_logs(tmp_path, monkeypatch):
    t = FakeTransport()
    _seed(t, [
        msg("c1", "Re: Invoice 26101701 from Acme Global Inc.",
            body="Confirmed. TESTU0000001 TK-26000001"),
        msg("i1", "Fw: Invoice 26101701 from Acme Global Inc.", html=QB_HTML_B64),
    ])
    calls = []
    monkeypatch.setattr(sync_mod, "fetch_invoice_pdf",
                        lambda url: calls.append(url) or None)
    svc, t, _ = make_service(tmp_path, t, dry_run=True)
    svc.run(incremental=False)
    assert calls == [] and t.uploads == []      # dry-run 不真下载不上传
