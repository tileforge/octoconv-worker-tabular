"""Dial the core, pull one assignment, and return one table artifact."""

import http.client
import json
import os
import ssl
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from octoconv_worker_tabular.convert import (
    MAX_INPUT,
    ConversionError,
    convert_table,
    valid_options,
)
from octoconv_worker_tabular.messages import (
    MIME,
    PROTOCOL_VERSION,
    complete_request,
    dumps,
    fail_request,
    hello_request,
    manifest_sha256,
    progress_request,
    protocol_only,
    pull_request,
    stopped_request,
)
from octoconv_worker_tabular.origin import OriginRejected, request, require_https
from octoconv_worker_tabular.telemetry import Sampler

CAPABILITY_ID = "octoconv.tabular.document"


class ProtocolError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code
        super().__init__(code or str(status))


class StopFlag:
    def __init__(self):
        self._lock = threading.Lock()
        self.outcome = ""
        self.lease_until = 0.0
        self.deadline = None

    def stopped(self):
        return bool(self.outcome)

    def claim(self, outcome):
        with self._lock:
            if self.outcome:
                return False
            self.outcome = outcome
            return True


class Run:
    def __init__(self):
        self.lock = threading.Lock()
        self.flag = None
        self.assignment = None
        self.draining = False
        self.terminated = False
        self.pending_stops = 0
        self.pending_cancels = set()
        self.stopped_idle = threading.Condition(self.lock)


def parse_time(raw):
    if not isinstance(raw, str) or not raw:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def renew_wait(lease_seconds, lease_until, deadline, now):
    half = lease_seconds / 2 if lease_seconds and lease_seconds > 0 else 0.001
    if half <= 0:
        half = 0.001
    if lease_until is not None and deadline is not None and lease_until >= deadline:
        return max(0.0, (lease_until - now).total_seconds())
    if lease_until is None:
        return half
    remaining = (lease_until - now).total_seconds()
    if remaining <= 0:
        return 0.0
    if half < remaining:
        return half
    return remaining / 2


def settings():
    fields = (
        "CORE_URL",
        "CLIENT_CERT",
        "CLIENT_KEY",
        "CLIENT_CA",
        "WORKER_ID",
        "MANIFEST_PATH",
    )
    prefix = "TABULAR_PROTOCOL_"
    values = {name: os.environ.get(prefix + name, "") for name in fields}
    for name, value in values.items():
        if not value:
            raise SystemExit(f"missing {prefix}{name}")
    if os.environ.get("TABULAR_FILE_ACCESS", "direct") != "direct":
        raise SystemExit("only direct file access is supported")
    require_https(values["CORE_URL"])
    return values


def core_context(config):
    ctx = ssl.create_default_context(cafile=config["CLIENT_CA"] or None)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(config["CLIENT_CERT"], config["CLIENT_KEY"])
    return config["CORE_URL"].rstrip("/"), ctx


def _headers(token, attempt, content_type):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if attempt:
        headers["Octoconv-Attempt"] = attempt
    if content_type:
        headers["Content-Type"] = content_type
    elif token or attempt:
        headers["Content-Type"] = "application/json"
    return headers


def post_json(
    core,
    ctx,
    path,
    body,
    token="",
    attempt="",
    timeout=60,
    *,
    deadline=None,
    cancelled=None,
):
    status, payload = request(
        "POST",
        core + path,
        body=dumps(body) if isinstance(body, dict) else body,
        headers=_headers(token, attempt, "application/json"),
        timeout=timeout,
        deadline=deadline,
        cancelled=cancelled,
        context=ctx,
        limit=1024 * 1024,
    )
    if status < 200 or status >= 300:
        code = ""
        try:
            obj = json.loads(payload)
            if isinstance(obj, dict) and isinstance(obj.get("code"), str):
                code = obj["code"]
        except (UnicodeDecodeError, json.JSONDecodeError):
            code = ""
        raise ProtocolError(status, code)
    return decode_reply(status, payload)


def decode_reply(status, payload):
    if not payload:
        return {}
    try:
        reply = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ProtocolError(status, "invalid_message") from None
    if not isinstance(reply, dict) or reply.get("protocol_version") != PROTOCOL_VERSION:
        raise ProtocolError(status, "incompatible_protocol")
    return reply


