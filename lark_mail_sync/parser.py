# -*- coding: utf-8 -*-
"""confirm 邮件正文解析：TK 行（柜号/TK号/数量）与发票金额提取、按数量摊分。

正文样例（用户 2026-11-05 提供，空白/制表符分隔）：
    TSTU0000001        TK-26000001        1
    TSTU0000002        TK-26000002        5
    TSTU0000003        TK-26000003        1
    TSTU0000004        TK-26000004        5
第一列柜号不录入；金额在正文其余行（Total/Amount/合计 等关键词或唯一金额数字）。

2026-11-05 真实邮件实测两个关键形状：
- body_plain_text 可能整段是 **URL-safe base64**（含 -/_ 字符），需先解码；
- 解码后换行全部丢失（整封压成一行），列分隔是 NBSP(\\xa0)/em-space，
  故 TK 行解析不能依赖换行，按「TK 号 + 紧随独立整数=数量」全文匹配。

2026-12-08 新增：部分邮件正文没有 TK 行、TK 明细在 **Excel 附件**里
（parse_tk_rows_xlsx）——口径与正文一致（同 TK 数量累加、缺数量默认 1），
金额/税额/发票识别仍走正文与发票 PDF，Excel 只供 TK 行。
"""
from __future__ import annotations

import base64
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

CONFIRM_KEYWORD_DEFAULT = "confirm"

_TK = re.compile(r"TK[-\s]?(\d{4,})", re.IGNORECASE)
# TK 号之后：空白（含 NBSP/em-space，\s 均覆盖）或括号/冒号/逗号等分隔，再接独立整数=数量。
# 上限 4 位（2026-12-08 实踩）：三张发票挤一行时 TK 后紧跟的是下一张发票号
# （5 位数），当数量抓会写出 数量=发票号 的垃圾行
_QTY_AFTER = re.compile(r"[\s(（\[:：,，]+\s*(\d{1,4})(?!\d)")
_B64URL = re.compile(r"[A-Za-z0-9\-_]+={0,2}")
_MONEY = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})*\.\d{1,2}|\d+\.\d{1,2})(?![\d.])")
_AMOUNT_KEYWORD = re.compile(
    r"(?:total|amount|balance|due|invoice|grand\s*total|总计|合计|金额|总额)[^0-9\n]{0,30}"
    r"(\d{1,3}(?:,\d{3})*\.\d{1,2})", re.IGNORECASE)
_CURRENCY_PREFIX = re.compile(
    r"(?:CAD|USD|CNY|EUR|MXN|AUD|\$|¥|￥|€)\s*(\d{1,3}(?:,\d{3})*\.\d{1,2})", re.IGNORECASE)
