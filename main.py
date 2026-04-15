from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth
from androidtvremote2.remotemessage_pb2 import RemoteKeyCode
from flask import Flask, jsonify, redirect, render_template_string, request, url_for


@dataclass
class OperationResult:
        ok: bool
        message: str


class EventLoopWorker:
        def __init__(self) -> None:
                self.loop = asyncio.new_event_loop()
                self.thread = threading.Thread(target=self._run, name="androidtv-loop", daemon=True)
                self.thread.start()

        def _run(self) -> None:
                asyncio.set_event_loop(self.loop)
                self.loop.run_forever()

        def run(self, coro: Coroutine[Any, Any, Any], timeout: float = 15.0) -> Any:
                future = asyncio.run_coroutine_threadsafe(coro, self.loop)
                return future.result(timeout=timeout)


class AndroidTVController:
    def __init__(self, certfile: Path, keyfile: Path) -> None:
        self._worker = EventLoopWorker()
        self._certfile = str(certfile)
        self._keyfile = str(keyfile)
        self.host: str | None = None
        self.remote: AndroidTVRemote | None = None
        self.discovered_hosts: list[dict[str, Any]] = []
        self.last_message = "Not connected"

    async def _async_connect(self, host: str) -> OperationResult:
        if self.remote:
            self.remote.disconnect()

        remote = AndroidTVRemote(
            client_name="Flask Android TV Remote",
            certfile=self._certfile,
            keyfile=self._keyfile,
            host=host,
            loop=self._worker.loop,
            enable_ime=True,
        )

        await remote.async_generate_cert_if_missing()

        try:
            await remote.async_connect()
        except InvalidAuth:
            self.remote = remote
            self.host = host
            self.last_message = "Pairing required. Start pairing and enter the code from your TV."
            return OperationResult(ok=False, message=self.last_message)
        except (CannotConnect, ConnectionClosed, TimeoutError) as exc:
            self.remote = None
            self.host = None
            self.last_message = f"Connection failed: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        remote.keep_reconnecting()
        self.remote = remote
        self.host = host
        self.last_message = "Connected"
        return OperationResult(ok=True, message=self.last_message)

    def connect(self, host: str) -> OperationResult:
        return self._worker.run(self._async_connect(host), timeout=25.0)

    async def _async_start_pairing(self) -> OperationResult:
        if not self.remote:
            return OperationResult(ok=False, message="Connect first to start pairing")

        try:
            await self.remote.async_start_pairing()
        except (CannotConnect, ConnectionClosed, TimeoutError) as exc:
            self.last_message = f"Could not start pairing: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        self.last_message = "Pairing started. Enter the pairing code shown on the TV."
        return OperationResult(ok=True, message=self.last_message)

    def start_pairing(self) -> OperationResult:
        return self._worker.run(self._async_start_pairing(), timeout=25.0)

    async def _async_finish_pairing(self, pairing_code: str) -> OperationResult:
        if not self.remote:
            return OperationResult(ok=False, message="Connect first to finish pairing")

        try:
            await self.remote.async_finish_pairing(pairing_code)
            await self.remote.async_connect()
        except (InvalidAuth, CannotConnect, ConnectionClosed, TimeoutError) as exc:
            self.last_message = f"Pairing failed: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        self.remote.keep_reconnecting()
        self.last_message = "Pairing successful and connected"
        return OperationResult(ok=True, message=self.last_message)

    def finish_pairing(self, pairing_code: str) -> OperationResult:
        return self._worker.run(self._async_finish_pairing(pairing_code), timeout=30.0)

    def send_key(self, key_name: str) -> OperationResult:
        if not self.remote:
            return OperationResult(ok=False, message="Not connected")

        try:
            self.remote.send_key_command(key_name)
        except (ConnectionClosed, ValueError) as exc:
            self.last_message = f"Failed to send key: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        self.last_message = f"Sent {key_name}"
        return OperationResult(ok=True, message=self.last_message)

    def discover(self, timeout: float = 3.0) -> list[dict[str, Any]]:
        try:
            from zeroconf import ServiceBrowser, ServiceStateChange, Zeroconf  # type: ignore[reportMissingImports]
        except ImportError:
            self.last_message = "zeroconf is not installed. Run dependency sync first."
            self.discovered_hosts = []
            return self.discovered_hosts

        service_type = "_androidtvremote2._tcp.local."
        discovered: dict[str, dict[str, Any]] = {}
        zeroconf = Zeroconf()

        def on_service_state_change(zc: Any, type_: str, name: str, state_change: Any) -> None:
            if state_change is not ServiceStateChange.Added:
                return
            info = zc.get_service_info(type_, name, timeout=1500)
            if info is None:
                return
            display_name = (info.server or name).rstrip(".")
            for address in info.parsed_addresses():
                discovered[address] = {
                    "host": address,
                    "name": display_name,
                    "port": info.port,
                }

        browser = ServiceBrowser(zeroconf, service_type, handlers=[on_service_state_change])
        try:
            time.sleep(timeout)
        finally:
            browser.cancel()
            zeroconf.close()

        self.discovered_hosts = sorted(discovered.values(), key=lambda entry: str(entry["host"]))
        if self.discovered_hosts:
            self.last_message = f"Found {len(self.discovered_hosts)} device(s)"
        else:
            self.last_message = "No Android TV devices found via zeroconf"
        return self.discovered_hosts

    def state(self) -> dict[str, Any]:
        is_connected = self.remote is not None
        is_on: bool | None = None
        current_app: str | None = None

        if self.remote:
            is_on = self.remote.is_on
            current_app = self.remote.current_app

        return {
            "host": self.host,
            "connected": is_connected,
            "is_on": is_on,
            "current_app": current_app,
            "discovered_hosts": self.discovered_hosts,
            "message": self.last_message,
        }


