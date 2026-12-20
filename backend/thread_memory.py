import os
import json
import re
from datetime import datetime, timezone
from .ledger_manager import LedgerManager

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
EMAIL_LOG_DIR = os.path.join("storage", "new_email_logs")
THREAD_OUTPUT_DIR = os.path.join("storage", "context_memory")
THREAD_MAP_FILE = os.path.join("storage", "thread_map.json")
os.makedirs(THREAD_OUTPUT_DIR, exist_ok=True)

ledger = LedgerManager()

if os.path.exists(THREAD_MAP_FILE):
    with open(THREAD_MAP_FILE, "r", encoding="utf-8") as f:
        THREAD_MAP = json.load(f)
else:
    THREAD_MAP = {}


# ─────────────────────────────────────────────
# Normalize ID field (remove < >)
# ─────────────────────────────────────────────
def normalize_id(field):
    if isinstance(field, list):
        field = field[0] if field else None
    if field:
        field = field.strip("<>").strip()
    return field


# ─────────────────────────────────────────────
# Load all emails — skip already thread-processed ones
# ─────────────────────────────────────────────
def load_emails():
    """Load only emails that haven't been thread-processed yet."""
    emails = []
    for filename in os.listdir(EMAIL_LOG_DIR):
        if not filename.endswith(".json"):
            continue
        filepath = os.path.join(EMAIL_LOG_DIR, filename)
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except json.JSONDecodeError:
            print(f"[✗] Invalid JSON in file: {filename}")
            continue

        message_id = normalize_id(data.get("message_id"))

        # This guard now works because process_email() correctly logs the stage below
        if ledger.has_completed_stage(message_id, "thread_build"):
            continue

        if not data.get("thread_safe"):
            continue

        data["message_id"] = message_id
        data["in_reply_to"] = normalize_id(data.get("in_reply_to"))
        emails.append(data)
    return emails


# ─────────────────────────────────────────────
# Clean references
# ─────────────────────────────────────────────
def clean_references(refs):
    if not refs:
        return []
    if isinstance(refs, str):
        return [ref.strip() for ref in re.findall(r"<([^>]+)>", refs)]
    cleaned = []
    for r in refs:
        if isinstance(r, str):
            cleaned += [ref.strip() for ref in re.findall(r"<([^>]+)>", r)]
        elif isinstance(r, list):
            cleaned += [normalize_id(x) for x in r if x]
    return cleaned


# ─────────────────────────────────────────────
# Parse ISO date safely
# ─────────────────────────────────────────────
def parse_date(d):
    if not d:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(d)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


# ─────────────────────────────────────────────
# Build conversation context from thread
# ─────────────────────────────────────────────
def build_conversation_context(messages):
    if not messages:
        return ""

    sorted_messages = sorted(messages, key=lambda x: parse_date(x.get("date")))
    context_parts = []

    for i, msg in enumerate(sorted_messages, 1):
        sender = msg.get("from", "Unknown")
        date = msg.get("date", "")
        subject = msg.get("subject", "No Subject")
        body = msg.get("body_plain", "").strip()

        if not body and msg.get("body_html"):
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(msg.get("body_html", ""), "html.parser")
            body = soup.get_text(separator="\n", strip=True)

        is_auto = " [AUTO-REPLY]" if msg.get("auto_generated") else ""

        context_parts.append(f"""
--- Message #{i}{is_auto} ---
From: {sender}
Date: {date}
Subject: {subject}

{body[:1000]}
{"..." if len(body) > 1000 else ""}
""")

    return "\n".join(context_parts)


# ─────────────────────────────────────────────
# Check if thread needs reply
# ─────────────────────────────────────────────
def check_if_needs_reply(messages, my_email="abhi.official2914@gmail.com"):
    if not messages:
        return False

    sorted_msgs = sorted(messages, key=lambda x: parse_date(x.get("date")))
    last_msg = sorted_msgs[-1]

    last_from = last_msg.get("from", "")
    is_auto = last_msg.get("auto_generated", False)

    if is_auto:
        return False
    if my_email.lower() in last_from.lower():
        return False

    return True


# ─────────────────────────────────────────────
# Find thread root intelligently
# ─────────────────────────────────────────────
def find_thread_root(email, existing_threads):
    msg_id = normalize_id(email.get("message_id"))
    in_reply_to = normalize_id(email.get("in_reply_to"))
    references = clean_references(email.get("references"))
    subject = email.get("subject", "").lower().replace("re:", "").replace("fwd:", "").strip()

    if in_reply_to and in_reply_to in THREAD_MAP:
        return in_reply_to

    for ref in references:
        if ref and ref in THREAD_MAP:
            return ref

    for thread_root, thread_data in existing_threads.items():
        thread_subject = thread_data.get("subject", "").lower().replace("re:", "").replace("fwd:", "").strip()
        if subject and thread_subject and subject == thread_subject:
            thread_participants = set(thread_data.get("participants", []))
            email_sender = email.get("from")
            if email_sender in thread_participants:
                return thread_root

    return msg_id


