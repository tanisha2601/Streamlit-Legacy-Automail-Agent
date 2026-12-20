"""
🧪 Verification Script for Email Agent Improvements

This script helps verify all the fixes are working correctly.
"""

import os
import json
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = BASE_DIR / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from backend.ledger_manager import LedgerManager

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

def print_section(title):
    print("\n" + "="*60)
    print(f"  {title}")
    print("="*60 + "\n")

def check_ledger_system():
    print_section("1. LEDGER SYSTEM CHECK")
    
    try:
        ledger = LedgerManager()
        stats = ledger.get_statistics()
        
        print("✅ Ledger loaded successfully")
        print(f"\n📊 Current Statistics:")
        for key, value in stats.items():
            print(f"   {key}: {value}")
        
        # Check ledger file exists
        ledger_path = Path("storage/processing_ledger.json")
        if ledger_path.exists():
            print(f"\n✅ Ledger file exists: {ledger_path}")
            size = ledger_path.stat().st_size
            print(f"   Size: {size} bytes")
        else:
            print(f"\n⚠️ Ledger file not found (will be created on first run)")
        
        return True
    except Exception as e:
        print(f"❌ Ledger check failed: {e}")
        return False

def check_thread_memory():
    print_section("2. THREAD MEMORY SYSTEM CHECK")
    
    context_dir = Path("storage/context_memory")
    
    if not context_dir.exists():
        print("⚠️ Thread memory directory doesn't exist yet (will be created on first run)")
        return True
    
    thread_files = list(context_dir.glob("thread_*_memory.json"))
    print(f"✅ Found {len(thread_files)} thread memory file(s)")
    
    if thread_files:
        # Check first thread file structure
        try:
            with open(thread_files[0], 'r') as f:
                thread_data = json.load(f)
            
            required_fields = ['thread_root', 'uid', 'messages', 'participants']
            missing = [f for f in required_fields if f not in thread_data]
            
            if missing:
                print(f"⚠️ Missing fields in thread file: {missing}")
            else:
                print(f"✅ Thread structure valid")
            
            # Check for conversation_context
            if 'conversation_context' in thread_data:
                print("✅ Conversation context field present")
                ctx_len = len(thread_data.get('conversation_context', ''))
                print(f"   Context length: {ctx_len} characters")
            else:
                print("⚠️ Conversation context not built yet")
            
            print(f"\n📧 Sample Thread Info:")
            print(f"   Thread Root: {thread_data.get('thread_root', 'N/A')[:50]}...")
            print(f"   Messages: {thread_data.get('message_count', len(thread_data.get('messages', [])))}")
            print(f"   Participants: {len(thread_data.get('participants', []))}")
            
        except Exception as e:
            print(f"❌ Error reading thread file: {e}")
            return False
    
    return True

def check_storage_structure():
    print_section("3. STORAGE STRUCTURE CHECK")
    
    required_dirs = [
        "storage/new_email_logs",
        "storage/classified_logs",
        "storage/context_memory",
        "storage/outbox_drafts",
        "storage/sent_archive"
    ]
    
    for dir_path in required_dirs:
        path = Path(dir_path)
        if path.exists():
            files = list(path.glob("*.json"))
            print(f"✅ {dir_path}: {len(files)} file(s)")
        else:
            print(f"⚠️ {dir_path}: Will be created on first run")
    
    return True

def check_ledger_functionality():
    print_section("4. LEDGER FUNCTIONALITY CHECK")
    
    try:
        ledger = LedgerManager()
        
        # Test is_processed
        test_msg_id = "test_message_verification_123"
        is_proc = ledger.is_processed(test_msg_id)
        print(f"✅ is_processed() works: {is_proc}")
        
        # Test log_fetch
        ledger.log_fetch(test_msg_id, "test_uid_456")
        is_proc_after = ledger.is_processed(test_msg_id)
        print(f"✅ log_fetch() works: {is_proc_after}")
        
        # Test get_pending_replies
        pending = ledger.get_pending_replies()
        print(f"✅ get_pending_replies() works: {len(pending)} pending")
        
        # Clean up test entry
        if test_msg_id in ledger.ledger.get("emails", {}):
            del ledger.ledger["emails"][test_msg_id]
            ledger._save_ledger()
            print(f"✅ Cleanup successful")
        
        return True
    except Exception as e:
        print(f"❌ Ledger functionality check failed: {e}")
        import traceback
        traceback.print_exc()
        return False

