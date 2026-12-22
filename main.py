import os
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import FileResponse
from pydantic import BaseModel
from pwdlib import PasswordHash
import psycopg
from psycopg.rows import dict_row

ENV_PATH = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=True)

DATABASE_URL = os.getenv("DATABASE_URL")

if not DATABASE_URL:
    raise RuntimeError(f"DATABASE_URL is not set in {ENV_PATH}")

IST = ZoneInfo("Asia/Kolkata")
password_hash = PasswordHash.recommended()


def now_ist() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


app = FastAPI(title="Workout Logger")

bearer = HTTPBearer()

def get_current_user(creds: HTTPAuthorizationCredentials = Depends(bearer)) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT user_id FROM sessions WHERE token = %s AND expires_at > NOW()",
            (creds.credentials,),
        ).fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return row["user_id"]

@app.get("/me")
def me(user_id: int = Depends(get_current_user)):
    return {"user_id": user_id}

def get_conn():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)


SEED_EXERCISES = [
    ("Barbell Bench Press", "chest"),
    ("Incline Barbell Bench Press", "chest"),
    ("Dumbbell Bench Press", "chest"),
    ("Incline Dumbbell Bench Press", "chest"),
    ("Close Grip Bench Press", "triceps"),
    ("Overhead Press", "shoulders"),
    ("Lateral Raise", "shoulders"),
    ("Triceps Pushdown", "triceps"),
    ("Deadlift", "back"),
    ("Barbell Row", "back"),
    ("Lat Pulldown", "back"),
    ("Pull-Up", "back"),
    ("Seated Cable Row", "back"),
    ("Barbell Curl", "biceps"),
    ("Dumbbell Curl", "biceps"),
    ("Hammer Curl", "biceps"),
    ("Squat", "legs"),
    ("Leg Press", "legs"),
    ("Romanian Deadlift", "legs"),
    ("Leg Extension", "legs"),
    ("Leg Curl", "legs"),
    ("Calf Raise", "legs"),
]


def init_db():
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS workouts (
                    id SERIAL PRIMARY KEY,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS exercises (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE,
                    muscle_group TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS workout_exercises (
                    id SERIAL PRIMARY KEY,
                    workout_id INTEGER NOT NULL REFERENCES workouts(id),
                    exercise_id INTEGER NOT NULL REFERENCES exercises(id),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sets (
                    id SERIAL PRIMARY KEY,
                    workout_exercise_id INTEGER NOT NULL REFERENCES workout_exercises(id),
                    reps INTEGER NOT NULL,
                    weight NUMERIC NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.executemany(
                """
                INSERT INTO exercises (name, muscle_group)
                VALUES (%s, %s)
                ON CONFLICT (name) DO NOTHING
                """,
                SEED_EXERCISES,
            )
            cur.execute("""
    ALTER TABLE workouts
    ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id)
""")
            cur.execute("""
    ALTER TABLE sessions
    ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW() + INTERVAL '7 days'
""")
        conn.commit()


@app.on_event("startup")
def on_startup():
    init_db()


@app.get("/")
def home():
    return {"message": "Workout Logger is running!"}


@app.post("/workouts")
def create_workout(user_id: int = Depends(get_current_user)):
    now = now_ist()
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO workouts (created_at, user_id)
                    VALUES (%s, %s)
                    RETURNING id, created_at
                    """,
                    (now, user_id),
                )
                row = cur.fetchone()
            conn.commit()
    except psycopg.Error as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {
        "id": row["id"],
        "created_at": row["created_at"].astimezone(IST).isoformat(timespec="seconds"),
    }


@app.get("/exercises")
def search_exercises(q: str = ""):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, muscle_group
                FROM exercises
                WHERE name ILIKE %s
                ORDER BY name
                LIMIT 10
                """,
                (f"%{q}%",),
            )
            return cur.fetchall()


class AddExercise(BaseModel):
    exercise_id: int


@app.post("/workouts/{workout_id}/exercises")
def add_exercise_to_workout(workout_id: int, body: AddExercise, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM workouts WHERE id = %s AND user_id = %s", (workout_id, user_id))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Workout not found")

            cur.execute("SELECT id FROM exercises WHERE id = %s", (body.exercise_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Exercise not found")

            cur.execute(
                """
                INSERT INTO workout_exercises (workout_id, exercise_id)
                VALUES (%s, %s)
                RETURNING id, workout_id, exercise_id
                """,
                (workout_id, body.exercise_id),
            )
            return cur.fetchone()


class AddSet(BaseModel):
    reps: int
    weight: float


@app.post("/workout-exercises/{we_id}/sets")
def add_set(we_id: int, body: AddSet, user_id: int = Depends(get_current_user)):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
    "SELECT we.id FROM workout_exercises we "
    "JOIN workouts w ON w.id = we.workout_id "
    "WHERE we.id = %s AND w.user_id = %s",
    (we_id, user_id),
)
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Exercise in workout not found")
            cur.execute(
                """
                INSERT INTO sets (workout_exercise_id, reps, weight)
                VALUES (%s, %s, %s)
                RETURNING id, reps, weight
                """,
                (we_id, body.reps, body.weight),
            )
            return cur.fetchone()


@app.get("/app")
def web_app():
    return FileResponse(Path(__file__).resolve().parent / "index.html")


class Register(BaseModel):
    username: str
    password: str


@app.post("/register")
def register(body: Register):
    hashed = password_hash.hash(body.password)
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (username, password_hash)
                    VALUES (%s, %s)
                    RETURNING id, username
                    """,
                    (body.username, hashed),
                )
                return cur.fetchone()
    except psycopg.errors.UniqueViolation:
        raise HTTPException(status_code=409, detail="Username already taken")


class Login(BaseModel):
    username: str
    password: str


@app.post("/login")
def login(body: Login):
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, password_hash FROM users WHERE username = %s",
                (body.username,),
            )
            user = cur.fetchone()
            if not user or not password_hash.verify(body.password, user["password_hash"]):
                raise HTTPException(status_code=401, detail="Wrong username or password")

            token = secrets.token_urlsafe(32)
            cur.execute(
    "INSERT INTO sessions (token, user_id, expires_at) VALUES (%s, %s, NOW() + INTERVAL '7 days')",
    (token, user["id"]),
)
    return {"token": token}

@app.post("/logout")
def logout(creds: HTTPAuthorizationCredentials = Depends(bearer)):
    with get_conn() as conn:
        conn.execute("DELETE FROM sessions WHERE token = %s", (creds.credentials,))
        conn.commit()
    return {"message": "Logged Out!"}