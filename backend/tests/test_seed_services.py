"""Owned by A3-shell demo prep (see backend/app/seed.py SERVICES block).

Covers `seed_services`: the real Coolify-backed service registry seed. The one property that
matters for a repeatable demo run is idempotency -- re-running the seed (e.g. on every
container start) must never duplicate a row or clobber a URL an admin has since hand-edited.
"""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app import models
from app.seed import SERVICES, main, seed_services


def test_seed_services_creates_every_slug_once(db, monkeypatch):
    monkeypatch.delenv("MMOS_SVC_PERFORMANCE_URL", raising=False)
    created = seed_services(db)
    db.commit()

    assert set(created) == {s["slug"] for s in SERVICES}

    rows = list(db.scalars(select(models.Service)))
    assert len(rows) == len(SERVICES)
    assert {r.slug for r in rows} == {s["slug"] for s in SERVICES}


def test_seed_services_in_house_vs_third_party_launch_mode(db):
    seed_services(db)
    db.commit()

    by_slug = {s.slug: s for s in db.scalars(select(models.Service))}

    for slug in ("itemcode", "saleshub", "ocr", "purchase", "servicedesk", "spokedi", "samples", "minionboard"):
        assert by_slug[slug].launch_mode in ("handoff", "embed"), slug

    # Regression guard: Sample Tracking and Minionboard are frameable and are expected to
    # open inside the MMOS workspace, not through the new-tab handoff panel.
    assert by_slug["samples"].launch_mode == "embed"
    assert by_slug["minionboard"].launch_mode == "embed"

    for slug in ("erpnext", "twenty"):
        assert by_slug[slug].launch_mode == "external", slug


def test_seed_services_in_house_roles_have_descriptions(db):
    seed_services(db)
    db.commit()

    by_slug = {s.slug: s for s in db.scalars(select(models.Service))}

    for slug in ("itemcode", "saleshub", "ocr", "purchase", "servicedesk", "spokedi", "samples", "minionboard"):
        svc = by_slug[slug]
        assert svc.roles, f"{slug} has no roles"
        for role in svc.roles:
            assert role.description, f"{slug}/{role.key} has no description"


def test_seed_services_servicedesk_is_active(db):
    seed_services(db)
    db.commit()

    servicedesk = db.scalar(select(models.Service).where(models.Service.slug == "servicedesk"))
    assert servicedesk.is_active is True


def test_seed_services_is_idempotent_and_preserves_hand_edits(db):
    """Running the seed twice must not duplicate rows, and must not stomp on a base_url an
    admin has since edited by hand -- the seed only ever creates missing slugs."""
    seed_services(db)
    db.commit()

    before_count = len(list(db.scalars(select(models.Service))))

    # Simulate an admin hand-editing a URL after the first seed run.
    itemcode = db.scalar(select(models.Service).where(models.Service.slug == "itemcode"))
    edited_url = "https://itemcode-real-dns.m-mines.com"
    itemcode.base_url = edited_url
    db.commit()

    second_created = seed_services(db)
    db.commit()

    assert second_created == []  # nothing new to create, every slug already exists

    after_count = len(list(db.scalars(select(models.Service))))
    assert after_count == before_count  # no duplicates

    itemcode_after = db.scalar(select(models.Service).where(models.Service.slug == "itemcode"))
    assert itemcode_after.base_url == edited_url  # hand edit survived the re-run

    # And role rows weren't duplicated either.
    # (itemcode seeds public, associate, manager, admin from app/role_files/itemcode.json)
    assert [r.key for r in itemcode_after.roles] == ["public", "associate", "manager", "admin"]


def test_seed_services_spokedi_has_the_four_roles(db):
    """Owner decision 28 Sep 2026: production enters, the Head approves (which posts to
    ERPNext), IT sets up, everyone else views. Spoke Daily Input enforces these by name."""
    seed_services(db)
    db.commit()

    svc = next(s for s in db.scalars(select(models.Service)) if s.slug == "spokedi")
    roles = sorted(svc.roles, key=lambda r: r.sort_order)
    assert [r.key for r in roles] == ["viewer", "production", "head", "it"]
    assert [r.key for r in roles if r.is_default] == ["viewer"]


def test_seed_services_registers_performance_only_when_configured(db, monkeypatch):
    monkeypatch.setenv("MMOS_SVC_PERFORMANCE_URL", "  ")
    assert "performance" not in seed_services(db)
    db.commit()

    monkeypatch.setenv("MMOS_SVC_PERFORMANCE_URL", " https://tracker.example.org/ ")
    assert seed_services(db) == ["performance"]
    db.commit()

    service = db.scalar(select(models.Service).where(models.Service.slug == "performance"))
    assert (service.name, service.category) == ("Performance Tracking", "hr")
    assert (service.base_url, service.launch_mode) == ("https://tracker.example.org", "embed")
    assert service.is_active and not service.has_public_surface
    assert service.service_key_hash is None
    assert service.permission_catalog == {} and service.roles == []
    assert db.scalar(select(models.Grant).where(models.Grant.service_id == service.id)) is None


def test_register_performance_command_creates_only_tracker_and_preserves_admin_edits(db, monkeypatch):
    monkeypatch.setenv("MMOS_SVC_PERFORMANCE_URL", "https://tracker.example.org")
    assert main(["--register-performance"]) == 0

    service, = db.scalars(select(models.Service)).all()
    assert service.slug == "performance"
    service.name = "Performance Pilot"
    service.base_url = "https://pilot.example.org"
    service.is_active = False
    service.permission_catalog = {"participate": "Use performance tracking"}
    db.add(models.ServiceRole(service_id=service.id, key="employee", name="Employee",
                              permissions=["participate"]))
    db.commit()

    monkeypatch.setenv("MMOS_SVC_PERFORMANCE_URL", "https://replacement.example.org")
    assert main(["--register-performance"]) == 0
    db.expire_all()
    assert db.scalars(select(models.Service)).all() == [service]
    assert (service.name, service.base_url, service.is_active) == (
        "Performance Pilot", "https://pilot.example.org", False,
    )
    assert service.permission_catalog == {"participate": "Use performance tracking"}
    role, = service.roles
    assert (role.key, role.permissions) == ("employee", ["participate"])


@pytest.mark.parametrize("url", [
    None, "http://tracker.example.org", "https://", "https://tracker.example.org:invalid",
    "https://user:password@tracker.example.org", "https://tracker.example.org?target=elsewhere",
    "https://tracker.example.org#fragment",
])
def test_register_performance_command_rejects_missing_or_invalid_url(db, monkeypatch, url):
    if url is None:
        monkeypatch.delenv("MMOS_SVC_PERFORMANCE_URL", raising=False)
    else:
        monkeypatch.setenv("MMOS_SVC_PERFORMANCE_URL", url)

    with pytest.raises(SystemExit) as exc:
        main(["--register-performance"])

    assert exc.value.code == 2
    assert db.scalars(select(models.Service)).all() == []
