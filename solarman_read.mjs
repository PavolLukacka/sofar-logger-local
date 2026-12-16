#!/usr/bin/env node
// Čítanie živých dát z meniča SOFAR cez jeho Wi-Fi logger (LSW-3 / Solarman) v lokálnej sieti.
// Node.js 18+, bez závislostí. Rovnaký protokol ako solarman_read.py.
//
//   node solarman_read.mjs --discover
//   node solarman_read.mjs 192.168.1.50 [--sn 1234567890] [--loop 5]
//   node solarman_read.mjs 192.168.1.50 --restart
import dgram from "node:dgram";
import net from "node:net";

const DISC_PORT = 48899, V5_PORT = 8899, DISC_MSG = "WIFIKIT-214028-READ";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

export function discover(target = "255.255.255.255", timeoutMs = 2000) {
  return new Promise((resolve) => {
    const s = dgram.createSocket("udp4"), found = new Map();
    s.on("message", (m) => {
      const [ip, mac, sn] = m.toString().trim().split(",");
      if (sn && /^\d+$/.test(sn)) found.set(sn, { ip, mac: mac.toUpperCase(), sn: Number(sn) });
    });
    s.bind(() => {
      s.setBroadcast(true);
      s.send(DISC_MSG, DISC_PORT, target);
      setTimeout(() => { s.close(); resolve([...found.values()]); }, timeoutMs);
    });
  });
}

export function restart(ip) {
  return new Promise((resolve) => {
    const s = dgram.createSocket("udp4");
    const t = setTimeout(() => { s.close(); resolve(false); }, 1500);
    s.once("message", async () => {
      clearTimeout(t);
      for (const m of ["+ok", "AT+Z\r"]) { s.send(m, DISC_PORT, ip); await sleep(200); }
      s.close();
      resolve(true);
    });
    s.bind(() => s.send(DISC_MSG, DISC_PORT, ip));
  });
}

function crc16(buf) {
  let c = 0xffff;
  for (const b of buf) { c ^= b; for (let k = 0; k < 8; k++) c = c & 1 ? (c >> 1) ^ 0xa001 : c >> 1; }
  return c;
}

export class Logger {
  constructor(ip, serial, timeoutMs = 3000) { Object.assign(this, { ip, serial, timeoutMs, seq: 0, sock: null, rx: Buffer.alloc(0) }); }

  async connect() {
    if (this.sock) return;
    await new Promise((res, rej) => {
      const s = net.connect({ host: this.ip, port: V5_PORT, noDelay: true }, () => res());
      s.setTimeout(this.timeoutMs, () => s.destroy(new Error("vypršal časový limit")));
      s.on("error", (e) => { this.sock = null; rej(e); });
      s.on("close", () => { this.sock = null; });
      s.on("data", (d) => { this.rx = Buffer.concat([this.rx, d]); this.wake?.(); });
      this.sock = s;
    });
  }

  close() { this.sock?.destroy(); this.sock = null; this.rx = Buffer.alloc(0); }

  async take(n, deadline) {
    while (this.rx.length < n) {
      if (!this.sock) throw new Error("logger zavrel spojenie (je pripojený iný klient?)");
      if (Date.now() > deadline) throw new Error("vypršal časový limit");
      await new Promise((r) => { this.wake = r; setTimeout(r, 50); });
    }
    const out = this.rx.subarray(0, n);
    this.rx = this.rx.subarray(n);
    return out;
  }

