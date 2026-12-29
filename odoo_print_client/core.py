import base64
import json
import logging
import subprocess
import time
import requests
import websocket
import ssl
from urllib.parse import urlsplit

_logger = logging.getLogger(__name__)


def process_print_job(payload_dict):
    """
    Validates the payload and pipes the file bytes directly from memory
    into the CUPS spooler via stdin, ensuring zero footprint on disk.
    Supports PDF and ZPL (.txt) file types.
    """
    _logger.info("New print job received")
    printer_name = payload_dict.get("printer_name", "")
    file_data_b64 = payload_dict.get("file_data", "")
    file_type = payload_dict.get("file_type", "pdf").lower()

    if not file_data_b64:
        _logger.error("Incomplete payload. Missing file data.")
        return

    try:
        file_bytes = base64.b64decode(file_data_b64, validate=True)
    except Exception:
        _logger.error("Security Error: Content is not valid Base64.")
        return

    if file_type in ["qweb-text", "raw"]:
        _print_zpl(file_bytes, printer_name)
    elif file_type in ["qweb-pdf", "pdf"]:
        _print_pdf(file_bytes, printer_name)
    else:
        _logger.error("SECURITY ALERT: Unsupported file type '%s'. Aborting.", file_type)


def _print_pdf(pdf_bytes, printer_name):
    if not pdf_bytes.startswith(b"%PDF"):
        _logger.error("SECURITY ALERT: The sent file is NOT a real PDF. Aborting.")
        return

    target = printer_name or "Default"
    _logger.info("Sending PDF from RAM to printer: %s", target)
    cmd = ["lp"]
    if printer_name:
        cmd.extend(["-d", printer_name])

    try:
        _logger.debug("Executing command: %s", " ".join(cmd))
        subprocess.run(cmd, input=pdf_bytes, check=True)
        _logger.info("PDF print job successfully queued in CUPS (zero disk footprint)")
    except subprocess.CalledProcessError as e:
        _logger.error("CUPS error during printing: %s", e)
    except FileNotFoundError:
        _logger.error("'lp' command not found. Is CUPS installed?")
    except Exception as e:
        _logger.exception("Unexpected error during PDF printing: %s", e)


def _print_zpl(zpl_bytes, printer_name):
    if not zpl_bytes.lstrip().startswith(b"^XA"):
        _logger.error("SECURITY ALERT: The sent file does not look like valid ZPL (missing ^XA). Aborting.")
        return

    target = printer_name or "Default"
    _logger.info("Sending ZPL from RAM to printer: %s (raw mode)", target)
    cmd = ["lp", "-o", "raw"]
    if printer_name:
        cmd.extend(["-d", printer_name])

    try:
        _logger.debug("Executing command: %s", " ".join(cmd))
        subprocess.run(cmd, input=zpl_bytes, check=True)
        _logger.info("ZPL print job successfully queued in CUPS (zero disk footprint)")
    except subprocess.CalledProcessError as e:
        _logger.error("CUPS error during printing: %s", e)
    except FileNotFoundError:
        _logger.error("'lp' command not found. Is CUPS installed?")
    except Exception as e:
        _logger.exception("Unexpected error during ZPL printing: %s", e)


_RETRY_DELAYS = [5, 10, 30, 60, 120]
DEFAULT_PING_INTERVAL = 30


def _validate_key_auth(url, user, password, websocket_api_key, ssl_verify):
    if not websocket_api_key:
        return
    if user or password:
        raise ValueError("Use either username/password or a WebSocket API key, not both.")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username
        or parsed.password or parsed.query or parsed.fragment or not ssl_verify
    ):
        raise ValueError("WebSocket API key authentication requires verified HTTPS.")


def _authenticate_websocket_key(session, url, db, key):
    # Select the database using an anonymous session. No key is sent here.
    selection = session.get(
        f"{url}/web/login", params={"db": db}, allow_redirects=False, timeout=30,
    )
    selection.raise_for_status()
    # Use the existing notification route to verify the header and establish
    # the initial cursor. No user session or custom authentication route.
    response = session.post(
        f"{url}/websocket/peek_notifications",
        headers={"Authorization": f"Bearer {key}"},
        json={"jsonrpc": "2.0", "method": "call",
              "params": {"channels": [], "last": None, "is_first_poll": True}},
        allow_redirects=False,
        timeout=30,
    )
    if response.is_redirect:
        raise RuntimeError("WebSocket API key authentication must not redirect.")
    response.raise_for_status()
    data = response.json()
    result = data.get("result") if isinstance(data, dict) else None
    if not isinstance(result, dict) or "error" in data:
        raise RuntimeError("WebSocket API key authentication failed.")
    last_id = result.get("last_id")
    if type(last_id) is not int or last_id < 0:
        raise RuntimeError("WebSocket API key authentication returned no valid bus cursor.")
    return last_id


