# Task 1: the recorder's myo/ module exactly as it was (legacy/myo, unmodified), one armband, print EMG.
# Usage: .venv/bin/python legacy/smoke.py /dev/tty.usbmodemXXXX [mac]   (no mac: scan and take the first Myo)
import os, sys; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); from myo import *
m = Myo(adapter=BT(tty=sys.argv[1], baudrate=115200)); m.add_emg_handler(print); m.connect(address=sys.argv[2] if len(sys.argv) > 2 else None)
m.sleep_mode(1); m.set_mode(EMG_Mode.send_emg.value, IMU_Mode.send_data.value, Classifier_Mode.disabled.value); m.vibrate(1)
while True: m.run()
