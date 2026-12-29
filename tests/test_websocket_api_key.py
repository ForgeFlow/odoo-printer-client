import json
import unittest
from unittest import mock

import websocket

from odoo_print_client import core


class Socket:
    def __init__(self, frames=()):
        self.frames = iter(frames)
        self.sent = []

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self):
        try:
            return next(self.frames)
        except StopIteration:
            raise websocket.WebSocketConnectionClosedException() from None

    def close(self):
        pass


def session_mock(result=None):
    session = mock.MagicMock()
    session.__enter__.return_value = session
    session.cookies.get.return_value = "anonymous-sid"
    session.post.return_value.is_redirect = False
    session.post.return_value.json.return_value = (
        {"result": {"last_id": 15}} if result is None else result
    )
    return session


class WebsocketAPIKeyTest(unittest.TestCase):
    def connect(self, session, sock, state=None):
        with mock.patch.object(core.requests, "Session", return_value=session), \
                mock.patch.object(core.websocket, "create_connection", return_value=sock) as connect:
            with self.assertRaises(websocket.WebSocketConnectionClosedException):
                core._connect_and_listen(
                    "https://odoo/", "test", None, None, "LBL",
                    state=state, websocket_api_key="test-key",
                )
        return connect

    def test_direct_bearer_and_initial_cursor(self):
        session = session_mock()
        sock = Socket()
        self.connect(session, sock)
        session.get.assert_called_once_with(
            "https://odoo/web/login", params={"db": "test"},
            allow_redirects=False, timeout=30,
        )
        session.post.assert_called_once_with(
            "https://odoo/websocket/peek_notifications",
            headers={"Authorization": "Bearer test-key"},
            json={"jsonrpc": "2.0", "method": "call",
                  "params": {"channels": [], "last": None, "is_first_poll": True}},
            allow_redirects=False, timeout=30,
        )
        self.assertEqual(sock.sent[0]["data"]["last"], 15)

    def test_socket_uses_header_and_no_redirect(self):
        connect = self.connect(session_mock(), Socket())
        connect.assert_called_once_with(
            "wss://odoo/websocket", cookie="session_id=anonymous-sid",
            header=["Authorization: Bearer test-key"], redirect_limit=0,
            sslopt={}, timeout=core.DEFAULT_PING_INTERVAL,
        )

    def test_reconnect_keeps_cursor_instead_of_advancing_to_server_head(self):
        sock = Socket()
        self.connect(session_mock({"result": {"last_id": 100}}), sock, {"last": 22})
        self.assertEqual(sock.sent[0]["data"]["last"], 22)

    def test_database_restore_clamps_cursor(self):
        sock = Socket()
        self.connect(session_mock({"result": {"last_id": 10}}), sock, {"last": 22})
        self.assertEqual(sock.sent[0]["data"]["last"], 10)

    def test_reject_invalid_preflight(self):
        for response in (
            {"error": {}}, {"result": {}}, {"result": {"last_id": True}},
            {"result": {"last_id": -1}}, {"result": {"last_id": 1}, "error": {}},
        ):
            with self.subTest(response=response), \
                    mock.patch.object(core.requests, "Session", return_value=session_mock(response)), \
                    mock.patch.object(core.websocket, "create_connection") as connect:
                with self.assertRaises(RuntimeError):
                    core._connect_and_listen(
                        "https://odoo", "test", None, None, "LBL",
                        websocket_api_key="test-key",
                    )
                connect.assert_not_called()

    def test_preflight_refuses_redirect(self):
        session = session_mock()
        session.post.return_value.is_redirect = True
        with mock.patch.object(core.requests, "Session", return_value=session), \
                mock.patch.object(core.websocket, "create_connection") as connect:
            with self.assertRaisesRegex(RuntimeError, "must not redirect"):
                core._connect_and_listen(
                    "https://odoo", "test", None, None, "LBL",
                    websocket_api_key="test-key",
                )
            connect.assert_not_called()

    def test_missing_anonymous_cookie_refuses_connection(self):
        session = session_mock()
        session.cookies.get.return_value = None
        with mock.patch.object(core.requests, "Session", return_value=session), \
                mock.patch.object(core.websocket, "create_connection") as connect:
            with self.assertRaisesRegex(RuntimeError, "session_id"):
                core._connect_and_listen(
                    "https://odoo", "test", None, None, "LBL",
                    websocket_api_key="test-key",
                )
            connect.assert_not_called()

    def test_reject_mixed_credentials_and_insecure_transport(self):
        for url, user, password, verify in (
            ("http://odoo", None, None, True),
            ("https://odoo", None, None, False),
            ("https://odoo", "user", "password", True),
            ("https://user:password@odoo", None, None, True),
        ):
            with self.subTest(url=url, verify=verify), \
                    mock.patch.object(core.requests, "Session") as session:
                with self.assertRaises(ValueError):
                    core.run_client(
                        url, "test", user, password, "LBL",
                        ssl_verify=verify, websocket_api_key="test-key",
                    )
                session.assert_not_called()

class AuthenticationOptionsTest(unittest.TestCase):
    def test_key_cli_and_password_cli(self):
        from odoo_print_client import cli

        for extra in ({"ODOO_WEBSOCKET_API_KEY": "test-key"},
                      {"ODOO_USER": "user", "ODOO_PASSWORD": "password"}):
            with mock.patch.dict("os.environ", {
                "ODOO_URL": "https://odoo", "ODOO_DB": "test", "ODOO_CHANNEL": "LBL",
                **extra,
            }, clear=True), mock.patch("sys.argv", ["odoo-printer"]), \
                    mock.patch.object(cli, "load_dotenv"), \
                    mock.patch.object(cli, "run_client") as run:
                cli.main()
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["websocket_api_key"],
                                 extra.get("ODOO_WEBSOCKET_API_KEY"))

    def test_cli_refuses_both_methods(self):
        from odoo_print_client import cli

        with mock.patch.dict("os.environ", {
            "ODOO_URL": "https://odoo", "ODOO_DB": "test", "ODOO_CHANNEL": "LBL",
            "ODOO_WEBSOCKET_API_KEY": "test-key", "ODOO_USER": "user",
            "ODOO_PASSWORD": "password",
        }, clear=True), mock.patch("sys.argv", ["odoo-printer"]), \
                mock.patch.object(cli, "load_dotenv"), \
                mock.patch.object(cli, "run_client") as run, \
                mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit):
                cli.main()
            run.assert_not_called()
