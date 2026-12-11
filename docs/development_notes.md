# Development notes (draft, 2026-12-10, platforms added 2026-12-11; before the hardware tests)

Written while the bridge lived in the sensor2guitar repository (`side_sensors/myo_bridge/`). Paths such as
`data/myo/`, `s2g/live/` and `docs/osc.md` refer to that repository.

Status: the bridge is written and tested against a simulated dongle. **No armband has been connected yet**: the
two Myos were charging, and a Myo on its cable does not advertise. Everything below marked *pending* needs them.

## The old code on the M1

Machine: MacBook Pro, Apple M1 Pro, macOS 15.8.3, Python 3.9.6 (Apple's), pyserial 3.5, in a virtual
environment of this folder.

- **The old `myo/` module, unchanged** (`legacy/myo`, from the recorder at commit `e0c96fd`), imports, opens both
  dongles and scans on this Mac. pyserial lists the dongles with their USB id (`2458:0001`) on ARM. So the
  serial path itself is not what fails. Connecting and streaming: *pending* (`legacy/smoke.py`).
- Both dongles report the same USB serial number (`SER=1`). They can only be told apart by USB location or port
  name. The bridge does not need to tell them apart.
- What the owner saw fail on the M1: *to ask*. Likely causes that the code shows, none tested on the old setup:
  the recorder starts its reading processes after connecting, which needs the "fork" start method (macOS uses
  "spawn" since Python 3.8); TensorFlow 1 and `mdn` in `Run.py`; `pyaudio` on ARM.

Faults found in the old module (fixed in the adapted copy `myo/`, kept in `legacy/`):

1. `send_command` passed every event that arrived while it waited for a response to the handlers **twice**. Any
   EMG or IMU packet that arrived during a command (vibrate, battery read) was delivered twice. This may be one
   source of the corpus's repeated packets.
2. No time-outs: a scan or connection with no armband in range waits for ever.
3. The in-memory recording ran on every `run()` call and grew without limit.
4. `discover_myos` keyed armbands by name and did not check the packet type.

## Ubuntu and Windows (2026-12-11)

The bridge now also targets Ubuntu and Windows 10/11, with a setup script for each (README.md). It is checked on
Ubuntu 24.04 (x86-64) with the simulated dongle only. Windows has not been run at all: no Windows machine was at
hand. The changes below come from reading pyserial's Windows code.

What stood in the way, by system:

- **Windows: `dsrdtr=1`, kept from 2019.** On macOS and Linux pyserial treats it as "leave DTR alone at open".
  On Windows it turns on DSR output flow control, so every write to the dongle would wait for a DSR signal. If
  the dongle never raises DSR, the bridge would hang on its first command. Now off on Windows only. Writes also
  have a 1 s time-out on every system.
- **All systems, worst on Windows: the port's time-out was set before every read.** In pyserial each change
  reconfigures the port. On Windows that means `SetCommTimeouts` and `SetCommState` hundreds of times a second.
  Now the time-out is set once (10 ms) and reads loop to their deadline.
- **Windows: Python before 3.13 ticks `time.time()` in 15.6 ms steps** (CPython gh-63207). Arrival times and the
  sample clock are built on it. So the bridge needs Python 3.13 or later on Windows: the setup script refuses an
  older one, `start` warns and `doctor` fails.
- **Windows: Myo Connect holds the COM port** ("Access is denied"). The error now says to quit it, and `doctor`
  looks for it. No driver is needed: Windows 10/11 binds the dongle as a USB serial device (inbox driver; from
  documentation, untested).
- **Ubuntu: Python 3.12 cannot make a virtual environment** until `python3-venv` is installed (confirmed on this
  desktop). The user is not in `dialout`, and ModemManager runs. `setup/linux/install.sh` installs a udev rule
  (`uaccess`, so no new login is needed; ModemManager told to ignore the dongle; checked with
  `udevadm verify`) and `python3-venv`.
- **A fault found on the way, on every system:** `TimeoutError` is a subclass of `OSError`. The link loop
  caught a command time-out as a port fault, so it closed and reopened the dongle; its own time-out branch never
  ran. Now a time-out drops and reconnects the armband. After three time-outs in a row the port is reopened.
- Smaller: JSON files read and written as UTF-8; take names cleaned of characters Windows forbids; a port error
  is logged once, not every second; `legacy/smoke.py` finds its folder on Windows.

New: `python -m bridge doctor`, which checks Python and the clock, the packages, the dongles (open and answering),
permissions and ModemManager (Linux), Myo Connect (Windows, macOS) and the command port, and prints the fix for
each problem. The simulated dongle can also run over a local TCP socket (`socket://`, through pyserial), so all
three test files run on Windows. On Ubuntu all three pass, over both the pty and the socket.

One test bar was lowered. In `test_bridge_fake.py` the undisturbed arm's share of valid samples in a 6 s take
must now exceed 0.98, not 0.99. Over 10 runs it measured 0.985 to 0.998, so the old bar failed now and then,
with and without these changes. The arm that is dropped sits near 0.82, so the test still tells them apart.

## What the bridge is

`myo/` is the old module, adapted (credits and MIT licence kept). `bridge/` is new. One process, one thread per
dongle. Dependencies: pyserial, python-osc, numpy.

- **Connection stage.** Scan on all free dongles at once. Match MAC addresses to `registry.json` (the ten SVERMs,
  plus two other addresses from the recorder). Roles: SVERM 8 `ef:9d:fd:31:ea:10` fret, SVERM 7
  `d0:8d:fc:7f:f5:f1` pick, as in `data/myo/takes.csv`. Any free dongle takes any armband. An unknown armband
  vibrates and the bridge asks which arm it is on, then saves the answer. A missing role is looked for again
  every 5 s.
- **Drops.** A disconnection event, or no EMG for 1 s, counts as a drop. That link reconnects on its own. The
  other link is not touched.
- **Sample times** (`bridge/clock.py`). Sample *k* is at `a + k / rate`, the lower envelope of arrival times, as
  `tools/preprocess.py` does offline. The EMG comes on four characteristics in turn, so lost EMG packets are
  counted exactly (modulo 4; time decides the rest). The IMU has no counter: losses are inferred from arrival
  time and taken back if the following packets show it was a delay. Repeated packets are dropped and counted.
- **Recorder.** Writes the corpus's `.npz` keys. The time origin is the start of the recording (`t_ref_unix`), since
  there is no audio.
- **EMG mode.** Filtered (`send_emg`) by default, as in the corpus. Raw mode is a setting.

## The OSC scheme: proposal (for the owner's decision)

Data, one message per sample (the two EMG samples of a packet are two messages):

| address | arguments |
| --- | --- |
| `/myo/<arm>/emg` | t, ta, seq, flags, 8 × int (int8 values, as the corpus) |
| `/myo/<arm>/quat` | t, ta, seq, flags, w x y z |
| `/myo/<arm>/acc` | t, ta, seq, flags, x y z (g) |
| `/myo/<arm>/gyro` | t, ta, seq, flags, x y z (°/s) |

`<arm>` is `fret` or `pick`. `t` is the sample time from the count; `ta` is the packet's arrival time (what the
corpus's time stamps were). `seq` counts samples including lost ones, so a jump is a loss. `flags`: 1 lost
before this sample, 2 count corrected afterwards, 4 rate not fitted yet, 8 a repeat was dropped.

State: `/myo/<arm>/status` (t, state, mac, name), `/myo/<arm>/battery` (t, percent), `/myo/<arm>/stats` (once a
second: rates, losses, repeats), `/myo/ts` (once a second, the bridge's clock), `/myo/found` (after a scan).
Commands on port 9010: `/myo/<arm>/vibrate [1-3]`, `/myo/vibrate`, `/myo/scan`, `/myo/connect`, `/myo/status`,
`/myo/record/start [name]`, `/myo/record/stop`.

**Why the time goes as a leading argument, not as a bundle time tag.** The live engine's sensor slot
(`s2g/live/osc.py`) keeps the numeric arguments and drops the time tag. python-osc's server also holds back a
bundle whose time tag is in the future, which would change delivery timing. Max and Pd mostly ignore time tags.
An argument reaches every receiver. By default the time is a 64-bit double in Unix seconds, so a receiver on the
same machine can compare it with its own clock. A destination can choose 32-bit float seconds since the bridge
started instead, for receivers that do not read doubles.

Destinations, ports and prefix are in `config.json`. There can be several destinations, each with its own scheme.
The *legacy* scheme sends the recorder's `/emg<i>` (8 floats, /127), `/acc<i>`, `/quat<i>`, `/gyro<i>`. Index
mapping: pick 0, fret 1, a guess from the recorder's address order; *to confirm with the owner's patch*.

Questions for the owner: the index mapping of the legacy preset; whether the leading `ta` and `flags` arguments
are wanted or should move to a separate address; whether Max should get doubles.

**The engine's side.** `docs/osc.md` does not exist yet. The engine listens on UDP 9000 (`s2g/live/config.py`).
The bridge sends there by default. It keeps a sender time stamp only for addresses ending in `/ts`, so the
bridge's `/myo/ts` gives it one each second. For a bridge on the Mac and the engine on the Linux desktop, the
two clocks differ. The engine would have to estimate the offset, or both machines could run NTP/PTP.

## Measurements

On the simulated dongle (`tests/`; these test the code, not the armbands):

- EMG, 2 min with 0.2 % lost packets, random runs of 3 to 30 lost packets, repeats and stalls of 20 to 60 ms:
  every lost sample counted (238 of 238), rate found to 0.001 Hz, sample-time spread 0.1 ms.
- IMU, same conditions: every lost sample counted (43 of 43), rate exact. About 2.7 % of packets get a sequence
  number that is briefly too high after a stall and is then corrected (flag 2).
- Two armbands, one dropped for 1 s: it reconnects in about 2 s. The other keeps streaming at full rate.

On the armbands: *pending*.

| check | result |
| --- | --- |
| rates, both armbands, 30 min (corpus: EMG 199.47 Hz, IMU 49.95 to 49.98 Hz) | pending |
| lost and repeated packets per armband, both vs one alone | pending |
| reconnection after a drop | pending |
| delay against audio (2019: about 45 ms) | pending |
| EMG level distribution, gravity, gyroscope range vs corpus | pending |
| same program on the Linux desktop (Ubuntu 24.04) | simulated dongle: passes; armbands pending |
| same program on Windows 10/11 | pending (not run at all) |
| `doctor` on each system with the dongles in | pending |
| legacy preset into the owner's Max patch | pending |
| start with both on, no addresses typed | pending |
