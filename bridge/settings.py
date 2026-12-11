"""The config file and the registry of known armbands."""
import copy
import json
import os
import threading

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = os.path.join(HERE, "config.json")
DEFAULT_REGISTRY = os.path.join(HERE, "registry.json")
ROLES = ("fret", "pick")

DEFAULTS = {
    "prefix": "/myo",
    "emg_mode": "filtered",
    "scan_seconds": 3.0,
    "connect_timeout_s": 6.0,
    "drop_timeout_s": 1.0,
    "battery_poll_s": 60,
    "stats_period_s": 1.0,
    "vibrate_on_connect": 1,
    "command": {"host": "0.0.0.0", "port": 9010},
    "destinations": [{"name": "engine", "host": "127.0.0.1", "port": 9000, "scheme": "myo", "time": "double",
                      "enabled": True}],
    "legacy_index": {"pick": 0, "fret": 1},
    "record_dir": "recordings",
}


def load_config(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    with open(path or DEFAULT_CONFIG, encoding="utf-8") as f:
        user = json.load(f)
    cfg.update({k: v for k, v in user.items() if not k.startswith("_")})
    if cfg["emg_mode"] not in ("filtered", "raw"):
        raise ValueError("emg_mode must be 'filtered' (the corpus) or 'raw'")
    if not os.path.isabs(cfg["record_dir"]):
        cfg["record_dir"] = os.path.join(HERE, cfg["record_dir"])
    return cfg


def norm_mac(mac):
    return mac.strip().lower().replace("-", ":")


class Registry:
    """registry.json: MAC address -> name, role, and the corpus's measured rates if known."""

    def __init__(self, path=None):
        self.path = path or DEFAULT_REGISTRY
        self.lock = threading.Lock()
        with open(self.path, encoding="utf-8") as f:
            self.doc = json.load(f)
        self.doc["armbands"] = {norm_mac(k): v for k, v in self.doc.get("armbands", {}).items()}

    @property
    def armbands(self):
        return self.doc["armbands"]

    def get(self, mac):
        return self.armbands.get(norm_mac(mac))

    def role(self, mac):
        a = self.get(mac)
        return a.get("role") if a else None

    def name(self, mac):
        a = self.get(mac)
        return (a.get("name") if a else None) or mac

    def rates(self, mac):
        a = self.get(mac) or {}
        return a.get("emg_rate", 199.47), a.get("imu_rate", 49.95)

    def macs_for(self, role):
        return [m for m, a in self.armbands.items() if a.get("role") == role]

    def set(self, mac, **fields):
        """Change or add an armband and save. Giving a role takes it from any other armband that had it."""
        mac = norm_mac(mac)
        with self.lock:
            if fields.get("role"):
                for m, a in self.armbands.items():
                    if m != mac and a.get("role") == fields["role"]:
                        a["role"] = None
            entry = self.armbands.setdefault(mac, {"name": None, "role": None})
            for k, v in fields.items():
                if v is not None or k == "role":
                    entry[k] = v
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.doc, f, indent=2)
                f.write("\n")
            os.replace(tmp, self.path)
