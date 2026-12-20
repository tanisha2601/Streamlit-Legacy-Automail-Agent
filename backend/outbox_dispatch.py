import os
import re
import json
import smtplib
from email.message import EmailMessage
from dotenv import load_dotenv
from datetime import datetime, timezone
from bs4 import BeautifulSoup
from .ledger_manager import LedgerManager
from .thread_memory import build_conversation_context

load_dotenv()

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", 587))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")
FROM_EMAIL = os.getenv("FROM_EMAIL")
DEFAULT_TO = os.getenv("DEFAULT_TO", "abhi.official2914@gmail.com")

REPLY_FROM_NAME = "Abhishek Yadav"
DRAFTS_DIR = os.path.join("storage", "outbox_drafts")
SENT_ARCHIVE_DIR = os.path.join("storage", "sent_archive")
THREADS_DIR = os.path.join("storage", "context_memory")
os.makedirs(SENT_ARCHIVE_DIR, exist_ok=True)

ledger = LedgerManager()


# ─────────────────────────────────────────────
# NORMALIZATION HELPERS
# ─────────────────────────────────────────────
def _flatten_list(value):
    """Flatten nested lists/tuples into a single list of strings."""
    result = []
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, (list, tuple)):
                result.extend(_flatten_list(item))
            else:
                if item is not None:
                    result.append(str(item))
    else:
        if value is not None:
            result.append(str(value))
    return result


