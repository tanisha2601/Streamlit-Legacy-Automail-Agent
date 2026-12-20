import os
import json
import re
import time
import random
from typing import Literal, Optional
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from pydantic import BaseModel, Field
import warnings
from pydantic.json_schema import PydanticJsonSchemaWarning
from pathlib import Path
import httpx
from .ledger_manager import LedgerManager
from groq import Groq

warnings.filterwarnings("ignore", category=PydanticJsonSchemaWarning)
load_dotenv()

# ─────────────────────────────────────────────
# CONFIGURATION
# ─────────────────────────────────────────────
EMAIL_LOG_DIR = os.path.join("storage", "new_email_logs")
ROUTING_LOG   = os.path.join("storage", "routing_results.json")
THREAD_MEMORY_DIR = Path("storage/context_memory")

# Groq free tier model — fast, capable, no daily limit
GROQ_MODEL   = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

# Rate limiting — Groq free tier: 30 RPM, so 2s gap is plenty
MIN_REQUEST_GAP  = float(os.getenv("MIN_REQUEST_GAP_SECONDS", "2"))
MAX_RETRIES      = int(os.getenv("LLM_MAX_RETRIES", "5"))
RETRY_BASE_DELAY = float(os.getenv("LLM_RETRY_BASE_DELAY", "10"))

# Ignore broken system proxy settings for direct API calls.
client = Groq(
    api_key=GROQ_API_KEY,
    http_client=httpx.Client(trust_env=False),
)

ledger = LedgerManager()
_last_llm_call_time: float = 0.0


# ─────────────────────────────────────────────
# CORE: rate-limit-aware Groq caller
# ─────────────────────────────────────────────
def call_groq(prompt: str, temperature: float = 0.0) -> str:
    """
    Call Groq API with throttle + exponential backoff retry.
    Groq free tier: 30 RPM, 14400 RPD — very generous.
    """
    global _last_llm_call_time

    for attempt in range(1, MAX_RETRIES + 1):
        # Throttle
        now     = time.monotonic()
        elapsed = now - _last_llm_call_time
        if elapsed < MIN_REQUEST_GAP:
            wait = MIN_REQUEST_GAP - elapsed
            print(f"[⏳] Throttle: waiting {wait:.1f}s...")
            time.sleep(wait)

        try:
            _last_llm_call_time = time.monotonic()
            response = client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=temperature,
                max_tokens=1024,
            )
            return response.choices[0].message.content

        except Exception as e:
            err      = str(e)
            is_limit = "429" in err or "rate" in err.lower() or "limit" in err.lower()

            if is_limit and attempt < MAX_RETRIES:
                wait = RETRY_BASE_DELAY * (2 ** (attempt - 1)) + random.uniform(1, 4)
                print(f"[⚠️] Rate limit (attempt {attempt}/{MAX_RETRIES}) — waiting {wait:.0f}s...")
                time.sleep(wait)
                continue
            else:
                raise

    raise RuntimeError(f"Groq call failed after {MAX_RETRIES} retries")


# ─────────────────────────────────────────────
# UTILITIES
# ─────────────────────────────────────────────
def normalize_id(value):
    if isinstance(value, list) and len(value) == 1:
        return str(value[0])
    elif isinstance(value, (list, tuple)):
        return "_".join(map(str, value))
    elif value is None:
        return None
    return str(value)


