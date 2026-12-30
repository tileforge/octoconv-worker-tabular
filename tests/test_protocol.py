import hashlib
import json
import os
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from octoconv_worker_tabular import client, messages
from octoconv_worker_tabular.convert import ConversionError


def assignment(fmt="csv"):
    now = datetime.now(UTC)
    return {
        "job_id": str(uuid4()),
        "step_id": str(uuid4()),
        "attempt_id": str(uuid4()),
        "attempt_token": "a" * 64,
        "capability_id": client.CAPABILITY_ID,
        "capability_version": 1,
        "parameters": {},
        "lease_expires_at": (now + timedelta(seconds=29)).isoformat(),
        "attempt_deadline": (now + timedelta(seconds=180)).isoformat(),
        "limits": {"max_output_bytes": 4096},
        "inputs": [
            {
                "href": "https://files.example/input",
                "role": "source",
                "ordinal": 0,
                "format": "xlsx",
            }
        ],
        "outputs": [
            {
                "href": "https://files.example/out",
                "role": "primary",
                "ordinal": 0,
                "format": fmt,
            }
        ],
    }


class ProtocolTests(unittest.TestCase):
    def test_manifest_and_messages(self):
        v = messages.validator()
        v.evolve(
            schema={
                "$ref": "#/$defs/manifest",
                "$defs": messages.load_schema()["$defs"],
            }
        ).validate(json.loads(messages.MANIFEST_PATH.read_text()))
        for msg in [
            messages.hello_request(str(uuid4()), messages.manifest_sha256(), 1),
            messages.progress_request(0),
            messages.progress_request(99),
            messages.pull_request(str(uuid4()), 1, 2),
            messages.protocol_only(),
            messages.stopped_request("cancel"),
            messages.fail_request("engine_error", "convert"),
        ]:
            v.validate(msg)
        for fmt, mime in [("csv", "text/csv"), ("json", "application/json")]:
            data = "Пример".encode()
            msg = messages.complete_request(data, fmt)
            v.validate(msg)
            art = msg["artifacts"][0]
            self.assertEqual(art["content_type"], mime)
            self.assertEqual(art["byte_size"], len(data))
            self.assertEqual(art["sha256"], hashlib.sha256(data).hexdigest())

    def test_requires_identity(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit):
            client.settings()

    def test_https_only(self):
        for bad in (
            "http://localhost/file",
            "file:///etc/hosts",
            "https://",
            "https://id:pass@files.example/data",
            "https://files:invalid/x",
        ):
            with self.subTest(url=bad), self.assertRaises(client.OriginRejected):
                client.require_https(bad)

    def call(self, a, stop=False, fail=False):
        run = client.Run()
        token = "session"
        file_ctx = object()
        core_ctx = object()
        events = []

        def post(core, ctx, path, body, *args, **kwargs):
            self.assertIs(ctx, core_ctx)
            events.append((path.split("/")[-1], body))
            return {"protocol_version": 2, "control": {}}

        def transfer(method, url, **kwargs):
            self.assertIs(kwargs["context"], file_ctx)
            self.assertNotIn("Authorization", kwargs.get("headers", {}))
            if method == "GET":
                return 200, b"table"
            self.assertEqual(kwargs["body"], b"doc")
            self.assertEqual(
                kwargs["headers"]["Content-Type"],
                messages.MIME[a["outputs"][0]["format"]],
            )
            return 200, b""

        def convert(data, source, target, opts, limit, deadline, stopped):
            self.assertEqual(data, b"table")
            self.assertEqual(limit, 4096)
            self.assertGreater(deadline, time.time())
            if stop:
                client.apply_control(
                    run,
                    "https://core",
                    core_ctx,
                    token,
                    {"cancel_attempt_ids": [a["attempt_id"]]},
                )
                self.assertTrue(stopped())
            if fail or stop:
                raise ConversionError()
            return b"doc"

        with (
            patch.object(client, "request", side_effect=transfer) as request,
            patch.object(client, "convert_table", side_effect=convert),
            patch.object(client, "post_json", side_effect=post),
        ):
            client.finish_assignment(
                "https://core", core_ctx, token, a, run, 30, file_ctx=file_ctx
            )
        return events, [c.args[0] for c in request.call_args_list]

    def test_both_targets(self):
        for fmt in ("csv", "json"):
            with self.subTest(fmt=fmt):
                events, methods = self.call(assignment(fmt))
                self.assertEqual(methods, ["GET", "PUT"])
                self.assertEqual(
                    [k for k, _ in events], ["progress", "progress", "complete"]
                )
                self.assertEqual(events[-1][1], messages.complete_request(b"doc", fmt))

    def test_reject_before_fetch(self):
        for mutation in [
            {"parameters": {"engine": "remote"}},
            {"capability_version": 2},
            {"capability_id": "other"},
            {"inputs": []},
            {"outputs": []},
            {"limits": {}},
        ]:
            events, methods = self.call({**assignment(), **mutation})
            self.assertEqual(methods, [])
            self.assertEqual(events[0][0], "fail")
        for port, key, value in [
            ("outputs", "format", "html"),
            ("inputs", "format", "png"),
            ("outputs", "role", "report"),
            ("inputs", "ordinal", 1),
            ("inputs", "href", "http://test"),
        ]:
            a = assignment()
            a[port][0][key] = value
            events, methods = self.call(a)
            self.assertEqual(methods, [])
            self.assertEqual(events[0][0], "fail")

    def test_stop_and_failure_never_put(self):
        for stop in (True, False):
            events, methods = self.call(assignment(), stop=stop, fail=True)
            self.assertEqual(methods, ["GET"])
            self.assertEqual(
                [k for k, _ in events], ["progress", "stopped" if stop else "fail"]
            )

    def test_renewal_is_before_expiry(self):
        now = datetime.now(UTC)
        self.assertEqual(
            client.renew_wait(
                30, now + timedelta(seconds=8), now + timedelta(seconds=60), now
            ),
            4,
        )


