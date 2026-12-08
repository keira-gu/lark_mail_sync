# -*- coding: utf-8 -*-
"""Excel 附件 TK 行解析（2026-12-08：正文无 TK 行、TK 明细在 Excel 附件里的邮件）。

parser 级：openpyxl 真实工作簿字节 → TK 行（前缀单元格 / 表头裸数字列 / 数量列
优先 / 同 TK 累加 / 布尔日期防误抓 / .xls 与损坏文件报错）。
sync 级：FakeTransport 全链——Excel 下载解析录入、去前缀同族取附件、跨前缀防重、
正文优先不解析 Excel、dry-run 照常预览、解析失败落异常行。
"""
import io

import pytest

from conftest import FakeTransport, att, make_service, msg
from lark_mail_sync.parser import is_excel_attachment, parse_tk_rows_xlsx


def xlsx_bytes(sheets):
    """sheets: [sheet][row][cell] → .xlsx 字节。cell 可为 None/str/int/float/bool/datetime。"""
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    for rows in sheets:
        ws = wb.create_sheet()
        for row in rows:
            ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------- parser：识别与两级策略 ----------

def test_is_excel_attachment():
    assert is_excel_attachment("TK明细.xlsx")
    assert is_excel_attachment("settlement.XLSX")     # 大小写不敏感
    assert is_excel_attachment("old.xls")
    assert is_excel_attachment("data.csv")
    assert not is_excel_attachment("Inv.pdf")
    assert not is_excel_attachment("TK明细.xlsx.pdf")  # 以真实扩展名为准
    assert not is_excel_attachment("")


def test_prefixed_tk_rows_with_qty_column():
    """正文同款版式入 Excel：柜号/TK号/数量 → 与正文口径一致。"""
    content = xlsx_bytes([
        [["柜号", "TK号", "数量"],
         ["TSTU0000001", "TK-26000001", 1],
         ["TSTU0000002", "TK-26000002", 5],
         ["TSTU0000003", "TK-26000003", 1],
         ["TSTU0000004", "TK-26000004", 5]],
    ])
    assert parse_tk_rows_xlsx(content, "TK.xlsx") == [
        ("TK-26000001", 1), ("TK-26000002", 5),
        ("TK-26000003", 1), ("TK-26000004", 5)]


def test_qty_column_beats_positional_int():
    """有「数量」表头列时优先于位置兜底——防「TK号/发票号/数量」版式
    把发票号 31845 误抓成数量。"""
    content = xlsx_bytes([
        [["TK号", "发票号", "数量"],
         ["TK-26000001", 31845, 5]],
    ])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == [("TK-26000001", 5)]


def test_qty_trailing_int_and_default():
    """同单元格「TK-26000005 13」→ 13；TK 后无整数 → 默认 1。"""
    content = xlsx_bytes([
        [["TK-26000001"],
         ["TK-26000002", 7],
         ["TK-26000005 13"]],
    ])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == [
        ("TK-26000001", 1), ("TK-26000002", 7), ("TK-26000005", 13)]


def test_same_tk_aggregates():
    content = xlsx_bytes([
        [["TK号", "数量"],
         ["TK-26000001", 2],
         ["TK-26000001", 3]],
    ])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == [("TK-26000001", 5)]


def test_bare_number_tk_column():
    """无前缀 TK：表头「TK号」列裸数字也认（数字单元格浮点存储归一）。"""
    content = xlsx_bytes([
        [["柜号", "TK号", "数量"],
         ["TSTU0000001", 26000001, 1],
         ["TSTU0000002", 26000002.0, 5]],
    ])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == [
        ("TK-26000001", 1), ("TK-26000002", 5)]


def test_bare_tk_qty_from_other_column():
    """裸数字列的数量列缺失时：行内 TK 列以外首个纯整数（1~99999）。"""
    content = xlsx_bytes([
        [["柜号", "TK号", "件数"],
         ["TSTU0000001", 26000001, 13]],
    ])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == [("TK-26000001", 13)]


def test_bool_and_datetime_cells_ignored_for_qty():
    """布尔/日期单元格跳过——防「TK 后紧跟日期」把年份误抓成数量。"""
    from datetime import datetime
    content = xlsx_bytes([
        [["TK号", "日期", "备注"],
         ["TK-26000001", datetime(2026, 12, 8), True]],
    ])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == [("TK-26000001", 1)]


def test_whole_body_pasted_in_one_cell():
    """整段正文贴进一个单元格（一格里多个 TK）：数量语义须与正文 parse_tk_rows
    完全一致——每个 TK 都认同单元格紧跟整数（2026-12-08 冒烟实踩修复：
    原先第 2+ 个 TK 静默取默认 1）。"""
    content = xlsx_bytes([
        [["Please confirm:"],
         ["TSTU0000001 TK-26000001 1 TSTU0000002 TK-26000002 5 Total 600.00"]],
    ])
    assert parse_tk_rows_xlsx(content, "note.xlsx") == [
        ("TK-26000001", 1), ("TK-26000002", 5)]


