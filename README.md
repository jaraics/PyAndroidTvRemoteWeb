# Android TV Flask Remote

This project provides a Flask web app for controlling Android TV devices.

Features:

- Connect to an Android TV by IP address
- Scan Android TVs on the local network with zeroconf
- Pair the app with your TV (first-time setup)
- Show live On/Off state
- Show current foreground app package
- Send power commands (On, Off, Toggle)
- Send all available Android remote key codes (generated from `RemoteKeyCode`)

## Requirements

- Python 3.11+
- Android TV on the same network
- Android TV remote pairing enabled on the TV

## Install

If dependencies are not already installed:

`uv sync`

Or with pip:

`pip install -e .`

## Run

`python main.py`

Open:

`http://127.0.0.1:5000`

## Pairing and connection flow

0. Optional: Click **Scan TVs** and choose one discovered host to fill the IP input.
1. Enter your TV IP and click Connect.
2. If pairing is required, click Start Pairing.
3. Enter the pairing code shown on the TV and click Finish Pairing.
4. After successful pairing, the dashboard shows connection status, power state, and current app.

## Notes

- Certificates are saved in the project folder as `cert.pem` and `key.pem`.
- Power On uses `WAKEUP`, Power Off uses `SLEEP`, and Toggle uses `POWER`.
- The key grid includes all keys from the Android remote protocol exposed by `androidtvremote2`.
