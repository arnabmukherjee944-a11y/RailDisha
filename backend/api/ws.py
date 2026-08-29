"""WebSocket channel: live state push plus a small command protocol.

Server -> client messages
    {"type": "hello",  "data": {...}}            on connect
    {"type": "state",  "section_id": ..., "data": snapshot}
    {"type": "full",   "data": {...}}            full snapshot on request
    {"type": "optimize", "data": result}         broadcast after a solve
    {"type": "decisions_expired", "count": n}
    {"type": "error",  "message": ...}

Client -> server messages
    {"cmd": "subscribe", "section_id": ...}
    {"cmd": "snapshot"}
    {"cmd": "sim", "running": bool, "speedup": float}
    {"cmd": "step", "minutes": float}
    {"cmd": "optimize", "horizon_min": int, "time_limit_s": float}
    {"cmd": "decide", "decision_id": ..., "accept": bool}
    {"cmd": "hold", "train": ..., "minutes": ...}
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..services.control import ControlCenter

log = logging.getLogger(__name__)
router = APIRouter()


@router.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    center: ControlCenter = ws.app.state.cc
    section_id = center.active_section
    loop = asyncio.get_running_loop()

    async def send(payload: dict) -> None:
        if payload.get("type") == "state" and section_id \
                and payload.get("section_id") != section_id:
            return
        await ws.send_json(payload)

    center.subscribe(send)
    try:
        await ws.send_json({
            "type": "hello",
            "data": {
                "ready": center.ready,
                "active_section": center.active_section,
                "open_sections": list(center.states),
                "optimizer": center.optimizer.name,
            },
        })
        if section_id and section_id in center.states:
            await ws.send_json({"type": "state", "section_id": section_id,
                                "data": center.states[section_id].snapshot()})
        while True:
            msg = await ws.receive_json()
            cmd = str(msg.get("cmd") or "").lower()
            try:
                if cmd == "subscribe":
                    section_id = msg.get("section_id") or center.active_section
                    st = center.states.get(section_id)
                    await ws.send_json({"type": "state", "section_id": section_id,
                                        "data": st.snapshot() if st else None})
                elif cmd == "snapshot":
                    st = center.states.get(section_id or center.active_section)
                    await ws.send_json({"type": "full", "data": st.snapshot(True)
                                        if st else None})
                elif cmd == "sim":
                    data = center.set_sim(section_id, msg.get("running"),
                                          msg.get("speedup"), msg.get("clock_min"))
                    await ws.send_json({"type": "state", "section_id": section_id,
                                        "data": data})
                elif cmd == "step":
                    data = center.step(section_id, float(msg.get("minutes") or 1))
                    await ws.send_json({"type": "state", "section_id": section_id,
                                        "data": data})
                elif cmd == "optimize":
                    res = await loop.run_in_executor(
                        None, lambda: center.optimise(
                            section_id,
                            int(msg.get("horizon_min") or 180),
                            float(msg.get("time_limit_s") or 8)))
                    await center.broadcast({"type": "optimize", "data": res})
                elif cmd == "decide":
                    out = center.decide(msg["decision_id"], bool(msg.get("accept")))
                    await ws.send_json({"type": "decision", "data": out})
                elif cmd == "hold":
                    st = center.states[section_id]
                    st.apply_hold(msg["train"],
                                  st.clock_min + float(msg.get("minutes") or 10),
                                  msg.get("reason") or "controller hold")
                    await ws.send_json({"type": "state", "section_id": section_id,
                                        "data": st.snapshot()})
                else:
                    await ws.send_json({"type": "error",
                                        "message": f"unknown command '{cmd}'"})
            except Exception as exc:                       # noqa: BLE001
                await ws.send_json({"type": "error", "message": str(exc)})
    except WebSocketDisconnect:
        pass
    except Exception:                                      # noqa: BLE001
        log.exception("websocket failed")
    finally:
        center.unsubscribe(send)
