import asyncio
import threading
import time
import unittest
from unittest.mock import Mock, patch

import httpx

from octoconv_worker_tabular import client, origin


class SlowBody(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False

    async def __aiter__(self):
        while True:
            yield b"a"
            await asyncio.sleep(0.01)

    async def aclose(self):
        self.closed = True


class NetworkTests(unittest.TestCase):
    def test_deadline_or_cancellation_interrupt_dripping_body(self):
        factory = httpx.AsyncClient
        for signal in ["timeout", "cancel", "deadline"]:
            with self.subTest(signal=signal):
                stream = SlowBody()

                def handle(req, s=stream):
                    return httpx.Response(200, stream=s)

                transport = httpx.MockTransport(handle)

                def make(t=transport, **opts):
                    return factory(transport=t, **opts)

                stop = threading.Event()
                timer = threading.Timer(0.15, stop.set)
                start = time.monotonic()
                if signal == "cancel":
                    timer.start()
                with (
                    patch.object(origin.httpx, "AsyncClient", side_effect=make),
                    self.assertRaises(TimeoutError),
                ):
                    origin.request(
                        "GET",
                        "https://files.example/input",
                        timeout=0.17 if signal == "timeout" else 10,
                        deadline=time.time() + 0.35 if signal == "deadline" else None,
                        cancelled=stop.is_set,
                    )
                self.assertTrue(stream.closed)
                self.assertLess(time.monotonic() - start, 3)

    def test_abort_before_transmitting(self):
        with patch.object(origin, "_exchange") as send:
            with self.assertRaises(TimeoutError):
                origin.request(
                    "PUT", "https://files.example/output", cancelled=lambda: True
                )
            send.assert_not_called()

    def test_protocol_errors_do_not_assume_mapping(self):
        for body in [
            b"[]",
            b"null",
            b'"unexpected"',
            b'{"code": []}',
            b"\xff",
            b'{"code":"session_closed"}',
        ]:
            with (
                self.subTest(body=body),
                patch.object(client, "request", return_value=(403, body)),
            ):
                with self.assertRaises(client.ProtocolError) as caught:
                    client.post_json("https://core", None, "/", {})
                self.assertEqual(caught.exception.status, 403)
                self.assertEqual(
                    caught.exception.code,
                    "session_closed" if b"session_closed" in body else "",
                )

    def test_transient_heartbeats_resume_then_apply_termination(self):
        run = client.Run()
        stop = Mock()
        stop.is_set.return_value = False
        stop.wait.side_effect = [False] * 4
        with patch.object(
            client,
            "post_json",
            side_effect=[
                TimeoutError(),
                client.ProtocolError(503, "busy"),
                {"control": {}},
                client.ProtocolError(401, "session_closed"),
            ],
        ):
            client.heartbeat_loop("https://core", None, "id", "session", run, stop, 10)
        self.assertTrue(run.terminated)
        self.assertEqual(
            [call.args[0] for call in stop.wait.call_args_list], [10, 1, 2, 10]
        )
