import os
import json
import re
import time
import random
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from dateutil import parser as dateutil_parser
import httpx
from .ledger_manager import LedgerManager
from groq import Groq

load_dotenv()

THREADS_DIR     = os.path.join("storage", "context_memory")
OUTPUT_DIR      = os.path.join("storage", "outbox_drafts")
THREAD_MAP_FILE = os.path.join("storage", "thread_map.json")
os.makedirs(OUTPUT_DIR, exist_ok=True)

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL   = os.getenv("GROQ_MODEL", "llama-3.1-8b-instant")

# Groq free tier: 30 RPM — 2s gap is more than enough
MIN_REQUEST_GAP  = float(os.getenv("MIN_REQUEST_GAP_SECONDS", "2"))
MAX_RETRIES      = int(os.getenv("LLM_MAX_RETRIES", "5"))
RETRY_BASE_DELAY = float(os.getenv("LLM_RETRY_BASE_DELAY", "10"))

client = Groq(
    api_key=GROQ_API_KEY,
    http_client=httpx.Client(trust_env=False),
)
ledger = LedgerManager()

if os.path.exists(THREAD_MAP_FILE):
    with open(THREAD_MAP_FILE, "r", encoding="utf-8") as f:
        THREAD_MAP = json.load(f)
else:
    THREAD_MAP = {}

_last_llm_call_time: float = 0.0


# ─────────────────────────────────────────────
# CORE: rate-limit-aware Groq caller
# ─────────────────────────────────────────────
def call_groq(prompt: str, temperature: float = 0.3) -> str:
    """
    Call Groq with throttle + retry.
    Groq free tier: 30 RPM, 14400 RPD — virtually unlimited for this project.
    """
    global _last_llm_call_time

    for attempt in range(1, MAX_RETRIES + 1):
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
                max_tokens=2048,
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
# HELPERS
# ─────────────────────────────────────────────
def extract_email_from_text(text):
    if not text:
        return None
    match = re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text)
    return match.group(0) if match else None


def normalize_message_id(value):
    if isinstance(value, list):
        value = value[0] if value else ""
    value = str(value or "").strip().strip("<>").strip()
    return value


def safe_filename_id(value):
    value = normalize_message_id(value)
    return re.sub(r'[<>:"/\\|?*\s]+', "_", value).strip("_") or "unknown"


def reply_uid_for_message(thread_uid, message):
    return safe_filename_id(message.get("message_id") or message.get("uid") or thread_uid)


