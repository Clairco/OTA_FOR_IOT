"""
Resolve the OTA target device set from a config file and MongoDB.

The config file lists device names and a mode (all / include / exclude). This
module reads it, looks up each name in MongoDB to get its MAC address, works
out the effective target set, and builds the smallest 'targets' block the
publisher embeds in the manifest. It also prints a human-readable summary and
asks for interactive confirmation before the publisher sends anything.
"""
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

TARGET_MODE_ALL = "all"
TARGET_MODE_INCLUDE = "include"
TARGET_MODE_EXCLUDE = "exclude"
VALID_MODES = frozenset({TARGET_MODE_ALL, TARGET_MODE_INCLUDE, TARGET_MODE_EXCLUDE})

CONFIG_KEY_MODE = "mode"
CONFIG_KEY_DEVICES = "devices"

MANIFEST_KEY_MODE = "mode"
MANIFEST_KEY_MAC = "mac"

MONGO_FIELD_NAME_DEFAULT = "sensorName"
MONGO_FIELD_MAC_DEFAULT = "macAddress"

# Canonical MAC form: six upper-hex pairs separated by colons. Mongo is filled
# by the device app so most entries are well-formed, but a single hand-typed
# row with a wrong separator or a missing pair would silently exclude nothing
# in exclude-mode; we reject anything that doesn't match this shape at fetch
# time instead of carrying it downstream.
MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")

MONGO_SERVER_SELECTION_TIMEOUT_MS = 5000

CONFIRM_YES = frozenset({"y", "yes"})


class TargetingError(Exception):
    """Raised when the targeting config, Mongo lookup, or resolution fails."""


def load_targets_config(path: Path) -> dict:
    """Read and validate targets.config.json. Returns {mode, devices}."""
    if not path.is_file():
        raise TargetingError(f"targets config missing: {path}")
    try:
        config = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise TargetingError(f"targets config is not valid JSON: {e}") from e
    if not isinstance(config, dict):
        raise TargetingError("targets config must be a JSON object")

    mode = config.get(CONFIG_KEY_MODE)
    if mode not in VALID_MODES:
        raise TargetingError(
            f"targets config '{CONFIG_KEY_MODE}' must be one of {sorted(VALID_MODES)}, got {mode!r}"
        )

    devices_raw = config.get(CONFIG_KEY_DEVICES, [])
    if mode == TARGET_MODE_ALL:
        devices = []
    else:
        if not isinstance(devices_raw, list) or not devices_raw:
            raise TargetingError(
                f"targets config needs a non-empty '{CONFIG_KEY_DEVICES}' list for mode '{mode}'"
            )
        if not all(isinstance(d, str) and d.strip() for d in devices_raw):
            raise TargetingError(
                f"targets config '{CONFIG_KEY_DEVICES}' must be a list of non-empty strings"
            )
        devices = [d.strip() for d in devices_raw]

    return {CONFIG_KEY_MODE: mode, CONFIG_KEY_DEVICES: devices}


def fetch_devices(
    mongo_uri: str,
    db_name: str,
    collection_name: str,
    name_field: str = MONGO_FIELD_NAME_DEFAULT,
    mac_field: str = MONGO_FIELD_MAC_DEFAULT,
) -> list:
    """Return [{name, mac}, ...] for every device in the collection."""
    try:
        from pymongo import MongoClient
    except ImportError as e:
        raise TargetingError("pymongo is required; install it with: pip install pymongo") from e

    client = None
    try:
        client = MongoClient(mongo_uri, serverSelectionTimeoutMS=MONGO_SERVER_SELECTION_TIMEOUT_MS)
        collection = client[db_name][collection_name]
        docs = list(collection.find(
            {},
            {name_field: 1, mac_field: 1, "_id": 0},
        ))
    except Exception as e:
        raise TargetingError(f"MongoDB query failed: {e}") from e
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    devices = []
    skipped_missing = 0
    skipped_malformed = 0
    for doc in docs:
        name = doc.get(name_field)
        mac = doc.get(mac_field)
        if not name or not mac:
            skipped_missing += 1
            continue
        mac_norm = str(mac).strip().upper()
        if not MAC_RE.fullmatch(mac_norm):
            skipped_malformed += 1
            print(
                f"[warn] device '{name}' has malformed MAC '{mac}'; skipping",
                file=sys.stderr,
            )
            continue
        devices.append({"name": name, "mac": mac_norm})
    if skipped_missing:
        print(
            f"[warn] skipped {skipped_missing}/{len(docs)} MongoDB document(s) "
            f"missing '{name_field}' or '{mac_field}' field",
            file=sys.stderr,
        )
    if skipped_malformed:
        print(
            f"[warn] skipped {skipped_malformed}/{len(docs)} MongoDB document(s) "
            f"with malformed MAC (expected AA:BB:CC:DD:EE:FF)",
            file=sys.stderr,
        )
    return devices


