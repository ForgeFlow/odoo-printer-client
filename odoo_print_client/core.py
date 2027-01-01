import base64
import json
import logging
import subprocess
import time
import requests
import websocket
import ssl

from .state import StateFile, StatePersistenceError, is_notification_id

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
_RECENT_PRINT_IDS = 4096


def run_client(url, db, user, password, channel, ssl_verify=True,
               ping_interval=DEFAULT_PING_INTERVAL, state_file=None,
               remote_jobs=False, poll_interval=5):
    """
    Authenticates with Odoo and starts the WebSocket listening loop.
    Reconnects automatically on failure with exponential backoff. The backoff
    is reset every time a connection is successfully established, so a healthy
    client that gets disconnected reconnects quickly instead of waiting for the
    longest delay. Every reconnection subscribes from the last bus notification
    id received, including after a process restart. The cursor is stored
    locally; the server's bus retention bounds how long offline jobs survive.
    """
    if remote_jobs:
        if state_file:
            raise ValueError("Remote jobs do not use a state file.")
        return _run_remote_client(url, db, user, password, channel, ssl_verify,
                                  ping_interval, poll_interval)
    with StateFile(state_file or None, url=url, db=db, channel=channel) as storage:
        state = storage.load()
        # Fail before printing if state cannot be read or written at startup.
        storage.save(state)
        dirty = False
        save_failed = False

        def retry_persist():
            nonlocal dirty, save_failed
            if not dirty:
                return
            try:
                storage.save(state)
            except StatePersistenceError as exc:
                if not save_failed:
                    _logger.error("%s; keeping state in memory and retrying", exc)
                save_failed = True
            else:
                if save_failed:
                    _logger.info("Persistent print state recovered.")
                dirty = save_failed = False

        def persist():
            nonlocal dirty
            dirty = True
            retry_persist()

        attempt = 0
        try:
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
                        persist=persist,
                        retry_persist=retry_persist,
                    )
                    _logger.info("Connection closed by server.")
                except Exception as e:
                    _logger.error("Unexpected error: %s", e)

                retry_persist()
                if connected:
                    attempt = 0
                delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                _logger.info("Reconnecting in %d seconds... (attempt %d)", delay, attempt + 1)
                time.sleep(delay)
                attempt += 1
        except KeyboardInterrupt:
            _logger.info("Shutting down.")
        finally:
            retry_persist()
            if dirty:
                _logger.error("Print state is still unsaved; restarting may replay jobs.")


def _run_remote_client(url, db, user, password, channel, ssl_verify,
                       ping_interval, poll_interval):
    from .remote import RemoteJobs

    url = url.rstrip("/")
    # This cursor is only for WebSocket wake-ups, not print delivery.
    state = {"last": None, "seen": []}
    attempt = 0
    with RemoteJobs(url, db, user, password, ssl_verify, poll_interval) as worker:
        try:
            while True:
                connected = False

                def on_connected():
                    nonlocal connected
                    connected = True
                    worker.wake()

                try:
                    _connect_and_listen(
                        url, db, user, password, channel,
                        ssl_verify=ssl_verify, ping_interval=ping_interval,
                        on_connected=on_connected, state=state,
                        remote_wake=worker.wake,
                    )
                except Exception as exc:
                    _logger.error("WebSocket wake-up connection failed: %s", exc)
                if connected:
                    attempt = 0
                delay = _RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)]
                time.sleep(delay)
                attempt += 1
        except KeyboardInterrupt:
            _logger.info("Shutting down remote job worker.")


def _connect_and_listen(url, db, user, password, channel, ssl_verify=True,
                        ping_interval=DEFAULT_PING_INTERVAL, on_connected=None,
                        state=None, persist=None, retry_persist=None, remote_wake=None):
    """
    One connection: authenticate, subscribe to the channel from the last
    notification id in `state` and dispatch print jobs until the socket
    closes. The caller retains the cursor and recent handled print IDs,
    and persists them after every handled notification.
    """
    if state is None:
        state = {"last": None, "seen": []}
    state.setdefault("last", None)
    state.setdefault("seen", [])
    persist = persist or (lambda: None)
    retry_persist = retry_persist or (lambda: None)
    auth_payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {"db": db, "login": user, "password": password}
    }

    _logger.info("Authenticating with Odoo at %s (DB: %s)...", url, db)
    with requests.Session() as session:
        session.verify = ssl_verify
        resp = session.post(f"{url}/web/session/authenticate", json=auth_payload)
        resp.raise_for_status()
        auth_result = resp.json().get("result") or {}
        session_id = session.cookies.get("session_id")

    if not session_id:
        raise RuntimeError("Could not obtain session_id. Check credentials.")

    # Odoo 20 provides a current bus cursor at authentication. Use it only
    # on first startup (or if a restored database has a lower current ID);
    # never advance a valid persisted cursor past jobs sent while offline.
    bus_last = (auth_result.get("bus_info") or {}).get("last_id")
    if state["last"] is None:
        state["last"] = bus_last if is_notification_id(bus_last) else 0
        persist()
    elif is_notification_id(bus_last) and state["last"] > bus_last:
        state["last"] = bus_last
        state["seen"] = []
        persist()

    ws_url = url.replace("http", "ws").replace("https", "wss") + "/websocket"
    _logger.info("Connecting to WebSocket at %s...", ws_url)

    socket_sslopt = {"cert_reqs": ssl.CERT_NONE} if not ssl_verify else {}
    socket = websocket.create_connection(
        ws_url,
        cookie=f"session_id={session_id}",
        sslopt=socket_sslopt,
        timeout=ping_interval,
    )
    try:
        socket.send(json.dumps({
            'event_name': 'subscribe',
            'data': {
                'channels': [channel],
                'last': state["last"],
                # Required by Odoo 20; older releases ignore this field.
                'check_outdated': False,
            }
        }))

        if state["last"]:
            _logger.info("Connected and listening on '%s' channel, resuming after notification %d...", channel, state["last"])
        else:
            _logger.info("Connected and listening on '%s' channel...", channel)
        if on_connected:
            on_connected()

        while True:
            # Also retry dirty state while idle, without rewriting clean state.
            retry_persist()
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
                    if event.get("internal") and event.get("type") == "bus/last_id_reset":
                        reset_id = event.get("payload")
                        if is_notification_id(reset_id):
                            state["last"] = reset_id
                            state["seen"] = []
                            persist()
                        continue

                    event_id = event.get("id")
                    if not is_notification_id(event_id):
                        continue
                    bus_message = event.get("message", {})
                    if isinstance(bus_message, dict) and bus_message.get("type") == "print_job":
                        real_payload = bus_message.get("payload", {})
                        if remote_wake is not None:
                            if isinstance(real_payload, dict) and real_payload.get("job_uuid"):
                                remote_wake()
                            elif isinstance(real_payload, dict) and "file_data" in real_payload:
                                _logger.warning("Legacy print job ignored in remote job mode.")
                            state["last"] = max(state["last"], event_id)
                            continue
                        if (
                            isinstance(real_payload, dict)
                            and "file_data" in real_payload
                            and event_id not in state["seen"]
                        ):
                            process_print_job(real_payload)
                            # Deduplicate actual IDs, rather than dropping every
                            # lower ID: a lower, unseen ID can be a late notification.
                            state["seen"].append(event_id)
                            del state["seen"][:-_RECENT_PRINT_IDS]
                            state["last"] = max(state["last"], event_id)
                            persist()
                            continue
                    if event_id > state["last"]:
                        state["last"] = event_id
                        persist()
    finally:
        socket.close()
