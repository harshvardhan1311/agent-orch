"""Local 127.0.0.1 Starlette + SSE server for agent-orch Mission Control."""

import asyncio
import json
from pathlib import Path
import shutil
import socket
import subprocess
import threading
from urllib.parse import urlparse
import webbrowser

from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route
import uvicorn

import brain_adapter
import model_config
import session_store

STATIC_DIR = Path(__file__).resolve().parent / "ui_static"


def _check_origin(request: Request) -> JSONResponse | None:
    origin = request.headers.get("origin")
    if origin is None:
        return None
    p = urlparse(origin)
    host = (p.hostname or "").lower()
    req_port = request.url.port
    if p.scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost"):
        return JSONResponse({"error": "Origin rejected"}, status_code=403)
    if p.port and req_port and p.port != req_port:
        return JSONResponse({"error": "Origin port mismatch"}, status_code=403)
    return None


async def _json_body(request: Request) -> tuple[dict | None, JSONResponse | None]:
    if denied := _check_origin(request):
        return None, denied
    try:
        raw = await request.body()
        if not raw:
            return {}, None
        data = json.loads(raw.decode("utf-8"))
        return (data if isinstance(data, dict) else {}), None
    except Exception:
        return None, JSONResponse({"error": "Invalid JSON body"}, status_code=400)


def create_app(default_cwd: str = ".", store: session_store.SessionStore | None = None) -> Starlette:
    """Create Starlette application serving UI, SSE stream, and orchestration API."""
    st = store or session_store.SessionStore(default_cwd)

    async def index(request: Request):
        p = STATIC_DIR / "index.html"
        return FileResponse(p) if p.is_file() else JSONResponse({"error": "UI not found"}, status_code=404)

    async def static_file(request: Request):
        p = STATIC_DIR / Path(request.path_params["name"]).name
        return FileResponse(p) if p.is_file() else JSONResponse({"error": "Not found"}, status_code=404)

    async def favicon(request: Request):
        return Response(status_code=204)

    async def get_state(request: Request):
        if request.query_params.get("demo") == "1":
            return JSONResponse(st.get_demo_state())
        refresh = request.query_params.get("refresh") == "1"
        return JSONResponse(st.get_state(refresh_link=refresh))

    async def events(request: Request):
        loop = asyncio.get_running_loop()
        q = st.subscribe(loop)

        async def gen():
            try:
                cur = st.get_state(refresh_link=False)
                yield {
                    "event": "run.state",
                    "data": json.dumps({
                        "run_state": cur["run_state"],
                        "brain_stage": cur["brain"]["stage"],
                        "attention_pane": cur["attention_pane"],
                        "brain_link": cur["brain"]["link"],
                    }),
                }
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield msg
                    except asyncio.TimeoutError:
                        yield {"event": "ping", "data": "{}"}
            finally:
                st.unsubscribe(loop, q)

        return EventSourceResponse(gen())

    async def models_get(request: Request):
        return JSONResponse(model_config.list_models(refresh=request.query_params.get("refresh") == "1"))

    async def models_post(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(model_config.set_tiers(fast=body.get("fast"), reasoning=body.get("reasoning"), brain=body.get("brain")))

    async def post_task(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.submit_task(str(body.get("prompt") or ""), body.get("auto_approve")), status_code=202)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def post_plan_approve(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.approve_plan(rows=body.get("rows"), auto_approve=body.get("auto_approve")), status_code=202)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def post_agent_retry(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.retry_agent(request.path_params["agent_id"], str(body.get("feedback") or "")), status_code=202)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def post_agent_model(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        a = st.set_agent_model(request.path_params["agent_id"], str(body.get("model") or "Auto"))
        return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent not found"}, status_code=404)

    async def post_agent_subtask(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        a = st.set_agent_subtask(request.path_params["agent_id"], body.get("subtask"), body.get("role"))
        return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent busy or not found"}, status_code=409)

    async def post_agent_add(request: Request):
        _, err = await _json_body(request)
        if err:
            return err
        return JSONResponse({"agent": st.add_agent()}, status_code=201)

    async def get_agent_log(request: Request):
        aid = request.path_params["agent_id"]
        txt = st.read_full_log(aid)
        return PlainTextResponse(txt, headers={"Content-Disposition": f'attachment; filename="agent-{aid}.log"'})

    async def post_comp_mode(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.set_comp_mode(str(body.get("mode") or "split"), body.get("select_winner")))

    async def post_output_apply(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.apply_output(bool(body.get("confirmed"))))
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def post_output_save(request: Request):
        _, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.save_output_file())

    async def post_stop(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.stop(body.get("agent_id")))

    async def post_brain_config(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        if body.get("action") == "handoff":
            return JSONResponse(st.handoff_to_antigravity())
        return JSONResponse(st.set_brain_config(body.get("mode"), body.get("model"), body.get("simulate_unlink")))

    async def post_project(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.set_project(str(body.get("cwd") or "")))
        except ValueError as exc:
            return JSONResponse({"error": brain_adapter.redact_secrets(str(exc))}, status_code=400)

    return Starlette(routes=[
        Route("/", index),
        Route("/favicon.ico", favicon),
        Route("/static/{name}", static_file),
        Route("/api/state", get_state),
        Route("/api/events", events),
        Route("/api/models", models_get, methods=["GET"]),
        Route("/api/models", models_post, methods=["POST"]),
        Route("/api/task", post_task, methods=["POST"]),
        Route("/api/plan/approve", post_plan_approve, methods=["POST"]),
        Route("/api/agent/add", post_agent_add, methods=["POST"]),
        Route("/api/agent/{agent_id}/retry", post_agent_retry, methods=["POST"]),
        Route("/api/agent/{agent_id}/model", post_agent_model, methods=["POST"]),
        Route("/api/agent/{agent_id}/subtask", post_agent_subtask, methods=["POST"]),
        Route("/api/agent/{agent_id}/log", get_agent_log, methods=["GET"]),
        Route("/api/comp/mode", post_comp_mode, methods=["POST"]),
        Route("/api/output/apply", post_output_apply, methods=["POST"]),
        Route("/api/output/save", post_output_save, methods=["POST"]),
        Route("/api/stop", post_stop, methods=["POST"]),
        Route("/api/brain/config", post_brain_config, methods=["POST"]),
        Route("/api/project", post_project, methods=["POST"]),
    ])


def _find_free_port(start_port: int = 7860) -> int:
    for port in range(start_port, start_port + 200):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _open_app_window(url: str) -> None:
    for c in (
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ):
        if c and Path(c).is_file():
            subprocess.Popen([c, f"--app={url}"])
            return
    webbrowser.open(url)


def launch_ui(cwd: str = ".", port: int = 7860, open_window: bool = True) -> None:
    actual_port = _find_free_port(port)
    app = create_app(cwd)
    if open_window:
        t = threading.Timer(0.8, _open_app_window, args=[f"http://127.0.0.1:{actual_port}"])
        t.daemon = True
        t.start()
    uvicorn.run(app, host="127.0.0.1", port=actual_port, log_level="warning")
