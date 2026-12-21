"""Рабочий запуск задач консоли. Исходный runner.py входит в frozen-комплект v0.4.3."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import uuid

from ..adapters import git_value
from ..config import ROOT
from ..database import now
from .runner import TaskRunner


def terminate_group(process):
    if process.poll() is not None:
        return
    try:
        if os.getpgid(process.pid) != process.pid:
            raise RuntimeError("foreign_process_group")
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
    except ProcessLookupError:
        process.wait(timeout=5)


class ConsoleRunner(TaskRunner):
    def recover(self):
        with self.db.connect() as con:
            con.execute("UPDATE task_runs SET status='orphaned',finished_at=?,error='console_restart' "
                        "WHERE status IN ('running','cancelling')", (now(),))

    def _terminate(self, proc):
        if os.name != "nt":
            terminate_group(proc)
        elif proc.poll() is None:
            super()._terminate(proc)
            proc.wait(timeout=5)

    def run(self, task_id: str, *, confirmed: bool = False) -> dict:
        task = self.catalog.get(task_id)
        if task["requires_confirmation"] and not confirmed:
            raise ValueError("confirmation_required")
        group = task.get("exclusive_group")
        run_id = "run_" + uuid.uuid4().hex
        path = self.runtime / "logs" / f"{run_id}.log"
        cwd = ROOT if task["working_directory_token"] == "repository_root" else self.runtime
        env = {k: os.environ[k] for k in task.get("environment_allowlist", []) if k in os.environ}
        env.update(PYTHONIOENCODING="utf-8", PATH=os.environ.get("PATH", ""))
        options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                   if os.name == "nt" else {"start_new_session": True})
        proc = None
        try:
            with self.db.connect() as con:
                con.execute("BEGIN IMMEDIATE")
                active = [r[0] for r in con.execute(
                    "SELECT task_id FROM task_runs WHERE status IN ('running','cancelling')")]
                if (len(active) >= self.max_parallel or active.count(task_id) >= task["maximum_parallel_runs"]
                        or group and any(self.catalog.tasks[t].get("exclusive_group") == group for t in active)):
                    raise ValueError("parallel_limit_reached")
                proc = subprocess.Popen(task["argv"], cwd=cwd, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, env=env, **options)
                con.execute("INSERT INTO task_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                    run_id, task_id, "running", proc.pid, None, self.catalog.sha256,
                    git_value("rev-parse", "HEAD"), "modified" if git_value("status", "--porcelain") else "clean",
                    now(), None, str(path), None))
        except Exception:
            if proc is not None:
                self._terminate(proc)
                proc.stdout.close()
            raise
        self.processes[run_id] = proc
        threading.Thread(target=self._monitor, args=(run_id, proc, path, task), daemon=True).start()
        self.db.audit("task_started", run_id, "success", {"task_id": task_id})
        return self.get(run_id)

    def _monitor(self, run_id, proc, path, task):
        timed_out = threading.Event()

        def timeout():
            timed_out.set()
            if proc.poll() is None:
                self._terminate(proc)
            # Дескриптор вывода может оставаться у потомка после выхода родителя.
            if self.get(run_id)["status"] == "running":
                self._finish(run_id, "timed_out", proc.returncode)

        timer = threading.Timer(task["timeout_seconds"], timeout)
        timer.start()
        status = "failed"
        try:
            remaining = task["log_limit_bytes"]
            with proc.stdout, path.open("xb") as log:
                # После достижения лимита продолжаем опустошать pipe, иначе процесс зависнет.
                for chunk in iter(lambda: proc.stdout.read1(65536), b""):
                    if remaining > 0:
                        remaining -= log.write(chunk[:remaining])
            if proc.wait() in task["allowed_exit_codes"]:
                status = "succeeded"
        except OSError:
            self._terminate(proc)
            self.db.audit("task_log_failed", run_id, "error")
        finally:
            timer.cancel()
            self.processes.pop(run_id, None)
            if self.get(run_id)["status"] == "running":
                self._finish(run_id, "timed_out" if timed_out.is_set() else status, proc.returncode)
