"""Admin employee + user management. Owned by A1 (Identity). Everything here requires
`require_admin`. See docs/03-api-contract.md "Admin".
"""
from __future__ import annotations

import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import io
import json

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as OrmSession

from .. import people_sheet
from ..db import get_db
from ..deps import audit, client_ip, current_user, has_capability, require_admin, require_capability
from ..departments import clean_email, is_company_email, normalize_code
from ..onboarding import PersonalEmail, personal_email_for
from ..models import Department, Employee, Grant, Revocation, Service, ServiceRole, Session, User, UserCapability
from ..provision import (
    FUNCTIONAL_JOB_TITLE,
    issue_one_time_pin,
    must_change_pin,
    provision_account,
    provision_by_code,
)
from ..seed import apply_diff, compute_diff, load_sheet_rows
from ..security import hash_pin
from ..authorization import (
    permits, require_target, scope_query, protected_admin_change, protect_identity_target,
    revoke_identity, require_grant_ceiling, protect_credential_target,
)

router = APIRouter()

EMPLOYEE_FIELDS = (
    "employee_code", "full_name", "work_email", "hr_department", "division",
    "job_title", "band", "approval_level", "manager_id", "is_approver",
    "notes", "status",
)
EMPLOYEE_PATCH_FIELDS = tuple(f for f in EMPLOYEE_FIELDS if f != "employee_code")


def _get_or_404(db: OrmSession, model, raw_id: str, error: str):
    try:
        pk = uuid.UUID(raw_id)
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(404, {"error": error})
    obj = db.get(model, pk)
    if obj is None:
        raise HTTPException(404, {"error": error})
    return obj


def _employee_out(e: Employee) -> dict:
    return {
        "id": str(e.id),
        "employee_code": e.employee_code,
        "full_name": e.full_name,
        "work_email": e.work_email,
        "department_id": str(e.department_id) if e.department_id else None,
        "department": ({"id": str(e.department.id), "key": e.department.key, "name": e.department.name}
                       if e.department else None),
        "onboarding_ref": e.onboarding_ref,
        "hr_department": e.hr_department,
        "division": e.division,
        "job_title": e.job_title,
        "band": e.band,
        "approval_level": e.approval_level,
        "manager_id": str(e.manager_id) if e.manager_id else None,
        "is_approver": e.is_approver,
        "notes": e.notes,
        "status": e.status,
    }


def _department_out(d: Department) -> dict:
    return {
        "id": str(d.id), "key": d.key, "name": d.name,
        "erp_department": d.erp_department, "is_active": d.is_active,
    }


@router.get("/departments")
def list_departments(
    actor: User = Depends(current_user),
    db: OrmSession = Depends(get_db),
):
    if not any(has_capability(db, actor, cap) for cap in (
        "people.view", "people.create", "departments.assign", "hr_onboarding.create"
    )):
        raise HTTPException(403, {"error": "capability_required"})
    rows = db.scalars(select(Department).order_by(Department.name)).all()
    return {"departments": [_department_out(d) for d in rows]}


@router.post("/departments", status_code=201)
def create_department(
    body: dict, request: Request, actor: User = Depends(require_admin),
    db: OrmSession = Depends(get_db),
):
    name = str(body.get("name", "")).strip()
    key = str(body.get("key", "")).strip().lower()
    if not name or not key:
        raise HTTPException(422, {"error": "missing_fields"})
    if db.scalar(select(Department).where(or_(Department.name == name, Department.key == key))):
        raise HTTPException(409, {"error": "department_exists"})
    erp_department = str(body.get("erp_department") or name).strip()
    row = Department(name=name, key=key, erp_department=erp_department)
    db.add(row); db.flush()
    audit(db, action="department.create", actor_user_id=actor.id, target_type="department",
          target_id=row.id, ip=client_ip(request))
    db.commit()
    return _department_out(row)


@router.patch("/departments/{department_id}")
def update_department(
    department_id: str, body: dict, request: Request,
    actor: User = Depends(require_admin), db: OrmSession = Depends(get_db),
):
    row = _get_or_404(db, Department, department_id, "department_not_found")
    if "name" in body:
        row.name = str(body["name"]).strip()
        for employee in db.scalars(select(Employee).where(Employee.department_id == row.id)):
            employee.hr_department = row.name
    if "is_active" in body:
        row.is_active = bool(body["is_active"])
    if "erp_department" in body:
        row.erp_department = str(body["erp_department"] or "").strip() or None
    audit(db, action="department.update", actor_user_id=actor.id, target_type="department",
          target_id=row.id, ip=client_ip(request), fields=list(body))
    db.commit()
    return _department_out(row)