def delete_session(core, ctx, session, token):
    status, _ = request(
        "DELETE",
        core + "/worker/v1/sessions/" + session,
        body=dumps(protocol_only()),
        headers=_headers(token, "", "application/json"),
        context=ctx,
        limit=1024 * 1024,
    )
    if status < 200 or status >= 300:
        raise ProtocolError(status, "")


def post_stopped(core, ctx, token, assignment, reason):
    try:
        post_json(
            core,
            ctx,
            "/worker/v1/attempts/" + assignment["attempt_id"] + "/stopped",
            stopped_request(reason),
            token,
            assignment.get("attempt_token", ""),
            timeout=5,
        )
    except (ProtocolError, OriginRejected, OSError):
        return


def finish_stop(run):
    with run.lock:
        run.pending_stops -= 1
        if run.pending_stops == 0:
            run.stopped_idle.notify_all()


def track_stop(run, flag, outcome, core, ctx, token, assignment, reason):
    with run.lock:
        if not flag.claim(outcome):
            return False
        run.pending_stops += 1
    try:
        post_stopped(core, ctx, token, assignment, reason)
    finally:
        finish_stop(run)
    return True


def wait_stops(run):
    with run.lock:
        while run.pending_stops:
            run.stopped_idle.wait()


def apply_control(run, core, ctx, token, control):
    if control.get("drain"):
        with run.lock:
            run.draining = True
    if control.get("terminate"):
        with run.lock:
            run.terminated = True
    incoming = [
        item
        for item in (control.get("cancel_attempt_ids") or [])
        if isinstance(item, str) and item
    ]
    with run.lock:
        run.pending_cancels.update(incoming)
        flag = run.flag
        assignment = run.assignment
        pending = set(run.pending_cancels)
    if flag is None or assignment is None:
        return
    if control.get("terminate"):
        track_stop(run, flag, "terminate", core, ctx, token, assignment, "terminate")
        return
    attempt_id = assignment.get("attempt_id")
    if attempt_id and attempt_id in pending:
        track_stop(run, flag, "cancel", core, ctx, token, assignment, "cancel")
        with run.lock:
            run.pending_cancels.discard(attempt_id)


def renew_loop(core, ctx, token, assignment, lease_seconds, run, flag, done):
    lease_until = parse_time(assignment.get("lease_expires_at"))
    deadline = parse_time(assignment.get("attempt_deadline"))
    state = {"until": lease_until}
    state_lock = threading.Lock()
    stop = threading.Event()

    def expire():
        while not stop.is_set() and not done.is_set():
            with state_lock:
                until = state["until"]
            if until is None:
                stop.wait()
                return
            delay = (until - datetime.now(UTC)).total_seconds()
            if delay > 0 and stop.wait(delay):
                return
            # Commit expiry under the renewal lock. Do I/O only after
            # releasing both locks so a slow peer cannot block control.
            with state_lock:
                until = state["until"]
                if (
                    stop.is_set()
                    or done.is_set()
                    or until is None
                    or datetime.now(UTC) < until
                ):
                    continue
                with run.lock:
                    if not flag.claim("lease_lost"):
                        return
                    run.pending_stops += 1
            try:
                post_stopped(core, ctx, token, assignment, "lease_lost")
            finally:
                finish_stop(run)
            return

    watcher = threading.Thread(target=expire, daemon=True)
    watcher.start()
    try:
        while not done.is_set():
            if flag.outcome and flag.outcome != "complete":
                return
            wait = renew_wait(lease_seconds, lease_until, deadline, datetime.now(UTC))
            if done.wait(wait):
                return
            now = datetime.now(UTC)
            if lease_until is not None and now >= lease_until:
                track_stop(
                    run, flag, "lease_lost", core, ctx, token, assignment, "lease_lost"
                )
                return
            if (
                lease_until is not None
                and deadline is not None
                and lease_until >= deadline
            ):
                continue
            timeout = 60.0
            if lease_until is not None:
                timeout = (lease_until - now).total_seconds()
                if timeout <= 0:
                    track_stop(
                        run,
                        flag,
                        "lease_lost",
                        core,
                        ctx,
                        token,
                        assignment,
                        "lease_lost",
                    )
                    return
            try:
                body = post_json(
                    core,
                    ctx,
                    "/worker/v1/attempts/" + assignment["attempt_id"] + "/lease",
                    protocol_only(),
                    token,
                    assignment.get("attempt_token", ""),
                    timeout=timeout,
                    deadline=flag.deadline,
                    cancelled=flag.stopped,
                )
            except ProtocolError as err:
                if err.code == "session_closed":
                    flag.claim("session_closed")
                    return
                if err.code == "attempt_not_active":
                    track_stop(
                        run,
                        flag,
                        "lease_lost",
                        core,
                        ctx,
                        token,
                        assignment,
                        "lease_lost",
                    )
                    return
                continue
            except (
                OriginRejected,
                OSError,
                http.client.HTTPException,
                json.JSONDecodeError,
            ):
                if flag.outcome and flag.outcome != "complete":
                    return
                if lease_until is not None and datetime.now(UTC) >= lease_until:
                    track_stop(
                        run,
                        flag,
                        "lease_lost",
                        core,
                        ctx,
                        token,
                        assignment,
                        "lease_lost",
                    )
                    return
                continue
            apply_control(run, core, ctx, token, body.get("control") or {})
            if flag.outcome and flag.outcome != "complete":
                return
            nxt = parse_time(body.get("lease_expires_at"))
            if nxt is not None:
                with state_lock:
                    state["until"] = nxt
                    flag.lease_until = nxt.timestamp()
                    lease_until = nxt
    finally:
        stop.set()
        watcher.join(timeout=2)


