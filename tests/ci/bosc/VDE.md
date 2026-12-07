# Rootless VDE networking on one or two hosts

`virtio-net-vde-two-hosts` is an MR case owned by KMH. It starts one
`xiangshan-kunminghu` guest on the CI host and one on the other member of
the 172.19.20.31/172.19.20.32 pair. Both hosts must see the same absolute NFS paths.
The executable, fixed inputs, generated initramfs and logs are shared;
the case does not copy them between hosts.

`virtio-net-vde-local` is a separate MR case. It starts two QEMUs on the
current host, both attached to the same switch, with one shared slirp gateway.
It needs no SSH or peer server. Both cases belong to `virtio-net-vde` and use
the same build profile and fixed inputs.

The independent `vde` profile enables my-virtio and disables native QEMU
VDE/slirp and unneeded audio backends. `--audio-drv-list=` alone controls
defaults and does not prevent linking libraries such as `libsndio`; explicit
feature disables keep the bundle usable on both hosts. It produces
`bundle-vde/`; normal system builds still disable
my-virtio. The case reuses locked `iommu_kernel`, a network-enabled BusyBox
and its loader/libraries from locked `vde_guest_initrd`, OpenSBI from the bundle,
a generated DTB and a test `/init`. No guest rebuild, disk or login is needed.

## Prepare the hosts once

Use a non-root account with noninteractive SSH in both directions between 31
and 32. Keys or an
authenticated agent/ControlMaster provide authentication; no password belongs
in the case or logs. Both hosts need compatible Linux x86_64 runtimes and
`python3`. The controller also needs `ssh`, `nm` and `readelf`.

On Ubuntu 24.04 amd64, prepare the external tools without root on shared home:

```sh
mkdir -p "$HOME/.local/share/my-virtio-vde-runtime/packages"
mkdir -p "$HOME/.local/share/my-virtio-vde-runtime/runtime"
cd "$HOME/.local/share/my-virtio-vde-runtime/packages"
apt download vde-switch vdeplug libvdeplug2t64 libexecs1 libvdeplug-slirp libvdeslirp0 libslirp0
for package in ./*.deb; do
    dpkg-deb -x "$package" "$HOME/.local/share/my-virtio-vde-runtime/runtime"
done
ssh -T -o BatchMode=yes guoyaxing@172.19.20.32 hostname
ssh -T -o BatchMode=yes guoyaxing@172.19.20.31 hostname
```

`BOSC_CI_VDE_RUNTIME` overrides the default
`~/.local/share/my-virtio-vde-runtime/runtime/usr`. Both hosts must see that
path with `bin/vde_switch`, `bin/vde_plug`, the slirp plugin under
`lib/x86_64-linux-gnu/vdeplug/`, and their dependencies. These are host tools,
like the compiler; CI does not install system packages.

## Run and acceptance

From the shared QEMU checkout on either 31 or 32, run both cases:

```sh
python3 tests/ci/bosc/ci.py all --group virtio-net-vde --jobs 8 \
    --cache-dir "$HOME/ci-bosc/cache/assets"
```

To run just one topology, replace `--group virtio-net-vde` with
`--case virtio-net-vde-local` or `--case virtio-net-vde-two-hosts`.

Standard JF variables or `--assets-dir` / `--asset` apply to the locked
inputs; `--dependencies-dir` applies to native build dependencies.
`BOSC_CI_VDE_PEER=auto` is the default in Python and GitLab: the controller's
resolved IPv4 address selects 31 -> `guoyaxing@172.19.20.32` or
32 -> `guoyaxing@172.19.20.31`. An unknown/ambiguous controller fails with an
explicit override instruction. Setting `BOSC_CI_VDE_PEER=user@host` still
selects an explicit peer; it must be a different host. The local case ignores
this variable. Missing SSH/shared files/runtime, or using the same host twice
in the cross-host case, fails rather than skipping.

The userland archive is published at the immutable `jf_path` in
`images.lock.json`. With the standard JF authentication variables, CI downloads
and verifies it on a cache miss. The shared 31/32 cache is an optional shortcut:
`~/ci-bosc/cache/assets/77d00f6a24c1592df2373f6a083be981015ccd32e089e53917eff5b9b6ec7c2d/net-userland.cpio`.
For offline use, supply the unchanged 3,300,352-byte file with
`--asset vde_guest_initrd=/absolute/path/net-userland.cpio`. Its publication,
source limits and hashes are in [ASSETS.md](ASSETS.md); the older checkpoint
BusyBox omits the networking applets and cannot replace it.

To recreate that exact minimal input from the recorded original archive:

```sh
python3 tests/ci/bosc/vde_initrd.py \
    /nfs/home/guoyaxing/my-workspace/rootfs-net.cpio /absolute/output/net-userland.cpio
```

The helper verifies the original archive and resulting input against the
lock. Only BusyBox and its three required RV64 libraries are retained;
no account files, guest passwords or other rootfs configuration are copied.

The seven required checks are:

1. Cross-host: distinct boot IDs, non-root UIDs, a shared random witness and
   identical QEMU hashes prove two hosts using the same shared inputs.
   Local: one non-root host and the same switch path for both EPs; no SSH link.
   Check IDs are `distinct-hosts-shared-inputs` and `local-host-shared-switch`.
2. Real slirp DHCP assigns both guests the expected IPv4/router and unique MAC.
3. Three 1472-byte ICMP payloads pass in both directions across the SSH
   Ethernet link or local shared switch, before and after endpoint recreation.
4. Both guests fetch a nonce from HTTP on the peer physical host (cross-host)
   or current physical host (local) via slirp.
   The server independently records all four checks. This proves outbound
   host TCP sockets without a public website dependency; it does not claim
   public ICMP or public DNS acceptance.
5. QEMU B exits and starts again with its same MAC and DHCP lease.
   Switch, gateway, HTTP fixture and any link PIDs stay fixed while both
   directions work again.
6. The QEMU ELF contains VDE client symbols and has no libvdeplug dependency.
   QEMU starts with `LD_LIBRARY_PATH`, `VDEPLUGIN_PATH` and `LD_PRELOAD`
   removed; only external tools get the private library paths.
7. All owned local/remote children stop and the network runtime is removed.

Sockets/state live under `~/.my-virtio-net/ci-<random-id>/a/` and `.../b/`.
Distinct node directories remain necessary on shared NFS: hosts cannot
directly connect to one another's UNIX sockets. The SSH link joins switches.
The local case uses only `a/sw` for both EPs and creates no link processes.

Each service has a PID/start-time/boot-ID record. Remote supervisors stop
their children when SSH control input closes. The common CI parent also
performs idempotent cleanup after timeout/cancellation, refusing reused PIDs
and other hosts' records. A resource group serializes this host pair in CI.

The case's result directory contains `uart0.log`, `uart1.log`, `uart2.log`
(recreated peer), exact process configurations, `hosts.json`,
`http-requests.jsonl`, ELF inspection, process identities and cleanup.
Raw logs remain in artifacts and UARTs use the common live-log channel.
The final report independently rejects incomplete PASS evidence.
Host probe stdout/stderr is saved even on preflight failure; the owned runtime
is cleaned when the failure happens before any guest or switch starts.
