# myo-bridge

Stream two Thalmic Myo armbands as OSC, on **macOS (Apple silicon and Intel), Linux (Ubuntu) and Windows 10/11**,
without the Myo SDK or Myo Connect.

Each armband connects through its own Myo USB Bluetooth dongle (a BlueGiga BLED112). The bridge talks to the
dongles over their serial ports with plain Python and `pyserial`. Since nothing depends on Thalmic's software, it
also runs where the SDK never did, such as Apple-silicon Macs. It is an adaptation of the Python Myo module used
in [cavi](https://github.com/cerdemo/cavi) and in the
[air_model myo-recorder](https://github.com/cerdemo/air_model/tree/master/myo-recorder) (see Credits), reduced to a
bridge and extended:

- **Automatic connection.** It scans, recognises known armbands by MAC address and gives each its role (`fret` /
  `pick`, i.e. left and right forearm). It doesn't matter which dongle takes which armband. An unknown armband
  vibrates and you are asked which arm it is on, and the answer is saved.
- **Two armbands, two dongles, one process**, one thread per dongle (one dongle per armband, for bandwidth).
- **Reconnection** of a dropped armband without disturbing the other.
- **All data:** 8 EMG channels (filtered mode by default, raw mode available), quaternion, accelerometer (g),
  gyroscope (deg/s), battery and connection state.
- **Sample times** from the sample count, with a fitted device rate, plus the plain arrival time. Lost and
  repeated packets are detected and flagged.
- **OSC to several destinations at once,** in its own scheme or in the old `/emg0`, `/acc0`, ... *legacy*
  addresses, so existing Max / Pd / SuperCollider patches keep working.
- **Commands over OSC** (vibrate, scan, connect, status, record), and a **recorder** that writes `.npz` takes.
- **`doctor`**: checks the machine and says what to fix.

> **Status (December 2026).** Tested against a simulated dongle on Ubuntu 24.04: connection, roles, OSC,
> commands, drop and reconnection, recording. On a MacBook Pro (M1 Pro) the dongles are found and opened. Not yet
> tested with armbands streaming on any system, and not yet run on Windows at all. See
> [docs/development_notes.md](docs/development_notes.md).

## What you need

- One or two Myo armbands, and **one Myo USB dongle per armband**.
- Python **3.9 or later** on macOS and Linux, **3.13 or later on Windows**. Before 3.13, Windows Python
  timestamps in 15.6 ms steps, which spoils the arrival times and the sample clock.
- Dependencies (`requirements.txt`): `pyserial>=3.5`, `python-osc>=1.8`, `numpy`. They are installed into a virtual
  environment `.venv` inside this folder by the setup scripts.

## Install

### macOS

```sh
sh setup/setup.sh                       # makes .venv, installs requirements, runs the doctor
```

Uses `python3` from your PATH (Apple's 3.9 is fine). Set `PYTHON=/path/to/python3` to choose another. If Myo
Connect is installed, quit it before starting the bridge (menu-bar icon → Quit). The dongles appear as
`/dev/cu.usbmodem*`.

### Ubuntu / Linux

```sh
sudo sh setup/linux/install.sh          # once: udev rule, and python3-venv if missing
sh setup/setup.sh                       # as yourself, not root
```

`install.sh` installs [`setup/linux/70-myo-dongle.rules`](setup/linux/70-myo-dongle.rules). With that rule the
user at the desktop may open the dongles without joining the `dialout` group, and ModemManager stops probing them
as modems (which otherwise keeps the port busy for a few seconds after every plug-in). Unplug and replug a dongle
that was already in. On Debian/Ubuntu the script also installs `python3-venv`, without which the system Python
cannot make a virtual environment. To use the bridge **over SSH** (nobody logged in at the desktop), also run
`sudo usermod -aG dialout $USER` and log in again. The dongles appear as `/dev/ttyACM*`.

Checked on Ubuntu 24.04. Other distributions need the same two things: permission on the `ttyACM` device and no
ModemManager probing it.

### Windows 10 / 11

1. Install **Python 3.13 or later** from [python.org](https://www.python.org/downloads/windows/), with the
   "py launcher" option ticked.
2. Run **`setup\windows\setup.bat`** (double-click it, or run it from a Command Prompt in this folder). It refuses
   a Python older than 3.13, makes `.venv`, installs the requirements and runs the doctor.
3. **Quit Myo Connect** if it is installed (tray icon → Quit). It holds the dongle's COM port. There is no need
   to uninstall it.
4. No driver is needed. Windows 10/11 binds the dongle to its built-in USB serial driver, and Device Manager lists
   it under *Ports* as "USB Serial Device (COMn)".
5. On the first `start`, Windows may ask to let Python through the firewall (the command port, UDP 9010). Allow
   *Private networks* only if commands will come from another machine.

## Use

Below, `PY` means `.venv/bin/python` on macOS and Linux and `.venv\Scripts\python` on Windows. Run it from
this folder.

1. Plug in the dongles. **Unplug the armbands from their chargers** (a Myo on its cable does not advertise) and
   wake them with a short shake.
2. `PY -m bridge ports`: the dongles should be listed. If not, run `PY -m bridge doctor`.
3. `PY -m bridge start`: the armbands connect, buzz once and take their roles from `registry.json`. Every 5 s a
   line per arm shows rates, losses and battery. Stop with Ctrl-C.
4. Check the stream: `PY tools/osc_monitor.py --port 9000` (with nothing else on that port). Expect about 199.5
   EMG samples/s and 50 IMU samples/s per arm.

| command | what it does |
| --- | --- |
| `PY -m bridge doctor` | check Python, clock, packages, dongles, permissions, Myo Connect, ports; `--no-open` while a bridge runs |
| `PY -m bridge ports` | list the dongles |
| `PY -m bridge scan` | list the Myos in range: MAC address, name, signal, role |
| `PY -m bridge start` | connect and stream; asks about unknown armbands (`--no-ask` to skip) |
| `PY -m bridge start --record NAME --seconds 60` | also record a take to `recordings/NAME.npz` |
| `PY -m bridge assign` | go through the Myos in range one by one, vibrate each, ask its arm, save |

Options: `--config FILE`, `--registry FILE`, `--ports PORT [PORT ...]` (use these serial ports only), `--stats
FILE` (statistics as JSON at exit), `--print-every S`.

## Configuration

[`config.json`](config.json):

| key | default | meaning |
| --- | --- | --- |
| `destinations` | engine on `127.0.0.1:9000` | list of `{name, host, port, scheme, time, enabled}`; all enabled ones receive everything |
| `scheme` | `myo` | `myo` (below) or `legacy` (the old addresses) |
| `time` | `double` | `double`: Unix seconds as OSC `d`; `float`: seconds since the bridge started, as `f` (for receivers without doubles) |
| `prefix` | `/myo` | address prefix of the `myo` scheme |
| `legacy_index` | `{"pick": 0, "fret": 1}` | which index each arm gets in the legacy addresses |
| `command` | `0.0.0.0:9010` | where the bridge listens for commands |
| `emg_mode` | `filtered` | `filtered` (Myo's `send_emg`) or `raw` (`send_emg_raw`) |
| `scan_seconds`, `connect_timeout_s`, `drop_timeout_s` | 3, 6, 1 | scan length; connection time-out; no EMG for this long counts as a drop |
| `battery_poll_s`, `stats_period_s`, `vibrate_on_connect` | 60, 1, 1 | |
| `record_dir` | `recordings` | where takes go |

The file ships with a disabled `max-legacy` destination (legacy scheme to port 3000): set `"enabled": true` to
feed old patches. To send to another machine, put its address in `host`. If that machine runs a firewall, open
the port there (Ubuntu: `sudo ufw allow 9000/udp`).

[`registry.json`](registry.json) lists the known armbands by MAC address, each with a name and a role (`fret`,
`pick` or `null`). The bridge adds new armbands and the roles you give them. Giving a role to one armband takes it
from any other.

## OSC

### Scheme `myo` (default)

`<arm>` is `fret` or `pick`. Each sample is its own message, so the two EMG samples of one packet arrive as two
messages.

| address | arguments |
| --- | --- |
| `/myo/<arm>/emg` | `t ta seq flags e1 … e8`: EMG as int (−128…127) |
| `/myo/<arm>/quat` | `t ta seq flags w x y z` |
| `/myo/<arm>/acc` | `t ta seq flags x y z` (g) |
| `/myo/<arm>/gyro` | `t ta seq flags x y z` (deg/s) |
| `/myo/<arm>/battery` | `t level` (percent) |
| `/myo/<arm>/status` | `t state mac name`; state: searching, connecting, streaming, lost, stopped |
| `/myo/<arm>/stats` | `t emg_hz imu_hz emg_lost imu_lost emg_repeats imu_repeats`, once a second |
| `/myo/ts` | `t`, once a second: the bridge's clock |
| `/myo/found` | `t mac name rssi role`, after a scan, one per armband seen |

- `t`: the sample's time from its count and the fitted device rate. `ta`: when its packet arrived. Both are on
  the bridge machine's clock. The time goes as a leading argument rather than a bundle time tag because many
  receivers ignore time tags.
- `seq`: sample counter that also counts lost samples, so a jump means a loss.
- `flags` (bits): 1 samples were lost before this one; 2 the count was corrected afterwards; 4 the rate is not
  fitted yet; 8 a repeated packet was dropped.

### Scheme `legacy`

The 2019 recorder's addresses, without times: `/emg<i>` (8 floats, EMG / 127), `/acc<i>` (3), `/quat<i>` (4),
`/gyro<i>` (3), with `<i>` from `legacy_index`.

### Commands (UDP 9010)

`/myo/<arm>/vibrate [1-3]`, `/myo/vibrate` (both), `/myo/scan`, `/myo/connect` (look for missing armbands now),
`/myo/status`, `/myo/record/start [name]`, `/myo/record/stop`.

## Recordings

`--record` or `/myo/record/start` writes `recordings/<name>.npz` with `emg_fret`, `emg_pick` (int8, samples × 8),
`imu_fret`, `imu_pick` (float32, samples × 10: quaternion, acc, gyro), and for each stream `_valid` (false
where a sample was lost), `_t0` and `_rate` (sample *k* is at `t0 + k / rate` s), and `_arrival`. Also
`t_ref_unix` (the time origin), `mac_fret`, `mac_pick` and `emg_mode`. The layout matches the
[sensor2guitar](https://github.com/cerdemo/sensor2guitar) corpus.

## Troubleshooting

`PY -m bridge doctor` covers most of these.

| what you see | system | cause and fix |
| --- | --- | --- |
| `Access is denied` on `COMn` | Windows | Myo Connect or another program holds the dongle: quit it |
| `Permission denied` on `/dev/ttyACM*` | Linux | `sudo sh setup/linux/install.sh`, then replug |
| `Device or resource busy` | Linux, macOS | another bridge or a VM has the dongle; on Linux also ModemManager (`install.sh`) |
| `could not make the virtual environment` | Ubuntu | `sudo sh setup/linux/install.sh` (installs `python3-venv`) |
| no dongle listed | all | cable or hub; the doctor lists the serial ports it does see |
| dongles listed, no Myo in range | all | armband on its charger, or asleep: unplug it and shake it |
| coarse or jumpy times | Windows | Python older than 3.13 |

## Tests (no armbands needed)

```sh
PY tests/test_clock.py          # the sample clock on simulated packet streams
PY tests/test_portability.py    # serial settings per system, error hints, doctor on a simulated dongle
PY tests/test_bridge_fake.py    # the whole bridge on two simulated dongles, about 25 s
```

They run on all three systems. [`tools/fake_dongle.py`](tools/fake_dongle.py) simulates a dongle on a
pseudo-terminal or, where there is none (Windows), on a local TCP socket. Set `MYO_FAKE_TRANSPORT=socket` to force
the socket.

## Layout

```
bridge/        the bridge: command line, connection logic (core, link), sample clock, OSC out, recorder, doctor
myo/           the adapted Myo module (BGAPI over the dongle's serial port); MIT, see myo/LICENSE
legacy/        the 2019 module unchanged, and smoke.py to try it, for comparison
setup/         setup.sh (macOS, Linux), linux/install.sh + udev rule, windows/setup.bat
tools/         osc_monitor.py (watch the stream), fake_dongle.py (simulated dongle)
tests/         tests without armbands
docs/          development notes: what was found and changed, and what is still to measure
```

## Credits and licence

The `myo/` module goes back to myo-raw by Danny Zhu (2014), modified by Alvaro Villoslada and Fernando Cosentino
(2017). Charles P. Martin adapted it into myo-to-osc (2018), and Qichao Lan and Cagri Erdem made myo-to-osc v2
(2019), with an edit for recording two Myos with audio. It is MIT-licensed. Its notices are kept in
[`myo/LICENSE`](myo/LICENSE) and [`legacy/LICENSE`](legacy/LICENSE), and in the file headers. The rest of this
repository is MIT-licensed as well ([LICENSE](LICENSE)).
