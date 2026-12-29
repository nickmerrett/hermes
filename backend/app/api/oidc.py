"""OpenID Connect single sign-on (authorization code flow + PKCE).

Lets Hermes delegate login to an OIDC provider (Authelia). Hermes still issues its
own JWTs afterwards, so API keys (``hrm_...``), MCP clients and every other
endpoint are unchanged, and password login keeps working as break-glass.

Flow:
  1. GET  /oidc/login     -> sets a signed, short-lived state cookie, redirects to the provider
  2. GET  /oidc/callback  -> validates state, exchanges the code (with the PKCE verifier and the
                             client secret), verifies the ID token signature/issuer/audience/expiry/
                             nonce against the provider's published keys, reads email from userinfo,
                             maps it to an EXISTING Hermes user, then redirects to the SPA with a
                             one-time ticket
  3. POST /oidc/exchange  -> the SPA swaps the ticket for Hermes access/refresh tokens

Deliberate choices:
  - No accounts are created from OIDC, and the Hermes role is never taken from IdP groups: a
    compromised or misconfigured provider cannot mint admins.
  - The first login binds the provider's stable ``sub`` to the user; later logins must match it, so
    changing an email at the provider cannot take over another Hermes account.
  - Tokens never appear in a URL (only a 60 second, single-use ticket does).
  - Only RS256 is accepted for ID tokens (no ``none``/HS256 algorithm confusion).
"""

import base64
import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta
from typing import Dict, Optional, Tuple
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from jose import JWTError, jwt
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config.settings import settings
from app.core.auth import create_access_token, create_refresh_token, is_jwt_configured
from app.core.database import get_db
from app.core.limiter import limiter
from app.models.auth_schemas import TokenResponse
from app.models.database import User

logger = logging.getLogger(__name__)

router = APIRouter()

COOKIE_NAME = "hermes_oidc"
COOKIE_PATH = "/api/auth/oidc"
COOKIE_TTL_SECONDS = 600
TICKET_TTL_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 10
CLOCK_SKEW_SECONDS = 30
STATE_TOKEN_TYPE = "oidc_state"

# ticket -> (user_id, expires_at). In memory: the backend runs a single worker, and a restart in the
# middle of a login only means the user signs in again.
_tickets: Dict[str, Tuple[int, float]] = {}


class OidcError(Exception):
    """Raised for any provider-side problem; the message is for logs only."""


class OidcExchangeRequest(BaseModel):
    ticket: str


def _client() -> httpx.AsyncClient:
    """HTTP client for talking to the provider. A function so tests can substitute a transport."""
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False)


def _issuer() -> str:
    return settings.oidc_issuer.rstrip("/")


def _require_enabled() -> None:
    if not settings.oidc_enabled or not is_jwt_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Single sign-on is not configured",
        )


