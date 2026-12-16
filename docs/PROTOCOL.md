# TXW817 / A9 / X5 mini protocol notes

These notes summarize the protocol behavior observed from BLC-IOT 1.5.0 (`com.flu.blciot`) and a PCAP capture of the Android app communicating with a camera (A9-TX, firmware `TXW817_D_V1.0.1.38`). Z-IoT Cam 1.13.0 (`com.flu.flutter_wifi_camera`) implements the same HTTP API paths and P2P/media protocol with different endpoints.

## Provider endpoints

| Provider | App | API | STUN | Signaling | WebSocket |
| --- | --- | --- | --- | --- | --- |
| `blc` | BLC-IOT | `http://ipc.blc-iot.com/api` | `stunaddr.blc-iot.com:13478` | `sigus.blc-iot.com:8882` | `ws://ws.blc-iot.com:7080/ws`, `:7090/ws` |
| `ziot` | Z-IoT Cam | `http://ipc.gps555.net/api` | `stunaddr.gps555.net:13478` | `sig.gps555.net:8882` | `ws://ws.gps555.net:7080/ws`, `:7090/ws` |

The Z-IoT APK also references `ipc.gps666.net` / `stun.gps555.net` as alternate hosts. Requests to `ipc.gps555.net` work without an `appid` header.

## Cloud API

Base URL: `http://ipc.blc-iot.com/api` (BLC-IOT) or `http://ipc.gps555.net/api` (Z-IoT Cam)

Common headers:

```http
appid: blc                     # BLC-IOT only; omitted by Z-IoT Cam
language: pt
user-agent: Dart/3.10 (dart:io)
content-type: application/json
authorization: Bearer <JWT>    # when authenticated
```

### Guest login

1. `POST /v1/sys-user/register-guest` with body `{}` returns:
   ```json
   {"code":200,"msg":"OK","data":"guest_XXXXXXXXXXXX"}
   ```
2. `POST /v1/login` with body:
   ```json
   {"username":"guest_...","password":"","loginType":"2","pushFunc":"","lang":"pt"}
   ```
   returns a JWT token and an expiry timestamp. Guest accounts have an empty password.
3. The JWT payload contains `user_id`, `username`, `exp`, etc. `user_id` is used as `terminalFamilyId` when listing devices.

### Device and signaling endpoints

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/v1/ipc?terminalFamilyId=<user_id>` | List devices in the account. |
| `GET` | `/v1/ipc/{uid}` | Device info: `onlineState`, `wifiSsid`, `version`, `relay_ip`, `server_ip`, `mediaState`, etc. |
| `GET` | `/v1/ipc/stun-addr/{uid}` | Last known camera public/private IP and port plus `seqNo`. |
| `GET` | `/v1/ipc/send-stun-addr` | Registers our endpoint. Query params: `appId` (40 hex chars), `publicIp`, `publicPort`, `privateIp`, `privatePort`, `uid`. Response returns camera address (`IpcPublicIP`, `IpcPublicPort`, `IpcPrivateIP`, `IpcPrivatePort`). |
| `GET` | `/v1/ipc/notify-live-event` | Query params: `appId` (20 hex chars), `eventType`, `uid`. `eventType=1` start live, `0` keepalive, `3` stop. |
| `POST` | `/v1/cmd/send-cmd` | Body `{"cmdType":"9","uid":"...","content":"1"}` (command codes match `CameraCMDType` enum; e.g. `9` is `ptzUp`). |
| `GET` | `/v1/cmd/get-response?uid=<uid>&timeId=<id>` | Poll command result. |

The `send-stun-addr` call appears to notify the camera of the new peer address; the camera responds by changing its UDP port and accepting the P2P handshake from that endpoint.

## Custom STUN

Server: `stunaddr.blc-iot.com:13478` for BLC-IOT; `stunaddr.gps555.net:13478` (or `stun.gps555.net:13478`) for Z-IoT Cam. UDP.

Request (20 bytes):

```
00 01 00 00 <16-byte random transaction id>
```

Response (56 bytes observed):

```
01 01 00 24 <16-byte transaction id>
  <attr> ...
