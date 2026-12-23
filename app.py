import hashlib, hmac, json, os, secrets, shutil, sqlite3, subprocess, uuid, datetime
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from fastapi import FastAPI, UploadFile, HTTPException, Request, Response, Depends, Form
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

DATA = Path(os.getenv("DATA_DIR", "data")).resolve()
DATA.mkdir(parents=True, exist_ok=True)
DAILY_MIN, MAX_MB = 60, 500
app = FastAPI(title="ClipForge")
pool = ThreadPoolExecutor(1)
model = None

def q(sql, *args):
    con = sqlite3.connect(DATA / "db.sqlite", timeout=30)
    con.row_factory = sqlite3.Row
    with con:
        rows = con.execute(sql, args).fetchall()
    con.close()
    return rows

for schema in [
    "users(email TEXT PRIMARY KEY, salt BLOB, hash BLOB)",
    "sessions(token TEXT PRIMARY KEY, email TEXT)",
    "usage(email TEXT, day TEXT, sec REAL)",
    "projects(id TEXT PRIMARY KEY, email TEXT, name TEXT, dur REAL, status TEXT, progress INT, segments TEXT, clips TEXT)"
]:
    q("CREATE TABLE IF NOT EXISTS " + schema)
q("UPDATE projects SET status='Interrupted, upload again' WHERE status IN ('queued','transcribing')")

def user(request: Request):
    rows = q("SELECT email FROM sessions WHERE token=?", request.cookies.get("t", ""))
    if not rows:
        raise HTTPException(401, "Please sign in")
    return rows[0]["email"]

class Login(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=8, max_length=200)
    new: bool = False

@app.post("/api/login")
def login(body: Login, response: Response):
    email = body.email.strip().lower()
    rows = q("SELECT * FROM users WHERE email=?", email)
    digest = lambda salt: hashlib.pbkdf2_hmac("sha256", body.password.encode(), salt, 600000)
    if body.new:
        if rows:
            raise HTTPException(400, "Account already exists")
        salt = os.urandom(16)
        q("INSERT INTO users VALUES(?,?,?)", email, salt, digest(salt))
    elif not rows or not hmac.compare_digest(digest(rows[0]["salt"]), rows[0]["hash"]):
        raise HTTPException(401, "Wrong email or password")
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions VALUES(?,?)", token, email)
    response.set_cookie("t", token, httponly=True, samesite="strict",
                        secure=os.getenv("HTTPS") == "1", max_age=60*60*24*30)
    return {"email": email}

@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get("t", "")
    q("DELETE FROM sessions WHERE token=?", token)
    response.delete_cookie("t")
    return {"ok": True}

def left(email):
    used = q("SELECT COALESCE(SUM(sec),0) s FROM usage WHERE email=? AND day=?",
             email, str(datetime.date.today()))[0]["s"]
    return max(0, (300 if email in os.getenv("PREMIUM_EMAILS", "").split(",") else DAILY_MIN) * 60 - used)

def probe(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration,format_name:stream=codec_type",
         "-of", "json", str(path)], capture_output=True, text=True, timeout=60
    )
    info = json.loads(result.stdout or "{}")
    fmt = info.get("format", {})
    supported = any(x in fmt.get("format_name", "") for x in ("mp4", "webm", "avi", "mov", "matroska"))
    if not supported or not any(s.get("codec_type") == "video" for s in info.get("streams", [])):
        raise HTTPException(400, "Unsupported or damaged video. Upload MP4, MOV, WEBM or AVI.")
    return float(fmt["duration"])

def transcribe(pid):
    global model
    try:
        q("UPDATE projects SET status='Transcribing audio' WHERE id=?", pid)
        if model is None:
            from faster_whisper import WhisperModel
            model = WhisperModel(os.getenv("WHISPER_MODEL", "base"), compute_type="int8")
        duration = q("SELECT dur FROM projects WHERE id=?", pid)[0]["dur"]
        segments, _ = model.transcribe(str(DATA / pid / "source"), vad_filter=True)
        output = []
        for seg in segments:
            output.append([seg.start, seg.end, seg.text.strip()])
            q("UPDATE projects SET progress=? WHERE id=?", min(99, int(seg.end / duration * 100)), pid)
        q("UPDATE projects SET status='Ready', progress=100, segments=? WHERE id=?",
          json.dumps(output), pid)
    except Exception as exc:
        print("Transcription error:", exc)
        q("UPDATE projects SET status='Failed: speech processing error' WHERE id=?", pid)

@app.post("/api/upload")
def upload(file: UploadFile, rights: bool = Form(False), email=Depends(user)):
    if not rights:
        raise HTTPException(400, "Confirm you have permission to edit this video.")
    pid = uuid.uuid4().hex
    folder = DATA / pid
    folder.mkdir()
    try:
        target = folder / "source"
        size = 0
        with target.open("wb") as out:
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_MB * 1_000_000:
                    raise HTTPException(413, f"Maximum upload size is {MAX_MB} MB.")
                out.write(chunk)
        duration = probe(target)
        if duration > left(email):
            raise HTTPException(429, "Not enough free processing minutes left today.")
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    q("INSERT INTO usage VALUES(?,?,?)", email, str(datetime.date.today()), duration)
    q("INSERT INTO projects VALUES(?,?,?,?,?,?,?,?)",
      pid, email, (file.filename or "video")[:200], duration, "Queued", 0, "[]", "[]")
    pool.submit(transcribe, pid)
    return {"id": pid}

