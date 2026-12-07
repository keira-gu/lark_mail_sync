# -*- coding: utf-8 -*-
"""GoFreight 全机会话锁——离线测试：互斥/放行/按账号分键。

锁本体是 OS 文件锁（msvcrt/fcntl），同进程内用两个独立文件句柄模拟两个进程：
同账号第二次获取必须等/超时；不同账号互不排队。"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gofreight_ap.submit import GfConfig, GoFreightStepError, gf_session_lock  # noqa: E402


def _cfg(user: str = "tester") -> GfConfig:
    return GfConfig(base_url="https://gofreight.example.co", user=user, password="x")


def test_second_acquire_waits_then_times_out():
    with gf_session_lock(_cfg(), wait_seconds=0.3):
        with pytest.raises(GoFreightStepError) as e:
            with gf_session_lock(_cfg(), wait_seconds=0.3):
                pass
        assert e.value.step == "session_lock"


def test_sequential_acquire_ok():
    with gf_session_lock(_cfg(), wait_seconds=0.5):
        pass
    with gf_session_lock(_cfg(), wait_seconds=0.5):
        pass  # 能走到这里即放行正常


def test_different_accounts_do_not_queue():
    # 锁按 (服务器, 账号) 分键：第二账号是天然的并行通道，不该被第一个账号排队卡住
    with gf_session_lock(_cfg("jojo"), wait_seconds=0.3):
        with gf_session_lock(_cfg("backup_account"), wait_seconds=0.3):
            pass  # 不同账号立即可入
