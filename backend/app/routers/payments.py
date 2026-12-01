from fastapi import APIRouter, Request, Depends, HTTPException, UploadFile, File, BackgroundTasks
from fastapi.responses import RedirectResponse
from typing import Optional
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func, or_, update
from app.db import get_db
from app.models import Device, Tenant, Transaction, User
from app.auth_middleware import get_current_user, scope_devices, is_platform_admin
from paynow import Paynow
import os
import uuid
import time
import datetime
import asyncio

router = APIRouter(prefix="/payments", tags=["payments"])

# Paynow credentials come from the environment only — never a code default.
# (The integration key previously committed here must be considered leaked:
# rotate it in the Paynow merchant portal.)
# Accept both naming conventions used across docs and deployments.
PAYNOW_ID = os.getenv("PAYNOW_ID", "") or os.getenv("PAYNOW_INTEGRATION_ID", "")
PAYNOW_KEY = os.getenv("PAYNOW_KEY", "") or os.getenv("PAYNOW_INTEGRATION_KEY", "")
PAYNOW_RESULT_URL = os.getenv(
    "PAYNOW_RESULT_URL",
    "https://inferth-mapping.up.railway.app/payments/paynow/webhook",
)
# Where Paynow sends the customer's browser after checkout. It must be the
# app's own page (not the webhook), so the customer lands on Billing and sees
# whether their payment succeeded.
PAYNOW_RETURN_URL = os.getenv(
    "PAYNOW_RETURN_URL",
    "https://www.inferthmapping.co.zw/static/index.html?payment=return",
)

paynow = Paynow(
    PAYNOW_ID,
    PAYNOW_KEY,
    PAYNOW_RESULT_URL,
    PAYNOW_RETURN_URL,
)


async def get_paynow_for_tenant(db: AsyncSession, tenant_id: int) -> Paynow:
    """Return the Paynow client for the tenant: their own merchant gateway if configured,
    or the default Inferth platform gateway."""
    try:
        from app.models import TenantGateway
        from app.services.gateway_crypto import decrypt_credential

        gw_res = await db.execute(
            select(TenantGateway).where(
                TenantGateway.tenant_id == tenant_id,
                TenantGateway.is_active.is_(True),
            )
        )
        gw = gw_res.scalar_one_or_none()
        if gw and gw.merchant_id_enc and gw.merchant_key_enc:
            m_id = decrypt_credential(gw.merchant_id_enc)
            m_key = decrypt_credential(gw.merchant_key_enc)
            if m_id and m_key:
                res_url = gw.webhook_url or PAYNOW_RESULT_URL
                return Paynow(m_id, m_key, res_url, PAYNOW_RETURN_URL)
    except Exception as exc:
        print(f"[get_paynow_for_tenant] fallback to default: {exc}")
    return paynow


async def _record_reseller_commission_if_applicable(db: AsyncSession, txn: Transaction) -> None:
    """Under Model B, record Inferth's revenue share into the commission audit ledger."""
    try:
        from app.models import ResellerContract, ResellerCommissionLedger

        contract_res = await db.execute(
            select(ResellerContract).where(
                ResellerContract.tenant_id == txn.tenant_id,
                ResellerContract.status == "active",
                ResellerContract.model == "MODEL_B",
            )
        )
        contract = contract_res.scalar_one_or_none()
        if not contract:
            return

        # Prevent duplicate entries for the same transaction
        existing = await db.execute(
            select(ResellerCommissionLedger).where(
                ResellerCommissionLedger.transaction_id == txn.id
            )
        )
        if existing.scalar_one_or_none():
            return

        amt = float(txn.amount_usd or 0.0)
        comm_pct = float(contract.commission_pct or 20.0)
        inferth_cut = round(amt * (comm_pct / 100.0), 2)

        plan_low = (txn.plan_name or "").lower()
        if any(tag in plan_low for tag in ("lifetime", "starter", "onceoff", "once-off")):
            pkg_type = "onceoff_lifetime"
        elif plan_low == TOPUP_PLAN.lower() or "payd" in plan_low or "wallet" in plan_low:
            pkg_type = "payd"
        else:
            pkg_type = "monthly"

        ledger = ResellerCommissionLedger(
            tenant_id=txn.tenant_id,
            transaction_id=txn.id,
            retail_amount_usd=amt,
            commission_pct=comm_pct,
            inferth_commission_usd=inferth_cut,
            package_type=pkg_type,
            status="calculated",
        )
        db.add(ledger)
        await db.commit()
    except Exception as exc:
        print(f"[ResellerCommission] Ledger record failed: {exc}")

# Product identifiers shared by checkout and the payment handlers. These must be
# module-level: `_is_subscription_txn` decides whether a paid transaction is a
# plan purchase, and it is called from the webhook, the status poll and the
# wallet endpoint. Defined locally inside `initiate_paynow` only, they raised
# NameError on every /payments/wallet call and took the Billing tab down.
TOPUP_PLAN = "Prepaid_Wallet_Topup"
TOPUP_AMOUNTS = {12.0, 24.0, 40.0, 100.0}

