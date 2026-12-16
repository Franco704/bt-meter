#!/usr/bin/env python3
"""Medidor Bluetooth (LE y clásico): RSSI, throughput, mapa de canales y PHY, con interfaz web local,
CSV, gráficas PNG, informe PDF y comparación de mediciones.

Uso:
  python3 bt_meter.py            # abre la interfaz (pide sudo una vez para los comandos HCI)
  python3 bt_meter.py --demo     # interfaz con datos simulados, sin Bluetooth ni sudo
  python3 bt_meter.py --informe mediciones/X.csv           # PNG + PDF de una medición guardada
  python3 bt_meter.py --comparar mediciones/A.csv mediciones/B.csv ...
  python3 bt_meter.py --selftest
"""
import asyncio, csv, json, math, os, random, re, select, socket, struct, subprocess, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "mediciones")
HCIGETDEVINFO = 0x800448D3   # _IOR('H', 211, int)
HCIGETCONNINFO = 0x800448D5  # _IOR('H', 213, int)
ACL_LINK, LE_LINK = 0x01, 0x80
OP_READ_RSSI = 0x1405        # OGF 0x05 / OCF 0x0005
OP_READ_AFH_MAP = 0x1406     # OGF 0x05 / OCF 0x0006
OP_LE_READ_CHMAP = 0x2015    # OGF 0x08 / OCF 0x0015
OP_LE_READ_PHY = 0x2030      # OGF 0x08 / OCF 0x0030
PHY = {1: "1M", 2: "2M", 3: "Coded"}
MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
TIPOS = ("LE", "Clásico")
CSV_COLS = ["tiempo_s", "hora", "adaptador", "dispositivo", "tipo", "rssi_dbm", "throughput_kbps",
            "canales_usados", "mapa_canales", "phy_tx", "phy_rx", "etiqueta"]


def channel_map_bits(raw, n):
    """Bytes LSB-first -> lista de n canales: 1 = en uso, 0 = excluido (LE: 37, AFH clásico: 79)."""
    v = int.from_bytes(raw, "little")
    return [(v >> i) & 1 for i in range(n)]


def parse_cmd_complete(pkt, opcode):
    """Si pkt es un evento Command Complete del opcode dado, devuelve sus parámetros desde el status."""
    if len(pkt) >= 7 and pkt[0] == 0x04 and pkt[1] == 0x0E and struct.unpack_from("<H", pkt, 4)[0] == opcode:
        return pkt[6:]
    return None


def adapters():
    return sorted((n for n in os.listdir("/sys/class/bluetooth") if re.fullmatch(r"hci\d+", n)),
                  key=lambda n: int(n[3:])) if os.path.isdir("/sys/class/bluetooth") else []


class Hci:
    """Socket HCI crudo (requiere root / CAP_NET_RAW)."""

    def __init__(self, dev):
        self.dev = dev
        self.s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        self.s.setsockopt(0, 2, struct.pack("<IIIH2x", 1 << 4, 0xFFFFFFFF, 0xFFFFFFFF, 0))  # SOL_HCI, HCI_FILTER: solo eventos; 16 bytes con padding, kernels nuevos rechazan 14
        self.s.bind((dev,))
        self.s.settimeout(2)

    def _devinfo(self):
        buf = bytearray(struct.pack("<H", self.dev) + bytes(126))
        import fcntl  # solo Linux; importado acá para que --demo e --informe anden en Windows
        fcntl.ioctl(self.s.fileno(), HCIGETDEVINFO, buf, True)
        return buf

    def address(self):
        # struct hci_dev_info: dev_id (2) + name (8) + bdaddr (6, invertida)
        return ":".join(f"{b:02X}" for b in self._devinfo()[10:16][::-1])

    def bytes_total(self):
        # hci_dev_stats empieza en el offset 52; byte_rx y byte_tx son sus dos últimos u32
        return sum(struct.unpack_from("<2I", self._devinfo(), 84))

    def handle(self, mac, link):
        # struct hci_conn_info_req (8 bytes) + struct hci_conn_info (16 bytes); el handle queda en el offset 8
        buf = bytearray(bytes.fromhex(mac.replace(":", ""))[::-1] + bytes([link, 0]) + bytes(16))
        import fcntl  # solo Linux; importado acá para que --demo e --informe anden en Windows
        fcntl.ioctl(self.s.fileno(), HCIGETCONNINFO, buf, True)
        return struct.unpack_from("<H", buf, 8)[0]

    def cmd(self, opcode, params):
        self.s.send(struct.pack("<BHB", 1, opcode, len(params)) + params)
        end = time.monotonic() + 2
        while time.monotonic() < end:
            r = parse_cmd_complete(self.s.recv(260), opcode)
            if r is not None:
                if r[0]:
                    raise OSError(f"el controlador respondió 0x{r[0]:02x}")
                return r
        raise TimeoutError("el controlador no respondió")