@router.post("/people", status_code=201)
def create_person(
    body: dict,
    request: Request,
    actor: User = Depends(current_user),
    db: OrmSession = Depends(get_db),
):
    """Create the employee, login and all requested grants as one transaction.

    HR-onboarding delegates may use this endpoint without becoming general administrators,
    but must supply a unique onboarding reference and stay inside their department scope.
    """
    can_create = has_capability(db, actor, "people.create", any_scope=True)
    hr_create = has_capability(db, actor, "hr_onboarding.create", any_scope=True)
    if not (can_create or hr_create):
        raise HTTPException(403, {"error": "capability_required", "message": "Requires people.create."})

    data = body.get("employee", body)
    required = ("employee_code", "full_name", "division", "job_title", "band", "department_id")
    missing = [f for f in required if not data.get(f)]
    if missing:
        raise HTTPException(422, {"error": "missing_fields", "message": f"Required: {missing}"})
    try:
        department_id = uuid.UUID(str(data["department_id"]))
    except (ValueError, TypeError):
        raise HTTPException(422, {"error": "invalid_department"})
    department = db.get(Department, department_id)
    if department is None or not department.is_active:
        raise HTTPException(422, {"error": "invalid_department", "message": "Choose an active department."})
    if not (permits(db, actor, "people.create", department_id=department.id) or
            permits(db, actor, "hr_onboarding.create", department_id=department.id)):
        raise HTTPException(403, {"error": "department_scope_denied"})
    if data.get("approval_level") or data.get("is_approver"):
        if not permits(db, actor, "people.authority", department_id=department.id):
            raise HTTPException(403, {"error": "capability_required", "message": "Requires people.authority."})

    onboarding_ref = data.get("onboarding_ref")
    if hr_create and not can_create:
        if not onboarding_ref:
            raise HTTPException(422, {"error": "onboarding_ref_required"})
        scoped = db.scalar(select(UserCapability.id).where(
            UserCapability.user_id == actor.id,
            UserCapability.capability == "hr_onboarding.create",
            UserCapability.scope_department_id == department.id,
        ))
        unscoped = db.scalar(select(UserCapability.id).where(
            UserCapability.user_id == actor.id,
            UserCapability.capability == "hr_onboarding.create",
            UserCapability.scope_department_id.is_(None),
        ))
        if scoped is None and unscoped is None:
            raise HTTPException(403, {"error": "department_scope_denied"})

    email = (data.get("work_email") or body.get("login_email") or "").strip().lower() or None
    employee_code = str(data["employee_code"]).strip()
    duplicate = db.scalar(select(Employee).where(or_(
        Employee.employee_code == employee_code,
        Employee.work_email == email if email else False,
        Employee.onboarding_ref == onboarding_ref if onboarding_ref else False,
    )))
    if duplicate:
        raise HTTPException(409, {"error": "identity_conflict", "message": "Employee code, email, or onboarding link already exists."})

    auth_type = body.get("auth_type", "google" if email else "local_pin")
    if auth_type not in {"google", "local_pin"}:
        raise HTTPException(422, {"error": "invalid_auth_type"})
    if auth_type == "google" and not email:
        raise HTTPException(422, {"error": "email_required"})

    # Validate every pair before adding anything, so malformed grants cannot partially land.
    grant_specs: list[tuple[Service, ServiceRole, dict]] = []
    for spec in body.get("grants", []):
        service = db.scalar(select(Service).where(Service.slug == spec.get("service_slug"), Service.is_active.is_(True)))
        if service is None:
            raise HTTPException(422, {"error": "invalid_service_role", "service": spec.get("service_slug")})
        roles = spec.get("roles") or ([spec["role"]] if spec.get("role") else [])
        if not roles:
            raise HTTPException(422, {"error": "roles_required", "service": service.slug})
        for role_key in roles:
            role = db.scalar(select(ServiceRole).where(ServiceRole.service_id == service.id, ServiceRole.key == role_key))
            if role is None:
                raise HTTPException(422, {"error": "invalid_service_role", "service": service.slug, "role": role_key})
            grant_specs.append((service, role, spec))
    if grant_specs and not has_capability(db, actor, "grants.add", department_id=department.id):
        raise HTTPException(403, {"error": "capability_required", "message": "Requires grants.add."})

    emp = Employee(
        employee_code=employee_code, full_name=str(data["full_name"]).strip(),
        work_email=email, department_id=department.id, hr_department=department.name,
        onboarding_ref=onboarding_ref, division=data["division"], job_title=data["job_title"],
        band=data["band"], approval_level=data.get("approval_level"), notes=data.get("notes"),
        status=data.get("status", "active"), is_approver=bool(data.get("is_approver", False)),
    )
    db.add(emp)
    try:
        db.flush()
        user = User(
            employee_id=emp.id, login_email=email, auth_type=auth_type,
            pin_hash=hash_pin(f"{secrets.randbelow(1_000_000):06d}"), is_active=True,
        )
        db.add(user)
        db.flush()
        for service, role, spec in grant_specs:
            require_grant_ceiling(db, actor, user, service, role)
            grant = Grant(user_id=user.id, service_id=service.id, service_role_id=role.id,
                          granted_by=actor.id, reason=spec.get("reason"), origin=spec.get("origin", "manual"))
            db.add(grant)
            db.flush()
            audit(db, action="grant.create", actor_user_id=actor.id, target_type="grant",
                  target_id=grant.id, service_id=service.id, role=role.key, origin=grant.origin)
        audit(db, action="person.create", actor_user_id=actor.id, target_type="employee",
              target_id=emp.id, ip=client_ip(request), onboarding_ref=bool(onboarding_ref),
              grants=len(grant_specs))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "identity_conflict", "message": "Employee code, email, onboarding link, or grant already exists."})
    return {"employee": _employee_out(emp), "user": _user_out(user, emp), "grants_created": len(grant_specs)}


def _user_out(u: User, e: Employee) -> dict:
    return {
        "id": str(u.id),
        "employee_id": str(u.employee_id),
        "employee_code": e.employee_code,
        "full_name": e.full_name,
        "login_email": u.login_email,
        "auth_type": u.auth_type,
        "is_platform_admin": u.is_platform_admin,
        "is_active": u.is_active,
        # PIN login is keyed off pin_set_at, independent of auth_type -- a linked-Google
        # user still keeps pin_hash and can still PIN-login (see routers/auth.py).
        "pin_set": bool(u.pin_set_at),
        "locked": bool(u.locked_until and u.locked_until > datetime.now(timezone.utc)),
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
    }


# ── employees ────────────────────────────────────────────────────────────────
@router.get("/employees")
def list_employees(
    q: str | None = None,
    dept: str | None = None,
    status: str | None = None,
    limit: int = Query(50, le=200),
    cursor: str | None = None,
    admin: User = Depends(require_capability("people.view", allow_scoped=True)),
    db: OrmSession = Depends(get_db),
):
    stmt = select(Employee).order_by(Employee.employee_code)
    stmt = scope_query(db, admin, "people.view", stmt, Employee.department_id)
    if dept:
        stmt = stmt.where(Employee.hr_department == dept)
    if status:
        stmt = stmt.where(Employee.status == status)
    if cursor:
        stmt = stmt.where(Employee.employee_code > cursor)
    rows = list(db.scalars(stmt.limit(limit * 4 if q else limit)))
    if q:
        needle = q.lower()
        rows = [
            e for e in rows
            if needle in e.full_name.lower()
            or needle in e.employee_code.lower()
            or (e.work_email and needle in e.work_email.lower())
        ][:limit]
    next_cursor = rows[-1].employee_code if len(rows) == limit else None
    return {"employees": [_employee_out(e) for e in rows], "next_cursor": next_cursor}


