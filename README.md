# a9cam

Linux client for cheap **A9 / BLC-IOT** Wi-Fi cameras based on the **TXW817** chipset.

This project was built by reverse-engineering the Android app **BLC-IOT** (`com.flu.blciot`) and its network traffic. It lets a Linux machine (or any always-on hub) connect directly to the camera, receive its live video stream, and expose it as an MJPEG HTTP stream — without the phone app.

> Tested hardware/firmware: A9-TX / `TXW817_D_V1.0.1.38`, BLC-IOT 1.5.0 (APK) with behavior matching the 1.7.x app. Other firmware versions may differ.

## Features

- Guest-account login against the BLC-IOT cloud API (or reuse an existing Bearer token).
- Custom STUN + UDP P2P handshake with the camera.
- Live video: RTP/JPEG (PT=26) depacketizer and JPEG reconstruction (240×320 at ~8.5 fps on the tested unit).
- Serves the stream as **MJPEG** over HTTP (`/`, `/video.mjpg`, `/frame.jpg`).
- Snapshot mode and optional frame dumping.
- Optional PCMU/µ-law 8 kHz audio playback (`--audio`).
- Optional auto-open in `ffplay`.

## Requirements

- Linux with Python 3.8+ (tested with Python 3.14; standard library only — no pip packages).
- Optional: `ffmpeg`/`ffplay` for viewing the MJPEG stream or playing audio.
- Internet access on the machine running `a9cam.py` (the vendor cloud is used for signaling).
- The camera must be powered on, online, and bound to the BLC-IOT account you use.

## Quick start

```bash
# First run: log in with a guest account and specify the camera UID
# (guest accounts created by BLC-IOT's "Guest Login" have an empty password)
python3 a9cam.py --account guest_XXXXXXXXXXXX --uid 123456789012
```

Then open **http://127.0.0.1:8080/** in a browser, or let the script open `ffplay`:

```bash
python3 a9cam.py --uid 123456789012 --ffplay
```

The account/UID are saved to `~/.config/a9cam/session.json` and the token is refreshed automatically on later runs:

```bash
python3 a9cam.py
```

### Using an existing token instead of a guest account

```bash
python3 a9cam.py --token '<JWT>' --uid 123456789012
# or
python3 a9cam.py --token-file token.txt --uid 123456789012
```

The guest account username can be read from the `username` field of the JWT payload used by the app, or obtained from the BLC-IOT app session. Regular email/phone accounts are not currently supported by the login helper.

## Usage examples

```bash
# List cameras bound to the account
python3 a9cam.py --list-devices

# Save one JPEG frame and exit
python3 a9cam.py --uid 123456789012 --snapshot snapshot.jpg

# Run for 30 seconds and save up to 100 JPEG frames
python3 a9cam.py --uid 123456789012 --duration 30 --save-dir frames --save-max 100

# Expose MJPEG on the LAN (e.g. for another device/VLAN)
python3 a9cam.py --uid 123456789012 --http-host 0.0.0.0 --http-port 8080

# Play audio too (experimental: PCMU / mu-law 8 kHz via ffplay or aplay)
python3 a9cam.py --uid 123456789012 --audio
```

### Options

| Option | Description |
| --- | --- |
| `--uid UID` | Camera UID. Optional if saved in the session or only one device is bound. |
| `--account USER` | Guest account username (`guest_...`). Logs in automatically. |
| `--token JWT` / `--token-file FILE` | Use an existing Bearer token. |
| `--register-guest` | Create a new guest account when no session exists (it will have no cameras bound). |
| `--config FILE` | Session/config file path (default `~/.config/a9cam/session.json`). |
| `--list-devices` | List devices in the account and exit. |
| `--port N` | Local UDP port for P2P/RTP (default: ephemeral). |
| `--http-host HOST` | MJPEG HTTP bind address (default `127.0.0.1`). |
| `--http-port N` | MJPEG HTTP port (default `8080`). |
| `--no-http` | Do not start the HTTP server. |
| `--ffplay` | Launch `ffplay` on the local MJPEG URL. |
| `--snapshot FILE` | Save the first JPEG frame and exit. |
| `--save-dir DIR` / `--save-max N` | Save received JPEG frames (optionally limit count). |
| `--audio` | Play RTP PCMU audio (experimental). |
| `--duration N` | Stop after N seconds. |
| `--timeout N` | Timeout waiting for the first frame (default `20` s). |
| `--verbose` | Verbose logs. |

### HTTP endpoints

- `/` — simple HTML page with the live stream.
- `/video.mjpg` — multipart MJPEG stream (also works with `ffplay`, VLC, Home Assistant, etc.).
- `/frame.jpg` — latest JPEG snapshot.

