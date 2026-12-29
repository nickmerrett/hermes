"""
Tests for app/api/oidc.py (OpenID Connect single sign-on).

Self-contained on purpose: builds its own small FastAPI app and in-memory database
and talks to a fake identity provider through httpx.MockTransport, so it needs no
network and none of the heavy application dependencies.
"""

import base64
import hashlib
import json
import os
import time
from datetime import datetime
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-testing-only")

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwk, jwt
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api import oidc
from app.config.settings import settings
from app.core.auth import decode_token, password_hash
from app.core.database import get_db
from app.core.limiter import limiter
from app.models.database import Base, User

ISSUER = "https://auth.example.test"
CLIENT_ID = "hermes"
CLIENT_SECRET = "s3cret-s3cret-s3cret"
REDIRECT_URI = "https://hermes.example.test/api/auth/oidc/callback"
USER_EMAIL = "nick@example.test"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _make_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    public = jwk.construct(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode(), "RS256").to_dict()
    public.update({"kid": "k1", "use": "sig", "alg": "RS256"})
    return pem.decode(), public


SIGNING_PEM, PUBLIC_JWK = _make_key()
OTHER_PEM, _ = _make_key()


class FakeProvider:
    """Just enough of an OIDC provider; every knob a test may want to break is an attribute."""

    def __init__(self):
        self.sub = "11111111-1111-4111-8111-111111111111"
        self.email = USER_EMAIL
        self.email_verified = True
        self.audience = CLIENT_ID
        self.issuer_in_token = ISSUER
        self.sign_with = SIGNING_PEM
        self.algorithm = "RS256"
        self.nonce_override = None
        self.userinfo_sub = None
        self.discovery_issuer = ISSUER
        self.expires_in = 3600
        self.challenge = None  # captured from the authorization request
        self.last_nonce = None
        self.token_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.discovery_issuer,
                "authorization_endpoint": f"{ISSUER}/api/oidc/authorization",
                "token_endpoint": f"{ISSUER}/api/oidc/token",
                "userinfo_endpoint": f"{ISSUER}/api/oidc/userinfo",
                "jwks_uri": f"{ISSUER}/jwks.json",
            })
        if path == "/jwks.json":
            return httpx.Response(200, json={"keys": [PUBLIC_JWK]})
        if path == "/api/oidc/token":
            self.token_calls += 1
            expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            if request.headers.get("authorization") != expected:
                return httpx.Response(401, json={"error": "invalid_client"})
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if form.get("grant_type") != "authorization_code" or form.get("redirect_uri") != REDIRECT_URI:
                return httpx.Response(400, json={"error": "invalid_request"})
            # PKCE: the verifier must hash to the challenge sent on the authorization request.
            if _b64(hashlib.sha256(form["code_verifier"].encode()).digest()) != self.challenge:
                return httpx.Response(400, json={"error": "invalid_grant"})
            now = int(time.time())
            claims = {
                "iss": self.issuer_in_token, "sub": self.sub, "aud": self.audience,
                "iat": now, "exp": now + self.expires_in,
                "nonce": self.nonce_override or self.last_nonce,
            }
            key = self.sign_with if self.algorithm == "RS256" else "shared-secret"
            id_token = jwt.encode(claims, key, algorithm=self.algorithm, headers={"kid": "k1"})
            return httpx.Response(200, json={
                "access_token": "opaque-access-token", "id_token": id_token, "token_type": "bearer",
            })
        if path == "/api/oidc/userinfo":
            if request.headers.get("authorization") != "Bearer opaque-access-token":
                return httpx.Response(401)
            return httpx.Response(200, json={
                "sub": self.userinfo_sub or self.sub,
                "email": self.email,
                "email_verified": self.email_verified,
            })
        return httpx.Response(404)


