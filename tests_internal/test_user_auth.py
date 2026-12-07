# -*- coding: utf-8 -*-
"""用户身份模式（OAuth v2 / user_access_token）——离线测试。

覆盖：授权链接/回跳解析、一次性授权落盘、user 模式 API 用用户 token、
过期自动刷新+旋转落盘、失效重试一次、未授权时的引导报错。"""
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lark_mail_sync.lark_client import (LarkClient, LarkError,  # noqa: E402
                                        authorize_user, extract_code_and_state)


@dataclass
class Ucfg:
    """LarkClient 鸭子类型（用户模式）——用户 token 相关属性齐全。"""
    base_url: str = "https://fake.lark.test"
    app_id: str = "cli_x"
    app_secret: str = "s"
    bitable_app_id: str = "cli_x"
    bitable_app_secret: str = "s"
    bitable_app_token: str = "app"
    bitable_table_id: str = "tbl"
    request_timeout: int = 30
    auth_mode: str = "user"
    user_token_dir: str = ""


class UserAuthTransport:
    """打桩 OAuth v2 + bitable fields 两类端点；记录每次请求的 Bearer。"""

    def __init__(self, fail_codes: Optional[List[int]] = None) -> None:
        self.calls: List[Tuple[str, str, str]] = []   # (url, grant_type, bearer)
        self.fail_codes = list(fail_codes or [])
        self.rot = 0

    def __call__(self, method: str, url: str, *, headers: Any = None,
                 json_body: Any = None, data: Any = None, timeout: int = 30,
                 stream: bool = False) -> Tuple[int, bytes]:
        gt = (json_body or {}).get("grant_type") if isinstance(json_body, dict) else None
        bearer = ((headers or {}).get("Authorization") or "") if headers else ""
        self.calls.append((url, str(gt or ""), str(bearer)))
        if "authen/v2/oauth/token" in url:
            assert isinstance(json_body, dict)
            if gt == "authorization_code":
                if json_body.get("code") == "badcode":
                    return 200, json.dumps({"code": 20040, "msg": "code expired"}).encode()
                return 200, json.dumps({"code": 0, "data": {
                    "access_token": "u1", "expires_in": 6900, "refresh_token": "r1",
                    "name": "财务负责人", "user_id": "ou_9"}}).encode()
            if gt == "refresh_token":
                self.rot += 1
                return 200, json.dumps({"code": 0, "data": {
                    "access_token": f"u{self.rot + 1}", "expires_in": 6900,
                    "refresh_token": f"r{self.rot + 1}"}}).encode()
        if "/bitable/v1/apps/" in url and "/fields" in url:
            if self.fail_codes:
                code = self.fail_codes.pop(0)
                return 200, json.dumps({"code": code, "msg": "access token invalid"}).encode()
            return 200, json.dumps({"code": 0, "data": {
                "items": [{"field_name": "发票号"}], "has_more": False}}).encode()
        return 200, json.dumps({"code": 0, "data": {}}).encode()


def _tok_file(tmp: Path) -> Path:
    return tmp / "cli_x.json"


# ---------- 纯函数：回跳 URL 解析 ----------

def test_extract_code_and_state_from_url():
    code, state = extract_code_and_state(
        "http://127.0.0.1:18971/callback?code=abc123&state=xyz789")
    assert code == "abc123" and state == "xyz789"


def test_extract_accepts_bare_code():
    assert extract_code_and_state("abc123XYZ_-") == ("abc123XYZ_-", None)


def test_extract_garbage_is_none():
    assert extract_code_and_state("随便粘的别的") == (None, None)


# ---------- 一次性授权 ----------

def test_authorize_saves_token_and_shows_user(tmp_path):
    cfg = Ucfg(user_token_dir=str(tmp_path))
    printed: List[str] = []

    def fake_input(_prompt: str = "") -> str:
        # 从打印出的授权链接里取 state，构造合法回跳 URL（模拟用户浏览器跳回）
        auth_url = next(p for p in printed if "authorize?" in p)
        state = auth_url.rsplit("state=", 1)[1]
        return f"{cfg.base_url}/callback?code=goodcode1&state={state}"

    store = authorize_user(cfg, "http://127.0.0.1:18971/callback",
                           transport=UserAuthTransport(),
                           input_fn=fake_input, print_fn=printed.append)
    assert store["refresh_token"] == "r1"
    assert "财务负责人" in store["authorized_user"]
    saved = json.loads(_tok_file(tmp_path).read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "r1" and saved["access_token"] == "u1"


def test_authorize_state_mismatch_aborts(tmp_path):
    cfg = Ucfg(user_token_dir=str(tmp_path))
    store = authorize_user(cfg, "http://127.0.0.1:18971/callback",
                           transport=UserAuthTransport(),
                           input_fn=lambda _p="": "http://x/cb?code=abc&state=WRONG",
                           print_fn=lambda _s: None)
    assert store == {} and not _tok_file(tmp_path).exists()


# ---------- user 模式 API 调用 ----------

def test_user_mode_missing_token_raises_guidance(tmp_path):
    client = LarkClient(Ucfg(user_token_dir=str(tmp_path)), transport=UserAuthTransport())
    with pytest.raises(LarkError) as e:
        client.bitable_fields()
    assert "authorize" in str(e.value)


def test_user_mode_uses_user_token_not_tenant(tmp_path):
    cfg = Ucfg(user_token_dir=str(tmp_path))
    tp = UserAuthTransport()
    authorize_user(cfg, "http://127.0.0.1:18971/callback", transport=tp,
                   input_fn=lambda _p="": "http://127.0.0.1:18971/callback?code=goodcode1",
                   print_fn=lambda _s: None)   # 纯 code 无 state：跳过校验（宽容口径）
    client = LarkClient(cfg, transport=tp)
    names = [f["field_name"] for f in client.bitable_fields()]
    assert names == ["发票号"]
    bearers = {b for _, _, b in tp.calls if b}
    assert "Bearer u1" in bearers
    assert not any("tenant_access_token" in u for u, _, _ in tp.calls)


def test_expired_access_refreshes_and_persists_rotation(tmp_path):
    import time as _t
    cfg = Ucfg(user_token_dir=str(tmp_path))
    _tok_file(tmp_path).write_text(json.dumps({
        "refresh_token": "r1", "access_token": "stale",
        "access_expires_at": _t.time() - 10}), encoding="utf-8")
    tp = UserAuthTransport()
    client = LarkClient(cfg, transport=tp)
    assert client.bitable_fields()          # 触发刷新 → u2
    saved = json.loads(_tok_file(tmp_path).read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "r2" and saved["access_token"] == "u2"
    assert any("refresh_token" == gt for _, gt, _ in tp.calls)


def test_token_invalid_code_retries_once_with_refresh(tmp_path):
    import time as _t
    cfg = Ucfg(user_token_dir=str(tmp_path))
    _tok_file(tmp_path).write_text(json.dumps({
        "refresh_token": "r1", "access_token": "looks-valid",
        "access_expires_at": _t.time() + 6000}), encoding="utf-8")
    tp = UserAuthTransport(fail_codes=[99991663])   # 首次 API 调用报 token 失效
    client = LarkClient(cfg, transport=tp)
    names = [f["field_name"] for f in client.bitable_fields()]
    assert names == ["发票号"]            # 刷新后重试成功
    saved = json.loads(_tok_file(tmp_path).read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "r2"  # 失效→落盘去 access→刷新旋转→新 refresh 已存
