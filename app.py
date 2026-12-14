"""IntelliCrew — Login + HR Resume Upload + Skill Search (single app)."""

import os
import shutil
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import (
    Cookie, FastAPI, HTTPException, Request, Response, status,
    UploadFile, File, Form,
)
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from security import verify_password
from fetch_sqlite_data.dashboard_data import get_manager_dashboard,get_hr_dashboard,_initials
from resume_agent.embed_agent import run_embedding_agent

# --- orchestrator replaces the direct resume_agent import ---
from orchestrator.orchestrator import run as orchestrate
import logging
import smtplib
from email.message import EmailMessage
from dotenv import load_dotenv
from fastapi import BackgroundTasks          # add to the existing fastapi import
from security import verify_password, hash_password

load_dotenv(Path(__file__).resolve().parent / ".env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("intellicrew")



BASE_DIR = Path(__file__).resolve().parent
DATABASE_FILE = BASE_DIR / "data" / "employee_records.db"
COOKIE = "intellicrew_session_id"
HOURS = 8

UPLOAD_DIR = BASE_DIR / "uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

app = FastAPI(title="IntelliCrew")
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "frontend" / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "frontend" / "templates"))

SESSIONS: dict[str, dict] = {}

TABLES = {"manager": ("manager", "manager_id"), "hr": ("hr", "hr_id")}
RESET_COOLDOWN: dict[str, datetime] = {}


def ensure_auth_columns() -> None:
    """Add new columns to existing DBs (safe to run on every start)."""
    if not DATABASE_FILE.exists():
        return
    wanted = {
        "manager": [
            ("must_change_password", "INTEGER NOT NULL DEFAULT 1"),
            ("designation", "TEXT NOT NULL DEFAULT 'Manager'"),
        ],
        "hr": [
            ("must_change_password", "INTEGER NOT NULL DEFAULT 1"),
            ("designation", "TEXT NOT NULL DEFAULT 'HR Executive'"),
        ],
    }
    with sqlite3.connect(DATABASE_FILE) as conn:
        for table, columns in wanted.items():
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
            if not cols:
                continue
            for name, definition in columns:
                if name not in cols:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


ensure_auth_columns()


def send_mail(to_addr: str, subject: str, body: str) -> None:
    sender = (os.getenv("SENDER_EMAIL") or "").strip()
    # Google shows app passwords as "abcd efgh ijkl mnop"; the spaces must go.
    pw = (os.getenv("SENDER_PASSWORD") or "").replace(" ", "").strip()
    if not sender or not pw:
        raise RuntimeError("SENDER_EMAIL / SENDER_PASSWORD are not set in .env")
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "465"))
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, to_addr, subject
    msg.set_content(body)
    with smtplib.SMTP_SSL(host, port, timeout=20) as server:
        server.login(sender, pw)
        server.send_message(msg)


def check_new_password(pw: str) -> None:
    if len(pw) < 8 or not any(c.isalpha() for c in pw) or not any(c.isdigit() for c in pw):
        raise HTTPException(400, "New password must be at least 8 characters and include a letter and a number.")



# ---------- models ----------
class LoginRequest(BaseModel):
    login_type: Literal["manager", "hr"]
    user_id: str = Field(min_length=4, max_length=4)
    password: str = Field(min_length=1, max_length=128)

class ChangePasswordRequest(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)
    confirm_password: str = Field(min_length=1, max_length=128)


class ForgotPasswordRequest(BaseModel):
    login_type: Literal["manager", "hr"]
    user_id: str = Field(min_length=4, max_length=4)
    email: str = Field(min_length=3, max_length=120)
class QueryRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


# ---------- sessions ----------
def get_session(sid: str | None):
    s = SESSIONS.get(sid) if sid else None
    if s and s["expires"] > datetime.now(timezone.utc):
        return s
    SESSIONS.pop(sid, None) if sid else None
    return None


def require_session(sid: str | None):
    s = get_session(sid)
    if not s:
        raise HTTPException(401, "Please log in first.")
    return s


# ---------- pages ----------
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request, sid: str | None = Cookie(None, alias=COOKIE)):
    if get_session(sid):
        return RedirectResponse("/home", status_code=303)
    return templates.TemplateResponse(request=request, name="login.html", context={})


@app.get("/home", response_class=HTMLResponse, include_in_schema=False)
def home(request: Request, sid: str | None = Cookie(None, alias=COOKIE)):
    s = get_session(sid)
    if not s:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="home.html",
        context={
            "userType": s["role"].lower(),
            "userId": s["user_id"],
            "userName": s["name"],
            "mustChange": bool(s.get("must_change")) and not s.get("popup_dismissed"),
        },
    )
