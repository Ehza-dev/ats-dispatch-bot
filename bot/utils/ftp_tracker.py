# bot/utils/ftp_tracker.py
"""
ATS Player Tracker — FTP Log Scraping Module
Data layer only — all config pulled from bot.config.cfg
Uses player name as primary key (no Steam IDs available in ATS logs).
Deduplicates events within each poll cycle.
"""

import ftplib
import re
import json
import sqlite3
import shutil
import tempfile
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

from ..config import cfg

# Paths relative to bot/ directory
DB_PATH = Path(__file__).parent.parent / "tracker.db"
STATE_PATH = Path(__file__).parent.parent / "ftp_offset.json"


def _eastern_now():
    try:
        eastern = ZoneInfo("America/New_York")
    except Exception:
        eastern = timezone(timedelta(hours=-5))
    return datetime.now(eastern)


def _current_period_now():
    return _eastern_now().strftime("%Y-%m")

# Regex patterns for ATS log format
# Uptime: HH:MM:SS.mmm from lines like "62:42:06.446 : [MP] ..."
UPTIME_RE = re.compile(r'^(\d+):(\d{2}):(\d{2})\.(\d{3})')
# Join: [MP] PlayerName connected, client_id = XX
JOIN_RE = re.compile(
    r'\[MP\] (.+?) connected, client_id = \d+'
)
# Leave: [MP] PlayerName disconnected, client_id = XX
LEAVE_RE = re.compile(
    r'\[MP\] (.+?) disconnected, client_id = \d+'
)
# Filter out [Chat] lines — they're duplicates
CHAT_RE = re.compile(r'^.*\[MP\] \[Chat\]')