def heartbeat_loop(core, ctx, session, token, run, stop, interval):
    sampler = Sampler()
    delay = interval
    failures = 0
    while not stop.wait(delay):
        try:
            body = post_json(
                core,
                ctx,
                "/worker/v1/sessions/" + session + "/heartbeat",
                sampler.heartbeat(),
                token,
                timeout=min(interval, 10),
                cancelled=stop.is_set,
            )
        except (ProtocolError, OriginRejected, OSError) as err:
            if stop.is_set():
                return
            if (
                isinstance(err, ProtocolError)
                and err.status not in (408, 429)
                and err.status < 500
            ):
                apply_control(run, core, ctx, token, {"terminate": True})
                return
            failures = min(failures + 1, 5)
            delay = min(interval, 2 ** (failures - 1))
            continue
        failures = 0
        delay = interval
        apply_control(run, core, ctx, token, body.get("control") or {})
        if run.terminated:
            return


def transient(exc):
    return isinstance(exc, OSError) or (
        isinstance(exc, ProtocolError)
        and (exc.status in (408, 429) or 500 <= exc.status < 600)
    )


def next_pull(core, ctx, session, token, free_slots, wait, run):
    # A lost response may already have reserved a job. Keep the request
    # id stable so Core can return its recorded response.
    body = pull_request(str(uuid.uuid4()), free_slots, wait)
    delay = 0.25
    while not run.terminated:
        try:
            return post_json(
                core,
                ctx,
                "/worker/v1/sessions/" + session + "/pull",
                body,
                token,
                timeout=max(60, wait + 10),
                cancelled=lambda: run.terminated,
            )
        except (OSError, ProtocolError) as exc:
            if not transient(exc):
                raise
            if run.terminated or run.draining:
                break
            time.sleep(delay)
            delay = min(5, delay * 2)
    return {}