class Echo:
    """Eco L2CAP (como l2ping) contra un dispositivo clásico: abre el enlace ACL y mide bytes de ida y vuelta.
    No necesita emparejar ni que el otro lado instale nada. Corre dentro del proceso root."""

    def __init__(self, hci, mac):
        self.hci, self.local, self.mac, self.size = hci, hci.address(), mac, 600
        self.bytes, self.stop, self.info, self.t = 0, False, "Abriendo enlace ACL…", time.monotonic()
        self.ok, self.adapter_bytes = False, hci.bytes_total()  # ok: el dispositivo respondió al menos un eco
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while not self.stop:
            s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_L2CAP)
            try:
                s.bind((self.local, 0))
                s.settimeout(10)
                s.connect((self.mac, 0))
                ident = 0
                self.info = f"Eco L2CAP de {self.size} bytes"
                while not self.stop:
                    ident = ident % 200 + 1  # el identificador 0 no es válido
                    s.send(struct.pack("<BBH", 0x08, ident, self.size) + bytes(self.size))  # Echo Request
                    while True:
                        r = s.recv(self.size + 64)
                        if len(r) < 4 or r[1] != ident:
                            continue
                        if r[0] == 0x09:  # Echo Response
                            self.bytes += 2 * self.size
                            self.ok = True
                        elif r[0] == 0x01:  # Command Reject: suele ser MTU de señalización excedida
                            if self.size == 44:
                                raise OSError("el dispositivo rechaza el eco L2CAP")
                            self.size = 44  # tamaño por defecto de l2ping, lo acepta cualquier dispositivo
                            self.info = f"Eco L2CAP de {self.size} bytes"
                        break
            except OSError as e:
                self.info = f"Sin enlace ACL ({e}); reintentando"
                time.sleep(2)
            finally:
                s.close()

    def sample(self):
        now = time.monotonic()
        n, self.bytes = self.bytes, 0
        total = self.hci.bytes_total()
        info = self.info
        if not self.ok:  # muchos auriculares no contestan el eco: se mide todo el tráfico del adaptador (el audio)
            n, info = total - self.adapter_bytes, f"Sin respuesta al eco ({self.info}); tráfico total del adaptador"
        self.adapter_bytes = total
        kbps, self.t = n * 8 / (now - self.t) / 1000, now
        return {"kbps": round(kbps, 2), "info": info}


