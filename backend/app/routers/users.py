from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from app.db import get_db
from app.models import User, Tenant, AuditLog, TrackerSecret, FuelCalibration
from app.auth_middleware import require_admin, require_manager, get_current_user, is_platform_admin
from pydantic import BaseModel, EmailStr
from datetime import datetime, timedelta
from typing import List, Optional
import secrets
from app.config import settings
from app.security import hash_password
from app.services.email import send_email
from app.services.whatsapp import normalize_msisdn, send_invite_whatsapp

router = APIRouter(prefix="/users", tags=["Users"])

VALID_ROLES = {"admin", "manager", "viewer", "driver", "super_admin"}

class UserCreate(BaseModel):
    email: EmailStr
    role: str = "viewer"
    tenant_id: int
    password: Optional[str] = None
    phone: Optional[str] = None  # WhatsApp number for the invite link

class UserUpdate(BaseModel):
    role: Optional[str] = None
    is_active: Optional[bool] = None
    tenant_id: Optional[int] = None
    phone: Optional[str] = None

class UserOut(BaseModel):
    id: int
    email: str
    role: str
    is_active: bool
    setup_token: Optional[str] = None
    phone: Optional[str] = None
    tenant_id: int
    last_login: Optional[datetime] = None
    accessible_assets: Optional[List[str]] = None
    created_at: Optional[datetime] = None
    tenant_name: Optional[str] = None # Added via property or select_from

    class Config:
        from_attributes = True

@router.get("/", response_model=List[UserOut])
async def get_users(
    skip: int = 0, 
    limit: int = 100, 
    current_user: User = Depends(require_manager), 
    db: AsyncSession = Depends(get_db)
):
    """List all users (Admin only)"""
    # Join with Tenant to get names
    from sqlalchemy import and_
    from sqlalchemy.orm import joinedload
    
    # Filter by tenant unless it's a Tenant 1 Admin
    stmt = select(User).options(joinedload(User.tenant))
    if not is_platform_admin(current_user):
        stmt = stmt.where(User.tenant_id == current_user.tenant_id)
        
    result = await db.execute(stmt.offset(skip).limit(limit))
    users = result.scalars().all()
    
    # Map tenant name to property for Pydantic
    for u in users:
        u.tenant_name = u.tenant.name if u.tenant else "No Company"
        
    return users

@router.post("/", response_model=UserOut)
async def create_user(
    user_in: UserCreate, 
    current_user: User = Depends(require_manager), 
    db: AsyncSession = Depends(get_db),
    background_tasks: BackgroundTasks = None
):
    """Invite a new user"""
    # Check if user exists
    result = await db.execute(select(User).where(User.email == user_in.email))
    if result.scalars().first():
        raise HTTPException(status_code=400, detail="Email already registered")

    if user_in.role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{user_in.role}'")

    # Generate setup token
    setup_token = secrets.token_urlsafe(32)

    # Administrator is a per-company role: an admin only ever sees the data
    # of the company they are assigned to. Appointing one is a platform
    # decision, and "super_admin" stays with Inferth Mapping itself.
    if user_in.role == "super_admin":
        platform_tenant = (
            await db.execute(
                select(User.tenant_id).where(
                    User.role == "super_admin", User.tenant_id.isnot(None)
                ).limit(1)
            )
        ).scalars().first()
        if platform_tenant is None or user_in.tenant_id != platform_tenant:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Platform administrator accounts belong to the platform account, not a customer company"
            )
    if user_in.role in ("admin", "super_admin") and not is_platform_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the platform administrator can create Administrator accounts"
        )
    
    # Normalize the WhatsApp number once — stored digits-only, or None
    phone = normalize_msisdn(user_in.phone)
    if user_in.phone and not phone:
        raise HTTPException(status_code=400, detail="Phone number is not a valid WhatsApp number (use e.g. 0772123456 or +263772123456)")

    # If password provided, create pre-activated user; otherwise use invite flow
    if user_in.password:
        new_user = User(
            email=user_in.email,
            role=user_in.role,
            tenant_id=user_in.tenant_id,
            hashed_password=hash_password(user_in.password),
            is_active=True,
            setup_token=None,
            phone=phone,
            accessible_assets=["*"]
        )
    else:
        new_user = User(
            email=user_in.email,
            role=user_in.role,
            tenant_id=user_in.tenant_id,
            is_active=False,
            setup_token=setup_token,
            setup_token_expires=datetime.utcnow() + timedelta(hours=settings.SETUP_TOKEN_EXPIRE_HOURS),
            phone=phone,
            accessible_assets=["*"]  # Default to all
        )
    
    # Enforce tenant isolation: Can only create users in your same tenant 
    # (unless global admin)
    if not is_platform_admin(current_user) and new_user.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Cannot create users for other companies")

    db.add(new_user)
    
    # Audit Log
    audit = AuditLog(
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="CREATE_USER",
        details={"email": new_user.email, "role": new_user.role},
        ip_address="127.0.0.1" 
    )
    db.add(audit)
    
    await db.commit()
    await db.refresh(new_user)
    
    # Send Invite — WhatsApp when a phone number was given, email as well
    # whenever email delivery is configured.
    if background_tasks and new_user.setup_token:
        base_url = settings.APP_BASE_URL.rstrip("/")
        link = f"{base_url}/static/signup.html?token={setup_token}"
        tenant_row = (
            await db.execute(select(Tenant).where(Tenant.id == new_user.tenant_id))
        ).scalars().first()
        company_name = tenant_row.name if tenant_row and tenant_row.name else "Inferth Mapping"
        if new_user.phone:
            background_tasks.add_task(send_invite_whatsapp, new_user.phone, setup_token, company_name)
        
        subject = f"Welcome to {company_name} - Set Your Password"
        html_content = f"""
        <div style="font-family: Arial, sans-serif; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
            <h2 style="color: #00FF00; text-shadow: 0 0 10px rgba(0,255,0,0.3);">Welcome to {company_name}!</h2>
            <p>You have been invited to join the platform as a <strong>{user_in.role}</strong>.</p>
            <p>Please click the button below to set your password and access your account:</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #00FF00; color: #1a1c23; padding: 12px 24px; text-decoration: none; border-radius: 4px; font-weight: bold; display: inline-block;">Set Up Account</a>
            </div>
            <p style="font-size: 12px; color: #888;">If the button doesn't work, copy this link:<br>{link}</p>
        </div>
        """
        background_tasks.add_task(send_email, new_user.email, subject, html_content)
    
    return new_user

