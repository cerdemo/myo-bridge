"""python -m bridge doctor: check that this machine is ready for the bridge, and say how to fix what is not.

Checks, on every system: Python version and clock resolution, packages, the dongles (found by USB id, opened,
and answering a BGAPI command), the command port. Then per system:
  Linux:   permission on the ports (udev rule or dialout group), ModemManager;
  Windows: Python 3.13 or later (older time.time() ticks in 15.6 ms steps), Myo Connect holding a dongle;
  macOS:   Myo Connect holding a dongle.
Exit code 1 if any check failed.
"""
import os
import platform
import socket
import subprocess
import sys
import time

UDEV_RULE = "/etc/udev/rules.d/70-myo-dongle.rules"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Report:
    def __init__(self):
        self.fails = 0
        self.warns = 0

    def ok(self, what):
        print("  ok    " + what)

    def warn(self, what, fix=None):
        self.warns += 1
        print("  warn  " + what)
        if fix:
            print("        -> " + fix)

    def fail(self, what, fix=None):
        self.fails += 1
        print("  FAIL  " + what)
        if fix:
            print("        -> " + fix)


def clock_step(seconds=0.2):
    """Smallest non-zero step of time.time() seen in a busy loop (s)."""
    best, t_end = float("inf"), time.perf_counter() + seconds
    last = time.time()
    while time.perf_counter() < t_end:
        t = time.time()
        if t != last:
            best = min(best, t - last)
            last = t
    return best


def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def myo_connect_running():
    if sys.platform == "win32":
        return "myo connect" in _run(["tasklist", "/FO", "CSV", "/NH"]).lower()
    if sys.platform == "darwin":
        return bool(_run(["pgrep", "-f", "Myo Connect"]).strip())
    return False


def check_python(r):
    v = sys.version_info
    where = "%s %s, Python %d.%d.%d (%s)" % (platform.system(), platform.release(), v[0], v[1], v[2],
                                            platform.machine())
    if v < (3, 9):
        r.fail(where + ": Python 3.9 or later is needed", "install a newer Python, then make the venv again")
    elif sys.platform == "win32" and v < (3, 13):
        r.fail(where + ": on Windows the bridge needs Python 3.13 or later (before it, time.time() ticks in "
               "15.6 ms steps, which spoils the arrival times and the sample clock)",
               "install Python 3.13+ from python.org, then make the venv again: see README.md, Windows")
    else:
        r.ok(where)
    step = clock_step()
    if step > 0.002:
        r.fail("time.time() moves in %.1f ms steps" % (step * 1000),
               "on Windows: Python 3.13 or later. Elsewhere: unexpected, please report")
    else:
        r.ok("time.time() resolution %.1f us" % (step * 1e6))


def check_packages(r):
    for mod, name, need in (("serial", "pyserial", (3, 5)), ("pythonosc", "python-osc", None),
                            ("numpy", "numpy", None)):
        try:
            m = __import__(mod)
        except ImportError:
            r.fail("%s missing" % name, "pip install -r requirements.txt (in the venv)")
            continue
        ver = getattr(m, "__version__", "")
        if not ver:
            try:
                from importlib.metadata import version
                ver = version(name)
            except Exception:  # noqa: BLE001 the version is only shown
                ver = ""
        if need and ver and tuple(int(x) for x in ver.split(".")[:2]) < need:
            r.fail("%s %s is too old" % (name, ver), "pip install -U %s" % name)
        else:
            r.ok("%s %s" % (name, ver or "(version unknown)"))


