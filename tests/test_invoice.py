# -*- coding: utf-8 -*-
"""发票 PDF 信息识别测试（夹具仿自真实发票的 pypdf 抽取文本，已全部脱敏）。"""
from lark_mail_sync.invoice import (
    date_to_ms, extract_invoice_info, parse_invoice_text, pick_invoice_info,
)

# A B C Logistics 版式（Invoice 1001 原文截取）
ABC_TEXT = """Page 1 of 1
 A B C Logistics
123 Main Street
Anytown ON  A1A 1A1
contact@abclogistics.example
GST/HST Registration No.: 123456789RT0001
INVOICE
BILL TO
Acme International Inc.
500 Commerce Blvd
Anytown ON  B2B 2B2
INVOICE 1001
DATE 10/01/2026
TERMS Net 30
DUE DATE 10/31/2026
CURRENCY
CAD
DATE ACTIVITY TAX QTY RATE AMOUNT TRIP NUMBER
09/30/2026 FTL
Exempt 1 185.00 185.00
 SUBTOTAL 185.00
TOTAL 185.00
BALANCE DUE CAD 185.00"""

# Bluegate Transport 版式（币种在金额后、ISO 日期、Invoice No.）
BLUEGATE_TEXT = """BLUEGATE TRANSPORT
1234 GATEWAY BLVD UNIT 100
ANYTOWN A1A1A1 ON CANADA
BILL TO:
ACME INTERNATIONAL INC.
789 INDUSTRIAL AVE UNIT 300
INVOICEInvoice No. INV-100001
Invoice Date 2026-10-23
Due Date 2026-11-22
Balance Due $375.00 CAD
Subtotal $375.00"""

# Northline 版式（DD/MM 日期：18/10 只能日月；无 CURRENCY 行，币种在 BALANCE DUE 后）
NORTHLINE_TEXT = """Northline International Logistics Co.,Ltd
12 Example Rd
INVOICE
BILL TO
Acme International Inc.
INVOICE 1005
DATE 18/10/2026
TERMS Net 30
DUE DATE 17/11/2026
Container: TSTU0000021 SUBTOTAL 310.00
TOTAL 310.00
BALANCE DUE CAD 310.00"""


def test_abc_invoice():
    info = parse_invoice_text(ABC_TEXT)
    assert info["vendor"] == "ABC Logistics"        # A B C 单字母序列已合并
    assert info["our_company"] == "Acme International Inc."
    assert info["invoice_no"] == "1001"
    assert info["currency"] == "CAD"
    assert info["issue_date"] == "2026-10-01"      # MM/DD 北美
    assert info["due_date"] == "2026-10-31"


def test_bluegate_invoice():
    info = parse_invoice_text(BLUEGATE_TEXT)
    assert info["vendor"] == "BLUEGATE TRANSPORT"
    assert info["our_company"] == "ACME INTERNATIONAL INC."
    assert info["invoice_no"] == "INV-100001"
    assert info["currency"] == "CAD"               # $375.00 CAD 金额后
    assert info["issue_date"] == "2026-10-23"
    assert info["due_date"] == "2026-11-22"


def test_northline_invoice_ddmm_dates():
    info = parse_invoice_text(NORTHLINE_TEXT)
    assert info["vendor"] == "Northline International Logistics Co.,Ltd"
    assert info["invoice_no"] == "1005"
    assert info["currency"] == "CAD"               # BALANCE DUE CAD 310.00
    assert info["issue_date"] == "2026-10-18"      # 18/10 只能是 DD/MM
    assert info["due_date"] == "2026-11-17"


# QuickBooks 两页发票（Invoice 1006 版式）：无 CURRENCY 块、尾款只有 $
QUICKBOOKS_TEXT = """Page 1 of 2
 A B C Logistics
GST/HST Registration No.: 123456789RT0001
INVOICE
BILL TO
Acme International Inc.
INVOICE 1006
DATE 08/31/2026
DUE DATE 09/30/2026
08/24/2026 FTL
Zero-rated 1 300.00 300.00
 SUBTOTAL 3,450.00
GST @ 0% 0.00
TOTAL 3,450.00
BALANCE DUE $3,450.00
TAX SUMMARY
GST @ 0% 0.00 3,450.00"""


def test_quickbooks_no_currency_block_infers_cad():
    info = parse_invoice_text(QUICKBOOKS_TEXT)
    assert info["currency"] == "CAD"           # $ + GST/HST 信号 → CAD
    assert info["amount"] == "3,450.00"        # BALANCE DUE $3,450.00
    assert info["vendor"] == "ABC Logistics"