# ========== DATABASE ==========
def init_db():
    conn = sqlite3.connect(DB_PATH)
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS all_time_totals (
            name TEXT PRIMARY KEY,
            total_seconds INTEGER DEFAULT 0,
            session_count INTEGER DEFAULT 0,
            last_seen TEXT
        )
    """)
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS monthly_stats (
            name TEXT PRIMARY KEY,
            total_seconds INTEGER DEFAULT 0,
            session_count INTEGER DEFAULT 0,
            last_seen TEXT,
            period TEXT NOT NULL
        )
    """)
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS monthly_archive (
            name TEXT NOT NULL,
            total_seconds INTEGER DEFAULT 0,
            session_count INTEGER DEFAULT 0,
            period TEXT NOT NULL,
            archived_at TEXT NOT NULL,
            PRIMARY KEY (name, period)
        )
    """)
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            join_time TEXT NOT NULL,
            leave_time TEXT,
            duration_seconds INTEGER,
            period TEXT
        )
    """)
    
    conn.execute("""
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    
    current_period = _current_period_now()
    conn.execute(
        "INSERT OR IGNORE INTO metadata (key, value) VALUES ('current_period', ?)",
        (current_period,)
    )
    conn.execute(
        "INSERT OR IGNORE INTO metadata (key, value) VALUES ('last_reset', ?)",
        (datetime.utcnow().isoformat(),)
    )
    
    conn.commit()
    return conn

def get_current_period():
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT value FROM metadata WHERE key = 'current_period'"
    ).fetchone()
    conn.close()
    return row[0] if row else datetime.utcnow().strftime("%Y-%m")

def is_new_period():
    current_period = get_current_period()
    now = _current_period_now()
    return now != current_period

def archive_monthly_data(conn):
    current_period = get_current_period()
    now = datetime.now(timezone.utc).isoformat()

    conn.execute("""
        INSERT OR IGNORE INTO monthly_archive (name, total_seconds, session_count, period, archived_at)
        SELECT name, total_seconds, session_count, ?, ?
        FROM monthly_stats
    """, (current_period, now))
    
    # Set new current period based on Eastern Time (America/New_York)
    new_period = _current_period_now()
    conn.execute("UPDATE metadata SET value = ? WHERE key = 'current_period'", (new_period,))
    conn.execute("UPDATE metadata SET value = ? WHERE key = 'last_reset'", (now,))
    conn.execute("DELETE FROM monthly_stats")
    # Persist the archive/delete operations
    conn.commit()
    
    return current_period, new_period

def record_join(conn, name, period=None):
    if period is None:
        period = get_current_period()
    conn.execute(
        "INSERT INTO sessions (name, join_time, period) VALUES (?, ?, ?)",
        (name, datetime.utcnow().isoformat(), period)
    )
    conn.commit()

def record_leave(conn, name, join_time_str, period=None, override_leave_time=None):
    join_time = datetime.fromisoformat(join_time_str)
    leave_time = override_leave_time or datetime.utcnow()
    duration = int((leave_time - join_time).total_seconds())
    if period is None:
        period = get_current_period()

    row_id = conn.execute(
        "SELECT id FROM sessions WHERE name = ? AND leave_time IS NULL ORDER BY id DESC LIMIT 1",
        (name,),
    ).fetchone()

    if row_id:
        conn.execute(
            "UPDATE sessions SET leave_time = ?, duration_seconds = ? WHERE id = ?",
            (leave_time.isoformat(), duration, row_id[0]),
        )

    conn.execute("""
        INSERT INTO all_time_totals (name, total_seconds, session_count, last_seen)
        VALUES (?, ?, 1, ?)
        ON CONFLICT(name) DO UPDATE SET
            total_seconds = total_seconds + ?,
            session_count = session_count + 1,
            last_seen = ?
    """, (name, duration, leave_time.isoformat(), duration, leave_time.isoformat()))

    conn.execute("""
        INSERT INTO monthly_stats (name, total_seconds, session_count, last_seen, period)
        VALUES (?, ?, 1, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            total_seconds = total_seconds + ?,
            session_count = session_count + 1,
            last_seen = ?
    """, (name, duration, period, period, duration, period))

    conn.commit()
    return duration

# ========== FTP ==========
def _connect_ftp(retries=2):
    last_error = None
    for attempt in range(retries):
        ftp = ftplib.FTP()
        try:
            ftp.connect(cfg.ftp_host, cfg.ftp_port, timeout=10)
            ftp.login(cfg.ftp_user, cfg.ftp_pass)
            return ftp
        except Exception as exc:
            last_error = exc
            try:
                ftp.close()
            except Exception:
                pass
            if attempt < retries - 1:
                continue
    raise last_error


def fetch_log_new_bytes(last_uptime_seconds):
    """Fetch all log lines and return them with latest uptime. Handles log rotation."""
    try:
        ftp = _connect_ftp()
        chunks = []
        ftp.retrbinary(f"RETR {cfg.log_file}", chunks.append)
        ftp.quit()

        content = b"".join(chunks).decode("utf-8", errors="replace")
        lines = content.splitlines()
        
        # Extract latest uptime from last log line
        latest_uptime_seconds = last_uptime_seconds
        for line in reversed(lines):
            m = UPTIME_RE.search(line)
            if m:
                hours, mins, secs, ms = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
                latest_uptime_seconds = hours * 3600 + mins * 60 + secs + (ms / 1000)
                break
        
        return lines, latest_uptime_seconds

    except Exception as e:
        print(f"[Tracker] FTP error: {e}")
        return [], last_uptime_seconds


def fetch_log_content():
    try:
        ftp = _connect_ftp()

        try:
            size = ftp.size(cfg.log_file) or 0
        except Exception:
            print("[Tracker] Could not get file size, assuming 0")
            size = 0

        chunks = []
        ftp.retrbinary(f"RETR {cfg.log_file}", chunks.append)
        ftp.quit()

        content = b"".join(chunks).decode("utf-8", errors="replace")
        return content.splitlines(), size
    except Exception as e:
        print(f"[Tracker] FTP error: {e}")
        return [], 0


def replay_log_events(lines, conn=None, period=None):
    """Replay events from log lines (used for backfill)."""
    if conn is None:
        conn = init_db()

    active_sessions = {}
    events = parse_events(lines)
    for event_type, name, uptime_seconds in events:
        if event_type == "join":
            if name not in active_sessions:
                active_sessions[name] = datetime.utcnow().isoformat()
                record_join(conn, name, period=period)
        elif event_type == "leave":
            if name in active_sessions:
                join_iso = active_sessions.pop(name)
                record_leave(conn, name, join_iso, period=period)

    return len(events)

def parse_events(lines, last_uptime_seconds=None):
    """Parse [MP] join/leave events. Deduplicates within batch, filters [Chat] lines.
    Returns list of (event_type, player_name, uptime_seconds) tuples.
    """
    events = []
    seen_lines = set()
    current_uptime = last_uptime_seconds or 0
    
    for line in lines:
        # Skip if already seen in this batch (dedup)
        if line.strip() in seen_lines:
            continue
        seen_lines.add(line.strip())
        
        # Extract uptime from this line
        m_uptime = UPTIME_RE.search(line)
        if m_uptime:
            hours, mins, secs, ms = int(m_uptime.group(1)), int(m_uptime.group(2)), int(m_uptime.group(3)), int(m_uptime.group(4))
            current_uptime = hours * 3600 + mins * 60 + secs + (ms / 1000)
        
        # Skip [Chat] lines — duplicates
        if CHAT_RE.match(line):
            continue
        
        # Check for disconnect
        m = LEAVE_RE.search(line)
        if m:
            events.append(("leave", m.group(1), current_uptime))
            continue
        
        # Check for connect
        m = JOIN_RE.search(line)
        if m:
            events.append(("join", m.group(1), current_uptime))
            continue
    
    return events

# ========== HELPERS ==========
def format_duration(seconds):
    hrs, rem = divmod(int(seconds), 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"

def load_offset():
    """Load last known server uptime in seconds (migrates from old byte-offset format)."""
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text())
            # Support new format
            if "last_uptime_seconds" in data:
                return data["last_uptime_seconds"]
            # Migrate old byte-offset format
            if "size" in data:
                print("[Tracker] Migrating from byte-offset to uptime tracking")
                return 0
        except Exception:
            pass
    return 0

def save_offset(uptime_seconds, last_known_iso=None):
    """Save last known server uptime in seconds and last event timestamp."""
    data = {"last_uptime_seconds": uptime_seconds}
    if last_known_iso:
        data["last_known_iso"] = last_known_iso
    STATE_PATH.write_text(json.dumps(data))

def load_last_known_iso():
    """Load the last known ISO timestamp for emergency session closure."""
    if STATE_PATH.exists():
        try:
            data = json.loads(STATE_PATH.read_text())
            return data.get("last_known_iso")
        except Exception:
            pass
    return None

def detect_server_restart(current_uptime, last_uptime, threshold=120):
    """Detect if server restarted by checking if uptime decreased significantly.
    threshold: Consider it a restart if uptime dropped by more than this many seconds.
    """
    if current_uptime < (last_uptime - threshold):
        return True
    return False

def close_orphaned_sessions(conn, forced_leave_time_iso, period=None):
    """Close any sessions that don't have a leave_time, using provided timestamp.
    Returns list of (name, duration) for sessions that were closed.
    """
    if period is None:
        period = get_current_period()
    
    closed = []
    rows = conn.execute(
        "SELECT id, name, join_time FROM sessions WHERE leave_time IS NULL"
    ).fetchall()
    
    for row_id, name, join_time_str in rows:
        duration = int((datetime.fromisoformat(forced_leave_time_iso) - datetime.fromisoformat(join_time_str)).total_seconds())
        conn.execute(
            "UPDATE sessions SET leave_time = ?, duration_seconds = ? WHERE id = ?",
            (forced_leave_time_iso, duration, row_id)
        )
        
        conn.execute("""
            INSERT INTO all_time_totals (name, total_seconds, session_count, last_seen)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(name) DO UPDATE SET
                total_seconds = total_seconds + ?,
                session_count = session_count + 1,
                last_seen = ?
        """, (name, duration, forced_leave_time_iso, duration, forced_leave_time_iso))
        
        conn.execute("""
            INSERT INTO monthly_stats (name, total_seconds, session_count, last_seen, period)
            VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(name) DO UPDATE SET
                total_seconds = total_seconds + ?,
                session_count = session_count + 1,
                last_seen = ?
        """, (name, duration, period, period, duration, period))
        
        closed.append((name, duration))
    
    conn.commit()
    return closed

def get_persistent_message(key):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (f"{key}_msg_id",)
    ).fetchone()
    chan = conn.execute(
        "SELECT value FROM metadata WHERE key = ?", (f"{key}_channel_id",)
    ).fetchone()
    conn.close()
    msg_id = int(row[0]) if row and row[0] else 0
    channel_id = int(chan[0]) if chan and chan[0] else 0
    return msg_id, channel_id

def set_persistent_message(key, msg_id, channel_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO metadata (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = ?",
        (f"{key}_msg_id", str(msg_id), str(msg_id))
    )
    conn.execute(
        "INSERT INTO metadata (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = ?",
        (f"{key}_channel_id", str(channel_id), str(channel_id))
    )
    conn.commit()
    conn.close()

def get_leaderboard_top(n=20):
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT name, total_seconds, session_count, last_seen
        FROM monthly_stats
        ORDER BY total_seconds DESC
        LIMIT ?
    """, (n,)).fetchall()
    conn.close()
    return [(name, secs, sessions, last) for name, secs, sessions, last in rows]


def get_monthly_leaderboard_top(n=20):
    """Backward-compatible alias for the monthly leaderboard helper."""
    return get_leaderboard_top(n)


def get_global_leaderboard_top(n=20):
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT name, total_seconds, session_count, last_seen
        FROM all_time_totals
        ORDER BY total_seconds DESC
        LIMIT ?
    """, (n,)).fetchall()
    conn.close()
    return [(name, secs, sessions, last) for name, secs, sessions, last in rows]


def get_monthly_archive_top(period, n=20):
    """Return top N rows from the monthly_archive for a given period (YYYY-MM)."""
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT name, total_seconds, session_count, archived_at
        FROM monthly_archive
        WHERE period = ?
        ORDER BY total_seconds DESC
        LIMIT ?
    """, (period, n)).fetchall()
    conn.close()
    return [(name, secs, sessions, archived_at) for name, secs, sessions, archived_at in rows]