class RecoveryTests(unittest.TestCase):
    def test_retry_same_long_pull_after_timeout_and_503(self):
        run = client.Run()
        with (
            patch.object(
                client,
                "post_json",
                side_effect=[
                    TimeoutError(),
                    client.ProtocolError(503, "busy"),
                    {"assignments": []},
                ],
            ) as post,
            patch("time.sleep"),
        ):
            self.assertEqual(
                client.next_pull("core", None, "session", "token", 1, 120, run),
                {"assignments": []},
            )
            self.assertEqual(post.call_count, 3)
            for c in post.call_args_list:
                self.assertGreater(c.kwargs["timeout"], 120)
                self.assertEqual(c.args[3], post.call_args_list[0].args[3])

    def test_failure_after_deadline_is_terminal(self):
        flag = client.StopFlag()
        flag.deadline = time.time() - 60
        run = client.Run()
        run.flag, run.assignment = flag, assignment()
        with patch.object(client, "post_json", return_value={}) as post:
            client.fail(
                "core", None, "token", run.assignment, run, flag, "timeout", "timeout"
            )
            self.assertEqual(flag.outcome, "failed")
            self.assertGreater(post.call_args.kwargs["deadline"], time.time())
            self.assertLessEqual(post.call_args.kwargs["timeout"], 5)
            client.apply_control(run, "core", None, "token", {"terminate": True})
            self.assertEqual(post.call_count, 1)

    def test_transient_progress_and_permanent_error(self):
        run, flag = client.Run(), client.StopFlag()
        flag.deadline = time.time() + 10
        with (
            patch.object(
                client, "post_json", side_effect=[client.ProtocolError(503, "busy"), {}]
            ) as post,
            patch("time.sleep"),
        ):
            client.post_attempt(
                "core", None, "token", assignment(), run, flag, "/progress", {}
            )
            self.assertEqual(post.call_count, 2)
        with (
            patch.object(
                client, "post_json", side_effect=client.ProtocolError(403, "forbidden")
            ),
            self.assertRaises(client.ProtocolError),
        ):
            client.next_pull("core", None, "session", "token", 1, 30, run)
