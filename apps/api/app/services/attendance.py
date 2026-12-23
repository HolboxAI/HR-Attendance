"""Where a punch becomes a day.

Two operations, and the split matters:

  record_punch  - append one immutable row, idempotently
  recompute_day - throw away the derived day and rebuild it from the raw rows

Nothing ever edits a punch. Nothing ever hand-edits an attendance day. If a
number looks wrong, you fix the input and recompute - which means the number
always matches the evidence behind it.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.attendance import (
    AttendanceDay,
    Device,
    DeviceEnrollment,
    PunchEvent,
    ShiftAssignment,
    ShiftGroup,
    ShiftGroupMember,
    ShiftTemplate,
)
from app.models.employee import Employee
from app.models.org import Organization
from app.models.enums import AttendanceStatus, PunchDirection, PunchSource
from app.services.resolver import Punch, ShiftPolicy, resolve_day, shift_date_for

DEFAULT_POLICY = ShiftPolicy(start_time=time(9, 0), end_time=time(18, 0))


def dedupe_hash(
    device_serial: str | None,
    device_user_id: str | None,
    employee_code: str | None,
    ts: datetime,
    direction: str = "",
) -> str:
    """Same identity, same second, SAME DIRECTION, same row.

    A phone retrying a queued punch, or a reader replaying its buffer, must not
    create duplicates - and a retry always carries the same direction, so
    including it changes nothing for that case. What it fixes: an IN and an
    OUT landing in the same second used to collapse into one row, the second
    punch silently vanishing while the API answered "accepted". The UNIQUE
    index enforces the rule; this just produces the key.
    """
    stamp = ts.astimezone(timezone.utc).isoformat(timespec="seconds")
    key = (f"{device_serial or ''}|{device_user_id or ''}|"
           f"{employee_code or ''}|{stamp}|{direction}")
    return hashlib.sha256(key.encode()).hexdigest()


def resolve_shift(
    db: Session, employee: Employee | uuid.UUID, on: date
) -> tuple[ShiftTemplate | None, str, str | None, uuid.UUID | None]:
    """Resolves the shift template for an employee on a given date following PRD §8.5:
    1. Employee-specific shift assignment (direct override)
    2. Shift group assignment (via ShiftGroupMember -> ShiftGroup)
    3. Organization-wide default shift (Organization.settings['default_shift_template_id'] or first template)

    Returns: (template, source, group_name, assignment_id)
    where source is "direct" | "group" | "default" | "fallback"
    """
    emp_id = employee.id if hasattr(employee, "id") else (uuid.UUID(str(employee)) if not isinstance(employee, uuid.UUID) else employee)
    emp_org_id = getattr(employee, "org_id", None)
    if emp_org_id is None:
        emp_obj = db.get(Employee, emp_id)
        emp_org_id = emp_obj.org_id if emp_obj else None

    # 1. Direct employee assignment
    stmt = (
        select(ShiftTemplate, ShiftAssignment.id, ShiftAssignment.created_at)
        .join(ShiftAssignment, ShiftAssignment.shift_template_id == ShiftTemplate.id)
        .where(
            and_(
                ShiftAssignment.employee_id == emp_id,
                ShiftAssignment.effective_from <= on,
                (ShiftAssignment.effective_to.is_(None) | (ShiftAssignment.effective_to >= on)),
            )
        )
        .order_by(ShiftAssignment.effective_from.desc(), ShiftAssignment.created_at.desc())
    )
    direct_row = db.execute(stmt).first()

    # 2. Shift group assignment
    stmt_group = (
        select(ShiftTemplate, ShiftGroup.name, ShiftGroupMember.created_at)
        .join(ShiftGroup, ShiftGroup.shift_template_id == ShiftTemplate.id)
        .join(ShiftGroupMember, ShiftGroupMember.shift_group_id == ShiftGroup.id)
        .where(
            and_(
                ShiftGroupMember.employee_id == emp_id,
                ShiftGroup.org_id == emp_org_id,
                ShiftGroup.deleted_at.is_(None),
            )
        )
        .order_by(ShiftGroupMember.created_at.desc())
    )
    group_row = db.execute(stmt_group).first()

    # If both exist, respect the most recently created assignment
    if direct_row and group_row:
        direct_created = direct_row[2]
        group_created = group_row[2]
        if group_created and direct_created and group_created > direct_created:
            # Group was assigned AFTER direct assignment -> Group wins!
            return group_row[0], "group", group_row[1], None
        return direct_row[0], "direct", None, direct_row[1]

    if direct_row:
        return direct_row[0], "direct", None, direct_row[1]

    if group_row:
        return group_row[0], "group", group_row[1], None

    # 3. Organization default shift
    org = db.get(Organization, emp_org_id) if emp_org_id else None
    default_id = org.settings.get("default_shift_template_id") if org and org.settings else None
    if default_id:
        try:
            tpl = db.get(ShiftTemplate, uuid.UUID(str(default_id)))
            if tpl and tpl.org_id == emp_org_id:
                return tpl, "default", None, None
        except (ValueError, TypeError):
            pass

# No explicit default template set; falls back to DEFAULT_POLICY

    return None, "fallback", None, None


def policy_for(db: Session, employee: Employee, on: date) -> tuple[ShiftPolicy, uuid.UUID | None]:
    """The shift in force for this employee on this date."""
    tpl, _, _, _ = resolve_shift(db, employee, on)
    if tpl is None:
        return DEFAULT_POLICY, None

    return (
        ShiftPolicy(
            start_time=tpl.start_time,
            end_time=tpl.end_time,
            break_minutes=tpl.break_minutes,
            grace_minutes=tpl.grace_minutes,
            half_day_after_minutes=tpl.half_day_after_minutes,
            full_day_after_minutes=tpl.full_day_after_minutes,
            cutover_hour=tpl.cutover_hour,
            working_days=tuple(tpl.working_days or (0, 1, 2, 3, 4, 5)),
        ),
        tpl.id,
    )


def resolve_employee(
    db: Session, *, employee_code: str | None, device_serial: str | None,
    device_user_id: str | None,
) -> Employee | None:
    if employee_code:
        return db.scalar(select(Employee).where(Employee.emp_code == employee_code))

    if device_serial and device_user_id:
        stmt = (
            select(Employee)
            .join(DeviceEnrollment, DeviceEnrollment.employee_id == Employee.id)
            .join(Device, Device.id == DeviceEnrollment.device_id)
            .where(
                and_(
                    Device.serial_no == device_serial,
                    DeviceEnrollment.device_user_id == device_user_id,
                )
            )
        )
        return db.scalar(stmt)

    return None


def record_punch(
    db: Session,
    *,
    org_id: uuid.UUID,
    employee: Employee | None,
    event_ts: datetime,
    source: PunchSource,
    direction: PunchDirection = PunchDirection.UNKNOWN,
    device_id: uuid.UUID | None = None,
    device_serial: str | None = None,
    device_user_id: str | None = None,
    lat: float | None = None,
    lng: float | None = None,
    photo_key: str | None = None,
    geofence_ok: bool | None = None,
    distance_m: float | None = None,
    face_ok: bool | None = None,
    face_similarity: float | None = None,
    rejection_reason: str | None = None,
    raw: dict | None = None,
) -> tuple[PunchEvent, bool]:
    """Returns (event, created). created=False means we've seen this one before."""
    digest = dedupe_hash(
        device_serial, device_user_id,
        employee.emp_code if employee else None,
        event_ts,
        direction.value if direction else "",
    )

    existing = db.scalar(select(PunchEvent).where(PunchEvent.dedupe_hash == digest))
    if existing is not None:
        return existing, False

    event = PunchEvent(
        id=uuid.uuid4(),
        org_id=org_id,
        employee_id=employee.id if employee else None,
        device_id=device_id,
        source=source,
        direction=direction,
        event_ts_utc=event_ts.astimezone(timezone.utc),
        received_ts_utc=datetime.now(timezone.utc),
        lat=lat,
        lng=lng,
        photo_key=photo_key,
        geofence_ok=geofence_ok,
        distance_m=distance_m,
        face_ok=face_ok,
        face_similarity=face_similarity,
        rejection_reason=rejection_reason,
        raw_payload=raw or {},
        dedupe_hash=digest,
        is_unmatched=employee is None,
    )
    db.add(event)
    db.flush()
    return event, True


