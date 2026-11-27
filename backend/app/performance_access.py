"""Resolve Performance roles from MM OS's employee directory and explicit grants."""
from datetime import datetime, timezone
from dataclasses import dataclass

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .departments import UNASSIGNED, canonical_department
from .models import Employee, Grant, PerformanceAccessDenial, Service, ServiceRole, User
from .provision import FUNCTIONAL_JOB_TITLE

SLUG = "performance"

@dataclass(frozen=True)
class PlatformAdminRole:
    key: str = "platform_admin"
    permissions: tuple = ("participate", "manage", "screen", "rate_management", "executive")

# Automatic assignments cannot acquire unrelated permissions from an edited role.
_AUTOMATIC_PERMISSIONS = {
    "employee": {"participate"},
    "hr": {"participate", "manage", "screen"},
    "management": {"participate", "rate_management"},
    "executive": {"participate", "executive"},
}
_EXECUTIVE_TITLES = {
    "ceo", "chief executive officer", "managing director", "founder and ceo",
    "founder & ceo", "co-founder and ceo", "co-founder & ceo",
}
_HR_TITLES = {
    "head of hr", "head of human resources", "hr head", "human resources head",
    "hr manager", "manager hr", "manager - hr", "human resources manager",
    "chief human resources officer", "chro",
}
_MANAGEMENT_TITLES = {
    "division head", "head of division", "vice president", "senior vice president",
    "executive vice president", "general manager",
}


def _normalized(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


def _directory_role(employee: Employee) -> str:
    title = _normalized(employee.job_title)
    band = _normalized(employee.band)
    approval = _normalized(employee.approval_level)
    if title in _EXECUTIVE_TITLES or (band == "l5" and approval == "l5 (apex)"):
        return "executive"
    if title in _HR_TITLES and canonical_department(employee.hr_department)[0] == "HR":
        return "hr"
    if band == "l4" and (approval == "l4 (div head)" or title in _MANAGEMENT_TITLES):
        return "management"
    return "employee"


def eligible(user: User, employee: Employee | None) -> bool:
    return bool(
        user.is_active and employee and employee.status == "active"
        and employee.job_title != FUNCTIONAL_JOB_TITLE
        and employee.employee_code != "MM-ITADMIN"
        and not (employee.hr_department == UNASSIGNED and not (employee.job_title or "").strip()
                 and employee.band == "N/A")
    )


def effective_access(db, user: User, employee: Employee | None, service: Service, *, now=None):
    """Return (roles, explicit expiries). Any explicit assignment suppresses derivation."""
    if not user.is_active or not service.is_active or service.launch_mode == "external":
        return [], []
    if user.is_platform_admin and employee and employee.status == "active" and employee.job_title != FUNCTIONAL_JOB_TITLE:
        return [PlatformAdminRole()], []
    if not eligible(user, employee):
        return [], []
    now = now or datetime.now(timezone.utc)
    grants = list(db.scalars(select(Grant).where(
        Grant.user_id == user.id, Grant.service_id == service.id,
        or_(Grant.expires_at.is_(None), Grant.expires_at > now),
    )))
    if grants:
        return [grant.role for grant in grants], [g.expires_at for g in grants if g.expires_at is not None]
    if db.get(PerformanceAccessDenial, user.id) or db.scalar(select(Grant.id).where(
        Grant.user_id == user.id, Grant.service_id == service.id,
    ).limit(1)):
        return [], []

    inferred = _directory_role(employee)
    roles = {role.key: role for role in service.roles}
    for key in (inferred, "employee") if inferred != "employee" else ("employee",):
        role = roles.get(key)
        permissions = set(role.permissions or []) if role else set()
        if "participate" in permissions and permissions <= _AUTOMATIC_PERMISSIONS[key]:
            return [role], []
    return [], []


def set_automatic_access(db, user_id, *, enabled: bool) -> bool:
    """Set directory fallback, returning whether the choice changed."""
    if enabled:
        result = db.execute(delete(PerformanceAccessDenial).where(PerformanceAccessDenial.user_id == user_id))
    else:
        insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        result = db.execute(insert(PerformanceAccessDenial).values(user_id=user_id).on_conflict_do_nothing())
    return bool(result.rowcount)
