"""PIN login matches employee codes the way first sign-in does (MM05 == MM5 == mm-005).

Live records hold both styles: "MM05" from the original seed and "MM5" from the people-sheet
import. First sign-in accepted either form, but PIN login demanded the exact stored text, so
people who typed the other form got "Incorrect employee code or PIN" every time.
"""
from __future__ import annotations

import pytest

from app.config import settings


def pin(client, code, value):
    return client.post("/api/auth/pin", json={"employee_code": code, "pin": value})


@pytest.mark.parametrize("typed", ["MM05", "MM5", "mm05", "mm5", "MM-005", " mm 5 ", "MM0005"])
def test_any_form_of_the_same_mm_number_signs_in(client, make_employee, make_user, typed):
    employee = make_employee(employee_code="MM05")
    make_user(employee=employee, auth_type="local_pin", pin="4321")

    r = pin(client, typed, "4321")
    assert r.status_code == 200, (typed, r.text)
    assert settings().cookie_name in r.cookies


def test_padded_record_matches_unpadded_typing(client, make_employee, make_user):
    employee = make_employee(employee_code="MM115")
    make_user(employee=employee, auth_type="local_pin", pin="9876")
    assert pin(client, "MM00115", "9876").status_code == 200


def test_wrong_pin_through_another_form_still_counts_toward_lockout(client, db, make_employee, make_user):
    employee = make_employee(employee_code="MM07")
    user = make_user(employee=employee, auth_type="local_pin", pin="1111")
    for _ in range(5):
        assert pin(client, "mm7", "0000").status_code == 401
    db.refresh(user)
    assert user.locked_until is not None
    assert pin(client, "MM07", "1111").status_code == 401   # locked, whatever form is typed


def test_exact_text_wins_over_a_normalised_twin(client, make_employee, make_user):
    old = make_employee(employee_code="MM08")
    new = make_employee(employee_code="MM8")
    make_user(employee=old, auth_type="local_pin", pin="1212")
    make_user(employee=new, auth_type="local_pin", pin="3434")

    assert pin(client, "MM08", "1212").status_code == 200
    assert pin(client, "MM8", "3434").status_code == 200


def test_ambiguous_form_matches_nobody(client, db, make_employee, make_user):
    old = make_employee(employee_code="MM09")
    new = make_employee(employee_code="MM9")
    a = make_user(employee=old, auth_type="local_pin", pin="5656")
    b = make_user(employee=new, auth_type="local_pin", pin="5656")

    r = pin(client, "mm-009", "5656")
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_credentials"
    db.refresh(a)
    db.refresh(b)
    assert a.failed_pin_attempts == 0 and b.failed_pin_attempts == 0   # nobody was charged


def test_different_number_does_not_match(client, make_employee, make_user):
    employee = make_employee(employee_code="MM12")
    make_user(employee=employee, auth_type="local_pin", pin="2468")
    assert pin(client, "MM121", "2468").status_code == 401
    assert pin(client, "MM1", "2468").status_code == 401


def test_non_mm_codes_ignore_case_only(client, make_employee, make_user):
    employee = make_employee(employee_code="TEMP-ABC")
    make_user(employee=employee, auth_type="local_pin", pin="1357")
    assert pin(client, "temp-abc", "1357").status_code == 200
    assert pin(client, "TEMPABC", "1357").status_code == 401


def test_platform_admin_is_still_refused_in_any_form(client, make_employee, make_user):
    from app.security import hash_pin

    # Admins are Google accounts (models: no_pin_admins); one that still carries a PIN hash
    # from before it was promoted must not get in through a differently-cased code.
    employee = make_employee(employee_code="MM-ITADMIN")
    make_user(employee=employee, is_platform_admin=True, pin_hash=hash_pin("8080"))
    for typed in ("MM-ITADMIN", "mm-itadmin"):
        r = pin(client, typed, "8080")
        assert r.status_code == 401 and r.json()["error"] == "invalid_credentials"
