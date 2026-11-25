<!--
SPDX-License-Identifier: GPL-2.0-or-later
-->
# Host parser unit tests

Run from the QEMU source root with Python and the dependencies from
`contrib/appcov/requirements.txt` installed:

```sh
python3 -m unittest discover -s contrib/appcov/tests -p test_appcov.py -v
```

The Makefile provides the same test command:

```sh
make -C contrib/appcov PYTHON=python3 test
```

The tests construct their own temporary indexes and bitmaps. The two ELF
checks compile tiny C programs using `riscv64-linux-gnu-gcc`, `objcopy` and
`objdump` from PATH; they are skipped when the checked tools are unavailable.
They do not boot QEMU, require guest images or SPEC inputs, or read another
source repository. Inspect skipped tests before treating a run as complete.

Coverage includes RISC-V branch decoding, bitmap access, empty metrics,
index/result identity, truncated or corrupted results, complete-run unions,
DWARF 4/5, separate debug identity and rejection of kernel-half ELF addresses.
