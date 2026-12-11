"""A simulated Myo dongle (BlueGiga BLED112) on a pseudo-terminal, for testing the bridge without armbands.

It answers the BGAPI commands the myo module uses (scan, connect, disconnect, read, write, end procedure) and,
once an armband is set to stream, sends EMG packets on the four EMG characteristics in turn (two samples each) and
IMU packets, at each fake armband's own rate. Delivery has a base latency, jitter and occasional stalls that
release a burst; packets can be lost or repeated at given probabilities. World.drop(mac) cuts a connection.

    world = World([FakeMyo("d0:8d:fc:7f:f5:f1", "SVERM7"), FakeMyo("ef:9d:fd:31:ea:10", "SVERM8")])
    d1, d2 = FakeDongle(world), FakeDongle(world)      # d1.port, d2.port: what the bridge opens

Transport: a pseudo-terminal where there is one (macOS, Linux), so the bridge goes through pyserial's real serial
code; else (Windows) a local TCP socket, which the bridge opens as the pyserial URL socket://127.0.0.1:<port>.
FakeDongle(world, transport="socket"), or the environment variable MYO_FAKE_TRANSPORT=socket, forces the socket.
"""
import os
import random
import select
import socket
import struct
import threading
import time

try:
    import pty
    import tty
except ImportError:  # Windows
    pty = tty = None

MYO_UUID = bytes([0x42, 0x48, 0x12, 0x4a, 0x7f, 0x2c, 0x48, 0x47, 0xb9, 0xde, 0x04, 0xa9, 0x01, 0x00, 0x06, 0xd5])
EMG_HANDLES = [0x2b, 0x2e, 0x31, 0x34]
IMU_HANDLE, BATTERY_HANDLE, NAME_HANDLE, FW_HANDLE, CMD_HANDLE = 0x1c, 0x11, 0x03, 0x17, 0x19


def mac_bytes(mac):
    return bytes(int(x, 16) for x in mac.split(":")[::-1])


class FakeMyo:
    def __init__(self, mac, name, rssi=-50, emg_rate=199.47, imu_rate=49.95, battery=87):
        self.mac, self.name, self.rssi = mac, name, rssi
        self.emg_rate, self.imu_rate, self.battery = emg_rate, imu_rate, battery
        self.owner = None            # the dongle connected to it
        self.on = True               # switched on and in range
        self.vibrations = []         # vibration types received
        self.emg_mode = 0
        self.sleep_mode = 0


class World:
    def __init__(self, myos, loss=0.0, repeat=0.0, jitter_ms=4.0, stall_prob=0.01, stall_ms=(20, 60),
                 latency_ms=12.0, seed=0):
        self.myos = {m.mac: m for m in myos}
        self.loss, self.repeat, self.jitter, self.latency = loss, repeat, jitter_ms / 1000, latency_ms / 1000
        self.stall_prob, self.stall_ms = stall_prob, stall_ms
        self.rng = random.Random(seed)
        self.lock = threading.Lock()

    def drop(self, mac, off_for=0.5):
        """Cut the connection to this armband (as if it went out of range for off_for seconds)."""
        m = self.myos[mac]
        if m.owner is not None:
            m.owner.lose(m)
        m.on = False
        threading.Timer(off_for, lambda: setattr(m, "on", True)).start()


