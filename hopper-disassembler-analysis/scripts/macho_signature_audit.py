#!/usr/bin/env python3
"""Audit nested Mach-O signatures, entitlements, constraints, and signing order."""

import argparse
import hashlib
import json
import plistlib
import struct
import subprocess
from pathlib import Path

from inspect_macho_targets import inspect_path, redact_tree
from macho_address_map import parse_file

SLOT_NAMES = {
    0: "code-directory",
    2: "requirements",
    5: "entitlements",
    7: "DER-entitlements",
    8: "launch-self",
    9: "launch-parent",
    10: "launch-responsible",
    11: "library-constraint",
    0x10000: "CMS",
}


def command(*arguments: str):
    result = subprocess.run(arguments, capture_output=True, text=True, timeout=30)
    return result.returncode, result.stdout, result.stderr


def signing_target(executable: Path, root: Path) -> Path:
    for parent in executable.parents:
        if parent.suffix in (".app", ".bundle", ".xpc", ".appex", ".framework"):
            info_path = parent / "Contents/Info.plist"
            if info_path.is_file():
                info = plistlib.loads(info_path.read_bytes())
                main = parent / "Contents/MacOS" / info.get("CFBundleExecutable", "")
                if main == executable:
                    return parent
            elif parent.suffix == ".framework" and executable.name == parent.stem:
                return parent
        if parent == root:
            break
    return executable


def signature_slots(path: Path):
    data = path.read_bytes()
    _, slices = parse_file(path)
    result = []
    for sl in slices:
        slots = []
        signature = sl.code_signature
        if signature:
            start = signature["absolute_dataoff"]
            magic, length, count = struct.unpack_from(">III", data, start)
            if magic != 0xFADE0CC0 or length > signature["datasize"] or 12 + count * 8 > length:
                raise ValueError(f"invalid signature SuperBlob in {path.name}")
            for index in range(count):
                kind, offset = struct.unpack_from(">II", data, start + 12 + index * 8)
                if offset + 8 > length:
                    raise ValueError("signature slot exceeds SuperBlob")
                _, size = struct.unpack_from(">II", data, start + offset)
                if offset + size > length:
                    raise ValueError("signature blob exceeds SuperBlob")
                slots.append(
                    {"slot": hex(kind), "name": SLOT_NAMES.get(kind, "other"), "size": size}
                )
        result.append({"architecture": sl.arch, "slots": slots})
    return result


def audit(path: Path, verify: bool = False):
    root = path.expanduser().resolve()
    info_path = root / "Contents/Info.plist"
    info = plistlib.loads(info_path.read_bytes()) if info_path.is_file() else {}
    inventory = inspect_path(root, include_deps=False, max_files=20000)
    if inventory.warnings:
        raise ValueError("incomplete inventory: " + "; ".join(inventory.warnings))
    entries = []
    for target in inventory.targets:
        executable = Path(target.path)
        container = signing_target(executable, root)
        _, _, metadata = command("/usr/bin/codesign", "--display", "--verbose=4", str(container))
        _, stdout, _ = command(
            "/usr/bin/codesign", "--display", "--entitlements", "-", str(container)
        )
        xml = stdout.find("<?xml")
        entitlements = plistlib.loads(stdout[xml:].encode()) if xml >= 0 else {}
        _, requirements, _ = command("/usr/bin/codesign", "--display", "-r-", str(container))
        fields = {}
        for line in metadata.splitlines():
            if line.startswith(("Identifier=", "TeamIdentifier=", "CDHash=", "Signature=")):
                key, value = line.split("=", 1)
                fields[key] = value
        entry = {
            "executable": str(executable.relative_to(root)) if root.is_dir() else executable.name,
            "signing_target": str(container.relative_to(root)) if root.is_dir() else container.name,
            "role": target.role,
            "sha256": hashlib.sha256(executable.read_bytes()).hexdigest(),
            "identity": fields,
            "entitlements": entitlements,
            "requirements": requirements.strip(),
            "slices": signature_slots(executable),
        }
        if verify:
            code, _, error = command("/usr/bin/codesign", "--verify", "--strict", str(container))
            entry["verification"] = {"passed": code == 0, "diagnostic": error.strip()}
        entries.append(entry)
    resources = []
    if root.is_dir():
        for resource in sorted(root.rglob("*.coderequirement")):
            try:
                content = plistlib.loads(resource.read_bytes())
            except plistlib.InvalidFileException:
                content = {"format": "not a plist"}
            resources.append({"path": str(resource.relative_to(root)), "content": content})
    targets = {entry["signing_target"] for entry in entries}
    return {
        "bundle_identifier": inventory.bundle_identifier,
        "bundle_version": inventory.bundle_version,
        "bundle_build": str(info.get("CFBundleVersion", "")),
        "executables": entries,
        "inside_out_signing_order": sorted(targets, key=lambda s: (-len(Path(s).parts), s)),
        "requirement_resources": resources,
        "provisioning_profiles": (
            [str(p.relative_to(root)) for p in sorted(root.rglob("*.provisionprofile"))]
            if root.is_dir()
            else []
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    try:
        report = redact_tree(audit(args.target, args.verify))
        serialized = json.dumps(report, indent=2) + "\n"
        if args.output:
            args.output.write_text(serialized)
            print(
                json.dumps({"executables": len(report["executables"]), "output": str(args.output)})
            )
        else:
            print(serialized, end="")
        if args.verify and any(not e["verification"]["passed"] for e in report["executables"]):
            parser.exit(1, "one or more signature verifications failed; inspect the report\n")
    except (ValueError, OSError, subprocess.TimeoutExpired) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
