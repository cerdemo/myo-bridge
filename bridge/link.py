"""One dongle, one armband: a thread that owns the serial port, connects, streams, and reconnects after a drop.

Everything that touches the port runs in this thread. Other threads ask for things (scan, vibrate, connect) with
call(), which queues the request and waits for the result.
"""
import queue
import struct
import threading
import time

import serial

from myo import Myo, BT, discover_myos, EMG_Mode, IMU_Mode, Classifier_Mode
from myo.myohw import ORIENTATION_SCALE, ACCELEROMETER_SCALE, GYROSCOPE_SCALE

from .clock import StreamClock, FLAG_WARMUP


class Link(threading.Thread):
    def __init__(self, port, cfg, registry, out, recorder=None, log=print):
        super().__init__(daemon=True, name="link-" + port.replace("\\", "/").rsplit("/", 1)[-1])
        self.port, self.cfg, self.registry, self.out, self.recorder, self.log = port, cfg, registry, out, recorder, log
        self.bt = None
        self.myo = None
        self.mac = None            # armband this link should hold
        self.role = None           # left, right, or None (connected but not publishing: being identified)
        self.state = "idle"
        self.cmds = queue.Queue()
        self.stop_flag = False
        self.emg_clock = self.imu_clock = None
        self.battery = None
        self.connects = 0          # successful connections (more than one: reconnections)
        self.drops = 0
        self._t_last_emg = 0.0
        self._t_battery = 0.0
        self._t_stats = time.time()
        self._n_stats = [0, 0]
        self._last_stats = dict(emg_hz=0.0, imu_hz=0.0)
        self._next_attempt = 0.0
        self._last_port_error = None
        self._timeouts = 0         # command time-outs in a row

    # --- requests from other threads
    def call(self, fn, *args, timeout=30.0):
        """Run fn(self, *args) in the link's thread and return its result (raises what it raised)."""
        done = threading.Event()
        box = {}

        def job():
            try:
                box["r"] = fn(*args)
            except Exception as e:  # handed back to the caller
                box["e"] = e
            done.set()
        self.cmds.put(job)
        if not done.wait(timeout):
            raise TimeoutError("link %s busy" % self.port)
        if "e" in box:
            raise box["e"]
        return box.get("r")

    @property
    def free(self):
        return self.mac is None

    def assign(self, mac, role):
        """Hold this armband in this role (role None: connect but do not publish)."""
        def do():
            if mac != self.mac:
                self._disconnect()
                self.emg_clock = self.imu_clock = None
                self.connects = 0
            self.mac, self.role = mac, role
            self._next_attempt = 0.0
            if self.myo is not None and self.myo.conn is not None and role:
                self._set_state("streaming")
        return self.call(do)

    def release_role(self):
        """Stop publishing, stay connected (the first half of a swap)."""
        def do():
            self.role = None
        return self.call(do)

    def release(self):
        def do():
            self._disconnect()
            self.mac = self.role = None
            self._set_state("idle")
        return self.call(do)

    def scan(self, seconds):
        """Myos in range as seen from this dongle: {mac: dict(mac, name, rssi)}. Only while not connected."""
        def do():
            if self.myo is not None and self.myo.conn is not None:
                return {}
            self._open()
            return discover_myos(self.bt, seconds, verbose=False)
        return self.call(do, timeout=seconds + 10)

    def vibrate(self, kind=1):
        def do():
            if self.myo is not None and self.myo.conn is not None:
                self.myo.vibrate(int(kind))
                return True
            return False
        return self.call(do)

    def wait_connected(self, timeout):
        t = time.time() + timeout
        while time.time() < t:
            if self.myo is not None and self.myo.conn is not None and self.state in ("streaming", "connected"):
                return True
            time.sleep(0.05)
        return False

    def stop(self):
        self.stop_flag = True

    # --- inside the thread
    def _set_state(self, s):
        if s != self.state:
            self.state = s
            if self.role:
                self.out.status(self.role, s, self.mac or "", self.registry.name(self.mac) if self.mac else "")
            self.log("[%s] %s %s %s" % (self.role or "-", self.port, s, self.mac or ""))

    def _open(self):
        if self.bt is None:
            self.bt = BT(tty=self.port, baudrate=115200, timeout=0.02)
            self.myo = Myo(adapter=self.bt)
            self.myo.emg_packet_handlers.append(self._on_emg)
            self.myo.imu_packet_handlers.append(self._on_imu)
            self.myo.battery_handlers.append(self._on_battery)
            self.myo.disconnect_handlers.append(self._on_disconnect)
            try:
                self.bt.end_scan()
            except TimeoutError:
                pass

    def _close(self):
        if self.bt is not None:
            self.bt.close()
        self.bt = self.myo = None

    def _disconnect(self):
        if self.myo is not None and self.myo.conn is not None:
            try:
                self.myo.disconnect()
            except (TimeoutError, serial.SerialException, OSError):
                self.myo.conn = None

    def _connect(self):
        self._set_state("connecting")
        emg_rate, imu_rate = self.registry.rates(self.mac)
        try:
            self.myo.connect(self.mac, timeout=self.cfg["connect_timeout_s"])
        except (TimeoutError, ConnectionError):
            self._set_state("searching")
            self._next_attempt = time.time() + 1.0
            return
        self.myo.sleep_mode(1)  # never sleep
        emg = EMG_Mode.send_emg if self.cfg["emg_mode"] == "filtered" else EMG_Mode.send_emg_raw
        if self.emg_clock is None:
            self.emg_clock = StreamClock(emg_rate, per_packet=2, turns=4)
            self.imu_clock = StreamClock(imu_rate, per_packet=1, turns=None)
        else:
            self.emg_clock.resync()
            self.imu_clock.resync()
        self._t_last_emg = time.time() + 2.0  # grace period for the first packet
        self.myo.set_mode(emg.value, IMU_Mode.send_data.value, Classifier_Mode.disabled.value)
        self.connects += 1
        self._timeouts = 0
        if self.cfg.get("vibrate_on_connect") and self.connects == 1:
            self.myo.vibrate(int(self.cfg["vibrate_on_connect"]))
        try:
            self.battery = self.myo.get_battery()
            self._t_battery = time.time()
            if self.battery is not None and self.role:
                self.out.battery(self.role, self.battery)
        except TimeoutError:
            pass
        self.registry_name = self.myo.name
        self._set_state("streaming" if self.role else "connected")

    def _on_disconnect(self, reason):
        self.drops += 1
        self.log("[%s] dropped (reason 0x%04X)" % (self.role or "-", reason))
        self._set_state("lost")

    def _on_emg(self, t, turn, payload):
        self._t_last_emg = t
        r = self.emg_clock.packet(t, turn, payload)
        if r is None or not self.role:
            return
        k, flags, times = r
        v = struct.unpack("<16b", payload)
        self.out.emg(self.role, times[0], k, flags, v[:8])
        self.out.emg(self.role, times[1], k + 1, flags & FLAG_WARMUP, v[8:])
        self._n_stats[0] += 2
        rec = self.recorder
        if rec is not None and rec.active:
            rec.add(self.role, "emg", k, t, v[:8])
            rec.add(self.role, "emg", k + 1, t, v[8:])

    def _on_imu(self, t, payload):
        r = self.imu_clock.packet(t, None, payload)
        if r is None or not self.role:
            return
        k, flags, times = r
        v = struct.unpack("<10h", payload)
        quat = tuple(x / ORIENTATION_SCALE for x in v[:4])
        acc = tuple(x / ACCELEROMETER_SCALE for x in v[4:7])
        gyro = tuple(x / GYROSCOPE_SCALE for x in v[7:10])
        self.out.imu(self.role, times[0], k, flags, quat, acc, gyro)
        self._n_stats[1] += 1
        rec = self.recorder
        if rec is not None and rec.active:
            rec.add(self.role, "imu", k, t, quat + acc + gyro)

    def _on_battery(self, level):
        self.battery = level
        if self.role:
            self.out.battery(self.role, level)

    def stats(self):
        s = dict(port=self.port, role=self.role, mac=self.mac, state=self.state, battery=self.battery,
                 connects=self.connects, drops=self.drops, **self._last_stats)
        for name, c in (("emg", self.emg_clock), ("imu", self.imu_clock)):
            if c is not None:
                s.update({"%s_%s" % (name, k): v for k, v in c.stats().items()})
        return s

    def _periodic(self, now):
        if now - self._t_stats >= self.cfg["stats_period_s"]:
            dt = now - self._t_stats
            self._last_stats = dict(emg_hz=self._n_stats[0] / dt, imu_hz=self._n_stats[1] / dt)
            self._n_stats = [0, 0]
            self._t_stats = now
            if self.role and self.emg_clock is not None and self.state == "streaming":
                e, i = self.emg_clock, self.imu_clock
                self.out.stats(self.role, self._last_stats["emg_hz"], self._last_stats["imu_hz"], e.lost, i.lost,
                               e.repeats, i.repeats)
        connected = self.myo is not None and self.myo.conn is not None
        if connected and now - self._t_last_emg > self.cfg["drop_timeout_s"]:
            self.log("[%s] no data for %.1f s" % (self.role or "-", now - self._t_last_emg))
            self.drops += 1
            self._disconnect()
            self._set_state("lost")
        elif connected and now - self._t_battery > self.cfg["battery_poll_s"]:
            self._t_battery = now
            try:
                b = self.myo.get_battery()
                if b is not None:
                    self._on_battery(b)
            except TimeoutError:
                pass

    def run(self):
        while not self.stop_flag:
            try:
                self._open()
                if self.mac and self.myo.conn is None and time.time() >= self._next_attempt:
                    self._connect()
                self.bt.recv_packet(0.02)
                while True:
                    try:
                        job = self.cmds.get_nowait()
                    except queue.Empty:
                        break
                    job()
                self._periodic(time.time())
            except TimeoutError as e:  # before OSError, of which it is a subclass
                self.log("[%s] %s" % (self.role or "-", e))
                self._timeouts += 1
                if self.myo is not None:
                    self._disconnect()
                if self.mac:
                    self._set_state("lost")
                if self._timeouts >= 3:  # the dongle stopped answering: reopen its port
                    self._timeouts = 0
                    self._close()
                continue
            except (serial.SerialException, OSError) as e:
                if str(e) != self._last_port_error:  # a port that will not open: say it once, not every second
                    self._last_port_error = str(e)
                    self.log("[%s] dongle %s: %s" % (self.role or "-", self.port, e))
                self._close()
                self._set_state("no dongle")
                time.sleep(1.0)
                continue
            self._last_port_error = None
        # stopping
        try:
            self._disconnect()
        finally:
            if self.role:
                self.out.status(self.role, "stopped", self.mac or "", "")
            self._close()
