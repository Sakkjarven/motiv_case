"""One origin for the React WebView, agent API and optional synthetic stand."""
import json
import os
from pathlib import Path

from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

mode = os.getenv("MOTIV_MODE", "auto")
has_id, has_secret = bool(os.getenv("CLIENT_ID")), bool(os.getenv("CLIENT_SECRET"))
if mode not in {"auto", "demo", "live"}:
    raise RuntimeError("MOTIV_MODE must be auto, demo or live")
if mode == "auto" and has_id != has_secret:
    raise RuntimeError("Set both CLIENT_ID and CLIENT_SECRET for the external stand")
local = mode == "demo" or (mode == "auto" and not has_id)
if local:
    # The agent calls the same HTTP read and authentication contracts in both modes.
    os.environ["STAND_URL"] = "http://127.0.0.1:3000"
    database = Path(os.environ.get("DATABASE_PATH", "/data/agent.db"))
    os.environ["DATABASE_PATH"] = str(database.with_name("demo-" + database.name))
else:
    os.environ.setdefault("STAND_URL", "https://hackathon.motivtelecom.ru")

from agent.main import app

if local:
    from demo.stand import demo_routes
    app.include_router(demo_routes(Path(os.environ["DATABASE_PATH"]).with_suffix(".stand.db")))


@app.get("/motiv-config.js", include_in_schema=False)
def public_config():
    url = "" if local else os.environ["STAND_URL"]
    return Response("window.MOTIV_STAND_URL = " + json.dumps(url) + ";",
                    media_type="application/javascript", headers={"Cache-Control": "no-store"})


app.mount("/", StaticFiles(directory=Path(__file__).resolve().parents[1] / "app/build", html=True))
