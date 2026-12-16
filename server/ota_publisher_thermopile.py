#!/usr/bin/env python3
import os
import sys
import tarfile
import tempfile
import time
import json
import hashlib
import uuid
from fnmatch import fnmatch
from pathlib import Path

import paho.mqtt.client as paho
from dotenv import dotenv_values

from app_env_source import APP_ENV_ARCHIVE_NAME, APP_ENV_SOURCE_PATH, validate_app_env_source
from device_targeting import (
    MONGO_FIELD_MAC_DEFAULT,
    MONGO_FIELD_NAME_DEFAULT,
    TargetingError,
    build_manifest_targets,
    confirm_deployment,
    fetch_devices,
    load_targets_config,
    resolve_targets,
    write_resolved_file,
)
from ack_capture import DeploymentAckCollector, DEFAULT_ACK_WAIT_SECONDS

# =========================
# Env loader
# =========================
SERVER_DIR = Path(__file__).resolve().parent
PUBLISHER_ENV_PATH = SERVER_DIR / "publisher.env"
TARGETS_CONFIG_PATH = SERVER_DIR / "targets.config.json"
# write_resolved_file writes targets.resolved-<group>-<timestamp>.json into
# this directory, one file per deployment, so the audit history is preserved.
# The path is resolved from SERVER_DIR so the publisher works no matter where
# it is run from.
TARGETS_RESOLVED_DIR = SERVER_DIR / "targets_resolved"

REQUIRED_ENV_KEYS = (
    "REPO_PATHS", "DEVICE_GROUP",
    "MQTT_BROKER", "MQTT_PORT", "MQTT_USERNAME", "MQTT_PASSWORD", "MQTT_BASE_TOPIC",
    "MONGO_URI", "MONGO_DB", "MONGO_COLLECTION",
)


def _load_publisher_env(env_path: Path) -> dict:
    if not env_path.is_file():
        print(f"[error] Env file missing: {env_path}", file=sys.stderr)
        sys.exit(1)
    values = dotenv_values(env_path)
    missing = [key for key in REQUIRED_ENV_KEYS if not values.get(key)]
    if missing:
        print(f"[error] Missing keys in {env_path}: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)
    return values


def _env_bool(values: dict, key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


_ENV = _load_publisher_env(PUBLISHER_ENV_PATH)

# =========================
# Configuration
# =========================
REPO_PATHS = [p.strip() for p in _ENV["REPO_PATHS"].split(",") if p.strip()]  # local repo path(s)

# What to include in the tar. By default, whole repo (excluding .git).
# You can restrict to specific subfolders or file patterns if you like.
INCLUDE_PATHS = []  # e.g., ["src", "scripts", "requirements.txt"]

# Never shipped from the repo folder: device-owned or local-only files. Each
# device keeps its own app.env, logs and database; this stops the laptop's
# copies from leaving the laptop. The bundle's app.env comes from
# APP_ENV_SOURCE_PATH instead (see app_env_source.py).
# Do not update THERMAL_SENSOR through OTA: each device's sensor is set at
# device setup, and the bundle's app.env must not contain it.
EXCLUDED_DIR_NAMES = frozenset({".git", "logs", "__pycache__"})
EXCLUDED_FILE_PATTERNS = (
    ".env",
    "app.env",
    "*.db", "*.db-wal", "*.db-shm", "*.db-journal",
    "*.pkl",
    "*.pyc",
)

ARCHIVE_BASENAME = _ENV.get("ARCHIVE_BASENAME") or "repo_bundle"

MQTT_BROKER = _ENV["MQTT_BROKER"]
MQTT_PORT = int(_ENV["MQTT_PORT"])
MQTT_USERNAME = _ENV["MQTT_USERNAME"]
MQTT_PASSWORD = _ENV["MQTT_PASSWORD"]
MQTT_BASE_TOPIC = _ENV["MQTT_BASE_TOPIC"]

MONGO_URI = _ENV["MONGO_URI"]
MONGO_DB = _ENV["MONGO_DB"]
MONGO_COLLECTION = _ENV["MONGO_COLLECTION"]
MONGO_NAME_FIELD = _ENV.get("MONGO_NAME_FIELD") or MONGO_FIELD_NAME_DEFAULT
MONGO_MAC_FIELD = _ENV.get("MONGO_MAC_FIELD") or MONGO_FIELD_MAC_DEFAULT

# Chunking (many brokers default-limit payloads; 256–512 KB is usually safe)
CHUNK_SIZE = int(_ENV.get("CHUNK_SIZE") or 256 * 1024)  # 256 KB
QOS = int(_ENV.get("QOS") or 1)                  # 0, 1 or 2; use 1 for at-least-once
RETAIN_MANIFEST = _env_bool(_ENV, "RETAIN_MANIFEST", False)  # typically False for updates

ACK_WAIT_SECONDS = int(_ENV.get("ACK_WAIT_SECONDS") or DEFAULT_ACK_WAIT_SECONDS)
REPORTS_DIR = SERVER_DIR / "reports"

# =========================
# Helpers
# =========================
def make_tar_gz(source_dir: Path, include_paths, out_dir: Path, base_name: str, app_env_source: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    archive_name = f"{base_name}-{timestamp}.tar.gz"
    archive_path = out_dir / archive_name

    def should_include(p: Path) -> bool:
        # Exclude device-owned/local-only files and the output archive itself.
        # Check only the path inside the repo, so a parent folder named e.g.
        # "logs" on the laptop doesn't exclude everything.
        relative_parts = p.relative_to(source_dir).parts
        if any(part in EXCLUDED_DIR_NAMES for part in relative_parts[:-1]):
            return False
        if any(fnmatch(p.name, pattern) for pattern in EXCLUDED_FILE_PATTERNS):
            return False
        if archive_path.exists() and p.exists() and archive_path.samefile(p):
            return False
        return True

    with tarfile.open(archive_path, "w:gz") as tar:
        if include_paths:
            for inc in include_paths:
                src = (source_dir / inc).resolve()
                if not src.exists():
                    print(f"[warn] include path missing: {src}", file=sys.stderr)
                    continue
                if src.is_dir():
                    for root, dirs, files in os.walk(src):
                        root_path = Path(root)
                        # Skip excluded dirs (.git, logs, __pycache__)
                        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIR_NAMES]
                        for f in files:
                            fp = root_path / f
                            if should_include(fp):
                                tar.add(fp, arcname=str(fp.relative_to(source_dir)))
                else:
                    if should_include(src):
                        tar.add(src, arcname=str(src.relative_to(source_dir)))
        else:
            # Add the entire repo, minus the excluded dirs and files
            for root, dirs, files in os.walk(source_dir):
                root_path = Path(root)
                dirs[:] = [d for d in dirs if d not in EXCLUDED_DIR_NAMES]
                for f in files:
                    fp = root_path / f
                    if should_include(fp):
                        tar.add(fp, arcname=str(fp.relative_to(source_dir)))

        tar.add(app_env_source, arcname=APP_ENV_ARCHIVE_NAME)

    return archive_path

def sha256_of_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1_048_576), b""):  # 1 MB read chunks
            h.update(chunk)
    return h.hexdigest()

