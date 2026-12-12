import pathlib
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import inventory
import quollcall
import quollcall.client
import quollcall.transport
import telemetry


class FakeClient:
    def __init__(self):
        self.consents, self.sent, self.fail = [], [], None

    def set_consent(self, level, version):
        self.consents.append((level, version))

    def send_feedback(self, feedback):
        if self.fail:
            raise self.fail
        self.sent.append(feedback)

    def preview_telemetry(self, level, version, metrics=None, errors=None):
        return {"consent_level": level, "metrics": metrics, "errors": errors}


class TelemetryTest(unittest.TestCase):
    def setUp(self):
        self.data = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(telemetry, "DATA", self.data))
        self.enterContext(mock.patch.dict(telemetry.os.environ, {"DO_NOT_TRACK": ""}))
        self.enterContext(mock.patch.object(telemetry, "COUNTS", {}))
        self.enterContext(mock.patch.object(telemetry, "FEEDBACK_LOG", {}))
        self.client = FakeClient()
        self.enterContext(mock.patch.object(telemetry, "CLIENT", self.client))

    def test_consent_is_stored_and_applied_and_withdrawal_stops_the_client(self):
        telemetry.set_consent({"level": 2})
        self.assertEqual(self.client.consents, [(2, 1)])
        self.assertTrue(telemetry.view()["reporting"])
        telemetry.set_consent({"level": 0})
        self.assertEqual(self.client.consents[-1], (0, 0))
        self.assertFalse(telemetry.view()["reporting"])
        for bad in (3, "1", True, None):
            with self.assertRaises(ValueError):
                telemetry.set_consent({"level": bad})

    def test_withdrawal_applies_even_if_saving_fails(self):
        with mock.patch.object(telemetry, "DATA", self.data / "missing"), self.assertRaises(OSError):
            telemetry.set_consent({"level": 0})
        self.assertEqual(self.client.consents, [(0, 0)])

    def test_providers_send_usage_only_at_level_two(self):
        telemetry.count("delete_refused")
        for level, sent in ((None, False), (0, False), (1, False), (2, True)):
            with self.subTest(level=level):
                if level is not None:
                    telemetry.set_consent({"level": level})
                self.assertEqual(bool(telemetry.metrics_provider()), sent)
                self.assertEqual(bool(telemetry.errors_provider()), sent)

    def test_do_not_track_overrides_stored_consent(self):
        telemetry.set_consent({"level": 2})
        with mock.patch.dict(telemetry.os.environ, {"DO_NOT_TRACK": "true"}):
            state = telemetry.view()
        self.assertEqual((state["level"], state["reporting"], state["do_not_track"]), (2, False, True))

    def test_payload_carries_only_catalogued_fields(self):
        telemetry.count("inventory_loads_total", 3)
        telemetry.count("delete_refused")
        with mock.patch.object(telemetry, "GAUGES", lambda: {"repositories_total": 4, "pull_auth_required": False}):
            metrics, errors = telemetry.snapshot()
        names = {n for n, _, _ in telemetry.CATALOG}
        self.assertLessEqual(set(metrics) | set(errors), names)
        self.assertEqual((metrics["inventory_loads_total"], metrics["repositories_total"], errors), (3, 4, {"delete_refused": 1}))

    def test_real_gauges_fit_the_catalogue_and_sdk_validation(self):
        gauges = inventory.telemetry_gauges()
        self.assertLessEqual(set(gauges), {n for n, k, _ in telemetry.CATALOG if k == "gauge"})
        client = quollcall.Client(quollcall.Config(product="registreasy", version="dev", origin="https://telemetry.hgolabs.com",
                                                   data_dir=str(self.data), deployment="docker"))
        metrics, errors = telemetry.snapshot()
        data = client.preview_telemetry(2, 1, metrics, errors)  # validates names, types and ranges
        self.assertNotIn("repo", str(data).lower().replace("repositories_total", ""))
        self.assertFalse(list(self.data.iterdir()))  # preview creates no identity

    def test_reported_version_comes_from_the_build_arg_and_is_safe(self):
        for value, expected in (("1.2.3", "1.2.3"), ("0.1.0-beta.3", "0.1.0-beta.3"), ("", "dev"),
                                ("1.2.3 bad", "dev"), ("x" * 65, "dev")):
            with self.subTest(value=value):
                with mock.patch.dict(telemetry.os.environ, {"REGISTREASY_VERSION": value}):
                    self.assertEqual(telemetry.version(), expected)

    def test_feedback_validation_errors_and_rate_limit(self):
        for body in ({"message": ""}, {"message": "x" * 5001}, {"message": "hi", "type": "nope"}, {"message": "hi", "reply_email": "bad"}):
            with self.assertRaises(ValueError):
                telemetry.send_feedback(body, "pull")
        for _ in range(5):
            telemetry.send_feedback({"type": "bug", "message": "hi"}, "pull")
        with self.assertRaises(telemetry.FeedbackError) as caught:
            telemetry.send_feedback({"message": "hi"}, "pull")
        self.assertEqual(caught.exception.status, 429)
        telemetry.send_feedback({"message": "hi"}, "push")  # limit is per user
        self.assertEqual(self.client.sent[0].type, "bug")

    def test_feedback_failures_map_to_safe_messages(self):
        for error, status in ((quollcall.DeliveryUncertainError("x"), 502), (quollcall.BusyError("x"), 429),
                              (quollcall.ResponseError("x"), 502)):
            self.client.fail = error
            with self.assertRaises(telemetry.FeedbackError) as caught:
                telemetry.send_feedback({"message": "secret text"}, "u%d" % status + type(error).__name__)
            self.assertEqual(caught.exception.status, status)
            self.assertNotIn("secret text", caught.exception.message)

    def test_feedback_unavailable_without_client(self):
        with mock.patch.object(telemetry, "CLIENT", None), self.assertRaises(telemetry.FeedbackError) as caught:
            telemetry.send_feedback({"message": "hi"}, "pull")
        self.assertEqual(caught.exception.status, 503)