@router.post("/employees")
def create_employee(body: dict, admin: User = Depends(require_capability("people.create")), db: OrmSession = Depends(get_db)):
    missing = [f for f in ("employee_code", "full_name", "hr_department", "division", "job_title", "band") if not body.get(f)]
    if missing:
        raise HTTPException(422, {"error": "missing_fields", "message": f"Required: {missing}"})

    emp = Employee(**{f: body.get(f) for f in EMPLOYEE_FIELDS if f in body})
    if body.get("approval_level") or body.get("is_approver") or body.get("manager_id"):
        require_target(db, admin, "people.authority", emp)
    db.add(emp)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "employee_conflict", "message": "Employee code or work email already exists."})

    audit(db, action="employee.create", actor_user_id=admin.id, target_type="employee", target_id=emp.id, ip=None)
    db.commit()
    return _employee_out(emp)


@router.patch("/employees/{employee_id}")
def update_employee(employee_id: str, body: dict, request: Request, admin: User = Depends(require_capability("people.edit", allow_scoped=True)), db: OrmSession = Depends(get_db)):
    emp = _get_or_404(db, Employee, employee_id, "employee_not_found")
    require_target(db, admin, "people.edit", emp)
    if emp.user:
        protect_identity_target(db, admin, emp.user)
        if "work_email" in body:
            require_target(db, admin, "credentials.reset", emp)
            protect_credential_target(db, admin, emp.user)
    if "status" in body and body["status"] not in {"active", "suspended", "exited"}:
        raise HTTPException(422, {"error": "invalid_status"})
    if any(key not in {*EMPLOYEE_PATCH_FIELDS, "department_id", "employee_code"} for key in body):
        raise HTTPException(422, {"error": "unknown_fields"})
    if "employee_code" in body:
        new_code = str(body["employee_code"] or "").strip()
        if not new_code or len(new_code) > 16:
            raise HTTPException(422, {"error": "bad_code", "message": "Enter a valid employee code (1–16 characters)."})
        norm_new = normalize_code(new_code)
        others = db.scalars(select(Employee).where(Employee.id != emp.id)).all()
        if any(
            o.employee_code.upper() == new_code.upper() or (norm_new and normalize_code(o.employee_code) == norm_new)
            for o in others
        ):
            raise HTTPException(409, {"error": "code_taken", "message": f"Employee code {new_code} is already assigned to another person."})
        emp.employee_code = new_code
    if "full_name" in body:
        new_name = str(body["full_name"] or "").strip()
        if not new_name:
            raise HTTPException(422, {"error": "bad_name", "message": "Full name cannot be empty."})
        body = {**body, "full_name": new_name}
    if any(key in body for key in ("approval_level", "is_approver", "manager_id", "band")):
        require_target(db, admin, "people.authority", emp)
    protected_status_change = (
        body.get("status") in {"suspended", "exited"} and emp.user
        and emp.user.is_platform_admin and emp.user.is_active
    )
    if protected_status_change:
        protected_admin_change(db, admin, emp.user, removing=True)
        active_admins = db.scalar(select(func.count()).select_from(User).join(Employee).where(
            User.is_platform_admin.is_(True), User.is_active.is_(True), Employee.status == "active"
        )) or 0
        if not admin.is_platform_admin or active_admins <= 1:
            audit(db, action="admin.protected_attempt", actor_user_id=admin.id,
                  target_type="employee", target_id=emp.id, ip=client_ip(request), requested=list(body))
            db.commit()
            raise HTTPException(409 if admin.is_platform_admin else 403,
                                {"error": "protected_admin", "message": "An active IT Admin must remain."})
    if ("department_id" in body or "hr_department" in body) and not has_capability(db, admin, "departments.assign", department_id=emp.department_id):
        raise HTTPException(403, {"error": "capability_required", "message": "Requires departments.assign."})
    if "department_id" in body:
        try:
            department = db.get(Department, uuid.UUID(str(body["department_id"])))
        except (ValueError, TypeError):
            department = None
        if department is None or not department.is_active:
            raise HTTPException(422, {"error": "invalid_department"})
        emp.department_id = department.id
        emp.hr_department = department.name
    elif "hr_department" in body and body["hr_department"] != emp.hr_department:
        department = db.scalar(select(Department).where(Department.name == body["hr_department"], Department.is_active.is_(True)))
        if department is None:
            raise HTTPException(422, {"error": "invalid_department", "message": "Choose an existing department."})
        emp.department_id = department.id
    if "department_id" in body or "hr_department" in body:
        require_target(db, admin, "departments.assign", emp)
    for f in EMPLOYEE_PATCH_FIELDS:
        if f in body:
            setattr(emp, f, body[f])
    if emp.user and any(f in body for f in ("status", "department_id", "hr_department", "approval_level", "is_approver", "manager_id", "band")):
        revoke_identity(db, emp.user, reason="employee_authority_changed", actor_id=admin.id)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "employee_conflict", "message": "Employee code or work email already exists."})

    audit(db, action="employee.update", actor_user_id=admin.id, target_type="employee", target_id=emp.id, fields=list(body))
    db.commit()
    return _employee_out(emp)


@router.delete("/employees/{employee_id}", status_code=204)
def delete_employee(
    employee_id: str,
    request: Request,
    admin: User = Depends(require_capability("people.edit", allow_scoped=True)),
    db: OrmSession = Depends(get_db),
):
    """Permanently remove an employee record (and its linked user/grants via CASCADE).

    Intended for cleaning up mistaken entries. Protected IT Admin accounts and the
    calling administrator's own record cannot be deleted.
    """
    emp = _get_or_404(db, Employee, employee_id, "employee_not_found")
    require_target(db, admin, "people.edit", emp)
    if admin.employee_id == emp.id:
        raise HTTPException(409, {"error": "self_delete", "message": "You cannot delete your own account."})
    if emp.user:
        protect_identity_target(db, admin, emp.user)
        if emp.user.is_platform_admin:
            audit(db, action="admin.protected_attempt", actor_user_id=admin.id,
                  target_type="employee", target_id=emp.id, ip=client_ip(request), requested=["delete"])
            db.commit()
            raise HTTPException(403, {"error": "protected_admin", "message": "Protected IT Admin accounts cannot be deleted."})
        revoke_identity(db, emp.user, reason="employee_deleted", actor_id=admin.id)
    audit(
        db,
        action="employee.delete",
        actor_user_id=admin.id,
        target_type="employee",
        target_id=emp.id,
        ip=client_ip(request),
        employee_code=emp.employee_code,
        full_name=emp.full_name,
        work_email=emp.work_email,
    )
    db.delete(emp)
    db.commit()
    return Response(status_code=204)


