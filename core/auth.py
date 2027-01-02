# -*- coding: utf-8 -*-
"""账号底座接入：本地验签 + 登录转发 + 全局鉴权网关。

契约来源：``E:\\myworkspace\\账号底座\\docs\\openapi-v1.yaml``（auth-hub v1.1）。
云端地址不进前端——浏览器只跟本机后端的 ``/ai/auth/*`` 说话，由这里去连云。

四件事：
1. **JWKS 缓存**：按 kid 缓存 RSA 公钥，1 小时过期；碰到未知 kid（密钥轮换）强制重拉一次。
2. **本地验签**：RS256 + iss + aud(=product_id) + exp 全在本地算，**不每请求打网络**，
   所以离线也拦得住伪造 token，只是拉不到新公钥。
3. **转发**：``/ai/auth/login``、``/ai/auth/refresh``、``/ai/auth/me``、``/ai/auth/logout``
   原样转给 auth-hub，状态码和错误码一字不改，前端按 auth-hub 的错误码枚举分支。
4. **中间件**：白名单之外，先认 ``x-worker-token``（bot 之间 @ 接力的回信口），再认 Bearer。

离线宽限（默认 24h）：云端连不上时，这把 token 若在宽限期内成功验过一次，就放行并回
``x-auth-offline: 1``；云端一恢复就自动回到在线校验。令牌吊销因此最多延迟一个宽限期。
"""

from __future__ import annotations

import base64
import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

# 默认云端地址就是已部署的 auth-hub（ncspaceai.cn 自定义域名 → /auth-hub）。
DEFAULT_BASE = "https://ncspaceai.cn/auth-hub"
DEFAULT_PRODUCT = "multibot"
DEFAULT_ISSUER = "auth-hub"
JWKS_TTL_SEC = 3600          # 公钥缓存 1 小时；未知 kid 不等过期，立刻重拉
HTTP_TIMEOUT_SEC = 8.0       # 云端调用超时；超时按「云端不可达」走宽限逻辑
OFFLINE_GRACE_SEC = 86400    # 离线宽限 24 小时

# 不用鉴权的路径：首页、前端静态文件、健康检查、外部链接中转、登录三兄弟。
OPEN_PATHS = ("/", "/healthz", "/favicon.ico", "/ai/open")
OPEN_PREFIXES = ("/web/",)
OPEN_EXACT = (
    "/ai/auth/status",
    "/ai/auth/login",
    "/ai/auth/refresh",
    "/ai/auth/contact",
    # /ai/auth/me 要 token 才能进（前端用它确认「还是我不是」），不放行
)


class AuthError(Exception):
    """归属 auth-hub 的错误码（§3.3），``status`` 直接回给调用方。"""

    def __init__(self, code: str, status: int = 401, detail: str | None = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.status = status
        self.detail = detail

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code}
        if self.detail:
            body["detail"] = self.detail
        return body


def _b64url_decode(text: str) -> bytes:
    raw = text.encode("ascii")
    pad = (-len(raw)) % 4
    return base64.urlsafe_b64decode(raw + b"=" * pad)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


# 宽限账本里只准留身份字段：token 本身绝不落盘（落盘等于明文备份）。
_PROFILE_KEYS = ("uid", "account", "nickname", "status", "product_id", "is_admin", "licenses", "wallet")


