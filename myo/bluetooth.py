#
# Original work Copyright (c) 2014 Danny Zhu
# Modified work Copyright (c) 2017 Alvaro Villoslada, Fernando Cosentino
# Adapted for myo-bridge, 2026: time-outs, arrival times, scan parsing keyed by MAC address,
# dongle discovery by USB id on macOS, Linux and Windows, events dispatched once.
#
# Licensed under the MIT license. See the LICENSE file for details.
#
"""BlueGiga BGAPI over the Myo dongle's serial port (the dongle is a BLED112, USB id 2458:0001).

Changes from the 2019 module (legacy/myo/bluetooth.py):
- every read has a time-out; nothing blocks for ever when an armband is absent;
- each packet carries its arrival time (time.time() when its bytes were read);
- send_command dispatched events twice while it waited for a response (once in recv_packet, once in
  send_command), so a packet that arrived during a command reached the Myo handlers twice. Now once;
- find_dongles() lists every dongle by USB vendor and product id (macOS: /dev/cu.usbmodem*, Linux: /dev/ttyACM*,
  Windows: COM<n>);
- the serial port is read in chunks, not byte by byte;
- portable across operating systems: the read time-out is set once, not before every read (on Windows each change
  rewrites the port's whole configuration); no DSR flow control on Windows (pyserial's dsrdtr only leaves DTR
  alone on macOS and Linux, but on Windows it makes every write wait for a DSR signal); writes have a time-out;
  on macOS and Linux the port is locked (exclusive), so a second program that opens it gets "busy" instead of
  quietly taking bytes from the running bridge (Windows locks COM ports anyway);
  a port that will not open raises an error that names the usual cause on this system (open_hint). The port
  may also be a pyserial URL, e.g. socket://127.0.0.1:7001 for the simulated dongle (tools/fake_dongle.py).
"""
import binascii
import collections
import errno
import struct
import sys
import time

import serial
from serial.tools.list_ports import comports

BLE_RESPONSE_PKT = 0x00
BLE_EVENT_PKT = 0x80
WIFI_RESPONSE_PKT = 0x08
WIFI_EVENT_PKT = 0x88

DONGLE_VID, DONGLE_PID = 0x2458, 0x0001


def find_dongles():
    """Serial ports of all Myo dongles, as a list of pyserial ListPortInfo, sorted by USB location then name."""
    found = [p for p in comports() if p.vid == DONGLE_VID and p.pid == DONGLE_PID]
    return sorted(found, key=lambda p: (str(p.location), p.device))


def detect_myo_tty():
    """ Attempts to detect a Myo Bluetooth adapter among the system's serial ports. (Kept from the old module.) """
    d = find_dongles()
    return d[0].device if d else None


READ_SLICE = 0.01  # s: one read waits at most this long; longer waits loop over it


def open_hint(port, exc):
    """A sentence on the usual cause of a port that will not open, for this operating system ('' if none)."""
    e = getattr(exc, "errno", None)
    text = str(exc).lower()
    if sys.platform == "win32":
        if e == errno.EACCES or "access is denied" in text or "permissionerror" in text:
            return ("%s is held by another program. Quit Myo Connect (tray icon, then Quit) and any other bridge "
                    "or virtual machine that has the dongle." % port)
        if e == errno.ENOENT or "filenotfounderror" in text or "cannot find" in text:
            return "%s is gone: was the dongle unplugged?" % port
    elif sys.platform.startswith("linux"):
        if e == errno.EACCES:
            return ("no permission for %s: run setup/linux/install.sh once (udev rule), or "
                    "'sudo usermod -aG dialout $USER' and log in again. See README.md." % port)
        if e in (errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK) or "exclusively lock" in text:
            return ("%s is busy: another bridge (or scan, doctor) has it, or ModemManager is probing it "
                    "(setup/linux/install.sh stops that)." % port)
        if e == errno.ENOENT:
            return "%s is gone: was the dongle unplugged?" % port
    elif sys.platform == "darwin":
        if e in (errno.EBUSY, errno.EAGAIN, errno.EWOULDBLOCK) or "resource busy" in text or "exclusively lock" in text:
            return "%s is busy: another bridge (or scan, doctor) or a virtual machine has the dongle." % port
        if e == errno.ENOENT:
            return "%s is gone: was the dongle unplugged?" % port
    return ""