def hci_helper():
    """Proceso root. Lee por stdin 'hciN MAC TIPO' (o línea vacía = nada) y cada 1 s imprime JSON con
    RSSI, mapa de canales, PHY (LE) o throughput de eco (clásico). Termina cuando se cierra stdin."""
    target, hci, h, echo = None, None, None, None
    while True:
        if select.select([sys.stdin], [], [], 1)[0]:
            line = sys.stdin.readline()
            if not line:
                return
            if echo:
                echo.stop = True
            target, hci, h, echo = (line.split() or None), None, None, None
            continue
        if not target:
            continue
        out = echo.sample() if echo else {}
        try:
            if hci is None:  # se abre acá y no al leer stdin, así un fallo se reintenta en vez de matar el proceso
                dev = Hci(int(target[0][3:]))
                echo = Echo(dev, target[1]) if target[2] == "Clásico" else None
                hci = dev
            if h is None:
                h = hci.handle(target[1], ACL_LINK if echo else LE_LINK)
            hp = struct.pack("<H", h)
            out["rssi"] = struct.unpack_from("<b", hci.cmd(OP_READ_RSSI, hp), 3)[0]
            if echo:
                out["map"] = channel_map_bits(hci.cmd(OP_READ_AFH_MAP, hp)[4:14], 79)
            else:
                out["map"] = channel_map_bits(hci.cmd(OP_LE_READ_CHMAP, hp)[3:8], 37)
                phy = hci.cmd(OP_LE_READ_PHY, hp)
                out["tx"], out["rx"] = PHY.get(phy[3]), PHY.get(phy[4])
        except Exception as e:  # todavía sin conexión, o se cayó: reintenta (nunca debe morir este proceso)
            h = None
            out["err"] = str(e)
        print(json.dumps(out), flush=True)