```

Attributes are big-endian TLV (`type:u16`, `len:u16`, `value[len]`):

- `0x0001`, len 8: mapped address. Value layout: `00 01` (reserved/family), `port:u16 BE`, `ipv4:4 bytes`.
- `0x0004`, len 8: server address (often a private 172.31.x.x address, port 13478).
- `0x8020`, len 8: another address attribute (seen with changing values).

The client uses attribute `0x0001` to obtain its public IP and port.

## UDP P2P handshake

After registering our endpoint with `send-stun-addr`, send these ASCII payloads via UDP to the camera's current IP/port returned by the API:

```
App send hello
App send heart for stun
```

The camera replies with 18 bytes:

```
msg from firmware\x00
```

Notes:

- The APK 1.5.0 code sends only the plain ASCII strings. The Android app 1.7.x capture showed an 8-byte wrapper around these strings in some packets (source port, destination port, total length, 2-byte checksum), but the camera accepted the plain payloads in testing.
- During tests the camera replied from a different UDP source port than the one used for sending; the RTP stream likewise arrives from the camera IP on a different source port.
- Calling `send-stun-addr` again can change the camera's UDP port; always use the address returned by the most recent call.

## RTP media

After `notify-live-event?eventType=1`, the camera pushes RTP packets to the UDP endpoint registered via `send-stun-addr` (on the LAN, the private IP/port; across NAT, the public mapping).

Observed RTP parameters:

- SSRC: `0x66232224` in the sample (may vary).
- Video: payload type `26` (RTP/JPEG). 240×320, ~8.5 fps, frames split over 3 RTP packets.
- Audio: payload type `0` (PCMU / G.711 µ-law), 8 kHz mono, 256-byte payloads per packet, timestamp increments by 256, marker bit set.
- Packets from the camera arrive from a source port that may differ from the camera's control/P2P port.

### RTP/JPEG (PT=26) payload

The 12-byte RTP header is followed by an RFC 2435-like payload:

```
byte 0       type-specific (observed 0x00)
bytes 1..3   fragment offset, 24-bit big-endian, IN BYTES (not 8-byte blocks)
byte 4       type; bit 0x40 indicates the DRI extension is present
             after clearing bit 0x40: 0 = 4:2:2, 1 = 4:2:0 (observed 1)
byte 5       Q (quantization table id; observed 0xFF = tables included in payload)
byte 6       width / 8  (observed 30 -> 240 px)
byte 7       height / 8 (observed 40 -> 320 px)
```

If bit `0x40` is set in byte 4, the next 4 bytes are a DRI extension; the first 2 bytes are the DRI value (big-endian, observed 15) and the following 2 bytes are skipped. This extension is present on every fragment in observed traffic.

When `Q > 127` and fragment offset is 0, the payload immediately after the 8/12-byte header contains a 4-byte quantization-table header:

```
byte 0       reserved (0)
byte 1       precision (0 = 8-bit)
bytes 2..3   qtable length in bytes, big-endian (observed 128 = two 64-byte tables)
```

The quantization tables follow (`qtable_len` bytes, luma and chroma in zig-zag order), then entropy-coded scan data. The last fragment has the RTP marker bit set. The decoder rebuilds a baseline JPEG header:

- SOI, JFIF APP0
- DRI marker if DRI != 0
- DQT from the transmitted tables
- DHT using the standard JPEG Annex K Huffman tables
- SOF0: 8-bit, 3 components, luma sampling `(2<<4)|(2 if type==1 else 1)`, chroma sampling `0x11`, quant table selectors `0`/`1` for two tables
- SOS, then scan data, then EOI (`FF D9`)

The camera transmits only the quantization tables and scan data, so rebuilding the header is required to obtain a viewable JPEG. This matches the behavior of the modified ZLMediaKit bundled in the Android app (`JPEGRtpDecoder`).

### Audio (PT=0)

Standard RTP PCMU (G.711 µ-law) at 8 kHz mono. Payload bytes are raw µ-law samples; 256 samples per packet (32 ms). `iotcam.py --audio` decodes them to linear PCM16 and plays through `aplay` or passes µ-law to `ffplay`.

## Other observed details

- The camera's cloud record (`GET /v1/ipc/{uid}`) includes fields such as `uid`, `deviceType` (`A9-TX`), `version` (`TXW817_D_V1.0.1.38`), `natType`, `wifiSsid`, `relay_ip` (`IP:554`), `server_ip`, `onlineState`, `mediaState`.
- The camera app's local RTSP server (ZLMediaKit) listens on TCP 8554 on the phone; this client does not use ZLMediaKit and serves MJPEG directly over HTTP.
- In setup/AP mode the camera broadcasts an SSID such as `ZIOTA_869570301224` on the Z-IoT Cam firmware; the 12 digits after `ZIOTA_` look like the camera UID. AP-mode provisioning uses a TCP connection to the camera gateway (`192.168.1.1:16532` in the app code) with its own binary packet format (header/sequence/length/XOR checksum); this is not needed once the camera is connected to the LAN, so it is not implemented here.