_SUBJECT_PREFIX = re.compile(r"^\s*(?:(?:re|fw|fwd)\s*[:：]\s*)+", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")
_ANCHOR = re.compile(r'<a\b[^>]*?href="([^"]+)"[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)


def html_to_text(html: str) -> str:
    return _TAG.sub(" ", html or "").replace("&nbsp;", " ").replace("&amp;", "&")


def try_base64_decode(text: str) -> str:
    """Lark body_plain_text 整段 URL-safe base64 的场景（2026-11-05 真实邮件实测）。

    严格校验防止把普通英文误判成 base64：字符集须全匹配 + 严格 UTF-8 解码
    + 可打印率 ≥85%（普通文本按 base64 解出来的字节几乎不可能全过）。
    """
    s = re.sub(r"\s+", "", text or "")
    if len(s) < 24 or len(s) % 4 == 1 or not _B64URL.fullmatch(s):
        return text or ""
    try:
        decoded = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode("utf-8")
    except Exception:
        return text or ""
    if not decoded:
        return text or ""
    printable = sum(1 for ch in decoded if ch.isprintable() or ch in "\n\r\t")
    if printable / len(decoded) < 0.85:
        return text or ""
    return decoded


def body_text(message: dict) -> str:
    body = message.get("body_plain_text") or ""
    if body:
        body = try_base64_decode(body)
    if not body:
        body = html_to_text(message.get("body_html") or "")
    return body


def normalize_subject(subject: str) -> str:
    """去掉 Re:/Fw:/Fwd: 前缀（可叠加），用于同名邮件跨前缀匹配。

    2026-12-03 实踩：confirm 回复主题是「Re: Invoice 26101701 …」，
    带发票 PDF / QuickBooks 链接的转发是「Fw: Invoice 26101701 …」——
    主题全等匹配落空，表里落「同名邮件无附件」。去前缀后两族才对得上。
    """
    return _SUBJECT_PREFIX.sub("", (subject or "").strip()).strip()


def decoded_body_html(message: dict) -> str:
    """body_html 原文；整段 URL-safe base64 时先解码（2026-12-03 转发邮件实测）。

    与 body_plain_text 同一坑：Lark mail batch_get 返回的 body_html
    可能整段是 base64，不解码则所有 <a href> 全部不可见。
    """
    html = message.get("body_html") or ""
    if html:
        html = try_base64_decode(html)
    return html


def print_or_save_urls(message: dict) -> List[str]:
    """邮件 HTML 里锚文本含「Print or save」的链接（QuickBooks 发票页入口），
    按出现顺序去重。链接只存在于 HTML（纯文本正文没有），故须走 body_html。"""
    out: List[str] = []
    for href, inner in _ANCHOR.findall(decoded_body_html(message)):
        if re.search(r"print\s+or\s+save", _TAG.sub(" ", inner), re.IGNORECASE):
            if href not in out:
                out.append(href)
    return out


def is_confirm(subject: str, body: str = "",
               keyword: str = CONFIRM_KEYWORD_DEFAULT) -> bool:
    """主题或正文（解码后）含关键词即算（大小写不敏感）。

    真实结算邮件主题是「Fw: Invoice 1002 from …」不含 confirm，
    「Confirmed.」在正文首行——只查主题会整批漏掉（2026-11-05 实测）。
    """
    if not keyword:
        return False
    kw = keyword.lower()
    return kw in (subject or "").lower() or kw in (body or "").lower()


# ---------- confirm 拼写近似检测（2026-12-08：只告警，绝不自动处理） ----------

_WORD_TOKEN = re.compile(r"[a-zA-Z]{4,12}")


def _edit_distance_le_one(a: str, b: str) -> bool:
    """Damerau-Levenshtein 距离 ≤1（插入/删除/替换/相邻换位各算 1 步）。

    关键词都是 7 字符上下的小词，直接按长度分支比对，无需 DP 矩阵。
    """
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diff) <= 1:
            return True   # 全同 / 一次替换
        return (len(diff) == 2 and diff[1] == diff[0] + 1   # 相邻换位
                and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    if len(a) > len(b):
        a, b = b, a       # 统一成 b 比 a 多一个字符
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]   # 跳过多的那个字符后剩余一致


def confirm_typo_words(text: str,
                       keyword: str = CONFIRM_KEYWORD_DEFAULT) -> List[str]:
    """主题/正文里与关键词「编辑距离 ≤1」的疑似拼写错误词（去重保序）。

    2026-12-08 实踩：真实结算邮件正文写的是「comnfirm」（多打一个 m），
    is_confirm 落空 → 整封结算静默漏掉，靠人眼翻收件箱才发现。此函数只做
    **检测供告警**，调用方绝不据此自动按结算邮件处理（防止把碰巧含近似词
    的普通邮件误判成结算）。已含关键词本体的词（confirm/confirmed/
    confirmation…）不算——那是真命中，走 is_confirm 正常触发。
    仅适用拉丁字母关键词（CONFIRM_KEYWORD 配中文时恒返回空）。
    """
    kw = (keyword or "").strip().lower()
    if not kw or not kw.isascii():
        return []
    out: List[str] = []
    seen = set()
    for tok in _WORD_TOKEN.findall(text or ""):
        low = tok.lower()
        if kw in low or low in seen:
            continue
        seen.add(low)
        if _edit_distance_le_one(low, kw):
            out.append(low)
    return out


@dataclass
class ParsedEmail:
    tk_rows: List[Tuple[str, int]] = field(default_factory=list)   # [(TK号, 数量)] 同TK聚合
    tk_source: str = ""                # ""=正文 / "excel:<文件名>"=Excel 附件（2026-12-08）
    amount: Optional[float] = None
    amount_source: str = ""           # keyword / currency / unique / ""
    errors: List[str] = field(default_factory=list)


def parse_tk_rows(text: str) -> List[Tuple[str, int]]:
    """全文匹配 TK 号；其后紧随的独立整数=数量（默认 1）。

    真实正文常被压成一行、列分隔为 NBSP（2026-11-05 实测），不依赖换行；
    同一 TK 出现多次 → 数量累加（摊分口径按 TK 聚合）。
    """
    text = text or ""
    qty_by_tk: "dict[str, int]" = {}
    order: List[str] = []
    for m in _TK.finditer(text):
        tk = "TK-" + m.group(1)
        qm = _QTY_AFTER.match(text, m.end())
        qty = int(qm.group(1)) if qm else 1
        if qty <= 0:
            qty = 1
        if tk not in qty_by_tk:
            qty_by_tk[tk] = 0
            order.append(tk)
        qty_by_tk[tk] += qty
    return [(tk, qty_by_tk[tk]) for tk in order]


# ---------- Excel 附件 TK 行解析（2026-12-08：正文无 TK 行时从附件读取） ----------

EXCEL_EXTS = (".xlsx", ".xlsm", ".xls", ".csv")
# 表头识别（2026-12-08 真实附件实测定版）：
# - TK 列表头：TK号/TK/TK#/TK No./JOB#/JOB…（真实拆分明细的列名就是 JOB#）
# - 数量列表头：数量/件数/托数/板数/托盘/PCS/Pieces/Cartons/Pallets/Qty/Quantity
#   （真实拆分明细的数量列是「托数」= 托盘数，且在 TK 列左边——位置不参与判定）
_TK_HEADER = re.compile(r"(?i)^\s*(?:tk|job)\s*(?:号|nos?\.?|numbers?|#|ids?)?\s*$")
_QTY_HEADER = re.compile(
    r"(?i)^\s*(?:数量|件数|托数|板数|托盘数?|pcs\.?|pieces?|cartons?|pallets?|qty\.?|quantity)\s*$")


def is_excel_attachment(filename: str) -> bool:
    return (filename or "").lower().endswith(EXCEL_EXTS)


def _add_tk(qty_by_tk: Dict[str, int], order: List[str],
            tk: str, qty: Optional[int]) -> None:
    """与 parse_tk_rows 同口径：缺数量/非法数量按 1，同 TK 数量累加。"""
    if qty is None or qty <= 0:
        qty = 1
    if tk not in qty_by_tk:
        qty_by_tk[tk] = 0
        order.append(tk)
    qty_by_tk[tk] += qty


def _cell_text(v: Any) -> Tuple[str, Optional[int]]:
    """Excel 单元格 → (文本, 纯整数值)。

    布尔/日期时间跳过（防「TK 后紧跟日期」被误抓成数量）；
    Excel 数字单元格常见浮点存储（26000001.0），整数值归一成 int 文本。
    """
    if v is None or isinstance(v, bool):
        return "", None
    if isinstance(v, str):
        return v.strip(), None
    if isinstance(v, (int, float)):
        if isinstance(v, float):
            if not v.is_integer():
                return str(v), None
            v = int(v)
        return str(v), v
    return "", None   # datetime/date/timedelta 等


def _decode_text(content: bytes) -> str:
    """CSV 附件解码：utf-8-sig > gbk > 宽松 utf-8（Windows Excel 导出的 gbk 常见）。"""
    for enc in ("utf-8-sig", "gbk"):
        try:
            return content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return content.decode("utf-8", "replace")


def _xlsx_sheets(content: bytes) -> List[List[List[Tuple[str, Optional[int]]]]]:
    """xlsx 字节 → 每个 sheet 的行（行=单元格 (文本, 纯整数值) 列表）。

    data_only=True 取公式缓存值（Excel 另存的文件都有）；openpyxl 惰性导入——
    装机没装时只在真的遇到 Excel 附件才报错，不影响纯正文/PDF 流程。
    所有读取异常统一转成 ValueError（调用方只需捕获一类异常落异常报错列）。
    """
    import io
    try:
        from openpyxl import load_workbook
    except ImportError:
        raise ValueError("缺少 openpyxl，无法解析 Excel 附件（pip install \"openpyxl>=3.1\"）")
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as e:  # noqa: BLE001 — InvalidFileException/BadZipFile 统一转译
        raise ValueError(f"无法读取 Excel 文件：{e}")
    sheets: List[List[List[Tuple[str, Optional[int]]]]] = []
    try:
        for ws in wb.worksheets:
            rows: List[List[Tuple[str, Optional[int]]]] = []
            for row in ws.iter_rows(values_only=True):
                rows.append([_cell_text(v) for v in row])
            sheets.append(rows)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"读取工作表失败：{e}")
    finally:
        wb.close()
    return sheets


