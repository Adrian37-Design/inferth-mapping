from sqlalchemy import Column, Integer, String, Float, DateTime, Boolean, ForeignKey, JSON, Numeric, Date, Text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import datetime

# IMPORTANT: use Base from db.py
from app.db import Base


class DeviceData(Base):
    __tablename__ = "device_data"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(String, index=True)
    timestamp = Column(DateTime, default=datetime.datetime.utcnow)
    latitude = Column(Float)
    longitude = Column(Float)
    speed = Column(Float)
    status = Column(String)


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, nullable=False)
    logo_url = Column(String, nullable=True)
    primary_color = Column(String, default="#2D5F6D") # Default Inferth Teal
    secondary_color = Column(String, default="#EF4835") # Default Inferth Orange
    navbar_bg = Column(String, nullable=True) # Will match logo background
    navbar_text_color = Column(String, nullable=True)
    
    # Subscription & Billing (Step 10)
    plan = Column(String, default="Basic") # Basic, Pro, Enterprise
    subscription_status = Column(String, default="active") # active, past_due, canceled
    billing_cycle = Column(String, default="Monthly")
    next_billing_date = Column(DateTime(timezone=True), nullable=True)
    features = Column(JSON, default={"reports": False, "advanced_rules": False, "geofencing": True})
    # GPS history retention. NULL = derive from plan (Basic 30 / Premium 90 /
    # Starter 30 / Prepaid 30 / Reseller 90). Set explicitly for Enterprise.
    retention_days = Column(Integer, nullable=True)
    # Prepaid Fleet Wallet balance in USD, stored to 6 dp (shown to 2 dp).
    wallet_balance_usd = Column(Numeric(14, 6, asdecimal=False), default=0.0)
    # Customer billed by a reseller tenant: that reseller's tenant id.
    # NULL = billed directly by Inferth (or this tenant is itself the reseller).
    reseller_tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=True, index=True)
    # Billing enforcement: set True when a reseller's payment is overdue by >3 days.
    # All users under this tenant see a frozen-service error until payment clears.
    is_frozen = Column(Boolean, default=False, nullable=False)
    frozen_since = Column(DateTime(timezone=True), nullable=True)   # when enforcement started

    created_at = Column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=True)  # Nullable for new users
    role = Column(String, default="admin") # admin, manager, viewer
    is_admin = Column(Boolean, default=False) # Keep for backward compat, but rely on role
    is_active = Column(Boolean, default=False)  # False until password is set
    setup_token = Column(String, nullable=True, unique=True)  # For first-time setup
    setup_token_expires = Column(DateTime(timezone=True), nullable=True)
    token_version = Column(Integer, default=0)  # bump to revoke all issued JWTs
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    last_login = Column(DateTime(timezone=True), nullable=True)
    phone = Column(String, nullable=True)  # WhatsApp number, digits-only MSISDN
    accessible_assets = Column(JSON, default=["*"]) # Default to all, or list of IDs
    # Optional product email only; transactional mail is unaffected.
    marketing_opt_out = Column(Boolean, default=False)
    tenant = relationship("Tenant")


class AuditLog(Base) :
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index = True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable = True)  # Nullable for system actions
    tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable = True) # Context for the action
    action = Column(String, index = True, nullable = False)  # LOGIN, LOGOUT, CREATE, UPDATE, DELETE
    details = Column(JSON, default = {})
    ip_address = Column(String, nullable = True)
    timestamp = Column(DateTime(timezone = True), server_default = func.now())

    user = relationship("User")
    tenant = relationship("Tenant")


class Device(Base):
    __tablename__ = "devices"

    id = Column(Integer, primary_key=True, index=True)
    imei = Column(String, unique=True, index=True, nullable=False)
    name = Column(String)
    driver_name = Column(String, nullable=True) # Added driver name
    company = Column(String, nullable=True) # Company/operator name for this tracker
    service_status = Column(String, default="active", index=True) # active, suspended, unassigned
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    device_metadata = Column(JSON, default={})
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    tenant = relationship("Tenant")


