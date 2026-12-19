"""Local 127.0.0.1 Starlette + SSE server for agent-orch Mission Control."""

import asyncio
import base64
import json
from pathlib import Path
import secrets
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
import fs_utils
import model_config
import redact
import safety
import session_store

STATIC_DIR = Path(__file__).resolve().parent / "ui_static"


def _check_origin(request: Request, require_origin: bool = False) -> JSONResponse | None:
    host_hdr = request.headers.get("host")
    if host_hdr:
        hp = urlparse(f"http://{host_hdr}")
        if (hp.hostname or "").lower() not in ("127.0.0.1", "localhost", "[::1]", "::1"):
            return JSONResponse({"error": "Host rejected"}, status_code=403)

    origin = request.headers.get("origin")
    if origin is None or not origin.strip():
        if require_origin:
            return JSONResponse({"error": "Origin header required"}, status_code=403)
        return None
    p = urlparse(origin)
    host = (p.hostname or "").lower()
    req_port = request.url.port
    if p.scheme not in ("http", "https") or host not in ("127.0.0.1", "localhost"):
        return JSONResponse({"error": "Origin rejected"}, status_code=403)
    if p.port and req_port and p.port != req_port:
        return JSONResponse({"error": "Origin port mismatch"}, status_code=403)
    return None