def own(pid, email):
    rows = q("SELECT * FROM projects WHERE id=? AND email=?", pid, email)
    if not rows:
        raise HTTPException(404, "Project not found")
    return rows[0]

def highlights(segments, length, count=5):
    hooks = ("?", "!", "secret", "important", "never", "best", "mistake", "how ", "why ", "story")
    found = []
    for i, (start, _, _) in enumerate(segments):
        inside = [s for s in segments[i:] if s[1] <= start + length]
        if not inside:
            continue
        words = " ".join(s[2] for s in inside).lower()
        score = len(words.split()) / max(length, 1) + sum(words.count(h) for h in hooks) * .2
        found.append((score, start, inside[-1][1], inside[0][2]))
    picked = []
    for item in sorted(found, reverse=True):
        if all(item[2] <= clip["start"] or item[1] >= clip["end"] for clip in picked):
            picked.append({"start": item[1], "end": item[2], "title": item[3][:60]})
        if len(picked) == count:
            break
    return picked

@app.get("/api/me")
def me(email=Depends(user)):
    rows = q("SELECT id,name,dur,status,progress,clips FROM projects WHERE email=? ORDER BY rowid DESC", email)
    return {"email": email, "minutes_left": int(left(email) // 60),
            "projects": [{**dict(row), "clips": json.loads(row["clips"])} for row in rows]}

@app.get("/api/suggest/{pid}")
def suggest(pid: str, length: int = 30, email=Depends(user)):
    if length not in (15, 30, 60, 90):
        raise HTTPException(400, "Clip length must be 15, 30, 60 or 90 seconds.")
    project = own(pid, email)
    if project["status"] != "Ready":
        raise HTTPException(409, "Video is still processing.")
    return highlights(json.loads(project["segments"]), length)

class Export(BaseModel):
    start: float = Field(ge=0)
    end: float
    height: int = 1280
    size: int = Field(14, ge=8, le=30)
    color: str = Field("#FFFFFF", pattern="^#[0-9a-fA-F]{6}$")
    captions: bool = True
    commentary: str = Field("", max_length=120)

def stamp(seconds):
    ms = int(seconds * 1000)
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"

@app.post("/api/export/{pid}")
def export(pid: str, body: Export, email=Depends(user)):
    project = own(pid, email)
    if not (body.start < body.end <= project["dur"] + .01 and body.end - body.start <= 90):
        raise HTTPException(400, "Choose a section of up to 90 seconds inside the video.")
    if body.height not in (1280, 1920):
        raise HTTPException(400, "Choose 720p or 1080p vertical output.")
    folder = DATA / pid
    filename = uuid.uuid4().hex + ".mp4"
    width = body.height * 9 // 16
    vf = f"scale={width}:{body.height}:force_original_aspect_ratio=increase,crop={width}:{body.height}"
    cues = [(max(s, body.start)-body.start, min(e, body.end)-body.start, t)
            for s, e, t in json.loads(project["segments"]) if e > body.start and s < body.end]
    if body.captions and cues:
        subtitle = folder / (filename + ".srt")
        subtitle.write_text("".join(
            f"{i}\\n{stamp(s)} --> {stamp(e)}\\n{t}\\n\\n"
            for i, (s, e, t) in enumerate(cues, 1)), encoding="utf-8")
        bgr = body.color[5:7] + body.color[3:5] + body.color[1:3]
        vf += f",subtitles='{subtitle.as_posix()}':force_style='FontSize={body.size},PrimaryColour=&H{bgr},MarginV=50'"
    if body.commentary.strip():
        subtitle = folder / (filename + ".comment.srt")
        subtitle.write_text(f"1\\n00:00:00,000 --> {stamp(body.end-body.start)}\\n{body.commentary.strip()}\\n",
                            encoding="utf-8")
        vf += f",subtitles='{subtitle.as_posix()}':force_style='FontSize=14,Alignment=8,MarginV=30'"
    result = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", str(body.start), "-i", "source",
         "-t", str(body.end-body.start), "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", filename],
        cwd=folder, capture_output=True, text=True, timeout=900
    )
    if result.returncode:
        print(result.stderr)
        raise HTTPException(500, "Clip export failed.")
    clips = json.loads(own(pid, email)["clips"]) + [filename]
    q("UPDATE projects SET clips=? WHERE id=?", json.dumps(clips), pid)
    return {"file": filename}

@app.get("/api/clip/{pid}/{name}")
def clip(pid: str, name: str, email=Depends(user)):
    if name not in json.loads(own(pid, email)["clips"]):
        raise HTTPException(404, "Clip not found")
    return FileResponse(DATA / pid / name, media_type="video/mp4", filename="clipforge-" + name)

@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "index.html")