class Position(Base):
    __tablename__ = "positions"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(Integer, ForeignKey("devices.id"))
    latitude = Column(Float)
    longitude = Column(Float)
    altitude = Column(Float, nullable=True)
    speed = Column(Float, nullable=True)
    course = Column(Float, nullable=True)
    timestamp = Column(DateTime(timezone=True), server_default=func.now())
    raw = Column(JSON, nullable=True)

    # Dedicated CAN / OBD-II Telemetry (High Performance Optimization)
    fuel_level = Column(Float, nullable=True)        # Liters or Percentage (0-100%)
    rpm = Column(Integer, nullable=True)             # Engine RPM
    engine_temp = Column(Float, nullable=True)       # Coolant / Engine temperature in °C
    battery_voltage = Column(Float, nullable=True)   # Primary battery or backup voltage in V
    odometer = Column(Float, nullable=True)          # Total accumulative mileage in km
    ignition = Column(Boolean, nullable=True)        # True = Ignition On, False = Off
    dtc_fault_codes = Column(JSON, nullable=True)    # Array of DTC codes e.g. ["P0300"]

    # Universal CAN & OBD-II Auto-Identification
    can_make = Column(String, nullable=True)         # Auto-detected make: HONDA, TOYOTA, NISSAN, VAG, FORD, GENERIC_OBD
    can_baud = Column(Integer, nullable=True)        # Auto-detected baud: 500, 250, 125 kbps

    # Honda Fit GP1 Hybrid â Extended CAN & OBD-II Telemetry
    gear = Column(String, nullable=True)             # CVT selector: P / R / N / D
    pedal_pct = Column(Integer, nullable=True)       # Accelerator pedal position 0-100 %
    steering_deg = Column(Float, nullable=True)      # Steering wheel angle (deg, - = left)
    obd_speed = Column(Integer, nullable=True)       # CAN vehicle speed (km/h)

    # Wheel dynamics & safety
    ws_fl = Column(Float, nullable=True)             # Wheel speed Front-Left (km/h)
    ws_fr = Column(Float, nullable=True)             # Wheel speed Front-Right
    ws_rl = Column(Float, nullable=True)             # Wheel speed Rear-Left
    ws_rr = Column(Float, nullable=True)             # Wheel speed Rear-Right
    traction_loss = Column(Boolean, nullable=True)   # VSA / ESP traction intervention
    brake_pressed = Column(Boolean, nullable=True)   # Brake pedal switch
    brake_bar = Column(Float, nullable=True)         # Master cylinder pressure (Bar)
    abs_active = Column(Boolean, nullable=True)      # ABS pump active
    lateral_g = Column(Float, nullable=True)         # Lateral acceleration (m/s2)
    yaw_rate = Column(Float, nullable=True)          # Yaw rate (deg/s)
    crash_flag = Column(Boolean, nullable=True)      # SRS airbag / crash detected

    # IMA Hybrid system
    hybrid_soc = Column(Integer, nullable=True)      # IMA battery state of charge (%)
    motor_kw = Column(Float, nullable=True)          # Hybrid motor (+assist / -regen kW)
    inverter_temp = Column(Float, nullable=True)     # Inverter IGBT temperature (C)
    battery_temp = Column(Float, nullable=True)      # Hybrid pack temperature (C)
    hybrid_auto_stop = Column(Boolean, nullable=True) # Eco idle-stop engaged

    # Fluids & active OBD
    cvt_fluid_temp = Column(Float, nullable=True)    # CVT fluid temperature (C)
    engine_load = Column(Float, nullable=True)       # Engine load % (OBD PID 04)
    map_kpa = Column(Integer, nullable=True)         # Manifold absolute pressure (kPa)
    timing_advance = Column(Float, nullable=True)    # Ignition timing advance (deg BTDC)
    intake_temp = Column(Float, nullable=True)       # Intake air temperature (C)
    maf_gps = Column(Float, nullable=True)           # Mass air flow (g/s)
    runtime_sec = Column(Integer, nullable=True)     # Engine runtime since start (s)
    throttle_pct = Column(Float, nullable=True)      # Relative throttle position (%)
    battery_12v = Column(Float, nullable=True)       # ECU / 12V rail voltage (V)
    oil_life_pct = Column(Integer, nullable=True)    # Maintenance Minder oil life (%)

    # Body, comfort & security
    door_driver = Column(Boolean, nullable=True)     # Driver door ajar
    door_passenger = Column(Boolean, nullable=True)  # Passenger door ajar
    door_rear = Column(Boolean, nullable=True)       # Rear door ajar
    trunk = Column(Boolean, nullable=True)           # Boot / trunk open
    seatbelt_unbuckled = Column(Boolean, nullable=True)  # Driver seatbelt unlatched
    handbrake = Column(Boolean, nullable=True)       # Handbrake engaged
    check_engine_mil = Column(Boolean, nullable=True) # MIL / Check Engine light
    tpms_warning = Column(Boolean, nullable=True)    # Low tyre pressure warning
    ac_on = Column(Boolean, nullable=True)           # A/C compressor clutch engaged
    headlights = Column(Boolean, nullable=True)      # Headlights on
    low_fuel = Column(Boolean, nullable=True)        # Low fuel warning (<= 12 %)

    device = relationship("Device")