def check_linux_access(r, ports):
    groups = set()
    try:
        import grp
        groups = {grp.getgrgid(g).gr_name for g in os.getgroups()}
    except (ImportError, KeyError):
        pass
    rule = os.path.exists(UDEV_RULE)
    if rule:
        r.ok("udev rule %s installed" % UDEV_RULE)
    for dev in ports:
        if not os.access(dev, os.R_OK | os.W_OK):
            if "dialout" in groups or rule:
                fix = "unplug and replug the dongle (the rule or group applies when the device appears)"
            else:
                fix = "sudo sh setup/linux/install.sh   (or: sudo usermod -aG dialout $USER, then log out and in)"
            r.fail("no read/write permission on %s" % dev, fix)
    mm = _run(["systemctl", "is-active", "ModemManager"]).strip() == "active"
    if mm and not rule:
        r.warn("ModemManager is running and may probe the dongles for a few seconds after they are plugged in "
               "(the port is then busy)", "sudo sh setup/linux/install.sh")
    if not rule and "dialout" not in groups:
        r.warn("no udev rule and not in the dialout group: the dongles will not be readable",
               "sudo sh setup/linux/install.sh")


def check_dongles(r, try_open=True):
    from serial.tools.list_ports import comports
    from myo.bluetooth import BT, find_dongles
    ds = find_dongles()
    if sys.platform.startswith("linux"):
        check_linux_access(r, [p.device for p in ds])
    if myo_connect_running():
        r.warn("Myo Connect is running: it holds the dongle(s) it uses",
               "quit it (tray / menu bar icon, then Quit) before starting the bridge")
    if not ds:
        others = [p for p in comports() if p.vid is not None]
        r.fail("no Myo dongle found (USB id 2458:0001)",
               "plug in the dongles" + (". USB serial ports seen: " + ", ".join(
                   "%s %04x:%04x %s" % (p.device, p.vid, p.pid, p.description) for p in others) if others else
                   (". On Windows: Device Manager > Ports should show 'USB Serial Device (COMn)'"
                    if sys.platform == "win32" else "")))
        return
    if len(ds) == 1:
        r.warn("one dongle found: enough for one armband; two armbands need two dongles")
    for p in ds:
        what = "%s  %s  location %s" % (p.device, p.hwid, p.location)
        if not try_open:
            r.ok(what)
            continue
        try:
            bt = BT(tty=p.device, baudrate=115200, timeout=0.05)
        except Exception as e:  # noqa: BLE001 the message carries the hint
            if "busy" in str(e).lower():
                r.warn(what + ": in use by another program (a running bridge?)",
                       "run the doctor with --no-open while a bridge runs, or stop the other program")
            else:
                r.fail(what + ": will not open", str(e))
            continue
        try:
            bt.send_command(6, 4, timeout=1.0)  # gap end_procedure: any answer proves the dongle talks
            r.ok(what + ": opens and answers")
        except Exception as e:  # noqa: BLE001
            r.fail(what + ": opens but does not answer (%s)" % e,
                   "unplug and replug it; on Windows check that nothing else uses it")
        finally:
            bt.close()


def check_ports(r, cfg):
    c = cfg["command"]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.bind((c["host"], int(c["port"])))
        r.ok("command port udp %s:%s is free" % (c["host"], c["port"]))
    except OSError as e:
        r.warn("command port udp %s:%s is taken (%s): is a bridge already running?" % (c["host"], c["port"], e))
    finally:
        s.close()
    for d in cfg["destinations"]:
        if d.get("enabled", True):
            r.ok("sends to %s %s:%s (%s scheme)" % (d.get("name", "?"), d["host"], d["port"], d.get("scheme", "myo")))
    if sys.platform == "win32" and c["host"] in ("0.0.0.0", ""):
        print("        note: on first start Windows may ask to let Python through the firewall. Allow 'Private "
              "networks' if commands come from another machine.")


def main(cfg, try_open=True):
    r = Report()
    print("Myo bridge check (%s)" % HERE)
    check_python(r)
    check_packages(r)
    if r.fails == 0:
        check_dongles(r, try_open)
        check_ports(r, cfg)
    print("%s: %d failed, %d warnings" % ("NOT READY" if r.fails else "ready", r.fails, r.warns))
    return 1 if r.fails else 0