def get_player_by_name(name, search_monthly=True, search_all_time=False):
    if search_monthly:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("""
            SELECT total_seconds, session_count, last_seen
            FROM monthly_stats
            WHERE name = ?
        """, (name,)).fetchone()
        conn.close()
        if row:
            return {"type": "monthly", "total_seconds": row[0], "sessions": row[1], "last_seen": row[2]}
    
    if search_all_time:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("""
            SELECT total_seconds, session_count, last_seen
            FROM all_time_totals
            WHERE name = ?
        """, (name,)).fetchone()
        conn.close()
        if row:
            return {"type": "all_time", "total_seconds": row[0], "sessions": row[1], "last_seen": row[2]}
    
    return None

def get_currently_online():
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("""
        SELECT name, join_time, period
        FROM sessions
        WHERE leave_time IS NULL
    """).fetchall()
    conn.close()
    return [{"name": r[0], "join_time": r[1], "period": r[2]} for r in rows]

def check_and_perform_monthly_reset():
    if not is_new_period():
        return False, None, None

    conn = init_db()

    # Determine periods using Eastern Time (America/New_York)
    try:
        EST = ZoneInfo("America/New_York")
    except Exception:
        EST = timezone(timedelta(hours=-5))
    old_period = get_current_period()
    now_est = datetime.now(EST)
    new_period = now_est.strftime("%Y-%m")

    # Boundary timestamp = start of the new period in EST, converted to UTC (naive UTC ISO stored)
    boundary_est = now_est.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    boundary_utc = boundary_est.astimezone(timezone.utc)
    # Convert to naive UTC for storage/comparison (matches existing naive UTC timestamps)
    boundary_utc_naive = boundary_utc.replace(tzinfo=None)
    boundary_iso = boundary_utc_naive.isoformat()

    # Close any active sessions that started before the boundary and reopen them at the boundary
    rows = conn.execute(
        "SELECT id, name, join_time FROM sessions WHERE leave_time IS NULL"
    ).fetchall()

    for row_id, name, join_time_str in rows:
        try:
            join_dt = datetime.fromisoformat(join_time_str)
        except Exception:
            # skip malformed timestamps
            continue

        # Only split sessions that began before the new-period boundary (compare naive UTC)
        if join_dt < boundary_utc_naive:
            # Duration for previous period (closed at boundary)
            duration_prev = int((boundary_utc_naive - join_dt).total_seconds())

            # Update the existing session to end at the boundary and attribute it to the old period
            conn.execute(
                "UPDATE sessions SET leave_time = ?, duration_seconds = ?, period = ? WHERE id = ?",
                (boundary_iso, duration_prev, old_period, row_id),
            )

            # Credit totals for the closed portion
            conn.execute("""
                INSERT INTO all_time_totals (name, total_seconds, session_count, last_seen)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(name) DO UPDATE SET
                    total_seconds = total_seconds + ?,
                    session_count = session_count + 1,
                    last_seen = ?
            """, (name, duration_prev, boundary_iso, duration_prev, boundary_iso))

            conn.execute("""
                INSERT INTO monthly_stats (name, total_seconds, session_count, last_seen, period)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    total_seconds = total_seconds + ?,
                    session_count = session_count + 1,
                    last_seen = ?
            """, (name, duration_prev, boundary_iso, old_period, duration_prev, boundary_iso))

            # Re-open a new session starting at the boundary for the new period
            conn.execute(
                "INSERT INTO sessions (name, join_time, period) VALUES (?, ?, ?)",
                (name, boundary_iso, new_period),
            )

    conn.commit()

    # Archive monthly_stats (which now includes closed portions above)
    archived_period, next_period = archive_monthly_data(conn)
    conn.close()

    print(f"[Tracker] Monthly reset complete: archived {archived_period}, started {next_period}")
    return True, archived_period, next_period


