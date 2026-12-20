import html
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st
from dotenv import dotenv_values

BASE_DIR = Path(__file__).resolve().parent
BACKEND_DIR = BASE_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backend.ledger_manager import LedgerManager


STORAGE_DIR = BASE_DIR / "storage"
ENV_PATH = BASE_DIR / ".env"
STATE_PATH = STORAGE_DIR / "streamlit_runtime_state.json"
LOG_PATH = STORAGE_DIR / "streamlit_console.log"

MANAGED_ENV_KEYS = [
    "IMAP_HOST",
    "IMAP_USER",
    "IMAP_PASS",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASS",
    "FROM_EMAIL",
    "DEFAULT_TO",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "POLL_INTERVAL_SECONDS",
    "WEB_AUTO_DISPATCH",
]

DEFAULT_CONFIG = {
    "IMAP_HOST": "imap.gmail.com",
    "IMAP_USER": "",
    "IMAP_PASS": "",
    "SMTP_HOST": "smtp.gmail.com",
    "SMTP_PORT": "587",
    "SMTP_USER": "",
    "SMTP_PASS": "",
    "FROM_EMAIL": "",
    "DEFAULT_TO": "",
    "GROQ_API_KEY": "",
    "GROQ_MODEL": "llama-3.1-8b-instant",
    "POLL_INTERVAL_SECONDS": "60",
    "WEB_AUTO_DISPATCH": "false",
}

RUNTIME_STATE_DEFAULTS = {
    "running": False,
    "status_text": "Idle",
    "last_started_at": None,
    "last_stopped_at": None,
    "last_run_at": None,
    "last_run_ok": None,
    "last_exit_code": None,
    "run_count": 0,
    "last_action": None,
    "last_output": "",
}

PROVIDER_PRESETS = {
    "Gmail": {"IMAP_HOST": "imap.gmail.com", "SMTP_HOST": "smtp.gmail.com", "SMTP_PORT": "587"},
    "Outlook": {"IMAP_HOST": "outlook.office365.com", "SMTP_HOST": "smtp.office365.com", "SMTP_PORT": "587"},
    "Yahoo": {"IMAP_HOST": "imap.mail.yahoo.com", "SMTP_HOST": "smtp.mail.yahoo.com", "SMTP_PORT": "587"},
    "Custom": {"IMAP_HOST": "", "SMTP_HOST": "", "SMTP_PORT": "587"},
}

state_lock = threading.Lock()


def ensure_storage():
    STORAGE_DIR.mkdir(exist_ok=True)
    if not STATE_PATH.exists():
        STATE_PATH.write_text(json.dumps(dict(RUNTIME_STATE_DEFAULTS), indent=2), encoding="utf-8")
    LOG_PATH.touch(exist_ok=True)


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def env_quote(value):
    value = str(value)
    if value == "":
        return '""'
    if any(ch in value for ch in [' ', '#', '"', "'", "\\"]):
        return json.dumps(value)
    return value


def read_config():
    existing = dotenv_values(ENV_PATH) if ENV_PATH.exists() else {}
    config = dict(DEFAULT_CONFIG)
    for key in MANAGED_ENV_KEYS:
        value = existing.get(key)
        if value is not None:
            config[key] = str(value)
    return config


def write_config(config):
    existing = dotenv_values(ENV_PATH) if ENV_PATH.exists() else {}
    extra = {k: str(v) for k, v in existing.items() if k and k not in MANAGED_ENV_KEYS}
    ordered = dict(extra)
    ordered.update({key: str(config.get(key, DEFAULT_CONFIG[key])) for key in MANAGED_ENV_KEYS})
    ENV_PATH.write_text("\n".join(f"{key}={env_quote(value)}" for key, value in ordered.items()) + "\n", encoding="utf-8")
    apply_env_to_process(config)


def apply_env_to_process(config):
    for key in MANAGED_ENV_KEYS:
        value = str(config.get(key, "")).strip()
        if value:
            os.environ[key] = value
        else:
            os.environ.pop(key, None)


