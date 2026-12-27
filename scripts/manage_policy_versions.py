from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml


ROOT = Path(__file__).resolve().parents[1] / "policies"
LOCK_FILE = "version_locks.json"


def _read_registry(root: Path) -> dict[str, Any]:
    payload = yaml.safe_load((root / "registry.yaml").read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict) or not isinstance(payload.get("versions"), list):
        raise ValueError("registry.yaml must contain a versions list")
    return payload


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _version_files(root: Path, entry: dict[str, Any]) -> list[Path]:
    folder = root / str(entry["plan"]) / str(entry["version"])
    rules_path = folder / "rules.yaml"
    clauses_path = folder / "clauses.json"
    rules = yaml.safe_load(rules_path.read_text(encoding="utf-8")) or {}
    wording = folder / str(rules.get("wording_pdf") or "")
    if not rules_path.is_file() or not clauses_path.is_file() or not wording.is_file():
        raise ValueError(f"{entry['plan']}/{entry['version']} requires rules.yaml, clauses.json, and its wording_pdf")
    return [rules_path, clauses_path, wording]


def check_registry(root: Path = ROOT) -> list[str]:
    errors: list[str] = []
    registry = _read_registry(root)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in registry["versions"]:
        grouped.setdefault(str(entry.get("plan") or ""), []).append(entry)
    for plan, entries in grouped.items():
        parsed: list[tuple[date | None, date | None, str]] = []
        seen_versions: set[str] = set()
        for entry in entries:
            version = str(entry.get("version") or "")
            if not re.fullmatch(r"v\d+", version):
                errors.append(f"INVALID_VERSION:{plan}/{version}")
            if version in seen_versions:
                errors.append(f"DUPLICATE_VERSION:{plan}/{version}")
            seen_versions.add(version)
            start_raw, end_raw = entry.get("effective_from"), entry.get("effective_to")
            try:
                start = date.fromisoformat(str(start_raw)) if start_raw else None
                end = date.fromisoformat(str(end_raw)) if end_raw else None
            except ValueError:
                errors.append(f"INVALID_EFFECTIVE_DATE:{plan}/{version}")
                continue
            if start and end and end < start:
                errors.append(f"INVALID_DATE_RANGE:{plan}/{version}")
            parsed.append((start, end, version))
            try:
                _version_files(root, entry)
            except (OSError, ValueError, KeyError) as exc:
                errors.append(f"VERSION_FILES_INVALID:{plan}/{version}:{type(exc).__name__}")
        parsed.sort(key=lambda item: item[0] or date.min)
        for prior, current in zip(parsed, parsed[1:]):
            prior_end, current_start = prior[1], current[0]
            if prior_end is None or current_start is None or current_start <= prior_end:
                errors.append(f"DATE_OVERLAP:{plan}:{prior[2]}:{current[2]}")
            elif current_start != prior_end + timedelta(days=1):
                errors.append(f"DATE_GAP:{plan}:{prior[2]}:{current[2]}")
        if parsed and parsed[-1][1] is not None:
            errors.append(f"LATEST_VERSION_NOT_OPEN:{plan}/{parsed[-1][2]}")

    lock_path = root / LOCK_FILE
    locks = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.is_file() else {}
    locked = locks.get("files", {}) if isinstance(locks, dict) else {}
    entries_by_key = {(str(e.get("plan")), str(e.get("version"))): e for e in registry["versions"]}
    for key, entry in entries_by_key.items():
        try:
            paths = _version_files(root, entry)
        except (OSError, ValueError, KeyError):
            continue
        for path in paths:
            relative = path.relative_to(root).as_posix()
            expected = locked.get(relative)
            if expected is None:
                errors.append(f"UNLOCKED_VERSION_FILE:{relative}")
            elif expected != _sha256(path):
                errors.append(f"RELEASED_VERSION_EDITED:{relative}")
    for relative in locked:
        path = root / relative
        if not path.is_file():
            errors.append(f"LOCKED_FILE_MISSING:{relative}")
    return errors


def lock_versions(root: Path = ROOT) -> list[str]:
    registry = _read_registry(root)
    lock_path = root / LOCK_FILE
    existing = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.is_file() else {"schema_version": 1, "files": {}}
    files = existing.setdefault("files", {})
    errors: list[str] = []
    for entry in registry["versions"]:
        for path in _version_files(root, entry):
            relative = path.relative_to(root).as_posix()
            current = _sha256(path)
            if relative in files and files[relative] != current:
                errors.append(f"RELEASED_VERSION_EDITED:{relative}")
            elif relative not in files:
                files[relative] = current
    if errors:
        return errors
    lock_path.write_text(json.dumps(existing, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return []


def create_next_version(plan: str, effective_from: str, root: Path = ROOT) -> str:
    effective_date = date.fromisoformat(effective_from)
    registry = _read_registry(root)
    entries = [entry for entry in registry["versions"] if str(entry.get("plan")) == plan]
    if not entries:
        raise ValueError(f"unknown plan: {plan}")
    entries.sort(key=lambda item: date.fromisoformat(str(item["effective_from"])) if item.get("effective_from") else date.min)
    latest = entries[-1]
    latest_start = date.fromisoformat(str(latest["effective_from"])) if latest.get("effective_from") else date.min
    if effective_date <= latest_start:
        raise ValueError("new effective date must be after the latest version start")
    new_version_number = max(int(re.fullmatch(r"v(\d+)", str(entry["version"])).group(1)) for entry in entries) + 1
    new_version = f"v{new_version_number}"
    source_dir = root / plan / str(latest["version"])
    target_dir = root / plan / new_version
    if target_dir.exists():
        raise ValueError(f"target already exists: {plan}/{new_version}")
    shutil.copytree(source_dir, target_dir)
    rules_path = target_dir / "rules.yaml"
    rules = yaml.safe_load(rules_path.read_text(encoding="utf-8")) or {}
    rules["version"] = new_version
    rules["wording_pdf"] = str(rules.get("wording_pdf") or "wording.pdf")
    rules_path.write_text(yaml.safe_dump(rules, sort_keys=False, allow_unicode=True), encoding="utf-8")
    latest["effective_to"] = (effective_date - timedelta(days=1)).isoformat()
    registry["versions"].append({
        "plan": plan,
        "version": new_version,
        "effective_from": effective_date.isoformat(),
        "effective_to": None,
    })
    registry_path = root / "registry.yaml"
    registry_path.write_text(yaml.safe_dump(registry, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return new_version


def main() -> int:
    parser = argparse.ArgumentParser(description="Check, lock, and create dated policy versions.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="verify version file hashes and registry date continuity")
    commands.add_parser("lock", help="hash and lock any new, reviewed versions")
    create = commands.add_parser("create", help="copy the latest version to a new dated draft")
    create.add_argument("plan", choices=("smart", "family", "senior"))
    create.add_argument("--effective-from", required=True)
    args = parser.parse_args()
    if args.command == "create":
        print(f"Created {args.plan}/{create_next_version(args.plan, args.effective_from)}; edit rules/clauses and wording, then run lock and check.")
        return 0
    if args.command == "lock":
        errors = lock_versions()
    else:
        errors = check_registry()
    if errors:
        for error in errors:
            print(error)
        return 1
    print("Policy version checks passed." if args.command == "check" else "Policy files locked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