## How it works

1. **Cloud API** (`http://ipc.blc-iot.com/api`): login, device lookup, STUN address exchange and live-event notification. Requests are plain HTTP with an `Authorization: Bearer <JWT>` header.
2. **Custom STUN** (`stunaddr.blc-iot.com:13478`): a 20-byte request (`0001 0000` + 16-byte transaction ID) returns a 56-byte response whose `0x0001` attribute contains the mapped public IP/port.
3. **Address exchange**: `/v1/ipc/send-stun-addr` registers our public/private UDP endpoint and returns the camera's current public/private IP and UDP port. The camera may pick a new UDP port each time this is called.
4. **UDP P2P handshake**: send plain-text UDP datagrams `App send hello` and `App send heart for stun` to the camera; it replies `msg from firmware\0`.
5. **Live stream**: `/v1/ipc/notify-live-event?eventType=1&uid=...` tells the camera to push RTP to the registered endpoint. The client keeps it alive with `eventType=0` every 10 s and stops with `eventType=3`.
6. **Media**: camera sends RTP/JPEG (payload type 26) for video and RTP PCMU (payload type 0, 8 kHz µ-law) for audio. The RTP/JPEG implementation is RFC 2435-like with a DRI extension bit (`0x40`) and 8-byte fragment offsets are actually **byte offsets**; the client rebuilds the JPEG header using standard Huffman tables and the dynamic quantization tables sent by the camera.

See [`docs/PROTOCOL.md`](docs/PROTOCOL.md) for the full protocol notes.

## Remote access and homelab notes

The intended homelab setup is:

- Run `a9cam.py` on an always-on machine on the same LAN as the camera (Linux box, Raspberry Pi, mini PC, or an old Android phone running Termux).
- Keep the MJPEG/HTTP server bound to `127.0.0.1` or to the LAN/VPN interface, and reach it securely with **[Tailscale](https://tailscale.com/)** (WireGuard mesh VPN). No router port forwarding is needed, and the plain HTTP/MJPEG traffic is encrypted by the Tailscale tunnel.
- From outside home, access `http://<tailscale-ip>:8080/` or use `tailscale serve` if you prefer HTTPS with a MagicDNS name.
- Do **not** expose the camera stream or the plain-HTTP BLC-IoT API directly to the internet.

Important caveats:

- The vendor cloud (`ipc.blc-iot.com`, `stunaddr.blc-iot.com`) is still required for signaling, so the camera and the machine running `a9cam.py` need internet access. If internet goes down, reconnects will fail even if both are on the same LAN.
- Only one client should actively use the camera at a time; opening the stream in the phone app can steal the session/port and interrupt `a9cam.py`.
- The vendor API uses unencrypted HTTP. Treat the token as a secret, keep `~/.config/a9cam/session.json` private (`0600`), and isolate IoT devices on a separate VLAN/SSID if possible.
- Using an old Android phone as a 24/7 hub can work (Termux + Tailscale), but be aware of Android Doze/battery management and battery health; a small Linux box is usually more reliable.

## Limitations

- Only the network live-view path is implemented. AP-mode Wi-Fi provisioning (connecting an unconfigured camera to Wi-Fi) is not implemented.
- PTZ/light/IR controls are not implemented yet (the cloud command endpoint is `/v1/cmd/send-cmd` with JSON `{cmdType, uid, content}`).
- Normal email/phone account login is not implemented; guest login and token reuse are supported.
- Audio support is experimental.
- Firmware/protocol behavior may change across camera models or BLC-IOT app versions.

## Legal / ethical note

This project is for interoperability with cameras you own. It is not affiliated with or endorsed by BLC-IOT or the camera manufacturer. Use it only on devices you are authorized to access.

## License

MIT License. See [`LICENSE`](LICENSE).

## Troubleshooting

- **`camera did not answer the UDP hello`**: make sure the camera is powered and online (`--verbose` shows `online=1`), close the BLC-IOT live view on the phone, and retry. The camera only accepts one active P2P session at a time; running two `a9cam.py` instances against the same camera simultaneously will make them steal the session from each other.
- **`could not open HTTP server on 127.0.0.1:8080`**: another instance or process is already using port 8080; pass a different `--http-port` (and a different `--port` if needed).
- **`timed out waiting for the first video frame`**: the cloud signaling worked but the camera did not start pushing RTP. Retry, check the camera's Wi-Fi signal, and make sure its firmware is still connected to the BLC-IOT cloud.
- **Stale token**: delete `~/.config/a9cam/session.json` (or pass `--account` again); guest accounts have no password and are re-logged automatically.
