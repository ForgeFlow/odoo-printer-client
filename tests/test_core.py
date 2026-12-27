import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import websocket

from odoo_print_client import core
from odoo_print_client.state import default_state_file, load_state, save_state


class FakeSocket:
    """A websocket that yields scripted frames, then closes."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.connected = True
        self.closed = False

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self):
        if self.frames:
            return self.frames.pop(0)
        self.connected = False
        raise websocket.WebSocketConnectionClosedException()

    def ping(self):
        pass

    def close(self):
        self.closed = True


def _session_mock(auth_result=None):
    session = mock.MagicMock()
    session.__enter__.return_value = session
    session.post.return_value.raise_for_status.return_value = None
    session.cookies.get.return_value = "sid"
    session.post.return_value.json.return_value = {"result": auth_result or {"uid": 7}}
    return session


JOB = {"printer_name": "LBL11", "file_data": "XlhBXlha", "file_type": "qweb-text"}


class ResumeFromLastNotificationTest(unittest.TestCase):
    def _connect(self, frames, state, auth_result=None, persist=None):
        sock = FakeSocket(frames)
        with mock.patch.object(core.requests, "Session", return_value=_session_mock(auth_result)), \
                mock.patch.object(core.websocket, "create_connection", return_value=sock), \
                mock.patch.object(core, "process_print_job") as printed:
            with self.assertRaises(websocket.WebSocketConnectionClosedException):
                core._connect_and_listen(
                    "https://odoo", "prod", "u", "p", "LBL11", state=state, persist=persist
                )
        return sock, printed

    def test_first_legacy_connection_subscribes_from_zero_and_tracks_ids(self):
        state = {"last": None}
        frames = [json.dumps([
            {"id": 5, "message": {"type": "bus.bus/im_status_updated", "payload": {}}},
            {"id": 7, "message": {"type": "print_job", "payload": JOB}},
        ])]
        sock, printed = self._connect(frames, state)
        self.assertEqual(sock.sent[0]["data"], {"channels": ["LBL11"], "last": 0, "check_outdated": False})
        printed.assert_called_once_with(JOB)
        self.assertEqual(state["last"], 7)
        self.assertTrue(sock.closed)

    def test_reconnection_resumes_after_the_last_id(self):
        state = {"last": 7, "seen": [7]}
        frames = [json.dumps([
            {"id": 9, "message": {"type": "print_job", "payload": JOB}},
            {"id": 3, "message": {"type": "print_job", "payload": JOB}},
            {"id": 7, "message": {"type": "print_job", "payload": JOB}},
            {"id": 9, "message": {"type": "print_job", "payload": JOB}},
        ])]
        sock, printed = self._connect(frames, state)
        self.assertEqual(sock.sent[0]["data"]["last"], 7)
        self.assertEqual(printed.call_count, 2, "lower unseen IDs are valid, seen IDs are not reprinted")
        self.assertEqual(state["last"], 9, "a lower id never moves the cursor back")

    def test_malformed_frames_do_not_break_the_cursor(self):
        state = {"last": 0}
        frames = ["not json", json.dumps({"not": "a list"}), json.dumps([42, {"id": "x"}, {"id": 2, "message": {}}])]
        sock, printed = self._connect(frames, state)
        printed.assert_not_called()
        self.assertEqual(state["last"], 2)

    def test_run_client_keeps_the_cursor_across_connections(self):
        seen = []

        def fake_connect(*args, **kwargs):
            state = kwargs["state"]
            seen.append(state["last"])
            if len(seen) == 1:
                kwargs["on_connected"]()
                state["last"] = 42
                raise websocket.WebSocketConnectionClosedException()
            raise KeyboardInterrupt()

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(core, "_connect_and_listen", side_effect=fake_connect), \
                mock.patch.object(core.time, "sleep") as sleep:
            core.run_client("https://odoo", "prod", "u", "p", "LBL11",
                            state_file=Path(directory) / "cursor.json")
        self.assertEqual(seen, [None, 42])
        sleep.assert_called_once_with(core._RETRY_DELAYS[0])


    def test_odoo20_first_connection_starts_at_current_bus_id(self):
        state = {"last": None}
        sock, printed = self._connect(
            [], state, auth_result={"uid": 7, "bus_info": {"last_id": 123}}
        )
        self.assertEqual(sock.sent[0]["data"]["last"], 123)
        self.assertEqual(state["last"], 123)
        printed.assert_not_called()

    def test_restart_loads_saved_cursor_and_deduplicates_replayed_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            state = load_state(filename)
            job = {"id": 8, "message": {"type": "print_job", "payload": JOB}}
            auth_result = {"uid": 7, "bus_info": {"last_id": 7}}
            first_socket, first_print = self._connect(
                [json.dumps([job])], state, auth_result=auth_result,
                persist=lambda: save_state(filename, state),
            )
            first_print.assert_called_once_with(JOB)
            self.assertEqual(first_socket.sent[0]["data"]["last"], 7)
            # A new process reads a new object from disk, not the previous
            # in-memory dictionary. The new auth baseline must not move it.
            state = load_state(filename)
            new_job = {"id": 9, "message": {"type": "print_job", "payload": JOB}}
            second_socket, second_print = self._connect(
                [json.dumps([job, new_job])], state,
                auth_result={"uid": 7, "bus_info": {"last_id": 9}},
                persist=lambda: save_state(filename, state),
            )
            self.assertEqual(second_socket.sent[0]["data"]["last"], 8)
            second_print.assert_called_once_with(JOB)
            self.assertEqual(load_state(filename), {"last": 9, "seen": [8, 9]})

    def test_server_cursor_reset(self):
        state = {"last": 500, "seen": [500]}
        self._connect(
            [json.dumps([{"type": "bus/last_id_reset", "internal": True, "payload": 10}])],
            state,
        )
        self.assertEqual(state, {"last": 10, "seen": []})

    def test_authentication_detects_lower_bus_id(self):
        state = {"last": 500, "seen": [500]}
        sock, _ = self._connect([], state, auth_result={"bus_info": {"last_id": 10}})
        self.assertEqual(sock.sent[0]["data"]["last"], 10)
        self.assertEqual(state, {"last": 10, "seen": []})

    def test_state_file_is_scoped_and_contains_only_ids(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            "os.environ", {"XDG_STATE_HOME": directory}
        ):
            first = default_state_file("https://odoo", "prod", "LBL11")
            self.assertEqual(first, default_state_file("https://odoo/", "prod", "LBL11"))
            self.assertNotEqual(first, default_state_file("https://odoo", "prod", "LBL12"))
            self.assertNotEqual(first, default_state_file("https://odoo", "accept", "LBL11"))
            self.assertNotEqual(first, default_state_file("https://other", "prod", "LBL11"))
            save_state(first, {"last": 7, "seen": [7]})
            self.assertEqual(json.loads(first.read_text()), {"last": 7, "seen": [7]})
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)

    def test_corrupt_state_refuses_to_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            filename.write_text('{"last": false, "seen": []}')
            with self.assertRaises(ValueError):
                load_state(filename)

    def test_unwritable_state_stops_before_connecting(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "not-a-directory"
            filename.write_text("")
            with mock.patch.object(core, "_connect_and_listen") as connect:
                with self.assertRaises(core.StatePersistenceError):
                    core.run_client("https://odoo", "prod", "u", "p", "LBL11",
                                    state_file=filename / "cursor.json")
                connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