def _sheet_header_cols(rows: List[List[Tuple[str, Optional[int]]]]
                       ) -> Tuple[Optional[int], Optional[int]]:
    """前 10 行内找表头：返回 (TK号列下标, 数量列下标)，未找到为 None。"""
    tk_col = qty_col = None
    for r in rows[:10]:
        for i, (text, _) in enumerate(r):
            if not text:
                continue
            if tk_col is None and _TK_HEADER.match(text):
                tk_col = i
            if qty_col is None and _QTY_HEADER.match(text):
                qty_col = i
    return tk_col, qty_col


def _pure_qty(cell: Tuple[str, Optional[int]]) -> Optional[int]:
    """单元格是否纯数量整数（1~99999；TK 号 8 位、年份等更长数字不在此列）。"""
    v = cell[1]
    return v if v is not None and 1 <= v <= 99999 else None


def _qty_after_cell(r: List[Tuple[str, Optional[int]]], tk_cell: int,
                    tk_match_end: int) -> Optional[int]:
    """同单元格内紧跟 TK 的独立整数（与正文 parse_tk_rows 完全同款规则）。"""
    qm = _QTY_AFTER.match(r[tk_cell][0], tk_match_end)
    if not qm:
        return None
    q = int(qm.group(1))
    return q if q > 0 else None


