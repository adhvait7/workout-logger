"""Workout Logger API: accounts, login sessions, workouts, exercises and sets."""
import hashlib
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import psycopg
from psycopg_pool import ConnectionPool
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.rows import dict_row
from pwdlib import PasswordHash
from pydantic import BaseModel, ConfigDict, Field

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", override=True)
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")

IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger("uvicorn.error")
password_hash = PasswordHash.recommended()
bearer = HTTPBearer()

# Login rate limit: 5 wrong passwords per username in 5 minutes.
# Kept in memory, so it resets when the server restarts.
MAX_FAILS, FAIL_WINDOW = 5, 300
failed_logins: dict[str, list[float]] = {}

EXERCISES = {
    "chest": ["Barbell Bench Press", "Incline Barbell Bench Press",
              "Dumbbell Bench Press", "Incline Dumbbell Bench Press"],
    "triceps": ["Close Grip Bench Press", "Triceps Pushdown"],
    "shoulders": ["Overhead Press", "Lateral Raise"],
    "back": ["Deadlift", "Barbell Row", "Lat Pulldown", "Pull-Up", "Seated Cable Row"],
    "biceps": ["Barbell Curl", "Dumbbell Curl", "Hammer Curl"],
    "legs": ["Squat", "Leg Press", "Romanian Deadlift", "Leg Extension",
             "Leg Curl", "Calf Raise"],
}

# Safe to run on every start: each statement skips what already exists.
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY, username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS workouts (
        id SERIAL PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS exercises (
        id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, muscle_group TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS workout_exercises (
        id SERIAL PRIMARY KEY, workout_id INTEGER NOT NULL REFERENCES workouts(id),
        exercise_id INTEGER NOT NULL REFERENCES exercises(id),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS sets (
        id SERIAL PRIMARY KEY,
        workout_exercise_id INTEGER NOT NULL REFERENCES workout_exercises(id),
        reps INTEGER NOT NULL, weight NUMERIC NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "ALTER TABLE workouts ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id)",
    """ALTER TABLE sessions ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ
        NOT NULL DEFAULT NOW() + INTERVAL '7 days'""",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_guest BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE",
    "DELETE FROM sessions WHERE expires_at <= NOW()",
]


# A pool keeps a few database connections open and reuses them, so a click
# doesn't pay for a brand-new connection every time.
pool = ConnectionPool(
    DATABASE_URL,
    min_size=1,
    max_size=5,
    open=False,  # opened in lifespan below, once the app starts
    kwargs={"row_factory": dict_row},
    check=ConnectionPool.check_connection,  # discards connections Neon closed while idle
)


def get_conn():
    # Used with "with": commits on success, rolls back on error,
    # then returns the connection to the pool (it stays open for the next request).
    return pool.connection()


# Guest accounts are throwaway. Anything older than this is deleted with its data.
GUEST_LIFETIME_DAYS = 7
GUEST_LIMIT_PER_HOUR = 100  # total new guests allowed per hour (stops bulk sign-ups)


def purge_old_guests(conn):
    """Delete guest accounts older than GUEST_LIFETIME_DAYS, and everything they own.
    Children are deleted before parents, so foreign keys never block a delete."""
    old = (f"(SELECT id FROM users WHERE is_guest "
           f"AND created_at < NOW() - INTERVAL '{GUEST_LIFETIME_DAYS} days')")
    conn.execute(f"""DELETE FROM sets WHERE workout_exercise_id IN (
        SELECT we.id FROM workout_exercises we JOIN workouts w ON w.id = we.workout_id
        WHERE w.user_id IN {old})""")
    conn.execute(f"DELETE FROM workout_exercises WHERE workout_id IN "
                 f"(SELECT id FROM workouts WHERE user_id IN {old})")
    conn.execute(f"DELETE FROM workouts WHERE user_id IN {old}")
    conn.execute(f"DELETE FROM sessions WHERE user_id IN {old}")
    conn.execute(f"DELETE FROM users WHERE id IN {old}")


def init_db():
    with get_conn() as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        for group, names in EXERCISES.items():
            for name in names:
                conn.execute(
                    "INSERT INTO exercises (name, muscle_group) VALUES (%s, %s) "
                    "ON CONFLICT (name) DO NOTHING", (name, group))
        purge_old_guests(conn)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool.open()
    init_db()  # runs once, before the first request
    yield
    pool.close()


app = FastAPI(title="Workout Logger", lifespan=lifespan)


@app.exception_handler(psycopg.Error)
def database_error(request, exc):
    # Log the details for us; never send them to the visitor.
    log.error("Database error", exc_info=exc)
    return JSONResponse(status_code=500, content={"detail": "Something went wrong. Try again."})


# ---------- Request bodies (FastAPI rejects bad input with a 422) ----------
class Register(BaseModel):
    username: str = Field(min_length=3, max_length=30, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=128)


class Login(BaseModel):  # looser than Register so older accounts still work
    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=128)


class AddExercise(BaseModel):
    exercise_id: int = Field(gt=0, le=1_000_000)


class AddSet(BaseModel):
    reps: int = Field(gt=0, le=1000)
    weight: float = Field(ge=0, le=1000, allow_inf_nan=False)  # 0 = bodyweight


# ---------- Auth ----------
def hash_token(token: str) -> str:
    # Only the hash is stored, so a leaked sessions table can't be used to log in.
    return hashlib.sha256(token.encode()).hexdigest()


def get_current_user(creds: HTTPAuthorizationCredentials = Depends(bearer)) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT user_id FROM sessions WHERE token = %s AND expires_at > NOW()",
            (hash_token(creds.credentials),)).fetchone()
    if not row:
        raise HTTPException(401, "Invalid or expired token")
    return row["user_id"]


@app.post("/register", status_code=201)
def register(body: Register):
    try:
        with get_conn() as conn:
            return conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (%s, %s) "
                "RETURNING id, username",
                (body.username, password_hash.hash(body.password))).fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "Username already taken")