def test_dollar_without_ca_signal_leaves_currency_empty():
    text = "ACME Corp\nBILL TO\nSomeone\nTotal $100.00\nBALANCE DUE $100.00"
    info = parse_invoice_text(text)
    assert "currency" not in info               # 无加拿大信号不猜


def test_clean_company_single_letters():
    from lark_mail_sync.invoice import _clean_company
    assert _clean_company("A B C Logistics") == "ABC Logistics"
    assert _clean_company("A B C") == "ABC"
    assert _clean_company("BLUEGATE TRANSPORT") == "BLUEGATE TRANSPORT"      # 无单字母不动
    assert _clean_company("A Business  Corp") == "A Business Corp"     # 多空格压缩


def test_empty_and_garbage():
    assert parse_invoice_text("") == {}
    assert extract_invoice_info(b"not a pdf") == {}


def test_amount_extraction():
    assert parse_invoice_text(ABC_TEXT)["amount"] == "185.00"    # BALANCE DUE CAD 185.00
    assert parse_invoice_text(BLUEGATE_TEXT)["amount"] == "375.00"  # Balance Due $375.00 CAD
    assert parse_invoice_text(NORTHLINE_TEXT)["amount"] == "310.00"


def test_date_to_ms():
    assert date_to_ms("2026-10-01") == 1790812800000  # UTC 零点（1790812800 整除 86400）
    assert date_to_ms("bad") is None


# 清关服务商版式（I/S 类型后缀，2026-12-02 真票定版，全脱敏）：
# 发票号=数字+空格+类型字母（I/S）；DATE 是 DD/MM（TERMS Net 10 自洽：06/11+10天=16/11）；
# I→CUSTOMS SERVICE / S→DUTY（用户口径）
TYPED_I_TEXT = """Acme Customs Brokerage Inc.
11420 Example Way
Richmond BC  V7A 0A0
5550000000
billing@example.com
GST/HST Registration No.: 123456789RT0001

INVOICE
BILL TO
Acme International Inc.
500 Commerce Blvd
INVOICE 17900 I
DATE 06/11/2026
TERMS Net 10
DUE DATE 16/11/2026
DATE ACTIVITY DESCRIPTION QTY RATE AMOUNT
ENTRY FEE 10203040000000
TSTU9999999
1 75.00 75.00
PAYMENT METHOD
EMT ： accounting@example.com
WIRE TRANFER (by request)
SUBTOTAL 75.00
GST @ 5% 3.75
TOTAL 78.75
BALANCE DUE CAD 78.75
TAX SUMMARY
RATE TAX NET
GST @ 5% 3.75 75.00
Page 1 of 1"""

TYPED_S_TEXT = """Acme Customs Brokerage Inc.
11420 Example Way
INVOICE
BILL TO
Acme International Inc.
INVOICE 17901 S
DATE 06/11/2026
TERMS Net 10
DUE DATE 16/11/2026
DATE ACTIVITY DESCRIPTION QTY RATE AMOUNT
DUTY 10203040000001
TSTU9999998
1 120.00 120.00
SUBTOTAL 120.00
TOTAL 126.00
BALANCE DUE CAD 126.00
Page 1 of 1"""


def test_typed_invoice_no_and_fee_item():
    info = parse_invoice_text(TYPED_I_TEXT)
    assert info["invoice_no"] == "17900 I"          # 后缀 I 是发票号一部分
    assert info["fee_item"] == "CUSTOMS SERVICE"     # I → 费用项映射
    assert info["vendor"] == "Acme Customs Brokerage Inc."
    assert info["our_company"] == "Acme International Inc."
    assert info["currency"] == "CAD"
    assert info["issue_date"] == "2026-11-06"       # DD/MM 消歧（非 06-11）
    assert info["due_date"] == "2026-11-16"          # 06/11+Net10=16/11 自洽
    assert info["amount"] == "78.75"


def test_typed_s_suffix_maps_duty():
    info = parse_invoice_text(TYPED_S_TEXT)
    assert info["invoice_no"] == "17901 S"
    assert info["fee_item"] == "DUTY"


def test_typed_rule_not_triggered_by_plain_layouts():
    # 通用版式回归：typed 规则不得误伤（INVOICE 数字 后跟换行/大小写混排词）
    assert parse_invoice_text(ABC_TEXT)["invoice_no"] == "1001"
    assert parse_invoice_text(BLUEGATE_TEXT)["invoice_no"] == "INV-100001"
    assert parse_invoice_text(NORTHLINE_TEXT)["invoice_no"] == "1005"
    assert parse_invoice_text(QUICKBOOKS_TEXT)["invoice_no"] == "1006"


