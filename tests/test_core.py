import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import websocket

from odoo_print_client import core
from odoo_print_client.state import StateFile, StatePersistenceError


class FakeSocket:
    """A websocket that yields scripted frames, then closes."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent = []
        self.connected = True
        self.closed = False
        self.pings = 0

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self):
        if self.frames:
            frame = self.frames.pop(0)
            if isinstance(frame, Exception):
                raise frame
            return frame
        self.connected = False
        raise websocket.WebSocketConnectionClosedException()

    def ping(self):
        self.pings += 1

    def close(self):
        self.closed = True


def _session_mock(auth_result=None):
    session = mock.MagicMock()
    session.__enter__.return_value = session
    session.post.return_value.raise_for_status.return_value = None
    session.cookies.get.return_value = "sid"
    session.post.return_value.json.return_value = {"result": auth_result if auth_result is not None else {}}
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
        state = {}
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
            [], state, auth_result={"bus_info": {"last_id": 123}}
        )
        self.assertEqual(sock.sent[0]["data"]["last"], 123)
        self.assertEqual(state["last"], 123)
        printed.assert_not_called()

    def test_restart_loads_saved_cursor_and_deduplicates_replayed_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with StateFile(filename) as storage:
                state = storage.load()
                job = {"id": 8, "message": {"type": "print_job", "payload": JOB}}
                first_socket, first_print = self._connect(
                    [json.dumps([job])], state, auth_result={"bus_info": {"last_id": 7}},
                    persist=lambda: storage.save(state),
                )
                first_print.assert_called_once_with(JOB)
                self.assertEqual(first_socket.sent[0]["data"]["last"], 7)
            # A new client opens a new object and reads from disk.
            with StateFile(filename) as storage:
                state = storage.load()
                new_job = {"id": 9, "message": {"type": "print_job", "payload": JOB}}
                second_socket, second_print = self._connect(
                    [json.dumps([job, new_job])], state,
                    auth_result={"bus_info": {"last_id": 9}},
                    persist=lambda: storage.save(state),
                )
                self.assertEqual(second_socket.sent[0]["data"]["last"], 8)
                second_print.assert_called_once_with(JOB)
                self.assertEqual(storage.load(), {"last": 9, "seen": [8, 9]})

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

    def test_unwritable_state_stops_before_connecting(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "not-a-directory"
            filename.write_text("")
            with mock.patch.object(core, "_connect_and_listen") as connect:
                with self.assertRaises(StatePersistenceError):
                    core.run_client("https://odoo", "prod", "u", "p", "LBL11",
                                    state_file=filename / "cursor.json")
                connect.assert_not_called()

    def test_initial_save_failure_releases_lock_and_does_not_connect(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with mock.patch.object(StateFile, "_save", side_effect=OSError("disk error")), \
                    mock.patch.object(core, "_connect_and_listen") as connect:
                with self.assertRaises(StatePersistenceError):
                    core.run_client("https://odoo", "prod", "u", "p", "LBL11", state_file=filename)
                connect.assert_not_called()
            with StateFile(filename) as storage:
                self.assertEqual(storage.load(), {"last": None, "seen": []})

    def test_write_failure_recovers_while_idle_without_reprinting(self):
        job = {"id": 8, "message": {"type": "print_job", "payload": JOB}}
        sock = FakeSocket([
            json.dumps([job]),
            websocket.WebSocketTimeoutException(),
            json.dumps([job]),
        ])
        failures = []
        original_save = StateFile._save

        def flaky_save(storage, state):
            if state["last"] == 8:
                if len(failures) < 2:
                    failures.append(state["last"])
                    raise OSError("temporary disk error")
                self.assertEqual(sock.pings, 1)
            original_save(storage, state)

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            auth_result = {"bus_info": {"last_id": 7}}
            with mock.patch.object(core.requests, "Session", side_effect=[_session_mock(auth_result), KeyboardInterrupt]), \
                    mock.patch.object(core.websocket, "create_connection", return_value=sock), \
                    mock.patch.object(core, "process_print_job") as printed, \
                    mock.patch.object(core.time, "sleep"), \
                    mock.patch.object(StateFile, "_save", autospec=True, side_effect=flaky_save), \
                    self.assertLogs(core._logger, level="INFO") as logs:
                core.run_client("https://odoo", "prod", "u", "p", "LBL11", state_file=filename)
            printed.assert_called_once_with(JOB)
            self.assertEqual(failures, [8, 8])
            self.assertEqual(sock.pings, 1)
            self.assertIn("keeping state in memory", "\n".join(logs.output))
            self.assertIn("Persistent print state recovered", "\n".join(logs.output))
            with StateFile(filename) as storage:
                self.assertEqual(storage.load(), {"last": 8, "seen": [8]})

    def test_write_failure_survives_reconnect_and_saves_latest_cursor(self):
        job = {"id": 8, "message": {"type": "print_job", "payload": JOB}}
        new_payload = dict(JOB, printer_name="LBL12")
        new_job = {"id": 9, "message": {"type": "print_job", "payload": new_payload}}
        first_socket = FakeSocket([json.dumps([job])])
        second_socket = FakeSocket([json.dumps([job, new_job])])
        original_save = StateFile._save

        def flaky_save(storage, state):
            if state["last"] == 8:
                raise OSError("temporary disk error")
            original_save(storage, state)

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with mock.patch.object(core.requests, "Session", side_effect=[
                        _session_mock({"bus_info": {"last_id": 7}}),
                        _session_mock({"bus_info": {"last_id": 9}}),
                        KeyboardInterrupt,
                    ]), \
                    mock.patch.object(core.websocket, "create_connection", side_effect=[first_socket, second_socket]), \
                    mock.patch.object(core, "process_print_job") as printed, \
                    mock.patch.object(core.time, "sleep"), \
                    mock.patch.object(StateFile, "_save", autospec=True, side_effect=flaky_save), \
                    self.assertLogs(core._logger, level="INFO"):
                core.run_client("https://odoo", "prod", "u", "p", "LBL11", state_file=filename)
            self.assertEqual(second_socket.sent[0]["data"]["last"], 8)
            self.assertEqual(printed.call_args_list, [mock.call(JOB), mock.call(new_payload)])
            with StateFile(filename) as storage:
                self.assertEqual(storage.load(), {"last": 9, "seen": [8, 9]})

    def test_dirty_state_retried_on_shutdown(self):
        original_save = StateFile._save
        failures = []

        def flaky_save(storage, state):
            if state["last"] == 42 and not failures:
                failures.append(42)
                raise OSError("temporary disk error")
            original_save(storage, state)

        def fake_connect(*args, **kwargs):
            kwargs["state"]["last"] = 42
            kwargs["persist"]()
            raise KeyboardInterrupt()

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with mock.patch.object(core, "_connect_and_listen", side_effect=fake_connect), \
                    mock.patch.object(StateFile, "_save", autospec=True, side_effect=flaky_save), \
                    self.assertLogs(core._logger, level="INFO"):
                core.run_client("https://odoo", "prod", "u", "p", "LBL11", state_file=filename)
            with StateFile(filename) as storage:
                self.assertEqual(storage.load()["last"], 42)
            self.assertEqual(failures, [42])

    def test_shutdown_with_unsaved_state_preserves_previous_file(self):
        original_save = StateFile._save

        def always_failing_save(storage, state):
            if state["last"] == 42:
                raise OSError("persistent disk error")
            original_save(storage, state)

        def fake_connect(*args, **kwargs):
            kwargs["state"]["last"] = 42
            kwargs["persist"]()
            raise KeyboardInterrupt()

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with mock.patch.object(core, "_connect_and_listen", side_effect=fake_connect), \
                    mock.patch.object(StateFile, "_save", autospec=True, side_effect=always_failing_save), \
                    self.assertLogs(core._logger, level="ERROR") as logs:
                core.run_client("https://odoo", "prod", "u", "p", "LBL11", state_file=filename)
            self.assertIn("restarting may replay jobs", "\n".join(logs.output))
            with StateFile(filename) as storage:
                self.assertEqual(storage.load(), {"last": None, "seen": []})


class StateFileTest(unittest.TestCase):
    def test_state_file_is_scoped_and_contains_only_ids(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            "os.environ", {"XDG_STATE_HOME": directory}
        ):
            first = StateFile.default_filename("https://odoo", "prod", "LBL11")
            self.assertEqual(first, StateFile.default_filename("https://odoo/", "prod", "LBL11"))
            self.assertNotEqual(first, StateFile.default_filename("https://odoo", "prod", "LBL12"))
            self.assertNotEqual(first, StateFile.default_filename("https://odoo", "accept", "LBL11"))
            self.assertNotEqual(first, StateFile.default_filename("https://other", "prod", "LBL11"))
            with StateFile(url="https://odoo", db="prod", channel="LBL11") as storage:
                self.assertEqual(storage.filename, first)
                storage.save({"last": 7, "seen": [7]})
            self.assertEqual(json.loads(first.read_text()), {"last": 7, "seen": [7]})
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)

    def test_corrupt_state_refuses_to_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            for corrupt in ('{"last": false, "seen": []}', '{"seen": []}', '{'):
                filename.write_text(corrupt)
                with StateFile(filename) as storage, self.assertRaises(ValueError):
                    storage.load()
                self.assertEqual(filename.read_text(), corrupt)

    def test_lock_survives_atomic_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with StateFile(filename) as storage:
                storage.save({"last": 1, "seen": [1]})
                storage.save({"last": 2, "seen": [1, 2]})
                with self.assertRaisesRegex(StatePersistenceError, "already in use"):
                    with StateFile(filename):
                        self.fail("A second client acquired the lock")
                # Another channel's file can still be used.
                with StateFile(Path(directory) / "other.json") as other:
                    other.save({"last": 3, "seen": [3]})
            with StateFile(filename) as storage:
                self.assertEqual(storage.load(), {"last": 2, "seen": [1, 2]})

    def test_lock_released_when_process_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            script = (
                "import sys; from odoo_print_client.state import StateFile; "
                "s = StateFile(sys.argv[1]); s.__enter__(); "
                "s.save({'last': 8, 'seen': [8]}); print('locked', flush=True); "
                "sys.stdin.read()"
            )
            with subprocess.Popen(
                [sys.executable, "-c", script, str(filename)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, universal_newlines=True,
            ) as process:
                try:
                    self.assertEqual(process.stdout.readline().strip(), "locked")
                    with self.assertRaisesRegex(StatePersistenceError, "already in use"):
                        with StateFile(filename):
                            self.fail("A second process acquired the lock")
                finally:
                    process.kill()
                    process.wait(timeout=5)
            with StateFile(filename) as storage:
                self.assertEqual(storage.load(), {"last": 8, "seen": [8]})

    def test_atomic_save_failure_preserves_old_state_and_removes_temp_file(self):
        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory) / "cursor.json"
            with StateFile(filename) as storage:
                initial = {"last": 1, "seen": [1]}
                storage.save(initial)
                with mock.patch("odoo_print_client.state.os.replace", side_effect=OSError("disk error")):
                    with self.assertRaises(StatePersistenceError):
                        storage.save({"last": 2, "seen": [1, 2]})
                self.assertEqual(storage.load(), initial)
                self.assertEqual(
                    {path.name for path in filename.parent.iterdir()},
                    {"cursor.json", "cursor.json.lock"},
                )


if __name__ == "__main__":
    unittest.main()