class _OriginAndTokenMiddleware:
    """Enforce localhost Host on all requests and valid Origin + X-Orch-Token on state-changing routes without buffering SSE."""

    def __init__(self, app, auth_token: str) -> None:
        self.app = app
        self.auth_token = auth_token
        self.state = app.state

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            req = Request(scope)
            is_write = req.method in ("POST", "DELETE", "PUT", "PATCH")
            if denied := _check_origin(req, require_origin=is_write):
                await denied(scope, receive, send)
                return
            if is_write:
                tok = req.headers.get("x-orch-token") or ""
                if not secrets.compare_digest(tok, self.auth_token):
                    res = JSONResponse({"error": "Missing or invalid X-Orch-Token"}, status_code=403)
                    await res(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def _tab_id(request: Request) -> str:
    return (request.headers.get("x-orch-tab") or request.query_params.get("tab_id") or "").strip()[:64]


async def _json_body(request: Request, max_bytes: int = 1048576) -> tuple[dict | None, JSONResponse | None]:
    if denied := _check_origin(request):
        return None, denied
    try:
        raw = await request.body()
        if len(raw) > max_bytes:
            return None, JSONResponse({"error": "Request payload exceeds size limit"}, status_code=413)
        if not raw:
            return {}, None
        data = json.loads(raw.decode("utf-8"))
        return (data if isinstance(data, dict) else {}), None
    except Exception:
        return None, JSONResponse({"error": "Invalid JSON body"}, status_code=400)


def create_app(default_cwd: str = ".", store: session_store.SessionStore | None = None, auth_token: str | None = None):
    """Create Starlette application serving UI, SSE stream, and authenticated localhost API."""
    st = store or session_store.SessionStore(default_cwd)
    token = (auth_token or "").strip() or secrets.token_urlsafe(32)
    redact.register_runtime_secret(token)

    async def index(request: Request):
        p = STATIC_DIR / "index.html"
        return FileResponse(p) if p.is_file() else JSONResponse({"error": "UI not found"}, status_code=404)

    async def static_file(request: Request):
        p = STATIC_DIR / Path(request.path_params["name"]).name
        return FileResponse(p) if p.is_file() else JSONResponse({"error": "Not found"}, status_code=404)

    async def favicon(request: Request):
        return Response(status_code=204)

    async def get_state(request: Request):
        if denied := _check_origin(request):
            return denied
        demo_q = (request.query_params.get("demo") or "").strip().lower()
        if demo_q in ("1", "split", "race", "final", "final_split", "final_race", "optimizer", "optimizer_questions", "reliability"):
            mode_param = (request.query_params.get("mode") or "").strip().lower()
            is_final = demo_q in ("final", "final_split", "final_race")
            mode = "race" if (demo_q in ("race", "final_race") or mode_param == "race") else "split"
            opt_demo = demo_q if demo_q in ("optimizer", "optimizer_questions") else ""
            rel_demo = demo_q == "reliability"
            return JSONResponse(st.get_demo_state(mode=mode, final=is_final, optimizer_demo=opt_demo, reliability_demo=rel_demo))
        refresh = request.query_params.get("refresh") == "1"
        return JSONResponse(st.get_state(refresh_link=refresh))

    async def events(request: Request):
        if denied := _check_origin(request):
            return denied
        loop = asyncio.get_running_loop()
        q = st.subscribe(loop)

        async def gen():
            try:
                cur = st.get_state(refresh_link=False)
                yield {
                    "event": "run.state",
                    "data": json.dumps({
                        "run_state": cur["run_state"],
                        "run_started_at": cur.get("run_started_at"),
                        "limits": cur.get("limits") or {},
                        "controller_tab_id": cur.get("controller_tab_id") or "",
                        "brain_stage": cur["brain"]["stage"],
                        "review_status": cur["brain"].get("review_status", ""),
                        "review_error": cur["brain"].get("review_error", ""),
                        "attention_pane": cur["attention_pane"],
                        "brain_link": cur["brain"]["link"],
                        "is_git_repo": cur.get("is_git_repo", False),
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
        if denied := _check_origin(request):
            return denied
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
            return JSONResponse(
                st.submit_task(
                    str(body.get("prompt") or ""),
                    body.get("auto_approve"),
                    tab_id=_tab_id(request),
                    optimize=body.get("optimize"),
                ),
                status_code=202,
            )
        except session_store.ApplyBlockedError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc)), "code": exc.code, **exc.detail}, status_code=409)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_optimizer_answer(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(
                st.answer_optimizer_questions(
                    answers=body.get("answers") if isinstance(body.get("answers"), dict) else None,
                    proceed_with_assumptions=bool(body.get("proceed_with_assumptions")),
                    tab_id=_tab_id(request),
                ),
                status_code=202,
            )
        except session_store.ApplyBlockedError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc)), "code": exc.code, **exc.detail}, status_code=409)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_optimizer_replan(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(
                st.replan_from_optimizer(
                    use_original=bool(body.get("use_original")),
                    edited_prompt=body.get("prompt") if "prompt" in body else None,
                    tab_id=_tab_id(request),
                ),
                status_code=202,
            )
        except session_store.ApplyBlockedError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc)), "code": exc.code, **exc.detail}, status_code=409)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_plan_approve(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(
                st.approve_plan(
                    rows=body.get("rows"),
                    auto_approve=body.get("auto_approve"),
                    tab_id=_tab_id(request),
                    confirm_paid=bool(body.get("confirm_paid")),
                ),
                status_code=202,
            )
        except session_store.ApplyBlockedError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc)), "code": exc.code, **exc.detail}, status_code=409)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_plan_fix_overlap(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.fix_plan_overlap(str(body.get("kind") or ""), str(body.get("agent_a") or ""), str(body.get("agent_b") or "")))
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_plan_edit(request: Request):
        _, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.reopen_plan(tab_id=_tab_id(request)))
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)

    async def post_plan_retry(request: Request):
        _, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.retry_planning(tab_id=_tab_id(request)), status_code=202)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_verify_approve(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.approve_verify_command(str(body.get("command") or "")))
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_agent_verify_cmd(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        a = st.set_agent_verify_cmd(request.path_params["agent_id"], str(body.get("verify_cmd") or ""))
        return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent busy or not found"}, status_code=409)

    async def post_agent_retry(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            rp = body.get("resume_partial") if "resume_partial" in body else None
            t_sec = body.get("timeout_sec")
            mod_ov = body.get("model")
            return JSONResponse(
                st.retry_agent(
                    request.path_params["agent_id"],
                    str(body.get("feedback") or ""),
                    tab_id=_tab_id(request),
                    resume_partial=bool(rp) if rp is not None else None,
                    timeout_sec=t_sec,
                    model_override=str(mod_ov).strip() if mod_ov else None,
                ),
                status_code=202,
            )
        except session_store.ApplyBlockedError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc)), "code": exc.code, **exc.detail}, status_code=409)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_agent_timeout(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            a = st.set_agent_timeout(request.path_params["agent_id"], body.get("timeout_sec"), tab_id=_tab_id(request))
            return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent not found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_agent_model(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        a = st.set_agent_model(
            request.path_params["agent_id"],
            str(body.get("model") or "Auto"),
            immediate=bool(body.get("immediate")),
        )
        return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent not found"}, status_code=404)

    async def post_agent_subtask(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        a = st.set_agent_subtask(request.path_params["agent_id"], body.get("subtask"), body.get("role"))
        return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent busy or not found"}, status_code=409)

    async def post_agent_rename(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            a = st.rename_agent(request.path_params["agent_id"], str(body.get("name") or ""))
            return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent not found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_agent_scope(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        paths = body.get("target_files")
        if not isinstance(paths, list):
            return JSONResponse({"error": "target_files list required"}, status_code=400)
        try:
            a = st.set_agent_scope(request.path_params["agent_id"], [str(x) for x in paths])
            return JSONResponse({"agent": a}) if a else JSONResponse({"error": "Agent not found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_agent_add(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        slot = body.get("slot")
        return JSONResponse({"agent": st.add_agent(slot=int(slot) if slot else None)}, status_code=201)

    async def delete_agent(request: Request):
        if denied := _check_origin(request):
            return denied
        try:
            return JSONResponse(st.remove_agent(request.path_params["agent_id"]))
        except ValueError as exc:
            msg = redact.redact_secrets(str(exc))
            code = 404 if msg.startswith("Unknown agent") else 400
            return JSONResponse({"error": msg}, status_code=code)

    async def post_agent_restore(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        aid = request.path_params.get("agent_id") or body.get("agent_id")
        try:
            return JSONResponse(st.restore_agent(aid))
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=404)

    async def get_agent_log(request: Request):
        if denied := _check_origin(request):
            return denied
        aid = request.path_params["agent_id"]
        txt = st.read_full_log(aid)
        return PlainTextResponse(txt, headers={"Content-Disposition": f'attachment; filename="agent-{aid}.log"'})

    async def post_comp_mode(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.set_comp_mode(str(body.get("mode") or "split"), body.get("select_winner")))

    async def post_comp_resolve(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            manual_txt = body.get("content") if "content" in body else body.get("resolved_content")
            return JSONResponse(st.resolve_conflict(str(body.get("path") or ""), str(body.get("choice") or ""), manual_content=manual_txt))
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def get_output_apply_preview(request: Request):
        if denied := _check_origin(request):
            return denied
        return JSONResponse(st.get_apply_preview())

    async def post_output_apply(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(
                st.apply_output(
                    bool(body.get("confirmed")),
                    force_failed=bool(body.get("force_failed")),
                    overwrite_files=list(body.get("overwrite_files") or []),
                )
            )
        except session_store.ApplyBlockedError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc)), "code": exc.code, **exc.detail}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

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
        try:
            return JSONResponse(
                st.set_brain_config(
                    body.get("mode"),
                    body.get("model"),
                    body.get("simulate_unlink"),
                    body.get("auto_retry"),
                    body.get("max_retries"),
                    auto_approve=body.get("auto_approve"),
                    optimizer_mode=body.get("optimizer_mode"),
                    optimizer_model=body.get("optimizer_model"),
                    timeouts=body.get("timeouts"),
                    idle_timeout_sec=body.get("idle_timeout_sec"),
                    resume_partial=body.get("resume_partial"),
                    approve_paid_provider=body.get("approve_paid_provider"),
                    tab_id=_tab_id(request),
                )
            )
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_brain_resend(request: Request):
        _, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.resend_brain_review(), status_code=202)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def post_project(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.set_project(str(body.get("cwd") or ""), tab_id=_tab_id(request)))
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": brain_adapter.redact_secrets(str(exc))}, status_code=400)

    async def post_project_init_git(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        try:
            return JSONResponse(st.init_project_git(str(body.get("cwd") or st.cwd)))
        except (ValueError, RuntimeError) as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_project_remove_recent(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.remove_recent_project(str(body.get("cwd") or "")))

    async def get_fs_browse(request: Request):
        if denied := _check_origin(request):
            return denied
        return JSONResponse(fs_utils.browse_directory(request.query_params.get("path")))

    async def get_fs_validate(request: Request):
        if denied := _check_origin(request):
            return denied
        return JSONResponse(fs_utils.validate_directory(request.query_params.get("path") or ""))

    async def get_fs_tree(request: Request):
        if denied := _check_origin(request):
            return denied
        rel_dir = request.query_params.get("path") or ""
        q = request.query_params.get("q") or ""
        try:
            return JSONResponse(fs_utils.list_tree(st.cwd, rel_dir=rel_dir, query=q))
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=403)
        except FileNotFoundError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=404)

    async def get_fs_read(request: Request):
        if denied := _check_origin(request):
            return denied
        rel = request.query_params.get("path") or ""
        try:
            fp = fs_utils.resolve_safe_path(st.cwd, rel)
            if not fp.is_file():
                return JSONResponse({"error": "File not found"}, status_code=404)
            if fs_utils.is_binary_file(fp):
                return JSONResponse({"error": "Binary file preview disabled"}, status_code=400)
            sz = fp.stat().st_size
            raw = fp.read_text(encoding="utf-8", errors="replace")[: fs_utils.MAX_CONTEXT_FILE_BYTES]
            return JSONResponse({
                "path": fp.relative_to(st.cwd).as_posix(),
                "size": sz,
                "approx_tokens": fs_utils.approx_tokens(min(sz, fs_utils.MAX_CONTEXT_FILE_BYTES)),
                "content": brain_adapter.redact_secrets(raw),
            })
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=403)
        except FileNotFoundError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=404)

    async def post_context_attach(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        paths = body.get("paths")
        if not isinstance(paths, list):
            return JSONResponse({"error": "paths list required"}, status_code=400)
        try:
            return JSONResponse(st.attach_context([str(p) for p in paths]))
        except PermissionError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=403)
        except FileNotFoundError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": redact.redact_secrets(str(exc))}, status_code=400)

    async def post_context_detach(request: Request):
        body, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.detach_context(str(body.get("path") or "")))

    async def post_context_clear(request: Request):
        _, err = await _json_body(request)
        if err:
            return err
        return JSONResponse(st.clear_attachments())

    async def post_context_upload(request: Request):
        body, err = await _json_body(request, max_bytes=fs_utils.MAX_UPLOAD_BYTES * 2)
        if err:
            return err
        filename = str(body.get("filename") or "")
        if "content_b64" in body:
            try:
                data = base64.b64decode(str(body.get("content_b64") or ""), validate=True)
            except Exception:
                return JSONResponse({"error": "Invalid base64 payload"}, status_code=400)
        else:
            data = str(body.get("content") or "").encode("utf-8")
        try:
            return JSONResponse(st.upload_attachment(filename, data), status_code=201)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    inner = Starlette(routes=[
        Route("/", index),
        Route("/favicon.ico", favicon),
        Route("/static/{name}", static_file),
        Route("/api/state", get_state),
        Route("/api/events", events),
        Route("/api/models", models_get, methods=["GET"]),
        Route("/api/models", models_post, methods=["POST"]),
        Route("/api/task", post_task, methods=["POST"]),
        Route("/api/optimizer/answer", post_optimizer_answer, methods=["POST"]),
        Route("/api/optimizer/replan", post_optimizer_replan, methods=["POST"]),
        Route("/api/plan/approve", post_plan_approve, methods=["POST"]),
        Route("/api/plan/edit", post_plan_edit, methods=["POST"]),
        Route("/api/plan/retry", post_plan_retry, methods=["POST"]),
        Route("/api/plan/fix-overlap", post_plan_fix_overlap, methods=["POST"]),
        Route("/api/verify/approve", post_verify_approve, methods=["POST"]),
        Route("/api/agent/add", post_agent_add, methods=["POST"]),
        Route("/api/agents/{agent_id}", delete_agent, methods=["DELETE"]),
        Route("/api/agents/restore", post_agent_restore, methods=["POST"]),
        Route("/api/agents/{agent_id}/restore", post_agent_restore, methods=["POST"]),
        Route("/api/agent/{agent_id}/rename", post_agent_rename, methods=["POST"]),
        Route("/api/agent/{agent_id}/scope", post_agent_scope, methods=["POST"]),
        Route("/api/agent/{agent_id}/retry", post_agent_retry, methods=["POST"]),
        Route("/api/agent/{agent_id}/timeout", post_agent_timeout, methods=["POST"]),
        Route("/api/agent/{agent_id}/model", post_agent_model, methods=["POST"]),
        Route("/api/agent/{agent_id}/subtask", post_agent_subtask, methods=["POST"]),
        Route("/api/agent/{agent_id}/verify-cmd", post_agent_verify_cmd, methods=["POST"]),
        Route("/api/agent/{agent_id}/log", get_agent_log, methods=["GET"]),
        Route("/api/comp/mode", post_comp_mode, methods=["POST"]),
        Route("/api/comp/resolve", post_comp_resolve, methods=["POST"]),
        Route("/api/output/apply-preview", get_output_apply_preview, methods=["GET"]),
        Route("/api/output/apply", post_output_apply, methods=["POST"]),
        Route("/api/output/save", post_output_save, methods=["POST"]),
        Route("/api/stop", post_stop, methods=["POST"]),
        Route("/api/brain/config", post_brain_config, methods=["POST"]),
        Route("/api/brain/resend", post_brain_resend, methods=["POST"]),
        Route("/api/project", post_project, methods=["POST"]),
        Route("/api/project/init-git", post_project_init_git, methods=["POST"]),
        Route("/api/project/remove-recent", post_project_remove_recent, methods=["POST"]),
        Route("/api/fs/browse", get_fs_browse, methods=["GET"]),
        Route("/api/fs/validate", get_fs_validate, methods=["GET"]),
        Route("/api/fs/tree", get_fs_tree, methods=["GET"]),
        Route("/api/fs/read", get_fs_read, methods=["GET"]),
        Route("/api/context/attach", post_context_attach, methods=["POST"]),
        Route("/api/context/detach", post_context_detach, methods=["POST"]),
        Route("/api/context/clear", post_context_clear, methods=["POST"]),
        Route("/api/context/upload", post_context_upload, methods=["POST"]),
    ])
    inner.state.orch_token = token
    return _OriginAndTokenMiddleware(inner, token)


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
    target = Path(cwd).expanduser().resolve()
    actual_port = _find_free_port(port)
    token = secrets.token_urlsafe(32)
    redact.register_runtime_secret(token)
    safety.acquire_server_lock(target, port=actual_port, token=token)
    try:
        app = create_app(str(target), auth_token=token)
        if open_window:
            t = threading.Timer(0.8, _open_app_window, args=[f"http://127.0.0.1:{actual_port}/#token={token}"])
            t.daemon = True
            t.start()
        uvicorn.run(app, host="127.0.0.1", port=actual_port, log_level="warning")
    finally:
        safety.release_server_lock(target)