# ─────────────────────────────────────────────
# Load existing threads
# ─────────────────────────────────────────────
def load_existing_threads():
    threads = {}
    for filename in os.listdir(THREAD_OUTPUT_DIR):
        if not filename.endswith("_memory.json"):
            continue
        filepath = os.path.join(THREAD_OUTPUT_DIR, filename)
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                thread_data = json.load(f)
                thread_root = thread_data.get("thread_root")
                if thread_root:
                    threads[thread_root] = thread_data
        except Exception as e:
            print(f"[✗] Failed to load thread {filename}: {e}")
    return threads


# ─────────────────────────────────────────────
# Process email into thread
# ─────────────────────────────────────────────
def process_email(email, existing_threads):
    global THREAD_MAP

    msg_id = normalize_id(email.get("message_id"))
    in_reply_to = normalize_id(email.get("in_reply_to"))
    references = clean_references(email.get("references"))

    thread_root = find_thread_root(email, existing_threads)

    if thread_root not in THREAD_MAP:
        THREAD_MAP[thread_root] = email.get("uid") or f"thread_{hash(thread_root)}"
    uid = THREAD_MAP[thread_root]

    thread_file = os.path.join(THREAD_OUTPUT_DIR, f"thread_{uid}_memory.json")

    if os.path.exists(thread_file):
        with open(thread_file, "r", encoding="utf-8") as f:
            thread_data = json.load(f)
            existing_messages = thread_data.get("messages", [])
            participants = set(thread_data.get("participants", []))
    else:
        existing_messages = []
        participants = set()

    existing_ids = {m["message_id"] for m in existing_messages}
    if msg_id in existing_ids:
        print(f"[↺] Message {msg_id} already in thread {uid}")
        # FIX: Still log the stage even if message was a duplicate so the guard works
        ledger.log_bulk_action("thread_build", [msg_id])
        return uid

    sender = email.get("from")
    recipients = email.get("to", [])
    if isinstance(recipients, str):
        recipients = [recipients]

    participants.add(sender)
    participants.update(recipients)

    cc_recipients = email.get("cc", [])
    if isinstance(cc_recipients, str):
        cc_recipients = [cc_recipients]
    participants.update(cc_recipients)

    new_msg = {
        "uid": email.get("uid"),
        "message_id": msg_id,
        "from": sender,
        "to": recipients,
        "cc": email.get("cc", []),
        "subject": email.get("subject"),
        "date": email.get("date"),
        "body_plain": email.get("body_plain", ""),
        "body_html": email.get("body_html", ""),
        "in_reply_to": in_reply_to,
        "references": references,
        "attachments": email.get("attachments", []),
        "auto_generated": email.get("auto_generated", False),
        "brand_node": email.get("brand_node"),
        "area_of_interest": email.get("area_of_interest")
    }
    existing_messages.append(new_msg)
    existing_messages.sort(key=lambda x: parse_date(x.get("date")))

    conversation_context = build_conversation_context(existing_messages)

    thread_subject = None
    for msg in existing_messages:
        if not msg.get("auto_generated"):
            thread_subject = msg.get("subject")
            break

    needs_reply = check_if_needs_reply(existing_messages)

    thread_object = {
        "thread_root": thread_root,
        "uid": uid,
        "subject": thread_subject or email.get("subject"),
        "message_count": len(existing_messages),
        "messages": existing_messages,
        "participants": list(participants),
        "conversation_context": conversation_context,
        "last_updated": datetime.utcnow().isoformat(),
        "needs_reply": needs_reply
    }

    with open(thread_file, "w", encoding="utf-8") as f:
        json.dump(thread_object, f, indent=2)

    with open(THREAD_MAP_FILE, "w", encoding="utf-8") as f:
        json.dump(THREAD_MAP, f, indent=2)

    all_msg_ids = [m["message_id"] for m in existing_messages]
    ledger.associate_thread(thread_root, all_msg_ids)

    if needs_reply:
        print(f"[🔄] Thread {uid} needs reply - clearing old reply statuses")
        status_keys_to_delete = []
        for status_uid, status_data in ledger.ledger.get("reply_status", {}).items():
            is_pending = status_data.get("status") == "generated" and not status_data.get("dispatched_at")
            if status_data.get("thread_root") == thread_root and is_pending:
                status_keys_to_delete.append(status_uid)

        for key in status_keys_to_delete:
            print(f"    → Clearing reply_status[{key}]")
            del ledger.ledger["reply_status"][key]

        if status_keys_to_delete:
            ledger._save_ledger()

    # FIX: Log thread_build stage AFTER successful processing so load_emails() guard works
    ledger.log_bulk_action("thread_build", [msg_id])

    print(f"[✓] Processed {msg_id} → thread {uid} ({len(existing_messages)} msgs) — needs_reply: {needs_reply}")
    return uid


# ─────────────────────────────────────────────
# Entrypoint
# ─────────────────────────────────────────────
def build_thread_memory():
    emails = load_emails()
    if not emails:
        print("[!] No new emails to process for thread building.")
        return

    existing_threads = load_existing_threads()
    print(f"[📚] Loaded {len(existing_threads)} existing threads")

    for email in emails:
        process_email(email, existing_threads)

    print(f"[✓] All emails processed. Thread map has {len(THREAD_MAP)} threads.")


if __name__ == "__main__":
    build_thread_memory()
