import os
import json
from datetime import datetime, timedelta
from pathlib import Path

# ─────────────────────────────────────────────────────────────
# 🔖 LEDGER MANAGER - TRACKS ALL EMAIL PROCESSING STATES
# ─────────────────────────────────────────────────────────────

class LedgerManager:
    """
    Centralized ledger to track email processing stages and prevent duplicate work.
    
    Tracks:
    - Fetched emails (message_id → uid)
    - Processing stages (fetch, save, classify, route, thread_build, reply_generated, dispatched)
    - Thread associations
    - Reply status
    """

    def __init__(self, ledger_path="storage/processing_ledger.json"):
        self.ledger_path = Path(ledger_path)
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        self.ledger = self._load_ledger()

    # ────────────────────────────────────────────────
    # 🔧 Utility Helpers
    # ────────────────────────────────────────────────
    def _normalize_message_id(self, message_id):
        """Ensure message_id is always a string."""
        if isinstance(message_id, list) and len(message_id) == 1:
            return str(message_id[0])
        if isinstance(message_id, (list, tuple)):
            return "_".join(map(str, message_id))
        return str(message_id)

    def _make_json_safe(self, obj):
        """Recursively ensure all keys are JSON-serializable."""
        if isinstance(obj, dict):
            return {str(k): self._make_json_safe(v) for k, v in obj.items()}
        elif isinstance(obj, list):
            return [self._make_json_safe(v) for v in obj]
        else:
            return obj

    # ────────────────────────────────────────────────
    # 📥 Load / Save
    # ────────────────────────────────────────────────
    def _load_ledger(self):
        """Load existing ledger or create new one."""
        if self.ledger_path.exists():
            try:
                with open(self.ledger_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                print(f"[!] Failed to load ledger, creating new: {e}")
                return self._create_empty_ledger()
        return self._create_empty_ledger()

    def _create_empty_ledger(self):
        """Create empty ledger structure."""
        return {
            "emails": {},  # message_id → email metadata
            "thread_map": {},  # thread_root → [message_ids]
            "processing_stages": {},  # message_id → {stage: timestamp}
            "reply_status": {},  # uid → {status, generated_at, dispatched_at}
            "last_updated": datetime.utcnow().isoformat()
        }

    def _save_ledger(self):
        """Persist ledger to disk safely."""
        self.ledger["last_updated"] = datetime.utcnow().isoformat()
        try:
            safe_ledger = self._make_json_safe(self.ledger)
            with open(self.ledger_path, "w", encoding="utf-8") as f:
                json.dump(safe_ledger, f, indent=2)
        except Exception as e:
            print(f"[✗] Failed to save ledger: {e}")

    # ────────────────────────────────────────────────
    # 📨 Email Tracking
    # ────────────────────────────────────────────────
    def is_processed(self, message_id):
        """Check if email has been fetched before."""
        message_id = self._normalize_message_id(message_id)
        return message_id in self.ledger.get("emails", {})

    def log_fetch(self, message_id, uid):
        """Log email fetch."""
        message_id = self._normalize_message_id(message_id)

        if "emails" not in self.ledger:
            self.ledger["emails"] = {}

        if message_id not in self.ledger["emails"]:
            self.ledger["emails"][message_id] = {
                "uid": uid,
                "first_seen": datetime.utcnow().isoformat(),
                "stages": {}
            }
            self._log_stage(message_id, "fetch")
            self._save_ledger()
            return True
        return False

    def _log_stage(self, message_id, stage):
        """Log processing stage for a message."""
        message_id = self._normalize_message_id(message_id)
        if message_id not in self.ledger.get("emails", {}):
            return

        self.ledger["emails"][message_id]["stages"][stage] = datetime.utcnow().isoformat()
        self._save_ledger()

    def log_bulk_action(self, stage, message_ids):
        """Log stage completion for multiple emails."""
        for msg_id in message_ids:
            self._log_stage(msg_id, stage)

    # ────────────────────────────────────────────────
    # 🧵 Thread Management
    # ────────────────────────────────────────────────
    def associate_thread(self, thread_root, message_ids):
        """Associate messages with a thread."""
        thread_root = str(thread_root)

        if "thread_map" not in self.ledger:
            self.ledger["thread_map"] = {}

        if thread_root not in self.ledger["thread_map"]:
            self.ledger["thread_map"][thread_root] = []

        for msg_id in message_ids:
            msg_id = self._normalize_message_id(msg_id)
            if msg_id not in self.ledger["thread_map"][thread_root]:
                self.ledger["thread_map"][thread_root].append(msg_id)

        self._save_ledger()

    # ────────────────────────────────────────────────
    # 📬 Reply Status
    # ────────────────────────────────────────────────
    def mark_reply_generated(self, uid, thread_root):
        """Mark that reply has been generated for UID."""
        uid = str(uid)
        if "reply_status" not in self.ledger:
            self.ledger["reply_status"] = {}

        self.ledger["reply_status"][uid] = {
            "status": "generated",
            "thread_root": str(thread_root),
            "generated_at": datetime.utcnow().isoformat(),
            "dispatched_at": None
        }
        self._save_ledger()

    def mark_reply_dispatched(self, uid):
        """Mark that reply has been dispatched."""
        uid = str(uid)
        if uid in self.ledger.get("reply_status", {}):
            self.ledger["reply_status"][uid]["status"] = "dispatched"
            self.ledger["reply_status"][uid]["dispatched_at"] = datetime.utcnow().isoformat()
            self._save_ledger()

    def clear_reply_status(self, uid):
        """Remove stale reply status for a UID."""
        uid = str(uid)
        if uid in self.ledger.get("reply_status", {}):
            del self.ledger["reply_status"][uid]
            self._save_ledger()
            return True
        return False

    def get_pending_replies(self):
        """Get UIDs with generated but not dispatched replies."""
        pending = []
        for uid, status in self.ledger.get("reply_status", {}).items():
            if status.get("status") == "generated" and not status.get("dispatched_at"):
                pending.append(uid)
        return pending

    def reconcile_reply_status(self, drafts_dir="storage/outbox_drafts", sent_archive_dir="storage/sent_archive"):
        """
        Reconcile generated reply statuses against draft and sent-archive files.

        Pending replies with an existing draft stay pending. Pending replies with a
        sent archive are marked dispatched. Pending replies with neither are
        cleared so a future reply can be generated again.
        """
        drafts_path = Path(drafts_dir)
        archive_path = Path(sent_archive_dir)
        summary = {
            "kept_pending": [],
            "marked_dispatched": [],
            "cleared_missing": [],
        }

        for uid, status in list(self.ledger.get("reply_status", {}).items()):
            if status.get("status") != "generated" or status.get("dispatched_at"):
                continue

            draft_exists = (drafts_path / f"reply_{uid}.json").exists()
            if draft_exists:
                summary["kept_pending"].append(uid)
                continue

            archive_exists = False
            if archive_path.exists():
                prefix = f"reply_{uid}_"
                archive_exists = any(
                    p.name.startswith(prefix) and p.suffix == ".json"
                    for p in archive_path.iterdir()
                )

            if archive_exists:
                status["status"] = "dispatched"
                status["dispatched_at"] = status.get("dispatched_at") or datetime.utcnow().isoformat()
                summary["marked_dispatched"].append(uid)
            else:
                del self.ledger["reply_status"][uid]
                summary["cleared_missing"].append(uid)

        if summary["marked_dispatched"] or summary["cleared_missing"]:
            self._save_ledger()

        return summary

    # ────────────────────────────────────────────────
    # 📊 Stage and Statistics
    # ────────────────────────────────────────────────
    def get_email_stage(self, message_id):
        """Get current processing stage of an email."""
        message_id = self._normalize_message_id(message_id)
        if message_id not in self.ledger.get("emails", {}):
            return None
        return self.ledger["emails"][message_id].get("stages", {})

    def has_completed_stage(self, message_id, stage):
        """Check if message has completed a specific stage."""
        message_id = self._normalize_message_id(message_id)
        stages = self.get_email_stage(message_id)
        return stage in stages if stages else False

    def get_thread_messages(self, thread_root):
        """Get all message IDs in a thread."""
        return self.ledger.get("thread_map", {}).get(str(thread_root), [])

    def get_statistics(self):
        """Get processing statistics."""
        total_emails = len(self.ledger.get("emails", {}))
        total_threads = len(self.ledger.get("thread_map", {}))
        replies_generated = len([
            s for s in self.ledger.get("reply_status", {}).values()
            if s.get("status") in ["generated", "dispatched"]
        ])
        replies_dispatched = len([
            s for s in self.ledger.get("reply_status", {}).values()
            if s.get("status") == "dispatched"
        ])

        return {
            "total_emails_processed": total_emails,
            "total_threads": total_threads,
            "replies_generated": replies_generated,
            "replies_dispatched": replies_dispatched,
            "pending_dispatch": replies_generated - replies_dispatched
        }

    # ────────────────────────────────────────────────
    # 🧹 Maintenance
    # ────────────────────────────────────────────────
    def cleanup_old_entries(self, days=30):
        """Remove entries older than specified days."""
        cutoff = datetime.utcnow() - timedelta(days=days)

        # Clean emails
        to_remove = []
        for msg_id, data in self.ledger.get("emails", {}).items():
            try:
                first_seen = datetime.fromisoformat(data.get("first_seen", ""))
                if first_seen < cutoff:
                    to_remove.append(msg_id)
            except Exception:
                continue

        for msg_id in to_remove:
            del self.ledger["emails"][msg_id]

        # Clean thread_map
        for thread_root, msg_ids in list(self.ledger.get("thread_map", {}).items()):
            self.ledger["thread_map"][thread_root] = [
                m for m in msg_ids if m not in to_remove
            ]
            if not self.ledger["thread_map"][thread_root]:
                del self.ledger["thread_map"][thread_root]

        self._save_ledger()
        print(f"[✓] Cleaned {len(to_remove)} old entries from ledger")


# ─────────────────────────────────────────────────────────────
# 🧪 Self-test
# ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    ledger = LedgerManager()
    stats = ledger.get_statistics()
    print("📊 Ledger Statistics:")
    for key, value in stats.items():
        print(f"  {key}: {value}")
