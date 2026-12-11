#
# Original work Copyright (c) 2014 Danny Zhu
# Modified work Copyright (c) 2017 Alvaro Villoslada, Fernando Cosentino
# More modications by Charles P. Martin, 2017.
# Edit for recording two Myos with audio by Qichao Lan and Cagri Erdem, 2019.
# Adapted for the sensor2guitar Myo bridge (macOS on ARM and Linux), 2026.
#
# Licensed under the MIT license. See the LICENSE file for details.
#
"""The Myo armband over its USB dongle, without Thalmic's SDK.

Adapted from the 2019 recorder's module (a copy is kept unchanged in legacy/myo). What changed:
- discover_myos() keys its result by MAC address (keying by name went wrong with several Myos), keeps the name and
  the signal strength, and scans for a given time;
- connect() gives up after a time-out instead of waiting for ever, and cancels the pending connection;
- packet handlers receive the raw packet with its arrival time and, for EMG, which of the four EMG
  characteristics it came on (they take turns, so a gap in the turn shows lost packets);
- a disconnection event is reported (on_disconnect handlers);
- battery level can be read on request;
- the old in-memory recording (which grew without limit) is off unless keep_in_memory is set; pandas is needed
  only for its CSV writers, and is imported there;
- `is 0` / `is 1` / bare except fixed.
"""

import struct
import time

from .bluetooth import *
from .myohw import *


def discover_myos(adapter, duration=1.0, verbose=True):
    """ Scans the Bluetooth adapter for available Myos for `duration` seconds.
    Returns {mac: dict(mac, name, rssi)}; rssi is the strongest seen (dBm). """
    if verbose:
        print('Discovering available Myos...')
    try:
        adapter.end_scan()
    except TimeoutError:
        pass
    adapter.discover()
    myo_details = {}
    names = {}  # the name comes in scan responses, the Myo UUID in advertisements: join them by MAC
    t = time.time()
    try:
        while time.time() - t < duration:
            p = adapter.recv_packet(0.1)
            if p is None:
                continue
            s = parse_scan_response(p)
            if s is None:
                continue
            if s['name']:
                names[s['mac']] = s['name']
            if MyoServiceInfoUuid in s['uuids128'] or MyoServiceInfoUuid in p.payload or s['mac'] in myo_details:
                d = myo_details.setdefault(s['mac'], dict(mac=s['mac'], name=None, rssi=s['rssi']))
                d['rssi'] = max(d['rssi'], s['rssi'])
    finally:
        adapter.end_scan()
    for mac, d in myo_details.items():
        d['name'] = names.get(mac)
        if verbose:
            print("Found a Myo:", d['name'], "MAC:", mac, "RSSI:", d['rssi'])
    return myo_details


