"""
H2 2026 Command Center - PODS 2
Deal Execution Tracker & Strategy Dashboard (Postgres-backed v2.0)

Row-level access control: each Account Manager can only edit the opportunities
assigned to them; ADMIN can edit everything; MANAGEMENT is read-only.
"""
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import tempfile
import urllib.error
import urllib.request
import uuid
from datetime import datetime, date, timedelta, timezone
from functools import wraps

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from flask import Flask, g, jsonify, redirect, render_template, request, send_file, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

# Semantic version (MAJOR.MINOR.PATCH) for this deployment - bump on every
# feature/fix and record it in CHANGELOG.md, so "which version is live" is
# always answerable from the UI (bottom of the nav rail) or GET /api/version.
APP_VERSION = "2.20.0"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://pods2:pods2@localhost:5432/pods2"
)
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(BASE_DIR, "uploads"))

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25MB per uploaded file

# Small pool: a handful of gunicorn workers x a couple of connections each is
# plenty for this team's traffic - session storage moving into Postgres (see
# the `sessions` table below) is what makes running multiple workers safe at
# all, since tokens used to live in an in-process dict.
_pool = ConnectionPool(
    DATABASE_URL, min_size=1, max_size=8, kwargs={"row_factory": dict_row}, open=False
)
_pool.open(wait=True, timeout=30)

SESSION_LIFETIME = timedelta(hours=12)

VALID_ROLES = ("admin", "account_manager", "management", "solution", "project", "product")
# Cross-functional roles that can only edit the Team Tasks section of an opportunity
# (never TCV, the execution framework, or any other sales-owned field).
CROSS_FUNCTIONAL_ROLES = ("solution", "project", "product")
TASK_STATUSES = ("not_started", "in_progress", "blocked", "needs_discussion", "done")
VALID_STAGES = ("Prospecting", "Negotiation", "Closed", "Blocked")

DEFAULT_PILLARS = [
    "IoT Connectivity",
    "Device Bundling",
    "CCTV & Vision Analytics",
    "Enterprise Solutions",
    "Digital Reward",
]
DEFAULT_SQUADS = ["Volume Squad", "Tender Squad", "Strategic Squad"]
DEFAULT_STAGES = ["Lead", "Prospecting", "Negotiation", "Closed", "Blocked"]

# --------------------------------------------------------------------------
# Execution Framework - the 8 Enterprise Proofs (PODS 2 execution standard)
# --------------------------------------------------------------------------
PROOFS = [
    ("qualification", "Proof of Qualification",
     "Ensure target customers (B500) have the need, budget, and alignment with our solution"),
    ("engagement", "Proof of Engagement",
     "Secure deep engagement with all key customer stakeholders (PODS, SPIN selling, Sales card)"),
    ("concept", "Proof of Concept",
     "Verify the proposed solution functions exactly as specified (TQC)"),
    ("value", "Proof of Value",
     "Confirm the solution delivers a profitable outcome for the customer (TQC & outcome-based solution)"),
    ("contract", "Proof of Contract",
     "Ensure all TCLRF terms are covered (Technical, Commercial, Legal, Risk, Framework)"),
    ("delivery", "Proof of Delivery",
     "Ensure the final solution is delivered according to all expectations (TQC)"),
    ("operation", "Proof of Operation",
     "Commit on agreed-upon Service Level Agreement (SLA) and ensure payment"),
    ("clm", "Proof of CLM",
     "Nurture the customer relationship to prevent churn and enable upselling (Customer card)"),
]
PROOF_KEYS = [p[0] for p in PROOFS]
PROOF_NAMES = {p[0]: p[1] for p in PROOFS}
PROOF_STATUSES = ("not_started", "in_progress", "done", "na")
ENTRY_STATUSES = ("not_started", "planned", "in_progress", "done")
ENTRY_STATUS_LABELS = {
    "not_started": "Not started",
    "planned": "Planned",
    "in_progress": "In progress",
    "done": "Done",
}


def normalize_proofs(raw):
    """Always return the full 8-proof structure, preserving whatever was stored.

    Each proof holds a list of evidence `entries` ({text, date, end, status}).
    `date` is the start date; `end` is optional — a blank end means a single-day
    activity. A legacy single `notes` string is migrated into the first entry so
    nothing is ever lost. Entries without their own status fall back to the
    parent proof's status (an "na" proof falls back to "not_started") so older
    data keeps working.
    """
    incoming = raw if isinstance(raw, dict) else {}
    out = {}
    for key in PROOF_KEYS:
        item = incoming.get(key) or {}
        if not isinstance(item, dict):
            item = {}
        status = str(item.get("status", "not_started")).strip().lower().replace(" ", "_")
        if status not in PROOF_STATUSES:
            status = "not_started"
        fallback_entry_status = status if status in ENTRY_STATUSES else "not_started"

        entries = []
        for e in (item.get("entries") or []):
            if isinstance(e, dict):
                text = str(e.get("text", "") or "").strip()
                date = str(e.get("date", "") or "").strip()[:10]
                end = str(e.get("end", "") or "").strip()[:10]
                if end and date and end < date:
                    end = ""  # guard against an inverted range
                estatus = str(e.get("status", "") or "").strip().lower().replace(" ", "_")
                if estatus not in ENTRY_STATUSES:
                    estatus = fallback_entry_status
            else:
                text, date, end, estatus = str(e or "").strip(), "", "", fallback_entry_status
            if text:
                entries.append({"text": text, "date": date, "end": end, "status": estatus})

        # Migrate a legacy notes string into the evidence list.
        legacy = str(item.get("notes", "") or "").strip()
        if legacy and not any(e["text"] == legacy for e in entries):
            entries.insert(0, {"text": legacy, "date": "", "end": "", "status": fallback_entry_status})

        out[key] = {
            "status": status,
            "due": str(item.get("due", "") or "")[:10],
            "entries": entries,
            # kept for backward compatibility with older clients/exports
            "notes": entries[0]["text"] if entries else "",
        }
    return out


def proof_progress(proofs):
    """% of applicable (non-N/A) proofs completed."""
    p = normalize_proofs(proofs)
    applicable = [v for v in p.values() if v["status"] != "na"]
    if not applicable:
        return 0
    done = sum(1 for v in applicable if v["status"] == "done")
    return round(done / len(applicable) * 100)


# Seed Account Managers: (username, password, full_name)
SEED_AMS = [
    ("anisa", "anisa123", "Anisa Rahmy"),
    ("arie", "arie123", "Arie Prabowo"),
    ("ashari", "ashari123", "Ashari"),
    ("dimas", "dimas123", "Dimas"),
]

# Example per-AM revenue targets for H2 2026 (admin can edit in Settings).
DEFAULT_AM_TARGETS = {
    "Anisa Rahmy": 15_000_000_000,
    "Arie Prabowo": 13_000_000_000,
    "Ashari": 14_000_000_000,
    "Dimas": 15_000_000_000,
}


def _hash(pw):
    return generate_password_hash(pw, method="pbkdf2:sha256")


# --------------------------------------------------------------------------
# Database helpers
# --------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        g.db = _pool.getconn()
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        if exception:
            db.rollback()
        _pool.putconn(db)


# Seed opportunity dataset (PODS 2 real pipeline).
# Column order: deal_name, customer, assigned_am, squad, strategic_pillar,
#               estimated_value, target_quarter, stage, progress,
#               is_blocked, blocker_description, next_actions(JSON)
def _seed_deals():
    def na(items):
        return json.dumps([{"action": a, "done": d} for a, d in items])

    rows = [
        # ---------------- Anisa Rahmy ----------------
        ("Simcard IoT for DAOP (12 DAOP)", "PT Kereta Api Indonesia", "Anisa Rahmy",
         "Tender Squad", "IoT Connectivity", 600_000_000, "Q3 2026", "Negotiation", 40,
         0, "", na([("Confirm DAOP rollout scope", True), ("Finalize pricing", False)])),
        ("MDM – MS Connectivity + IoT (450 unit)", "PT Samsung Electronic Indonesia", "Anisa Rahmy",
         "Volume Squad", "Device Bundling", 2_400_000_000, "Q3 2026", "Negotiation", 50,
         0, "", na([("Align MDM spec", True), ("Commercial proposal", False)])),
        ("Tender IP Transit & Metronet Link 2", "PT Kereta Api Indonesia", "Anisa Rahmy",
         "Tender Squad", "Enterprise Solutions", 1_680_000_000, "Q3 2026", "Negotiation", 45,
         0, "", na([("Prepare tender docs", True), ("Target RFS Q3 2026", False)])),
        ("IoT Simcard – Wifi Kereta New Generation (450 unit)", "PT Kereta Api Indonesia", "Anisa Rahmy",
         "Volume Squad", "IoT Connectivity", 2_400_000_000, "Q3 2026", "Negotiation", 55,
         0, "", na([("Confirm August implementation", True), ("SIM provisioning plan", False)])),
        ("Simcard IoT for ADAS", "PT Trans Jakarta", "Anisa Rahmy",
         "Tender Squad", "IoT Connectivity", 1_250_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("ADAS integration scoping", False), ("Target RFS Q3 2026", False)])),
        ("Connectivity HO", "GMF", "Anisa Rahmy",
         "Strategic Squad", "IoT Connectivity", 2_400_000_000, "Q3 2026", "Prospecting", 25,
         0, "", na([("HO connectivity survey", False)])),
        ("Fuel Management System", "PT Kereta Api Indonesia", "Anisa Rahmy",
         "Strategic Squad", "Enterprise Solutions", 4_000_000_000, "Q4 2026", "Prospecting", 20,
         0, "", na([("Complete POC (in progress)", False), ("2026 revenue plan", False)])),
        ("CCTV HO (Pengadaan Langsung)", "PT Trans Jakarta", "Anisa Rahmy",
         "Tender Squad", "CCTV & Vision Analytics", 200_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("Prepare pengadaan langsung docs", False)])),

        # ---------------- Arie Prabowo ----------------
        ("Device Bundling Samsung A17 EE", "Glico Indonesia", "Arie Prabowo",
         "Volume Squad", "Device Bundling", 256_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("Maintain fixed partner price", False), ("Confirm delivery timeline", False)])),
        ("Smart Asset Rental", "YIMM", "Arie Prabowo",
         "Strategic Squad", "Enterprise Solutions", 80_800_000, "Q3 2026", "Prospecting", 25,
         0, "", na([("Scope asset rental", False)])),
        ("Device Bundling Samsung A17 EE", "Karoseri Laksana", "Arie Prabowo",
         "Volume Squad", "Device Bundling", 1_300_000_000, "Q3 2026", "Prospecting", 35,
         0, "", na([("Lock partner price for large qty", False), ("Delivery schedule", False)])),
        ("Enterprise Asset Management", "Kobelindo Compressors", "Arie Prabowo",
         "Strategic Squad", "Enterprise Solutions", 385_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("EAM requirement workshop", False)])),
        ("People Tracking Solution", "Triputra Agro Persada", "Arie Prabowo",
         "Strategic Squad", "Enterprise Solutions", 2_400_000_000, "Q4 2026", "Prospecting", 20,
         0, "", na([("Assign dedicated PIC", False)])),
        ("CCTV AI Crowd Analytics", "YIMM", "Arie Prabowo",
         "Strategic Squad", "CCTV & Vision Analytics", 180_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("Frequent customer visit", False)])),
        ("CCTV Portable", "YIMM", "Arie Prabowo",
         "Volume Squad", "CCTV & Vision Analytics", 1_100_000_000, "Q3 2026", "Prospecting", 25,
         0, "", na([("Manage customer expectations", False)])),
        ("Smart Vehicle Monitoring System", "Triputra Agro Persada", "Arie Prabowo",
         "Strategic Squad", "Enterprise Solutions", 4_900_000_000, "Q4 2026", "Prospecting", 15,
         0, "", na([("Assign skilled implementation team", False)])),
        ("ESTA Vision", "Waresix", "Arie Prabowo",
         "Strategic Squad", "CCTV & Vision Analytics", 248_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("ESTA vision demo", False)])),
        ("IoT Connectivity (Consortium)", "Consortium Mastrans Bandung", "Arie Prabowo",
         "Tender Squad", "IoT Connectivity", 1_200_000_000, "Q4 2026", "Prospecting", 20,
         0, "", na([("Consortium alignment", False)])),

        # ---------------- Ashari ----------------
        ("Strategic Account – AnterAja", "Tri Adi Bersama (AnterAja)", "Ashari",
         "Strategic Squad", "Enterprise Solutions", 7_300_000_000, "H2 2026", "Negotiation", 35,
         0, "", na([("Account plan", True), ("Solution proposal", False)])),
        ("Strategic Account – Mayora", "Cipta Niaga Semesta (Mayora Group)", "Ashari",
         "Strategic Squad", "Enterprise Solutions", 540_000_000, "H2 2026", "Prospecting", 25,
         0, "", na([("Discovery meeting", False)])),
        ("Strategic Account – IMP", "Integrasi Multi Persada (IMP)", "Ashari",
         "Strategic Squad", "Enterprise Solutions", 4_200_000_000, "H2 2026", "Prospecting", 25,
         0, "", na([("Needs assessment", False)])),
        ("Strategic Account – Cikarang Listrindo", "PT Cikarang Listrindo, Tbk.", "Ashari",
         "Strategic Squad", "Enterprise Solutions", 1_000_000_000, "H2 2026", "Prospecting", 20,
         0, "", na([("Intro meeting", False)])),
        ("Strategic Account – Indo Lysaght", "PT Indo Lysaght", "Ashari",
         "Strategic Squad", "Enterprise Solutions", 360_000_000, "H2 2026", "Prospecting", 20,
         0, "", na([("Qualify opportunity", False)])),

        # ---------------- Dimas ----------------
        ("Device Bundling – 2250 Drivers", "PT Green SM", "Dimas",
         "Volume Squad", "Device Bundling", 8_100_000_000, "Q3-Q4 2026", "Negotiation", 40,
         0, "", na([("Confirm 2250 unit rollout", True), ("Delivery scheduling", False)])),
        ("M2M IoT Simcard – Green SM Bike (10k)", "PT Green SM", "Dimas",
         "Volume Squad", "IoT Connectivity", 990_000_000, "Q3 2026", "Negotiation", 50,
         0, "", na([("August implementation plan", True), ("SIM activation", False)])),
        ("M2M IoT Simcard – Green SM EVEE Car (6k)", "PT Green SM", "Dimas",
         "Volume Squad", "IoT Connectivity", 691_000_000, "Q3 2026", "Negotiation", 45,
         0, "", na([("EVEE fleet onboarding", False)])),
        ("Device Bundling – Dexa & Ferron Pharma", "PT Dexa Group", "Dimas",
         "Volume Squad", "Device Bundling", 1_600_000_000, "Q3-Q4 2026", "Prospecting", 30,
         0, "", na([("Employee bundling scope", False)])),
        ("Digital Reward – 60TB", "PT Via Yotta Byte", "Dimas",
         "Strategic Squad", "Digital Reward", 1_900_000_000, "Q3 2026", "Negotiation", 40,
         0, "", na([("Q3 implementation", False)])),
        ("CCTV Analytics – 3 MOR Stores (30 titik)", "PT OT Group", "Dimas",
         "Strategic Squad", "CCTV & Vision Analytics", 500_000_000, "Q3 2026", "Prospecting", 30,
         0, "", na([("Site survey 3 lokasi", False), ("Installation plan 30 titik", False)])),
        ("Smart Water AI Inspection – Crystalin", "PT OT Group", "Dimas",
         "Strategic Squad", "CCTV & Vision Analytics", 332_000_000, "Q3 2026", "Prospecting", 25,
         0, "", na([("Label & coding inspection PoC", False)])),
        ("Smart Building Energy Saving", "PT Kawanlama Group", "Dimas",
         "Strategic Squad", "Enterprise Solutions", 400_000_000, "Q3 2026", "Prospecting", 25,
         0, "", na([("Energy saving assessment", False)])),
    ]
    return rows


def init_db():
    """Create the schema if it doesn't exist yet and seed a fresh database.

    v2.0 starts from a clean Postgres schema - no SQLite-era ALTER TABLE
    migration history to carry forward, since this is a brand new database
    populated once via migrate_from_sqlite.py rather than incrementally
    evolved release over release.

    Gunicorn boots multiple worker processes, each importing this module and
    calling init_db() independently - without serializing them, concurrent
    `CREATE TABLE IF NOT EXISTS` calls from separate sessions can race on a
    brand-new database (Postgres's own catalog isn't safe against that on
    its own) and one worker crashes with a UniqueViolation on pg_type. An
    advisory lock makes every worker but one simply wait its turn instead."""
    with _pool.connection() as db:
        db.execute("SELECT pg_advisory_lock(84177235)")
        try:
            _init_schema_and_seed(db)
        finally:
            db.execute("SELECT pg_advisory_unlock(84177235)")


def _seed_visit_tracker(db):
    """First boot only: load the 6 AMs and 104 accounts for the Visit Tracker."""
    if db.execute("SELECT COUNT(*) FROM visit_accounts").fetchone()["count"] > 0:
        return
    seed_path = os.path.join(BASE_DIR, "seed", "visit_accounts_seed.json")
    if not os.path.exists(seed_path):
        return
    with open(seed_path, encoding="utf-8") as f:
        seed = json.load(f)
    am_ids = {}
    for name in seed["account_managers"]:
        row = db.execute(
            "INSERT INTO visit_account_managers (name) VALUES (%s) "
            "ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name RETURNING id", (name,)
        ).fetchone()
        am_ids[name] = row["id"]
    for a in seed["accounts"]:
        db.execute(
            """INSERT INTO visit_accounts (am_id, name, type, cadence, target_idr_mn, mrc_idr_mn, anchor, note)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (name) DO NOTHING""",
            (am_ids[a["am"]], a["name"], a["type"], a["cad"], a.get("target"), a.get("mrc"),
             a.get("anchor") or "", a.get("note") or ""),
        )


def _seed_visit_options(db):
    if db.execute("SELECT COUNT(*) FROM visit_options").fetchone()["count"] > 0:
        return
    defaults = [("activity", a, "visit" if a in ("Visit (in person)", "Video meeting") else "other")
                for a in ("Visit (in person)", "Video meeting", "Call / WhatsApp",
                          "Proposal / quotation", "Internal / admin")]
    defaults += [("status", "Planned", "planned"), ("status", "Done", "done"),
                 ("status", "Moved", "moved"), ("status", "Cancelled", "cancelled")]
    for i, (kind, label, beh) in enumerate(defaults):
        db.execute("INSERT INTO visit_options (kind, label, behavior, sort_order) VALUES (%s, %s, %s, %s) "
                   "ON CONFLICT DO NOTHING", (kind, label, beh, i))


def _load_seed_logos(db):
    """Fill in a logo for any account that has none yet, from seed/visit_logos.json
    (never overwrites a logo someone uploaded)."""
    path = os.path.join(BASE_DIR, "seed", "visit_logos.json")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        mapping = json.load(f)
    for name, fn in mapping.items():
        fp = os.path.join(BASE_DIR, "seed", "logos", fn)
        if not os.path.exists(fp):
            continue
        with open(fp, "rb") as lf:
            data = lf.read()
        db.execute("UPDATE visit_accounts SET logo = %s, logo_type = %s WHERE name = %s AND logo IS NULL",
                   (data, "image/jpeg" if fn.endswith(".jpg") else "image/png", name))


