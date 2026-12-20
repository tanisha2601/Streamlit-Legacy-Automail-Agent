import os
import json
from datetime import datetime

# ─────────────────────────────────────────────────────────────
# 🔖 CONFIGURATION
# ─────────────────────────────────────────────────────────────

STORAGE_DIR = os.path.join("storage", "new_email_logs")
os.makedirs(STORAGE_DIR, exist_ok=True)

# ─────────────────────────────────────────────────────────────
# 🧠 SANITIZATION LAYER
# ─────────────────────────────────────────────────────────────
def sanitize_email(email):
    """
    Injects brand name, thread safety, HTML body truncation, and save timestamp.
    """
    try:

        # Flag as thread-safe only if Message-ID is present
        email["thread_safe"] = bool(email.get("message_id"))

        # Truncate HTML body to 2KB
        html = email.get("body_html", "")
        email["body_html"] = html[:2048] if html else ""

        # Add save timestamp (UTC ISO 8601)
        email["saved_at"] = datetime.utcnow().isoformat()

        return email
    except Exception as e:
        print(f"[✗] Error during email sanitization: {e}")
        return None

# ─────────────────────────────────────────────────────────────
# 💾 INDIVIDUAL EMAIL STORAGE
# ─────────────────────────────────────────────────────────────
def save_email_to_json(email):
    try:
        uid = email.get("uid")
        if not uid:
            print("[!] Email missing UID — skipping.")
            return None

        email = sanitize_email(email)
        if not email:
            print(f"[!] Sanitization failed for UID {uid} — skipping.")
            return None

        filename = f"thread_{uid}.json"
        filepath = os.path.join(STORAGE_DIR, filename)

        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(email, f, indent=2, default=str)

        print(f"[✓] Saved: {filename} [thread_safe={email['thread_safe']}]")
        return email

    except Exception as e:
        print(f"[✗] Failed to save email UID {email.get('uid', 'unknown')}: {e}")
        return None

# ─────────────────────────────────────────────────────────────
# 📦 BULK STORAGE WRAPPER
# ─────────────────────────────────────────────────────────────
def save_multiple_emails(emails):
    if not isinstance(emails, list):
        print("[✗] Input to save_multiple_emails() is not a list.")
        return []

    if not emails:
        print("[!] No emails to save.")
        return []

    saved = []
    for email in emails:
        saved_email = save_email_to_json(email)
        if saved_email:
            saved.append(saved_email)

    return saved