class Geofence(Base):
    __tablename__ = "geofences"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    color = Column(String, default="#2D5F6D")
    assets = Column(JSON, default=[]) # List of device IDs
    alert_rules = Column(JSON, default={"entry": True, "exit": False})
    notification = Column(JSON, default={"channel": "system", "contact": ""})
    geojson = Column(JSON, nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    triggered_at = Column(DateTime(timezone=True), nullable=True)
    
    tenant = relationship("Tenant")
class Transaction(Base):
    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    amount_usd = Column(Float, nullable=False)
    
    payment_method = Column(String) # paynow, mobile_money, bank_transfer
    status = Column(String, default="pending") # pending, paid, failed, approval_pending, rejected
    
    # Paynow specific
    plan_name = Column(String, nullable=True) # What was bought (plan, rental tier or wallet top-up)
    billing_period = Column(String, nullable=True) # monthly / yearly — sets the next payment date
    paynow_reference = Column(String, nullable=True) # Poll URL or merchant reference
    paynow_status = Column(String, nullable=True) # RAW status from Paynow
    wallet_credited = Column(Boolean, default=False) # A top-up is credited to the wallet exactly once
    # Enterprise quotation requests: what the customer asked to be quoted for.
    quote_vehicles = Column(Integer, nullable=True)
    quote_notes = Column(String, nullable=True)
    quote_contact = Column(String, nullable=True)
    # Customer invoice this payment settles (reseller customer billing).
    invoice_id = Column(Integer, ForeignKey("customer_invoices.id"), nullable=True, index=True)
    
    # Manual Fallback
    proof_url = Column(String, nullable=True) # Path to uploaded screnshot
    rejection_reason = Column(String, nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    tenant = relationship("Tenant", backref="transactions")
    
class Rule(Base):
    __tablename__ = "rules"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    device_id = Column(Integer, ForeignKey("devices.id"), nullable=True) # If null, applies to all
    event_type = Column(String, index=True) # speeding, geofence_exit, power_alarm, sensor_alarm, offline, harsh_braking
    threshold = Column(Float, nullable=True) # For speeding (km/h)
    channel = Column(String, default="system") # system, email, sms
    contact = Column(String, nullable=True) # email address or phone number
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    tenant = relationship("Tenant")
    device = relationship("Device")

class Alert(Base):
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"))
    device_id = Column(Integer, ForeignKey("devices.id"))
    rule_id = Column(Integer, ForeignKey("rules.id"), nullable=True)
    type = Column(String, index=True) # speeding, power_alarm, etc.
    message = Column(String)
    timestamp = Column(DateTime(timezone=True), server_default=func.now())
    is_read = Column(Boolean, default=False)

    tenant = relationship("Tenant")
    device = relationship("Device")
    rule = relationship("Rule")


class TrackerSecret(Base):
    __tablename__ = "tracker_secrets"

    imei = Column(String, primary_key=True)
    secret = Column(String, nullable=False)
    created_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class FuelCalibration(Base):
    __tablename__ = "fuel_calibrations"

    device_id = Column(Integer, ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True)
    empty_adc = Column(Float, nullable=False)
    full_adc = Column(Float, nullable=False)
    capacity_l = Column(Float, nullable=True)
    updated_by = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MatchedRoute(Base):
    """Cached road-matched geometry for one trip window of one device, so a
    route is only sent to the matching engine once per user/device/date."""
    __tablename__ = "matched_routes"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(Integer, ForeignKey("devices.id"), index=True)
    start_ts = Column(DateTime(timezone=True), nullable=False)
    end_ts = Column(DateTime(timezone=True), nullable=False)
    fingerprint = Column(String, nullable=False)
    segments = Column(JSON, nullable=False)
    engine = Column(String, nullable=False, default="valhalla")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Insight(Base):
    __tablename__ = "insights"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    device_id = Column(Integer, ForeignKey("devices.id", ondelete="CASCADE"), nullable=True, index=True)
    driver_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    driver_name = Column(String, nullable=True)
    role_target = Column(String, default="manager", index=True)  # "manager" or "driver"
    category = Column(String, index=True, nullable=False)
    # Manager categories: fuel_siphoning, unauthorized_night_trip, driver_costing_fuel, service_due_soon, best_driver_week
    # Driver categories: car_attention, harsh_braking_excess, excessive_idling, great_driving, service_reminder
    severity = Column(String, default="orange")  # "red", "orange", "blue", "green"
    title = Column(String, nullable=False)
    description = Column(String, nullable=False)
    metric_value = Column(String, nullable=True)
    money_impact = Column(Float, nullable=True)  # in USD
    status = Column(String, default="open", index=True)  # "open", "resolved", "action_taken"
    extra_data = Column(JSON, default={})
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    tenant = relationship("Tenant")
    device = relationship("Device")
    driver = relationship("User", foreign_keys=[driver_id])
    actions = relationship("InsightAction", back_populates="insight", cascade="all, delete-orphan")


class InsightAction(Base):
    __tablename__ = "insight_actions"

    id = Column(Integer, primary_key=True, index=True)
    insight_id = Column(Integer, ForeignKey("insights.id", ondelete="CASCADE"), index=True, nullable=False)
    action_type = Column(String, nullable=False)
    performed_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    details = Column(JSON, default={})
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    insight = relationship("Insight", back_populates="actions")
    performed_by = relationship("User")


class DriverScore(Base):
    __tablename__ = "driver_scores"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    driver_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    driver_name = Column(String, nullable=True)
    device_id = Column(Integer, ForeignKey("devices.id", ondelete="CASCADE"), nullable=True, index=True)
    date = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    score = Column(Integer, default=100)  # 0 to 100
    harsh_braking_count = Column(Integer, default=0)
    harsh_accel_count = Column(Integer, default=0)
    idling_minutes = Column(Float, default=0.0)
    speeding_count = Column(Integer, default=0)
    night_trips_count = Column(Integer, default=0)
    fuel_per_100km = Column(Float, nullable=True)
    fuel_saved_liters = Column(Float, default=0.0)
    extra_data = Column(JSON, default={})

    tenant = relationship("Tenant")
    driver = relationship("User", foreign_keys=[driver_id])
    device = relationship("Device")



class WalletLedger(Base):
    """Append-only record of every wallet movement (top-ups, usage charges)."""
    __tablename__ = "wallet_ledger"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    device_id = Column(Integer, ForeignKey("devices.id", ondelete="SET NULL"), nullable=True, index=True)
    kind = Column(String, nullable=False)          # topup | usage | feature | adjustment
    amount_usd = Column(Numeric(14, 6, asdecimal=False), nullable=False)   # signed
    balance_after = Column(Numeric(14, 6, asdecimal=False), nullable=False)
    reference = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class DeviceFeature(Base):
    """Optional feature entitlements bought per vehicle, from the wallet or Paynow."""
    __tablename__ = "device_features"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    device_id = Column(Integer, ForeignKey("devices.id", ondelete="CASCADE"), index=True, nullable=False)
    feature = Column(String, index=True, nullable=False)   # route_history | geofencing | ...
    source = Column(String, nullable=False)                # wallet | paynow
    amount_usd = Column(Numeric(14, 6, asdecimal=False), default=0.0)
    status = Column(String, default="active", index=True)  # active | ended | expired
    transaction_id = Column(Integer, ForeignKey("transactions.id"), nullable=True)
    activated_at = Column(DateTime(timezone=True), server_default=func.now())
    ends_at = Column(DateTime(timezone=True), nullable=True)  # NULL = while the wallet stays funded
    ended_reason = Column(String, nullable=True)


class TrackingSession(Base):
    """One period of paid tracking for a vehicle, settled in 5-minute ticks."""
    __tablename__ = "tracking_sessions"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    device_id = Column(Integer, ForeignKey("devices.id", ondelete="CASCADE"), index=True, nullable=False)
    status = Column(String, default="active", index=True)   # active | ended | paused
    started_at = Column(DateTime(timezone=True), server_default=func.now())
    last_settled_at = Column(DateTime(timezone=True), server_default=func.now())
    ended_at = Column(DateTime(timezone=True), nullable=True)
    ended_reason = Column(String, nullable=True)
    minutes_billed = Column(Float, default=0.0)
    usd_billed = Column(Numeric(14, 6, asdecimal=False), default=0.0)


class DeviceUsageDaily(Base):
    """Per-vehicle daily usage, enforcing the $0.48 / 24h cap."""
    __tablename__ = "device_usage_daily"

    id = Column(Integer, primary_key=True, index=True)
    device_id = Column(Integer, ForeignKey("devices.id", ondelete="CASCADE"), index=True, nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    day = Column(Date, index=True, nullable=False)
    minutes = Column(Float, default=0.0)
    usd_billed = Column(Numeric(14, 6, asdecimal=False), default=0.0)
    capped = Column(Boolean, default=False)


# --- PLATFORM FLEET RENTAL & MULTI-TENANT RESELLER ARCHITECTURE ---

class ResellerContract(Base):
    """Commercial contract and pricing configuration for a renting platform tenant."""
    __tablename__ = "reseller_contracts"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), unique=True, index=True, nullable=False)
    model = Column(String(20), default="MODEL_A", nullable=False)  # MODEL_A (Wholesale) | MODEL_B (RevShare)
    status = Column(String(20), default="active", nullable=False)  # pending | active | overdue | restricted | suspended | terminated
    commission_pct = Column(Float, default=20.0)                  # Model B: percentage split for Inferth (e.g. 20%)
    min_platform_contribution_usd = Column(Float, default=15.0)   # Model B: minimum monthly floor (e.g. $15)
    lifetime_hosting_per_vehicle_usd = Column(Float, default=1.50)# Model B: monthly hosting per active lifetime vehicle
    custom_pricing_json = Column(JSON, nullable=True)             # Super Admin overrides for progressive bands
    billing_day_of_month = Column(Integer, default=1)             # Day of month invoice generates
    commenced_at = Column(DateTime(timezone=True), server_default=func.now())
    notes = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    tenant = relationship("Tenant")


class TenantGateway(Base):
    """Encrypted merchant payment gateway credentials & manual EcoCash/WhatsApp payment details."""
    __tablename__ = "tenant_gateways"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), unique=True, index=True, nullable=False)
    gateway_name = Column(String(50), default="paynow", nullable=False)
    merchant_id_enc = Column(String(500), nullable=True, default="")
    merchant_key_enc = Column(String(500), nullable=True, default="")
    is_active = Column(Boolean, default=True)
    webhook_url = Column(String, nullable=True)

    # Direct EcoCash & WhatsApp Manual Payment Support
    ecocash_number = Column(String(50), nullable=True)
    ecocash_name = Column(String(100), nullable=True)
    whatsapp_number = Column(String(50), nullable=True)
    payment_instructions = Column(Text, nullable=True)
    accept_manual_payments = Column(Boolean, default=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    tenant = relationship("Tenant")


class ManualPayment(Base):
    """Customer manual payments (EcoCash / WhatsApp POP) awaiting receiver verification."""
    __tablename__ = "manual_payments"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    payer_name = Column(String(100), nullable=False)
    payer_phone = Column(String(50), nullable=False)
    amount_usd = Column(Float, nullable=False)
    reference_code = Column(String(100), nullable=True, default="")  # Optional EcoCash ref
    proof_image_data = Column(Text, nullable=True)                  # Base64 image data of proof of payment
    notes = Column(Text, nullable=True)                             # Vehicle plate / invoice note
    # Package request fields (what the customer is subscribing to)
    num_vehicles = Column(Integer, nullable=True)                   # Requested number of vehicles
    package_tier = Column(String(50), nullable=True)                # basic | premium | enterprise
    payment_plan = Column(String(50), nullable=True)                # monthly | onceoff_lifetime | payd
    # Set when the payer is a reseller's customer paying that reseller: the
    # paying tenant and the customer invoice the money belongs to.
    customer_tenant_id = Column(Integer, ForeignKey("tenants.id"), nullable=True, index=True)
    invoice_id = Column(Integer, ForeignKey("customer_invoices.id"), nullable=True, index=True)
    status = Column(String(20), default="pending")                  # pending | confirmed | rejected
    confirmed_by = Column(String(100), nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    activation_applied_at = Column(DateTime(timezone=True), nullable=True)  # package/contract switched on by the approval
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Two FKs point at tenants (the receiver and the paying customer), so the
    # relationship must name the one it follows for the receiver.
    tenant = relationship("Tenant", foreign_keys=[tenant_id])


class ResellerInvoice(Base):
    """Monthly wholesale platform rental or commission invoice issued to a reseller."""
    __tablename__ = "reseller_invoices"

    id = Column(Integer, primary_key=True, index=True)
    invoice_number = Column(String(50), unique=True, index=True, nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    model = Column(String(20), nullable=False)                   # MODEL_A | MODEL_B
    billing_period_start = Column(Date, nullable=False)
    billing_period_end = Column(Date, nullable=False)
    active_vehicles_count = Column(Integer, default=0)
    lifetime_vehicles_count = Column(Integer, default=0)
    gross_customer_revenue_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    calculated_amount_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    adjustments_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    total_due_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    status = Column(String(20), default="unpaid", index=True)    # unpaid | paid | overdue | voided
    notes = Column(String, nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    tenant = relationship("Tenant")


class ResellerCommissionLedger(Base):
    """Audit log of individual customer transaction commissions under Model B."""
    __tablename__ = "reseller_commission_ledger"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)
    transaction_id = Column(Integer, ForeignKey("transactions.id"), nullable=True, index=True)
    retail_amount_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    commission_pct = Column(Float, default=20.0)
    inferth_commission_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    package_type = Column(String(50), default="monthly")         # monthly | onceoff_lifetime | payd
    status = Column(String(20), default="calculated", index=True)# calculated | payable | settled | reversed
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    tenant = relationship("Tenant")



class CustomerInvoice(Base):
    """Retail invoice a reseller issues to one of its own customer tenants.

    Distinct from `ResellerInvoice` (Inferth's wholesale bill to the reseller):
    this is the customer's bill from the reseller, covering one billing period
    of a recurring tracking package. Lifetime and PAYD packages never produce
    these, because neither is a recurring subscription.
    """
    __tablename__ = "customer_invoices"

    id = Column(Integer, primary_key=True, index=True)
    invoice_number = Column(String(50), unique=True, index=True, nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)          # customer
    reseller_tenant_id = Column(Integer, ForeignKey("tenants.id"), index=True, nullable=False)  # biller
    package = Column(String(40), nullable=True)               # basic_monthly | premium_monthly | ...
    billing_period_start = Column(Date, nullable=False)
    billing_period_end = Column(Date, nullable=False)
    due_date = Column(Date, nullable=True)
    line_items = Column(JSON, default=[])
    subtotal_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    tax_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    adjustments_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    total_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    amount_paid_usd = Column(Numeric(12, 2, asdecimal=False), default=0.0)
    status = Column(String(20), default="unpaid", index=True)  # unpaid | partially_paid | paid | cancelled | refunded
    notes = Column(Text, nullable=True)
    issued_at = Column(DateTime(timezone=True), server_default=func.now())
    paid_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PrivacyRequest(Base):
    """A data-deletion or privacy request filed from the website or in writing.

    Kept separate from the account tables so a request can be recorded for an
    address that has no user row, and so the audit trail survives deletion.
    """
    __tablename__ = "privacy_requests"

    id = Column(Integer, primary_key=True, index=True)
    reference = Column(String(40), unique=True, index=True, nullable=False)
    email = Column(String(255), index=True, nullable=False)
    full_name = Column(String(120), nullable=False)
    company = Column(String(160), nullable=True)
    request_type = Column(String(30), default="deletion", nullable=False)
    scope = Column(String(20), default="account", nullable=False)  # account | telemetry | user
    reason = Column(Text, nullable=True)
    status = Column(String(20), default="pending", index=True, nullable=False)  # pending | completed | rejected
    source = Column(String(20), default="web")
    handled_by = Column(String(160), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
