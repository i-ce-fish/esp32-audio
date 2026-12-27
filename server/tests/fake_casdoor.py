"""In-process stand-in for the Casdoor endpoints that app.auth talks to."""

from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx

from app.auth import Auth

ISSUER = "https://login.binyu.org"
USERS = {"ok": "libinyu", "nana": "nana", "other": "someone"}


def handler(request):
    path = request.url.path
    if path == "/.well-known/openid-configuration":
        return httpx.Response(
            200,
            json=dict(
                issuer=ISSUER,
                authorization_endpoint=ISSUER + "/login/oauth/authorize",
                token_endpoint=ISSUER + "/api/login/oauth/access_token",
                userinfo_endpoint=ISSUER + "/api/userinfo",
            ),
        )
    if path == "/api/login/oauth/access_token":
        form = dict(parse_qsl(request.content.decode()))
        user = USERS.get(form.get("code"))
        if not user or not form.get("code_verifier") or form.get("client_secret") != "s":
            return httpx.Response(401, json={"error": "invalid_grant"})
        return httpx.Response(
            200, json={"access_token": "at-" + user, "token_type": "Bearer"}
        )
    if path == "/api/userinfo":
        user = request.headers.get("authorization", "").removeprefix("Bearer at-")
        return httpx.Response(
            200,
            json=dict(
                sub=f"id-{user}",
                name="nana" if user == "someone" else user.title(),
                preferred_username=user,
            ),
        )
    return httpx.Response(404)


def make_auth(transport=None):
    return Auth(
        client_id="cid",
        client_secret="s",
        redirect_uri="http://127.0.0.1/auth/callback",
        transport=transport or httpx.MockTransport(handler),
    )


def start(client):
    r = client.get("/auth/login", follow_redirects=False)
    assert r.status_code == 302
    return parse_qs(urlsplit(r.headers["location"]).query)["state"][0]


def finish(client, state, code="ok"):
    return client.get(
        "/auth/callback", params={"code": code, "state": state}, follow_redirects=False
    )


def sign_in(client, code="ok"):
    return finish(client, start(client), code)
