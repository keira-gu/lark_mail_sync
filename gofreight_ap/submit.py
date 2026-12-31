# -*- coding: utf-8 -*-
"""Playwright 提交端：把一条 ApRow 录进 GoFreight 建立应付（试点 pilot2 全量移植）。

每步失败即截图并抛 GoFreightStepError，批处理记下该行失败、继续下一行；
会话过期自动重登（约 15 分钟过期 + 单会话互踢，实测）。

2026-12-07 提速（两轮）：固定 sleep → 条件轮询（_poll / _poll_stable / _settle_load），
外加单元格编辑器就绪轮询、下拉面板重点击（_open_vendor_panel，替代表单盲等 2s）、
打字节奏收紧、验证页免重载、附件批量预取（挪出页面关键路径）。
语义不变性：条件早到早走；到顶/异常照常继续后续代码，与原固定 sleep 完全等价，
由既有读回校验与 _die 兜底接管。防双录预检、逐格读回、弹窗分支、单会话约束均未动。"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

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
    # 费用项映射（GOFREIGHT_FEE_ITEM_MAP，2026-12-31）：表内「费用项-结算手动提供」
    # （大写归一键）→ GoFreight 费用代码；空/未命中回退 fee_code（口径不变）。
    # 非空未命中的行在 plan 端拦下转人工，绝不拿默认代码盲提交
    fee_item_map: Dict[str, str] = field(default_factory=dict)
    shot_dir: str = "runtime-outputs/gofreight"
    browser_state: str = "runtime-outputs/gofreight/state.json"
    # 截图模式（2026-12-07）：always=每步留痕（现状默认，审计证据完整）；
    # fail=只留关键证据（FAIL_*/预检命中/重复弹窗/备忘录跳过），过程截图全免——
    # 每行省 ~5-7 张 PNG（约 0.5~2s/行）
    shot_mode: str = "always"
    # 会话锁等待上限（秒）：None=用环境变量 GOFREIGHT_LOCK_WAIT_SECONDS，再默认 1800。
    # .env 只进 raw 字典不进 os.environ，所以该配置必须经 GfConfig 接线才生效
    lock_wait_seconds: Optional[float] = None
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


def parse_fee_item_map(raw: str) -> Dict[str, str]:
    """GOFREIGHT_FEE_ITEM_MAP 值 → {费用项(大写归一): GoFreight费用代码}。

    JSON 形如 {"CUSTOMS SERVICE": "CC01", "Drayage Fee": "DR01"}；
    键统一大写（表内手填大小写/空格不敏感，如「Drayage fee」「CUSTOMS  SERVICE」），
    值纯代码（费用名称由 GoFreight 选码后自动带出）。空串/未配 → 空映射（原行为）。"""
    raw = (raw or "").strip()
    if not raw:
        return {}
    d = json.loads(raw)
    if not isinstance(d, dict):
        raise ValueError("GOFREIGHT_FEE_ITEM_MAP 必须是 {费用项: GoFreight费用代码} JSON")
    out: Dict[str, str] = {}
    for k, v in d.items():
        key, code = " ".join(str(k).upper().split()), str(v).strip()
        if not key or not code:
            raise ValueError(f"费用项映射不完整：{k!r} → {v!r}")
        out[key] = code
    return out


def mapped_fee_code(row: ApRow, cfg: GfConfig) -> str:
    """无税主费用行的费用代码：表内「费用项-结算手动提供」命中映射用映射代码；
    留空或未命中 → GOFREIGHT_FEE_CODE 兜底（未命中行已被 plan 拦下，到不了这里）。"""
    return cfg.fee_item_map.get(" ".join(row.fee_item.upper().split()), cfg.fee_code)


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


# fail 模式下仍必须保留的关键证据后缀（防重/弹窗/跳过的留痕，一张都不能省）
_KEEP_SHOT_SUFFIXES = ("_00_precheck_exists", "_04_dup_confirm", "_04_mbl_dup",
                       "memo_skip")


def _keep_shot(name: str) -> bool:
    """fail 模式下该截图要不要留：FAIL_* 全留 + 关键证据后缀全留，其余过程截图免。"""
    return ("FAIL_" in name) or name.endswith(_KEEP_SHOT_SUFFIXES)


def _shot(page, cfg: GfConfig, name: str) -> str:
    if cfg.shot_mode == "fail" and not _keep_shot(name):
        return f"{name}.png"   # 未实拍也返回名，日志/返回值口径不变
    path = _shot_dir(cfg) / f"{name}.png"
    try:
        page.screenshot(path=str(path), full_page=False)
    except Exception:
        pass
    return path.name


def _die(page, cfg: GfConfig, step: str, msg: str = "") -> None:
    _shot(page, cfg, f"FAIL_{step}")
    raise GoFreightStepError(step, msg)


def _poll(page, cond, cap_ms: int, interval_ms: int = 300) -> bool:
    """轮询 cond() 直到为真或封顶（替代固定 sleep）：条件早到早走；到顶/异常照常
    继续后续代码——与原固定 sleep 完全等价，由既有读回校验/失败兜底接管。
    cond 抛异常（导航/渲染瞬间读不到）视作未就绪，下一轮再试。"""
    deadline = time.monotonic() + cap_ms / 1000.0
    while True:
        try:
            ok = bool(cond())
        except Exception:  # noqa: BLE001 — 瞬时异常≠失败，等下一轮
            ok = False
        if ok:
            return True
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(interval_ms)


def _poll_stable(page, read, cap_ms: int, interval_ms: int = 300, accept=None):
    """轮询 read() 直到连续两次读数一致且 accept 通过，或封顶；返回最后一次读数。
    accept 默认恒真；供应商候选列表用 accept=非空——防空列表「稳定」提前返回
    （搜索结果未到时连读两次空也会被误判就绪，等于提前放弃）。"""
    if accept is None:
        accept = lambda v: True  # noqa: E731
    deadline = time.monotonic() + cap_ms / 1000.0
    last = None
    while True:
        try:
            cur = read()
        except Exception:  # noqa: BLE001
            cur = None
        if cur is not None and cur == last and accept(cur):
            return cur
        last = cur
        if time.monotonic() >= deadline:
            return cur if cur is not None else []
        page.wait_for_timeout(interval_ms)


def _open_vendor_panel(page, cap_ms: int = 2500) -> bool:
    """点开供应商下拉直到面板可见。表单刚渲染的几百 ms 内点击会静默失效——
    用「点击→轮询面板→重点击」替代盲等（比固定 sleep 更快也更稳）。
    ng-select 关闭后面板节点可能留在 DOM（隐藏），一律按 :visible 判断。"""
    panel = page.locator(".ng-dropdown-panel:visible")
    if _poll(page, lambda: panel.count() > 0, 200, 80):
        return True
    deadline = time.monotonic() + cap_ms / 1000.0
    while True:
        try:
            page.locator(".ng-select-container").first.click()
        except Exception:  # noqa: BLE001 — 未就绪时点击可能落空，重试
            pass
        if _poll(page, lambda: panel.count() > 0, 700, 100):
            return True
        if time.monotonic() >= deadline:
            return False


def _settle_load(page, cap_ms: int = 6000) -> None:
    """等网络静默（networkidle）替代盲等固定时长：页面 XHR 常在 2~4s 就绪，
    早静默早走；长轮询/超时按「到顶」处理，与原固定 sleep 等价，后续校验兜底。"""
    try:
        page.wait_for_load_state("networkidle", timeout=cap_ms)
    except Exception:  # noqa: BLE001 — 到顶/永静不下来都照常继续
        pass


# ---------- GoFreight 全机会话锁（单会话互踢 → 同账号排队串行） ----------

_LOCK_WAIT_ENV = "GOFREIGHT_LOCK_WAIT_SECONDS"


def _try_lock(fh) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fh) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


def _lock_path(cfg: "GfConfig") -> Path:
    """锁名按 (服务器, 账号) 分键：同账号全机互斥；将来第二账号天然并行不排队。"""
    host = urlparse(cfg.base_url).hostname or "gofreight"
    user = (cfg.user or "anon").replace(":", "_").replace(os.sep, "_")
    return Path(tempfile.gettempdir()) / f"gf_session_{host}_{user}.lock"


@contextlib.contextmanager
def gf_session_lock(cfg: "GfConfig", wait_seconds: Optional[float] = None):
    """同账号 GoFreight 浏览器会话全机互斥（老链/新 watch/对账 cardispatch 都过这里）。

    互踢机制：服务端同账号只保一个活会话，两个进程各自 state.json 交替登录
    会把对方踢下线、被迫轮流重登（每轮 +11s 且易翻车成登录失败）。
    本锁把「同一账号的浏览器会话」全机排队串行化：
    - 锁空闲 → 立刻拿到，零开销；
    - 锁被占 → 排队等（打印提示），等不到超时抛错**绝不硬闯**——
      硬闯=互踢，两边轮流重登比排队更慢；
    - 进程崩溃 OS 自动释放（msvcrt/fcntl 语义），无陈锁文件问题。
    等待上限默认 1800s，环境变量 GOFREIGHT_LOCK_WAIT_SECONDS 可调。"""
    if wait_seconds is None:
        wait_seconds = cfg.lock_wait_seconds
    if wait_seconds is None:
        try:
            wait_seconds = float(os.environ.get(_LOCK_WAIT_ENV, "1800"))
        except ValueError:
            wait_seconds = 1800.0
    path = _lock_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        deadline = time.monotonic() + max(float(wait_seconds), 0.0)
        printed = False
        while True:
            if _try_lock(fh):
                break
            if not printed:
                print(f"    GoFreight 会话锁被占用（{path.name}），排队等待…")
                printed = True
            if time.monotonic() >= deadline:
                raise GoFreightStepError(
                    "session_lock",
                    f"等锁超时 {wait_seconds:.0f}s：另一 GoFreight 批次未结束"
                    f"（调整 {_LOCK_WAIT_ENV} 或错峰运行）")
            time.sleep(1.0)
        try:
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
            yield
        finally:
            _unlock(fh)
    finally:
        fh.close()


def fee_lines(row: ApRow, cfg: GfConfig) -> List[Tuple[float, str, str]]:
    """费用行清单 [(金额, 费用代码, 费用名称)]（用户口径 2026-12-04；2026-12-31
    主费用行改按表内「费用项-结算手动提供」映射选码）：

    - 无税：[(摊分金额, mapped_fee_code(row), "")]
    - 带税（税额>0）：两行——不含税金额 ×mapped_fee_code(row)、
      税额 ×GOFREIGHT_TAX_FEE_CODE（费用描述=费用名称）
    费用项留空/未配映射时 mapped_fee_code=GOFREIGHT_FEE_CODE（原行为不变）。
    金额 ≤0 的部分跳过（某侧为 0 时少录一行，避免 0 价费用行过不了校验）。"""
    if row.tax_amount > 0:
        parts = [(row.net_amount, mapped_fee_code(row, cfg), ""),
                 (row.tax_amount, cfg.tax_fee_code, cfg.tax_fee_name)]
    else:
        parts = [(row.amount, mapped_fee_code(row, cfg), "")]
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
    _poll(page, lambda: page.locator("input[name='username']").count() > 0, 3000, 200)
    page.fill("input[name='username']", cfg.user)
    page.fill("input[name='password']", cfg.password)
    page.wait_for_timeout(500)
    page.keyboard.press("Enter")
    _poll(page, lambda: "/login/" not in page.url, 8000, 500)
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
    _poll(page, lambda: inp.first.input_value() == value, 800, 150)
    if inp.first.input_value() != value:
        _die(page, cfg, f"date_{field_name}",
             f"填入={inp.first.input_value()!r} 期望={value!r}")


def _vendor_option_texts(page, term: str) -> List[str]:
    """打开供应商下拉 → 输入搜索词 → 读候选文本列表 → 清词收起（不点选）。"""
    _open_vendor_panel(page)
    page.keyboard.type(term, delay=45)
    texts = _poll_stable(
        page,
        lambda: [t.strip() for t in page.locator(".ng-option").all_inner_texts() if t.strip()],
        3000, 300, accept=lambda ts: len(ts) > 0)
    for _ in range(len(term)):
        page.keyboard.press("Backspace")
    page.keyboard.press("Escape")
    _poll(page, lambda: page.locator(".ng-dropdown-panel:visible").count() == 0, 600, 150)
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
        _poll(page, lambda: rows.count() > n, 2500, 250)
    if not rows.count() > n:
        _die(page, cfg, f"{prefix}_add_row", f"三次尝试加第 {n + 1} 条费用行均失败")


def _fill_fee_row(page, cfg: GfConfig, prefix: str, r, n: int, idx: Dict[str, int],
                  fee_code: str, fee_name: str, currency: str, amount: float) -> None:
    """填第 n 条费用行：费用代码 → 费用描述 → 币种 → 数量 1 × 单价=amount，逐格验证。

    带税发票 n=0/1 分别是不含税行（GOFREIGHT_FEE_CODE）与税额行
    （GOFREIGHT_TAX_FEE_CODE，费用描述=费用名称，用户口径 2026-12-04）。
    截图命名：首行保持旧名（_02_fee/_03_row），第 2 行起带序号（_02_fee2/_03_row2）。"""
    tag = "" if n == 0 else f"{n + 1}"
    fee_cell = r.locator(".ui-grid-cell").nth(idx["fee"])
    fee_cell.click()
    _poll(page, lambda: fee_cell.locator("input").count() > 0, 1000, 150)
    page.keyboard.type(fee_code, delay=25)
    # 候选挂在 body 层（ui-select appendToBody），全局找
    hit = page.locator(f".ui-select-choices-row:has-text('{fee_code}'), "
                       f".ui-select-highlight:has-text('{fee_code}')")
    _poll(page, lambda: hit.count() > 0, 2500, 250)
    if not hit.count():
        _die(page, cfg, f"{prefix}_fee_pick{tag}", f"费用代码 {fee_code} 无候选")
    hit.first.click()
    _poll(page, lambda: page.locator(".ui-select-choices-row:visible").count() == 0, 1000, 200)
    fee_txt = r.locator(".ui-grid-cell").nth(idx["fee"]).inner_text().strip()
    if fee_code not in fee_txt.upper():
        _die(page, cfg, f"{prefix}_fee_check{tag}", f"费用代码格={fee_txt!r}")
    _shot(page, cfg, f"{prefix}_02_fee{tag}")

    # 费用描述（2026-12-04 用户口径：税额行费用描述=费用名称）。选码后系统自动
    # 带出费用名称（实测截图证实：费用代码格显示「代码: 名称」，描述列同步带出）；空/对不上时
    # 手工补填并回读验证。fee_name 为空（无税行/管理员只配了代码）则不动这列。
    if fee_name and idx.get("desc", -1) >= 0:
        desc_cell = r.locator(".ui-grid-cell").nth(idx["desc"])
        # 系统选码后自动带出费用名称：等到带出（封顶 600ms）再决定要不要手工补
        _poll(page, lambda: fee_name.upper() in desc_cell.inner_text().strip().upper(),
              600, 150)
        desc_txt = desc_cell.inner_text().strip()
        if fee_name.upper() not in desc_txt.upper():
            desc_cell.click()
            _poll(page, lambda: desc_cell.locator("input").count() > 0, 600, 150)
            page.keyboard.press("Control+a")
            page.keyboard.type(fee_name, delay=25)
            page.keyboard.press("Enter")
            _poll(page,
                  lambda: fee_name.upper() in desc_cell.inner_text().strip().upper(),
                  800, 150)
            desc_txt = desc_cell.inner_text().strip()
            if fee_name.upper() not in desc_txt.upper():
                _die(page, cfg, f"{prefix}_desc{tag}",
                     f"费用描述格={desc_txt!r} 期望含 {fee_name!r}")

    # 币种（行内原生 select；选项序号按行定位）
    r.locator(".ui-grid-cell").nth(idx["cur"]).click()
    cur_cell = r.locator(".ui-grid-cell").nth(idx["cur"])
    _poll(page, lambda: cur_cell.locator("select").count() > 0, 800, 200)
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
    # 原此处盲等 600ms：原生 select 同步设置，后续单元格各自的就绪轮询已覆盖节奏

    # 数量 1 × 单价 = 金额（口径：金额自动算）
    price = f"{amount:.2f}"
    qty_cell = r.locator(".ui-grid-cell").nth(idx["qty"])
    qty_cell.click()
    _poll(page, lambda: qty_cell.locator("input").count() > 0, 600, 150)
    page.keyboard.press("Control+a")
    page.keyboard.type("1", delay=20)
    page.keyboard.press("Enter")
    price_cell = r.locator(".ui-grid-cell").nth(idx["price"])
    price_cell.click()
    _poll(page, lambda: price_cell.locator("input").count() > 0, 600, 150)
    page.keyboard.press("Control+a")
    page.keyboard.type(price, delay=25)
    page.keyboard.press("Enter")
    amt_loc = r.locator(".ui-grid-cell").nth(idx["amt"])

    def _amt_ready() -> bool:   # noqa: E306 — 金额格到期望值即收口，到顶仍走下方原校验
        try:
            return abs(float(amt_loc.inner_text().strip().replace(",", "")) - amount) <= 0.005
        except Exception:  # noqa: BLE001 — 渲染中读不出数字视作未就绪
            return False

    _poll(page, _amt_ready, 1000, 200)
    amt_txt = amt_loc.inner_text().strip()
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
    费用行口径：数量 1 × 单价；主费用行按表内「费用项-结算手动提供」映射选码
    （GOFREIGHT_FEE_ITEM_MAP，留空/未命中回退 GOFREIGHT_FEE_CODE）；带税（税额>0）
    录两行——不含税金额 ×映射代码、税额 ×GOFREIGHT_TAX_FEE_CODE（费用描述=费用名称，
    2026-12-04 用户口径）。"""
    mmdd = lambda d: d.strftime("%m-%d-%Y")  # noqa: E731 — 表单格式 MM-DD-YYYY
    url = (f"{cfg.base_url}/accounting/invoice/entry?mbl={row.tk}&type=B"
           f"&next=/truck/shipment/accounting/{row.tk}")
    # 预检：先看该 TK 会计页是否已有同发票号（专人手工已录→跳过防双录，记账本）。
    # 发票号同时搜「去 INV- 前缀」形态（专人常不带前缀录入，只搜原样会漏），
    # 且要求供应商名首词同行命中，避免纯数字发票号误撞其他数字。
    acct = f"{cfg.base_url}/truck/shipment/accounting/{row.tk}/"
    _ensure_logged_in(page, cfg, acct)
    _settle_load(page, 6000)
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
    # 原此处盲等 2s 等 Angular 水合——改由 _open_vendor_panel 的重点击兜住：
    # 点早了面板不出现会自动重点击，不再需要无差别睡等

    # 供应商（ng-select 服务端搜索：只能打无空格短词）
    if vendor is None:
        vendor = _auto_resolve_vendor(page, row, cfg, prefix, vendor_cache)
    _open_vendor_panel(page)
    vopt = page.locator(f".ng-option:has-text('{vendor['code']}')")
    for attempt in range(3):
        page.keyboard.type(vendor["search"], delay=45)
        if _poll(page, lambda: vopt.count() > 0, 2500, 250):
            page.wait_for_timeout(250)   # 候选稳一拍再点，防点到刷新中的行
            break
        for _ in range(len(vendor["search"])):
            page.keyboard.press("Backspace")
        page.wait_for_timeout(500)
    if not vopt.count():
        _die(page, cfg, f"{prefix}_vendor", f"搜不到 {vendor['code']}（候选列表）")
    vopt.first.click()
    # 原盲等 800ms：改等日期字段可编辑（选完供应商表单就绪的信号），早到早走
    post_date_inp = page.locator("input[name='post_date']")
    _poll(page, lambda: post_date_inp.count() > 0 and post_date_inp.first.is_enabled(),
          800, 150)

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
    rows = page.locator("invoice-entry-freight-ap .ui-grid-row")
    cols_js = """() => {
        const hs = document.querySelectorAll('invoice-entry-freight-ap .ui-grid-header-cell');
        return [...hs].map(h => (h.innerText || '').trim().replace(/\\s+/g, ' '));
    }"""
    _poll(page, lambda: page.evaluate(cols_js) != [], 800, 150)
    cols = page.evaluate(cols_js)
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
    for _ in range(40):  # 最多 ~20s（500ms 粒度，原 10×2s）
        page.wait_for_timeout(500)
        if "/accounting/invoice/entry" not in page.url:
            saved = True
            break
        try:
            body = page.inner_text("body")
        except Exception:  # noqa: BLE001 — 保存跳转瞬间 context 销毁，下一轮再读
            continue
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
    acct_tail = f"/truck/shipment/accounting/{row.tk}"
    if acct_tail not in page.url:
        # 保存跳转（表单 next= 参数）通常已落在会计页——免一次整页重载
        page.goto(f"{cfg.base_url}{acct_tail}/",
                  wait_until="domcontentloaded", timeout=45000)
    _settle_load(page, 6000)
    _shot(page, cfg, f"{prefix}_05_verify")
    if not _poll(page, lambda: row.invoice_no in page.inner_text("body"), 4000, 500):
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

    # 附件预取：Lark 下载挪出页面关键路径（上传时缓存秒回）；预取失败不拦应付，
    # 上传时自然重试并按原口径暴露错误
    if memo_ctx is not None:
        from .memo import download_invoice_files
        for row in rows:
            if row.invoice_files:
                try:
                    download_invoice_files(memo_ctx.client, memo_ctx.cfg, row,
                                           memo_ctx.att_dir)
                except Exception as e:  # noqa: BLE001 — 预取是优化，失败不阻主链
                    print(f"    附件预取失败（上传时重试）：{str(e)[:80]}")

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