@pytest.fixture()
def provider(monkeypatch):
    fake = FakeProvider()
    transport = httpx.MockTransport(fake.handler)
    monkeypatch.setattr(oidc, "_client", lambda: httpx.AsyncClient(transport=transport, timeout=5))
    return fake


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(autocommit=False, autoflush=False, bind=engine)()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret_key", "test-secret-key-for-testing-only")
    monkeypatch.setattr(settings, "oidc_issuer", ISSUER)
    monkeypatch.setattr(settings, "oidc_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "oidc_client_secret", CLIENT_SECRET)
    monkeypatch.setattr(settings, "oidc_redirect_uri", REDIRECT_URI)
    limiter.reset()
    oidc._tickets.clear()


@pytest.fixture()
def client(db):
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(oidc.router, prefix="/api/auth/oidc")
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app, base_url="https://hermes.example.test", follow_redirects=False) as c:
        yield c


@pytest.fixture()
def user(db):
    row = User(email=USER_EMAIL, hashed_password=password_hash("pw-pw-pw-pw"), role="user",
               is_active=True, created_at=datetime.utcnow())
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def start_login(client, provider, next_path=None):
    """Run /login and capture what a provider would see. Returns (state, authorize_params)."""
    url = "/api/auth/oidc/login" + (f"?next={next_path}" if next_path is not None else "")
    response = client.get(url)
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    params = {k: v[0] for k, v in parse_qs(location.query).items()}
    provider.challenge = params["code_challenge"]
    provider.last_nonce = params["nonce"]
    return params["state"], params, response


def callback(client, state, code="auth-code"):
    return client.get(f"/api/auth/oidc/callback?code={code}&state={state}")


def error_of(response):
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("/login?error=oidc_"), location
    return location.split("error=oidc_")[1]


class TestStatusAndConfig:
    def test_status_enabled(self, client):
        assert client.get("/api/auth/oidc/status").json() == {"enabled": True}

    def test_status_disabled_when_unconfigured(self, client, monkeypatch):
        monkeypatch.setattr(settings, "oidc_client_secret", "")
        assert client.get("/api/auth/oidc/status").json() == {"enabled": False}

    def test_login_returns_503_when_unconfigured(self, client, monkeypatch):
        monkeypatch.setattr(settings, "oidc_issuer", "")
        assert client.get("/api/auth/oidc/login").status_code == 503

    def test_callback_returns_503_when_unconfigured(self, client, monkeypatch):
        monkeypatch.setattr(settings, "oidc_issuer", "")
        assert client.get("/api/auth/oidc/callback?code=x&state=y").status_code == 503


class TestLogin:
    def test_redirects_to_provider_with_pkce(self, client, provider):
        state, params, response = start_login(client, provider)
        assert response.headers["location"].startswith(f"{ISSUER}/api/oidc/authorization?")
        assert params["response_type"] == "code"
        assert params["client_id"] == CLIENT_ID
        assert params["redirect_uri"] == REDIRECT_URI
        assert params["code_challenge_method"] == "S256"
        assert "openid" in params["scope"].split()
        assert len(params["state"]) >= 32 and len(params["nonce"]) >= 32

    def test_state_cookie_is_httponly_secure_lax_and_scoped(self, client, provider):
        _, _, response = start_login(client, provider)
        cookie = response.headers["set-cookie"].lower()
        assert "hermes_oidc=" in cookie
        assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
        assert "path=/api/auth/oidc" in cookie
        assert response.headers["cache-control"] == "no-store"

    def test_provider_down_returns_to_login_page(self, client, monkeypatch):
        def boom(request):
            raise httpx.ConnectError("down")
        transport = httpx.MockTransport(boom)
        monkeypatch.setattr(oidc, "_client", lambda: httpx.AsyncClient(transport=transport))
        assert error_of(client.get("/api/auth/oidc/login")) == "unavailable"

    def test_discovery_issuer_mismatch_is_refused(self, client, provider):
        provider.discovery_issuer = "https://evil.example.test"
        assert error_of(client.get("/api/auth/oidc/login")) == "unavailable"