def check_module_imports():
    print_section("5. MODULE IMPORTS CHECK")
    
    modules = [
        ("email_store", "Email storage"),
        ("email_router", "Router"),
        ("thread_memory", "Thread memory"),
        ("ledger_manager", "Ledger manager"),
        ("response_engine", "Response generator"),
        ("outbox_dispatch", "Dispatcher")
    ]
    
    all_ok = True
    for module_name, description in modules:
        try:
            __import__(module_name)
            print(f"✅ {module_name}.py ({description})")
        except Exception as e:
            print(f"❌ {module_name}.py failed: {str(e)[:60]}...")
            all_ok = False
    
    return all_ok

def check_env_config():
    print_section("6. ENVIRONMENT CONFIGURATION CHECK")
    
    required_vars = [
        "IMAP_HOST",
        "IMAP_USER",
        "IMAP_PASS",
        "SMTP_HOST",
        "SMTP_PORT",
        "SMTP_USER",
        "SMTP_PASS",
        "FROM_EMAIL",
        "GROQ_API_KEY"
    ]
    
    from dotenv import load_dotenv
    load_dotenv()
    
    all_set = True
    for var in required_vars:
        value = os.getenv(var)
        if value:
            # Mask sensitive values
            if "PASS" in var or "KEY" in var:
                display = value[:4] + "****" + value[-4:] if len(value) > 8 else "****"
            else:
                display = value[:30] + "..." if len(value) > 30 else value
            print(f"✅ {var}: {display}")
        else:
            print(f"❌ {var}: NOT SET")
            all_set = False
    
    return all_set

def check_context_awareness():
    print_section("7. CONTEXT AWARENESS CHECK")
    
    context_dir = Path("storage/context_memory")
    
    if not context_dir.exists():
        print("⚠️ No thread memory yet - will be tested on first run")
        return True
    
    thread_files = list(context_dir.glob("thread_*_memory.json"))
    
    if not thread_files:
        print("⚠️ No thread files yet - will be tested on first run")
        return True
    
    context_aware_count = 0
    for thread_file in thread_files:
        try:
            with open(thread_file, 'r') as f:
                data = json.load(f)
            if 'conversation_context' in data and data['conversation_context']:
                context_aware_count += 1
        except:
            pass
    
    print(f"✅ {context_aware_count}/{len(thread_files)} threads have conversation context")
    
    if context_aware_count == 0 and len(thread_files) > 0:
        print("⚠️ Old thread files detected - run build_thread_memory() to update")
    
    return True

def check_files_created():
    print_section("8. NEW FILES CHECK")
    
    new_files = [
        ("ledger_manager.py", "Ledger system"),
        ("streamlit_dashboard.py", "Streamlit web application"),
        ("README_IMPROVEMENTS.md", "Documentation"),
        ("FIXES_SUMMARY.md", "Fix summary"),
        ("verify_improvements.py", "This script")
    ]
    
    all_exist = True
    for filename, description in new_files:
        path = Path(filename)
        if path.exists():
            size = path.stat().st_size
            print(f"✅ {filename} ({description}): {size} bytes")
        else:
            print(f"❌ {filename} missing")
            all_exist = False
    
    return all_exist

def run_all_checks():
    print("\n" + "🔍 EMAIL AGENT VERIFICATION SCRIPT" + "\n")
    print("This will verify all improvements are working correctly.\n")
    
    results = {}
    
    results['ledger'] = check_ledger_system()
    results['thread_memory'] = check_thread_memory()
    results['storage'] = check_storage_structure()
    results['ledger_func'] = check_ledger_functionality()
    results['imports'] = check_module_imports()
    results['env'] = check_env_config()
    results['context'] = check_context_awareness()
    results['files'] = check_files_created()
    
    # Summary
    print_section("VERIFICATION SUMMARY")
    
    passed = sum(1 for v in results.values() if v)
    total = len(results)
    
    print(f"Tests Passed: {passed}/{total}\n")
    
    for check_name, result in results.items():
        status = "✅ PASS" if result else "❌ FAIL"
        print(f"{status}: {check_name}")
    
    if passed == total:
        print("\n" + "="*60)
        print("🎉 ALL CHECKS PASSED!")
        print("="*60)
        print("\nThe email agent improvements are working correctly.")
        print("You can now run: python run_streamlit.py")
    else:
        print("\n" + "="*60)
        print("⚠️ SOME CHECKS FAILED")
        print("="*60)
        print("\nPlease review the failures above.")
        print("Most warnings are OK if this is a fresh installation.")
    
    return passed == total

if __name__ == "__main__":
    try:
        success = run_all_checks()
        exit(0 if success else 1)
    except Exception as e:
        print(f"\n❌ Verification script error: {e}")
        import traceback
        traceback.print_exc()
        exit(1)