# Console rental is priced on the renter's own fleet: the $15 console fee covers
# the first five client vehicles, then progressive per-vehicle bands. The price
# is always derived from the devices the tenant actually has, never from a tier
# the browser picked.
CONSOLE_BASE_FEE = 15.0
CONSOLE_BASE_VEHICLES = 5
CONSOLE_BANDS = ((25, 1.70), (75, 1.00), (200, 0.80))


def _console_rental_price(fleet_size: int) -> Optional[float]:
    """Monthly console rental for `fleet_size` vehicles (None above 200)."""
    n = max(1, int(fleet_size or 1))
    if n <= CONSOLE_BASE_VEHICLES:
        return CONSOLE_BASE_FEE
    if n > CONSOLE_BANDS[-1][0]:
        return None
    total = CONSOLE_BASE_FEE
    covered = CONSOLE_BASE_VEHICLES
    for cap, rate in CONSOLE_BANDS:
        if n <= covered:
            break
        total += (min(n, cap) - covered) * rate
        covered = cap
    return round(total, 2)

# Sales line for Enterprise quotation requests (digits only, international).
SALES_WHATSAPP = os.getenv("SALES_WHATSAPP", "263783009275")

ALLOWED_UPLOAD_TYPES = {
    b"\x89PNG": ".png",
    b"\xff\xd8\xff": ".jpg",
    b"%PDF": ".pdf",
}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

def _upload_extension(data: bytes):
    for magic, ext in ALLOWED_UPLOAD_TYPES.items():
        if data.startswith(magic):
            return ext
    return None

@router.post("/paynow/initiate")
async def initiate_paynow(
    plan_name: str, 
    amount: float = None,
    period: str = "monthly",
    db: AsyncSession = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    """
    Initiates standard Paynow Web Checkout using the official Paynow Python SDK.
    Supports Visa, Mastercard, Zimswitch, EcoCash, and OneMoney via redirect.

    Basic/Premium are billed per vehicle: the price is derived from the tenant's own
    fleet size and the billing period, so the browser cannot choose a cheaper band.
    """
    active_paynow = await get_paynow_for_tenant(db, current_user.tenant_id)
    if not active_paynow.integration_id or not active_paynow.integration_key:
        raise HTTPException(status_code=503, detail="Online payments are not configured")
    
    # Server-side prices. The browser may pass an amount, but it is only accepted
    # when it matches what the product costs — a dropped query parameter can no
    # longer silently charge a different price.
    price_map = {
        "Basic": 15.0,
        "Premium": 25.0,
        "Professional": 25.0,
        "Enterprise": 100.0,
        "Fleet": 25.0,
        "Fleet_Starter": 12.0,
        "Console_Rental": 15.0,
        "Console_Base_5": 15.0,
        "Console_Growth_25": 49.0,
        "Console_Scale_100": 119.0,
    }
    # Progressive fleet bands: per-vehicle monthly rate, 10 months charged yearly
    # (2 months free). Above 50 vehicles the plan is sold on an Enterprise quote.
    FLEET_BANDS = {
        "Basic": ((5, 15.0), (20, 12.0), (50, 10.0)),
        "Premium": ((5, 25.0), (20, 22.0), (50, 18.0)),
        "Professional": ((5, 25.0), (20, 22.0), (50, 18.0)),
    }
    YEARLY_MONTHS = 10

    is_topup = plan_name == TOPUP_PLAN
    is_console = plan_name.strip().lower().startswith("console")
    fleet_bands = FLEET_BANDS.get(plan_name)
    banded_price: Optional[float] = None
    fleet_size = 0
    if (fleet_bands or is_console) and not is_topup:
        # Count exactly the devices the Billing page lists for this user (the
        # platform admin sees every tracker, a company sees its own). Using the
        # same visibility rule keeps the button price and this price identical.
        fleet_size = (
            await db.execute(
                await scope_devices(db, current_user, select(func.count(Device.id)))
            )
        ).scalar() or 0
        fleet_size = max(1, int(fleet_size))
        if is_console:
            console_price = _console_rental_price(fleet_size)
            if console_price is None:
                raise HTTPException(
                    status_code=400,
                    detail="Consoles above 200 vehicles are priced on an Enterprise quotation — request one from the Billing page.",
                )
            plan_name = "Console_Rental"
            months = YEARLY_MONTHS if _is_yearly(period) else 1
            banded_price = round(console_price * months, 2)
        else:
            band_rate = next((rate for cap, rate in fleet_bands if fleet_size <= cap), None)
            if band_rate is None:
                raise HTTPException(
                    status_code=400,
                    detail="Fleets above 50 vehicles are priced on an Enterprise quotation — request one from the Billing page.",
                )
            months = YEARLY_MONTHS if _is_yearly(period) else 1
            banded_price = round(band_rate * fleet_size * months, 2)

    if is_topup:
        if amount is None or round(float(amount), 2) not in TOPUP_AMOUNTS:
            raise HTTPException(
                status_code=400,
                detail="Choose a valid wallet top-up amount (12, 24, 40 or 100 USD)",
            )
        charge_amount = round(float(amount), 2)
    elif banded_price is not None:
        charge_amount = banded_price
        if amount is not None and float(amount) > 0 and abs(round(float(amount), 2) - banded_price) > 0.011:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{plan_name} for {fleet_size} vehicles is ${banded_price:.2f} "
                    f"(${amount:.2f} was sent). Refresh the Billing page and try again."
                ),
            )
    elif amount is not None and float(amount) > 0:
        charge_amount = round(float(amount), 2)
        expected = price_map.get(plan_name)
        if expected is not None and abs(charge_amount - expected) > 0.001:
            raise HTTPException(
                status_code=400,
                detail=f"Amount ${charge_amount:.2f} does not match the price of {plan_name} (${expected:.2f})",
            )
    else:
        charge_amount = price_map.get(plan_name, 12.0)

    # Create Local Transaction record
    txn = Transaction(
        tenant_id=current_user.tenant_id,
        amount_usd=charge_amount,
        plan_name=plan_name,
        billing_period="yearly" if _is_yearly(period) else "monthly",
        payment_method="paynow",
        status="pending",
    )
    db.add(txn)
    await db.commit()
    await db.refresh(txn)

    # Initiate Paynow via official SDK
    item_label = (
        f"Inferth Prepaid Wallet Top-up ${charge_amount:.2f}"
        if is_topup
        else (
            f"Inferth {plan_name} Subscription — {fleet_size} vehicle(s), {(period or 'monthly').lower()}"
            if banded_price is not None
            else f"Inferth {plan_name} Subscription"
        )
    )
    payment = active_paynow.create_payment(f"INV-{txn.id}", current_user.email or "billing@inferthmapping.co.zw")
    payment.add(item_label, charge_amount)
    
    response = active_paynow.send(payment)
    
    if response.success:
        txn.paynow_reference = response.poll_url
        await db.commit()
        return {
            "redirect_url": response.redirect_url, 
            "poll_url": response.poll_url,
            "txn_id": txn.id,
            "amount": charge_amount
        }
    else:
        txn.status = "failed"
        await db.commit()
        raise HTTPException(status_code=500, detail="Failed to initiate Paynow payment session")