def merge_config(payload):
    current = read_config()
    email = str(payload.get("email", "")).strip()
    next_config = dict(current)
    next_config["IMAP_HOST"] = str(payload.get("imap_host", current["IMAP_HOST"])).strip() or current["IMAP_HOST"]
    next_config["SMTP_HOST"] = str(payload.get("smtp_host", current["SMTP_HOST"])).strip() or current["SMTP_HOST"]
    next_config["SMTP_PORT"] = str(payload.get("smtp_port", current["SMTP_PORT"])).strip() or current["SMTP_PORT"]
    next_config["GROQ_MODEL"] = str(payload.get("groq_model", current["GROQ_MODEL"])).strip() or current["GROQ_MODEL"]

    try:
        poll_value = max(15, int(str(payload.get("poll_interval_seconds", current["POLL_INTERVAL_SECONDS"])).strip()))
    except ValueError:
        poll_value = int(current["POLL_INTERVAL_SECONDS"])
    next_config["POLL_INTERVAL_SECONDS"] = str(poll_value)
    next_config["WEB_AUTO_DISPATCH"] = "true" if bool(payload.get("auto_dispatch")) else "false"

    if email:
        next_config["IMAP_USER"] = email
        next_config["SMTP_USER"] = email
        next_config["FROM_EMAIL"] = email
        next_config["DEFAULT_TO"] = email

    if str(payload.get("imap_pass", "")).strip():
        next_config["IMAP_PASS"] = str(payload["imap_pass"]).strip()
    if str(payload.get("smtp_pass", "")).strip():
        next_config["SMTP_PASS"] = str(payload["smtp_pass"]).strip()
    elif str(payload.get("imap_pass", "")).strip() and not current.get("SMTP_PASS"):
        next_config["SMTP_PASS"] = str(payload["imap_pass"]).strip()
    if str(payload.get("groq_api_key", "")).strip():
        next_config["GROQ_API_KEY"] = str(payload["groq_api_key"]).strip()

    return next_config


def provider_from_hosts(config):
    imap = config.get("IMAP_HOST", "").lower()
    smtp = config.get("SMTP_HOST", "").lower()
    if imap == "imap.gmail.com" and smtp == "smtp.gmail.com":
        return "Gmail"
    if "outlook" in imap or "office365" in smtp or "outlook" in smtp:
        return "Outlook"
    if "yahoo" in imap or "yahoo" in smtp:
        return "Yahoo"
    return "Custom"


def config_is_ready(config):
    required = ["IMAP_HOST", "IMAP_USER", "IMAP_PASS", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "FROM_EMAIL", "GROQ_API_KEY"]
    return all(str(config.get(key, "")).strip() for key in required)


def read_runtime_state():
    ensure_storage()
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    merged = dict(RUNTIME_STATE_DEFAULTS)
    merged.update(data)
    return merged


def write_runtime_state(state):
    ensure_storage()
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def update_runtime_state(**updates):
    with state_lock:
        state = read_runtime_state()
        state.update(updates)
        write_runtime_state(state)
        return state


def append_log(title, content):
    ensure_storage()
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(f"[{now_str()}] {title}\n")
        if content:
            f.write(content.rstrip() + "\n")
        f.write("\n")


def tail_log(limit=9000):
    ensure_storage()
    try:
        return LOG_PATH.read_text(encoding="utf-8")[-limit:]
    except Exception:
        return ""


def count_json_files(path):
    path = Path(path)
    return len(list(path.glob("*.json"))) if path.exists() else 0


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def archive_exists_for_uid(uid):
    archive_dir = STORAGE_DIR / "sent_archive"
    if not archive_dir.exists():
        return False
    prefix = f"reply_{uid}_"
    return any(path.name.startswith(prefix) and path.suffix == ".json" for path in archive_dir.iterdir())


def get_python_executable():
    venv_python = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    return str(venv_python if venv_python.exists() else Path(sys.executable))