app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent
controller = AndroidTVController(certfile=BASE_DIR / "cert.pem", keyfile=BASE_DIR / "key.pem")

ALL_KEYS = [key.replace("KEYCODE_", "") for key in RemoteKeyCode.keys() if key != "KEYCODE_UNKNOWN"]


def prettify_key(key_name: str) -> str:
        return key_name.replace("_", " ").title()


@app.get("/")
def index() -> str:
        state = controller.state()
        return render_template_string(
                PAGE_TEMPLATE,
                state=state,
                all_keys=ALL_KEYS,
                prettify_key=prettify_key,
        )


@app.post("/connect")
def connect() -> Any:
        host = request.form.get("host", "").strip()
        if not host:
                controller.last_message = "Host is required"
                return redirect(url_for("index"))

        controller.connect(host)
        return redirect(url_for("index"))


@app.post("/pair/start")
def pair_start() -> Any:
        controller.start_pairing()
        return redirect(url_for("index"))


@app.post("/pair/finish")
def pair_finish() -> Any:
        pairing_code = request.form.get("pairing_code", "").strip()
        if not pairing_code:
                controller.last_message = "Pairing code is required"
                return redirect(url_for("index"))

        controller.finish_pairing(pairing_code)
        return redirect(url_for("index"))


@app.get("/api/state")
def api_state() -> Any:
        return jsonify(controller.state())


@app.post("/api/key")
def api_key() -> Any:
        payload = request.get_json(silent=True) or {}
        key_name = str(payload.get("key", "")).strip()
        if not key_name:
                return jsonify({"ok": False, "message": "Missing key"}), 400

        result = controller.send_key(key_name)
        return jsonify({"ok": result.ok, "message": result.message}), (200 if result.ok else 400)


@app.post("/api/power")
def api_power() -> Any:
        payload = request.get_json(silent=True) or {}
        action = str(payload.get("action", "toggle")).lower().strip()
        action_map = {"on": "WAKEUP", "off": "SLEEP", "toggle": "POWER"}
        key_name = action_map.get(action)
        if key_name is None:
                return jsonify({"ok": False, "message": "Invalid action"}), 400

        result = controller.send_key(key_name)
        return jsonify({"ok": result.ok, "message": result.message}), (200 if result.ok else 400)


@app.post("/api/scan")
def api_scan() -> Any:
    devices = controller.discover()
    return jsonify({"ok": True, "devices": devices, "message": controller.last_message})