# ── sign-in emails ───────────────────────────────────────────────────────────
def _emails_out(db: OrmSession, emp: Employee) -> dict:
    user = emp.user
    personal = personal_email_for(db, user) if user else None
    return {
        "official": (user.login_email if user and user.login_email else emp.work_email),
        "personal": personal.email if personal else None,
        "personal_verified": bool(personal and personal.verified_at),
    }


@router.get("/employees/{employee_id}/emails")
def get_employee_emails(employee_id: str, admin: User = Depends(require_capability("people.view", allow_scoped=True)), db: OrmSession = Depends(get_db)):
    emp = _get_or_404(db, Employee, employee_id, "employee_not_found")
    require_target(db, admin, "people.view", emp)
    return _emails_out(db, emp)


@router.put("/employees/{employee_id}/emails")
def set_employee_emails(employee_id: str, body: dict, request: Request, admin: User = Depends(require_capability("credentials.reset", allow_scoped=True)), db: OrmSession = Depends(get_db)):
    """Add or change the addresses a person can sign in with. `official` is the company
    address (Google sign-in); `personal` is an optional Gmail that still needs the person to
    type their employee code the first time. Send only the field being changed; an empty
    string removes that address (removing `official` switches them to PIN sign-in)."""
    emp = _get_or_404(db, Employee, employee_id, "employee_not_found")
    user = emp.user
    require_target(db, admin, "credentials.reset", emp)
    if user:
        protect_credential_target(db, admin, user)
    changed = []

    def end_sessions():
        now = datetime.now(timezone.utc)
        for s in db.scalars(select(Session).where(Session.user_id == user.id, Session.revoked_at.is_(None))):
            s.revoked_at = now

    if "official" in body and not body["official"]:
        # Remove the Google sign-in: the person falls back to their PIN.
        if user and user.is_platform_admin:
            raise HTTPException(409, {"error": "protected_admin", "message": "An IT Admin keeps their Google sign-in."})
        if user and not user.pin_set_at:
            raise HTTPException(409, {"error": "no_pin", "message": "Issue a PIN first, or they could not sign in at all."})
        if user and user.login_email:
            user.login_email, user.auth_type = None, "local_pin"
            end_sessions()
        emp.work_email = None
        changed.append("official")
    elif body.get("official"):
        official, _, err = clean_email(body["official"])
        if err or official is None:
            raise HTTPException(422, {"error": "invalid_email", "message": f"Official email: {err}."})
        if not is_company_email(official):
            raise HTTPException(422, {"error": "not_company_email", "message": "The official email must be a company address."})
        clash = db.scalar(select(Employee).where(func.lower(Employee.work_email) == official, Employee.id != emp.id))
        uclash = db.scalar(select(User).where(func.lower(User.login_email) == official, User.employee_id != emp.id))
        if clash or uclash or db.get(PersonalEmail, official):
            raise HTTPException(409, {"error": "email_in_use", "message": "That address already belongs to another account."})
        emp.work_email = official
        if user:
            if user.login_email and user.login_email.lower() != official:
                end_sessions()
            user.login_email, user.auth_type = official, "google"
        changed.append("official")

    if "personal" in body:
        raw = body["personal"]
        current = personal_email_for(db, user) if user else None
        if raw in (None, ""):
            if current:
                db.delete(current); db.flush()
                changed.append("personal")
        else:
            if user is None:
                raise HTTPException(409, {"error": "no_account", "message": "This person has no MM OS account yet."})
            personal, _, err = clean_email(raw)
            if err or personal is None:
                raise HTTPException(422, {"error": "invalid_email", "message": f"Personal email: {err}."})
            other = db.get(PersonalEmail, personal)
            owner = db.scalar(select(User).where(func.lower(User.login_email) == personal))
            if (other and other.user_id != user.id) or (owner and owner.id != user.id):
                raise HTTPException(409, {"error": "email_in_use", "message": "That address already belongs to another account."})
            if current is None or current.email != personal:
                if current:
                    db.delete(current); db.flush()
                db.add(PersonalEmail(email=personal, user_id=user.id))
                changed.append("personal")

    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "email_in_use", "message": "That address already belongs to another account."})
    if changed:
        if user:
            revoke_identity(db, user, reason="identity_email_changed", actor_id=admin.id)
        audit(db, action="employee.emails", actor_user_id=admin.id, target_type="employee",
              target_id=emp.id, ip=client_ip(request), fields=changed)
    db.commit()
    db.refresh(emp)
    return _emails_out(db, emp)


@router.post("/employees/import")
def import_employees(
    file: UploadFile,
    commit: bool = Query(False),
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_db),
):
    """Dry run by default (see docs/03). `?commit=true` applies exactly the same diff that
    was just previewed — computed a second time server-side rather than trusted from the
    client, so nothing can slip in between preview and apply."""
    try:
        rows = load_sheet_rows(file.file)
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, {"error": "bad_workbook", "message": str(exc)})

    diff = compute_diff(db, rows)
    result = {
        "new": [{"employee_code": r.employee_code, "full_name": r.full_name} for r in diff.new],
        "changed": [
            {"employee_code": r.employee_code, "full_name": r.full_name, "fields": {k: list(v) for k, v in fd.items()}}
            for r, fd in diff.changed
        ],
        "missing": diff.missing_codes,
        "conflicts": diff.conflicts,
        "proposed_grants": [
            {"employee_code": c, "full_name": n, "text": t} for c, n, t in diff.proposed_grants
        ],
        "committed": False,
    }
    if commit:
        apply_diff(db, diff)
        audit(
            db, action="employee.import", actor_user_id=admin.id,
            new=len(diff.new), changed=len(diff.changed), conflicts=len(diff.conflicts),
        )
        db.commit()
        result["committed"] = True
    return result