def strip_json_fences(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def extract_text_from_html(html_content):
    if not html_content:
        return ""
    soup = BeautifulSoup(html_content, "html.parser")
    return soup.get_text(separator=" ", strip=True)


# ─────────────────────────────────────────────
# LOAD THREAD HISTORY
# ─────────────────────────────────────────────
def load_thread_history(email):
    msg_id      = normalize_id(email.get("message_id"))
    in_reply_to = normalize_id(email.get("in_reply_to"))
    references  = email.get("references", [])

    if not THREAD_MEMORY_DIR.exists():
        return ""

    ids = set()
    if msg_id:       ids.add(msg_id)
    if in_reply_to:  ids.add(in_reply_to)

    if isinstance(references, list):
        for r in references:
            r = normalize_id(r)
            if r: ids.add(r)
    elif isinstance(references, str):
        for r in references.split():
            r = normalize_id(r)
            if r: ids.add(r)

    ids = {i.strip("<>").strip() for i in ids if i}

    sender = str(email.get("from", "")).lower()
    sender_fallback = ""

    for file in THREAD_MEMORY_DIR.glob("thread_*_memory.json"):
        try:
            with open(file, "r", encoding="utf-8") as f:
                data = json.load(f)
            messages = data.get("messages", [])
            past = []
            thread_matches = False
            sender_matches = bool(sender) and any(sender == str(p).lower() for p in data.get("participants", []))
            for msg in messages:
                mid = (normalize_id(msg.get("message_id", "")) or "").strip("<>").strip()
                irt = (normalize_id(msg.get("in_reply_to", "")) or "").strip("<>").strip()
                if mid in ids or irt in ids:
                    thread_matches = True
                    body = msg.get("body_plain", "")[:300]
                    if not body.strip() and msg.get("body_html"):
                        body = BeautifulSoup(msg["body_html"], "html.parser").get_text()[:300]
                    past.append(f"[{msg.get('from','Unknown')}]: {body}")
            if thread_matches:
                if data.get("conversation_context"):
                    return data["conversation_context"][:3000]
                return "\n\n".join(past[-5:])
            if sender_matches and data.get("conversation_context") and not sender_fallback:
                sender_fallback = data["conversation_context"][:2000]
        except Exception as e:
            print(f"[!] Error loading thread history: {e}")

    return sender_fallback


# ─────────────────────────────────────────────
# ROUTE A SINGLE EMAIL
# ─────────────────────────────────────────────
def route_email_llm(email, thread_context=""):
    subject = email.get("subject", "")
    plain   = email.get("body_plain", "")[:1000]
    html    = extract_text_from_html(email.get("body_html", ""))[:500]
    sender  = email.get("from", "")

    prompt = f"""You are an intelligent email routing assistant for Abhishek Yadav.

Thread Context (previous messages):
{thread_context[:2000] or "(No previous context)"}

Current Email:
From: {sender}
Subject: {subject}
Body: {plain}
HTML: {html}

Decide: should Abhishek reply to this email?

SKIP if: promotional, spam, newsletter, automated notification, or sender closed
the conversation with phrases like "thank you", "talk soon", "no further questions".

REPLY if: personal or professional message needing a response, contains a question
or request, job or collaboration opportunity, scheduling or follow-up email.

If replying, pick tone: "friendly" | "professional" | "formal" | "enthusiastic"

Respond ONLY with raw JSON, no markdown fences, no explanation:
{{
  "routing_action": "reply" or "skip",
  "routing_reason": "one line reason",
  "detected_tone": "friendly/professional/formal/enthusiastic or null",
  "reply_to_override": null
}}"""

    try:
        raw    = call_groq(prompt, temperature=0.0)
        result = json.loads(strip_json_fences(raw))
    except json.JSONDecodeError:
        print(f"[!] JSON parse failed, raw: {raw[:200]}")
        result = {}
    except Exception as e:
        print(f"[✗] Routing call failed: {e}")
        return {
            "uid": email.get("uid", "unknown"),
            "action": "cross_check", "reason": str(e),
            "detected_tone": None, "reply_to_override": None,
            "has_thread_context": False,
        }

    return {
        "uid":                email.get("uid", "unknown"),
        "thread_root":        normalize_id(email.get("message_id")),
        "action":             result.get("routing_action"),
        "reason":             result.get("routing_reason"),
        "detected_tone":      result.get("detected_tone"),
        "reply_to_override":  result.get("reply_to_override"),
        "has_thread_context": bool(thread_context),
    }


# ─────────────────────────────────────────────
# ENTRYPOINT
# ─────────────────────────────────────────────
def route_emails_with_llm():
    results = []
    if not os.path.exists(EMAIL_LOG_DIR):
        print("[!] No email logs found.")
        return results

    files = [f for f in os.listdir(EMAIL_LOG_DIR) if f.endswith(".json")]

    print(f"\n{'='*50}")
    print(f"🔀 Routing {len(files)} email(s) — model: {GROQ_MODEL}")
    print(f"   Gap: {MIN_REQUEST_GAP}s | Max retries: {MAX_RETRIES}")
    print(f"{'='*50}\n")

    for file in files:
        try:
            path = os.path.join(EMAIL_LOG_DIR, file)
            with open(path, "r", encoding="utf-8") as f:
                email = json.load(f)

            email.setdefault("message_id", email.get("uid"))
            email.setdefault("in_reply_to", None)
            email.setdefault("references", [])

            message_id = normalize_id(email.get("message_id"))

            if ledger.has_completed_stage(message_id, "route"):
                print(f"[↺] Already routed: {message_id}")
                continue

            thread_context = load_thread_history(email)
            result         = route_email_llm(email, thread_context)

            with open(path, "w", encoding="utf-8") as f:
                json.dump(email, f, indent=2)

            results.append(result)
            ledger.log_bulk_action("route", [message_id])

            indicator = "🧵" if result.get("has_thread_context") else "📧"
            action    = (result["action"] or "UNKNOWN").upper()
            print(f"{indicator} [{result['uid']}] → {action}")
            print(f"   Tone:   {result['detected_tone']}")
            print(f"   Reason: {result['reason']}")
            print()

        except Exception as e:
            print(f"[✗] Failed to process {file}: {e}")
            import traceback; traceback.print_exc()

    with open(ROUTING_LOG, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)

    print(f"[✓] Routing complete — {len(results)} email(s) routed\n")
    return results


if __name__ == "__main__":
    route_emails_with_llm()