def resolve_targets(config: dict, all_devices: list) -> dict:
    """
    Resolve config names to Mongo devices and compute the effective MAC set.

    Raises TargetingError when a name in the config has no match, or when
    MongoDB has duplicate names (a data bug we won't paper over).
    """
    mode = config[CONFIG_KEY_MODE]

    by_name = {}
    for device in all_devices:
        if device["name"] in by_name:
            raise TargetingError(
                f"MongoDB has multiple devices named '{device['name']}'"
            )
        by_name[device["name"]] = device

    requested = []
    seen = set()
    unknown = []
    for name in config[CONFIG_KEY_DEVICES]:
        if name in seen:
            continue
        seen.add(name)
        match = by_name.get(name)
        if match is None:
            unknown.append(name)
        else:
            requested.append(match)
    if unknown:
        raise TargetingError(
            f"these names are not in MongoDB: {', '.join(unknown)}"
        )

    all_macs = [d["mac"] for d in all_devices]
    requested_mac_set = {d["mac"] for d in requested}

    if mode == TARGET_MODE_ALL:
        effective_macs = list(all_macs)
    elif mode == TARGET_MODE_INCLUDE:
        effective_macs = [d["mac"] for d in requested]
    else:  # exclude
        effective_macs = [m for m in all_macs if m not in requested_mac_set]

    return {
        "config_mode": mode,
        "all_devices": all_devices,
        "all_macs": all_macs,
        "requested_devices": requested,
        "effective_macs": effective_macs,
    }


def build_manifest_targets(resolved: dict) -> dict:
    """Mirror the config mode in the manifest payload."""
    mode = resolved["config_mode"]
    if mode == TARGET_MODE_ALL:
        return {MANIFEST_KEY_MODE: TARGET_MODE_ALL}

    if mode == TARGET_MODE_EXCLUDE:
        effective_set = set(resolved["effective_macs"])
        exclude_macs = [m for m in resolved["all_macs"] if m not in effective_set]
        return {MANIFEST_KEY_MODE: TARGET_MODE_EXCLUDE, MANIFEST_KEY_MAC: exclude_macs}

    return {MANIFEST_KEY_MODE: TARGET_MODE_INCLUDE, MANIFEST_KEY_MAC: list(resolved["effective_macs"])}


def confirm_deployment(resolved: dict, device_group: str, manifest_targets: dict) -> bool:
    """Print a summary and read 'y' / 'yes' from the terminal."""
    mode = resolved["config_mode"]
    known_count = len(resolved["all_macs"])
    effective_count = len(resolved["effective_macs"])
    manifest_mode = manifest_targets[MANIFEST_KEY_MODE]
    manifest_list_size = len(manifest_targets.get(MANIFEST_KEY_MAC, []))

    print()
    print("OTA deployment plan")
    print("-" * 60)
    print(f"  Device group:    {device_group}  (MQTT topic suffix)")
    print(f"  Known devices:   {known_count} in MongoDB")
    print(f"  Config mode:     {mode}")
    manifest_detail = "" if manifest_mode == TARGET_MODE_ALL else f"  ({manifest_list_size} MAC(s) in list)"
    print(f"  Manifest mode:   {manifest_mode}{manifest_detail}")
    print(f"  Will deploy to:  {effective_count} device(s)")
    print()

    if mode == TARGET_MODE_ALL:
        print("  Every known device is targeted.")
    else:
        label = "Devices to include" if mode == TARGET_MODE_INCLUDE else "Devices to exclude"
        print(f"  {label} (from config):")
        for i, device in enumerate(resolved["requested_devices"], 1):
            print(f"    {i:3}. {device['name']:<30}  {device['mac']}")
    print()

    try:
        answer = input("Proceed with deployment? [y/N]: ").strip().lower()
    except EOFError:
        answer = ""
    return answer in CONFIRM_YES


def write_resolved_file(
    base_dir: Path,
    device_group: str,
    resolved: dict,
    manifest_targets: dict,
    archive_filename: str,
) -> Path:
    """
    Write one `targets.resolved-<group>-<timestamp>.json` per deployment under
    base_dir and return the path. A fresh file every push keeps the full audit
    history on disk; a single rolling file would lose everything before the
    most recent deployment.
    """
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%d-%H%M%SZ")
    path = base_dir / f"targets.resolved-{device_group}-{stamp}.json"
    data = {
        "resolved_at": now.isoformat(),
        "device_group": device_group,
        "config_mode": resolved["config_mode"],
        "known_device_count": len(resolved["all_macs"]),
        "effective_target_count": len(resolved["effective_macs"]),
        "requested_devices": resolved["requested_devices"],
        "effective_macs": resolved["effective_macs"],
        "manifest_targets": manifest_targets,
        "archive_filename": archive_filename,
    }
    base_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")
    return path
