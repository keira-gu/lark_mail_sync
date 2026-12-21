# -*- coding: utf-8 -*-
"""发票 PDF 信息识别（2026-11-05 按真实发票定版；12-02 增补清关服务商版式（I/S 类型后缀））。

已验证的四种版式：
- A B C Logistics / Northline（表格式）：
    抬头首行=服务商；BILL TO 下一行=我司；`INVOICE 1001`=发票号；
    `DATE 10/01/2026`=开票日期（北美 MM/DD）；`DUE DATE 11/04/2026`=到期；
    `CURRENCY\\nCAD` 或 `BALANCE DUE CAD 185.00`=币种
- Bluegate Transport：`Invoice No. INV-100001`、ISO 日期 `2026-10-23`、
    `Balance Due $375.00 CAD`（币种在金额后）
- 清关服务商版式（2026-12-02 真票定版，夹具已脱敏）：
    `INVOICE 17900 I`=发票号带类型后缀（I/S，空格分隔）；`DATE 06/11/2026`
    为 DD/MM（TERMS Net 10 自洽验证：06/11+10天=16/11=DUE DATE）；
    费用行 `ENTRY FEE {报关单号}`；后缀映射：I→CUSTOMS SERVICE、S→DUTY
- CANEXS（QuickBooks，2026-12-21 实票定版，夹具已脱敏）：收款说明块压在
    最顶——首行 `E-Transfer: 邮箱` 是付款方式，公司名在其下
    `Company name: CANEXS Supply Chain Inc.` 行；vendor 跳过付款噪声行、
    剥「Company name:」前缀（服务商名称=首个非空行的特例，见提取处注释）

主题优先（2026-12-21 用户拍板）：QuickBooks 发票邮件主题固定带
`… Invoice <编号> from <公司名>`，主题命中该形状时服务商直接取 from 后
原文（`subject_vendor()`，sync 侧接线）；主题没有 from 才回退 PDF 首行逻辑。

日期歧义处理：DATE 与 DUE DATE 同时存在且两种格式都合法时，取
「due>=date 且间隔 ≤60 天」的解释（Net 10/30 条款自洽）；
单日期或两格式均满足时维持 MM/DD 优先，月>12 才回退 DD/MM
（Northline 18/10/2026、清关版式 06/11→16/11 实测为 DD/MM）。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

_CURRENCIES = r"CAD|USD|CNY|EUR|MXN|AUD|GBP|JPY"

_RE_INVOICE_NO = re.compile(
    r"(?i)invoice\s*(?:no\.?|number|#)?\s*[:\-]?\s*((?:[A-Z]+-)?\d[\dA-Z\-]*)")
# 清关版式：`INVOICE 17900 I`——数字 + 空格 + 单个大写类型字母（I/S）
_RE_INVOICE_NO_TYPED = re.compile(
    r"(?i)invoice\s*(?:no\.?|number|#)?\s*[:\-]?\s*(\d+)\s+([A-Z])(?![A-Z])")
# 发票号类型后缀 → 费用项（用户口径 2026-12-02）
_SUFFIX_FEE_ITEM = {"I": "CUSTOMS SERVICE", "S": "DUTY"}
_RE_CURRENCY_BLOCK = re.compile(r"(?i)currency\s*[:\-]?\s*(" + _CURRENCIES + r")")
_RE_CURRENCY_BEFORE = re.compile(
    r"(?i)(?:balance\s*due|total|grand\s*total|amount\s*due|please\s*pay\s*this\s*amount)\s*[:\-]?\s*(" + _CURRENCIES + r")\s*\$?\s*[\d,]+")
# STARCO 海运发票版式（2026-12-04 实踩）：金额块与币种码远距分离——
# `TOTAL DUE … 3899.31 … USD`（币种单独成行，跨多行远离金额）。
# 兜底：全文只有一种币种码出现≥2 次且存在金额行时，取该币种。
_RE_CURRENCY_ONLY = re.compile(r"(?i)\b(" + _CURRENCIES + r")\b")
_RE_CURRENCY_AFTER = re.compile(
    r"(?i)\$?\s*\d[\d,]*\.\d{2}\s*(" + _CURRENCIES + r")")
_RE_DUE_DATE = re.compile(
    r"(?i)due\s*date\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})")
_RE_ISSUE_DATE = re.compile(
    r"(?i)(?<!due )(?<!due:)(?:invoice\s*)?date\s*[:\-]?\s*"
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4})")
_RE_BALANCE = re.compile(r"(?i)balance\s*due[^\d\n]{0,20}(\d[\d,]*\.\d{2})")
_RE_TOTAL_AMT = re.compile(r"(?i)total[^\d\n]{0,20}(\d[\d,]*\.\d{2})")
# STARCO 版式金额：标签行（TOTAL DUE/PLEASE PAY THIS AMOUNT）与金额块远距分离
# （中间隔银行信息）。锚定 REMARK 行——金额紧跟其后（REMARK：\n0.00\n3899.31\n3899.31）。
# 用行级逻辑而非单条正则（\s* 回溯在多行块上行为诡异，实测二分定位无果）。
_MONEY_LINE = re.compile(r"^\s*([1-9]\d{0,2}(?:,\d{3})*|[1-9]\d*)\.\d{2}\s*$")
# 整段（含小数）捕获版：REMARK 后金额行取完整 "3899.31" 形态
_MONEY_LINE_FULL = re.compile(r"^\s*([1-9]\d{0,2}(?:,\d{3})*\.\d{2}|[1-9]\d*\.\d{2})\s*$")
# 税行（2026-12-04 用户口径：多维表新增 税名/税额/不含税金额，GoFreight 录两行）。
# 真票两种形态：正文行 `GST @ 5% 3.75` 与 TAX SUMMARY 块 `RATE TAX NET` 下
# `GST @ 5% 3.75 75.00`（第 2 个金额是 NET）——一律取税率后首个金额=税额；
# 正文与汇总块重复出现按 (税名, 税率) 去重取首个，多种税并存则相加。
# 注册号行 `GST/HST No. 848688115` / `GST/HST Registration No.: …` 无 x% 不命中。
_RE_TAX_LINE = re.compile(
    r"(?i)\b(GST|HST|PST|QST|RST|VAT|SALES\s*TAX)"
    r"\s*[@(]?\s*(\d+(?:\.\d+)?)\s*%\s*\)?\s*([\d,]+\.\d{2})")
# 服务商首行的付款噪声形状（2026-12-21 CANEXS 实票实踩，72 行误抓）：
# QuickBooks 模板把收款说明块压在最顶，pypdf 首行抽到的是付款方式不是公司名
# ——「E-Transfer: 邮箱」顺延跳过；「Company name:」前缀剥掉取干净公司名。
# 只作用于首行选取（中后段同类行不动），不识别 e-Transfer 时行为与旧版一致。
_RE_VENDOR_PAY_NOISE = re.compile(r"(?i)^e-?transfer\s*[:：]")
_RE_VENDOR_PREFIX = re.compile(r"(?i)^company\s*name\s*[:：]\s*")
# 主题供应商（2026-12-21 用户拍板）：「… Invoice <编号> from <公司名>」形状
# 直接取 from 后原文；不锚定编号（Revised Invoice 4838 from … 也要命中）
_RE_SUBJECT_VENDOR = re.compile(r"(?i)\binvoice\b.*?\bfrom\s+(.{2,})$")


def subject_vendor(subject: str) -> Optional[str]:
    """主题「Invoice … from X」→ X（原文原样）；没有 from 形状 → None。

    供 sync 侧优先于 PDF 首行逻辑使用：主题里的公司名是 QuickBooks
    开票方账户名，比 PDF 首行更权威（CANEXS 72 行误抓的根治口径）。
    """
    if not subject:
        return None
    m = _RE_SUBJECT_VENDOR.search(subject.strip())
    if not m:
        return None
    name = m.group(1).strip()
    return name or None


def _remark_amount(text: str) -> Optional[str]:
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if re.match(r"(?i)^\s*remark\s*[:：]?\s*$", ln.strip() + " "):
            for j in range(i + 1, min(i + 4, len(lines))):
                m = _MONEY_LINE_FULL.match(lines[j])
                if m:
                    return m.group(1)
            break
    return None
# Canadian Boys Transport 版式（2026-12-03 表内存量 6 票实测定版）：
# - 标签与值分行：`Invoice\nDate\n11/21/2026\nInvoice #\n31845`（发票号靠
#   \s 含 \n 恰好命中现有规则；开票日期单 Date 标签取不到）；
# - 无 Balance Due/Total 金额行，只有表格行 `… 640.00  640.00` 和
#   全文最后一行币种前缀总额 `CAD 640.00`。
# 金额兜底：取全文最后一个「币种码+金额」形态（与表格行数字区分：
# 币种前缀只在总额行出现）。
_RE_CURRENCY_TAIL = re.compile(
    r"(?i)(" + _CURRENCIES + r")\s*\$?\s*(\d[\d,]*\.\d{2})(?![\d.])(?!.*(?:balance\s*due|total|grand\s*total|amount\s*due))",
    re.DOTALL)
# 开票日期兜底：独立 Date 标签行，下一行是日期值（排除 Due Date 行）
_RE_DATE_LABEL_LINE = re.compile(
    r"(?im)^\s*date\s*$\n\s*(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})\s*$")
# QuickBooks 两页发票（如 Invoice 1006）无 CURRENCY 块、尾款只有 $ 符号；
# $ + 加拿大税务信号（GST/HST）→ CAD，避免币种列空白
_RE_DOLLAR_AMOUNT = re.compile(r"\$\s*\d[\d,]*\.\d{2}")
_RE_CA_SIGNAL = re.compile(r"(?i)GST/HST\s*Registration|GST\s*@|HST\s*@|\bCANADA\b")
_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%m/%d/%y", "%d/%m/%y")
_DATE_FORMATS_MMDD = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y")
_DATE_FORMATS_DDMM = ("%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y")


def _parse_date(token: str) -> Optional[str]:
    """→ 'YYYY-MM-DD'；北美 MM/DD 优先，月>12 回退 DD/MM。"""
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(token, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _parse_date_pair(issue: str, due: str) -> tuple:
    """DATE 与 DUE DATE 同在时的整体消歧（2026-12-02 清关版式 06/11→16/11 实踩）。

    两族（MM/DD、DD/MM）都能解释两个日期时，选 due>=date 且间隔 ≤60 天的
    （Net 10/30 条款自洽）；两族都不自然 → 回退单 token 规则。
    """
    def _try(formats):
        d1 = d2 = None
        for f in formats:  # 同族格式须同时解释两个日期
            try:
                d1 = datetime.strptime(issue, f)
                d2 = datetime.strptime(due, f)
                break
            except ValueError:
                continue
        if d1 is None or d2 is None:
            return None
        delta = (d2 - d1).days
        if 0 <= delta <= 60:
            return d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d")
        return None

    for fam in (_DATE_FORMATS_MMDD, _DATE_FORMATS_DDMM):
        got = _try(fam)
        if got:
            return got
    return _parse_date(issue), _parse_date(due)


def date_to_ms(iso: str) -> Optional[int]:
    """ISO 日期 → UTC 零点毫秒（bitable 日期字段，避免时区偏移跨日）。"""
    try:
        return int(datetime.strptime(iso, "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp() * 1000)
    except ValueError:
        return None


def _clean_company(name: str) -> str:
    """公司名归一：合并单字母序列（A B C Logistics → ABC Logistics）。

    发票排版常把缩写拆成单字母空格隔开，录入时合并成一个词；
    其余多余空白压缩为单空格。
    """
    tokens = [t for t in re.split(r"\s+", (name or "").strip()) if t]
    merged: list = []
    run = ""
    for t in tokens:
        if len(t) == 1 and t.isalpha():
            run += t
        else:
            if run:
                merged.append(run)
                run = ""
            merged.append(t)
    if run:
        merged.append(run)
    return " ".join(merged)


def parse_invoice_text(text: str) -> Dict[str, str]:
    """从发票全文提取：服务商/我司/发票号/币种/开票日期/到期日期（ISO）。"""
    info: Dict[str, str] = {}
    if not text:
        return info
    lines = (text or "").splitlines()

    # 服务商名称：首个非空行（跳过页码行）。
    # CANEXS 版式特例（2026-12-21 实票）：首行是「E-Transfer: …」付款噪声时
    # 顺延到首个真实行；「Company name:」前缀剥掉（真票：E-Transfer 行下一条
    # 就是 Company name: CANEXS Supply Chain Inc.，剥前缀=干净公司名）
    for line in lines:
        s = line.strip()
        if not s or re.match(r"(?i)^page\s+\d+", s):
            continue
        if _RE_VENDOR_PAY_NOISE.match(s):
            continue
        s = _RE_VENDOR_PREFIX.sub("", s, count=1).strip()
        if not s:
            continue
        info["vendor"] = _clean_company(s)
        break

    # 我司名称：BILL TO / INVOICE TO 标签的下一非空行。
    # 行中标签也认（TQL 版式 2026-12-04 实踩：标签被 pypdf 拼到行程行尾部
    # 「…(CALGARY, AB) (11/09/2026)Bill To:」）；Canadian Boys 是 Invoice To。
    for i, line in enumerate(lines):
        if re.search(r"(?i)(bill\s*to|invoice\s*to)\s*[:：]?\s*$", line.strip()) \
                or re.match(r"(?i)^(bill\s*to|invoice\s*to)\b", line.strip()):
            for j in range(i + 1, min(i + 4, len(lines))):
                s = lines[j].strip()
                if s:
                    info["our_company"] = _clean_company(s)
                    break
            break

    # 发票号：清关版式（数字+类型字母）优先——后缀是发票号一部分，
    # 且携带费用项映射（I→CUSTOMS SERVICE / S→DUTY）
    m = _RE_INVOICE_NO_TYPED.search(text)
    if m:
        suffix = m.group(2).upper()
        info["invoice_no"] = f"{m.group(1)} {suffix}"
        if suffix in _SUFFIX_FEE_ITEM:
            info["fee_item"] = _SUFFIX_FEE_ITEM[suffix]
    else:
        m = _RE_INVOICE_NO.search(text)
        if m:
            info["invoice_no"] = m.group(1).rstrip("-")

    m_due = _RE_DUE_DATE.search(text)
    issue_raw = ""
    for m in _RE_ISSUE_DATE.finditer(text):  # 开票日期须排除 DUE DATE（负向后顾）
        issue_raw = m.group(1)
        if _parse_date(issue_raw):
            break
        issue_raw = ""
    if m_due and issue_raw:
        # 同在 → 间隔消歧（清关版式 06/11→16/11 DD/MM 实测）
        issue_iso, due_iso = _parse_date_pair(issue_raw, m_due.group(1))
        if issue_iso:
            info["issue_date"] = issue_iso
        if due_iso:
            info["due_date"] = due_iso
    else:
        if m_due:
            info["due_date"] = _parse_date(m_due.group(1)) or ""
        if issue_raw:
            info["issue_date"] = _parse_date(issue_raw) or ""
        elif not info.get("issue_date"):
            # Canadian Boys 版式：`Date` 标签独立成行，值在下一行
            m2 = _RE_DATE_LABEL_LINE.search(text)
            if m2 and _parse_date(m2.group(1)):
                info["issue_date"] = _parse_date(m2.group(1))

    m = (_RE_CURRENCY_BLOCK.search(text) or _RE_CURRENCY_BEFORE.search(text)
         or _RE_CURRENCY_AFTER.search(text))
    if m:
        info["currency"] = m.group(1).upper()
    elif _RE_DOLLAR_AMOUNT.search(text) and _RE_CA_SIGNAL.search(text):
        info["currency"] = "CAD"
    # 发票金额（邮件正文无金额时的回退源）：Balance Due 优先于 Total
    m = _RE_BALANCE.search(text) or _RE_TOTAL_AMT.search(text)
    if m:
        info["amount"] = m.group(1)
    elif not info.get("amount"):
        # Canadian Boys 版式：无 Total/Balance Due 行，全文唯一币种前缀金额=总额
        m = _RE_CURRENCY_TAIL.search(text)
        if m:
            info["amount"] = m.group(2)
    if not info.get("amount"):
        # STARCO 版式：REMARK 行后的非零金额块（0.00 / 总额 / 总额）
        got = _remark_amount(text)
        if got:
            info["amount"] = got
    if not info.get("currency") and info.get("amount"):
        # STARCO 版式兜底（须在金额提取后判定）：币种码与金额远距分离——
        # 全文唯一币种码（≥2 次）即总额币种
        found = _RE_CURRENCY_ONLY.findall(text)
        kinds = {x.upper() for x in found}
        if len(kinds) == 1 and len(found) >= 2:
            info["currency"] = kinds.pop()

    # 税名/税额：零税率（GST @ 0% 0.00）与识别噪声在 sync 侧按
    # 「0 < 税额 < 发票金额」兜底校验，这里只报事实；多税种相加
    taxes: Dict[str, str] = {}   # "GST 5%" → 首次出现的税额（正文/汇总重复去重）
    tax_order: List[str] = []
    for m in _RE_TAX_LINE.finditer(text):
        name = re.sub(r"\s+", " ", m.group(1)).upper()
        label = f"{name} {m.group(2)}%"
        if label not in taxes:
            taxes[label] = m.group(3)
            tax_order.append(label)
    if taxes:
        total_tax = round(sum(float(v.replace(",", "")) for v in taxes.values()), 2)
        if total_tax > 0:
            info["tax_name"] = "+".join(tax_order)
            info["tax_amount"] = f"{total_tax:.2f}"
    return {k: v for k, v in info.items() if v}


def extract_invoice_info(content: bytes) -> Dict[str, str]:
    """PDF 字节 → 发票信息。解析失败返回 {}（不抛错，字段留空）。"""
    try:
        from pypdf import PdfReader
        import io
        reader = PdfReader(io.BytesIO(content))
        text = "".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        return {}
    return parse_invoice_text(text)


def _info_score(info: Dict[str, str]) -> int:
    """附件解析质量打分：择优依据（2026-12-02 实踩：报关发票在前、真发票在后的附件组合）。

    同封邮件可能挂多份 PDF（真发票 + 报关单/箱单扫描件等），取分最高者：
    - 3 分：发票号+金额+服务商三全，且 vendor 不是「Invoice …」形状的误抓
      （SAP 报关发票首行是 "Invoice no. X"，vendor 会抓成这句话）
    - 2 分：金额+干净 vendor（无发票号的版式）
    - 1 分：任何非空结果（凑合用）
    """
    if not info:
        return 0
    vendor = (info.get("vendor") or "").strip()
    vendor_clean = vendor and not vendor.lower().startswith("invoice")
    if info.get("invoice_no") and info.get("amount") and vendor_clean:
        return 3
    if info.get("amount") and vendor_clean:
        return 2
    return 1


def pick_invoice_info(infos: List[Dict[str, str]]) -> Dict[str, str]:
    """多份 PDF 解析结果择优（同分取先出现者）。空列表返回 {}。"""
    best: Dict[str, str] = {}
    best_score = 0
    for info in infos:
        score = _info_score(info)
        if score > best_score:
            best, best_score = info, score
    return best