def recompute_day(db: Session, employee: Employee, shift_date: date) -> AttendanceDay:
    """Delete nothing, trust nothing, rebuild from the raw punches."""
    policy, template_id = policy_for(db, employee, shift_date)

    # Pull a generous window and let shift_date_for decide what belongs, so an
    # overnight shift picks up the punches that land after midnight.
    window_start = datetime.combine(
        shift_date - timedelta(days=1), time(0, 0), tzinfo=timezone.utc
    )
    window_end = datetime.combine(
        shift_date + timedelta(days=2), time(0, 0), tzinfo=timezone.utc
    )

    rows = db.scalars(
        select(PunchEvent)
        .where(
            and_(
                PunchEvent.employee_id == employee.id,
                PunchEvent.event_ts_utc >= window_start,
                PunchEvent.event_ts_utc < window_end,
                # Rejected punches are kept for the audit trail but must never
                # count towards hours worked.
                PunchEvent.rejection_reason.is_(None),
            )
        )
        .order_by(PunchEvent.event_ts_utc)
    ).all()

    punches = [
        Punch(
            ts_utc=_aware(r.event_ts_utc),
            direction=r.direction.value,
            source=r.source.value,
            kind=(r.raw_payload or {}).get("punch_type") or "",
        )
        for r in rows
        if (
            (r.raw_payload or {}).get("shift_date") == shift_date.isoformat()
            if (r.raw_payload or {}).get("shift_date")
            else shift_date_for(_aware(r.event_ts_utc), policy) == shift_date
        )
    ]

    # The integration this milestone exists for. resolve_day has always
    # accepted these two; until now nothing passed them, so approved leave and
    # public holidays both came out as "absent".
    from app.services.leave import is_holiday, leave_fraction_on
    from app.models.correction import CorrectionRequest
    from app.models.late_request import LateRequest
    from app.models.enums import CorrectionStatus
    from app.models.wfh_request import WFHRequest
    from app.services.attendance_adjust import latest_for, adjustment_remark

    day = db.scalar(
        select(AttendanceDay).where(
            and_(AttendanceDay.employee_id == employee.id, AttendanceDay.shift_date == shift_date)
        )
    )

    is_wfh = employee.is_wfh_enabled
    if not is_wfh:
        wfh_req = db.scalar(
            select(WFHRequest).where(
                and_(
                    WFHRequest.employee_id == employee.id,
                    WFHRequest.shift_date == shift_date,
                    WFHRequest.status == CorrectionStatus.APPROVED,
                )
            )
        )
        if wfh_req:
            is_wfh = True

    late_req = db.scalar(
        select(LateRequest).where(
            and_(
                LateRequest.employee_id == employee.id,
                LateRequest.shift_date == shift_date,
                LateRequest.status == CorrectionStatus.APPROVED,
            )
        )
    )

    corr_req = db.scalar(
        select(CorrectionRequest).where(
            and_(
                CorrectionRequest.employee_id == employee.id,
                CorrectionRequest.shift_date == shift_date,
                CorrectionRequest.status == CorrectionStatus.APPROVED,
            )
        )
    )

    adj = latest_for(db, [employee.id], shift_date, shift_date).get((employee.id, shift_date))

    has_approved_regularization = bool(
        any(p.source == "manual" for p in punches)
        or (late_req is not None)
        or (corr_req is not None)
        or (adj is not None)
        or is_wfh
    )

    is_regularized = has_approved_regularization or bool(day is not None and day.is_regularized)

    resolved = resolve_day(
        punches, policy, shift_date,
        is_holiday=is_holiday(db, employee, shift_date),
        leave_fraction=leave_fraction_on(db, employee, shift_date),
        is_regularized=is_regularized,
        as_of=datetime.now(timezone.utc),
    )

    if day is None:
        day = AttendanceDay(id=uuid.uuid4(), org_id=employee.org_id,
                            employee_id=employee.id, shift_date=shift_date)
        db.add(day)

    day.shift_template_id = template_id
    day.first_in = resolved.first_in
    day.last_out = resolved.last_out
    day.worked_minutes = resolved.worked_minutes
    day.break_minutes = resolved.break_minutes
    day.late_minutes = resolved.late_minutes
    day.early_out_minutes = resolved.early_out_minutes
    day.overtime_minutes = resolved.overtime_minutes

    status_val = AttendanceStatus(resolved.status)
    
    # Check if there is an approved Late arrival request for this day
    if late_req:
        if status_val in (AttendanceStatus.ABSENT, AttendanceStatus.NOT_MARKED):
            status_val = AttendanceStatus.PRESENT
        is_regularized = True
        resolved.has_exception = False
        resolved.exception_note = f"Late arrival approved by admin: {late_req.decided_by_name or 'Admin'}"

    if corr_req:
        if status_val in (AttendanceStatus.ABSENT, AttendanceStatus.NOT_MARKED):
            status_val = AttendanceStatus.PRESENT
        is_regularized = True
        resolved.has_exception = False

    # The stored label stays wfh. "Present" is a count the board adds on top,
    # not a second status. is_wfh here is a standing assignment
    # (employee.is_wfh_enabled, left on until HR turns it off) or one approved
    # request for this date. Either way the day is remote work, not office.
    if is_wfh and (status_val == AttendanceStatus.PRESENT or status_val == AttendanceStatus.ABSENT):
        status_val = AttendanceStatus.WFH
        resolved.has_exception = False
        resolved.exception_note = None

    if adj is not None:
        try:
            status_val = AttendanceStatus(adj.status)
        except ValueError:
            pass
        if adj.first_in is not None:
            resolved.first_in = adj.first_in
            day.first_in = adj.first_in
        if adj.last_out is not None:
            resolved.last_out = adj.last_out
            day.last_out = adj.last_out
        is_regularized = True
        resolved.has_exception = False
        resolved.exception_note = adjustment_remark(adj.previous_status, adj.changed_by_name, adj.reason)

    if status_val in (AttendanceStatus.WEEKLY_OFF, AttendanceStatus.HOLIDAY) and (day.worked_minutes or 0) <= 0:
        is_regularized = False
        day.first_in = None
        day.last_out = None
        resolved.has_exception = False
        resolved.exception_note = None
        day.late_minutes = 0

    day.status = status_val
    day.punch_count = resolved.punch_count
    day.has_exception = resolved.has_exception
    day.exception_note = resolved.exception_note
    day.is_regularized = is_regularized
    day.computed_at = datetime.now(timezone.utc)
    # Not a column. The mail reads it in this same call, before the session
    # expires the row, to list each break instead of only the total.
    day._mail_break_spans = list(resolved.break_spans)

    db.flush()
    return day