# =========================
# MQTT send utility
# =========================
def send_archive_over_mqtt(archive_path: Path, base_topic: str, broker: str, port: int,
                           username=None, password=None, qos=1, retain_manifest=False, chunk_size=256*1024,
                           manifest_targets=None, expected_targets=None,
                           ack_wait_seconds=DEFAULT_ACK_WAIT_SECONDS,
                           reports_dir=None, group="thermopile"):
    client = paho.Client(client_id="", userdata=None, protocol=paho.MQTTv5)
    client.tls_set(cert_reqs=paho.ssl.CERT_NONE)  # disable CA check (since you're using self-signed)
    client.tls_insecure_set(True)
    if username and password:
        client.username_pw_set(username, password)

    try:
        # Synchronous connect/publish is fine for a one-shot script
        client.connect(broker, port, keepalive=60)
        client.loop_start()

        with archive_path.open("rb") as f:
            data = f.read()

        total_size = len(data)
        total_chunks = (total_size + chunk_size - 1) // chunk_size
        file_hash = hashlib.sha256(data).hexdigest()

        session_id = str(uuid.uuid4())
        topic_prefix = f"{base_topic}/{session_id}"

        collector = DeploymentAckCollector(
            group=group,
            session_id=session_id,
            expected_targets=expected_targets,
            reports_dir=reports_dir,
            wait_seconds=ack_wait_seconds,
        )
        collector.attach(client)

        manifest = {
            "type": "manifest",
            "session_id": session_id,
            "filename": archive_path.name,
            "size_bytes": total_size,
            "sha256": file_hash,
            "chunk_size": chunk_size,
            "total_chunks": total_chunks,
            "created_at": int(time.time()),
            "targets": manifest_targets or {"mode": "all"},
        }

        # Publish manifest first
        info = client.publish(f"{topic_prefix}/manifest", json.dumps(manifest), qos=qos, retain=retain_manifest)
        info.wait_for_publish()

        # Publish each chunk
        for i in range(total_chunks):
            start = i * chunk_size
            end = min(start + chunk_size, total_size)
            payload = data[start:end]
            # Add a tiny header so the receiver can verify order/size easily
            chunk_msg = {
                "type": "chunk",
                "index": i,
                "total": total_chunks,
            }
            # We'll publish a small JSON header to /chunks/meta and raw bytes to /chunks/data
            client.publish(f"{topic_prefix}/chunks/meta/{i}", json.dumps(chunk_msg), qos=qos)
            info = client.publish(f"{topic_prefix}/chunks/data/{i}", payload, qos=qos)
            info.wait_for_publish()

        # Publish a completion message
        complete = {"type": "complete", "session_id": session_id, "sha256": file_hash}
        info = client.publish(f"{topic_prefix}/complete", json.dumps(complete), qos=qos)
        info.wait_for_publish()

        print(f"[info] Waiting up to {ack_wait_seconds}s for device acks ...")
        ack_summary = collector.wait()
        collector.print_summary()
        report_path = collector.write_xlsx()
        print(f"[info] Ack report: {report_path}  ({ack_summary})")

        return {
            "session_id": session_id,
            "topic_prefix": topic_prefix,
            "sha256": file_hash,
            "total_chunks": total_chunks,
            "size_bytes": total_size,
            "ack_summary": ack_summary,
            "ack_report": str(report_path),
        }
    finally:
        client.loop_stop()
        client.disconnect()

