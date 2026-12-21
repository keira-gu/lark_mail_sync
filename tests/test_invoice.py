# -*- coding: utf-8 -*-
"""发票 PDF 信息识别测试（夹具仿自真实发票的 pypdf 抽取文本，已全部脱敏）。"""
from lark_mail_sync.invoice import (
    date_to_ms, extract_invoice_info, parse_invoice_text, pick_invoice_info,
    subject_vendor,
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


# CANEXS 版式（2026-12-21 实票定版，夹具已脱敏）：QuickBooks 模板把收款说明
# 块压在最顶——首行 E-Transfer 付款方式曾把 72 行服务商误抓成
# 「E-Transfer: xxx@example.com」（表内 4552~4555 整批）；
# 公司名在「Company name:」行，BILL TO SHIP TO 同行拼接
CANEXS_TEXT = """E-Transfer: billing@canexs.example
Company name: CANEXS Supply Chain Inc.
Canadian dollar account:
Bank name:  Example Bank;  Institution number 003; Branch number：06032
CANEXS Supply Chain Inc.
5-225 Example Blvd
Etobicoke ON  M9W 1R2
GST/HST Registration No.: 794461350RT0001
BILL TO SHIP TO
Flow-x International Canada Inc.
6830 Columbus Rd
INVOICE 4552
DATE 12/05/2026
DUE DATE 12/19/2026
BALANCE DUE CAD 325.00"""


def test_canexs_etransfer_header_not_vendor():
    info = parse_invoice_text(CANEXS_TEXT)
    assert info["vendor"] == "CANEXS Supply Chain Inc."   # E-Transfer 已跳过、前缀已剥
    assert info["our_company"] == "Flow-x International Canada Inc."
    assert info["invoice_no"] == "4552"
    assert info["amount"] == "325.00"
    assert info["currency"] == "CAD"


def test_vendor_company_name_prefix_stripped_alone():
    # 「Company name:」前缀剥离不依赖 E-Transfer 行同时出现
    info = parse_invoice_text("Company name: Solo Freight Ltd.\nINVOICE 7\nTOTAL 10.00")
    assert info["vendor"] == "Solo Freight Ltd."
    assert info["invoice_no"] == "7"
    assert info["amount"] == "10.00"


# 主题供应商（2026-12-21 用户拍板）：「Invoice … from X」取 from 后原文
def test_subject_vendor_from_pattern():
    assert subject_vendor(
        "Fw: Invoice 4552 from CANEXS Supply Chain Inc.") == "CANEXS Supply Chain Inc."
    assert subject_vendor(
        "Re: Revised Invoice 4838 from BPX EXPRESS INC") == "BPX EXPRESS INC"
    assert subject_vendor(
        "Confirm Invoice 4552 from CANEXS Supply Chain Inc.") == "CANEXS Supply Chain Inc."
    assert subject_vendor("Confirm charges Nov") is None    # 无 from 形状
    assert subject_vendor("Invoice 4552 from C") is None    # from 后过短不取
    assert subject_vendor("") is None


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


# ---- STARCO 海运发票版式（2026-12-04 实踩）----
# 文本特征：`INV. NO INV. DATE` 表头行、`PLEASE PAY THIS AMOUNT` 关键词行、
# 金额与币种码远距分离（USD 单独成行，与 3899.31 隔多行）。
STARCO_TEXT = """INV. NO INV. DATE
TERMS DUE DATE
30 12/11/2026
11/11/2026INV52512
INVOICE
4700 1 MAIN ST, ANYTOWN, CA 90000
 TEL: 555-000-0000 FAX: OCEAN
ACME GLOBAL LLC
TESTU0000001ACME INTERNATIONAL INC.
123 MAIN ST, ANYTOWN ON A1A 1A1
ATTN: SUNNY
BILL TO LOT NO. MASTER B/L NO.
EO26110139
CONTAINER NO.
TESTU0000001
THANK YOU FOR YOUR BUSINESS
TOTAL DUE
PAID AMOUNT
PLEASE PAY THIS AMOUNT
MEMO ：
Payable via CargoSprint / PayCargo            Zelle: pay@acme.example
BANK INFORMATION
Beneficial Name: Acme Global LLC
Bank: Bank of America
Account Number: 000000000000              Account Type: Saving account
Routing Number: 121000358                    Routing Number: 026009593 (wires)Wire Transfer
SWIFT Code (also known as Bank Identifier Code (or BIC)): BOFAUS3N
REMARK ：
0.00
3899.31
3899.31
Operation Person:
USD
USD
USD
DESCRIPTION OF CHARGE RATEQTY AMOUNT
85.001.000ENTRY FEE 85.000
3814.311.000DUTY 3814.310"""


def test_starco_currency_distant_fallback():
    """STARCO 版式：币种码与金额远距分离 → 全文唯一币种码兜底=USD；
    PLEASE PAY THIS AMOUNT 关键词行取金额。"""
    info = parse_invoice_text(STARCO_TEXT)
    assert info["amount"] == "3899.31"
    assert info["currency"] == "USD"
    # 不受既有版式影响（回归）
    assert parse_invoice_text(ABC_TEXT)["currency"] == "CAD"
    assert parse_invoice_text(BLUEGATE_TEXT)["currency"] == "CAD"


def test_starco_fallback_requires_unique_currency():
    """两种币种码同时出现（对比/换汇说明）→ 不猜，币种留空。"""
    text = STARCO_TEXT.replace("USD\nUSD\nUSD", "USD\nUSD\nCAD")
    info = parse_invoice_text(text)
    assert "currency" not in info or info.get("currency") != "CAD"


def test_cb_layout_invoice_to_our_company():
    """Canadian Boys 版式：我司标签是 Invoice To（非 BILL TO）——下一行=我司。"""
    info = parse_invoice_text(CB_TEXT)
    assert info["our_company"] == "Flow-X International Canada Inc."
    # 回归：BILL TO 版式不受影响
    assert parse_invoice_text(ABC_TEXT)["our_company"] == "Acme International Inc."


def test_tql_bill_to_midline_our_company():
    """TQL 版式：`Bill To:` 标签被 pypdf 拼到行程行尾部——行中标签也认。"""
    text = """REMIT PAYMENT TO:
PO BOX 634558
CINCINNATI, OH 45263-4558
Invoice 39020661
Date 11/17/2026
PICKUPS
ANYTOWN CARRIER (ANYTOWN, CA) (11/02/2026)
DROPS
ANYTOWN TRADING INC (ANYTOWN, AB) (11/06/2026)Bill To:
ACME INTERNATIONAL CANADA INC
123 MAIN ST
ANYTOWN, A1A 1A1
TOTAL DUE USD 5,100.00"""
    info = parse_invoice_text(text)
    assert info["our_company"] == "ACME INTERNATIONAL CANADA INC"
    assert info["invoice_no"] == "39020661"
    assert info["amount"] == "5,100.00"


# ---- 税名/税额识别（2026-12-04 用户口径：多维表三列 + GoFreight 录两行）----
def test_typed_invoice_tax_extraction():
    """清关版式：正文行 `GST @ 5% 3.75` 与 TAX SUMMARY 块 `GST @ 5% 3.75 75.00`
    重复出现——(税名, 税率) 去重取首个，税额不翻倍。"""
    info = parse_invoice_text(TYPED_I_TEXT)
    assert info["tax_name"] == "GST 5%"
    assert info["tax_amount"] == "3.75"
    assert info["amount"] == "78.75"          # 总额照旧


def test_zero_rated_tax_not_recorded():
    """零税率 `GST @ 0% 0.00`（QuickBooks 两页版式）= 无税，不写税字段。"""
    info = parse_invoice_text(QUICKBOOKS_TEXT)
    assert "tax_name" not in info and "tax_amount" not in info


def test_registration_number_not_mistaken_as_tax():
    """注册号行 `GST/HST No. 848688115`（无 x%）绝不误抓成税额。"""
    info = parse_invoice_text(CB_TEXT)
    assert "tax_name" not in info and "tax_amount" not in info
    info2 = parse_invoice_text(TYPED_S_TEXT)  # 只有 GST/HST Registration No.
    assert "tax_name" not in info2 and "tax_amount" not in info2


def test_tax_summary_block_first_amount_is_tax():
    """TAX SUMMARY 行 `GST @ 5% 3.75 75.00`：取税率后首个金额=税额（第 2 个是 NET）。"""
    text = ("Acme Logistics\nBILL TO\nAcme International Inc.\nINVOICE 30001\n"
            "DATE 2026-12-01\nSUBTOTAL 1,200.00\nTOTAL 1,266.00\n"
            "BALANCE DUE CAD 1,266.00\nTAX SUMMARY\nRATE TAX NET\n"
            "GST @ 5% 66.00 1,200.00")
    info = parse_invoice_text(text)
    assert info["tax_name"] == "GST 5%"
    assert info["tax_amount"] == "66.00"      # 不是 1,200.00（NET 列）


def test_multi_tax_kinds_summed():
    """多种税并存（GST+QST）：金额相加，税名用 + 连接。"""
    text = ("Acme Logistics\nBILL TO\nAcme International Inc.\nINVOICE 30002\n"
            "DATE 2026-12-01\nSUBTOTAL 75.00\nGST @ 5% 3.75\nQST @ 9.975% 7.48\n"
            "TOTAL 86.23\nBALANCE DUE CAD 86.23\nTAX SUMMARY\nRATE TAX NET\n"
            "GST @ 5% 3.75 75.00\nQST @ 9.975% 7.48 75.00")
    info = parse_invoice_text(text)
    assert info["tax_name"] == "GST 5%+QST 9.975%"
    assert info["tax_amount"] == "11.23"


def test_hst_paren_rate_variant():
    """变体：`HST (13%) 6.40` / `HST@13% 6.40` 也认。"""
    for rate in ("HST (13%) 6.40", "HST@13% 6.40", "HST 13% 6.40"):
        text = (f"Acme Logistics\nBILL TO\nAcme International Inc.\n"
                f"INVOICE 30003\nDATE 2026-12-01\nSUBTOTAL 49.23\n"
                f"{rate}\nTOTAL 55.63\nBALANCE DUE CAD 55.63")
        info = parse_invoice_text(text)
        assert info["tax_name"] == "HST 13%", rate
        assert info["tax_amount"] == "6.40", rate