def _safe_next(value: Optional[str]) -> str:
    """Only allow same-site relative paths, to prevent open redirects."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    if "\\" in value or "\r" in value or "\n" in value:
        return "/"
    return value


def _pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(64)  # 86 chars, within RFC 7636's 43-128
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _fail(reason: str) -> RedirectResponse:
    """Browser navigation, so errors go back to the login page as a fixed reason code."""
    response = RedirectResponse(url=f"/login?error=oidc_{reason}", status_code=302)
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)
    return response


def _issue_tokens(user: User) -> TokenResponse:
    token_data = {"sub": str(user.id), "email": user.email, "role": user.role}
    return TokenResponse(
        access_token=create_access_token(token_data),
        refresh_token=create_refresh_token(token_data),
        token_type="bearer",
        expires_in=settings.jwt_access_token_expire_minutes * 60,
    )


def _store_ticket(user_id: int) -> str:
    now = time.time()
    for key in [k for k, (_, exp) in _tickets.items() if exp < now]:
        _tickets.pop(key, None)
    ticket = secrets.token_urlsafe(32)
    _tickets[ticket] = (user_id, now + TICKET_TTL_SECONDS)
    return ticket


async def _discovery(client: httpx.AsyncClient) -> dict:
    response = await client.get(f"{_issuer()}/.well-known/openid-configuration")
    response.raise_for_status()
    doc = response.json()
    if str(doc.get("issuer", "")).rstrip("/") != _issuer():
        raise OidcError("discovery issuer does not match OIDC_ISSUER")
    return doc


@router.get("/status")
async def oidc_status():
    """Lets the SPA decide whether to offer single sign-on."""
    return {"enabled": settings.oidc_enabled and is_jwt_configured()}


@router.get("/login")
@limiter.limit("30/minute")
async def oidc_login(request: Request, next: str = "/"):
    """Start the flow: remember state/nonce/verifier in a signed cookie, redirect to the provider."""
    _require_enabled()

    try:
        async with _client() as client:
            doc = await _discovery(client)
        authorization_endpoint = doc["authorization_endpoint"]
    except (httpx.HTTPError, ValueError, KeyError, OidcError) as exc:
        logger.warning("OIDC discovery failed: %s", type(exc).__name__)
        return _fail("unavailable")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier, challenge = _pkce_pair()

    cookie_value = jwt.encode(
        {
            "type": STATE_TOKEN_TYPE,
            "state": state,
            "nonce": nonce,
            "verifier": verifier,
            "next": _safe_next(next),
            "exp": datetime.utcnow() + timedelta(seconds=COOKIE_TTL_SECONDS),
        },
        settings.jwt_secret_key,
        algorithm=settings.jwt_algorithm,
    )

    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.oidc_client_id,
            "redirect_uri": settings.oidc_redirect_uri,
            "scope": "openid profile email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    response = RedirectResponse(url=f"{authorization_endpoint}?{query}", status_code=302)
    response.set_cookie(
        COOKIE_NAME,
        cookie_value,
        max_age=COOKIE_TTL_SECONDS,
        httponly=True,
        secure=settings.oidc_redirect_uri.startswith("https://"),
        samesite="lax",  # must be sent on the top-level redirect back from the provider
        path=COOKIE_PATH,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/callback")
@limiter.limit("30/minute")
async def oidc_callback(
    request: Request,
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """Finish the flow and hand the SPA a one-time ticket."""
    _require_enabled()

    if error:
        logger.info("OIDC provider returned an error: %s", error[:64])
        return _fail("denied")

    # 1. The state cookie proves this browser started the flow.
    cookie = request.cookies.get(COOKIE_NAME)
    if not cookie or not state or not code:
        return _fail("state")
    try:
        flow = jwt.decode(cookie, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    except JWTError:
        return _fail("state")
    if flow.get("type") != STATE_TOKEN_TYPE or not secrets.compare_digest(str(flow.get("state", "")), state):
        return _fail("state")

    # 2. Exchange the code and verify everything the provider tells us.
    try:
        async with _client() as client:
            doc = await _discovery(client)

            token_response = await client.post(
                doc["token_endpoint"],
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": settings.oidc_redirect_uri,
                    "code_verifier": flow["verifier"],
                },
                auth=(settings.oidc_client_id, settings.oidc_client_secret),
            )
            token_response.raise_for_status()
            tokens = token_response.json()
            id_token = tokens["id_token"]
            access_token = tokens["access_token"]

            jwks_response = await client.get(doc["jwks_uri"])
            jwks_response.raise_for_status()
            jwks = jwks_response.json()

            claims = jwt.decode(
                id_token,
                jwks,
                algorithms=["RS256"],
                audience=settings.oidc_client_id,
                issuer=_issuer(),
                options={"verify_at_hash": False, "leeway": CLOCK_SKEW_SECONDS},
            )
            if not secrets.compare_digest(str(claims.get("nonce", "")), str(flow["nonce"])):
                raise OidcError("nonce mismatch")
            subject = str(claims["sub"])

            # Authelia keeps identity claims out of the ID token; they come from userinfo.
            userinfo_response = await client.get(
                doc["userinfo_endpoint"], headers={"Authorization": f"Bearer {access_token}"}
            )
            userinfo_response.raise_for_status()
            userinfo = userinfo_response.json()
            if str(userinfo.get("sub")) != subject:
                raise OidcError("userinfo subject does not match ID token")
    except (httpx.HTTPError, JWTError, ValueError, KeyError, OidcError) as exc:
        # Type only: the message can contain token fragments.
        logger.warning("OIDC callback rejected: %s", type(exc).__name__)
        return _fail("failed")

    # 3. Map to an existing Hermes user. Never create one.
    email = str(userinfo.get("email") or "").strip()
    if not email or userinfo.get("email_verified") is False:
        return _fail("email")

    user = db.query(User).filter(func.lower(User.email) == email.lower()).first()
    if not user:
        logger.warning("OIDC login for an email with no Hermes account")
        return _fail("no_account")
    if not user.is_active:
        return _fail("disabled")

    bound = f"{_issuer()}|{subject}"
    if user.oidc_sub is None:
        user.oidc_sub = bound
    elif not secrets.compare_digest(user.oidc_sub, bound):
        logger.warning("OIDC subject mismatch for user id %s", user.id)
        return _fail("subject")

    user.last_login = datetime.utcnow()
    db.commit()

    ticket = _store_ticket(user.id)
    response = RedirectResponse(
        url="/auth/callback?" + urlencode({"ticket": ticket, "next": _safe_next(flow.get("next"))}),
        status_code=302,
    )
    response.delete_cookie(COOKIE_NAME, path=COOKIE_PATH)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/exchange", response_model=TokenResponse)
@limiter.limit("30/minute")
async def oidc_exchange(request: Request, body: OidcExchangeRequest, db: Session = Depends(get_db)):
    """Swap the single-use ticket for Hermes tokens."""
    entry = _tickets.pop(body.ticket, None)
    if not entry or entry[1] < time.time():
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired sign-in ticket")

    user = db.query(User).filter(User.id == entry[0]).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found or disabled")
    return _issue_tokens(user)
