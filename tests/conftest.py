# -*- coding: utf-8 -*-
"""pytest 侧 fixture：给账号底座门禁（§8.3）铺一条透明的测试底座。

背景：``app.py`` 在**模块导入时**就 ``app = build_app()``，而 ``build_app()``
没配 ``AUTH_HUB_BASE`` 会 ``SystemExit(2)``。所以 conftest 必须在任何 import app
之前把环境铺好 —— 下面这些赋值都在模块最顶部，pytest 早于所有测试模块导入本文件。

设计要点（开发方案 §11.3）：

* ``AUTH_HUB_BASE`` 指向本机假地址，测试**不发真请求**；login/refresh 的转发
  会因此拿不到底座，表现成 502（"底座不可达"），恰恰证明它没被 401 门禁拦下。
* 公钥走 ``AUTH_PUBKEY_FILE``（会话级临时目录里现生成的 PEM），**不**碰 JWKS
  网络路径，验签完全离线可复现。
* **不提供、也不允许任何"验签跳过"开关** —— 没有环境变量、没有 bypass。

TestClient 打补丁：旧测试两种 import 路径都出现过（``fastapi.testclient.TestClient``），
这里把两个模块属性都替换成带默认 Authorization 头的子类，旧测试一字不改照旧绿。
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

# ---------------------------------------------------------------- 环境（必须在 import app 之前）
_TMP = Path(tempfile.mkdtemp(prefix="multibot-auth-test-"))

os.environ["AUTH_HUB_BASE"] = "http://127.0.0.1:9/auth-hub"  # 假地址，测试不发真请求
os.environ["AUTH_AUD"] = "multibot"
os.environ["AUTH_ISS"] = "auth-hub"
os.environ["AUTH_PUBKEY_FILE"] = str(_TMP / "auth-hub.pub.pem")

# 数据/家/资产库全部指到临时目录，绝不污染仓里的 data/（D:/E: 盘启发式也绕开）。
os.environ["MULTIBOT_DATA"] = str(_TMP / "data")
os.environ["MULTIBOT_HOME"] = str(_TMP / "home")
os.environ["MULTIBOT_LIBRARY"] = str(_TMP / "library")

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_KEY = _PRIVATE_KEY.public_key()

_PEM_PATH = Path(os.environ["AUTH_PUBKEY_FILE"])
_PEM_PATH.write_bytes(
    _PUBLIC_KEY.public_bytes(encoding=Encoding.PEM, format=PublicFormat.SubjectPublicKeyInfo)
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _raw_token(header: dict, payload: dict) -> str:
    """按 header/payload 现签一个 RS256 token（坏样本都走这条，签名真的对不上）。"""
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    ).encode("ascii")
    signature = _PRIVATE_KEY.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return signing_input.decode("ascii") + "." + _b64url(signature)


def _payload(**overrides: object) -> dict:
    now = int(time.time())
    payload = {
        "iss": "auth-hub",
        "pid": "multibot",  # aud 同值，验签以 pid 为准（core/auth.py）
        "aud": "multibot",
        "sub": "u1a2b3c4d5e6f78",
        "sid": "s1",
        "dev": "dev-1",
        "iat": now,
        "exp": now + 24 * 3600,
    }
    payload.update(overrides)
    return payload


def _make_token(**overrides: object) -> str:
    """有效 access token：24h、iss=auth-hub、pid=aud=multibot、sub=u1a2b3c4d5e6f78。"""
    return _raw_token({"alg": "RS256", "typ": "JWT"}, _payload(**overrides))


ACCESS_TOKEN = _make_token()


# ----------------------------------------------------------------------- 坏 token 样本
def _bad_token(kind: str) -> str:
    if kind == "garbage":
        return "not.a.jwt"  # 头不是 JSON → token_invalid
    if kind == "hs256":
        return _raw_token(
            {"alg": "HS256", "typ": "JWT"},
            _payload(exp=int(time.time()) + 3600),
        )
    if kind == "none":
        return _raw_token(
            {"alg": "none", "typ": "JWT"},
            _payload(exp=int(time.time()) + 3600),
        )
    if kind == "tampered":
        good = _make_token()
        head, body, sig = good.split(".")
        # 撬掉签名首字符再补一个别的：验签必然对不上 → token_invalid。
        return head + "." + body + "." + ("A" if sig[0] != "A" else "B") + sig[1:]
    if kind == "expired":
        return _make_token(exp=int(time.time()) - 3600)
    if kind == "wrong_iss":
        return _make_token(iss="someone-else")
    if kind == "wrong_pid":
        return _make_token(pid="other-product", aud="other-product")
    raise AssertionError(f"unknown bad token kind: {kind}")


BAD_TOKENS: dict[str, str] = {
    kind: _bad_token(kind)
    for kind in ("garbage", "hs256", "none", "tampered", "expired", "wrong_iss", "wrong_pid")
}


# ------------------------------------------------------- TestClient 打默认 Authorization 头
import fastapi.testclient as _fastapi_tc  # noqa: E402
import starlette.testclient as _starlette_tc  # noqa: E402

# 存一份原函数：raw_client 要的就是"没被我们打补丁"的裸 TestClient。
_OriginalFastapiTestClient = _fastapi_tc.TestClient
_OriginalStarletteTestClient = _starlette_tc.TestClient


class AuthedTestClient(_OriginalFastapiTestClient):  # noqa: N801 - 测试类名规范
    """带默认 Authorization 头的 TestClient（旧测试透明注入，§11.3）。"""

    def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
        super().__init__(*args, **kwargs)
        self.headers["Authorization"] = f"Bearer {ACCESS_TOKEN}"


# 炮制回模块属性：conftest 早于测试模块导入，旧测试 import 到的就是带头的类。
_fastapi_tc.TestClient = AuthedTestClient
_starlette_tc.TestClient = AuthedTestClient

import pytest  # noqa: E402


@pytest.fixture()
def authed_client():
    """带默认 Authorization 头的 client（打业务端点用）。"""
    from app import app  # noqa: PLC0415 - fixture 里导入，env 已在顶部铺好

    return AuthedTestClient(app)


@pytest.fixture()
def raw_client():
    """不带头、不经我们包装的 client：401 门禁用例专用。"""
    from app import app  # noqa: PLC0415

    return _OriginalFastapiTestClient(app)


@pytest.fixture()
def bad_tokens() -> dict[str, str]:
    """各类坏 token 样本（token_invalid / token_expired 由验签器给码）。"""
    return dict(BAD_TOKENS)


@pytest.fixture()
def tmp(tmp_path):
    """旧测试（tests/test_crews.py 等）签名是 ``tmp: Path``：基线里这个 fixture 丢了，
    10 个用例因此在 setup 阶段 ERROR。这里补回，不动旧测试一个字节。"""
    return tmp_path
