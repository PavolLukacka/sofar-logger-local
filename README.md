# Reading a SOFAR inverter locally through its Wi-Fi logger

SOFAR hybrid inverters ship with a Wi-Fi stick logger (LSW-3, Solarman/IGEN). Besides uploading to the cloud,
the logger accepts Modbus requests on the **local network**. That gives live values every few seconds
instead of the cloud's multi-minute delay, and it works when the internet or the cloud is down.

This repo documents the protocol and contains two small, dependency-free reference clients:

| File | Runtime |
|---|---|
| `solarman_read.py` | Python 3.8+ (standard library only) |
| `solarman_read.mjs` | Node.js 18+ (no packages) |

```sh
python solarman_read.py --discover                    # list loggers in this network
python solarman_read.py 192.168.1.50                   # one read (serial found automatically)
python solarman_read.py 192.168.1.50 --sn 1234567890 --loop 5
python solarman_read.py 192.168.1.50 --restart         # restart a stuck logger
```

**Read-only.** Everything here uses Modbus function 03. Nothing is written to the inverter.

---

## 1. Finding the logger – UDP 48899

Send the ASCII string `WIFIKIT-214028-READ` to UDP port **48899** (broadcast, or unicast to a known IP).
Every logger answers with one datagram:

```
192.168.1.50,AABBCCDDEEFF,1234567890
   IP        MAC          logger serial number (the 10-digit number on the sticker)
```

Collect answers for ~2 s; several loggers can be in one network. Some loggers ignore the broadcast but
answer a unicast probe, so when you know the IP, probe it directly. The **serial number is required** for
every request (it is inside each frame), so keep it together with the MAC. The IP can change with DHCP.

## 2. Reading registers – Solarman V5 on TCP 8899

Connect to TCP port **8899**. Each request is a Modbus RTU frame wrapped in a Solarman V5 frame.
The logger forwards it to the inverter over RS485 and wraps the answer the same way.

### Request (36 bytes)

| Offset | Size | Value |
|---|---|---|
| 0 | 1 | `A5` start |
| 1 | 2 | payload length, little-endian = `17 00` (23) |
| 3 | 2 | control code `10 45` (request) |
| 5 | 1 | sequence number (echoed in the reply) |
| 6 | 1 | `00` |
| 7 | 4 | **logger serial number**, uint32 little-endian |
| 11 | 1 | `02` frame type |
| 12 | 14 | zeros (sensor type, delivery time, power-on time, offset time) |
| 26 | 8 | Modbus RTU: `01 03 AAAA NNNN CRC` – slave 1, FC03, start address (BE), count (BE), CRC-16/Modbus (LE) |
| 34 | 1 | checksum: sum of bytes 1…33, mod 256 |
| 35 | 1 | `15` end |

Example – read 1 register at `0x0488` from logger SN 1234567890 (`0x499602D2`), sequence 1:

```
A5 17 00 10 45 01 00 D2 02 96 49 02 00 00 00 00 00 00 00 00 00 00 00 00 00 00 01 03 04 88 00 01 05 10 C8 15
```

### Reply

| Offset | Size | Value |
|---|---|---|
| 0 | 1 | `A5` |
| 1 | 2 | payload length L (LE) |
| 3 | 2 | control code **`10 15`** (reply) |
| 5 | 1 | same sequence number as the request |
| 6 | 1 | – |
| 7 | 4 | logger serial number |
| 11 | 1 | `02` frame type |
| 12 | 1 | status: **`01` = inverter answered** |
| 13 | 12 | times / counters (ignore) |
| 25 | L−14 | Modbus RTU reply: `01 03 <byte count> <data…> CRC` (or `01 83 <code> CRC` = Modbus exception) |
| 11+L | 1 | checksum (sum of bytes 1 … 10+L) |
| 12+L | 1 | `15` |

Validate: checksum, end byte, control `10 15`, sequence, serial, Modbus CRC. Frames with another sequence or
control code can appear unsolicited (heartbeats) – skip them, don't fail.

If the Modbus part is empty (e.g. just `05 00`), the logger is fine but the **inverter did not answer**:
wrong slave id, different model, or RS485 problem.

### Practical rules

- **One request at a time**, ~100–150 ms pause between them. Keep the TCP connection open and reuse it.
- Timeout ~2.5 s per request. On timeout/garbage: close, reconnect, retry once.
- **Effectively one client at a time.** If another app (Home Assistant, a script on a PC, Solarman tools) is
  connected, the logger may accept the TCP connection and close it immediately. Error to look for:
  connection closed right after connect / before any reply.
- A Modbus exception (`0x83`) means the register range is not supported by this model – stop asking for it.
- Polling every 5 s does not disturb the logger's cloud upload.

## 3. Register map – SOFAR G3 hybrid (HYD-3PH, HYD-ES)

Verified on a **HYD 5KTL-3PH**. Addresses are as sent on the wire (holding registers, FC03, slave 1).

| Address | Count | Meaning | Type / scale |
|---|---|---|---|
| `0x0488` | 1 | grid active power | I16 × 10 W, **positive = export**, negative = import |
| `0x04AF` | 1 | house load power | U16 × 10 W |
| `0x0586` | 4 | PV1 power at `+0`, PV2 power at `+3` | U16 × 10 W |
| `0x05C4` | 1 | total PV power | U16 × 100 W |
| `0x0667` | 1 | battery power | I16 × 100 W, **positive = charging** |
| `0x0668` | 1 | battery SOC | % |
| `0x0684` | 24 | energy counters, 6 × (today, total) | U32, **high word first**; today × 0.01 kWh, total × 0.1 kWh |

Energy counter order from `0x0684`: PV, load, grid import, grid export, battery charge, battery discharge.
Each is 4 registers: `today_hi today_lo total_hi total_lo`.

The example clients flip signs to the usual dashboard convention: **grid + = import, battery + = discharge**.

A full cycle (6 requests) takes about 1–2 s. Power every 5 s and energy counters once a minute is plenty.

Other SOFAR series (older G2 / KTL-X) use a different map. Unsupported ranges simply return a Modbus exception.

## 4. Restarting a stuck logger – AT over UDP 48899

When the logger stops answering on 8899 (or keeps closing the connection) a restart usually helps. No password
needed:

1. send `WIFIKIT-214028-READ` to `<ip>:48899` and wait for the `IP,MAC,SN` answer,
2. send `+ok`,
3. send `AT+Z\r`.

The logger reboots and is back after ~30–60 s; cloud upload pauses meanwhile. Reconnect quickly after the
reboot if you want to be the client it serves. Don't restart in a loop – at most every ~30 min.

Alternative: the logger web UI (`http://<ip>/`, user `admin`, default password `admin`) has a restart button
(`POST /success.html` with `HF_PROCESS_CMD=RESTART`). On firmware `LSW3_15_MQTT_270A_1.10` this returns
HTTP 200 but does **not** reboot, so prefer AT+Z.

## 5. Known issues

- Some loggers (seen on firmware `LSW3_15_MQTT_270A_1.10`) answer for about a minute after a reboot and then
  start closing every TCP connection within ~10 ms, from any client. Root cause unknown.
- Loggers on a guest / isolated Wi-Fi are not reachable – the client must be in the same L2 network or routed
  to the logger's IP (discovery broadcast won't cross subnets; use the IP + serial directly).

## References

- Solarman V5 protocol as implemented by [pysolarmanv5](https://github.com/jmccrohan/pysolarmanv5) (a full
  Python library if you want more than this minimal client).