class Helper:
    """Lado usuario del proceso root (o datos simulados con demo=True)."""

    def __init__(self, demo):
        self.demo, self.last, self.at = demo, {}, 0
        if not demo:
            self._start()

    def _start(self):
        self.p = subprocess.Popen(["sudo", sys.executable, os.path.abspath(__file__), "--hci-helper"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            self.last, self.at = json.loads(line), time.monotonic()

    def watch(self, adapter, mac, tipo):
        self.last = {}
        if not self.demo:
            if self.p.poll() is not None:  # el proceso root terminó: se relanza en vez de romper con BrokenPipe
                self._start()
            self.p.stdin.write(f"{adapter} {mac} {tipo}\n" if mac else "\n")
            self.p.stdin.flush()

    def fresh(self, t, tipo):
        if self.demo:  # simula una red Wi-Fi en el canal 6 (2426-2448 MHz) que aparece y desaparece
            hole = 20 < t % 90
            rssi = round(-62 + 8 * math.sin(t / 15) + random.gauss(0, 2))
            if tipo == "Clásico":
                return {"rssi": rssi, "kbps": round(random.uniform(60, 90), 2), "info": "Demo: eco L2CAP de 600 bytes",
                        "map": [0 if hole and 24 <= k <= 46 else 1 for k in range(79)]}
            return {"rssi": rssi, "tx": "2M", "rx": "2M", "map": [0 if hole and 11 <= k <= 20 else 1 for k in range(37)]}
        if time.monotonic() - self.at < 2.5:
            return self.last
        return {"err": self.last.get("err", "sin datos del controlador")}


class Session:
    def __init__(self, adapter, mac, tipo, helper, demo):
        self.adapter, self.mac, self.tipo, self.helper, self.demo = adapter, mac, tipo, helper, demo
        self.rows, self.label, self.info, self.hci = [], "", "Conectando…", ""
        self.bytes, self.connected, self.stop = 0, False, False
        self.lock = threading.Lock()
        os.makedirs(DATA, exist_ok=True)
        self.path = os.path.join(DATA, f"{time.strftime('%Y%m%d-%H%M%S')}_{mac.replace(':', '')}.csv")
        self.f = open(self.path, "w", newline="", encoding="utf-8")
        self.w = csv.writer(self.f)
        self.w.writerow(CSV_COLS)
        helper.watch(adapter, mac, tipo)
        if tipo == "LE":  # en clásico el throughput lo mide el eco L2CAP del proceso root
            threading.Thread(target=self._gatt, daemon=True).start()
        threading.Thread(target=self._sample, daemon=True).start()

    def _gatt(self):
        if self.demo:
            self.connected, self.info = True, "Demo: escritura sin respuesta, MTU 247"
            while not self.stop:
                time.sleep(0.05)
                with self.lock:
                    self.bytes += int(random.uniform(500, 900))
            return
        try:
            asyncio.run(self._gatt_loop())
        except Exception as e:
            self.info = f"Falló la conexión GATT: {e}"
        self.connected = False

    async def _gatt_loop(self):
        """Satura una característica GATT; el muestreador convierte los bytes en kbit/s."""
        from bleak import BleakClient
        async with BleakClient(self.mac, timeout=20, bluez={"adapter": self.adapter}) as c:
            chars = [ch for s in c.services for ch in s.characteristics]
            w = next((ch for ch in chars if "write-without-response" in ch.properties), None)
            r = None
            if w is None:
                for ch in (ch for ch in chars if "read" in ch.properties):
                    try:
                        await c.read_gatt_char(ch)  # algunas piden cifrado: busca una que responda
                        r = ch
                        break
                    except Exception:
                        pass
            self.connected = True
            if w is None and r is None:
                self.info = "Conectado. El dispositivo no tiene características escribibles ni legibles: sin throughput."
                while c.is_connected and not self.stop:
                    await asyncio.sleep(0.5)
                return
            payload = bytes(max(c.mtu_size - 3, 20))
            self.info = f"{'Escritura sin respuesta' if w else 'Lectura'} en {(w or r).uuid}, MTU {c.mtu_size}"
            while c.is_connected and not self.stop:
                n = len(payload) if w else 0
                if w:
                    await c.write_gatt_char(w, payload, response=False)
                else:
                    n = len(await c.read_gatt_char(r))
                with self.lock:
                    self.bytes += n
        if not self.stop:
            self.info = "El dispositivo se desconectó."

    def _sample(self):
        t0 = last = time.monotonic()
        while not self.stop:
            time.sleep(1 - (time.monotonic() - t0) % 1)
            now = time.monotonic()
            with self.lock:
                n, self.bytes = self.bytes, 0
            h = self.helper.fresh(now - t0, self.tipo)
            self.hci = h.get("err", "")
            if self.tipo == "LE":
                thr = round(n * 8 / (now - last) / 1000, 2) if self.connected else None
            else:
                thr, self.info = h.get("kbps"), h.get("info", self.info)
            m = h.get("map")
            row = {"tiempo_s": round(now - t0, 1), "hora": time.strftime("%H:%M:%S"), "adaptador": self.adapter,
                   "dispositivo": self.mac, "tipo": self.tipo, "rssi_dbm": h.get("rssi"), "throughput_kbps": thr,
                   "canales_usados": sum(m) if m else None, "mapa_canales": "".join(map(str, m)) if m else "",
                   "phy_tx": h.get("tx"), "phy_rx": h.get("rx"), "etiqueta": self.label}
            last = now
            self.rows.append(row)
            self.w.writerow(["" if row[k] is None else row[k] for k in CSV_COLS])
            self.f.flush()  # cada muestra queda en disco aunque se corte la sesión
        self.f.close()

    def close(self):
        self.stop = True
        self.helper.watch(self.adapter, None, None)


class App:
    def __init__(self, demo):
        self.demo, self.helper, self.session = demo, Helper(demo), None

    def adapters(self):
        return ["hci0"] if self.demo and not adapters() else adapters()


# IDs de fabricante del Bluetooth SIG más comunes, para reconocer dispositivos BLE que no anuncian nombre
COMPANIES = {0x004C: "Apple", 0x0006: "Microsoft", 0x0075: "Samsung", 0x00E0: "Google", 0x027D: "Huawei",
             0x038F: "Xiaomi", 0x0157: "Huami (Amazfit/Mi Band)", 0x0087: "Garmin", 0x012D: "Sony",
             0x009E: "Bose", 0x0057: "Harman (JBL)", 0x0059: "Nordic Semiconductor", 0x02E5: "Espressif (ESP32)"}
# clase mayor de dispositivo clásico (Class of Device, bits 8-12)
MAJOR_CLASS = {1: "Computadora", 2: "Teléfono", 3: "Red", 4: "Audio/video", 5: "Periférico", 6: "Imagen", 7: "Wearable"}


async def scan_le(adapter):
    from bleak import BleakScanner
    found = await BleakScanner.discover(timeout=8, return_adv=True, bluez={"adapter": adapter})
    return [{"mac": d.address, "rssi": adv.rssi, "name": d.name or adv.local_name or "",
             "hint": next((COMPANIES[c] for c in adv.manufacturer_data if c in COMPANIES), "")}
            for d, adv in sorted(found.values(), key=lambda x: -x[1].rssi)]


async def scan_classic(adapter):
    """Búsqueda BR/EDR por D-Bus de BlueZ. Incluye los emparejados aunque no estén visibles (sin RSSI)."""
    from dbus_fast import BusType, Variant
    from dbus_fast.aio import MessageBus
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        path = f"/org/bluez/{adapter}"
        ad = bus.get_proxy_object("org.bluez", path, await bus.introspect("org.bluez", path)).get_interface("org.bluez.Adapter1")
        await ad.call_set_discovery_filter({"Transport": Variant("s", "bredr")})
        await ad.call_start_discovery()
        await asyncio.sleep(8)
        await ad.call_stop_discovery()
        om = bus.get_proxy_object("org.bluez", "/", await bus.introspect("org.bluez", "/")).get_interface(
            "org.freedesktop.DBus.ObjectManager")
        found = []
        for p, ifs in (await om.call_get_managed_objects()).items():
            d = {k: v.value for k, v in ifs.get("org.bluez.Device1", {}).items()}
            if not p.startswith(path + "/") or "Class" not in d or not ("RSSI" in d or d.get("Paired")):
                continue  # sin Class no es clásico; sin RSSI ni emparejado no se vio en esta búsqueda
            hint = MAJOR_CLASS.get((d["Class"] >> 8) & 0x1F, "")
            found.append({"mac": d["Address"], "rssi": d.get("RSSI"), "name": d.get("Name", ""),
                          "hint": hint + (", emparejado" if d.get("Paired") else "")})
        return sorted(found, key=lambda x: -(x["rssi"] if x["rssi"] is not None else -999))
    finally:
        bus.disconnect()


def saved_sessions():
    """Mediciones guardadas, la más nueva primero."""
    out = []
    for f in sorted(os.listdir(DATA) if os.path.isdir(DATA) else [], reverse=True):
        if not f.endswith(".csv"):
            continue
        with open(os.path.join(DATA, f), newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        if rows:
            out.append({"file": f, "mac": rows[0]["dispositivo"], "adapter": rows[0]["adaptador"],
                        "tipo": rows[0].get("tipo") or "LE", "date": f"{f[6:8]}/{f[4:6]}", "start": rows[0]["hora"],
                        "duration": float(rows[-1]["tiempo_s"]), "samples": len(rows),
                        "labels": len({r["etiqueta"] for r in rows})})
    return out


def data_path(rel):
    """Ruta dentro de mediciones/ o None si intenta salir de la carpeta."""
    p = os.path.realpath(os.path.join(DATA, rel))
    return p if p.startswith(os.path.realpath(DATA) + os.sep) else None


def make_handler(app):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code, body, ctype="application/json", extra=()):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def send_file(self, p, ctype, download=False):
            with open(p, "rb") as f:
                extra = [("Content-Disposition", f'attachment; filename="{os.path.basename(p)}"')] if download else []
                self.send(200, f.read(), ctype, extra)

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            s = app.session
            if u.path == "/":
                self.send_file(os.path.join(HERE, "ui.html"), "text/html; charset=utf-8")
            elif u.path == "/api/adapters":
                self.send(200, {"adapters": app.adapters(), "demo": app.demo})
            elif u.path == "/api/scan":
                if q.get("adapter") not in app.adapters() or q.get("tipo") not in TIPOS:
                    return self.send(400, {"error": "Elegí un adaptador y un tipo de la lista."})
                if app.demo:
                    return self.send(200, [{"mac": "C0:FF:EE:12:34:56", "rssi": -48, "name": "Celular (demo)", "hint": ""},
                                           {"mac": "4C:22:11:00:AA:BB", "rssi": -63, "name": "", "hint": "Apple"},
                                           {"mac": "A4:C1:38:00:11:22", "rssi": None, "name": "Auriculares (demo)",
                                            "hint": "Audio/video, emparejado"}])
                try:
                    self.send(200, asyncio.run((scan_le if q["tipo"] == "LE" else scan_classic)(q["adapter"])))
                except Exception as e:
                    self.send(500, {"error": f"No se pudo buscar con {q['adapter']}: {e}"})
            elif u.path == "/api/rows":
                if not s:
                    return self.send(200, {"session": None})
                since = int(q.get("since", 0))
                self.send(200, {"session": {"adapter": s.adapter, "mac": s.mac, "tipo": s.tipo, "path": s.path,
                                            "file": os.path.basename(s.path), "info": s.info, "hci": s.hci,
                                            "label": s.label, "running": not s.stop},
                                "rows": s.rows[since:]})
            elif u.path == "/api/sessions":
                self.send(200, saved_sessions())
            elif u.path.startswith("/files/"):
                p = data_path(unquote(u.path[len("/files/"):]))
                ctype = {".png": "image/png", ".pdf": "application/pdf", ".csv": "text/csv; charset=utf-8"}.get(
                    os.path.splitext(p or "")[1])
                if not p or not ctype or not os.path.isfile(p):
                    return self.send(404, {"error": "no existe"})
                self.send_file(p, ctype, download=p.endswith(".csv"))
            else:
                self.send(404, {"error": "no existe"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if self.path == "/api/start":
                mac = str(body.get("mac", "")).upper()
                # estos valores llegan al proceso root: se validan acá
                if body.get("adapter") not in app.adapters() or not MAC_RE.match(mac) or body.get("tipo") not in TIPOS:
                    return self.send(400, {"error": "Adaptador, dirección o tipo inválidos."})
                if app.session:
                    app.session.close()
                app.session = Session(body["adapter"], mac, body["tipo"], app.helper, app.demo)
                self.send(200, {"ok": True})
            elif self.path == "/api/stop" and app.session:
                app.session.close()
                self.send(200, {"ok": True})
            elif self.path == "/api/label" and app.session:
                app.session.label = str(body.get("label", "")).strip()[:60]
                self.send(200, {"ok": True})
            elif self.path in ("/api/report", "/api/compare"):
                import informe
                files = body.get("files") or []
                paths = [data_path(f) for f in files if isinstance(f, str) and f.endswith(".csv")]
                if not paths or None in paths or not all(map(os.path.isfile, paths)):
                    return self.send(400, {"error": "Elegí mediciones de la lista."})
                try:
                    if self.path == "/api/report":
                        out, made = informe.report(paths[0])
                    elif len(paths) < 2:
                        return self.send(400, {"error": "Elegí al menos dos mediciones para comparar."})
                    else:
                        out, made = informe.compare(paths, DATA)
                    rel = os.path.relpath(out, DATA)
                    self.send(200, {"dir": out, "files": [f"{rel}/{f}" for f in made]})
                except Exception as e:
                    self.send(500, {"error": f"No se pudo generar: {e}"})
            else:
                self.send(400, {"error": "No hay una medición en curso."})

    return H


def serve(demo):
    if not demo:
        subprocess.run(["sudo", "-v"], check=True)  # la contraseña se pide una sola vez, acá
    app = App(demo)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", 8765), make_handler(app))  # solo esta PC
    except OSError:
        sys.exit("El puerto 8765 está ocupado: probablemente el medidor ya está abierto en otra terminal.")
    url = "http://127.0.0.1:8765/"
    print(f"Interfaz en {url}  (Ctrl+C para salir)")
    webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.session:
            app.session.close()


def selftest():
    import tempfile
    import informe
    assert channel_map_bits(bytes([0xFF, 0xFF, 0xFF, 0xFF, 0x1F]), 37) == [1] * 37
    assert channel_map_bits(bytes([0x01, 0, 0, 0, 0x10]), 37) == [1] + [0] * 35 + [1]
    assert channel_map_bits(bytes([0xFF] * 9 + [0x7F]), 79) == [1] * 79
    assert [informe.chan_mhz("LE", k) for k in (0, 10, 11, 36)] == [2404, 2424, 2428, 2478]
    assert [informe.chan_mhz("Clásico", k) for k in (0, 78)] == [2402, 2480]
    pkt = bytes([0x04, 0x0E, 0x08, 0x01, 0x05, 0x14, 0x00, 0x40, 0x00, 0xC4])  # Read RSSI, handle 0x40, -60 dBm
    r = parse_cmd_complete(pkt, OP_READ_RSSI)
    assert r[0] == 0 and struct.unpack_from("<b", r, 3)[0] == -60
    assert parse_cmd_complete(pkt, OP_LE_READ_CHMAP) is None
    # Read AFH Channel Map: status, handle (2), modo, mapa (10 bytes); canal 0 excluido
    afh = parse_cmd_complete(bytes([0x04, 0x0E, 0x10, 0x01, 0x06, 0x14, 0x00, 0x0B, 0x00, 0x01]) + bytes([0xFE] + [0xFF] * 8 + [0x7F]), OP_READ_AFH_MAP)
    assert channel_map_bits(afh[4:14], 79) == [0] + [1] * 78
    assert MAC_RE.match("C0:FF:EE:12:34:56") and not MAC_RE.match("C0:FF:EE:12:34:56; rm -rf /")
    with tempfile.TemporaryDirectory() as d:  # CSV sintéticos con n = 2 y n = 3, RSSI(1 m) = -40 dBm
        paths = []
        for n, tipo, nmap in ((2, "LE", 37), (3, "Clásico", 79)):
            p = os.path.join(d, f"2026010{n}-120000_X.csv")
            with open(p, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(CSV_COLS)
                for i, dist in enumerate([1, 1, 2, 2, 4, 4]):
                    w.writerow([i, "12:00:00", "hci0", "X", tipo, round(-40 - 10 * n * math.log10(dist), 3), 100,
                                nmap, "1" * nmap, "", "", f"{dist} m"])
            paths.append(p)
            assert abs(informe.pathloss(informe.load(p))[0] - n) < 1e-3
            out, files = informe.report(p)
            assert files[-1] == "informe.pdf" and "perdida_trayecto.png" in files, files
        out, files = informe.compare(paths, d)
        assert files == ["rssi_comparado.png", "throughput_comparado.png", "canales_comparado.png",
                         "perdida_trayecto_comparada.png", "comparacion.pdf"], files
    print("selftest OK")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--selftest"]:
        selftest()
    elif a[:1] == ["--hci-helper"]:
        hci_helper()
    elif a[:1] == ["--informe"] and len(a) == 2:
        import informe
        out, files = informe.report(a[1])
        print("\n".join(os.path.join(out, f) for f in files))
    elif a[:1] == ["--comparar"] and len(a) >= 3:
        import informe
        out, files = informe.compare(a[1:], DATA)
        print("\n".join(os.path.join(out, f) for f in files))
    else:
        serve("--demo" in a)
