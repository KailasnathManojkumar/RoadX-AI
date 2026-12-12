"""
ROADX.AI v3.0 - AI-assisted road health, reporting and repair coordination.

Single-file Streamlit + SQLite application.
Run:  streamlit run App.py
Env:  ROADX_ADMIN_PASSWORD (required for Admin), ROADX_MODEL_PATH (optional YOLO weights;
      falls back to models/best.pt if that file exists).

An existing v2.0 data/roadx.db is upgraded in place (new columns/tables are added).
"""

import hashlib
import hmac
import io
import math
import os
import re
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

try:
    from ultralytics import YOLO
    YOLO_AVAILABLE = True
except ImportError:
    YOLO_AVAILABLE = False

try:
    from PIL import Image
    import numpy as np
    IMAGE_TOOLS_AVAILABLE = True
except ImportError:
    IMAGE_TOOLS_AVAILABLE = False


# =========================================================
# CONFIGURATION
# =========================================================

APP_NAME = "ROADX.AI"
APP_VERSION = "3.0"
TAGLINE = "AI-Assisted Infrastructure Health & Safety Intelligence"

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
UPLOAD_DIR = BASE_DIR / "uploads"
MODEL_DIR = BASE_DIR / "models"
DB_PATH = DATA_DIR / "roadx.db"

DATA_DIR.mkdir(exist_ok=True)
UPLOAD_DIR.mkdir(exist_ok=True)

STATUSES = ["Pending", "Assigned", "In Progress", "Completed"]
ISSUE_TYPES = [
    "Pothole", "Road cracking", "Surface damage",
    "Waterlogging", "Broken road edge", "Other",
]
SEVERITY_LABELS = {
    1: "1 - Minor", 2: "2 - Low", 3: "3 - Moderate",
    4: "4 - Serious", 5: "5 - Critical",
}
RISK_COLORS = {"High": "#e5484d", "Medium": "#f5a623", "Low": "#3fb950"}
RISK_POINTS = {"High": 100, "Medium": 50, "Low": 10}

MAX_UPLOAD_MB = 8
DUPLICATE_RADIUS_M = 50
ALLOWED_IMAGE_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}

DEMO_PREFIX = "RX-DEMO-"
DEMO_CONTRACTOR = "demo_contractor"
DEMO_PASSWORD = "demo1234"

# Planning assumptions for the environmental module. These are EDITABLE placeholders,
# not measured values: replace them with figures you can cite in your report.
ENV_DEFAULTS = {
    "mix_density_t_m3": 2.35,      # compacted bituminous mix, tonnes per m3
    "bitumen_fraction": 0.05,      # bitumen share of mix by mass
    "co2e_kg_per_t_mix": 70.0,     # embodied kg CO2e per tonne of mix (placeholder)
    "escalation_factor": 3.0,      # repair volume if left until failure vs. patched early (scenario)
}
ENV_FIELDS = {
    "mix_density_t_m3": ("Mix density (t/m³)", 1.5, 3.0, 0.05),
    "bitumen_fraction": ("Bitumen fraction (by mass)", 0.01, 0.12, 0.005),
    "co2e_kg_per_t_mix": ("Embodied CO₂e (kg per tonne of mix)", 1.0, 300.0, 1.0),
    "escalation_factor": ("Deferred-repair volume multiplier (×)", 1.0, 10.0, 0.5),
}

st.set_page_config(
    page_title="ROADX.AI | Infrastructure Intelligence",
    page_icon="🛣️",
    layout="wide",
    initial_sidebar_state="expanded",
)


# =========================================================
# THEME
# =========================================================

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800&display=swap');

