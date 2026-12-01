"""reseller_enforcement.py — Platform-wide billing grace period & service freeze engine.

Covers every billable company (resellers under Platform Fleet Rental, direct
monthly/yearly subscriptions, and reseller customer companies with open invoices):

  1. Next payment calculation: recurring companies with no `next_billing_date`
     are bootstrapped to 1 calendar month from now (`add_one_month(now)`).
  2. Due-date + 3-day grace period (`GRACE_DAYS = 3`):
       - Between `due_date` and `due_date + 3 days`: `subscription_status`
         becomes `'past_due'`, warning banners show, and services stay active.
       - After `due_date + 3 days` (or an open `CustomerInvoice` > 3 days past
         `due_date`): `tenant.is_frozen = True`, `frozen_since = now`,
         `subscription_status = 'past_due'`. All users under that company are
         blocked from operational services, WebSockets disconnect, and automated
         rule/geofence alerts pause until payment is completed.
  3. Automatic recovery: settling an invoice or approving payment resets
     `next_billing_date` to 1 month from payment and unfreezes the company
     immediately.
"""

from __future__ import annotations

import calendar
import datetime
import logging
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select

from app.models import CustomerInvoice, ResellerContract, Tenant

GRACE_DAYS = 3
PAID_EPSILON = 0.005
log = logging.getLogger("reseller_enforcement")


def _utc(moment: Optional[datetime.datetime] = None) -> datetime.datetime:
    if moment is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=datetime.timezone.utc)
    return moment.astimezone(datetime.timezone.utc)


def add_one_month(moment: Optional[datetime.datetime] = None) -> datetime.datetime:
    """Return `moment` shifted forward by 1 calendar month (UTC), clamping day to month-end."""
    base = _utc(moment)
    year = base.year + (1 if base.month == 12 else 0)
    month = 1 if base.month == 12 else base.month + 1
    last_day = calendar.monthrange(year, month)[1]
    return base.replace(year=year, month=month, day=min(base.day, last_day))


def is_recurring_tenant(tenant: Optional[Tenant], has_active_contract: bool = False) -> bool:
    """Whether this tenant carries a recurring payment obligation."""
    if not tenant or tenant.id == 1:
        return False
    if has_active_contract:
        return True
    status = (tenant.subscription_status or "active").strip().lower()
    if status in ("cancelled", "canceled"):
        return False
    plan = (tenant.plan or "").strip().lower()
    cycle = (tenant.billing_cycle or "").strip().lower()
    if any(k in plan for k in ("starter", "lifetime", "prepaid", "wallet", "payd")):
        return False
    if any(k in cycle for k in ("once", "prepaid", "wallet")):
        return False
    return True


def grace_info(tenant: Optional[Tenant], now: Optional[datetime.datetime] = None) -> dict:
    """Compute due-date / 3-day grace window details for a tenant."""
    now_utc = _utc(now)
    if not tenant or not tenant.next_billing_date:
        return {
            "due_date": None,
            "grace_expires_at": None,
            "in_grace_period": False,
            "overdue_past_grace": False,
            "grace_days": GRACE_DAYS,
        }
    due = _utc(tenant.next_billing_date)
    grace_expires = due + datetime.timedelta(days=GRACE_DAYS)
    status = (tenant.subscription_status or "").strip().lower()
    if status in ("cancelled", "canceled"):
        return {
            "due_date": due,
            "grace_expires_at": grace_expires,
            "in_grace_period": False,
            "overdue_past_grace": False,
            "grace_days": GRACE_DAYS,
        }
    in_grace = due <= now_utc <= grace_expires
    past_grace = now_utc > grace_expires
    return {
        "due_date": due,
        "grace_expires_at": grace_expires,
        "in_grace_period": in_grace,
        "overdue_past_grace": past_grace,
        "grace_days": GRACE_DAYS,
    }


def unfreeze_tenant_on_payment(
    tenant: Optional[Tenant],
    *,
    days: Optional[int] = None,
    now: Optional[datetime.datetime] = None,
) -> None:
    """Clear freeze flags and schedule the next payment (1 calendar month ahead by default)."""
    if not tenant:
        return
    now_utc = _utc(now)
    tenant.is_frozen = False
    tenant.frozen_since = None
    tenant.subscription_status = "active"
    if days is not None:
        tenant.next_billing_date = (now_utc + datetime.timedelta(days=days)) if days > 0 else None
    elif is_recurring_tenant(tenant):
        tenant.next_billing_date = add_one_month(now_utc)


