import json
import threading
import time
import uuid
from pathlib import Path

import runner


class TaskStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: dict[str, dict] = {}
        self._aliases: dict[str, str] = {}

    def _logs_dir(self, cwd: str) -> Path:
        return Path(cwd).resolve() / ".agent-orch" / "logs"

    def submit_task(self, task_spec: str, cwd: str, tier: str = "fast", target_files: list[str] | None = None, verify_cmd: str = "") -> dict:
        job_id = uuid.uuid4().hex[:8]
        cwd_path = Path(cwd).resolve()
        cfg = runner.load_config()
        model_used = cfg.get("tiers", {}).get(tier, "")
        task = {
            "task_id": job_id, "task_spec": task_spec, "cwd": str(cwd_path), "tier": tier,
            "model_used": model_used, "status": "running", "started_at": time.time(), "duration_sec": 0.0,
            "target_files": target_files or [], "verify_cmd": verify_cmd, "files_changed": [],
            "out_of_scope_files": [], "diff_stat": "", "diff_preview": "", "verify_exit_code": None,
            "verify_error_tail": "", "log_path": str(self._logs_dir(str(cwd_path)) / f"{job_id}.log"),
        }
        with self._lock:
            self._running[job_id] = task

        def _run() -> None:
            receipt = runner.run_worker(task_spec, str(cwd_path), tier, target_files, verify_cmd, task_id=job_id)
            receipt.update({"task_spec": task_spec, "target_files": target_files or [], "verify_cmd": verify_cmd, "created_at": time.time()})
            log_dir = cwd_path / ".agent-orch" / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / f"{receipt['task_id']}.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
            with self._lock:
                self._aliases[job_id] = receipt["task_id"]
                self._running.pop(job_id, None)

        threading.Thread(target=_run, daemon=True).start()
        return dict(task)

    def list_tasks(self, cwd: str) -> list[dict]:
        cwd_path = str(Path(cwd).resolve())
        items: list[dict] = []
        with self._lock:
            for task in self._running.values():
                if task["cwd"] == cwd_path:
                    t = dict(task)
                    t["duration_sec"] = round(time.time() - t["started_at"], 2)
                    items.append(t)
        log_dir = Path(cwd_path) / ".agent-orch" / "logs"
        if log_dir.is_dir():
            for p in log_dir.glob("*.json"):
                try:
                    items.append(json.loads(p.read_text(encoding="utf-8")))
                except Exception:
                    continue
            json_stems = {p.stem for p in log_dir.glob("*.json")}
            for p in log_dir.glob("*.log"):
                if p.stem in json_stems:
                    continue
                st = p.stat()
                items.append({"task_id": p.stem, "status": "legacy", "created_at": st.st_mtime, "log_path": str(p), "cwd": cwd_path})
        def _key(x: dict) -> float:
            return float(x.get("created_at") or x.get("started_at") or 0.0)
        items.sort(key=_key, reverse=True)
        return items

    def get_task_detail(self, cwd: str, task_id: str) -> dict | None:
        cwd_path = Path(cwd).resolve()
        with self._lock:
            real_id = self._aliases.get(task_id, task_id)
            running = self._running.get(task_id) or self._running.get(real_id)
            if running:
                detail = dict(running)
                detail["duration_sec"] = round(time.time() - detail["started_at"], 2)
                detail["log_text"] = runner.read_task_log(str(cwd_path), detail["task_id"], tail_lines=200)
                return detail
        log_dir = cwd_path / ".agent-orch" / "logs"
        json_path = log_dir / f"{real_id}.json"
        detail = None
        if json_path.is_file():
            try:
                detail = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:
                detail = None
        if detail is None:
            log_path = log_dir / f"{real_id}.log"
            if not log_path.is_file():
                return None
            st = log_path.stat()
            detail = {"task_id": real_id, "status": "legacy", "created_at": st.st_mtime, "log_path": str(log_path), "cwd": str(cwd_path)}
        detail["log_text"] = runner.read_task_log(str(cwd_path), real_id, tail_lines=200)
        return detail

    def escalate_task(self, cwd: str, task_id: str) -> dict | None:
        prev = self.get_task_detail(cwd, task_id)
        if not prev:
            return None
        tail = prev.get("verify_error_tail") or ""
        log_tail = prev.get("log_text") or ""
        extra = tail or log_tail
        spec = prev.get("task_spec", "")
        if extra:
            spec = f"{spec}\n\nPrevious failure context:\n{extra}"
        return self.submit_task(spec, cwd, tier="reasoning", target_files=prev.get("target_files"), verify_cmd=prev.get("verify_cmd", ""))


store = TaskStore()
