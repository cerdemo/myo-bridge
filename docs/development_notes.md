# Versions

## myo-bridge 1.0 (December 2026)

Compared with myo-to-osc v2 (2019):

- Runs on macOS (including Apple silicon), Linux and Windows. No Myo SDK or Myo Connect.
- Connects by itself: no addresses to type. Armbands are named `left` and `right` and keep their side.
- Two armbands in one program, each on its own dongle. A dropped armband reconnects without disturbing the other.
- New OSC addresses (`/myo/left/emg`, ...); EMG as floats from −1 to 1. The old addresses are still available.
- Optional time stamps per sample, with lost and repeated packets detected.
- Commands over OSC (vibrate, swap, record), a recorder, and `doctor` to check the setup.
- Fixed from the 2019 module: data that arrived during a command was delivered twice; a missing armband could make
  it wait forever; memory use grew during long sessions.

## Tested

| | result |
| --- | --- |
| macOS, Apple silicon (M1 Pro) | two armbands at full rate: EMG 199.47 Hz, IMU about 49.95 to 49.98 Hz |
| Linux (Ubuntu 24.04) | simulated armbands; real armbands: in progress |
| Windows 10/11 | not yet tested |

Open items: long sessions (30 min and more), reconnection after an armband is switched off, Windows.