def strip_quoted_reply(text):
    if not text:
        return ""
    markers = [
        r"\nOn .+ wrote:\s*",
        r"\n>+ .+",
        r"\nFrom:\s*.+",
        r"\nSent:\s*.+",
    ]
    clean = text
    for marker in markers:
        parts = re.split(marker, clean, maxsplit=1, flags=re.IGNORECASE | re.DOTALL)
        clean = parts[0]
    lines = [line for line in clean.splitlines() if not line.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def message_text(message):
    body = message.get("body_plain", "").strip()
    if not body and message.get("body_html"):
        body = BeautifulSoup(message.get("body_html", ""), "html.parser").get_text("\n").strip()
    return strip_quoted_reply(body)


def extract_known_facts(messages, my_email="abhi.official2914@gmail.com"):
    facts = []
    seen = set()
    for msg in messages:
        if msg.get("auto_generated") or my_email.lower() in msg.get("from", "").lower():
            continue
        text = message_text(msg)
        roll_match = re.search(r"\broll\s*(?:number|no\.?|num)?\s*(?:was|is|:)?\s*([0-9]{2,})\b", text, re.IGNORECASE)
        if roll_match:
            fact = f"The sender said their roll number is {roll_match.group(1)}."
            if fact not in seen:
                facts.append(fact)
                seen.add(fact)
        class_match = re.search(r"\bclass\s*(?:was|is|:)?\s*(\d{1,2}(?:st|nd|rd|th)?)\b", text, re.IGNORECASE)
        if class_match:
            fact = f"The sender said they were in class {class_match.group(1)}."
            if fact not in seen:
                facts.append(fact)
                seen.add(fact)
    return "\n".join(f"- {fact}" for fact in facts) or "- No verified facts found in the saved conversation."


def greeting_instruction(recipient):
    raw_local = (recipient or "").split("@", 1)[0]
    local = raw_local
    local = re.sub(r"[^A-Za-z]+", " ", local).strip()
    if local and not re.search(r"\d", raw_local) and len(local.split()) <= 2:
        return f"If you use a greeting, address the sender only as {local.title()}."
    return "If you use a greeting, use a neutral greeting like 'Hi' or 'Hello'. Do not invent a name."


def resolve_recipient(last_message, routing_entry, my_email="abhi.official2914@gmail.com"):
    if routing_entry.get("reply_to_override"):
        return routing_entry["reply_to_override"]
    sender     = last_message.get("from", "")
    body_plain = last_message.get("body_plain", "")
    body_html  = last_message.get("body_html", "")
    if my_email.lower() in sender.lower():
        print(f"[⚠] Last message from me — skipping")
        return None
    if "noreply" in sender.lower() or "no-reply" in sender.lower():
        contact = extract_email_from_text(body_plain) or extract_email_from_text(body_html)
        if contact:
            return contact
        print(f"[✗] noreply with no contact — skipping")
        return None
    return sender


def convert_to_utc(date_str):
    if not date_str:
        return 0
    try:
        dt = dateutil_parser.parse(str(date_str))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except Exception:
        return 0


def draft_exists_for_uid(uid):
    return os.path.exists(os.path.join(OUTPUT_DIR, f"reply_{uid}.json"))


# ─────────────────────────────────────────────
# SCAN THREADS
# ─────────────────────────────────────────────
def scan_and_generate_for_all_threads():
    if not os.path.exists(THREADS_DIR):
        print("[!] No threads directory.")
        return []

    reconcile_summary = ledger.reconcile_reply_status(OUTPUT_DIR, os.path.join("storage", "sent_archive"))
    if reconcile_summary["marked_dispatched"] or reconcile_summary["cleared_missing"]:
        print(
            "[↻] Reconciled reply ledger: "
            f"{len(reconcile_summary['marked_dispatched'])} archived, "
            f"{len(reconcile_summary['cleared_missing'])} missing"
        )

    threads_to_reply = []

    for filename in os.listdir(THREADS_DIR):
        if not filename.endswith("_memory.json"):
            continue
        thread_path = os.path.join(THREADS_DIR, filename)
        try:
            with open(thread_path, "r", encoding="utf-8") as f:
                thread_data = json.load(f)

            thread_uid  = thread_data.get("uid")
            needs_reply = thread_data.get("needs_reply", False)
            if not needs_reply:
                continue

            messages = thread_data.get("messages", [])
            if not messages:
                continue

            ordered_msgs = sorted(messages, key=lambda x: x.get("date", ""))
            last_msg = ordered_msgs[-1]
            if last_msg.get("auto_generated") or "abhi.official2914@gmail.com" in last_msg.get("from", ""):
                print(f"[↩] Thread {thread_uid} — last message is from us, skipping")
                continue

            reply_uid = reply_uid_for_message(thread_uid, last_msg)

            # Skip if pending reply already exists
            pending = {str(p) for p in ledger.get_pending_replies()}
            if str(reply_uid) in pending:
                if draft_exists_for_uid(reply_uid):
                    print(f"[↩] Message {reply_uid} — pending reply exists, skipping")
                    continue
                if ledger.clear_reply_status(reply_uid):
                    print(f"[↻] Message {reply_uid} — cleared stale pending reply with no draft")

            # Skip if our last reply is newer than last human message
            last_auto  = next((m.get("date") for m in reversed(ordered_msgs) if m.get("auto_generated")), None)
            last_human = next((m.get("date") for m in reversed(ordered_msgs) if not m.get("auto_generated")), None)
            auto_utc   = convert_to_utc(last_auto)
            human_utc  = convert_to_utc(last_human)
            if auto_utc != 0 and auto_utc >= human_utc:
                print(f"[↩] Thread {thread_uid} — our reply is latest, skipping")
                continue

            threads_to_reply.append((thread_uid, thread_path, {
                "uid": reply_uid, "thread_uid": thread_uid, "action": "reply",
                "detected_tone": "professional",
            }))
            print(f"[🎯] Thread {thread_uid} NEEDS REPLY — queued for message {reply_uid}")

        except Exception as e:
            print(f"[!] Error scanning {filename}: {e}")

    return threads_to_reply


# ─────────────────────────────────────────────
# GENERATE REPLY
# ─────────────────────────────────────────────
def generate_reply_for_thread(thread_path, thread_uid, routing_entry):
    try:
        with open(thread_path, "r", encoding="utf-8") as f:
            thread = json.load(f)
    except Exception as e:
        print(f"[✗] Failed to load thread {thread_uid}: {e}")
        return False

    try:
        all_messages = thread.get("messages", [])
        if not all_messages:
            return False

        # Build conversation history — capped at 4000 chars
        ordered_msgs = sorted(all_messages, key=lambda x: x.get("date", ""))
        known_facts = extract_known_facts(ordered_msgs)
        raw_history = "\n\n".join(
            f"{m.get('from','Unknown')} ({m.get('date','')}):\n{body}"
            for m in ordered_msgs
            for body in [message_text(m)]
            if body
        )

        MAX_HISTORY = 8000
        if len(raw_history) > MAX_HISTORY:
            raw_history = "...[earlier messages trimmed]...\n\n" + raw_history[-MAX_HISTORY:]
            print(f"[✂] History trimmed to {MAX_HISTORY} chars")

        last_message = ordered_msgs[-1]
        if last_message.get("auto_generated"):
            print(f"[↺] Last message is auto-generated — skipping")
            return False

        reply_subject = last_message.get("subject", "No Subject")
        if not reply_subject.lower().startswith("re:"):
            reply_subject = f"Re: {reply_subject}"

        in_reply_to = last_message.get("message_id")
        recipient   = resolve_recipient(last_message, routing_entry)
        reply_uid   = routing_entry.get("uid") or reply_uid_for_message(thread_uid, last_message)

        if not recipient:
            thread["needs_reply"] = False
            with open(thread_path, "w", encoding="utf-8") as f:
                json.dump(thread, f, indent=2)
            return False

        prompt = f"""You are Abhishek Yadav's personal AI email assistant replying to an email thread.

INSTRUCTIONS:
- Read the full conversation below carefully
- Write a reply ONLY to the latest message
- Be natural, professional, and human — not robotic
- Do NOT fabricate any information not in the conversation
- Use the verified facts when they answer the latest question
- If the latest message asks for a roll number and a verified roll number is listed, answer with that roll number directly
- Do NOT claim you checked records, photos, databases, or memories unless that is explicitly in the conversation
- {greeting_instruction(recipient)}
- Output ONLY valid HTML inside <html><body>...</body></html> tags
- No markdown, no backticks, no code fences in output
- Do NOT add any sign-off, signature, or closing like "Best regards" — it will be added automatically

Subject: {reply_subject}

Verified Facts From This Conversation:
{known_facts}

Conversation History:
{raw_history}

Write the reply now:"""

        reply_html = call_groq(prompt, temperature=0.3).strip()

        # Clean up any markdown fences Groq might add
        reply_html = re.sub(r"^```(?:html)?\s*", "", reply_html)
        reply_html = re.sub(r"\s*```$", "", reply_html).strip()

        # Remove any signature the model wrote anyway (all common variations)
        reply_html = re.sub(
            r'best regards[\s,]*<br\s*/?>\s*abhishek\s*yadav',
            '', reply_html, flags=re.IGNORECASE
        ).strip()
        reply_html = re.sub(
            r'best regards[\s,\n]*abhishek\s*yadav',
            '', reply_html, flags=re.IGNORECASE
        ).strip()

        # Add exactly one clean signature
        SIGNATURE = "<br><br>Best regards,<br>Abhishek Yadav"
        if not reply_html.startswith("<html"):
            reply_html = f"<html><body>{reply_html}{SIGNATURE}</body></html>"
        else:
            reply_html = reply_html.replace(
                "</body></html>",
                f"{SIGNATURE}</body></html>"
            )

        thread_root = thread.get("thread_root") or thread_uid
        thread["thread_root"] = thread_root
        THREAD_MAP[thread_root] = thread.get("uid") or thread_uid

        # Build References header from ALL messages
        all_references = []
        for msg in ordered_msgs:
            mid = msg.get("message_id")
            if mid:
                if not mid.startswith("<"): mid = f"<{mid}>"
                if not mid.endswith(">"):   mid = f"{mid}>"
                if mid not in all_references:
                    all_references.append(mid)
        references_str = " ".join(all_references)

        IST          = timezone(timedelta(hours=5, minutes=30))
        generated_at = datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S%z")

        reply = {
            "uid":             reply_uid,
            "thread_uid":      thread_uid,
            "to":              recipient,
            "reply_subject":   reply_subject,
            "reply_body_html": reply_html,
            "reply_headers": {
                "In-Reply-To": in_reply_to,
                "References":  references_str,
            },
            "source_thread_id":            thread_root,
            "conversation_message_count":  len(all_messages),
            "generated_at":                generated_at,
            "status":                      "ready_to_send",
            "model":                       GROQ_MODEL,
        }

        out_path = os.path.join(OUTPUT_DIR, f"reply_{reply_uid}.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(reply, f, indent=2)

        ledger.mark_reply_generated(reply_uid, thread_root)

        thread["needs_reply"]  = False
        thread["last_updated"] = generated_at

        with open(thread_path, "w", encoding="utf-8") as f:
            json.dump(thread, f, indent=2)
        with open(THREAD_MAP_FILE, "w", encoding="utf-8") as f:
            json.dump(THREAD_MAP, f, indent=2)

        print(f"[✓] Reply drafted: reply_{reply_uid}.json")
        print(f"    → To:      {recipient}")
        print(f"    → Subject: {reply_subject}")
        print(f"    → Thread:  {len(all_messages)} messages")
        print(f"    → Model:   {GROQ_MODEL}")
        return True

    except Exception as e:
        print(f"[✗] Failed to generate reply for thread {thread_uid}: {e}")
        import traceback; traceback.print_exc()
        return False


# ─────────────────────────────────────────────
# ENTRYPOINT
# ─────────────────────────────────────────────
def generate_all_replies():
    print(f"\n{'='*50}")
    print(f"📝 Scanning threads — model: {GROQ_MODEL}")
    print(f"   Gap: {MIN_REQUEST_GAP}s | Max retries: {MAX_RETRIES}")
    print(f"{'='*50}\n")

    threads = scan_and_generate_for_all_threads()
    if not threads:
        print("[!] No threads need replies.")
        return

    print(f"\n[🎯] {len(threads)} thread(s) to reply to\n")
    success = 0
    for thread_uid, thread_path, routing_entry in threads:
        try:
            if generate_reply_for_thread(thread_path, thread_uid, routing_entry):
                success += 1
        except Exception as e:
            print(f"[✗] Error on thread {thread_uid}: {e}")

    print(f"\n[✓] Done: {success}/{len(threads)} replies generated")
    print(f"    Output: {OUTPUT_DIR}\n")


if __name__ == "__main__":
    generate_all_replies()
