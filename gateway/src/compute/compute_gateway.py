"""Shared base for reference Noesis compute gateways (noesis-<domain>/v1 protocols)."""

import argparse
import hmac
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY_SIZE = 1024 * 1024
MAX_JOBS = 1000
TERMINAL_STATUSES = ("succeeded", "failed", "cancelled")


class GatewayError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Cancelled(Exception):
    pass


def is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class ComputeGateway:
    """Single-operation gateway; subclasses set the class attributes and implement validate/run."""

    PROTOCOL = None
    PLATFORM = None
    OPERATION = None
    ENV_PREFIX = None

    def __init__(self, approval_validator, api_key=None, max_workers=2):
        self.approval_validator = approval_validator
        self.api_key = api_key
        self._executor = ThreadPoolExecutor(max_workers=max_workers)
        self._lock = threading.Lock()
        self._jobs = {}
        self._idempotency = {}

    def validate(self, inputs):
        """Return normalized inputs or raise GatewayError(400)."""
        raise NotImplementedError

    def run(self, normalized, cancelled):
        """Return (result, provenance_details); raise Cancelled when cancelled is set."""
        raise NotImplementedError

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=True)

    def authorize(self, header):
        if not self.api_key:
            return
        expected = f"Bearer {self.api_key}"
        if not isinstance(header, str) or not hmac.compare_digest(header.encode(), expected.encode()):
            raise GatewayError(401, "Unauthorized.")

    def _parse(self, body, require_task=True):
        if not isinstance(body, dict) or body.get("protocol") != self.PROTOCOL:
            raise GatewayError(400, f"Request must use protocol '{self.PROTOCOL}'.")
        approval_id = body.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id.strip() or not self.approval_validator(approval_id):
            raise GatewayError(403, "Approval was not granted.")
        if not require_task:
            return None, approval_id
        task = body.get("task")
        if (
            not isinstance(task, dict)
            or set(task) - {"operation", "inputs"}
            or task.get("operation") != self.OPERATION
        ):
            raise GatewayError(400, f"Only the '{self.OPERATION}' operation is supported.")
        return task, approval_id

    def _execute(self, inputs, cancelled=None):
        started = time.time()
        result, details = self.run(self.validate(inputs), cancelled)
        provenance = {
            "platform": self.PLATFORM,
            **details,
            "started_at": started,
            "completed_at": time.time(),
        }
        return result, provenance

    def compute(self, body):
        task, _ = self._parse(body)
        result, provenance = self._execute(task.get("inputs", {}))
        return {
            "protocol": self.PROTOCOL,
            "result": result,
            "provider": self.PLATFORM,
            "run_id": str(uuid.uuid4()),
            "provenance": provenance,
        }

    def _job_payload(self, job_id):
        job = self._jobs[job_id]
        payload = {"id": job_id, "status": job["status"]}
        for field in ("result", "provenance", "error"):
            if field in job:
                payload[field] = job[field]
        return {"protocol": self.PROTOCOL, "job": payload}

    def submit(self, body, idempotency_key):
        task, approval_id = self._parse(body)
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 256:
            raise GatewayError(400, "An Idempotency-Key header is required.")
        inputs = task.get("inputs", {})
        self.validate(inputs)
        fingerprint = json.dumps([task, approval_id], sort_keys=True)
        with self._lock:
            existing = self._idempotency.get(idempotency_key)
            if existing is not None:
                if self._jobs[existing]["fingerprint"] != fingerprint:
                    raise GatewayError(409, "Idempotency key was used with a different request.")
                return self._job_payload(existing)
            if len(self._jobs) >= MAX_JOBS:
                finished = [key for key, job in self._jobs.items() if job["status"] in TERMINAL_STATUSES]
                if not finished:
                    raise GatewayError(429, "Too many active jobs.")
                self._jobs.pop(finished[0])
                self._idempotency = {k: v for k, v in self._idempotency.items() if v != finished[0]}
            job_id = str(uuid.uuid4())
            self._jobs[job_id] = {"status": "queued", "fingerprint": fingerprint, "cancelled": threading.Event()}
            self._idempotency[idempotency_key] = job_id
            payload = self._job_payload(job_id)
        self._executor.submit(self._run_job, job_id, inputs)
        return payload

    def _run_job(self, job_id, inputs):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job["status"] != "queued":
                return
            job["status"] = "running"
            cancelled = job["cancelled"]
        try:
            result, provenance = self._execute(inputs, cancelled)
        except Cancelled:
            return
        except GatewayError as error:
            outcome = {"status": "failed", "error": error.message}
        except Exception:
            outcome = {"status": "failed", "error": "Internal error."}
        else:
            outcome = {"status": "succeeded", "result": result, "provenance": provenance}
        with self._lock:
            if job["status"] == "running":
                job.update(outcome)

    def get_job(self, job_id):
        with self._lock:
            if job_id not in self._jobs:
                raise GatewayError(404, "Job not found.")
            return self._job_payload(job_id)

    def cancel(self, job_id, body):
        self._parse(body, require_task=False)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise GatewayError(404, "Job not found.")
            if job["status"] in ("queued", "running"):
                job["status"] = "cancelled"
                job["cancelled"].set()
            return self._job_payload(job_id)


def _reject_constant(value):
    raise ValueError(f"Invalid JSON constant '{value}'.")


def make_handler(gateway):
    protocol = gateway.PROTOCOL

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def _send(self, status, payload):
            data = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_body(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise GatewayError(411, "Content-Length is required.")
            if length < 0 or length > MAX_BODY_SIZE:
                raise GatewayError(413, "Request body exceeds the 1 MiB limit.")
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"), parse_constant=_reject_constant)
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise GatewayError(400, "Request body must be valid JSON.")

        def _dispatch(self, action):
            try:
                gateway.authorize(self.headers.get("Authorization"))
                self._send(200, action())
            except GatewayError as error:
                self.close_connection = True
                self._send(error.status, {"protocol": protocol, "error": error.message})
            except Exception:
                self.close_connection = True
                self._send(500, {"protocol": protocol, "error": "Internal error."})

        def do_POST(self):
            parts = self.path.strip("/").split("/")

            def action():
                body = self._read_body()
                if parts == ["compute"]:
                    if isinstance(body, dict) and body.get("mode") == "async":
                        return gateway.submit(body, self.headers.get("Idempotency-Key"))
                    return gateway.compute(body)
                if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
                    return gateway.cancel(parts[1], body)
                raise GatewayError(404, "Not found.")

            self._dispatch(action)

        def do_GET(self):
            parts = self.path.strip("/").split("/")

            def action():
                if len(parts) == 2 and parts[0] == "jobs":
                    return gateway.get_job(parts[1])
                raise GatewayError(404, "Not found.")

            self._dispatch(action)

    return Handler


def create_server(gateway, host="127.0.0.1", port=8765):
    return ThreadingHTTPServer((host, port), make_handler(gateway))


def serve_main(gateway_class, description, default_port=8765):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    args = parser.parse_args()
    prefix = gateway_class.ENV_PREFIX
    approvals = {item.strip() for item in os.environ.get(f"{prefix}_APPROVALS", "").split(",") if item.strip()}
    if not approvals:
        print(f"Set {prefix}_APPROVALS to a comma-separated list of approval IDs; all requests are rejected until then.")
    gateway = gateway_class(approvals.__contains__, api_key=os.environ.get(f"{prefix}_API_KEY"))
    server = create_server(gateway, args.host, args.port)
    print(f"{gateway_class.PLATFORM} listening on http://{args.host}:{args.port}/compute")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        gateway.close()