# ── people sheet (per-person accounts + access, app/people_sheet.py) ─────────────
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/people/template.xlsx")
def people_template(admin: User = Depends(require_admin), db: OrmSession = Depends(get_db)):
    """An empty people sheet whose dropdowns come from the live services and roles."""
    data = people_sheet.build_workbook(people_sheet.service_columns(db))
    return Response(data, media_type=XLSX,
                    headers={"Content-Disposition": 'attachment; filename="mmos-people-sheet.xlsx"'})


@router.post("/people/import")
def people_import(
    file: UploadFile,
    request: Request,
    dry_run: bool = Query(True),
    skip: str = Form(""),
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_db),
):
    """Dry run by default: the whole import runs against real rows and is rolled back, so the
    preview is exactly what `dry_run=false` does. The apply re-reads the file rather than
    trusting the preview; `skip` is a JSON list of "EMPLOYEE_CODE:slug" access changes the
    admin unticked, which are left as they are."""
    services = people_sheet.service_columns(db)
    try:
        parsed = people_sheet.parse_workbook(io.BytesIO(file.file.read()), services, people_sheet.role_names(db))
    except Exception as exc:  # openpyxl raises a zoo of types for a file that is not a workbook
        raise HTTPException(422, {"error": "bad_workbook", "message": str(exc) or "That file is not a readable .xlsx workbook."})
    try:
        keys = set(json.loads(skip)) if skip else set()
    except (ValueError, TypeError):
        raise HTTPException(422, {"error": "bad_skip", "message": "skip must be a JSON list."})
    try:
        result = people_sheet.run_import(db, parsed, services, actor=admin, skip=keys)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "people_conflict", "message": "A row conflicts with an existing account. Run the dry run again."})
    if dry_run:
        db.rollback()
        return {"dry_run": True, **result}
    s = result["summary"]
    audit(db, action="people.import", actor_user_id=admin.id, ip=client_ip(request),
          created=s.get("create", 0), updated=s.get("update", 0), rejected=s.get("rejected", 0),
          grants_created=s.get("grants_created", 0), grants_changed=s.get("grants_changed", 0),
          grants_removed=s.get("grants_removed", 0), skipped=len(keys))
    db.commit()
    return {"dry_run": False, **result}


# ── users ────────────────────────────────────────────────────────────────────
@router.get("/users")
def list_users(
    q: str | None = None,
    is_active: bool | None = None,
    limit: int = Query(50, le=200),
    admin: User = Depends(require_capability("people.view", allow_scoped=True)),
    db: OrmSession = Depends(get_db),
):
    stmt = select(User, Employee).join(Employee, User.employee_id == Employee.id).order_by(Employee.employee_code)
    stmt = scope_query(db, admin, "people.view", stmt, Employee.department_id)
    if is_active is not None:
        stmt = stmt.where(User.is_active == is_active)
    rows = list(db.execute(stmt))
    if q:
        needle = q.lower()
        rows = [
            (u, e) for u, e in rows
            if needle in e.full_name.lower()
            or needle in e.employee_code.lower()
            or (u.login_email and needle in u.login_email.lower())
        ]
    rows = rows[:limit]
    return {"users": [_user_out(u, e) for u, e in rows]}


@router.patch("/users/{user_id}")
def update_user(user_id: str, body: dict, request: Request, admin: User = Depends(current_user), db: OrmSession = Depends(get_db)):
    user = _get_or_404(db, User, user_id, "user_not_found")
    require_target(db, admin, "people.edit", user.employee)
    if not body or any(key not in {"is_platform_admin", "is_active"} for key in body) or any(type(value) is not bool for value in body.values()):
        raise HTTPException(422, {"error": "invalid_user_patch"})
    if "is_platform_admin" in body:
        protected_admin_change(db, admin, user, removing=not body["is_platform_admin"])
        if admin.id == user.id and body["is_platform_admin"] and not user.is_platform_admin:
            raise HTTPException(403, {"error": "delegation_escalation"})
    if user.is_platform_admin and body.get("is_active") is False:
        protected_admin_change(db, admin, user, removing=True)

    ip = client_ip(request)
    now = datetime.now(timezone.utc)

    if "is_platform_admin" in body and not has_capability(db, admin, "admin_roles.manage"):
        raise HTTPException(403, {"error": "capability_required"})
    if "is_active" in body and not has_capability(db, admin, "people.edit", department_id=user.employee.department_id):
        raise HTTPException(403, {"error": "capability_required"})
    if user.is_platform_admin and not admin.is_platform_admin and (
        body.get("is_platform_admin") is False or body.get("is_active") is False
    ):
        audit(db, action="admin.protected_attempt", actor_user_id=admin.id,
              target_type="user", target_id=user.id, ip=ip, requested=list(body))
        db.commit()
        raise HTTPException(403, {"error": "protected_admin"})

    removing_admin = user.is_platform_admin and (
        body.get("is_platform_admin") is False or body.get("is_active") is False
    )
    if removing_admin:
        active_admins = db.scalar(select(func.count()).select_from(User).where(
            User.is_platform_admin.is_(True), User.is_active.is_(True)
        )) or 0
        if active_admins <= 1:
            audit(db, action="admin.protected_attempt", actor_user_id=admin.id,
                  target_type="user", target_id=user.id, ip=ip, requested=list(body))
            db.commit()
            raise HTTPException(409, {"error": "last_active_admin", "message": "MM OS must retain an active IT Admin."})

    if "is_platform_admin" in body:
        new_admin = bool(body["is_platform_admin"])
        if new_admin != user.is_platform_admin:
            user.is_platform_admin = new_admin
            revoke_identity(db, user, reason="platform_authority_changed", actor_id=admin.id)
            audit(db, action="admin.role_change", actor_user_id=admin.id,
                  target_type="user", target_id=user.id, ip=ip, enabled=new_admin)

    if "is_active" in body:
        new_active = bool(body["is_active"])
        was_active = user.is_active
        user.is_active = new_active

        if was_active and not new_active:
            # Deactivating a user: flip the flag, revoke every live session, and write a
            # revocation row — all in this one transaction (docs/03 "Rules that hold
            # everywhere": access removal is never a two-step that can half-fail).
            live_sessions = db.scalars(
                select(Session).where(Session.user_id == user.id, Session.revoked_at.is_(None))
            )
            for s in live_sessions:
                s.revoked_at = now
            db.add(
                Revocation(
                    subject=user.subject,
                    service_id=None,  # global — every service must stop trusting this user
                    reason="user_deactivated",
                    revoked_by=admin.id,
                    purge_after=now + timedelta(hours=2),
                )
            )
            audit(db, action="user.deactivate", actor_user_id=admin.id, target_type="user", target_id=user.id, ip=ip)
        elif new_active and not was_active:
            audit(db, action="user.activate", actor_user_id=admin.id, target_type="user", target_id=user.id, ip=ip)

    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "user_conflict", "message": "That change violates a PIN/admin rule (e.g. a PIN user cannot be platform admin)."})

    db.commit()
    employee = db.get(Employee, user.employee_id)
    return _user_out(user, employee)


