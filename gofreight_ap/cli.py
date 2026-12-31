# -*- coding: utf-8 -*-
"""内部命令行（python -m gofreight_ap，项目根目录运行）：
  plan                          读多维表 → 打印待录/跳过清单（默认）
  submit [--yes] [...]          真正提交（缺 --yes 时只出计划，红线）；成功后自动传发票备忘录
  memo [--yes] [--tk/--invoice] 给已记账的行补传发票备忘录（应付不动）
  mark --invoice N --tk TK      手工补记「已建立应付」（防重）
"""
from __future__ import annotations

import argparse
import io
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Set

try:  # Windows 控制台中文
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
except Exception:
    pass

from lark_mail_sync.config import Config, ConfigError, load_env_file
from lark_mail_sync.lark_client import LarkClient, LarkError

from .amend import AmendResult, plan_amend_jobs, run_amend_batch
from .plan import ApState, build_plan, parse_vendor_map, rows_from_bitable
from .submit import GfConfig, mapped_fee_code, parse_fee_code, parse_fee_item_map, run_batch
from .vendors import VendorCache, merged_map


def _gf(env: dict, key: str, default: str = "") -> str:
    # .env 文件值 + 进程环境变量（进程优先），只在本模块内用，不进公共 Config
    return os.environ.get(key, "").strip() or (env.get(key, default).strip())


def load_all(env_file: str):
    cfg = Config.load(env_file)
    raw = load_env_file(env_file)
    return cfg, raw


def _gather(args) -> tuple:
    cfg, raw = load_all(args.env_file)
    base = _gf(raw, "GOFREIGHT_BASE_URL")
    user = _gf(raw, "GOFREIGHT_USER")
    pwd = _gf(raw, "GOFREIGHT_PASSWORD")
    fee_code = _gf(raw, "GOFREIGHT_FEE_CODE")
    missing = [k for k, v in [("GOFREIGHT_BASE_URL", base), ("GOFREIGHT_USER", user),
                              ("GOFREIGHT_PASSWORD", pwd),
                              ("GOFREIGHT_FEE_CODE", fee_code)] if not v]
    if missing:
        raise ConfigError(f".env 缺 {missing}（GoFreight 建立应付需要）")
    vendor_cache = VendorCache(_gf(raw, "GOFREIGHT_VENDOR_CACHE", "data/gofreight_vendors.json"))
    vendor_map = merged_map(parse_vendor_map(_gf(raw, "GOFREIGHT_VENDOR_MAP")), vendor_cache)
    state = ApState(_gf(raw, "GOFREIGHT_STATE_PATH", "data/gofreight_state.json"))
    tax_fee_code, tax_fee_name = parse_fee_code(_gf(raw, "GOFREIGHT_TAX_FEE_CODE"))
    fee_item_map = parse_fee_item_map(_gf(raw, "GOFREIGHT_FEE_ITEM_MAP"))
    gfc = GfConfig(
        base_url=base.rstrip("/"), user=user, password=pwd,
        fee_code=fee_code,
        tax_fee_code=tax_fee_code, tax_fee_name=tax_fee_name,
        fee_item_map=fee_item_map,
        shot_dir=_gf(raw, "GOFREIGHT_SHOT_DIR", "runtime-outputs/gofreight"),
        browser_state=_gf(raw, "GOFREIGHT_BROWSER_STATE", "runtime-outputs/gofreight/state.json"),
        shot_mode=_gf(raw, "GOFREIGHT_SHOT_MODE", "always") or "always",
        lock_wait_seconds=float(_gf(raw, "GOFREIGHT_LOCK_WAIT_SECONDS", "1800") or 1800),
    )
    return cfg, vendor_map, state, gfc, raw, vendor_cache