@app.get("/change-password", response_class=HTMLResponse, include_in_schema=False)
def change_password_page(request: Request, sid: str | None = Cookie(None, alias=COOKIE)):
    s = get_session(sid)
    if not s:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request, name="change_password.html",
        context={"userId": s["user_id"], "forced": s.get("must_change", False)},
    )


@app.get("/forgot-password", response_class=HTMLResponse, include_in_schema=False)
def forgot_password_page(request: Request):
    return templates.TemplateResponse(request=request, name="forgot_password.html", context={})

@app.post("/api/password-popup/dismiss")
def dismiss_password_popup(sid: str | None = Cookie(None, alias=COOKIE)):
    s = require_session(sid)
    s["popup_dismissed"] = True        # hidden for the rest of this login session
    return {"ok": True}


@app.get("/profile", response_class=HTMLResponse, include_in_schema=False)
def profile_page(request: Request, sid: str | None = Cookie(None, alias=COOKIE)):
    s = get_session(sid)
    if not s:
        return RedirectResponse("/", status_code=303)
    table, id_col = TABLES[s["role"].lower()]
    with sqlite3.connect(DATABASE_FILE) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            f"SELECT full_name, email, designation FROM {table} WHERE {id_col} = ?",
            (s["user_id"],),
        ).fetchone()
    if row is None:
        return RedirectResponse("/", status_code=303)
    name = row["full_name"] or s["name"]
    initials = "".join(w[0] for w in name.split()[:2]).upper() or s["user_id"][:2]
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "name": name,
            "email": row["email"] or "Not set",
            "designation": row["designation"],
            "companyId": s["user_id"],
            "role": s["role"].title(),
            "initials": initials,
        },
    )


#Method to change password
@app.post("/api/change-password")
def change_password(payload: ChangePasswordRequest, sid: str | None = Cookie(None, alias=COOKIE)):
    s = require_session(sid)
    if payload.new_password != payload.confirm_password:
        raise HTTPException(400, "New password and confirmation do not match.")
    check_new_password(payload.new_password)

    table, id_col = TABLES[s["role"].lower()]
    with sqlite3.connect(DATABASE_FILE) as conn:
        row = conn.execute(
            f"SELECT password_hash FROM {table} WHERE {id_col} = ?", (s["user_id"],)
        ).fetchone()
        if not row or not verify_password(payload.old_password, row[0]):
            raise HTTPException(400, "Previous password is incorrect.")
        if verify_password(payload.new_password, row[0]):
            raise HTTPException(400, "New password must be different from the previous one.")
        conn.execute(
            f"UPDATE {table} SET password_hash = ?, must_change_password = 0 WHERE {id_col} = ?",
            (hash_password(payload.new_password), s["user_id"]),
        )

    s["must_change"] = False
    # log out this user's other sessions
    for key in [k for k, v in SESSIONS.items() if v["user_id"] == s["user_id"] and v is not s]:
        SESSIONS.pop(key, None)
    return {"message": "Password changed successfully.", "redirect_url": "/home"}


def reset_and_email(table: str, id_col: str, uid: str, to_email: str) -> None:
    """Email a temporary password first; only change the DB if the email was sent."""
    temp = secrets.token_urlsafe(9)
    body = (
        f"Hello,\n\nA password reset was requested for IntelliCrew account {uid}.\n"
        f"Your temporary password is: {temp}\n\n"
        "Log in with it and you will be asked to set a new password.\n"
        "If you did not request this, please contact your administrator.\n\n"
        "IntelliCrew Team"
    )
    try:
        send_mail(to_email, "IntelliCrew password reset", body)
    except Exception:
        logger.exception("Password reset email FAILED for %s -> %s (password NOT changed)", uid, to_email)
        RESET_COOLDOWN.pop(uid, None)      # let the user retry right away
        return
    logger.info("Password reset email sent for %s -> %s", uid, to_email)
    with sqlite3.connect(DATABASE_FILE) as conn:
        conn.execute(
            f"UPDATE {table} SET password_hash = ?, must_change_password = 1 WHERE {id_col} = ?",
            (hash_password(temp), uid),
        )


