# Odoo Local Print Client

A secure, zero-footprint local printing client for Odoo. This client connects to your Odoo instance via WebSockets, listens for print jobs on the Odoo Bus, and pipes documents directly to your local Linux print spooler (CUPS) without ever saving files to disk.

## Features

* **Zero Footprint (In-Memory Printing):** Documents are decoded in RAM and piped directly to `stdin` of the OS print command. No temporary files are created, ensuring maximum data privacy (GDPR compliant).
* **PDF and ZPL support:** Handles standard PDF documents as well as ZPL label files (sent raw to label printers such as Zebra).
* **High Security:**
  * Validates magic bytes: `%PDF` for PDF files, `^XA` for ZPL files.
  * Uses strict Base64 decoding.
  * Prevents OS Command Injection by executing subprocesses safely without `shell=True`.
* **Configurable Channel:** Subscribe to any Odoo Bus channel via environment variable or CLI argument, allowing multiple clients to listen on different channels simultaneously.
* **Resilient Connection:** Sends WebSocket keepalive pings during idle periods (so proxies and NAT devices do not drop the connection) and reconnects automatically. The reconnection backoff resets after every successful connection, so a server-side disconnect is recovered within seconds, and every reconnection (including a process restart) resumes from the last saved bus notification. Jobs are recoverable while they remain within the server's bus retention window.
* **Firewall Friendly:** Uses WebSockets to initiate an outbound connection to Odoo. No inbound ports need to be opened on the client's local network.
* **Environment Variables (.env):** Securely manage Odoo credentials without hardcoding them.

## Prerequisites

* **Linux OS** (Ubuntu, Debian, etc.)
* **CUPS** (Common UNIX Printing System) installed and running. The `lp` command must be available in the system path.
* **Python 3.7+**

## Installation

### From PyPI

```bash
pip install odoo-print-client
```

### From source

1. Clone the repository and navigate into it:
   ```bash
   git clone https://github.com/forgeflow/odoo-print-client.git
   cd odoo-print-client
   ```
2. (Optional but recommended) Create and activate a virtual environment:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   ```
3. Install the package:
   ```bash
   pip install -e .
   ```

## Configuration

Create a `.env` file in the directory from which you will run the client:

```ini
ODOO_URL=http://localhost:8069
ODOO_DB=your_database_name
ODOO_USER=print_service_user
ODOO_PASSWORD=your_super_secure_password
ODOO_CHANNEL=your_odoo_channel
# Optional: seconds of inactivity before sending a keepalive ping (default 30)
ODOO_PING_INTERVAL=30
# Optional: explicit cursor file; normally an endpoint/database/channel-specific file is selected
# ODOO_STATE_FILE=/var/lib/odoo-printer/office.json
```

Secure the file so only the owner can read it:

```bash
chmod 600 .env
```

> **Note:** It is highly recommended to create a dedicated Odoo user (e.g., `print_service`) with minimal access rights solely for authenticating this client, rather than using the admin account.

## Usage

Once installed and configured, run:

```bash
odoo-printer
```

The client loads credentials from the `.env` file, authenticates via JSON-RPC, establishes the WebSocket connection, and listens for incoming print jobs on the configured channel.

### CLI arguments

All options can be overridden via command-line arguments:

```bash
odoo-printer \
  --url "https://odoo.example.com" \
  --db "prod" \
  --user "print_service" \
  --password "secret" \
  --channel "printer_office_1"
