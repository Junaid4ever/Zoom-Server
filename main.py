import os, uuid, asyncio, json, random
from datetime import datetime
from typing import Optional, List
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import socketio

sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins="*")
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
asgi_app = socketio.ASGIApp(sio, app)

workers = {}
meetings = {}
logs = []
session = None

def log(meeting, msg):
    entry = {"time": datetime.now().strftime("%H:%M:%S"), "meeting": meeting or "-", "message": msg}
    logs.append(entry)
    if len(logs) > 500:
        logs.pop(0)
    print(f"[{entry['time']}] [{meeting}] {msg}")

@app.on_event("startup")
async def startup():
    log("-", "✅ Server started")

@app.get("/", response_class=HTMLResponse)
async def index():
    with open("dashboard.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/status")
async def status():
    total = sum(w.get("max_capacity", 0) for w in workers.values())
    free = sum(w.get("free_capacity", 0) for w in workers.values())
    return {
        "total_capacity": total,
        "total_free_capacity": free,
        "connected_workers_count": len(workers),
        "meetings": meetings,
        "schedules": {},
        "session": {"logged_in": bool(session), "message": "OK" if session else "No session"},
        "recent_logs": logs[-30:],
        "pause_state": False,
    }

@app.get("/api/logs")
async def get_logs(limit: int = 120):
    return {"logs": logs[-limit:]}

@app.post("/api/start-bots")
async def start_bots(req: Request):
    data = await req.json()
    meeting = data.get("meeting_code")
    if not meeting:
        return JSONResponse({"detail": "meeting_code required"}, 400)
    task_id = str(uuid.uuid4())[:8]
    meetings[meeting] = {
        "total_bots": data.get("bot_count", 10),
        "completed_bots": 0,
        "status": "Running",
        "task_id": task_id,
    }
    log(meeting, f"🚀 Started {data.get('bot_count')} bots")
    await sio.emit("new_task", {
        "task_id": task_id,
        "meeting_code": meeting,
        "passcode": data.get("passcode", ""),
        "bot_count": data.get("bot_count", 10),
        "duration_minutes": data.get("duration_minutes", 60),
        "name_type": data.get("name_type", "indian"),
        "join_mode": data.get("join_mode", "together"),
    })
    return {"ok": True, "task_id": task_id}

@app.post("/api/terminate")
async def terminate(req: Request):
    data = await req.json()
    meeting = data.get("meeting_code")
    if meeting and meeting in meetings:
        del meetings[meeting]
        log(meeting, "🛑 Killed")
        await sio.emit("terminate", {"meeting_code": meeting})
    else:
        meetings.clear()
        log("-", "🛑 Kill all")
        await sio.emit("terminate_all", {})
    return {"ok": True}

@app.post("/api/backup-session")
async def backup_session(req: Request):
    global session
    session = await req.json()
    log("-", "✅ Session saved")
    await sio.emit("session_payload", {"session": session})
    return {"ok": True}

@app.get("/api/session-apply-status")
async def session_status():
    return {"percent": 100 if session else 0, "applied": len(workers) if session else 0, "total_workers": len(workers)}

@sio.event
async def connect(sid, environ):
    log("-", f"SIO Connected: {sid}")

@sio.event
async def register_worker(sid, data):
    wid = data.get("worker_id")
    workers[wid] = {"sid": sid, "max_capacity": data.get("max_capacity", 15), "free_capacity": data.get("free_capacity", 15)}
    log("-", f"Worker {wid} registered")
    if session:
        await sio.emit("session_payload", {"session": session}, to=sid)

@sio.event
async def disconnect(sid):
    for wid, w in list(workers.items()):
        if w.get("sid") == sid:
            del workers[wid]
            log("-", f"Worker {wid} disconnected")

@sio.event
async def task_completed(sid, data):
    meeting = None
    for m, info in meetings.items():
        if info.get("task_id") == data.get("task_id"):
            meeting = m
            info["completed_bots"] = info.get("total_bots", 0)
            info["status"] = "Done"
            break
    log(meeting or "-", f"Task {data.get('task_id')} completed")
