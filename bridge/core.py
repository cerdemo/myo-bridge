"""The bridge: find the dongles, find the armbands, give each role an armband and a dongle, keep them connected.

Roles (left, right) come from the registry, by MAC address. Which dongle takes which armband does not matter, so
the order of the serial ports and of the scan results has no effect on the roles. An armband not in the registry
(or without a role) takes a free role on its own: the strongest signal first, left before right. The choice is
saved, so the same armband keeps its side next time. `swap` (command line or OSC) exchanges the two sides;
`assign` asks, armband by armband, while each one vibrates.
"""
import threading
import time

from myo import find_dongles

from .link import Link
from .osc_out import OscOut
from .recorder import Recorder
from .settings import ROLES, norm_mac


class Bridge:
    def __init__(self, cfg, registry, ports=None, log=print):
        """ports: serial ports to use (default: every dongle found)."""
        self.cfg, self.registry, self.log = cfg, registry, log
        self.out = OscOut(cfg)
        self.recorder = Recorder(cfg["record_dir"], cfg["emg_mode"])
        if ports is None:
            ports = [p.device for p in find_dongles()]
        if not ports:
            raise RuntimeError("no Myo dongle found (USB 2458:0001). Is it plugged in? "
                               "python -m bridge doctor says what is missing on this machine")
        self.links = [Link(p, cfg, registry, self.out, self.recorder, log) for p in ports]
        self.stop_flag = False
        self.server = None
        self.lock = threading.Lock()

    # --- helpers
    def link_for(self, role):
        for l in self.links:
            if l.role == role:
                return l
        return None

    def free_links(self):
        return [l for l in self.links if l.free]

    def missing_roles(self):
        return [r for r in ROLES if self.link_for(r) is None]

    def scan(self, seconds=None):
        """Scan on every free dongle at once; merge by MAC address (strongest signal)."""
        seconds = seconds or self.cfg["scan_seconds"]
        free = self.free_links()
        results, threads = [], []
        for l in free:
            th = threading.Thread(target=lambda l=l: results.append(l.scan(seconds)), daemon=True)
            th.start()
            threads.append(th)
        for th in threads:
            th.join(seconds + 15)
        found = {}
        for r in results:
            for mac, d in r.items():
                if mac not in found or d["rssi"] > found[mac]["rssi"]:
                    found[mac] = dict(d, name=d.get("name") or found.get(mac, {}).get("name"))
        held = {l.mac for l in self.links if l.mac}
        for mac, d in found.items():
            d["role"] = self.registry.role(mac)
            d["known_as"] = (self.registry.get(mac) or {}).get("name")
            d["held"] = mac in held
            self.out.found(mac, d.get("name") or d["known_as"] or "", d["rssi"], d["role"] or "")
        return found

    # --- start
    def start(self):
        for l in self.links:
            l.start()
        self.log("dongles: " + ", ".join(l.port for l in self.links))
        self.connect_missing()
        self._start_server()
        threading.Thread(target=self._supervise, daemon=True, name="supervisor").start()

    def connect_missing(self, found=None):
        """Give each missing role an armband in range: the one the registry gives that role first, else an armband
        without a role (strongest signal first), which then keeps the role in the registry."""
        missing = self.missing_roles()
        if not missing or not self.free_links():
            return
        if found is None:
            found = self.scan()
            self.log("in range: " + (", ".join("%s (%s, %s, %d dBm)" % (
                m, d.get("name") or d.get("known_as") or "?", d["role"] or "no role", d["rssi"])
                for m, d in sorted(found.items(), key=lambda x: -x[1]["rssi"]) if not d["held"]) or "none"))
        for role in missing:
            cands = [d for m, d in found.items() if d["role"] == role and not d["held"]]
            if not cands or not self.free_links():
                continue
            best = max(cands, key=lambda d: d["rssi"])
            if len(cands) > 1:
                self.log("several armbands with role %s in range; taking the strongest, %s" % (role, best["mac"]))
            best["held"] = True
            self.free_links()[0].assign(best["mac"], role)
        unknown = sorted((d for d in found.values() if not d["held"] and d["role"] not in ROLES),
                         key=lambda d: -d["rssi"])
        for d in unknown:
            missing = self.missing_roles()
            if not missing or not self.free_links():
                break
            role = missing[0]
            name = (self.registry.get(d["mac"]) or {}).get("name") or d.get("name")
            self.registry.set(d["mac"], role=role, name=name)
            d["held"], d["role"] = True, role
            self.free_links()[0].assign(d["mac"], role)
            self.log("new armband %s (%s) is %s; saved. Wrong side? python -m bridge swap, or OSC %s/swap" % (
                d["mac"], name or "no name", role, self.cfg["prefix"].rstrip("/")))

    def identify(self, mac, ask, ble_name=None):
        """Connect an armband, vibrate it, ask which arm buzzed, save the answer in the registry."""
        link = self.free_links()[0]
        link.assign(mac, None)
        if not link.wait_connected(self.cfg["connect_timeout_s"] + 2):
            self.log("could not connect %s to identify it" % mac)
            link.release()
            return None
        name = ble_name or (self.registry.get(mac) or {}).get("name")
        while True:
            link.vibrate(2)
            a = (ask("Armband %s (%s) is vibrating. Which arm is it on? [l]eft / [r]ight / [a]gain / [n]either: "
                     % (mac, name or "no name")) or "").strip().lower()[:1]
            if a == "a":
                continue
            break
        role = {"l": "left", "r": "right"}.get(a)
        if role is None or role not in self.missing_roles():
            if role is not None:
                self.log("role %s is already held" % role)
            link.release()
            return None
        self.registry.set(mac, role=role, name=(self.registry.get(mac) or {}).get("name") or name)
        link.assign(mac, role)
        self.log("saved: %s is the %s arm" % (mac, role))
        return role

    def _supervise(self):
        """Once a second: the bridge's clock for receivers. Every few seconds: look for missing roles' armbands."""
        t_scan = time.time()
        while not self.stop_flag:
            time.sleep(1.0)
            self.out.ts()
            if self.missing_roles() and self.free_links() and time.time() - t_scan > 5.0:
                t_scan = time.time()
                try:
                    self.connect_missing()
                except Exception as e:  # keep supervising
                    self.log("supervisor: %s" % e)

    # --- commands over OSC
    def _start_server(self):
        try:
            from pythonosc import dispatcher, osc_server
        except ImportError:
            self.log("python-osc missing: no command port")
            return
        P = self.cfg["prefix"].rstrip("/")
        d = dispatcher.Dispatcher()

        def bg(fn):
            return lambda addr, *a: threading.Thread(target=self._safe, args=(fn, addr) + a, daemon=True).start()

        for role in ROLES:
            d.map("%s/%s/vibrate" % (P, role), bg(lambda addr, *a, role=role: self.vibrate(role, *a)))
        d.map(P + "/vibrate", bg(lambda addr, *a: [self.vibrate(r, *a) for r in ROLES]))
        d.map(P + "/scan", bg(lambda addr, *a: self.scan(*a)))
        d.map(P + "/connect", bg(lambda addr, *a: self.connect_missing()))
        d.map(P + "/swap", bg(lambda addr, *a: self.swap()))
        d.map(P + "/status", bg(lambda addr, *a: self.send_status()))
        d.map(P + "/record/start", bg(lambda addr, *a: self.record_start(*a)))
        d.map(P + "/record/stop", bg(lambda addr, *a: self.record_stop()))
        c = self.cfg["command"]
        try:
            self.server = osc_server.ThreadingOSCUDPServer((c["host"], int(c["port"])), d)
        except OSError as e:
            self.log("command port %s unavailable (%s)" % (c["port"], e))
            return
        threading.Thread(target=self.server.serve_forever, daemon=True, name="commands").start()
        self.log("commands on udp %s:%s (%s/...)" % (c["host"], c["port"], P))

    def _safe(self, fn, *a):
        try:
            fn(*a)
        except Exception as e:
            self.log("command failed: %s" % e)

    def swap(self):
        """Exchange left and right: in the registry, and on the links now streaming."""
        self.registry.swap()
        held = [(l, l.role) for l in self.links if l.role in ROLES]
        for l, _ in held:
            l.release_role()
        for l, role in held:
            l.assign(l.mac, ROLES[1 - ROLES.index(role)])
        self.log("swapped: " + (", ".join("%s is %s" % (l.mac, l.role) for l, _ in held) or "no armband connected"))
        self.send_status()

    def vibrate(self, role, kind=1):
        l = self.link_for(role)
        return l.vibrate(kind) if l else False

    def send_status(self):
        for l in self.links:
            if l.role:
                self.out.status(l.role, l.state, l.mac or "", self.registry.name(l.mac) if l.mac else "")
                if l.battery is not None:
                    self.out.battery(l.role, l.battery)
        for r in self.missing_roles():
            self.out.status(r, "searching", "", "")

    def record_start(self, name=None):
        name = self.recorder.start(name)
        self.recorder.macs = {l.role: l.mac for l in self.links if l.role}
        self.log("recording %s" % name)
        return name

    def record_stop(self):
        rates = {}
        for l in self.links:
            if l.role and l.emg_clock is not None:
                rates[("emg", l.role)] = l.emg_clock.rate
                rates[("imu", l.role)] = l.imu_clock.rate
        path = self.recorder.stop(rates)
        if path:
            self.log("wrote %s" % path)
        return path

    def stats(self):
        return [l.stats() for l in self.links]

    def stop(self):
        self.stop_flag = True
        if self.recorder.active:
            self.record_stop()
        if self.server is not None:
            self.server.shutdown()
        for l in self.links:
            l.stop()
        for l in self.links:
            l.join(3)