  async readHolding(addr, count, slave = 1) {
    await this.connect();
    this.rx = Buffer.alloc(0);
    this.seq = (this.seq + 1) & 0xff;
    const rtu = Buffer.alloc(8);
    rtu.writeUInt8(slave, 0); rtu.writeUInt8(3, 1); rtu.writeUInt16BE(addr, 2); rtu.writeUInt16BE(count, 4);
    rtu.writeUInt16LE(crc16(rtu.subarray(0, 6)), 6);
    const f = Buffer.alloc(36);
    f.writeUInt8(0xa5, 0); f.writeUInt16LE(23, 1); f.writeUInt16LE(0x4510, 3); f.writeUInt8(this.seq, 5);
    f.writeUInt32LE(this.serial, 7); f.writeUInt8(0x02, 11); rtu.copy(f, 26);
    let s = 0; for (let i = 1; i < 34; i++) s += f[i];
    f.writeUInt8(s & 0xff, 34); f.writeUInt8(0x15, 35);
    this.sock.write(f);

    const deadline = Date.now() + this.timeoutMs;
    for (;;) {
      const h = await this.take(11, deadline);
      const len = h.readUInt16LE(1);
      if (h[0] !== 0xa5 || len < 14 || len > 300) throw new Error("chybná hlavička V5");
      const b = await this.take(len + 2, deadline);
      let sum = 0; for (let i = 1; i < 11; i++) sum += h[i]; for (let i = 0; i < len; i++) sum += b[i];
      if (b[len + 1] !== 0x15 || b[len] !== (sum & 0xff)) throw new Error("chybný súčet V5");
      if (h.readUInt16LE(3) !== 0x1510 || h[5] !== this.seq) continue;  // nevyžiadaný rámec
      if (h.readUInt32LE(7) !== this.serial) throw new Error("odpoveď od loggera s iným sériovým číslom");
      if (b[1] !== 0x01) throw new Error(`menič neodpovedal (stav ${b[1]})`);
      const p = b.subarray(14, len);
      if (p.length < 5) throw new Error("prázdna odpoveď Modbus: menič neodpovedá na RS485 (zlé číslo slave / iný model?)");
      if (crc16(p.subarray(0, -2)) !== p.readUInt16LE(p.length - 2)) throw new Error("chybné CRC Modbus");
      if (p[1] & 0x80) throw new Error(`výnimka Modbus ${p[2]} na 0x${addr.toString(16)}`);
      return Array.from({ length: p[2] / 2 }, (_, i) => p.readUInt16BE(3 + 2 * i));
    }
  }
}

const s16 = (v) => (v & 0x8000 ? v - 0x10000 : v);

// SOFAR G3 hybrid (HYD-3PH / HYD-ES). Výsledok: sieť + = odber, batéria + = vybíjanie.
export async function readSofar(lg) {
  const o = {};
  o.grid_kw = -s16((await lg.readHolding(0x0488, 1))[0]) * 0.01; await sleep(120);
  o.load_kw = (await lg.readHolding(0x04af, 1))[0] * 0.01; await sleep(120);
  const pv = await lg.readHolding(0x0586, 4); await sleep(120);
  o.pv1_kw = pv[0] * 0.01; o.pv2_kw = pv[3] * 0.01;
  o.pv_total_kw = (await lg.readHolding(0x05c4, 1))[0] * 0.1; await sleep(120);
  const bat = await lg.readHolding(0x0667, 2); await sleep(120);
  o.battery_kw = -s16(bat[0]) * 0.1; o.soc_pct = bat[1];
  const e = await lg.readHolding(0x0684, 24);
  ["pv", "load", "import", "export", "charge", "discharge"].forEach((n, i) => {
    o[n + "_today_kwh"] = ((e[4 * i] << 16) | e[4 * i + 1]) * 0.01;
    o[n + "_total_kwh"] = ((e[4 * i + 2] << 16) | e[4 * i + 3]) * 0.1;
  });
  return o;
}

if (import.meta.url === `file://${process.argv[1].replace(/\\/g, "/").replace(/^(?=[A-Za-z]:)/, "/")}`) {
  const args = process.argv.slice(2), opt = (k) => { const i = args.indexOf(k); return i >= 0 ? args[i + 1] : undefined; };
  const ip = args[0] && !args[0].startsWith("--") ? args[0] : null;
  if (!ip || args.includes("--discover")) {
    for (const d of await discover()) console.log(`${d.ip.padEnd(15)}  MAC ${d.mac}  SN ${d.sn}`);
  } else if (args.includes("--restart")) {
    console.log((await restart(ip)) ? "reštart odoslaný" : "logger neodpovedá na UDP 48899");
  } else {
    let sn = Number(opt("--sn")) || ((await discover(ip))[0] ?? (await discover()).find((d) => d.ip === ip))?.sn;
    if (!sn) { console.error("logger neodpovedal na vyhľadanie, zadaj --sn"); process.exit(1); }
    const lg = new Logger(ip, sn), loop = Number(opt("--loop")) || 0;
    do {
      const t0 = Date.now();
      try {
        const d = await readSofar(lg);
        console.log(new Date().toTimeString().slice(0, 8), Object.entries(d).map(([k, v]) => `${k}=${+v.toFixed(2)}`).join("  "), `(${Date.now() - t0} ms)`);
      } catch (e) { console.log("chyba:", e.message); lg.close(); }
      if (loop) await sleep(loop * 1000);
    } while (loop);
    lg.close();
  }
}
