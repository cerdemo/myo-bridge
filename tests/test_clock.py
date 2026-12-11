"""StreamClock on synthetic arrivals with known losses, repeats, jitter and stalls.
Run: .venv/bin/python -m pytest tests  (or .venv/bin/python tests/test_clock.py)"""
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from bridge.clock import StreamClock, FLAG_LOST, FLAG_REPEAT  # noqa: E402


def simulate(rate=199.47, pp=2, turns=4, seconds=120, loss=0.002, burst_loss=0.0005, repeat=0.001,
             stall=0.01, seed=1, host_drift=30e-6):
    """Yield (t_arrival, turn, payload, k_true, t_true) for each delivered packet."""
    rng = random.Random(seed)
    period = pp / rate
    n = int(seconds / period)
    out, stall_until, last_due = [], 0.0, 0.0
    j = 0
    while j < n:
        if rng.random() < burst_loss:                 # a run of lost packets (dropout)
            j += rng.randint(3, 30)
            continue
        created = (j + 1) * period * (1 + host_drift)  # host clock runs slightly differently from the device
        if rng.random() < stall:
            stall_until = created + rng.uniform(0.02, 0.06)
        due = max(created + 0.010 + rng.expovariate(1 / 0.004), stall_until, last_due)
        last_due = due
        if rng.random() >= loss:
            payload = bytes([j % 256, (j // 256) % 256])
            item = (due, (j % turns) if turns else None, payload, j * pp, j * period * (1 + host_drift))
            out.append(item)
            if rng.random() < repeat:
                out.append(item)
        j += 1
    return out


def run(stream, **kw):
    c = StreamClock(**kw)
    placed, true_lost_check = [], []
    for t, turn, payload, k_true, t_true in stream:
        r = c.packet(t, turn, payload)
        if r is None:
            continue
        k, flags, times = r
        placed.append((k, k_true, times[0], t_true, t))
    return c, placed


def check(c, placed, max_bad_frac):
    off = placed[0][1] - placed[0][0]
    bad = sum(1 for k, kt, *_ in placed if k + off != kt)
    # time error: placed time minus true sample time; constant part is the minimum latency
    import numpy as np
    err = np.array([ts - tt for k, kt, ts, tt, t in placed[len(placed) // 4:] if k + off == kt])
    return bad / len(placed), float(np.median(err)), float(np.percentile(err, 99) - np.percentile(err, 1))


def test_emg_turns():
    s = simulate()
    c, placed = run(s, rate=199.5, per_packet=2, turns=4)
    bad, med, spread = check(c, placed, 0.01)
    true_lost = placed[-1][1] - placed[0][1] + 2 - 2 * len(placed)
    print(f"EMG: wrong k {bad:.4f}, lost {c.lost} (true {true_lost}), repeats {c.repeats}, "
          f"rate {c.rate:.3f}, time error median {1000*med:.1f} ms, 1-99% spread {1000*spread:.1f} ms")
    assert bad < 0.01
    assert abs(c.lost - true_lost) <= 0.02 * max(true_lost, 50)
    assert c.repeats > 0
    assert abs(c.rate - 199.47 / (1 + 30e-6)) < 0.05
    assert spread < 0.006


def test_imu_no_counter():
    s = simulate(rate=49.95, pp=1, turns=None, loss=0.002, burst_loss=0.0005, seed=2)
    c, placed = run(s, rate=50.0, per_packet=1, turns=None)
    bad, med, spread = check(c, placed, 0.05)
    true_lost = placed[-1][1] - placed[0][1] + 1 - len(placed)
    print(f"IMU: wrong k {bad:.4f}, lost {c.lost} (true {true_lost}), late fixes {c.late_fixes}, "
          f"rate {c.rate:.3f}, time error median {1000*med:.1f} ms, 1-99% spread {1000*spread:.1f} ms")
    assert bad < 0.05
    assert spread < 0.025


def test_resync_after_drop():
    s = simulate(seconds=30, loss=0, burst_loss=0, repeat=0, stall=0)
    c = StreamClock(rate=199.5, per_packet=2, turns=4)
    cut = len(s) // 2
    for item in s[:cut]:
        c.packet(*item[:3])
    c.resync()
    gap_items = s[cut + 300:]          # 300 packets (3 s) missing, then streaming again
    k, flags, _ = c.packet(*gap_items[0][:3])
    assert flags & FLAG_LOST
    assert abs((k - c.pp * 0) - gap_items[0][3]) <= 8, (k, gap_items[0][3])


if __name__ == "__main__":
    test_emg_turns()
    test_imu_no_counter()
    test_resync_after_drop()
    print("ok")