@app.post("/api/forgot-password")
def forgot_password(payload: ForgotPasswordRequest, background_tasks: BackgroundTasks):
    generic = {"message": "If the ID and email match our records, a temporary password has been sent to that email."}
    uid = payload.user_id.strip().upper()
    email = payload.email.strip().lower()
    table, id_col = TABLES[payload.login_type]

    now = datetime.now(timezone.utc)
    last = RESET_COOLDOWN.get(uid)
    if last and now - last < timedelta(minutes=5):
        logger.info("Password reset for %s skipped: 5-minute cooldown", uid)
        return generic

    with sqlite3.connect(DATABASE_FILE) as conn:
        row = conn.execute(f"SELECT email FROM {table} WHERE {id_col} = ?", (uid,)).fetchone()
    if not row or (row[0] or "").strip().lower() != email:
        logger.info("Password reset for %s skipped: ID/email do not match the database "
                    "(stored email: %s)", uid, (row[0] if row else "no such user"))
        return generic          # same reply either way, so IDs can't be probed

    RESET_COOLDOWN[uid] = now
    background_tasks.add_task(reset_and_email, table, id_col, uid, email)
    return generic



# ---------- auth API ----------
@app.post("/api/login")
def login(payload: LoginRequest, response: Response):
    uid = payload.user_id.strip().upper()

    if payload.login_type == "manager":
        prefix, role, table, id_column = "M", "MANAGER", "manager", "manager_id"
    else:
        prefix, role, table, id_column = "H", "HR", "hr", "hr_id"

    if not (uid.startswith(prefix) and uid[1:].isdigit()):
        raise HTTPException(400, f"ID must use the {prefix}001 format.")

    with sqlite3.connect(DATABASE_FILE) as conn:
        conn.row_factory = sqlite3.Row
        record = conn.execute(
            f"""
            SELECT {id_column} AS id, full_name AS name, password_hash, must_change_password
            FROM {table}
            WHERE {id_column} = ?
            """,
            (uid,),
        ).fetchone()

    if record is None or not verify_password(payload.password, record["password_hash"]):
        raise HTTPException(401, "Invalid login type, ID, or password.")

    sid = secrets.token_urlsafe(32)
    SESSIONS[sid] = {
        "user_id": record["id"],
        "role": role,
        "name": record["name"],
        "expires": datetime.now(timezone.utc) + timedelta(hours=HOURS),
        "must_change": bool(record["must_change_password"]),
    }
    response.set_cookie(COOKIE, sid, max_age=HOURS * 3600, httponly=True, samesite="lax",secure=os.getenv("COOKIE_SECURE", "0") == "1", path="/")
    return {"message": "Login successful.", "role": role,
        "must_change": bool(record["must_change_password"]), "redirect_url": "/home"}


@app.post("/api/logout")
def logout(response: Response, sid: str | None = Cookie(None, alias=COOKIE)):
    SESSIONS.pop(sid, None) if sid else None
    response.delete_cookie(COOKIE, path="/")
    return {"message": "Logged out.", "redirect_url": "/"}


@app.get("/api/me")
def current_user(sid: str | None = Cookie(None, alias=COOKIE)):
    s = require_session(sid)
    return {"user_id": s["user_id"], "name": s["name"], "role": s["role"]}


# ---------- resume upload (HR only) — now goes through the orchestrator ----------
from typing import List, Optional


# these live in Emp_DataAgent.db (helpers shown in section 4)
# from Emp_DataAgent.db import log_resume
# from Emp_DataAgent.embed_agent import run_embedding_agent   # NEW separate agent