html, body, [class*="css"] { font-family: 'Inter', sans-serif; }
.stApp { background-color: #090b0e; color: #f3f3f3; }
[data-testid="stSidebar"] { background-color: #11151b; border-right: 1px solid #292e36; }
h1, h2, h3 { color: #f5c76a !important; }
.roadx-muted { color: #a6adb8; font-size: 13px; }
.roadx-brand { color: #f5c76a; font-weight: 800; letter-spacing: 3px; }
div.stButton > button, div[data-testid="stFormSubmitButton"] > button, div.stDownloadButton > button {
    background-color: #d9a94f; color: #101010; border: none; border-radius: 8px;
    font-weight: 700; min-height: 40px;
}
div.stButton > button:hover, div[data-testid="stFormSubmitButton"] > button:hover,
div.stDownloadButton > button:hover { background-color: #f5c76a; color: #000000; }
[data-testid="stMetric"] {
    background: #151a21; border: 1px solid #303640; border-radius: 12px; padding: 14px;
}
hr { border-color: #303640; }
</style>
""", unsafe_allow_html=True)


# =========================================================
# DATABASE
# =========================================================

@contextmanager
def db():
    """Open a connection, commit on success, roll back on error, always close."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_column(conn, table, column, ddl):
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def initialize_database():
    with db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")

        conn.execute("""
        CREATE TABLE IF NOT EXISTS roads (
            id TEXT PRIMARY KEY, name TEXT NOT NULL,
            latitude REAL NOT NULL, longitude REAL NOT NULL,
            health_score INTEGER NOT NULL, risk_level TEXT NOT NULL,
            last_inspected TEXT
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS reports (
            id TEXT PRIMARY KEY, location TEXT NOT NULL, issue_type TEXT NOT NULL,
            description TEXT, latitude REAL, longitude REAL, image_path TEXT,
            source TEXT NOT NULL, confidence REAL, status TEXT NOT NULL,
            contractor TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS repairs (
            id TEXT PRIMARY KEY, report_id TEXT NOT NULL,
            repair_description TEXT, repair_cost REAL, completed_at TEXT NOT NULL,
            FOREIGN KEY(report_id) REFERENCES reports(id)
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS finance (
            id TEXT PRIMARY KEY, description TEXT NOT NULL, amount REAL NOT NULL,
            entry_type TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS contractors (
            username TEXT PRIMARY KEY, password_salt TEXT NOT NULL,
            password_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS status_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, report_id TEXT NOT NULL,
            old_status TEXT, new_status TEXT NOT NULL, actor TEXT, note TEXT,
            changed_at TEXT NOT NULL
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS road_health_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, road_id TEXT NOT NULL,
            health_score INTEGER NOT NULL, logged_at TEXT NOT NULL
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)
        """)

        # v2.0 -> v3.0 in-place upgrades
        ensure_column(conn, "reports", "severity", "INTEGER DEFAULT 3")
        ensure_column(conn, "reports", "confirmations", "INTEGER DEFAULT 0")
        ensure_column(conn, "reports", "est_cost", "REAL")
        ensure_column(conn, "repairs", "length_m", "REAL")
        ensure_column(conn, "repairs", "width_m", "REAL")
        ensure_column(conn, "repairs", "depth_m", "REAL")
        ensure_column(conn, "repairs", "volume_m3", "REAL")
        ensure_column(conn, "repairs", "after_image_path", "TEXT")
        ensure_column(conn, "repairs", "contractor", "TEXT")

        if conn.execute("SELECT COUNT(*) FROM roads").fetchone()[0] == 0:
            sample_roads = [
                ("R001", "Main Road - Sample Zone A", 8.5241, 76.9366, 82, "Low"),
                ("R002", "Highway - Sample Zone B", 8.5074, 76.9530, 54, "Medium"),
                ("R003", "Junction - Sample Zone C", 8.5310, 76.9420, 31, "High"),
                ("R004", "Residential Road - Sample Zone D", 8.5160, 76.9290, 91, "Low"),
                ("R005", "Market Road - Sample Zone E", 8.5400, 76.9500, 43, "High"),
            ]
            now = datetime.now().isoformat(timespec="seconds")
            conn.executemany(
                "INSERT INTO roads (id, name, latitude, longitude, health_score, "
                "risk_level, last_inspected) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(*road, now) for road in sample_roads],
            )
            conn.executemany(
                "INSERT INTO road_health_log (road_id, health_score, logged_at) VALUES (?, ?, ?)",
                [(road[0], road[4], now) for road in sample_roads],
            )


initialize_database()


# =========================================================
# GENERAL HELPERS
# =========================================================

def now_string():
    return datetime.now().isoformat(timespec="seconds")


def make_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


def query_df(sql, params=()):
    with db() as conn:
        return pd.read_sql_query(sql, conn, params=params)


def md_escape(text):
    """Escape user text so it cannot inject markdown links or images."""
    if text is None or (isinstance(text, float) and pd.isna(text)):
        return ""
    out = str(text)
    for ch in "\\`*_{}[]()#+-!|<>~":
        out = out.replace(ch, "\\" + ch)
    return out


def haversine_m(lat1, lon1, lat2, lon2):
    radius = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(math.sqrt(a))


def risk_from_health(score):
    if score < 40:
        return "High"
    if score < 70:
        return "Medium"
    return "Low"


def set_flash(message, kind="success"):
    st.session_state["_flash"] = (kind, message)


def show_flash():
    item = st.session_state.pop("_flash", None)
    if item:
        getattr(st, item[0])(item[1])


def show_table(df, **kwargs):
    kwargs.setdefault("hide_index", True)
    try:
        st.dataframe(df, width="stretch", **kwargs)
    except Exception:
        st.dataframe(df, use_container_width=True, **kwargs)


def show_image(source, caption=None, **kwargs):
    try:
        st.image(source, caption=caption, width="stretch", **kwargs)
    except Exception:
        st.image(source, caption=caption, use_container_width=True, **kwargs)


def resolve_path(stored):
    if not stored or (isinstance(stored, float) and pd.isna(stored)):
        return None
    path = Path(stored)
    path = path if path.is_absolute() else BASE_DIR / path
    return path if path.is_file() else None


def show_stored_image(stored, caption=None):
    path = resolve_path(stored)
    if path:
        show_image(str(path), caption=caption)


def save_uploaded_image(uploaded_file):
    """Validate by actually decoding the image; store under a content hash. Returns a relative path."""
    if uploaded_file is None:
        return None
    data = uploaded_file.getvalue()
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        st.error(f"Image is larger than {MAX_UPLOAD_MB} MB.")
        return None
    if not IMAGE_TOOLS_AVAILABLE:
        st.error("Pillow is required to process images.")
        return None
    try:
        probe = Image.open(io.BytesIO(data))
        fmt = probe.format
        probe.verify()
    except Exception:
        st.error("That file is not a valid image.")
        return None
    if fmt not in ALLOWED_IMAGE_FORMATS:
        st.error("Please upload a JPG, PNG, or WEBP image.")
        return None
    filename = hashlib.sha256(data).hexdigest()[:32] + ALLOWED_IMAGE_FORMATS[fmt]
    destination = UPLOAD_DIR / filename
    if not destination.exists():
        destination.write_bytes(data)
    return f"uploads/{filename}"


def extract_gps(data):
    """Return (lat, lon) from a photo's EXIF GPS block, or None."""
    if not IMAGE_TOOLS_AVAILABLE:
        return None
    try:
        gps = Image.open(io.BytesIO(data)).getexif().get_ifd(0x8825)
        if not gps or 2 not in gps or 4 not in gps:
            return None

        def to_degrees(value, ref):
            deg, minutes, seconds = (float(x) for x in value)
            result = deg + minutes / 60 + seconds / 3600
            return -result if ref in ("S", "W") else result

        lat = to_degrees(gps[2], gps.get(1, "N"))
        lon = to_degrees(gps[4], gps.get(3, "E"))
        if -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0):
            return lat, lon
    except Exception:
        return None
    return None


# =========================================================
# AUTH HELPERS
# =========================================================

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 200_000
    ).hex()
    return salt, digest


def verify_password(password, salt, digest):
    _, candidate = hash_password(password, salt)
    return hmac.compare_digest(candidate, digest)


def lockout_remaining(key):
    return max(0, int(st.session_state.get(f"{key}_locked_until", 0) - time.time()))


def register_failure(key, max_attempts=5, lock_seconds=60):
    fails = st.session_state.get(f"{key}_fails", 0) + 1
    if fails >= max_attempts:
        st.session_state[f"{key}_locked_until"] = time.time() + lock_seconds
        fails = 0
    st.session_state[f"{key}_fails"] = fails


def clear_failures(key):
    st.session_state[f"{key}_fails"] = 0
    st.session_state[f"{key}_locked_until"] = 0


def get_admin_password():
    env_password = os.getenv("ROADX_ADMIN_PASSWORD")
    if env_password:
        return env_password.strip()
    try:
        secret_val = st.secrets.get("ROADX_ADMIN_PASSWORD", "")
        return str(secret_val).strip() if secret_val else ""
    except Exception:
        return ""


def create_contractor(username, password):
    username = username.strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{3,20}", username):
        return False, "Username must be 3-20 characters: letters, numbers, underscore."
    if len(password) < 8:
        return False, "Password must be at least 8 characters."
    salt, digest = hash_password(password)
    with db() as conn:
        if conn.execute("SELECT 1 FROM contractors WHERE username = ?", (username,)).fetchone():
            return False, "That username already exists."
        conn.execute(
            "INSERT INTO contractors (username, password_salt, password_hash, active, created_at) "
            "VALUES (?, ?, ?, 1, ?)",
            (username, salt, digest, now_string()),
        )
    return True, f"Contractor account '{username}' created."


def active_contractors():
    df = query_df("SELECT username FROM contractors WHERE active = 1 ORDER BY username")
    return df["username"].tolist()


# =========================================================
# REPORT / REPAIR BUSINESS LOGIC
# =========================================================

def log_status(conn, report_id, old, new, actor, note="", at=None):
    conn.execute(
        "INSERT INTO status_log (report_id, old_status, new_status, actor, note, changed_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (report_id, old, new, actor, note, at or now_string()),
    )


def create_report(location, issue_type, description="", latitude=None, longitude=None,
                  image_path=None, source="Public", confidence=None, severity=3):
    report_id = make_id("RX")
    ts = now_string()
    with db() as conn:
        conn.execute("""
            INSERT INTO reports (id, location, issue_type, description, latitude, longitude,
                image_path, source, confidence, status, contractor, created_at, updated_at,
                severity, confirmations)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', NULL, ?, ?, ?, 0)
        """, (report_id, location, issue_type, description, latitude, longitude,
              image_path, source, confidence, ts, ts, severity))
        log_status(conn, report_id, None, "Pending", source, "Report created", ts)
    return report_id


def confirm_report(report_id):
    with db() as conn:
        conn.execute(
            "UPDATE reports SET confirmations = COALESCE(confirmations, 0) + 1, updated_at = ? "
            "WHERE id = ?", (now_string(), report_id))


def find_duplicates(location, issue_type, lat, lon):
    open_df = query_df(
        "SELECT id, location, issue_type, latitude, longitude, status FROM reports "
        "WHERE status != 'Completed' AND issue_type = ?", (issue_type,))
    matches = []
    for r in open_df.itertuples():
        near = (lat is not None and lon is not None and pd.notna(r.latitude)
                and pd.notna(r.longitude)
                and haversine_m(lat, lon, r.latitude, r.longitude) <= DUPLICATE_RADIUS_M)
        same_text = r.location.strip().lower() == location.strip().lower()
        if near or same_text:
            matches.append({"id": r.id, "location": r.location,
                            "issue_type": r.issue_type, "status": r.status})
    return matches[:5]


def set_status(report_id, new_status, actor, contractor=None, clear_contractor=False, note=""):
    """Non-completion status change. Completion goes through complete_with_repair()."""
    if new_status == "Completed":
        return False, "Use the repair form to complete a ticket."
    with db() as conn:
        row = conn.execute("SELECT status, contractor FROM reports WHERE id = ?",
                           (report_id,)).fetchone()
        if row is None:
            return False, "Report not found."
        new_contractor = None if clear_contractor else (contractor or row["contractor"])
        conn.execute("UPDATE reports SET status = ?, contractor = ?, updated_at = ? WHERE id = ?",
                     (new_status, new_contractor, now_string(), report_id))
        log_status(conn, report_id, row["status"], new_status, actor, note)
    return True, "Ticket updated."


def claim_ticket(report_id, username):
    with db() as conn:
        cur = conn.execute(
            "UPDATE reports SET status = 'Assigned', contractor = ?, updated_at = ? "
            "WHERE id = ? AND status = 'Pending'", (username, now_string(), report_id))
        if cur.rowcount == 0:
            return False, "This ticket is no longer available."
        log_status(conn, report_id, "Pending", "Assigned", username, "Claimed by contractor")
    return True, "Ticket claimed. It is now in your jobs."


def admin_update_ticket(report_id, status, contractor, severity):
    with db() as conn:
        row = conn.execute("SELECT status, contractor FROM reports WHERE id = ?",
                           (report_id,)).fetchone()
        if row is None:
            return False, "Report not found."
        if row["status"] == "Completed":
            return False, "Completed tickets are locked. Reopen the ticket first."
        if status in ("Assigned", "In Progress") and not contractor:
            return False, "Choose a contractor for this status."
        new_contractor = contractor if status != "Pending" else None
        conn.execute(
            "UPDATE reports SET status = ?, contractor = ?, severity = ?, updated_at = ? WHERE id = ?",
            (status, new_contractor, severity, now_string(), report_id))
        if status != row["status"] or new_contractor != row["contractor"]:
            note = f"Assigned to {new_contractor}" if new_contractor else "Unassigned"
            log_status(conn, report_id, row["status"], status, "admin", note)
    return True, "Ticket updated."


def complete_with_repair(report_id, actor, description, length, width, depth, cost,
                         after_image_path=None):
    """Atomically: repair record + finance expense + status Completed + audit log."""
    volume = float(length) * float(width) * float(depth)
    ts = now_string()
    with db() as conn:
        row = conn.execute("SELECT status, contractor FROM reports WHERE id = ?",
                           (report_id,)).fetchone()
        if row is None:
            return False, "Report not found."
        if row["status"] == "Completed":
            return False, "This ticket is already completed."
        conn.execute("""
            INSERT INTO repairs (id, report_id, repair_description, repair_cost, completed_at,
                length_m, width_m, depth_m, volume_m3, after_image_path, contractor)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (make_id("REP"), report_id, description, float(cost), ts, length, width, depth,
              volume, after_image_path, row["contractor"] or actor))
        conn.execute(
            "INSERT INTO finance (id, description, amount, entry_type, created_at) "
            "VALUES (?, ?, ?, 'Expense', ?)",
            (make_id("FIN"), f"Repair completed: {report_id}", float(cost), ts))
        conn.execute(
            "UPDATE reports SET status = 'Completed', contractor = COALESCE(contractor, ?), "
            "updated_at = ? WHERE id = ?", (actor, ts, report_id))
        log_status(conn, report_id, row["status"], "Completed", actor,
                   f"Repair logged: {volume:.3f} m3, Rs {float(cost):,.0f}", ts)
    return True, f"Repair recorded ({volume:.3f} m³). Ticket completed."


def get_metrics():
    with db() as conn:
        def count(where=""):
            return conn.execute(f"SELECT COUNT(*) FROM reports {where}").fetchone()[0]
        return {
            "total": count(),
            "pending": count("WHERE status = 'Pending'"),
            "active": count("WHERE status IN ('Assigned', 'In Progress')"),
            "completed": count("WHERE status = 'Completed'"),
            "repairs": conn.execute("SELECT COUNT(*) FROM repairs").fetchone()[0],
            "expenses": conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM finance WHERE entry_type = 'Expense'"
            ).fetchone()[0],
        }


# =========================================================
# PRIORITISATION (explainable score)
# =========================================================

def priority_label(score):
    if score >= 65:
        return "🔴 Critical"
    if score >= 45:
        return "🟠 High"
    if score >= 30:
        return "🟡 Medium"
    return "🟢 Low"


def add_priority(reports):
    """score = 0.50*severity + 0.20*age(30d cap) + 0.15*citizen confirmations(10 cap) + 0.15*nearby road risk"""
    reports = reports.copy()
    if reports.empty:
        reports["priority_score"] = pd.Series(dtype=float)
        reports["priority"] = pd.Series(dtype=str)
        return reports
    roads = query_df("SELECT latitude, longitude, risk_level FROM roads")
    now = datetime.now()
    scores, labels = [], []
    for r in reports.itertuples():
        if r.status == "Completed":
            scores.append(0.0)
            labels.append("✅ Done")
            continue
        severity = 3 if pd.isna(r.severity) else int(r.severity)
        sev_part = (severity - 1) / 4 * 100
        try:
            age_days = (now - datetime.fromisoformat(r.created_at)).total_seconds() / 86400
        except (ValueError, TypeError):
            age_days = 0
        age_part = min(max(age_days, 0), 30) / 30 * 100
        conf = 0 if pd.isna(r.confirmations) else int(r.confirmations)
        conf_part = min(conf, 10) / 10 * 100
        risk_part = 50
        if pd.notna(r.latitude) and pd.notna(r.longitude) and not roads.empty:
            nearest = min(
                roads.itertuples(),
                key=lambda rd: haversine_m(r.latitude, r.longitude, rd.latitude, rd.longitude))
            if haversine_m(r.latitude, r.longitude, nearest.latitude, nearest.longitude) <= 1000:
                risk_part = RISK_POINTS.get(nearest.risk_level, 50)
        score = 0.50 * sev_part + 0.20 * age_part + 0.15 * conf_part + 0.15 * risk_part
        scores.append(round(score, 1))
        labels.append(priority_label(score))
    reports["priority_score"] = scores
    reports["priority"] = labels
    return reports


def load_reports_with_priority():
    df = add_priority(query_df("SELECT * FROM reports"))
    if df.empty:
        return df
    return df.sort_values(["priority_score", "created_at"], ascending=[False, True])


# =========================================================
# ENVIRONMENTAL IMPACT
# =========================================================

def get_env_assumptions():
    values = dict(ENV_DEFAULTS)
    with db() as conn:
        for row in conn.execute("SELECT key, value FROM settings"):
            if row["key"] in values:
                try:
                    values[row["key"]] = float(row["value"])
                except ValueError:
                    pass
    return values


def save_env_assumptions(values):
    with db() as conn:
        for key, value in values.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def env_impact(volume_m3, a):
    """Material and CO2e for a patch, plus the deferred-repair scenario (extra material avoided)."""
    mix_t = volume_m3 * a["mix_density_t_m3"]
    bitumen_kg = mix_t * 1000 * a["bitumen_fraction"]
    aggregate_t = mix_t * (1 - a["bitumen_fraction"])
    co2e_kg = mix_t * a["co2e_kg_per_t_mix"]
    extra = max(a["escalation_factor"], 1.0) - 1.0
    return {
        "mix_t": mix_t, "bitumen_kg": bitumen_kg, "aggregate_t": aggregate_t, "co2e_kg": co2e_kg,
        "avoided_bitumen_kg": bitumen_kg * extra,
        "avoided_aggregate_t": aggregate_t * extra,
        "avoided_co2e_kg": co2e_kg * extra,
    }


def impact_ledger():
    a = get_env_assumptions()
    df = query_df("""
        SELECT rp.id AS repair_id, rp.report_id, rp.repair_cost, rp.completed_at,
               rp.volume_m3, r.created_at, r.issue_type
        FROM repairs rp JOIN reports r ON r.id = rp.report_id
        ORDER BY rp.completed_at DESC
    """)
    totals = {"repairs": len(df), "measured": 0, "volume_m3": 0.0, "bitumen_kg": 0.0,
              "aggregate_t": 0.0, "co2e_kg": 0.0, "avoided_bitumen_kg": 0.0,
              "avoided_co2e_kg": 0.0, "median_days": None}
    if df.empty:
        return df, totals, a
    created = pd.to_datetime(df["created_at"], errors="coerce")
    completed = pd.to_datetime(df["completed_at"], errors="coerce")
    df["days_to_repair"] = ((completed - created).dt.total_seconds() / 86400).round(1)
    totals["median_days"] = df["days_to_repair"].median()
    measured = df["volume_m3"].notna() & (df["volume_m3"] > 0)
    totals["measured"] = int(measured.sum())
    for col in ("bitumen_kg", "aggregate_t", "co2e_kg", "avoided_bitumen_kg", "avoided_co2e_kg"):
        df[col] = float("nan")
    for idx in df.index[measured]:
        impact = env_impact(float(df.at[idx, "volume_m3"]), a)
        for col in ("bitumen_kg", "aggregate_t", "co2e_kg", "avoided_bitumen_kg", "avoided_co2e_kg"):
            df.at[idx, col] = impact[col]
    totals["volume_m3"] = float(df.loc[measured, "volume_m3"].sum())
    for col in ("bitumen_kg", "aggregate_t", "co2e_kg", "avoided_bitumen_kg", "avoided_co2e_kg"):
        totals[col] = float(df[col].sum(skipna=True))
    return df, totals, a


def impact_tiles(totals):
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Repairs with measured volume", f"{totals['measured']} / {totals['repairs']}")
    c2.metric("Patch volume", f"{totals['volume_m3']:.2f} m³")
    c3.metric("Bitumen used (est.)", f"{totals['bitumen_kg']:,.0f} kg")
    c4.metric("Embodied CO₂e of repairs (est.)", f"{totals['co2e_kg']:,.0f} kg")
    d1, d2, d3 = st.columns(3)
    d1.metric("Bitumen avoided by early repair (scenario)", f"{totals['avoided_bitumen_kg']:,.0f} kg")
    d2.metric("CO₂e avoided by early repair (scenario)", f"{totals['avoided_co2e_kg']:,.0f} kg")
    median = totals["median_days"]
    d3.metric("Median time to repair", "n/a" if median is None or pd.isna(median) else f"{median:.1f} days")


def assumptions_note(a):
    st.caption(
        f"Method: volume = L × W × D; mix mass = volume × {a['mix_density_t_m3']} t/m³; "
        f"bitumen = {a['bitumen_fraction']:.1%} of mix; embodied CO₂e = {a['co2e_kg_per_t_mix']:g} kg per tonne of mix. "
        f"'Avoided' is a scenario: if the defect were left until failure, repair volume is assumed to be "
        f"{a['escalation_factor']:g}× larger. These are planning assumptions, not measurements."
    )


# =========================================================
# MAP HELPERS
# =========================================================

def build_map_frame(include_reports=True):
    parts = []
    roads = query_df("SELECT latitude AS lat, longitude AS lon, risk_level FROM roads")
    if not roads.empty:
        roads["color"] = roads["risk_level"].map(RISK_COLORS).fillna("#888888")
        roads["size"] = 160
        parts.append(roads[["lat", "lon", "color", "size"]])
    if include_reports:
        reps = query_df(
            "SELECT latitude AS lat, longitude AS lon FROM reports "
            "WHERE latitude IS NOT NULL AND longitude IS NOT NULL AND status != 'Completed'")
        if not reps.empty:
            reps["color"] = "#4aa3ff"
            reps["size"] = 50
            parts.append(reps)
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def draw_map(frame):
    if frame.empty:
        st.info("Nothing to show on the map yet.")
        return
    try:
        st.map(frame, latitude="lat", longitude="lon", color="color", size="size")
    except Exception:
        st.map(frame[["lat", "lon"]])
    st.caption("Large dots: road assets (green = healthy, amber = watch, red = high risk). "
               "Small blue dots: open citizen/AI reports.")


# =========================================================
# OPTIONAL YOLO MODEL
# =========================================================

def get_model_path():
    env_path = os.getenv("ROADX_MODEL_PATH")
    if env_path:
        return env_path.strip()
    try:
        secret_val = st.secrets.get("ROADX_MODEL_PATH", "")
        if secret_val:
            return str(secret_val).strip()
    except Exception:
        pass
    default = MODEL_DIR / "best.pt"
    return str(default) if default.is_file() else ""


def resolve_model_path(raw_path):
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if candidate.is_file():
        return candidate
    from_base = BASE_DIR / raw_path
    return from_base if from_base.is_file() else candidate


@st.cache_resource
def load_yolo_model(model_path):
    if not YOLO_AVAILABLE:
        return None, "Ultralytics is not installed."
    resolved = resolve_model_path(model_path)
    if resolved is None or not resolved.is_file():
        return None, f"Model file not found at '{model_path}'."
    try:
        return YOLO(str(resolved)), None
    except Exception as error:
        return None, f"Failed to load model '{resolved.name}': {error}"


def normalize_issue(class_name):
    """Map model class names (incl. RDD2022 codes) to the app's issue categories."""
    name = str(class_name).lower()
    if "pothole" in name or name == "d40":
        return "Pothole"
    if "crack" in name or name in ("d00", "d10", "d20"):
        return "Road cracking"
    return "Other"


def run_detection(image_path, conf_threshold=0.15):
    """Returns (detections, annotated_rgb_array, error)."""
    model_path = get_model_path()
    if not IMAGE_TOOLS_AVAILABLE:
        return None, None, "Pillow and NumPy are required."
    if not YOLO_AVAILABLE:
        return None, None, "Ultralytics is not installed."
    if not model_path:
        return None, None, "No trained YOLO model path is configured."
    model, load_error = load_yolo_model(model_path)
    if load_error or model is None:
        return None, None, load_error or "The configured model could not be loaded."
    try:
        results = model(image_path, conf=conf_threshold, verbose=False)
        detections, annotated = [], None
        for result in results:
            names = result.names or {}
            if annotated is None:
                annotated = np.ascontiguousarray(result.plot()[:, :, ::-1])
            if result.boxes is None:
                continue
            for box in result.boxes:
                class_id = int(box.cls[0].item())
                label = str(names.get(class_id, class_id))
                detections.append({
                    "class": label,
                    "issue_type": normalize_issue(label),
                    "confidence": float(box.conf[0].item()),
                })
        return detections, annotated, None
    except Exception as error:
        return None, None, f"Detection failed: {error}"


# =========================================================
# SHARED UI COMPONENTS
# =========================================================

def ticket_card(row):
    left, right = st.columns([3, 2])
    with left:
        st.markdown(f"**{md_escape(row['location'])}**")
        severity = 3 if pd.isna(row.get("severity")) else int(row["severity"])
        confirmations = 0 if pd.isna(row.get("confirmations")) else int(row["confirmations"])
        st.write(f"{row['issue_type']} · severity {severity}/5 · priority "
                 f"{row.get('priority', '-')} · {confirmations} citizen confirmation(s)")
        if row.get("description"):
            st.write(md_escape(row["description"]))
        if pd.notna(row.get("latitude")) and pd.notna(row.get("longitude")):
            st.markdown(f"[Open location in Google Maps]"
                        f"(https://www.google.com/maps?q={row['latitude']},{row['longitude']})")
        st.caption(f"{row['id']} · reported {row['created_at']} · status {row['status']}"
                   + (f" · {row['contractor']}" if row.get("contractor") else ""))
    with right:
        show_stored_image(row.get("image_path"), caption="Reported photo")


def history_table(report_id):
    log = query_df(
        "SELECT changed_at AS time, new_status AS status, actor, note FROM status_log "
        "WHERE report_id = ? ORDER BY changed_at, id", (report_id,))
    if log.empty:
        st.caption("No history recorded for this ticket.")
    else:
        show_table(log)


def repair_form(report_id, actor, key_prefix):
    st.markdown("#### Record completed repair")
    st.caption("Saving this marks the ticket Completed, logs the expense, and records the patch "
               "volume used for the environmental ledger.")
    with st.form(f"{key_prefix}_repair_{report_id}"):
        description = st.text_input("Repair work performed")
        c1, c2, c3 = st.columns(3)
        length = c1.number_input("Length (m)", min_value=0.1, value=1.0, step=0.1)
        width = c2.number_input("Width (m)", min_value=0.1, value=1.0, step=0.1)
        depth = c3.number_input("Depth (m)", min_value=0.01, value=0.05, step=0.01)
        cost = st.number_input("Total repair cost (₹)", min_value=0.0, value=0.0, step=100.0)
        after = st.file_uploader("After-repair photo (optional)", type=["jpg", "jpeg", "png", "webp"],
                                 key=f"{key_prefix}_after_{report_id}")
        submitted = st.form_submit_button("Mark completed and save record")
    if submitted:
        if not description.strip():
            st.error("Enter a description of the repair work.")
            return
        if cost <= 0:
            st.error("Enter the repair cost.")
            return
        after_path = save_uploaded_image(after) if after is not None else None
        if after is not None and not after_path:
            return
        ok, message = complete_with_repair(
            report_id, actor, description.strip(), length, width, depth, cost, after_path)
        if ok:
            set_flash(message)
            st.rerun()
        else:
            st.error(message)


# =========================================================
# PUBLIC WORKSPACE
# =========================================================

def public_report():
    show_flash()
    st.subheader("Report a road hazard")
    metrics = get_metrics()
    c1, c2, c3 = st.columns(3)
    c1.metric("Reports submitted", metrics["total"])
    c2.metric("Being fixed", metrics["active"])
    c3.metric("Fixed", metrics["completed"])

    nonce = st.session_state.setdefault("report_nonce", 0)

    uploaded = st.file_uploader(
        "Photo of the damage (optional, JPG/PNG/WEBP)",
        type=["jpg", "jpeg", "png", "webp"], key=f"rp_upload_{nonce}")
    exif_lat = exif_lon = None
    photo_key = "none"
    if uploaded is not None:
        data = uploaded.getvalue()
        photo_key = hashlib.sha256(data).hexdigest()[:8]
        gps = extract_gps(data)
        if gps:
            exif_lat, exif_lon = gps
            st.success("Location detected from the photo's GPS data. Check it below.")
        else:
            st.caption("This photo has no GPS data (many apps strip it). Enter the location below.")

    with st.form(f"public_report_form_{nonce}"):
        location = st.text_input("Road or location name", key=f"rp_loc_{nonce}",
                                 placeholder="Example: Main road near the bus stop", max_chars=150)
        c1, c2 = st.columns(2)
        issue_type = c1.selectbox("Type of issue", ISSUE_TYPES, key=f"rp_issue_{nonce}")
        severity = c2.select_slider("How severe is it?", options=[1, 2, 3, 4, 5], value=3,
                                    format_func=lambda x: SEVERITY_LABELS[x], key=f"rp_sev_{nonce}")
        description = st.text_area("Additional details", key=f"rp_desc_{nonce}", max_chars=500,
                                   placeholder="Describe the issue and where exactly it is...")
        c1, c2 = st.columns(2)
        latitude = c1.number_input("Latitude (optional)", min_value=-90.0, max_value=90.0,
                                   value=float(exif_lat or 0.0), format="%.6f",
                                   key=f"rp_lat_{nonce}_{photo_key}")
        longitude = c2.number_input("Longitude (optional)", min_value=-180.0, max_value=180.0,
                                    value=float(exif_lon or 0.0), format="%.6f",
                                    key=f"rp_lon_{nonce}_{photo_key}")
        submitted = st.form_submit_button("Submit road report")

    if submitted:
        if len(location.strip()) < 3:
            st.error("Please enter a location (at least 3 characters).")
        elif (latitude == 0) != (longitude == 0):
            st.error("Enter both latitude and longitude, or leave both at 0.")
        else:
            image_path = save_uploaded_image(uploaded) if uploaded is not None else None
            if uploaded is None or image_path:
                lat = latitude if latitude != 0 else None
                lon = longitude if longitude != 0 else None
                payload = dict(location=location.strip(), issue_type=issue_type,
                               description=description.strip(), latitude=lat, longitude=lon,
                               image_path=image_path, source="Public", severity=severity)
                duplicates = find_duplicates(location, issue_type, lat, lon)
                if duplicates:
                    st.session_state["pending_report"] = {"payload": payload, "dups": duplicates}
                else:
                    report_id = create_report(**payload)
                    st.session_state["report_nonce"] = nonce + 1
                    set_flash(f"Report submitted. Your reference is **{report_id}** - use it on the "
                              f"'Track a report' page. It is pending verification.")
                    st.rerun()

    render_duplicate_prompt()

    st.divider()
    st.markdown("### Recent community reports")
    recent = query_df("""
        SELECT id, location, issue_type, status, COALESCE(confirmations, 0) AS confirmations, created_at
        FROM reports ORDER BY created_at DESC LIMIT 10
    """)
    if recent.empty:
        st.info("No reports have been submitted yet.")
    else:
        show_table(recent)


def render_duplicate_prompt():
    pending = st.session_state.get("pending_report")
    if not pending:
        return
    st.warning("Similar open reports already exist here. Confirming an existing report helps "
               "prioritise it and avoids duplicates.")
    show_table(pd.DataFrame(pending["dups"])[["id", "location", "issue_type", "status"]])
    labels = {d["id"]: f"{d['id']} - {d['location']}" for d in pending["dups"]}
    chosen = st.selectbox("This is the same problem as:", list(labels), format_func=labels.get,
                          key="dup_choice")
    c1, c2, c3 = st.columns(3)
    nonce = st.session_state.get("report_nonce", 0)
    if c1.button("Confirm existing report"):
        confirmed = st.session_state.setdefault("confirmed_ids", set())
        if chosen in confirmed:
            set_flash("You have already confirmed that report.", "info")
        else:
            confirm_report(chosen)
            confirmed.add(chosen)
            set_flash(f"Thanks - you confirmed {chosen}.")
        st.session_state.pop("pending_report", None)
        st.session_state["report_nonce"] = nonce + 1
        st.rerun()
    if c2.button("Submit as a new report"):
        report_id = create_report(**pending["payload"])
        st.session_state.pop("pending_report", None)
        st.session_state["report_nonce"] = nonce + 1
        set_flash(f"Report submitted. Your reference is **{report_id}**.")
        st.rerun()
    if c3.button("Cancel"):
        st.session_state.pop("pending_report", None)
        st.rerun()


def public_track():
    st.subheader("Track a report")
    ref = st.text_input("Reference ID", placeholder="RX-XXXXXXXXXX", max_chars=30).strip().upper()
    if not ref:
        st.caption("Enter the reference you received after submitting a report.")
        return
    df = query_df("SELECT * FROM reports WHERE id = ?", (ref,))
    if df.empty:
        st.warning("No report found with that reference.")
        return
    row = df.iloc[0]
    st.progress((STATUSES.index(row["status"]) + 1) / len(STATUSES),
                text=f"Status: {row['status']}")
    left, right = st.columns([3, 2])
    with left:
        st.markdown(f"**{md_escape(row['location'])}**")
        st.write(f"{row['issue_type']} · reported {row['created_at']}")
        if row["contractor"]:
            st.write(f"Assigned team: {row['contractor']}")
        if row["description"]:
            st.write(md_escape(row["description"]))
        history_table(ref)
    with right:
        show_stored_image(row["image_path"], caption="Reported photo")
        repair = query_df("SELECT after_image_path FROM repairs WHERE report_id = ?", (ref,))
        if not repair.empty:
            show_stored_image(repair.iloc[0]["after_image_path"], caption="After repair")


def public_map():
    st.subheader("Live map and community updates")
    draw_map(build_map_frame())
    st.markdown("### All reports")
    reports = query_df("""
        SELECT id, location, issue_type, status, contractor, COALESCE(confirmations, 0) AS confirmations,
               updated_at FROM reports ORDER BY updated_at DESC
    """)
    if reports.empty:
        st.info("There are currently no community updates.")
        return
    c1, c2, c3 = st.columns(3)
    status_f = c1.selectbox("Status", ["All"] + STATUSES, key="pub_status_f")
    issue_f = c2.selectbox("Issue type", ["All"] + ISSUE_TYPES, key="pub_issue_f")
    search = c3.text_input("Search location", key="pub_search")
    if status_f != "All":
        reports = reports[reports["status"] == status_f]
    if issue_f != "All":
        reports = reports[reports["issue_type"] == issue_f]
    if search.strip():
        reports = reports[reports["location"].str.contains(search.strip(), case=False, regex=False)]
    show_table(reports)


def public_impact():
    st.subheader("Environmental impact")
    st.write(
        "Fixing small defects early uses less bitumen and aggregate than rebuilding a failed "
        "road section, and shorter repair times mean less disruption for traffic. These figures "
        "are computed from the patch volumes contractors record on completed repairs.")
    _, totals, assumptions = impact_ledger()
    if totals["repairs"] == 0:
        st.info("No repairs have been recorded yet.")
        return
    impact_tiles(totals)
    assumptions_note(assumptions)


# =========================================================
# CONTRACTOR WORKSPACE
# =========================================================

def contractor_login():
    st.subheader("Contractor sign-in")
    wait = lockout_remaining("contractor")
    if wait:
        st.error(f"Too many failed attempts. Try again in {wait}s.")
        return
    with st.form("contractor_login_form"):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        ok = st.form_submit_button("Sign in")
    st.caption("Accounts are created by the administrator (Admin → Admin tools → Contractors).")
    if ok:
        with db() as conn:
            row = conn.execute("SELECT * FROM contractors WHERE username = ?",
                               (username.strip().lower(),)).fetchone()
        if row is not None:
            valid = verify_password(password, row["password_salt"], row["password_hash"]) and row["active"]
        else:
            verify_password(password, "00" * 16, "0" * 64)  # equalise timing
            valid = False
        if valid:
            clear_failures("contractor")
            st.session_state["contractor_user"] = row["username"]
            st.rerun()
        register_failure("contractor")
        st.error("Invalid username or password.")


def contractor_dashboard():
    user = st.session_state.get("contractor_user")
    if not user:
        contractor_login()
        return
    show_flash()
    st.subheader(f"Operations hub - {user}")
    reports = load_reports_with_priority()
    if reports.empty:
        st.info("No road reports are currently available.")
        return
    pool = reports[reports["status"] == "Pending"]
    mine = reports[(reports["contractor"] == user) & reports["status"].isin(["Assigned", "In Progress"])]
    done = reports[(reports["contractor"] == user) & (reports["status"] == "Completed")]
    c1, c2, c3 = st.columns(3)
    c1.metric("Open tickets available", len(pool))
    c2.metric("My active jobs", len(mine))
    c3.metric("My completed jobs", len(done))

    tab_claim, tab_jobs, tab_done = st.tabs(["Claim work", "My jobs", "Completed"])

    with tab_claim:
        if pool.empty:
            st.info("No pending tickets right now.")
        else:
            st.caption("Sorted by priority score (severity, age, citizen confirmations, nearby road risk).")
            show_table(pool[["id", "priority", "priority_score", "location", "issue_type",
                             "severity", "confirmations", "created_at"]])
            labels = dict(zip(pool["id"], pool["location"]))
            chosen = st.selectbox("Select ticket", list(labels),
                                  format_func=lambda i: f"{i} - {labels[i]}", key="claim_pick")
            ticket_card(pool[pool["id"] == chosen].iloc[0])
            if st.button("Claim this job", key="claim_btn"):
                ok, message = claim_ticket(chosen, user)
                set_flash(message, "success" if ok else "error")
                st.rerun()

    with tab_jobs:
        if mine.empty:
            st.info("You have no active jobs. Claim one from the 'Claim work' tab.")
        else:
            labels = dict(zip(mine["id"], mine["location"]))
            chosen = st.selectbox("Select job", list(labels),
                                  format_func=lambda i: f"{i} - {labels[i]}", key="job_pick")
            row = mine[mine["id"] == chosen].iloc[0]
            ticket_card(row)
            history_table(chosen)
            if row["status"] == "Assigned":
                c1, c2 = st.columns(2)
                if c1.button("Start work", key="start_btn"):
                    ok, message = set_status(chosen, "In Progress", user, note="Work started")
                    set_flash(message)
                    st.rerun()
                if c2.button("Release back to pool", key="release_btn"):
                    set_status(chosen, "Pending", user, clear_contractor=True, note="Released by contractor")
                    set_flash("Ticket released.")
                    st.rerun()
            else:
                repair_form(chosen, user, "ctr")

    with tab_done:
        if done.empty:
            st.info("No completed jobs yet.")
        else:
            history = query_df("""
                SELECT r.id, r.location, rp.repair_description, rp.volume_m3, rp.repair_cost, rp.completed_at
                FROM repairs rp JOIN reports r ON r.id = rp.report_id
                WHERE rp.contractor = ? ORDER BY rp.completed_at DESC""", (user,))
            show_table(history)


# =========================================================
# ADMIN: AUTH + PAGES
# =========================================================

def admin_login():
    st.subheader("Administrator sign-in")
    configured = get_admin_password()
    if not configured:
        st.error("Admin access is not configured. Set ROADX_ADMIN_PASSWORD as an environment "
                 "variable or in Streamlit secrets.")
        return False
    wait = lockout_remaining("admin")
    if wait:
        st.error(f"Too many failed attempts. Try again in {wait}s.")
        return False
    with st.form("admin_login_form"):
        password = st.text_input("Administrator password", type="password")
        ok = st.form_submit_button("Sign in")
    if ok:
        if hmac.compare_digest(password.encode("utf-8"), configured.encode("utf-8")):
            clear_failures("admin")
            st.session_state["admin_authenticated"] = True
            st.rerun()
        register_failure("admin")
        st.error("Incorrect password.")
    return False


def admin_overview():
    st.subheader("Command overview")
    m = get_metrics()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Total reports", m["total"])
    c2.metric("Pending", m["pending"])
    c3.metric("Active", m["active"])
    c4.metric("Completed", m["completed"])

    ledger, totals, assumptions = impact_ledger()
    c1, c2, c3 = st.columns(3)
    c1.metric("Recorded repairs", m["repairs"])
    c2.metric("Recorded expenses", f"₹{m['expenses']:,.2f}")
    c3.metric("Average cost per repair", f"₹{m['expenses'] / m['repairs']:,.0f}" if m["repairs"] else "n/a")

    reports = load_reports_with_priority()
    if reports.empty:
        st.info("No report data is available. Load demo data from Admin tools to preview the dashboard.")
        return

    st.divider()
    left, right = st.columns(2)
    with left:
        st.markdown("### Status distribution")
        st.bar_chart(reports["status"].value_counts().reindex(STATUSES, fill_value=0))
    with right:
        st.markdown("### Issue types")
        st.bar_chart(reports["issue_type"].value_counts())

    st.markdown("### Reports over time")
    per_day = pd.to_datetime(reports["created_at"], errors="coerce").dt.date.value_counts().sort_index()
    st.bar_chart(per_day)

    st.markdown("### Priority queue (open tickets)")
    queue = reports[reports["status"] != "Completed"].head(5)
    if queue.empty:
        st.success("No open tickets.")
    else:
        show_table(queue[["id", "priority", "priority_score", "location", "issue_type",
                          "severity", "confirmations", "status", "created_at"]])
        st.caption("Score = 50% severity + 20% age (30-day cap) + 15% citizen confirmations "
                   "(10 cap) + 15% risk of the nearest road asset within 1 km.")

    st.markdown("### Environmental ledger")
    impact_tiles(totals)
    assumptions_note(assumptions)


def admin_reports():
    show_flash()
    st.subheader("Report management")
    reports = load_reports_with_priority()
    if reports.empty:
        st.info("No reports have been submitted.")
        return
    c1, c2, c3 = st.columns(3)
    status_f = c1.selectbox("Status", ["All"] + STATUSES, key="adm_status_f")
    issue_f = c2.selectbox("Issue type", ["All"] + sorted(reports["issue_type"].unique()), key="adm_issue_f")
    source_f = c3.selectbox("Source", ["All", "Public", "AI inspection"], key="adm_source_f")
    view = reports
    if status_f != "All":
        view = view[view["status"] == status_f]
    if issue_f != "All":
        view = view[view["issue_type"] == issue_f]
    if source_f != "All":
        view = view[view["source"] == source_f]
    show_table(view[["id", "priority", "priority_score", "location", "issue_type", "severity",
                     "confirmations", "source", "status", "contractor", "created_at"]])
    if view.empty:
        return

    st.divider()
    st.markdown("### Inspect and manage a report")
    labels = dict(zip(view["id"], view["location"]))
    rid = st.selectbox("Choose report", list(labels), format_func=lambda i: f"{i} - {labels[i]}",
                       key="adm_report_pick")
    row = view[view["id"] == rid].iloc[0]
    ticket_card(row)
    if pd.notna(row["confidence"]):
        st.write(f"**Model confidence:** {row['confidence']:.1%} (AI detections need human verification)")
    if pd.notna(row.get("est_cost")):
        st.write(f"**Estimated cost:** ₹{row['est_cost']:,.0f}")
    repair = query_df("SELECT * FROM repairs WHERE report_id = ?", (rid,))
    if not repair.empty:
        rp = repair.iloc[0]
        st.write(f"**Repair:** {rp['repair_description']} · ₹{rp['repair_cost']:,.0f}"
                 + (f" · {rp['volume_m3']:.3f} m³" if pd.notna(rp["volume_m3"]) else ""))
        show_stored_image(rp["after_image_path"], caption="After repair")
    history_table(rid)

    if row["status"] == "Completed":
        if st.button("Reopen ticket (keeps repair and expense records)", key="reopen_btn"):
            set_status(rid, "Pending", "admin", clear_contractor=True, note="Reopened by admin")
            set_flash("Ticket reopened.")
            st.rerun()
        return

    contractors = active_contractors()
    if row["contractor"] and row["contractor"] not in contractors:
        contractors = contractors + [row["contractor"]]
    options = ["(unassigned)"] + contractors
    with st.form(f"admin_ticket_form_{rid}"):
        c1, c2, c3 = st.columns(3)
        status = c1.selectbox("Status", STATUSES[:3], index=STATUSES[:3].index(row["status"]))
        current = row["contractor"] if row["contractor"] in options else "(unassigned)"
        contractor = c2.selectbox("Contractor", options, index=options.index(current))
        severity = c3.select_slider("Severity", options=[1, 2, 3, 4, 5],
                                    value=3 if pd.isna(row["severity"]) else int(row["severity"]),
                                    format_func=lambda x: SEVERITY_LABELS[x])
        save = st.form_submit_button("Update ticket")
    if save:
        ok, message = admin_update_ticket(
            rid, status, None if contractor == "(unassigned)" else contractor, severity)
        set_flash(message, "success" if ok else "error")
        st.rerun()
    with st.expander("Record repair and complete this ticket"):
        repair_form(rid, "admin", "adm")


def vision_lab():
    show_flash()
    st.subheader("ROADX Vision Lab")
    st.write("Upload a road image to inspect it with a trained YOLO model. AI detections are "
             "suggestions and always need human verification before work is scheduled.")
    model_path = get_model_path()
    if not YOLO_AVAILABLE:
        st.warning("Ultralytics is not installed. Run `pip install ultralytics` to enable detection.")
    elif not model_path:
        st.warning("No trained model configured. Set ROADX_MODEL_PATH or place weights at models/best.pt.")
    else:
        resolved = resolve_model_path(model_path)
        if resolved and resolved.is_file():
            st.success(f"Model file ready: `{resolved.name}`")
        else:
            st.warning(f"Configured model path (`{model_path}`) was not found.")

    conf = st.slider("Confidence threshold", 0.05, 0.90, 0.15, 0.05, key="vision_conf")
    uploaded = st.file_uploader("Upload road image", type=["jpg", "jpeg", "png", "webp"],
                                key="vision_upload")
    if uploaded is None:
        st.session_state.pop("vision_result", None)
        return
    key = hashlib.sha256(uploaded.getvalue()).hexdigest()
    image_path = save_uploaded_image(uploaded)
    if not image_path:
        return
    show_stored_image(image_path, caption="Uploaded road image")

    if st.button("Run AI inspection", key="vision_run"):
        with st.spinner("Inspecting image..."):
            detections, annotated, error = run_detection(str(BASE_DIR / image_path), conf)
        st.session_state["vision_result"] = (
            {"key": key, "error": error} if error else
            {"key": key, "detections": detections, "annotated": annotated, "image_path": image_path})

    result = st.session_state.get("vision_result")
    if not result or result["key"] != key:
        return
    if result.get("error"):
        st.error(result["error"])
        return
    detections = result["detections"]
    if not detections:
        st.info("No detections at this confidence threshold. Try lowering the slider.")
        return

    st.success(f"Model returned {len(detections)} detection(s).")
    if result["annotated"] is not None:
        show_image(result["annotated"], caption="Detections", channels="RGB")
    table = pd.DataFrame(detections).sort_values("confidence", ascending=False)
    show_table(table)
    best = table.iloc[0]
    summary = ", ".join(f"{n} × {c}" for c, n in table["class"].value_counts().items())

    st.markdown("### Create a ticket from this inspection")
    with st.form("vision_ticket_form"):
        location = st.text_input("Inspection location")
        severity = st.select_slider("Severity (your judgement)", options=[1, 2, 3, 4, 5], value=3,
                                    format_func=lambda x: SEVERITY_LABELS[x])
        submit = st.form_submit_button("Create inspection ticket")
    if submit:
        if len(location.strip()) < 3:
            st.error("Enter the inspection location.")
        else:
            report_id = create_report(
                location=location.strip(), issue_type=best["issue_type"],
                description=f"Created from ROADX Vision Lab ({summary}). AI detection requires human verification.",
                image_path=result["image_path"], source="AI inspection",
                confidence=float(best["confidence"]), severity=severity)
            st.session_state.pop("vision_result", None)
            set_flash(f"Ticket created: {report_id}")
            st.rerun()


def road_network():
    show_flash()
    st.subheader("Road network health")
    roads = query_df("SELECT * FROM roads ORDER BY health_score")
    st.caption("Seed roads are illustrative sample zones. Add verified road assets below.")
    draw_map(build_map_frame())
    show_table(roads)

    st.divider()
    left, right = st.columns(2)
    with left:
        st.markdown("### Update health assessment")
        road_id = st.selectbox("Road asset", roads["id"].tolist(), key="road_pick")
        road = roads[roads["id"] == road_id].iloc[0]
        with st.form(f"assess_{road_id}"):
            health = st.slider("Health score", 0, 100, int(road["health_score"]))
            st.caption("Risk: below 40 = High, 40-69 = Medium, 70+ = Low.")
            save = st.form_submit_button("Save assessment")
        if save:
            with db() as conn:
                conn.execute("UPDATE roads SET health_score = ?, risk_level = ?, last_inspected = ? "
                             "WHERE id = ?", (health, risk_from_health(health), now_string(), road_id))
                conn.execute("INSERT INTO road_health_log (road_id, health_score, logged_at) "
                             "VALUES (?, ?, ?)", (road_id, health, now_string()))
            set_flash(f"Assessment saved. Risk is now {risk_from_health(health)}.")
            st.rerun()
    with right:
        st.markdown("### Add a road asset")
        with st.form("add_road"):
            name = st.text_input("Road name")
            c1, c2 = st.columns(2)
            lat = c1.number_input("Latitude", -90.0, 90.0, 8.5241, format="%.6f")
            lon = c2.number_input("Longitude", -180.0, 180.0, 76.9366, format="%.6f")
            score = st.slider("Initial health score", 0, 100, 70)
            add = st.form_submit_button("Add road")
        if add:
            if len(name.strip()) < 3:
                st.error("Enter a road name.")
            else:
                numbers = [int(r[1:]) for r in roads["id"] if r[1:].isdigit()]
                new_id = f"R{(max(numbers) if numbers else 0) + 1:03d}"
                ts = now_string()
                with db() as conn:
                    conn.execute("INSERT INTO roads VALUES (?, ?, ?, ?, ?, ?, ?)",
                                 (new_id, name.strip(), lat, lon, score, risk_from_health(score), ts))
                    conn.execute("INSERT INTO road_health_log (road_id, health_score, logged_at) "
                                 "VALUES (?, ?, ?)", (new_id, score, ts))
                set_flash(f"Road {new_id} added.")
                st.rerun()

    history = query_df("SELECT logged_at, health_score FROM road_health_log WHERE road_id = ? "
                       "ORDER BY logged_at", (road_id,))
    if len(history) > 1:
        st.markdown(f"### Health trend - {road['name']}")
        history["logged_at"] = pd.to_datetime(history["logged_at"])
        st.line_chart(history.set_index("logged_at")["health_score"])


def cost_and_impact():
    show_flash()
    st.subheader("Cost and environmental impact")
    tab_est, tab_ledger, tab_assume = st.tabs(["Repair estimator", "Sustainability ledger", "Assumptions"])
    assumptions = get_env_assumptions()

    with tab_est:
        st.write("Estimate cost and material impact from transparent dimensions and editable rates. "
                 "These are planning assumptions, not supplier quotations.")
        c1, c2 = st.columns(2)
        length = c1.number_input("Repair length (m)", 0.1, value=2.0, step=0.5)
        width = c1.number_input("Repair width (m)", 0.1, value=1.0, step=0.1)
        depth = c1.number_input("Repair depth (m)", 0.01, value=0.05, step=0.01)
        material_rate = c2.number_input("Material rate (₹ per m³)", 0.0, value=8000.0, step=500.0)
        labour = c2.number_input("Labour and equipment (₹)", 0.0, value=1500.0, step=100.0)
        contingency = c2.slider("Contingency (%)", 0, 30, 10)

        volume = length * width * depth
        material_cost = volume * material_rate
        subtotal = material_cost + labour
        total = subtotal * (1 + contingency / 100)
        impact = env_impact(volume, assumptions)

        st.divider()
        m1, m2, m3 = st.columns(3)
        m1.metric("Repair volume", f"{volume:.3f} m³")
        m2.metric("Material cost", f"₹{material_cost:,.2f}")
        m3.metric("Estimated total", f"₹{total:,.2f}")
        e1, e2, e3, e4 = st.columns(4)
        e1.metric("Bitumen", f"{impact['bitumen_kg']:,.1f} kg")
        e2.metric("Aggregate", f"{impact['aggregate_t']:,.2f} t")
        e3.metric("Embodied CO₂e", f"{impact['co2e_kg']:,.1f} kg")
        e4.metric("CO₂e avoided if fixed early", f"{impact['avoided_co2e_kg']:,.1f} kg")
        assumptions_note(assumptions)

        open_reports = query_df("SELECT id, location FROM reports WHERE status != 'Completed' ORDER BY created_at DESC")
        if not open_reports.empty:
            labels = dict(zip(open_reports["id"], open_reports["location"]))
            target = st.selectbox("Attach this estimate to a ticket", list(labels),
                                  format_func=lambda i: f"{i} - {labels[i]}", key="est_target")
            if st.button("Attach estimate", key="est_attach"):
                with db() as conn:
                    conn.execute("UPDATE reports SET est_cost = ?, updated_at = ? WHERE id = ?",
                                 (round(total, 2), now_string(), target))
                st.success(f"Estimate of ₹{total:,.0f} attached to {target}.")

    with tab_ledger:
        ledger, totals, _ = impact_ledger()
        if ledger.empty:
            st.info("No repairs recorded yet. Complete a ticket with the repair form, or load demo data.")
        else:
            impact_tiles(totals)
            assumptions_note(assumptions)
            show_table(ledger[["repair_id", "report_id", "issue_type", "volume_m3", "bitumen_kg",
                               "co2e_kg", "avoided_co2e_kg", "days_to_repair", "repair_cost"]].round(2))
            if totals["measured"] < totals["repairs"]:
                st.caption("Repairs without recorded dimensions (older records) are excluded from material totals.")

    with tab_assume:
        st.write("Replace these placeholders with values you can cite (for example from an "
                 "emissions database or your state PWD specifications). They apply to every view.")
        with st.form("assumptions_form"):
            new_values = {}
            for key, (label, lo, hi, step) in ENV_FIELDS.items():
                new_values[key] = st.number_input(label, lo, hi, float(assumptions[key]), step)
            save = st.form_submit_button("Save assumptions")
        if save:
            save_env_assumptions(new_values)
            set_flash("Assumptions saved.")
            st.rerun()


# =========================================================
# DEMO DATA
# =========================================================

# code, location, issue, severity, confirmations, status, days_ago, lat, lon, (dims, cost, days_to_fix)
DEMO_ROWS = [
    ("01", "Main Road, near Zone A bus stop", "Pothole", 4, 5, "Completed", 24, 8.5243, 76.9370, ((1.2, 0.8, 0.06), 5200, 3)),
    ("02", "Highway shoulder, Zone B", "Road cracking", 3, 2, "Completed", 19, 8.5076, 76.9528, ((3.0, 0.4, 0.04), 6900, 5)),
    ("03", "Junction C, east approach", "Pothole", 5, 9, "In Progress", 9, 8.5309, 76.9423, None),
    ("04", "Market Road, outside fish market", "Waterlogging", 4, 6, "Assigned", 7, 8.5398, 76.9503, None),
    ("05", "Residential Road D, bend near school", "Surface damage", 2, 1, "Pending", 3, 8.5162, 76.9292, None),
    ("06", "Junction C, west approach", "Broken road edge", 3, 3, "Pending", 6, 8.5312, 76.9416, None),
    ("07", "Main Road, Zone A flyover ramp", "Road cracking", 2, 0, "Completed", 30, 8.5239, 76.9361, ((2.0, 0.5, 0.04), 3800, 4)),
    ("08", "Market Road, near bus stand", "Pothole", 5, 8, "Pending", 11, 8.5405, 76.9497, None),
    ("09", "Highway, Zone B service lane", "Pothole", 3, 2, "Completed", 15, 8.5072, 76.9533, ((0.9, 0.9, 0.07), 4600, 2)),
    ("10", "Residential Road D, near park gate", "Other", 1, 0, "Pending", 1, 8.5158, 76.9287, None),
]


def load_demo_data():
    with db() as conn:
        if conn.execute("SELECT 1 FROM reports WHERE id LIKE ?", (DEMO_PREFIX + "%",)).fetchone():
            return False, "Demo data is already loaded."
        base = datetime.now()
        salt, digest = hash_password(DEMO_PASSWORD)
        conn.execute("INSERT OR IGNORE INTO contractors (username, password_salt, password_hash, "
                     "active, created_at) VALUES (?, ?, ?, 1, ?)",
                     (DEMO_CONTRACTOR, salt, digest, now_string()))
        for code, location, issue, sev, conf, status, days_ago, lat, lon, repair in DEMO_ROWS:
            rid = f"{DEMO_PREFIX}{code}"
            created = base - timedelta(days=days_ago)
            ts = lambda dt: dt.isoformat(timespec="seconds")
            contractor = None if status == "Pending" else DEMO_CONTRACTOR
            updated = created
            log = [(None, "Pending", "Public", "Report created", created)]
            if status != "Pending":
                updated = created + timedelta(hours=4)
                log.append(("Pending", "Assigned", DEMO_CONTRACTOR, "Claimed by contractor", updated))
            if status in ("In Progress", "Completed"):
                updated = created + timedelta(days=1)
                log.append(("Assigned", "In Progress", DEMO_CONTRACTOR, "Work started", updated))
            if repair:
                (length, width, depth), cost, fix_days = repair
                updated = created + timedelta(days=fix_days)
                log.append(("In Progress", "Completed", DEMO_CONTRACTOR,
                            f"Repair logged: {length * width * depth:.3f} m3, Rs {cost:,.0f}", updated))
            conn.execute("""INSERT INTO reports (id, location, issue_type, description, latitude, longitude,
                image_path, source, confidence, status, contractor, created_at, updated_at,
                severity, confirmations) VALUES (?, ?, ?, ?, ?, ?, NULL, 'Public', NULL, ?, ?, ?, ?, ?, ?)""",
                (rid, location, issue, "Demo record - illustrative data.", lat, lon, status,
                 contractor, ts(created), ts(updated), sev, conf))
            if repair:
                conn.execute("""INSERT INTO repairs (id, report_id, repair_description, repair_cost,
                    completed_at, length_m, width_m, depth_m, volume_m3, contractor)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (f"REP-DEMO-{code}", rid, "Cold-mix patch and compaction (demo record)", cost,
                     ts(updated), length, width, depth, length * width * depth, DEMO_CONTRACTOR))
                conn.execute("INSERT INTO finance (id, description, amount, entry_type, created_at) "
                             "VALUES (?, ?, ?, 'Expense', ?)",
                             (f"FIN-DEMO-{code}", f"Repair completed: {rid}", cost, ts(updated)))
            for old, new, actor, note, when in log:
                log_status(conn, rid, old, new, actor, note, ts(when))
    return True, (f"Demo data loaded. Demo contractor login: **{DEMO_CONTRACTOR}** / "
                  f"**{DEMO_PASSWORD}** (remove it with 'Clear demo data' before real use).")


def clear_demo_data():
    like = DEMO_PREFIX + "%"
    with db() as conn:
        conn.execute("DELETE FROM status_log WHERE report_id LIKE ?", (like,))
        conn.execute("DELETE FROM finance WHERE description LIKE ?", (f"%{DEMO_PREFIX}%",))
        conn.execute("DELETE FROM repairs WHERE report_id LIKE ?", (like,))
        conn.execute("DELETE FROM reports WHERE id LIKE ?", (like,))
        conn.execute("DELETE FROM contractors WHERE username = ?", (DEMO_CONTRACTOR,))
    return True, "Demo data removed."


def admin_tools():
    show_flash()
    st.subheader("Admin tools")
    tab_users, tab_demo, tab_export = st.tabs(["Contractors", "Demo data", "Export"])

    with tab_users:
        accounts = query_df("SELECT username, active, created_at FROM contractors ORDER BY username")
        if accounts.empty:
            st.info("No contractor accounts yet.")
        else:
            show_table(accounts)
        left, right = st.columns(2)
        with left:
            st.markdown("#### Create contractor")
            with st.form("create_contractor"):
                username = st.text_input("Username")
                password = st.text_input("Password (min 8 characters)", type="password")
                create = st.form_submit_button("Create account")
            if create:
                ok, message = create_contractor(username, password)
                set_flash(message, "success" if ok else "error")
                st.rerun()
        with right:
            if not accounts.empty:
                st.markdown("#### Manage account")
                with st.form("manage_contractor"):
                    target = st.selectbox("Account", accounts["username"].tolist())
                    new_password = st.text_input("New password (leave blank to keep)", type="password")
                    active = st.checkbox("Account active", value=True)
                    apply = st.form_submit_button("Apply")
                if apply:
                    with db() as conn:
                        conn.execute("UPDATE contractors SET active = ? WHERE username = ?",
                                     (1 if active else 0, target))
                        if new_password:
                            if len(new_password) < 8:
                                st.error("Password must be at least 8 characters.")
                            else:
                                salt, digest = hash_password(new_password)
                                conn.execute("UPDATE contractors SET password_salt = ?, password_hash = ? "
                                             "WHERE username = ?", (salt, digest, target))
                    set_flash(f"Account '{target}' updated.")
                    st.rerun()

    with tab_demo:
        st.write("Populate the app with illustrative reports, repairs and expenses so dashboards, "
                 "priority queue and the sustainability ledger have something to show at the exhibition. "
                 "Demo records are tagged `RX-DEMO-` and can be removed in one click.")
        c1, c2 = st.columns(2)
        if c1.button("Load demo data", key="demo_load"):
            ok, message = load_demo_data()
            set_flash(message, "success" if ok else "info")
            st.rerun()
        if c2.button("Clear demo data", key="demo_clear"):
            ok, message = clear_demo_data()
            set_flash(message)
            st.rerun()

    with tab_export:
        st.write("Download records as CSV for your report or for audit.")
        for label, sql, name in [
            ("Reports", "SELECT * FROM reports ORDER BY created_at", "reports.csv"),
            ("Repairs", "SELECT * FROM repairs ORDER BY completed_at", "repairs.csv"),
            ("Finance ledger", "SELECT * FROM finance ORDER BY created_at", "finance.csv"),
            ("Status history", "SELECT * FROM status_log ORDER BY changed_at", "status_history.csv"),
        ]:
            df = query_df(sql)
            st.download_button(f"Download {label} ({len(df)} rows)", df.to_csv(index=False).encode("utf-8"),
                               file_name=name, mime="text/csv", key=f"dl_{name}")


# =========================================================
# SIDEBAR, HEADER AND ROUTER
# =========================================================

st.session_state.setdefault("admin_authenticated", False)
st.session_state.setdefault("contractor_user", None)

PUBLIC_PAGES = {
    "Report an issue": public_report,
    "Track a report": public_track,
    "Live map & updates": public_map,
    "Environmental impact": public_impact,
}
ADMIN_PAGES = {
    "Overview": admin_overview,
    "Reports": admin_reports,
    "Vision Lab": vision_lab,
    "Road Network": road_network,
    "Cost & Impact": cost_and_impact,
    "Admin tools": admin_tools,
}

with st.sidebar:
    st.markdown(f'<p class="roadx-brand">{APP_NAME}</p>', unsafe_allow_html=True)
    st.caption("INFRASTRUCTURE INTELLIGENCE")
    st.divider()
    role = st.selectbox("Portal", ["Public", "Contractor", "Admin"], key="role")
    if role == "Public":
        page = st.radio("Citizen navigation", list(PUBLIC_PAGES), key="public_nav")
    elif role == "Contractor":
        if st.session_state["contractor_user"]:
            st.caption(f"Signed in as **{st.session_state['contractor_user']}**")
            if st.button("Sign out", key="contractor_signout"):
                st.session_state["contractor_user"] = None
                st.rerun()
    else:
        page = st.radio("Admin navigation", list(ADMIN_PAGES), key="admin_nav")
        if st.session_state["admin_authenticated"] and st.button("Lock admin session", key="admin_lock"):
            st.session_state["admin_authenticated"] = False
            st.rerun()
    st.divider()
    st.caption(f"Version {APP_VERSION}")

st.markdown(f"# {APP_NAME}")
st.markdown(f"### {TAGLINE}")
st.markdown('<p class="roadx-muted">Monitor road conditions. Report hazards. Coordinate repairs. '
            'Improve safety.</p>', unsafe_allow_html=True)
st.divider()

if role == "Public":
    PUBLIC_PAGES[page]()
elif role == "Contractor":
    contractor_dashboard()
elif st.session_state["admin_authenticated"] or admin_login():
    ADMIN_PAGES[page]()