def counts_for_board(status: str, *, in_now: bool, is_wfh: bool) -> tuple[bool, bool]:
    """(in the office, present) for one person on the live board.

    In the office means checked in and not working from home. A standing WFH
    flag and a one-day approved request are the same for this: remote until
    that assignment ends. Present includes a wfh day, because that label is
    only written after the day had already qualified as present. Someone who
    has not checked in stays off both counts.
    """
    in_office = in_now and not is_wfh
    present = status == "present" or status == "wfh"
    return in_office, present


def _aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes. Postgres doesn't. Normalise."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def accepted_on_shift(db: Session, employee: Employee, shift_date: date) -> list[PunchEvent]:
    """Accepted punches that belong to this shift-date, in time order.

    The window is wider than the date on purpose. shift_date_for files a
    12:54 AM checkout on the previous day, and drops it from the new day that
    starts at 5:00 AM. Callers that take "the latest punch in a few days"
    instead leave yesterday's check-in showing as Check Out all evening.
    """
    policy, _ = policy_for(db, employee, shift_date)
    window_start = datetime.combine(
        shift_date - timedelta(days=1), time(0, 0), tzinfo=timezone.utc
    )
    window_end = datetime.combine(
        shift_date + timedelta(days=2), time(0, 0), tzinfo=timezone.utc
    )
    rows = db.scalars(
        select(PunchEvent)
        .where(
            and_(
                PunchEvent.employee_id == employee.id,
                PunchEvent.rejection_reason.is_(None),
                PunchEvent.event_ts_utc >= window_start,
                PunchEvent.event_ts_utc < window_end,
            )
        )
        .order_by(PunchEvent.event_ts_utc)
    ).all()
    return [r for r in rows if shift_date_for(_aware(r.event_ts_utc), policy) == shift_date]


