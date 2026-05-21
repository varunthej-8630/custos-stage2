import os
import time
import sqlite3
import json
from datetime import datetime, timedelta
from config.logger import logger

DB_PATH = 'data/custos.db'
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

def get_db_connection():
    """Returns a thread-safe connection to the SQLite database with row factory."""
    conn = sqlite3.connect(DB_PATH, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # Enable foreign keys support
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn

def init_db(seed_admin_pass=None):
    """Initializes the database schema if tables do not exist and seeds initial admin."""
    conn = get_db_connection()
    try:
        # Create users table
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('Admin', 'Operator', 'Viewer')),
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
        ''')

        # Create cameras table
        conn.execute('''
            CREATE TABLE IF NOT EXISTS cameras (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                source TEXT UNIQUE NOT NULL,
                is_active INTEGER DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
        ''')

        # Create zones table (storing all zones of a camera as a JSON string)
        conn.execute('''
            CREATE TABLE IF NOT EXISTS zones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                coordinates TEXT NOT NULL,  -- JSON string [[x1, y1, x2, y2], ...]
                zone_type TEXT NOT NULL CHECK (zone_type IN ('HIGH', 'WATCH')),
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (camera_id) REFERENCES cameras (id) ON DELETE CASCADE
            );
        ''')

        # Create alerts table
        conn.execute('''
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                camera_id INTEGER NOT NULL,
                timestamp TEXT NOT NULL,    -- YYYY-MM-DD HH:MM:SS format or ISO
                score REAL NOT NULL,
                event_log TEXT,             -- JSON string [event1, event2, ...]
                snapshot_path TEXT,
                clip_path TEXT,
                resolved INTEGER DEFAULT 0 CHECK (resolved IN (0, 1)),
                resolved_at TEXT,
                resolved_by TEXT,
                FOREIGN KEY (camera_id) REFERENCES cameras (id) ON DELETE CASCADE
            );
        ''')

        # Create audit_logs table
        conn.execute('''
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                username TEXT,
                action TEXT NOT NULL,
                details TEXT,
                timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
            );
        ''')
        
        conn.commit()
        logger.info("[DATABASE] SQLite database tables initialized successfully.")
        
        # Seed initial admin user if empty
        cursor = conn.execute("SELECT COUNT(*) as cnt FROM users")
        row = cursor.fetchone()
        if row['cnt'] == 0:
            import hashlib
            # Default seed password is "Varunthej@8630" if not provided
            plain_pass = seed_admin_pass or os.getenv('CUSTOS_PASS', 'Varunthej@8630')
            # PBKDF2 with SHA256 (standard and secure, available in standard library hashlib)
            salt = os.urandom(16)
            pw_hash = hashlib.pbkdf2_hmac('sha256', plain_pass.encode('utf-8'), salt, 100000)
            hash_str = f"pbkdf2:sha256:100000${salt.hex()}${pw_hash.hex()}"
            
            conn.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                ('admin', hash_str, 'Admin')
            )
            conn.commit()
            logger.info("[DATABASE] Seeded default Admin user: 'admin'.")
            
        # Seed default camera if empty (Webcam source=0)
        cursor = conn.execute("SELECT COUNT(*) as cnt FROM cameras")
        if cursor.fetchone()['cnt'] == 0:
            conn.execute(
                "INSERT INTO cameras (name, source, is_active) VALUES (?, ?, ?)",
                ('Default Camera 1', '0', 1)
            )
            conn.commit()
            logger.info("[DATABASE] Seeded default camera: 'Default Camera 1' (source=0).")
            
    except Exception as e:
        logger.error("[DATABASE] Error initializing database: %s", e, exc_info=True)
    finally:
        conn.close()

# ── LOGGING / AUDITING HELPER ────────────────────────────────
def log_audit(user_id, username, action, details):
    """Puts a new audit record into the SQLite database."""
    conn = get_db_connection()
    try:
        conn.execute(
            "INSERT INTO audit_logs (user_id, username, action, details) VALUES (?, ?, ?, ?)",
            (user_id, username, action, details)
        )
        conn.commit()
    except Exception as e:
        logger.error("[DATABASE] Audit log writing failed: %s", e)
    finally:
        conn.close()

# ── EVIDENCE RETENTION CLEANUP JOB ────────────────────────────
def run_retention_cleanup(retention_days=30):
    """Deletes evidence files (snapshots, clips) and database rows older than retention_days."""
    logger.info("[RETENTION] Running automated retention cleanup (older than %d days)...", retention_days)
    conn = get_db_connection()
    try:
        cutoff_date = datetime.now() - timedelta(days=retention_days)
        cutoff_str = cutoff_date.strftime('%Y-%m-%d %H:%M:%S')
        
        # Select all alerts older than cutoff
        cursor = conn.execute(
            "SELECT id, snapshot_path, clip_path FROM alerts WHERE timestamp < ?",
            (cutoff_str,)
        )
        old_alerts = cursor.fetchall()
        
        deleted_files_count = 0
        for alert in old_alerts:
            # Delete snapshot file
            if alert['snapshot_path'] and os.path.exists(alert['snapshot_path']):
                try:
                    os.remove(alert['snapshot_path'])
                    deleted_files_count += 1
                except Exception as e:
                    logger.error("[RETENTION] Failed to delete snapshot %s: %s", alert['snapshot_path'], e)
            
            # Delete clip file
            if alert['clip_path'] and os.path.exists(alert['clip_path']):
                try:
                    os.remove(alert['clip_path'])
                    deleted_files_count += 1
                except Exception as e:
                    logger.error("[RETENTION] Failed to delete clip %s: %s", alert['clip_path'], e)
        
        # Delete rows
        cursor = conn.execute("DELETE FROM alerts WHERE timestamp < ?", (cutoff_str,))
        deleted_rows = cursor.rowcount
        conn.commit()
        
        # Deleting old audit logs as well to prevent DB bloat (e.g. keep 90 days of audit logs)
        conn.execute("DELETE FROM audit_logs WHERE timestamp < datetime('now', '-90 days')")
        conn.commit()
        
        conn.execute("VACUUM;") # Free space in SQLite DB
        conn.commit()
        
        logger.info(
            "[RETENTION] Completed. Removed %d alerts, deleted %d files from disk.",
            deleted_rows, deleted_files_count
        )
    except Exception as e:
        logger.error("[RETENTION] Cleanup job crashed: %s", e, exc_info=True)
    finally:
        conn.close()

# Start simple retention thread loop
def start_retention_thread(interval_hours=24, retention_days=30):
    import threading
    def _loop():
        # Wait a minute after startup to avoid interfering with load
        time.sleep(60)
        while True:
            try:
                run_retention_cleanup(retention_days)
            except Exception as e:
                logger.error("[RETENTION] Thread loop error: %s", e)
            time.sleep(interval_hours * 3600)
            
    t = threading.Thread(target=_loop, name="RetentionCleaner", daemon=True)
    t.start()
    logger.info("[RETENTION] Background retention thread started (run every %d hours).", interval_hours)
