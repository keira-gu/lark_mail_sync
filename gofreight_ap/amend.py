# -*- coding: utf-8 -*-
"""已入账应付修订（amend）：把已导入 GoFreight 的应付单费用行改对费用代码。

背景（2026-12-31）：费用项映射上线前，submit 把所有应付的费用行都录成默认代码
GOFREIGHT_FEE_CODE（.env 配置值）；表内「费用项-结算手动提供」手工修正后，
已入账的行不会跟着变——本模块按费用项映射逐行回改已入账应付。

红线（与 submit 同源）：
- 只动费用行的「费用代码」一格；金额/数量/币种/日期/供应商一概不碰，
  改码前后各读一遍费用行，金额有漂移立即放弃储存转人工。
- 只动 plan 清单（费用项已映射且目标≠默认码 且 账本在册/表内勾了已上传）里的行。
- 默认只出计划（cmd_amend 无 --yes 不开浏览器），逐行独立，失败截图转人工不断批。

定位链：TK 会计页 → 账单行按 发票号（invoice_no_match 模糊）+ 供应商（vendor_match）
双匹配 → 发票号链接 href=/accounting/invoice/entry/<bill_id> → 编辑页改码 →
储存（含同供应商发票号重复确认弹窗，与 submit_one 同款分支）→ 重开编辑页读回终验。

幂等：账单费用行已是目标代码 → ALREADY 跳过；改完把 amend 结果并进
gofreight_state.json 该 key 条目（不覆盖原提交记录）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from .cardispatch import invoice_no_match, vendor_match
from .plan import ApRow
from .submit import (
    GfConfig, GoFreightStepError, _die, _ensure_logged_in, _launch, _poll,
    _settle_load, _shot, gf_session_lock, mapped_fee_code,
)

Log = Callable[[str], None]

# 会计页全部 portlet 表格里的应付账单行（pick_bills_table 只取首表，这里要全量：
# 同 TK 多供应商/多票时账单可能分居多个表）。发票号格是链接 → entry/<bill_id>。
_JS_AP_BILLS = """() => {
    const out = [];
    for (const t of document.querySelectorAll('.portlet table')) {
        for (const tr of t.querySelectorAll('tbody tr')) {
            const cells = [...tr.querySelectorAll('td')].map(td => (td.innerText||'').trim());
            if (!cells.some(c => (c||'').includes('应付'))) continue;
            const a = tr.querySelector('a.link[href*="/accounting/invoice/entry/"]');
            out.push({cells, href: a ? a.getAttribute('href') : ""});
        }
    }
    return out;
}"""

_JS_HEADERS = """() => {
    const hs = document.querySelectorAll('invoice-entry-freight-ap .ui-grid-header-cell');
    return [...hs].map(h => (h.innerText || '').trim().replace(/\\s+/g, ' '));
}"""


def code_of_line(line: str) -> str:
    """费用格文本「FF01: SOME FEE…」→ 冒号前代码（大写归一）。格上无冒号取全文。"""
    return (line or "").split(":")[0].strip().upper()


# ---------- 计划（纯逻辑，可离线测试） ----------

@dataclass(frozen=True)
class AmendJob:
    row: ApRow
    target: str   # 目标费用代码（表内费用项映射值）


def plan_amend_jobs(rows: List[ApRow], cfg: GfConfig,
                    submitted: Set[str]) -> Tuple[List[AmendJob], List[Tuple[str, str]], Dict[str, int]]:
    """→ (jobs, skipped[(key, 原因)], 计数)。纯逻辑可离线测试。

    jobs=值得开页回改的行（key 去重）：费用项非空 + 映射目标≠默认代码 +
    （账本在册 或 表内勾了「是否上传系统」=账单应已存在）。
    skipped：费用项非空但未映射（需补 GOFREIGHT_FEE_ITEM_MAP 转人工）。
    其余不计：费用项空/未入账（归 submit 管辖）/目标=默认码（本来就对）。"""
    jobs: List[AmendJob] = []
    skipped: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    counts = {"费用项为空": 0, "目标=默认码无需改": 0, "未入账不归amend": 0,
              "缺发票号/TK": 0}
    for r in rows:
        if not r.tk or not r.invoice_no:
            counts["缺发票号/TK"] += 1
            continue
        if not r.fee_item:
            counts["费用项为空"] += 1
            continue
        target = cfg.fee_item_map.get(" ".join(r.fee_item.upper().split()))
        if not target:
            skipped.append((r.key, f"费用项未映射（.env GOFREIGHT_FEE_ITEM_MAP）：{r.fee_item}"))
            continue
        if target == cfg.fee_code:
            counts["目标=默认码无需改"] += 1
            continue
        if r.key not in submitted and not r.uploaded:
            counts["未入账不归amend"] += 1
            continue
        if r.key in seen:
            continue   # 多维表重复行（同发票同 TK）：一笔账单只改一次
        seen.add(r.key)
        jobs.append(AmendJob(row=r, target=target))
    return jobs, skipped, counts


# ---------- Playwright 执行 ----------

@dataclass
class AmendResult:
    row: ApRow
    target: str = ""
    status: str = ""   # OK / ALREADY / NOTHING / NO_BILL / FAIL
    note: str = ""
    bill_id: str = ""
    before: List[str] = field(default_factory=list)
    after: List[str] = field(default_factory=list)
    shots: List[str] = field(default_factory=list)


def bill_id_for(page, row: ApRow, cfg: GfConfig, prefix: str) -> Tuple[Optional[str], str]:
    """TK 会计页找该行的已入账账单 → (bill_id, note)；没找到 → (None, 原因)。"""
    acct = f"{cfg.base_url}/truck/shipment/accounting/{row.tk}/"
    _ensure_logged_in(page, cfg, acct)
    _settle_load(page, 6000)
    bills = page.evaluate(_JS_AP_BILLS)
    seen_inv: List[str] = []
    for b in bills or []:
        cells = b.get("cells") or []
        if len(cells) < 4:
            continue
        inv, vendor = str(cells[2] or "").strip(), str(cells[3] or "").strip()
        if vendor_match(vendor, row.vendor) and invoice_no_match(inv, row.invoice_no):
            m = re.search(r"/accounting/invoice/entry/(\d+)", str(b.get("href") or ""))
            if m:
                return m.group(1), ""
        if inv and inv not in seen_inv:
            seen_inv.append(inv)
    if not bills:
        return None, "会计页无任何应付账单"
    return None, (f"会计页无匹配账单（现有发票号：{', '.join(seen_inv[:6]) or '无'}；"
                  f"找 发票号≈{row.invoice_no} + 供应商≈{row.vendor}）")


def read_fee_lines(page, cfg: GfConfig, prefix: str) -> Tuple[Dict[str, int], List[Dict]]:
    """读费用网格 → (idx, lines[{n, code_text, amount}])。无代码的空模板行剔除。

    amount 读不出数字记 None（金额守卫只对比两侧都能读数的行）。"""
    area = page.locator("invoice-entry-freight-ap").first
    area.scroll_into_view_if_needed()
    rows_l = page.locator("invoice-entry-freight-ap .ui-grid-row")
    _poll(page, lambda: rows_l.count() > 0, 4000, 250)
    if not rows_l.count():
        _die(page, cfg, f"{prefix}_grid", "费用网格没有行")
    cols = page.evaluate(_JS_HEADERS)
    try:
        idx = {"fee": next(i for i, c in enumerate(cols) if "费用代码" in c),
               "amt": next(i for i, c in enumerate(cols) if c.startswith("金额"))}
    except StopIteration:
        _die(page, cfg, f"{prefix}_grid_cols", f"表头列识别失败: {cols}")
    lines: List[Dict] = []
    for n in range(rows_l.count()):
        code_text = rows_l.nth(n).locator(".ui-grid-cell").nth(idx["fee"]).inner_text().strip()
        if not code_text:
            continue   # 空模板行
        amt_txt = rows_l.nth(n).locator(".ui-grid-cell").nth(idx["amt"]).inner_text().strip()
        try:
            amount: Optional[float] = float(amt_txt.replace(",", ""))
        except ValueError:
            amount = None
        lines.append({"n": n, "code_text": code_text, "amount": amount})
    return idx, lines


def _change_fee_code(page, cfg: GfConfig, prefix: str, rows_l, n: int,
                     idx: Dict[str, int], target: str) -> str:
    """第 n 行费用代码格：点开 → 全选替换为目标代码 → 选候选 → 读回验证。"""
    tag = "" if n == 0 else str(n + 1)
    cell = rows_l.nth(n).locator(".ui-grid-cell").nth(idx["fee"])
    cell.click()
    _poll(page, lambda: cell.locator("input").count() > 0, 1500, 150)
    page.keyboard.press("Control+a")
    page.keyboard.type(target, delay=30)
    hit = page.locator(f".ui-select-choices-row:has-text('{target}'), "
                       f".ui-select-highlight:has-text('{target}')")
    _poll(page, lambda: hit.count() > 0, 2500, 250)
    if not hit.count():
        _die(page, cfg, f"{prefix}_fee_pick{tag}", f"目标费用代码 {target} 无候选")
    hit.first.click()
    _poll(page, lambda: page.locator(".ui-select-choices-row:visible").count() == 0, 1500, 200)
    txt = rows_l.nth(n).locator(".ui-grid-cell").nth(idx["fee"]).inner_text().strip()
    if code_of_line(txt) != target.upper():
        _die(page, cfg, f"{prefix}_fee_check{tag}", f"费用代码格={txt!r} 期望 {target}")
    _shot(page, cfg, f"{prefix}_02_fee{tag}")
    return txt


def amend_one(page, job: AmendJob, cfg: GfConfig, prefix: str) -> AmendResult:
    """单行修订。定位账单 → 编辑页改码 → 储存 → 重开读回终验。
    失败抛 GoFreightStepError（截图已留），由批次记 FAIL 继续下一行。"""
    row, target = job.row, job.target
    res = AmendResult(row=row, target=target)
    bill_id, note = bill_id_for(page, row, cfg, prefix)
    res.note = note
    if not bill_id:
        res.status = "NO_BILL"
        _shot(page, cfg, f"{prefix}_00_no_bill")
        return res
    res.bill_id = bill_id
    url = f"{cfg.base_url}/accounting/invoice/entry/{bill_id}"
    _ensure_logged_in(page, cfg, url)
    _poll(page, lambda: page.locator(".ng-select-container").count() > 0, 60000, 1000)
    _settle_load(page, 1500)
    # 开错单比改错码严重——发票号必须对得上（模糊口径与定位一致）
    inv_val = page.locator("input[name='inv_no']").first.input_value().strip()
    if not invoice_no_match(inv_val, row.invoice_no):
        _die(page, cfg, f"{prefix}_bill_mismatch",
             f"账单 {bill_id} 发票号={inv_val!r} ≠ {row.invoice_no!r}，转人工")

    idx, lines = read_fee_lines(page, cfg, prefix)
    res.before = [l["code_text"] for l in lines]
    if not lines:
        _die(page, cfg, f"{prefix}_no_fee_lines", "账单没有费用行")
    wrong = [l for l in lines if code_of_line(l["code_text"]) == cfg.fee_code.upper()]
    if not wrong:
        have_target = any(code_of_line(l["code_text"]) == target.upper() for l in lines)
        res.status = "ALREADY" if have_target else "NOTHING"
        if res.status == "NOTHING":
            res.note = (f"账单费用代码={res.before} 均非默认码也非目标码，"
                        f"涉及金额不许盲改，转人工确认")
            _shot(page, cfg, f"{prefix}_00_nothing")
        return res
    # 带税拆两行的账单只动金额≈净额那行（税额行是专用代码不该动）；定位不了转人工
    if row.tax_amount > 0:
        narrowed = [l for l in wrong
                    if l["amount"] is not None and abs(l["amount"] - row.net_amount) <= 0.01]
        if not narrowed:
            _die(page, cfg, f"{prefix}_net_line",
                 f"带税行定位失败：默认码行金额={[l['amount'] for l in wrong]} "
                 f"vs 表内净额 {row.net_amount}，转人工")
        wrong = narrowed

    rows_l = page.locator("invoice-entry-freight-ap .ui-grid-row")
    before_amt = {l["n"]: l["amount"] for l in lines if l["amount"] is not None}
    for l in wrong:
        _change_fee_code(page, cfg, prefix, rows_l, l["n"], idx, target)
    # 只许改代码不许动钱：改码后金额一格漂移即放弃（导航离开=丢弃未保存改动）
    _, lines_mid = read_fee_lines(page, cfg, prefix)
    for l in lines_mid:
        if l["n"] in before_amt and l["amount"] is not None \
                and abs(l["amount"] - before_amt[l["n"]]) > 0.01:
            _die(page, cfg, f"{prefix}_amt_drift",
                 f"改码后金额漂移 {before_amt[l['n']]}→{l['amount']}，未储存转人工")
    _shot(page, cfg, f"{prefix}_03_ready")

    # 储存 + 弹窗分支（与 submit_one 同款）；保存后可能原地停留——以重开读回为准
    page.locator("button:has-text('储存')").first.click()
    for _ in range(40):   # 最多 ~20s
        page.wait_for_timeout(500)
        if "/accounting/invoice/entry" not in page.url:
            break
        try:
            body = page.inner_text("body")
        except Exception:  # noqa: BLE001 — 跳转瞬间 context 销毁，下一轮再读
            continue
        if "已存在" in body and "确定要继续储存" in body:
            page.locator("button:has-text('确认')").first.click()
            res.note = (res.note + "; " if res.note else "") + "同供应商发票号重复弹窗，已确认继续"
            _shot(page, cfg, f"{prefix}_04_dup_confirm")
            continue
        if "已存在" in body and "确定要继续吗" in body:
            _shot(page, cfg, f"{prefix}_04_mbl_dup")
            _die(page, cfg, f"{prefix}_mbl_dup",
                 "MBL 层级防重弹窗，转人工核对（amend 不动 MBL 归属）")
    _shot(page, cfg, f"{prefix}_04_after_save")

    # 终验：重开编辑页读回——代码已换 + 金额一格没动，两条都过才算 OK
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    _poll(page, lambda: page.locator(".ng-select-container").count() > 0, 60000, 1000)
    _settle_load(page, 1500)
    _, lines_after = read_fee_lines(page, cfg, prefix)
    res.after = [l["code_text"] for l in lines_after]
    _shot(page, cfg, f"{prefix}_05_verify")
    fixed_n = {l["n"] for l in wrong}
    not_fixed = [l["code_text"] for l in lines_after
                 if l["n"] in fixed_n and code_of_line(l["code_text"]) != target.upper()]
    if not_fixed:
        _die(page, cfg, f"{prefix}_verify", f"储存后费用行仍是 {not_fixed}（期望 {target}）")
    drifted = [(before_amt[l["n"]], l["amount"]) for l in lines_after
               if l["n"] in before_amt and l["amount"] is not None
               and abs(l["amount"] - before_amt[l["n"]]) > 0.01]
    if drifted:
        _die(page, cfg, f"{prefix}_verify_amt", f"储存后金额漂移：{drifted}（只许改代码）")
    res.status = "OK"
    return res


def run_amend_batch(jobs: List[AmendJob], cfg: GfConfig,
                    on_result: Optional[Callable[[AmendResult], None]] = None,
                    log: Log = print) -> List[AmendResult]:
    """一个浏览器会话顺序改完所有 job；单行失败截图记 FAIL、继续下一行。"""
    from pathlib import Path

    from playwright.sync_api import sync_playwright  # 延迟 import：plan/测试不需要

    results: List[AmendResult] = []
    with gf_session_lock(cfg), sync_playwright() as pw:
        browser = _launch(pw)
        ctx = browser.new_context(
            storage_state=cfg.browser_state if Path(cfg.browser_state).exists() else None,
            viewport={"width": 1680, "height": 950},
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"),
            locale="zh-CN",
        )
        page = ctx.new_page()
        page.set_default_timeout(20000)
        for i, job in enumerate(jobs, 1):
            row = job.row
            prefix = f"{i:02d}_amd_inv{row.invoice_no}_{row.tk.replace('-', '')}"
            res = AmendResult(row=row, target=job.target)
            try:
                res = amend_one(page, job, cfg, prefix)
                print(f"  [{i}/{len(jobs)}] {row.key} → {res.status} "
                      f"{res.note or ''} before={res.before} after={res.after}")
            except GoFreightStepError as e:
                res.status, res.note = "FAIL", f"{e.step}: {e.msg}"
                print(f"  [{i}/{len(jobs)}] {row.key} → 失败@{e.step} {e.msg}")
            except Exception as e:  # noqa: BLE001 — 单行意外崩溃不应终止整批
                res.status, res.note = "FAIL", f"unexpected: {str(e)[:200]}"
                _shot(page, cfg, f"{prefix}_FAIL_unexpected")
                print(f"  [{i}/{len(jobs)}] {row.key} → 意外异常 {str(e)[:120]}")
            results.append(res)
            try:
                ctx.storage_state(path=cfg.browser_state)  # 会话落盘，断点续跑
            except Exception:
                pass
            if on_result is not None:
                on_result(res)
        browser.close()
    return results