def serve(core, ctx, worker_id, manifest_sha, free_slots=1, *, file_ctx=None):
    hello = post_json(
        core,
        ctx,
        "/worker/v1/sessions",
        hello_request(worker_id, manifest_sha, free_slots),
    )
    session = hello["session_id"]
    token = hello["session_token"]
    if hello.get("file_access") != "direct":
        delete_session(core, ctx, session, token)
        raise ProtocolError(200, "unsupported_file_access")
    stop = threading.Event()
    run = Run()
    lease_seconds = hello.get("lease_seconds")
    if not isinstance(lease_seconds, int) or lease_seconds < 1:
        lease_seconds = 30

    interval = hello.get("heartbeat_interval_seconds")
    if type(interval) is not int or interval < 1:
        interval = 10
    beat_thread = threading.Thread(
        target=heartbeat_loop,
        args=(core, ctx, session, token, run, stop, interval),
        daemon=True,
    )
    beat_thread.start()
    try:
        control = hello.get("control") or {}
        apply_control(run, core, ctx, token, control)
        if control.get("drain"):
            delete_session(core, ctx, session, token)
            return None
        if control.get("terminate"):
            return None
        wait = hello.get("pull_wait_seconds")
        if not isinstance(wait, int):
            wait = 1
        while True:
            if run.terminated:
                return None
            if run.draining:
                delete_session(core, ctx, session, token)
                return None
            pull = next_pull(core, ctx, session, token, free_slots, wait, run)
            control = pull.get("control") or {}
            assignments = pull.get("assignments") or []
            if not assignments:
                apply_control(run, core, ctx, token, control)
                if control.get("terminate") or run.terminated:
                    return None
                if control.get("drain") or run.draining:
                    delete_session(core, ctx, session, token)
                    return None
                time.sleep(0.2)
                continue
            result = finish_assignment(
                core,
                ctx,
                token,
                assignments[0],
                run,
                lease_seconds,
                control,
                file_ctx=file_ctx,
            )
            if control.get("terminate") or run.terminated:
                return result
            if control.get("drain") or run.draining:
                delete_session(core, ctx, session, token)
                return result
    finally:
        stop.set()
        wait_stops(run)
        beat_thread.join(timeout=5)


def finish_assignment(
    core, ctx, token, assignment, run, lease_seconds, control=None, *, file_ctx=None
):
    if file_ctx is None:
        file_ctx = ctx
    flag = StopFlag()
    done = threading.Event()
    with run.lock:
        run.flag = flag
        run.assignment = assignment
        stop_now = run.terminated
        claimed = False
        if stop_now and flag.claim("terminate"):
            run.pending_stops += 1
            claimed = True
    renewer = threading.Thread(
        target=renew_loop,
        args=(core, ctx, token, assignment, lease_seconds, run, flag, done),
        daemon=True,
    )
    started = False
    try:
        if stop_now:
            if claimed:
                try:
                    post_stopped(core, ctx, token, assignment, "terminate")
                finally:
                    finish_stop(run)
            return None
        apply_control(run, core, ctx, token, control or {})
        if flag.outcome:
            return None
        version = assignment.get("capability_version")
        if (
            assignment.get("capability_id") != CAPABILITY_ID
            or type(version) is not int
            or version != 1
        ):
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "capability"
            )
        inputs = assignment.get("inputs") or []
        outputs = assignment.get("outputs") or []
        if len(inputs) != 1 or len(outputs) != 1:
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "assignment"
            )
        source = inputs[0]
        target = outputs[0]
        fmt = target.get("format")
        src = source.get("format")
        params = assignment.get("parameters", {})
        if not valid_options(src, fmt, params):
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "parameters"
            )
        limit = (assignment.get("limits") or {}).get("max_output_bytes")
        deadline = parse_time(assignment.get("attempt_deadline"))
        lease = parse_time(assignment.get("lease_expires_at"))
        if (
            src not in MIME
            or src == fmt
            or fmt not in MIME
            or source.get("role") != "source"
            or target.get("role") != "primary"
            or source.get("ordinal") != 0
            or target.get("ordinal") != 0
        ):
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "format"
            )
        if deadline is None or lease is None or type(limit) is not int or limit <= 0:
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "assignment"
            )
        try:
            require_https(source["href"])
            require_https(target["href"])
        except (KeyError, ValueError, OriginRejected):
            return fail(
                core,
                ctx,
                token,
                assignment,
                run,
                flag,
                "engine_error",
                "origin_rejected",
            )
        attempt_id = assignment["attempt_id"]
        flag.deadline = deadline.timestamp()
        flag.lease_until = lease.timestamp()
        renewer.start()
        started = True
        if flag.outcome:
            return None
        try:
            status, table = request(
                "GET",
                source["href"],
                context=file_ctx,
                limit=MAX_INPUT,
                deadline=flag.deadline,
                cancelled=flag.stopped,
            )
        except (OSError, http.client.HTTPException, OriginRejected):
            if flag.outcome:
                return None
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "input"
            )
        if flag.outcome:
            return None
        if status < 200 or status >= 300:
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "input"
            )
        if (
            post_attempt(
                core,
                ctx,
                token,
                assignment,
                run,
                flag,
                "/worker/v1/attempts/" + attempt_id + "/progress",
                progress_request(0),
            )
            is None
        ):
            return None
        if flag.outcome:
            return None
        try:
            result_bytes = convert_table(
                table,
                src,
                fmt,
                params,
                limit,
                deadline.timestamp(),
                lambda: bool(flag.outcome),
            )
        except (ConversionError, OSError) as exc:
            if flag.outcome:
                return None
            message = exc.reason if isinstance(exc, ConversionError) else "convert"
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", message
            )
        if flag.outcome:
            return None
        if (
            post_attempt(
                core,
                ctx,
                token,
                assignment,
                run,
                flag,
                "/worker/v1/attempts/" + attempt_id + "/progress",
                progress_request(99),
            )
            is None
        ):
            return None
        if flag.outcome:
            return None
        try:
            put_status, _ = request(
                "PUT",
                target["href"],
                body=result_bytes,
                headers={"Content-Type": MIME[fmt]},
                context=file_ctx,
                deadline=flag.deadline,
                cancelled=flag.stopped,
                limit=1024 * 1024,
            )
        except (OSError, http.client.HTTPException, OriginRejected):
            if flag.outcome:
                return None
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "output"
            )
        if flag.outcome:
            return None
        if put_status < 200 or put_status >= 300:
            return fail(
                core, ctx, token, assignment, run, flag, "engine_error", "output"
            )
        completion = complete_request(result_bytes, fmt)
        if flag.outcome:
            return None
        result = post_attempt(
            core,
            ctx,
            token,
            assignment,
            run,
            flag,
            "/worker/v1/attempts/" + attempt_id + "/complete",
            completion,
        )
        if result is None:
            return None
        return result
    finally:
        done.set()
        if started:
            renewer.join(timeout=5)
        with run.lock:
            if run.flag is flag:
                run.flag = None
                run.assignment = None


