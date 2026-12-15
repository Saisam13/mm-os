"""Session endpoints -- Google OIDC (login + self-service linking) and PIN login, logout.
Owned by A1 (Identity).

Owner ruling, 24 Aug 2026 (handoff/ORCHESTRATOR.md "Owner decisions taken mid-run"), which
modifies the locked docs/04-auth-flow.md "Google Workspace OIDC, locked to hd=m-mines.com"
decision:

  * All 73 employees get a local PIN account on import, corporate addresses included.
    Employee-code + PIN is the universal day-one path; nobody waits on a mailbox.
  * Google sign-in is open to ANY address, personal gmail.com included.
  * A link-your-Google-account flow attaches a verified Google identity to the
    CURRENTLY AUTHENTICATED user only, never resolved from anything in the callback.
    login_email is set, auth_type flips to 'google', and pin_hash is kept so PIN
    login keeps working.
  * hd == google_hosted_domain is enforced only for auto-provisioning -- a Google
    identity that does not match any existing user's login_email must still be a
    corporate account, so a stranger cannot manufacture themselves an account. An
    identity that DOES match an existing user's login_email (because it was linked from
    an authenticated session) is accepted regardless of domain.

See handoff/a1-identity.md ## Deviations and ## Assumptions for the full reasoning.

Owner ruling, 25 Sep 2026 (docs/16-decisions.md D-2026-09-25-2, app/onboarding.py): people are
pre-created from the people sheet, and Google sign-in now has a first-time step instead of a
flat refusal:

  * official email matches an account -> signed in; the shell then asks them once to confirm
    their employee code and set a PIN (`needs_onboarding` on /api/me, POST /onboard).
  * a personal Gmail the sheet listed for someone -> no session yet; the person must type
    that someone's employee code (and set a PIN) first. Afterwards it signs in directly.
  * a company (hd) address with no account -> confirm an employee code, then an account in
    department "Unassigned" with each service's lowest role.
  * any other address -> refused, exactly as before (hd_mismatch).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode

import uuid

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
import jwt
from jwt.exceptions import PyJWTError as JWTError
from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from ..config import settings
from ..db import get_db
from ..departments import UNASSIGNED, normalize_code
from ..deps import audit, client_ip, current_session, current_user, authenticated_user
from ..authorization import revoke_identity
from ..models import Employee, Session, User
from ..onboarding import PersonalEmail, grant_lowest_roles, needs_onboarding
from ..provision import clear_must_change, label_from_email, must_change_pin
from ..ratelimit import check_rate_limit
from ..security import hash_pin, new_session_token, session_expiry, verify_pin

router = APIRouter()

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

OAUTH_COOKIE_NAME = "mmos_oauth"
OAUTH_COOKIE_TTL_SECONDS = 600  # 10 minutes -- long enough for a Google round trip

# Same generic message for every login failure, PIN or Google, wrong code or wrong PIN or
# locked -- never gives an attacker a signal about which part was wrong.
GENERIC_PIN_ERROR = {"error": "invalid_credentials", "message": "Incorrect employee code or PIN."}


# -- rate limit: per-IP PIN attempts (B3 security review, HIGH finding) -----------------
# Employee codes are guessable (MM + digits) and the per-user lockout in pin_login() only
# protects ONE account at a time -- without this, a single attacker could walk every
# employee code with junk PINs and lock all 73 accounts out of MM OS within seconds.
#
# L1/L2 phase (28 Aug 2026): this used to be an in-process deque, so with more than one
# worker each process kept its own budget and the throttle became N times weaker -- the
# reason the deployment was pinned to `--workers 1`. It now shares one budget across every
# worker through the `rate_limits` table (app/ratelimit.py): same 60/min window, same
# "over-budget requests write nothing" property, but correct regardless of replica count.
# Keyed by IP (pre-authentication), namespaced "pin:" so it never collides with tokens.py's
# per-user "token:" buckets in the same shared table.
_PIN_RATE_LIMIT = 60
_PIN_RATE_WINDOW_SECONDS = 60.0


# -- the oauth state+PKCE cookie ---------------------------------------------
# No signing/session library is in requirements.txt, so this is hand-rolled HMAC over the
# mounted RSA signing key file's bytes (a secret already provisioned for us, shared across
# every worker process since it is the one thing Coolify mounts identically everywhere --
# see docs/04-auth-flow.md "Key management"). This never touches app/security.py.
def _oauth_secret() -> bytes:
    path = settings().signing_key_path
    if path.exists():
        return path.read_bytes()
    return b"mmos-dev-oauth-secret"  # only reachable if security.py has not run yet


def _sign_oauth_cookie(payload: str) -> str:
    mac = hmac.new(_oauth_secret(), payload.encode(), hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(payload.encode()).decode() + "." + mac


def _read_oauth_cookie(raw: str) -> dict | None:
    try:
        body_b64, mac = raw.rsplit(".", 1)
        payload = base64.urlsafe_b64decode(body_b64.encode()).decode()
    except (ValueError, UnicodeDecodeError, base64.binascii.Error):
        return None
    expected = hmac.new(_oauth_secret(), payload.encode(), hashlib.sha256).hexdigest()
    if not secrets.compare_digest(mac, expected):
        return None
    return dict(parse_qsl(payload))


def _make_oauth_cookie(
    *, state: str, code_verifier: str, next_path: str, nonce: str, purpose: str = "login", linking_user_id=None
) -> str:
    exp = int(time.time()) + OAUTH_COOKIE_TTL_SECONDS
    fields = {
        "state": state,
        "nonce": nonce,
        "code_verifier": code_verifier,
        "next": next_path,
        "exp": str(exp),
        "purpose": purpose,
    }
    if linking_user_id is not None:
        fields["uid"] = str(linking_user_id)
    return _sign_oauth_cookie(urlencode(fields))


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:64]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _safe_next(next_: str | None) -> str:
    """Only ever redirect somewhere inside our own shell -- never an open redirect."""
    if (next_ and next_.startswith("/") and not next_.startswith("//")
            and "\\" not in next_ and not any(ord(c) < 32 or ord(c) == 127 for c in next_)):
        return next_
    return "/"


# -- cookies (session + oauth state) -----------------------------------------
def _cookie_kwargs(*, max_age: int) -> dict:
    cfg = settings()
    kwargs = dict(
        httponly=True,
        secure=cfg.cookie_secure,
        samesite="lax",
        max_age=max_age,
        path="/",
    )
    # An empty MMOS_COOKIE_DOMAIN (as in tests) must not become an explicit empty Domain=
    # attribute -- that would target no host at all and the cookie would never come back.
    if cfg.cookie_domain:
        kwargs["domain"] = cfg.cookie_domain
    return kwargs


def _set_session_cookie(response, raw_token: str) -> None:
    cfg = settings()
    response.set_cookie(cfg.cookie_name, raw_token, **_cookie_kwargs(max_age=cfg.session_ttl_hours * 3600))


def _clear_session_cookie(response) -> None:
    cfg = settings()
    response.delete_cookie(cfg.cookie_name, path="/", domain=cfg.cookie_domain or None)


def _set_oauth_cookie(response, value: str) -> None:
    response.set_cookie(OAUTH_COOKIE_NAME, value, **_cookie_kwargs(max_age=OAUTH_COOKIE_TTL_SECONDS))


def _clear_oauth_cookie(response) -> None:
    response.delete_cookie(OAUTH_COOKIE_NAME, path="/", domain=settings().cookie_domain or None)


def _issue_session(db: OrmSession, user: User, request: Request, *, auth_method: str = "google") -> str:
    raw, token_hash = new_session_token()
    db.add(
        Session(
            user_id=user.id,
            token_hash=token_hash,
            auth_method=auth_method,
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
            expires_at=session_expiry(),
        )
    )
    user.last_login_at = datetime.now(timezone.utc)
    return raw


class _AuthDenied(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message


# -- Google OIDC: login -------------------------------------------------------
@router.get("/google/start")
def google_start(request: Request, next: str = "/"):
    cfg = settings()
    next_path = _safe_next(next)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(32)
    code_verifier, code_challenge = _pkce_pair()

    params = {
        "client_id": cfg.google_client_id,
        "redirect_uri": cfg.redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        # No `hd` hint (25 Sep 2026): it narrows Google's account chooser to company accounts,
        # and a personal Gmail listed in the people sheet must be pickable too. The hint never
        # decided anything -- _complete_google_login checks the id_token's claims.
        "prompt": "select_account",
    }
    resp = RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=302)
    cookie_val = _make_oauth_cookie(state=state, code_verifier=code_verifier, nonce=nonce, next_path=next_path, purpose="login")
    _set_oauth_cookie(resp, cookie_val)
    return resp


# -- Google OIDC: self-service account linking --------------------------------
@router.get("/google/link/start")
def google_link_start(request: Request, next: str = "/", user: User = Depends(current_user)):
    """Requires an already-authenticated session (PIN or Google). Deliberately sends no
    hd hint -- linking accepts any verified Google account, personal ones included."""
    cfg = settings()
    next_path = _safe_next(next)
    state = secrets.token_urlsafe(24)
    nonce = secrets.token_urlsafe(32)
    code_verifier, code_challenge = _pkce_pair()

    params = {
        "client_id": cfg.google_client_id,
        "redirect_uri": cfg.redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    resp = RedirectResponse(f"{GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=302)
    cookie_val = _make_oauth_cookie(
        state=state, code_verifier=code_verifier, nonce=nonce, next_path=next_path, purpose="link", linking_user_id=user.id
    )
    _set_oauth_cookie(resp, cookie_val)
    return resp


def _fetch_google_claims(code: str, code_verifier: str) -> dict:
    """Exchange the code, then verify the id_token's signature and the claims that hold
    regardless of purpose: aud/iss/exp (via jwt.decode) and email_verified.

    hd is deliberately NOT checked here -- the caller decides whether it applies (see
    _complete_google_login vs _complete_google_link).

    Both network calls go through module-level httpx.post / httpx.get so tests can
    monkeypatch them at that boundary -- no live Google calls happen in the test suite.
    """
    log = logging.getLogger(__name__)
    cfg = settings()
    log.info("Google OAuth: redirect_uri=%s, client_id=%s…%s",
             cfg.redirect_uri, cfg.google_client_id[:8], cfg.google_client_id[-4:])
    token_resp = httpx.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": cfg.google_client_id,
            "client_secret": cfg.google_client_secret,
            "redirect_uri": cfg.redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": code_verifier,
        },
        timeout=10,
    )
    if token_resp.status_code != 200:
        log.error("Google token exchange failed: %s %s", token_resp.status_code, token_resp.text[:500])
        raise _AuthDenied("token_exchange_failed", "Could not sign in with Google.")
    token_data = token_resp.json()
    id_token = token_data.get("id_token")
    access_token = token_data.get("access_token")
    if not id_token:
        log.error("Google token response missing id_token: %s", token_resp.text[:500])
        raise _AuthDenied("token_exchange_failed", "Could not sign in with Google.")

    try:
        header = jwt.get_unverified_header(id_token)
    except JWTError as exc:
        log.error("Google id_token header parse failed: %s", exc)
        raise _AuthDenied("invalid_token", "Could not verify Google sign-in.")

    jwks_resp = httpx.get(GOOGLE_JWKS_URL, timeout=10)
    if jwks_resp.status_code != 200:
        log.error("Google JWKS fetch failed: %s", jwks_resp.status_code)
        raise _AuthDenied("invalid_token", "Could not verify Google sign-in.")
    key = next((k for k in jwks_resp.json().get("keys", []) if k.get("kid") == header.get("kid")), None)
    if key is None:
        log.error("Google JWKS kid=%s not found in keys", header.get("kid"))
        raise _AuthDenied("invalid_token", "Could not verify Google sign-in.")

    try:
        claims = jwt.decode(
            id_token,
            jwt.PyJWK.from_dict(key, algorithm="RS256"),
            algorithms=["RS256"],
            audience=cfg.google_client_id,
            issuer=list(GOOGLE_ISSUERS),
            leeway=cfg.clock_skew_seconds,
            options={"require": ["iss", "aud", "exp", "iat", "sub"]},
        )
    except JWTError as exc:
        log.error("Google id_token verification failed: %s", exc)
        raise _AuthDenied("invalid_token", "Could not verify Google sign-in.")

    # aud, iss, exp are enforced by jwt.decode above.
    if claims.get("at_hash"):
        if not isinstance(access_token, str):
            raise _AuthDenied("invalid_token", "Could not verify Google sign-in.")
        expected = base64.urlsafe_b64encode(hashlib.sha256(access_token.encode()).digest()[:16]).rstrip(b"=").decode()
        if not isinstance(claims["at_hash"], str) or not hmac.compare_digest(claims["at_hash"], expected):
            raise _AuthDenied("invalid_token", "Could not verify Google sign-in.")
    if claims.get("email_verified") is not True:
        raise _AuthDenied("email_not_verified", "Your Google email is not verified.")
    return claims


ONBOARD_COOKIE_NAME = "mmos_onboard"
ONBOARD_COOKIE_TTL_SECONDS = 900  # 15 minutes to type a code and choose a PIN
_ONBOARD_RATE_LIMIT = 20
WELCOME_PATH = "/welcome"


def _to_welcome(fields: dict, *, mode: str, email: str, name: str | None, uid=None):
    """No session yet: park the verified Google identity in a short-lived signed cookie and
    send the browser to the confirm-your-code page."""
    payload = {
        "mode": mode, "email": email, "name": name or "",
        "next": _safe_next(fields.get("next")),
        "exp": str(int(time.time()) + ONBOARD_COOKIE_TTL_SECONDS),
    }
    if uid is not None:
        payload["uid"] = str(uid)
    resp = RedirectResponse(WELCOME_PATH, status_code=302)
    resp.set_cookie(ONBOARD_COOKIE_NAME, _sign_oauth_cookie(urlencode(payload)),
                    **_cookie_kwargs(max_age=ONBOARD_COOKIE_TTL_SECONDS))
    _clear_oauth_cookie(resp)
    return resp


def _read_onboard_cookie(request: Request) -> dict | None:
    raw = request.cookies.get(ONBOARD_COOKIE_NAME)
    fields = _read_oauth_cookie(raw) if raw else None
    if not fields or int(fields.get("exp", 0)) < time.time():
        return None
    return fields


def _clear_onboard_cookie(response) -> None:
    response.delete_cookie(ONBOARD_COOKIE_NAME, path="/", domain=settings().cookie_domain or None)


def _complete_google_login(request: Request, db: OrmSession, fields: dict, claims: dict, ip: str):
    """Plain (unauthenticated) Google sign-in. An address that is some user's login_email
    signs straight in, whatever its domain (a linked personal address included, see
    _complete_google_link). Otherwise: a personal address the people sheet listed goes to
    the confirm-your-code step for that person; a company (hd) address goes to the
    confirm-your-code step for a new Unassigned account; anything else is refused.
    """
    cfg = settings()
    email = (claims.get("email") or "").strip().lower()
    user = db.scalar(select(User).where(func.lower(User.login_email) == email)) if email else None

    if user is None and email:
        listed = db.get(PersonalEmail, email)
        owner = db.get(User, listed.user_id) if listed else None
        if owner is not None and owner.is_active:
            if listed.verified_at is not None:
                user = owner
            else:
                audit(db, action="login.google.onboard", actor_user_id=owner.id, ip=ip, mode="personal")
                db.commit()
                return _to_welcome(fields, mode="personal", email=email, name=claims.get("name"), uid=owner.id)

    if user is None:
        # hd is checked first so a non-corporate identity is always rejected distinctly
        # (hd_mismatch): an unknown personal address never gets an account.
        if claims.get("hd") != cfg.google_hosted_domain:
            audit(db, action="login.google.denied", ip=ip, reason="hd_mismatch")
            db.commit()
            raise HTTPException(401, {"error": "hd_mismatch", "message": "Sign in with your MiniMines Google account."})
        audit(db, action="login.google.onboard", ip=ip, mode="new", email=email)
        db.commit()
        return _to_welcome(fields, mode="new", email=email, name=claims.get("name"))

    if not user.is_active or user.employee.status != "active":
        # Same generic signal as "no such email" -- never confirms a deactivated account exists.
        audit(db, action="login.google.denied", ip=ip, reason="unknown_user", email=email)
        db.commit()
        raise HTTPException(401, {"error": "unknown_user", "message": "No MM OS account for this email."})

    raw = _issue_session(db, user, request)
    audit(db, action="login.google", actor_user_id=user.id, ip=ip)
    db.commit()

    resp = RedirectResponse(_safe_next(fields.get("next")), status_code=302)
    _set_session_cookie(resp, raw)
    _clear_oauth_cookie(resp)
    return resp


def _complete_google_link(request: Request, db: OrmSession, fields: dict, claims: dict, ip: str):
    """Attach a verified Google identity to the CURRENTLY AUTHENTICATED user only. The
    target user is resolved from the live mmos_session cookie -- never from the claims,
    never from anything the client sent in this request. That is what makes accepting a
    personal address safe: the person already proved control of the MM OS account with
    their PIN, and is now proving control of the Google account on top of that.
    """
    try:
        sess = current_session(request, db)
        user = current_user(authenticated_user(sess, db), db, sess)
    except HTTPException:
        audit(db, action="login.google.denied", ip=ip, reason="link_session_expired")
        db.commit()
        raise HTTPException(401, {"error": "link_session_expired", "message": "Sign in again before linking Google."})

    if fields.get("uid") != str(user.id):
        # The signed-in session changed between /link/start and this callback. Abort
        # rather than silently linking to whoever happens to be signed in now.
        audit(db, action="login.google.denied", actor_user_id=user.id, ip=ip, reason="link_session_mismatch")
        db.commit()
        raise HTTPException(409, {"error": "link_session_mismatch", "message": "Sign-in changed mid-flow. Please try linking again."})

    email = claims.get("email")
    other = db.scalar(select(User).where(User.login_email == email, User.id != user.id))
    if other is not None:
        # Deliberately generic: must not confirm or deny whose account it is already on.
        audit(db, action="login.google.denied", actor_user_id=user.id, ip=ip, reason="already_linked")
        db.commit()
        raise HTTPException(409, {"error": "google_account_already_linked", "message": "This Google account is already linked to a different MM OS user."})

    user.login_email = email
    user.auth_type = "google"  # pin_hash is left untouched -- PIN login keeps working
    audit(db, action="login.google.linked", actor_user_id=user.id, ip=ip)
    db.commit()

    resp = RedirectResponse(_safe_next(fields.get("next")), status_code=302)
    _clear_oauth_cookie(resp)
    return resp


@router.get("/google/callback")
def google_callback(request: Request, code: str | None = None, state: str | None = None, db: OrmSession = Depends(get_db)):
    ip = client_ip(request)
    raw_cookie = request.cookies.get(OAUTH_COOKIE_NAME)
    fields = _read_oauth_cookie(raw_cookie) if raw_cookie else None

    if not fields or not code or not state or fields.get("state") != state or int(fields.get("exp", 0)) < time.time():
        audit(db, action="login.google.denied", ip=ip, reason="bad_state")
        db.commit()
        raise HTTPException(401, {"error": "invalid_state", "message": "Sign-in expired. Please try again."})

    try:
        claims = _fetch_google_claims(code, fields["code_verifier"])
        if not fields.get("nonce") or not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(fields["nonce"], claims["nonce"]):
            raise _AuthDenied("invalid_nonce", "Sign-in expired. Please try again.")
    except _AuthDenied as exc:
        audit(db, action="login.google.denied", ip=ip, reason=exc.code)
        db.commit()
        raise HTTPException(401, {"error": exc.code, "message": exc.message})

    if fields.get("purpose") == "link":
        return _complete_google_link(request, db, fields, claims, ip)
    return _complete_google_login(request, db, fields, claims, ip)


# -- PIN login ----------------------------------------------------------------
def _employee_for_typed_code(db: OrmSession, typed: str) -> Employee | None:
    """The one employee a typed code means, matched the way first sign-in matches it.

    Records hold both styles -- "MM05" from the original seed, "MM5" from the people-sheet
    import -- and first sign-in (`_same_code`) accepts MM05 == MM5 == mm-005, so people learn
    whichever form they typed there. PIN login used to demand the exact stored text and
    answered "Incorrect employee code or PIN" to everyone else. Exact text wins, followed by
    the normalized MM or INT number, or case-insensitive text for other codes. An ambiguous
    match is refused.
    """
    if not typed:
        return None
    exact = db.scalar(select(Employee).where(Employee.employee_code == typed))
    if exact is not None:
        return exact
    wanted = normalize_code(typed)
    if wanted:
        same = lambda e: normalize_code(e.employee_code) == wanted  # noqa: E731
    else:
        same = lambda e: e.employee_code.strip().upper() == typed.upper()  # noqa: E731
    matches = [e for e in db.scalars(select(Employee)) if e.employee_code and same(e)]
    return matches[0] if len(matches) == 1 else None


@router.post("/pin")
def pin_login(request: Request, body: dict, db: OrmSession = Depends(get_db)):
    cfg = settings()
    ip = client_ip(request)

    # Checked before ANY lookup or attempt-counting: a throttled request must never touch
    # a user's failed_pin_attempts, or the throttle just slows the same account-lockout
    # attack down instead of closing it, and it must never distinguish a valid employee
    # code from an invalid one (no DB query has happened yet either way). No audit write
    # here either, deliberately matching routers/tokens.py's limiter: once a caller is
    # over budget, every further request in the same window would otherwise still cost a
    # DB insert + commit, turning the fix itself into a write-amplification DoS vector.
    if check_rate_limit(db, bucket=f"pin:{ip}", limit=_PIN_RATE_LIMIT, window_seconds=_PIN_RATE_WINDOW_SECONDS):
        raise HTTPException(429, {"error": "rate_limited", "message": "Too many PIN attempts from this network. Try again shortly."})

    employee_code = str(body.get("employee_code") or "").strip()
    pin = str(body.get("pin") or "")

    employee = _employee_for_typed_code(db, employee_code)
    user = db.scalar(
        select(User).where(User.employee_id == employee.id).with_for_update().execution_options(populate_existing=True)
    ) if employee is not None else None
    if user is None:
        audit(db, action="login.pin.failed", ip=ip, reason="unknown_code", employee_code=employee_code)
        db.commit()
        raise HTTPException(401, GENERIC_PIN_ERROR)

    now = datetime.now(timezone.utc)
    if user.is_platform_admin:
        audit(db, action="login.pin.failed", actor_user_id=user.id, ip=ip, reason="admin_pin_disabled")
        db.commit()
        raise HTTPException(401, GENERIC_PIN_ERROR)
    if user.locked_until and user.locked_until <= now:
        user.failed_pin_attempts = 0
        user.locked_until = None

    if user.locked_until and user.locked_until > now:
        audit(db, action="login.pin.failed", actor_user_id=user.id, ip=ip, reason="locked")
        db.commit()
        raise HTTPException(401, GENERIC_PIN_ERROR)

    # Keyed off pin_hash being present and correct -- not auth_type == 'local_pin'. A
    # user who has linked Google (auth_type flips to 'google') keeps pin_hash, and PIN
    # login must keep working for them (owner ruling, see module docstring). We don't
    # additionally gate on pin_set_at here: that field is only the admin UI's "has IT
    # issued a real PIN yet" signal (see routers/people.py), not a login precondition --
    # an unissued PIN is an unguessable placeholder hash that verify_pin() will already
    # never match against anything a person actually types.
    ok = bool(user.is_active and user.employee.status == "active" and user.pin_hash and verify_pin(pin, user.pin_hash))
    if not ok:
        user.failed_pin_attempts += 1
        if user.failed_pin_attempts >= cfg.pin_max_attempts:
            user.locked_until = now + timedelta(minutes=cfg.pin_lockout_minutes)
        audit(db, action="login.pin.failed", actor_user_id=user.id, ip=ip)
        db.commit()
        raise HTTPException(401, GENERIC_PIN_ERROR)

    user.failed_pin_attempts = 0
    user.locked_until = None
    raw = _issue_session(db, user, request, auth_method="pin")
    audit(db, action="login.pin", actor_user_id=user.id, ip=ip)
    db.commit()

    # `must_change` tells the shell to route a freshly-provisioned person straight to the
    # change-PIN screen (routers/provision.py issues one-time PINs flagged this way).
    resp = JSONResponse({"ok": True, "must_change": must_change_pin(db, user)})
    _set_session_cookie(resp, raw)
    return resp


# -- change PIN (self-service, clears the must-change flag) --------------------
@router.post("/pin/change")
def change_pin(
    body: dict,
    request: Request,
    user: User = Depends(authenticated_user),
    db: OrmSession = Depends(get_db),
):
    """Change your own PIN. Requires the current PIN as proof (a live session cookie alone is
    not enough -- a walk-up on an unlocked terminal must not be able to lock the real owner
    out). This is the endpoint a one-time-PIN holder uses on first login; on success the
    must-change flag is cleared."""
    ip = client_ip(request)
    current = str(body.get("pin") or "")
    new_pin = str(body.get("new_pin") or "")
    if check_rate_limit(db, bucket=f"pin-change:{user.id}", limit=_PIN_RATE_LIMIT, window_seconds=_PIN_RATE_WINDOW_SECONDS):
        raise HTTPException(429, {"error": "rate_limited"})
    # The limiter commits its own transaction. Acquire the row lock afterwards.
    user = db.scalar(select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True))
    now = datetime.now(timezone.utc)
    if user.locked_until and user.locked_until > now:
        raise HTTPException(401, {"error": "invalid_credentials"})
    if user.locked_until and user.locked_until <= now:
        user.failed_pin_attempts = 0
        user.locked_until = None

    if not (user.pin_hash and verify_pin(current, user.pin_hash)):
        user.failed_pin_attempts += 1
        if user.failed_pin_attempts >= settings().pin_max_attempts:
            user.locked_until = now + timedelta(minutes=settings().pin_lockout_minutes)
        audit(db, action="pin.change.failed", actor_user_id=user.id, ip=ip, reason="bad_current_pin")
        db.commit()
        raise HTTPException(401, {"error": "invalid_credentials", "message": "Current PIN is incorrect."})

    if new_pin == current:
        raise HTTPException(422, {"error": "pin_unchanged", "message": "Choose a PIN different from the current one."})

    try:
        user.pin_hash = hash_pin(new_pin)
    except ValueError as exc:
        raise HTTPException(422, {"error": "bad_pin", "message": str(exc)})

    user.pin_set_at = datetime.now(timezone.utc)
    user.failed_pin_attempts = 0
    user.locked_until = None
    clear_must_change(db, user)
    revoke_identity(db, user, reason="credential_changed", actor_id=user.id,
                    keep_session_id=current_session(request, db).id)
    audit(db, action="pin.change", actor_user_id=user.id, ip=ip)
    db.commit()
    return {"ok": True, "must_change": False}


# -- first sign-in: confirm the employee code, set a PIN -------------------------
def _session_user(request: Request, db: OrmSession) -> User | None:
    try:
        return authenticated_user(current_session(request, db), db)
    except HTTPException:
        return None


def _find_employee_by_code(db: OrmSession, code: str) -> Employee | None:
    """Exact match first, then by normalised form, so an older record stored as "MM05"
    still matches a typed "MM5"."""
    emp = db.scalar(select(Employee).where(Employee.employee_code == code))
    if emp is not None:
        return emp
    matches = [e for e in db.scalars(select(Employee)) if normalize_code(e.employee_code) == code]
    if len(matches) > 1:
        raise HTTPException(409, _CODE_TAKEN)
    return matches[0] if matches else None


def _same_code(stored: str, typed: str) -> bool:
    """MM and INT codes compare by prefix and number. Other codes ignore case."""
    a, b = normalize_code(stored), normalize_code(typed)
    if a and b:
        return a == b
    return stored.strip().upper() == typed.strip().upper()


def _set_pin(db: OrmSession, user: User, pin: str) -> None:
    try:
        user.pin_hash = hash_pin(pin)
    except ValueError as exc:
        raise HTTPException(422, {"error": "bad_pin", "message": str(exc)})
    user.pin_set_at = datetime.now(timezone.utc)
    user.failed_pin_attempts = 0
    user.locked_until = None
    clear_must_change(db, user)


_CODE_MISMATCH = {
    "error": "code_mismatch",
    "message": "That employee code does not match our records for this Google account. Check it, or contact IT.",
}
_CODE_TAKEN = {
    "error": "code_taken",
    "message": "That employee code already belongs to another MM OS account. Contact IT.",
}


@router.get("/onboard")
def onboard_status(request: Request, db: OrmSession = Depends(get_db)):
    """What the welcome page should ask for. `mode` is "personal" or "new" while a Google
    identity is waiting for its code (no session yet), "session" when a signed-in person has
    not set a PIN yet, and "none" when there is nothing to do."""
    pending = _read_onboard_cookie(request)
    if pending:
        has_pin = False
        if pending["mode"] == "personal":
            owner = db.get(User, uuid.UUID(pending["uid"]))
            has_pin = bool(owner and owner.pin_set_at and not must_change_pin(db, owner))
        return {"mode": pending["mode"], "email": pending["email"], "name": pending.get("name") or None,
                "has_pin": has_pin}
    user = _session_user(request, db)
    if user is not None and needs_onboarding(user):
        emp = db.get(Employee, user.employee_id)
        return {"mode": "session", "email": user.login_email, "name": emp.full_name if emp else None,
                "has_pin": False}
    return {"mode": "none"}


@router.post("/onboard")
def onboard(request: Request, body: dict, db: OrmSession = Depends(get_db)):
    """Confirm the employee code and set a PIN. The code is checked against the record the
    Google identity (or the live session) already points at, so typing someone else's code
    never attaches you to their account."""
    ip = client_ip(request)
    if check_rate_limit(db, bucket=f"onboard:{ip}", limit=_ONBOARD_RATE_LIMIT, window_seconds=60.0):
        raise HTTPException(429, {"error": "rate_limited", "message": "Too many attempts. Try again shortly."})
    typed = str(body.get("employee_code") or "").strip()
    code = normalize_code(typed)
    pin = str(body.get("pin") or "")
    if not typed:
        raise HTTPException(422, {"error": "bad_code", "message": "Enter your employee code, e.g. MM115 or INT0001."})

    pending = _read_onboard_cookie(request)
    if pending is None:
        user = _session_user(request, db)
        if user is None:
            raise HTTPException(401, {"error": "onboard_expired", "message": "Sign in with Google again."})
        if not needs_onboarding(user):
            raise HTTPException(409, {"error": "already_onboarded", "message": "You have already set your PIN."})
        emp = db.get(Employee, user.employee_id)
        if not _same_code(emp.employee_code, typed):
            audit(db, action="onboard.failed", actor_user_id=user.id, ip=ip, reason="code_mismatch")
            db.commit()
            raise HTTPException(422, _CODE_MISMATCH)
        _set_pin(db, user, pin)
        grant_lowest_roles(db, user)  # never nothing: fills gaps only, keeps every existing role
        audit(db, action="onboard.session", actor_user_id=user.id, ip=ip)
        db.commit()
        return {"ok": True, "next": "/services"}

    email = pending["email"]
    next_path = _safe_next(pending.get("next"))
    if next_path == "/":
        next_path = "/services"

    if pending["mode"] == "personal":
        user = db.get(User, uuid.UUID(pending["uid"]))
        listed = db.get(PersonalEmail, email)
        if user is None or not user.is_active or listed is None or listed.user_id != user.id:
            raise HTTPException(401, {"error": "onboard_expired", "message": "Sign in with Google again."})
        emp = db.get(Employee, user.employee_id)
        if not _same_code(emp.employee_code, typed):
            audit(db, action="onboard.failed", actor_user_id=user.id, ip=ip, reason="code_mismatch", mode="personal")
            db.commit()
            raise HTTPException(422, _CODE_MISMATCH)
        if user.pin_set_at is not None and not must_change_pin(db, user):
            # They already chose a PIN (e.g. via their official email): it is the proof here,
            # never overwritten by whoever holds the personal address.
            if not verify_pin(pin, user.pin_hash or ""):
                audit(db, action="onboard.failed", actor_user_id=user.id, ip=ip, reason="bad_pin", mode="personal")
                db.commit()
                raise HTTPException(401, GENERIC_PIN_ERROR)
        else:
            _set_pin(db, user, pin)
        listed.verified_at = datetime.now(timezone.utc)
        grant_lowest_roles(db, user)
        action = "onboard.personal"
    elif pending["mode"] == "new":
        if code is None:
            raise HTTPException(422, {"error": "bad_code", "message": "Employee codes look like MM115 or INT0001."})
        if db.scalar(select(User).where(func.lower(User.login_email) == email)):
            raise HTTPException(409, {"error": "already_onboarded", "message": "This Google account already has MM OS access. Sign in again."})
        emp = _find_employee_by_code(db, code)
        by_email = db.scalar(select(Employee).where(func.lower(Employee.work_email) == email))
        if by_email is not None and (emp is None or emp.id != by_email.id):
            audit(db, action="onboard.failed", ip=ip, reason="code_mismatch", mode="new", email=email)
            db.commit()
            raise HTTPException(422, _CODE_MISMATCH)
        if emp is not None:
            taken = db.scalar(select(User).where(User.employee_id == emp.id))
            if taken is not None or (emp.work_email and emp.work_email.lower() != email):
                audit(db, action="onboard.failed", ip=ip, reason="code_taken", mode="new", email=email)
                db.commit()
                raise HTTPException(409, _CODE_TAKEN)
        else:
            emp = Employee(
                employee_code=code, full_name=pending.get("name") or label_from_email(email),
                work_email=email, hr_department=UNASSIGNED, division=UNASSIGNED, job_title="",
                band="N/A", notes="self-registered at first Google sign-in",
            )
            db.add(emp)
            db.flush()
        user = User(employee_id=emp.id, auth_type="google", login_email=email, is_active=True)
        db.add(user)
        db.flush()
        _set_pin(db, user, pin)
        grant_lowest_roles(db, user)
        action = "onboard.new"
    else:
        raise HTTPException(401, {"error": "onboard_expired", "message": "Sign in with Google again."})

    raw = _issue_session(db, user, request)
    audit(db, action=action, actor_user_id=user.id, ip=ip)
    db.commit()
    resp = JSONResponse({"ok": True, "next": next_path})
    _set_session_cookie(resp, raw)
    _clear_onboard_cookie(resp)
    return resp


# -- logout --------------------------------------------------------------------
@router.post("/logout")
def logout(request: Request, sess: Session = Depends(current_session), db: OrmSession = Depends(get_db)):
    sess.revoked_at = datetime.now(timezone.utc)
    audit(db, action="logout", actor_user_id=sess.user_id, ip=client_ip(request))
    db.commit()

    resp = JSONResponse({"ok": True})
    _clear_session_cookie(resp)
    return resp
