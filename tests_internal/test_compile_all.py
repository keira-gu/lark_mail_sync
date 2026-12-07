# -*- coding: utf-8 -*-
"""全源码可编译守卫（2026-12-07 cli.py 笔误事故的系统性堵漏）。

背景：gofreight_ap/cli.py 曾带 f-string 语法错（{expr}}——字段闭合后裸 `}`）
长达数日无人发现——测试套从不 import cli.py，188 绿完全遮蔽；且已随
v1.9.0/v1.10.0 发上 GitHub（公开 CLI import 即炸）。本用例对包内**每个**
.py 做编译检查，任何文件的语法错都会让全套测试红掉，不再依赖「恰好有测试
import 它」。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_every_source_file_compiles():
    targets = [d for d in (ROOT / "lark_mail_sync", ROOT / "gofreight_ap")
               if d.is_dir()]
    assert targets, "包目录没找到，测试自身路径问题"
    bad = []
    n = 0
    for d in targets:
        for f in sorted(d.rglob("*.py")):
            if "__pycache__" in f.parts:
                continue
            n += 1
            try:
                compile(f.read_text(encoding="utf-8"), str(f), "exec")
            except SyntaxError as e:
                bad.append(f"{f.relative_to(ROOT)}:{e.lineno} {e.msg}")
    assert not bad, f"语法错 {len(bad)} 处（测试不 import 也会被这里抓住）：\n" + "\n".join(bad)
    assert n >= 14, f"只编译到 {n} 个文件，rglob 可能失效"
