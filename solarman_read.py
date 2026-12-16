#!/usr/bin/env python3
"""Čítanie živých dát z meniča SOFAR cez jeho Wi-Fi logger (LSW-3 / Solarman) v lokálnej sieti.

Bez cloudu, bez ďalších knižníc (len štandardná knižnica Python 3.8+).

    python solarman_read.py --discover               # nájde loggery v tejto sieti (UDP 48899)
    python solarman_read.py 192.168.1.50              # jedno čítanie (SN sa zistí samo)
    python solarman_read.py 192.168.1.50 --sn 1234567890 --loop 5
    python solarman_read.py 192.168.1.50 --restart    # reštart zaseknutého loggera (AT+Z)
"""
import argparse
import socket
import struct
import sys
import time

DISCOVERY_PORT = 48899
DISCOVERY_MSG = b"WIFIKIT-214028-READ"
V5_PORT = 8899


# ---------------------------------------------------------------- discovery
def discover(timeout=2.0, target="<broadcast>"):
    """Vráti zoznam (ip, mac, sériové číslo) loggerov, ktoré odpovedali."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.2)
    s.sendto(DISCOVERY_MSG, (target, DISCOVERY_PORT))
    found, end = {}, time.time() + timeout
    while time.time() < end:
        try:
            data, addr = s.recvfrom(256)
        except socket.timeout:
            continue
        parts = data.decode(errors="ignore").strip().split(",")
        if len(parts) >= 3 and parts[2].isdigit():
            found[int(parts[2])] = (parts[0], parts[1].upper(), int(parts[2]))
    s.close()
    return list(found.values())


def restart(ip):
    """Reštart loggera cez servisný AT port (bez hesla). Späť je asi o 30-60 s."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.5)
    s.sendto(DISCOVERY_MSG, (ip, DISCOVERY_PORT))
    try:
        s.recvfrom(256)
    except socket.timeout:
        return False
    for msg in (b"+ok", b"AT+Z\r"):
        s.sendto(msg, (ip, DISCOVERY_PORT))
        time.sleep(0.2)
    s.close()
    return True