def test_date_pair_disambiguation_regression():
    # Northline 18/10 只能 DD/MM（旧规则本来就对）
    info = parse_invoice_text(NORTHLINE_TEXT)
    assert info["issue_date"] == "2026-10-18" and info["due_date"] == "2026-11-17"
    # ABC 10/01→10/31 MM/DD（间隔 30 天，两 token 同族自洽）
    info = parse_invoice_text(ABC_TEXT)
    assert info["issue_date"] == "2026-10-01" and info["due_date"] == "2026-10-31"


# ---- 多 PDF 择优（2026-12-02 实踩：报关发票在前、真发票在后的附件组合） ----
def test_pick_invoice_info_prefers_complete_and_clean():
    sap_misparse = {"vendor": "Invoice no. 9090909", "invoice_no": "9090909",
                    "amount": "2.34"}          # vendor 误抓（以 Invoice 开头）→ 分低
    real = {"vendor": "Beta Logistics Inc.", "invoice_no": "30001",
            "amount": "4,395.47"}
    assert pick_invoice_info([sap_misparse, real]) == real      # 后出现但分高
    assert pick_invoice_info([real, sap_misparse]) == real      # 先出现且分高


def test_pick_invoice_info_partial_fallbacks():
    no_number = {"vendor": "Bluegate Transport", "amount": "375.00"}
    empty = {}
    assert pick_invoice_info([empty, no_number]) == no_number   # 空解析不占位
    scanned = {"vendor": ""}                                     # 只有残缺 vendor
    assert pick_invoice_info([scanned, no_number]) == no_number
    assert pick_invoice_info([]) == {}
    assert pick_invoice_info([{}, {}]) == {}


def test_pick_first_on_tie():
    a = {"vendor": "ACME Inc.", "invoice_no": "1", "amount": "10.00"}
    b = {"vendor": "BETA Inc.", "invoice_no": "2", "amount": "20.00"}
    assert pick_invoice_info([a, b]) == a          # 同分取先出现者


# ---- Canadian Boys Transport 版式（2026-12-03 表内存量 6 票实测定版）----
# pypdf 抽取出的文本形态：标签与值分行（`Invoice\nDate\n11/21/2026\nInvoice #\n31845`），
# 无 Total/Balance Due 金额行，全文唯一币种前缀金额（`CAD 640.00`）= 总额。
CB_TEXT = """Invoice
Date
11/21/2026
Invoice #
31845
Invoice To
Flow-X International Canada Inc.
6830 Columbus Rd
Anytown, ON A1A 1A1
Canadian Boys Transport Ltd
12453 69 A  Avenue
Surrey, BC V3W 0L8
Terms
Net 30 days
GST/HST No. 848688115
Total
Make a cheque payable to Canadian Boys Transport Ltd.
If you have any question regarding this invoice please contact Hardeep at
778-564-1881 or Email : accounting@example.ca
Date From To ReturnContainer # Ref # QtyJob # Bk # Rate Amount
11/17/2026 dp-pacific highway-dp HMMU0000000  126000000  640.00  640.00
CAD 640.00"""


def test_cb_layout_amount_from_currency_tail():
    """Canadian Boys 版式：无 Total/Balance Due 金额行 → 币种前缀尾行兜底取金额。"""
    info = parse_invoice_text(CB_TEXT)
    assert info["amount"] == "640.00"
    assert info["currency"] == "CAD"
    # 发票号靠 Invoice # 标签（值在下一行，\s 含 \n 命中）
    assert info["invoice_no"] == "31845"
    # 开票日期：独立 Date 标签行的下一行值
    assert info["issue_date"] == "2026-11-21"


def test_cb_rules_not_break_existing_layouts():
    """币种尾行兜底是 elif（Total/Balance Due 优先），通用版式不受影响。"""
    assert parse_invoice_text(ABC_TEXT)["amount"] == "185.00"
    assert parse_invoice_text(BLUEGATE_TEXT)["amount"] == "375.00"
    assert parse_invoice_text(NORTHLINE_TEXT)["issue_date"] == "2026-10-18"


def test_cb_amount_only_when_no_keyword_amount():
    """正文里若真有 Total <金额> 行，币种尾行绝不抢（elif 语义）。"""
    text = CB_TEXT.replace("Total\n", "Total 999.99\n")
    assert parse_invoice_text(text)["amount"] == "999.99"
