"""Run once inside WORKOUT-LOGGER:  python upgrade.py
Adds admin-only exercise adding (main.py) and the AI look (index.html).
Nothing is written unless every edit fits."""
from pathlib import Path


def edit(text, find, new):
    """Replace one exact piece of text. Stop if it isn't there exactly once."""
    if text.count(find) != 1:
        raise SystemExit(f"Nothing changed. Expected exactly one: {find!r}")
    return text.replace(find, new)


def before(text, mark, code):
    return edit(text, mark, code + mark)


def after(text, mark, code):
    return edit(text, mark, mark + code)


py_file, html_file = Path("main.py"), Path("index.html")
py = py_file.read_text(encoding="utf-8")
html = html_file.read_text(encoding="utf-8")
if "require_admin" in py or "AI THEME" in html:
    raise SystemExit("Already upgraded.")

# ---------- main.py ----------
ADMIN = '''# ---------- Admin ----------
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


'''

ME = '''with get_conn() as conn:
        return conn.execute(
            "SELECT id AS user_id, username, is_admin FROM users WHERE id = %s",
            (user_id,)).fetchone()'''

py = after(py, "from pathlib import Path\n", "from typing import Literal\n")
py = edit(py, "from pydantic import BaseModel, Field",
          "from pydantic import BaseModel, ConfigDict, Field")
py = before(py, '"DELETE FROM sessions WHERE expires_at <= NOW()",',
            '"ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE",\n    ')
py = edit(py, 'return {"user_id": user_id}', ME)
py = before(py, "# ---------- Public routes ----------", ADMIN)

# ---------- index.html ----------
FONTS = '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600&family=Space+Grotesk:wght@700&display=swap" rel="stylesheet">\n  '

THEME = '''/* ===== AI THEME: delete this block to get the old colours and shapes back ===== */
    :root { --bg:#07040f; --panel:rgba(255,255,255,.07); --ink:#f5f3ff; --muted:#b4a9d6; --line:rgba(255,255,255,.18); --blue:#8b5cf6; --red:#ff7ab6; --glow:linear-gradient(90deg,#a855f7,#ec4899,#22d3ee,#a855f7); color-scheme:dark; }
    html { background:var(--bg); }
    body { background:transparent; text-align:center; font-family:Inter, system-ui, sans-serif; }
    body::before { content:""; position:fixed; inset:-20%; z-index:-1; animation:drift 10s ease-in-out infinite alternate;
      background:radial-gradient(circle at 20% 20%,#7c3aed88,transparent 40%), radial-gradient(circle at 80% 35%,#06b6d466,transparent 40%), radial-gradient(circle at 50% 85%,#db277766,transparent 45%); }
    h1, h2, h3 { font-family:"Space Grotesk", system-ui, sans-serif; }
    h1 { font-size:44px; border:0; padding:0; margin:8px 0; }
    h1, .tagline em { background:var(--glow); background-size:300% auto; -webkit-background-clip:text; background-clip:text; color:transparent; animation:shine 6s linear infinite; }
    .badge { display:inline-block; margin:0; padding:6px 14px; border:1px solid var(--line); border-radius:999px; font-size:11px; letter-spacing:.14em; box-shadow:0 0 24px #8b5cf688; }
    .tagline { margin:0 0 20px; color:var(--muted); }
    input, button, select { border-radius:999px; transition:transform .25s, box-shadow .25s; }
    select { font:inherit; min-height:48px; padding:10px 14px; border:1px solid var(--line); background:#1b1430; color:var(--ink); }
    button:hover:not(:disabled) { transform:translateY(-3px) scale(1.03); box-shadow:0 0 28px #a855f7aa; }
    #loginForm button, #startBtn, #saveSubmit, #adminForm button { background:var(--glow); background-size:300% auto; border:0; color:#fff; animation:shine 6s linear infinite; }
    #calendar .logged { background:linear-gradient(135deg,#a855f7,#ec4899); }
    #logoutBtn { position:static; margin-bottom:12px; }
    .features { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; }
    .features p, .card { background:var(--panel); border:1px solid var(--line); border-radius:24px; backdrop-filter:blur(16px); box-shadow:0 8px 32px #0006; }
    .features p { margin:0; padding:14px 4px; font-size:24px; animation:rise .8s both; }
    .features b { display:block; font-size:13px; }
    #adminForm { display:grid; gap:10px; margin-top:24px; }
    footer { margin-top:32px; }
    @keyframes drift { to { transform:translate(4%,-4%) scale(1.15); } }
    @keyframes shine { to { background-position:300% center; } }
    @keyframes rise { from { opacity:0; transform:translateY(20px); } }
    @media (prefers-reduced-motion: reduce) { *, body::before { animation:none !important; } }
  '''

HERO = '''<p class="badge">✨ INTRODUCING · THE FUTURE OF LIFTING</p>
  <h1>Workout Logger</h1>
  <p class="tagline">It’s not just a log — it’s a <em>paradigm shift</em>. 🚀</p>'''

FEATURES = '''
    <div class="features"><p>⚡<b>Blazing-fast*</b></p><p>🧠<b>Intuitive</b></p><p>🔒<b>Seamless</b></p></div>
    <p class="hint">*once the server wakes up</p>'''

ADMIN_FORM = '''
      <form id="adminForm" class="card" hidden>
        <h3>✨ Expand the catalog</h3>
        <input id="exName" placeholder="Exercise name" required minlength="2" maxlength="60">
        <select id="exGroup" aria-label="Muscle group">
          <option value="chest">Chest</option><option value="back">Back</option>
          <option value="shoulders">Shoulders</option><option value="biceps">Biceps</option>
          <option value="triceps">Triceps</option><option value="legs">Legs</option>
          <option value="core">Core</option>
        </select>
        <button>Add exercise →</button>
        <p id="adminNote" class="hint" role="status"></p>
      </form>'''

CHECK = '''
      // Show the admin form only if the server says this account is an admin.
      $("adminForm").hidden = true;
      $("adminNote").textContent = "";
      api("/me").then((me) => ($("adminForm").hidden = !me.is_admin)).catch(() => {});'''

SUBMIT = '''$("adminForm").onsubmit = (event) => {
      event.preventDefault();
      run(event.submitter, async () => {
        const added = await api("/exercises", "POST", { name: $("exName").value, muscle_group: $("exGroup").value });
        $("exName").value = "";
        $("adminNote").textContent = `✅ Added ${added.name}`;
      });
    };
    '''

html = before(html, "<style>", FONTS)
html = before(html, "</style>", THEME)
html = edit(html, "<h1>Workout Logger</h1>", HERO)
html = after(html, '<form id="loginForm" hidden>', FEATURES)
html = edit(html, "<button>Log in</button>", "<button>Log in →</button>")
html = edit(html, ">Try as a guest</button>", ">✨ Try as a guest →</button>")
html = edit(html, ">Start workout</button>", ">🚀 Start workout →</button>")
html = after(html, '<div id="calendar"></div>', ADMIN_FORM)
html = before(html, "<script>", '<footer class="hint">Made with 💜 and zero human touch · © 2026</footer>\n\n  ')
html = after(html, "async function showApp() {", CHECK)
html = before(html, '$("prev").onclick', SUBMIT)

py_file.write_text(py, encoding="utf-8")
html_file.write_text(html, encoding="utf-8")
print("Done. Review the changes with: git diff")