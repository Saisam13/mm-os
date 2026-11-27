"""Owned by A2 — Tokens and Control Plane. See docs/09-build-agents.md.

POST /api/token/service — the handoff that turns a live MM OS session into a short-lived,
per-service JWT. This is the one call every "open a service" click goes through.

POST /api/token/renew — the same pass again, asked for by `keepalive.js` on the service's
own page while the person is working, so a long form does not lose its pass after 15
minutes. Each renewal is an ordinary 15-minute token, so verification and revocation are
unchanged; see docs/05-service-integration.md, "Keeping the pass alive".
"""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from ..db import get_db
from ..deps import (
    audit, authenticated_user, client_ip, current_employee, current_session, current_user,
)
from ..models import Employee, Grant, Service, User
from ..ratelimit import check_rate_limit
from ..security import mint_service_token

router = APIRouter()

# ── rate limit: 60 requests/minute per user ─────────────────────────────────
# L1/L2 phase (28 Aug 2026): this was an in-process sliding window, so it only held within a
# single worker -- the reason the deployment was pinned to `--workers 1`. It now shares one
# budget across every worker/replica through the `rate_limits` table (app/ratelimit.py):
# same 60/min window, same "over-budget requests write nothing" property, correct regardless
# of how many workers serve. Keyed per user, namespaced "token:" so it never collides with
# auth.py's per-IP "pin:" buckets in the same shared table.
_RATE_LIMIT = 60
_RATE_WINDOW_SECONDS = 60.0


class TokenRequest(BaseModel):
    slug: str


def live_grants(db: OrmSession, user_id, service: Service) -> list[Grant]:
    """The person's grants on `service` that have not expired."""
    now = datetime.now(timezone.utc)
    grants = db.scalars(select(Grant).where(Grant.user_id == user_id, Grant.service_id == service.id))
    return [g for g in grants if g.expires_at is None or g.expires_at > now]


def token_access(grants: list[Grant]) -> tuple[list[str], list[str]]:
    """(roles, permissions) exactly as a service token carries them: sorted role keys, and the
    sorted union of those roles' permission lists. Admin -> People "view as" reads the same
    function, so what it shows is what the service receives."""
    roles = sorted({grant.role.key for grant in grants})
    permissions = sorted({p for grant in grants for p in (grant.role.permissions or [])})
    return roles, permissions


def _check_rate(db: OrmSession, user: User) -> None:
    if check_rate_limit(db, bucket=f"token:{user.id}", limit=_RATE_LIMIT, window_seconds=_RATE_WINDOW_SECONDS):
        raise HTTPException(
            429,
            detail={
                "error": "rate_limited",
                "message": "Too many token requests. Slow down and try again shortly.",
            },
        )


def _mint(
    db: OrmSession, request: Request, user: User, employee: Employee,
    service: Service | None, *, requested: str, action: str,
) -> tuple[str, int, Service]:
    """Mint one pass for `service`, or 403 (audited) when the person holds no live grant."""
    grants = live_grants(db, user.id, service) if service is not None else []

    roles, permissions = token_access(grants)
    grant_expiries = [g.expires_at for g in grants if g.expires_at is not None]
    if service is not None and service.slug == "performance":
        from ..performance_access import effective_access
        resolved, grant_expiries = effective_access(db, user, employee, service)
        roles = sorted({r.key for r in resolved})
        permissions = sorted({p for r in resolved for p in r.permissions or []})
    if service is None or not roles:
        audit(
            db,
            action="token.denied",
            actor_user_id=user.id,
            target_type="service",
            target_id=requested,
            ip=client_ip(request),
        )
        db.commit()
        raise HTTPException(
            403,
            detail={
                "error": "grant_not_found",
                "message": f"You have no access to {requested}.",
            },
        )

    token, jti, ttl = mint_service_token(
        user=user, employee=employee, service_slug=service.slug,
        roles=roles, permissions=permissions,
        expires_at=min(grant_expiries) if grant_expiries else None,
    )
    audit(
        db,
        action=action,
        actor_user_id=user.id,
        target_type="service",
        target_id=str(service.id),
        service_id=service.id,
        ip=client_ip(request),
        jti=jti,
    )
    db.commit()
    return token, ttl, service


