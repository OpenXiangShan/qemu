"""Current-source Kunminghu checkpoint fixtures for a relocatable bundle.
SPDX-License-Identifier: GPL-2.0-or-later
"""
from pathlib import Path
import subprocess

from common import HERE, SOURCE, read_json, run_logged, sha256, write_json

GUEST = HERE / "kmh-checkpoint/guest"


def source_files():
    return [*sorted(GUEST.iterdir()), SOURCE / "contrib/kmh-checkpoint/kmh-zstd-unpack.c"]


def build_fixtures(work, bundle, cases):
    if not any(c["kind"] == "kmh-checkpoint" for c in cases):
        return {}
    before = {str(p.relative_to(SOURCE)): sha256(p) for p in source_files()}
    dest = bundle / "kmh-checkpoint"
    dest.mkdir()
    commands = []

    def run(name, cmd):
        commands.append(list(map(str, cmd)))
        run_logged(cmd, work / "kmh-checkpoint-fixtures-build" / (name + ".log"), timeout=120)

    common = ["riscv64-linux-gnu-gcc", "-static", "-O2", "-Wall", "-Wextra",
              "-Werror", "-Wl,--build-id=none", "-march=rv64gcv", "-mabi=lp64d"]
    cpu_variants = (("cpu-s", []), ("cpu-u", ["SNAP_PRIV=0"]),
                    ("cpu-baseline", ["BASELINE"]), ("reslice", ["SECOND_SLICE"]),
                    ("interval", ["INTERVAL_TRIGGER"]), ("qmp", ["QMP_TRIGGER"]))
    cpu_variants += tuple((name, [define, "QMP_TRIGGER", "BAD_HART=0"])
                          for name, define in (("bad-m", "BAD_M"), ("bad-virt", "BAD_VIRT"),
                                               ("bad-vs-file", "BAD_VS_FILE")))
    dual_variants = tuple((name + "-dual",
                           [*[d for d in defines if not d.startswith("BAD_HART=")],
                            "BAD_HART=1", "HART_MASK=3"])
                          for name, defines in cpu_variants)
    for name, defines in cpu_variants + dual_variants + (("cpu-16", ["HART_MASK=65535"]),):
        run(name, common + ["-nostdlib", "-ffreestanding", "-no-pie", "-T", GUEST / "cpu.ld",
                           *["-D" + d for d in defines], GUEST / "cpu.S", "-o", dest / (name + ".elf")])
    for name, defines in (("blk", []), ("blk-baseline", ["-DBASELINE"]),
                          ("blk-dual", ["-DDUAL"]), ("blk-baseline-dual", ["-DBASELINE", "-DDUAL"])):
        run(name, common + ["-nostdlib", "-ffreestanding", "-fno-builtin", "-fno-stack-protector",
                           "-fno-tree-vectorize", "-msmall-data-limit=0", "-mcmodel=medany",
                           "-T", GUEST / "blk.ld", *defines, GUEST / "blk.S", GUEST / "blk.c",
                           "-o", dest / (name + ".elf")])
        run(name + "-objcopy", ["riscv64-linux-gnu-objcopy", "-O", "binary",
                               dest / (name + ".elf"), dest / (name + ".bin")])
    run("linux-io", common + ["-fno-tree-vectorize", GUEST / "linux-io.c", "-o", dest / "cpt-io"])
    run("linux-io-dual", common + ["-fno-tree-vectorize", "-DCPT_HARTS=2", GUEST / "linux-io.c", "-o", dest / "cpt-io-dual"])
    (dest / "init").write_bytes((GUEST / "init.sh").read_bytes())
    run("unpack", ["cc", "-O2", "-Wall", "-Wextra", "-Werror",
                   SOURCE / "contrib/kmh-checkpoint/kmh-zstd-unpack.c", "-lzstd", "-o", dest / "kmh-zstd-unpack"])
    if before != {str(p.relative_to(SOURCE)): sha256(p) for p in source_files()}:
        raise RuntimeError("Kunminghu fixture sources changed during build")
    metadata = {"source_files": before, "commands": commands,
                "compiler": subprocess.check_output([common[0], "--version"], text=True).splitlines()[0],
                "files": {p.name: sha256(p) for p in dest.iterdir()}}
    write_json(dest / "fixtures.json", metadata)
    return {str(p.relative_to(bundle)): sha256(p) for p in dest.iterdir()}


def verify_fixtures(bundle):
    root = bundle / "kmh-checkpoint"
    metadata = read_json(root / "fixtures.json")
    if metadata["source_files"] != {str(p.relative_to(SOURCE)): sha256(p) for p in source_files()}:
        raise ValueError("Kunminghu checkpoint fixture sources changed")
    for name, digest in metadata["files"].items():
        if Path(name).name != name or sha256(root / name) != digest:
            raise ValueError("Kunminghu checkpoint fixture mismatch: " + name)