def _plan(args) -> int:
    cfg, vendor_map, state, gfc, raw, vendor_cache = _gather(args)
    due_fallback = int(_gf(raw, "GOFREIGHT_DUE_FALLBACK_DAYS", "0"))
    invoices: Optional[Set[str]] = set(args.invoice) if args.invoice else None
    tks: Optional[Set[str]] = set(args.tk) if args.tk else None

    rows = rows_from_bitable(LarkClient(cfg), cfg)
    todo, skipped = build_plan(rows, set(state.entries),
                               due_fallback, invoices, tks)
    if not gfc.tax_fee_code:   # 缺税额费用代码：带税行绝不盲提交（红线）
        taxed = [r for r in todo if r.tax_amount > 0]
        if taxed:
            skipped += [(r.key, "缺税额费用代码（.env GOFREIGHT_TAX_FEE_CODE），带税行转人工")
                        for r in taxed]
            todo = [r for r in todo if r.tax_amount <= 0]
    if gfc.fee_item_map:   # 费用项非空但未映射：绝不拿默认代码盲提交（红线）
        unmapped = [r for r in todo if r.fee_item
                    and " ".join(r.fee_item.upper().split()) not in gfc.fee_item_map]
        if unmapped:
            skipped += [(r.key, f"费用项未映射（.env GOFREIGHT_FEE_ITEM_MAP）：{r.fee_item}")
                        for r in unmapped]
            drop = {r.key for r in unmapped}
            todo = [r for r in todo if r.key not in drop]
    if args.limit:
        extra = todo[args.limit:]
        skipped += [(r.key, "超出 --limit 本轮不录") for r in extra]
        todo = todo[: args.limit]

    print(f"GoFreight 建立应付计划：待录 {len(todo)} 行，跳过 {len(skipped)} 行"
          f"（数量 1 × 单价；主费用行按费用项映射选码 [{len(gfc.fee_item_map)} 项]，"
          f"未配/留空 ×{gfc.fee_code}；带税 2 行：不含税 ×映射代码 "
          f"+ 税额 ×{gfc.tax_fee_code or '未配'}）")
    for i, r in enumerate(todo, 1):
        v = vendor_map.get(r.vendor)
        dest = v["code"] if v else "自动解析"
        amt = f"{r.amount:.2f} ×{mapped_fee_code(r, gfc)}"
        if r.fee_item:
            amt += f"（{r.fee_item}）"
        if r.tax_amount > 0:   # 带税拆两行（各自费用代码，2026-12-04）
            amt += (f"（不含税 {r.net_amount:.2f} ×{mapped_fee_code(r, gfc)}"
                    f" + {r.tax_name or '税'} {r.tax_amount:.2f} ×{gfc.tax_fee_code}）")
        print(f"  {i:2d}) 发票{r.invoice_no} | {r.tk} | {r.vendor}→{dest} "
              f"| {amt} {r.currency} | 开票{r.invoice_date:%Y-%m-%d} "
              f"到期{r.due_date:%Y-%m-%d}")
    for key, why in skipped:
        print(f"   - {key} ：{why}")
    return todo, skipped, state, gfc, vendor_map, vendor_cache


def cmd_plan(args) -> int:
    _plan(args)
    return 0