@router.post("/token/service")
def issue_service_token(
    body: TokenRequest,
    request: Request,
    user: User = Depends(current_user),
    employee: Employee = Depends(current_employee),
    db: OrmSession = Depends(get_db),
):
    _check_rate(db, user)
    service = db.scalar(
        select(Service).where(Service.slug == body.slug, Service.is_active.is_(True))
    )
    token, ttl, service = _mint(
        db, request, user, employee, service, requested=body.slug, action="token.issue"
    )
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "launch_url": f"{service.base_url.rstrip('/')}/_mmos/accept#token={token}",
    }


# ── renewal from the service's own page ─────────────────────────────────────
def origin_of(url: str | None) -> str:
    """`https://po.m-mines.in/app` -> `https://po.m-mines.in` (lower-cased), or "" if not a URL."""
    parts = urlsplit(url or "")
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def service_for_origin(db: OrmSession, origin: str | None) -> Service | None:
    """The one active, token-taking service whose page is served from `origin`, else None.

    `origin` is the browser's own Origin header, which page script cannot forge. It must be
    https and equal the origin of exactly one registered service's base_url, so the service
    registry itself is the allowlist: no wildcard, and nothing depends on MMOS_COOKIE_DOMAIN
    (production leaves it empty, keeping the MM OS cookie host-only). The pass is minted for
    THAT service only, so a page can never renew a pass for a different service. External
    services (ERPNext, Twenty) keep their own sessions and never take a pass.
    """
    if not origin or not origin.lower().startswith("https://"):
        return None
    wanted = origin.lower()
    candidates = db.scalars(
        select(Service).where(Service.is_active.is_(True), Service.launch_mode != "external")
    )
    matches = [s for s in candidates if origin_of(s.base_url) == wanted]
    return matches[0] if len(matches) == 1 else None


def _cors(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Vary": "Origin",
    }


@router.options("/token/renew", include_in_schema=False)
def renew_preflight(request: Request, db: OrmSession = Depends(get_db)):
    """keepalive.js sends a simple request (no body, no custom headers), so browsers normally
    skip the preflight; answered anyway in case one is sent (e.g. Private Network Access)."""
    origin = request.headers.get("origin")
    if service_for_origin(db, origin) is None:
        return Response(status_code=403, headers={"Vary": "Origin"})
    headers = _cors(origin) | {
        "Access-Control-Allow-Methods": "POST",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Max-Age": "600",
    }
    if request.headers.get("access-control-request-private-network") == "true":
        headers["Access-Control-Allow-Private-Network"] = "true"
    return Response(status_code=204, headers=headers)


@router.post("/token/renew")
def renew_service_token(request: Request, db: OrmSession = Depends(get_db)):
    """A fresh pass for the service whose page is asking (`keepalive.js`).

    Cross-origin by design: BrowserOriginGuard lets this one path through because the
    origin rule here is stricter than its same-origin rule. The origin is checked FIRST, and
    only then the sign-in, so every later answer -- 401 signed out included -- carries CORS
    headers for that one origin and the script can tell "stop" from "network trouble".
    Everything after the origin check is the tile's own path: the MM OS session must be
    live, the person active and the grant unexpired, so signing out, deactivation, a removed
    grant or a pending PIN change all stop renewals at once.
    """
    origin = request.headers.get("origin")
    service = service_for_origin(db, origin)
    if service is None:
        raise HTTPException(
            403,
            detail={
                "error": "origin_denied",
                "message": "A pass can only be renewed from a registered service's own page.",
            },
            headers={"Vary": "Origin"},
        )
    cors = _cors(origin)
    try:
        # The same checks, in the same order, as Depends(current_user) / current_employee.
        sess = current_session(request, db)
        user = current_user(authenticated_user(sess, db), db, sess)
        employee = current_employee(user, db)
        _check_rate(db, user)
        token, ttl, _ = _mint(
            db, request, user, employee, service, requested=service.slug, action="token.renew"
        )
    except HTTPException as exc:
        raise HTTPException(exc.status_code, exc.detail, headers={**(exc.headers or {}), **cors}) from None
    return JSONResponse(
        {"access_token": token, "token_type": "Bearer", "expires_in": ttl}, headers=cors
    )