@router.post("/paynow/mobile")
async def initiate_paynow_mobile(
    plan_name: str,
    phone: str,
    method: str = "ecocash",
    amount: float = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Initiates express mobile checkout via EcoCash or OneMoney USSD push
    using Paynow Python SDK's send_mobile() method.
    """
    active_paynow = await get_paynow_for_tenant(db, current_user.tenant_id)
    if not active_paynow.integration_id or not active_paynow.integration_key:
        raise HTTPException(status_code=503, detail="Online payments are not configured")
    
    method_clean = method.lower().strip()
    if method_clean not in ["ecocash", "onemoney"]:
        raise HTTPException(status_code=400, detail="Supported mobile money methods: 'ecocash' or 'onemoney'")
    
    clean_phone = phone.strip().replace(" ", "").replace("-", "")
    if clean_phone.startswith("+263"):
        clean_phone = "0" + clean_phone[4:]
    elif clean_phone.startswith("263"):
        clean_phone = "0" + clean_phone[3:]
    
    price_map = {"Basic": 15.0, "Premium": 25.0, "Professional": 25.0, "Enterprise": 100.0, "Fleet": 25.0, "Console_Rental": 15.0}
    if amount is not None and float(amount) > 0:
        charge_amount = round(float(amount), 2)
    else:
        charge_amount = price_map.get(plan_name, 12.0)
    
    txn = Transaction(
        tenant_id=current_user.tenant_id,
        amount_usd=charge_amount,
        plan_name=plan_name,
        payment_method=method_clean,
        status="pending"
    )
    db.add(txn)
    await db.commit()
    await db.refresh(txn)

    payment = active_paynow.create_payment(f"INV-{txn.id}", current_user.email or f"{clean_phone}@inferthmapping.co.zw")
    payment.add(f"Inferth {plan_name}", charge_amount)
    
    response = active_paynow.send_mobile(payment, clean_phone, method_clean)
    
    if response.success:
        txn.paynow_reference = response.poll_url
        await db.commit()
        return {
            "success": True,
            "instructions": getattr(response, 'instructions', f"Please check your {method_clean.title()} phone prompt to enter PIN and authorize ${charge_amount} USD."),
            "poll_url": response.poll_url,
            "txn_id": txn.id
        }
    else:
        txn.status = "failed"
        await db.commit()
        error_msg = getattr(response, 'error', "Failed to initiate mobile money payment")
        raise HTTPException(status_code=400, detail=str(error_msg))


@router.get("/paynow/webhook")
async def paynow_webhook_browser():
    """Paynow only POSTs to the webhook; a browser that lands here (because the
    integration's return URL points at it) is sent back to the app instead of a
    bare 405."""
    return RedirectResponse(PAYNOW_RETURN_URL, status_code=303)


def _paynow_failure_reason(txn: Transaction) -> Optional[str]:
    """Customer-facing explanation for a payment that did not succeed."""
    raw = (txn.paynow_status or "").strip()
    low = raw.lower()
    if "cancel" in low:
        return "The payment was cancelled on Paynow. No money was taken and no subscription was activated."
    if "insufficient" in low:
        return "Paynow declined the payment because there were insufficient funds. Top up and try again."
    if any(key in low for key in ("fail", "declin", "error", "disallow", "invalid")):
        label = raw or "failed"
        return f"Paynow reported this payment as {label}. No subscription was activated."
    if txn.status in ("failed", "cancelled", "rejected"):
        return "Paynow could not complete the payment. Try another method (EcoCash, OneMoney or card) or contact support with your invoice reference."
    return None


SUBSCRIPTION_PLAN_LABELS = {"Professional": "Premium", "Pro": "Premium", "Fleet": "Premium"}


def _is_yearly(period: Optional[str]) -> bool:
    return (period or "").strip().lower() == "yearly"


def _subscription_state(plan_name: Optional[str], period: Optional[str]):
    """(tenants.plan, tenants.billing_cycle, days until the next payment)."""
    key = (plan_name or "Basic").strip()
    low = key.lower()
    if low.startswith("console") or "rental" in low:
        return key, "Rental", 30
    if any(tag in low for tag in ("starter", "once-off", "onceoff", "once off", "lifetime")):
        return "Starter Pass", "Once-off", None
    label = SUBSCRIPTION_PLAN_LABELS.get(key, key if low in ("basic", "premium", "enterprise") else "Basic")
    if _is_yearly(period):
        return label, "Yearly", 365
    return label, "Monthly", 30


def _is_subscription_txn(txn: Transaction) -> bool:
    plan = (txn.plan_name or "").strip()
    return bool(plan) and plan != TOPUP_PLAN and not plan.startswith("Feature_")


async def _apply_paid_subscription(db: AsyncSession, txn: Transaction, tenant: Tenant) -> bool:
    """Make a paid subscription the tenant's active plan, exactly once.

    Without this the account kept whatever plan it had before, so paying for
    Basic while on the Prepaid Wallet still showed "Prepaid Fleet Wallet" as
    the active plan even though the payment had succeeded.
    """
    if not _is_subscription_txn(txn):
        return False
    # Same once-only latch the wallet credit and feature purchases use.
    claim = await db.execute(
        update(Transaction)
        .where(
            Transaction.id == txn.id,
            or_(
                Transaction.wallet_credited.is_(None),
                Transaction.wallet_credited.is_(False),
            ),
        )
        .values(wallet_credited=True)
    )
    if not claim.rowcount:
        return False

    from app.services.reseller_enforcement import unfreeze_tenant_on_payment

    label, cycle, days = _subscription_state(txn.plan_name, txn.billing_period)
    tenant.plan = label
    tenant.billing_cycle = cycle
    unfreeze_tenant_on_payment(
        tenant,
        days=(None if days == 30 else (days or 0)),
    )
    return True


async def _heal_paid_subscription(db: AsyncSession, tenant: Optional[Tenant]) -> bool:
    """Activate a subscription that was paid for but never applied to the tenant."""
    if not tenant:
        return False
    # A cancelled subscription stays cancelled: healing must never resurrect it.
    if (tenant.subscription_status or "").lower() in ("cancelled", "canceled"):
        return False
    txn = (
        await db.execute(
            select(Transaction)
            .where(
                Transaction.tenant_id == tenant.id,
                Transaction.status == "paid",
                or_(
                    Transaction.wallet_credited.is_(None),
                    Transaction.wallet_credited.is_(False),
                ),
            )
            .order_by(Transaction.id.desc())
            .limit(1)
        )
    ).scalars().first()
    return await _apply_paid_subscription(db, txn, tenant) if txn else False


async def _send_whatsapp_safe(msisdn: Optional[str], text: str) -> bool:
    """Send one WhatsApp message; never raises and never blocks the request."""
    if not msisdn:
        return False
    try:
        from app.services.whatsapp import normalize_msisdn, send_whatsapp

        number = normalize_msisdn(msisdn)
        if not number:
            return False
        return bool(await send_whatsapp(number, text))
    except Exception:
        return False


def _payment_receipt_text(txn: Transaction) -> str:
    product = (
        "Prepaid Wallet top-up"
        if txn.plan_name == TOPUP_PLAN
        else (txn.plan_name or "Subscription")
    )
    return (
        "Payment received \u2014 Inferth Mapping\n"
        f"Receipt: INV-{txn.id}\n"
        f"Item: {product}\n"
        f"Amount: ${float(txn.amount_usd or 0):.2f} USD\n"
        "Status: Paid\n\n"
        "Your plan is active. The same receipt is kept under Billing on your account."
    )


async def _send_payment_receipt(db: AsyncSession, txn: Transaction) -> None:
    """WhatsApp receipt to the account owner, once per paid transaction."""
    try:
        owner = (
            await db.execute(
                select(User)
                .where(User.tenant_id == txn.tenant_id)
                .order_by(User.id.asc())
                .limit(1)
            )
        ).scalars().first()
        if owner and owner.phone:
            asyncio.create_task(_send_whatsapp_safe(owner.phone, _payment_receipt_text(txn)))
    except Exception as exc:
        print(f"Payment receipt note: {exc}")


async def _refresh_paynow_status(db: AsyncSession, txn: Optional[Transaction]) -> Optional[Transaction]:
    """Ask Paynow for the current status and persist it. Safe to call repeatedly."""
    if not txn or not txn.paynow_reference:
        return txn
    # A customer invoice is paid into the reseller's merchant account, so the
    # status check must use that reseller's credentials, not the customer's.
    gateway_tenant_id = txn.tenant_id
    if getattr(txn, "invoice_id", None):
        from app.models import CustomerInvoice

        invoice = (
            await db.execute(
                select(CustomerInvoice).where(CustomerInvoice.id == txn.invoice_id)
            )
        ).scalars().first()
        if invoice:
            gateway_tenant_id = invoice.reseller_tenant_id
    try:
        active_paynow = await get_paynow_for_tenant(db, gateway_tenant_id)
        status = active_paynow.check_transaction_status(txn.paynow_reference)
    except Exception:
        return txn

    raw = str(getattr(status, "status", "") or "")
    if raw:
        txn.paynow_status = raw

    applied = False
    if bool(getattr(status, "paid", False)):
        txn.status = "paid"
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == txn.tenant_id))
        ).scalars().first()
        if tenant:
            plan = txn.plan_name or ""
            if getattr(txn, "invoice_id", None):
                # A reseller customer paying an invoice: settle that invoice
                # (never switch the customer's package from the invoice label).
                from app.services import customer_billing as customer_billing_service

                applied = await customer_billing_service.settle_invoice_transaction(db, txn)
            elif plan == "Prepaid_Wallet_Topup":
                # Credit the wallet exactly once, even if the webhook and the
                # browser's status poll race each other.
                from app.models import WalletLedger

                claim = await db.execute(
                    update(Transaction)
                    .where(
                        Transaction.id == txn.id,
                        or_(
                            Transaction.wallet_credited.is_(None),
                            Transaction.wallet_credited.is_(False),
                        ),
                    )
                    .values(wallet_credited=True)
                )
                if claim.rowcount:
                    applied = True
                    tenant.wallet_balance_usd = round(
                        float(tenant.wallet_balance_usd or 0) + float(txn.amount_usd or 0), 6
                    )
                    db.add(WalletLedger(
                        tenant_id=tenant.id,
                        device_id=None,
                        kind="topup",
                        amount_usd=round(float(txn.amount_usd or 0), 6),
                        balance_after=float(tenant.wallet_balance_usd or 0),
                        reference=f"INV-{txn.id}",
                    ))
                    # A wallet top-up is a purchase of the Prepaid plan: make it the
                    # active plan so the account is not left on Monthly while topped up.
                    tenant.plan = "Prepaid Wallet"
                    tenant.billing_cycle = "Prepaid"
                    tenant.subscription_status = "active"
                    tenant.next_billing_date = None
                    tenant.is_frozen = False
                    tenant.frozen_since = None
            elif plan.startswith("Feature_"):
                # A feature bought separately: record the entitlement once.
                from app.services import usage_billing as ub

                try:
                    key, device_part = plan[len("Feature_"):].rsplit("_DEV_", 1)
                    claimed = await db.execute(
                        update(Transaction)
                        .where(
                            Transaction.id == txn.id,
                            or_(
                                Transaction.wallet_credited.is_(None),
                                Transaction.wallet_credited.is_(False),
                            ),
                        )
                        .values(wallet_credited=True)
                    )
                    if claimed.rowcount:
                        applied = True
                        await ub.activate_feature_from_payment(
                            db, tenant.id, int(device_part), key, txn.id
                        )
                except Exception:
                    pass
            else:
                applied = await _apply_paid_subscription(db, txn, tenant)
                tenant.subscription_status = "active"
    else:
        low = raw.lower()
        if "cancel" in low:
            txn.status = "cancelled"
        elif any(key in low for key in ("fail", "declin", "insufficient", "error", "invalid")):
            txn.status = "failed"

    try:
        await db.commit()
    except Exception:
        await db.rollback()
    if applied:
        # The Billing copy promises a WhatsApp confirmation and receipt; this is
        # that message, sent once per transaction (the same latch that applies
        # the plan guarantees it cannot fire twice).
        await _send_payment_receipt(db, txn)
        await _record_reseller_commission_if_applicable(db, txn)
    return txn


def _payment_payload(txn: Transaction) -> dict:
    return {
        "found": True,
        "transaction_id": txn.id,
        "status": txn.status or "pending",
        "paynow_status": txn.paynow_status,
        "amount": txn.amount_usd,
        "reference": f"INV-{txn.id}",
        "product": (
            "Prepaid Wallet top-up" if txn.plan_name == "Prepaid_Wallet_Topup" else (txn.plan_name or "Subscription")
        ),
        "reason": None if txn.status == "paid" else _paynow_failure_reason(txn),
        "created_at": txn.created_at.isoformat() if txn.created_at else None,
    }


@router.get("/paynow/latest")
async def latest_paynow_payment(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The customer's most recent Paynow attempt, used by the return-to-billing banner."""
    txn = (
        await db.execute(
            select(Transaction)
            .where(Transaction.tenant_id == current_user.tenant_id)
            .where(Transaction.payment_method == "paynow")
            .order_by(Transaction.id.desc())
            .limit(1)
        )
    ).scalars().first()
    if not txn:
        return {"found": False}
    if txn.status == "pending":
        txn = await _refresh_paynow_status(db, txn)
    # A settled attempt is only news for the return trip. Keeping it on screen
    # forever meant the old "$60 Starter Pass" result stayed on Billing after the
    # account had moved to another plan.
    if txn.status != "pending" and txn.created_at is not None:
        created = txn.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=datetime.timezone.utc)
        age_sec = (datetime.datetime.now(datetime.timezone.utc) - created).total_seconds()
        if age_sec > 3600:
            return {"found": False}
    return _payment_payload(txn)


class EnterpriseQuoteRequest(BaseModel):
    vehicles: int = 1
    notes: Optional[str] = None
    phone: Optional[str] = None


@router.post("/enterprise/quotation")
async def request_enterprise_quotation(
    payload: EnterpriseQuoteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Record an Enterprise quotation request and notify sales and the customer.

    Enterprise is negotiated, not self-serve, so this deliberately leaves the
    tenant's plan alone: it opens a tracked request (QTE-<id>) that sales quotes
    and then activates. Without it the "Request Enterprise Quotation" button
    only opened WhatsApp on devices that had WhatsApp signed in and left no
    record on the account.
    """
    vehicles = int(payload.vehicles or 0)
    if vehicles < 1 or vehicles > 100000:
        raise HTTPException(status_code=400, detail="Enter how many vehicles you need quoted.")
    notes = (payload.notes or "").strip()[:500]
    customer_phone = payload.phone or current_user.phone

    txn = Transaction(
        tenant_id=current_user.tenant_id,
        amount_usd=0.0,
        plan_name="Enterprise_Quotation",
        payment_method="quotation",
        status="quote_requested",
        quote_vehicles=vehicles,
        quote_notes=notes or None,
        quote_contact=customer_phone,
    )
    db.add(txn)
    await db.commit()
    await db.refresh(txn)
    reference = f"QTE-{txn.id}"

    customer_text = (
        f"Inferth Mapping \u2014 Enterprise quotation request {reference}\n"
        f"Vehicles: {vehicles}\n"
        + (f"Details: {notes}\n" if notes else "")
        + "Our team will send the tailored quotation to this number. "
          "The plan is activated once you accept it."
    )
    sales_text = (
        f"New Enterprise quotation request {reference}\n"
        f"Account: {current_user.email}\n"
        f"Vehicles: {vehicles}\n"
        f"Contact: {customer_phone or 'no phone on file'}\n"
        f"Details: {notes or '-'}"
    )
    asyncio.create_task(_send_whatsapp_safe(customer_phone, customer_text))
    asyncio.create_task(_send_whatsapp_safe(SALES_WHATSAPP, sales_text))

    return {
        "reference": reference,
        "status": "received",
        "vehicles": vehicles,
        "whatsapp_requested": bool(customer_phone),
    }


@router.post("/subscription/cancel")
async def cancel_subscription(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Cancel the tenant's subscription so a different plan can be chosen."""
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    ).scalars().first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    if getattr(tenant, "is_frozen", False):
        raise HTTPException(
            status_code=402,
            detail="Your account is suspended due to an overdue balance. Settle your overdue payment before cancelling.",
        )

    tenant.subscription_status = "cancelled"
    tenant.next_billing_date = None
    await db.commit()
    # Cancelling must stop the meter and the paid add-ons it funded.
    from app.services import usage_billing as ub

    await ub.stop_tenant_sessions(db, tenant.id, "subscription_cancelled")

    return {
        "status": "cancelled",
        "plan": tenant.plan,
        "cycle": tenant.billing_cycle,
        "next_billing": None,
        "wallet_balance_usd": round(float(tenant.wallet_balance_usd or 0), 2),
    }


@router.post("/subscription/activate-prepaid")
async def activate_prepaid_plan(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Switch an already-funded wallet to the Prepaid plan without a new payment.

    Covers accounts that topped up before top-ups auto-activated Prepaid.
    """
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    ).scalars().first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")
    if getattr(tenant, "is_frozen", False):
        raise HTTPException(
            status_code=402,
            detail="Your account is suspended due to an overdue balance. Settle your overdue payment before switching plans.",
        )
    if float(tenant.wallet_balance_usd or 0) <= 0:
        raise HTTPException(status_code=400, detail="Top up the wallet before activating Prepaid.")

    tenant.plan = "Prepaid Wallet"
    tenant.billing_cycle = "Prepaid"
    tenant.subscription_status = "active"
    tenant.next_billing_date = None
    await db.commit()

    return {
        "status": "active",
        "plan": tenant.plan,
        "cycle": tenant.billing_cycle,
        "wallet_balance_usd": round(float(tenant.wallet_balance_usd or 0), 2),
    }


@router.get("/wallet")
async def prepaid_wallet(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Prepaid Fleet Wallet balance, billed at up to $0.48 per active vehicle per day ($0.02/hour)."""
    tenant = (
        await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
    ).scalars().first()
    if not tenant:
        raise HTTPException(status_code=404, detail="Tenant not found")

    vehicles = (
        await db.execute(
            select(func.count(Device.id)).where(Device.tenant_id == current_user.tenant_id)
        )
    ).scalar() or 0
    try:
        if await _heal_paid_subscription(db, tenant):
            await db.commit()
    except Exception as heal_err:
        # Healing is a repair, never a prerequisite: a failure here must not
        # take down the endpoint that paints the active-plan card and balance.
        print(f"Wallet heal note: {heal_err}")
        await db.rollback()
        tenant = (
            await db.execute(select(Tenant).where(Tenant.id == current_user.tenant_id))
        ).scalars().first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found")

    from app.services.usage_billing import is_prepaid as _is_prepaid, DAILY_CAP_USD as _DAILY_CAP

    prepaid = _is_prepaid(tenant)
    balance = round(float(tenant.wallet_balance_usd or 0), 2)
    daily_rate = _DAILY_CAP
    per_day = round(daily_rate * max(int(vehicles), 1), 2)
    return {
        "is_prepaid": prepaid,
        "available_usd": balance if prepaid else 0.0,
        "held_usd": 0.0 if prepaid else balance,
        "subscription": {
            "plan": tenant.plan,
            "cycle": tenant.billing_cycle,
            "status": tenant.subscription_status,
            "next_billing": tenant.next_billing_date.isoformat() if tenant.next_billing_date else None,
        },
        "balance_usd": balance,
        "daily_rate_per_vehicle": daily_rate,
        "tracked_vehicles": int(vehicles),
        "estimated_days": int(balance // per_day) if balance > 0 else 0,
        "daily_burn_usd": per_day,
    }


@router.get("/paynow/status/{txn_id}")
async def paynow_transaction_status(
    txn_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Re-check one transaction (used to poll while Paynow confirms)."""
    txn = (
        await db.execute(select(Transaction).where(Transaction.id == txn_id))
    ).scalars().first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if not is_platform_admin(current_user) and txn.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if txn.status == "pending":
        txn = await _refresh_paynow_status(db, txn)
    return _payment_payload(txn)


@router.post("/paynow/webhook")
async def paynow_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """
    Paynow IPN (Instant Payment Notification) Webhook.
    Called automatically by Paynow when transaction status changes.
    """
    form_data = await request.form()
    poll_url = form_data.get("pollurl")
    reference = form_data.get("reference")

    if not poll_url and not reference:
        return {"status": "ignored"}

    # Query Transaction by reference or poll_url
    txn = None
    if poll_url:
        result = await db.execute(select(Transaction).where(Transaction.paynow_reference == str(poll_url)))
        txn = result.scalars().first()

    if not txn and reference and reference.startswith("INV-"):
        try:
            t_id = int(reference.replace("INV-", ""))
            result = await db.execute(select(Transaction).where(Transaction.id == t_id))
            txn = result.scalars().first()
        except Exception:
            pass

    await _refresh_paynow_status(db, txn)
    return {"status": "ok"}

@router.post("/manual/upload-pop")
async def upload_pop(
    file: UploadFile = File(...), 
    txn_id: int = None,
    db: AsyncSession = Depends(get_db), 
    current_user: User = Depends(get_current_user)
):
    # 1. Identify or Create Transaction
    if not txn_id:
        txn = Transaction(
            tenant_id=current_user.tenant_id,
            amount_usd=-1.0, 
            payment_method="bank_transfer",
            status="approval_pending"
        )
        db.add(txn)
    else:
        result = await db.execute(select(Transaction).where(Transaction.id == txn_id))
        txn = result.scalars().first()
        if not txn or txn.tenant_id != current_user.tenant_id:
            raise HTTPException(status_code=404, detail="Transaction not found")
        txn.status = "approval_pending"
        txn.payment_method = "bank_transfer"

    # 2. Validate the upload: size cap, extension/MIME from the actual bytes
    # (filename is attacker-controlled and ignored for the stored type).
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 5 MB)")
    ext = _upload_extension(data)
    if ext is None:
        raise HTTPException(status_code=400, detail="Only PNG, JPEG or PDF proofs are accepted")

    # 3. Determine Upload Dir dynamically
    # backend/app/routers/payments.py -> app/routers -> app -> backend -> root -> frontend/uploads
    root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    upload_parent = os.path.join(root_dir, "frontend", "uploads")
    os.makedirs(upload_parent, exist_ok=True)

    file_uuid = uuid.uuid4()
    file_name = f"pop_{file_uuid}{ext}"
    file_path = os.path.join(upload_parent, file_name)

    with open(file_path, "wb") as f:
        f.write(data)

    txn.proof_url = f"/static/uploads/{file_name}"
    await db.commit()
    
    return {"message": "POP uploaded. Waiting for manual approval.", "txn_id": txn.id}

@router.get("/status/{txn_id}")
async def get_payment_status(txn_id: int, db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)):
    result = await db.execute(select(Transaction).where(Transaction.id == txn_id))
    txn = result.scalars().first()
    if not txn or txn.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=404, detail="Transaction not found")
    
    # Optional: Poll Paynow if pending
    if txn.payment_method == "paynow" and txn.status == "pending" and txn.paynow_reference:
        txn = await _refresh_paynow_status(db, txn)
            
    return {"status": txn.status, "method": txn.payment_method, "created_at": txn.created_at}


class ResellerGatewayReq(BaseModel):
    merchant_id: str
    merchant_key: str
    gateway_name: str = "paynow"
    is_active: bool = True
    webhook_url: Optional[str] = None


@router.get("/reseller/gateway")
async def get_reseller_gateway_payments(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the reseller's Paynow merchant gateway configuration with sensitive key masked."""
    from app.models import TenantGateway
    from app.services.gateway_crypto import decrypt_credential, mask_credential

    gw = (
        await db.execute(
            select(TenantGateway).where(TenantGateway.tenant_id == current_user.tenant_id)
        )
    ).scalar_one_or_none()
    if not gw:
        return {"configured": False, "tenant_id": current_user.tenant_id}

    merchant_id = decrypt_credential(gw.merchant_id_enc)
    return {
        "configured": True,
        "tenant_id": current_user.tenant_id,
        "gateway_name": gw.gateway_name,
        "merchant_id_masked": mask_credential(merchant_id, 2, 2),
        "is_active": gw.is_active,
        "webhook_url": gw.webhook_url,
        "updated_at": gw.updated_at,
    }


@router.post("/reseller/gateway")
async def set_reseller_gateway_payments(
    req: ResellerGatewayReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Save or update reseller's merchant gateway credentials (encrypted with AES/HMAC)."""
    from app.models import TenantGateway
    from app.services.gateway_crypto import encrypt_credential, mask_credential

    if not req.merchant_id.strip() or not req.merchant_key.strip():
        raise HTTPException(status_code=400, detail="Integration ID and Key are required.")

    merchant_id_enc = encrypt_credential(req.merchant_id.strip())
    merchant_key_enc = encrypt_credential(req.merchant_key.strip())

    gw = (
        await db.execute(
            select(TenantGateway).where(TenantGateway.tenant_id == current_user.tenant_id)
        )
    ).scalar_one_or_none()

    if gw:
        gw.merchant_id_enc = merchant_id_enc
        gw.merchant_key_enc = merchant_key_enc
        gw.gateway_name = req.gateway_name
        gw.is_active = req.is_active
        gw.webhook_url = req.webhook_url
    else:
        gw = TenantGateway(
            tenant_id=current_user.tenant_id,
            gateway_name=req.gateway_name,
            merchant_id_enc=merchant_id_enc,
            merchant_key_enc=merchant_key_enc,
            is_active=req.is_active,
            webhook_url=req.webhook_url,
        )
        db.add(gw)

    await db.commit()
    return {
        "message": "Gateway credentials encrypted and saved successfully.",
        "merchant_id_masked": mask_credential(req.merchant_id.strip(), 2, 2),
        "is_active": req.is_active,
    }
