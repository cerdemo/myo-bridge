# myo-bridge

Stream one or two Myo armbands as OSC, on macOS, Linux and Windows, without the Myo SDK or Myo Connect.

Each armband connects through its own Myo USB dongle. Start the bridge and both armbands connect by themselves, as
`left` and `right`, and stream EMG, orientation, acceleration and rotation to any program that reads OSC: Max, Pd,
SuperCollider, Python, and others.

## What you need

- One or two Myo armbands, and one Myo USB dongle per armband
- Python 3.9 or later (on Windows, 3.13 or later)

## Install

### macOS

```sh
sh setup/setup.sh
```

### Linux (Ubuntu)

```sh
sudo sh setup/linux/install.sh     # once: lets you use the dongles without root
sh setup/setup.sh
```

### Windows 10/11

Install Python 3.13+ from [python.org](https://www.python.org/downloads/windows/), then run
`setup\windows\setup.bat`.

The setup makes a virtual environment in `.venv`, installs what is needed and checks the machine. If Myo Connect
is installed, quit it before using the bridge.

## Use

Take the armbands off their chargers (a Myo on its cable does not connect) and wake them with a shake. Then, from
this folder:

```sh
.venv/bin/python -m bridge start        # Windows: .venv\Scripts\python -m bridge start
```

The armbands buzz once and stream to `127.0.0.1:9000`. Stop with Ctrl-C.

The first time, each new armband takes a free side, and the bridge remembers it. If left and right are the wrong
way round, run `python -m bridge swap`.

| command | |
| --- | --- |
| `start` | connect and stream |
| `start -v` | also print the values in the terminal |
| `start --record NAME` | also record to `recordings/NAME.npz` |
| `swap` | exchange left and right |
| `scan` | list the armbands in range |
| `doctor` | check the setup and say what to fix |

## OSC

Sent to port 9000. `<arm>` is `left` or `right`.

| address | values |
| --- | --- |
| `/myo/<arm>/emg` | 8 floats, −1 to 1, about 200 per second |
| `/myo/<arm>/quat` | orientation as a quaternion: w x y z |
| `/myo/<arm>/acc` | acceleration in g: x y z (at rest, 1 g of gravity) |
| `/myo/<arm>/gyro` | rotation in degrees per second: x y z |
| `/myo/<arm>/battery` | percent |
| `/myo/<arm>/status` | searching, connecting, streaming, lost or stopped |

Orientation, acceleration and rotation arrive about 50 times per second.

Commands, sent to port 9010: `/myo/<arm>/vibrate`, `/myo/swap`, `/myo/record/start [name]`, `/myo/record/stop`.

## Settings

Edit [`config.json`](config.json) to send to other ports or machines (`destinations`; several at once are
fine). Also:

- `"timing": true` on a destination adds a time stamp, a sample counter and loss flags in front of each message.
- The `legacy` destination sends the old myo-to-osc addresses (`/emg0`, `/acc0`, ...) for patches made for it.

## Troubleshooting

Run `python -m bridge doctor` first. It names most problems and their fix.

| problem | fix |
| --- | --- |
| no armband found | unplug it from the charger and shake it |
| dongle busy or access denied | quit Myo Connect or any other program using the dongle |
| permission denied (Linux) | `sudo sh setup/linux/install.sh`, then replug the dongle |
| sides the wrong way round | `python -m bridge swap` |

## Versions

See [docs/development_notes.md](docs/development_notes.md).

## Credits and licence

Based on myo-raw (Danny Zhu, 2014; Alvaro Villoslada and Fernando Cosentino, 2017), myo-to-osc (Charles P.
Martin, 2018) and myo-to-osc v2 (Qichao Lan and Cagri Erdem, 2019). MIT licence: see [LICENSE](LICENSE) and
[`myo/LICENSE`](myo/LICENSE).