def run_client(url, db, user, password, channel, ssl_verify=True,
               ping_interval=DEFAULT_PING_INTERVAL, websocket_api_key=None):
    """
    Authenticates with Odoo and starts the WebSocket listening loop.
    Reconnects automatically on failure with exponential backoff. The backoff
    is reset every time a connection is successfully established, so a healthy
    client that gets disconnected reconnects quickly instead of waiting for the
    longest delay. Every reconnection subscribes from the last bus notification
    id received, so the jobs Odoo sent while the client was disconnected are
    delivered on reconnection instead of being lost (a subscription from 0 only
    replays the last 50 seconds of the bus).
    """
    _validate_key_auth(url, user, password, websocket_api_key, ssl_verify)
    attempt = 0
    state = {"last": None if websocket_api_key else 0}
    while True:
        connected = False

        def _on_connected():
            nonlocal connected
            connected = True

        try:
            _connect_and_listen(
                url, db, user, password, channel,
                ssl_verify=ssl_verify,
                ping_interval=ping_interval,
                on_connected=_on_connected,
                state=state,
                websocket_api_key=websocket_api_key,
            )
            _logger.info("Connection closed by server.")
        except KeyboardInterrupt:
            _logger.info("Shutting down.")
            break
        except Exception as e:
            if websocket_api_key:
                _logger.error("WebSocket connection failed: %s", type(e).__name__)
            else:
                _logger.error("Unexpected error: %s", e)

        if connected:
            attempt = 0
        delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
        _logger.info("Reconnecting in %d seconds... (attempt %d)", delay, attempt + 1)
        time.sleep(delay)
        attempt += 1


def _connect_and_listen(url, db, user, password, channel, ssl_verify=True,
                        ping_interval=DEFAULT_PING_INTERVAL, on_connected=None,
                        state=None, websocket_api_key=None):
    """
    One connection: authenticate, subscribe to the channel from the last
    notification id in `state` and dispatch print jobs until the socket
    closes. `state["last"]` is updated with every notification id received, so
    the caller can resume from it on the next connection.
    """
    _validate_key_auth(url, user, password, websocket_api_key, ssl_verify)
    url = url.rstrip("/")
    if state is None:
        state = {"last": None if websocket_api_key else 0}
    auth_payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {"db": db, "login": user, "password": password}
    }

    _logger.info("Authenticating with Odoo at %s (DB: %s)...", url, db)
    with requests.Session() as session:
        session.verify = ssl_verify
        if websocket_api_key:
            bus_last = _authenticate_websocket_key(session, url, db, websocket_api_key)
        else:
            resp = session.post(f"{url}/web/session/authenticate", json=auth_payload)
            resp.raise_for_status()
        session_id = session.cookies.get("session_id")

    if not session_id:
        raise RuntimeError("Could not obtain session_id. Check credentials.")

    if websocket_api_key and (state["last"] is None or state["last"] > bus_last):
        state["last"] = bus_last

    parsed_url = urlsplit(url)
    ws_url = parsed_url._replace(
        scheme="wss" if parsed_url.scheme == "https" else "ws",
        path=parsed_url.path + "/websocket",
    ).geturl()
    _logger.info("Connecting to WebSocket at %s...", ws_url)

    socket_sslopt = {"cert_reqs": ssl.CERT_NONE} if not ssl_verify else {}
    socket_options = {
        "cookie": f"session_id={session_id}",
        "sslopt": socket_sslopt,
        "timeout": ping_interval,
    }
    if websocket_api_key:
        socket_options.update(
            header=[f"Authorization: Bearer {websocket_api_key}"],
            redirect_limit=0,
        )
    socket = websocket.create_connection(ws_url, **socket_options)
    try:
        socket.send(json.dumps({
            'event_name': 'subscribe',
            'data': {
                'channels': [channel], 'last': state["last"],
                **({'check_outdated': False} if websocket_api_key else {}),
            }
        }))

        if state["last"]:
            _logger.info("Connected and listening on '%s' channel, resuming after notification %d...", channel, state["last"])
        else:
            _logger.info("Connected and listening on '%s' channel...", channel)
        if on_connected:
            on_connected()

        while True:
            try:
                raw_message = socket.recv()
            except websocket.WebSocketTimeoutException:
                _logger.debug("No traffic for %ds, sending ping", ping_interval)
                socket.ping()
                continue
            if not raw_message:
                if not socket.connected:
                    return
                continue
            try:
                data = json.loads(raw_message)
            except json.JSONDecodeError:
                continue

            if isinstance(data, list):
                for event in data:
                    if not isinstance(event, dict):
                        continue
                    event_id = event.get("id")
                    if isinstance(event_id, int) and event_id > state["last"]:
                        state["last"] = event_id
                    bus_message = event.get("message", {})
                    if isinstance(bus_message, dict) and bus_message.get("type") == "print_job":
                        real_payload = bus_message.get("payload", {})
                        if "file_data" in real_payload:
                            process_print_job(real_payload)
    finally:
        socket.close()
