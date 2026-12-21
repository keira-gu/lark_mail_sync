# -*- coding: utf-8 -*-
"""同步引擎（confirm-TK 口径）：

INBOX → 主题或正文（base64 解码后）含 confirm（大小写不敏感）→
解析正文 TK 行与发票金额（2026-12-08：正文无 TK 行时下载同主题族
Excel 附件解析 TK，其余口径不变）→ 同名邮件（含本封）附件下载上传 →
按 TK 逐行写入多维表，金额按数量摊分。
解析失败不丢邮件：TK 行为空也落一行，问题写进「异常报错」列。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .config import (
    Config, FIELD_TYPE_ATTACHMENT, FIELD_TYPE_DATETIME, FIELD_TYPE_NUMBER, FIELD_TYPE_TEXT,
)
from .invoice import date_to_ms, extract_invoice_info, pick_invoice_info, subject_vendor
from .lark_client import LarkClient, LarkError, safe_filename
from .parser import (
    ParsedEmail, allocate, body_text, confirm_typo_words, is_confirm,
    is_excel_attachment, normalize_subject, parse_confirm_email, parse_tk_rows,
    parse_tk_rows_xlsx, print_or_save_urls,
)
from .quickbooks import fetch_invoice_pdf
from .state import SyncState

Log = Callable[[str], None]

# 旧版通用聚合模式的字段（reset-table 时清理）
LEGACY_FIELDS = ["主题", "邮件数", "最新邮件时间", "发件人", "附件数", "附件", "消息IDs"]


def to_ms(raw: Any) -> Optional[int]:
    """internal_date 实测为字符串毫秒；防御秒级时间戳。"""
    try:
        v = int(str(raw)) if raw not in (None, "") else 0
    except (TypeError, ValueError):
        return None
    if not v:
        return None
    return v * 1000 if v < 10 ** 11 else v


@dataclass
class SyncStats:
    scanned: int = 0
    confirm_emails: int = 0
    records_created: int = 0
    attachments_uploaded: int = 0
    attachments_deduped: int = 0
    qb_downloads: int = 0
    excel_tk: int = 0       # 正文无 TK 行、改由 Excel 附件解析出的业务邮件数
    typo_warnings: List[str] = field(default_factory=list)  # 疑似 confirm 拼写错误邮件
    parse_failures: int = 0
    errors: List[str] = field(default_factory=list)

    def line(self) -> str:
        return (f"scanned={self.scanned} confirm={self.confirm_emails} "
                f"created={self.records_created} att_uploaded={self.attachments_uploaded} "
                f"att_dedup={self.attachments_deduped} qb_dl={self.qb_downloads} "
                f"excel_tk={self.excel_tk} typo_warn={len(self.typo_warnings)} "
                f"parse_fail={self.parse_failures} errors={len(self.errors)}")


def invoice_pdf_name(subject: str) -> str:
    """QuickBooks 兜底下载的 PDF 命名：去前缀主题 → 安全文件名 + .pdf，
    与既有「Invoice_1848_from_E_L_M_Logistics.pdf」形态一致。"""
    return safe_filename(normalize_subject(subject)) + ".pdf"


class MailSyncService:
    def __init__(self, cfg: Config, client: LarkClient, state: SyncState,
                 log: Log = print, dry_run: bool = False,
                 now: Callable[[], float] = time.time):
        self.cfg = cfg
        self.client = client
        self.state = state
        self.log = log
        self.dry_run = dry_run
        self.now = now

    # ---------- 扫描 ----------

    def collect_messages(self, max_pages: Optional[int] = None,
                         stop_after_seen: Optional[int] = None) -> List[Dict[str, Any]]:
        ids: List[str] = []
        seen_run = 0
        for mid in self.client.list_message_ids():
            ids.append(mid)
            if self.state.is_processed(mid):
                seen_run += 1
            else:
                seen_run = 0
            if len(ids) % 20 == 0:  # list 接口 page_size 上限 20
                if max_pages and len(ids) // 20 >= max_pages:
                    break
            if (stop_after_seen is not None and seen_run >= stop_after_seen
                    and any(not self.state.is_processed(i) for i in ids)):
                break
        return self.client.batch_get_messages(ids) if ids else []

    # ---------- 字段管理 ----------

    def ensure_fields(self, create: bool = False) -> List[str]:
        existing = {f.get("field_name") for f in self.client.bitable_fields()}
        missing = [name for name, _, _ in self.cfg.field_specs() if name not in existing]
        if missing and create and not self.dry_run:
            for name, ftype, fmt in self.cfg.field_specs():
                if name in missing:
                    self.client.bitable_create_field(name, ftype, property_={"formatter": fmt} if fmt else None)
                    self.log(f"已创建字段 {name} (type={ftype})")
            missing = []
        return missing

    def reset_table(self) -> None:
        """清空全部记录 + 删除旧版聚合字段（不动用户自建字段）。"""
        rids = [rec.get("record_id") for rec in self.client.bitable_list_records()]
        rids = [r for r in rids if r]
        if rids:
            self.client.bitable_delete_records(rids)
            self.log(f"已删除 {len(rids)} 条记录")
        existing = {f.get("field_name"): f.get("field_id")
                    for f in self.client.bitable_fields()}
        removed = 0
        for name in LEGACY_FIELDS:
            fid = existing.get(name)
            if fid:
                self.client.bitable_delete_field(fid)
                removed += 1
        self.log(f"已删除旧字段 {removed} 个")

    # ---------- 状态重建 ----------

    def rebuild_state(self) -> int:
        """按表内「消息ID」列反向重建 processed 游标。"""
        count = 0
        for rec in self.client.bitable_list_records(
                field_names=[self.cfg.field_msg_id]):
            raw = (rec.get("fields") or {}).get(self.cfg.field_msg_id)
            if isinstance(raw, list):  # 文本字段读回 [{text},...]
                raw = "".join(seg.get("text", "") for seg in raw if isinstance(seg, dict))
            mid = str(raw or "").strip()
            if mid:
                self.state.mark_processed(mid)
                count += 1
        self.state.save()
        return count

    # ---------- 归档（把处理完的邮件移出收件箱，2026-11-06 实测可用） ----------

    def _table_message_ids(self) -> set:
        """表内「消息ID」列全集 = 已写入多维表的主题组标记。"""
        out = set()
        for rec in self.client.bitable_list_records(
                field_names=[self.cfg.field_msg_id]):
            raw = (rec.get("fields") or {}).get(self.cfg.field_msg_id)
            if isinstance(raw, list):
                raw = "".join(seg.get("text", "") for seg in raw if isinstance(seg, dict))
            mid = str(raw or "").strip()
            if mid:
                out.add(mid)
        return out

    def archive_processed(self, max_pages: Optional[int] = None) -> Dict[str, Any]:
        """把「已处理完毕」的收件箱邮件移入归档文件夹（默认 ARCHIVED）。

        安全规则（宁可漏归，绝不误动）：
        1. 只动收件箱当前可见的邮件；
        2. 只动本地游标 state.processed 已含的邮件；
        3. 只动「所在主题族已写入多维表」的族（去前缀主题分组，与录入口径一致）
           ——族内任一消息ID 在表内才算处理完；族没入表 = 还没录完或解析失败
           待人工，以及与本工具无关的普通邮件，一律不动。
        归档不影响去重：表和游标都不变，rebuild-state 依旧以表内消息ID 为准。
        """
        table_mids = self._table_message_ids()
        pool = self.collect_messages(max_pages=max_pages)
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for m in pool:
            groups.setdefault(normalize_subject(m.get("subject") or ""), []).append(m)
        targets: List[Dict[str, Any]] = []
        for subject_msgs in groups.values():
            if not any(m.get("message_id") in table_mids for m in subject_msgs):
                continue  # 组未入表：未处理完 / 未识别待人工 / 与本工具无关
            targets.extend(m for m in subject_msgs
                           if self.state.is_processed(m.get("message_id", "")))
        errors: List[str] = []
        moved = 0
        for m in targets:
            subject = (m.get("subject") or "")[:40]
            if self.dry_run:
                self.log(f"[dry-run] archive 「{subject}」")
                continue
            try:
                self.client.modify_message_folder(m["message_id"], self.cfg.archive_folder)
                moved += 1
            except LarkError as e:
                errors.append(f"{subject}: {e}")
                self.log(f"!! archive 「{subject}」失败：{e}")
        return {"scanned": len(pool), "targets": len(targets), "moved": moved,
                "errors": errors}

    # ---------- 邮件解析（正文 TK 行 + Excel 附件兜底，2026-12-08） ----------

    def _warn_confirm_typos(self, pool: List[Dict[str, Any]],
                            stats: SyncStats) -> None:
        """疑似 confirm 拼写错误告警（2026-12-08 实踩：正文写「comnfirm」整封静默漏）。

        只**提醒**，绝不自动按结算邮件处理——近似词（编辑距离≤1）+结算特征
        （主题含 invoice / 正文有 TK 行 / 带附件）双重门槛后仍可能是普通邮件
        （conform 是真英文词），代录风险大于漏录，交人工核对。不写表、不进
        state：每轮 sync 持续提醒，直到邮件被正常处理或人工处理掉。
        """
        kw = self.cfg.confirm_keyword
        for m in pool:
            if self.state.is_processed(m.get("message_id", "")):
                continue
            subject = m.get("subject", "") or ""
            body = body_text(m)
            if is_confirm(subject, body, kw):
                continue   # 真命中走正常流程
            words = confirm_typo_words(subject + " " + body, kw)
            if not words:
                continue
            has_att = [a for a in m.get("attachments") or []
                       if not a.get("is_inline")]
            if not (re.search(r"(?i)invoice", subject)
                    or parse_tk_rows(body) or has_att):
                continue   # 无结算特征：碰巧含近似词的普通邮件，不打扰
            stats.typo_warnings.append(f"「{subject[:40]}」≈{','.join(words)}")
            self.log(f"⚠ 疑似「{kw}」拼写错误，未按结算邮件处理："
                     f"「{subject[:40]}」 命中 {','.join(words)}。"
                     f"请人工核对：确属结算确认 → 让发件人重发正确拼写"
                     f"（或回复一封含 {kw} 的邮件）即可自动录入；"
                     f"本轮不会代录，后续每轮同步都会提醒直到处理。")


    def _parse_message(self, m: Dict[str, Any],
                       pool: List[Dict[str, Any]]) -> ParsedEmail:
        """解析一封 confirm 邮件：正文优先；正文无 TK 行时下载同主题族
        Excel 附件解析（下载是只读操作，dry-run 也执行——否则预览会误报
        「未解析到TK行」）。金额/发票识别不在此处，仍走原流程不变。

        Excel 解析失败/无 TK 不抛错：错误写进 parsed.errors 落「异常报错」列，
        邮件照常标记 processed（与「同名邮件无附件」同口径，人工补录）。
        """
        parsed = parse_confirm_email(m)
        if parsed.tk_rows:
            return parsed
        excels = self._excel_candidates(m, pool)
        if not excels:
            return parsed
        excel_errors: List[str] = []
        for cand in excels:
            try:
                content = self._download_attachment(cand)
            except LarkError as e:
                excel_errors.append(f"Excel附件 {cand['filename']} 下载失败: {e}")
                continue
            try:
                rows = parse_tk_rows_xlsx(content, cand["filename"])
            except ValueError as e:
                excel_errors.append(f"Excel附件 {cand['filename']} 解析失败: {e}")
                continue
            except Exception as e:  # noqa: BLE001 — openpyxl 损坏文件底层异常兜底
                excel_errors.append(f"Excel附件 {cand['filename']} 解析异常: {e}")
                continue
            if rows:
                parsed.tk_rows = rows
                parsed.tk_source = f"excel:{cand['filename']}"
                parsed.errors = [x for x in parsed.errors if x != "未解析到TK行"]
                self.log(f"「{(m.get('subject') or '')[:40]}」正文无TK行，"
                         f"已从 Excel 附件 {cand['filename']} 解析 {len(rows)} 行")
                return parsed
            excel_errors.append(f"Excel附件 {cand['filename']} 内未解析到TK号")
        parsed.errors.extend(excel_errors)
        return parsed

    def _excel_candidates(self, m: Dict[str, Any],
                          pool: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """同主题族邮件的 Excel 附件（先精确同名、落空再去前缀兜底，
        与发票附件同口径），按文件名去重。"""
        out = [c for c in self._attachment_candidates(m, pool)
               if is_excel_attachment(c["filename"])]
        if not out:
            out = [c for c in self._attachment_candidates(m, pool, normalize=True)
                   if is_excel_attachment(c["filename"])]
        return out

    def _download_attachment(self, cand: Dict[str, Any]) -> bytes:
        urls = self.client.attachment_download_urls(
            cand["message_id"], [cand["att"]["id"]])
        url = urls.get(cand["att"]["id"])
        if not url:
            raise LarkError("mail.attachment_url", 0, -1,
                            f"附件 {cand['filename']} 无下载链接")
        return self.client.download_file(url, self.cfg.attachment_max_bytes)

    # ---------- 主流程 ----------

    def run(self, incremental: bool, max_pages: Optional[int] = None) -> SyncStats:
        stats = SyncStats()
        stop_after = self.cfg.scan_stop_after_seen if incremental else None
        pool = self.collect_messages(max_pages=max_pages, stop_after_seen=stop_after)
        stats.scanned = len(pool)
        confirms = [m for m in pool
                    if not self.state.is_processed(m.get("message_id", ""))
                    and is_confirm(m.get("subject", ""), body_text(m),
                                   self.cfg.confirm_keyword)]
        stats.confirm_emails = len(confirms)
        confirms.sort(key=lambda m: str(m.get("internal_date", "")))  # 旧→新
        # 疑似 confirm 拼写错误告警：无 confirm 邮件也要提醒（放在早退前）
        self._warn_confirm_typos(pool, stats)
        if not confirms:
            self.log("无待处理 confirm 邮件。")
            if not self.dry_run:
                self.state.last_sync_at = self.now()
                self.state.save()
            return stats

        # 同主题族分组：有 TK 行的=业务邮件；其余（纯附件转发/引用原文的重复转发）
        # 只当附件来源，不重复录入；TK 行完全一致的后续邮件视为重复转发跳过；
        # 整族都没有 TK 行时，取最早一封落异常行（保证异常可见）。
        # 2026-12-08：分组键改用去前缀主题（与附件查找口径一致）——confirm 回复是
        # 「Re: X」、原文/发票转发是「X」「Fw: X」，全等分组会把同一族拆成两组
        # 各录一遍（Excel 附件在原文、回复也 confirm 的场景必现重复）。
        business: List[Dict[str, Any]] = []
        carriers: List[str] = []
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for m in confirms:
            groups.setdefault(normalize_subject(m.get("subject") or ""), []).append(m)
        for subject_msgs in groups.values():
            parsed_map = {m["message_id"]: self._parse_message(m, pool)
                          for m in subject_msgs}
            seen_rows: List[tuple] = []
            biz, carry = [], []
            for m in subject_msgs:  # 已按时间旧→新
                rows = tuple(parsed_map[m["message_id"]].tk_rows)
                if rows and rows not in seen_rows:
                    seen_rows.append(rows)
                    biz.append((m, parsed_map[m["message_id"]]))
                else:
                    carry.append(m["message_id"])
            if biz:
                business.extend(biz)
                carriers.extend(carry)
            else:
                m0 = subject_msgs[0]
                business.append((m0, parsed_map[m0["message_id"]]))

        for m, parsed in business:
            if parsed.tk_source:
                stats.excel_tk += 1
            try:
                self._process_confirm(m, parsed, pool, stats)
            except LarkError as e:
                stats.errors.append(f"{(m.get('subject') or '')[:40]}: {e}")
                self.log(f"!! 「{(m.get('subject') or '')[:40]}」失败：{e}")
                continue  # 不 mark_processed，下轮重试
            if not self.dry_run:
                self.state.mark_processed(m["message_id"])
                self.state.save()

        if not self.dry_run:
            for mid in carriers:
                self.state.mark_processed(mid)
            self.state.last_sync_at = self.now()
            self.state.save()
        self.log(stats.line())
        return stats

    def _process_confirm(self, m: Dict[str, Any], parsed, pool: List[Dict[str, Any]],
                         stats: SyncStats) -> None:
        cfg = self.cfg
        subject = m.get("subject", "")
        if parsed.errors:
            stats.parse_failures += 1

        # 附件：同名邮件（含本封）非内嵌附件，按文件名去重。
        # 前缀兜底（2026-12-03 实踩）：confirm 常是「Re: X」、发票转发是「Fw: X」，
        # 主题全等落空时按去前缀主题再找一遍；仍无附件且同主题邮件带 QuickBooks
        # 「Print or save」链接时，进链接页自动抓发票 PDF（quickbooks.fetch_invoice_pdf）。
        att_errors: List[str] = []
        candidates = self._attachment_candidates(m, pool)
        if not candidates:
            candidates = self._attachment_candidates(m, pool, normalize=True)
        qb_links: List[str] = [] if candidates else self._print_or_save_links(m, pool)
        qb_filename = invoice_pdf_name(subject) if qb_links else ""
        if not candidates and not qb_links:
            att_errors.append("同名邮件无附件")
        tokens: List[str] = []
        infos: List[Dict[str, str]] = []
        # 附件下载+解析在 dry-run 也执行（下载是只读操作），只是不上传——
        # 否则预览缺 PDF 金额/税额/发票字段，把「真跑会补齐」的行误报成
        # 未识别发票金额（2026-12-08 Canadian Boys 实测：PDF 金额可识，
        # dry-run 却整批判异常）。QuickBooks 链接走浏览器较重，dry-run
        # 仍只记计划不真抓。
        for cand in candidates:
            try:
                content = self._download_attachment(cand)
            except LarkError as e:
                att_errors.append(f"附件 {cand['filename']} 下载失败: {e}")
                continue
            info = extract_invoice_info(content)
            if info:  # 全部附件都解析，末尾择优（2026-12-02）
                infos.append(info)
            if self.dry_run:
                self.log(f"[dry-run] 附件 {cand['filename']} 已解析（不上传）")
                continue
            try:
                tokens.append(self.client.upload_attachment(cand["filename"], content))
                stats.attachments_uploaded += 1
            except LarkError as e:
                att_errors.append(f"附件 {cand['filename']} 上传失败: {e}")
        if not self.dry_run:
            for link in qb_links[:2]:  # view/print 两条链接同一发票，逐条试到取到为止
                pdf = fetch_invoice_pdf(link)
                if not pdf:
                    continue
                try:
                    tokens.append(self.client.upload_attachment(qb_filename, pdf))
                    stats.attachments_uploaded += 1
                    stats.qb_downloads += 1
                    info = extract_invoice_info(pdf)
                    if info:
                        infos.append(info)
                except LarkError as e:
                    att_errors.append(f"QuickBooks发票上传失败: {e}")
                break
            if qb_links and not tokens:
                att_errors.append("QuickBooks「Print or save」链接未取到PDF")
        elif qb_links:
            self.log(f"[dry-run] 拟走 QuickBooks「Print or save」链接下载 {qb_filename}")
        invoice_info = pick_invoice_info(infos)
        errors = parsed.errors + att_errors

        # 发票金额：附件 PDF 优先（发票=供应商权威凭证，2026-12-02 用户拍板
        # 优先级翻转；转发人正文引用可能不全/口径不一），缺失时回退邮件正文
        amount = None
        if invoice_info.get("amount"):
            try:
                amount = float(str(invoice_info["amount"]).replace(",", ""))
            except ValueError:
                pass
        if amount is None:
            amount = parsed.amount
        if amount is not None:
            errors = [e for e in errors if e != "未识别发票金额"]

        # 税额（2026-12-04 用户口径）：发票 PDF 识别；须 0 < 税额 < 发票金额
        # 才算有效，否则视为识别噪声整组忽略（零税率 GST @ 0% / 误抓兜底）
        tax = None
        if amount is not None and invoice_info.get("tax_amount"):
            try:
                t = round(float(str(invoice_info["tax_amount"]).replace(",", "")), 2)
            except ValueError:
                t = None
            if t is not None and 0 < t < amount:
                tax = t

        rows = allocate(amount, parsed.tk_rows) if amount else \
            [(tk, q, None) for tk, q in parsed.tk_rows]

        # 税额按数量摊到每行（与摊分金额同口径）；不含税=摊分−税额，
        # 精确恒等：每行 税额+不含税金额=该行摊分金额，两列合计=发票总税额/总不含税
        tax_allocs: List[float] = []
        if tax is not None and parsed.tk_rows:
            tax_allocs = [t for _, _, t in allocate(tax, parsed.tk_rows)]

        to_list = m.get("to") or []
        recipient = (to_list[0] or {}).get("mail_address", "") if to_list else ""
        date_ms = to_ms(m.get("internal_date"))
        mid = m["message_id"]

        if not rows:  # 无 TK 行也要落一行让用户看见异常
            rows = [("", 0, None)]

        # 邮件级+发票级字段写到每一行（全量冗余，便于按行筛选/导出）。
        # 消息ID 每行保留（视图隐藏），保证 rebuild-state 删行后仍可重建。
        shared: Dict[str, Any] = {
            cfg.field_subject: subject,
            cfg.field_recipient: recipient,
        }
        if date_ms is not None:
            shared[cfg.field_date] = date_ms
        if amount is not None:
            shared[cfg.field_invoice_amount] = amount
        if tokens:
            shared[cfg.field_invoice_file] = [{"file_token": t} for t in tokens]
        if errors:
            shared[cfg.field_error] = "; ".join(errors)
        # 发票 PDF 识别的字段（识别不到则留空不报错）
        # 服务商名称（2026-12-21 用户拍板）：主题「Invoice … from <供应商>」
        # 是权威名称（QuickBooks 发票件固定形状，CANEXS 72 行误抓的根治口径），
        # 命中直接取主题；主题没有 from 才回退 PDF 首行逻辑（含付款噪声顺延）
        vendor = subject_vendor(subject) or invoice_info.get("vendor")
        if vendor:
            shared[cfg.field_vendor] = vendor
        if invoice_info.get("our_company"):
            shared[cfg.field_our_company] = invoice_info["our_company"]
        if invoice_info.get("currency"):
            shared[cfg.field_currency] = invoice_info["currency"]
        # 费用项（清关版式：发票号后缀 I→CUSTOMS SERVICE / S→DUTY，2026-12-02）
        if invoice_info.get("fee_item"):
            shared[cfg.field_fee_item] = invoice_info["fee_item"]
        # 税名（发票级，同税种每行相同；带税但无摊分时也写出便于人工核对）
        if tax is not None:
            shared[cfg.field_tax_name] = invoice_info.get("tax_name", "")
        # 发票名称与「发票」列附件文件名统一；Excel+PDF 混挂时优先取 PDF
        # （发票=PDF，Excel 是拆分明细，2026-12-08 实踩）；
        # 发票号单独一列从 PDF 识别
        if candidates:
            pdf_names = [c["filename"] for c in candidates
                         if c["filename"].lower().endswith(".pdf")]
            shared[cfg.field_invoice_name] = (pdf_names[0] if pdf_names
                                              else candidates[0]["filename"])
        elif qb_filename and tokens:
            shared[cfg.field_invoice_name] = qb_filename
        if invoice_info.get("invoice_no"):
            shared[cfg.field_invoice_no] = invoice_info["invoice_no"]
        if invoice_info.get("issue_date"):
            ms = date_to_ms(invoice_info["issue_date"])
            if ms:
                shared[cfg.field_invoice_date] = ms
        if invoice_info.get("due_date"):
            ms = date_to_ms(invoice_info["due_date"])
            if ms:
                shared[cfg.field_invoice_due] = ms

        for i, (tk, qty, alloc) in enumerate(rows):
            fields: Dict[str, Any] = {
                cfg.field_tk: tk,
                cfg.field_qty: qty,
                cfg.field_msg_id: mid,
            }
            if alloc is not None:
                fields[cfg.field_alloc_amount] = alloc
            if alloc is not None and i < len(tax_allocs):
                fields[cfg.field_tax_amount] = tax_allocs[i]
                fields[cfg.field_net_amount] = round(alloc - tax_allocs[i], 2)
            fields.update(shared)
            if self.dry_run:
                tax_note = (f" net={fields.get(cfg.field_net_amount)} "
                            f"tax={fields.get(cfg.field_tax_amount)}"
                            if i < len(tax_allocs) else "")
                src = f" src={parsed.tk_source}" if parsed.tk_source else ""
                self.log(f"[dry-run] create 「{subject[:40]}」 tk={tk} qty={qty} "
                         f"alloc={alloc}{tax_note}{src} att={len(candidates)} "
                         f"err={errors or '无'}")
            else:
                self.client.bitable_create_record(fields)
                stats.records_created += 1

    # ---------- 同名邮件附件 ----------

    def _attachment_candidates(self, m: Dict[str, Any], pool: List[Dict[str, Any]],
                               normalize: bool = False) -> List[Dict[str, Any]]:
        """同名邮件的非内嵌附件，按文件名去重（同名转发常见）。

        normalize=True 时主题忽略 Re:/Fw:/Fwd: 前缀再匹配一遍——2026-12-03 实踩：
        confirm 回复是「Re: X」，发票 PDF 常挂在「Fw: X」转发上，全等匹配取不到。
        """
        subject = m.get("subject") or ""
        key = normalize_subject(subject) if normalize else subject
        if not key:
            return []
        seen_names = set()
        out: List[Dict[str, Any]] = []
        for x in pool:
            x_subject = x.get("subject") or ""
            if (normalize_subject(x_subject) if normalize else x_subject) != key:
                continue
            for a in x.get("attachments") or []:
                if a.get("is_inline") or not a.get("id"):
                    continue
                name = safe_filename(str(a.get("filename", "")), a["id"])
                if name in seen_names:
                    continue
                seen_names.add(name)
                out.append({"message_id": x["message_id"], "att": a, "filename": name})
        return out

    def _print_or_save_links(self, m: Dict[str, Any], pool: List[Dict[str, Any]]
                             ) -> List[str]:
        """同主题（忽略 Re:/Fw: 前缀）邮件里的 QuickBooks「Print or save」链接。

        2026-12-03 实踩：有供应商用 QuickBooks 开票，原始发票邮件只有
        「Print or save」链接没有附件；转发链把这封原文引用进来，链接才可见。
        """
        key = normalize_subject(m.get("subject") or "")
        out: List[str] = []
        if not key:
            return out
        for x in pool:
            if normalize_subject(x.get("subject") or "") != key:
                continue
            for url in print_or_save_urls(x):
                if url not in out:
                    out.append(url)
        return out