def _row_qty(r: List[Tuple[str, Optional[int]]], tk_cell: int,
             qty_col: Optional[int]) -> int:
    """数量兜底：「数量」表头列 > TK 后首个纯整数单元格 > 1。

    数量列优先于位置兜底——防「TK号/发票号/数量」版式把发票号 31845 误抓成数量。
    """
    if qty_col is not None and qty_col != tk_cell:
        q = _pure_qty(r[qty_col] if qty_col < len(r) else ("", None))
        if q is not None:
            return q
    for cj in range(tk_cell + 1, len(r)):
        q = _pure_qty(r[cj])
        if q is not None:
            return q
    return 1


def parse_tk_rows_xlsx(content: bytes, filename: str = "") -> List[Tuple[str, int]]:
    """Excel/CSV 附件字节 → TK 行（口径与 parse_tk_rows 一致，同 TK 数量累加）。

    两级策略：
    1. 每行找带 TK 前缀的单元格（`TK-26000001`，与正文同正则，单元格内可多个）；
       数量：同单元格紧跟整数（正文同款，每个 TK 都认）> 行内兜底
       （「数量」表头列 > TK 后首个纯整数 > 1，仅行内首个 TK 适用）；
    2. 全簿都没有前缀 TK 时，按表头「TK号/TK No./TK#」列读裸数字
       （26000001 → TK-26000001；<4 位不当 TK，防序号/数量噪声）。
    CSV 走文本全量匹配（正文同款）；旧版 .xls 明确报错提示另存 .xlsx。
    """
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".csv":
        return parse_tk_rows(_decode_text(content))
    if ext == ".xls":
        raise ValueError("旧版 .xls 附件无法解析，请用 Excel 另存为 .xlsx 后重发")
    sheets = _xlsx_sheets(content)
    headers = [_sheet_header_cols(rows) for rows in sheets]

    qty_by_tk: Dict[str, int] = {}
    order: List[str] = []
    found_prefixed = False
    for rows, (_, qty_col) in zip(sheets, headers):
        for r in rows:
            tks = [(ci, m) for ci, (text, _) in enumerate(r) if text
                   for m in _TK.finditer(text)]
            if not tks:
                continue
            found_prefixed = True
            for n, (ci, m) in enumerate(tks):
                qty = _qty_after_cell(r, ci, m.end())
                if qty is None:
                    # 行内兜底只给首个 TK——同行第 2+ 个 TK 无法归属数量列，
                    # 按正文口径缺数量默认 1
                    qty = _row_qty(r, ci, qty_col) if n == 0 else 1
                _add_tk(qty_by_tk, order, "TK-" + m.group(1), qty)
    if found_prefixed:
        return [(tk, qty_by_tk[tk]) for tk in order]

    # 兜底：表头「TK号」列裸数字
    for rows, (tk_col, qty_col) in zip(sheets, headers):
        if tk_col is None:
            continue
        for r in rows:
            if tk_col >= len(r):
                continue
            text, v = r[tk_col]
            if not text or _TK_HEADER.match(text) or v is None or abs(v) < 1000:
                continue
            qty = None
            if qty_col is not None and qty_col != tk_col and qty_col < len(r):
                qty = _pure_qty(r[qty_col])
            if qty is None:  # 行内 TK 列以外首个纯整数（1~99999）
                qty = next((iv for cj, (_, iv) in enumerate(r)
                            if cj != tk_col and iv is not None and 1 <= iv <= 99999),
                           None)
            _add_tk(qty_by_tk, order, "TK-" + str(abs(v)), qty)
    return [(tk, qty_by_tk[tk]) for tk in order]