@app.post("/api/process-resumes")
async def process_resumes(
    files: List[UploadFile] = File(...),
    employee_ids: Optional[List[str]] = Form(None),   # re-submit: "filename:empid"
    sid: str | None = Cookie(None, alias=COOKIE),
):
    s = require_session(sid)
    if s["role"] != "HR":
        raise HTTPException(403, "Only HR can upload resumes.")

    # {filename: employee_id} from re-submit
    manual_ids = {}
    if employee_ids:
        for pair in employee_ids:
            if ":" in pair:
                fname, emp = pair.split(":", 1)
                manual_ids[fname.strip()] = emp.strip()

    results = []

    # ---------- loop + store each resume ----------
    for file in files:
        ext = os.path.splitext(file.filename)[1].lower()
        temp_path = os.path.join(UPLOAD_DIR, f"_tmp_{file.filename}")

        with open(temp_path, "wb") as f:
            shutil.copyfileobj(file.file, f)

        manual = manual_ids.get(file.filename)

        state = {
            "file_path": temp_path,
            "raw_text": "",
            "extracted": {"employee_id": manual} if manual else {},
            "employee_id": None,
            "status": "started",
        }

        result = orchestrate(state, user_input="process resume", has_file=True)

        # case 1: no employee id -> drop temp file, ask HR
        if result["status"] == "need_employee_id":
            if os.path.exists(temp_path):
                os.remove(temp_path)
            results.append({
                "file": file.filename,
                "status": "need_employee_id",
                "message": "No Employee ID found. Please enter it manually.",
            })
            continue

        # case 2: success -> rename temp to <employee_id>.ext
        final_emp_id = result.get("employee_id")
        final_path = os.path.join(UPLOAD_DIR, f"{final_emp_id}{ext}")
        if os.path.exists(final_path):
            os.remove(final_path)
        os.rename(temp_path, final_path)

        results.append({
            "file": file.filename,
            "status": result["status"],
            "handled_by": result.get("handled_by"),
            "employee_id": final_emp_id,
            "full_name": result["extracted"].get("full_name"),
            "designation": result["extracted"].get("designation"),
            "skills_found": len(result.get("extracted", {}).get("skills", [])),
        })

    embed_summary = run_embedding_agent()
    # summary counts for the UI
    processed = sum(1 for r in results if r["status"] != "need_employee_id")
    need_id   = sum(1 for r in results if r["status"] == "need_employee_id")

    return {
        "status": "done",
        "total": len(files),
        "processed": processed,
        "need_employee_id": need_id,
        "results": results,
    }



# ---------- skill search (any logged-in user) — free text, orchestrator decides ----------
@app.post("/api/find-employees")
def find_employees(payload: QueryRequest, sid: str | None = Cookie(None, alias=COOKIE)):
    require_session(sid)

    state = {"query": payload.question, "skills": [], "matches": [], "status": "started"}

    # no file -> orchestrator routes this to skill_agent (keyword match)
    result = orchestrate(state, user_input=payload.question, has_file=False)

    return {
        "handled_by": result.get("handled_by"),
        "skills": result.get("skills", []),
        "status": result.get("status"),
        "matches": result.get("matches", []),
    }






# ---------- HR dashboard endpoint ----------
@app.get("/hr/dashboard",response_class=HTMLResponse,include_in_schema=False,)
def hr_dashboard(request: Request,sid: str | None = Cookie(None, alias=COOKIE),):
    # Get the logged-in user's session
    session = get_session(sid)

    # Redirect to login if the session does not exist
    if not session:
        return RedirectResponse("/", status_code=303)

    # Allow only HR users
    if session["role"] != "HR":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only HR can view this dashboard.",
        )

    # Get the HR dashboard data
    data = get_hr_dashboard(session["user_id"])

    # Get HR name from the session if available
    hr_name = (
        session.get("full_name")
        or session.get("name")
        or "HR"
    )

    data["hr_name"] = hr_name
    data["hr_initials"] = _initials(hr_name)

    # Render the HR dashboard HTML
    return templates.TemplateResponse(
        request=request,
        name="hr_dashboard.html",
        context={
            "request": request,
            **data,
        },
    )
    
# ---------- manager dashboard (MANAGER only) ----------
@app.get("/manager/dashboard", response_class=HTMLResponse, include_in_schema=False)
def manager_dashboard(request: Request, sid: str | None = Cookie(None, alias=COOKIE)):
    s = get_session(sid)
    if not s:
        return RedirectResponse("/", status_code=303)

    # managers only — block HR from opening the manager dashboard
    if s["role"] != "MANAGER":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only managers can view this dashboard.")

    data = get_manager_dashboard(s["user_id"])   # uses the logged-in manager's id
    return templates.TemplateResponse(
        request=request,
        name="manager_dashboard.html",
        context={"request": request, **data},
    )
    
    
    
import fetch_sqlite_data.requirement_data as requirement_data

#@app.get("/api/projects")
#def api_projects():
    # returns: {"projects": [{project_id, project_name, client, skills:[...]}, ...]}
 #   return {"projects": requirement_data.get_projects()}

#from skillgap_agent.matching_agent import run_matching_agent
@app.get("/api/projects")
def api_projects(sid: str | None = Cookie(None, alias=COOKIE)):
    require_session(sid)
    return {"projects": requirement_data.get_projects()}
class ProjectMatchRequest(BaseModel):
    project_id: int = Field(gt=0)