@router.post("/users/{user_id}/pin")
def set_user_pin(user_id: str, body: dict | None = None, request: Request = None, admin: User = Depends(require_capability("credentials.reset", allow_scoped=True)), db: OrmSession = Depends(get_db)):
    """Issue or reset a PIN. Returns the raw PIN once — it is never retrievable again.

    `{"clear": true}` cannot literally null the stored hash: models.py's `pin_required`
    CHECK forbids `auth_type='local_pin' AND pin_hash IS NULL` (see handoff
    ## Contract objections). Clearing instead resets to an unusable placeholder hash and
    nulls `pin_set_at`, which is the actual "PIN not set" signal the admin UI reads.
    """
    # Every user gets PIN login regardless of auth_type (owner ruling: PIN-first for
    # everyone, plus optional Google linking that keeps pin_hash intact) -- so issuing or
    # resetting a PIN is never blocked by auth_type here.
    user = _get_or_404(db, User, user_id, "user_not_found")
    require_target(db, admin, "credentials.reset", user.employee)
    protect_credential_target(db, admin, user)

    body = body or {}
    ip = client_ip(request) if request else None

    if body.get("clear"):
        placeholder = f"{secrets.randbelow(1_000_000):06d}"
        user.pin_hash = hash_pin(placeholder)
        user.pin_set_at = None
        user.failed_pin_attempts = 0
        user.locked_until = None
        audit(db, action="user.pin_clear", actor_user_id=admin.id, target_type="user", target_id=user.id, ip=ip)
        revoke_identity(db, user, reason="credential_reset", actor_id=admin.id)
        db.commit()
        return {"pin": None, "cleared": True}

    pin = body.get("pin")
    if pin is not None:
        pin = str(pin)
    else:
        pin = f"{secrets.randbelow(1_000_000):06d}"

    try:
        pin = issue_one_time_pin(db, user, pin=pin)
    except ValueError as exc:
        raise HTTPException(422, {"error": "bad_pin", "message": str(exc)})

    audit(db, action="user.pin_set", actor_user_id=admin.id, target_type="user", target_id=user.id, ip=ip)
    db.commit()
    return {"pin": pin}


# ── real-person provisioning ───────────────────────────────────────────────────
@router.post("/provision")
def provision_people(
    body: dict, request: Request, admin: User = Depends(require_admin), db: OrmSession = Depends(get_db)
):
    """Provision specific named employees (by code) with a real ONE-TIME PIN they must change
    on first login. This is how IT brings real staff online for the actual rollout, replacing
    the demo seed. It works on people already imported (via the sheet importer); it never reads
    a spreadsheet and never carries a name in its request -- only employee codes.

    Body: {"employee_codes": ["MM05", ...], "pin_length": 6, "platform_admin": false}. Each PIN is
    returned ONCE, in the response, and is never retrievable again -- hand each to its person
    directly. A code with no MM OS login yet is reported under `skipped`, not silently dropped.

    `platform_admin: true` provisions the management layer: the listed people get the EXACT same
    full IT-admin-equivalent access as the itadmin layer (act + approve + see everything), not a
    view-only role -- an explicit owner decision (28 Aug 2026) that deliberately gives heads
    IT-level power. See provision.provision_by_code for how this satisfies the no_pin_admins
    CHECK (admins authenticate as google + keep a one-time PIN)."""
    codes = body.get("employee_codes") or body.get("codes") or []
    if isinstance(codes, str):
        codes = [codes]
    if not isinstance(codes, list) or not codes:
        raise HTTPException(422, {"error": "no_codes", "message": "Provide employee_codes: a non-empty list."})
    length = int(body.get("pin_length") or 6)
    platform_admin = bool(body.get("platform_admin"))

    ip = client_ip(request)
    provisioned: list[dict] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    for raw in codes:
        code = str(raw).strip()
        if not code or code in seen:
            continue
        seen.add(code)
        pin, status = provision_by_code(db, code, length=length, platform_admin=platform_admin)
        if status == "provisioned":
            provisioned.append({"employee_code": code, "pin": pin, "platform_admin": platform_admin})
            audit(
                db, action="user.provision", actor_user_id=admin.id, target_type="employee",
                target_id=code, ip=ip, platform_admin=platform_admin,
            )
        else:
            skipped.append({"employee_code": code, "reason": status})
    db.commit()
    return {"provisioned": provisioned, "skipped": skipped}


# ── functional-mailbox accounts ────────────────────────────────────────────────
# The operational "add & customize" surface for the FUNCTIONAL-MAILBOX accounts MM OS now
# provisions (purchase.c2@, central.stores@, sales@ ...). These endpoints share ONE per-row
# core with the CLI loader (scripts/provision_functional.py) via app.provision.provision_account
# so an account created here and one loaded from the roster CSV are byte-for-byte the same.
# A "functional account" is any Employee whose job_title is FUNCTIONAL_JOB_TITLE.


