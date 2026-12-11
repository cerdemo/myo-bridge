"""The whole bridge on two simulated dongles (tools/fake_dongle.py): roles from the registry whatever the port order,
an unknown armband identified by vibration, OSC out (myo and legacy schemes), commands in, a drop and
reconnection, a recording in the corpus layout.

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
from bridge.settings import load_config, Registry, DEFAULT_REGISTRY  # noqa: E402

FRET, PICK, OTHER = "ef:9d:fd:31:ea:10", "d0:8d:fc:7f:f5:f1", "aa:bb:cc:dd:ee:01"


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
    reg_path = os.path.join(tmp, "registry.json")
    shutil.copy(DEFAULT_REGISTRY, reg_path)
    reg = Registry(reg_path)
    reg.set(FRET, role=None)  # the fretting armband is unknown at first: it will be identified by vibration
    new, old = Sink(), Sink()
    cmd_port = free_port()
    cfg = load_config()
    cfg.update(record_dir=tmp, scan_seconds=1.0, connect_timeout_s=2.0, stats_period_s=1.0,
               command={"host": "127.0.0.1", "port": cmd_port},
               destinations=[dict(name="t", host="127.0.0.1", port=new.port, scheme="myo", time="double"),
                             dict(name="l", host="127.0.0.1", port=old.port, scheme="legacy")])
    world = World([FakeMyo(PICK, "SVERM7", rssi=-55, emg_rate=199.47, imu_rate=49.95),
                   FakeMyo(FRET, "SVERM8", rssi=-60, emg_rate=199.47, imu_rate=49.98),
                   FakeMyo(OTHER, "Stranger", rssi=-80)], loss=0.002, repeat=0.001)
    d1, d2 = FakeDongle(world), FakeDongle(world)
    asked = []

    def ask(q):
        asked.append(q)
        if FRET in q:
            assert world.myos[FRET].vibrations, "should vibrate before asking"
            return "f"
        return "n"

    b = Bridge(cfg, reg, ports=[d2.port, d1.port], ask=ask, log=lambda s: print("   ", s))
    b.start()
    assert b.link_for("pick").mac == PICK
    assert b.link_for("fret").mac == FRET, asked
    assert Registry(reg_path).role(FRET) == "fret"          # saved
    for l in b.links:
        assert l.wait_connected(5)
    time.sleep(6)

    # rates and content
    t_end = time.time()
    for arm in ("fret", "pick"):
        emg = new.by("/myo/%s/emg" % arm, t_end - 4)
        acc = new.by("/myo/%s/acc" % arm, t_end - 4)
        print("%s: %.1f EMG samples/s, %.1f IMU/s" % (arm, len(emg) / 4, len(acc) / 4))
        assert 185 < len(emg) / 4 < 210 and 45 < len(acc) / 4 < 53
        t, v = emg[-1]
        assert len(v) == 12 and isinstance(v[2], int) and all(isinstance(x, int) for x in v[4:])
        t, v = acc[-1]
        assert abs(v[6] - 1.0) < 0.05     # gravity on z in the fake
        assert v[0] <= v[1] + 0.001        # sample time not after arrival
    assert old.by("/emg0") and old.by("/acc1") and len(old.by("/emg0")[-1][1]) == 8
    assert new.by("/myo/ts") and new.by("/myo/pick/battery") and new.by("/myo/fret/stats")

    # commands
    c = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    n_vib = len(world.myos[PICK].vibrations)
    c.sendto(encode("/myo/pick/vibrate", [("i", 3)]), ("127.0.0.1", cmd_port))
    c.sendto(encode("/myo/record/start", [("s", "fake_take")]), ("127.0.0.1", cmd_port))
    time.sleep(1.0)
    assert world.myos[PICK].vibrations[n_vib:] == [3]

    # a drop and a reconnection of one armband; the other keeps streaming
    t_drop = time.time()
    world.drop(FRET, off_for=1.0)
    time.sleep(5.0)
    pick_during = new.by("/myo/pick/emg", t_drop)
    assert len(pick_during) / (time.time() - t_drop) > 185
    states = [v[1] for t, v in new.by("/myo/fret/status", t_drop)]
    print("fret states after drop:", states)
    assert "lost" in states and states[-1] == "streaming"
    assert len(new.by("/myo/fret/emg", time.time() - 1.5)) > 250
    seqs = [v[2] for t, v in new.by("/myo/fret/emg", t_drop - 0.2)]
    jump = max(b2 - a2 for a2, b2 in zip(seqs, seqs[1:]))
    print("fret sequence jump over the drop: %d samples (%.2f s)" % (jump, jump / 199.47))
    assert jump > 150

    c.sendto(encode("/myo/record/stop", []), ("127.0.0.1", cmd_port))
    time.sleep(1.0)
    stats = b.stats()
    b.stop()
    print(json.dumps(stats, indent=1, default=str)[:1500])
    d = np.load(os.path.join(tmp, "fake_take.npz"))
    for key in ("emg_fret", "emg_pick", "imu_fret", "imu_pick"):
        x, valid = d[key], d[key + "_valid"]
        print("%s %s valid %.3f t0 %.3f rate %.3f" % (key, x.shape, valid.mean(), d[key + "_t0"], d[key + "_rate"]))
        assert x.shape[1] == (8 if key.startswith("emg") else 10)
        assert abs(d[key + "_rate"] - (199.47 if key.startswith("emg") else 49.95)) < 0.3
    assert d["emg_fret"].dtype == np.int8 and d["imu_pick"].dtype == np.float32
    assert d["emg_fret_valid"].mean() < 0.9      # the drop is in the take
    # the other arm is not disturbed. Not > 0.99: with 0.2 % random loss and late count corrections, a 6 s take
    # of the undisturbed arm measured 0.985 to 0.998 over 10 runs (2026-12-11); the dropped arm is near 0.82
    assert d["emg_pick_valid"].mean() > 0.98
    assert str(d["mac_fret"]) == FRET
    print("ok")


if __name__ == "__main__":
    test_bridge_end_to_end()
