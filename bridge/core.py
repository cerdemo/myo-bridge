"""The bridge: find the dongles, find the armbands, give each role an armband and a dongle, keep them connected.

Roles come from the registry, by MAC address. Which dongle takes which armband does not matter, so the order of
the serial ports and of the scan results has no effect on the roles. An armband not in the registry (or without a
role) is offered for a free role: it vibrates and the owner says which arm buzzed; the answer is saved.
"""
import threading
import time

from myo import find_dongles

from .link import Link
from .osc_out import OscOut
from .recorder import Recorder
from .settings import ROLES, norm_mac


class Bridge:
    def __init__(self, cfg, registry, ports=None, ask=None, log=print):
        """ports: serial ports to use (default: every dongle found). ask: function(question) -> answer, for
        identifying unknown armbands; None: never ask."""
        self.cfg, self.registry, self.log, self.ask = cfg, registry, log, ask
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
        self.connect_missing(ask=self.ask)
        self._start_server()
        threading.Thread(target=self._supervise, daemon=True, name="supervisor").start()

    def connect_missing(self, ask=None, found=None):
        """Give each missing role an armband in range: from the registry first, then (if ask) by asking."""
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
        if ask is not None:
            unknown = sorted((d for d in found.values() if not d["held"] and d["role"] not in ROLES),
                             key=lambda d: -d["rssi"])
            for d in unknown:
                if not self.missing_roles() or not self.free_links():
                    break
                self.identify(d["mac"], ask, d.get("name"))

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
            a = (ask("Armband %s (%s) is vibrating. Which arm is it on? [f]ret (left) / [p]ick (right) / "
                     "[a]gain / [n]either: " % (mac, name or "no name")) or "").strip().lower()[:1]
            if a == "a":
                continue
            break
        role = {"f": "fret", "p": "pick"}.get(a)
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
                    self.connect_missing(ask=None)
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
        d.map(P + "/connect", bg(lambda addr, *a: self.connect_missing(ask=None)))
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