def _account_out(db: OrmSession, u: User, e: Employee) -> dict:
    return {
        "id": str(u.id),
        "employee_id": str(e.id),
        "employee_code": e.employee_code,
        "email": u.login_email or e.work_email,
        "label": e.full_name,
        "department": e.hr_department,
        "approval_level": e.approval_level,
        "is_platform_admin": u.is_platform_admin,
        "auth_type": u.auth_type,
        "is_active": u.is_active,
        "pin_set": bool(u.pin_set_at),
        "must_change_pin": must_change_pin(db, u),
    }


def _derive_employee_code(db: OrmSession, email: str) -> str:
    """Derive a unique employee_code (String(16)) for a functional mailbox with no explicit
    code -- from the mailbox local-part, e.g. "purchase.c2@..." -> "PURCHASE.C2". Adds a short
    random suffix if that base is already taken by a different account."""
    local = email.split("@", 1)[0]
    base = re.sub(r"[^A-Za-z0-9.]", "", local).upper()[:16].strip(".") or "FN"
    candidate = base
    while db.scalar(select(Employee).where(Employee.employee_code == candidate)):
        candidate = (base[:9] + secrets.token_hex(3).upper())[:16]
    return candidate


def _resolve_code(db: OrmSession, *, email: str, explicit: str | None) -> str:
    """Which employee_code this account keys on: an explicit code wins; otherwise reuse the
    code of any existing account already on this email (so re-adding the same mailbox updates
    in place rather than erroring on the unique work_email); otherwise derive a fresh one."""
    if explicit:
        return explicit
    existing = db.scalar(select(Employee).where(Employee.work_email == email))
    if existing is None:
        user = db.scalar(select(User).where(User.login_email == email))
        existing = db.get(Employee, user.employee_id) if user else None
    return existing.employee_code if existing else _derive_employee_code(db, email)


def _account_by_user_id(db: OrmSession, user_id: str) -> tuple[User, Employee]:
    user = _get_or_404(db, User, user_id, "account_not_found")
    emp = db.get(Employee, user.employee_id)
    if emp is None:
        raise HTTPException(404, {"error": "account_not_found"})
    return user, emp


@router.get("/accounts")
def list_accounts(
    dept: str | None = None,
    admin: User = Depends(require_admin),
    db: OrmSession = Depends(get_db),
):
    """List functional-mailbox accounts (Employee.job_title == FUNCTIONAL_JOB_TITLE), optionally
    filtered by department. Personal-employee accounts are managed on the People page instead."""
    stmt = (
        select(User, Employee)
        .join(Employee, User.employee_id == Employee.id)
        .where(Employee.job_title == FUNCTIONAL_JOB_TITLE)
        .order_by(Employee.hr_department, Employee.employee_code)
    )
    if dept:
        stmt = stmt.where(Employee.hr_department == dept)
    rows = list(db.execute(stmt))
    return {"accounts": [_account_out(db, u, e) for u, e in rows]}


@router.post("/accounts")
def create_account(
    body: dict, request: Request, admin: User = Depends(require_admin), db: OrmSession = Depends(get_db)
):
    """Create OR customize one functional account. Idempotent on email: re-posting the same
    mailbox updates it in place. Returns the account plus a one-time PIN the FIRST time a PIN is
    issued (a freshly created account, or when `reset: true`); the PIN is shown once, never
    retrievable again. Blank approval_level / falsey platform_admin never demote an existing
    account (see app.provision.provision_account).

    New accounts default to `is_active=False` -- review-then-enable is the norm now, so a
    freshly created mailbox cannot sign in until an admin enables it (here, via PATCH, or in
    the admin Accounts page). Pass `active: true` to create it already enabled. Re-posting an
    EXISTING account never changes its is_active either way (see provision_account)."""
    email = (body.get("email") or body.get("login_email") or "").strip()
    if not email:
        raise HTTPException(422, {"error": "missing_email", "message": "email is required."})
    department = (body.get("department") or "").strip()
    role = (body.get("role") or "requester").strip() or "requester"
    approval_level = body.get("approval_level")
    approval_level = approval_level.strip() if isinstance(approval_level, str) else None
    platform_admin = bool(body.get("platform_admin"))
    active = bool(body.get("active"))
    reset = bool(body.get("reset"))
    code = _resolve_code(db, email=email, explicit=(body.get("employee_code") or "").strip() or None)

    result = provision_account(
        db,
        employee_code=code,
        login_email=email,
        department=department,
        role=role,
        approval_level=approval_level or None,
        platform_admin=platform_admin,
        active=active,
        commit=True,
        reset=reset,
    )
    if result.user_action == "admin_no_email":
        db.rollback()
        raise HTTPException(422, {"error": "admin_no_email", "message": "A management head needs an email to sign in as."})
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "account_conflict", "message": "That employee code or email already belongs to another account."})

    emp = db.scalar(select(Employee).where(Employee.employee_code == code))
    user = db.scalar(select(User).where(User.employee_id == emp.id))
    audit(
        db, action="account.provision", actor_user_id=admin.id, target_type="employee",
        target_id=code, ip=client_ip(request), platform_admin=result.platform_admin,
        created=result.employee_action in ("created",),
    )
    db.commit()
    return {
        "account": _account_out(db, user, emp),
        "pin": result.pin,
        "created": result.employee_action == "created",
    }


