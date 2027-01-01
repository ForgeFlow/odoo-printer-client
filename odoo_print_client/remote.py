"""Reconcile durable Odoo print jobs with the local CUPS spooler."""
import base64
import logging
import os
import re
import subprocess
import threading
from uuid import UUID, uuid4

import requests

_logger = logging.getLogger(__name__)
_CUPS_STATES = {3: "processing", 4: "processing", 5: "processing",
                6: "processing", 7: "canceled", 8: "aborted", 9: "completed"}
_TIMEOUT = 15


def job_title(job_uuid):
    return "odoo-" + str(UUID(job_uuid))


class RemoteJobs:
    def __init__(self, url, db, user, password, ssl_verify=True,
                 poll_interval=5, cups_module=None):
        if poll_interval < 1:
            raise ValueError("Remote job poll interval must be at least one second.")
        if cups_module is None:
            try:
                import cups as cups_module
            except ImportError as exc:
                raise RuntimeError("Install odoo-print-client[remote] for remote jobs.") from exc
        self.cups = cups_module
        self.url = url.rstrip("/")
        self.credentials = {"db": db, "login": user, "password": password}
        self.session = requests.Session()
        self.session.verify = ssl_verify
        self.poll_interval = poll_interval
        self._authenticated = False
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self.wake()
        self._thread.join(timeout=90)
        if self._thread.is_alive():
            _logger.warning("Remote job worker did not stop; inspect claimed jobs in Odoo.")
        else:
            self.session.close()

    def wake(self):
        self._wake.set()

    def _request(self, route, params):
        response = self.session.post(
            self.url + route,
            json={"jsonrpc": "2.0", "method": "call", "id": 1, "params": params},
            timeout=_TIMEOUT,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise RuntimeError("Odoo RPC redirect refused.")
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("Invalid Odoo RPC response.")
        return data

    def _authenticate(self):
        self.session.cookies.clear()
        self._authenticated = False
        data = self._request("/web/session/authenticate", self.credentials)
        result = data.get("result") or {}
        if data.get("error") or not result.get("uid") or not self.session.cookies.get("session_id"):
            raise RuntimeError("Odoo remote job authentication failed.")
        self._authenticated = True

    def rpc(self, action, **params):
        for attempt in range(2):
            if not self._authenticated:
                self._authenticate()
            try:
                data = self._request("/printing/websocket/job/" + action, params)
            except requests.HTTPError as exc:
                if attempt == 0 and exc.response is not None and exc.response.status_code == 401:
                    self._authenticated = False
                    continue
                raise
            error = data.get("error")
            if error:
                if attempt == 0 and isinstance(error, dict) and error.get("code") == 100:
                    self._authenticated = False
                    continue
                # Do not log RPC traceback or report contents.
                raise RuntimeError("Odoo rejected remote job operation: " + action)
            if "result" not in data:
                raise RuntimeError("Missing Odoo remote job result.")
            return data["result"]
        raise RuntimeError("Odoo remote job session expired.")

    def _jobs(self):
        after_id = 0
        while True:
            rows = self.rpc("list", after_id=after_id)
            if not isinstance(rows, list):
                raise RuntimeError("Invalid remote job list.")
            if not rows:
                return
            for row in rows:
                if type(row.get("id")) is not int or row["id"] <= after_id:
                    raise RuntimeError("Invalid remote job pagination.")
                after_id = row["id"]
                yield row

    def _claim(self, job_uuid):
        token = str(uuid4())
        # A lost HTTP response can be retried with the same token only
        # before any attempt to submit to CUPS.
        for attempt in range(2):
            try:
                return self.rpc("claim", job_uuid=job_uuid, token=token)
            except requests.RequestException:
                if attempt:
                    raise

    def _report(self, job_uuid, state, cups_job_id=None, reason=None):
        result = self.rpc("state", job_uuid=job_uuid, state=state,
                          cups_job_id=cups_job_id, reason=reason)
        if result is not True:
            _logger.warning("Odoo did not accept state %s for job %s.", state, job_uuid)

    def _observe(self, job, cups_jobs):
        title = job_title(job["job_uuid"])
        matches = [(job_id, attrs) for job_id, attrs in cups_jobs.items()
                   if attrs.get("job-name") == title]
        if len(matches) > 1:
            _logger.error("Multiple CUPS jobs for %s; manual inspection required.", title)
            return True
        if not matches:
            return False
        cups_id, attrs = matches[0]
        state = _CUPS_STATES.get(attrs.get("job-state"))
        if state:
            reasons = attrs.get("job-state-reasons") or ""
            if isinstance(reasons, (list, tuple)):
                reasons = ", ".join(str(reason) for reason in reasons)
            reason = str(reasons)[:1024]
            if (state != job["state"] or cups_id != job.get("cups_job_id")
                    or reason != (job.get("reason") or "")):
                self._report(job["job_uuid"], state, cups_id, reason)
        return True

    def _submit(self, job_uuid, payload):
        try:
            if payload["job_uuid"] != job_uuid:
                raise ValueError("Wrong job UUID")
            content = base64.b64decode(payload["file_data"], validate=True)
            kind = payload["file_type"].lower()
            printer = payload.get("printer_name") or ""
            if not isinstance(printer, str) or "\x00" in printer:
                raise ValueError("Invalid printer")
            cmd = ["lp", "-t", job_title(job_uuid)]
            if printer:
                cmd.extend(["-d", printer])
            if kind in ("raw", "qweb-text") and content.lstrip().startswith(b"^XA"):
                cmd.extend(["-o", "raw"])
            elif kind not in ("pdf", "qweb-pdf") or not content.startswith(b"%PDF"):
                raise ValueError("Invalid print document")
        except (KeyError, ValueError, TypeError, AttributeError):
            self._report(job_uuid, "aborted", reason="Invalid print document or printer.")
            return

        try:
            result = subprocess.run(
                cmd, input=content, check=True, capture_output=True, timeout=60,
                env=dict(os.environ, LC_ALL="C"),
            )
        except FileNotFoundError:
            self._report(job_uuid, "aborted", reason="CUPS lp command was not found.")
            return
        except (subprocess.SubprocessError, OSError):
            # lp may have handed off the job before its response was lost.
            # Leave it claimed and recover via the CUPS UUID, never resubmit.
            self._report(job_uuid, "processing", reason="CUPS submission outcome uncertain.")
            return
        match = re.search(rb"request id is \S+-(\d+)\b", result.stdout)
        if match:
            self._report(job_uuid, "processing", int(match.group(1)), "Queued in CUPS.")
        else:
            self._report(job_uuid, "processing", reason="CUPS job ID unavailable.")

    def poll(self):
        # Fail before claiming anything if CUPS cannot be reached.
        cups_jobs = self.cups.Connection().getJobs(
            which_jobs="all",
            my_jobs=True,
            requested_attributes=["job-id", "job-name", "job-state", "job-state-reasons"],
        )
        for job in self._jobs():
            if self._stop.is_set():
                return
            job_uuid = job["job_uuid"]
            if job["state"] == "processing":
                self._observe(job, cups_jobs)
            elif job["state"] == "pending":
                result = self._claim(job_uuid)
                if result.get("status") != "claimed":
                    continue
                job["state"] = "processing"
                # Also reconcile a pending record restored from an older DB
                # snapshot if CUPS still retains the matching job title.
                if not self._observe(job, cups_jobs):
                    self._submit(job_uuid, result["payload"])

    def _run(self):
        failed = False
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.poll()
            except Exception as exc:
                if not failed:
                    _logger.error("Remote job reconciliation failed (%s); will retry.",
                                  type(exc).__name__)
                failed = True
            else:
                if failed:
                    _logger.info("Remote job reconciliation recovered.")
                failed = False
            self._wake.wait(self.poll_interval)