def post_attempt(core, ctx, token, assignment, run, flag, path, body):
    # Permit a short terminal report even after the engine deadline.
    failed = path.endswith("/fail")
    deadline = time.time() + 5 if failed else flag.deadline
    delay = 0.25
    while not flag.outcome:
        try:
            reply = post_json(
                core,
                ctx,
                path,
                body,
                token,
                assignment.get("attempt_token", ""),
                timeout=5 if failed else 60,
                deadline=deadline,
                cancelled=flag.stopped,
            )
            if failed:
                flag.claim("failed")
            elif path.endswith("/complete"):
                flag.claim("complete")
            return reply
        except (OSError, ProtocolError) as err:
            if flag.outcome:
                return None
            if isinstance(err, ProtocolError) and err.code == "attempt_not_active":
                track_stop(
                    run, flag, "lease_lost", core, ctx, token, assignment, "lease_lost"
                )
                return None
            if not transient(err):
                raise
            if deadline is None or deadline - time.time() <= delay:
                if not failed and not path.endswith("/complete"):
                    fail(core, ctx, token, assignment, run, flag, "timeout", "deadline")
                return None
            time.sleep(delay)
            delay = min(delay * 2, 2)
    return None


def fail(core, ctx, token, assignment, run, flag, engine_code, message):
    return post_attempt(
        core,
        ctx,
        token,
        assignment,
        run,
        flag,
        "/worker/v1/attempts/" + assignment["attempt_id"] + "/fail",
        fail_request(engine_code, message),
    )


def main():
    config = settings()
    core, ctx = core_context(config)
    worker_id = config["WORKER_ID"]
    manifest = config["MANIFEST_PATH"]
    digest = manifest_sha256(Path(manifest))
    if digest != manifest_sha256():
        raise SystemExit("unexpected Tabular manifest")
    # Signed file URLs use the installation CA and no worker certificate.
    # Core alone requires mutual TLS 1.3.
    file_ctx = ssl.create_default_context(cafile=config["CLIENT_CA"] or None)
    delay = 1
    while True:
        try:
            serve(core, ctx, worker_id, digest, file_ctx=file_ctx)
            return
        except (OSError, ProtocolError) as exc:
            if not transient(exc):
                raise
            time.sleep(delay)
            delay = min(30, delay * 2)