def normalize_header_value(value, header_name=None, default=None):
    """Ensure header value is a string suitable for EmailMessage headers."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default if default is not None else ""

    if isinstance(value, (list, tuple)):
        flat = _flatten_list(value)
        if header_name and header_name.lower() == "references":
            tokens = []
            for item in flat:
                tokens.extend(item.split())
            return " ".join(tokens)
        else:
            clean = [s.strip() for s in flat if s.strip()]
            return ", ".join(clean)

    s = str(value)
    if header_name and header_name.lower() == "references":
        tokens = s.split()
        return " ".join(tokens)
    return s


# FIX: Extract bare email addresses from header strings like
# "John Doe <john@example.com>, jane@example.com"
# smtplib's to_addrs must contain only bare addresses — passing display names
# causes some SMTP servers to reject or misroute the message.
def extract_bare_emails(header_str: str) -> list[str]:
    """
    Parse a comma-separated To/Cc/Bcc header string and return only the
    bare email addresses (strips display names and angle brackets).
    """
    if not header_str:
        return []
    # Match anything inside <...> first, then fall back to bare addresses
    addresses = re.findall(r"<([^>]+)>|([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})", header_str)
    result = []
    for bracketed, bare in addresses:
        addr = (bracketed or bare).strip()
        if addr:
            result.append(addr)
    return result


# ─────────────────────────────────────────────
# DISPATCH SINGLE EMAIL
# ─────────────────────────────────────────────
def find_thread_memory_path(draft):
    thread_uid = draft.get("thread_uid") or draft.get("source_thread_id")
    candidates = []
    if thread_uid:
        candidates.append(os.path.join(THREADS_DIR, f"thread_{thread_uid}_memory.json"))

    source_thread_id = draft.get("source_thread_id")
    if source_thread_id:
        candidates.append(os.path.join(THREADS_DIR, f"thread_{source_thread_id}_memory.json"))

    for path in candidates:
        if os.path.exists(path):
            return path

    if source_thread_id and os.path.exists(THREADS_DIR):
        for file in os.listdir(THREADS_DIR):
            if not file.endswith("_memory.json"):
                continue
            path = os.path.join(THREADS_DIR, file)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("thread_root") == source_thread_id or data.get("uid") == thread_uid:
                    return path
            except Exception:
                continue
    return None


def append_dispatched_reply_to_memory(draft):
    thread_path = find_thread_memory_path(draft)
    if not thread_path:
        print(f"[!] Could not find thread memory for UID {draft.get('uid')} - sent email was not appended to memory")
        return

    try:
        with open(thread_path, "r", encoding="utf-8") as f:
            thread = json.load(f)

        reply_headers = draft.get("reply_headers", {}) or {}
        generated_at = draft.get("generated_at") or datetime.utcnow().isoformat()
        reply_html = draft.get("reply_body_html", "")
        new_msg = {
            "message_id": f"<auto-reply-{draft.get('uid')}-{datetime.utcnow().timestamp()}@subham.ai>",
            "from": FROM_EMAIL,
            "to": _flatten_list(draft.get("to")),
            "subject": draft.get("reply_subject"),
            "date": generated_at,
            "body_plain": BeautifulSoup(reply_html, "html.parser").get_text().strip(),
            "body_html": reply_html,
            "in_reply_to": reply_headers.get("In-Reply-To") or reply_headers.get("in_reply_to"),
            "references": str(reply_headers.get("References") or "").split(),
            "attachments": [],
            "auto_generated": True,
        }

        existing_ids = {m.get("message_id") for m in thread.get("messages", [])}
        if new_msg["message_id"] not in existing_ids:
            thread.setdefault("messages", []).append(new_msg)
        thread["message_count"] = len(thread.get("messages", []))
        participants = set(thread.get("participants", []))
        participants.update([FROM_EMAIL, *new_msg["to"]])
        thread["participants"] = list(participants)
        thread["needs_reply"] = False
        thread["last_updated"] = datetime.utcnow().isoformat()
        thread["conversation_context"] = build_conversation_context(thread.get("messages", []))

        with open(thread_path, "w", encoding="utf-8") as f:
            json.dump(thread, f, indent=2)
    except Exception as e:
        print(f"[!] Sent email could not be appended to thread memory: {e}")


def dispatch_email(draft):
    """Send email and archive draft."""
    try:
        uid = draft.get("uid")

        msg = EmailMessage()

        msg["Subject"] = draft.get("reply_subject", "(no subject)")
        msg["From"] = f"{REPLY_FROM_NAME} <{FROM_EMAIL}>"

        # To
        to_val = draft.get("to")
        to_str = normalize_header_value(to_val, header_name="to", default=DEFAULT_TO)
        msg["To"] = to_str

        # Cc (always include backup email)
        cc_from_draft = draft.get("cc")
        combined_cc = []
        if cc_from_draft:
            if isinstance(cc_from_draft, (list, tuple)):
                combined_cc.extend(_flatten_list(cc_from_draft))
            else:
                combined_cc.append(str(cc_from_draft))
        combined_cc.append("abhi.official2914@gmail.com")
        cc_str = normalize_header_value(combined_cc, header_name="cc")
        msg["Cc"] = cc_str

        if "bcc" in draft:
            msg["Bcc"] = normalize_header_value(draft.get("bcc"), header_name="bcc")

        # Threading headers
        reply_headers = draft.get("reply_headers", {}) or {}
        in_reply_to = (
            reply_headers.get("In-Reply-To")
            or reply_headers.get("in-reply-to")
            or reply_headers.get("in_reply_to")
        )
        if in_reply_to:
            msg["In-Reply-To"] = normalize_header_value(in_reply_to, header_name="In-Reply-To")

        references = reply_headers.get("References") or reply_headers.get("references")
        if references:
            msg["References"] = normalize_header_value(references, header_name="References")

        # Body
        html = draft.get("reply_body_html", "")
        msg.set_content("This email requires HTML support.")
        if html:
            msg.add_alternative(html, subtype="html")

        # FIX: Build SMTP recipient list from bare email addresses only.
        # Previously msg.get("To") returned "Name <addr>" strings which are
        # technically wrong for smtplib's to_addrs parameter.
        bcc_str = msg.get("Bcc", "")
        smtp_recipients = (
            extract_bare_emails(to_str)
            + extract_bare_emails(cc_str)
            + extract_bare_emails(bcc_str)
        )

        # Deduplicate while preserving order
        seen: set = set()
        recipients_unique = []
        for r in smtp_recipients:
            if r.lower() not in seen:
                seen.add(r.lower())
                recipients_unique.append(r)

        if not recipients_unique:
            print(f"[✗] No valid recipients found for UID {uid} — skipping dispatch")
            return False

        # Send
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg, from_addr=FROM_EMAIL, to_addrs=recipients_unique)

        # FIX: Mark as dispatched in ledger BEFORE archiving so a crash
        # between the two steps doesn't leave the email dispatchable again.
        ledger.mark_reply_dispatched(uid)
        append_dispatched_reply_to_memory(draft)

        # Archive
        archive_path = os.path.join(
            SENT_ARCHIVE_DIR,
            f"reply_{uid}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json"
        )
        draft["dispatched_at"] = datetime.utcnow().isoformat()
        draft["dispatched_to"] = recipients_unique
        with open(archive_path, "w", encoding="utf-8") as f:
            json.dump(draft, f, indent=2)

        print(f"[✓] Email sent for UID {uid}")
        print(f"    → To: {msg.get('To')}")
        print(f"    → Subject: {msg.get('Subject')}")
        print(f"    → Archived: {os.path.basename(archive_path)}")

        return True

    except Exception as e:
        print(f"[✗] Dispatch failed for UID {draft.get('uid', 'UNKNOWN')} → {e}")
        import traceback
        traceback.print_exc()
        return False


# ─────────────────────────────────────────────
# MAIN ENTRYPOINT
# ─────────────────────────────────────────────
def dispatch_outbox():
    """Dispatch all ready drafts."""
    if not os.path.exists(DRAFTS_DIR):
        print(f"[!] Drafts directory not found: {DRAFTS_DIR}")
        return

    files = sorted([f for f in os.listdir(DRAFTS_DIR) if f.startswith("reply_") and f.endswith(".json")])
    if not files:
        print("[!] No drafts found.")
        return

    print(f"\n{'='*50}")
    print(f"📤 Dispatching {len(files)} draft(s)")
    print(f"{'='*50}\n")

    dispatched = 0
    skipped = 0
    failed = 0

    for file in files:
        path = os.path.join(DRAFTS_DIR, file)
        try:
            with open(path, "r", encoding="utf-8") as f:
                draft = json.load(f)

            uid = draft.get("uid")
            if not uid:
                print(f"[!] Missing UID in {file} — skipping.")
                skipped += 1
                continue

            # FIX: Re-enabled ledger duplicate-dispatch guard.
            # Previously commented out — without it, if os.remove() fails the
            # same email can be sent again on the next run.
            reply_status = ledger.ledger.get("reply_status", {}).get(str(uid))
            if reply_status and reply_status.get("status") == "dispatched":
                print(f"[↺] UID {uid} already dispatched — removing stale draft file")
                os.remove(path)
                skipped += 1
                continue

            if draft.get("status") == "manual_review":
                print(f"[⚠] UID {uid} marked for manual review — skipping automatic dispatch")
                skipped += 1
                continue

            if dispatch_email(draft):
                dispatched += 1
                os.remove(path)
            else:
                failed += 1

        except Exception as err:
            print(f"[✗] Error reading {file}: {err}")
            failed += 1

    print(f"\n{'='*50}")
    print(f"📊 Dispatch Summary:")
    print(f"    ✓ Dispatched : {dispatched}")
    print(f"    ↺ Skipped    : {skipped}")
    print(f"    ✗ Failed     : {failed}")
    print(f"    Total        : {len(files)}")
    print(f"{'='*50}\n")


# ─────────────────────────────────────────────
# UTILITY: View pending drafts
# ─────────────────────────────────────────────
def view_pending_drafts():
    if not os.path.exists(DRAFTS_DIR):
        print("[!] No drafts directory found.")
        return

    files = [f for f in os.listdir(DRAFTS_DIR) if f.startswith("reply_") and f.endswith(".json")]
    if not files:
        print("[!] No pending drafts.")
        return

    print(f"\n{'='*50}")
    print(f"📋 Pending Drafts ({len(files)})")
    print(f"{'='*50}\n")

    for file in files:
        path = os.path.join(DRAFTS_DIR, file)
        try:
            with open(path, "r", encoding="utf-8") as f:
                draft = json.load(f)

            print(f"[UID: {draft.get('uid', 'N/A')}]")
            print(f"  To: {draft.get('to', 'N/A')}")
            print(f"  Subject: {draft.get('reply_subject', 'N/A')}")
            print(f"  Status: {draft.get('status', 'unknown')}")
            print(f"  Generated: {draft.get('generated_at', 'N/A')}")
            print()

        except Exception as e:
            print(f"[✗] Error reading {file}: {e}\n")


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "view":
        view_pending_drafts()
    else:
        dispatch_outbox()