class FakeDongle(threading.Thread):
    def __init__(self, world, transport=None):
        super().__init__(daemon=True)
        self.world = world
        self.transport = transport or os.environ.get("MYO_FAKE_TRANSPORT") or ("pty" if pty else "socket")
        if self.transport == "pty":
            self.master, slave = pty.openpty()
            tty.setraw(slave)
            self.port = os.ttyname(slave)
            self._slave = slave  # kept open so the pty stays alive between opens
        elif self.transport == "socket":
            self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.listener.bind(("127.0.0.1", 0))
            self.listener.listen(1)
            self.port = "socket://127.0.0.1:%d" % self.listener.getsockname()[1]
            self.client = None   # the bridge's connection; a new one replaces it (the bridge reopened the port)
        else:
            raise ValueError("transport must be pty or socket")
        self.scanning = False
        self.pending = None          # MAC of a pending connect
        self.myo = None              # connected FakeMyo
        self.outq = []               # (due time, bytes), delivered in order
        self.stop_flag = False
        self.buf = b""
        self.start()

    # --- output
    def _send(self, typ, cls, cmd, payload=b"", due=None):
        pkt = struct.pack("<4B", typ, len(payload), cls, cmd) + payload
        due = time.time() if due is None else due
        if self.outq:
            due = max(due, self.outq[-1][0])
        self.outq.append((due, pkt))

    def resp(self, cls, cmd, payload=b""):
        self._send(0x00, cls, cmd, payload)

    def event(self, cls, cmd, payload=b"", due=None):
        self._send(0x80, cls, cmd, payload, due)

    def lose(self, m):
        if self.myo is m:
            self.event(3, 4, struct.pack("<BH", 0, 0x0208))  # connection time-out
            self.myo = None
            m.owner = None
            m.emg_mode = 0

    # --- commands
    def handle(self, cls, cmd, p):
        w = self.world
        if (cls, cmd) == (6, 4):  # end procedure
            self.scanning = False
            self.pending = None
            self.resp(6, 4, struct.pack("<H", 0))
        elif (cls, cmd) == (6, 2):  # discover
            self.scanning = True
            self.resp(6, 2, struct.pack("<H", 0))
        elif (cls, cmd) == (3, 0):  # disconnect
            h = p[0]
            if self.myo is not None and h == 0:
                self.resp(3, 0, struct.pack("<BH", h, 0))
                m, self.myo = self.myo, None
                m.owner, m.emg_mode = None, 0
                self.event(3, 4, struct.pack("<BH", h, 0x0216))
            else:
                self.resp(3, 0, struct.pack("<BH", h, 0x0186))
        elif (cls, cmd) == (6, 3):  # connect direct
            mac = ":".join("%02x" % b for b in p[:6][::-1])
            self.resp(6, 3, struct.pack("<HB", 0, 0))
            self.pending = mac
        elif (cls, cmd) == (4, 4):  # read by handle
            con, h = struct.unpack("<BH", p[:3])
            self.resp(4, 4, struct.pack("<BH", con, 0))
            m = self.myo
            val = {NAME_HANDLE: m.name.encode(), FW_HANDLE: struct.pack("<4H", 1, 5, 1970, 2),
                   BATTERY_HANDLE: bytes([m.battery])}.get(h, b"\x00") if m else b"\x00"
            self.event(4, 5, struct.pack("<BHBB", con, h, 0, len(val)) + val)
        elif (cls, cmd) == (4, 5):  # attribute write
            con, h, n = struct.unpack("<BHB", p[:4])
            val = p[4:4 + n]
            self.resp(4, 5, struct.pack("<BH", con, 0))
            m = self.myo
            if m and h == CMD_HANDLE:
                if val[0] == 0x01:
                    m.emg_mode = val[2]
                    self.t_stream = time.time()
                    self.n_emg = self.n_imu = 0
                elif val[0] == 0x03:
                    m.vibrations.append(val[2])
                elif val[0] == 0x09:
                    m.sleep_mode = val[2]
            self.event(4, 1, struct.pack("<BHH", con, 0, h))
        elif (cls, cmd) == (0, 6):
            self.resp(0, 6, struct.pack("<B", 3))

    def _parse_input(self):
        while len(self.buf) >= 4:
            n = self.buf[1]
            if len(self.buf) < 4 + n:
                return
            cls, cmd, p = self.buf[2], self.buf[3], self.buf[4:4 + n]
            self.buf = self.buf[4 + n:]
            with self.world.lock:
                self.handle(cls, cmd, p)

    # --- periodic
    def _tick(self, now):
        w = self.world
        with w.lock:
            if self.scanning and now - getattr(self, "t_adv", 0) > 0.1:
                self.t_adv = now
                for m in w.myos.values():
                    if m.on and m.owner is None:
                        adv = bytes([2, 0x01, 0x06, 17, 0x07]) + MYO_UUID
                        self.event(6, 0, struct.pack("<bB6sBBB", m.rssi, 0, mac_bytes(m.mac), 0, 0xff, len(adv)) + adv)
                        sr = bytes([len(m.name) + 1, 0x09]) + m.name.encode()
                        self.event(6, 0, struct.pack("<bB6sBBB", m.rssi, 4, mac_bytes(m.mac), 0, 0xff, len(sr)) + sr)
            if self.pending:
                m = w.myos.get(self.pending)
                if m and m.on and m.owner is None:
                    m.owner, self.myo, self.pending = self, m, None
                    self.event(3, 0, struct.pack("<BB6sBHHHB", 0, 5, mac_bytes(m.mac), 0, 6, 64, 0, 0xff),
                               due=now + 0.03)
            m = self.myo
            if m and m.emg_mode:
                self._stream(m, now)

    def _deliver_time(self, created):
        w = self.world
        if w.rng.random() < w.stall_prob:
            self.stall_until = created + w.rng.uniform(*w.stall_ms) / 1000
        base = created + w.latency + abs(w.rng.gauss(0, w.jitter))
        return max(base, getattr(self, "stall_until", 0))

    def _stream(self, m, now):
        w = self.world
        while self.t_stream + (self.n_emg + 1) * 2 / m.emg_rate <= now:   # a packet holds two samples
            created = self.t_stream + (self.n_emg + 1) * 2 / m.emg_rate
            turn = self.n_emg % 4
            k = 2 * self.n_emg
            vals = [int(40 * __import__("math").sin(0.05 * (k + j // 8) + j)) for j in range(16)]
            payload = struct.pack("<16b", *vals)
            self.n_emg += 1
            if w.rng.random() < w.loss:
                continue
            ev = struct.pack("<BHBB", 0, EMG_HANDLES[turn], 1, 16) + payload
            due = self._deliver_time(created)
            self.event(4, 5, ev, due)
            if w.rng.random() < w.repeat:
                self.event(4, 5, ev, due)
        while self.t_stream + (self.n_imu + 1) / m.imu_rate <= now:
            created = self.t_stream + (self.n_imu + 1) / m.imu_rate
            n = self.n_imu
            self.n_imu += 1
            q = (16384, 0, 0, 0)
            acc = (int(w.rng.gauss(0, 10)), int(w.rng.gauss(0, 10)), 2048 + int(w.rng.gauss(0, 10)))
            gyro = (int(w.rng.gauss(0, 8)), int(w.rng.gauss(0, 8)), n % 7)
            payload = struct.pack("<10h", *(q + acc + gyro))
            if w.rng.random() < w.loss:
                continue
            ev = struct.pack("<BHBB", 0, IMU_HANDLE, 1, 20) + payload
            self.event(4, 5, ev, self._deliver_time(created))

    def _poll_input(self, wait):
        """Bytes from the bridge, waiting at most `wait` seconds (b"" if none)."""
        if self.transport == "pty":
            r, _, _ = select.select([self.master], [], [], wait)
            if r:
                try:
                    return os.read(self.master, 4096)
                except OSError:
                    pass
            return b""
        socks = [self.listener] + ([self.client] if self.client is not None else [])
        r, _, _ = select.select(socks, [], [], wait)
        data = b""
        if self.listener in r:
            c, _ = self.listener.accept()
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.client is not None:
                self.client.close()
            self.client, self.buf = c, b""
        elif self.client is not None and self.client in r:
            try:
                data = self.client.recv(4096)
            except OSError:
                data = b""
            if not data:  # the bridge closed the port
                self.client.close()
                self.client = None
        return data

    def _write(self, out):
        try:
            if self.transport == "pty":
                os.write(self.master, out)
            elif self.client is not None:  # nobody has the port open: the bytes are lost, as on a real dongle
                self.client.sendall(out)
        except OSError:
            pass

    def run(self):
        while not self.stop_flag:
            data = self._poll_input(0.002)
            if data:
                self.buf += data
                self._parse_input()
            now = time.time()
            self._tick(now)
            out = b""
            while self.outq and self.outq[0][0] <= now:
                out += self.outq.pop(0)[1]
            if out:
                self._write(out)

    def stop(self):
        self.stop_flag = True
