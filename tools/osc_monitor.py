"""Receive the bridge's OSC and report, once a second, per address: message rate and the last values.

    .venv/bin/python tools/osc_monitor.py --port 9000 [--seconds 60] [--json out.json] [--quiet]

With a destination that has "timing": true (config.json), it also reports per data stream: sample rate from the
sequence numbers, lost samples (sequence jumps), and the delay from sample time to arrival here. Without timing it
counts messages only. Other addresses (e.g. the legacy scheme's /emg0) are counted too.
"""
import argparse
import collections
import json
import socket
import struct
import sys
import time


def decode(data):
    """Minimal OSC message decoder (i f d s). Bundles are unpacked."""
    if data.startswith(b"#bundle\0"):
        out, i = [], 16
        while i < len(data):
            n = struct.unpack(">i", data[i:i + 4])[0]
            out += decode(data[i + 4:i + 4 + n])
            i += 4 + n
        return out
    def rstr(i):
        j = data.index(b"\0", i)
        return data[i:j].decode(), (j + 4) & ~3
    addr, i = rstr(0)
    tags, i = rstr(i)
    args = []
    for t in tags[1:]:
        if t == "i":
            args.append(struct.unpack(">i", data[i:i + 4])[0]); i += 4
        elif t == "f":
            args.append(struct.unpack(">f", data[i:i + 4])[0]); i += 4
        elif t == "d":
            args.append(struct.unpack(">d", data[i:i + 8])[0]); i += 8
        elif t == "s":
            s, i = rstr(i); args.append(s)
        else:
            break
    return [(addr, args)]


class Stream:
    def __init__(self):
        self.n = 0
        self.t_first = self.t_last = None   # arrival here of the first and last message
        self.first_seq = self.last_seq = None
        self.lost = 0
        self.backwards = 0
        self.flags = collections.Counter()
        self.delay = []   # arrival here - sample time (only meaningful on the same machine, time "double")

    def count(self, now):
        self.n += 1
        if self.t_first is None:
            self.t_first = now
        self.t_last = now

    def add(self, now, t, seq, flags):
        if self.last_seq is not None:
            if seq > self.last_seq + 1:
                self.lost += seq - self.last_seq - 1
            elif seq <= self.last_seq:
                self.backwards += 1
        if self.first_seq is None:
            self.first_seq = seq
        self.last_seq = seq if self.last_seq is None else max(seq, self.last_seq)
        for b in (1, 2, 4, 8):
            if flags & b:
                self.flags[b] += 1
        if t > 1e9:
            self.delay.append(now - t)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--seconds", type=float)
    ap.add_argument("--json")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind((args.host, args.port))
    sock.settimeout(0.1)
    counts, total = collections.Counter(), collections.Counter()
    streams = collections.defaultdict(Stream)
    last_vals = {}
    t0 = t_print = time.time()
    while True:
        now = time.time()
        try:
            data, _ = sock.recvfrom(65536)
            now = time.time()
            for addr, a in decode(data):
                counts[addr] += 1
                total[addr] += 1
                last_vals[addr] = a
                parts = addr.strip("/").split("/")
                if len(parts) == 3 and parts[2] in ("emg", "acc"):
                    s = streams[(parts[1], "emg" if parts[2] == "emg" else "imu")]
                    s.count(now)
                    timing = len(a) >= 4 and isinstance(a[1], int) and isinstance(a[2], int)  # t seq flags values
                    if timing:
                        s.add(now, a[0], a[1], a[2])
        except socket.timeout:
            pass
        if now - t_print >= 1.0:
            dt = now - t_print
            t_print = now
            if not args.quiet:
                print("--- %.0f s" % (now - t0))
                for addr in sorted(counts):
                    v = last_vals[addr]
                    print("  %-22s %7.1f /s   %s" % (addr, counts[addr] / dt, [round(x, 3) if isinstance(x, float)
                                                                            else x for x in v[:12]]))
                for (arm, kind), s in sorted(streams.items()):
                    d = sorted(s.delay[-500:])
                    med = 1000 * d[len(d) // 2] if d else float("nan")
                    if s.first_seq is not None:
                        print("  %s %s: lost %d, seq backwards %d, flags %s, delay sample->here median %.1f ms" % (
                            arm, kind, s.lost, s.backwards, dict(s.flags), med))
            counts.clear()
            if args.seconds and now - t0 >= args.seconds:
                break
    res = {}
    for (arm, kind), s in streams.items():
        span = (s.last_seq - s.first_seq + 1) if s.first_seq is not None else 0
        d = sorted(s.delay)
        dur = (s.t_last - s.t_first) if s.n > 1 else 0
        res["%s_%s" % (arm, kind)] = dict(
            messages=s.n, seconds=dur, message_rate_hz=(s.n - 1) / dur if dur else 0,
            seq_span=span, lost=s.lost, seq_backwards=s.backwards,
            flags={str(k): v for k, v in s.flags.items()},
            sample_rate_hz=(span - 1) / dur if span and dur else None,
            delay_ms_median=1000 * d[len(d) // 2] if d else None,
            delay_ms_p95=1000 * d[int(0.95 * (len(d) - 1))] if d else None)
    res["addresses"] = dict(total)
    print(json.dumps(res, indent=2))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(res, f, indent=2)


if __name__ == "__main__":
    sys.exit(main())