# =========================
# Main flow
# =========================
def main():
    device_group = _ENV["DEVICE_GROUP"]

    # Resolve the target device set and confirm before touching anything else.
    # If the user declines (or the config is bad), the publisher exits before
    # the archive is built or MQTT is contacted.
    try:
        targets_config = load_targets_config(TARGETS_CONFIG_PATH)
        all_devices = fetch_devices(MONGO_URI, MONGO_DB, MONGO_COLLECTION, MONGO_NAME_FIELD, MONGO_MAC_FIELD)
        if not all_devices:
            print(f"[error] MongoDB collection '{MONGO_COLLECTION}' has no devices", file=sys.stderr)
            sys.exit(2)
        resolved = resolve_targets(targets_config, all_devices)
    except TargetingError as e:
        print(f"[error] {e}", file=sys.stderr)
        sys.exit(2)

    manifest_targets = build_manifest_targets(resolved)

    if not resolved["effective_macs"]:
        print("[error] Target set is empty, nothing to deploy to.", file=sys.stderr)
        sys.exit(2)

    if not confirm_deployment(resolved, device_group, manifest_targets):
        print("[info] Deployment cancelled.")
        sys.exit(0)

    # Validate every repo path up front. Otherwise a bad path mid-list would
    # halt the publish after earlier repos had already gone out.
    resolved_repos = [Path(p).resolve() for p in REPO_PATHS]
    missing = [repo for repo in resolved_repos if not repo.exists()]
    if missing:
        for repo in missing:
            print(f"[error] REPO_PATH does not exist: {repo}", file=sys.stderr)
        sys.exit(1)

    for repo in resolved_repos:
        try:
            app_env_source = validate_app_env_source(APP_ENV_SOURCE_PATH)

            with tempfile.TemporaryDirectory(prefix="repo_bundle_") as tmp:
                out_dir = Path(tmp)
                archive_path = make_tar_gz(repo, INCLUDE_PATHS, out_dir, f"{ARCHIVE_BASENAME}-{device_group}", app_env_source)
                print(f"[info] Archive created: {archive_path} ({archive_path.stat().st_size} bytes)")

                file_hash = sha256_of_file(archive_path)
                print(f"[info] SHA256: {file_hash}")

                # The ack summary buckets must match effective_macs — the
                # devices the manifest actually targets. Map each effective MAC
                # to its sensor name from Mongo where available.
                name_by_mac = {d["mac"]: d["name"] for d in resolved["all_devices"]}
                expected_targets = [
                    {"name": name_by_mac.get(mac, mac), "mac": mac}
                    for mac in resolved["effective_macs"]
                ]

                print(f"[info] Sending over MQTT to {MQTT_BROKER}:{MQTT_PORT} topic '{MQTT_BASE_TOPIC}/{device_group}' ...")
                result = send_archive_over_mqtt(
                    archive_path=archive_path,
                    base_topic=MQTT_BASE_TOPIC + f"/{device_group}",
                    broker=MQTT_BROKER,
                    port=MQTT_PORT,
                    username=MQTT_USERNAME,
                    password=MQTT_PASSWORD,
                    qos=QOS,
                    retain_manifest=RETAIN_MANIFEST,
                    chunk_size=CHUNK_SIZE,
                    manifest_targets=manifest_targets,
                    expected_targets=expected_targets,
                    ack_wait_seconds=ACK_WAIT_SECONDS,
                    reports_dir=REPORTS_DIR,
                    group=f"thermopile-{device_group}",
                )

                # Audit record is written only after the publish succeeds, so
                # each targets.resolved-*.json reflects what was actually sent.
                resolved_path = write_resolved_file(
                    TARGETS_RESOLVED_DIR, device_group, resolved, manifest_targets, archive_path.name,
                )
                print(f"[info] Target audit written to {resolved_path}")

                print("[info] MQTT send complete.")
                print(json.dumps(result, indent=2))

        except Exception as e:
            print(f"[error] {e}", file=sys.stderr)
            sys.exit(2)

if __name__ == "__main__":
    main()
