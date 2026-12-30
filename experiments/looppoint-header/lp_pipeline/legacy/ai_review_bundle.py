#!/usr/bin/env python3
"""Create a read-only, hash-bound input bundle for an external AI reviewer.

This module does not call an AI service and does not generate or mutate maps.
"""
import argparse
import hashlib
import json
from pathlib import Path


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build_ai_review_bundle(static_path, dynamic_path, final_path, *, extra_paths=None):
    paths = {"static": Path(static_path), "dynamic": Path(dynamic_path),
             "final": Path(final_path)}
    for name, path in (extra_paths or {}).items():
        if name in paths:
            raise ValueError(f"duplicate AI review input name: {name}")
        paths[name] = Path(path)
    inputs = {}
    binary_hashes = set()
    for name, path in sorted(paths.items()):
        if not path.is_file():
            raise FileNotFoundError(path)
        try:
            text = path.read_text()
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                try:
                    value = [json.loads(line) for line in text.splitlines() if line.strip()]
                except json.JSONDecodeError:
                    value = None
        except UnicodeDecodeError as exc:
            raise ValueError(f"AI review input must be UTF-8: {path}") from exc
        if value is None:
            inputs[name] = {"path": str(path.resolve()), "sha256": sha256(path),
                            "binary_sha256": None, "format": "text",
                            "line_count": len(text.splitlines())}
            continue
        if isinstance(value, dict):
            identity = value.get("binary_sha256")
            top_level_keys = sorted(value)
        elif isinstance(value, list) and all(isinstance(row, dict) for row in value):
            identity = next((row.get("binary_sha256") for row in value
                             if row.get("binary_sha256") is not None), None)
            top_level_keys = sorted({key for row in value for key in row})
        else:
            raise ValueError(f"AI review input root must be JSON object or JSONL objects: {path}")
        if identity is not None:
            binary_hashes.add(identity)
        inputs[name] = {"path": str(path.resolve()), "sha256": sha256(path),
                        "binary_sha256": identity, "top_level_keys": top_level_keys,
                        "record_count": len(value) if isinstance(value, list) else 1,
                        "format": "jsonl" if isinstance(value, list) else "json"}
    if len(binary_hashes) > 1:
        raise ValueError("AI review inputs contain mismatched ELF hashes")
    return {"schema_version": 1, "review_mode": "READ_ONLY",
            "map_generation_allowed": False,
            "binary_sha256": next(iter(binary_hashes), None),
            "inputs": inputs,
            "review_checks": [
                "input hash/ELF identity consistency",
                "static evidence references and candidate completeness",
                "dynamic coverage, conflicts, and unresolved candidates",
                "final FILTER ranges have upstream evidence and do not cross KEEP gaps",
                "region category counts reconcile with FILTER/KEEP totals",
            ],
            "instruction": "Report findings with evidence file and record IDs. Do not edit, regenerate, or recommend silent map changes."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--static", type=Path, required=True)
    parser.add_argument("--dynamic", type=Path, required=True)
    parser.add_argument("--final", type=Path, required=True)
    parser.add_argument("--extra", action="append", default=[], metavar="NAME=PATH")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    extras = {}
    for value in args.extra:
        if "=" not in value:
            parser.error("--extra must be NAME=PATH")
        name, path = value.split("=", 1)
        if not name or name in extras:
            parser.error("--extra names must be nonempty and unique")
        extras[name] = Path(path)
    bundle = build_ai_review_bundle(args.static, args.dynamic, args.final,
                                    extra_paths=extras)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"review_mode": bundle["review_mode"],
                      "inputs": len(bundle["inputs"]),
                      "binary_sha256": bundle["binary_sha256"]}, indent=2))


if __name__ == "__main__":
    main()
