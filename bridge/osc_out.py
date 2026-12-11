"""OSC output: the bridge's own scheme ("myo") and the 2019 myo-to-osc addresses ("legacy"), to several destinations.

Messages are encoded here (OSC 1.0, a few lines of struct) so that the time can go as a 64-bit double ('d'),
which python-osc's simple client cannot choose, and so that encoding costs little at ~700 messages a second.

Scheme "myo" (prefix configurable, default /myo; <arm> is left or right). Values are floats:
  <P>/<arm>/emg     e1..e8         one message per sample (two per packet); -1..1 (the Myo's int8 / 128)
  <P>/<arm>/quat    w x y z        unit quaternion
  <P>/<arm>/acc     x y z          g (gravity = 1)
  <P>/<arm>/gyro    x y z          deg/s
  <P>/<arm>/battery level          int, percent
  <P>/<arm>/status  state mac name state: searching, connecting, streaming, lost, stopped
  <P>/<arm>/stats   emg_hz imu_hz emg_lost imu_lost emg_repeats imu_repeats   once a second
  <P>/found         mac name rssi role                 after a scan, one per armband seen
With "timing": true on a destination, data messages start with  t seq flags  and the others with  t:
  t: the sample's time from its count and the fitted rate (bridge/clock.py), on the bridge machine's clock;
  time "double": Unix seconds as 'd'; time "float": seconds since the bridge started, as 'f'.
  seq: sample counter, counting lost samples too (a jump = a loss). flags: see bridge/clock.py.
  <P>/ts t is then also sent once a second: the bridge's clock now.

Scheme "legacy" (the 2019 myo-to-osc addresses, for old patches; index from config "legacy_index"):
  /emg<i> 8 floats (EMG / 127), /quat<i> 4, /acc<i> 3, /gyro<i> 3. No times.
"""
import socket
import struct
import threading
import time


def _pad(b):
    return b + b"\0" * (4 - len(b) % 4)


def encode(address, args):
    """args: list of (typetag, value), typetag one of i f d s."""
    tags = "," + "".join(t for t, _ in args)
    out = [_pad(address.encode()), _pad(tags.encode())]
    for t, v in args:
        if t == "i":
            out.append(struct.pack(">i", int(v)))
        elif t == "f":
            out.append(struct.pack(">f", float(v)))
        elif t == "d":
            out.append(struct.pack(">d", float(v)))
        elif t == "s":
            out.append(_pad(str(v).encode()))
        else:
            raise ValueError(t)
    return b"".join(out)


class Destination:
    def __init__(self, d, prefix, legacy_index, t_start):
        self.name = d.get("name", "%s:%s" % (d["host"], d["port"]))
        self.addr = (d["host"], int(d["port"]))
        self.scheme = d.get("scheme", "myo")
        self.time = d.get("time", "double")
        self.timing = bool(d.get("timing", False))
        self.prefix = d.get("prefix", prefix).rstrip("/")
        self.legacy_index = d.get("legacy_index", legacy_index)
        self.t_start = t_start
        if self.scheme not in ("myo", "legacy") or self.time not in ("double", "float"):
            raise ValueError("destination %s: scheme must be myo or legacy, time double or float" % self.name)

    def tt(self, t):
        return ("d", t) if self.time == "double" else ("f", t - self.t_start)

    def head(self, t, seq, flags):
        """Leading arguments of a data message: t seq flags with timing, else none."""
        return [self.tt(t), ("i", seq), ("i", flags)] if self.timing else []


class OscOut:
    def __init__(self, cfg):
        self.t_start = time.time()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.dests = [Destination(d, cfg["prefix"], cfg["legacy_index"], self.t_start)
                      for d in cfg["destinations"] if d.get("enabled", True)]
        self.lock = threading.Lock()
        self.errors = 0
        self.latest = {}  # arm -> {"emg": (...), "quat": ..., "acc": ..., "gyro": ...}: last values, for --verbose

    def _send(self, dest, address, args):
        try:
            self.sock.sendto(encode(address, args), dest.addr)
        except OSError:
            self.errors += 1  # receiver not there yet, network down: keep going

    # --- data
    def emg(self, arm, t, seq, flags, values):
        """values: the 8 raw int8 EMG values of one sample."""
        norm = tuple(v / 128.0 for v in values)
        self.latest.setdefault(arm, {})["emg"] = norm
        for d in self.dests:
            if d.scheme == "myo":
                self._send(d, "%s/%s/emg" % (d.prefix, arm), d.head(t, seq, flags) + [("f", v) for v in norm])
            elif arm in d.legacy_index:
                self._send(d, "/emg%d" % d.legacy_index[arm], [("f", v / 127.0) for v in values])

    def imu(self, arm, t, seq, flags, quat, acc, gyro):
        self.latest.setdefault(arm, {}).update(quat=quat, acc=acc, gyro=gyro)
        for d in self.dests:
            if d.scheme == "myo":
                head = d.head(t, seq, flags)
                for name, vals in (("quat", quat), ("acc", acc), ("gyro", gyro)):
                    self._send(d, "%s/%s/%s" % (d.prefix, arm, name), head + [("f", v) for v in vals])
            elif arm in d.legacy_index:
                i = d.legacy_index[arm]
                self._send(d, "/acc%d" % i, [("f", v) for v in acc])
                self._send(d, "/quat%d" % i, [("f", v) for v in quat])
                self._send(d, "/gyro%d" % i, [("f", v) for v in gyro])

    # --- state (scheme "myo" only)
    def _state(self, suffix, args_fn, timing_only=False):
        t = time.time()
        for d in self.dests:
            if d.scheme == "myo" and (d.timing or not timing_only):
                self._send(d, d.prefix + suffix, ([d.tt(t)] if d.timing else []) + args_fn(d))

    def battery(self, arm, level):
        self._state("/%s/battery" % arm, lambda d: [("i", level)])

    def status(self, arm, state, mac="", name=""):
        self._state("/%s/status" % arm, lambda d: [("s", state), ("s", mac or ""), ("s", name or "")])

    def stats(self, arm, emg_hz, imu_hz, emg_lost, imu_lost, emg_rep, imu_rep):
        self._state("/%s/stats" % arm, lambda d: [("f", emg_hz), ("f", imu_hz), ("i", emg_lost), ("i", imu_lost),
                                                  ("i", emg_rep), ("i", imu_rep)])

    def ts(self):
        self._state("/ts", lambda d: [], timing_only=True)

    def found(self, mac, name, rssi, role):
        self._state("/found", lambda d: [("s", mac), ("s", name or ""), ("i", rssi), ("s", role or "")])
