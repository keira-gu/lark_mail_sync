# -*- coding: utf-8 -*-
"""Playwright 提交端：把一条 ApRow 录进 GoFreight 建立应付（试点 pilot2 全量移植）。

每步失败即截图并抛 GoFreightStepError，批处理记下该行失败、继续下一行；
会话过期自动重登（约 15 分钟过期 + 单会话互踢，实测）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .plan import ApRow
from .vendors import VendorCache, derive_search_terms, match_vendor, parse_candidate


class GoFreightStepError(Exception):
    """某个步骤失败；step 用于截图命名与日志。"""

    def __init__(self, step: str, msg: str = ""):
        super().__init__(f"{step}: {msg}")
        self.step = step
        self.msg = msg


@dataclass
class GfConfig:
    base_url: str
    user: str
    password: str
    fee_code: str = ""   # 必填：来自 .env GOFREIGHT_FEE_CODE（口径值由管理员发）
    # 带税行「税额」行的专用费用代码（GOFREIGHT_TAX_FEE_CODE，用户口径 2026-12-04）；
    # tax_fee_name=冒号后的费用名称 → 校验/补填「费用描述」列（空=不校验）
    tax_fee_code: str = ""
    tax_fee_name: str = ""
    shot_dir: str = "runtime-outputs/gofreight"
    browser_state: str = "runtime-outputs/gofreight/state.json"
    headless: bool = True


def parse_fee_code(raw: str) -> Tuple[str, str]:
    """GOFREIGHT_TAX_FEE_CODE 值 → (代码, 名称)。

    支持两种写法：`代码: 名称`（名称=费用描述要显示的费用名称，如管理员发的
    下拉原文）或纯代码。全角冒号也认。"""
    raw = (raw or "").strip().replace("：", ":")
    if ":" in raw:
        code, _, name = raw.partition(":")
        return code.strip(), name.strip()
    return raw, ""


@dataclass
class RowResult:
    row: ApRow
    ok: bool
    step: str = ""
    msg: str = ""
    note: str = ""
    shots: List[str] = field(default_factory=list)
    memo_ok: Optional[bool] = None   # None=未尝试（无附件/dry）；True/False=备忘录结果
    memo_note: str = ""


def _shot_dir(cfg: GfConfig) -> Path:
    p = Path(cfg.shot_dir)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _shot(page, cfg: GfConfig, name: str) -> str:
    path = _shot_dir(cfg) / f"{name}.png"
    try:
        page.screenshot(path=str(path), full_page=False)
    except Exception:
        pass
    return path.name


def _die(page, cfg: GfConfig, step: str, msg: str = "") -> None:
    _shot(page, cfg, f"FAIL_{step}")
    raise GoFreightStepError(step, msg)


def fee_lines(row: ApRow, cfg: GfConfig) -> List[Tuple[float, str, str]]:
    """费用行清单 [(金额, 费用代码, 费用名称)]（用户口径 2026-12-04）：

    - 无税：[(摊分金额, GOFREIGHT_FEE_CODE, "")]（原行为）
    - 带税（税额>0）：两行——不含税金额 ×GOFREIGHT_FEE_CODE、
      税额 ×GOFREIGHT_TAX_FEE_CODE（费用描述=费用名称）
    金额 ≤0 的部分跳过（某侧为 0 时少录一行，避免 0 价费用行过不了校验）。"""
    if row.tax_amount > 0:
        parts = [(row.net_amount, cfg.fee_code, ""),
                 (row.tax_amount, cfg.tax_fee_code, cfg.tax_fee_name)]
    else:
        parts = [(row.amount, cfg.fee_code, "")]
    return [(round(a, 2), code, name) for a, code, name in parts if a > 0]


def _launch(pw):
    for kw in ({"channel": "chrome"}, {"channel": "msedge"}):
        try:
            return pw.chromium.launch(headless=True, **kw)
        except Exception as e:  # noqa: BLE001 — 换下一个 channel
            print(f"  launch {kw} 失败: {str(e)[:80]}")
    raise SystemExit("找不到 Chrome/Edge，无法启动浏览器")


def _ensure_logged_in(page, cfg: GfConfig, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if "/login/" not in page.url:
        return
    print("    会话过期，重新登录…")
    page.wait_for_timeout(3000)
    page.fill("input[name='username']", cfg.user)
    page.fill("input[name='password']", cfg.password)
    page.wait_for_timeout(500)
    page.keyboard.press("Enter")
    page.wait_for_timeout(8000)
    if "/login/" in page.url:
        _die(page, cfg, "login", "登录未成功（账号密码？单会话互踢？）")
    page.goto(url, wait_until="domcontentloaded", timeout=45000)


def _set_date(page, cfg: GfConfig, field_name: str, value: str) -> None:
    if "/accounting/invoice/entry" not in page.url:
        _die(page, cfg, f"date_{field_name}", f"页面已离开表单: {page.url}")
    inp = page.locator(f"input[name='{field_name}']")
    if not inp.count():
        _die(page, cfg, f"date_{field_name}", "input 不存在")
    inp.first.fill("")
    inp.first.fill(value)
    page.keyboard.press("Escape")   # datepicker 挡点击，按两次收起（试点实测）
    page.keyboard.press("Escape")
    page.wait_for_timeout(400)
    if inp.first.input_value() != value:
        _die(page, cfg, f"date_{field_name}",
             f"填入={inp.first.input_value()!r} 期望={value!r}")


def _vendor_option_texts(page, term: str) -> List[str]:
    """打开供应商下拉 → 输入搜索词 → 读候选文本列表 → 清词收起（不点选）。"""
    page.locator(".ng-select-container").first.click()
    page.wait_for_timeout(1200)
    page.keyboard.type(term, delay=90)
    page.wait_for_timeout(2500)
    texts = [t.strip() for t in page.locator(".ng-option").all_inner_texts() if t.strip()]
    for _ in range(len(term)):
        page.keyboard.press("Backspace")
    page.keyboard.press("Escape")
    page.wait_for_timeout(600)
    return texts


def _auto_resolve_vendor(page, row: ApRow, cfg: GfConfig, prefix: str,
                         cache: Optional[VendorCache]) -> Dict[str, str]:
    """无映射时自动解析供应商编码：按推导词逐个搜下拉，
    唯一候选且名称吻合（归一化相等或互含）→ 采用并记入缓存；
    歧义/对不上/搜不到 → 截图转人工，绝不瞎选。"""
    detail = []
    for term in derive_search_terms(row.vendor):
        texts = _vendor_option_texts(page, term)
        verdict, hit = match_vendor(row.vendor, [parse_candidate(t) for t in texts])
        if verdict == "unique":
            code, disp = hit
            if cache is not None:
                cache.put(row.vendor, term, code)
                cache.save()
            print(f"    供应商自动解析：{row.vendor} → {code}（候选 {disp!r}，已缓存）")
            return {"search": term, "code": code}
        if verdict == "ambiguous":
            detail.append(f"搜 {term!r} 有多个吻合候选")
            break  # 换词不会更准，直接转人工
        detail.append(f"搜 {term!r} 无吻合候选（{len(texts)} 条）")
    _die(page, cfg, f"{prefix}_vendor_resolve",
         f"供应商无法唯一解析，转人工（在 .env GOFREIGHT_VENDOR_MAP 配 search/code 后重跑）"
         f"：{row.vendor}；{'；'.join(detail)}")
    raise AssertionError  # _die 必抛，这里仅为类型收尾


def _add_grid_row(page, cfg: GfConfig, prefix: str, rows, n: int) -> None:
    """确保费用网格至少有 n+1 行：绿+ / 空态文字（仅首行）/ JS 点击 三保险。"""
    for attempt in range(3):
        if rows.count() > n:
            return
        if attempt == 1 and n == 0:
            empty_td = page.locator("invoice-entry-freight-ap .col-empty")
            if empty_td.count():
                empty_td.first.click()
            else:
                page.locator("invoice-entry-freight-ap button.btn.green").first.click()
        elif attempt == 2:
            page.evaluate(
                "() => { document.querySelector('invoice-entry-freight-ap button.btn.green').click(); }")
        else:
            page.locator("invoice-entry-freight-ap button.btn.green").first.click()
        page.wait_for_timeout(2500)
    if not rows.count() > n:
        _die(page, cfg, f"{prefix}_add_row", f"三次尝试加第 {n + 1} 条费用行均失败")


def _fill_fee_row(page, cfg: GfConfig, prefix: str, r, n: int, idx: Dict[str, int],
                  fee_code: str, fee_name: str, currency: str, amount: float) -> None:
    """填第 n 条费用行：费用代码 → 费用描述 → 币种 → 数量 1 × 单价=amount，逐格验证。

    带税发票 n=0/1 分别是不含税行（GOFREIGHT_FEE_CODE）与税额行
    （GOFREIGHT_TAX_FEE_CODE，费用描述=费用名称，用户口径 2026-12-04）。
    截图命名：首行保持旧名（_02_fee/_03_row），第 2 行起带序号（_02_fee2/_03_row2）。"""
    tag = "" if n == 0 else f"{n + 1}"
    r.locator(".ui-grid-cell").nth(idx["fee"]).click()
    page.wait_for_timeout(1000)
    page.keyboard.type(fee_code, delay=50)
    page.wait_for_timeout(2200)
    # 候选挂在 body 层（ui-select appendToBody），全局找
    hit = page.locator(f".ui-select-choices-row:has-text('{fee_code}'), "
                       f".ui-select-highlight:has-text('{fee_code}')")
    if not hit.count():
        _die(page, cfg, f"{prefix}_fee_pick{tag}", f"费用代码 {fee_code} 无候选")
    hit.first.click()
    page.wait_for_timeout(1000)
    fee_txt = r.locator(".ui-grid-cell").nth(idx["fee"]).inner_text().strip()
    if fee_code not in fee_txt.upper():
        _die(page, cfg, f"{prefix}_fee_check{tag}", f"费用代码格={fee_txt!r}")
    _shot(page, cfg, f"{prefix}_02_fee{tag}")

    # 费用描述（2026-12-04 用户口径：税额行费用描述=费用名称）。选码后系统自动
    # 带出费用名称（实测截图证实：费用代码格显示「代码: 名称」，描述列同步带出）；空/对不上时
    # 手工补填并回读验证。fee_name 为空（无税行/管理员只配了代码）则不动这列。
    if fee_name and idx.get("desc", -1) >= 0:
        page.wait_for_timeout(600)
        desc_cell = r.locator(".ui-grid-cell").nth(idx["desc"])
        desc_txt = desc_cell.inner_text().strip()
        if fee_name.upper() not in desc_txt.upper():
            desc_cell.click()
            page.wait_for_timeout(600)
            page.keyboard.press("Control+a")
            page.keyboard.type(fee_name, delay=40)
            page.keyboard.press("Enter")
            page.wait_for_timeout(800)
            desc_txt = desc_cell.inner_text().strip()
            if fee_name.upper() not in desc_txt.upper():
                _die(page, cfg, f"{prefix}_desc{tag}",
                     f"费用描述格={desc_txt!r} 期望含 {fee_name!r}")

    # 币种（行内原生 select；选项序号按行定位）
    r.locator(".ui-grid-cell").nth(idx["cur"]).click()
    page.wait_for_timeout(800)
    j = page.evaluate(
        """(args) => {
            const rows = document.querySelectorAll('invoice-entry-freight-ap .ui-grid-row');
            const row = rows[args.n];
            if (!row) return -1;
            const sels = [...row.querySelectorAll('select')];
            for (let i = 0; i < sels.length; i++) {
                if ([...sels[i].options].some(o => o.text.trim() === args.cur)) return i;
            }
            return -1;
        }""", {"n": n, "cur": currency})
    if j < 0:
        _die(page, cfg, f"{prefix}_currency{tag}", f"行内无 {currency} 币种选项")
    r.locator("select").nth(j).select_option(label=currency)
    page.wait_for_timeout(600)

    # 数量 1 × 单价 = 金额（口径：金额自动算）
    price = f"{amount:.2f}"
    r.locator(".ui-grid-cell").nth(idx["qty"]).click()
    page.wait_for_timeout(600)
    page.keyboard.press("Control+a")
    page.keyboard.type("1", delay=40)
    page.keyboard.press("Enter")
    page.wait_for_timeout(600)
    r.locator(".ui-grid-cell").nth(idx["price"]).click()
    page.wait_for_timeout(600)
    page.keyboard.press("Control+a")
    page.keyboard.type(price, delay=40)
    page.keyboard.press("Enter")
    page.wait_for_timeout(1000)
    amt_txt = r.locator(".ui-grid-cell").nth(idx["amt"]).inner_text().strip()
    try:
        amt_val = float(amt_txt.replace(",", ""))
    except ValueError:
        _die(page, cfg, f"{prefix}_amt{tag}", f"金额格读不出数字：{amt_txt!r}")
    if abs(amt_val - amount) > 0.005:   # 整数金额格显示 260 而非 260.00，按数值比
        _die(page, cfg, f"{prefix}_amt{tag}", f"金额格={amt_txt!r} 期望 {price}")
    _shot(page, cfg, f"{prefix}_03_row{tag}")


def submit_one(page, row: ApRow, vendor: Optional[Dict[str, str]], cfg: GfConfig,
               prefix: str, submit: bool = True,
               vendor_cache: Optional[VendorCache] = None) -> str:
    """录一行。返回备注（如「已存在」提示）。失败抛 GoFreightStepError。

    vendor=None 时在供应商下拉自动解析编码（唯一候选且名称吻合才采用并缓存，
    失败转人工——录错供应商=挂错账，绝不瞎选）。
    日期口径：发布日期=发票日期=开票日期；到期=发票DUE date。
    费用行口径：数量 1 × 单价；带税（税额>0）录两行——不含税金额 ×
    GOFREIGHT_FEE_CODE、税额 ×GOFREIGHT_TAX_FEE_CODE（费用描述=费用名称，
    2026-12-04 用户口径）。"""
    mmdd = lambda d: d.strftime("%m-%d-%Y")  # noqa: E731 — 表单格式 MM-DD-YYYY
    url = (f"{cfg.base_url}/accounting/invoice/entry?mbl={row.tk}&type=B"
           f"&next=/truck/shipment/accounting/{row.tk}")
    # 预检：先看该 TK 会计页是否已有同发票号（专人手工已录→跳过防双录，记账本）。
    # 发票号同时搜「去 INV- 前缀」形态（专人常不带前缀录入，只搜原样会漏），
    # 且要求供应商名首词同行命中，避免纯数字发票号误撞其他数字。
    acct = f"{cfg.base_url}/truck/shipment/accounting/{row.tk}/"
    _ensure_logged_in(page, cfg, acct)
    page.wait_for_timeout(6000)
    b_pre = page.inner_text("body")
    needles = [row.invoice_no]
    if row.invoice_no.upper().startswith("INV-") and len(row.invoice_no) > 4:
        needles.append(row.invoice_no[4:])
    vword = row.vendor.split()[0].upper() if row.vendor.split() else ""
    for line in b_pre.splitlines():
        if vword and vword in line.upper() and any(n in line for n in needles):
            _shot(page, cfg, f"{prefix}_00_precheck_exists")
            return (f"会计页已有该发票号（可能专人已录，发票号或无 INV- 前缀），"
                    f"跳过防双录：{line.strip()[:90]}")
    _ensure_logged_in(page, cfg, url)
    try:
        page.wait_for_selector(".ng-select-container", timeout=30000)
    except Exception:
        _die(page, cfg, f"{prefix}_form_load", f"表单没渲染出来 url={page.url}")
    page.wait_for_timeout(2000)

    # 供应商（ng-select 服务端搜索：只能打无空格短词）
    if vendor is None:
        vendor = _auto_resolve_vendor(page, row, cfg, prefix, vendor_cache)
    page.locator(".ng-select-container").first.click()
    page.wait_for_timeout(1200)
    vopt = page.locator(f".ng-option:has-text('{vendor['code']}')")
    for attempt in range(3):
        page.keyboard.type(vendor["search"], delay=90)
        page.wait_for_timeout(2500)
        if vopt.count():
            break
        for _ in range(len(vendor["search"])):
            page.keyboard.press("Backspace")
        page.wait_for_timeout(500)
    if not vopt.count():
        _die(page, cfg, f"{prefix}_vendor", f"搜不到 {vendor['code']}（候选列表）")
    vopt.first.click()
    page.wait_for_timeout(800)

    # 日期 + 发票号
    _set_date(page, cfg, "post_date", mmdd(row.invoice_date))
    _set_date(page, cfg, "invoice_date", mmdd(row.invoice_date))
    _set_date(page, cfg, "due_date", mmdd(row.due_date))
    inv = page.locator("input[name='inv_no']")
    inv.first.fill(row.invoice_no)
    if inv.first.input_value() != row.invoice_no:
        _die(page, cfg, f"{prefix}_inv_no", f"填入={inv.first.input_value()!r}")
    _shot(page, cfg, f"{prefix}_01_header")

    # 费用行（ui-grid）：无税 1 行（摊分金额 ×GOFREIGHT_FEE_CODE）；带税 2 行
    # （不含税金额 ×GOFREIGHT_FEE_CODE + 税额 ×GOFREIGHT_TAX_FEE_CODE，
    # 税额行费用描述=费用名称，用户口径 2026-12-04）
    area = page.locator("invoice-entry-freight-ap").first
    area.scroll_into_view_if_needed()
    page.wait_for_timeout(600)
    rows = page.locator("invoice-entry-freight-ap .ui-grid-row")
    cols = page.evaluate(
        """() => {
            const hs = document.querySelectorAll('invoice-entry-freight-ap .ui-grid-header-cell');
            return [...hs].map(h => (h.innerText || '').trim().replace(/\\s+/g, ' '));
        }""")
    try:
        idx = {"fee": next(i for i, c in enumerate(cols) if "费用代码" in c),
               # 费用描述列（如「费用描述 英文」）不在所有部署都有 → -1 时跳过描述校验
               "desc": next((i for i, c in enumerate(cols) if "费用描述" in c), -1),
               "cur": next(i for i, c in enumerate(cols) if "币种" in c),
               "qty": next(i for i, c in enumerate(cols) if "数量" in c),
               "price": next(i for i, c in enumerate(cols) if "单价" in c),
               "amt": next(i for i, c in enumerate(cols) if c.startswith("金额"))}
    except StopIteration:
        _die(page, cfg, f"{prefix}_grid_cols", f"表头列识别失败: {cols}")
    if row.tax_amount > 0 and not cfg.tax_fee_code:
        _die(page, cfg, f"{prefix}_tax_code",
             "带税行缺税额费用代码（.env GOFREIGHT_TAX_FEE_CODE），转人工")
    for n, (amount, fee_code, fee_name) in enumerate(fee_lines(row, cfg)):
        _add_grid_row(page, cfg, prefix, rows, n)
        _fill_fee_row(page, cfg, prefix, rows.nth(n), n, idx,
                      fee_code, fee_name, row.currency, amount)

    if not submit:
        return "--dry：只填未提交"

    # 提交 + 验证（留在表单页=校验失败）。
    # 同供应商同发票号第二笔起会弹确认框「此供应商发票号码已存在 你确定要继续储存？」
    # ——多 TK 摊分发票属正常业务，点「确认」继续。
    page.locator("button:has-text('储存')").first.click()
    note = ""
    saved = False
    for _ in range(10):  # 最多 ~20s
        page.wait_for_timeout(2000)
        if "/accounting/invoice/entry" not in page.url:
            saved = True
            break
        body = page.inner_text("body")
        if "已存在" in body and "确定要继续储存" in body:
            page.locator("button:has-text('确认')").first.click()
            note = "同供应商发票号重复，已确认继续"
            _shot(page, cfg, f"{prefix}_04_dup_confirm")
            continue
        if "已存在" in body and "确定要继续吗" in body:
            # MBL（柜号）层级防重：该供应商在此 MBL 上已有应付单——本发票可能已被
            # 专人挂在 MBL 层录过（TK 会计页看不到），绝不能自动点「继续」造成真重复。
            # 截图留证、该行转人工：核对既有单后用 mark 补记，或确认无误再手工录。
            _shot(page, cfg, f"{prefix}_04_mbl_dup")
            hit = next((l.strip() for l in body.splitlines() if "已存在" in l), "")
            _die(page, cfg, f"{prefix}_mbl_dup",
                 f"MBL 层级防重弹窗，转人工核对（弹窗列的既有单里若有本发票号=已录过，"
                 f"用 mark 补记勿重录）：{hit[:90]}")
    _shot(page, cfg, f"{prefix}_04_after_save")
    if not saved:
        body = page.inner_text("body")[:400].replace("\n", " | ")
        _die(page, cfg, f"{prefix}_save", f"提交后仍在表单页：{body[:120]}")
    page.goto(f"{cfg.base_url}/truck/shipment/accounting/{row.tk}/",
              wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(8000)
    _shot(page, cfg, f"{prefix}_05_verify")
    b2 = page.inner_text("body")
    if row.invoice_no not in b2:
        _die(page, cfg, f"{prefix}_verify", f"会计页没找到发票号 {row.invoice_no}")
    return note


def run_batch(rows: List[ApRow], vendor_map: Dict[str, Dict[str, str]], cfg: GfConfig,
              submit: bool = True,
              on_result: Optional[Callable[[RowResult], None]] = None,
              vendor_cache: Optional[VendorCache] = None,
              memo_ctx=None) -> List[RowResult]:
    """一个浏览器会话顺序录完所有行；单行失败截图记错、继续下一行。

    vendor_map 取不到的行（无映射）→ submit_one 里自动解析并写 vendor_cache。
    memo_ctx 提供时：应付成功且该行有附件 → 紧接着在该 TK 会计页上传发票备忘录
    （失败只标注不回滚——应付已成立，可用 gofreight_ap memo 补传）。"""
    from playwright.sync_api import sync_playwright  # 延迟 import：plan/测试不需要

    results: List[RowResult] = []
    with sync_playwright() as pw:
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
        for i, row in enumerate(rows, 1):
            prefix = f"{i:02d}_inv{row.invoice_no}_{row.tk.replace('-', '')}"
            res = RowResult(row=row, ok=False)
            try:
                note = submit_one(page, row, vendor_map.get(row.vendor), cfg, prefix,
                                  submit, vendor_cache)
                res.ok, res.note = True, note
                print(f"  [{i}/{len(rows)}] {row.key} → OK {note}")
                if submit and memo_ctx is not None and row.invoice_files:
                    from .memo import upload_memo  # 延迟 import：无需 memo 时零依赖
                    try:
                        res.memo_note = upload_memo(page, row, memo_ctx, cfg, prefix)
                        res.memo_ok = True
                    except GoFreightStepError as e:
                        res.memo_ok = False
                        res.memo_note = f"{e.step}: {e.msg}"
                        print(f"    备忘录失败 @{e.step} {e.msg}（应付已成立，可 memo 子命令补传）")
            except GoFreightStepError as e:
                res.step, res.msg = e.step, e.msg
                print(f"  [{i}/{len(rows)}] {row.key} → 失败@{e.step} {e.msg}")
            except Exception as e:  # noqa: BLE001 — 单行意外崩溃不应终止整批
                res.step, res.msg = "unexpected", str(e)[:200]
                _shot(page, cfg, f"{prefix}_FAIL_unexpected")
                print(f"  [{i}/{len(rows)}] {row.key} → 意外异常 {str(e)[:120]}")
            results.append(res)
            try:
                ctx.storage_state(path=cfg.browser_state)  # 会话落盘，断点续跑
            except Exception:
                pass
            if on_result:
                on_result(res)
        browser.close()
    return results