PAGE_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Android TV Web Remote</title>
    <style>
        :root {
            --bg: #f5f7fb;
            --panel: #ffffff;
            --text: #111827;
            --muted: #6b7280;
            --primary: #14532d;
            --primary-strong: #166534;
            --border: #d1d5db;
            --chip: #ecfdf5;
            --danger: #7f1d1d;
        }

        * { box-sizing: border-box; }

        body {
            margin: 0;
            background:
                radial-gradient(1000px 500px at 100% -10%, #c7f9cc 0%, rgba(199, 249, 204, 0) 60%),
                radial-gradient(900px 400px at -10% 0%, #bfdbfe 0%, rgba(191, 219, 254, 0) 55%),
                var(--bg);
            color: var(--text);
            font-family: "Segoe UI", Tahoma, Geneva, Verdana, sans-serif;
            min-height: 100vh;
        }

        .wrap {
            max-width: 1200px;
            margin: 0 auto;
            padding: 1rem;
            display: grid;
            gap: 1rem;
        }

        .panel {
            background: var(--panel);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 1rem;
            box-shadow: 0 10px 20px rgba(0, 0, 0, 0.05);
        }

        h1 {
            margin: 0;
            font-size: 1.4rem;
        }

        .muted {
            color: var(--muted);
            font-size: 0.95rem;
        }

        .row {
            display: flex;
            flex-wrap: wrap;
            gap: 0.75rem;
            align-items: center;
        }

        input[type="text"] {
            padding: 0.65rem 0.75rem;
            border: 1px solid var(--border);
            border-radius: 10px;
            min-width: 220px;
            font-size: 0.95rem;
        }

        button {
            border: 1px solid var(--border);
            background: white;
            color: var(--text);
            border-radius: 10px;
            padding: 0.55rem 0.75rem;
            cursor: pointer;
            font-size: 0.9rem;
            transition: transform 0.06s ease, background-color 0.2s ease;
        }

        button:hover { background: #f3f4f6; }
        button:active { transform: translateY(1px); }

        .btn-primary {
            background: var(--primary);
            color: white;
            border-color: var(--primary-strong);
        }

        .btn-primary:hover { background: var(--primary-strong); }

        .btn-danger {
            color: var(--danger);
            border-color: #fecaca;
            background: #fef2f2;
        }

        .status-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
            gap: 0.75rem;
        }

        .chip {
            background: var(--chip);
            border: 1px solid #bbf7d0;
            border-radius: 12px;
            padding: 0.75rem;
        }

        .label {
            font-size: 0.8rem;
            color: var(--muted);
            margin-bottom: 0.25rem;
            text-transform: uppercase;
            letter-spacing: 0.03em;
        }

        .value {
            font-size: 1.05rem;
            font-weight: 600;
            word-break: break-word;
        }

        .section-head {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.75rem;
            margin-bottom: 0.75rem;
        }

        .collapse-toggle {
            min-width: 150px;
        }

        .collapsed {
            display: none;
        }

        #scan-results {
            display: flex;
            flex-wrap: wrap;
            gap: 0.4rem;
            margin-top: 0.5rem;
        }

        #scan-results button {
            font-size: 0.8rem;
            padding: 0.45rem 0.6rem;
        }

        #keys-grid {
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(130px, 1fr));
            gap: 0.45rem;
            max-height: 62vh;
            overflow: auto;
            padding-right: 0.35rem;
        }

        #keys-grid button {
            text-align: left;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            font-size: 0.8rem;
        }

        @media (max-width: 600px) {
            #keys-grid {
                grid-template-columns: repeat(2, 1fr);
                max-height: none;
            }
        }
    </style>