@router.patch("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int, 
    user_update: UserUpdate, 
    current_user: User = Depends(require_manager), 
    db: AsyncSession = Depends(get_db)
):
    """Update user role or status"""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Enforce role restriction
    target_role = user_update.role if user_update.role is not None else user.role
    target_tenant = user_update.tenant_id if user_update.tenant_id is not None else user.tenant_id

    if target_role not in VALID_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{target_role}'")

    if target_role == "super_admin":
        platform_tenant = (
            await db.execute(
                select(User.tenant_id).where(
                    User.role == "super_admin", User.tenant_id.isnot(None)
                ).limit(1)
            )
        ).scalars().first()
        if platform_tenant is None or target_tenant != platform_tenant:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Platform administrator accounts belong to the platform account, not a customer company"
            )
        
    # Enforce tenant isolation
    if not is_platform_admin(current_user) and user.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Not authorized to update users in other companies")
    if not is_platform_admin(current_user) and user_update.tenant_id not in (None, user.tenant_id):
        raise HTTPException(status_code=403, detail="Only the platform administrator can move users between companies")
    # Elevation guard: a company admin/manager may edit their own people but
    # cannot mint new administrators (that would widen their own reach).
    if (
        not is_platform_admin(current_user)
        and user_update.role in ("admin", "super_admin")
        and user_update.role != user.role
    ):
        raise HTTPException(status_code=403, detail="Only the platform administrator can grant administrator access")
        
    # Protection: Managers cannot edit Admin users
    if current_user.role == "manager" and user.role == "admin":
        raise HTTPException(status_code=403, detail="Managers cannot modify Administrator accounts")
        
    # Hard Lock: Prevent managers from editing the core account
    if current_user.role == "manager" and user.email.lower() == "***REMOVED***":
        raise HTTPException(status_code=403, detail="The core account '***REMOVED***' is protected and cannot be modified by Managers.")
        
    revoke = False
    if user_update.role is not None and user_update.role != user.role:
        user.role = user_update.role
        revoke = True
    if user_update.is_active is not None and user_update.is_active != user.is_active:
        user.is_active = user_update.is_active
        revoke = True
    if user_update.tenant_id is not None:
        user.tenant_id = user_update.tenant_id
        revoke = True
    if user_update.phone is not None:
        normalized = normalize_msisdn(user_update.phone)
        if user_update.phone and not normalized:
            raise HTTPException(status_code=400, detail="Phone number is not a valid WhatsApp number")
        user.phone = normalized  # no revoke needed — contact detail only
    if revoke:
        # Kill every JWT this user holds — role/tenant/activation changes must
        # not leave stale privileges in already-issued tokens.
        user.token_version = (user.token_version or 0) + 1
        
    # Audit Log
    audit = AuditLog(
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="UPDATE_USER",
        details={"target_user_id": user_id, "changes": user_update.dict(exclude_unset=True)},
        ip_address="127.0.0.1"
    )
    db.add(audit)
        
    await db.commit()
    await db.refresh(user)
    return user

@router.delete("/{user_id}")
async def delete_user(
    user_id: int, 
    current_user: User = Depends(require_manager), 
    db: AsyncSession = Depends(get_db)
):
    """Delete a user"""
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")
        
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    # Protection: Managers cannot delete Admin users
    if current_user.role == "manager" and user.role == "admin":
        raise HTTPException(status_code=403, detail="Managers cannot delete Administrator accounts")
        
    # Hard Lock: Prevent managers from deleting the core account
    if current_user.role == "manager" and user.email.lower() == "***REMOVED***":
        raise HTTPException(status_code=403, detail="The core account '***REMOVED***' is protected and cannot be deleted by Managers.")
        
    # Enforce tenant isolation
    if not is_platform_admin(current_user) and user.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=403, detail="Not authorized to delete users in other companies")
        
    # Nullify user_id in AuditLog before deleting user
    from sqlalchemy import update
    await db.execute(
        update(AuditLog).where(AuditLog.user_id == user_id).values(user_id=None)
    )
    await db.execute(update(TrackerSecret).where(TrackerSecret.created_by == user_id).values(created_by=None))
    await db.execute(update(FuelCalibration).where(FuelCalibration.updated_by == user_id).values(updated_by=None))
    
    await db.delete(user)
    
    # Audit Log
    audit = AuditLog(
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="DELETE_USER",
        details={"target_user_id": user_id, "email": user.email},
        ip_address="127.0.0.1"
    )
    db.add(audit)
    
    await db.commit()
    return {"message": "User deleted"}