@app.post("/login")
def login(body: Login):
    now = time.monotonic()
    fails = [t for t in failed_logins.get(body.username, []) if now - t < FAIL_WINDOW]
    if len(fails) >= MAX_FAILS:
        raise HTTPException(429, "Too many attempts. Wait 5 minutes.")

    with get_conn() as conn:
        user = conn.execute(
            "SELECT id, password_hash FROM users WHERE username = %s",
            (body.username,)).fetchone()
        if not user or not password_hash.verify(body.password, user["password_hash"]):
            failed_logins[body.username] = fails + [now]
            raise HTTPException(401, "Wrong username or password")

        failed_logins.pop(body.username, None)
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, expires_at) "
            "VALUES (%s, %s, NOW() + INTERVAL '7 days')",
            (hash_token(token), user["id"]))
    return {"token": token}


@app.post("/guest", status_code=201)
def create_guest():
    """Creates a private throwaway account and logs it in.

    Each guest gets its own account, so no two visitors share data.
    The password is random and never shown, so a guest can only come back
    with the token it was given.
    """
    with get_conn() as conn:
        purge_old_guests(conn)  # tidy up expired guests while we are here
        recent = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE is_guest "
            "AND created_at > NOW() - INTERVAL '1 hour'").fetchone()["n"]
        if recent >= GUEST_LIMIT_PER_HOUR:
            raise HTTPException(429, "Too many guest accounts right now. Try again in a bit.")

        username = "guest_" + secrets.token_hex(6)
        user = conn.execute(
            "INSERT INTO users (username, password_hash, is_guest) VALUES (%s, %s, TRUE) "
            "RETURNING id",
            (username, password_hash.hash(secrets.token_urlsafe(32)))).fetchone()

        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions (token, user_id, expires_at) "
            "VALUES (%s, %s, NOW() + INTERVAL '7 days')",
            (hash_token(token), user["id"]))
    return {"token": token, "username": username}


@app.post("/guest/upgrade")
def upgrade_guest(body: Register, user_id: int = Depends(get_current_user)):
    """Turns the signed-in guest into a normal account.

    It is the same user row, so every workout stays attached and the current
    login keeps working. Only guest accounts can be upgraded.
    """
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT is_guest FROM users WHERE id = %s", (user_id,)).fetchone()
            if not row or not row["is_guest"]:
                raise HTTPException(400, "This account is already saved.")
            conn.execute(
                "UPDATE users SET username = %s, password_hash = %s, is_guest = FALSE "
                "WHERE id = %s",
                (body.username, password_hash.hash(body.password), user_id))
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "Username already taken")
    return {"username": body.username}


@app.post("/logout")
def logout(creds: HTTPAuthorizationCredentials = Depends(bearer)):
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token = %s",
                     (hash_token(creds.credentials),))
    return {"message": "Logged out"}