</head>
<body>
    <div class="wrap">
        <section class="panel">
            <h1>Android TV Web Remote</h1>
            <p class="muted">Connect to your TV, pair if needed, monitor On/Off and current app, then use every available remote key.</p>
            <div class="row">
                <form class="row" action="{{ url_for('connect') }}" method="post">
                    <input id="host-input" name="host" type="text" placeholder="TV IP address (example: 192.168.1.20)" value="{{ state.host or '' }}">
                    <button class="btn-primary" type="submit">Connect</button>
                </form>
                <button id="scan-btn" type="button">Scan TVs</button>
                <form action="{{ url_for('pair_start') }}" method="post">
                    <button type="submit">Start Pairing</button>
                </form>
                <form class="row" action="{{ url_for('pair_finish') }}" method="post">
                    <input name="pairing_code" type="text" placeholder="Pairing code">
                    <button type="submit">Finish Pairing</button>
                </form>
            </div>
            <div id="scan-results"></div>
        </section>

        <section class="panel">
            <div class="status-grid">
                <div class="chip">
                    <div class="label">Connection</div>
                    <div id="connection-value" class="value">{{ 'Connected' if state.connected else 'Disconnected' }}</div>
                </div>
                <div class="chip">
                    <div class="label">Power</div>
                    <div id="power-value" class="value">{{ 'On' if state.is_on is true else ('Off' if state.is_on is false else 'Unknown') }}</div>
                </div>
                <div class="chip">
                    <div class="label">Current App</div>
                    <div id="app-value" class="value">{{ state.current_app or 'Unknown' }}</div>
                </div>
                <div class="chip">
                    <div class="label">Status Message</div>
                    <div id="message-value" class="value">{{ state.message }}</div>
                </div>
            </div>
            <div class="row" style="margin-top: 0.75rem;">
                <button class="btn-primary" data-power="on">Power On</button>
                <button class="btn-danger" data-power="off">Power Off</button>
                <button data-power="toggle">Power Toggle</button>
                <input id="filter" type="text" placeholder="Filter keys by name...">
            </div>
        </section>

        <section class="panel">
            <div class="section-head">
                <div>
                    <h1 style="font-size: 1.1rem;">Remote Buttons</h1>
                    <p class="muted" style="margin: 0.2rem 0 0;">Expand to show the full Android TV key list.</p>
                </div>
                <button id="keys-toggle" class="collapse-toggle" type="button" aria-expanded="false">Show Buttons</button>
            </div>
            <div id="keys-panel" class="collapsed">
                <div id="keys-grid">
                    {% for key in all_keys %}
                        <button data-key="{{ key }}">{{ prettify_key(key) }}</button>
                    {% endfor %}
                </div>
            </div>
        </section>
    </div>

    <script>
        const keysGrid = document.getElementById("keys-grid");
        const keysPanel = document.getElementById("keys-panel");
        const keysToggle = document.getElementById("keys-toggle");
        const filterInput = document.getElementById("filter");
        const hostInput = document.getElementById("host-input");
        const scanBtn = document.getElementById("scan-btn");
        const scanResultsEl = document.getElementById("scan-results");
        const connectionEl = document.getElementById("connection-value");
        const powerEl = document.getElementById("power-value");
        const appEl = document.getElementById("app-value");
        const messageEl = document.getElementById("message-value");

        async function postJson(url, payload) {
            const response = await fetch(url, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload),
            });
            return response.json();
        }

        keysGrid.addEventListener("click", async (event) => {
            const button = event.target.closest("button[data-key]");
            if (!button) return;

            const result = await postJson("/api/key", { key: button.dataset.key });
            messageEl.textContent = result.message || "Command sent";
            refreshState();
        });

        document.querySelectorAll("button[data-power]").forEach((button) => {
            button.addEventListener("click", async () => {
                const result = await postJson("/api/power", { action: button.dataset.power });
                messageEl.textContent = result.message || "Power command sent";
                refreshState();
            });
        });

        keysToggle.addEventListener("click", () => {
            const collapsed = keysPanel.classList.toggle("collapsed");
            keysToggle.textContent = collapsed ? "Show Buttons" : "Hide Buttons";
            keysToggle.setAttribute("aria-expanded", String(!collapsed));
        });

        filterInput.addEventListener("input", () => {
            const filter = filterInput.value.trim().toLowerCase();
            keysGrid.querySelectorAll("button[data-key]").forEach((button) => {
                const visible = button.textContent.toLowerCase().includes(filter);
                button.style.display = visible ? "block" : "none";
            });
        });

        function renderScanResults(devices) {
            scanResultsEl.innerHTML = "";
            if (!Array.isArray(devices) || devices.length === 0) {
                scanResultsEl.textContent = "No devices discovered.";
                return;
            }

            devices.forEach((device) => {
                const button = document.createElement("button");
                button.type = "button";
                button.textContent = `${device.host} (${device.name})`;
                button.addEventListener("click", () => {
                    hostInput.value = device.host;
                });
                scanResultsEl.appendChild(button);
            });
        }

        scanBtn.addEventListener("click", async () => {
            scanBtn.disabled = true;
            scanBtn.textContent = "Scanning...";
            try {
                const result = await postJson("/api/scan", {});
                messageEl.textContent = result.message || "Scan completed";
                renderScanResults(result.devices || []);
            } finally {
                scanBtn.disabled = false;
                scanBtn.textContent = "Scan TVs";
            }
        });

        async function refreshState() {
            const response = await fetch("/api/state");
            const state = await response.json();
            connectionEl.textContent = state.connected ? "Connected" : "Disconnected";
            powerEl.textContent = state.is_on === true ? "On" : (state.is_on === false ? "Off" : "Unknown");
            appEl.textContent = state.current_app || "Unknown";
            messageEl.textContent = state.message || "";
        }

        refreshState();
        setInterval(refreshState, 3000);
    </script>
</body>
</html>
"""


def main() -> None:
        app.run(host="0.0.0.0", port=5000, debug=False)


if __name__ == "__main__":
        main()
