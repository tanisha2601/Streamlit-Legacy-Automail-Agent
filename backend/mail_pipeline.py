import os
import time
import traceback
from dotenv import load_dotenv
from imap_tools import MailBox, AND
from .email_store import save_multiple_emails
from .ledger_manager import LedgerManager
from .email_router import route_emails_with_llm
from .thread_memory import build_thread_memory
from .response_engine import generate_all_replies
from .outbox_dispatch import dispatch_outbox

load_dotenv()
IMAP_HOST = os.getenv("IMAP_HOST")
IMAP_USER = os.getenv("IMAP_USER")
IMAP_PASS = os.getenv("IMAP_PASS")

POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))


def fetch_unread_emails():
    """Fetch only unread emails that haven't been processed yet."""
    emails = []
    ledger = LedgerManager()

    try:
        with MailBox(IMAP_HOST).login(IMAP_USER, IMAP_PASS, initial_folder="INBOX") as mailbox:
            seen_list = list(mailbox.fetch(AND(seen=True), mark_seen=False, limit=21))
            seen_mails = "20+" if len(seen_list) > 20 else len(seen_list)
            unseen_mails = len(list(mailbox.fetch(AND(seen=False), mark_seen=False)))

            print(f"1. 📥 : Seen: {seen_mails}, Unseen: {unseen_mails}")

            messages = mailbox.fetch(AND(seen=False), mark_seen=False, reverse=True)

            for msg in messages:
                message_id = msg.headers.get("message-id")

                if ledger.is_processed(message_id):
                    print(f"[↺] Skipping already processed: {message_id}")
                    continue

                email_data = {
                    "uid": msg.uid,
                    "subject": msg.subject,
                    "from": msg.from_,
                    "to": msg.to,
                    "cc": msg.cc,
                    "bcc": msg.bcc,
                    "reply_to": msg.reply_to,
                    "date": msg.date,
                    "date_str": msg.date_str,
                    "message_id": message_id,
                    "in_reply_to": msg.headers.get("in-reply-to"),
                    "references": msg.headers.get("references"),
                    "body_plain": msg.text or "",
                    "body_html": msg.html or "",
                    "flags": msg.flags,
                    "size_rfc822": msg.size_rfc822,
                    "size": msg.size,
                    "attachments": [{
                        "filename": att.filename,
                        "content_id": att.content_id,
                        "content_type": att.content_type,
                        "content_disposition": att.content_disposition,
                        "size": att.size
                    } for att in msg.attachments]
                }
                emails.append(email_data)

    except Exception as e:
        print(f"[✗] IMAP fetch failed: {e}")

    return emails


def mark_emails_seen(emails):
    """Mark emails seen only after they have been saved locally."""
    uids = [email.get("uid") for email in emails if email.get("uid")]
    if not uids:
        return

    try:
        with MailBox(IMAP_HOST).login(IMAP_USER, IMAP_PASS, initial_folder="INBOX") as mailbox:
            mailbox.flag(uids, [r'\Seen'], True)
        print(f"[✓] Marked {len(uids)} email(s) as seen.")
    except Exception as e:
        print(f"[!] Could not mark emails as seen after save: {e}")


def process_once(run_dispatch=True):
    ledger = LedgerManager()

    emails = fetch_unread_emails()

    if emails:
        print(f"\n[✓] {len(emails)} NEW email(s) fetched.\n")

        # Step 1: Save
        saved_emails = save_multiple_emails(emails)
        if saved_emails:
            message_ids = [e["message_id"] for e in saved_emails if e.get("message_id")]
            for email in saved_emails:
                if email.get("message_id"):
                    ledger.log_fetch(email["message_id"], email.get("uid"))
            ledger.log_bulk_action("save", message_ids)
            mark_emails_seen(saved_emails)
            print("✅ Save done")

            # Step 2: Route
            route_emails_with_llm()
            ledger.log_bulk_action("route", message_ids)
            print("✅ Route done")

            # Step 3: Thread memory
            build_thread_memory()
            ledger.log_bulk_action("thread_build", message_ids)
            print("✅ Thread memory done")

            print("\n" + "=" * 60)
            print("📧 Email pipeline processing COMPLETE")
            print("=" * 60 + "\n")
        else:
            print("[!] No fetched emails were saved; skipping route/thread stages.")
    else:
        print("📭 No new emails found.")

    # Step 4: Always check for reply generation
    print("\n[🔄] Checking for threads needing replies...")
    generate_all_replies()
    print("✅ Reply generation done")

    if run_dispatch:
        # Step 5: Dispatch all pending outgoing messages
        dispatch_outbox()
        print("✅ Outbox dispatch done")
    else:
        print("[!] Dispatch skipped for this run.")


if __name__ == "__main__":
    ledger = LedgerManager()
    print("\n🚀 Auto Mail Agent started — running indefinitely.\n")

    while True:
        print("\n" + "=" * 60)
        print("⏳ Fetching NEW emails from inbox...")
        print("=" * 60)

        try:
            process_once(run_dispatch=True)

        except Exception as e:
            print("\n❌ ERROR OCCURRED in main loop:")
            traceback.print_exc()
            print("⚠️ Continuing loop safely...\n")

        print(f"[💤] Sleeping {POLL_INTERVAL_SECONDS}s before next poll...\n")
        time.sleep(POLL_INTERVAL_SECONDS)
