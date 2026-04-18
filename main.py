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
            self.last_message = "Párosítás szükséges. Indítsd el a párosítást és írd be a TV-n megjelenő kódot."
            return OperationResult(ok=False, message=self.last_message)
        except (CannotConnect, ConnectionClosed, TimeoutError) as exc:
            self.remote = None
            self.host = None
            self.last_message = f"Kapcsolódás sikertelen: {exc}"
            return OperationResult(ok=False, message=self.last_message)
        

        remote.keep_reconnecting()
        self.remote = remote
        self.host = host
        self.last_message = "Kapcsolódva"
        return OperationResult(ok=True, message=self.last_message)

    def connect(self, host: str) -> OperationResult:
        return self._worker.run(self._async_connect(host), timeout=25.0)

    async def _async_start_pairing(self) -> OperationResult:
        if not self.remote:
            return OperationResult(ok=False, message="Csatlakozz először a párosításhoz")

        try:
            await self.remote.async_start_pairing()
        except (CannotConnect, ConnectionClosed, TimeoutError) as exc:
            self.last_message = f"Párosítás indítása sikertelen: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        self.last_message = "Párosítás elindítva. Írd be a TV-n megjelenő párosítási kódot."
        return OperationResult(ok=True, message=self.last_message)

    def start_pairing(self) -> OperationResult:
        return self._worker.run(self._async_start_pairing(), timeout=25.0)

    async def _async_finish_pairing(self, pairing_code: str) -> OperationResult:
        if not self.remote:
            return OperationResult(ok=False, message="Csatlakozz először a párosítás befejezéséhez")

        try:
            await self.remote.async_finish_pairing(pairing_code)
            await self.remote.async_connect()
        except (InvalidAuth, CannotConnect, ConnectionClosed, TimeoutError) as exc:
            self.last_message = f"Párosítás sikertelen: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        self.remote.keep_reconnecting()
        self.last_message = "Párosítás sikeres és csatlakozva"
        return OperationResult(ok=True, message=self.last_message)

    def finish_pairing(self, pairing_code: str) -> OperationResult:
        return self._worker.run(self._async_finish_pairing(pairing_code), timeout=30.0)

    def send_key(self, key_name: str) -> OperationResult:
        if not self.remote:
            return OperationResult(ok=False, message="Nincs csatlakoztatva")

        try:
            self.remote.send_key_command(key_name)
        except (ConnectionClosed, ValueError) as exc:
            self.last_message = f"Billentyű küldése sikertelen: {exc}"
            return OperationResult(ok=False, message=self.last_message)

        self.last_message = f"Elküldve: {key_name}"
        return OperationResult(ok=True, message=self.last_message)

    def discover(self, timeout: float = 3.0) -> list[dict[str, Any]]:
        try:
            from zeroconf import ServiceBrowser, ServiceStateChange, Zeroconf  # type: ignore[reportMissingImports]
        except ImportError:
            self.last_message = "zeroconf nincs telepítve. Futtasd a függőség szinkronizálást először."
            self.discovered_hosts = []
            return self.discovered_hosts

        service_type = "_androidtvremote2._tcp.local."
        discovered: dict[str, dict[str, Any]] = {}
        zc = Zeroconf()

        def on_service_state_change(zeroconf: Zeroconf,service_type: str,name: str,state_change: ServiceStateChange,) -> None:
            if state_change is not ServiceStateChange.Added:
                return
            info = zc.get_service_info(service_type, name, timeout=1500)
            if info is None:
                return
            display_name = (info.server or name).rstrip(".")
            for address in info.parsed_addresses():
                discovered[address] = {
                    "host": address,
                    "name": display_name,
                    "port": info.port,
                }

        browser = ServiceBrowser(zc, service_type, handlers=[on_service_state_change])
        try:
            time.sleep(timeout)
        finally:
            browser.cancel()
            zc.close()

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
        app_shortcuts:dict[str,str] ={"com.mediatek.wwtv.tvcenter": "Tv/HDMI","com.google.android.youtube.tv": "YouTube", "com.netflix.ninja": "Netflix", "com.hulu.livingroomplus": "Hulu","com.google.android.tvlauncher":"Kezdőképernyő"}

        if self.remote:
            is_on = self.remote.is_on
            current_app = self.remote.current_app
            if current_app in app_shortcuts:
                current_app = app_shortcuts[current_app]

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