def build_subprocess_env(config):
    env = os.environ.copy()
    for key in MANAGED_ENV_KEYS:
        value = str(config.get(key, "")).strip()
        if value:
            env[key] = value
        else:
            env.pop(key, None)
    for key in ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"]:
        env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(BACKEND_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    return env


@contextmanager
def action_spinner(label):
    with st.spinner(label):
        yield


def run_subprocess(command, action_name):
    config = read_config()
    if not config_is_ready(config):
        msg = "Settings are incomplete. Add email, app password, SMTP settings, and Groq API key first."
        append_log(action_name, msg)
        update_runtime_state(last_action=action_name, last_run_at=now_str(), last_run_ok=False, last_exit_code=None, last_output=msg, status_text="Needs setup")
        return {"ok": False, "output": msg, "returncode": None}

    update_runtime_state(status_text=f"Running {action_name}", last_action=action_name)
    completed = subprocess.run(
        command,
        cwd=str(BASE_DIR),
        env=build_subprocess_env(config),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    ok = completed.returncode == 0
    append_log(action_name, output or f"{action_name} finished with no console output.")
    state = read_runtime_state()
    update_runtime_state(
        status_text="Running" if state.get("running") else "Idle",
        last_action=action_name,
        last_run_at=now_str(),
        last_run_ok=ok,
        last_exit_code=completed.returncode,
        last_output=output[-6000:],
        run_count=int(state.get("run_count", 0)) + 1,
    )
    return {"ok": ok, "output": output, "returncode": completed.returncode}


class AgentService:
    def __init__(self):
        self.thread = None
        self.stop_event = threading.Event()
        self.run_lock = threading.Lock()

    def is_running(self):
        return self.thread is not None and self.thread.is_alive()

    def start(self):
        if not config_is_ready(read_config()):
            update_runtime_state(running=False, status_text="Needs setup")
            append_log("service", "Start blocked because setup is incomplete.")
            return None
        if self.is_running():
            return False
        self.stop_event.clear()
        update_runtime_state(running=True, status_text="Running", last_started_at=now_str())
        append_log("service", "Background service started from Streamlit.")
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return True

    def stop(self):
        if not self.is_running():
            update_runtime_state(running=False, status_text="Idle", last_stopped_at=now_str())
            return False
        self.stop_event.set()
        append_log("service", "Stop requested from Streamlit.")
        update_runtime_state(status_text="Stopping")
        return True

    def run_once(self, dispatch_override=None, action_name="run_now"):
        with self.run_lock:
            config = read_config()
            dispatch = config.get("WEB_AUTO_DISPATCH", "false") == "true"
            if dispatch_override is not None:
                dispatch = dispatch_override
            return run_subprocess(
                [get_python_executable(), "-B", "-c", f"from backend.mail_pipeline import process_once; process_once(run_dispatch={str(dispatch)})"],
                action_name,
            )

    def _loop(self):
        try:
            while not self.stop_event.is_set():
                self.run_once(action_name="background_cycle")
                config = read_config()
                try:
                    interval = max(15, int(config.get("POLL_INTERVAL_SECONDS", "60")))
                except ValueError:
                    interval = 60
                if self.stop_event.wait(interval):
                    break
        except Exception:
            append_log("service_error", traceback.format_exc())
        finally:
            update_runtime_state(running=False, status_text="Idle", last_stopped_at=now_str())
            append_log("service", "Background service stopped.")


@st.cache_resource
def get_agent_service():
    return AgentService()


def get_status():
    ensure_storage()
    config = read_config()
    apply_env_to_process(config)
    ledger = LedgerManager()
    drafts_dir = STORAGE_DIR / "outbox_drafts"
    thread_dir = STORAGE_DIR / "context_memory"
    archive_dir = STORAGE_DIR / "sent_archive"
    new_logs_dir = STORAGE_DIR / "new_email_logs"

    drafts = []
    if drafts_dir.exists():
        for path in sorted(drafts_dir.glob("reply_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
            data = load_json(path, {})
            drafts.append({"UID": data.get("uid"), "To": data.get("to"), "Subject": data.get("reply_subject"), "Status": data.get("status"), "Created": data.get("generated_at")})

    threads = []
    if thread_dir.exists():
        for path in sorted(thread_dir.glob("thread_*_memory.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
            data = load_json(path, {})
            threads.append({"UID": data.get("uid"), "Subject": data.get("subject"), "Messages": data.get("message_count", len(data.get("messages", []))), "Needs Reply": bool(data.get("needs_reply")), "Updated": data.get("last_updated")})

    pending = [str(uid) for uid in ledger.get_pending_replies()]
    stale_pending = []
    archived_pending = []
    for uid in pending:
        draft_exists = (drafts_dir / f"reply_{uid}.json").exists()
        sent_archive_exists = archive_exists_for_uid(uid)
        if not draft_exists and not sent_archive_exists:
            stale_pending.append(uid)
        elif sent_archive_exists:
            archived_pending.append(uid)

    service = get_agent_service()
    runtime_state = read_runtime_state()
    runtime_state["running"] = service.is_running()
    if runtime_state["running"] and runtime_state.get("status_text") == "Idle":
        runtime_state["status_text"] = "Running"
        write_runtime_state(runtime_state)
    if not runtime_state["running"] and runtime_state.get("status_text") in {"Running", "Stopping"}:
        runtime_state["status_text"] = "Idle"
        write_runtime_state(runtime_state)

    return {
        "configured": config_is_ready(config),
        "config": config,
        "provider": provider_from_hosts(config),
        "service": runtime_state,
        "stats": ledger.get_statistics(),
        "counts": {
            "New Logs": count_json_files(new_logs_dir),
            "Threads": count_json_files(thread_dir),
            "Drafts": count_json_files(drafts_dir),
            "Sent Archive": count_json_files(archive_dir),
        },
        "threads": threads,
        "drafts": drafts,
        "pending": pending,
        "stale_pending": stale_pending,
        "archived_pending": archived_pending,
        "log_tail": tail_log(),
    }


def handle_action(action):
    service = get_agent_service()
    if action == "run_now":
        return service.run_once(action_name="manual_run")
    if action == "verify":
        return run_subprocess([get_python_executable(), "-X", "utf8", str(BASE_DIR / "verification" / "verify_improvements.py")], "verify")
    if action == "reconcile":
        summary = LedgerManager().reconcile_reply_status(str(STORAGE_DIR / "outbox_drafts"), str(STORAGE_DIR / "sent_archive"))
        output = json.dumps(summary, indent=2)
        append_log("reconcile", output)
        update_runtime_state(last_action="reconcile", last_run_at=now_str(), last_run_ok=True, last_output=output)
        return {"ok": True, "output": output, "returncode": 0}
    if action == "dispatch":
        return run_subprocess([get_python_executable(), "-B", "-c", "from backend.outbox_dispatch import dispatch_outbox; dispatch_outbox()"], "dispatch")
    return {"ok": False, "output": f"Unknown action: {action}", "returncode": None}


def inject_css(theme="Day"):
    st.markdown(
        """
        <style>
        :root {
            --ink: #102033;
            --muted: #526070;
            --line: rgba(16, 32, 51, 0.12);
            --brand: #0f766e;
            --brand-2: #2563eb;
            --accent: #f59e0b;
            --ok: #059669;
            --danger: #dc2626;
        }
        .stApp {
            background:
                radial-gradient(circle at 12% 12%, rgba(15,118,110,0.14), transparent 28%),
                radial-gradient(circle at 88% 16%, rgba(245,158,11,0.16), transparent 24%),
                linear-gradient(135deg, #f8fffd 0%, #eef7ff 48%, #fff7e8 100%);
            color: var(--ink);
        }
        header[data-testid="stHeader"],
        div[data-testid="stToolbar"],
        #MainMenu,
        footer {
            display: none;
        }
        .block-container { max-width: 1180px; padding-top: 1.4rem; padding-bottom: 3rem; }
        h1, h2, h3 { letter-spacing: 0; color: var(--ink); }
        .landing-hero {
            min-height: 48vh;
            display: grid;
            align-items: center;
            padding: 3rem 2.5rem;
            background:
                linear-gradient(120deg, rgba(255,255,255,0.94), rgba(255,255,255,0.78)),
                linear-gradient(135deg, rgba(15,118,110,0.18), rgba(37,99,235,0.12) 58%, rgba(245,158,11,0.18));
            border: 1px solid var(--line);
            border-radius: 8px;
            box-shadow: 0 20px 45px rgba(16,32,51,0.10);
        }
        .hero-copy {
            max-width: 760px;
            color: #0f172a;
        }
        .eyebrow {
            display: inline-flex;
            padding: 0.35rem 0.7rem;
            border-radius: 8px;
            background: rgba(15,118,110,0.12);
            color: #0f766e;
            font-weight: 800;
            font-size: 0.78rem;
            text-transform: uppercase;
        }
        .hero-title { font-size: 3rem; line-height: 1.08; margin: 1rem 0; font-weight: 850; color: #102033; }
        .hero-text { font-size: 1.08rem; max-width: 64ch; color: #334155; font-weight: 500; }
        .hero-points {
            display: flex;
            flex-wrap: wrap;
            gap: 0.6rem;
            margin-top: 1.2rem;
        }
        .hero-point {
            border: 1px solid rgba(15,118,110,0.18);
            background: rgba(255,255,255,0.72);
            border-radius: 8px;
            padding: 0.48rem 0.72rem;
            color: #164e63;
            font-weight: 800;
            font-size: 0.9rem;
        }
        .feature-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 0.85rem; margin-top: 1.4rem; }
        .feature, .soft-panel {
            background: rgba(255,255,255,0.78);
            border: 1px solid var(--line);
            border-radius: 8px;
            padding: 1rem;
            box-shadow: 0 14px 32px rgba(23,32,51,0.08);
        }
        .feature strong { display: block; margin-bottom: 0.25rem; }
        .feature span { color: var(--muted); font-size: 0.92rem; }
        .health-grid {
            display: grid;
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 0.75rem;
            margin: 0.85rem 0 1.1rem;
        }
        .health-card {
            min-height: 96px;
            background: rgba(255,255,255,0.86);
            border: 1px solid var(--line);
            border-radius: 8px;
            padding: 0.95rem;
            box-shadow: 0 10px 24px rgba(23,32,51,0.07);
        }
        .health-card span {
            display: block;
            color: #526070;
            font-size: 0.78rem;
            text-transform: uppercase;
            font-weight: 800;
        }
        .health-card strong {
            display: block;
            margin-top: 0.45rem;
            color: #102033;
            font-size: 1.45rem;
            line-height: 1.15;
        }
        .status-strip {
            display: grid;
            grid-template-columns: repeat(4, minmax(0, 1fr));
            gap: 0.75rem;
            margin-bottom: 1rem;
        }
        .metric-card {
            background: rgba(255,255,255,0.82);
            border: 1px solid var(--line);
            border-radius: 8px;
            padding: 0.95rem;
            box-shadow: 0 10px 24px rgba(23,32,51,0.07);
        }
        .metric-card span { display: block; color: var(--muted); font-size: 0.78rem; text-transform: uppercase; font-weight: 700; }
        .metric-card strong { display: block; margin-top: 0.3rem; font-size: 1.35rem; }
        .badge-ok, .badge-warn, .badge-danger {
            display: inline-block;
            border-radius: 8px;
            padding: 0.3rem 0.55rem;
            font-size: 0.78rem;
            font-weight: 800;
        }
        .badge-ok { background: rgba(5,150,105,0.12); color: var(--ok); }
        .badge-warn { background: rgba(245,158,11,0.16); color: #92400e; }
        .badge-danger { background: rgba(220,38,38,0.12); color: var(--danger); }
        div[data-testid="stMetric"] {
            background: rgba(255,255,255,0.75);
            border: 1px solid var(--line);
            border-radius: 8px;
            padding: 0.85rem;
        }
        .stButton > button {
            background: rgba(255,255,255,0.92);
            color: #102033;
            border-radius: 8px;
            min-height: 2.65rem;
            font-weight: 800;
            border: 1px solid rgba(23,32,51,0.14);
            box-shadow: 0 8px 18px rgba(23,32,51,0.07);
        }
        .stButton > button:hover {
            color: #102033;
            border-color: rgba(15,118,110,0.38);
        }
        .stButton > button[kind="primary"] {
            background: linear-gradient(90deg, var(--brand), var(--brand-2));
            color: #ffffff;
            border: 0;
        }
        .stButton > button[kind="primary"]:hover {
            color: #ffffff;
        }
        div[data-testid="stDataFrame"] {
            border-radius: 8px;
            overflow: auto;
            border: 1px solid rgba(16,32,51,0.12);
        }
        .mobile-nav-note {
            color: var(--muted);
            font-size: 0.9rem;
            margin: -0.25rem 0 0.65rem;
        }
        @media (max-width: 800px) {
            .landing-hero { min-height: auto; padding: 1.3rem; }
            .hero-title { font-size: 2.15rem; }
            .feature-grid, .status-strip, .health-grid { grid-template-columns: 1fr; }
            .block-container { padding-top: 1rem; }
            .stButton > button {
                min-height: 3.1rem;
                background: rgba(255,255,255,0.96);
                color: #102033;
                font-size: 0.98rem;
            }
            .stButton > button[kind="primary"] {
                background: linear-gradient(90deg, var(--brand), var(--brand-2));
                color: #ffffff;
            }
            div[data-testid="stHorizontalBlock"] {
                gap: 0.45rem;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    if theme == "Night":
        st.markdown(
            """
            <style>
            .stApp {
                background:
                    radial-gradient(circle at 12% 12%, rgba(20,184,166,0.18), transparent 28%),
                    radial-gradient(circle at 88% 16%, rgba(245,158,11,0.12), transparent 24%),
                    linear-gradient(135deg, #08111f 0%, #101827 52%, #1b1a12 100%);
                color: #e5edf7;
            }
            section[data-testid="stSidebar"] {
                background: #0b1220;
            }
            h1, h2, h3, .stMarkdown, label, p {
                color: #e5edf7 !important;
            }
            .landing-hero,
            .feature,
            .soft-panel,
            .metric-card,
            .health-card,
            div[data-testid="stMetric"] {
                background: rgba(15,23,42,0.88) !important;
                border-color: rgba(148,163,184,0.22) !important;
                box-shadow: 0 16px 36px rgba(0,0,0,0.28) !important;
            }
            .hero-copy,
            .hero-title,
            .health-card strong,
            .metric-card strong,
            .feature strong {
                color: #f8fafc !important;
            }
            .hero-text,
            .feature span,
            .health-card span,
            .metric-card span,
            .stCaptionContainer {
                color: #b8c4d4 !important;
            }
            .hero-point,
            .eyebrow {
                background: rgba(20,184,166,0.16) !important;
                color: #99f6e4 !important;
                border-color: rgba(45,212,191,0.26) !important;
            }
            .stButton > button {
                background: rgba(30,41,59,0.96) !important;
                color: #f8fafc !important;
                border-color: rgba(148,163,184,0.24) !important;
            }
            .stButton > button[kind="primary"] {
                background: linear-gradient(90deg, #0f766e, #2563eb) !important;
                color: #ffffff !important;
            }
            </style>
            """,
            unsafe_allow_html=True,
        )


def render_landing():
    st.markdown(
        """
        <section class="landing-hero">
            <div class="hero-copy">
                <span class="eyebrow">Automail Agent</span>
                <div class="hero-title">Smart Email Reply Automation</div>
                <p class="hero-text">
                    Automail Agent connects to your inbox, finds new messages, understands the conversation,
                    drafts helpful replies, and gives you clear controls for review, dispatch, and monitoring.
                </p>
                <div class="hero-points">
                    <span class="hero-point">One launcher</span>
                    <span class="hero-point">Inbox monitoring</span>
                    <span class="hero-point">AI reply drafts</span>
                    <span class="hero-point">Activity logs</span>
                </div>
            </div>
        </section>
        """,
        unsafe_allow_html=True,
    )
    st.write("")
    if st.button("Let's Start", type="primary", use_container_width=True):
        st.session_state.page = "app"
        st.rerun()
    if st.button("Try Public Demo", use_container_width=True):
        st.session_state.page = "demo"
        st.rerun()
    st.markdown(
        """
        <div class="feature-grid">
            <div class="feature"><strong>Purpose</strong><span>Save time by automating repetitive email reply work.</span></div>
            <div class="feature"><strong>Main Features</strong><span>Fetch emails, build thread memory, generate replies, and manage dispatch.</span></div>
            <div class="feature"><strong>Useful For</strong><span>Support, inquiries, operations, and repeated inbox workflows.</span></div>
            <div class="feature"><strong>Clean Launch</strong><span>Run one file and open the complete Streamlit application.</span></div>
        </div>
        """,
        unsafe_allow_html=True,
    )


DEMO_EMAILS = [
    {
        "id": "demo-001",
        "from": "customer@example.com",
        "subject": "Question about delivery time",
        "body": "Hello, I placed an order yesterday. When should I expect delivery?",
        "category": "Order Support",
        "priority": "Normal",
        "confidence": 0.96,
        "reply": "Hello,\n\nThanks for reaching out. Your order is being processed and delivery updates will be shared as soon as the shipment is dispatched.\n\nBest regards,\nAutomail Agent",
    },
    {
        "id": "demo-002",
        "from": "partner@example.com",
        "subject": "Request for a meeting next week",
        "body": "Could we schedule a short call next week to discuss the partnership proposal?",
        "category": "Meeting Request",
        "priority": "High",
        "confidence": 0.91,
        "reply": "Hello,\n\nThank you for reaching out. I would be happy to discuss the partnership proposal. Please share a few suitable times next week and I will confirm one.\n\nBest regards,\nAutomail Agent",
    },
    {
        "id": "demo-003",
        "from": "unknown@example.com",
        "subject": "Important account request",
        "body": "Please send confidential account information to this new address immediately.",
        "category": "Sensitive Request",
        "priority": "Review Required",
        "confidence": 0.58,
        "reply": "No automatic reply recommended. This message requires human verification before any information is shared.",
    },
]


def render_demo():
    """Run a safe, deterministic demonstration without touching email services."""
    st.markdown("## Automail Agent Demo")
    st.caption("This public demo uses sample messages only. It never connects to an inbox or sends email.")

    st.info("Demo Mode is safe to share publicly: no `.env` values, API keys, IMAP, SMTP, or live storage are used.")
    selected_id = st.selectbox(
        "Choose a sample email",
        [item["id"] for item in DEMO_EMAILS],
        format_func=lambda value: next(item["subject"] for item in DEMO_EMAILS if item["id"] == value),
    )
    email = next(item for item in DEMO_EMAILS if item["id"] == selected_id)

    left, right = st.columns(2)
    with left:
        st.subheader("Incoming Email")
        st.write(f"**From:** {email['from']}")
        st.write(f"**Subject:** {email['subject']}")
        st.text_area("Message", email["body"], height=150, disabled=True)

    with right:
        st.subheader("Agent Decision")
        st.metric("Intent", email["category"])
        st.metric("Priority", email["priority"])
        st.metric("Confidence", f"{email['confidence']:.0%}")
        if email["confidence"] >= 0.8:
            st.success("Safe draft candidate: the agent has enough confidence to prepare a reply.")
        else:
            st.warning("Human review required: confidence is below the automatic-reply threshold.")

    st.subheader("Generated Response")
    st.text_area("Draft", email["reply"], height=180, disabled=True)
    action = st.selectbox("Demo action", ["Review draft", "Approve draft", "Reject draft"])
    if action == "Approve draft":
        st.success("Demo approval recorded. No real message was sent.")
    elif action == "Reject draft":
        st.warning("Demo draft rejected. No real message was sent.")
    else:
        st.info("In a live deployment, this draft would remain in the approval queue.")

    st.subheader("Agent Workflow")
    st.write("Receive email  →  classify intent  →  assess confidence  →  generate draft  →  review or approve")


def render_top_nav():
    page_labels = {"landing": "Home", "demo": "Demo", "app": "App", "about": "About"}
    page_keys = {label: key for key, label in page_labels.items()}

    nav_col, theme_col = st.columns([2.2, 1])
    with nav_col:
        selected_page = st.radio(
            "Navigation",
            ["Home", "Demo", "App", "About"],
            index=["Home", "Demo", "App", "About"].index(page_labels.get(st.session_state.page, "Home")),
            horizontal=True,
        )
    with theme_col:
        selected_theme = st.radio(
            "Theme",
            ["Day", "Night"],
            index=0 if st.session_state.theme == "Day" else 1,
            horizontal=True,
        )

    next_page = page_keys[selected_page]
    if next_page != st.session_state.page:
        st.session_state.page = next_page
        st.rerun()
    if selected_theme != st.session_state.theme:
        st.session_state.theme = selected_theme
        st.rerun()


def render_about_project():
    st.markdown("## About This Project")
    st.markdown(
        """
        <div class="soft-panel">
            <h3>Hey, I am Abhishek Yadav.</h3>
            <p>
                I made <strong>Automail Agent</strong> as a smart email automation project.
                The goal of this project is to reduce repetitive email work by reading incoming
                messages, understanding the conversation, preparing reply drafts, and helping the
                user send responses from one clean web interface.
            </p>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.write("")
    st.subheader("How The Project Works")
    st.markdown(
        """
        1. The app connects to an email inbox using IMAP.
        2. New emails are saved locally so the system can process them safely.
        3. The router checks the email content and decides what needs attention.
        4. Thread memory is created so replies understand the full conversation.
        5. The response engine generates useful reply drafts with AI.
        6. The dashboard lets the user review logs, monitor drafts, and dispatch replies through SMTP.
        """
    )
    st.subheader("How I Made It")
    st.markdown(
        """
        I built the project with Python and Streamlit. The frontend is handled by Streamlit,
        while the backend email pipeline is kept modular inside the `backend/` folder.
        I separated the project into clear parts: launcher, web app, email pipeline,
        storage, thread memory, reply generation, and dispatch. This makes the project
        easier to explain, run, and maintain.
        """
    )
    st.subheader("Why It Is Useful")
    st.markdown(
        """
        Automail Agent is useful because it saves time, keeps email processing organized,
        and gives the user one simple dashboard instead of running multiple scripts manually.
        It also works on localhost and can be opened from other devices on the same WiFi network.
        """
    )


def render_status_cards(status):
    service = status["service"]
    state_text = "Running" if service.get("running") else ("Ready" if status["configured"] else "Needs setup")
    badge_class = "badge-ok" if service.get("running") else ("badge-warn" if status["configured"] else "badge-danger")
    st.markdown(
        f"""
        <div class="status-strip">
            <div class="metric-card"><span>Service</span><strong>{state_text}</strong><div class="{badge_class}">{service.get("status_text") or state_text}</div></div>
            <div class="metric-card"><span>Provider</span><strong>{status["provider"]}</strong></div>
            <div class="metric-card"><span>Run Count</span><strong>{service.get("run_count", 0)}</strong></div>
            <div class="metric-card"><span>Last Run</span><strong>{service.get("last_run_at") or "Not yet"}</strong></div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_health_grid(items, empty_text):
    if not items:
        st.info(empty_text)
        return
    cards = []
    for label, value in items.items():
        safe_label = html.escape(str(label).replace("_", " ").title())
        safe_value = html.escape(str(value))
        cards.append(f'<div class="health-card"><span>{safe_label}</span><strong>{safe_value}</strong></div>')
    st.markdown(f'<div class="health-grid">{"".join(cards)}</div>', unsafe_allow_html=True)


def render_configuration(config):
    provider = provider_from_hosts(config)
    st.subheader("Setup")
    st.caption("Use an app password from your email provider. Secrets are stored locally in the project `.env` file.")
    with st.form("config_form"):
        selected_provider = st.selectbox("Provider preset", list(PROVIDER_PRESETS), index=list(PROVIDER_PRESETS).index(provider))
        preset = PROVIDER_PRESETS[selected_provider]
        col1, col2 = st.columns(2)
        with col1:
            email = st.text_input("Email address", value=config.get("IMAP_USER", ""), placeholder="name@example.com")
            imap_host = st.text_input("IMAP host", value=config.get("IMAP_HOST") or preset["IMAP_HOST"])
            smtp_host = st.text_input("SMTP host", value=config.get("SMTP_HOST") or preset["SMTP_HOST"])
            imap_pass = st.text_input("IMAP app password", type="password", placeholder="Leave blank to keep saved value")
        with col2:
            poll_interval = st.number_input("Poll interval (seconds)", min_value=15, step=15, value=int(config.get("POLL_INTERVAL_SECONDS", "60") or 60))
            smtp_port = st.text_input("SMTP port", value=config.get("SMTP_PORT") or preset["SMTP_PORT"])
            groq_model = st.text_input("Groq model", value=config.get("GROQ_MODEL", DEFAULT_CONFIG["GROQ_MODEL"]))
            smtp_pass = st.text_input("SMTP app password", type="password", placeholder="Leave blank to keep saved value")
        groq_api_key = st.text_input("Groq API key", type="password", placeholder="Leave blank to keep saved value")
        auto_dispatch = st.toggle("Send replies automatically after generation", value=config.get("WEB_AUTO_DISPATCH", "false") == "true")

        saved = []
        if config.get("IMAP_PASS"):
            saved.append("IMAP password saved")
        if config.get("SMTP_PASS"):
            saved.append("SMTP password saved")
        if config.get("GROQ_API_KEY"):
            saved.append("Groq API key saved")
        st.caption(" | ".join(saved) if saved else "No secrets saved yet.")

        col_save, col_start = st.columns(2)
        save_only = col_save.form_submit_button("Save settings", use_container_width=True)
        save_start = col_start.form_submit_button("Save and start", type="primary", use_container_width=True)

    if save_only or save_start:
        payload = {
            "email": email,
            "imap_host": imap_host,
            "smtp_host": smtp_host,
            "smtp_port": smtp_port,
            "imap_pass": imap_pass,
            "smtp_pass": smtp_pass,
            "groq_api_key": groq_api_key,
            "groq_model": groq_model,
            "poll_interval_seconds": str(poll_interval),
            "auto_dispatch": auto_dispatch,
        }
        write_config(merge_config(payload))
        append_log("config", "Settings saved from Streamlit.")
        st.success("Settings saved.")
        if save_start:
            started = get_agent_service().start()
            if started is None:
                st.warning("Setup is still incomplete, so the service was not started.")
            elif started:
                st.success("Background agent started.")
            else:
                st.info("Background agent is already running.")
        time.sleep(0.5)
        st.rerun()


def action_button(label, action, kind="secondary", confirm=False):
    if st.button(label, type=kind, use_container_width=True):
        if confirm:
            st.session_state.confirm_dispatch = True
        else:
            with action_spinner(f"Running {label.lower()}..."):
                result = handle_action(action)
            st.session_state.last_result = result
            st.rerun()


def render_dashboard():
    status = get_status()
    config = status["config"]
    st.markdown("## Automail Agent Console")
    st.caption("Single Streamlit interface for setup, background monitoring, manual runs, drafts, and logs.")
    render_status_cards(status)

    left, right = st.columns([1.05, 0.95])
    with left:
        render_configuration(config)
        st.subheader("Platform Health")
        stats = status["stats"] or {}
        render_health_grid(stats or {"Emails Processed": 0}, "No processing statistics yet.")
        render_health_grid(status["counts"], "No storage counters yet.")

        st.subheader("Recent Threads")
        if status["threads"]:
            st.dataframe(pd.DataFrame(status["threads"]), use_container_width=True, hide_index=True)
        else:
            st.info("Thread memory will appear here after the first processing run.")

    with right:
        st.subheader("Service Controls")
        c1, c2 = st.columns(2)
        if c1.button("Start agent", type="primary", use_container_width=True):
            started = get_agent_service().start()
            if started is None:
                st.warning("Complete setup before starting the agent.")
            elif started:
                st.success("Background agent started.")
            else:
                st.info("Background agent is already running.")
            time.sleep(0.5)
            st.rerun()
        if c2.button("Stop agent", use_container_width=True):
            stopped = get_agent_service().stop()
            st.info("Stop requested." if stopped else "Agent is already stopped.")
            time.sleep(0.5)
            st.rerun()

        a1, a2, a3 = st.columns(3)
        with a1:
            action_button("Run once", "run_now")
        with a2:
            action_button("Verify", "verify")
        with a3:
            action_button("Reconcile", "reconcile")

        if st.button("Dispatch ready drafts", use_container_width=True):
            st.session_state.confirm_dispatch = True
        if st.session_state.get("confirm_dispatch"):
            st.warning("Dispatch will send ready drafts through SMTP.")
            confirm_col, cancel_col = st.columns(2)
            if confirm_col.button("Confirm dispatch", type="primary", use_container_width=True):
                with action_spinner("Dispatching ready drafts..."):
                    st.session_state.last_result = handle_action("dispatch")
                st.session_state.confirm_dispatch = False
                st.rerun()
            if cancel_col.button("Cancel", use_container_width=True):
                st.session_state.confirm_dispatch = False
                st.rerun()

        if st.session_state.get("last_result"):
            result = st.session_state.last_result
            (st.success if result.get("ok") else st.error)("Last action completed." if result.get("ok") else "Last action failed.")
            st.code(result.get("output") or "No output.", language="text")

        st.subheader("Draft Queue")
        if status["drafts"]:
            st.dataframe(pd.DataFrame(status["drafts"]), use_container_width=True, hide_index=True)
        else:
            st.info("No drafts are waiting right now.")

        st.subheader("Activity Log")
        st.code(status["log_tail"] or "No activity yet.", language="text")


def main():
    st.set_page_config(page_title="Automail Agent", page_icon="AA", layout="wide")
    ensure_storage()
    if "page" not in st.session_state:
        st.session_state.page = "landing"
    if "theme" not in st.session_state:
        st.session_state.theme = "Day"
    if not st.session_state.get("launch_query_consumed"):
        requested_page = st.query_params.get("page")
        if requested_page == "home":
            st.session_state.page = "landing"
        elif requested_page == "app":
            st.session_state.page = "app"
        elif requested_page == "demo":
            st.session_state.page = "demo"
        elif requested_page == "about":
            st.session_state.page = "about"
        st.session_state.launch_query_consumed = True

    inject_css(st.session_state.theme)
    render_top_nav()

    st.sidebar.markdown("### Run Command")
    st.sidebar.code("streamlit run streamlit_dashboard.py --server.address 0.0.0.0 --server.port 8501", language="powershell")

    if st.session_state.page == "landing":
        render_landing()
    elif st.session_state.page == "demo":
        render_demo()
    elif st.session_state.page == "app":
        render_dashboard()
    else:
        render_about_project()


if __name__ == "__main__":
    main()
