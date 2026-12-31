# -*- coding: utf-8 -*-
"""计划与防重状态：读多维表 → 待录清单（纯逻辑，可离线测试）。

Playwright 提交在 submit.py；本模块不 import playwright。"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Set, Tuple


@dataclass(frozen=True)
class ApRow:
    """一条待建立应付的多维表行（= 一个 TK 一笔）。"""
    record_id: str
    invoice_no: str
    tk: str
    vendor: str
    currency: str
    amount: float          # 摊分金额（单价）
    invoice_date: Optional[date]
    due_date: Optional[date]
    error: str = ""
    subject: str = ""
    # 税额拆分（2026-12-04 用户口径）：税名=发票级；税额/不含税金额=按数量
    # 摊到该行的值，恒等 税额+不含税金额=amount；tax_amount>0 时 GoFreight
    # 录两条费用行（同一费用代码：一行不含税、一行税额）
    tax_name: str = ""
    tax_amount: float = 0.0
    net_amount: float = 0.0
    # 「发票」附件列原始取值：[{file_token, name, size, ...}]（无附件=空）
    invoice_files: List[Dict] = field(default_factory=list)
    # 「费用项-结算手动提供」原值（2026-12-31 起）：submit 端按
    # GOFREIGHT_FEE_ITEM_MAP 映射成 GoFreight 费用代码；空=用默认
    # GOFREIGHT_FEE_CODE，非空但未映射=转人工（plan 拦下，绝不瞎选代码）
    fee_item: str = ""
    # 「是否上传系统」复选框（表内业务口径=应付应已成立）；amend 用它判断
    # 账单应已存在（账本不在册但勾了的行=早期提交/人工勾选，照样回改）
    uploaded: bool = False

    @property
    def key(self) -> str:
        return f"{self.invoice_no}|{self.tk}"


def txt(v) -> str:
    """bitable 文本列读回 [{text}]，数字列读回字符串。"""
    if isinstance(v, list):
        return "".join(s.get("text", "") for s in v if isinstance(s, dict))
    if v is None:
        return ""
    return v if isinstance(v, str) else str(v)


def ms_to_date(v) -> Optional[date]:
    """bitable 日期列读回毫秒时间戳（写入端 invoice.date_to_ms 是 UTC 零点）。"""
    if v in (None, ""):
        return None
    try:
        return datetime.fromtimestamp(float(v) / 1000, tz=timezone.utc).date()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def parse_vendor_map(raw: str) -> Dict[str, Dict[str, str]]:
    """GOFREIGHT_VENDOR_MAP JSON：{"ABC Logistics": {"search": "ABC", "code": "VN-000001"}}

    search 必须是无空格短词（ng-select 服务端搜索：带空格会关掉候选下拉）。"""
    raw = (raw or "").strip()
    if not raw:
        return {}
    d = json.loads(raw)
    if not isinstance(d, dict):
        raise ValueError("GOFREIGHT_VENDOR_MAP 必须是 {服务商: {search, code}} JSON")
    out: Dict[str, Dict[str, str]] = {}
    for name, spec in d.items():
        search = str((spec or {}).get("search", "")).strip()
        code = str((spec or {}).get("code", "")).strip()
        if not search or not code:
            raise ValueError(f"供应商映射不完整：{name} 需要 search 和 code")
        if " " in search:
            raise ValueError(f"供应商搜索词不能含空格（GoFreight 下拉限制）：{name} {search!r}")
        out[str(name).strip()] = {"search": search, "code": code}
    return out


def rows_from_bitable(client, cfg) -> List[ApRow]:
    """读全表 → ApRow 列表（只读不写；client 只需 bitable_list_records）。"""
    rows: List[ApRow] = []
    for rec in client.bitable_list_records():
        f = rec.get("fields", {})
        try:
            amount = float(txt(f.get(cfg.field_alloc_amount)) or 0)
        except ValueError:
            amount = 0.0
        try:
            tax_amount = float(txt(f.get(cfg.field_tax_amount)) or 0)
        except ValueError:
            tax_amount = 0.0
        try:
            net_amount = float(txt(f.get(cfg.field_net_amount)) or 0)
        except ValueError:
            net_amount = 0.0
        rows.append(ApRow(
            record_id=rec.get("record_id", ""),
            invoice_no=txt(f.get(cfg.field_invoice_no)).strip(),
            tk=txt(f.get(cfg.field_tk)).strip(),
            vendor=txt(f.get(cfg.field_vendor)).strip(),
            currency=txt(f.get(cfg.field_currency)).strip() or "CAD",
            amount=amount,
            invoice_date=ms_to_date(f.get(cfg.field_invoice_date)),
            due_date=ms_to_date(f.get(cfg.field_invoice_due)),
            error=txt(f.get(cfg.field_error)).strip(),
            subject=txt(f.get(cfg.field_subject)).strip(),
            tax_name=txt(f.get(cfg.field_tax_name)).strip(),
            tax_amount=tax_amount,
            net_amount=net_amount,
            invoice_files=[a for a in (f.get(cfg.field_invoice_file) or [])
                           if isinstance(a, dict) and a.get("file_token")],
            fee_item=txt(f.get(cfg.field_fee_item)).strip(),
            uploaded=txt(f.get(cfg.field_uploaded)).strip().lower() == "true",
        ))
    return rows


def build_plan(
    rows: Sequence[ApRow],
    submitted: Set[str],
    due_fallback_days: int = 0,
    invoices: Optional[Set[str]] = None,
    tks: Optional[Set[str]] = None,
) -> Tuple[List[ApRow], List[Tuple[str, str]]]:
    """→ (待录, 跳过[(key, 原因)])。

    任何信息缺口的行都进跳过清单、绝不进待录（盲提交红线）。
    例外（2026-11-09 起）：供应商无映射不再拦截——submit 时在供应商下拉
    自动解析（唯一候选且名称吻合才采用并缓存，失败该行转人工），见 vendors.py。
    服务商名称为空仍跳过（无词可搜）。DUE 缺失时：due_fallback_days>0 则按
    开票日期+N 天 回退，否则跳过。
    带税行（2026-12-04）：税额>0 须 不含税金额非负 且 税额+不含税金额=摊分金额
    （±0.01），不满足=三列口径不一致，跳过转人工核对。"""
    todo: List[ApRow] = []
    skipped: List[Tuple[str, str]] = []
    for r in rows:
        if invoices and r.invoice_no not in invoices:
            continue
        if tks and r.tk not in tks:
            continue
        why = ""
        if r.error:
            why = f"表内异常未清：{r.error[:40]}"
        elif not r.invoice_no or not r.tk:
            why = "缺发票号/TK"
        elif r.amount <= 0:
            why = "摊分金额缺失或为0"
        elif r.tax_amount > 0 and r.net_amount < 0:
            why = f"不含税金额为负（{r.net_amount:.2f}，核对税额列）"
        elif r.tax_amount > 0 and abs(round(r.net_amount + r.tax_amount - r.amount, 2)) > 0.01:
            why = (f"税额+不含税金额≠摊分金额"
                   f"（{r.net_amount:.2f}+{r.tax_amount:.2f}≠{r.amount:.2f}，核对三列）")
        elif r.key in submitted:
            why = "已建立应付（state 记账）"
        elif not r.vendor:
            why = "服务商名称为空"
        elif not r.invoice_date:
            why = "开票日期缺失"
        elif not r.due_date:
            if due_fallback_days > 0:
                r = replace(r, due_date=r.invoice_date + timedelta(days=due_fallback_days))
            else:
                why = "发票DUE date 缺失"
        if why:
            skipped.append((r.key, why))
        else:
            todo.append(r)
    return todo, skipped


class ApState:
    """「发票号|TK」→ 提交记录（JSON，原子写）。丢失后可用 mark 逐条补记。"""

    def __init__(self, path: str):
        self.path = path
        self.entries: Dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.entries = {str(k): dict(v) for k, v in (d.get("entries") or {}).items()}
        except (json.JSONDecodeError, ValueError, OSError):
            self.entries = {}

    def save(self) -> None:
        d = {"version": 1, "entries": {k: self.entries[k] for k in sorted(self.entries)}}
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".gfs-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def is_submitted(self, key: str) -> bool:
        return key in self.entries

    def mark(self, key: str, info: Optional[dict] = None) -> None:
        self.entries[key] = dict(info or {})