def cmd_submit(args) -> int:
    if not args.yes:
        _plan(args)
        print("\n以上为计划，未提交。确认无误后加 --yes 执行（每行独立提交，失败自动跳下一行）。")
        return 0
    todo, _skipped, state, gfc, vendor_map, vendor_cache = _plan(args)
    cfg, _raw = load_all(args.env_file)
    from .memo import MemoCtx
    memo_ctx = MemoCtx(client=LarkClient(cfg), cfg=cfg,
                       att_dir=Path(_gf(_raw, "GOFREIGHT_ATTACHMENT_DIR",
                                        "runtime-outputs/gofreight/attachments")))

    def on_result(res) -> None:
        if res.ok:
            r = res.row
            info = {
                "invoice_no": r.invoice_no, "tk": r.tk, "amount": r.amount,
                "currency": r.currency, "fee_code": gfc.fee_code,
                "record_id": r.record_id, "note": res.note,
                "submitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            if r.tax_amount > 0:   # 带税行：记账留拆分明细（两行费用，各自代码）
                info["tax_split"] = {"name": r.tax_name, "net": r.net_amount,
                                     "tax": r.tax_amount, "fee_code": gfc.tax_fee_code}
            if res.memo_ok is not None:
                info["memo_ok"], info["memo_note"] = res.memo_ok, res.memo_note
            state.mark(r.key, info)
            state.save()
            # 提交成功自动勾「是否上传系统」（2026-12-04 用户口径）：应付已成立
            # 即已录系统，勾选让业务按列筛选待录；备忘录失败不影响勾选（可补传）。
            # 勾选失败只记日志不回滚——账本已记，GoFreight 应付已成立，下轮可人工补勾。
            try:
                memo_ctx.client.bitable_update_record(
                    r.record_id, {cfg.field_uploaded: True})
            except LarkError as e:
                print(f"    !! 勾选「是否上传系统」失败 {r.key}：{e}（应付已成立，人工补勾）")

    results = run_batch(todo, vendor_map, gfc, submit=not args.dry, on_result=on_result,
                        vendor_cache=vendor_cache, memo_ctx=memo_ctx)
    fails = [r for r in results if not r.ok]
    memo_fails = [r for r in results if r.memo_ok is False]
    print(f"\n完成：应付成功 {len(results) - len(fails)}/{len(results)}；"
          f"失败 {len(fails)}（截图见 {gfc.shot_dir}/）")
    for r in fails:
        print(f"  失败 {r.row.key} @{r.step} {r.msg}")
    if memo_fails:
        print(f"备忘录未传 {len(memo_fails)} 行（应付已成立，跑 `gofreight_ap memo --yes` 补传）：")
        for r in memo_fails:
            print(f"  备忘录 {r.row.key} {r.memo_note}")
    return 1 if fails else 0


def cmd_memo(args) -> int:
    """给已建立应付（防重账本在册）的行补传发票备忘录；--tk/--invoice 可指定行。"""
    cfg, _raw = load_all(args.env_file)
    client = LarkClient(cfg)
    state = ApState(_gf(_raw, "GOFREIGHT_STATE_PATH", "data/gofreight_state.json"))
    rows = rows_from_bitable(client, cfg)
    if args.tk:
        rows = [r for r in rows if r.tk in set(args.tk)]
    if args.invoice:
        rows = [r for r in rows if r.invoice_no in set(args.invoice)]
    rows = [r for r in rows if state.is_submitted(r.key)]   # 只补已记账的，绝不绕过防重
    with_files = [r for r in rows if r.invoice_files]
    no_files = [r for r in rows if not r.invoice_files]
    print(f"备忘录补传计划：{len(rows)} 行在册，其中 {len(with_files)} 行有发票附件"
          f"{f'，{len(no_files)} 行无附件跳过' if no_files else ''}")
    for i, r in enumerate(with_files, 1):
        files = ", ".join(a.get("name", "?") for a in r.invoice_files)
        print(f"  {i:2d}) {r.key} ← {files}")
    if not with_files:
        return 0
    if not args.yes:
        print("\n以上为计划，未执行。确认后加 --yes（只传备忘录，不动应付）。")
        return 0
    gfc = GfConfig(
        base_url=_gf(_raw, "GOFREIGHT_BASE_URL").rstrip("/"), user=_gf(_raw, "GOFREIGHT_USER"),
        password=_gf(_raw, "GOFREIGHT_PASSWORD"), fee_code=_gf(_raw, "GOFREIGHT_FEE_CODE"),
        shot_dir=_gf(_raw, "GOFREIGHT_SHOT_DIR", "runtime-outputs/gofreight"),
        browser_state=_gf(_raw, "GOFREIGHT_BROWSER_STATE", "runtime-outputs/gofreight/state.json"),
        shot_mode=_gf(_raw, "GOFREIGHT_SHOT_MODE", "always") or "always",
        lock_wait_seconds=float(_gf(_raw, "GOFREIGHT_LOCK_WAIT_SECONDS", "1800") or 1800))
    from .memo import MemoCtx, run_memo_batch
    memo_ctx = MemoCtx(client=client, cfg=cfg,
                       att_dir=Path(_gf(_raw, "GOFREIGHT_ATTACHMENT_DIR",
                                        "runtime-outputs/gofreight/attachments")))
    results = run_memo_batch(with_files, gfc, memo_ctx)
    fails = [r for r in results if not r["ok"]]
    print(f"\n备忘录完成：成功 {len(results) - len(fails)}/{len(results)}")
    for r in fails:
        print(f"  失败 {r['row'].key} {r['note']}")
    return 1 if fails else 0


def cmd_cardispatch(args) -> int:
    """卡派发票对账归档：Excel → 逐 TK 读 GoFreight 应付核对金额 → 下载发票附件归档。
    只读核对 + 下载，绝不写 GoFreight 数据。"""
    from .cardispatch import (annotate_excel, discover_statement_path, probe_tk,
                              read_statement, resolve_statement_path,
                              run_cardispatch, write_report)
    try:
        excel = (resolve_statement_path(args.excel) if args.excel
                 else discover_statement_path())   # 省略参数=自动发现最新明细表
    except ValueError as e:
        print(f"明细表定位失败：{e}")
        return 2
    print(f"明细表：{excel}")
    rows, bad = read_statement(excel)
    for no, why in bad:
        print(f"  ⚠ 第 {no} 行跳过：{why}")
    if args.tk:
        tks = set(args.tk)
        rows = [r for r in rows if r.tk in tks]
    if args.limit:
        rows = rows[: args.limit]
    print(f"卡派对账计划：{len(rows)} 个 TK，附件归档目录 {args.out}")

    raw = load_env_file(args.env_file)
    base, user, pwd = (_gf(raw, "GOFREIGHT_BASE_URL"), _gf(raw, "GOFREIGHT_USER"),
                       _gf(raw, "GOFREIGHT_PASSWORD"))
    missing = [k for k, v in [("GOFREIGHT_BASE_URL", base), ("GOFREIGHT_USER", user),
                              ("GOFREIGHT_PASSWORD", pwd)] if not v]
    if missing:
        raise ConfigError(f".env 缺 {missing}（卡派对账需要）")
    gfc = GfConfig(base_url=base.rstrip("/"), user=user, password=pwd,
                   shot_mode=_gf(raw, "GOFREIGHT_SHOT_MODE", "always") or "always",
                   lock_wait_seconds=float(_gf(raw, "GOFREIGHT_LOCK_WAIT_SECONDS", "1800") or 1800))

    if args.probe:
        if not args.tk:
            print("--probe 需要 --tk 指定单个 TK（dump 应付区表头/行 + 备忘录附件原始字段）")
            return 2
        probe_tk(args.tk[0], gfc)
        return 0

    for i, r in enumerate(rows, 1):
        print(f"  {i:3d}) {r.tk} | {r.vendor[:30]} | {r.amount:.2f} {r.currency} | D/C {r.dc_no}")
    if not rows:
        return 0
    if not args.yes:
        print("\n以上为计划，未执行。确认后加 --yes（只读核对+下载附件，不动 GoFreight 数据）。")
        return 0

    # 附件只从 GoFreight 取（用户口径）：会计页「文件中心」优先 → 备忘录兜底
    results = run_cardispatch(rows, gfc, args.out, workers=max(1, args.workers))
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    # 对账清单与 PDF 同目录归档（v1.6.1，用户口径：清单跟着发票走，不再埋 runtime-outputs）
    report = write_report(results, rows, Path(args.out) / f"卡派对账清单_{ts}.xlsx")
    n = lambda s: sum(1 for r in results if r["status"] == s)  # noqa: E731
    print(f"\n完成：OK {n('OK')} / 金额不符 {n('MISMATCH')} / 无应付 {n('NO_BILL')} / "
          f"无附件 {n('NO_PDF')} / 读取失败 {n('READ_FAIL')} / 异常 {n('FAIL')}")
    print(f"对账清单：{report}")
    try:
        src, bak = annotate_excel(excel, results, rows)
        print(f"原 Excel 已标注：{src}（备份 {bak.name}）")
    except Exception as e:  # noqa: BLE001 — 标注失败不吞对账结果
        print(f"⚠ 原 Excel 标注失败：{str(e)[:120]}（结果看对账清单）")
    return 1 if (n("READ_FAIL") + n("FAIL")) else 0


def cmd_amend(args) -> int:
    """改已入账应付的费用代码（amend）：按表内「费用项-结算手动提供」映射回改。
    缺 --yes 只出计划；逐行独立，改完记账进 gofreight_state.json（幂等）。"""
    cfg, vendor_map, state, gfc, raw, vendor_cache = _gather(args)
    client = LarkClient(cfg)
    rows = rows_from_bitable(client, cfg)
    if args.invoice:
        rows = [r for r in rows if r.invoice_no in set(args.invoice)]
    if args.tk:
        rows = [r for r in rows if r.tk in set(args.tk)]
    jobs, skipped, counts = plan_amend_jobs(rows, gfc, set(state.entries))
    if args.limit:
        extra = jobs[args.limit:]
        skipped += [(j.row.key, "超出 --limit 本轮不改") for j in extra]
        jobs = jobs[: args.limit]

    print(f"GoFreight 应付修订计划：{len(jobs)} 行待改，跳过 {len(skipped)} 行"
          f"（只改费用行「费用代码」格：默认码 {gfc.fee_code} → 表内费用项映射值；"
          f"金额/日期/供应商不动；未计入 {counts}）")
    for i, j in enumerate(jobs, 1):
        r = j.row
        print(f"  {i:2d}) 发票{r.invoice_no} | {r.tk} | {r.vendor[:30]} | "
              f"{gfc.fee_code} → {j.target}（{r.fee_item}）"
              f"{' | 税拆两行只动净额行' if r.tax_amount > 0 else ''}")
    for key, why in skipped:
        print(f"   - {key} ：{why}")
    if not jobs:
        return 0
    if not args.yes:
        print("\n以上为计划，未执行。确认后加 --yes（建议先 --limit 2 小批实测再放全量）。")
        return 0

    def on_result(res: AmendResult) -> None:
        if res.status in ("OK", "ALREADY"):   # 账单确实存在：并进账本（不覆盖原提交记录）
            old = state.entries.get(res.row.key, {})
            state.entries[res.row.key] = {**old, "amend": {
                "bill_id": res.bill_id, "target": res.target,
                "before": res.before, "after": res.after,
                "amended_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}}
            state.save()

    results = run_amend_batch(jobs, gfc, on_result)
    n = lambda s: sum(1 for r in results if r.status == s)  # noqa: E731
    print(f"\n完成：改好 {n('OK')} / 本已正确 {n('ALREADY')} / 无账单 {n('NO_BILL')} / "
          f"异码转人工 {n('NOTHING')} / 失败 {n('FAIL')}")
    for s in ("NO_BILL", "NOTHING", "FAIL"):
        for r in results:
            if r.status == s:
                print(f"  {s} {r.row.key}：{r.note}")
    return 1 if n("FAIL") else 0


def cmd_mark(args) -> int:
    if not args.invoice or not args.tk:
        print("mark 需要 --invoice 和 --tk")
        return 2
    cfg, _raw = load_all(args.env_file)
    state = ApState(_gf(_raw, "GOFREIGHT_STATE_PATH", "data/gofreight_state.json"))
    key = f"{args.invoice}|{args.tk}"
    state.mark(key, {"note": args.note or "手工补记",
                     "submitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    state.save()
    print(f"已补记：{key}")
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="gofreight_ap",
                                description="多维表 → GoFreight 建立应付（内部）")
    p.add_argument("--env-file", default=".env")
    sub = p.add_subparsers(dest="cmd")

    sp = sub.add_parser("plan", help="打印待录/跳过清单")
    _add_filters(sp)

    sp = sub.add_parser("submit", help="逐行提交建立应付")
    sp.add_argument("--yes", action="store_true", help="确认提交（缺省只出计划）")
    sp.add_argument("--dry", action="store_true", help="只填表单不点储存（联调）")
    _add_filters(sp)

    sp = sub.add_parser("mark", help="手工补记已建立应付（防重）")
    sp.add_argument("--invoice", required=True)
    sp.add_argument("--tk", required=True)
    sp.add_argument("--note", default="")

    sp = sub.add_parser("amend", help="改已入账应付的费用代码（按表内费用项映射，--yes 执行）")
    sp.add_argument("--yes", action="store_true", help="确认执行（缺省只出计划）")
    _add_filters(sp)

    sp = sub.add_parser("memo", help="给已记账的行补传发票备忘录")
    sp.add_argument("--yes", action="store_true", help="确认执行（缺省只出计划）")
    _add_filters(sp)

    sp = sub.add_parser("cardispatch", help="卡派发票对账归档（Excel→核对GoFreight应付→附件归档）")
    sp.add_argument("excel", nargs="?", default=None,
                    help="服务商明细 Excel（可省略：自动发现最新的《服务商明细》表；"
                         "也可给文件名或完整路径）")
    sp.add_argument("--yes", action="store_true", help="确认执行（缺省只出计划）")
    sp.add_argument("--out", default="D:/卡派发票", help="附件归档目录（默认 D:/卡派发票）")
    sp.add_argument("--workers", type=int, default=1,
                    help="并发页签数（默认 1=单页签；2~3 需先 --limit 小批实测通过再用）")
    sp.add_argument("--probe", action="store_true",
                    help="单 TK dump 应付区/附件原始字段（控件定稿用，需配 --tk）")
    _add_filters(sp)

    args = p.parse_args(argv)
    try:
        return {"plan": cmd_plan, "submit": cmd_submit, "mark": cmd_mark,
                "memo": cmd_memo, "cardispatch": cmd_cardispatch,
                "amend": cmd_amend}.get(args.cmd, cmd_plan)(args)
    except (ConfigError, ValueError) as e:
        print(f"配置错误：{e}")
        return 2
    except LarkError as e:
        print(f"Lark API 错误：{e}")
        return 3


def _add_filters(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--invoice", action="append", help="只处理该发票号（可多次）")
    sp.add_argument("--tk", action="append", help="只处理该 TK（可多次）")
    sp.add_argument("--limit", type=int, default=None, help="本轮最多录 N 行")


if __name__ == "__main__":
    raise SystemExit(main())