# ---------------------------------------------------------------- Solarman V5 + Modbus RTU
def crc16_modbus(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


class V5Error(Exception):
    pass


class ModbusException(V5Error):
    pass


class Logger:
    def __init__(self, ip, serial, timeout=3.0):
        self.ip, self.serial, self.timeout = ip, serial, timeout
        self.sock, self.seq = None, 0

    def _connect(self):
        if self.sock is None:
            self.sock = socket.create_connection((self.ip, V5_PORT), self.timeout)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise V5Error("logger zavrel spojenie (je pripojený iný klient?)")
            buf += chunk
        return buf

    def read_holding(self, addr, count, slave=1):
        """Modbus FC03 cez logger. Vráti zoznam 16-bitových hodnôt registrov."""
        self._connect()
        self.seq = (self.seq + 1) & 0xFF
        rtu = struct.pack(">BBHH", slave, 3, addr, count)
        rtu += struct.pack("<H", crc16_modbus(rtu))
        payload = bytes([0x02]) + bytes(14) + rtu                       # typ rámca 2 + 14 B polí senzora a časov
        header = struct.pack("<BHHBBI", 0xA5, len(payload), 0x4510, self.seq, 0, self.serial)
        body = header + payload
        frame = body + bytes([sum(body[1:]) & 0xFF, 0x15])               # súčet bajtov 1.., koniec 0x15
        self.sock.sendall(frame)

        while True:  # nevyžiadané rámce loggera (iné poradové číslo / typ) sa preskočia
            h = self._recv(11)
            start, length, ctrl, seq, _, sn = struct.unpack("<BHHBBI", h)
            if start != 0xA5 or not 14 <= length <= 300:
                raise V5Error("chybná hlavička V5")
            rest = self._recv(length + 2)
            if rest[-1] != 0x15 or rest[-2] != (sum(h[1:]) + sum(rest[:-2])) & 0xFF:
                raise V5Error("chybný súčet V5")
            if ctrl != 0x1510 or seq != self.seq:
                continue
            if sn != self.serial:
                raise V5Error("odpoveď od loggera s iným sériovým číslom")
            if rest[1] != 0x01:
                raise V5Error("logger hlási, že menič neodpovedal (stav %d)" % rest[1])
            rtu = rest[14:length]
            if len(rtu) < 5:
                raise V5Error("prázdna odpoveď Modbus: menič neodpovedá na RS485 (zlé číslo slave / iný model?)")
            if crc16_modbus(rtu[:-2]) != struct.unpack("<H", rtu[-2:])[0]:
                raise V5Error("chybné CRC Modbus")
            if rtu[1] & 0x80:
                raise ModbusException("výnimka Modbus %d na 0x%04X" % (rtu[2], addr))
            n = rtu[2]
            return list(struct.unpack(">%dH" % (n // 2), rtu[3:3 + n]))


# ---------------------------------------------------------------- SOFAR G3 hybrid (HYD-3PH / HYD-ES) mapa registrov
def s16(v):
    return v - 0x10000 if v & 0x8000 else v


def read_sofar(lg):
    """Jedno úplné čítanie. Znamienka výsledku: sieť + = odber, batéria + = vybíjanie."""
    out = {}
    out["grid_kw"] = -s16(lg.read_holding(0x0488, 1)[0]) * 0.01           # register: + = dodávka
    time.sleep(0.12)                                                     # logger spracuje naraz len jednu požiadavku
    out["load_kw"] = lg.read_holding(0x04AF, 1)[0] * 0.01
    time.sleep(0.12)
    pv = lg.read_holding(0x0586, 4)
    out["pv1_kw"], out["pv2_kw"] = pv[0] * 0.01, pv[3] * 0.01
    time.sleep(0.12)
    out["pv_total_kw"] = lg.read_holding(0x05C4, 1)[0] * 0.1
    time.sleep(0.12)
    bat = lg.read_holding(0x0667, 2)
    out["battery_kw"] = -s16(bat[0]) * 0.1                               # register: + = nabíjanie
    out["soc_pct"] = bat[1]
    time.sleep(0.12)
    e = lg.read_holding(0x0684, 24)                                      # 6 x (dnes, celkom) ako U32, vyššie slovo prvé
    names = ["pv", "load", "import", "export", "charge", "discharge"]
    for i, n in enumerate(names):
        out[n + "_today_kwh"] = ((e[4 * i] << 16) | e[4 * i + 1]) * 0.01
        out[n + "_total_kwh"] = ((e[4 * i + 2] << 16) | e[4 * i + 3]) * 0.1
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ip", nargs="?")
    ap.add_argument("--sn", type=int, help="sériové číslo loggera (nálepka / vyhľadanie)")
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--loop", type=float, metavar="SECONDS")
    a = ap.parse_args()

    if a.discover or not a.ip:
        for ip, mac, sn in discover():
            print("%-15s  MAC %s  SN %d" % (ip, mac, sn))
        return
    if a.restart:
        print("reštart odoslaný" if restart(a.ip) else "logger neodpovedá na UDP 48899")
        return
    sn = a.sn
    if not sn:
        hit = [d for d in discover(target=a.ip)] or [d for d in discover() if d[0] == a.ip]
        if not hit:
            sys.exit("logger neodpovedal na vyhľadanie, zadaj --sn")
        sn = hit[0][2]
    lg = Logger(a.ip, sn)
    while True:
        try:
            t0 = time.time()
            d = read_sofar(lg)
            print(time.strftime("%H:%M:%S"), "  ".join("%s=%g" % (k, round(v, 2)) for k, v in d.items()),
                  "(%d ms)" % ((time.time() - t0) * 1000))
        except (OSError, V5Error) as ex:
            print("chyba:", ex)
            lg.close()
        if not a.loop:
            break
        time.sleep(a.loop)
    lg.close()


if __name__ == "__main__":
    main()
