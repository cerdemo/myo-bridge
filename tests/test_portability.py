"""What makes the bridge portable to Linux, macOS and Windows, checked without armbands (runs on all three):
the serial settings per system, the fixed read time-out, the hints on ports that will not open, file names of
takes, and `doctor` against a simulated dongle (pty, or TCP socket where there is no pty).

Run: .venv/bin/python tests/test_portability.py     (Windows: .venv\\Scripts\\python tests\\test_portability.py)
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "..", "tools")]

import serial  # noqa: E402

import myo.bluetooth as bt_mod  # noqa: E402
from myo.bluetooth import BT, open_hint, open_port  # noqa: E402


class platform_as:
    """Pretend to run on another system for the duration of a with-block."""

    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.real, sys.platform = sys.platform, self.name

    def __exit__(self, *a):
        sys.platform = self.real


def test_serial_settings():
    for plat, dsrdtr in (("win32", False), ("linux", True), ("darwin", True)):
        with platform_as(plat):
            s = open_port("loop://")
        assert s.dsrdtr == dsrdtr, (plat, s.dsrdtr)       # no DSR flow control on Windows
        assert s.timeout == bt_mod.READ_SLICE and s.write_timeout == 1.0
        s.close()


def test_read_timeout_fixed():
    """Reading must not reconfigure the port (on Windows each time-out change rewrites the port's settings)."""
    b = BT(tty="loop://", timeout=0.05)
    calls = [0]
    real = b.ser._reconfigure_port

    def counting(*a, **k):
        calls[0] += 1
        return real(*a, **k)
    b.ser._reconfigure_port = counting
    for _ in range(20):
        assert b.recv_packet(0.003) is None
    b.ser.write(bytes([0x00, 0x02, 0x06, 0x04, 0x00, 0x00]))   # a BGAPI response: end_procedure, result 0
    p = b.recv_packet(0.5)
    assert p is not None and (p.cls, p.cmd) == (6, 4) and p.t is not None
    t = time.time()
    assert b.recv_packet(0.05) is None and time.time() - t < 0.1  # waits about its time-out, not longer
    assert calls[0] == 0, calls
    b.close()


def test_hints():
    win = serial.SerialException("could not open port 'COM3': PermissionError(13, 'Access is denied.', None, 5)")
    with platform_as("win32"):
        assert "Myo Connect" in open_hint("COM3", win)
        assert "unplugged" in open_hint("COM7", serial.SerialException(
            "could not open port 'COM7': FileNotFoundError(2, 'The system cannot find the file specified.')"))
    with platform_as("linux"):
        assert "install.sh" in open_hint("/dev/ttyACM0", serial.SerialException(13, "could not open port"))
        assert "ModemManager" in open_hint("/dev/ttyACM0", serial.SerialException(16, "could not open port"))
    with platform_as("darwin"):
        assert "busy" in open_hint("/dev/cu.usbmodem1", serial.SerialException(16, "could not open port"))
    try:
        open_port(os.path.join(HERE, "no_such_port_here"))
        raise AssertionError("should not open")
    except serial.SerialException as e:
        print("   a missing port says:", e)


def test_take_names():
    from bridge.recorder import Recorder
    r = Recorder(os.path.join(HERE, "unused"))
    assert r.start('take 12:30 a/b\\c*?"<>|') == "take 12_30 a_b_c______"
    assert r.start("..").startswith("take_") and r.start(None).startswith("take_")


def test_doctor_on_fake_dongle():
    from fake_dongle import World, FakeMyo, FakeDongle
    from bridge import doctor
    d = FakeDongle(World([FakeMyo("d0:8d:fc:7f:f5:f1", "SVERM7")]))

    class Port:
        device, hwid, location, description = d.port, "USB VID:PID=2458:0001 (simulated)", "sim", "fake"
    real = bt_mod.find_dongles
    bt_mod.find_dongles = lambda: [Port(), Port()]
    try:
        r = doctor.Report()
        if sys.platform.startswith("linux"):
            doctor.check_linux_access = lambda r, ports: None   # the fake is not a USB device
        doctor.check_dongles(r)
        assert r.fails == 0, r.fails
    finally:
        bt_mod.find_dongles = real
        d.stop()
    print("   fake dongle transport:", d.transport)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            print(name)
            fn()
    print("ok")