@app.get("/me")
def me(user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        return conn.execute(
            "SELECT id AS user_id, username, is_admin FROM users WHERE id = %s",
            (user_id,)).fetchone()


# ---------- Workouts (every query is limited to the logged-in user) ----------
@app.post("/workouts", status_code=201)
def create_workout(user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        row = conn.execute(
            "INSERT INTO workouts (created_at, user_id) VALUES (%s, %s) RETURNING id",
            (datetime.now(IST), user_id)).fetchone()
    return {"id": row["id"]}


@app.get("/workouts")
def list_workouts(month: str = Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
                  user_id: int = Depends(get_current_user)):
    """One month of workouts for the calendar, fetched with ONE query."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT w.id, w.created_at, we.id AS we_id, e.name,
                   s.id AS set_id, s.reps, s.weight
            FROM workouts w
            LEFT JOIN workout_exercises we ON we.workout_id = w.id
            LEFT JOIN exercises e ON e.id = we.exercise_id
            LEFT JOIN sets s ON s.workout_exercise_id = we.id
            WHERE w.user_id = %s
              AND to_char(w.created_at AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM') = %s
            ORDER BY w.id, we.id, s.id
        """, (user_id, month)).fetchall()

    # One flat row per set -> workouts > exercises > sets
    workouts = {}
    for r in rows:
        at = r["created_at"].astimezone(IST)
        workout = workouts.setdefault(r["id"], {
            "id": r["id"], "date": at.date().isoformat(),
            "time": at.strftime("%I:%M %p"), "exercises": {}})
        if r["we_id"]:
            exercise = workout["exercises"].setdefault(
                r["we_id"], {"id": r["we_id"], "name": r["name"], "sets": []})
            if r["set_id"]:
                exercise["sets"].append(
                    {"id": r["set_id"], "reps": r["reps"], "weight": float(r["weight"])})
    return [{**w, "exercises": list(w["exercises"].values())} for w in workouts.values()]


# ---------- Editing and deleting (always check the owner first) ----------
# Matches a set only if it sits in one of this user's workouts.
OWN_SET = """SELECT s.id FROM sets s
    JOIN workout_exercises we ON we.id = s.workout_exercise_id
    JOIN workouts w ON w.id = we.workout_id
    WHERE s.id = %s AND w.user_id = %s"""


@app.put("/sets/{set_id}")
def edit_set(set_id: int, body: AddSet, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        changed = conn.execute(
            f"UPDATE sets SET reps = %s, weight = %s WHERE id IN ({OWN_SET})",
            (body.reps, body.weight, set_id, user_id)).rowcount
    if not changed:
        raise HTTPException(404, "Set not found")
    return {"ok": True}


@app.delete("/sets/{set_id}")
def delete_set(set_id: int, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        changed = conn.execute(
            f"DELETE FROM sets WHERE id IN ({OWN_SET})", (set_id, user_id)).rowcount
    if not changed:
        raise HTTPException(404, "Set not found")
    return {"ok": True}


@app.delete("/workout-exercises/{we_id}")
def delete_exercise(we_id: int, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        if not conn.execute(
                "SELECT 1 FROM workout_exercises we JOIN workouts w ON w.id = we.workout_id "
                "WHERE we.id = %s AND w.user_id = %s", (we_id, user_id)).fetchone():
            raise HTTPException(404, "Exercise in workout not found")
        conn.execute("DELETE FROM sets WHERE workout_exercise_id = %s", (we_id,))
        conn.execute("DELETE FROM workout_exercises WHERE id = %s", (we_id,))
    return {"ok": True}


@app.delete("/workouts/{workout_id}")
def delete_workout(workout_id: int, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM workouts WHERE id = %s AND user_id = %s",
                            (workout_id, user_id)).fetchone():
            raise HTTPException(404, "Workout not found")
        # Children first, because they point at the workout.
        conn.execute("DELETE FROM sets WHERE workout_exercise_id IN "
                     "(SELECT id FROM workout_exercises WHERE workout_id = %s)", (workout_id,))
        conn.execute("DELETE FROM workout_exercises WHERE workout_id = %s", (workout_id,))
        conn.execute("DELETE FROM workouts WHERE id = %s", (workout_id,))
    return {"ok": True}


@app.post("/workouts/{workout_id}/exercises", status_code=201)
def add_exercise(workout_id: int, body: AddExercise,
                 user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        if not conn.execute("SELECT 1 FROM workouts WHERE id = %s AND user_id = %s",
                            (workout_id, user_id)).fetchone():
            raise HTTPException(404, "Workout not found")
        if not conn.execute("SELECT 1 FROM exercises WHERE id = %s",
                            (body.exercise_id,)).fetchone():
            raise HTTPException(404, "Exercise not found")
        return conn.execute(
            "INSERT INTO workout_exercises (workout_id, exercise_id) VALUES (%s, %s) "
            "RETURNING id, workout_id, exercise_id",
            (workout_id, body.exercise_id)).fetchone()


@app.post("/workout-exercises/{we_id}/sets", status_code=201)
def add_set(we_id: int, body: AddSet, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        # Follow the chain back to the workout to check who owns it.
        if not conn.execute(
                "SELECT 1 FROM workout_exercises we JOIN workouts w ON w.id = we.workout_id "
                "WHERE we.id = %s AND w.user_id = %s", (we_id, user_id)).fetchone():
            raise HTTPException(404, "Exercise in workout not found")
        return conn.execute(
            "INSERT INTO sets (workout_exercise_id, reps, weight) VALUES (%s, %s, %s) "
            "RETURNING id, reps, weight", (we_id, body.reps, body.weight)).fetchone()


# ---------- History ----------
@app.get("/workouts/{workout_id}/previous")
def previous_sets(workout_id: int, user_id: int = Depends(get_current_user)):
    """For each exercise in this workout: the sets from the last time before it."""
    with get_conn() as conn:
        # LATERAL runs the inner query once per exercise in the current workout.
        rows = conn.execute("""
            SELECT cur.id AS we_id, s.reps, s.weight
            FROM workout_exercises cur
            JOIN workouts w ON w.id = cur.workout_id
            JOIN LATERAL (
                SELECT we.id FROM workout_exercises we
                JOIN workouts old ON old.id = we.workout_id
                WHERE old.user_id = w.user_id
                  AND we.exercise_id = cur.exercise_id
                  AND old.created_at < w.created_at
                  AND EXISTS (SELECT 1 FROM sets WHERE workout_exercise_id = we.id)
                ORDER BY old.created_at DESC, we.id DESC
                LIMIT 1
            ) last ON TRUE
            JOIN sets s ON s.workout_exercise_id = last.id
            WHERE w.id = %s AND w.user_id = %s
            ORDER BY cur.id, s.id
        """, (workout_id, user_id)).fetchall()
    result = {}
    for r in rows:
        result.setdefault(r["we_id"], []).append(
            {"reps": r["reps"], "weight": float(r["weight"])})
    return result


@app.get("/export")
def export_history(user_id: int = Depends(get_current_user)):
    """The last 90 days as plain text, ready to paste into an AI chat."""
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT w.created_at, e.name, e.muscle_group, s.reps, s.weight
            FROM workouts w
            JOIN workout_exercises we ON we.workout_id = w.id
            JOIN exercises e ON e.id = we.exercise_id
            JOIN sets s ON s.workout_exercise_id = we.id
            WHERE w.user_id = %s AND w.created_at > NOW() - INTERVAL '90 days'
            ORDER BY w.created_at, we.id, s.id
        """, (user_id,)).fetchall()

    lines = ["You are my strength coach. Review my training log below. "
             "Point out progress, stalls and muscle groups I neglect, "
             "then suggest what to do next session."]
    day = exercise = None
    for r in rows:
        date = r["created_at"].astimezone(IST).strftime("%a %d %b %Y")
        if date != day:
            lines.append(f"\n{date}")
            day, exercise = date, None
        if r["name"] != exercise:
            exercise = r["name"]
            lines.append(f"{exercise} ({r['muscle_group']})")
        lines.append(f"  {r['reps']} reps x {float(r['weight']):g} kg")
    return {"text": "\n".join(lines), "sets": len(rows)}


# ---------- Admin ----------
class NewExercise(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=2, max_length=60)
    muscle_group: Literal["chest", "back", "shoulders", "biceps", "triceps", "legs", "core"]


def require_admin(user_id: int = Depends(get_current_user)):
    # This is the real lock. Hiding the form in the browser is only cosmetic.
    with get_conn() as conn:
        row = conn.execute("SELECT is_admin FROM users WHERE id = %s", (user_id,)).fetchone()
    if not row or not row["is_admin"]:
        raise HTTPException(403, "Admins only")


@app.post("/exercises", status_code=201, dependencies=[Depends(require_admin)])
def create_exercise(body: NewExercise):
    with get_conn() as conn:
        if conn.execute("SELECT 1 FROM exercises WHERE lower(name) = lower(%s)",
                        (body.name,)).fetchone():
            raise HTTPException(409, "That exercise already exists")
        return conn.execute(
            "INSERT INTO exercises (name, muscle_group) VALUES (%s, %s) RETURNING id, name",
            (body.name, body.muscle_group)).fetchone()


# ---------- Public routes ----------
@app.get("/exercises")
def search_exercises(q: str = ""):
    with get_conn() as conn:
        return conn.execute(
            "SELECT id, name, muscle_group FROM exercises WHERE name ILIKE %s "
            "ORDER BY name LIMIT 10", (f"%{q[:50]}%",)).fetchall()


@app.api_route("/", methods=["GET", "HEAD"])  # HEAD: uptime monitors often use it
def home():
    return {"message": "Workout Logger is running!"}


@app.get("/app")
def web_app():
    return FileResponse(BASE_DIR / "index.html")