def force_monthly_reset():
    """Force an immediate monthly rollover/archive regardless of current period.
    Returns (True, archived_period, next_period) on success.
    """
    conn = init_db()

    # Determine periods using Eastern Time (America/New_York) with fallback
    try:
        est = ZoneInfo("America/New_York")
    except Exception:
        est = timezone(timedelta(hours=-5))

    old_period = get_current_period()
    now_est = datetime.now(est)
    new_period = now_est.strftime("%Y-%m")

    # Boundary timestamp = start of the new period in EST, converted to UTC naive
    boundary_est = now_est.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    boundary_utc = boundary_est.astimezone(timezone.utc)
    boundary_utc_naive = boundary_utc.replace(tzinfo=None)
    boundary_iso = boundary_utc_naive.isoformat()

    # Close active sessions that began before the boundary and reopen them at the boundary
    rows = conn.execute(
        "SELECT id, name, join_time FROM sessions WHERE leave_time IS NULL"
    ).fetchall()

    for row_id, name, join_time_str in rows:
        try:
            join_dt = datetime.fromisoformat(join_time_str)
        except Exception:
            continue

        if join_dt < boundary_utc_naive:
            duration_prev = int((boundary_utc_naive - join_dt).total_seconds())
            conn.execute(
                "UPDATE sessions SET leave_time = ?, duration_seconds = ?, period = ? WHERE id = ?",
                (boundary_iso, duration_prev, old_period, row_id),
            )

            conn.execute("""
                INSERT INTO all_time_totals (name, total_seconds, session_count, last_seen)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(name) DO UPDATE SET
                    total_seconds = total_seconds + ?,
                    session_count = session_count + 1,
                    last_seen = ?
            """, (name, duration_prev, boundary_iso, duration_prev, boundary_iso))

            conn.execute("""
                INSERT INTO monthly_stats (name, total_seconds, session_count, last_seen, period)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    total_seconds = total_seconds + ?,
                    session_count = session_count + 1,
                    last_seen = ?
            """, (name, duration_prev, boundary_iso, old_period, duration_prev, boundary_iso))

            conn.execute(
                "INSERT INTO sessions (name, join_time, period) VALUES (?, ?, ?)",
                (name, boundary_iso, new_period),
            )

    conn.commit()

    # Archive the monthly_stats into monthly_archive
    archived_period, next_period = archive_monthly_data(conn)
    conn.close()

    print(f"[Tracker] Forced monthly reset complete: archived {archived_period}, started {next_period}")
    return True, archived_period, next_period