@router.post("/accounts/bulk")
def bulk_accounts(
    body: dict, request: Request, admin: User = Depends(require_admin), db: OrmSession = Depends(get_db)
):
    """Bulk create/update functional accounts from parsed roster rows (the frontend parses the
    CSV and sends JSON). `dry_run: true` reports what WOULD change and writes nothing; `dry_run:
    false` applies and returns the one-time PIN list. Each row: {employee_code?, email, department,
    role?, approval_level?, platform_admin?, active?}.

    New accounts default to `is_active=False` -- IT reviews the import and enables each mailbox
    in the admin Accounts page. A row (or the whole import) can pass `active: true` to create
    already enabled instead. An account that already exists is never re-enabled or re-disabled
    by this endpoint either way (see app.provision.provision_account)."""
    rows = body.get("rows")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(422, {"error": "no_rows", "message": "Provide rows: a non-empty list."})
    dry_run = bool(body.get("dry_run", True))
    reset = bool(body.get("reset"))
    default_active = bool(body.get("active"))  # whole-import override; a row's own "active" wins

    out_rows: list[dict] = []
    pins: list[dict] = []
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    seen: set[str] = set()
    try:
        for raw in rows:
            email = (raw.get("email") or raw.get("login_email") or "").strip()
            if not email:
                continue
            code = (raw.get("employee_code") or "").strip() or _resolve_code(db, email=email, explicit=None)
            if code in seen:
                continue
            seen.add(code)
            approval = raw.get("approval_level")
            approval = approval.strip() if isinstance(approval, str) else None
            result = provision_account(
                db,
                employee_code=code,
                login_email=email,
                department=(raw.get("department") or "").strip(),
                role=(raw.get("role") or "requester").strip() or "requester",
                approval_level=approval or None,
                platform_admin=bool(raw.get("platform_admin")),
                active=bool(raw["active"]) if "active" in raw else default_active,
                commit=not dry_run,
                reset=reset,
            )
            if result.employee_action in ("created", "would_create"):
                counts["created"] += 1
            elif result.employee_action in ("updated", "would_update"):
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
            out_rows.append({
                "employee_code": result.employee_code,
                "email": result.login_email,
                "employee_action": result.employee_action,
                "user_action": result.user_action,
                "platform_admin": result.platform_admin,
                "approval_level": result.approval_level,
                "active": result.active,
            })
            if result.pin:
                pins.append({
                    "employee_code": result.employee_code,
                    "email": result.login_email,
                    "pin": result.pin,
                    "platform_admin": result.platform_admin,
                })
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "account_conflict", "message": "A row's employee code or email conflicts with an existing account."})

    if dry_run:
        db.rollback()
        return {
            "dry_run": True,
            "would_create": counts["created"],
            "would_update": counts["updated"],
            "unchanged": counts["unchanged"],
            "rows": out_rows,
        }

    audit(
        db, action="account.bulk_provision", actor_user_id=admin.id, target_type="employee",
        target_id=None, ip=client_ip(request),
        created=counts["created"], updated=counts["updated"],
    )
    db.commit()
    return {
        "dry_run": False,
        "created": counts["created"],
        "updated": counts["updated"],
        "unchanged": counts["unchanged"],
        "rows": out_rows,
        "pins": pins,
    }


@router.post("/accounts/{account_id}/reset-pin")
def reset_account_pin(
    account_id: str, request: Request, admin: User = Depends(require_admin), db: OrmSession = Depends(get_db)
):
    """Reissue a one-time must-change PIN for a functional account. Returns the PIN once."""
    user, _emp = _account_by_user_id(db, account_id)
    protect_identity_target(db, admin, user)
    pin = issue_one_time_pin(db, user)
    audit(
        db, action="account.reset_pin", actor_user_id=admin.id, target_type="user",
        target_id=user.id, ip=client_ip(request),
    )
    db.commit()
    return {"pin": pin}


@router.patch("/accounts/{account_id}")
def patch_account(
    account_id: str, body: dict, request: Request, admin: User = Depends(require_admin), db: OrmSession = Depends(get_db)
):
    """Customize one functional account. Only keys present in the body change; an ABSENT key is
    left untouched. To CLEAR approval_level send it as null or "" explicitly. Toggling
    platform_admin on satisfies models.py's no_pin_admins CHECK the same way provisioning does
    (flip to google auth, set login_email)."""
    user, emp = _account_by_user_id(db, account_id)
    if any(k not in {"department", "label", "approval_level", "platform_admin", "is_active"} for k in body):
        raise HTTPException(422, {"error": "unknown_fields"})
    if any(k in body and type(body[k]) is not bool for k in ("platform_admin", "is_active")):
        raise HTTPException(422, {"error": "invalid_boolean"})
    if user.is_platform_admin and (body.get("platform_admin") is False or body.get("is_active") is False):
        protected_admin_change(db, admin, user, removing=True)
    ip = client_ip(request)
    now = datetime.now(timezone.utc)
    changed: list[str] = []

    if "department" in body and body["department"]:
        department = db.scalar(select(Department).where(Department.name == str(body["department"]).strip(), Department.is_active.is_(True)))
        if department is None:
            raise HTTPException(422, {"error": "invalid_department"})
        emp.hr_department = department.name
        emp.department_id = department.id
        changed.append("department")
    if "label" in body and body["label"]:
        emp.full_name = str(body["label"]).strip()
        changed.append("label")

    if "approval_level" in body:  # present => explicit set/clear (null/"" clears)
        val = body["approval_level"]
        emp.approval_level = str(val).strip() if isinstance(val, str) and val.strip() else None
        changed.append("approval_level")

    if "platform_admin" in body:
        want = bool(body["platform_admin"])
        if want and not user.is_platform_admin:
            email = user.login_email or emp.work_email
            if not email:
                raise HTTPException(422, {"error": "admin_no_email", "message": "A management head needs an email to sign in as."})
            user.login_email = email
            user.auth_type = "google"  # no_pin_admins: an admin can never be local_pin
            user.is_platform_admin = True
        elif not want:
            user.is_platform_admin = False
        changed.append("platform_admin")

    if "is_active" in body:
        new_active = bool(body["is_active"])
        was_active = user.is_active
        user.is_active = new_active
        if was_active and not new_active:
            for s in db.scalars(
                select(Session).where(Session.user_id == user.id, Session.revoked_at.is_(None))
            ):
                s.revoked_at = now
            db.add(Revocation(
                subject=user.subject, service_id=None, reason="user_deactivated",
                revoked_by=admin.id, purge_after=now + timedelta(hours=2),
            ))
        changed.append("is_active")

    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, {"error": "account_conflict", "message": "That change violates a PIN/admin/email rule."})

    audit(
        db, action="account.update", actor_user_id=admin.id, target_type="user",
        target_id=user.id, ip=ip, fields=changed,
    )
    if changed:
        revoke_identity(db, user, reason="account_authority_changed", actor_id=admin.id)
    db.commit()
    return _account_out(db, user, emp)