def _init_schema_and_seed(db):
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS deals (
                id SERIAL PRIMARY KEY,
                deal_name TEXT NOT NULL,
                customer TEXT DEFAULT '',
                assigned_am TEXT DEFAULT '',
                squad TEXT NOT NULL,
                strategic_pillar TEXT NOT NULL,
                estimated_value BIGINT NOT NULL,
                revenue_2026 BIGINT DEFAULT 0,
                target_quarter TEXT DEFAULT '',
                stage TEXT NOT NULL,
                progress INTEGER DEFAULT 0,
                is_blocked BOOLEAN DEFAULT false,
                blocker_description TEXT,
                next_actions TEXT,
                strategy TEXT DEFAULT '',
                proofs TEXT DEFAULT '{}',
                expected_po_date TEXT DEFAULT '',
                expected_revenue_date TEXT DEFAULT '',
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text),
                updated_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN
                    ('admin', 'account_manager', 'management', 'solution', 'project', 'product')),
                full_name TEXT DEFAULT '',
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                username TEXT NOT NULL,
                role TEXT NOT NULL,
                full_name TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deal_tasks (
                id SERIAL PRIMARY KEY,
                deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
                text TEXT NOT NULL,
                team TEXT NOT NULL CHECK(team IN ('solution', 'project', 'product')),
                source_team TEXT NOT NULL DEFAULT 'sales' CHECK(source_team IN
                    ('sales', 'solution', 'project', 'product')),
                status TEXT NOT NULL DEFAULT 'not_started' CHECK(status IN
                    ('not_started', 'in_progress', 'blocked', 'needs_discussion', 'done')),
                note TEXT DEFAULT '',
                due TEXT DEFAULT '',
                created_by TEXT DEFAULT '',
                assigned_to TEXT DEFAULT '',
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text),
                updated_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS login_logs (
                id SERIAL PRIMARY KEY,
                user_id INTEGER,
                username TEXT DEFAULT '',
                full_name TEXT DEFAULT '',
                role TEXT DEFAULT '',
                ip_address TEXT DEFAULT '',
                login_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS performance (
                id SERIAL PRIMARY KEY,
                label TEXT DEFAULT '',
                source_file TEXT DEFAULT '',
                am_summary TEXT DEFAULT '[]',
                accounts TEXT DEFAULT '[]',
                uploaded_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS account_coverage (
                id SERIAL PRIMARY KEY,
                account_key TEXT UNIQUE NOT NULL,
                account_name TEXT NOT NULL,
                am TEXT DEFAULT '',
                pillar TEXT DEFAULT '',
                revenue_category TEXT DEFAULT '',
                account_size REAL DEFAULT 0,
                account_target REAL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'performance' CHECK(source IN
                    ('performance', 'master', 'tracker', 'manual')),
                is_manual BOOLEAN DEFAULT false,
                status TEXT NOT NULL DEFAULT 'unreviewed' CHECK(status IN
                    ('unreviewed', 'existing_customer', 'preferred', 'growth_potential',
                     'at_risk', 'low_priority', 'no_contact', 'not_preferable')),
                is_champion BOOLEAN DEFAULT false,
                notes TEXT DEFAULT '',
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text),
                updated_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS documents (
                id SERIAL PRIMARY KEY,
                deal_id INTEGER NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                stored_path TEXT NOT NULL,
                content_type TEXT DEFAULT '',
                size_bytes INTEGER DEFAULT 0,
                uploaded_by TEXT DEFAULT '',
                uploaded_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS config (
                id SERIAL PRIMARY KEY,
                target_amount BIGINT DEFAULT 163000000000,
                strategic_pillars TEXT,
                squads TEXT,
                am_targets TEXT DEFAULT '{}',
                current_achievement BIGINT DEFAULT 0,
                recurring_revenue BIGINT DEFAULT 0,
                stages TEXT,
                am_achievements TEXT DEFAULT '{}',
                am_recurring TEXT DEFAULT '{}',
                auto_stage INTEGER DEFAULT 1,
                stage_rules TEXT,
                max_login_logs INTEGER DEFAULT 100,
                engine1_url TEXT DEFAULT '',
                engine1_username TEXT DEFAULT '',
                engine1_password TEXT DEFAULT '',
                engine1_last_sync TEXT DEFAULT '',
                v1_sync_url TEXT DEFAULT '',
                v1_sync_username TEXT DEFAULT '',
                v1_sync_password TEXT DEFAULT '',
                v1_sync_last_run TEXT DEFAULT '',
                updated_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS deal_sync_map (
                local_deal_id INTEGER PRIMARY KEY REFERENCES deals(id) ON DELETE CASCADE,
                engine1_deal_id INTEGER NOT NULL,
                synced_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS weekly_plans (
                id SERIAL PRIMARY KEY,
                am_full_name TEXT NOT NULL,
                week_start TEXT NOT NULL,
                day TEXT NOT NULL CHECK(day IN ('mon', 'tue', 'wed', 'thu', 'fri')),
                customer TEXT DEFAULT '',
                topic TEXT DEFAULT '',
                goal TEXT DEFAULT '',
                attachment_filename TEXT DEFAULT '',
                attachment_stored_path TEXT DEFAULT '',
                attachment_content_type TEXT DEFAULT '',
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text),
                updated_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS notification_state (
                id SERIAL PRIMARY KEY,
                user_full_name TEXT NOT NULL,
                notif_key TEXT NOT NULL,
                first_seen_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                read_at TIMESTAMP,
                UNIQUE(user_full_name, notif_key)
            );

            CREATE TABLE IF NOT EXISTS visit_account_managers (
                id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS visit_accounts (
                id SERIAL PRIMARY KEY,
                am_id INTEGER NOT NULL REFERENCES visit_account_managers(id),
                name TEXT UNIQUE NOT NULL,
                type TEXT NOT NULL CHECK(type IN ('Priority', 'Other')),
                cadence TEXT NOT NULL CHECK(cadence IN ('Weekly', 'Fortnightly', 'Monthly', 'Quarterly')),
                target_idr_mn REAL,
                mrc_idr_mn REAL,
                anchor TEXT DEFAULT '',
                note TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS visit_tasks (
                id SERIAL PRIMARY KEY,
                task_date TEXT NOT NULL,
                am_id INTEGER NOT NULL REFERENCES visit_account_managers(id),
                account_id INTEGER NOT NULL REFERENCES visit_accounts(id),
                activity TEXT NOT NULL,
                topic TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Planned',
                outcome TEXT DEFAULT '',
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text),
                updated_at TEXT DEFAULT (CURRENT_TIMESTAMP::text)
            );

            CREATE TABLE IF NOT EXISTS api_keys (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                scope TEXT NOT NULL DEFAULT 'read' CHECK(scope IN ('read', 'write')),
                created_at TEXT DEFAULT (CURRENT_TIMESTAMP::text),
                last_used_at TIMESTAMP,
                revoked BOOLEAN NOT NULL DEFAULT false
            );

            CREATE TABLE IF NOT EXISTS weekly_checks (
                am_id INTEGER NOT NULL REFERENCES visit_account_managers(id) ON DELETE CASCADE,
                week_start TEXT NOT NULL,
                key TEXT NOT NULL,
                checked BOOLEAN NOT NULL DEFAULT false,
                PRIMARY KEY (am_id, week_start, key)
            );

            CREATE TABLE IF NOT EXISTS weekly_updates (
                am_id INTEGER NOT NULL REFERENCES visit_account_managers(id) ON DELETE CASCADE,
                week_start TEXT NOT NULL,
                review TEXT DEFAULT '',
                plan TEXT DEFAULT '',
                blocker_ask TEXT DEFAULT '',
                submitted_at TEXT DEFAULT '',
                PRIMARY KEY (am_id, week_start)
            );

            CREATE TABLE IF NOT EXISTS weekly_attendance (
                am_id INTEGER NOT NULL REFERENCES visit_account_managers(id) ON DELETE CASCADE,
                week_start TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('attended', 'written', 'absent')),
                PRIMARY KEY (am_id, week_start)
            );

            CREATE TABLE IF NOT EXISTS weekly_meetings (
                week_start TEXT PRIMARY KEY,
                notes TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS visit_options (
                id SERIAL PRIMARY KEY,
                kind TEXT NOT NULL CHECK(kind IN ('activity', 'status')),
                label TEXT NOT NULL,
                behavior TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                UNIQUE(kind, label)
            );

            CREATE TABLE IF NOT EXISTS visit_blockers (
                id SERIAL PRIMARY KEY,
                date_raised TEXT NOT NULL,
                am_id INTEGER NOT NULL REFERENCES visit_account_managers(id),
                text TEXT NOT NULL,
                escalate_to TEXT NOT NULL,
                due_date TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Open'
            );
            """
        )

        # Additive, idempotent migration for columns added after this database was first
        # created - CREATE TABLE IF NOT EXISTS above is a no-op on an existing table, so
        # a genuinely new column needs an explicit ALTER TABLE. Safe to run on every boot.
        db.execute(
            """
            ALTER TABLE config ADD COLUMN IF NOT EXISTS lead_stage_added BOOLEAN DEFAULT FALSE;
            ALTER TABLE config ADD COLUMN IF NOT EXISTS v1_sync_url TEXT DEFAULT '';
            ALTER TABLE config ADD COLUMN IF NOT EXISTS v1_sync_username TEXT DEFAULT '';
            ALTER TABLE config ADD COLUMN IF NOT EXISTS v1_sync_password TEXT DEFAULT '';
            ALTER TABLE config ADD COLUMN IF NOT EXISTS v1_sync_last_run TEXT DEFAULT '';
            ALTER TABLE visit_accounts ADD COLUMN IF NOT EXISTS logo BYTEA;
            ALTER TABLE visit_accounts ADD COLUMN IF NOT EXISTS logo_type TEXT DEFAULT '';
            ALTER TABLE visit_accounts ADD COLUMN IF NOT EXISTS is_manual BOOLEAN DEFAULT false;
            ALTER TABLE visit_tasks ADD COLUMN IF NOT EXISTS goal TEXT DEFAULT '';
            ALTER TABLE visit_tasks ADD COLUMN IF NOT EXISTS deal_id INTEGER REFERENCES deals(id) ON DELETE SET NULL;
            ALTER TABLE visit_tasks ADD COLUMN IF NOT EXISTS moved_to TEXT DEFAULT '';
            """
        )

        # Seed users if empty
        if db.execute("SELECT COUNT(*) FROM users").fetchone()["count"] == 0:
            seed_users = [
                ("admin", "admin123", "admin", "Administrator"),
                ("exec", "exec123", "management", "Management Viewer"),
            ]
            for username, password, role, full_name in seed_users:
                db.execute(
                    "INSERT INTO users (username, password, role, full_name) VALUES (%s, %s, %s, %s)",
                    (username, _hash(password), role, full_name),
                )
            for username, password, full_name in SEED_AMS:
                db.execute(
                    "INSERT INTO users (username, password, role, full_name) VALUES (%s, %s, %s, %s)",
                    (username, _hash(password), "account_manager", full_name),
                )

        # Seed config if empty
        if db.execute("SELECT COUNT(*) FROM config").fetchone()["count"] == 0:
            db.execute(
                """INSERT INTO config (target_amount, strategic_pillars, squads, am_targets, stages)
                   VALUES (%s, %s, %s, %s, %s)""",
                (163_000_000_000, json.dumps(DEFAULT_PILLARS), json.dumps(DEFAULT_SQUADS),
                 json.dumps(DEFAULT_AM_TARGETS), json.dumps(DEFAULT_STAGES)),
            )

        # One-time: put a "Lead" stage at the front of the pipeline for existing installs.
        # The flag keeps an admin's later edit of the stage list (for example removing it) intact.
        cfg = db.execute("SELECT id, stages, lead_stage_added FROM config ORDER BY id DESC LIMIT 1").fetchone()
        if cfg and not cfg["lead_stage_added"]:
            try:
                stages = json.loads(cfg["stages"] or "[]")
            except ValueError:
                stages = []
            if "Lead" not in stages:
                stages = ["Lead"] + [x for x in stages]
            db.execute("UPDATE config SET stages = %s, lead_stage_added = TRUE WHERE id = %s",
                       (json.dumps(stages), cfg["id"]))

        _seed_visit_tracker(db)
        _load_seed_logos(db)
        _seed_visit_options(db)

        # Seed deals if empty
        if db.execute("SELECT COUNT(*) FROM deals").fetchone()["count"] == 0:
            # _seed_deals() rows carry is_blocked as a plain 0/1 int (position 9);
            # cast to a real bool for Postgres's boolean column.
            seed_rows = [
                r[:9] + (bool(r[9]),) + r[10:]
                for r in _seed_deals()
            ]
            with db.cursor() as cur:
                cur.executemany(
                    """INSERT INTO deals
                       (deal_name, customer, assigned_am, squad, strategic_pillar,
                        estimated_value, target_quarter, stage, progress,
                        is_blocked, blocker_description, next_actions)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    seed_rows,
                )
            # Default 2026 realizable revenue to the full TCV; admin refines per deal.
            db.execute("UPDATE deals SET revenue_2026 = estimated_value")

        db.commit()




# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
API_KEY_PREFIX = "pods_"


def get_current_user():
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip() if auth else request.args.get("token", "")
    if not token:
        return None
    db = get_db()
    if token.startswith(API_KEY_PREFIX):
        # Long-lived API key (agents / integrations): acts as the linked user, with that
        # user's role permissions, optionally capped to read-only.
        row = db.execute(
            """SELECT k.id AS key_id, k.scope, k.last_used_at, u.id AS user_id, u.username, u.role, u.full_name
               FROM api_keys k JOIN users u ON u.id = k.user_id
               WHERE k.key_hash = %s AND NOT k.revoked""",
            (hashlib.sha256(token.encode()).hexdigest(),),
        ).fetchone()
        if not row:
            return None
        if row["last_used_at"] is None or (datetime.utcnow() - row["last_used_at"]) > timedelta(minutes=5):
            db.execute("UPDATE api_keys SET last_used_at = CURRENT_TIMESTAMP WHERE id = %s", (row["key_id"],))
            db.commit()
        return {"user_id": row["user_id"], "username": row["username"], "role": row["role"],
                "full_name": row["full_name"] or row["username"], "auth": "api_key", "scope": row["scope"]}
    row = db.execute(
        "SELECT * FROM sessions WHERE token = %s AND expires_at > CURRENT_TIMESTAMP", (token,)
    ).fetchone()
    if not row:
        return None
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "role": row["role"],
        "full_name": row["full_name"],
        "auth": "session",
    }


def login_required(roles=None):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = get_current_user()
            if not user:
                return jsonify({"error": "Unauthorized"}), 401
            if roles and user["role"] not in roles:
                return jsonify({"error": "Forbidden"}), 403
            if user.get("auth") == "api_key" and user.get("scope") == "read" \
                    and request.method not in ("GET", "HEAD", "OPTIONS"):
                return jsonify({"error": "This API key is read-only"}), 403
            g.current_user = user
            return f(*args, **kwargs)

        return wrapper

    return decorator


def can_edit_deal(user, deal_row):
    """ADMIN edits anything; an AM edits only opportunities assigned to them."""
    if user["role"] == "admin":
        return True
    if user["role"] == "account_manager":
        return (deal_row["assigned_am"] or "") == (user["full_name"] or "")
    return False


def current_config(db):
    return config_to_dict(db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone())


def resolve_stage(db, data, proofs, is_blocked, requested_stage, fallback_stage):
    """Stage is set manually by the AM/admin - no auto-derivation from the framework."""
    return requested_stage or fallback_stage


def deal_to_dict(row):
    return {
        "id": row["id"],
        "deal_name": row["deal_name"],
        "customer": row["customer"] or "",
        "assigned_am": row["assigned_am"] or "",
        "squad": row["squad"],
        "strategic_pillar": row["strategic_pillar"],
        "estimated_value": row["estimated_value"],
        "revenue_2026": row["revenue_2026"] if row["revenue_2026"] is not None else 0,
        "target_quarter": row["target_quarter"] or "",
        "stage": row["stage"],
        "progress": row["progress"],
        "is_blocked": bool(row["is_blocked"]),
        "blocker_description": row["blocker_description"] or "",
        "next_actions": json.loads(row["next_actions"] or "[]"),
        "strategy": (row["strategy"] if "strategy" in row.keys() else "") or "",
        "proofs": normalize_proofs(
            json.loads((row["proofs"] if "proofs" in row.keys() else "") or "{}")
        ),
        "expected_po_date": (row["expected_po_date"] if "expected_po_date" in row.keys() else "") or "",
        "expected_revenue_date": (row["expected_revenue_date"] if "expected_revenue_date" in row.keys() else "") or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html", app_version=APP_VERSION)


@app.route("/api/version", methods=["GET"])
def get_version():
    return jsonify({"version": APP_VERSION})


# --------------------------------------------------------------------------
# Auth API
# --------------------------------------------------------------------------
JAKARTA_TZ = timezone(timedelta(hours=7))  # GMT+7 / WIB, no DST


def jakarta_now_str():
    return datetime.now(JAKARTA_TZ).strftime("%Y-%m-%d %H:%M:%S")


def client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or ""


def trim_login_logs(db, max_logs):
    """Keep only the most recent `max_logs` rows so the table never grows unbounded."""
    db.execute(
        """DELETE FROM login_logs WHERE id NOT IN (
               SELECT id FROM login_logs ORDER BY login_at DESC, id DESC LIMIT %s
           )""",
        (max_logs,),
    )


def log_login(db, row):
    """Record a successful sign-in (timestamped in Jakarta/WIB, GMT+7) and trim
    to the admin-configured retention limit."""
    db.execute(
        """INSERT INTO login_logs (user_id, username, full_name, role, ip_address, login_at)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (row["id"], row["username"], row["full_name"] or row["username"], row["role"],
         client_ip(), jakarta_now_str()),
    )
    max_logs = current_config(db).get("max_login_logs", 100)
    trim_login_logs(db, max_logs)


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(force=True) or {}
    username = data.get("username", "").strip()
    password = data.get("password", "")

    db = get_db()
    row = db.execute("SELECT * FROM users WHERE username = %s", (username,)).fetchone()
    if not row or not check_password_hash(row["password"], password):
        return jsonify({"error": "Invalid username or password"}), 401

    token = secrets.token_hex(24)
    expires_at = datetime.utcnow() + SESSION_LIFETIME
    # Sweep expired sessions opportunistically - no separate cron needed for a
    # table this small and low-write.
    db.execute("DELETE FROM sessions WHERE expires_at <= CURRENT_TIMESTAMP")
    db.execute(
        """INSERT INTO sessions (token, user_id, username, role, full_name, expires_at)
           VALUES (%s, %s, %s, %s, %s, %s)""",
        (token, row["id"], row["username"], row["role"], row["full_name"] or row["username"], expires_at),
    )
    log_login(db, row)
    db.commit()
    return jsonify({
        "token": token,
        "role": row["role"],
        "username": row["username"],
        "full_name": row["full_name"] or row["username"],
    })


@app.route("/api/logout", methods=["POST"])
def api_logout():
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()
    db = get_db()
    db.execute("DELETE FROM sessions WHERE token = %s", (token,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Login Logs (ADMIN only) - who signed in and when, capped at a configurable
# number of most-recent rows so the table can never grow unbounded.
# --------------------------------------------------------------------------
def login_log_to_dict(row):
    return {
        "id": row["id"],
        "username": row["username"] or "",
        "full_name": row["full_name"] or "",
        "role": row["role"] or "",
        "ip_address": row["ip_address"] or "",
        "login_at": row["login_at"],
    }


@app.route("/api/login_logs", methods=["GET"])
@login_required(roles=("admin",))
def get_login_logs():
    db = get_db()
    rows = db.execute("SELECT * FROM login_logs ORDER BY login_at DESC, id DESC").fetchall()
    return jsonify({
        "logs": [login_log_to_dict(r) for r in rows],
        "max_login_logs": current_config(db).get("max_login_logs", 100),
    })


@app.route("/api/login_logs/export_xlsx", methods=["GET"])
@login_required(roles=("admin",))
def export_login_logs_xlsx():
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload."}), 500

    db = get_db()
    rows = db.execute("SELECT * FROM login_logs ORDER BY login_at DESC, id DESC").fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = "Login Logs"
    ws.append(["Username", "Full Name", "Role", "Login At (GMT+7)", "IP Address"])
    for c in range(1, 6):
        cell = ws.cell(row=1, column=c)
        cell.fill = PatternFill("solid", fgColor="1A73E8")
        cell.font = Font(color="FFFFFF", bold=True)
    ws.freeze_panes = "A2"
    for r in rows:
        ws.append([r["username"], r["full_name"], r["role"], r["login_at"], r["ip_address"]])
    for col, width in zip("ABCDE", [18, 24, 16, 20, 16]):
        ws.column_dimensions[col].width = width

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"login_logs_{date.today().isoformat()}.xlsx"
    return send_file(
        buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=filename)


# --------------------------------------------------------------------------
# Account Managers (for filters / assignment dropdowns) - any authenticated user
# --------------------------------------------------------------------------
@app.route("/api/proof_framework", methods=["GET"])
@login_required()
def get_proof_framework():
    """The 8 Enterprise Proofs execution framework (static definition)."""
    return jsonify([{"key": k, "name": n, "description": d} for k, n, d in PROOFS])


@app.route("/api/account_managers", methods=["GET"])
@login_required()
def get_account_managers():
    """Every name the Tracker filter should be able to select: registered
    account_manager users, plus any name already carrying deals (e.g. synced in
    from v1.9 or a bulk import before that person had a v2.0 login of their own)
    - otherwise their opportunities exist but can never be filtered to by name."""
    db = get_db()
    names = {
        r["full_name"]
        for r in db.execute(
            "SELECT full_name FROM users WHERE role = 'account_manager'"
        ).fetchall()
        if r["full_name"]
    }
    for r in db.execute(
        "SELECT DISTINCT assigned_am FROM deals WHERE assigned_am != ''"
    ).fetchall():
        names.add(r["assigned_am"])
    return jsonify(sorted(names))


@app.route("/api/deals", methods=["GET"])
@login_required()
def get_deals():
    db = get_db()
    query = "SELECT * FROM deals WHERE 1=1"
    params = []
    for field, col in (("squad", "squad"), ("pillar", "strategic_pillar"),
                       ("am", "assigned_am"), ("stage", "stage"),
                       ("quarter", "target_quarter")):
        val = request.args.get(field)
        if val:
            query += f" AND {col} = %s"
            params.append(val)
    query += " ORDER BY estimated_value DESC"
    rows = db.execute(query, params).fetchall()
    return jsonify([deal_to_dict(r) for r in rows])


@app.route("/api/deals", methods=["POST"])
@login_required(roles=("admin", "account_manager"))
def create_deal():
    data = request.get_json(force=True) or {}
    user = g.current_user

    # An AM can only create opportunities assigned to themselves.
    if user["role"] == "account_manager":
        assigned_am = user["full_name"]
    else:
        assigned_am = data.get("assigned_am", "")

    est_value = int(data.get("estimated_value", 0) or 0)
    rev_2026 = data.get("revenue_2026")
    rev_2026 = int(rev_2026) if rev_2026 not in (None, "") else est_value

    db = get_db()
    new_proofs = normalize_proofs(data.get("proofs"))
    new_blocked = bool(data.get("is_blocked"))
    stage = resolve_stage(db, data, new_proofs, new_blocked,
                          data.get("stage", "Prospecting"), "Prospecting")
    cur = db.execute(
        """INSERT INTO deals
           (deal_name, customer, assigned_am, squad, strategic_pillar, estimated_value,
            revenue_2026, target_quarter, stage, progress, is_blocked, blocker_description,
            next_actions, strategy, proofs, expected_po_date, expected_revenue_date, updated_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
           RETURNING id""",
        (
            data.get("deal_name", "Untitled Opportunity"),
            data.get("customer", ""),
            assigned_am,
            data.get("squad", "") or "",
            data.get("strategic_pillar"),
            est_value,
            rev_2026,
            data.get("target_quarter", ""),
            stage,
            int(data.get("progress", 0) or 0),
            new_blocked,
            data.get("blocker_description", ""),
            json.dumps(data.get("next_actions", [])),
            data.get("strategy", ""),
            json.dumps(new_proofs),
            str(data.get("expected_po_date", "") or "").strip()[:10],
            str(data.get("expected_revenue_date", "") or "").strip()[:10],
        ),
    )
    new_id = cur.fetchone()["id"]
    db.commit()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (new_id,)).fetchone()
    return jsonify(deal_to_dict(row)), 201


@app.route("/api/deals/<int:deal_id>", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def update_deal(deal_id):
    data = request.get_json(force=True) or {}
    user = g.current_user
    db = get_db()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    if not row:
        return jsonify({"error": "Deal not found"}), 404
    if not can_edit_deal(user, row):
        return jsonify({"error": "You can only edit opportunities assigned to you"}), 403

    # AMs cannot reassign a deal to someone else.
    if user["role"] == "account_manager":
        assigned_am = user["full_name"]
    else:
        assigned_am = data.get("assigned_am", row["assigned_am"])

    existing_strategy = row["strategy"] if "strategy" in row.keys() else ""
    existing_proofs = normalize_proofs(
        json.loads((row["proofs"] if "proofs" in row.keys() else "") or "{}")
    )
    upd_proofs = normalize_proofs(data.get("proofs", existing_proofs))
    upd_blocked = bool(data.get("is_blocked", row["is_blocked"]))
    upd_stage = resolve_stage(db, data, upd_proofs, upd_blocked,
                              data.get("stage", row["stage"]), row["stage"])
    existing_po = row["expected_po_date"] if "expected_po_date" in row.keys() else ""
    existing_rev = row["expected_revenue_date"] if "expected_revenue_date" in row.keys() else ""
    db.execute(
        """UPDATE deals SET
             deal_name = %s, customer = %s, assigned_am = %s, squad = %s, strategic_pillar = %s,
             estimated_value = %s, revenue_2026 = %s, target_quarter = %s, stage = %s, progress = %s,
             is_blocked = %s, blocker_description = %s, next_actions = %s, strategy = %s, proofs = %s,
             expected_po_date = %s, expected_revenue_date = %s,
             updated_at = CURRENT_TIMESTAMP::text
           WHERE id = %s""",
        (
            data.get("deal_name", row["deal_name"]),
            data.get("customer", row["customer"]),
            assigned_am,
            data.get("squad", row["squad"]),
            data.get("strategic_pillar", row["strategic_pillar"]),
            int(data.get("estimated_value", row["estimated_value"]) or 0),
            int(data.get("revenue_2026", row["revenue_2026"] or 0) or 0),
            data.get("target_quarter", row["target_quarter"]),
            upd_stage,
            int(data.get("progress", row["progress"]) or 0),
            upd_blocked,
            data.get("blocker_description", row["blocker_description"]),
            json.dumps(data.get("next_actions", json.loads(row["next_actions"] or "[]"))),
            data.get("strategy", existing_strategy),
            json.dumps(upd_proofs),
            str(data.get("expected_po_date", existing_po) or "").strip()[:10],
            str(data.get("expected_revenue_date", existing_rev) or "").strip()[:10],
            deal_id,
        ),
    )
    db.commit()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    return jsonify(deal_to_dict(row))


@app.route("/api/deals/<int:deal_id>", methods=["DELETE"])
@login_required(roles=("admin", "account_manager"))
def delete_deal(deal_id):
    db = get_db()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    if not row:
        return jsonify({"error": "Deal not found"}), 404
    if not can_edit_deal(g.current_user, row):
        return jsonify({"error": "You can only delete opportunities assigned to you"}), 403
    db.execute("DELETE FROM deals WHERE id = %s", (deal_id,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Documents (PDF/PPTX/etc attached to an opportunity, stored on local disk)
# --------------------------------------------------------------------------
ALLOWED_DOC_EXTENSIONS = {"pdf", "ppt", "pptx", "doc", "docx", "xls", "xlsx", "png", "jpg", "jpeg"}


def doc_to_dict(row):
    return {
        "id": row["id"],
        "deal_id": row["deal_id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size_bytes": row["size_bytes"],
        "uploaded_by": row["uploaded_by"],
        "uploaded_at": row["uploaded_at"],
    }


@app.route("/api/deals/<int:deal_id>/documents", methods=["GET"])
@login_required()
def list_documents(deal_id):
    db = get_db()
    rows = db.execute(
        "SELECT * FROM documents WHERE deal_id = %s ORDER BY uploaded_at DESC", (deal_id,)
    ).fetchall()
    return jsonify([doc_to_dict(r) for r in rows])


@app.route("/api/deals/<int:deal_id>/documents", methods=["POST"])
@login_required(roles=("admin", "account_manager"))
def upload_document(deal_id):
    db = get_db()
    deal = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    if not deal:
        return jsonify({"error": "Deal not found"}), 404
    if not can_edit_deal(g.current_user, deal):
        return jsonify({"error": "You can only add documents to opportunities assigned to you"}), 403

    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "No file uploaded"}), 400
    ext = upload.filename.rsplit(".", 1)[-1].lower() if "." in upload.filename else ""
    if ext not in ALLOWED_DOC_EXTENSIONS:
        return jsonify({"error": f"File type .{ext} isn't allowed. "
                                  f"Allowed: {', '.join(sorted(ALLOWED_DOC_EXTENSIONS))}"}), 400

    safe_name = secure_filename(upload.filename) or f"file.{ext}"
    stored_name = f"{uuid.uuid4().hex}_{safe_name}"
    deal_dir = os.path.join(UPLOAD_DIR, str(deal_id))
    os.makedirs(deal_dir, exist_ok=True)
    stored_path = os.path.join(deal_dir, stored_name)
    upload.save(stored_path)
    size_bytes = os.path.getsize(stored_path)

    user = g.current_user
    cur = db.execute(
        """INSERT INTO documents (deal_id, filename, stored_path, content_type, size_bytes, uploaded_by)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (deal_id, safe_name, stored_path, upload.content_type or "", size_bytes,
         user.get("full_name") or user.get("username", "")),
    )
    new_id = cur.fetchone()["id"]
    db.commit()
    row = db.execute("SELECT * FROM documents WHERE id = %s", (new_id,)).fetchone()
    return jsonify(doc_to_dict(row)), 201


@app.route("/api/documents/<int:doc_id>/download", methods=["GET"])
@login_required()
def download_document(doc_id):
    db = get_db()
    row = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
    if not row:
        return jsonify({"error": "Document not found"}), 404
    return send_file(row["stored_path"], as_attachment=True, download_name=row["filename"])


@app.route("/api/documents/<int:doc_id>", methods=["DELETE"])
@login_required(roles=("admin", "account_manager"))
def delete_document(doc_id):
    db = get_db()
    row = db.execute(
        """SELECT documents.*, deals.assigned_am FROM documents
           JOIN deals ON deals.id = documents.deal_id WHERE documents.id = %s""",
        (doc_id,),
    ).fetchone()
    if not row:
        return jsonify({"error": "Document not found"}), 404
    user = g.current_user
    if user["role"] != "admin" and (row["assigned_am"] or "") != (user["full_name"] or ""):
        return jsonify({"error": "You can only delete documents on opportunities assigned to you"}), 403
    try:
        os.remove(row["stored_path"])
    except OSError:
        pass  # already gone from disk - still clean up the DB row
    db.execute("DELETE FROM documents WHERE id = %s", (doc_id,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Weekly Plans ("My Weekly Plan" - per-AM, per-week visit plan reviewed in the
# weekly meeting: one row per planned customer visit, Mon-Fri, with an
# optional attached image/PDF proof of the visit)
# --------------------------------------------------------------------------
WEEKLY_PLAN_DAYS = ("mon", "tue", "wed", "thu", "fri")
ALLOWED_PLAN_ATTACHMENT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg"}


def weekly_plan_to_dict(row):
    return {
        "id": row["id"],
        "am_full_name": row["am_full_name"],
        "week_start": row["week_start"],
        "day": row["day"],
        "customer": row["customer"] or "",
        "topic": row["topic"] or "",
        "goal": row["goal"] or "",
        "attachment_filename": row["attachment_filename"] or "",
        "has_attachment": bool(row["attachment_stored_path"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _can_view_weekly_plan(user, am_full_name):
    if user["role"] in ("admin", "management"):
        return True
    return user["role"] == "account_manager" and (user["full_name"] or "") == am_full_name


@app.route("/api/weekly_plan", methods=["GET"])
@login_required(roles=("admin", "account_manager", "management"))
def get_weekly_plan():
    db = get_db()
    user = g.current_user
    week_start = request.args.get("week_start", "")
    if not week_start:
        return jsonify({"error": "week_start is required"}), 400
    am = request.args.get("am", "")
    if user["role"] == "account_manager":
        am = user["full_name"] or ""
    if am:
        rows = db.execute(
            "SELECT * FROM weekly_plans WHERE week_start = %s AND am_full_name = %s "
            "ORDER BY array_position(ARRAY['mon','tue','wed','thu','fri'], day), id",
            (week_start, am),
        ).fetchall()
    else:
        # Admin/management with no am filter - the full team's plan for that week.
        rows = db.execute(
            "SELECT * FROM weekly_plans WHERE week_start = %s "
            "ORDER BY am_full_name, array_position(ARRAY['mon','tue','wed','thu','fri'], day), id",
            (week_start,),
        ).fetchall()
    return jsonify({"week_start": week_start, "entries": [weekly_plan_to_dict(r) for r in rows]})


@app.route("/api/weekly_plan/customers", methods=["GET"])
@login_required(roles=("admin", "account_manager", "management"))
def get_weekly_plan_customers():
    """Customer picker source for the plan form: this AM's managed accounts (whether or not
    they have an opportunity yet), plus any customer on their Tracker deals or Account
    Coverage list. Returns [{name, opp_count}] so the UI can flag accounts with no pipeline."""
    db = get_db()
    user = g.current_user
    am = user["full_name"] if user["role"] == "account_manager" else request.args.get("am", "")
    if not am:
        return jsonify([])
    deal_names = {}
    for r in db.execute(
        "SELECT customer, COUNT(*) AS c FROM deals WHERE assigned_am = %s AND customer != '' GROUP BY customer", (am,)
    ).fetchall():
        deal_names[r["customer"]] = r["c"]
    deals = [(n, _acct_tokens(n), c) for n, c in deal_names.items()]
    out, toks = {}, []

    def add(name, count=None):
        tk = _acct_tokens(name)
        if any(_acct_names_match(tk, t) for t in toks):
            return
        toks.append(tk)
        out[name] = count if count is not None else sum(c for _, dt, c in deals if _acct_names_match(tk, dt))

    my = _visit_am_for_user(db, user) if user["role"] == "account_manager" else None
    if my:  # managed accounts first, so their canonical names win over deal-name variants
        for r in db.execute("SELECT name FROM visit_accounts WHERE am_id = %s ORDER BY id", (my["id"],)).fetchall():
            add(r["name"])
    for n, _, c in deals:
        add(n, c)
    for r in db.execute(
        "SELECT DISTINCT account_name FROM account_coverage WHERE am = %s AND account_name != ''", (am,)
    ).fetchall():
        add(r["account_name"])
    return jsonify([{"name": n, "opp_count": out[n]} for n in sorted(out, key=str.lower)])


@app.route("/api/weekly_plan", methods=["POST"])
@login_required(roles=("account_manager",))
def create_weekly_plan_entry():
    db = get_db()
    user = g.current_user
    data = request.get_json(force=True) or {}
    week_start = (data.get("week_start") or "").strip()
    day = (data.get("day") or "").strip().lower()
    if not week_start or day not in WEEKLY_PLAN_DAYS:
        return jsonify({"error": "week_start and a valid day are required"}), 400
    cur = db.execute(
        """INSERT INTO weekly_plans (am_full_name, week_start, day, customer, topic, goal)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (user["full_name"], week_start, day,
         (data.get("customer") or "").strip(), (data.get("topic") or "").strip(),
         (data.get("goal") or "").strip()),
    )
    new_id = cur.fetchone()["id"]
    db.commit()
    row = db.execute("SELECT * FROM weekly_plans WHERE id = %s", (new_id,)).fetchone()
    return jsonify(weekly_plan_to_dict(row)), 201


def _get_own_weekly_plan_row(db, user, plan_id):
    row = db.execute("SELECT * FROM weekly_plans WHERE id = %s", (plan_id,)).fetchone()
    if not row:
        return None, (jsonify({"error": "Plan entry not found"}), 404)
    if row["am_full_name"] != (user["full_name"] or ""):
        return None, (jsonify({"error": "You can only edit your own plan"}), 403)
    return row, None


@app.route("/api/weekly_plan/<int:plan_id>", methods=["PUT"])
@login_required(roles=("account_manager",))
def update_weekly_plan_entry(plan_id):
    db = get_db()
    row, err = _get_own_weekly_plan_row(db, g.current_user, plan_id)
    if err:
        return err
    data = request.get_json(force=True) or {}
    db.execute(
        """UPDATE weekly_plans SET customer = %s, topic = %s, goal = %s,
           updated_at = CURRENT_TIMESTAMP::text WHERE id = %s""",
        ((data.get("customer") or "").strip(), (data.get("topic") or "").strip(),
         (data.get("goal") or "").strip(), plan_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM weekly_plans WHERE id = %s", (plan_id,)).fetchone()
    return jsonify(weekly_plan_to_dict(row))


@app.route("/api/weekly_plan/<int:plan_id>", methods=["DELETE"])
@login_required(roles=("account_manager",))
def delete_weekly_plan_entry(plan_id):
    db = get_db()
    row, err = _get_own_weekly_plan_row(db, g.current_user, plan_id)
    if err:
        return err
    if row["attachment_stored_path"]:
        try:
            os.remove(row["attachment_stored_path"])
        except OSError:
            pass
    db.execute("DELETE FROM weekly_plans WHERE id = %s", (plan_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/weekly_plan/<int:plan_id>/attachment", methods=["POST"])
@login_required(roles=("account_manager",))
def upload_weekly_plan_attachment(plan_id):
    db = get_db()
    row, err = _get_own_weekly_plan_row(db, g.current_user, plan_id)
    if err:
        return err
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return jsonify({"error": "No file uploaded"}), 400
    ext = upload.filename.rsplit(".", 1)[-1].lower() if "." in upload.filename else ""
    if ext not in ALLOWED_PLAN_ATTACHMENT_EXTENSIONS:
        return jsonify({"error": f"File type .{ext} isn't allowed. "
                                  f"Allowed: {', '.join(sorted(ALLOWED_PLAN_ATTACHMENT_EXTENSIONS))}"}), 400

    if row["attachment_stored_path"]:
        try:
            os.remove(row["attachment_stored_path"])
        except OSError:
            pass

    safe_name = secure_filename(upload.filename) or f"file.{ext}"
    stored_name = f"{uuid.uuid4().hex}_{safe_name}"
    plan_dir = os.path.join(UPLOAD_DIR, "weekly_plans", str(plan_id))
    os.makedirs(plan_dir, exist_ok=True)
    stored_path = os.path.join(plan_dir, stored_name)
    upload.save(stored_path)

    db.execute(
        """UPDATE weekly_plans SET attachment_filename = %s, attachment_stored_path = %s,
           attachment_content_type = %s, updated_at = CURRENT_TIMESTAMP::text WHERE id = %s""",
        (safe_name, stored_path, upload.content_type or "", plan_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM weekly_plans WHERE id = %s", (plan_id,)).fetchone()
    return jsonify(weekly_plan_to_dict(row)), 201


@app.route("/api/weekly_plan/<int:plan_id>/attachment", methods=["GET"])
@login_required(roles=("admin", "account_manager", "management"))
def download_weekly_plan_attachment(plan_id):
    db = get_db()
    row = db.execute("SELECT * FROM weekly_plans WHERE id = %s", (plan_id,)).fetchone()
    if not row or not row["attachment_stored_path"]:
        return jsonify({"error": "Attachment not found"}), 404
    if not _can_view_weekly_plan(g.current_user, row["am_full_name"]):
        return jsonify({"error": "Forbidden"}), 403
    return send_file(row["attachment_stored_path"], as_attachment=True,
                      download_name=row["attachment_filename"])


@app.route("/api/weekly_plan/<int:plan_id>/attachment", methods=["DELETE"])
@login_required(roles=("account_manager",))
def delete_weekly_plan_attachment(plan_id):
    db = get_db()
    row, err = _get_own_weekly_plan_row(db, g.current_user, plan_id)
    if err:
        return err
    if row["attachment_stored_path"]:
        try:
            os.remove(row["attachment_stored_path"])
        except OSError:
            pass
    db.execute(
        """UPDATE weekly_plans SET attachment_filename = '', attachment_stored_path = '',
           attachment_content_type = '', updated_at = CURRENT_TIMESTAMP::text WHERE id = %s""",
        (plan_id,),
    )
    db.commit()
    row = db.execute("SELECT * FROM weekly_plans WHERE id = %s", (plan_id,)).fetchone()
    return jsonify(weekly_plan_to_dict(row))


@app.route("/api/deals/<int:deal_id>/progress", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def update_progress(deal_id):
    data = request.get_json(force=True) or {}
    progress = max(0, min(100, int(data.get("progress", 0))))
    db = get_db()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    if not row:
        return jsonify({"error": "Deal not found"}), 404
    if not can_edit_deal(g.current_user, row):
        return jsonify({"error": "You can only edit opportunities assigned to you"}), 403
    db.execute(
        "UPDATE deals SET progress = %s, updated_at = CURRENT_TIMESTAMP::text WHERE id = %s",
        (progress, deal_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    return jsonify(deal_to_dict(row))


@app.route("/api/deals/<int:deal_id>/stage", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def update_stage(deal_id):
    data = request.get_json(force=True) or {}
    stage = str(data.get("stage") or "").strip()
    if not stage:
        return jsonify({"error": "Stage is required"}), 400
    db = get_db()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    if not row:
        return jsonify({"error": "Deal not found"}), 404
    if not can_edit_deal(g.current_user, row):
        return jsonify({"error": "You can only edit opportunities assigned to you"}), 403
    db.execute("UPDATE deals SET stage = %s, updated_at = CURRENT_TIMESTAMP::text WHERE id = %s", (stage, deal_id))
    db.commit()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    return jsonify(deal_to_dict(row))


@app.route("/api/deals/<int:deal_id>/blocker", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def update_blocker(deal_id):
    data = request.get_json(force=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    if not row:
        return jsonify({"error": "Deal not found"}), 404
    if not can_edit_deal(g.current_user, row):
        return jsonify({"error": "You can only edit opportunities assigned to you"}), 403
    blocked = bool(data.get("is_blocked"))
    proofs = normalize_proofs(json.loads((row["proofs"] if "proofs" in row.keys() else "") or "{}"))
    stage = resolve_stage(db, data, proofs, blocked, row["stage"], row["stage"])
    db.execute(
        """UPDATE deals SET is_blocked = %s, blocker_description = %s, stage = %s,
           updated_at = CURRENT_TIMESTAMP::text WHERE id = %s""",
        (blocked, data.get("blocker_description", ""), stage, deal_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM deals WHERE id = %s", (deal_id,)).fetchone()
    return jsonify(deal_to_dict(row))


# --------------------------------------------------------------------------
# Team Tasks API - the bridge between Sales and Solution / Project / Product.
# Sales (admin/account_manager) create and fully manage tasks on their own deals.
# Cross-functional roles (solution/project/product) may only flip the status and
# edit the note on tasks assigned to their own team - never the task text, the
# team assignment, or any other opportunity field.
# --------------------------------------------------------------------------
NOTIFY_WINDOW_DAYS = 3
NOTIFY_SEVERITY_RANK = {"overdue": 0, "due_soon": 1, "mention": 2}


def _days_until(value):
    """Parse a `YYYY-MM-DD`-ish text date column and return days-from-today, or
    None if unset/unparseable (never surfaced as a notification either way)."""
    if not value:
        return None
    try:
        return (date.fromisoformat(str(value)[:10]) - date.today()).days
    except ValueError:
        return None


@app.route("/api/notifications", methods=["GET"])
@login_required()
def get_notifications():
    """Per-user notifications: for account managers, their own opportunities'
    target PO/revenue dates that are overdue or coming up. Computed fresh on every call rather than
    stored, since it's cheap and always exactly reflects current data."""
    db = get_db()
    user = g.current_user
    full_name = (user.get("full_name") or "").strip()
    if not full_name:
        return jsonify([])

    notifications = []

    if user["role"] == "account_manager":
        deal_rows = db.execute(
            "SELECT id, deal_name, customer, expected_po_date, expected_revenue_date "
            "FROM deals WHERE assigned_am = %s",
            (full_name,),
        ).fetchall()
        for dr in deal_rows:
            for field, label in (
                ("expected_po_date", "Target PO date approaching"),
                ("expected_revenue_date", "Target revenue date approaching"),
            ):
                delta = _days_until(dr[field])
                if delta is None:
                    continue
                if delta < 0:
                    severity = "overdue"
                elif delta <= NOTIFY_WINDOW_DAYS:
                    severity = "due_soon"
                else:
                    continue
                notifications.append({
                    "id": f"deal-{dr['id']}-{field}",
                    "type": severity,
                    "task_id": None,
                    "deal_id": dr["id"],
                    "title": label,
                    "deal_name": dr["deal_name"],
                    "customer": dr["customer"] or "",
                    "due": dr[field] or "",
                    "days": delta,
                    "mentioned": False,
                })

    keys = [n["id"] for n in notifications]

    # Drop tracked state for anything no longer live (task done, date moved
    # outside the notify window, etc.) so this table never accumulates rows
    # for notifications that can't come back.
    if keys:
        db.execute(
            "DELETE FROM notification_state WHERE user_full_name = %s AND NOT (notif_key = ANY(%s))",
            (full_name, keys),
        )
    else:
        db.execute("DELETE FROM notification_state WHERE user_full_name = %s", (full_name,))

    # "Birth" any notification seen for the first time - first_seen_at only ever
    # gets set once per key, via ON CONFLICT DO NOTHING.
    for key in keys:
        db.execute(
            """INSERT INTO notification_state (user_full_name, notif_key) VALUES (%s, %s)
               ON CONFLICT (user_full_name, notif_key) DO NOTHING""",
            (full_name, key),
        )

    state_rows = db.execute(
        "SELECT notif_key, first_seen_at, read_at FROM notification_state "
        "WHERE user_full_name = %s AND notif_key = ANY(%s)",
        (full_name, keys),
    ).fetchall() if keys else []
    state_by_key = {r["notif_key"]: r for r in state_rows}

    # A notification that's sat around for 2 weeks - read or not - is deleted
    # outright rather than left to linger forever.
    cutoff = datetime.utcnow() - timedelta(days=14)
    kept, stale_keys = [], []
    for n in notifications:
        st = state_by_key.get(n["id"])
        if st and st["first_seen_at"] and st["first_seen_at"] < cutoff:
            stale_keys.append(n["id"])
            continue
        n["read"] = bool(st and st["read_at"])
        kept.append(n)
    if stale_keys:
        db.execute(
            "DELETE FROM notification_state WHERE user_full_name = %s AND notif_key = ANY(%s)",
            (full_name, stale_keys),
        )
    db.commit()

    kept.sort(key=lambda n: (NOTIFY_SEVERITY_RANK.get(n["type"], 9), n["days"] if n["days"] is not None else 999))
    return jsonify(kept[:50])


@app.route("/api/notifications/read", methods=["POST"])
@login_required()
def mark_notification_read():
    data = request.get_json(force=True) or {}
    key = str(data.get("id") or "").strip()
    if not key:
        return jsonify({"error": "id is required"}), 400
    db = get_db()
    full_name = (g.current_user.get("full_name") or "").strip()
    db.execute(
        """INSERT INTO notification_state (user_full_name, notif_key, read_at)
           VALUES (%s, %s, CURRENT_TIMESTAMP)
           ON CONFLICT (user_full_name, notif_key) DO UPDATE SET read_at = CURRENT_TIMESTAMP""",
        (full_name, key),
    )
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Visit Tracker: priority-account visit cadence, daily plan/log, blockers.
# All status/plan/overdue values are computed here, never typed.
# --------------------------------------------------------------------------
VISIT_SETTINGS = {
    "tracking_start_date": date(2026, 10, 15),
    "end_date": date(2026, 12, 31),
    "hard_limit_multiple": 2,
    "cadence_days": {"Weekly": 7, "Fortnightly": 14, "Monthly": 30, "Quarterly": 90},
    "holidays": {date(2026, 12, 24), date(2026, 12, 25)},
}
# Activity / status wording is admin-editable (visit_options table); each option carries a
# behavior the rules depend on, so renaming "Done" to e.g. "Completed" changes nothing else:
#   activity behavior: 'visit' (a Done one counts as a visit) | 'other'
#   status behavior:   'planned' | 'done' | 'moved' | 'cancelled'
VISIT_ACTIVITY_BEHAVIORS = ("visit", "other")
VISIT_STATUS_BEHAVIORS = ("planned", "done", "moved", "cancelled")


def _visit_opts():
    """Current dropdown options + the label sets the rules need (cached per request)."""
    cached = getattr(g, "_visit_opts_cache", None)
    if cached is not None:
        return cached
    rows = get_db().execute("SELECT * FROM visit_options ORDER BY sort_order, id").fetchall()
    acts = [{"id": r["id"], "label": r["label"], "behavior": r["behavior"]} for r in rows if r["kind"] == "activity"]
    stats = [{"id": r["id"], "label": r["label"], "behavior": r["behavior"]} for r in rows if r["kind"] == "status"]
    o = {
        "activities": acts, "statuses": stats,
        "activity_labels": [a["label"] for a in acts], "status_labels": [s["label"] for s in stats],
        "visit_acts": {a["label"] for a in acts if a["behavior"] == "visit"},
        "done": {s["label"] for s in stats if s["behavior"] == "done"},
        "planned": {s["label"] for s in stats if s["behavior"] == "planned"},
        "default_planned": next((s["label"] for s in stats if s["behavior"] == "planned"), "Planned"),
        "default_done": next((s["label"] for s in stats if s["behavior"] == "done"), "Done"),
    }
    g._visit_opts_cache = o
    return o
VISIT_ESCALATE_TO = ("PODS Lead", "Group Head", "Management / BOD", "Solution team",
                     "Pricing / finance", "Other")
VISIT_BLOCKER_STATUSES = ("Open", "Escalated", "Resolved")
VISIT_ACCOUNT_TYPES = ("Priority", "Other")
VISIT_ROLES = ("admin", "management", "account_manager")


def visit_today():
    return datetime.now(JAKARTA_TZ).date()


def _parse_iso_date(value):
    try:
        return date.fromisoformat(str(value or "").strip())
    except ValueError:
        return None


def _is_visit_working_day(d):
    s = VISIT_SETTINGS
    return (s["tracking_start_date"] <= d <= s["end_date"]
            and d.weekday() < 5 and d not in s["holidays"])


def _name_tokens(name):
    return {t for t in re.split(r"[^a-z0-9]+", (name or "").lower()) if t}


def _names_match(a, b):
    ta, tb = _name_tokens(a), _name_tokens(b)
    return bool(ta and tb and (ta <= tb or tb <= ta))


def _visit_am_for_user(db, user):
    """The visit-tracker AM this login is: an explicit link wins, otherwise a
    name match (tolerates 'Dimas Aradzna' vs 'Dimas Aradzna Himawan Nugroho')."""
    ams = db.execute("SELECT * FROM visit_account_managers ORDER BY id").fetchall()
    for am in ams:
        if am["user_id"] == user["user_id"]:
            return am
    linked_ids = {am["user_id"] for am in ams if am["user_id"]}
    if user["user_id"] in linked_ids:
        return None
    for am in ams:
        if not am["user_id"] and _names_match(am["name"], user["full_name"]):
            return am
    return None


def _visit_scope(db, user):
    """-> (my_am_row_or_None, sees_all, may_write_any)."""
    if user["role"] == "account_manager":
        return _visit_am_for_user(db, user), False, False
    return None, True, user["role"] == "admin"


def compute_visit_metrics(accounts, tasks, today):
    s = VISIT_SETTINGS
    o = _visit_opts()
    last, nxt = {}, {}
    for t in tasks:
        if t["activity"] not in o["visit_acts"]:
            continue
        d = _parse_iso_date(t["task_date"])
        if not d:
            continue
        aid = t["account_id"]
        if t["status"] in o["done"]:
            if aid not in last or d > last[aid]:
                last[aid] = d
        elif t["status"] in o["planned"] and d >= today:
            if aid not in nxt or d < nxt[aid]:
                nxt[aid] = d
    out = {}
    for a in accounts:
        lv, np_ = last.get(a["id"]), nxt.get(a["id"])
        base = lv or s["tracking_start_date"]
        days_since = max(0, (today - base).days)
        cd = s["cadence_days"][a["cadence"]]
        mult = s["hard_limit_multiple"]
        status = "On track" if days_since <= cd else ("Slipping" if days_since <= cd * mult else "Overdue")
        hard = base + timedelta(days=cd * mult)
        plan = None
        if a["type"] == "Priority":
            plan = "No visit planned" if not np_ else ("Beyond limit" if np_ > hard else "OK")
        out[a["id"]] = {
            "last_visit": lv.isoformat() if lv else None,
            "days_since": days_since,
            "cadence_days": cd,
            "status": status,
            "next_planned_visit": np_.isoformat() if np_ else None,
            "hard_limit_date": hard.isoformat(),
            "plan_check": plan,
            "needs_attention": status != "On track" or plan not in (None, "OK"),
        }
    return out


def _visit_account_dict(a, m):
    return {"id": a["id"], "am_id": a["am_id"], "name": a["name"], "type": a["type"],
            "cadence": a["cadence"], "target_idr_mn": a["target_idr_mn"],
            "mrc_idr_mn": a["mrc_idr_mn"], "note": a["note"] or "", "is_manual": bool(a["is_manual"]), **m}


def _visit_blocker_dict(b, am_name, today):
    due = _parse_iso_date(b["due_date"])
    return {"id": b["id"], "date_raised": b["date_raised"], "am_id": b["am_id"], "am_name": am_name,
            "text": b["text"], "escalate_to": b["escalate_to"], "due_date": b["due_date"] or "",
            "status": b["status"],
            "overdue": bool(due and due < today and b["status"] != "Resolved")}


def _adjacent_working_day(d, step):
    d += timedelta(days=step)
    while d.weekday() >= 5 or d in VISIT_SETTINGS["holidays"]:
        d += timedelta(days=step)
    return d


def _acct_tokens(name):
    """Account name -> comparable token set (PT/Tbk/etc dropped, trailing 's' stemmed so
    'Electronic' matches 'Electronics')."""
    return {t[:-1] if len(t) > 3 and t.endswith("s") else t
            for t in normalize_account_name(name).split()}


def _acct_names_match(a, b):
    ta, tb = _acct_tokens(a) if not isinstance(a, set) else a, _acct_tokens(b) if not isinstance(b, set) else b
    if not ta or not tb:
        return False
    if ta == tb:
        return True
    return min(len(ta), len(tb)) >= 2 and (ta <= tb or tb <= ta)


def _enrich_visit_accounts(db, acct_out, accounts, am_ids, today):
    """Adds: logo flag, yesterday/tomorrow tasks, open-opportunity count/value from the
    tracker, and the matching Account Coverage row (relationship status, champion, notes)."""
    prev_d = _adjacent_working_day(today, -1).isoformat()
    next_d = _adjacent_working_day(today, 1).isoformat()
    day_rows = db.execute(
        "SELECT account_id, task_date, activity, topic, status, outcome FROM visit_tasks "
        "WHERE am_id = ANY(%s) AND task_date IN (%s, %s) ORDER BY id",
        (am_ids, prev_d, next_d)).fetchall() if am_ids else []
    by_acct = {}
    for r in day_rows:
        slot = "prev_day_tasks" if r["task_date"] == prev_d else "next_day_tasks"
        by_acct.setdefault(r["account_id"], {"prev_day_tasks": [], "next_day_tasks": []})[slot].append(
            {"activity": r["activity"], "topic": r["topic"] or "", "status": r["status"], "outcome": r["outcome"] or ""})
    cov = [(_acct_tokens(r["account_name"]), r) for r in db.execute("SELECT * FROM account_coverage").fetchall()]
    deals = [(_acct_tokens(r["customer"]), r) for r in db.execute(
        "SELECT customer, estimated_value FROM deals WHERE customer != ''").fetchall()]
    for a in acct_out:
        toks = _acct_tokens(a["name"])
        t = by_acct.get(a["id"], {"prev_day_tasks": [], "next_day_tasks": []})
        a.update(t)
        a["has_logo"] = bool(next((x["has_logo"] for x in accounts if x["id"] == a["id"]), False))
        matched = [r for tk, r in deals if _acct_names_match(toks, tk)]
        a["opp_count"] = len(matched)
        a["opp_value"] = sum(int(r["estimated_value"] or 0) for r in matched)
        c = next((r for tk, r in cov if _acct_names_match(toks, tk)), None)
        a["cov"] = ({"id": c["id"], "status": c["status"], "is_champion": bool(c["is_champion"]),
                     "notes": c["notes"] or "", "size": c["account_target"] or c["account_size"] or 0}
                    if c else None)


@app.route("/api/visit/overview", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def visit_overview():
    db = get_db()
    user = g.current_user
    my_am, sees_all, may_write_any = _visit_scope(db, user)
    today = visit_today()
    ams = db.execute("SELECT * FROM visit_account_managers ORDER BY id").fetchall()
    if not sees_all:
        ams = [a for a in ams if my_am and a["id"] == my_am["id"]]
    am_ids = [a["id"] for a in ams]
    accounts = db.execute(
        "SELECT id, am_id, name, type, cadence, target_idr_mn, mrc_idr_mn, note, (logo IS NOT NULL) AS has_logo, is_manual "
        "FROM visit_accounts WHERE am_id = ANY(%s) ORDER BY am_id, "
        "CASE type WHEN 'Priority' THEN 0 ELSE 1 END, id", (am_ids,)).fetchall() if am_ids else []
    tasks = db.execute(
        "SELECT account_id, activity, status, task_date FROM visit_tasks WHERE am_id = ANY(%s)",
        (am_ids,)).fetchall() if am_ids else []
    metrics = compute_visit_metrics(accounts, tasks, today)
    logged_ids = {r["am_id"] for r in db.execute(
        "SELECT DISTINCT am_id FROM visit_tasks WHERE task_date = %s", (today.isoformat(),)).fetchall()}
    blockers = db.execute(
        "SELECT * FROM visit_blockers WHERE am_id = ANY(%s) AND status != 'Resolved'",
        (am_ids,)).fetchall() if am_ids else []
    acct_out = [_visit_account_dict(a, metrics[a["id"]]) for a in accounts]
    _enrich_visit_accounts(db, acct_out, accounts, am_ids, today)
    prev_day, next_day = _adjacent_working_day(today, -1), _adjacent_working_day(today, 1)
    am_out, tot = [], {"priority": 0, "on_track": 0, "slipping": 0, "overdue": 0, "no_plan": 0, "open_blockers": 0}
    for am in ams:
        pri = [a for a in acct_out if a["am_id"] == am["id"] and a["type"] == "Priority"]
        row = {"id": am["id"], "name": am["name"], "user_id": am["user_id"],
               "priority": len(pri),
               "on_track": sum(1 for a in pri if a["status"] == "On track"),
               "slipping": sum(1 for a in pri if a["status"] == "Slipping"),
               "overdue": sum(1 for a in pri if a["status"] == "Overdue"),
               "no_plan": sum(1 for a in pri if a["plan_check"] == "No visit planned"),
               "logged_today": am["id"] in logged_ids,
               "open_blockers": sum(1 for b in blockers if b["am_id"] == am["id"])}
        for k, tk in (("priority", "priority"), ("on_track", "on_track"), ("slipping", "slipping"),
                      ("overdue", "overdue"), ("no_plan", "no_plan"), ("open_blockers", "open_blockers")):
            tot[k] += row[tk]
        am_out.append(row)
    return jsonify({
        "today": today.isoformat(), "prev_day": prev_day.isoformat(), "next_day": next_day.isoformat(),
        "tracking_start_date": VISIT_SETTINGS["tracking_start_date"].isoformat(),
        "me": {"am_id": my_am["id"] if my_am else None, "can_write": bool(my_am) or may_write_any,
               "is_admin": user["role"] == "admin", "sees_all": sees_all},
        "enums": {"activities": _visit_opts()["activity_labels"], "task_statuses": _visit_opts()["status_labels"],
                  "activity_opts": _visit_opts()["activities"], "status_opts": _visit_opts()["statuses"],
                  "default_planned": _visit_opts()["default_planned"], "default_done": _visit_opts()["default_done"],
                  "escalate_to": VISIT_ESCALATE_TO, "blocker_statuses": VISIT_BLOCKER_STATUSES,
                  "cadences": list(VISIT_SETTINGS["cadence_days"]), "types": VISIT_ACCOUNT_TYPES},
        "ams": am_out, "accounts": acct_out, "totals": tot,
    })


def _visit_task_dict(t, today):
    d = _parse_iso_date(t["task_date"])
    return {"id": t["id"], "task_date": t["task_date"], "am_id": t["am_id"], "am_name": t["am_name"],
            "account_id": t["account_id"], "account_name": t["account_name"], "activity": t["activity"],
            "topic": t["topic"] or "", "status": t["status"], "outcome": t["outcome"] or "",
            "goal": (t["goal"] if "goal" in t.keys() else "") or "", "deal_id": t["deal_id"] if "deal_id" in t.keys() else None,
            "moved_to": (t["moved_to"] if "moved_to" in t.keys() else "") or "",
            "not_updated": bool(d and d < today and t["status"] in _visit_opts()["planned"])}


_VISIT_TASK_SELECT = """SELECT t.*, a.name AS account_name, m.name AS am_name, d.deal_name AS deal_name FROM visit_tasks t
    LEFT JOIN deals d ON d.id = t.deal_id
    JOIN visit_accounts a ON a.id = t.account_id JOIN visit_account_managers m ON m.id = t.am_id"""


@app.route("/api/visit/tasks", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def visit_list_tasks():
    db = get_db()
    my_am, sees_all, _ = _visit_scope(db, g.current_user)
    where, params = [], []
    if not sees_all:
        if not my_am:
            return jsonify([])
        where.append("t.am_id = %s"); params.append(my_am["id"])
    args = request.args
    for key, col in (("am_id", "t.am_id"), ("account_id", "t.account_id"),
                     ("status", "t.status"), ("activity", "t.activity")):
        if args.get(key):
            where.append(f"{col} = %s"); params.append(args[key])
    if args.get("date_from"):
        where.append("t.task_date >= %s"); params.append(args["date_from"])
    if args.get("date_to"):
        where.append("t.task_date <= %s"); params.append(args["date_to"])
    sql = _VISIT_TASK_SELECT + (" WHERE " + " AND ".join(where) if where else "") + \
        " ORDER BY t.task_date DESC, t.id DESC LIMIT 500"
    today = visit_today()
    return jsonify([_visit_task_dict(r, today) for r in db.execute(sql, params).fetchall()])


def _visit_write_guard(db, user, am_id_requested):
    """-> (am_id, error_response). AMs write only as themselves; admin as anyone."""
    if user["role"] == "management":
        return None, (jsonify({"error": "Management is read-only here"}), 403)
    if user["role"] == "account_manager":
        my_am = _visit_am_for_user(db, user)
        if not my_am:
            return None, (jsonify({"error": "Your login isn't linked to a Visit Tracker account manager yet - ask the admin"}), 403)
        return my_am["id"], None
    if not am_id_requested:
        return None, (jsonify({"error": "am_id is required"}), 400)
    return int(am_id_requested), None


def _validate_visit_task(db, data, am_id):
    task_date = _parse_iso_date(data.get("task_date"))
    if not task_date:
        return None, "A valid date is required"
    o = _visit_opts()
    activity, status = data.get("activity"), data.get("status") or o["default_planned"]
    if activity not in o["activity_labels"]:
        return None, "Pick an activity from the list"
    if status not in o["status_labels"]:
        return None, "Pick a status from the list"
    acct = db.execute("SELECT * FROM visit_accounts WHERE id = %s", (data.get("account_id"),)).fetchone()
    if not acct or acct["am_id"] != am_id:
        return None, "Pick one of this account manager's own accounts"
    deal_id = data.get("deal_id") or None
    if deal_id and not db.execute("SELECT 1 FROM deals WHERE id = %s", (deal_id,)).fetchone():
        return None, "That opportunity doesn't exist"
    moved_to = (data.get("moved_to") or "").strip()
    if moved_to and not _parse_iso_date(moved_to):
        return None, "The new date is not a valid date"
    return {"task_date": task_date, "activity": activity, "status": status, "account_id": acct["id"],
            "topic": (data.get("topic") or "").strip(), "outcome": (data.get("outcome") or "").strip(),
            "goal": (data.get("goal") or "").strip(), "deal_id": deal_id, "moved_to": moved_to}, None


def _roll_moved_task(db, am_id, v):
    """A task marked Moved with a new date gets a fresh Planned copy on that date (once)."""
    o = _visit_opts()
    beh = next((s["behavior"] for s in o["statuses"] if s["label"] == v["status"]), "")
    if beh != "moved" or not v["moved_to"]:
        return
    if db.execute("""SELECT 1 FROM visit_tasks WHERE task_date=%s AND am_id=%s AND account_id=%s AND activity=%s AND topic=%s""",
                  (v["moved_to"], am_id, v["account_id"], v["activity"], v["topic"])).fetchone():
        return
    db.execute(
        """INSERT INTO visit_tasks (task_date, am_id, account_id, activity, topic, status, outcome, goal, deal_id)
           VALUES (%s, %s, %s, %s, %s, %s, '', %s, %s)""",
        (v["moved_to"], am_id, v["account_id"], v["activity"], v["topic"], o["default_planned"], v["goal"], v["deal_id"]))


@app.route("/api/visit/tasks", methods=["POST"])
@login_required(roles=VISIT_ROLES)
def visit_create_task():
    db = get_db()
    data = request.get_json(force=True) or {}
    am_id, err = _visit_write_guard(db, g.current_user, data.get("am_id"))
    if err:
        return err
    v, msg = _validate_visit_task(db, data, am_id)
    if msg:
        return jsonify({"error": msg}), 400
    new_id = db.execute(
        """INSERT INTO visit_tasks (task_date, am_id, account_id, activity, topic, status, outcome, goal, deal_id, moved_to)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (v["task_date"].isoformat(), am_id, v["account_id"], v["activity"], v["topic"], v["status"], v["outcome"],
         v["goal"], v["deal_id"], v["moved_to"]),
    ).fetchone()["id"]
    _roll_moved_task(db, am_id, v)
    db.commit()
    row = db.execute(_VISIT_TASK_SELECT + " WHERE t.id = %s", (new_id,)).fetchone()
    resp = _visit_task_dict(row, visit_today())
    if not _is_visit_working_day(v["task_date"]):
        resp["warning"] = "That date is outside the tracked working days (15 Oct - 31 Dec, Mon-Fri, excl. 24-25 Dec)"
    return jsonify(resp), 201


def _own_visit_task(db, user, task_id):
    row = db.execute("SELECT * FROM visit_tasks WHERE id = %s", (task_id,)).fetchone()
    if not row:
        return None, (jsonify({"error": "Task not found"}), 404)
    am_id, err = _visit_write_guard(db, user, row["am_id"])
    if err:
        return None, err
    if am_id != row["am_id"]:
        return None, (jsonify({"error": "You can only change your own tasks"}), 403)
    return row, None


@app.route("/api/visit/tasks/<int:task_id>", methods=["PUT"])
@login_required(roles=VISIT_ROLES)
def visit_update_task(task_id):
    db = get_db()
    row, err = _own_visit_task(db, g.current_user, task_id)
    if err:
        return err
    data = request.get_json(force=True) or {}
    v, msg = _validate_visit_task(db, data, row["am_id"])
    if msg:
        return jsonify({"error": msg}), 400
    db.execute(
        """UPDATE visit_tasks SET task_date=%s, account_id=%s, activity=%s, topic=%s, status=%s,
           outcome=%s, goal=%s, deal_id=%s, moved_to=%s, updated_at=CURRENT_TIMESTAMP::text WHERE id=%s""",
        (v["task_date"].isoformat(), v["account_id"], v["activity"], v["topic"], v["status"], v["outcome"],
         v["goal"], v["deal_id"], v["moved_to"], task_id))
    _roll_moved_task(db, row["am_id"], v)
    db.commit()
    r = db.execute(_VISIT_TASK_SELECT + " WHERE t.id = %s", (task_id,)).fetchone()
    resp = _visit_task_dict(r, visit_today())
    if not _is_visit_working_day(v["task_date"]):
        resp["warning"] = "That date is outside the tracked working days (15 Oct - 31 Dec, Mon-Fri, excl. 24-25 Dec)"
    return jsonify(resp)


@app.route("/api/visit/tasks/<int:task_id>", methods=["DELETE"])
@login_required(roles=VISIT_ROLES)
def visit_delete_task(task_id):
    db = get_db()
    _, err = _own_visit_task(db, g.current_user, task_id)
    if err:
        return err
    db.execute("DELETE FROM visit_tasks WHERE id = %s", (task_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/blockers", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def visit_list_blockers():
    db = get_db()
    my_am, sees_all, _ = _visit_scope(db, g.current_user)
    if not sees_all and not my_am:
        return jsonify([])
    rows = db.execute(
        """SELECT b.*, m.name AS am_name FROM visit_blockers b JOIN visit_account_managers m ON m.id = b.am_id
           WHERE (%s OR b.am_id = %s) ORDER BY (b.status = 'Resolved'), b.due_date, b.id DESC""",
        (sees_all, my_am["id"] if my_am else 0)).fetchall()
    today = visit_today()
    return jsonify([_visit_blocker_dict(r, r["am_name"], today) for r in rows])


def _validate_visit_blocker(data):
    text = (data.get("text") or "").strip()
    if not text:
        return None, "Describe the blocker (one sentence, include the account)"
    esc, status = data.get("escalate_to"), data.get("status") or "Open"
    if esc not in VISIT_ESCALATE_TO:
        return None, "Pick who to escalate to from the list"
    if status not in VISIT_BLOCKER_STATUSES:
        return None, "Pick a status from the list"
    due = (data.get("due_date") or "").strip()
    if not due or not _parse_iso_date(due):
        return None, "Every blocker needs a due date"
    return {"text": text, "escalate_to": esc, "status": status, "due_date": due}, None


@app.route("/api/visit/blockers", methods=["POST"])
@login_required(roles=VISIT_ROLES)
def visit_create_blocker():
    db = get_db()
    data = request.get_json(force=True) or {}
    am_id, err = _visit_write_guard(db, g.current_user, data.get("am_id"))
    if err:
        return err
    v, msg = _validate_visit_blocker(data)
    if msg:
        return jsonify({"error": msg}), 400
    new_id = db.execute(
        """INSERT INTO visit_blockers (date_raised, am_id, text, escalate_to, due_date, status)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (visit_today().isoformat(), am_id, v["text"], v["escalate_to"], v["due_date"], v["status"])).fetchone()["id"]
    db.commit()
    return jsonify({"id": new_id}), 201


def _own_visit_blocker(db, user, blocker_id):
    row = db.execute("SELECT * FROM visit_blockers WHERE id = %s", (blocker_id,)).fetchone()
    if not row:
        return None, (jsonify({"error": "Blocker not found"}), 404)
    am_id, err = _visit_write_guard(db, user, row["am_id"])
    if err:
        return None, err
    if am_id != row["am_id"]:
        return None, (jsonify({"error": "You can only change your own blockers"}), 403)
    return row, None


@app.route("/api/visit/blockers/<int:blocker_id>", methods=["PUT"])
@login_required(roles=VISIT_ROLES)
def visit_update_blocker(blocker_id):
    db = get_db()
    row, err = _own_visit_blocker(db, g.current_user, blocker_id)
    if err:
        return err
    v, msg = _validate_visit_blocker(request.get_json(force=True) or {})
    if msg:
        return jsonify({"error": msg}), 400
    db.execute("UPDATE visit_blockers SET text=%s, escalate_to=%s, due_date=%s, status=%s WHERE id=%s",
               (v["text"], v["escalate_to"], v["due_date"], v["status"], blocker_id))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/blockers/<int:blocker_id>", methods=["DELETE"])
@login_required(roles=VISIT_ROLES)
def visit_delete_blocker(blocker_id):
    db = get_db()
    _, err = _own_visit_blocker(db, g.current_user, blocker_id)
    if err:
        return err
    db.execute("DELETE FROM visit_blockers WHERE id = %s", (blocker_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/accounts/<int:account_id>/logo", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def visit_account_logo(account_id):
    row = get_db().execute("SELECT logo, logo_type FROM visit_accounts WHERE id = %s", (account_id,)).fetchone()
    if not row or row["logo"] is None:
        return jsonify({"error": "No logo"}), 404
    resp = app.response_class(bytes(row["logo"]), mimetype=row["logo_type"] or "image/png")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


def _can_edit_visit_account(db, user, account_id):
    acct = db.execute("SELECT am_id FROM visit_accounts WHERE id = %s", (account_id,)).fetchone()
    if not acct:
        return False, (jsonify({"error": "Account not found"}), 404)
    if user["role"] == "admin":
        return True, None
    if user["role"] == "account_manager":
        my = _visit_am_for_user(db, user)
        if my and my["id"] == acct["am_id"]:
            return True, None
    return False, (jsonify({"error": "Only the admin or this account's AM can change this"}), 403)


@app.route("/api/visit/accounts/<int:account_id>/logo", methods=["POST"])
@login_required(roles=VISIT_ROLES)
def visit_upload_logo(account_id):
    db = get_db()
    ok, err = _can_edit_visit_account(db, g.current_user, account_id)
    if not ok:
        return err
    up = request.files.get("file")
    if not up or not up.filename:
        return jsonify({"error": "No file uploaded"}), 400
    ext = up.filename.rsplit(".", 1)[-1].lower() if "." in up.filename else ""
    types = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
    if ext not in types:
        return jsonify({"error": "Logo must be a PNG, JPG, WEBP or GIF image"}), 400
    data = up.read()
    if len(data) > 1_000_000:
        return jsonify({"error": "Logo must be under 1 MB"}), 400
    db.execute("UPDATE visit_accounts SET logo = %s, logo_type = %s WHERE id = %s", (data, types[ext], account_id))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/accounts/<int:account_id>/logo", methods=["DELETE"])
@login_required(roles=VISIT_ROLES)
def visit_delete_logo(account_id):
    db = get_db()
    ok, err = _can_edit_visit_account(db, g.current_user, account_id)
    if not ok:
        return err
    db.execute("UPDATE visit_accounts SET logo = NULL, logo_type = '' WHERE id = %s", (account_id,))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/analytics", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def visit_analytics():
    """Trend data for the Overview charts: visits done per week, what the team spent its
    time on, and how many AMs logged each recent working day."""
    db = get_db()
    my_am, sees_all, _ = _visit_scope(db, g.current_user)
    today = visit_today()
    ams = db.execute("SELECT * FROM visit_account_managers ORDER BY id").fetchall()
    if not sees_all:
        ams = [a for a in ams if my_am and a["id"] == my_am["id"]]
    am_ids = [a["id"] for a in ams]
    if not am_ids:
        return jsonify({"weeks": [], "ams": [], "activity_mix": {}, "daily_logging": []})
    monday = today - timedelta(days=today.weekday())
    weeks = [monday - timedelta(days=7 * i) for i in range(7, -1, -1)]
    rows = db.execute(
        "SELECT am_id, task_date, activity, status FROM visit_tasks WHERE am_id = ANY(%s) AND task_date >= %s",
        (am_ids, weeks[0].isoformat())).fetchall()
    per_week = {a["id"]: [0] * len(weeks) for a in ams}
    mix = {}
    cutoff = (today - timedelta(days=30)).isoformat()
    logged = {}
    for r in rows:
        d = _parse_iso_date(r["task_date"])
        if not d:
            continue
        if r["activity"] in _visit_opts()["visit_acts"] and r["status"] in _visit_opts()["done"]:
            wi = (d - weeks[0]).days // 7
            if 0 <= wi < len(weeks):
                per_week[r["am_id"]][wi] += 1
        if r["status"] in _visit_opts()["done"] and r["task_date"] >= cutoff:
            mix[r["activity"]] = mix.get(r["activity"], 0) + 1
        logged.setdefault(r["task_date"], set()).add(r["am_id"])
    days, d = [], today
    while len(days) < 10:
        if d.weekday() < 5 and d not in VISIT_SETTINGS["holidays"] and d >= VISIT_SETTINGS["tracking_start_date"]:
            days.append(d)
        d -= timedelta(days=1)
        if d < VISIT_SETTINGS["tracking_start_date"]:
            break
    days.reverse()
    return jsonify({
        "weeks": [w.isoformat() for w in weeks],
        "ams": [{"id": a["id"], "name": a["name"], "visits": per_week[a["id"]]} for a in ams],
        "activity_mix": mix,
        "daily_logging": [{"date": x.isoformat(), "logged": len(logged.get(x.isoformat(), set())), "of": len(ams)} for x in days],
    })


def _sync_visit_accounts_from_coverage(db):
    """Account Coverage's master import is the account registry: make sure every
    account it lists under a Visit Tracker AM also exists as a visit account
    (new ones start as 'Other', Monthly if they have a 2026 target else Quarterly).
    Existing visit accounts keep their type, cadence and logo."""
    ams = db.execute("SELECT * FROM visit_account_managers").fetchall()
    existing = db.execute("SELECT id, am_id, name FROM visit_accounts").fetchall()
    toks = [(_acct_tokens(r["name"]), r) for r in existing]
    added = 0
    for c in db.execute("SELECT * FROM account_coverage WHERE source IN ('master', 'performance')").fetchall():
        am = next((a for a in ams if _names_match(a["name"], c["am"])), None)
        if not am:
            continue
        ct = _acct_tokens(c["account_name"])
        if any(_acct_names_match(ct, tk) for tk, _ in toks):
            continue
        cad = "Monthly" if (c["account_target"] or 0) > 0 else "Quarterly"
        row = db.execute(
            """INSERT INTO visit_accounts (am_id, name, type, cadence, target_idr_mn, note)
               VALUES (%s, %s, 'Other', %s, %s, 'Added from Account Coverage') ON CONFLICT (name) DO NOTHING RETURNING id""",
            (am["id"], c["account_name"], cad, (c["account_target"] or None))).fetchone()
        if row:
            toks.append((ct, {"id": row["id"]}))
            added += 1
    return added


@app.route("/api/visit/sync_accounts", methods=["POST"])
@login_required(roles=("admin",))
def visit_sync_accounts():
    db = get_db()
    added = _sync_visit_accounts_from_coverage(db)
    db.commit()
    return jsonify({"ok": True, "added": added})


@app.route("/api/visit/import_log", methods=["POST"])
@login_required(roles=("admin",))
def visit_import_log():
    """Import the daily log from MLTR_Sales_Tracker_2026.xlsx (one sheet per AM, header row
    Date | Account | Activity | Task / topic | Status | Outcome / next step)."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server"}), 500
    up = request.files.get("file")
    if not up:
        return jsonify({"error": "No file uploaded"}), 400
    try:
        wb = load_workbook(up, data_only=True)
    except Exception as exc:
        return jsonify({"error": f"Could not read this file as .xlsx ({exc})"}), 400
    db = get_db()
    ams = db.execute("SELECT * FROM visit_account_managers").fetchall()
    accts = db.execute("SELECT id, am_id, name FROM visit_accounts").fetchall()
    imported = dupes = 0
    skipped = []
    for ws in wb.worksheets:
        rows = list(ws.iter_rows(values_only=True))
        if not rows or not rows[0]:
            continue
        am = next((a for a in ams if _names_match(a["name"], str(rows[0][0] or ""))), None)
        hdr = next((i for i, r in enumerate(rows) if r and str(r[0] or "").strip() == "Date"
                    and str(r[1] or "").strip() == "Account"), None)
        if not am or hdr is None:
            continue
        mine = [a for a in accts if a["am_id"] == am["id"]]
        for r in rows[hdr + 1:]:
            if not r or r[0] is None:
                continue
            d = r[0].date() if hasattr(r[0], "date") else _parse_iso_date(r[0])
            name, activity = str(r[1] or "").strip(), str(r[2] or "").strip()
            status = str(r[4] or "").strip() or _visit_opts()["default_planned"]
            acct = next((a for a in mine if a["name"].lower() == name.lower()), None) or \
                next((a for a in mine if _acct_names_match(a["name"], name)), None)
            if not d or not acct or activity not in _visit_opts()["activity_labels"] or status not in _visit_opts()["status_labels"]:
                skipped.append(f"{ws.title}: {name or '(blank)'} / {activity}")
                continue
            topic, outcome = str(r[3] or "").strip(), str(r[5] or "").strip()
            if db.execute("""SELECT 1 FROM visit_tasks WHERE task_date=%s AND am_id=%s AND account_id=%s
                             AND activity=%s AND topic=%s""", (d.isoformat(), am["id"], acct["id"], activity, topic)).fetchone():
                dupes += 1
                continue
            db.execute(
                """INSERT INTO visit_tasks (task_date, am_id, account_id, activity, topic, status, outcome)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (d.isoformat(), am["id"], acct["id"], activity, topic, status, outcome))
            imported += 1
    db.commit()
    return jsonify({"ok": True, "imported": imported, "duplicates": dupes, "skipped": skipped[:20]})


def _visit_option_usage(db, kind, label):
    col = "activity" if kind == "activity" else "status"
    return db.execute(f"SELECT COUNT(*) AS c FROM visit_tasks WHERE {col} = %s", (label,)).fetchone()["c"]


def _check_option_invariants(db, kind):
    """The rules need at least one 'visit' activity, and one planned + one done status."""
    rows = db.execute("SELECT behavior FROM visit_options WHERE kind = %s", (kind,)).fetchall()
    have = {r["behavior"] for r in rows}
    if kind == "activity" and "visit" not in have:
        return "Keep at least one activity that counts as a visit"
    if kind == "status" and not {"planned", "done"} <= have:
        return "Keep at least one 'planned' and one 'done' status"
    return None


@app.route("/api/visit/options", methods=["GET"])
@login_required(roles=("admin",))
def visit_get_options():
    db = get_db()
    o = _visit_opts()
    for lst, kind in ((o["activities"], "activity"), (o["statuses"], "status")):
        for it in lst:
            it["in_use"] = _visit_option_usage(db, kind, it["label"])
    return jsonify({"activities": o["activities"], "statuses": o["statuses"]})


@app.route("/api/visit/options", methods=["POST"])
@login_required(roles=("admin",))
def visit_add_option():
    db = get_db()
    data = request.get_json(force=True) or {}
    kind, label, beh = data.get("kind"), (data.get("label") or "").strip(), data.get("behavior")
    allowed = VISIT_ACTIVITY_BEHAVIORS if kind == "activity" else VISIT_STATUS_BEHAVIORS
    if kind not in ("activity", "status") or not label or beh not in allowed:
        return jsonify({"error": "Name and behavior are required"}), 400
    if db.execute("SELECT 1 FROM visit_options WHERE kind = %s AND lower(label) = lower(%s)", (kind, label)).fetchone():
        return jsonify({"error": "That name already exists"}), 409
    nxt = db.execute("SELECT COALESCE(MAX(sort_order), 0) + 1 AS n FROM visit_options").fetchone()["n"]
    db.execute("INSERT INTO visit_options (kind, label, behavior, sort_order) VALUES (%s, %s, %s, %s)", (kind, label, beh, nxt))
    db.commit()
    return jsonify({"ok": True}), 201


@app.route("/api/visit/options/<int:opt_id>", methods=["PUT"])
@login_required(roles=("admin",))
def visit_update_option(opt_id):
    db = get_db()
    row = db.execute("SELECT * FROM visit_options WHERE id = %s", (opt_id,)).fetchone()
    if not row:
        return jsonify({"error": "Option not found"}), 404
    data = request.get_json(force=True) or {}
    label = (data.get("label", row["label"]) or "").strip()
    beh = data.get("behavior", row["behavior"])
    allowed = VISIT_ACTIVITY_BEHAVIORS if row["kind"] == "activity" else VISIT_STATUS_BEHAVIORS
    if not label or beh not in allowed:
        return jsonify({"error": "Invalid name or behavior"}), 400
    if label.lower() != row["label"].lower() and db.execute(
            "SELECT 1 FROM visit_options WHERE kind = %s AND lower(label) = lower(%s) AND id != %s",
            (row["kind"], label, opt_id)).fetchone():
        return jsonify({"error": "That name already exists"}), 409
    db.execute("UPDATE visit_options SET label = %s, behavior = %s WHERE id = %s", (label, beh, opt_id))
    err = _check_option_invariants(db, row["kind"])
    if err:
        db.rollback()
        return jsonify({"error": err}), 400
    if label != row["label"]:  # tasks store the label text - carry them along with the rename
        col = "activity" if row["kind"] == "activity" else "status"
        db.execute(f"UPDATE visit_tasks SET {col} = %s WHERE {col} = %s", (label, row["label"]))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/options/<int:opt_id>", methods=["DELETE"])
@login_required(roles=("admin",))
def visit_delete_option(opt_id):
    db = get_db()
    row = db.execute("SELECT * FROM visit_options WHERE id = %s", (opt_id,)).fetchone()
    if not row:
        return jsonify({"error": "Option not found"}), 404
    used = _visit_option_usage(db, row["kind"], row["label"])
    if used:
        return jsonify({"error": f"{used} task(s) use \"{row['label']}\" - rename it instead, or change those tasks first"}), 409
    db.execute("DELETE FROM visit_options WHERE id = %s", (opt_id,))
    err = _check_option_invariants(db, row["kind"])
    if err:
        db.rollback()
        return jsonify({"error": err}), 400
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/priority", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def visit_set_priority():
    """An AM (or the admin) chooses which of an AM's accounts are priority accounts.
    Newly-priority accounts become Weekly; accounts dropped from priority fall back to
    Monthly (if they have a 2026 target) or Quarterly."""
    db = get_db()
    user = g.current_user
    data = request.get_json(force=True) or {}
    am_id = data.get("am_id")
    if user["role"] == "account_manager":
        my = _visit_am_for_user(db, user)
        if not my:
            return jsonify({"error": "Your login isn't linked to an account manager yet"}), 403
        am_id = my["id"]
    if not am_id:
        return jsonify({"error": "am_id is required"}), 400
    chosen = {int(x) for x in (data.get("priority_ids") or [])}
    accts = db.execute("SELECT * FROM visit_accounts WHERE am_id = %s", (am_id,)).fetchall()
    own = {a["id"] for a in accts}
    if not chosen <= own:
        return jsonify({"error": "You can only choose from this account manager's own accounts"}), 400
    changed = 0
    for a in accts:
        want = "Priority" if a["id"] in chosen else "Other"
        if a["type"] == want:
            continue
        cad = "Weekly" if want == "Priority" else ("Monthly" if a["target_idr_mn"] else "Quarterly")
        db.execute("UPDATE visit_accounts SET type = %s, cadence = %s WHERE id = %s", (want, cad, a["id"]))
        changed += 1
    db.commit()
    return jsonify({"ok": True, "changed": changed, "priority": len(chosen)})


# --------------------------------------------------------------------------
# Weekly plan meeting (Mon 09:00, 60 min): Review last week, Plan Mon-Fri, Blocker & escalation.
# One sheet per account manager; the board shows who is ready before the meeting.
# --------------------------------------------------------------------------
WEEKLY_CHECK_KEYS = ("b_dashboard", "b_salesforce", "b_plan", "b_blocker",
                     "a_plan", "a_calendar", "a_blocker", "a_changes", "no_blocker")
WEEKLY_ATTENDANCE = ("attended", "written", "absent")


def _week_monday(value):
    d = _parse_iso_date(value) or visit_today()
    return d - timedelta(days=d.weekday())


def _week_required_days(mon):
    return [mon + timedelta(days=i) for i in range(5)
            if (mon + timedelta(days=i)) not in VISIT_SETTINGS["holidays"]]


def _weekly_scope_ams(db, user):
    my_am, sees_all, may_write_any = _visit_scope(db, user)
    ams = db.execute("SELECT * FROM visit_account_managers ORDER BY id").fetchall()
    if not sees_all:
        ams = [a for a in ams if my_am and a["id"] == my_am["id"]]
    return ams, my_am, sees_all, may_write_any


def _weekly_signals(am, mon, today, tasks, accounts, blockers, checks, attendance, update):
    o = _visit_opts()
    last_mon = mon - timedelta(days=7)
    iso = lambda d: d.isoformat()
    lw = [t for t in tasks if iso(last_mon) <= t["task_date"] < iso(mon)]
    tw = [t for t in tasks if iso(mon) <= t["task_date"] < iso(mon + timedelta(days=7))]
    done = sum(1 for t in lw if t["status"] in o["done"])
    unupdated = sum(1 for t in lw if t["status"] in o["planned"])
    required = _week_required_days(mon)
    planned_days = {t["task_date"] for t in tw}
    days_planned = sum(1 for d in required if iso(d) in planned_days)
    pri = [a for a in accounts if a["type"] == "Priority"]
    pri_ok = 0
    for a in pri:
        if any(t["account_id"] == a["id"] and t["activity"] in o["visit_acts"] and
               (t["status"] in o["planned"] or t["status"] in o["done"]) for t in tw):
            pri_ok += 1
    open_b = [b for b in blockers if b["status"] != "Resolved"]
    no_blocker = checks.get("no_blocker", False)
    if open_b:
        blocker_state = "ready" if all(b["due_date"] and b["escalate_to"] for b in open_b) else "missing"
    else:
        blocker_state = "none_declared" if no_blocker else "not_declared"
    return {
        "am_id": am["id"], "name": am["name"],
        "last_week": {"total": len(lw), "done": done, "unupdated": unupdated,
                      "moved": sum(1 for t in lw if any(s["label"] == t["status"] and s["behavior"] == "moved" for s in o["statuses"])),
                      "updated": bool(lw) and unupdated == 0},
        "week_plan": {"days_planned": days_planned, "days_required": len(required), "tasks": len(tw),
                      "ready": days_planned == len(required) and len(required) > 0},
        "priority": {"total": len(pri), "planned_or_done": pri_ok, "ready": len(pri) == pri_ok},
        "blockers": {"open": len(open_b), "state": blocker_state},
        "checks": checks, "attendance": attendance, "written_update_at": update.get("submitted_at", "") if update else "",
    }


def _weekly_load(db, ams, mon):
    am_ids = [a["id"] for a in ams]
    last_mon = mon - timedelta(days=7)
    tasks = db.execute(
        _VISIT_TASK_SELECT + " WHERE t.am_id = ANY(%s) AND t.task_date >= %s AND t.task_date <= %s ORDER BY t.task_date, t.id",
        (am_ids, last_mon.isoformat(), (mon + timedelta(days=6)).isoformat())).fetchall() if am_ids else []
    accounts = db.execute("SELECT id, am_id, name, type FROM visit_accounts WHERE am_id = ANY(%s)", (am_ids,)).fetchall() if am_ids else []
    blockers = db.execute("SELECT * FROM visit_blockers WHERE am_id = ANY(%s)", (am_ids,)).fetchall() if am_ids else []
    checks = {}
    for r in db.execute("SELECT * FROM weekly_checks WHERE week_start = %s AND am_id = ANY(%s)", (mon.isoformat(), am_ids)).fetchall():
        checks.setdefault(r["am_id"], {})[r["key"]] = bool(r["checked"])
    att = {r["am_id"]: r["status"] for r in db.execute(
        "SELECT * FROM weekly_attendance WHERE week_start = %s", (mon.isoformat(),)).fetchall()}
    upd = {r["am_id"]: r for r in db.execute("SELECT * FROM weekly_updates WHERE week_start = %s", (mon.isoformat(),)).fetchall()}
    return tasks, accounts, blockers, checks, att, upd


@app.route("/api/weekly_meeting", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def weekly_board():
    db = get_db()
    ams, my_am, sees_all, may_write_any = _weekly_scope_ams(db, g.current_user)
    mon = _week_monday(request.args.get("week_start"))
    tasks, accounts, blockers, checks, att, upd = _weekly_load(db, ams, mon)
    today = visit_today()
    rows = [_weekly_signals(a, mon, today, [t for t in tasks if t["am_id"] == a["id"]],
                            [x for x in accounts if x["am_id"] == a["id"]], [b for b in blockers if b["am_id"] == a["id"]],
                            checks.get(a["id"], {}), att.get(a["id"], ""), upd.get(a["id"])) for a in ams]
    notes = db.execute("SELECT notes FROM weekly_meetings WHERE week_start = %s", (mon.isoformat(),)).fetchone()
    return jsonify({"week_start": mon.isoformat(), "last_week_start": (mon - timedelta(days=7)).isoformat(),
                    "today": today.isoformat(), "notes": notes["notes"] if notes else "",
                    "me": {"am_id": my_am["id"] if my_am else None, "sees_all": sees_all,
                           "is_admin": g.current_user["role"] == "admin", "can_write": bool(my_am) or may_write_any},
                    "ams": rows})


@app.route("/api/weekly_meeting/sheet", methods=["GET"])
@login_required(roles=VISIT_ROLES)
def weekly_sheet():
    db = get_db()
    ams, my_am, sees_all, may_write_any = _weekly_scope_ams(db, g.current_user)
    am = next((a for a in ams if str(a["id"]) == str(request.args.get("am_id") or (my_am["id"] if my_am else ""))), None)
    if not am:
        return jsonify({"error": "Account manager not found"}), 404
    mon = _week_monday(request.args.get("week_start"))
    tasks, accounts, blockers, checks, att, upd = _weekly_load(db, [am], mon)
    today = visit_today()
    sig = _weekly_signals(am, mon, today, tasks, accounts, blockers, checks.get(am["id"], {}), att.get(am["id"], ""), upd.get(am["id"]))
    last_mon = mon - timedelta(days=7)
    td = lambda t: _visit_task_dict(t, today) | {"deal_name": t["deal_name"] or ""}
    lw = [td(t) for t in tasks if last_mon.isoformat() <= t["task_date"] < mon.isoformat()]
    tw = [td(t) for t in tasks if t["task_date"] >= mon.isoformat()]
    o = _visit_opts()
    pri = []
    for a in accounts:
        if a["type"] != "Priority":
            continue
        mine = [t for t in tasks if t["account_id"] == a["id"] and t["task_date"] >= mon.isoformat() and t["activity"] in o["visit_acts"]]
        pri.append({"id": a["id"], "name": a["name"],
                    "planned": sum(1 for t in mine if t["status"] in o["planned"]),
                    "done": sum(1 for t in mine if t["status"] in o["done"])})
    deals = [{"id": d["id"], "name": d["deal_name"], "customer": d["customer"]} for d in db.execute(
        "SELECT id, deal_name, customer, assigned_am FROM deals ORDER BY deal_name").fetchall()
        if _names_match(am["name"], d["assigned_am"])]
    u = upd.get(am["id"])
    return jsonify({
        "week_start": mon.isoformat(), "last_week_start": last_mon.isoformat(), "today": today.isoformat(),
        "am": {"id": am["id"], "name": am["name"]}, "signals": sig,
        "last_week": lw, "this_week": tw, "priority": pri, "deals": deals,
        "required_days": [d.isoformat() for d in _week_required_days(mon)],
        "blockers": [_visit_blocker_dict(b, am["name"], today) for b in blockers if b["status"] != "Resolved"],
        "checks": checks.get(am["id"], {}), "attendance": att.get(am["id"], ""),
        "update": ({"review": u["review"], "plan": u["plan"], "blocker_ask": u["blocker_ask"], "submitted_at": u["submitted_at"]} if u else None),
        "can_write": g.current_user["role"] == "admin" or (bool(my_am) and my_am["id"] == am["id"]),
    })


def _weekly_target_am(db, user, am_id):
    """-> (am_id, error). An AM acts only for themselves; the admin for anyone; management never."""
    if user["role"] == "management":
        return None, (jsonify({"error": "Management is read-only here"}), 403)
    if user["role"] == "account_manager":
        my = _visit_am_for_user(db, user)
        if not my:
            return None, (jsonify({"error": "Your login isn't linked to an account manager yet"}), 403)
        return my["id"], None
    if not am_id:
        return None, (jsonify({"error": "am_id is required"}), 400)
    return int(am_id), None


@app.route("/api/weekly_meeting/check", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def weekly_set_check():
    db = get_db()
    data = request.get_json(force=True) or {}
    am_id, err = _weekly_target_am(db, g.current_user, data.get("am_id"))
    if err:
        return err
    key = data.get("key")
    if key not in WEEKLY_CHECK_KEYS:
        return jsonify({"error": "Unknown checklist item"}), 400
    mon = _week_monday(data.get("week_start"))
    db.execute("""INSERT INTO weekly_checks (am_id, week_start, key, checked) VALUES (%s, %s, %s, %s)
                  ON CONFLICT (am_id, week_start, key) DO UPDATE SET checked = EXCLUDED.checked""",
               (am_id, mon.isoformat(), key, bool(data.get("checked"))))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/weekly_meeting/update", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def weekly_submit_update():
    """Written update for an AM who can't attend: review / plan this week / blocker and ask."""
    db = get_db()
    data = request.get_json(force=True) or {}
    am_id, err = _weekly_target_am(db, g.current_user, data.get("am_id"))
    if err:
        return err
    mon = _week_monday(data.get("week_start"))
    f = lambda k: (data.get(k) or "").strip()[:4000]
    db.execute("""INSERT INTO weekly_updates (am_id, week_start, review, plan, blocker_ask, submitted_at)
                  VALUES (%s, %s, %s, %s, %s, %s)
                  ON CONFLICT (am_id, week_start) DO UPDATE SET review = EXCLUDED.review, plan = EXCLUDED.plan,
                  blocker_ask = EXCLUDED.blocker_ask, submitted_at = EXCLUDED.submitted_at""",
               (am_id, mon.isoformat(), f("review"), f("plan"), f("blocker_ask"), jakarta_now_str()))
    db.commit()
    return jsonify({"ok": True, "submitted_at": jakarta_now_str()})


@app.route("/api/weekly_meeting/attendance", methods=["PUT"])
@login_required(roles=("admin",))
def weekly_set_attendance():
    db = get_db()
    data = request.get_json(force=True) or {}
    status = data.get("status") or ""
    mon = _week_monday(data.get("week_start"))
    if not data.get("am_id"):
        return jsonify({"error": "am_id is required"}), 400
    if status == "":
        db.execute("DELETE FROM weekly_attendance WHERE am_id = %s AND week_start = %s", (data["am_id"], mon.isoformat()))
    elif status in WEEKLY_ATTENDANCE:
        db.execute("""INSERT INTO weekly_attendance (am_id, week_start, status) VALUES (%s, %s, %s)
                      ON CONFLICT (am_id, week_start) DO UPDATE SET status = EXCLUDED.status""",
                   (data["am_id"], mon.isoformat(), status))
    else:
        return jsonify({"error": "Invalid attendance"}), 400
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/weekly_meeting/notes", methods=["PUT"])
@login_required(roles=("admin",))
def weekly_set_notes():
    db = get_db()
    data = request.get_json(force=True) or {}
    mon = _week_monday(data.get("week_start"))
    db.execute("""INSERT INTO weekly_meetings (week_start, notes) VALUES (%s, %s)
                  ON CONFLICT (week_start) DO UPDATE SET notes = EXCLUDED.notes""",
               (mon.isoformat(), (data.get("notes") or "")[:8000]))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/accounts", methods=["POST"])
@login_required(roles=("admin", "account_manager"))
def visit_create_account():
    """Add an account by hand - e.g. a prospect that has no opportunity yet. The AM is
    always the caller; the admin picks the AM. Also registers it in Account Coverage so
    its relationship status can be tracked like any other account."""
    db = get_db()
    user = g.current_user
    data = request.get_json(force=True) or {}
    am_id, err = _visit_write_guard(db, user, data.get("am_id"))
    if err:
        return err
    name = (data.get("name") or "").strip()
    typ = data.get("type") or "Other"
    cad = data.get("cadence") or ("Weekly" if typ == "Priority" else "Quarterly")
    if not name:
        return jsonify({"error": "Account name is required"}), 400
    if typ not in VISIT_ACCOUNT_TYPES or cad not in VISIT_SETTINGS["cadence_days"]:
        return jsonify({"error": "Invalid type or cadence"}), 400
    toks = _acct_tokens(name)
    for r in db.execute("SELECT va.id, va.name, va.am_id, m.name AS am_name FROM visit_accounts va "
                        "JOIN visit_account_managers m ON m.id = va.am_id").fetchall():
        if _acct_names_match(toks, _acct_tokens(r["name"])):
            return jsonify({"error": f"\"{r['name']}\" is already in the account list ({r['am_name']})",
                            "existing": {"id": r["id"], "name": r["name"], "mine": r["am_id"] == am_id}}), 409
    new_id = db.execute(
        """INSERT INTO visit_accounts (am_id, name, type, cadence, note, is_manual)
           VALUES (%s, %s, %s, %s, %s, true) RETURNING id""",
        (am_id, name, typ, cad, (data.get("note") or "Added manually").strip())).fetchone()["id"]
    am_row = db.execute("SELECT name FROM visit_account_managers WHERE id = %s", (am_id,)).fetchone()
    cov_am = user["full_name"] if user["role"] == "account_manager" else am_row["name"]
    key = normalize_account_name(name)
    if key and not db.execute("SELECT 1 FROM account_coverage WHERE account_key = %s", (key,)).fetchone():
        db.execute(
            """INSERT INTO account_coverage (account_key, account_name, am, source, is_manual, status)
               VALUES (%s, %s, %s, 'manual', true, 'unreviewed')""", (key, name, cov_am))
    db.commit()
    return jsonify({"id": new_id, "name": name}), 201


@app.route("/api/visit/accounts/<int:account_id>", methods=["DELETE"])
@login_required(roles=("admin", "account_manager"))
def visit_delete_account(account_id):
    db = get_db()
    ok, err = _can_edit_visit_account(db, g.current_user, account_id)
    if not ok:
        return err
    row = db.execute("SELECT * FROM visit_accounts WHERE id = %s", (account_id,)).fetchone()
    if not row["is_manual"]:
        return jsonify({"error": "Only accounts added by hand can be removed"}), 400
    if db.execute("SELECT 1 FROM visit_tasks WHERE account_id = %s LIMIT 1", (account_id,)).fetchone():
        return jsonify({"error": "This account already has logged or planned tasks, so it can't be removed"}), 409
    db.execute("DELETE FROM visit_accounts WHERE id = %s", (account_id,))
    db.execute("DELETE FROM account_coverage WHERE account_key = %s AND is_manual = true",
               (normalize_account_name(row["name"]),))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/accounts/<int:account_id>", methods=["PUT"])
@login_required(roles=("admin",))
def visit_update_account(account_id):
    db = get_db()
    row = db.execute("SELECT * FROM visit_accounts WHERE id = %s", (account_id,)).fetchone()
    if not row:
        return jsonify({"error": "Account not found"}), 404
    data = request.get_json(force=True) or {}
    name = (data.get("name") or row["name"]).strip()
    typ = data.get("type", row["type"])
    cad = data.get("cadence", row["cadence"])
    if typ not in VISIT_ACCOUNT_TYPES or cad not in VISIT_SETTINGS["cadence_days"] or not name:
        return jsonify({"error": "Invalid name, type or cadence"}), 400
    if db.execute("SELECT 1 FROM visit_accounts WHERE name = %s AND id != %s", (name, account_id)).fetchone():
        return jsonify({"error": "Another account already has that name"}), 409
    db.execute("UPDATE visit_accounts SET name=%s, type=%s, cadence=%s, note=%s WHERE id=%s",
               (name, typ, cad, (data.get("note", row["note"]) or "").strip(), account_id))
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/visit/ams/<int:am_id>", methods=["PUT"])
@login_required(roles=("admin",))
def visit_link_am(am_id):
    db = get_db()
    data = request.get_json(force=True) or {}
    user_id = data.get("user_id") or None
    if user_id and not db.execute("SELECT 1 FROM users WHERE id = %s", (user_id,)).fetchone():
        return jsonify({"error": "User not found"}), 404
    if not db.execute("SELECT 1 FROM visit_account_managers WHERE id = %s", (am_id,)).fetchone():
        return jsonify({"error": "Account manager not found"}), 404
    if user_id:
        db.execute("UPDATE visit_account_managers SET user_id = NULL WHERE user_id = %s", (user_id,))
    db.execute("UPDATE visit_account_managers SET user_id = %s WHERE id = %s", (user_id, am_id))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# API keys (admin, via a signed-in session only - a key can't mint more keys)
# --------------------------------------------------------------------------
def _api_key_admin_only():
    if g.current_user.get("auth") == "api_key":
        return jsonify({"error": "API keys can only be managed from a signed-in admin session"}), 403
    return None


@app.route("/api/admin/api_keys", methods=["GET"])
@login_required(roles=("admin",))
def list_api_keys():
    deny = _api_key_admin_only()
    if deny:
        return deny
    rows = get_db().execute(
        """SELECT k.*, u.username, u.full_name, u.role FROM api_keys k JOIN users u ON u.id = k.user_id
           ORDER BY k.revoked, k.id DESC""").fetchall()
    return jsonify([{
        "id": r["id"], "name": r["name"], "key_prefix": r["key_prefix"], "scope": r["scope"],
        "user_id": r["user_id"], "acts_as": r["full_name"] or r["username"], "role": r["role"],
        "created_at": r["created_at"], "revoked": r["revoked"],
        "last_used_at": r["last_used_at"].strftime("%Y-%m-%d %H:%M") if r["last_used_at"] else "",
    } for r in rows])


@app.route("/api/admin/api_keys", methods=["POST"])
@login_required(roles=("admin",))
def create_api_key():
    deny = _api_key_admin_only()
    if deny:
        return deny
    db = get_db()
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "").strip()
    scope = data.get("scope") or "read"
    if not name or scope not in ("read", "write"):
        return jsonify({"error": "A name and an access level (read / write) are required"}), 400
    user = db.execute("SELECT id FROM users WHERE id = %s", (data.get("user_id"),)).fetchone()
    if not user:
        return jsonify({"error": "Pick which user this key acts as"}), 400
    key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    db.execute(
        "INSERT INTO api_keys (name, key_prefix, key_hash, user_id, scope) VALUES (%s, %s, %s, %s, %s)",
        (name, key[:12], hashlib.sha256(key.encode()).hexdigest(), user["id"], scope))
    db.commit()
    return jsonify({"key": key, "note": "Copy this now - it is never shown again."}), 201


@app.route("/api/admin/api_keys/<int:key_id>", methods=["DELETE"])
@login_required(roles=("admin",))
def revoke_api_key(key_id):
    deny = _api_key_admin_only()
    if deny:
        return deny
    db = get_db()
    db.execute("UPDATE api_keys SET revoked = true WHERE id = %s", (key_id,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# My Profile (any logged-in role) - self-service username/password change,
# distinct from the admin-only /api/users/<id> below which can touch anyone.
# --------------------------------------------------------------------------
@app.route("/api/me", methods=["PUT"])
@login_required()
def update_me():
    db = get_db()
    user = g.current_user
    row = db.execute("SELECT * FROM users WHERE id = %s", (user["user_id"],)).fetchone()
    if not row:
        return jsonify({"error": "User not found"}), 404

    data = request.get_json(force=True) or {}
    current_password = data.get("current_password", "")
    if not current_password or not check_password_hash(row["password"], current_password):
        return jsonify({"error": "Current password is incorrect"}), 403

    new_username = (data.get("username") or "").strip()
    new_password = data.get("new_password", "")
    username = new_username or row["username"]
    if username != row["username"]:
        existing = db.execute(
            "SELECT id FROM users WHERE username = %s AND id != %s", (username, row["id"])
        ).fetchone()
        if existing:
            return jsonify({"error": "Username already exists"}), 409

    password_hash = row["password"]
    if new_password:
        if len(new_password) < 6:
            return jsonify({"error": "New password must be at least 6 characters"}), 400
        password_hash = _hash(new_password)

    db.execute("UPDATE users SET username = %s, password = %s WHERE id = %s",
               (username, password_hash, row["id"]))
    # Keep this same active session's denormalized username in sync so the UI
    # doesn't show a stale name until the next login.
    auth = request.headers.get("Authorization", "")
    token = auth.replace("Bearer ", "").strip()
    if token:
        db.execute("UPDATE sessions SET username = %s WHERE token = %s", (username, token))
    db.commit()
    return jsonify({"username": username})


# --------------------------------------------------------------------------
# Users API (ADMIN only)
# --------------------------------------------------------------------------
@app.route("/api/users", methods=["GET"])
@login_required(roles=("admin",))
def get_users():
    db = get_db()
    rows = db.execute(
        "SELECT id, username, role, full_name, created_at FROM users ORDER BY id"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/users", methods=["POST"])
@login_required(roles=("admin",))
def create_user():
    data = request.get_json(force=True) or {}
    username = data.get("username", "").strip()
    password = data.get("password", "")
    role = data.get("role", "")
    full_name = data.get("full_name", "").strip() or username

    if not username or not password or role not in VALID_ROLES:
        return jsonify({"error": "username, password and a valid role are required"}), 400

    db = get_db()
    existing = db.execute("SELECT id FROM users WHERE username = %s", (username,)).fetchone()
    if existing:
        return jsonify({"error": "Username already exists"}), 409

    cur = db.execute(
        "INSERT INTO users (username, password, role, full_name) VALUES (%s, %s, %s, %s) RETURNING id",
        (username, _hash(password), role, full_name),
    )
    new_id = cur.fetchone()["id"]
    db.commit()
    row = db.execute(
        "SELECT id, username, role, full_name, created_at FROM users WHERE id = %s",
        (new_id,),
    ).fetchone()
    return jsonify(dict(row)), 201


def _cascade_rename_am(db, old_name, new_name):
    """A person's name is denormalized as plain text into every place that
    references them (a deal's assigned_am, a task's assigned_to, an
    account_coverage row's am, and the AM-keyed JSON figures in config) rather
    than a live foreign key. Used both when a user is renamed and as a
    standalone admin tool for merging stray name text that never went through
    a user record at all (e.g. a deal typed with a short name before the
    person's real full name was ever registered)."""
    old_name = (old_name or "").strip()
    new_name = (new_name or "").strip()
    counts = {"deals": 0, "deal_tasks": 0, "account_coverage": 0, "weekly_plans": 0, "config": 0}
    if not old_name or not new_name or old_name == new_name:
        return counts
    counts["deals"] = db.execute(
        "UPDATE deals SET assigned_am = %s WHERE assigned_am = %s", (new_name, old_name)).rowcount
    counts["deal_tasks"] = db.execute(
        "UPDATE deal_tasks SET assigned_to = %s WHERE assigned_to = %s", (new_name, old_name)).rowcount
    counts["account_coverage"] = db.execute(
        "UPDATE account_coverage SET am = %s WHERE am = %s", (new_name, old_name)).rowcount
    counts["weekly_plans"] = db.execute(
        "UPDATE weekly_plans SET am_full_name = %s WHERE am_full_name = %s", (new_name, old_name)).rowcount
    cfg_row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    if cfg_row:
        cols = {}
        changed = False
        for col in ("am_targets", "am_achievements", "am_recurring"):
            d = json.loads(cfg_row[col] or "{}")
            if old_name in d:
                d[new_name] = d.pop(old_name)
                changed = True
            cols[col] = json.dumps(d)
        if changed:
            db.execute(
                "UPDATE config SET am_targets=%s, am_achievements=%s, am_recurring=%s WHERE id=%s",
                (cols["am_targets"], cols["am_achievements"], cols["am_recurring"], cfg_row["id"]),
            )
            counts["config"] = 1
    return counts


@app.route("/api/users/<int:user_id>", methods=["PUT"])
@login_required(roles=("admin",))
def update_user(user_id):
    data = request.get_json(force=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM users WHERE id = %s", (user_id,)).fetchone()
    if not row:
        return jsonify({"error": "User not found"}), 404

    role = data.get("role", row["role"])
    if role not in VALID_ROLES:
        return jsonify({"error": "Invalid role"}), 400

    full_name = data.get("full_name", row["full_name"])
    password_hash = row["password"]
    if data.get("password"):
        password_hash = _hash(data["password"])

    db.execute(
        "UPDATE users SET role = %s, full_name = %s, password = %s WHERE id = %s",
        (role, full_name, password_hash, user_id),
    )
    _cascade_rename_am(db, row["full_name"], full_name)
    db.commit()
    row = db.execute(
        "SELECT id, username, role, full_name, created_at FROM users WHERE id = %s",
        (user_id,),
    ).fetchone()
    return jsonify(dict(row))


@app.route("/api/admin/am_name_mismatches", methods=["GET"])
@login_required(roles=("admin",))
def am_name_mismatches():
    """Every distinct name found in a deal's assigned_am, a task's assigned_to,
    an account_coverage row's am, or a config JSON key that doesn't match any
    currently-registered user's full name - the "stray text" this often needs
    a Merge Account Manager Name pass to clean up, independent of any user
    record (e.g. a deal typed with a short name before the person's real full
    name was ever registered, so there's no wrongly-named user to rename)."""
    db = get_db()
    known = {r["full_name"] for r in db.execute(
        "SELECT full_name FROM users WHERE full_name != ''").fetchall()}
    found = {}

    def add(name, source):
        name = (name or "").strip()
        if not name or name in known:
            return
        found.setdefault(name, {"name": name, "sources": set(), "count": 0})
        found[name]["sources"].add(source)
        found[name]["count"] += 1

    for r in db.execute(
        "SELECT assigned_am, COUNT(*) AS c FROM deals WHERE assigned_am != '' GROUP BY assigned_am").fetchall():
        if (r["assigned_am"] or "").strip() not in known:
            found.setdefault(r["assigned_am"], {"name": r["assigned_am"], "sources": set(), "count": 0})
            found[r["assigned_am"]]["sources"].add("deals")
            found[r["assigned_am"]]["count"] += r["c"]
    for r in db.execute(
        "SELECT assigned_to, COUNT(*) AS c FROM deal_tasks WHERE assigned_to != '' GROUP BY assigned_to").fetchall():
        if (r["assigned_to"] or "").strip() not in known:
            found.setdefault(r["assigned_to"], {"name": r["assigned_to"], "sources": set(), "count": 0})
            found[r["assigned_to"]]["sources"].add("deal_tasks")
            found[r["assigned_to"]]["count"] += r["c"]
    for r in db.execute(
        "SELECT am, COUNT(*) AS c FROM account_coverage WHERE am != '' GROUP BY am").fetchall():
        if (r["am"] or "").strip() not in known:
            found.setdefault(r["am"], {"name": r["am"], "sources": set(), "count": 0})
            found[r["am"]]["sources"].add("account_coverage")
            found[r["am"]]["count"] += r["c"]
    for r in db.execute(
        "SELECT am_full_name, COUNT(*) AS c FROM weekly_plans WHERE am_full_name != '' "
        "GROUP BY am_full_name").fetchall():
        if (r["am_full_name"] or "").strip() not in known:
            found.setdefault(r["am_full_name"], {"name": r["am_full_name"], "sources": set(), "count": 0})
            found[r["am_full_name"]]["sources"].add("weekly_plans")
            found[r["am_full_name"]]["count"] += r["c"]
    cfg_row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    if cfg_row:
        for col in ("am_targets", "am_achievements", "am_recurring"):
            for name in json.loads(cfg_row[col] or "{}"):
                add(name, "config")

    return jsonify(sorted(
        [{"name": v["name"], "sources": sorted(v["sources"]), "count": v["count"]} for v in found.values()],
        key=lambda x: -x["count"],
    ))


@app.route("/api/admin/rename_am", methods=["POST"])
@login_required(roles=("admin",))
def rename_am():
    data = request.get_json(force=True) or {}
    old_name = str(data.get("old_name") or "").strip()
    new_name = str(data.get("new_name") or "").strip()
    if not old_name or not new_name:
        return jsonify({"error": "Both old_name and new_name are required"}), 400
    db = get_db()
    counts = _cascade_rename_am(db, old_name, new_name)
    db.commit()
    return jsonify({"ok": True, "counts": counts})


@app.route("/api/users/<int:user_id>", methods=["DELETE"])
@login_required(roles=("admin",))
def delete_user(user_id):
    if g.current_user["user_id"] == user_id:
        return jsonify({"error": "Cannot delete your own account while logged in"}), 400
    db = get_db()
    db.execute("DELETE FROM users WHERE id = %s", (user_id,))
    db.commit()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
# Config API
# --------------------------------------------------------------------------
def config_to_dict(row):
    keys = row.keys()

    def jload(col, default):
        if col not in keys:
            return default
        try:
            val = json.loads(row[col] or "null")
            return default if val is None else val
        except (TypeError, ValueError):
            return default

    return {
        "target_amount": row["target_amount"],
        "strategic_pillars": json.loads(row["strategic_pillars"]),
        "squads": json.loads(row["squads"]),
        "stages": jload("stages", list(DEFAULT_STAGES)),
        "am_targets": jload("am_targets", {}),
        "am_achievements": jload("am_achievements", {}),
        "am_recurring": jload("am_recurring", {}),
        "current_achievement": (row["current_achievement"] if "current_achievement" in keys else 0) or 0,
        "recurring_revenue": (row["recurring_revenue"] if "recurring_revenue" in keys else 0) or 0,
        "max_login_logs": (row["max_login_logs"] if "max_login_logs" in keys and row["max_login_logs"] is not None else 100) or 100,
        "updated_at": row["updated_at"],
    }


@app.route("/api/config", methods=["GET"])
@login_required()
def get_config():
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    return jsonify(config_to_dict(row))


@app.route("/api/config", methods=["PUT"])
@login_required(roles=("admin",))
def update_config():
    data = request.get_json(force=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()

    current = config_to_dict(row)
    target_amount = int(data.get("target_amount", row["target_amount"]) or 0)
    strategic_pillars = data.get("strategic_pillars", json.loads(row["strategic_pillars"]))
    squads = data.get("squads", json.loads(row["squads"]))
    stages = data.get("stages", current["stages"]) or list(DEFAULT_STAGES)

    def int_map(src):
        return {k: int(v or 0) for k, v in (src or {}).items()}

    am_targets = int_map(data.get("am_targets", current["am_targets"]))
    am_achievements = int_map(data.get("am_achievements", current["am_achievements"]))
    am_recurring = int_map(data.get("am_recurring", current["am_recurring"]))
    current_achievement = int(data.get("current_achievement", current["current_achievement"]) or 0)
    recurring_revenue = int(data.get("recurring_revenue", current["recurring_revenue"]) or 0)
    # Keep the retained login-log count within a sane range so the table can never grow unbounded.
    max_login_logs = int(data.get("max_login_logs", current["max_login_logs"]) or 100)
    max_login_logs = max(10, min(max_login_logs, 2000))

    db.execute(
        """UPDATE config SET target_amount = %s, strategic_pillars = %s, squads = %s,
           stages = %s, am_targets = %s, am_achievements = %s, am_recurring = %s,
           current_achievement = %s, recurring_revenue = %s,
           max_login_logs = %s, updated_at = CURRENT_TIMESTAMP::text WHERE id = %s""",
        (target_amount, json.dumps(strategic_pillars), json.dumps(squads),
         json.dumps(stages), json.dumps(am_targets), json.dumps(am_achievements),
         json.dumps(am_recurring), current_achievement, recurring_revenue,
         max_login_logs, row["id"]),
    )
    trim_login_logs(db, max_login_logs)
    db.commit()
    row = db.execute("SELECT * FROM config WHERE id = %s", (row["id"],)).fetchone()
    return jsonify(config_to_dict(row))


# --------------------------------------------------------------------------
# Engine 1 sync - pushes every opportunity here into Engine 1's PODS 2 over
# its own REST API, so this standalone tracker and the multi-POD Engine 1
# Command Center stay in step without re-typing anything by hand. Credentials
# are a login for an Engine 1 account scoped to (or with rights over) PODS 2 -
# stored server-side, the password is write-only (never read back over the API).
# --------------------------------------------------------------------------
def _engine1_config(row):
    return {
        "url": (row["engine1_url"] if "engine1_url" in row.keys() else "") or "",
        "username": (row["engine1_username"] if "engine1_username" in row.keys() else "") or "",
        "password": (row["engine1_password"] if "engine1_password" in row.keys() else "") or "",
        "last_sync": (row["engine1_last_sync"] if "engine1_last_sync" in row.keys() else "") or "",
    }


@app.route("/api/config/engine1", methods=["GET"])
@login_required(roles=("admin",))
def get_engine1_config():
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    cfg = _engine1_config(row)
    return jsonify({
        "url": cfg["url"],
        "username": cfg["username"],
        "password_set": bool(cfg["password"]),
        "last_sync": cfg["last_sync"],
    })


@app.route("/api/config/engine1", methods=["PUT"])
@login_required(roles=("admin",))
def update_engine1_config():
    data = request.get_json(force=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    current = _engine1_config(row)
    url = str(data.get("url", current["url"]) or "").strip().rstrip("/")
    username = str(data.get("username", current["username"]) or "").strip()
    password = str(data["password"]) if data.get("password") else current["password"]
    db.execute(
        "UPDATE config SET engine1_url = %s, engine1_username = %s, engine1_password = %s WHERE id = %s",
        (url, username, password, row["id"]),
    )
    db.commit()
    return jsonify({"ok": True, "url": url, "username": username, "password_set": bool(password)})


def _engine1_request(method, url, token=None, payload=None):
    """A tiny JSON HTTP client using only the standard library (no `requests`
    dependency to install on the server) - POST/PUT/GET against Engine 1's API."""
    req = urllib.request.Request(url, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    try:
        with urllib.request.urlopen(req, data=body, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return exc.code, {"error": exc.reason}
    except urllib.error.URLError as exc:
        raise ConnectionError(str(exc.reason)) from exc


def _deal_to_engine1_payload(d):
    return {
        "pod": "pods2",
        "deal_name": d["deal_name"],
        "customer": d["customer"],
        "assigned_am": d["assigned_am"],
        "squad": d["squad"],
        "strategic_pillar": d["strategic_pillar"],
        "estimated_value": d["estimated_value"],
        "revenue_2026": d["revenue_2026"],
        "target_quarter": d["target_quarter"],
        "stage": d["stage"],
        "progress": d["progress"],
        "is_blocked": d["is_blocked"],
        "blocker_description": d["blocker_description"],
        "next_actions": d["next_actions"],
        "strategy": d["strategy"],
        "proofs": d["proofs"],
        "expected_po_date": d["expected_po_date"],
        "expected_revenue_date": d["expected_revenue_date"],
    }



# --------------------------------------------------------------------------
# Sync from legacy v1.9 (SQLite, PythonAnywhere) - admin only
#
# v1.9 stays the live system for real day-to-day work until it's fully
# retired (planned Oct/Nov 2026); this lets an admin repeatedly pull its
# latest state into v2.0 in the meantime without wiping out anything already
# created directly in v2.0. Unlike the one-time migrate_from_sqlite.py
# (which TRUNCATEs first, for a brand-new database), this UPSERTs by id:
# a row that exists in v1.9 is inserted or refreshed here; a row that only
# exists in v2.0 is left alone. On a matching id, v1.9's version wins - it's
# still the source of truth for this transition period.
# --------------------------------------------------------------------------
V1_SYNC_TABLES = [
    "users", "deals", "deal_tasks", "login_logs",
    "performance", "account_coverage", "config", "deal_sync_map",
]
V1_SYNC_BOOL_COLUMNS = {
    "deals": {"is_blocked"},
    "account_coverage": {"is_manual", "is_champion"},
}
# Every synced table's primary key is a plain SERIAL "id" - except deal_sync_map,
# which is keyed off the deal it maps (no id column, no sequence to bump).
V1_SYNC_PK = {
    "deal_sync_map": "local_deal_id",
}


def _sync_table_upsert(db, sconn, table):
    bool_cols = V1_SYNC_BOOL_COLUMNS.get(table, set())
    pk = V1_SYNC_PK.get(table, "id")
    src_rows = sconn.execute(f"SELECT * FROM {table}").fetchall()
    if not src_rows:
        return 0
    cols = src_rows[0].keys()
    non_pk_cols = [c for c in cols if c != pk]
    col_list = ", ".join(cols)
    placeholders = ", ".join(["%s"] * len(cols))
    update_clause = ", ".join(f"{c} = EXCLUDED.{c}" for c in non_pk_cols)
    sql = (f"INSERT INTO {table} ({col_list}) VALUES ({placeholders}) "
           f"ON CONFLICT ({pk}) DO UPDATE SET {update_clause}")
    for r in src_rows:
        values = [bool(r[c]) if c in bool_cols else r[c] for c in cols]
        db.execute(sql, values)
    if pk == "id" and "id" in cols:
        db.execute(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"GREATEST((SELECT MAX(id) FROM {table}), 1))"
        )
    return len(src_rows)


def sync_from_v1_sqlite(db, sqlite_path):
    sconn = sqlite3.connect(sqlite_path)
    sconn.row_factory = sqlite3.Row
    try:
        summary = {}
        for table in V1_SYNC_TABLES:
            summary[table] = _sync_table_upsert(db, sconn, table)
        db.commit()
        return summary
    except Exception:
        db.rollback()
        raise
    finally:
        sconn.close()


def _v1sync_config(row):
    return {
        "url": (row["v1_sync_url"] if "v1_sync_url" in row.keys() else "") or "",
        "username": (row["v1_sync_username"] if "v1_sync_username" in row.keys() else "") or "",
        "password": (row["v1_sync_password"] if "v1_sync_password" in row.keys() else "") or "",
        "last_run": (row["v1_sync_last_run"] if "v1_sync_last_run" in row.keys() else "") or "",
    }


@app.route("/api/config/v1sync", methods=["GET"])
@login_required(roles=("admin",))
def get_v1sync_config():
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    cfg = _v1sync_config(row)
    return jsonify({
        "url": cfg["url"],
        "username": cfg["username"],
        "password_set": bool(cfg["password"]),
        "last_run": cfg["last_run"],
    })


@app.route("/api/config/v1sync", methods=["PUT"])
@login_required(roles=("admin",))
def update_v1sync_config():
    data = request.get_json(force=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    current = _v1sync_config(row)
    url = str(data.get("url", current["url"]) or "").strip().rstrip("/")
    username = str(data.get("username", current["username"]) or "").strip()
    password = str(data["password"]) if data.get("password") else current["password"]
    db.execute(
        "UPDATE config SET v1_sync_url = %s, v1_sync_username = %s, v1_sync_password = %s WHERE id = %s",
        (url, username, password, row["id"]),
    )
    db.commit()
    return jsonify({"ok": True, "url": url, "username": username, "password_set": bool(password)})


def _http_get_bytes(url, token=None, timeout=60):
    """Raw binary GET (unlike _engine1_request, which expects a JSON body) -
    used to download v1.9's db.sqlite3 straight into memory."""
    req = urllib.request.Request(url, method="GET")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise ConnectionError(str(exc.reason)) from exc


@app.route("/api/admin/sync_v1", methods=["POST"])
@login_required(roles=("admin",))
def sync_v1():
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    cfg = _v1sync_config(row)
    if not cfg["url"] or not cfg["username"] or not cfg["password"]:
        return jsonify({"error": "Set the v1.9 URL, username and password first"}), 400

    try:
        status, body = _engine1_request(
            "POST", f"{cfg['url']}/api/login",
            payload={"username": cfg["username"], "password": cfg["password"]},
        )
    except ConnectionError as exc:
        return jsonify({"error": f"Could not reach v1.9 at {cfg['url']}: {exc}"}), 502
    if status != 200 or not body.get("token"):
        return jsonify({"error": f"v1.9 login failed: {body.get('error', 'invalid credentials')}"}), 400
    token = body["token"]

    try:
        status, content = _http_get_bytes(f"{cfg['url']}/api/admin/export_db", token=token, timeout=60)
    except ConnectionError as exc:
        return jsonify({"error": f"Could not reach v1.9 at {cfg['url']}: {exc}"}), 502
    if status != 200:
        try:
            err = json.loads(content.decode("utf-8"))["error"]
        except Exception:
            err = f"HTTP {status}"
        return jsonify({"error": f"v1.9 export failed: {err}"}), 400

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".sqlite3") as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            sqlite3.connect(tmp_path).execute("SELECT 1 FROM deals LIMIT 1")
        except sqlite3.DatabaseError as exc:
            return jsonify({"error": f"v1.9 did not return a readable database: {exc}"}), 400

        db.execute("SELECT pg_advisory_lock(84177236)")
        try:
            summary = sync_from_v1_sqlite(db, tmp_path)
        finally:
            db.execute("SELECT pg_advisory_unlock(84177236)")
    except Exception as exc:
        return jsonify({"error": f"Sync failed: {exc}"}), 400
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    db.execute("UPDATE config SET v1_sync_last_run = %s WHERE id = %s", (jakarta_now_str(), row["id"]))
    db.commit()

    return jsonify({"ok": True, "summary": summary, "synced_at": jakarta_now_str()})


@app.route("/api/sync/engine1", methods=["POST"])
@login_required(roles=("admin",))
def sync_engine1():
    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    cfg = _engine1_config(row)
    if not cfg["url"] or not cfg["username"] or not cfg["password"]:
        return jsonify({"error": "Set the Engine 1 URL, username and password in Settings first"}), 400

    try:
        status, body = _engine1_request(
            "POST", f"{cfg['url']}/api/login",
            payload={"username": cfg["username"], "password": cfg["password"]},
        )
    except ConnectionError as exc:
        return jsonify({"error": f"Could not reach Engine 1 at {cfg['url']} ({exc}). If this server "
                                 "can't make outbound requests (common on a free PythonAnywhere plan), "
                                 "use \"Export for Engine 1 import\" instead."}), 502
    if status != 200 or "token" not in body:
        return jsonify({"error": f"Engine 1 login failed: {body.get('error', 'invalid credentials')}"}), 502
    token = body["token"]

    deals = [deal_to_dict(r) for r in db.execute("SELECT * FROM deals").fetchall()]
    sync_map = {r["local_deal_id"]: r["engine1_deal_id"] for r in
                db.execute("SELECT * FROM deal_sync_map").fetchall()}

    created, updated, failed = [], [], []
    for d in deals:
        payload = _deal_to_engine1_payload(d)
        engine1_id = sync_map.get(d["id"])
        try:
            if engine1_id:
                status, body = _engine1_request(
                    "PUT", f"{cfg['url']}/api/deals/{engine1_id}", token=token, payload=payload)
                if status == 404:
                    engine1_id = None  # deleted on the Engine 1 side - recreate below
                elif status >= 400:
                    failed.append({"deal_name": d["deal_name"], "error": body.get("error", f"HTTP {status}")})
                    continue
                else:
                    updated.append(d["deal_name"])
            if not engine1_id:
                status, body = _engine1_request(
                    "POST", f"{cfg['url']}/api/deals", token=token, payload=payload)
                if status >= 400:
                    failed.append({"deal_name": d["deal_name"], "error": body.get("error", f"HTTP {status}")})
                    continue
                engine1_id = body["id"]
                db.execute(
                    """INSERT INTO deal_sync_map (local_deal_id, engine1_deal_id, synced_at)
                       VALUES (%s, %s, CURRENT_TIMESTAMP)
                       ON CONFLICT(local_deal_id) DO UPDATE SET
                         engine1_deal_id = excluded.engine1_deal_id, synced_at = CURRENT_TIMESTAMP::text""",
                    (d["id"], engine1_id),
                )
                created.append(d["deal_name"])
        except ConnectionError as exc:
            failed.append({"deal_name": d["deal_name"], "error": str(exc)})

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    db.execute("UPDATE config SET engine1_last_sync = %s WHERE id = %s", (now, row["id"]))
    db.commit()
    return jsonify({
        "ok": True, "total": len(deals), "created": len(created), "updated": len(updated),
        "failed": failed, "last_sync": now,
    })


@app.route("/api/export/engine1_xlsx", methods=["GET"])
@login_required(roles=("admin",))
def export_engine1_xlsx():
    """Fallback for when this server can't reach Engine 1 directly (e.g. a free
    PythonAnywhere plan blocks outbound requests): an .xlsx laid out exactly like
    Engine 1's own backup-import format, ready to upload as-is from a PODS-2-
    scoped account's Settings -> Data Backup -> Import on Engine 1. The ID column
    is always left blank - there's no reliable way to know Engine 1's row IDs
    from here, so re-uploading always creates unless you tick "Replace all"
    there, which cleanly replaces PODS 2's opportunities with this file."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    db = get_db()
    deals = [deal_to_dict(r) for r in db.execute("SELECT * FROM deals ORDER BY deal_name").fetchall()]

    wb = Workbook()
    ws = wb.active
    ws.title = "Opportunities"
    headers = ["ID", "Opportunity", "Customer", "Account Manager", "Squad", "Strategic Pillar",
               "TCV (IDR)", "Rev 2026 (IDR)", "Target Quarter", "Stage", "Progress (%)",
               "Blocked", "Blocker", "Closed Lost", "Closed Lost Reason", "Strategy", "Next Actions"]
    ws.append(headers)
    head_fill = PatternFill("solid", fgColor="1a73e8")
    head_font = Font(color="FFFFFF", bold=True)
    for c in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill, cell.font = head_fill, head_font
    ws.freeze_panes = "A2"

    for d in deals:
        ws.append([
            None, d["deal_name"], d["customer"], d["assigned_am"], d["squad"],
            d["strategic_pillar"], d["estimated_value"], d["revenue_2026"],
            d["target_quarter"], d["stage"], d["progress"],
            "Yes" if d["is_blocked"] else "No", d["blocker_description"],
            "No", "",
            d["strategy"], actions_to_text(d["next_actions"]),
        ])
    for col, width in zip("ABCDEFGHIJKLMNOPQ",
                          [6, 38, 28, 18, 16, 22, 16, 16, 14, 14, 11, 9, 26, 12, 26, 50, 50]):
        ws.column_dimensions[col].width = width
    for wsrow in ws.iter_rows(min_row=2):
        wsrow[15].alignment = Alignment(wrap_text=True, vertical="top")  # Strategy
        wsrow[16].alignment = Alignment(wrap_text=True, vertical="top")  # Next Actions

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"pods2_for_engine1_import_{date.today().isoformat()}.xlsx"
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=filename,
    )


# --------------------------------------------------------------------------
# XLSX Backup: full export / import  (ADMIN only)
# --------------------------------------------------------------------------
DEAL_HEADERS = [
    "ID", "Opportunity", "Customer", "Account Manager", "Squad", "Strategic Pillar",
    "TCV (IDR)", "Rev 2026 (IDR)", "Target Quarter", "Stage", "Progress (%)",
    "Blocked", "Blocker", "Strategy", "Next Actions",
]
# Config keys stored as JSON (lists/dicts) vs plain integers
CONFIG_JSON_KEYS = ["strategic_pillars", "squads", "stages",
                    "am_targets", "am_achievements", "am_recurring"]
CONFIG_INT_KEYS = ["target_amount", "current_achievement", "recurring_revenue"]


def actions_to_text(actions):
    """[{action,done,due}] -> '[x] text @2026-08-15' lines (human readable + parseable)."""
    lines = []
    for a in actions or []:
        mark = "[x]" if a.get("done") else "[ ]"
        due = f" @{a['due']}" if a.get("due") else ""
        lines.append(f"{mark} {a.get('action','')}{due}")
    return "\n".join(lines)


def text_to_actions(text):
    actions = []
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        done = False
        if line.lower().startswith("[x]"):
            done, line = True, line[3:].strip()
        elif line.startswith("[ ]") or line.startswith("[]"):
            line = line.split("]", 1)[1].strip()
        due = ""
        if "@" in line:
            head, _, tail = line.rpartition("@")
            candidate = tail.strip()
            # only treat as a date if it looks like one
            if len(candidate) == 10 and candidate[4] == "-" and candidate[7] == "-":
                due, line = candidate, head.strip()
        if line:
            actions.append({"action": line, "done": done, "due": due})
    return actions


@app.route("/api/export/xlsx", methods=["GET"])
@login_required(roles=("admin",))
def export_xlsx():
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload the web app."}), 500

    db = get_db()
    deals = [deal_to_dict(r) for r in db.execute("SELECT * FROM deals ORDER BY id").fetchall()]
    config = config_to_dict(db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone())
    users = db.execute("SELECT username, full_name, role FROM users ORDER BY id").fetchall()

    wb = Workbook()
    head_fill = PatternFill("solid", fgColor="1A73E8")
    head_font = Font(color="FFFFFF", bold=True)

    def style_header(ws, ncols):
        for c in range(1, ncols + 1):
            cell = ws.cell(row=1, column=c)
            cell.fill, cell.font = head_fill, head_font
        ws.freeze_panes = "A2"

    # --- Opportunities ---
    ws = wb.active
    ws.title = "Opportunities"
    ws.append(DEAL_HEADERS)
    for d in deals:
        ws.append([
            d["id"], d["deal_name"], d["customer"], d["assigned_am"], d["squad"],
            d["strategic_pillar"], d["estimated_value"], d["revenue_2026"],
            d["target_quarter"], d["stage"], d["progress"],
            "Yes" if d["is_blocked"] else "No", d["blocker_description"],
            d["strategy"], actions_to_text(d["next_actions"]),
        ])
    style_header(ws, len(DEAL_HEADERS))
    for col, width in zip("ABCDEFGHIJKLMNO",
                          [6, 38, 28, 18, 16, 22, 16, 16, 14, 14, 11, 9, 26, 50, 50]):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        row[13].alignment = Alignment(wrap_text=True, vertical="top")  # Strategy
        row[14].alignment = Alignment(wrap_text=True, vertical="top")  # Next Actions

    # --- Execution Framework (8 Enterprise Proofs), one row per deal per proof ---
    fw = wb.create_sheet("Execution Framework")
    fw.append(["Deal ID", "Opportunity", "Account Manager", "#", "Proof",
               "Status", "Target Date", "Evidence (one per line: YYYY-MM-DD | what was done)"])
    for d in deals:
        p = d["proofs"]
        for idx, key in enumerate(PROOF_KEYS, start=1):
            item = p.get(key, {})
            evidence = "\n".join(
                (f"{e['date']} | {e['text']}" if e.get("date") else e["text"])
                for e in item.get("entries", [])
            )
            fw.append([d["id"], d["deal_name"], d["assigned_am"], idx, PROOF_NAMES[key],
                       item.get("status", "not_started"), item.get("due", ""), evidence])
    style_header(fw, 8)
    for col, width in zip("ABCDEFGH", [8, 34, 18, 5, 24, 14, 14, 52]):
        fw.column_dimensions[col].width = width
    for row in fw.iter_rows(min_row=2):
        row[7].alignment = Alignment(wrap_text=True, vertical="top")

    # --- Config ---
    cfg = wb.create_sheet("Config")
    cfg.append(["Key", "Value"])
    for k in CONFIG_INT_KEYS:
        cfg.append([k, config.get(k, 0)])
    for k in CONFIG_JSON_KEYS:
        cfg.append([k, json.dumps(config.get(k))])
    style_header(cfg, 2)
    cfg.column_dimensions["A"].width = 24
    cfg.column_dimensions["B"].width = 80

    # --- Users (no passwords are ever exported) ---
    us = wb.create_sheet("Users")
    us.append(["Username", "Full Name", "Role"])
    for u in users:
        us.append([u["username"], u["full_name"], u["role"]])
    style_header(us, 3)
    for col, width in zip("ABC", [20, 28, 20]):
        us.column_dimensions[col].width = width

    # --- Readme ---
    rm = wb.create_sheet("READ ME")
    for line in [
        ["PODS 2 Command Center - data backup"],
        [f"Exported: {datetime.now().strftime('%Y-%m-%d %H:%M')}"],
        [""],
        ["This file is both a BACKUP and an IMPORT TEMPLATE."],
        ["Re-upload it via Settings > Data Backup > Import to restore or migrate."],
        [""],
        ["Opportunities sheet:"],
        ["  - Leave ID as-is to update an existing opportunity."],
        ["  - Clear the ID to create a NEW opportunity on import."],
        ["  - Next Actions format, one per line:  [x] done action @2026-08-15"],
        ["                                        [ ] pending action"],
        ["    The @YYYY-MM-DD part is the target date and is optional."],
        ["  - Blocked column accepts Yes/No."],
        [""],
        ["Execution Framework sheet (the 8 Enterprise Proofs):"],
        ["  - One row per opportunity per proof. Keep Deal ID and Proof name unchanged."],
        ["  - Status accepts: not_started / in_progress / done / na"],
        ["  - Target Date is YYYY-MM-DD."],
        ["  - Evidence: one item per line. Optional date prefix, e.g."],
        ["        2026-08-01 | Workshop held with DAOP ops team"],
        ["        Budget letter received"],
        ["  - Stage is auto-derived from how far the framework has progressed"],
        ["    (configurable under Configuration > Stage automation)."],
        [""],
        ["Config sheet: JSON values - keep the JSON syntax valid."],
        ["Users sheet: passwords are never exported. New usernames on import are"],
        ["  created with the temporary password 'changeme123' - reset them right away."],
    ]:
        rm.append(line)
    rm.column_dimensions["A"].width = 95

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"deal_tracker_backup_{date.today().isoformat()}.xlsx"
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=filename,
    )


@app.route("/api/import/xlsx", methods=["POST"])
@login_required(roles=("admin",))
def import_xlsx():
    try:
        from openpyxl import load_workbook
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload the web app."}), 500

    upload = request.files.get("file")
    if not upload:
        return jsonify({"error": "No file uploaded"}), 400
    replace_all = str(request.form.get("replace_all", "")).lower() in ("1", "true", "yes")

    try:
        wb = load_workbook(upload, data_only=True)
    except Exception as exc:
        return jsonify({"error": f"Could not read this file as .xlsx ({exc})"}), 400

    db = get_db()
    summary = {"updated": 0, "created": 0, "deleted": 0, "users_created": 0,
               "proofs_updated": 0, "config_updated": False}

    # ---------------- Opportunities ----------------
    if "Opportunities" in wb.sheetnames:
        ws = wb["Opportunities"]
        rows = list(ws.iter_rows(min_row=2, values_only=True))
        seen_ids = set()

        def s(v):
            return "" if v is None else str(v).strip()

        def n(v):
            if v is None or str(v).strip() == "":
                return 0
            try:
                return int(float(str(v).replace(".", "").replace(",", "")
                                 if isinstance(v, str) else v))
            except (TypeError, ValueError):
                return 0

        for r in rows:
            r = list(r) + [None] * (len(DEAL_HEADERS) - len(r))
            name = s(r[1])
            if not name:
                continue  # skip blank lines
            deal_id = r[0]
            payload = (
                name, s(r[2]), s(r[3]), s(r[4]), s(r[5]), n(r[6]), n(r[7]), s(r[8]),
                s(r[9]) or "Prospecting", max(0, min(100, n(r[10]))),
                s(r[11]).lower() in ("yes", "true", "1"),
                s(r[12]), s(r[13]), json.dumps(text_to_actions(r[14])),
            )
            existing = None
            if deal_id not in (None, ""):
                try:
                    existing = db.execute("SELECT id FROM deals WHERE id = %s",
                                          (int(deal_id),)).fetchone()
                except (TypeError, ValueError):
                    existing = None
            if existing:
                db.execute(
                    """UPDATE deals SET deal_name=%s, customer=%s, assigned_am=%s, squad=%s,
                       strategic_pillar=%s, estimated_value=%s, revenue_2026=%s, target_quarter=%s,
                       stage=%s, progress=%s, is_blocked=%s, blocker_description=%s, strategy=%s,
                       next_actions=%s, updated_at=CURRENT_TIMESTAMP::text WHERE id=%s""",
                    payload + (int(deal_id),),
                )
                seen_ids.add(int(deal_id))
                summary["updated"] += 1
            else:
                cur = db.execute(
                    """INSERT INTO deals (deal_name, customer, assigned_am, squad,
                       strategic_pillar, estimated_value, revenue_2026, target_quarter, stage,
                       progress, is_blocked, blocker_description, strategy, next_actions,
                       updated_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CURRENT_TIMESTAMP)
                       RETURNING id""",
                    payload,
                )
                seen_ids.add(cur.fetchone()["id"])
                summary["created"] += 1

        if replace_all and seen_ids:
            placeholders = ",".join(["%s"] * len(seen_ids))
            cur = db.execute(f"DELETE FROM deals WHERE id NOT IN ({placeholders})",
                             tuple(seen_ids))
            summary["deleted"] = cur.rowcount

    # ---------------- Execution Framework (8 Proofs) ----------------
    if "Execution Framework" in wb.sheetnames:
        by_deal = {}
        for r in wb["Execution Framework"].iter_rows(min_row=2, values_only=True):
            r = list(r) + [None] * (8 - len(r))
            deal_id, _, _, _, proof_name, status, due, notes = r[:8]
            if deal_id in (None, "") or not proof_name:
                continue
            try:
                deal_id = int(deal_id)
            except (TypeError, ValueError):
                continue
            # match by proof name (or key), case-insensitive
            label = str(proof_name).strip().lower()
            key = next((k for k in PROOF_KEYS
                        if k == label or PROOF_NAMES[k].lower() == label), None)
            if not key:
                continue
            due_txt = ""
            if due not in (None, ""):
                due_txt = due.strftime("%Y-%m-%d") if hasattr(due, "strftime") else str(due).strip()[:10]
            # Evidence: one entry per line, optional "YYYY-MM-DD | text" prefix
            entries = []
            for line in str(notes or "").splitlines():
                line = line.strip()
                if not line:
                    continue
                date_part = ""
                if "|" in line:
                    head, _, tail = line.partition("|")
                    head = head.strip()
                    if len(head) == 10 and head[4] == "-" and head[7] == "-":
                        date_part, line = head, tail.strip()
                if line:
                    entries.append({"text": line, "date": date_part})
            by_deal.setdefault(deal_id, {})[key] = {
                "status": str(status or "not_started").strip().lower().replace(" ", "_"),
                "due": due_txt,
                "entries": entries,
            }
        for deal_id, proofs in by_deal.items():
            existing = db.execute("SELECT proofs FROM deals WHERE id = %s", (deal_id,)).fetchone()
            if not existing:
                continue
            merged = normalize_proofs(json.loads(existing["proofs"] or "{}"))
            merged.update(normalize_proofs(proofs))
            db.execute("UPDATE deals SET proofs = %s, updated_at = CURRENT_TIMESTAMP::text WHERE id = %s",
                       (json.dumps(merged), deal_id))
        summary["proofs_updated"] = len(by_deal)

    # ---------------- Config ----------------
    if "Config" in wb.sheetnames:
        incoming = {}
        for k, v in wb["Config"].iter_rows(min_row=2, values_only=True):
            if not k:
                continue
            key = str(k).strip()
            if key in CONFIG_INT_KEYS:
                try:
                    incoming[key] = int(float(v or 0))
                except (TypeError, ValueError):
                    pass
            elif key in CONFIG_JSON_KEYS:
                try:
                    incoming[key] = json.loads(v) if isinstance(v, str) else v
                except (TypeError, ValueError):
                    pass
        if incoming:
            row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
            merged = config_to_dict(row)
            merged.update(incoming)
            db.execute(
                """UPDATE config SET target_amount=%s, strategic_pillars=%s, squads=%s, stages=%s,
                   am_targets=%s, am_achievements=%s, am_recurring=%s, current_achievement=%s,
                   recurring_revenue=%s, updated_at=CURRENT_TIMESTAMP::text WHERE id=%s""",
                (int(merged["target_amount"] or 0), json.dumps(merged["strategic_pillars"]),
                 json.dumps(merged["squads"]), json.dumps(merged["stages"]),
                 json.dumps(merged["am_targets"]), json.dumps(merged["am_achievements"]),
                 json.dumps(merged["am_recurring"]), int(merged["current_achievement"] or 0),
                 int(merged["recurring_revenue"] or 0), row["id"]),
            )
            summary["config_updated"] = True

    # ---------------- Users (never overwrites existing passwords) ----------------
    if "Users" in wb.sheetnames:
        for uname, fname, role in wb["Users"].iter_rows(min_row=2, values_only=True):
            username = str(uname or "").strip()
            role = str(role or "").strip()
            if not username or role not in VALID_ROLES:
                continue
            existing = db.execute("SELECT id FROM users WHERE username = %s",
                                  (username,)).fetchone()
            if existing:
                db.execute("UPDATE users SET full_name = %s, role = %s WHERE id = %s",
                           (str(fname or "").strip() or username, role, existing["id"]))
            else:
                db.execute(
                    "INSERT INTO users (username, password, role, full_name) VALUES (%s,%s,%s,%s)",
                    (username, _hash("changeme123"), role,
                     str(fname or "").strip() or username),
                )
                summary["users_created"] += 1

    db.commit()
    return jsonify({"ok": True, "summary": summary})


# --------------------------------------------------------------------------
# Performance snapshot: import the monthly "ACH" workbook from the performance team
# --------------------------------------------------------------------------
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _num(v):
    """Excel cell -> float, tolerating blanks, text and tiny float noise."""
    if v is None or isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        return 0.0 if abs(v) < 1 else float(v)
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def am_key(name):
    """Loose key so 'Ashari Asrar' matches the dashboard's 'Ashari'."""
    return " ".join(str(name or "").lower().replace(".", " ").split())


def am_matches(perf_name, dash_name):
    a, b = am_key(perf_name), am_key(dash_name)
    if not a or not b:
        return False
    return a == b or a.startswith(b) or b.startswith(a)


def _hdr(v):
    """Header cell -> lower-case single-spaced text ('Target\nFY 2026' -> 'target fy 2026')."""
    return " ".join(str(v or "").lower().split())


def parse_performance_workbook(wb):
    """Read the 'PODS (2)' and 'byAccount (BP)' sheets into plain dicts.

    Columns are found by their header text, not fixed positions: the performance
    team adds/moves columns between monthly files (e.g. Traffic Flag, an Ach%
    column, which months are actual vs forecast). The old fixed positions are
    only a fallback when a header is not found."""
    am_rows, accounts = [], []

    # ---- Sheet 1: per-AM monthly target/actual/forecast + MRC/pipeline/PO + summary
    sheet = None
    for nm in wb.sheetnames:
        if nm.strip().lower().startswith("pods"):
            sheet = wb[nm]
            break
    if sheet is not None:
        maxc = min(sheet.max_column, 120)
        h2 = {c: _hdr(sheet.cell(row=2, column=c).value) for c in range(1, maxc + 1)}
        h3 = {c: _hdr(sheet.cell(row=3, column=c).value) for c in range(1, maxc + 1)}
        h1 = {c: _hdr(sheet.cell(row=1, column=c).value) for c in range(1, maxc + 1)}

        # summary block starts at the "AM" header (CE); monthly/series blocks are left of it
        sum_start = next((c for c in range(40, maxc + 1) if h2[c] == "am"), 83)

        # monthly Target / Actual-or-Forecast pairs: the month name sits over its Target column
        month_cols = {}
        for c in range(4, sum_start):
            m = h2[c][:3].title()
            if m in MONTHS and m not in month_cols and h3.get(c, "").startswith("target"):
                month_cols[m] = c
        if len(month_cols) < 12:  # fall back to the old fixed layout for any month not found
            for mi, m in enumerate(MONTHS):
                month_cols.setdefault(m, 4 + mi * 3)

        def block_start(label, default):
            return next((c for c in range(4, sum_start) if h2[c] == label), default)

        mrc0 = block_start("mrc actual", 41)
        pipe0 = block_start("pipeline", 55)
        po0 = block_start("po on hand", 69)

        def summ(prefix, default, exact=False):
            for c in range(sum_start, maxc + 1):
                for h in (h2[c], h1[c]):
                    if (h == prefix) if exact else h.startswith(prefix):
                        return c
            return default

        c_target = summ("target", 84)
        c_actual = next((c for c in range(sum_start, maxc + 1)
                         if h2[c].startswith(("forecast ytd", "actual ytd"))), 85)
        c_mrc = summ("mrc", 86)
        c_po = summ("po on hand", 87)
        c_fc = summ("total forecast", 88)
        c_gap = summ("gap", 89, exact=True)
        c_cons = summ("conservative", 90)
        c_pipe = summ("current pipeline", 92)

        # Only the first block (down to its "Total" row) carries the FY summary;
        # the YTD block further down repeats the AM names with a different layout.
        for r in range(4, 40):
            first_col = str(sheet.cell(row=r, column=1).value or "").strip().lower()
            if first_col == "total":
                break
            am = sheet.cell(row=r, column=3).value
            if not am or str(am).strip().lower() in ("total", "am name"):
                continue
            monthly = []
            for mi, mname in enumerate(MONTHS):
                base = month_cols[mname]
                monthly.append({
                    "month": mname,
                    "target": _num(sheet.cell(row=r, column=base).value),
                    "value": _num(sheet.cell(row=r, column=base + 1).value),
                    # the column under the month is labelled "Actual" or "Forecast"
                    "is_forecast": h3.get(base + 1, "").startswith("forecast") if h3.get(base + 1) else mi >= 6,
                })
            series = lambda start: [_num(sheet.cell(row=r, column=start + i).value)
                                    for i in range(12)]
            am_rows.append({
                "am": str(am).strip(),
                "monthly": monthly,
                "mrc_monthly": series(mrc0),
                "pipeline_monthly": series(pipe0),
                "po_monthly": series(po0),
                "target_fy": _num(sheet.cell(row=r, column=c_target).value),
                "actual_ytd": _num(sheet.cell(row=r, column=c_actual).value),
                "mrc_rest": _num(sheet.cell(row=r, column=c_mrc).value),
                "po_hand": _num(sheet.cell(row=r, column=c_po).value),
                "forecast_fy": _num(sheet.cell(row=r, column=c_fc).value),
                "gap": _num(sheet.cell(row=r, column=c_gap).value),
                "conservative_pipeline": _num(sheet.cell(row=r, column=c_cons).value),
                "current_pipeline": _num(sheet.cell(row=r, column=c_pipe).value),
            })

    # ---- Sheet 2: account-level monthly revenue
    acc_sheet = None
    for nm in wb.sheetnames:
        if "account" in nm.strip().lower():
            acc_sheet = wb[nm]
            break
    if acc_sheet is not None:
        # find the header row (it moves between files) by its "Mapping Account"/"AM Name" cells
        hdr_row, cols = 3, {}
        for r in range(1, 9):
            row = {c: _hdr(acc_sheet.cell(row=r, column=c).value) for c in range(1, min(acc_sheet.max_column, 60) + 1)}
            if "mapping account" in row.values() or "am name" in row.values():
                hdr_row = r
                for c, h in row.items():
                    cols.setdefault(h, c)
                break
        c_acc = cols.get("mapping account", 7 if not cols else cols.get("account", 7))
        c_pods = cols.get("pods", 9)
        c_am = cols.get("am name", 10)
        c_pillar = cols.get("6 product pillars", 1)
        c_cat = cols.get("6 product pillars p4", 4)
        c_mrc = cols.get("mrc finance", 5)
        month_cols = []
        for c in range(max(c_am, c_pods) + 1, acc_sheet.max_column + 1):
            h = acc_sheet.cell(row=hdr_row, column=c).value
            if hasattr(h, "strftime"):
                month_cols.append((c, h.strftime("%Y-%m")))
            elif isinstance(h, str) and h[:4].isdigit() and "-" in h:
                month_cols.append((c, h[:7]))
        for r in range(hdr_row + 1, acc_sheet.max_row + 1):
            account = acc_sheet.cell(row=r, column=c_acc).value
            if not account:
                continue
            # This sheet carries every Business Engine 1 pod's accounts (Head 1/2/3),
            # not just PODS 2's (Head 2) - without this filter, Account Coverage gets
            # polluted with other teams' accounts and AMs.
            pods_val = str(acc_sheet.cell(row=r, column=c_pods).value or "")
            if not _HEAD2_RE.search(pods_val):
                continue
            months = {}
            for c, label in month_cols:
                months[label] = _num(acc_sheet.cell(row=r, column=c).value)
            if not any(months.values()):
                continue
            accounts.append({
                "pillar": str(acc_sheet.cell(row=r, column=c_pillar).value or ""),
                "revenue_category": str(acc_sheet.cell(row=r, column=c_cat).value or ""),
                "mrc_type": str(acc_sheet.cell(row=r, column=c_mrc).value or ""),
                "account": str(account).strip(),
                "pods": pods_val.strip(),
                "am": str(acc_sheet.cell(row=r, column=c_am).value or "").strip(),
                "months": months,
            })
    return am_rows, accounts


@app.route("/api/performance", methods=["GET"])
@login_required()
def get_performance():
    db = get_db()
    row = db.execute("SELECT * FROM performance ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return jsonify({"available": False})
    return jsonify({
        "available": True,
        "label": row["label"],
        "source_file": row["source_file"],
        "uploaded_at": row["uploaded_at"],
        "am_summary": json.loads(row["am_summary"] or "[]"),
        "accounts": json.loads(row["accounts"] or "[]"),
    })


@app.route("/api/config/am_targets/import", methods=["POST"])
@login_required(roles=("admin",))
def import_am_targets():
    """Bulk-update AM Target/YTD Actual/Recurring FY26 from the same monthly
    'PODS (2)' performance workbook already used for Performance import, instead
    of retyping each figure by hand in Settings -> Account Manager Targets."""
    try:
        from openpyxl import load_workbook
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload."}), 500

    upload = request.files.get("file")
    if not upload:
        return jsonify({"error": "No file uploaded"}), 400

    try:
        wb = load_workbook(upload, data_only=True)
    except Exception as exc:
        return jsonify({"error": f"Could not read this file as .xlsx ({exc})"}), 400

    am_rows, _accounts = parse_performance_workbook(wb)
    if not am_rows:
        return jsonify({"error": "No recognisable per-AM figures found. Expected the same "
                                 "workbook used for Performance import, with a sheet named "
                                 "like 'PODS (2)'."}), 400

    db = get_db()
    row = db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone()
    cfg = config_to_dict(row)
    am_targets = dict(cfg["am_targets"])
    am_achievements = dict(cfg["am_achievements"])
    am_recurring = dict(cfg["am_recurring"])

    known_ams = [u["full_name"] for u in db.execute(
        "SELECT full_name FROM users WHERE role = 'account_manager'").fetchall()]

    updated, unmatched = [], []
    for r in am_rows:
        dash_am = next((am for am in known_ams if am_matches(r["am"], am)), None)
        if not dash_am:
            unmatched.append(r["am"])
            continue
        am_targets[dash_am] = int(r["target_fy"] or 0)
        am_achievements[dash_am] = int(r["actual_ytd"] or 0)
        am_recurring[dash_am] = int(r["mrc_rest"] or 0)
        updated.append(dash_am)

    db.execute(
        """UPDATE config SET am_targets = %s, am_achievements = %s, am_recurring = %s,
           updated_at = CURRENT_TIMESTAMP::text WHERE id = %s""",
        (json.dumps(am_targets), json.dumps(am_achievements), json.dumps(am_recurring), row["id"]),
    )
    db.commit()
    row = db.execute("SELECT * FROM config WHERE id = %s", (row["id"],)).fetchone()
    return jsonify({"ok": True, "updated": updated, "unmatched": unmatched, "config": config_to_dict(row)})


@app.route("/api/performance/import", methods=["POST"])
@login_required(roles=("admin",))
def import_performance():
    try:
        from openpyxl import load_workbook
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload."}), 500

    upload = request.files.get("file")
    if not upload:
        return jsonify({"error": "No file uploaded"}), 400
    label = (request.form.get("label") or "").strip()

    try:
        wb = load_workbook(upload, data_only=True)
    except Exception as exc:
        return jsonify({"error": f"Could not read this file as .xlsx ({exc})"}), 400

    am_rows, accounts = parse_performance_workbook(wb)
    if not am_rows and not accounts:
        return jsonify({"error": "No recognisable data. Expected a sheet named like "
                                 "'PODS (2)' and one like 'byAccount (BP)'."}), 400

    db = get_db()
    db.execute(
        "INSERT INTO performance (label, source_file, am_summary, accounts) VALUES (%s, %s, %s, %s)",
        (label or datetime.now().strftime("%b %Y"),
         getattr(upload, "filename", "") or "",
         json.dumps(am_rows), json.dumps(accounts)),
    )
    # keep the last 12 snapshots
    db.execute("""DELETE FROM performance WHERE id NOT IN
                  (SELECT id FROM performance ORDER BY id DESC LIMIT 12)""")
    removed = _sync_account_coverage(db, accounts)
    _sync_visit_accounts_from_coverage(db)
    db.commit()
    return jsonify({"ok": True, "am_count": len(am_rows), "account_rows": len(accounts), "removed": removed})


def normalize_account_name(name):
    """Loose key for matching an account name across the performance-team's
    import and whatever an AM typed into the tracker's Customer field."""
    s = str(name or "").strip().lower()
    s = re.sub(r"\b(pt|tbk|persero|cv|ltd|inc|corp|corporation|company|co)\b\.?", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _sync_account_coverage(db, accounts):
    """Sync the monthly ACH import's account list into account_coverage:
    upsert every account this import produced, refreshing the import-sourced
    fields (AM, pillar, size) while leaving any status/champion/notes an AM
    already set untouched, and remove any account_coverage row that was
    previously created by *this same import path* (source='performance')
    but isn't in the current file - e.g. it belonged to another pod that a
    parsing bug used to let through, or it simply dropped off this month's
    workbook. A row sourced from the (richer) master import, added manually,
    or picked up from the Tracker is never touched here, regardless of
    whether it's in this file."""
    agg = {}
    for a in accounts:
        name = str(a.get("account") or "").strip()
        key = normalize_account_name(name)
        if not key:
            continue
        entry = agg.setdefault(key, {"account_name": name, "am": "", "pillar": "",
                                      "revenue_category": "", "size": 0.0})
        entry["size"] += sum(_perf_num(v) for v in (a.get("months") or {}).values())
        if a.get("am"):
            entry["am"] = a["am"]
        if a.get("pillar"):
            entry["pillar"] = a["pillar"]
        if a.get("revenue_category"):
            entry["revenue_category"] = a["revenue_category"]
    for key, e in agg.items():
        existing = db.execute("SELECT id, source FROM account_coverage WHERE account_key = %s", (key,)).fetchone()
        if existing:
            new_source = existing["source"] if existing["source"] in ("performance", "master") else "performance"
            db.execute(
                """UPDATE account_coverage SET account_name=%s, am=%s, pillar=%s, revenue_category=%s,
                       account_size=%s, source=%s, is_manual=false, updated_at=CURRENT_TIMESTAMP::text WHERE id=%s""",
                (e["account_name"], e["am"], e["pillar"], e["revenue_category"], e["size"], new_source, existing["id"]),
            )
        else:
            # A brand-new account that already shows billed revenue is, by
            # definition, an existing customer - not an unreviewed unknown.
            initial_status = "existing_customer" if e["size"] > 0 else "unreviewed"
            db.execute(
                """INSERT INTO account_coverage
                       (account_key, account_name, am, pillar, revenue_category, account_size, source, status, is_manual)
                   VALUES (%s, %s, %s, %s, %s, %s, 'performance', %s, false)""",
                (key, e["account_name"], e["am"], e["pillar"], e["revenue_category"], e["size"], initial_status),
            )

    # Only ever prune rows this same import path created - never master/manual/tracker
    # rows - and only when this import actually produced accounts, so a parsing hiccup
    # that returns zero rows can't wipe out everything that's already there.
    if not agg:
        return 0
    current_keys = list(agg.keys())
    cur = db.execute(
        "DELETE FROM account_coverage WHERE source = 'performance' AND NOT (account_key = ANY(%s))",
        (current_keys,),
    )
    return cur.rowcount


_HEAD2_RE = re.compile(r"head\s*2\b", re.I)

# Account Coverage relationship-status taxonomy: not just "bad" states like a
# CRM lead-status field usually has - an account can be in genuinely good
# standing (already a customer, good rapport) without an open opportunity.
COV_STATUSES = (
    "unreviewed", "existing_customer", "preferred", "growth_potential",
    "at_risk", "low_priority", "no_contact", "not_preferable",
)


def parse_master_account_workbook(wb):
    """Read the broader Engine-1-wide 'Master Account Planning' workbook
    (sheets named like 'Target & AM name' and 'Revenue Data') and pull out
    only the PODS 2 rows (PODS/Engine Head column reading 'Business Engine 1
    Head 2'), keyed by normalized account name. Distinct layout from the
    monthly PODS-2-only ACH file parsed by parse_performance_workbook().

    Uses sequential iter_rows(values_only=True) rather than .cell() random
    access - this file's real sheets can carry 1M+ nominal rows (Excel's
    formatting bloat far past the last populated row), and random-access
    .cell() calls are painfully slow row-by-row on an openpyxl read_only
    sheet of that size. Stops early once a long stretch of fully-blank rows
    is seen after real data has started, since the padding is otherwise
    empty for the rest of the sheet."""
    target_sheet = revenue_sheet = None
    for nm in wb.sheetnames:
        low = nm.strip().lower()
        if target_sheet is None and "target" in low:
            target_sheet = wb[nm]
        if revenue_sheet is None and "revenue" in low:
            revenue_sheet = wb[nm]

    accounts = {}

    def cellv(row, idx):
        return row[idx] if idx < len(row) else None

    if target_sheet is not None:
        blanks = 0
        for row in target_sheet.iter_rows(min_row=2, values_only=True):
            if not any(v is not None for v in row):
                blanks += 1
                if blanks > 500:
                    break
                continue
            blanks = 0
            engine_head = str(cellv(row, 2) or "")
            if not _HEAD2_RE.search(engine_head):
                continue
            name = str(cellv(row, 3) or "").strip()
            key = normalize_account_name(name)
            if not key:
                continue
            e = accounts.setdefault(key, {"account_name": name, "am": "", "pillar": "",
                                           "revenue_category": "", "size": 0.0, "target": 0.0})
            e["target"] += _perf_num(cellv(row, 6))
            am = str(cellv(row, 7) or "").strip()
            if am:
                e["am"] = am

    if revenue_sheet is not None:
        header_rows = list(revenue_sheet.iter_rows(min_row=3, max_row=3, values_only=True))
        header = header_rows[0] if header_rows else ()
        # Only the first contiguous run of dated columns (the real monthly revenue
        # block, e.g. J-N) - this sheet repeats the same month dates again for a
        # "Same"/"OTC" status block and then a numeric "movement" (delta) block
        # further right, each separated by one blank column. Scanning the whole
        # row for anything date-like (rather than stopping at the first blank
        # once a run has started) would silently sum all three blocks together,
        # corrupting the real revenue figure with unrelated status/delta values.
        month_idxs = []
        for i in range(9, len(header)):
            h = header[i]
            is_month = hasattr(h, "strftime") or (isinstance(h, str) and h.strip())
            if not is_month:
                if month_idxs:
                    break
                continue
            month_idxs.append(i)
        blanks = 0
        for row in revenue_sheet.iter_rows(min_row=4, values_only=True):
            if not any(v is not None for v in row):
                blanks += 1
                if blanks > 500:
                    break
                continue
            blanks = 0
            pods = str(cellv(row, 7) or "")
            if not _HEAD2_RE.search(pods):
                continue
            name = str(cellv(row, 5) or "").strip()
            key = normalize_account_name(name)
            if not key:
                continue
            e = accounts.setdefault(key, {"account_name": name, "am": "", "pillar": "",
                                           "revenue_category": "", "size": 0.0, "target": 0.0})
            e["size"] += sum(_perf_num(cellv(row, i)) for i in month_idxs)
            pillar = str(cellv(row, 0) or "").strip()
            if pillar:
                e["pillar"] = pillar
            rev_cat = str(cellv(row, 3) or "").strip()
            if rev_cat:
                e["revenue_category"] = rev_cat
            am = str(cellv(row, 8) or "").strip()
            if am and not e["am"]:
                e["am"] = am

    return accounts


def _sync_tracker_only_accounts(db):
    """A tracker opportunity for a company the performance team never handed
    the AM is itself a coverage-relevant fact, not something to hide: give it
    a coverage row (source='tracker') the first time it's seen so it counts
    toward the new-vs-official split and can be tagged like any other."""
    existing_keys = {r["account_key"] for r in db.execute("SELECT account_key FROM account_coverage").fetchall()}
    rows = db.execute("SELECT DISTINCT customer, assigned_am FROM deals").fetchall()
    added = False
    seen = set()
    for r in rows:
        name = str(r["customer"] or "").strip()
        key = normalize_account_name(name)
        if not key or key in existing_keys or key in seen:
            continue
        seen.add(key)
        db.execute(
            "INSERT INTO account_coverage (account_key, account_name, am, source, is_manual) VALUES (%s, %s, %s, 'tracker', false)",
            (key, name, r["assigned_am"] or ""),
        )
        added = True
    if added:
        db.commit()


@app.route("/api/account_coverage/import_master", methods=["POST"])
@login_required(roles=("admin",))
def import_master_accounts():
    try:
        from openpyxl import load_workbook
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload."}), 500
    upload = request.files.get("file")
    if not upload:
        return jsonify({"error": "No file uploaded"}), 400
    try:
        # read_only: this workbook can carry 1M+ nominal rows of Excel padding
        # well past the real data - loading it normally is far too slow.
        wb = load_workbook(upload, data_only=True, read_only=True)
    except Exception as exc:
        return jsonify({"error": f"Could not read this file as .xlsx ({exc})"}), 400

    accounts = parse_master_account_workbook(wb)
    if not accounts:
        return jsonify({"error": "No PODS 2 (Business Engine 1 Head 2) rows found. Expected sheets "
                                 "named like 'Target & AM name' and 'Revenue Data'."}), 400

    db = get_db()
    created = updated = 0
    for key, e in accounts.items():
        existing = db.execute("SELECT id FROM account_coverage WHERE account_key = %s", (key,)).fetchone()
        if existing:
            db.execute(
                """UPDATE account_coverage SET account_name=%s, am=%s, pillar=%s, revenue_category=%s,
                       account_size=%s, account_target=%s, source='master', is_manual=false,
                       updated_at=CURRENT_TIMESTAMP::text WHERE id=%s""",
                (e["account_name"], e["am"], e["pillar"], e["revenue_category"], e["size"], e["target"], existing["id"]),
            )
            updated += 1
        else:
            initial_status = "existing_customer" if e["size"] > 0 else "unreviewed"
            db.execute(
                """INSERT INTO account_coverage
                       (account_key, account_name, am, pillar, revenue_category, account_size, account_target, source, status, is_manual)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'master', %s, false)""",
                (key, e["account_name"], e["am"], e["pillar"], e["revenue_category"], e["size"], e["target"], initial_status),
            )
            created += 1

    # This file is the authoritative PODS 2 account list (per its own description in
    # Settings), so it prunes both master- and performance-sourced strays that aren't
    # in it - not just rows it created itself. A performance-only import is a narrower
    # monthly snapshot (only accounts with billed revenue that month) and can't safely
    # make that call, but the master list is a complete account registry, so anything
    # import-sourced and missing from it genuinely doesn't belong (e.g. it belonged to
    # another pod that a parsing bug used to let through). Tracker/manual rows - real
    # local work, not an import artifact - are never touched here.
    removed = 0
    if accounts:
        current_keys = list(accounts.keys())
        cur = db.execute(
            "DELETE FROM account_coverage WHERE source IN ('master', 'performance') AND NOT (account_key = ANY(%s))",
            (current_keys,),
        )
        removed = cur.rowcount
    visit_added = _sync_visit_accounts_from_coverage(db)
    db.commit()
    return jsonify({"ok": True, "created": created, "updated": updated, "removed": removed, "total": len(accounts), "visit_accounts_added": visit_added})


def _deals_by_account_key(db):
    """normalized customer name -> list of tracker deals for that account
    (PODS-2 has no closed-lost concept of its own, so every deal counts as
    the account being actively worked)."""
    rows = db.execute(
        "SELECT id, deal_name, customer, stage, assigned_am FROM deals"
    ).fetchall()
    out = {}
    for r in rows:
        key = normalize_account_name(r["customer"])
        if not key:
            continue
        out.setdefault(key, []).append({
            "id": r["id"], "deal_name": r["deal_name"],
            "stage": r["stage"], "assigned_am": r["assigned_am"],
        })
    return out


@app.route("/api/account_coverage", methods=["GET"])
@login_required()
def get_account_coverage():
    user = g.current_user
    db = get_db()
    _sync_tracker_only_accounts(db)
    rows = db.execute("SELECT * FROM account_coverage ORDER BY account_target DESC, account_size DESC").fetchall()
    deals_by_key = _deals_by_account_key(db)
    out = []
    for r in rows:
        if user["role"] == "account_manager" and not _perf_am_matches(r["am"], user["full_name"]):
            continue
        open_deals = deals_by_key.get(r["account_key"], [])
        out.append({
            "id": r["id"], "account_key": r["account_key"], "account_name": r["account_name"],
            "am": r["am"], "pillar": r["pillar"], "revenue_category": r["revenue_category"],
            "account_size": r["account_size"], "account_target": r["account_target"],
            "size": r["account_target"] if r["account_target"] else r["account_size"],
            "source": r["source"], "is_manual": bool(r["is_manual"]),
            "status": r["status"], "is_champion": bool(r["is_champion"]), "notes": r["notes"] or "",
            "updated_at": r["updated_at"],
            "open_deals": open_deals, "deal_count": len(open_deals),
        })
    return jsonify({"accounts": out})


@app.route("/api/account_coverage", methods=["POST"])
@login_required(roles=("admin", "account_manager"))
def create_account_coverage():
    user = g.current_user
    data = request.get_json(force=True) or {}
    account_name = str(data.get("account_name") or "").strip()
    key = normalize_account_name(account_name)
    if not key:
        return jsonify({"error": "Account name is required"}), 400
    if user["role"] == "account_manager":
        am = user["full_name"]
    else:
        am = str(data.get("am") or "").strip()
        if not am:
            return jsonify({"error": "AM is required"}), 400
    db = get_db()
    existing = db.execute("SELECT id FROM account_coverage WHERE account_key = %s", (key,)).fetchone()
    if existing:
        return jsonify({"error": "This account is already tracked", "id": existing["id"]}), 409
    pillar = str(data.get("pillar") or "").strip()
    db.execute(
        """INSERT INTO account_coverage (account_key, account_name, am, pillar, source, is_manual, status)
           VALUES (%s, %s, %s, %s, 'manual', true, 'unreviewed')""",
        (key, account_name, am, pillar),
    )
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/account_coverage/<int:cov_id>", methods=["PUT"])
@login_required(roles=("admin", "account_manager"))
def update_account_coverage(cov_id):
    user = g.current_user
    db = get_db()
    row = db.execute("SELECT * FROM account_coverage WHERE id = %s", (cov_id,)).fetchone()
    if not row:
        return jsonify({"error": "Not found"}), 404
    if user["role"] == "account_manager" and not _perf_am_matches(row["am"], user["full_name"]):
        return jsonify({"error": "Not your account"}), 403
    data = request.get_json(force=True) or {}
    status = data.get("status", row["status"])
    if status not in COV_STATUSES:
        return jsonify({"error": "Invalid status"}), 400
    is_champion = bool(data.get("is_champion", row["is_champion"]))
    notes = str(data.get("notes", row["notes"] or ""))[:2000]
    db.execute(
        "UPDATE account_coverage SET status=%s, is_champion=%s, notes=%s, updated_at=CURRENT_TIMESTAMP::text WHERE id=%s",
        (status, is_champion, notes, cov_id),
    )
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/account_coverage/<int:cov_id>", methods=["DELETE"])
@login_required(roles=("admin", "account_manager"))
def delete_account_coverage(cov_id):
    user = g.current_user
    db = get_db()
    row = db.execute("SELECT * FROM account_coverage WHERE id = %s", (cov_id,)).fetchone()
    if not row:
        return jsonify({"error": "Not found"}), 404
    if not row["is_manual"]:
        return jsonify({"error": "Imported accounts can't be deleted, only re-tagged"}), 400
    if user["role"] == "account_manager" and not _perf_am_matches(row["am"], user["full_name"]):
        return jsonify({"error": "Not your account"}), 403
    db.execute("DELETE FROM account_coverage WHERE id = %s", (cov_id,))
    db.commit()
    return jsonify({"ok": True})


def _perf_am_matches(a, b):
    """Loose match: exact, or one name is a prefix of the other (mirrors the frontend)."""
    an = " ".join(str(a or "").lower().split())
    bn = " ".join(str(b or "").lower().split())
    if not an or not bn:
        return False
    return an == bn or an.startswith(bn) or bn.startswith(an)


def _perf_num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


@app.route("/api/performance/export_pdf", methods=["GET"])
@login_required()
def export_performance_pdf():
    """Performance summary as a PDF: team scorecard, gap coverage, per-AM
    breakdown, churn/growth and product-pillar mix — the same numbers shown
    on the Performance tab, snapshotted for sharing outside the dashboard."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    db = get_db()
    row = db.execute("SELECT * FROM performance ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return jsonify({"error": "No performance data has been uploaded yet."}), 400

    am_summary = json.loads(row["am_summary"] or "[]")
    accounts = json.loads(row["accounts"] or "[]")
    am_filter = (request.args.get("am") or "").strip()

    am_rows = [a for a in am_summary if not am_filter or _perf_am_matches(a.get("am"), am_filter)]
    am_names = [a.get("am") for a in am_summary]

    def account_in_scope(r):
        if am_filter:
            return _perf_am_matches(r.get("am"), am_filter)
        return any(_perf_am_matches(r.get("am"), n) for n in am_names)

    acc_rows = [r for r in accounts if account_in_scope(r)]

    def s(key):
        return sum(_perf_num(a.get(key)) for a in am_rows)

    target, actual = s("target_fy"), s("actual_ytd")
    mrc, po, forecast, gap = s("mrc_rest"), s("po_hand"), s("forecast_fy"), s("gap")
    need, pipe = s("conservative_pipeline"), s("current_pipeline")
    attain = (actual / target * 100) if target else 0

    # ---- churn / growth: most recent two months across in-scope accounts ----
    month_keys = sorted({m for r in acc_rows for m in (r.get("months") or {}).keys()})
    by_acc = {}
    for r in acc_rows:
        key = r.get("account")
        entry = by_acc.setdefault(key, {"account": key, "am": r.get("am"), "months": {}})
        for m, v in (r.get("months") or {}).items():
            entry["months"][m] = entry["months"].get(m, 0) + _perf_num(v)
    deltas = []
    if len(month_keys) >= 2:
        cur_k, prev_k = month_keys[-1], month_keys[-2]
        for a in by_acc.values():
            cur, prev = a["months"].get(cur_k, 0), a["months"].get(prev_k, 0)
            if prev > 0 or cur > 0:
                deltas.append({"account": a["account"], "am": a["am"] or "",
                               "cur": cur, "prev": prev, "delta": cur - prev})
    down = sorted([d for d in deltas if d["delta"] < 0], key=lambda x: x["delta"])[:10]
    up = sorted([d for d in deltas if d["delta"] > 0], key=lambda x: x["delta"], reverse=True)[:10]

    # ---- revenue by product pillar (sum across all months in scope) ----
    by_pillar = {}
    for r in acc_rows:
        total = sum(_perf_num(v) for v in (r.get("months") or {}).values())
        p = r.get("pillar") or "-"
        by_pillar[p] = by_pillar.get(p, 0) + total
    pillar_entries = sorted(by_pillar.items(), key=lambda x: x[1], reverse=True)
    pillar_total = sum(v for _, v in pillar_entries) or 1

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4, topMargin=1.5 * cm, bottomMargin=1.5 * cm,
        leftMargin=1.6 * cm, rightMargin=1.6 * cm,
    )
    styles = getSampleStyleSheet()
    brand = colors.HexColor("#1a73e8")
    title_style = ParagraphStyle("PTitle", parent=styles["Title"], fontSize=18, textColor=brand)
    h2_style = ParagraphStyle("PH2", parent=styles["Heading2"], fontSize=13, textColor=brand,
                              spaceBefore=14, spaceAfter=6)
    body_style = styles["BodyText"]

    def make_table(data, col_widths):
        t = Table(data, colWidths=col_widths)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), brand),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#dadce0")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f3f4")]),
            ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        return t

    story = [
        Paragraph("H2 2026 Command Center - PODS 2", title_style),
        Paragraph("Performance Summary Report" + (f" — {am_filter}" if am_filter else ""), styles["Heading3"]),
        Paragraph(f"Snapshot: {row['label'] or 'untitled'} (uploaded {str(row['uploaded_at'])[:10]}) "
                  f"&middot; Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}", body_style),
        Spacer(1, 0.4 * cm),
    ]

    # Gap first — the top-priority number for management.
    story.append(Paragraph("Team Scorecard &amp; Gap", h2_style))
    story.append(make_table([
        ["Metric", "Value"],
        ["Target FY26", _fmt_idr(target)],
        ["Actual YTD", _fmt_idr(actual)],
        ["MRC (rest of year)", _fmt_idr(mrc)],
        ["PO on Hand", _fmt_idr(po)],
        ["Total Forecast", _fmt_idr(forecast)],
        ["Gap to Target", _fmt_idr(gap)],
        ["Attainment", f"{attain:.1f}%"],
    ], [8 * cm, 8 * cm]))
    story.append(Spacer(1, 0.3 * cm))

    story.append(Paragraph("Pipeline Cover for the Gap", h2_style))
    cover_note = (f"Gap of {_fmt_idr(gap)} needs {_fmt_idr(need)} of pipeline (conservative 3x rule). "
                  f"Current pipeline is {_fmt_idr(pipe)} — "
                  + ("covered." if pipe >= need else f"short by {_fmt_idr(max(need - pipe, 0))}."))
    story.append(Paragraph(cover_note, body_style))
    story.append(Spacer(1, 0.4 * cm))

    story.append(Paragraph("Account Manager Performance", h2_style))
    am_table_rows = [["Account Manager", "Target FY26", "Actual YTD", "% Ach", "Forecast", "Gap", "Pipeline"]]
    for a in sorted(am_rows, key=lambda x: _perf_num(x.get("target_fy")), reverse=True):
        t, ac = _perf_num(a.get("target_fy")), _perf_num(a.get("actual_ytd"))
        pct = f"{(ac / t * 100):.1f}%" if t else "-"
        am_table_rows.append([a.get("am") or "", _fmt_idr(t), _fmt_idr(ac), pct,
                              _fmt_idr(_perf_num(a.get("forecast_fy"))), _fmt_idr(_perf_num(a.get("gap"))),
                              _fmt_idr(_perf_num(a.get("current_pipeline")))])
    story.append(make_table(am_table_rows, [3.6 * cm, 2.6 * cm, 2.6 * cm, 1.6 * cm, 2.6 * cm, 2.4 * cm, 2.6 * cm]))
    story.append(Spacer(1, 0.4 * cm))

    if down or up:
        small = ParagraphStyle("psm", parent=body_style, fontSize=8)
        story.append(Paragraph("Churn Watch (vs previous month)", h2_style))
        if down:
            churn_rows = [["Account", "AM", "Previous", "Current", "Change"]]
            for d in down:
                churn_rows.append([Paragraph(d["account"], small), (d["am"] or "").split(" ")[0],
                                   _fmt_idr(d["prev"]), _fmt_idr(d["cur"]), f"-{_fmt_idr(abs(d['delta']))}"])
            story.append(make_table(churn_rows, [5.5 * cm, 2.5 * cm, 2.8 * cm, 2.8 * cm, 2.8 * cm]))
        else:
            story.append(Paragraph("No accounts declined month-over-month.", body_style))
        story.append(Spacer(1, 0.3 * cm))

        story.append(Paragraph("Growing Accounts (vs previous month)", h2_style))
        if up:
            growth_rows = [["Account", "AM", "Previous", "Current", "Change"]]
            for d in up:
                growth_rows.append([Paragraph(d["account"], small), (d["am"] or "").split(" ")[0],
                                    _fmt_idr(d["prev"]), _fmt_idr(d["cur"]), f"+{_fmt_idr(d['delta'])}"])
            story.append(make_table(growth_rows, [5.5 * cm, 2.5 * cm, 2.8 * cm, 2.8 * cm, 2.8 * cm]))
        else:
            story.append(Paragraph("No growth recorded month-over-month.", body_style))
        story.append(Spacer(1, 0.4 * cm))

    if pillar_entries:
        story.append(Paragraph("Revenue by Product Pillar", h2_style))
        pillar_rows = [["Pillar", "Revenue", "Share"]]
        for p, v in pillar_entries:
            pillar_rows.append([p, _fmt_idr(v), f"{v / pillar_total * 100:.0f}%"])
        story.append(make_table(pillar_rows, [8 * cm, 5 * cm, 3 * cm]))
        story.append(Spacer(1, 0.3 * cm))

    story.append(Paragraph(
        "For the full account-level pipeline cross-check (which top accounts have no opportunity "
        "attached in this dashboard), see the Performance tab in the live app.", body_style))

    doc.build(story)
    buf.seek(0)
    filename = f"performance_summary_{date.today().isoformat()}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)


# --------------------------------------------------------------------------
# Execution framework export in the "Sales Activity Tracker" sheet format
# --------------------------------------------------------------------------
TRACKER_HEADERS = ["No.", "PODS ", "Opportunity Name", "Customer", "Account Manager",
                   "TCV (IDR)", "Rev 2026 (IDR)", "Target Quarter",
                   "Pillar (8 Enterprise Proof)", "Activity / Action", "Status",
                   "Due Date", "Completed Date", "Notes"]
TRACKER_STATUS = {"not_started": "Not Started", "planned": "Planned", "in_progress": "In Progress",
                  "done": "Done", "na": "Not Started"}


@app.route("/api/export/tracker_xlsx", methods=["GET"])
@login_required()
def export_tracker_xlsx():
    """One row per activity, ready to paste into the shared Tracker sheet."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
    except ImportError:
        return jsonify({"error": "openpyxl is not installed on the server. "
                                 "Run: pip install --user openpyxl, then reload."}), 500

    db = get_db()
    query = "SELECT * FROM deals"
    params = []
    am = request.args.get("am")
    if am:
        query += " WHERE assigned_am = %s"
        params.append(am)
    query += " ORDER BY assigned_am, deal_name"
    deals = [deal_to_dict(r) for r in db.execute(query, params).fetchall()]
    pod_label = request.args.get("pod", "Pods 2")

    wb = Workbook()
    ws = wb.active
    ws.title = "Tracker"
    ws.append(TRACKER_HEADERS)
    for c in range(1, len(TRACKER_HEADERS) + 1):
        cell = ws.cell(row=1, column=c)
        cell.fill = PatternFill("solid", fgColor="1A73E8")
        cell.font = Font(color="FFFFFF", bold=True)
    ws.freeze_panes = "A2"

    # By default only proofs with something to say are exported (evidence, a target
    # date, or progress). ?include_empty=1 emits a row for every planned proof.
    include_empty = str(request.args.get("include_empty", "")).lower() in ("1", "true", "yes")

    n = 0
    for d in deals:
        proofs = d["proofs"]
        for idx, key in enumerate(PROOF_KEYS, start=1):
            item = proofs.get(key, {})
            status = item.get("status", "not_started")
            if status == "na":
                continue
            entries = item.get("entries", [])
            has_content = bool(entries) or bool(item.get("due")) or status != "not_started"
            if not has_content and not include_empty:
                continue
            pillar = f"{idx}. {PROOF_NAMES[key]}"
            # one row per evidence entry; a proof with none still emits its row
            rows = entries or [{"text": "", "date": "", "status": status}]
            for e in rows:
                n += 1
                e_status = e.get("status") or status
                completed = e.get("date", "") if e_status == "done" else ""
                ws.append([
                    n, pod_label, d["deal_name"], d["customer"], d["assigned_am"],
                    d["estimated_value"] or None, d["revenue_2026"] or None,
                    d["target_quarter"], pillar,
                    e.get("text") or "(activity to be defined)",
                    TRACKER_STATUS.get(e_status, "Not Started"),
                    item.get("due", ""), completed, d["strategy"],
                ])
        # ad-hoc next actions land against Proof of Qualification by default
        for a in d["next_actions"]:
            n += 1
            ws.append([
                n, pod_label, d["deal_name"], d["customer"], d["assigned_am"],
                d["estimated_value"] or None, d["revenue_2026"] or None,
                d["target_quarter"], "1. Proof of Qualification",
                a.get("action", ""), "Done" if a.get("done") else "Not Started",
                a.get("due", ""), a.get("due", "") if a.get("done") else "", d["strategy"],
            ])

    for col, width in zip("ABCDEFGHIJKLMN",
                          [6, 10, 42, 28, 24, 16, 16, 14, 26, 42, 13, 13, 15, 46]):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        row[9].alignment = Alignment(wrap_text=True, vertical="top")
        row[13].alignment = Alignment(wrap_text=True, vertical="top")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    filename = f"tracker_activities_{date.today().isoformat()}.xlsx"
    return send_file(
        buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True, download_name=filename)


# --------------------------------------------------------------------------
# PDF Export
# --------------------------------------------------------------------------
def _fmt_idr(value):
    if value >= 1e9:
        return f"IDR {value/1e9:,.2f}B"
    if value >= 1e6:
        return f"IDR {value/1e6:,.1f}M"
    return f"IDR {value:,.0f}"


@app.route("/api/export/pdf", methods=["GET"])
@login_required()
def export_pdf():
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    db = get_db()
    deals = [deal_to_dict(r) for r in db.execute("SELECT * FROM deals").fetchall()]
    config = config_to_dict(db.execute("SELECT * FROM config ORDER BY id DESC LIMIT 1").fetchone())

    total_pipeline = sum(d["estimated_value"] for d in deals)
    total_rev_2026 = sum(d["revenue_2026"] for d in deals)
    weighted = sum(d["estimated_value"] * d["progress"] / 100 for d in deals)
    target = config["target_amount"]
    achieved = config.get("current_achievement", 0)
    recurring = config.get("recurring_revenue", 0)
    covered = achieved + recurring + total_rev_2026
    remaining_gap = max(target - covered, 0)
    gap = target - total_pipeline
    avg_deal = total_pipeline / len(deals) if deals else 0
    am_targets = config.get("am_targets", {})

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4), topMargin=1.4 * cm, bottomMargin=1.4 * cm,
        leftMargin=1.6 * cm, rightMargin=1.6 * cm,
    )
    styles = getSampleStyleSheet()
    brand = colors.HexColor("#1a73e8")
    title_style = ParagraphStyle("TitleC", parent=styles["Title"], fontSize=18, textColor=brand)
    h2_style = ParagraphStyle("H2C", parent=styles["Heading2"], fontSize=13, textColor=brand,
                              spaceBefore=14, spaceAfter=6)
    body_style = styles["BodyText"]

    def fmt_date(value):
        return value if value else "-"

    def days_label(target_date):
        try:
            delta = (date.fromisoformat(target_date) - date.today()).days
        except (TypeError, ValueError):
            return ""
        if delta < 0:
            return f"{abs(delta)}d overdue"
        if delta == 0:
            return "Today"
        return f"in {delta}d"

    def make_table(data, col_widths):
        t = Table(data, colWidths=col_widths)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), brand),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#dadce0")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f1f3f4")]),
            ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        return t

    story = []
    story.append(Paragraph("H2 2026 Command Center - PODS 2", title_style))
    story.append(Paragraph("Deal Execution &amp; Strategy Report", styles["Heading3"]))
    story.append(Paragraph(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}", body_style))
    story.append(Spacer(1, 0.4 * cm))

    story.append(Paragraph("Executive Summary", h2_style))
    story.append(Paragraph(
        f"Against the full-year 2026 target of {_fmt_idr(target)}, the team has achieved "
        f"{_fmt_idr(achieved)} to date, expects {_fmt_idr(recurring)} in recurring revenue, and is "
        f"tracking {_fmt_idr(total_rev_2026)} of realizable 2026 pipeline across {len(deals)} "
        f"opportunities. That covers {_fmt_idr(covered)}, leaving a remaining gap of "
        f"{_fmt_idr(remaining_gap)} to close. Execution spans four Account Managers across IoT "
        f"Connectivity, Device Bundling, CCTV &amp; Vision Analytics, Enterprise Solutions and "
        f"Digital Reward.",
        body_style,
    ))
    story.append(Spacer(1, 0.3 * cm))

    story.append(Paragraph("Full-Year 2026 Coverage", h2_style))
    story.append(make_table([
        ["Metric", "Value"],
        ["Full-Year 2026 Target", _fmt_idr(target)],
        ["Achieved (YTD)", _fmt_idr(achieved)],
        ["Recurring (upcoming months)", _fmt_idr(recurring)],
        ["2026 Realizable Pipeline", _fmt_idr(total_rev_2026)],
        ["Total Covered", _fmt_idr(covered)],
        ["Remaining Gap to Close", _fmt_idr(remaining_gap)],
    ], [8 * cm, 8 * cm]))
    story.append(Spacer(1, 0.4 * cm))

    story.append(Paragraph("Pipeline KPIs", h2_style))
    story.append(make_table([
        ["Metric", "Value"],
        ["Current Pipeline (TCV)", _fmt_idr(total_pipeline)],
        ["Weighted Pipeline", _fmt_idr(weighted)],
        ["Total Opportunities", str(len(deals))],
        ["Average Deal Size", _fmt_idr(avg_deal)],
    ], [8 * cm, 8 * cm]))
    story.append(Spacer(1, 0.4 * cm))

    # By Account Manager (with target attainment on 2026 revenue)
    story.append(Paragraph("Account Manager Target vs Pipeline", h2_style))
    am_val = {}
    am_rev = {}
    am_cnt = {}
    for d in deals:
        am_val[d["assigned_am"]] = am_val.get(d["assigned_am"], 0) + d["estimated_value"]
        am_rev[d["assigned_am"]] = am_rev.get(d["assigned_am"], 0) + d["revenue_2026"]
        am_cnt[d["assigned_am"]] = am_cnt.get(d["assigned_am"], 0) + 1
    am_rows = [["Account Manager", "Opps", "TCV Pipeline", "2026 Rev", "Target", "Attain."]]
    for am in sorted(am_val, key=lambda k: am_val[k], reverse=True):
        tgt = am_targets.get(am, 0)
        attain = f"{(am_rev[am]/tgt*100):.0f}%" if tgt else "-"
        am_rows.append([am, str(am_cnt[am]), _fmt_idr(am_val[am]),
                        _fmt_idr(am_rev[am]), _fmt_idr(tgt) if tgt else "-", attain])
    story.append(make_table(am_rows, [4.5 * cm, 1.3 * cm, 3.2 * cm, 3.2 * cm, 3.2 * cm, 1.6 * cm]))
    story.append(Spacer(1, 0.4 * cm))

    # By stage
    story.append(Paragraph("Deals by Stage", h2_style))
    stage_counts = {}
    for d in deals:
        stage_counts[d["stage"]] = stage_counts.get(d["stage"], 0) + 1
    story.append(make_table(
        [["Stage", "Count"]] + [[k, str(v)] for k, v in stage_counts.items()],
        [8 * cm, 8 * cm],
    ))
    story.append(Spacer(1, 0.4 * cm))

    # By pillar
    story.append(Paragraph("Pipeline by Strategic Pillar", h2_style))
    pillar_values = {}
    for d in deals:
        pillar_values[d["strategic_pillar"]] = pillar_values.get(d["strategic_pillar"], 0) + d["estimated_value"]
    story.append(make_table(
        [["Strategic Pillar", "Pipeline Value"]] +
        [[k, _fmt_idr(v)] for k, v in sorted(pillar_values.items(), key=lambda x: x[1], reverse=True)],
        [10 * cm, 6 * cm],
    ))
    story.append(Spacer(1, 0.4 * cm))

    # Opportunity detail — one row per opportunity with everything management asks
    # about in review: pillar, quarter, target PO/revenue close dates, and a
    # blocked flag, alongside the value/stage/progress already shown.
    story.append(Paragraph("Opportunity Detail", h2_style))
    small_cell = ParagraphStyle("s", parent=body_style, fontSize=7.5, leading=9)
    detail_rows = [["Opportunity", "Customer", "AM", "Pillar", "TCV", "Rev 2026", "Stage",
                    "Qtr", "Target PO", "Target Rev.", "Prog."]]
    for d in sorted(deals, key=lambda x: x["estimated_value"], reverse=True):
        name = d["deal_name"] + (" ⚠" if d["is_blocked"] else "")
        detail_rows.append([
            Paragraph(name, small_cell),
            Paragraph(d["customer"], small_cell),
            d["assigned_am"].split(" ")[0],
            Paragraph(d["strategic_pillar"] or "-", small_cell),
            _fmt_idr(d["estimated_value"]),
            _fmt_idr(d["revenue_2026"]),
            d["stage"],
            d["target_quarter"] or "-",
            fmt_date(d["expected_po_date"]),
            fmt_date(d["expected_revenue_date"]),
            f"{d['progress']}%",
        ])
    story.append(make_table(detail_rows, [4.4 * cm, 3.2 * cm, 2 * cm, 2.6 * cm, 2.2 * cm, 2.2 * cm,
                                          2 * cm, 1.6 * cm, 2.2 * cm, 2.2 * cm, 1.3 * cm]))
    story.append(Paragraph(
        "⚠ marks a blocked opportunity &mdash; see its blocker note in the dashboard. "
        "Target PO / Target Rev. are the expected PO-received and revenue-booking dates set on "
        "each opportunity's Action Plan.",
        ParagraphStyle("note", parent=body_style, fontSize=7.5, textColor=colors.HexColor("#5f6368")),
    ))
    story.append(Spacer(1, 0.4 * cm))

    # Upcoming target close dates — every dated PO/revenue milestone across the
    # portfolio, nearest first, so management can see what's closing when without
    # cross-referencing each opportunity individually.
    milestones = []
    for d in deals:
        if d["expected_po_date"]:
            milestones.append((d["expected_po_date"], "Target PO", d))
        if d["expected_revenue_date"]:
            milestones.append((d["expected_revenue_date"], "Target Revenue", d))
    if milestones:
        milestones.sort(key=lambda m: m[0])
        story.append(Paragraph("Upcoming Target Close Dates", h2_style))
        ms_rows = [["Date", "In / Overdue", "Milestone", "Opportunity", "Customer", "AM", "Stage"]]
        for dt, kind, d in milestones:
            ms_rows.append([
                dt, days_label(dt), kind,
                Paragraph(d["deal_name"], small_cell),
                Paragraph(d["customer"], small_cell),
                d["assigned_am"].split(" ")[0],
                d["stage"],
            ])
        story.append(make_table(ms_rows, [2.2 * cm, 2.4 * cm, 2.6 * cm, 5 * cm, 3.4 * cm, 2 * cm, 2 * cm]))
        story.append(Spacer(1, 0.4 * cm))

    # Execution framework coverage across the 8 Enterprise Proofs
    if deals:
        story.append(Paragraph("Execution Framework - 8 Enterprise Proofs", h2_style))
        fw_rows = [["#", "Proof", "Done", "In progress", "Not started", "N/A"]]
        for idx, key in enumerate(PROOF_KEYS, start=1):
            counts = {"done": 0, "in_progress": 0, "not_started": 0, "na": 0}
            for d in deals:
                counts[d["proofs"].get(key, {}).get("status", "not_started")] += 1
            fw_rows.append([str(idx), PROOF_NAMES[key], str(counts["done"]),
                            str(counts["in_progress"]), str(counts["not_started"]),
                            str(counts["na"])])
        story.append(make_table(fw_rows, [1 * cm, 6 * cm, 2.2 * cm, 2.6 * cm, 2.6 * cm, 1.6 * cm]))
        avg_fw = round(sum(proof_progress(d["proofs"]) for d in deals) / len(deals))
        story.append(Spacer(1, 0.2 * cm))
        story.append(Paragraph(
            f"Average framework completion across the portfolio: <b>{avg_fw}%</b>.", body_style))
        story.append(Spacer(1, 0.4 * cm))

    # Strategy playbook — the AM's how-to-close per opportunity
    strat_deals = [d for d in deals if (d.get("strategy") or "").strip()]
    if strat_deals:
        story.append(Paragraph("Strategy &amp; How to Close", h2_style))
        small = ParagraphStyle("sm", parent=body_style, fontSize=8)
        strat_rows = [["Opportunity / AM", "Strategy to win &amp; close"]]
        for d in sorted(strat_deals, key=lambda x: x["assigned_am"]):
            label = f"<b>{d['deal_name']}</b><br/>{d['customer']} &middot; {d['assigned_am']}"
            strat_rows.append([Paragraph(label, small), Paragraph(d["strategy"], small)])
        story.append(make_table(strat_rows, [6 * cm, 10 * cm]))
        story.append(Spacer(1, 0.4 * cm))

    story.append(Paragraph("Recommendations for H2 Execution", h2_style))
    blocked = [d for d in deals if d["is_blocked"]]
    recs = [
        "Prioritize Negotiation-stage opportunities with the highest weighted value to accelerate close.",
        "Protect large device-bundling deals by locking fixed partner pricing and delivery timelines.",
        "Assign dedicated, skilled implementation PICs to the largest Enterprise Solutions pursuits.",
        "Maintain frequent customer engagement and manage expectations on CCTV & Vision projects.",
    ]
    if gap > 0:
        recs.insert(0, f"Portfolio is {_fmt_idr(gap)} short of the H2 target - sustain pipeline "
                       f"generation across all four Account Managers.")
    if blocked:
        recs.insert(1, f"{len(blocked)} opportunity(ies) blocked; assign executive sponsors this week.")
    for r in recs:
        story.append(Paragraph(f"&#8226; {r}", body_style))

    doc.build(story)
    buf.seek(0)
    filename = f"deal_tracker_report_{date.today().isoformat()}.pdf"
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=filename)


@app.route("/favicon.ico")
def favicon():
    return redirect(url_for("static", filename="img/favicon-32.png"), code=301)


@app.route("/healthz", methods=["GET"])
def healthz():
    """Unauthenticated liveness probe for Docker's healthcheck - confirms the
    app can actually reach Postgres, not just that the process is up."""
    try:
        with _pool.connection(timeout=3) as db:
            db.execute("SELECT 1")
        return jsonify({"ok": True}), 200
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503


# --------------------------------------------------------------------------
# Bootstrap
# --------------------------------------------------------------------------
init_db()

if __name__ == "__main__":
    app.run(debug=True, port=int(os.environ.get("PORT", 5000)))