# ---------- project employee matching ----------
@app.post("/api/project-matches")
def api_project_matches(
    payload: ProjectMatchRequest,
    sid: str | None = Cookie(None, alias=COOKIE),
):
    """Run project matching through the central orchestrator."""

    session = require_session(sid)

    state = {
        "project_id": payload.project_id,
    }

    result = orchestrate(
        state,
        user_input="match employees for selected project",
        has_file=False,
    )

    response = result.get("response", {})

    if not response.get("success"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=response.get(
                "message",
                "Unable to generate employee matches.",
            ),
        )

    return {
        **response,
        "handled_by": result.get("handled_by"),
    }


# ---------- video summarizer (any logged-in user) — goes through orchestrator ----------
VIDEO_DIR = BASE_DIR / "videos"
os.makedirs(VIDEO_DIR, exist_ok=True)

# ---------- video summarizer page (any logged-in user) ----------
@app.get("/summarizer", response_class=HTMLResponse, include_in_schema=False)
def summarizer_page(request: Request, sid: str | None = Cookie(None, alias=COOKIE)):
    s = get_session(sid)
    if not s:
        return RedirectResponse("/", status_code=303)   # not logged in -> login
    return templates.TemplateResponse(
        request=request,
        name="summarizer.html",
        context={"userType": s["role"].lower(), "userId": s["user_id"], "userName": s["name"]},
    )

@app.post("/api/summarize-video")
async def summarize_video(
    file: UploadFile = File(None),      # optional: a video file
    link: str = Form(None),            # optional: a YouTube / video URL
    sid: str | None = Cookie(None, alias=COOKIE),
):
    s = require_session(sid)   # any logged-in user can summarize

    # --- CASE A: a video file was uploaded -> save it in videos/ ---
    if file is not None and file.filename:
        save_path = os.path.join(VIDEO_DIR, file.filename)
        with open(save_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        source = save_path
        has_file = True

    # --- CASE B: a link was pasted -> pass the URL straight through ---
    elif link and link.strip():
        source = link.strip()
        has_file = False

    else:
        raise HTTPException(400, "Please upload a video file or paste a link.")

    # --- build the state the summarizer graph expects ---
    state = {
        "source": source,
        "is_url": False,
        "transcript": "",
        "summary": "",
        "status": "started",
        "session_id": s
    }

    # keyword makes the orchestrator pick summarizer_agent (not resume_agent)
    result = orchestrate(state, user_input="summarize video", has_file=has_file)

    return {
        "handled_by": result.get("handled_by"),
        "summary": result.get("summary"),
        "status": result.get("status"),
    }
    
    
from pydantic import BaseModel


class SelectedEmployee(BaseModel):
    employee_id: str
    rank: int | None = None
    matching_percentage: float | int | None = None
    description: str | None = None          # 👈 add this line


class SaveProjectAllocationRequest(BaseModel):
    project_id: int
    employees: list[SelectedEmployee]

    
from skill_analyze.allocation_helper import save_project_allocations  
# ---------- save selected employees to project_allocation (MANAGER only) ----------
# ---------- save selected employees to project_allocation (MANAGER only) ----------
@app.post("/api/project-allocations")
def api_project_allocations(
    payload: SaveProjectAllocationRequest,
    sid: str | None = Cookie(None, alias=COOKIE),
):
    """Save ONLY the manager-selected employees into project_allocation."""

    session = require_session(sid)

    try:
        result = save_project_allocations(
            project_id=payload.project_id,
            selected_employees=[emp.dict() for emp in payload.employees],
            manager_name=session["name"],
        )

        # Backend step: route email sending through the central orchestrator.
        mail_state = {
            "status": "started",
        }

        mail_summary = orchestrate(
            mail_state,
            user_input="send project allocation emails",
            has_file=False,
        )

        return result

    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        )

    except Exception as error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unable to save project allocations: {str(error)}",
        )        
        
from fastapi import Response



# ---------- centralized organization report (any logged-in user) ----------
@app.get("/api/centralized-report")
def api_centralized_report(sid: str | None = Cookie(None, alias=COOKIE)):
    """Generate the org-wide report through the orchestrator and return a PDF."""
    require_session(sid)

    # route through the orchestrator, just like the other agents
    state = {"status": "started"}
    result = orchestrate(state, user_input="generate centralized report", has_file=False)

    pdf_bytes = result.get("pdf_bytes")
    if not pdf_bytes:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to generate the centralized report.",
        )

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="intellicrew_report.pdf"'
        },
    )