import socket
import subprocess
import sys
import time
import webbrowser
import importlib.util
from pathlib import Path


APP_DIR = Path(__file__).resolve().parent
APP_FILE = APP_DIR / "streamlit_dashboard.py"
REQUIREMENTS_FILE = APP_DIR / "requirements.txt"
HOST = "127.0.0.1"
ADDRESS = "0.0.0.0"
PORT = 8501
URL = f"http://{HOST}:{PORT}"
START_URL = f"{URL}/?page=home"


def is_port_open(host=HOST, port=PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def get_lan_ip():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())


def print_links():
    lan_ip = get_lan_ip()
    print("")
    print("Automail Agent is available at:")
    print(f"  This device:          {URL}")
    print(f"  Same WiFi devices:   http://{lan_ip}:{PORT}")
    print("")


def ensure_streamlit_available():
    if importlib.util.find_spec("streamlit") is not None:
        return True

    print("Streamlit is not installed in this Python environment.")
    print("Installing project dependencies from requirements.txt...")
    if not REQUIREMENTS_FILE.exists():
        print("Error: requirements.txt was not found.")
        return False

    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "install", "-r", str(REQUIREMENTS_FILE)],
            cwd=str(APP_DIR),
            text=True,
        )
    except Exception as exc:
        print(f"Error: dependency installation could not start: {exc}")
        return False

    if result.returncode != 0:
        print("Error: dependency installation failed. Check your internet connection and run:")
        print("  python -m pip install -r requirements.txt")
        return False

    importlib.invalidate_caches()
    return importlib.util.find_spec("streamlit") is not None


def main():
    if not APP_FILE.exists():
        print("Error: streamlit_dashboard.py was not found.")
        return 1

    if is_port_open():
        print("Automail Agent is already running.")
        print_links()
        webbrowser.open(START_URL)
        return 0

    if not ensure_streamlit_available():
        return 1

    command = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(APP_FILE),
        "--server.address",
        ADDRESS,
        "--server.port",
        str(PORT),
    ]

    print("Starting Automail Agent Streamlit app...")
    print_links()

    try:
        subprocess.Popen(command, cwd=str(APP_DIR))
    except Exception as exc:
        print(f"Error: could not start Streamlit: {exc}")
        return 1

    for _ in range(20):
        if is_port_open():
            webbrowser.open(START_URL)
            print("Automail Agent launched successfully.")
            print("Browser opened on this device. Use the Same WiFi link on phones/laptops connected to this network.")
            return 0
        time.sleep(0.5)

    print("Streamlit is starting slowly. Open this URL manually if needed:")
    print_links()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