def open_port(port, baudrate=115200):
    """Open the dongle's serial port (a device name or a pyserial URL). Raises serial.SerialException with a hint."""
    extra = {}
    if sys.platform != "win32" and "://" not in port:
        extra["exclusive"] = True  # flock: a second bridge, scan or doctor cannot share the port
    try:
        return serial.serial_for_url(port, baudrate=baudrate, timeout=READ_SLICE, write_timeout=1.0,
                                     # 2019 setting kept on macOS and Linux (there it only leaves DTR alone)
                                     dsrdtr=(sys.platform != "win32"), **extra)
    except serial.SerialException as exc:
        hint = open_hint(port, exc)
        if hint:
            msg = "%s. %s" % (getattr(exc, "strerror", None) or exc, hint)
            if getattr(exc, "errno", None) is None:
                raise serial.SerialException(msg) from exc
            raise serial.SerialException(exc.errno, msg) from exc
        raise


def mac_ints_to_string(mac_ints):
    """Returns a string from a MAC address given as a list of ints."""
    return ":".join([binascii.hexlify(bytes([n])).decode('utf-8') for n in mac_ints[::-1]])


def mac_string_to_ints(mac_string):
    """Returns a list of ints from standard mac address notation"""
    split_addr = mac_string.split(':')[::-1]  # split by :, then reverse byte order
    addr_bytes = [binascii.unhexlify(n) for n in split_addr]  # change to bytes
    addr_ints = [struct.unpack("B", n)[0] for n in addr_bytes]  # change to ints
    return addr_ints


def parse_scan_response(p):
    """BGAPI gap scan_response event (class 6, command 0) -> dict(mac, rssi, name, uuids128), or None.

    Payload: rssi int8, packet_type, sender (6 bytes, reversed), address_type, bond, data (length-prefixed
    advertising data: a list of [length, AD type, bytes])."""
    if (p.typ, p.cls, p.cmd) != (BLE_EVENT_PKT, 6, 0) or len(p.payload) < 11:
        return None
    rssi = struct.unpack('<b', p.payload[0:1])[0]
    mac = mac_ints_to_string(list(p.payload[2:8]))
    data = p.payload[11:11 + p.payload[10]]
    name, uuids = None, []
    i = 0
    while i < len(data):
        n = data[i]
        if n == 0 or i + 1 + n > len(data):
            break
        typ, val = data[i + 1], data[i + 2:i + 1 + n]
        if typ in (0x08, 0x09):  # shortened or complete local name
            name = val.split(b'\x00')[0].decode('utf-8', 'replace')
        elif typ in (0x06, 0x07):  # incomplete or complete list of 128-bit service UUIDs
            uuids += [bytes(val[j:j + 16]) for j in range(0, len(val) - 15, 16)]
        i += 1 + n
    return dict(mac=mac, rssi=rssi, name=name, uuids128=uuids)


class Packet(object):
    def __init__(self, ords, t=None):
        self.typ = ords[0]
        self.cls = ords[2]
        self.cmd = ords[3]
        self.payload = bytes(ords[4:])
        self.t = t  # arrival time, time.time()

    def __repr__(self):
        return 'Packet(%02X, %02X, %02X, [%s])' % \
            (self.typ, self.cls, self.cmd,
             ' '.join('%02X' % b for b in list(self.payload)))