```

| Argument | Env variable | Description |
|---|---|---|
| `--url` | `ODOO_URL` | Odoo base URL |
| `--url-ssl-noverify` |  | (OPTIONAL) Odoo base URL - Don't verify SSL certificate (*) |
| `--db` | `ODOO_DB` | Odoo database name |
| `--user` | `ODOO_USER` | Odoo username |
| `--password` | `ODOO_PASSWORD` | Odoo password |
| `--channel` | `ODOO_CHANNEL` | Odoo Bus channel to subscribe to |
| `--ping-interval` | `ODOO_PING_INTERVAL` | (OPTIONAL) Seconds of inactivity before sending a WebSocket keepalive ping (default: 30) |
| `--state-file` | `ODOO_STATE_FILE` | (OPTIONAL) Path to the persistent notification cursor file |

(*) Only available at command-line, it's intented to be used for testing purposes

### Running multiple instances

To serve multiple printers or locations, run one instance per channel with different `.env` files or by passing `--channel` directly:

```bash
odoo-printer --channel "printer_warehouse" &
odoo-printer --channel "printer_office" &
```

### Restart and delivery behavior

The client stores its last bus notification ID and recent handled print IDs in
`$XDG_STATE_HOME/odoo-printer/` (default `~/.local/state/odoo-printer/`). The
filename is derived from the Odoo endpoint, database and channel; it contains
no credentials or documents. Keep this directory on persistent writable local
storage. Only one client can open a given state file at a time (a separate
lock file is used on POSIX systems). Run only one client per channel; using
different state files or different computers does not coordinate clients.

On first startup with no saved cursor, Odoo 20's authentication response
supplies the current bus ID, so retained historical jobs are not replayed.
On Odoo 17.0–19.0, which do not expose this ID, the first subscription
starts at zero and may replay recent jobs. Subsequent process restarts
resume from the saved cursor. Removing the state file intentionally starts
a fresh subscription. Stop the client before removing its state file; do
not remove its lock file while a client is running.

State updates use atomic replacement to avoid partially written JSON files.
If the state cannot be opened or written at startup, printing does not start.
If saving fails while running, the client retains the new state in memory,
logs the error and retries saving while running, on reconnect and on shutdown.
If it terminates before saving succeeds, jobs may replay on restart.

The saved cursor prevents ordinary restart replay, but is not a transactional
print acknowledgement. An abrupt crash between handing a job to CUPS and
saving the cursor can still repeat a job. Jobs older than the server's bus
retention cannot be recovered, and jobs rejected by local validation/CUPS
are not automatically retried.

## How it works (Odoo side)

This client expects a specific JSON payload sent through `bus.bus` on the configured channel. You will need a custom Odoo module to intercept the print action and send the payload.

### Bus message structure

```json
{
  "type": "print_job",
  "payload": {
    "printer_name": "Name_of_CUPS_Printer",
    "file_type": "pdf",
    "file_data": "JVBERi0xLjQKJcOkw7zDts..."
  }
}
```

| Field | Required | Values | Description |
|---|---|---|---|
| `printer_name` | No | Any CUPS printer name | Omit to use the system default printer |
| `file_type` | No | `pdf` (default), `zpl` | Determines how the file is processed |
| `file_data` | Yes | Base64 string | Strictly Base64-encoded file content |

### PDF jobs

Validated against the `%PDF` magic bytes and sent to CUPS via `lp`.

### ZPL jobs

Validated against the `^XA` ZPL start-of-label marker and sent to CUPS via `lp -o raw`, bypassing raster processing so the raw ZPL stream reaches the label printer directly.

## License

[LGPL-3.0](LICENSE)

## Remote job tracking (Odoo 20)

Requires the remote-job extension of `base_report_to_printer_websocket`.
Install the optional CUPS Python bindings (on Debian/Ubuntu, install
`libcups2-dev`, `python3-dev` and a compiler before installing the extra):

```bash
pip install '.[remote]'
odoo-printer --remote-jobs
```

Use the normal username/password configuration and enable **Remote Job
Tracking** on the corresponding Odoo printers. Remove `ODOO_STATE_FILE`
from the environment and `.env`; remote mode does not create a cursor file.
The WebSocket only wakes the reconciler. Pending jobs are also polled at
startup and every five seconds (`--poll-interval` / `ODOO_POLL_INTERVAL`),
even without a WebSocket connection. Set `ODOO_REMOTE_JOBS=1` to enable
remote mode through the environment.

Use a dedicated internal Odoo user per CUPS host. Remote mode reconciles
all tracked printers assigned to that user, not just the subscribed channel.
Run the client and `lp` under the same OS account and with the same CUPS
server as the CUPS Python bindings. Keep sufficient CUPS job history
(`PreserveJobHistory`, `MaxJobs`) to cover expected offline periods.

Before printing, the client atomically claims the Odoo record. The UUID
is used as the CUPS job title. The client reports explicit CUPS states,
including cancellation and abortion. Restarting the client reconciles
claimed jobs but does not submit them again. Missing CUPS history or a
crash before/while submitting requires manual inspection of the Odoo job
and the CUPS history. This intentionally favors avoiding duplicate
submission over automatically retrying an uncertain job. Completion
means CUPS reported completion, not confirmation of physical output.

Legacy and tracked jobs are mutually exclusive for a client in remote
mode. Leave legacy printers and clients on their current configuration
until ready to switch. Do not enable tracking for real printers until
the end-to-end tests have passed on a dedicated test printer.
