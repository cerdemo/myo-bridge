"""Write a take as a NumPy .npz file.

Keys, for each arm (left, right):
  emg_<arm>            float32, samples x 8: EMG, -1..1 (the Myo's int8 / 128), as sent over OSC
  imu_<arm>            float32, samples x 10: quaternion (w,x,y,z), accelerometer (g), gyroscope (deg/s)
  <stream>_valid       bool per sample, false where a sample was lost (the row is zero)
  <stream>_t0, <stream>_rate   sample k is at t0 + k / rate seconds after the time origin
  <stream>_arrival     packet arrival time, s after the origin, NaN where lost
  t_ref_unix           the time origin: the start of the recording, Unix time on the bridge machine
  mac_<arm>, emg_mode
<stream> is one of emg_left, emg_right, imu_left, imu_right.

t0 and rate come from the lower envelope of arrival time against sample number over the whole take: the
earliest arrivals are the least delayed, so they give the best estimate of when each sample was taken.
"""
import os
import re
import threading
import time

import numpy as np

STREAMS = [("emg", "left"), ("emg", "right"), ("imu", "left"), ("imu", "right")]
NOMINAL = {"emg": 200.0, "imu": 50.0}


def envelope_clock(k, t, rate):
    """(t0, rate) of the lower envelope of arrival time t against sample number k. rate: the live clock's rate,
    kept for takes too short (under 30 s) to fit one."""
    order = np.argsort(k)
    k, t = k[order], t[order]
    period = 1.0 / rate
    if k[-1] - k[0] >= 30 * rate:
        e = t - k * period
        block = int(2 * rate)
        edges = np.arange(0, len(k) - block // 2, block)
        bk = np.array([k[a:a + block].mean() for a in edges])
        be = np.array([e[a:a + block].min() for a in edges])
        c1, c0 = np.polyfit(bk, be, 1)
        res = be - (c0 + c1 * bk)
        keep = np.abs(res - np.median(res)) <= 3 * (np.median(np.abs(res - np.median(res))) + 1e-4)
        if keep.sum() >= 4:
            c1, c0 = np.polyfit(bk[keep], be[keep], 1)
        period += c1
    t0 = float(np.min(t - k * period))
    return t0, 1.0 / period


class Recorder:
    def __init__(self, out_dir, emg_mode="filtered"):
        self.out_dir = out_dir
        self.emg_mode = emg_mode
        self.active = False
        self.lock = threading.Lock()
        self.name = None

    def start(self, name=None):
        with self.lock:
            # a name from OSC may hold characters a file name cannot have on Windows (: \\ / * ? " < > |)
            self.name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name)).strip(" .") if name else ""
            self.name = self.name or time.strftime("take_%Y%m%d_%H%M%S")
            self.t_ref = time.time()
            self.buf = {(s, a): ([], [], []) for s, a in STREAMS}
            self.macs = {}
            self.active = True
        return self.name

    def add(self, role, stream, k, t, values):
        b = self.buf.get((stream, role))
        if b is not None:
            b[0].append(k)
            b[1].append(t)
            b[2].append(values)

    def stop(self, rates=None):
        """Write the take; returns its path. rates: {(stream, arm): live clock rate}."""
        with self.lock:
            if not self.active:
                return None
            self.active = False
            out = dict(t_ref_unix=np.float64(self.t_ref), emg_mode=np.array(self.emg_mode))
            for arm in ("left", "right"):
                out["mac_" + arm] = np.array(self.macs.get(arm) or "")
            for (stream, arm), (ks, ts, vs) in self.buf.items():
                key = "%s_%s" % (stream, arm)
                width, dtype, scale = (8, np.float32, 1 / 128.0) if stream == "emg" else (10, np.float32, 1.0)
                if len(ks) < 2:
                    out[key] = np.zeros((0, width), dtype)
                    out[key + "_valid"] = np.zeros(0, bool)
                    out[key + "_arrival"] = np.zeros(0)
                    out[key + "_t0"], out[key + "_rate"] = np.float64(np.nan), np.float64(np.nan)
                    continue
                k = np.asarray(ks, np.int64)
                t = np.asarray(ts, np.float64) - self.t_ref
                v = np.asarray(vs, dtype=np.float64) * scale
                t0, rate = envelope_clock(k, t, (rates or {}).get((stream, arm)) or NOMINAL[stream])
                k0 = int(k.min())
                n = int(k.max()) - k0 + 1
                arr = np.zeros((n, width), dtype)
                valid = np.zeros(n, bool)
                arrival = np.full(n, np.nan)
                idx = k - k0
                arr[idx] = v.astype(dtype)        # a sample counted twice (see LATE_FIX): the later one stays
                valid[idx] = True
                arrival[idx] = t
                out[key], out[key + "_valid"], out[key + "_arrival"] = arr, valid, arrival
                out[key + "_t0"] = np.float64(t0 + k0 / rate)
                out[key + "_rate"] = np.float64(rate)
            os.makedirs(self.out_dir, exist_ok=True)
            path = os.path.join(self.out_dir, self.name + ".npz")
            np.savez_compressed(path, **out)
            return path
