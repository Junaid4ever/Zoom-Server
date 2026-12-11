# ============================================
# ZOOM BOT CENTRAL SERVER + FLY.IO CONTROL
# ============================================
import os
import uuid
import asyncio
import json
import signal
import random
import httpx
import time
from collections import deque
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import socketio
from socketio import AsyncServer

# ========== CONFIG ==========
FLY_TOKEN = os.getenv("FLY_API_TOKEN", "")
FLY_APP = os.getenv("FLY_APP_NAME", "zoom-fly-worker")
FLY_API = "https://api.machines.dev/v1"

# ========== FASTAPI + SOCKETIO ==========
sio = AsyncServer(async_mode="asgi", cors_allowed_origins="*")
app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
asgi_app = socketio.ASGIApp(sio, app)

# ========== STATE ==========
workers: Dict[str, dict] = {}
tasks: Dict[str, dict] = {}
logs = deque(maxlen=500)
session_state: Optional[dict] = None
session_lock = asyncio.Lock()

def log(msg: str, meeting: str = "-"):
    ts = datetime.now().strftime("%H:%M:%S")
    entry = f"[{ts}] [{meeting}] {msg}"
    logs.append(entry)
    print(entry, flush=True)

# ========== MODELS ==========
class StartBotRequest(BaseModel):
    meeting_id: str
    passcode: str = ""
    bot_count: int = 5
    duration: int = 60
    name_type: str = "indian"
    join_mode: str = "together"
    custom_names: List[str] = []

class TerminateRequest(BaseModel):
    meeting_id: str

class SessionUpdate(BaseModel):
    storage_state: dict

# ========== FLY.IO ROUTER ==========
from fastapi import APIRouter
fly_router = APIRouter(prefix="/api/fly")

def fly_headers():
    if not FLY_TOKEN:
        raise HTTPException(400, "FLY_API_TOKEN missing")
    return {"Authorization": f"Bearer {FLY_TOKEN}"}

@fly_router.get("/machines")
async def list_first_100():
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(
            f"{FLY_API}/apps/{FLY_APP}/machines?limit=100",
            headers=fly_headers()
        )
        r.raise_for_status()
        machines = r.json()
        return {
            "showing": len(machines),
            "running": sum(1 for m in machines if m.get("state") == "started"),
            "stopped": sum(1 for m in machines if m.get("state") == "stopped"),
            "machines": [
                {
                    "id": m["id"],
                    "name": m.get("name"),
                    "state": m.get("state"),
                    "region": m.get("region"),
                    "memory_mb": m.get("config", {}).get("guest", {}).get("memory_mb"),
                }
                for m in machines
            ]
        }

@fly_router.post("/stop-first-100")
async def stop_first_100():
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.get(f"{FLY_API}/apps/{FLY_APP}/machines?limit=100", headers=fly_headers())
        machines = r.json()
        stopped = 0
        for m in machines:
            if m.get("state") == "started":
                try:
                    await c.post(f"{FLY_API}/apps/{FLY_APP}/machines/{m['id']}/stop", headers=fly_headers())
                    stopped += 1
                except Exception:
                    pass
        return {"stopped": stopped, "checked": len(machines)}

@fly_router.post("/start-first-100")
async def start_first_100():
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.get(f"{FLY_API}/apps/{FLY_APP}/machines?limit=100", headers=fly_headers())
        machines = r.json()
        started = 0
        for m in machines:
            if m.get("state") == "stopped":
                try:
                    await c.post(f"{FLY_API}/apps/{FLY_APP}/machines/{m['id']}/start", headers=fly_headers())
                    started += 1
                except Exception:
                    pass
        return {"started": started, "checked": len(machines)}

app.include_router(fly_router)

# ========== ROUTES ==========
@app.get("/", response_class=HTMLResponse)
async def dashboard():
    try:
        with open("dashboard.html", "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return "<h1>dashboard.html not found</h1>"

@app.get("/status")
async def status():
    return {
        "workers": len(workers),
        "tasks": len(tasks),
        "session": bool(session_state),
        "time": datetime.now().isoformat()
    }

@app.get("/api/logs")
async def get_logs(meeting: str = None, limit: int = 150):
    if meeting:
        filtered = [l for l in logs if f"[{meeting}]" in l]
        return {"logs": list(filtered)[-limit:]}
    return {"logs": list(logs)[-limit:]}

@app.post("/api/session")
async def update_session(data: SessionUpdate):
    global session_state
    async with session_lock:
        session_state = data.storage_state
    log("Session updated from dashboard")
    await sio.emit("session_updated", {"cookies": len(session_state.get("cookies", []))})
    return {"ok": True, "cookies": len(session_state.get("cookies", []))}

@app.get("/session")
async def get_session():
    async with session_lock:
        if not session_state:
            return JSONResponse({"error": "no session"}, status_code=404)
        return session_state

@app.post("/api/start-bots")
async def start_bots(req: StartBotRequest):
    if not workers:
        raise HTTPException(400, "No workers connected")
    task_id = str(uuid.uuid4())[:8]
    tasks[task_id] = {
        "meeting": req.meeting_id,
        "bots": req.bot_count,
        "started": datetime.now().isoformat(),
        "status": "running"
    }
    await sio.emit("start_task", {
        "task_id": task_id,
        "meeting_id": req.meeting_id,
        "passcode": req.passcode,
        "bot_count": req.bot_count,
        "duration": req.duration,
        "name_type": req.name_type,
        "join_mode": req.join_mode,
        "custom_names": req.custom_names,
    })
    log(f"Started {req.bot_count} bots", req.meeting_id)
    return {"task_id": task_id, "ok": True}

@app.post("/api/terminate")
async def terminate(req: TerminateRequest):
    await sio.emit("terminate_meeting", {"meeting_id": req.meeting_id})
    log(f"Terminate sent", req.meeting_id)
    return {"ok": True}

# ========== SOCKETIO ==========
@sio.event
async def connect(sid, environ):
    log(f"Worker connected: {sid}")

@sio.event
async def disconnect(sid):
    for wid, info in list(workers.items()):
        if info.get("sid") == sid:
            del workers[wid]
            log(f"Worker disconnected: {wid}")
            break

@sio.event
async def register(sid, data):
    wid = data.get("worker_id", sid)
    workers[wid] = {
        "sid": sid,
        "capacity": data.get("max_capacity", 30),
        "free": data.get("free_capacity", 30),
        "registered": datetime.now().isoformat()
    }
    log(f"Worker {wid} registered | max={data.get('max_capacity')}")
    if session_state:
        await sio.emit("session", session_state, to=sid)

@sio.event
async def update_capacity(sid, data):
    wid = data.get("worker_id")
    if wid in workers:
        workers[wid]["free"] = data.get("free_capacity", 0)

@sio.event
async def task_completed(sid, data):
    tid = data.get("task_id")
    if tid in tasks:
        tasks[tid]["status"] = "completed"
    log(f"Task {tid} completed", data.get("meeting_id", "-"))

@sio.event
async def worker_log(sid, data):
    log(data.get("message", ""), data.get("meeting", "-"))

# ========== STARTUP ==========
@app.on_event("startup")
async def startup():
    log("Server started | Fly control ready")

print("Zoom Central Server + Fly.io Control ready")
