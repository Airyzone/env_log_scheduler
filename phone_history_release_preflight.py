"""Read-only disk/config gate for the exact 2024-08-17 history release.

This is not a producer of deployment authority. A successful file/config
check does NOT establish effective running process flags or authorize a
database write. Runtime/worker drain, web delivery, registry and host resource
verification are separate required gates in the release checklist.
"""
from pathlib import Path
import argparse
import hashlib
import json
import re
from typing import Mapping

from dotenv import dotenv_values

DAY = "2024-08-17"
RESERVED = "PHONE_LOG_HISTORY_RESERVED_DATES"
SCOPE = "PHONE_LOG_REPROCESS_GUARD_DATES"
READ_GUARD = "PHONE_LOG_REPROCESS_GUARD_ENABLED"
COMPACT = "PHONE_LOG_COMPACT_READ_ENABLED"
FILES = {
    "env_a": ("phone_log.py", "phone_api.py", "phone_history_guard.py", "phone_history_stats.py", "manage_env.sh"),
    "env_b": ("phone_log.py", "phone_api.py", "phone_history_guard.py", "phone_history_stats.py", "manage_env.sh"),
    "env_log_scheduler": ("compress_phone_log.py", "prepare_phone_hybrid_queue.py",
                          "phone_history_reprocess_fence.py", "rehearse_phone_history_reprocess.py",
                          "phone_history_release_preflight.py"),
    "envsys": ("index.html", "flutter_bootstrap.js", "startup.js", "main.dart.js"),
}
HEX = re.compile(r"[0-9a-f]{64}\Z")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify_role_settings(role: str, config: Mapping[str, str | None]):
    require(config.get(RESERVED) == DAY, f"{role}: reserved date mismatch")
    if role in ("env_a", "env_b"):
        require(config.get(SCOPE) == DAY, f"{role}: reader scope mismatch")
        for key in (READ_GUARD, COMPACT):
            require((config.get(key) or "").strip().lower() in {"1", "true", "yes", "on"},
                    f"{role}: {key} not enabled")


def file_hash(path: Path):
    require(path.is_file() and not path.is_symlink(), "candidate file missing or non-regular")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_release_files(root: Path, expected):
    require(root.is_dir() and not root.is_symlink(), "invalid release root")
    require(isinstance(expected, dict) and set(expected) == set(FILES), "release role manifest mismatch")
    # First release should pin the same code in both slots. Later A/B
    # releases may pin different, independently accepted compatible hashes;
    # the exact day config is always identical.
    for role, names in FILES.items():
        directory = root / role
        require(directory.is_dir() and not directory.is_symlink(), f"{role}: invalid root")
        checksums = expected[role]
        require(isinstance(checksums, dict) and set(checksums) == set(names),
                f"{role}: incomplete checksum manifest")
        for name in names:
            digest = checksums[name]
            require(isinstance(digest, str) and HEX.fullmatch(digest), f"{role}: invalid checksum")
            require(file_hash(directory / name) == digest, f"{role}: {name} checksum mismatch")
        if role != "envsys":
            config = directory / ".env"
            require(config.is_file() and not config.is_symlink(), f"{role}: missing configuration")
            # Only compare the explicit non-secret contract keys; never print
            # the dotenv mapping, settings, or values from the environment.
            verify_role_settings(role, dotenv_values(config))
    return {"date": DAY, "disk_config_and_artifacts": "pass", "runtime_and_database": "not_verified"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("expected_manifest", type=Path)
    args = parser.parse_args()
    try:
        require(args.expected_manifest.is_file() and not args.expected_manifest.is_symlink()
                and 0 < args.expected_manifest.stat().st_size <= 64 * 1024, "invalid manifest file")
        print(json.dumps(verify_release_files(args.root, json.loads(args.expected_manifest.read_text()))))
    except RuntimeError as exc:
        print(f"History release blocked: {exc}")
        return 2
    except (OSError, ValueError) as exc:
        print(f"History release blocked: {type(exc).__name__}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