class TestHappyPath:
    def test_full_flow_issues_hermes_tokens(self, client, provider, user):
        state, _, _ = start_login(client, provider, next_path="/analytics")
        response = callback(client, state)
        assert response.status_code == 302
        location = urlparse(response.headers["location"])
        assert location.path == "/auth/callback"
        query = {k: v[0] for k, v in parse_qs(location.query).items()}
        assert query["next"] == "/analytics"
        assert "access_token" not in response.headers["location"]  # tokens never ride in a URL

        exchanged = client.post("/api/auth/oidc/exchange", json={"ticket": query["ticket"]})
        assert exchanged.status_code == 200
        body = exchanged.json()
        access = decode_token(body["access_token"])
        assert access["sub"] == str(user.id) and access["email"] == USER_EMAIL and access["type"] == "access"
        assert decode_token(body["refresh_token"])["type"] == "refresh"

    def test_state_cookie_is_cleared_after_callback(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        response = callback(client, state)
        assert "hermes_oidc=" in response.headers["set-cookie"]
        assert "max-age=0" in response.headers["set-cookie"].lower()

    def test_first_login_binds_subject_and_sets_last_login(self, client, provider, user, db):
        state, _, _ = start_login(client, provider)
        callback(client, state)
        db.refresh(user)
        assert user.oidc_sub == f"{ISSUER}|{provider.sub}"
        assert user.last_login is not None

    def test_email_match_ignores_case(self, client, provider, user):
        provider.email = USER_EMAIL.upper()
        state, _, _ = start_login(client, provider)
        assert "ticket=" in callback(client, state).headers["location"]

    def test_same_subject_can_log_in_again(self, client, provider, user):
        for _ in range(2):
            state, _, _ = start_login(client, provider)
            assert "ticket=" in callback(client, state).headers["location"]

    def test_role_is_never_taken_from_the_provider(self, client, provider, user, db):
        state, _, _ = start_login(client, provider)
        ticket = parse_qs(urlparse(callback(client, state).headers["location"]).query)["ticket"][0]
        body = client.post("/api/auth/oidc/exchange", json={"ticket": ticket}).json()
        assert decode_token(body["access_token"])["role"] == "user"


class TestAccountMapping:
    def test_unknown_email_is_refused_and_no_account_is_created(self, client, provider, db):
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "no_account"
        assert db.query(User).count() == 0

    def test_inactive_user_is_refused(self, client, provider, user, db):
        user.is_active = False
        db.commit()
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "disabled"

    def test_different_subject_for_a_bound_user_is_refused(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        callback(client, state)  # binds the first subject
        provider.sub = "22222222-2222-4222-8222-222222222222"
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "subject"

    def test_unverified_email_is_refused(self, client, provider, user):
        provider.email_verified = False
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "email"

    def test_missing_email_is_refused(self, client, provider, user):
        provider.email = ""
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "email"


class TestCallbackRejections:
    def test_missing_state_cookie(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        client.cookies.clear()
        assert error_of(callback(client, state)) == "state"

    def test_state_mismatch(self, client, provider, user):
        start_login(client, provider)
        assert error_of(callback(client, "not-the-state")) == "state"

    def test_missing_code(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        assert error_of(client.get(f"/api/auth/oidc/callback?state={state}")) == "state"

    def test_provider_error_parameter(self, client, provider, user):
        start_login(client, provider)
        assert error_of(client.get("/api/auth/oidc/callback?error=access_denied")) == "denied"

    def test_forged_state_cookie_is_rejected(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        forged = jwt.encode(
            {"type": "oidc_state", "state": state, "nonce": provider.last_nonce, "verifier": "x" * 60,
             "next": "/", "exp": int(time.time()) + 600},
            "some-other-secret", algorithm="HS256")
        client.cookies.clear()
        client.cookies.set("hermes_oidc", forged, path="/api/auth/oidc")
        assert error_of(callback(client, state)) == "state"

    def test_expired_state_cookie_is_rejected(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        expired = jwt.encode(
            {"type": "oidc_state", "state": state, "nonce": "n", "verifier": "v", "next": "/",
             "exp": int(time.time()) - 5},
            settings.jwt_secret_key, algorithm=settings.jwt_algorithm)
        client.cookies.clear()
        client.cookies.set("hermes_oidc", expired, path="/api/auth/oidc")
        assert error_of(callback(client, state)) == "state"

    def test_a_hermes_access_token_cannot_be_used_as_state_cookie(self, client, provider, user):
        from app.core.auth import create_access_token
        state, _, _ = start_login(client, provider)
        client.cookies.clear()
        client.cookies.set("hermes_oidc", create_access_token({"sub": "1"}), path="/api/auth/oidc")
        assert error_of(callback(client, state)) == "state"

    @pytest.mark.parametrize("attr,value", [
        ("audience", "some-other-client"),
        ("issuer_in_token", "https://evil.example.test"),
        ("nonce_override", "wrong-nonce"),
        ("expires_in", -3600),
        ("sign_with", OTHER_PEM),
    ])
    def test_bad_id_token_is_rejected(self, client, provider, user, attr, value):
        setattr(provider, attr, value)
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "failed"

    def test_hs256_id_token_is_rejected(self, client, provider, user):
        provider.algorithm = "HS256"
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "failed"

    def test_userinfo_subject_must_match_id_token(self, client, provider, user):
        provider.userinfo_sub = "someone-else"
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "failed"

    def test_token_endpoint_failure(self, client, provider, user, monkeypatch):
        monkeypatch.setattr(settings, "oidc_client_secret", "wrong-secret")
        state, _, _ = start_login(client, provider)
        assert error_of(callback(client, state)) == "failed"

    def test_pkce_verifier_must_match(self, client, provider, user):
        state, _, _ = start_login(client, provider)
        provider.challenge = "a-different-challenge"
        assert error_of(callback(client, state)) == "failed"


class TestOpenRedirect:
    @pytest.mark.parametrize("bad", ["//evil.example.test", "https://evil.example.test", "evil", "/\\evil.example.test"])
    def test_unsafe_next_falls_back_to_root(self, client, provider, user, bad):
        state, _, _ = start_login(client, provider, next_path=bad)
        query = parse_qs(urlparse(callback(client, state).headers["location"]).query)
        assert query["next"] == ["/"]


class TestExchange:
    def _ticket(self, client, provider):
        state, _, _ = start_login(client, provider)
        return parse_qs(urlparse(callback(client, state).headers["location"]).query)["ticket"][0]

    def test_ticket_is_single_use(self, client, provider, user):
        ticket = self._ticket(client, provider)
        assert client.post("/api/auth/oidc/exchange", json={"ticket": ticket}).status_code == 200
        assert client.post("/api/auth/oidc/exchange", json={"ticket": ticket}).status_code == 401

    def test_unknown_ticket(self, client):
        assert client.post("/api/auth/oidc/exchange", json={"ticket": "nope"}).status_code == 401

    def test_expired_ticket(self, client, provider, user):
        ticket = self._ticket(client, provider)
        oidc._tickets[ticket] = (oidc._tickets[ticket][0], time.time() - 1)
        assert client.post("/api/auth/oidc/exchange", json={"ticket": ticket}).status_code == 401

    def test_user_disabled_between_callback_and_exchange(self, client, provider, user, db):
        ticket = self._ticket(client, provider)
        user.is_active = False
        db.commit()
        assert client.post("/api/auth/oidc/exchange", json={"ticket": ticket}).status_code == 401

    def test_missing_ticket_field(self, client):
        assert client.post("/api/auth/oidc/exchange", json={}).status_code == 422
