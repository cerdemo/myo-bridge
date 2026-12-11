"""Myo bridge: armbands over their USB dongles -> OSC.

    python -m bridge doctor                check this machine (Python, permissions, dongles); says how to fix
    python -m bridge ports                 list the dongles
    python -m bridge scan                  list the Myos in range (name, MAC address, signal, role)
    python -m bridge start                 connect the armbands of the registry and stream; ask about unknown ones
    python -m bridge start --record NAME --seconds 60    also record a take (corpus .npz layout)
    python -m bridge assign                connect each Myo in range in turn, vibrate it, ask its arm, save

Options: --config FILE, --registry FILE, --ports PORT [PORT ...], --no-ask, --stats FILE (JSON at exit).
Run from side_sensors/myo_bridge with its virtual environment:
    macOS, Linux:  .venv/bin/python -m bridge ...        Windows:  .venv\Scripts\python -m bridge ...
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from myo import find_dongles  # noqa: E402

from .core import Bridge  # noqa: E402
from .settings import load_config, Registry, ROLES  # noqa: E402


def cmd_ports(args):
    ds = find_dongles()
    if not ds:
        print("no Myo dongle found (USB id 2458:0001). Run: python -m bridge doctor")
    for p in ds:
        print("%-24s %s  location %s  %s" % (p.device, p.hwid, p.location, p.description))


def make_bridge(args, ask):
    cfg = load_config(args.config)
    reg = Registry(args.registry)
    return Bridge(cfg, reg, ports=args.ports, ask=ask), cfg, reg


def cmd_scan(args):
    b, cfg, reg = make_bridge(args, None)
    for l in b.links:
        l.start()
    found = b.scan(args.seconds or cfg["scan_seconds"])
    if not found:
        print("no Myo in range (switched on? not charging? a Myo on its USB cable does not advertise)")
    for mac, d in sorted(found.items(), key=lambda x: -x[1]["rssi"]):
        print("%s  %-12s rssi %4d dBm  registry: %-10s role: %s" % (
            mac, d.get("name") or "?", d["rssi"], d.get("known_as") or "-", d["role"] or "-"))
    b.stop()


def cmd_assign(args):
    b, cfg, reg = make_bridge(args, input)
    for l in b.links:
        l.start()
    found = b.scan(args.seconds or cfg["scan_seconds"])
    if not found:
        print("no Myo in range")
    for mac, d in sorted(found.items(), key=lambda x: -x[1]["rssi"]):
        role = None
        # free every role for the question: identify() only accepts a role nobody holds
        for l in b.links:
            if l.mac:
                l.release()
        role = b.identify(mac, input, d.get("name"))
        for l in b.links:
            if l.mac:
                l.release()
        print("%s -> %s" % (mac, role or "no role"))
    b.stop()


def line(s):
    if not s["role"]:
        return "%s: %s" % (s["port"], s["state"])
    return ("%-4s %-10s emg %6.1f Hz  imu %5.1f Hz  lost emg %d imu %d  repeats %d/%d  battery %s%%  drops %d" % (
        s["role"], s["state"], s["emg_hz"], s["imu_hz"], s.get("emg_lost", 0), s.get("imu_lost", 0),
        s.get("emg_repeats", 0), s.get("imu_repeats", 0), s["battery"], s["drops"]))


def cmd_doctor(args):
    from . import doctor
    sys.exit(doctor.main(load_config(args.config), try_open=not args.no_open))


def warn_platform():
    if sys.platform == "win32" and sys.version_info < (3, 13):
        print("WARNING: Python %d.%d on Windows: time.time() ticks in 15.6 ms steps, so arrival times and the "
              "sample clock are coarse. Use Python 3.13 or later (README.md, Windows)." % sys.version_info[:2])


def cmd_start(args):
    warn_platform()
    b, cfg, reg = make_bridge(args, None if (args.no_ask or not sys.stdin.isatty()) else input)
    b.start()
    t_start = time.time()
    if args.record:
        b.record_start(args.record)
    try:
        while True:
            time.sleep(args.print_every)
            for s in b.stats():
                print(line(s))
            if args.seconds and time.time() - t_start >= args.seconds:
                break
    except KeyboardInterrupt:
        pass
    finally:
        stats = b.stats()
        b.stop()
        if args.stats:
            with open(args.stats, "w", encoding="utf-8") as f:
                json.dump(dict(seconds=time.time() - t_start, links=stats), f, indent=2, default=str)
            print("stats in", args.stats)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m bridge", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["doctor", "ports", "scan", "start", "assign"])
    ap.add_argument("--config")
    ap.add_argument("--registry")
    ap.add_argument("--ports", nargs="+")
    ap.add_argument("--no-ask", action="store_true", help="do not ask about unknown armbands")
    ap.add_argument("--seconds", type=float, help="scan time, or how long start runs")
    ap.add_argument("--record", help="start: record a take with this name")
    ap.add_argument("--stats", help="start: write statistics JSON here at exit")
    ap.add_argument("--print-every", type=float, default=5.0)
    ap.add_argument("--no-open", action="store_true", help="doctor: do not open the dongles (a bridge has them)")
    args = ap.parse_args(argv)
    {"doctor": cmd_doctor, "ports": cmd_ports, "scan": cmd_scan, "start": cmd_start, "assign": cmd_assign}[args.command](args)


if __name__ == "__main__":
    main()