class VendoredSdkTest(unittest.TestCase):
    """Regressions for the vendored QuollCall SDK (see quollcall/VENDORED.txt)."""

    def setUp(self):
        self.data = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

    def client(self, origin="http://127.0.0.1:9", **config):
        # difficulty=0 keeps proof-of-work out of the timing: these tests are
        # about the deadline landing after the request was written.
        client = quollcall.Client(quollcall.Config(product="registreasy", version="dev", origin=origin,
                                                   data_dir=str(self.data), allow_local_http=True,
                                                   difficulty=0, **config))
        self.enterContext(mock.patch.object(client, "stop", wraps=client.stop))
        self.addCleanup(client.stop)
        return client

    def test_automatic_delivery_logs_only_the_outcome(self):
        client = self.client()
        client.set_consent(2, 1)
        rejection = quollcall.ResponseError(403, "ingestion_disabled")
        for error, expected in (
            (None, "INFO:quollcall:telemetry report accepted by QuollCall"),
            (rejection, "WARNING:quollcall:telemetry delivery not confirmed: ResponseError (HTTP 403, ingestion_disabled)"),
            (quollcall.DeliveryUncertainError("private request details"),
             "WARNING:quollcall:telemetry delivery not confirmed: DeliveryUncertainError"),
        ):
            with self.subTest(error=error):
                worker = quollcall.client._Worker()

                def report(*args):
                    worker.stop.set()
                    if error is not None:
                        raise error

                with mock.patch.object(client, "_report", side_effect=report), self.assertLogs("quollcall") as logs:
                    client._loop(worker)
                self.assertEqual(logs.output, [expected])

    def test_stop_that_times_out_keeps_the_worker_and_start_resumes_it(self):
        # A join that expires must not orphan a worker that is still running: the
        # next start() resumes it instead of starting a second one.
        client = self.client()
        entered, release = threading.Event(), threading.Event()

        def provider():
            entered.set()
            release.wait(10)
            return {}

        client.set_metrics_provider(provider)
        client.set_consent(1, 1)
        client.start()
        self.assertTrue(entered.wait(5), "worker never reached its provider")
        first = client._worker
        began = time.monotonic()
        client.stop(timeout=0.05)
        self.assertLess(time.monotonic() - began, 2, "stop() waited for a blocked provider")
        self.assertIs(client._worker, first, "stop() dropped a worker that is still alive")
        client.start()
        self.assertIs(client._worker, first, "start() created a second worker")
        self.assertFalse(first.stop.is_set(), "the resumed worker kept the stop flag")
        release.set()
        client.stop(timeout=5)
        self.assertFalse(first.thread.is_alive())
        self.assertIsNone(client._worker, "the stopped worker did not retire its handle")

    def test_deadline_after_the_request_was_written_is_uncertain_not_cancelled(self):
        # The collector reads the whole request but withholds its headers past the
        # deadline: the bytes left this process, so delivery is uncertain.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(10)
        self.addCleanup(listener.close)
        received, release = threading.Event(), threading.Event()

        def serve():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(10)
                head = b""
                while b"\r\n\r\n" not in head:
                    data = conn.recv(65536)
                    if not data:
                        return
                    head += data
                header, _, body = head.partition(b"\r\n\r\n")
                want = 0
                for line in header.split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        want = int(value.strip())
                while len(body) < want:
                    data = conn.recv(65536)
                    if not data:
                        return
                    body += data
                received.set()
                release.wait(10)  # withhold headers until the client deadline is checked

        collector = threading.Thread(target=serve, daemon=True)
        collector.start()
        def stop_collector():
            release.set()
            collector.join(10)
            self.assertFalse(collector.is_alive(), "the collector did not stop")

        self.addCleanup(stop_collector)
        client = self.client(origin="http://127.0.0.1:%d" % listener.getsockname()[1])
        began = time.monotonic()
        with self.assertRaises(quollcall.DeliveryUncertainError):
            client.send_feedback(quollcall.Feedback(message="hi"), timeout=0.6)
        self.assertLess(time.monotonic() - began, 2.5, "the deadline did not interrupt the wait")
        self.assertTrue(received.is_set(), "the request never reached the collector")