def test_real_shape_pallet_column_left_of_tk():
    """2026-12-08 真实拆分明细版式（实测定版）：
    - 表头 ISA#/柜号/托数/JOB#——数量列是「托数」且在 TK 列**左边**；
    - 同一 TK 跨多行（多柜），正确数量=同 TK 托数**求和**。
    旧实现（托数不在表头白名单）把出现次数当数量——数量=7 vs 2 的静默错数。"""
    content = xlsx_bytes([
        [["ISA#", "柜号", "托数", "JOB#"],
         [140600000001, "TSTU0000101", 6, "TK-26000001"],
         ["", "TSTU0000102", 2, "TK-26000002"],
         ["", "TSTU0000103", 1, "TK-26000001"],      # 同 TK 第二行：6+1=7
         ["", "TSTU0000104", 5, "TK-26000003"]],
    ])
    assert parse_tk_rows_xlsx(content, "detail.xlsx") == [
        ("TK-26000001", 7), ("TK-26000002", 2), ("TK-26000003", 5)]


def test_job_header_bare_tk_numbers():
    """无前缀 TK：JOB# 列表头下的裸数字也认（真实拆分明细列名）。"""
    content = xlsx_bytes([
        [["ISA#", "柜号", "托数", "JOB#"],
         ["", "TSTU0000101", 6, 26000001],
         ["", "TSTU0000102", 2, 26000002]],
    ])
    assert parse_tk_rows_xlsx(content, "detail.xlsx") == [
        ("TK-26000001", 6), ("TK-26000002", 2)]


def test_trailing_invoice_number_not_qty():
    """三张发票挤一行实踩（2026-12-08）：`TK-26000031 90502 - …`，
    TK 后紧跟的 5 位数是下一张发票号不是数量——正文/Excel 同一规则，
    4 位上限后按默认 1 计，不再写出 数量=发票号 的垃圾行。"""
    from lark_mail_sync.parser import parse_tk_rows
    body = ("Confirm 90501 - TSTU1211800 - TK-26000031 "
            "90502 - TSTU1314780 - TK-26000032 "
            "90503 - TSTU5125415 - TK-26000033")
    assert parse_tk_rows(body) == [
        ("TK-26000031", 1), ("TK-26000032", 1), ("TK-26000033", 1)]
    content = xlsx_bytes([[["备注"], [body]]])
    assert parse_tk_rows_xlsx(content, "n.xlsx") == [
        ("TK-26000031", 1), ("TK-26000032", 1), ("TK-26000033", 1)]


def test_no_tk_returns_empty():
    content = xlsx_bytes([[["柜号", "数量"], ["TSTU0000001", 5]]])
    assert parse_tk_rows_xlsx(content, "a.xlsx") == []


def test_csv_attachment():
    assert parse_tk_rows_xlsx(
        "TSTU0000001,TK-26000001,1\r\nTSTU0000002,TK-26000002,5\r\n".encode("gbk"),
        "t.csv") == [("TK-26000001", 1), ("TK-26000002", 5)]


def test_legacy_xls_rejected():
    with pytest.raises(ValueError, match="另存为"):
        parse_tk_rows_xlsx(b"\xd0\xcf\x11\xe0", "old.xls")


def test_corrupt_xlsx_rejected():
    with pytest.raises(ValueError, match="无法读取"):
        parse_tk_rows_xlsx(b"not a zip file", "bad.xlsx")


# ---------- sync：全链 ----------

TK_SHEET = [
    [["柜号", "TK号", "数量"],
     ["TSTU0000001", "TK-26000001", 1],
     ["TSTU0000002", "TK-26000002", 5]],
]


def _seed(t: FakeTransport, messages) -> None:
    t.pages = [[m["message_id"] for m in messages]]
    for m in messages:
        t.messages[m["message_id"]] = m


def test_confirm_without_body_tk_reads_excel(tmp_path):
    """正文无 TK 行、Excel 附件带 TK 明细 → 正常录入；
    Excel 照常上传挂「发票」列，金额走正文（其余逻辑不变）。"""
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = xlsx_bytes(TK_SHEET)
    _seed(t, [
        msg("c1", "Confirm Nov", date="1793699500000",
            body="Confirmed, please see attached. Total 600.00"),
        msg("i1", "Confirm Nov", date="1793699900000",
            attachments=[att("x1", "TK明细.xlsx")]),
    ])
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.records_created == 2
    assert stats.excel_tk == 1
    by_tk = {r["TK号"]: r for r in t.records.values()}
    assert set(by_tk) == {"TK-26000001", "TK-26000002"}
    assert by_tk["TK-26000001"]["数量"] == 1
    assert by_tk["TK-26000002"]["数量"] == 5
    assert by_tk["TK-26000001"]["摊分金额"] == 100.0    # 600×1/6
    assert by_tk["TK-26000002"]["摊分金额"] == 500.0    # 600×5/6
    for r in t.records.values():
        assert r["发票"] == [{"file_token": "ft1"}]     # Excel 附件也照常上传
        assert r["发票金额"] == 600.0
        assert not r.get("异常报错")