class BT(object):
    '''Implements the non-Myo-specific details of the Bluetooth protocol.'''
    def __init__(self, tty=None, baudrate=115200, timeout=0.05):
        self.buf = []
        self.packet_len = 0
        self.ready = collections.deque()  # parsed packets not yet returned
        self.handlers = []
        self.timeout = timeout
        # Detect available TTY Bluetooth dongle if not specified.
        if tty is None:
            tty = detect_myo_tty()
        if tty is None:
            raise ValueError('Myo dongle not found!')
        self.tty = tty
        # Connect to the Bluetooth dongle via serial connection.
        self.ser = open_port(tty, baudrate)

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def _read_some(self, timeout):
        """Read what is waiting (at least one byte, or nothing after min(timeout, READ_SLICE)) and parse it into
        packets. The port's own time-out stays fixed at READ_SLICE; callers loop to their deadline."""
        n = self.ser.in_waiting
        data = self.ser.read(n if n else 1)
        if not data:
            return
        t = time.time()
        if not n and self.ser.in_waiting:  # the first byte of a burst: take the rest of it now
            data += self.ser.read(self.ser.in_waiting)
        for c in data:
            p = self.proc_byte(c)
            if p is not None:
                p.t = t
                self.ready.append(p)

    def recv_packet(self, timeout=None):
        """Next packet (events are dispatched to the handlers here, once), or None after the time-out (seconds;
        default: the time-out given to the constructor)."""
        timeout = self.timeout if timeout is None else timeout
        deadline = time.time() + timeout
        while not self.ready:
            left = deadline - time.time()
            if left <= 0:
                return None
            self._read_some(left)
        ret = self.ready.popleft()
        if ret.typ == BLE_EVENT_PKT:
            self.handle_event(ret)
        return ret

    def proc_byte(self, c):
        if not self.buf:
            if c in [BLE_RESPONSE_PKT, BLE_EVENT_PKT, WIFI_RESPONSE_PKT, WIFI_EVENT_PKT]:  # [BLE response pkt, BLE event pkt, wifi response pkt, wifi event pkt]
                self.buf.append(c)
            return None
        elif len(self.buf) == 1:
            self.buf.append(c)
            self.packet_len = 4 + (self.buf[0] & 0x07) * 256 + self.buf[1]
            return None
        else:
            self.buf.append(c)

        if self.packet_len and len(self.buf) == self.packet_len:
            p = Packet(self.buf)
            self.buf = []
            return p
        return None

    def handle_event(self, p):
        for h in list(self.handlers):
            h(p)

    def add_handler(self, h):
        if h not in self.handlers:
            self.handlers.append(h)

    def remove_handler(self, h):
        try:
            self.handlers.remove(h)
        except ValueError:
            pass

    def wait_event(self, cls, cmd, timeout=5.0):
        """Wait for an event of this class and command. Raises TimeoutError."""
        res = [None]

        def h(p):
            if p.cls == cls and p.cmd == cmd and res[0] is None:
                res[0] = p
        self.add_handler(h)
        deadline = time.time() + timeout
        try:
            while res[0] is None:
                if time.time() > deadline:
                    raise TimeoutError('no event %d,%d within %.1f s on %s' % (cls, cmd, timeout, self.tty))
                self.recv_packet(0.05)
        finally:
            self.remove_handler(h)
        return res[0]

    def connect(self, address):
        """ Connect to a BLE device. Specify by MAC address in 'xx:xx:xx:xx:xx:xx' format. """
        addr = mac_string_to_ints(address)
        # gap connect_direct: address, address type (0 public), interval min and max (6 x 1.25 ms), supervision
        # time-out (64 x 10 ms), slave latency 0
        return self.send_command(6, 3, struct.pack('<6sBHHHH', bytes(addr), 0, 6, 6, 64, 0))

    def get_connections(self):
        return self.send_command(0, 6)

    def discover(self):
        return self.send_command(6, 2, b'\x01')  # gap discover, mode 1: generic

    def end_scan(self):
        return self.send_command(6, 4)  # gap end_procedure: stops a scan or a pending connect

    def disconnect(self, h):
        return self.send_command(3, 0, struct.pack('<B', h))

    def read_attr(self, con, attr, timeout=2.0):
        self.send_command(4, 4, struct.pack('<BH', con, attr), timeout=timeout)
        return self.wait_event(4, 5, timeout=timeout)

    def write_attr(self, con, attr, val, timeout=2.0):
        self.send_command(4, 5, struct.pack('<BHB', con, attr, len(val)) + val, timeout=timeout)
        return self.wait_event(4, 1, timeout=timeout)

    def send_command(self, cls, cmd, payload=b'', wait_resp=True, timeout=2.0):
        """Send a BGAPI command and return its response. Events that arrive meanwhile go to the handlers (once,
        in recv_packet). Raises TimeoutError."""
        s = struct.pack('<4B', 0, len(payload), cls, cmd) + payload
        self.ser.write(s)
        if not wait_resp:
            return None
        deadline = time.time() + timeout
        while True:
            left = deadline - time.time()
            if left <= 0:
                raise TimeoutError('no response to command %d,%d on %s' % (cls, cmd, self.tty))
            p = self.recv_packet(left)
            if p is not None and p.typ == BLE_RESPONSE_PKT and (p.cls, p.cmd) == (cls, cmd):
                return p
