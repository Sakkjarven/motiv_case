"""Run the integrated frontend and agent locally; no secrets are written to JS."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def load_config():
    env = os.environ.copy()
    for line in (ROOT / ".env").read_text(encoding="utf-8-sig").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def main():
    for port in (3000, 8000):
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                raise SystemExit(f"Port {port} is already occupied; stop the previous local instance first.")
    env = load_config()
    env["CHAT_DIALOG_V2"] = env.get("CHAT_DIALOG_V2") or "1"
    # The previously supplied URL was a VK redirect, not an API origin.
    if "vk.ru/away.php" in env.get("STAND_URL", ""):
        env["STAND_URL"] = "https://hackathon.motivtelecom.ru"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["AGENT_ALLOWED_ORIGINS"] = "http://localhost:3000,http://127.0.0.1:3000"
    agent = subprocess.Popen([sys.executable, "-m", "uvicorn", "agent.main:app", "--host", "127.0.0.1", "--port", "8000"], cwd=ROOT, env=env)
    frontend = env.copy()
    frontend.update(REACT_APP_STAND_URL=env["STAND_URL"], REACT_APP_AGENT_URL="http://localhost:8000/chat",
                    REACT_APP_CHAT_PREVIEW="0", HOST="127.0.0.1", PORT="3000", BROWSER="none")
    for key in ("REACT_APP_CLIENT_ID", "REACT_APP_CLIENT_SECRET", "CLIENT_ID", "CLIENT_SECRET", "LLM_API_KEY"):
        frontend.pop(key, None)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    node = subprocess.Popen([npm, "start"], cwd=ROOT / "app", env=frontend)
    print("Frontend: http://localhost:3000 | Agent: http://localhost:8000/health", flush=True)
    try:
        node.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for proc in (node, agent):
            if proc.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
                else:
                    proc.terminate()


if __name__ == "__main__":
    main()
