# -*- coding: utf-8 -*-
"""QuickBooks「Print or save」链接 → 发票 PDF（2026-12-03 真链实测定版）。

链路（两家 QuickBooks 开票供应商的真票实测验证）：
1. 结算邮件（quickbooks@notification.intuit.com 发出的原始发票邮件）正文里的
   「Print or save」按钮 → https://links.notification.intuit.com/ss/c/u001.…
2. 302 → https://connect.intuit.com/t/<scs-v1-token>?cta=viewinvoicenow…
   （QuickBooks 收款门户 SPA，token 即一次性发票凭据）
3. 页面加载时自动 GET https://connect.intuit.com/portal/rest/pdf/<scs-v1-token>
   → %PDF（实测 131KB，invoice.py 可直接解析出金额/币种/日期/服务商）

为什么必须开浏览器：纯 HTTP 走到第 3 步会被 302 到
quickbooks.intuit.com/payments 营销页（requests 复刻跳转链+cookie 仍失败，
2026-12-03 实测）——headless Chromium 一次通过。所以用 playwright 抓响应，
与 gofreight_ap 同一依赖。核心同步没装 playwright 也不影响运行——
该兜底自动降级为落「QuickBooks…未取到PDF」异常行。
"""
from __future__ import annotations

import time
from typing import Optional

_PDF_URL_MARK = "/portal/rest/pdf/"


def _launch(pw):
    """chrome → msedge → 默认 chromium；全都起不来返回 None（兜底降级不致命）。"""
    for kw in ({"channel": "chrome"}, {"channel": "msedge"}, {}):
        try:
            return pw.chromium.launch(headless=True, **kw)
        except Exception:  # noqa: BLE001 — 换下一个 channel
            continue
    return None


def fetch_invoice_pdf(link: str, timeout_s: float = 45.0) -> Optional[bytes]:
    """「Print or save」链接 → 发票 PDF 字节；任一环节失败返回 None（不抛错）。

    同一邮件里 view/print 两个 CTA 各有一条链接（都指向同一发票），
    调用方逐条尝试即可。页面常驻轮询导致 networkidle 永远到不了
    （2026-12-03 实测），故用轮询截止而非 load_state 等待。
    """
    got: dict = {}

    def _on_response(resp) -> None:
        if "data" in got:
            return
        ct = (resp.headers.get("content-type") or "").lower()
        if _PDF_URL_MARK not in resp.url and "pdf" not in ct:
            return
        try:
            body = resp.body()
        except Exception:  # noqa: BLE001 — blob:/导航后响应体读不到属正常噪音
            return
        if body[:4] == b"%PDF":
            got["data"] = body

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None
    try:
        with sync_playwright() as pw:
            browser = _launch(pw)
            if browser is None:
                return None
            try:
                page = browser.new_page()
                page.on("response", _on_response)
                try:
                    page.goto(link, wait_until="domcontentloaded", timeout=30000)
                except Exception:  # noqa: BLE001 — 页面慢/超时不拦 PDF 抓取
                    pass
                deadline = time.monotonic() + timeout_s
                while "data" not in got and time.monotonic() < deadline:
                    try:
                        page.wait_for_timeout(500)
                    except Exception:  # noqa: BLE001
                        break
            finally:
                browser.close()
    except Exception:  # noqa: BLE001 — 兜底路径绝不拖垮主同步
        return None
    return got.get("data")
