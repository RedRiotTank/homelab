"""Local Phase 3 executor.

Runs on the active control-plane host (CrimsonServer in the real deployment).
It claims jobs from the controller's loopback API and executes `drctl` with the
operator's OS permissions. The controller container never gets Docker/SSH
privileges.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import socket
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None


LOG = logging.getLogger("dr-executor")


class ExecutorError(RuntimeError):
    pass


def _load_token() -> str:
    direct = os.environ.get("DR_API_TOKEN", "").strip()
    if direct:
        return direct
    path = os.environ.get("DR_API_TOKEN_FILE", "").strip()
    if not path:
        raise ExecutorError("DR_API_TOKEN or DR_API_TOKEN_FILE is required")
    secret = Path(path)
    if not secret.exists():
        raise ExecutorError(f"executor token file not found: {secret}")
    if secret.suffix == ".age":
        identity = os.environ.get(
            "DR_AGE_IDENTITY_FILE", "/opt/dr/secrets/age.key"
        )
        if shutil.which("age"):
            command = ["age", "--decrypt", "--identity", identity, str(secret)]
        elif shutil.which("docker"):
            command = [
                "docker",
                "exec",
                "dr-controller",
                "age",
                "--decrypt",
                "--identity",
                identity,
                str(secret),
            ]
        else:
            raise ExecutorError("age CLI is not available to decrypt the token")
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            raise ExecutorError(
                f"could not decrypt executor token: {completed.stderr.strip()}"
            )
        return completed.stdout.strip()
    return secret.read_text(encoding="utf-8").strip()


class ControllerClient:
    def __init__(self, base_url: str, token: str, executor_id: str):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.executor_id = executor_id

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            raise ExecutorError(f"controller HTTP {exc.code}: {body[:500]}") from exc
        except Exception as exc:
            raise ExecutorError(f"controller request failed: {exc}") from exc

    def claim(self) -> dict[str, Any] | None:
        payload = self._request(
            "POST", "/api/v1/executor/claim", {"executor_id": self.executor_id}
        )
        return payload.get("job")

    def heartbeat(self, job_id: str | None = None) -> None:
        self._request(
            "POST",
            "/api/v1/executor/heartbeat",
            {"executor_id": self.executor_id},
        )

    def event(self, job_id: str, message: str) -> None:
        self._request(
            "POST",
            f"/api/v1/executor/jobs/{job_id}/event",
            {"executor_id": self.executor_id, "message": message},
        )

    def finish(
        self,
        job_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        self._request(
            "POST",
            f"/api/v1/executor/jobs/{job_id}/finish",
            {
                "executor_id": self.executor_id,
                "status": status,
                "result": result or {},
                "error": error,
            },
        )


def _default_repo(node: str) -> str:
    if yaml is None:
        return ""
    path = Path("/opt/dr/nodes") / f"{node}.yml"
    if not path.exists():
        return ""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return ""
    return str(
        ((data.get("spec") or {}).get("backup") or {}).get("default_repo") or ""
    )


def _command(job: dict[str, Any], repo_dir: str) -> list[str]:
    payload = job.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ExecutorError(f"job payload is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExecutorError("job payload must be a JSON object")
    action = str(job.get("action") or "")
    node = str(payload.get("node") or "")
    profile = str(payload.get("profile") or "drill-core")
    target = str(payload.get("target") or "crimson-kvm")
    drill_id = str(payload.get("drill_id") or job.get("drill_id") or "")
    mode = str(payload.get("mode") or "drill")
    drctl = str(Path(repo_dir) / "dr" / "controller" / "drctl")
    common = [
        sys.executable,
        drctl,
        "--",
    ]
    # argparse in drctl does not accept a leading -- separator; use plain form.
    common = [sys.executable, drctl]
    if action == "stage":
        repo = str(payload.get("repo") or "") or _default_repo(node)
        command = common + [
            "stage",
            "--node",
            node,
            "--profile",
            profile,
            "--target",
            target,
            "--keep",
        ]
        if repo:
            command += ["--repo", repo]
        return command
    if action in (
        "cutover",
        "rollback",
        "start_source",
        "verify_ingress",
        "recover",
        "shadow_start",
        "shadow_cleanup",
    ):
        command_name = action.replace("_", "-")
        command = common + [
            command_name,
            "--node",
            node,
            "--profile",
            profile,
            "--target",
            target,
            "--drill-id",
            drill_id,
            "--mode",
            mode,
        ]
        if action == "recover":
            command += ["--mode", "recover"]
        return command
    raise ExecutorError(f"unsupported job action: {action}")


def _parse_result(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    best: dict[str, Any] | None = None
    best_span = -1
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            # Prefer the widest complete object.  Scanning backwards used to
            # pick nested trailing objects such as ``"payload": {}``.
            span = end - index
            if span > best_span:
                best = value
                best_span = span
    return best if best is not None else {}


def _heartbeat_loop(
    client: ControllerClient, job_id: str, stop: threading.Event
) -> None:
    while not stop.wait(30):
        try:
            client.heartbeat(job_id)
        except Exception:
            LOG.exception("heartbeat failed for job %s", job_id)


def run_job(
    client: ControllerClient,
    job: dict[str, Any],
    repo_dir: str,
    log_dir: Path,
) -> None:
    job_id = str(job["id"])
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{job_id}.log"
    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_loop, args=(client, job_id, stop), daemon=True
    )
    heartbeat.start()
    try:
        command = _command(job, repo_dir)
        client.event(job_id, "executor started: " + " ".join(command[:8]))
        with log_path.open("w", encoding="utf-8") as handle:
            handle.write("$ " + " ".join(command) + "\n")
            handle.flush()
            completed = subprocess.run(
                command,
                cwd=repo_dir,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=int(os.environ.get("DR_JOB_TIMEOUT_SECONDS", "7200")),
                check=False,
            )
            handle.write(completed.stdout or "")
            handle.flush()
        if completed.returncode != 0:
            tail = (completed.stdout or "")[-2000:]
            client.finish(
                job_id,
                status="failed",
                error=f"command exited {completed.returncode}: {tail}",
            )
            return
        result = _parse_result(completed.stdout or "")
        client.finish(job_id, status="ok", result=result)
    except subprocess.TimeoutExpired:
        client.finish(job_id, status="failed", error="executor job timed out")
    except Exception as exc:
        LOG.exception("job %s failed", job_id)
        client.finish(job_id, status="failed", error=str(exc))
    finally:
        stop.set()
        heartbeat.join(timeout=2)


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("DR_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    repo_dir = os.environ.get("DR_REPO_DIR", "/home/deployer/homelab")
    controller_url = os.environ.get(
        "DR_CONTROLLER_URL", "http://127.0.0.1:8788"
    )
    executor_id = os.environ.get(
        "DR_EXECUTOR_ID", f"{socket.gethostname()}-executor"
    )
    log_dir = Path(os.environ.get("DR_EXECUTOR_LOG_DIR", "/opt/dr/reports/executor"))
    lock_path = Path(os.environ.get("DR_EXECUTOR_LOCK", "/opt/dr/state/executor.lock"))
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_handle = lock_path.open("w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        LOG.error("another dr-executor is already running")
        return 1
    token = _load_token()
    client = ControllerClient(controller_url, token, executor_id)
    poll_seconds = float(os.environ.get("DR_EXECUTOR_POLL_SECONDS", "5"))
    LOG.info("dr-executor %s polling %s", executor_id, controller_url)
    while True:
        try:
            client.heartbeat()
            job = client.claim()
            if not job:
                time.sleep(poll_seconds)
                continue
            LOG.info("claimed job %s (%s)", job.get("id"), job.get("action"))
            run_job(client, job, repo_dir, log_dir)
        except KeyboardInterrupt:
            return 0
        except Exception:
            LOG.exception("executor loop error")
            time.sleep(max(5.0, poll_seconds))


if __name__ == "__main__":
    sys.exit(main())