async def _disconnect_tenant_services(db: AsyncSession, tenant_id: int) -> None:
    """Stop active tracking sessions and kick open live WebSockets when freezing a company."""
    try:
        from app.services import usage_billing as ub
        await ub.stop_tenant_sessions(db, tenant_id, "payment_overdue")
    except Exception:
        pass
    try:
        from app.realtime import manager
        await manager.disconnect_tenant(tenant_id)
    except Exception:
        pass


async def run_billing_enforcement(db: AsyncSession) -> dict:
    """Check all tenants and open customer invoices; bootstrap dates and enforce 3-day grace."""
    now = _utc()
    today = now.date()
    frozen_count = 0
    unfrozen_count = 0
    bootstrapped_count = 0
    grace_count = 0

    tenants = (
        await db.execute(select(Tenant).where(Tenant.id != 1))
    ).scalars().all()

    contract_rows = (
        await db.execute(
            select(ResellerContract.tenant_id).where(ResellerContract.status == "active")
        )
    ).all()
    active_contract_tenants = {row[0] for row in contract_rows}

    open_invoices = (
        await db.execute(
            select(CustomerInvoice).where(
                CustomerInvoice.due_date.is_not(None),
                CustomerInvoice.status.notin_(("paid", "cancelled", "voided", "refunded")),
            )
        )
    ).scalars().all()

    overdue_invoice_tenants: set[int] = set()
    in_grace_invoice_tenants: set[int] = set()
    for inv in open_invoices:
        outstanding = float(inv.total_usd or 0) - float(inv.amount_paid_usd or 0)
        if outstanding <= PAID_EPSILON:
            continue
        grace_deadline = inv.due_date + datetime.timedelta(days=GRACE_DAYS)
        if today > grace_deadline:
            overdue_invoice_tenants.add(inv.tenant_id)
        elif today >= inv.due_date:
            in_grace_invoice_tenants.add(inv.tenant_id)

    newly_frozen_tenants: list[int] = []

    for tenant in tenants:
        has_contract = tenant.id in active_contract_tenants
        recurring = is_recurring_tenant(tenant, has_active_contract=has_contract)

        # Bootstrap next_billing_date = 1 month from now for active recurring companies
        if recurring and tenant.next_billing_date is None:
            tenant.next_billing_date = add_one_month(now)
            if not tenant.subscription_status:
                tenant.subscription_status = "active"
            bootstrapped_count += 1
            log.info(
                "[Enforcement] Scheduled next_billing_date for tenant %s (%s): %s",
                tenant.id, tenant.name, tenant.next_billing_date.date(),
            )

        info = grace_info(tenant, now) if (recurring or tenant.next_billing_date) else {
            "in_grace_period": False,
            "overdue_past_grace": False,
        }
        is_overdue_past_grace = (
            (recurring and info["overdue_past_grace"])
            or (tenant.id in overdue_invoice_tenants)
        )
        in_grace = (
            (recurring and info["in_grace_period"])
            or (tenant.id in in_grace_invoice_tenants)
        )

        if is_overdue_past_grace:
            if not tenant.is_frozen:
                tenant.is_frozen = True
                tenant.frozen_since = now
                frozen_count += 1
                newly_frozen_tenants.append(tenant.id)
                log.warning(
                    "[Enforcement] FREEZING tenant %s (%s) — payment overdue past 3-day grace",
                    tenant.id, tenant.name,
                )
            tenant.subscription_status = "past_due"
        elif in_grace:
            if not tenant.is_frozen and (tenant.subscription_status or "").lower() != "past_due":
                tenant.subscription_status = "past_due"
                grace_count += 1
        elif tenant.is_frozen:
            tenant.is_frozen = False
            tenant.frozen_since = None
            if (tenant.subscription_status or "").lower() == "past_due":
                tenant.subscription_status = "active"
            unfrozen_count += 1
            log.info(
                "[Enforcement] UNFREEZING tenant %s (%s) — account current",
                tenant.id, tenant.name,
            )

    for tid in newly_frozen_tenants:
        await _disconnect_tenant_services(db, tid)

    await db.commit()

    return {
        "frozen": frozen_count,
        "unfrozen": unfrozen_count,
        "in_grace": grace_count,
        "bootstrapped": bootstrapped_count,
        "checked": len(tenants),
        "run_at": now.isoformat(),
    }
