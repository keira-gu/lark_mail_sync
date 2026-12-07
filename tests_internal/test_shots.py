# -*- coding: utf-8 -*-
"""截图模式 + 会话锁 cfg 级等待——纯逻辑离线测试。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gofreight_ap.submit import (GfConfig, GoFreightStepError,  # noqa: E402
                                 _keep_shot, _shot, gf_session_lock)


def _cfg(**kw) -> GfConfig:
    base = dict(base_url="https://gofreight.example.co", user="tester", password="x")
    base.update(kw)
    return GfConfig(**base)


class _Page:
    def __init__(self) -> None:
        self.took: list = []

    def screenshot(self, path, full_page=False) -> None:
        self.took.append(path)


# ---------- _keep_shot：fail 模式的证据保留规则 ----------

def test_keep_all_fail_and_evidence_shots():
    assert _keep_shot("01_inv1001_TK1_FAIL_login")
    assert _keep_shot("01_inv1001_TK1_00_precheck_exists")
    assert _keep_shot("01_inv1001_TK1_04_dup_confirm")
    assert _keep_shot("01_inv1001_TK1_04_mbl_dup")
    assert _keep_shot("01_inv1001_TK1_memo_skip")


def test_routine_process_shots_skippable():
    assert not _keep_shot("01_inv1001_TK1_01_header")
    assert not _keep_shot("01_inv1001_TK1_02_fee")
    assert not _keep_shot("01_inv1001_TK1_03_row2")
    assert not _keep_shot("01_inv1001_TK1_05_verify")
    assert not _keep_shot("01_inv1001_TK1_memo_02_after_upload")


# ---------- _shot：模式开关 ----------

def test_shot_always_mode_takes_every_shot(tmp_path):
    page = _Page()
    _shot(page, _cfg(shot_mode="always", shot_dir=str(tmp_path)), "x_01_header")
    assert len(page.took) == 1


def test_shot_fail_mode_skips_routine_keeps_evidence(tmp_path):
    page = _Page()
    cfg = _cfg(shot_mode="fail", shot_dir=str(tmp_path))
    name = _shot(page, cfg, "x_01_header")
    assert page.took == [] and name == "x_01_header.png"   # 口径不变，未实拍
    _shot(page, cfg, "x_FAIL_save")
    _shot(page, cfg, "x_00_precheck_exists")
    assert len(page.took) == 2


def test_shot_default_mode_is_always():
    assert _cfg().shot_mode == "always"


# ---------- 会话锁：cfg 级等待接线（.env 值经 GfConfig 生效） ----------

def test_lock_wait_from_cfg_field():
    with gf_session_lock(_cfg(lock_wait_seconds=0.3)):
        with pytest.raises(GoFreightStepError) as e:
            with gf_session_lock(_cfg(lock_wait_seconds=0.3)):
                pass
        assert e.value.step == "session_lock"