#try and connect to a known host on startup
controller.connect("192.168.1.17")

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
            transition: background 0.3s, border-color 0.3s;
        }

        .chip-red {
            background: #fef2f2;
            border-color: #fecaca;
        }

        .chip-yellow {
            background: #fefce8;
            border-color: #fde68a;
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
            min-width: 2.5rem;
            font-size: 1.1rem;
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
            <div class="section-head">
                <div>
                    <h1>Android TV Web Remote</h1>
                    <p class="muted" style="margin: 0.2rem 0 0;">Connect to your TV, pair if needed, then control it.</p>
                </div>
                <button id="conn-toggle" class="collapse-toggle" type="button" aria-expanded="false">&#9660;</button>
            </div>
            <div id="conn-panel" class="collapsed">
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
            </div>
        </section>

        <section class="panel">
            <div class="status-grid">
                <div id="connection-chip" class="chip{{ '' if state.connected else ' chip-red' }}">
                    <div class="label">Kapcsolat</div>
                    <div id="connection-value" class="value">{{ 'Connected' if state.connected else 'Disconnected' }}</div>
                </div>
                <div id="power-chip" class="chip{{ ' chip-yellow' if state.is_on is false else '' }}">
                    <div class="label">Be/Ki</div>
                    <div id="power-value" class="value">{{ 'On' if state.is_on is true else ('Off' if state.is_on is false else 'Unknown') }}</div>
                </div>
                <div class="chip">
                    <div class="label">Aktuális alkalmazás</div>
                    <div id="app-value" class="value">{{ state.current_app or 'Unknown' }}</div>
                </div>
                <div class="chip">
                    <div class="label">Állapotüzenet</div>
                    <div id="message-value" class="value">{{ state.message }}</div>
                </div>
            </div>
            <div class="row" style="margin-top: 0.75rem;">
                <button class="btn-primary" data-power="on">Power On</button>
                <button class="btn-danger" data-power="off">Power Off</button>
                <button data-power="toggle">Power Toggle</button>
                <button id="tv-btn" data-key="TV" style="display: block;">Tv/HDMI</button>
            </div>
        </section>

        <section class="panel">
            <div class="section-head">
                <div>
                    <h1 style="font-size: 1.1rem;">Remote Buttons</h1>
                    <p class="muted" style="margin: 0.2rem 0 0;">Expand to show the full Android TV key list.</p>
                </div>
                <input id="filter" type="text" placeholder="Filter keys by name...">
                <button id="keys-toggle" class="collapse-toggle" type="button" aria-expanded="false">&#9660;</button>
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
        const connPanel = document.getElementById("conn-panel");
        const connToggle = document.getElementById("conn-toggle");
        const filterInput = document.getElementById("filter");
        const hostInput = document.getElementById("host-input");
        const scanBtn = document.getElementById("scan-btn");
        const scanResultsEl = document.getElementById("scan-results");
        const connectionEl = document.getElementById("connection-value");
        const connectionChip = document.getElementById("connection-chip");
        const powerEl = document.getElementById("power-value");
        const powerChip = document.getElementById("power-chip");
        const appEl = document.getElementById("app-value");
        const messageEl = document.getElementById("message-value");
        const tvBtn = document.getElementById("tv-btn");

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

            sendKeyCommand(button.dataset.key);
        });

        if (tvBtn) {
            tvBtn.addEventListener("click", async () => {
                sendKeyCommand("TV");
            });
        }

        async function sendKeyCommand(key) {
            const result = await postJson("/api/key", { key: key });
            messageEl.textContent = result.message || "Command sent";
            refreshState();
            }

        document.querySelectorAll("button[data-power]").forEach((button) => {
            button.addEventListener("click", async () => {
                const result = await postJson("/api/power", { action: button.dataset.power });
                messageEl.textContent = result.message || "Power command sent";
                refreshState();
            });
        });



        keysToggle.addEventListener("click", () => {
            const collapsed = keysPanel.classList.toggle("collapsed");
            keysToggle.textContent = collapsed ? "\u25BC" : "\u25B2";
            keysToggle.setAttribute("aria-expanded", String(!collapsed));
        });

        connToggle.addEventListener("click", () => {
            const collapsed = connPanel.classList.toggle("collapsed");
            connToggle.textContent = collapsed ? "\u25BC" : "\u25B2";
            connToggle.setAttribute("aria-expanded", String(!collapsed));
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
            connectionEl.textContent = state.connected ? "Kapcsolódva" : "Nincs kapcsolat";
            connectionChip.classList.toggle("chip-red", !state.connected);
            powerEl.textContent = state.is_on === true ? "Be" : (state.is_on === false ? "Ki" : "Ismeretlen");
            powerChip.classList.toggle("chip-yellow", state.is_on === false);
            appEl.textContent = state.current_app || "Ismeretlen";
            messageEl.textContent = state.message || "";
        }

        refreshState();
        setInterval(refreshState, 3000);
    </script>
</body>
</html>
"""
async def send_initial_tv_command():
     #wait for connection to establish and send initial TV command
    while controller.remote is None:
        await asyncio.sleep(1)
    await asyncio.sleep(5)  # extra delay to ensure TV is ready to receive commands
    if controller.remote:
        controller.send_key("TV")

def main() -> None:
        controller._worker.run(send_initial_tv_command())
        app.run(host="0.0.0.0", port=5000, debug=False)
        


if __name__ == "__main__":
        main()