def _to_float(s: str) -> float:
    return float(s.replace(",", ""))


def parse_amount(text: str, tk_lines_included: bool = True) -> Tuple[Optional[float], str]:
    """金额提取三级策略：关键词行 > 货币符号前缀 > 全文唯一金额。"""
    text = text or ""
    m = _AMOUNT_KEYWORD.search(text)
    if m:
        return _to_float(m.group(1)), "keyword"
    m = _CURRENCY_PREFIX.search(text)
    if m:
        return _to_float(m.group(1)), "currency"
    moneys = {_to_float(x) for x in _MONEY.findall(text)}
    if len(moneys) == 1:
        return moneys.pop(), "unique"
    return None, ""


def parse_confirm_email(message: dict) -> ParsedEmail:
    text = body_text(message)
    result = ParsedEmail()
    result.tk_rows = parse_tk_rows(text)
    if not result.tk_rows:
        result.errors.append("未解析到TK行")
    result.amount, result.amount_source = parse_amount(text)
    if result.amount is None:
        result.errors.append("未识别发票金额")
    return result


def allocate(amount: float, tk_rows: List[Tuple[str, int]]) -> List[Tuple[str, int, float]]:
    """按数量摊分：round(2)，尾差补到数量最大的一行，保证 Σ摊分 == 发票金额。"""
    if not tk_rows:
        return []
    total_qty = sum(q for _, q in tk_rows)
    if total_qty <= 0:
        return [(tk, q, 0.0) for tk, q in tk_rows]
    out = [(tk, q, round(amount * q / total_qty, 2)) for tk, q in tk_rows]
    diff = round(amount - sum(a for _, _, a in out), 2)
    if diff:
        idx = max(range(len(out)), key=lambda i: out[i][1])
        out[idx] = (out[idx][0], out[idx][1], round(out[idx][2] + diff, 2))
    return out