def test_excel_on_original_found_via_prefix_normalization(tmp_path):
    """confirm 回复是「Re: X」、Excel 挂在原文「X」上（去前缀同族）→ 取得到；
    且原文与回复两封都 confirm 时只录一次（防重复，2026-12-08 分组键修复）。"""
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = xlsx_bytes(TK_SHEET)
    _seed(t, [
        msg("o1", "Invoice 1002 from ABC", date="1793699000000",
            body="Please confirm attached charges.",
            attachments=[att("x1", "TK明细.xlsx")]),
        msg("r1", "Re: Invoice 1002 from ABC", date="1793699900000",
            body="Confirmed."),
    ])
    svc, t, state = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.records_created == 2 and stats.excel_tk == 1
    assert {r["TK号"] for r in t.records.values()} == {"TK-26000001", "TK-26000002"}
    assert "o1" in state.processed and "r1" in state.processed  # 回复封不再单独重录


def test_body_tk_rows_beat_excel(tmp_path):
    """正文有 TK 行时优先正文，不解析 Excel——坏 Excel 也不产生解析错误。"""
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = b"corrupt, not xlsx"
    _seed(t, [
        msg("c1", "Confirm X", body="Confirmed. TSTU0000013 TK-26000013 13 Total 260.00"),
        msg("i1", "Confirm X", attachments=[att("x1", "TK明细.xlsx")]),
    ])
    svc, t, _ = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.excel_tk == 0
    recs = list(t.records.values())
    assert len(recs) == 1 and recs[0]["TK号"] == "TK-26000013"
    assert "解析失败" not in (recs[0].get("异常报错") or "")


def test_excel_without_tk_rows_records_error(tmp_path):
    """Excel 附件无 TK → 落一行异常，具体错误带文件名，照常标记 processed。"""
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = xlsx_bytes(
        [[["柜号", "数量"], ["TSTU0000001", 5]]])
    _seed(t, [
        msg("c1", "Confirm X", date="1793699500000",
            body="Confirmed, see attached. Total 100.00"),
        msg("i1", "Confirm X", date="1793699900000",
            attachments=[att("x1", "明细.xlsx")]),
    ])
    svc, t, state = make_service(tmp_path, t)
    stats = svc.run(incremental=False)
    assert stats.records_created == 1
    rec = list(t.records.values())[0]
    assert rec["TK号"] == ""
    err = rec["异常报错"]
    assert "未解析到TK行" in err and "明细.xlsx" in err
    assert "c1" in state.processed


def test_legacy_xls_surfaces_error_in_record(tmp_path):
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = b"\xd0\xcf\x11\xe0"
    _seed(t, [msg("c1", "Confirm X", body="Confirmed, see attached. Total 100.00",
                  attachments=[att("x1", "明细.xls")])])
    svc, t, _ = make_service(tmp_path, t)
    svc.run(incremental=False)
    rec = list(t.records.values())[0]
    assert "TK号" not in rec or rec["TK号"] == ""
    assert "另存为" in rec["异常报错"]


def test_invoice_name_prefers_pdf_over_excel(tmp_path):
    """Excel+PDF 混挂时：「发票」列两个都挂，但「发票名称」取 PDF
    （发票=PDF，Excel 是拆分明细，2026-12-08 实踩）。"""
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = xlsx_bytes(TK_SHEET)
    t.file_contents["https://fake.lark.test/file/p1"] = b"PDF"
    _seed(t, [
        msg("c1", "Confirm X", date="1793699500000",
            body="Confirmed, see attached. Total 600.00"),
        msg("i1", "Confirm X", date="1793699900000",
            attachments=[att("x1", "Invoice 1201 details.xlsx"),
                         att("p1", "Invoice_1201_from_ABC_Inc.pdf")]),
    ])
    svc, t, _ = make_service(tmp_path, t)
    svc.run(incremental=False)
    recs = list(t.records.values())
    assert len(recs) == 2
    for r in recs:
        assert r["发票名称"] == "Invoice_1201_from_ABC_Inc.pdf"
        assert len(r["发票"]) == 2   # Excel+PDF 都挂


def test_dry_run_parses_excel_without_writes(tmp_path):
    """dry-run 也会下载解析 Excel（只读操作）——预览必须反映真实 TK 行，
    否则正文无 TK 的邮件在预览里会误报「未解析到TK行」。"""
    t = FakeTransport()
    t.file_contents["https://fake.lark.test/file/x1"] = xlsx_bytes(TK_SHEET)
    _seed(t, [msg("c1", "Confirm X", body="Confirmed, see attached. Total 600.00",
                  attachments=[att("x1", "明细.xlsx")])])
    svc, t, state = make_service(tmp_path, t, dry_run=True)
    logs = []
    svc.log = logs.append
    stats = svc.run(incremental=False)
    assert stats.records_created == 0
    assert t.records == {} and t.uploads == []
    assert state.processed == set()
    assert any("tk=TK-26000001" in x and "src=excel:明细.xlsx" in x for x in logs)
