"""POST /api/token/renew -- keepalive.js renewing a service's pass from the service's page.

The rule under test: a fresh pass is minted only for the one registered service whose own
origin is asking, only with a live MM OS session and grant, and each pass is still an
ordinary 15-minute token. None of it depends on MMOS_COOKIE_DOMAIN, which production
leaves empty (these tests run with it empty too).
"""
from __future__ import annotations

import jwt
import pytest
from sqlalchemy import select

from app.models import AuditLog

PO = "https://po.m-mines.in"


@pytest.fixture
def purchase(make_service):
    service, roles = make_service(slug="purchase", base_url=PO)
    return service, roles


def renew(client, origin=PO):
    return client.post("/api/token/renew", headers={"Origin": origin})


def test_renews_a_pass_for_the_service_whose_page_asks(
    client, db, make_user, make_grant, sign_in, purchase
):
    service, roles = purchase
    user = make_user()
    make_grant(user, service, roles["viewer"])
    sign_in(user)

    r = renew(client)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == 900
    assert "launch_url" not in body

    claims = jwt.decode(body["access_token"], options={"verify_signature": False})
    assert claims["aud"] == "purchase"
    assert claims["sub"] == f"user:{user.id}"
    assert claims["roles"] == ["viewer"]
    assert claims["exp"] - claims["iat"] == 900   # still an ordinary 15-minute pass

    assert r.headers["access-control-allow-origin"] == PO
    assert r.headers["access-control-allow-credentials"] == "true"

    row = db.scalar(select(AuditLog).where(AuditLog.action == "token.renew"))
    assert row is not None and row.service_id == service.id
    assert row.metadata_["jti"] == claims["jti"]


@pytest.mark.parametrize("origin", [
    "https://evil.example",          # not ours at all
    "https://unknown.m-mines.in",    # our domain, but no service lives there
    "http://po.m-mines.in",          # right host, not https
    "https://m-mines.in",            # MM OS itself
    "",                              # no origin
])
def test_refuses_any_origin_that_is_not_a_registered_service(
    client, db, make_user, make_grant, sign_in, purchase, origin
):
    service, roles = purchase
    user = make_user()
    make_grant(user, service, roles["viewer"])
    sign_in(user)

    r = renew(client, origin)
    assert r.status_code == 403
    assert r.json()["error"] == "origin_denied"
    assert db.scalar(select(AuditLog).where(AuditLog.action == "token.renew")) is None


def test_foreign_origin_gets_no_cors_headers(client, make_user, sign_in, purchase):
    sign_in(make_user())
    r = renew(client, "https://evil.example")
    assert "access-control-allow-origin" not in r.headers


def test_never_renews_for_external_or_inactive_services(
    client, make_user, make_grant, sign_in, make_service
):
    user = make_user()
    ext, ext_roles = make_service(slug="twenty", base_url="https://crm2.m-mines.in", launch_mode="external")
    off, off_roles = make_service(slug="old", base_url="https://old.m-mines.in", is_active=False)
    make_grant(user, ext, ext_roles["viewer"])
    make_grant(user, off, off_roles["viewer"])
    sign_in(user)

    assert renew(client, "https://crm2.m-mines.in").status_code == 403
    assert renew(client, "https://old.m-mines.in").status_code == 403


def test_two_services_on_one_origin_is_ambiguous_and_refused(
    client, make_user, make_grant, sign_in, make_service
):
    user = make_user()
    a, a_roles = make_service(slug="one", base_url=PO + "/one")
    b, b_roles = make_service(slug="two", base_url=PO + "/two")
    make_grant(user, a, a_roles["viewer"])
    make_grant(user, b, b_roles["viewer"])
    sign_in(user)

    assert renew(client).status_code == 403


def test_signed_out_is_401_and_still_readable_by_the_page(client, purchase):
    r = renew(client)
    assert r.status_code == 401
    # CORS headers on the error too, so keepalive.js can tell "signed out" (stop) from a
    # network failure (retry).
    assert r.headers["access-control-allow-origin"] == PO


def test_no_grant_is_403_and_audited_as_denied(client, db, make_user, sign_in, purchase):
    sign_in(make_user())
    r = renew(client)
    assert r.status_code == 403
    assert r.json()["error"] == "grant_not_found"
    assert db.scalar(select(AuditLog).where(AuditLog.action == "token.denied")) is not None


def test_expired_grant_stops_renewal(client, make_user, make_grant, sign_in, purchase):
    from datetime import datetime, timedelta, timezone

    service, roles = purchase
    user = make_user()
    make_grant(user, service, roles["viewer"], expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    sign_in(user)
    assert renew(client).status_code == 403


def test_deactivated_person_cannot_renew(client, db, make_user, make_grant, sign_in, purchase):
    service, roles = purchase
    user = make_user()
    make_grant(user, service, roles["viewer"])
    sign_in(user)
    user.is_active = False
    db.commit()
    assert renew(client).status_code == 403


def test_preflight_is_answered_for_service_origins_only(client, purchase):
    r = client.options("/api/token/renew", headers={
        "Origin": PO,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Private-Network": "true",
    })
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == PO
    assert r.headers["access-control-allow-credentials"] == "true"
    assert r.headers["access-control-allow-private-network"] == "true"

    r = client.options("/api/token/renew", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
    })
    assert r.status_code == 403
    assert "access-control-allow-origin" not in r.headers


def test_the_tile_handoff_is_still_same_origin_only(client, make_user, make_grant, sign_in, purchase):
    service, roles = purchase
    user = make_user()
    make_grant(user, service, roles["viewer"])
    sign_in(user)

    r = client.post("/api/token/service", json={"slug": "purchase"}, headers={"Origin": PO})
    assert r.status_code == 403
    assert r.json()["error"] == "origin_denied"
    assert "access-control-allow-origin" not in r.headers

    r = client.post("/api/token/service", json={"slug": "purchase"})   # from MM OS itself
    assert r.status_code == 200
    assert r.json()["launch_url"].startswith(PO + "/_mmos/accept#token=")


def test_admin_kill_also_revokes_renewed_passes(client, db, make_user, make_grant, sign_in, purchase):
    from app.models import Revocation

    service, roles = purchase
    user = make_user()
    make_grant(user, service, roles["viewer"])
    sign_in(user)
    jti = jwt.decode(renew(client).json()["access_token"], options={"verify_signature": False})["jti"]

    client.cookies.clear()
    admin = make_user(is_platform_admin=True)
    sign_in(admin)
    r = client.post(f"/api/admin/users/{user.id}/kill")
    assert r.status_code == 200, r.text
    assert db.scalar(select(Revocation).where(Revocation.jti == jti)) is not None


def test_keepalive_script_is_served(client):
    r = client.get("/keepalive.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/javascript")
    assert "/api/token/renew" in r.text
    assert "x-frame-options" not in r.headers