def still_in(db: Session, employee: Employee, shift_date: date) -> bool:
    """Checked in for this shift-date, including while they are on a break.

    A break-out is direction OUT, so treating the last direction as "left"
    shows a checkout at the moment the break started.
    """
    today = accepted_on_shift(db, employee, shift_date)
    if not today:
        return False
    kind = (today[-1].raw_payload or {}).get("punch_type") or ""
    if kind in ("check_in", "break_in", "break_end", "break_out", "break_start"):
        return True
    if kind == "check_out":
        return False
    return today[-1].direction == PunchDirection.IN


def next_direction(db: Session, employee: Employee, shift_date: date) -> PunchDirection:
    """In or out? Whatever the last accepted punch on this shift-date wasn't."""
    today = accepted_on_shift(db, employee, shift_date)
    if not today:
        return PunchDirection.IN
    # The docstring's rule, implemented as written. This used to count parity
    # instead, which agrees with the last punch only while the sequence
    # alternates perfectly - one explicit double-IN and the board reported
    # "not in" about someone who had just checked in. The resolver already
    # trusts an explicit direction over alternation; the live flag must too.
    last = today[-1]
    if last.direction == PunchDirection.IN:
        return PunchDirection.OUT
    if last.direction == PunchDirection.OUT:
        return PunchDirection.IN
    # Direction-less gate punches: alternation is all there is.
    return PunchDirection.OUT if len(today) % 2 == 1 else PunchDirection.IN
