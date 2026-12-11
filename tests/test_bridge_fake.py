"""The whole bridge on two simulated dongles (tools/fake_dongle.py): a side from the registry whatever the port order,
an unknown armband given the free side on its own (a weaker stranger left out), OSC out (myo scheme with and
without timing, legacy scheme), commands in, a drop and reconnection, a recording, a live swap of the sides.

Run: .venv/bin/python tests/test_bridge_fake.py   (about 25 s)
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "..", "tools")]

import numpy as np  # noqa: E402

from fake_dongle import World, FakeMyo, FakeDongle  # noqa: E402
from osc_monitor import decode  # noqa: E402
from bridge.core import Bridge  # noqa: E402
from bridge.osc_out import encode  # noqa: E402
from bridge.settings import load_config, Registry  # noqa: E402

LEFT, RIGHT, OTHER = "aa:bb:cc:00:00:01", "aa:bb:cc:00:00:02", "aa:bb:cc:00:00:99"


class Sink(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.msgs = []
        self.start()

    def run(self):
        while True:
            try:
                d, _ = self.sock.recvfrom(65536)
                self.msgs += [(time.time(), a, v) for a, v in decode(d)]
            except socket.timeout:
                pass

    def by(self, addr, since=0):
        return [(t, v) for t, a, v in self.msgs if a == addr and t >= since]


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_bridge_end_to_end():
    tmp = tempfile.mkdtemp()
    reg_path = os.path.join(tmp, "registry.json")   # does not exist yet: the bridge makes it
    reg = Registry(reg_path)
    reg.set(RIGHT, role="right", name="Myo B")      # known; LEFT and OTHER are new
    tim, val, old = Sink(), Sink(), Sink()
    cmd_port = free_port()
    cfg = load_config()
    cfg.update(record_dir=tmp, scan_seconds=1.0, connect_timeout_s=2.0, stats_period_s=1.0,
               command={"host": "127.0.0.1", "port": cmd_port},
               destinations=[dict(name="t", host="127.0.0.1", port=tim.port, scheme="myo", timing=True),
                             dict(name="v", host="127.0.0.1", port=val.port, scheme="myo"),
                             dict(name="l", host="127.0.0.1", port=old.port, scheme="legacy")])
    world = World([FakeMyo(RIGHT, "Myo B", rssi=-55, emg_rate=199.47, imu_rate=49.95),
                   FakeMyo(LEFT, "Myo A", rssi=-60, emg_rate=199.47, imu_rate=49.98),
                   FakeMyo(OTHER, "Stranger", rssi=-80)], loss=0.002, repeat=0.001)
    d1, d2 = FakeDongle(world), FakeDongle(world)

    b = Bridge(cfg, reg, ports=[d2.port, d1.port], log=lambda s: print("   ", s))
    b.start()
    assert b.link_for("right").mac == RIGHT
    assert b.link_for("left").mac == LEFT                  # the stronger of the two new armbands
    assert Registry(reg_path).role(LEFT) == "left"         # saved
    assert Registry(reg_path).role(OTHER) is None
    for l in b.links:
        assert l.wait_connected(5)
    time.sleep(6)

    # rates and content
    t_end = time.time()
    for arm in ("left", "right"):
        emg = tim.by("/myo/%s/emg" % arm, t_end - 4)
        acc = tim.by("/myo/%s/acc" % arm, t_end - 4)
        print("%s: %.1f EMG samples/s, %.1f IMU/s" % (arm, len(emg) / 4, len(acc) / 4))
        assert 185 < len(emg) / 4 < 210 and 45 < len(acc) / 4 < 53
        t_recv, v = emg[-1]
        assert len(v) == 11 and isinstance(v[1], int) and isinstance(v[2], int)   # t seq flags e1..e8
        assert all(isinstance(x, float) and -1 <= x < 1 for x in v[3:])
        assert v[0] <= t_recv + 0.001                     # sample time not after its arrival here
        t_recv, v = acc[-1]
        assert abs(v[5] - 1.0) < 0.05                      # gravity on z in the fake, in g
        # without timing: the values alone
        e = val.by("/myo/%s/emg" % arm, t_end - 4)
        assert abs(len(e) - len(emg)) < 10
        assert len(e[-1][1]) == 8 and all(isinstance(x, float) and -1 <= x < 1 for x in e[-1][1])
        a = val.by("/myo/%s/acc" % arm, t_end - 4)[-1][1]
        assert len(a) == 3 and abs(a[2] - 1.0) < 0.05
        assert len(val.by("/myo/%s/quat" % arm)[-1][1]) == 4 and len(val.by("/myo/%s/gyro" % arm)[-1][1]) == 3
    assert old.by("/emg0") and old.by("/acc1") and len(old.by("/emg0")[-1][1]) == 8
    assert tim.by("/myo/ts") and not val.by("/myo/ts")
    assert tim.by("/myo/right/battery") and tim.by("/myo/left/stats")
    assert val.by("/myo/right/battery")[-1][1] == [world.myos[RIGHT].battery]   # no leading time without timing

    # commands
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    n_vib = len(world.myos[RIGHT].vibrations)
    c.sendto(encode("/myo/right/vibrate", [("i", 3)]), ("127.0.0.1", cmd_port))
    c.sendto(encode("/myo/record/start", [("s", "fake_take")]), ("127.0.0.1", cmd_port))
    time.sleep(1.0)
    assert world.myos[RIGHT].vibrations[n_vib:] == [3]

    # a drop and a reconnection of one armband; the other keeps streaming
    t_drop = time.time()
    world.drop(LEFT, off_for=1.0)
    time.sleep(5.0)
    right_during = val.by("/myo/right/emg", t_drop)
    assert len(right_during) / (time.time() - t_drop) > 185
    states = [v[0] for t, v in val.by("/myo/left/status", t_drop)]
    print("left states after drop:", states)
    assert "lost" in states and states[-1] == "streaming"
    assert len(val.by("/myo/left/emg", time.time() - 1.5)) > 250
    seqs = [v[1] for t, v in tim.by("/myo/left/emg", t_drop - 0.2)]
    jump = max(b2 - a2 for a2, b2 in zip(seqs, seqs[1:]))
    print("left sequence jump over the drop: %d samples (%.2f s)" % (jump, jump / 199.47))
    assert jump > 150

    c.sendto(encode("/myo/record/stop", []), ("127.0.0.1", cmd_port))
    time.sleep(1.0)

    # swap the sides while streaming
    c.sendto(encode("/myo/swap", []), ("127.0.0.1", cmd_port))
    time.sleep(1.5)
    assert b.link_for("left").mac == RIGHT and b.link_for("right").mac == LEFT
    assert Registry(reg_path).role(RIGHT) == "left" and Registry(reg_path).role(LEFT) == "right"
    t_sw = time.time()
    time.sleep(1.0)
    assert len(val.by("/myo/left/emg", t_sw)) > 150 and len(val.by("/myo/right/emg", t_sw)) > 150

    stats = b.stats()
    b.stop()
    print(json.dumps(stats, indent=1, default=str)[:1500])
    d = np.load(os.path.join(tmp, "fake_take.npz"))
    for key in ("emg_left", "emg_right", "imu_left", "imu_right"):
        x, valid = d[key], d[key + "_valid"]
        print("%s %s valid %.3f t0 %.3f rate %.3f" % (key, x.shape, valid.mean(), d[key + "_t0"], d[key + "_rate"]))
        assert x.shape[1] == (8 if key.startswith("emg") else 10) and x.dtype == np.float32
        assert abs(d[key + "_rate"] - (199.47 if key.startswith("emg") else 49.95)) < 0.3
    assert np.abs(d["emg_left"]).max() <= 1.0 and np.abs(d["emg_left"]).max() > 0.05
    assert d["emg_left_valid"].mean() < 0.9      # the drop is in the take
    # the other arm is not disturbed. Not > 0.99: with 0.2 % random loss and late count corrections, a 6 s take
    # of the undisturbed arm measured 0.985 to 0.998 over 10 runs (2026-12-11); the dropped arm is near 0.82
    assert d["emg_right_valid"].mean() > 0.98
    assert str(d["mac_left"]) == LEFT
    print("ok")


if __name__ == "__main__":
    test_bridge_end_to_end()
