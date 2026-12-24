"""Casdoor OIDC sign-in for the admin console; only one configured user is allowed."""

import base64
import hashlib
import hmac
import html
import os
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx

from .storage import require

COOKIE = "session"
LOGIN_TTL = 300
SESSION_TTL = 12 * 3600
MAX_PENDING = 256
MAX_SESSIONS = 64


def decode(response, message):
    try:
        return response.json()
    except ValueError:
        raise ValueError(message) from None


def page(message):
    return (
        "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>好好睡觉 · 登录</title>"
        "<body style='font:16px/1.6 system-ui;margin:12vh auto;max-width:32em;padding:0 5%'>"
        "<h1>无法登录</h1><p>"
        + html.escape(message)
        + "</p><p><a href='/auth/login'>重新登录</a></p></body></html>"
    )


class Auth:
    """Authorization code flow with PKCE against Casdoor, plus in-memory sessions.

    Sessions and pending logins live in this process only: a restart signs everyone out.
    """

    def __init__(
        self,
        client_id=None,
        client_secret=None,
        redirect_uri=None,
        endpoint=None,
        allowed_user=None,
        transport=None,
    ):
        self.endpoint = (
            endpoint or os.getenv("CASDOOR_ENDPOINT") or "https://login.binyu.org"
        ).rstrip("/")
        self.client_id = client_id or os.getenv("CASDOOR_CLIENT_ID") or ""
        self.client_secret = client_secret or os.getenv("CASDOOR_CLIENT_SECRET") or ""
        self.allowed = (
            os.getenv("CASDOOR_ALLOWED_USER", "libinyu")
            if allowed_user is None
            else allowed_user
        )
        domain = os.getenv("ADMIN_DOMAIN", "")
        self.redirect = (
            redirect_uri
            or os.getenv("CASDOOR_REDIRECT_URI")
            or (f"https://{domain}/auth/callback" if domain else "")
        )
        target = urlsplit(self.redirect)
        self.ready = bool(
            self.client_id
            and self.client_secret
            and (
                target.scheme == "https"
                or target.hostname in ("127.0.0.1", "localhost")
            )
        )
        self.secure = target.scheme == "https"
        self.transport = transport
        self.meta = None
        self.pending = {}
        self.sessions = {}

    def http(self):
        return httpx.AsyncClient(
            timeout=10, follow_redirects=False, transport=self.transport
        )

    async def discover(self):
        if self.meta is None:
            async with self.http() as c:
                r = await c.get(self.endpoint + "/.well-known/openid-configuration")
            require(r.status_code == 200, "Casdoor 发现文档不可用")
            doc = decode(r, "Casdoor 发现文档无效")
            keys = ("authorization_endpoint", "token_endpoint", "userinfo_endpoint")
            require(
                isinstance(doc.get("issuer"), str)
                and doc["issuer"].rstrip("/") == self.endpoint
                and all(
                    isinstance(doc.get(k), str)
                    and doc[k].startswith(self.endpoint + "/")
                    for k in keys
                ),
                "Casdoor 发现文档无效",
            )
            self.meta = {k: doc[k] for k in ("issuer", *keys)}

    def begin(self):
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v[1] > now}
        require(len(self.pending) < MAX_PENDING, "登录请求过多，请稍后再试")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .rstrip(b"=")
            .decode()
        )
        self.pending[state] = (verifier, now + LOGIN_TTL)
        return self.meta["authorization_endpoint"] + "?" + urlencode(
            dict(
                client_id=self.client_id,
                response_type="code",
                redirect_uri=self.redirect,
                scope="openid profile email",
                state=state,
                code_challenge=challenge,
                code_challenge_method="S256",
            )
        )

    async def exchange(self, state, code):
        entry = self.pending.pop(state, None)
        require(entry and entry[1] > time.time(), "登录状态已失效，请重新登录")
        require(isinstance(code, str) and code, "缺少授权码")
        async with self.http() as c:
            r = await c.post(
                self.meta["token_endpoint"],
                data=dict(
                    grant_type="authorization_code",
                    code=code,
                    redirect_uri=self.redirect,
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                    code_verifier=entry[0],
                ),
            )
            require(r.status_code == 200, "Casdoor 拒绝了授权码")
            token = decode(r, "Casdoor 令牌响应无效")
            access = token.get("access_token") if isinstance(token, dict) else None
            require(
                isinstance(access, str)
                and access
                and str(token.get("token_type", "")).lower() == "bearer",
                "Casdoor 令牌响应无效",
            )
            r = await c.get(
                self.meta["userinfo_endpoint"],
                headers={"authorization": "Bearer " + access},
            )
            require(r.status_code == 200, "Casdoor 用户信息不可用")
        claims = decode(r, "Casdoor 用户信息无效")
        require(isinstance(claims, dict), "Casdoor 用户信息无效")
        return self.identify(claims)

    def identify(self, claims):
        """Casdoor reports the login name in preferred_username and name."""
        names = [claims.get(k) for k in ("preferred_username", "name")]
        require(
            self.allowed
            and any(
                isinstance(n, str)
                and hmac.compare_digest(n.encode(), self.allowed.encode())
                for n in names
            ),
            "仅授权 " + (self.allowed or "指定用户") + " 登录",
        )
        return self.allowed

    def open_session(self, user):
        now = time.time()
        self.sessions = {k: v for k, v in self.sessions.items() if v[1] > now}
        if len(self.sessions) >= MAX_SESSIONS:
            del self.sessions[min(self.sessions, key=lambda k: self.sessions[k][1])]
        sid = secrets.token_urlsafe(32)
        self.sessions[sid] = (user, now + SESSION_TTL)
        return sid

    def session(self, sid):
        entry = self.sessions.get(sid)
        if not entry:
            return None
        user, expires = entry
        if expires <= time.time():
            del self.sessions[sid]
            return None
        if expires - time.time() < SESSION_TTL / 2:
            self.sessions[sid] = (user, time.time() + SESSION_TTL)
        return user

    def close_session(self, sid):
        self.sessions.pop(sid, None)