def _sanitize_profile(body: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(body, dict):
        return {}
    return {k: body.get(k) for k in _PROFILE_KEYS if k in body}


class AuthService:
    """一个进程一份：JWKS 缓存、device_id、离线宽限账本都在这里。"""

    def __init__(
        self,
        *,
        base_url: str = "",
        product_id: str = "",
        issuer: str = "",
        state_dir: Path,
        grace_sec: int | None = None,
    ) -> None:
        self.base_url = (base_url or os.environ.get("AUTH_BASE_URL") or DEFAULT_BASE).rstrip("/")
        self.product_id = product_id or os.environ.get("AUTH_PRODUCT_ID") or DEFAULT_PRODUCT
        self.issuer = issuer or os.environ.get("AUTH_ISSUER") or DEFAULT_ISSUER
        self.state_dir = Path(state_dir)
        env_grace = os.environ.get("AUTH_OFFLINE_GRACE_SEC")
        if grace_sec is not None:
            self.grace = int(grace_sec)
        elif env_grace not in (None, ""):
            self.grace = int(env_grace)
        else:
            self.grace = OFFLINE_GRACE_SEC
        self._keys: dict[str, Any] = {}
        self._keys_at = 0.0
        self._lock = asyncio.Lock()
        self._offline = False            # 最近一次云端调用是否判为不可达
        self._last_error = ""

    # ---------- device_id ----------

    def device_id(self) -> str:
        """设备号：auth-hub 要求 8–64 位 [a-z0-9-]，本机生成一次后长期固定。

        换设备号等于换一个会话族，会被当新设备；所以必须落盘，不能每次随机。
        """
        path = self.state_dir / "device-id"
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        if text and len(text) >= 8:
            return text
        value = secrets.token_hex(8)  # 16 位小写 hex，符合 ^[a-z0-9-]{8,64}$
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8")
        except OSError:
            logger.warning("写 device-id 失败，本次用临时值", exc_info=True)
        return value

    # ---------- JWKS ----------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=HTTP_TIMEOUT_SEC)

    def _parse_jwks(self, doc: dict[str, Any]) -> dict[str, Any]:
        keys: dict[str, Any] = {}
        for item in doc.get("keys") or []:
            if not isinstance(item, dict) or item.get("kty") != "RSA":
                continue
            kid = str(item.get("kid") or "")
            try:
                n = int.from_bytes(_b64url_decode(str(item["n"])), "big")
                e = int.from_bytes(_b64url_decode(str(item["e"])), "big")
                keys[kid] = rsa.RSAPublicNumbers(e, n).public_key()
            except Exception:  # noqa: BLE001 - 单把坏 key 不影响其余
                logger.warning("JWKS 里有一把 key 解析失败：kid=%s", kid, exc_info=True)
        return keys

    async def fetch_jwks(self, *, force: bool = False) -> dict[str, Any]:
        """拉公钥。失败不抛——返回旧缓存（可能为空），由调用方决定宽限。"""
        fresh = time.time() - self._keys_at < JWKS_TTL_SEC
        if self._keys and fresh and not force:
            return self._keys
        async with self._lock:
            fresh = time.time() - self._keys_at < JWKS_TTL_SEC
            if self._keys and fresh and not force:
                return self._keys
            try:
                async with self._client() as cli:
                    res = await cli.get("/v1/jwks")
                if res.status_code != 200:
                    raise AuthError("internal", 502, f"jwks {res.status_code}")
                keys = self._parse_jwks(res.json())
                if not keys:
                    raise AuthError("internal", 502, "jwks 为空")
                self._keys = keys
                self._keys_at = time.time()
                self._offline = False
                self._last_error = ""
            except Exception as exc:  # noqa: BLE001 - 网络问题一律按不可达处理
                self._offline = True
                self._last_error = f"{exc}"
                logger.warning("拉 JWKS 失败：%s", exc)
            return self._keys

    # ---------- 验签 ----------

    async def verify(self, token: str) -> dict[str, Any]:
        """本地验 RS256 access token，返回 claims。失败抛 AuthError。"""
        parts = (token or "").split(".")
        if len(parts) != 3:
            raise AuthError("token_invalid", 401, "token 必须是三段")
        try:
            header = json.loads(_b64url_decode(parts[0]))
            claims = json.loads(_b64url_decode(parts[1]))
        except Exception:  # noqa: BLE001
            raise AuthError("token_invalid", 401, "header/payload 不是合法 JSON") from None
        if header.get("alg") != "RS256":  # 拒 none / HS256
            raise AuthError("token_invalid", 401, f"不允许的 alg: {header.get('alg')}")
        kid = str(header.get("kid") or "")
        keys = await self.fetch_jwks()
        pub = keys.get(kid)
        if pub is None:
            # 密钥轮换：未知 kid 立刻重拉一次，别等缓存过期
            keys = await self.fetch_jwks(force=True)
            pub = keys.get(kid)
        if pub is None:
            if self._offline:
                # 云端不可达 + 本地没有这把 key：只能靠宽限账本（在 middleware 里判）
                raise AuthError("offline_no_key", 401, "云端不可达且本地没有该 kid 的公钥")
            raise AuthError("token_invalid", 401, f"未知 kid: {kid or '(缺失)'}")
        signing = f"{parts[0]}.{parts[1]}".encode("utf-8")
        try:
            pub.verify(_b64url_decode(parts[2]), signing, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            raise AuthError("token_invalid", 401, "签名校验失败") from None
        except Exception:  # noqa: BLE001
            raise AuthError("token_invalid", 401, "签名校验异常") from None

        iss = str(claims.get("iss") or "")
        if iss != self.issuer:
            raise AuthError("token_invalid", 401, f"iss 不匹配: {iss}")
        aud = str(claims.get("aud") or "")
        if aud != self.product_id:
            raise AuthError("token_invalid", 401, f"aud 不匹配: {aud}")
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)):
            raise AuthError("token_invalid", 401, "缺少 exp")
        if time.time() > float(exp):
            raise AuthError("token_expired", 401, "token 已过期")
        if not claims.get("sub"):
            raise AuthError("token_invalid", 401, "缺少 sub(uid)")
        self._offline = False
        return claims

    # ---------- 离线宽限账本 ----------

    @property
    def cache_path(self) -> Path:
        return self.state_dir / "auth-cache.json"

    def _read_cache(self) -> dict[str, Any]:
        try:
            doc = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return doc if isinstance(doc, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_cache(self, doc: dict[str, Any]) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(
                json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            logger.warning("写 auth-cache 失败", exc_info=True)

    def remember(self, token: str, claims: dict[str, Any], profile: dict[str, Any] | None = None) -> None:
        """记下一次成功校验，供离线宽限用。只存身份，不存 token 本身。"""
        doc = self._read_cache()
        doc[_token_digest(token)] = {
            "uid": claims.get("sub"),
            "sid": claims.get("sid"),
            "exp": claims.get("exp"),
            "checked_at": int(time.time()),
            "profile": _sanitize_profile(profile),
        }
        doc["_last_ok"] = int(time.time())
        self._write_cache(doc)

    def recall(self, token: str) -> dict[str, Any] | None:
        """宽限期内认账：返回缓存的 claims 形状；过期或没有就 None。"""
        if self.grace <= 0:
            return None
        entry = self._read_cache().get(_token_digest(token))
        if not isinstance(entry, dict):
            return None
        checked = int(entry.get("checked_at") or 0)
        exp = entry.get("exp")
        if not checked or time.time() - checked > self.grace:
            return None
        if isinstance(exp, (int, float)) and time.time() > float(exp):
            return None
        return {
            "sub": entry.get("uid"),
            "sid": entry.get("sid"),
            "exp": exp,
            "aud": self.product_id,
            "iss": self.issuer,
            "_offline": True,
        }

    # ---------- 云端调用 ----------

    async def _call(self, method: str, path: str, *, json_body: dict[str, Any] | None = None,
                    token: str = "") -> dict[str, Any]:
        """打 auth-hub，把它的状态码/错误码原样翻成本地响应。

        云端不可达（连不上/超时）抛 ``AuthError('offline', 503)`` 让上层决定宽限。
        """
        headers = {"content-type": "application/json"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        try:
            async with self._client() as cli:
                res = await cli.request(
                    method,
                    path,
                    json=None if json_body is None else json_body,
                    headers=headers,
                )
        except Exception as exc:  # noqa: BLE001 - 网络层失败一律按不可达
            self._offline = True
            self._last_error = f"{exc}"
            logger.warning("调 auth-hub 失败：%s %s：%s", method, path, exc)
            raise AuthError("offline", 503, "连不上账号服务") from None
        self._offline = False
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code >= 400:
            code = str((body or {}).get("error") or "internal")
            detail = (body or {}).get("detail")
            raise AuthError(code, res.status_code, detail if isinstance(detail, str) else None)
        return body if isinstance(body, dict) else {}

    async def login(self, account: str, password: str) -> dict[str, Any]:
        session = await self._call(
            "POST",
            "/v1/login",
            json_body={
                "account": account,
                "password": password,
                "product_id": self.product_id,
                "device_id": self.device_id(),
            },
        )
        await self._accept_session(session)
        return session

    async def refresh(self, refresh_token: str) -> dict[str, Any]:
        session = await self._call(
            "POST",
            "/v1/refresh",
            json_body={"refresh_token": refresh_token, "device_id": self.device_id()},
        )
        await self._accept_session(session)
        return session

    async def me(self, token: str) -> dict[str, Any]:
        profile = await self._call("GET", "/v1/me", token=token)
        claims = {"sub": profile.get("uid"), "exp": None, "sid": ""}
        # /me 已经证明 token 有效，用它刷新宽限账本里的资料
        cached = self._read_cache().get(_token_digest(token))
        if isinstance(cached, dict):
            claims = {"sub": cached.get("uid"), "exp": cached.get("exp"), "sid": cached.get("sid")}
        self.remember(token, claims, profile)
        return profile

    async def logout(self, token: str) -> dict[str, Any]:
        try:
            return await self._call("POST", "/v1/logout", token=token)
        finally:
            doc = self._read_cache()
            doc.pop(_token_digest(token), None)
            self._write_cache(doc)

    async def contact(self) -> dict[str, Any]:
        """联系开发者配置：账号底座的公开接口，改二维码/微信号只改底座配置，客户端不用发版。"""
        return await self._call("GET", "/v1/contact")

    async def _accept_session(self, session: dict[str, Any]) -> None:
        """登录/刷新成功后立刻记一次帐，让离线宽限马上可用。"""
        token = str(session.get("access_token") or "")
        if not token:
            return
        try:
            claims = await self.verify(token)
        except AuthError:
            # 刚签出来的 token 验不过通常是 JWKS 还没拉到（离线）；不阻断登录
            claims = {"sub": session.get("uid"), "exp": None, "sid": ""}
        self.remember(token, claims, session)

    # ---------- 对外状态 ----------

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "base_url": self.base_url,
            "product_id": self.product_id,
            "issuer": self.issuer,
            "device_id": self.device_id(),
            "grace_sec": self.grace,
            "cloud_ok": not self._offline,
            "last_error": self._last_error,
            "keys": len(self._keys),
        }


def _open_request(request: Request) -> bool:
    path = request.url.path
    if request.method == "OPTIONS":
        return True
    if path in OPEN_PATHS or path in OPEN_EXACT:
        return True
    return any(path.startswith(p) for p in OPEN_PREFIXES)


def _media_request(request: Request) -> bool:
    """图片这类「页面直接用 <img> 取」的只读路由。

    为什么单独认它们：``<img src>`` 带不上 ``Authorization`` 头，浏览器只发裸 GET。
    所以这几条允许把票挂在 query（``?t=<access_token>``），且只放行 GET/HEAD ——
    写接口（上传、删除、改状态）一律仍然只认 Bearer，票在地址栏里漏出去也改不了东西。
    """
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.url.path
    if path.startswith("/ai/uploads/"):
        return True
    if path == "/ai/studio/file":
        # 创作节点的产物预览：图片/视频靠 <img>/<video> 的裸 GET 取，带不上头
        return True
    return path.startswith("/ai/assets/") and path.endswith(("/thumb", "/raw"))


def install_auth_gate(app: FastAPI, service: AuthService, *, worker_token: str = "") -> None:
    """挂全局鉴权中间件。

    判定顺序写死：白名单 → ``x-worker-token`` → Bearer（只读图片允许用 ``?t=`` 带票）。
    worker token 必须排在用户 token 前面：bot 之间的 @ 接力是 worker 在回信，
    它身上没有用户 JWT，顺序反了接力当场断。
    """

    @app.middleware("http")
    async def auth_gate(request: Request, call_next):  # noqa: ANN001
        if _open_request(request):
            return await call_next(request)
        wtok = request.headers.get("x-worker-token") or ""
        if worker_token and wtok == worker_token:
            return await call_next(request)

        auth = request.headers.get("authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token and _media_request(request):
            token = str(request.query_params.get("t") or "").strip()
        if not token:
            return JSONResponse(
                {"error": "token_invalid", "detail": "缺少访问令牌，请登录"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            claims = await service.verify(token)
        except AuthError as exc:
            if exc.code == "offline_no_key":
                cached = service.recall(token)
                if cached:
                    request.state.uid = cached.get("sub")
                    request.state.offline = True
                    response = await call_next(request)
                    response.headers["x-auth-offline"] = "1"
                    return response
            if exc.code == "token_expired":
                return JSONResponse(
                    {"error": "token_expired", "detail": "登录已过期，请重新登录"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if exc.code == "offline_no_key":
                # offline_no_key 是内部信号，别透给前端当错误码用
                return JSONResponse(
                    {"error": "token_invalid", "detail": "令牌无效，或账号服务暂时连不上"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return JSONResponse(
                exc.payload(),
                status_code=getattr(exc, "status", 401),
                headers={"WWW-Authenticate": "Bearer"},
            )
        request.state.uid = claims.get("sub")
        request.state.claims = claims
        request.state.offline = False
        response = await call_next(request)
        if service._offline:  # noqa: SLF001 - 云端当前不可达，告知前端
            response.headers["x-auth-offline"] = "1"
        return response

    app.state.auth = service


def attach_auth_routes(app: FastAPI, service: AuthService) -> None:
    """``/ai/auth/*``：浏览器唯一入口，云端地址和错误码都由这里兜。"""

    @app.get("/ai/auth/status", name="auth.status")
    def auth_status() -> dict[str, Any]:
        return service.status()

    @app.get("/ai/auth/contact", name="auth.contact")
    async def auth_contact() -> Any:
        """登录页「联系开发者」小卡片的数据源；云端地址不露给前端，底座没配也照常 200。"""
        try:
            return await service.contact()
        except AuthError as exc:
            return JSONResponse(exc.payload(), status_code=exc.status)

    @app.post("/ai/auth/login", name="auth.login")
    async def auth_login(payload: dict[str, Any]) -> Any:
        account = str(payload.get("account") or "").strip()
        password = str(payload.get("password") or "")
        if not account or not password:
            return JSONResponse(
                {"error": "invalid_argument", "detail": "账号和密码都要填"}, status_code=400
            )
        try:
            return await service.login(account, password)
        except AuthError as exc:
            return JSONResponse(exc.payload(), status_code=exc.status)

    @app.post("/ai/auth/refresh", name="auth.refresh")
    async def auth_refresh(payload: dict[str, Any]) -> Any:
        refresh_token = str(payload.get("refresh_token") or "")
        if not refresh_token:
            return JSONResponse(
                {"error": "invalid_argument", "detail": "缺 refresh_token"}, status_code=400
            )
        try:
            return await service.refresh(refresh_token)
        except AuthError as exc:
            return JSONResponse(exc.payload(), status_code=exc.status)

    @app.get("/ai/auth/me", name="auth.me")
    async def auth_me(authorization: str = Header(default="")) -> Any:
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if not token:
            return JSONResponse({"error": "token_invalid"}, status_code=401)
        try:
            return await service.me(token)
        except AuthError as exc:
            if exc.code == "offline":
                cached = service.recall(token)
                profile = (service._read_cache().get(_token_digest(token)) or {}).get("profile")  # noqa: SLF001
                if cached and isinstance(profile, dict) and profile:
                    merged = dict(profile)
                    merged["_offline"] = True
                    return merged
            return JSONResponse(exc.payload(), status_code=exc.status)

    @app.post("/ai/auth/logout", name="auth.logout")
    async def auth_logout(authorization: str = Header(default="")) -> Any:
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        if not token:
            return {"ok": True}
        try:
            await service.logout(token)
        except AuthError:
            pass  # 登出是幂等的：本地凭证照删，云端报错不拦
        return {"ok": True}