class Myo(object):
    '''Manages a connection with a Myo dongle, handles receiving messages,
    sending to handler functions, and sending configuration.'''

    def __init__(self, adapter=None, tty=None, start_time=None):
        """ Initialise a Myo handler.

        Keyword arguments:
        adapter -- A BT object connected to a USB Bluetooth dongle.
        tty -- A serial port connected to a USB Bluetooth dongle.
        """
        self.conn = None
        self.address = None
        self.emg_handlers = []
        self.imu_handlers = []
        self.arm_handlers = []
        self.pose_handlers = []
        self.battery_handlers = []
        self.emg_packet_handlers = []  # function(t_arrival, turn 0-3, payload 16 bytes)
        self.imu_packet_handlers = []  # function(t_arrival, payload 20 bytes)
        self.disconnect_handlers = []  # function(reason)
        self.name = None
        self.firmware = None
        self.emg_index = []
        self.emg_data = []
        self.imu_index = []
        self.imu_data = []
        self.recording = 0
        self.keep_in_memory = False  # the old in-memory recording for emg_to_csv / imu_to_csv (was always on)
        if start_time is None:
            self.TIME = time.time()
        else:
            self.TIME = start_time
        if adapter is None:
            self.bt = BT(tty, baudrate=115200)
        else:
            self.bt = adapter

    def run(self, timeout=None):
        """ Receive BLE packets. Run this command in a loop to receive data. Returns the packet or None. """
        self.recording = 1
        return self.bt.recv_packet(timeout)

    def find_mac(self, duration=1.0):
        """ MAC addresses of the Myos in range (any order). """
        return list(discover_myos(self.bt, duration))

    def connect(self, address=None, timeout=5.0):
        """ Connects to a Myo specified by MAC address, or scans for a Myo if no address is given.

        Keyword arguments:
        address -- a Myo's MAC address string in "xx:xx:xx:xx:xx:xx" format.
        timeout -- seconds to wait for the armband; raises TimeoutError.

        If no address is given, scans and connects to the strongest Myo.
        """
        # stop scanning and disconnect bluetooth as needed.
        self.bt.end_scan()
        for h in (0, 1, 2):
            self.bt.disconnect(h)
        self.conn = None

        # scan for Myo if necessary.
        if address is None:
            myo_details = discover_myos(self.bt)
            if not myo_details:
                print("No Myos found to connect to.")
                print("Not connected.")
                return
            address = max(myo_details.values(), key=lambda d: d['rssi'])['mac']

        self.address = address

        # connect and wait for the connection status event
        conn_pkt = self.bt.connect(address)
        result = struct.unpack('<H', conn_pkt.payload[:2])[0]
        if result != 0:
            raise ConnectionError('dongle refused to connect to %s (BGAPI error 0x%04X)' % (address, result))
        conn = list(conn_pkt.payload)[-1]
        try:
            self.bt.wait_event(3, 0, timeout=timeout)
        except TimeoutError:
            self.bt.end_scan()  # cancel the pending connection
            raise
        self.conn = conn
        # Print out some Myo details.
        self.name = self.get_name()
        self.firmware = self.get_firmware()

        # Subscribe to services
        self.write_attr(MyoChars.IMUDataDescriptor.value, b'\x01\x00')  # enable IMU data
        self.write_attr(MyoChars.ArmDescriptor.value, b'\x02\x00')  # enable on/off arm notifications
        self.write_attr(MyoChars.EmgData0Descriptor.value, b'\x01\x00')  # Suscribe to EmgData0Characteristic
        self.write_attr(MyoChars.EmgData1Descriptor.value, b'\x01\x00')  # Suscribe to EmgData1Characteristic
        self.write_attr(MyoChars.EmgData2Descriptor.value, b'\x01\x00')  # Suscribe to EmgData2Characteristic
        self.write_attr(MyoChars.EmgData3Descriptor.value, b'\x01\x00')  # Suscribe to EmgData3Characteristic
        self.write_attr(MyoChars.BatteryDescriptor.value, b'\x01\x10')  # Subscribe to battery notifications

        # Add the handler function to the bluetooth connection (once, also after a reconnection).
        self.bt.add_handler(self.handle_ble_data)

    def handle_ble_data(self, p):
        """ Handle Data sent from the Bluetooth Connection. """
        if (p.typ, p.cls, p.cmd) == (BLE_EVENT_PKT, 3, 4):  # connection disconnected: connection, reason
            if self.conn is not None and p.payload[0] == self.conn:
                self.conn = None
                reason = struct.unpack('<H', p.payload[1:3])[0]
                for h in self.disconnect_handlers:
                    h(reason)
            return
        if (p.cls, p.cmd) != (4, 5):
            return
        c, attr, typ = struct.unpack('<BHB', p.payload[:4])
        pay = p.payload[5:] # chop off the first five bytes: connection, handle, type, length.
        # Read notification handles corresponding to the for EMG characteristics
        if attr in MYO_EMG_CHARACTERISTICS:
            self.on_emg(pay, p.t, MYO_EMG_CHARACTERISTICS.index(attr))
        # Read IMU characteristic handle
        elif attr == MyoChars.IMUDataCharacteristic.value:
            self.on_imu(pay, p.t)
        # Read classifier characteristic handle
        elif attr == MyoChars.ClassifierCharacteristic.value:
            self.on_gesture(pay)
        # Read battery characteristic handle
        elif attr == MyoChars.BatteryCharacteristic.value:
            self.on_battery(pay)
        # other attributes are answers to read_attr; they are returned there

    def write_attr(self, attr, val):
        if self.conn is not None:
            self.bt.write_attr(self.conn, attr, val)

    def read_attr(self, attr):
        if self.conn is not None:
            return self.bt.read_attr(self.conn, attr)
        return None

    def emg_to_csv(self):
        import pandas as pd  # only needed here
        for i, value in enumerate(self.emg_index):
            if value == 0:
                try:
                    self.emg_index[i] = (self.emg_index[i-1] + self.emg_index[i+1]) / 2
                except IndexError:
                    self.emg_index[i] += self.emg_index[i-1] - \
                    self.emg_index[i-2] + self.emg_index[i-1]

        e = pd.DataFrame(self.emg_data, index=self.emg_index,
        columns=['emg'+str(i+1) for i in range(8)])

        e.to_csv('./data/emg_'+str(self.address).replace(':',"-")+'.csv')

    def imu_to_csv(self):
        import pandas as pd  # only needed here
        imu = pd.DataFrame(self.imu_data, index=self.imu_index, \
        columns=['quat1', 'quat2', 'quat3', 'quat4', 'acc1', 'acc2', \
        'acc3', 'gyro1', 'gyro2', 'gyro3'])

        imu.to_csv('./data/imu_'+str(self.address).replace(':',"-")+'.csv')

    def disconnect(self):
        if self.conn is not None:
            try:
                self.bt.disconnect(self.conn)
            finally:
                self.conn = None

    def get_name(self):
        """ Get the connected Myo's name. """
        name = self.read_attr(MyoChars.DeviceName.value)
        name = name.payload[5:]  # chop off connection, handle, type, length
        return name.decode("utf-8", "replace")

    def get_firmware(self):
        """ Get the connected Myo's firmware version. """
        fw = self.read_attr(MyoChars.FirmwareVersionCharacteristic.value)
        fw = fw.payload[5:]  # chop off connection, handle, type, length
        return fw_version(fw)

    def get_battery(self):
        """ Battery level in percent, read on request. """
        b = self.read_attr(MyoChars.BatteryCharacteristic.value)
        return b.payload[5] if b is not None and len(b.payload) > 5 else None

    def set_mode(self, emg_mode, imu_mode, cla_mode):
        """ Set the EMG, IMU and Classifier modes as described in myohw.py """
        command = command_set_mode(emg_mode, imu_mode, cla_mode)  # Construct the command
        self.write_attr(MyoChars.CommandCharacteristic.value, command)  # Send it.

    def sleep_mode(self, mode):
        """ Set the Myo's sleep mode. (See Sleep_Mode in myohw.py for details). """
        self.write_attr(MyoChars.CommandCharacteristic.value, command_set_sleep_mode(mode))

    def deep_sleep(self):
        """ Put the Myo into deep sleep mode. (Needs power cable to wake up)."""
        self.write_attr(MyoChars.CommandCharacteristic.value, command_deep_sleep())

    def vibrate(self, type):
        """ Send a vibrate command to the Myo, see Vibration_Type for the kinds of vibrations. """
        if type in range(1, 4):
            self.write_attr(MyoChars.CommandCharacteristic.value, command_vibrate(type))

    def add_emg_handler(self, h):
        """ Add a handler function for EMG signals. Signature: function(emg). """
        self.emg_handlers.append(h)

    def add_imu_handler(self, h):
        """ Add a handler function for IMU signals. Signature: function(quat, acc, gyro). """
        self.imu_handlers.append(h)

    def add_pose_handler(self, h):
        """ Add a handler for pose signals. Signature: function(pose). """
        self.pose_handlers.append(h)

    def add_arm_handler(self, h):
        """ Add a handler for arm signals. Signature: function(arm, x_direction). """
        self.arm_handlers.append(h)

    def add_battery_handler(self, h):
        """ Add a handler for battery signals. Signature: function(battery_level). """
        self.battery_handlers.append(h)

    def on_emg(self, emg_input_data, t=None, turn=None):
        """ Sends EMG data on to any registered handler function.
        Note that each EMG reading is an int in [-127, 127]."""
        for h in self.emg_packet_handlers:
            h(t, turn, emg_input_data)
        if not (self.emg_handlers or self.keep_in_memory):
            return
        emg1, emg2 = emg_data(emg_input_data)
        emg1 = tuple(map(lambda x: x / 127.0, emg1))
        emg2 = tuple(map(lambda x: x / 127.0, emg2))

        if self.keep_in_memory:
            t = time.time() - self.TIME
            self.emg_index += [t, 0]
            self.emg_data += [emg1, emg2]

        for h in self.emg_handlers:
            h(emg1)
            h(emg2)

    def on_imu(self, imu_input_data, t=None):
        """Parses and scales the IMU data according to the myohw constants and sends it on to
        any registered handler function."""
        for h in self.imu_packet_handlers:
            h(t, imu_input_data)
        if not (self.imu_handlers or self.keep_in_memory):
            return
        quat, acc, gyro = imu_data(imu_input_data)
        quat = tuple(map(lambda x: x / ORIENTATION_SCALE, quat))
        acc = tuple(map(lambda x: x / ACCELEROMETER_SCALE, acc))
        gyro = tuple(map(lambda x: x / GYROSCOPE_SCALE, gyro))

        if self.keep_in_memory:
            t = time.time() - self.TIME
            self.imu_index += [t]
            self.imu_data += [quat + acc + gyro]

        for h in self.imu_handlers:
            h(quat, acc, gyro)

    def on_gesture(self, gesture_input_data):
        """ Parses gesture classification data and sends to appropriate
        handler functions. """
        typ, val, xdir = classifier_event(gesture_input_data)

        # On arm state.
        if typ == Classifier_Event_Type.arm_synced.value:
            for h in self.arm_handlers:
                h(Arm(val), X_Direction(xdir))

        # Removed from arm state
        elif typ == Classifier_Event_Type.arm_unsynced.value:
            for h in self.arm_handlers:
                h(Arm.unknown, X_Direction.unknown)

        # Pose states
        elif typ == Classifier_Event_Type.pose.value:
            for h in self.pose_handlers:
                h(Pose(val))

    def on_battery(self, battery_level_data):
        """ Sends battery level on to any registered handler function. """
        level = battery_level_data[0]
        for h in self.battery_handlers:
            h(level)
