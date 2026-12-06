import json
import sqlite3
import os
from pathlib import Path

# FadeHost keeps files under /data across redeploys.
# Locally, fall back to the project directory.
DATA_DIR = Path(os.getenv("DATA_DIR", "/data"))
if not DATA_DIR.exists():
    DATA_DIR = Path(__file__).resolve().parent
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "bot_data.sqlite3"


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS groups(chat_id INTEGER PRIMARY KEY, title TEXT, committee_name TEXT)")
        conn.execute("""CREATE TABLE IF NOT EXISTS global_replies(
            keyword TEXT PRIMARY KEY COLLATE NOCASE,
            response TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            media_type TEXT NOT NULL DEFAULT 'text',
            file_id TEXT
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS saved_permissions(
            chat_id INTEGER PRIMARY KEY, permissions_json TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS group_phase(
            chat_id INTEGER PRIMARY KEY, phase TEXT NOT NULL)""")
        # Course / lecture reminders per committee. event_at is a UTC ISO string
        # so plain text ordering is also chronological ordering.
        conn.execute("""CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            committee_name TEXT,
            title TEXT NOT NULL,
            event_at TEXT NOT NULL,
            day_sent INTEGER NOT NULL DEFAULT 0,
            hour_sent INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS events_by_time ON events(event_at)")
        # Per-day message counters per member, for the weekly activity report.
        conn.execute("""CREATE TABLE IF NOT EXISTS activity(
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            day TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            name TEXT,
            PRIMARY KEY (chat_id, user_id, day)
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS activity_by_day ON activity(day)")
        # Points leaderboard: manual owner adjustments and season resets.
        # Activity-derived points come from the activity table above.
        # kind='manual' is an owner adjustment, kind='reset' is the negative
        # baseline written when the owner starts a new season.
        conn.execute("""CREATE TABLE IF NOT EXISTS point_adjust(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            delta INTEGER NOT NULL,
            name TEXT,
            day TEXT NOT NULL,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT 'manual'
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS point_adjust_by_day ON point_adjust(day)")
        # Migrate the v2 table without losing existing text replies.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(global_replies)")}
        if "media_type" not in columns:
            conn.execute("ALTER TABLE global_replies ADD COLUMN media_type TEXT NOT NULL DEFAULT 'text'")
        if "file_id" not in columns:
            conn.execute("ALTER TABLE global_replies ADD COLUMN file_id TEXT")
        # Migrate groups registered before committee names existed.
        group_columns = {row[1] for row in conn.execute("PRAGMA table_info(groups)")}
        if "committee_name" not in group_columns:
            conn.execute("ALTER TABLE groups ADD COLUMN committee_name TEXT")


def register_group(chat_id, title, committee_name=None):
    with connect() as conn:
        conn.execute("""
            INSERT INTO groups VALUES(?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title=excluded.title,
                committee_name=COALESCE(excluded.committee_name, groups.committee_name)
        """, (chat_id, title, committee_name))


def set_group_committee(chat_id, committee_name):
    with connect() as conn:
        cur = conn.execute(
            "UPDATE groups SET committee_name=? WHERE chat_id=?",
            (committee_name, chat_id)
        )
        return cur.rowcount > 0


def get_groups_detailed():
    with connect() as conn:
        return conn.execute(
            "SELECT chat_id, title, committee_name FROM groups ORDER BY committee_name, title"
        ).fetchall()


def list_committee_names():
    with connect() as conn:
        return [row[0] for row in conn.execute("""
            SELECT DISTINCT committee_name FROM groups
            WHERE committee_name IS NOT NULL AND committee_name != ''
            ORDER BY committee_name
        """)]


def get_groups():
    with connect() as conn:
        return [row[0] for row in conn.execute("SELECT chat_id FROM groups")]


def add_global_reply(keyword, media_type, file_id, response):
    with connect() as conn:
        conn.execute("""
            INSERT INTO global_replies(keyword,response,enabled,media_type,file_id)
            VALUES(?,?,1,?,?)
            ON CONFLICT(keyword) DO UPDATE SET
                response=excluded.response, enabled=1,
                media_type=excluded.media_type, file_id=excluded.file_id
        """, (keyword, response, media_type, file_id))


def delete_global_reply(keyword):
    with connect() as conn:
        cur = conn.execute("DELETE FROM global_replies WHERE keyword=? COLLATE NOCASE", (keyword,))
        return cur.rowcount > 0


def edit_global_reply(old_keyword, new_keyword, media_type, file_id, response):
    with connect() as conn:
        cur = conn.execute("""
            UPDATE global_replies SET keyword=?, response=?, media_type=?, file_id=?
            WHERE keyword=? COLLATE NOCASE
        """, (new_keyword, response, media_type, file_id, old_keyword))
        return cur.rowcount > 0


def list_global_replies():
    with connect() as conn:
        return conn.execute("""
            SELECT keyword,media_type,file_id,response,enabled
            FROM global_replies ORDER BY keyword
        """).fetchall()


def set_reply_enabled(keyword, enabled):
    with connect() as conn:
        cur = conn.execute(
            "UPDATE global_replies SET enabled=? WHERE keyword=? COLLATE NOCASE",
            (int(enabled), keyword)
        )
        return cur.rowcount > 0


def save_permissions(chat_id, permissions):
    with connect() as conn:
        conn.execute("""
            INSERT INTO saved_permissions VALUES(?,?)
            ON CONFLICT(chat_id) DO UPDATE SET permissions_json=excluded.permissions_json
        """, (chat_id, json.dumps(permissions)))


def get_saved_permissions(chat_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT permissions_json FROM saved_permissions WHERE chat_id=?", (chat_id,)
        ).fetchone()
    return json.loads(row[0]) if row else None


def clear_saved_permissions(chat_id):
    with connect() as conn:
        conn.execute("DELETE FROM saved_permissions WHERE chat_id=?", (chat_id,))


def unregister_group(chat_id):
    """Drop a group and everything keyed to it, so no scheduled work touches it."""
    with connect() as conn:
        cur = conn.execute("DELETE FROM groups WHERE chat_id=?", (chat_id,))
        conn.execute("DELETE FROM saved_permissions WHERE chat_id=?", (chat_id,))
        conn.execute("DELETE FROM group_phase WHERE chat_id=?", (chat_id,))
        return cur.rowcount > 0



def get_phase(chat_id):
    with connect() as conn:
        row = conn.execute("SELECT phase FROM group_phase WHERE chat_id=?", (chat_id,)).fetchone()
    return row[0] if row else None


def set_phase(chat_id, phase):
    with connect() as conn:
        conn.execute("""
            INSERT INTO group_phase VALUES(?,?)
            ON CONFLICT(chat_id) DO UPDATE SET phase=excluded.phase
        """, (chat_id, phase))


# ---------- Events (course / lecture schedule per committee) ----------

def add_event(committee_name, title, event_at, created_at):
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO events(committee_name, title, event_at, created_at) VALUES(?,?,?,?)",
            (committee_name, title, event_at, created_at)
        )
        return cur.lastrowid


def list_events(from_iso=None):
    """All events ordered by time; from_iso limits it to events at/after that time."""
    with connect() as conn:
        if from_iso:
            return conn.execute("""
                SELECT id, committee_name, title, event_at, day_sent, hour_sent
                FROM events WHERE event_at >= ? ORDER BY event_at
            """, (from_iso,)).fetchall()
        return conn.execute("""
            SELECT id, committee_name, title, event_at, day_sent, hour_sent
            FROM events ORDER BY event_at
        """).fetchall()


def delete_event(event_id):
    with connect() as conn:
        cur = conn.execute("DELETE FROM events WHERE id=?", (event_id,))
        return cur.rowcount > 0


def mark_event_reminder(event_id, which):
    if which not in ("day", "hour"):
        raise ValueError("which must be 'day' or 'hour'")
    column = "day_sent" if which == "day" else "hour_sent"
    with connect() as conn:
        conn.execute(f"UPDATE events SET {column}=1 WHERE id=?", (event_id,))


def prune_events(before_iso):
    with connect() as conn:
        cur = conn.execute("DELETE FROM events WHERE event_at < ?", (before_iso,))
        return cur.rowcount


# ---------- Activity counters (weekly report) ----------

def bump_activity(chat_id, user_id, day, name=None):
    with connect() as conn:
        conn.execute("""
            INSERT INTO activity(chat_id, user_id, day, count, name) VALUES(?,?,?,1,?)
            ON CONFLICT(chat_id, user_id, day) DO UPDATE SET
                count = activity.count + 1,
                name = COALESCE(excluded.name, activity.name)
        """, (chat_id, user_id, day, name))


def activity_summary(since_day):
    """chat_id -> (total messages, distinct active members) since that day (inclusive)."""
    with connect() as conn:
        return conn.execute("""
            SELECT chat_id, SUM(count), COUNT(DISTINCT user_id)
            FROM activity WHERE day >= ? GROUP BY chat_id
        """, (since_day,)).fetchall()


def prune_activity(before_day):
    with connect() as conn:
        cur = conn.execute("DELETE FROM activity WHERE day < ?", (before_day,))
        return cur.rowcount


# ---------- Points leaderboard ----------

def activity_points(since_day, cap):
    """(chat_id, user_id, points, name, messages) for the window.

    Each day's messages count up to cap, so a spammer cannot buy the board;
    messages is the uncapped count and only breaks ties.
    """
    with connect() as conn:
        if since_day:
            rows = conn.execute(
                "SELECT chat_id, user_id, count, name FROM activity WHERE day >= ?", (since_day,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT chat_id, user_id, count, name FROM activity").fetchall()
    totals = {}
    for chat_id, user_id, count, name in rows:
        key = (chat_id, user_id)
        points, messages, kept_name = totals.get(key, (0, 0, None))
        totals[key] = (points + min(int(count), int(cap)), messages + int(count), name or kept_name)
    return [(chat_id, user_id, points, name, messages)
            for (chat_id, user_id), (points, messages, name) in totals.items()]


def add_point_adjustment(chat_id, user_id, delta, name, day, created_at, kind="manual"):
    with connect() as conn:
        cur = conn.execute("""
            INSERT INTO point_adjust(chat_id, user_id, delta, name, day, created_at, kind)
            VALUES(?,?,?,?,?,?,?)
        """, (chat_id, user_id, int(delta), name, day, created_at, kind))
        return cur.lastrowid


def point_adjustment_totals(since_day):
    """(chat_id, user_id, sum of manual deltas, name) for adjustments on/after since_day."""
    with connect() as conn:
        if since_day:
            rows = conn.execute("""
                SELECT chat_id, user_id, SUM(delta), MAX(name)
                FROM point_adjust WHERE day >= ? GROUP BY chat_id, user_id
            """, (since_day,)).fetchall()
        else:
            rows = conn.execute("""
                SELECT chat_id, user_id, SUM(delta), MAX(name)
                FROM point_adjust GROUP BY chat_id, user_id
            """).fetchall()
    return [(chat_id, user_id, int(total or 0), name) for chat_id, user_id, total, name in rows]


def prune_point_adjustments(before_day):
    """Drop old season baselines together with the activity they cancelled out.

    Manual owner adjustments are kept: they are the owner's explicit acts.
    """
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM point_adjust WHERE kind='reset' AND day < ?", (before_day,)
        )
        return cur.rowcount