def force_monthly_reset_opts(dry_run=False, create_backup=True, db_path=None):
    """Force a monthly reset with options:
    - dry_run: operate on a temporary copy and don't mutate the real DB
    - create_backup: when not dry_run, create a timestamped backup before mutating
    - db_path: optional Path to the DB to operate on (for testing)
    Returns (True, archived_period, next_period)
    """
    src_db = Path(db_path) if db_path else DB_PATH

    # If dry_run, copy DB to temp; else operate on source (but create backup first)
    if dry_run:
        tmp_dir = tempfile.gettempdir()
        ts = int(time.time())
        tmp_db = Path(tmp_dir) / f"tracker_dryrun_{ts}.db"
        if src_db.exists():
            shutil.copy2(src_db, tmp_db)
        working_db = tmp_db
    else:
        working_db = src_db
        if create_backup and src_db.exists():
            bak = src_db.with_suffix(f".bak.{int(time.time())}")
            try:
                shutil.copy2(src_db, bak)
                print(f"[Tracker] Backup created: {bak}")
            except Exception as e:
                print(f"[Tracker] Backup failed: {e}")

    conn = sqlite3.connect(working_db)

    # Ensure metadata exists when operating on fresh DB
    if not dry_run:
        init_db()

    # Determine periods using EST with fallback
    try:
        est = ZoneInfo("America/New_York")
    except Exception:
        est = timezone(timedelta(hours=-5))

    old_period = get_current_period()
    now_est = datetime.now(est)
    new_period = now_est.strftime("%Y-%m")
    boundary_est = now_est.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    boundary_utc = boundary_est.astimezone(timezone.utc)
    boundary_utc_naive = boundary_utc.replace(tzinfo=None)
    boundary_iso = boundary_utc_naive.isoformat()

    rows = conn.execute("SELECT id, name, join_time FROM sessions WHERE leave_time IS NULL").fetchall()
    for row_id, name, join_time_str in rows:
        try:
            join_dt = datetime.fromisoformat(join_time_str)
        except Exception:
            continue
        if join_dt < boundary_utc_naive:
            duration_prev = int((boundary_utc_naive - join_dt).total_seconds())
            conn.execute(
                "UPDATE sessions SET leave_time = ?, duration_seconds = ?, period = ? WHERE id = ?",
                (boundary_iso, duration_prev, old_period, row_id),
            )
            conn.execute("""
                INSERT INTO all_time_totals (name, total_seconds, session_count, last_seen)
                VALUES (?, ?, 1, ?)
                ON CONFLICT(name) DO UPDATE SET
                    total_seconds = total_seconds + ?,
                    session_count = session_count + 1,
                    last_seen = ?
            """, (name, duration_prev, boundary_iso, duration_prev, boundary_iso))
            conn.execute("""
                INSERT INTO monthly_stats (name, total_seconds, session_count, last_seen, period)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    total_seconds = total_seconds + ?,
                    session_count = session_count + 1,
                    last_seen = ?
            """, (name, duration_prev, boundary_iso, old_period, duration_prev, boundary_iso))
            conn.execute(
                "INSERT INTO sessions (name, join_time, period) VALUES (?, ?, ?)",
                (name, boundary_iso, new_period),
            )

    conn.commit()

    archived_period, next_period = archive_monthly_data(conn)
    conn.close()

    # Remove temp DB if dry_run
    if dry_run and 'tmp_db' in locals() and tmp_db.exists():
        try:
            tmp_db.unlink()
        except Exception:
            pass

    print(f"[Tracker] Forced monthly reset complete (opts): archived {archived_period}, started {next_period}")
    return True, archived_period, next_period

# Track processed events by line hash (per-cog instance)
_processed_lines = set()
_last_known_offset = load_offset()
_fail_count = 0
_active_sessions = {}