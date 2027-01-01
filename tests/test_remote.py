import base64
import json
import subprocess
import unittest
from unittest import mock
from uuid import uuid4

import requests
import websocket

from odoo_print_client import core
from odoo_print_client.remote import RemoteJobs, job_title
from test_core import FakeSocket, JOB, _session_mock


class RemoteJobTest(unittest.TestCase):
    def setUp(self):
        self.uuid = str(uuid4())
        self.cups = mock.Mock()
        self.history = self.cups.Connection.return_value.getJobs
        self.history.return_value = {}
        self.worker = RemoteJobs("https://odoo", "db", "user", "password",
                                 cups_module=self.cups)
        self.addCleanup(self.worker.session.close)
        self.worker.rpc = mock.Mock(side_effect=self.rpc)
        self.row = {"id": 1, "job_uuid": self.uuid, "state": "pending"}
        self.payload = dict(JOB, job_uuid=self.uuid)
        self.claim = {"status": "claimed", "payload": self.payload}
        self.events = []

    def rpc(self, action, **params):
        self.events.append((action, params))
        if action == "list":
            return [dict(self.row)] if params["after_id"] == 0 else []
        if action == "claim":
            return self.claim
        if action == "state":
            return True
        raise AssertionError(action)

    def cups_job(self, state):
        self.history.return_value = {
            42: {"job-name": job_title(self.uuid), "job-state": state,
                 "job-state-reasons": ["none"]},
        }

    def test_claim_before_lp_and_record_queue_id(self):
        def lp(*args, **kwargs):
            self.assertEqual(self.events[-1][0], "claim")
            self.assertEqual(kwargs["input"], base64.b64decode(JOB["file_data"]))
            self.assertIn(job_title(self.uuid), args[0])
            self.assertIn("raw", args[0])
            return subprocess.CompletedProcess(args[0], 0, b"request id is LBL11-42 (1 file(s))")
        with mock.patch("odoo_print_client.remote.subprocess.run", side_effect=lp) as run:
            self.worker.poll()
        run.assert_called_once()
        self.assertIn(("state", {"job_uuid": self.uuid, "state": "processing",
                                 "cups_job_id": 42, "reason": "Queued in CUPS."}), self.events)

    def test_restart_reconciles_explicit_terminal_states(self):
        self.row["state"] = "processing"
        for code, state in [(7, "canceled"), (8, "aborted"), (9, "completed")]:
            with self.subTest(state=state), mock.patch("odoo_print_client.remote.subprocess.run") as run:
                self.events.clear()
                self.cups_job(code)
                self.worker.poll()
                self.assertIn(("state", {"job_uuid": self.uuid, "state": state,
                                         "cups_job_id": 42, "reason": "none"}), self.events)
                run.assert_not_called()

    def test_missing_history_never_reprints_or_marks_complete(self):
        self.row["state"] = "processing"
        with mock.patch("odoo_print_client.remote.subprocess.run") as run:
            self.worker.poll()
        self.assertEqual([action for action, _ in self.events], ["list", "list"])
        run.assert_not_called()

    def test_claim_denied_never_prints(self):
        self.claim = {"status": "skip"}
        with mock.patch("odoo_print_client.remote.subprocess.run") as run:
            self.worker.poll()
        run.assert_not_called()

    def test_lost_claim_is_retried_with_same_token_before_print(self):
        original_rpc = self.rpc
        claims = []
        def rpc(action, **params):
            if action == "claim":
                claims.append(params["token"])
                if len(claims) == 1:
                    raise requests.Timeout()
            return original_rpc(action, **params)
        self.worker.rpc.side_effect = rpc
        with mock.patch("odoo_print_client.remote.subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0, b"")) as run:
            self.worker.poll()
        run.assert_called_once()
        self.assertEqual(len(claims), 2)
        self.assertEqual(claims[0], claims[1])

    def test_rpc_failure_does_not_print(self):
        self.worker.rpc.side_effect = requests.ConnectionError()
        with mock.patch("odoo_print_client.remote.subprocess.run") as run:
            with self.assertRaises(requests.ConnectionError):
                self.worker.poll()
        run.assert_not_called()

    def test_cups_failure_before_claim(self):
        self.history.side_effect = RuntimeError("CUPS offline")
        with self.assertRaises(RuntimeError):
            self.worker.poll()
        self.worker.rpc.assert_not_called()

    def test_timeout_keeps_job_claimed(self):
        with mock.patch("odoo_print_client.remote.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("lp", 60)):
            self.worker.poll()
        self.assertIn(("state", {"job_uuid": self.uuid, "state": "processing",
                                 "cups_job_id": None,
                                 "reason": "CUPS submission outcome uncertain."}), self.events)

    def test_recovered_pending_job_does_not_reprint(self):
        self.cups_job(9)
        with mock.patch("odoo_print_client.remote.subprocess.run") as run:
            self.worker.poll()
        run.assert_not_called()
        self.assertIn(("state", {"job_uuid": self.uuid, "state": "completed",
                                 "cups_job_id": 42, "reason": "none"}), self.events)

    def test_invalid_document_aborted_before_lp(self):
        self.payload["file_data"] = "invalid!"
        with mock.patch("odoo_print_client.remote.subprocess.run") as run:
            self.worker.poll()
        run.assert_not_called()
        self.assertIn(("state", {"job_uuid": self.uuid, "state": "aborted",
                                 "cups_job_id": None,
                                 "reason": "Invalid print document or printer."}), self.events)

    def test_lost_post_submission_report_recovers_after_restart(self):
        original_rpc = self.rpc
        def rpc(action, **params):
            if action == "state":
                raise requests.Timeout()
            return original_rpc(action, **params)
        self.worker.rpc.side_effect = rpc
        with mock.patch("odoo_print_client.remote.subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0, b"request id is LBL11-42")) as run:
            with self.assertRaises(requests.Timeout):
                self.worker.poll()
            # Odoo retains the earlier claim; CUPS retains the job.
            self.worker.rpc.side_effect = original_rpc
            self.row["state"] = "processing"
            self.cups_job(9)
            self.worker.poll()
        run.assert_called_once()
        self.assertIn(("state", {"job_uuid": self.uuid, "state": "completed",
                                 "cups_job_id": 42, "reason": "none"}), self.events)

    def test_websocket_only_wakes_worker(self):
        sock = FakeSocket([json.dumps([
            {"id": 1, "message": {"type": "print_job", "payload": {"job_uuid": self.uuid}}},
            {"id": 2, "message": {"type": "print_job", "payload": JOB}},
        ])])
        wake = mock.Mock()
        with mock.patch.object(core.requests, "Session", return_value=_session_mock()), \
                mock.patch.object(core.websocket, "create_connection", return_value=sock), \
                mock.patch.object(core, "process_print_job") as printed:
            with self.assertRaises(websocket.WebSocketConnectionClosedException):
                core._connect_and_listen("https://odoo", "db", "user", "password",
                                         "channel", remote_wake=wake)
        printed.assert_not_called()
        wake.assert_called_once()

    def test_remote_mode_never_opens_state_file(self):
        with mock.patch.object(core, "StateFile") as storage, \
                mock.patch.object(core, "_run_remote_client") as run:
            core.run_client("https://odoo", "db", "user", "password", "channel",
                            remote_jobs=True)
        storage.assert_not_called()
        run.assert_called_once()


class RemoteRPCTest(unittest.TestCase):
    def setUp(self):
        self.worker = RemoteJobs(
            "https://odoo", "db", "user", "password", cups_module=mock.Mock()
        )
        self.worker.session.close()
        self.worker.session = mock.Mock()
        self.worker.session.cookies.get.return_value = "session-id"

    @staticmethod
    def response(payload, status=200):
        response = mock.Mock(status_code=status)
        response.json.return_value = payload
        return response

    def test_session_expiration_reauthenticates_once(self):
        self.worker.session.post.side_effect = [
            self.response({"result": {"uid": 7}}),
            self.response({"error": {"code": 100}}),
            self.response({"result": {"uid": 7}}),
            self.response({"result": []}),
        ]
        self.assertEqual(self.worker.rpc("list", after_id=0), [])
        paths = [call.args[0] for call in self.worker.session.post.call_args_list]
        self.assertEqual(paths, [
            "https://odoo/web/session/authenticate",
            "https://odoo/printing/websocket/job/list",
            "https://odoo/web/session/authenticate",
            "https://odoo/printing/websocket/job/list",
        ])

    def test_redirect_is_not_followed(self):
        self.worker.session.post.return_value = self.response({}, status=302)
        with self.assertRaisesRegex(RuntimeError, "redirect refused"):
            self.worker.rpc("list", after_id=0)
        self.assertFalse(self.worker.session.post.call_args.kwargs["allow_redirects"])

    def test_rpc_error_is_not_success(self):
        self.worker.session.post.side_effect = [
            self.response({"result": {"uid": 7}}),
            self.response({"error": {"code": 200}}),
        ]
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            self.worker.rpc("claim", job_uuid=str(uuid4()), token=str(uuid4()))


if __name__ == "__main__":
    unittest.main()
