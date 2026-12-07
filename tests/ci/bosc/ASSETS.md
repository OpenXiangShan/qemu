# 固定制品来源与发布要求

2026-09-27 已完成首批 JF 发布及远端大小/SHA256 核验，当时包括
六个文件；release 三项复用现有正式文件，其他三项新上传。
随后从空缓存下载全部六项，在独立 checkout 构建 QEMU 并通过第一阶段全量验证。
CI 本身仍只有读取接口，不执行上传或固件构建。
当前输入数量以锁文件为准，按选中用例取用；其中五项 checkpoint 输入仅在手动运行时使用。

2026-12-07 新增 `vde_guest_initrd`，用于 31/32 双宿主 VDE 网络 case。
它保留已验证 `rootfs-net.cpio` 中的 BusyBox 1.36.1，以及原来的 RV64 loader、
libc 和 libresolv；不包含账号或 rootfs 配置，也不重新编译 Linux/OpenSBI。
该 BusyBox 是动态程序，三个依赖必须与它一起提供；原 checkpoint 的静态 BusyBox
没有网络 applet，不能替代。原输入 SHA256、每个 ELF 的 SHA256 均记录在锁内，
不为这些预编译输入虚构源码 commit 或工具链构建来源。

- 最小输入：`net-userland.cpio`，3,300,352 字节。
- SHA256：`77d00f6a24c1592df2373f6a083be981015ccd32e089e53917eff5b9b6ec7c2d`。
- 离线布局：`qemu-ci/virtio-net-vde/20261207/77d00f6a24c1/net-userland.cpio`。
- JF：`hejian-workspace/guoyaxing/qemu-ci/virtio-net-vde/20261207/77d00f6a24c1/net-userland.cpio`。
- 状态：`metadata-verified-20261207`；已发布并核验远端大小、SHA256 和回读字节。
  CI 缓存未命中时按锁内 `jf_path` 下载，共享 cache 是可选加速。
- 可用 `vde_initrd.py SOURCE_ROOTFS_NET_CPIO OUTPUT` 按锁重建，或通过
  `--asset vde_guest_initrd=/absolute/path/net-userland.cpio` 提供已有文件。

同一 JF 目录还保存 `source-evidence.tar.gz`、`provenance.json`、`manifest.json`
和 `SHA256SUMS`。来源归档包含提取配方、发布前两份 CI 锁与标准许可证文本；
它不声称拥有原预编译 BusyBox/glibc 的完整上游源码或工具链来源。
发布记录位于 workspace 的 `test-artifacts/vde-jf-publish-20261207-124517/`。
本轮使用全新空缓存执行正式 `ci.py select` 和 `ci.py assets --group virtio-net-vde`，
`iommu_kernel` 与 `vde_guest_initrd` 均为 `origin=jf-verified`，大小和 SHA256
全部匹配；证据见其中的 `cold-download-verification.json`。
下载使用现有用户 JF 认证，GitLab 专用只读 token 和线上 pipeline 未单独验收。
具体宿主准备、运行和 PASS 条件见 [VDE.md](VDE.md)。

2026-10-27 的 APP 中断修复镜像由干净 Linux 提交
`867b35c450d24d5cde20bcf9f1cc0b135fc872d9` 构建，工具链仍为
`riscv64-linux-gnu-gcc 13.3.0`。QEMU 新增的 APP 锁存在 `APP + 0x80000`，
只清 DWC 的 `MSI_INTRn_STATUS` 会保持父中断；新内核分发 vector 后清除 APP
bits 15:8，再完成父中断 EOI。`iommu_kernel` 位于
`linux/iommu/20261027/867b35c450d2/`，DID mapper Image 与模块位于
`linux/did-mapper/20261027/867b35c450d2/`。三者已从 JF 重新下载并核对大小、
SHA256，随后使用空 CI work 目录验证下载器来源为 `jf-verified`。本地正式
harness 中 DID mapper 9/9、IOMMU 5/5 PASS；其中 BOSC all-roots 验证 12 个
NVMe 的 direct DMA 和 MSI。GitLab pipeline 重跑仍需包含本锁文件的新提交。

上一轮 PCIe outbound 配套镜像由干净 Linux 提交
`142f576d83ed424471143d9ec9cbc452a198297b` 构建（2026-10-19），
于 2026-10-21 发布；三份制品的 JF metadata size/SHA256 均已核验。
历史 `iommu_kernel` 位于 `linux/iommu/20261019/142f576d83ed/`，
`did_mapper_kernel` 和 `did_mapper_modules` 位于
`linux/did-mapper/20261019/142f576d83ed/`（均在下表 qemu-ci 发布前缀下）。

QEMU `e53ae7f5d29f` 将 BOSC ECAM/MEM 路由到 RC 的本地 44-bit 窗口，
并生成 `bosc,kmh-bosc-soc-pcie` compatible。旧 Linux `360ac10968fa`
缺少该 platform driver，因此未创建 PCI host/NVMe；即使只退回 generic compatible，
multi 模式也缺少 iATU BASE/LIMIT 的 die-id 修正。新内核启用
`CONFIG_PCIE_KMH_BOSC_SOC=y`，仅在 BOSC outbound iATU 比较地址上清除
`[46:44]`，保留 CPU resource、PCI target 和 inbound DMA 地址。
`CONFIG_IRQ_MSI_IOMMU=y` 及既有 iMSI-RX 支持继续启用。
mapper Image 和 NVMe 模块必须使用同一源码/配置成对更新。

qtest 另需在 `cases.json` 登记新增的 `outbound-multi`、`outbound-single`；
严格 TAP 清单检查会拒绝额外测试，即使 C 测试本身全部成功。
本轮 4 个 qtest 执行单元共 32 个子测试；另外验收 5 个 native IOMMU、
9 个 DID mapper 和 4 个消费同一 Image 的 compose Linux 用例。
正式 CI 命令、完整 UART/DT/结果、空缓存下载来源及发布记录保存在 workspace
`test-artifacts/pcie-outbound-ci-20261021/`，准确结果以其中最终
`reports/all/summary.json` 为准。此前旧镜像失败证据在
`/tmp/qemu-142-preserve/7372-repro-01/`。
这不表示 GitLab pipeline #7372 或 GitLab 专用只读 token 已验收。

JF 根地址：`http://10.13.18.1:8082/artifactory/`。
镜像锁的 `jf_path` 为实际远端位置，`path` 保留原离线布局：

| 输入 | 远端目录（相对 JF 根） |
| --- | --- |
| OpenSBI、Image、rootfs | `xs-sw/st-release/v0.9.99/` 下各原发布目录 |
| MCU BIN、QSPI payload、源码/构建证据 | `hejian-workspace/guoyaxing/qemu-ci/mcu/20260927/` |
| ITGen BIN、源码/ELF/原始 log | `hejian-workspace/guoyaxing/qemu-ci/itgen/aplic-cross-die/dieid2-20260924/` |
| IOMMU/compose Linux Image | `hejian-workspace/guoyaxing/qemu-ci/linux/iommu/20261027/867b35c450d2/` |
| DID mapper Image 与配套 NVMe 模块 | `hejian-workspace/guoyaxing/qemu-ci/linux/did-mapper/20261027/867b35c450d2/` |
| Checkpoint 五项输入、源码和验证记录 | `hejian-workspace/guoyaxing/qemu-ci/checkpoint/2die32c-20261019/` |
| Virtio-video 八项 guest 输入、源码和验证记录 | `hejian-workspace/guoyaxing/qemu-ci/virtio-video/20261107/` |
| 固定构建依赖源码 tar | `hejian-workspace/guoyaxing/qemu-ci/native-deps/` |

发布索引目录为 `hejian-workspace/guoyaxing/qemu-ci/baselines/` 下的
`st-v0.9.99-mcu-20260927-itgen-dieid2-20260924/`，包含 manifest、SHA256SUMS、
两份锁文件及本轮验证摘要。索引不是 CI 的替代信任根，CI 仍以提交的锁文件为准。

## Release 输入

- `st-release-v0.9.99/fw_jump/fw_jump-kmh-v2-no-dtb.bin`
- `st-release-v0.9.99/minimal/Image`，kernel release 为 `20260824_6.18_g3520522921abc-minimal`
- `st-release-v0.9.99/openEuler-minimal-rootfs/openEuler-minimal-rootfs-24.03-SP3-RVA23.ext4`

优先引用现有 JF release，而非另传一份。仓库内锁文件是校验信任基线，不自动信任
与镜像一同下载、可能一起被覆盖的 SHA256SUMS。已发布版本不得原地覆盖。

## MCU 20260927 快照

原维护位置：XSV `contrib/kmh-bosc-soc-mcu`。本地来源树为用户指定的
`xsv-qemu-flow-clean`，历史验证产物在工作区 `test-artifacts/kmh-mcu-20260927`。
不虚构对应源码 commit：以下源码快照 hash 是本版本的准确身份。

| 文件 | SHA256 |
| --- | --- |
| main.c | `18bf031199760ed9742b8ad34c5b08f09dbf5122f1c00b8394fa65337a140ce5` |
| start.S | `8f1f0b1808806f9491098eb7d86bda4ff046decb3a5eb214cdd2584d32e07bd8` |
| link.ld | `0a21a2a7d92818e47679fc36760033757c364b2f8b1798db1f5d46f391278d5c` |
| Makefile | `a0f1d0f5c46908ca1694af1941fa4df32a1bd0406e2085f6bf908703dbdd1762` |
| Kbuild | `cbce0a44a1ef7026614e80855b17b006e524617315a4c1837d536cbbd9fe61e2` |
| kmh-bosc-mcu.elf | `e4eb1be4c817f4a1fc799c49925da747e422f3411dbd7e44bd1c93b89196b39b` |
| kmh-bosc-mcu.map | `4f3d439b492a86fbc8214c6239c10d26c125457efe677efa1123edac2a3e9d12` |

许可证 GPL-2.0-or-later；工具链 `riscv64-unknown-elf-gcc 15.1.0 (g1b306039ac4)`；
原始构建 `make CROSS_COMPILE=riscv64-unknown-elf- -j2`，RV32IMAC_Zicsr、ILP32，
ELF32 entry `0x01000000`。BIN 为 1058 bytes，hash 见锁文件。这是本基线属性，
不是以后固件通用大小要求。普通 QEMU CI 不执行这条构建命令。

发布时同版本归档：BIN、ELF、map、上述源码快照及许可证、完整 build log、工具链
信息和三拓扑验证报告。源码仍在 XSV 管理，不为消费预编译 BIN 再复制进 QEMU。

## QSPI payload

`fw_payload.bin` 不是 MCU boot ROM；它是 MCU 经 DMAC 从 QSPI 复制到 DDR 的 payload。
当前锁定长度 12516216 bytes，闪存窗口 128 MiB：

| 偏移 | 输入 | 搬运后地址 |
| --- | --- | --- |
| 0 | 锁定的 fw_jump-kmh-v2-no-dtb.bin | 0x80000000 |
| 0x400000 | 锁定的 minimal/Image | 0x80400000 |

无内嵌 DTB；CI 每次由当前 QEMU 生成当前拓扑 DTB。发布保留组装 recipe、组件 hash、
输出 hash 和启动验证记录；本地原始 recipe 为 `.incbin fw_jump`、`.org 0x400000`、
`.incbin Image`，抽取 `.rodata` raw bytes。CI 不重新组装，不 preload 一个会被
128 MiB DMA 覆盖的独立内核。锁文件及运行器还核验 payload 内的组件 hash。

## ITGen

来源为 ITGen 导出目录
`export_kmh_bosc_aplic_priority_cross_die_hart0_hart16_dieid2_20260924` 下的
`AIA/001_test_RISCV_AIA_aplic_irq_priority_cross_die_62f69c45/`。
固定 BIN 56760 bytes；hash 见锁文件。发布同时归档对应 ELF、导出 C 和原始验证日志。
`source-evidence.tar.gz` 保存 cross-die C、ELF 和原始 log；其 include 的公共
`test_RISCV_AIA_aplic_irq_priority.c` 作为同目录独立文件发布，不能遗漏此依赖。

该 BIN 用 die0/core0 控制，die1/core0（软件 hart16）接收；硬件 target index=32，
IMSIC=`0x20001c000000`，56 个有效中断。通过后会执行 `0x5006b` 完成指令，输出
精确 TRAP 和 double-fault 停车行。检查器只在所有成功断言之后接受该有序尾部。

## 干净 checkout 的构建依赖

`dependencies.lock.json` 锁定 `berkeley-softfloat-3`、`berkeley-testfloat-3`、
`keycodemapdb`。归档来自相应 Git 仓库的准确 wrap revision，使用 `git archive`
保留源码和许可证，不带 `.git`，不带开发目录的 Meson overlay。恢复时检查大小/hash、
归档路径和类型，再叠加本次 QEMU 提交的 `subprojects/packagefiles`。
本轮冷测三项均从 JF 下载并恢复，没有借用个人目录中已经填充的 subprojects。

Python/Meson 使用仓库内 wheels，宿主系统开发包仍由服务器管理员准备；这不是
把 GCC、GLib 等整套宿主环境做成 JF 镜像。

## 更新基线

软件发布与 QEMU 回归分离：由有权限的发布流程构建新软件，独立验证并上传新的
不可覆盖版本，再通过 MR 更新锁文件/预期行为并运行第一阶段全量。普通 QEMU MR
不持有发布权限，不会验证 MCU 源码能否重新构建，不会自行修复 MCU_DIE_NUM 缺陷。

## 原生 IOMMU 与 mapper 构建来源

当前 Linux source tree 为 `e653527d43357a779da5c3352c0c640d9532fa73`。
使用该提交的 `git archive`，保留其中的 `initramfs.cpio`，不使用 dirty Linux
工作树的 Image。工具链为 `riscv64-linux-gnu-gcc 13.3.0`
（Ubuntu 13.3.0-6ubuntu2~24.04）；原生 Image release 为 `6.18.34`。

```sh
make -C "$src" O="$native_out" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- defconfig xiangshan.config
make -C "$src" O="$native_out" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- -j8 Image
cp -a "$native_out" "$mapper_out"
"$src/scripts/config" --file "$mapper_out/.config" --enable DEBUG_FS \
  --disable LOCALVERSION_AUTO --set-str LOCALVERSION -bosc-did-mapper \
  --module BLK_DEV_NVME --module NVME_CORE
make -C "$src" O="$mapper_out" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- olddefconfig
make -C "$src" O="$mapper_out" ARCH=riscv CROSS_COMPILE=riscv64-linux-gnu- -j8 Image modules
python3 tests/ci/bosc/package_mapper_modules.py --build "$mapper_out" --output "$publish/mapper-modules.ext4"
```

两种配置内建 RISC-V IOMMU、DWC、BOSC PCIe、virtio-blk、pmem、ext4 和
mapper debugfs helper。原生配置内建 NVMe；mapper 配置将 NVMe 编为模块，
release 为 `6.18.34-bosc-did-mapper`，使测试能在首次 NVMe probe 前配置 mapper。
包装器检查模块依赖/vermagic，生成只读 pmem1 使用的 16 MiB ext4 payload。
每项准确大小、SHA256、config/initramfs hash 在 `images.lock.json` 中。

原构建使用宿主生成的 build timestamp/user/host，未设置固定 KBUILD 时间；
发布 provenance 保留实际 `compile.h`、`utsversion.h`、配置、源码归档、
模块 manifest 和构建命令。原编译 stdout 未单独保存为文件，后续 make 日志
仅证明增量完成检查，不冒充首次完整编译日志。vmlinux/System.map 同版本归档。

旧的 20261007、20261012、20261015 版本保留，不原地覆盖。
新版本附带来源、许可证、SHA256SUMS 和验收索引；远端 metadata 核验与实际
CI 下载/执行分开记录。使用已有用户 JF 认证不证明 GitLab 专用 token 的权限。
若部署设置 `BOSC_CI_JF_PATHS`，须同步更新三项路径；CI 本身只读不发布。

## Checkpoint 五段镜像（2026-10-21 已发布）

`checkpoint_fw_jump`、`checkpoint_dtb`、`checkpoint_kernel`、
`checkpoint_workload`、`checkpoint_trigger` 已发布到上表 checkpoint 目录，
逐项核验了 JF metadata 的 size/SHA256。原有锁定字节与离线 `path` 保持不变，
新增 `jf_path` 并移除未发布标记；`rootfs` 继续复用现有 release 输入。
手动运行 `bosc:checkpoint` 可按锁文件下载全部输入，不参与自动选测。

同目录 `source-evidence.tar.gz` 保留 OpenSBI `c620d76df37e` 源码归档和许可证、
派生 DTB/DTS、固件 ELF/配置/构建命令与日志、内嵌 DTB 校验、原始五段包说明，
以及历史 QEMU 源码快照和验证记录。历史 CI 报告按原状态保留，不作为新流水线
通过证明。原始 Image 内嵌版本为 `6.18.34-00133-g28347680f615-dirty`，
未保留其完整 dirty Linux 源码和首次构建日志，不能声称来自干净源码重编。

本次发布及空缓存下载证据位于 workspace
`test-artifacts/checkpoint-jf-publish-20261021-y5mkxqm4/`。
`publish-inputs.published.json` 记录远端 metadata；
`cold-download/asset-evidence/checkpoint.json` 记录全部八项输入的真实下载来源。
下载使用现有用户 JF 认证，不代表 GitLab 专用只读 token 或线上流水线已验收。
旧 pipeline 重试仍使用旧锁文件，须在包含本次锁文件更新的新提交上运行。

固件制品准备脚本为 `checkpoint/prepare-firmware.py`，要求显式传入
`--opensbi`。普通 CI 不调用它、不重编 OpenSBI，也不会自动发布制品。

## Virtio-video 固定 guest 输入（2026-11-16 已发布 JF）

`video_kernel`、`video_fw_jump`、`video_dtb`、`video_rootfs`、`video_workload`、
`video_trigger` 来自已验收的 `virtio-video-abc-linux-20261107/bundle/inputs/`；
`video_socket_firmware`、`video_socket_initrd` 来自同基线的 `socket-faults/`。
按当前文件重算 size/SHA256，并与原五输入包 manifest 对照，锁入 `images.lock.json`。
制品本身与历史运行日志均不提交进 Git；新 CI 总是构建当前 QEMU 并重跑。

来源：Linux `7d0512e54ee1b43cffc13be973172a91aa906355`，
OpenSBI `c620d76df37e32f4da369ccec6098fc5e4c4b970`，
workload-builder `0259dedee4490749f22201bd3c887c3043a55ae2`。
原构建命令与 manifest 位于 workspace
`test-artifacts/virtio-video-abc-linux-20261107/REPORT.md` 和 `bundle/provenance.json`。

离线目录以 `qemu-ci/virtio-video/20261107/` 为前缀：`five-inputs/` 放置
`Image`、`fw_jump.bin`、`video-abc.dtb`、`rootfs.ext4`、`workload.ext4`、
`trigger.info`；`socket/` 放置 `fw_dynamic.bin` 和 `initramfs.cpio`。
通过 `--assets-dir` 提供该目录的上级根，或用八项 `--asset ID=PATH` 映射。

八项输入已发布到上表 video 版本目录；`jf_path` 指向实际远端位置，原离线
`path`、size/SHA256 和 guest 字节均保持不变。发布前检查全部目标不存在，
上传后逐项核验 JF metadata。CI 按锁文件下载，缺失或损坏直接失败。

同目录 `source-evidence.tar.gz` 保存上述三个准确 commit 的源码及许可证、
原始配置、编译器、应用源码哈希、构建命令/日志和历史验收记录。原始
`repository-state.json` 中的 workload-builder 脏文件记录一并保留；准确 commit
归档不冒充完整 dirty 工作树快照。未保留的原 vmlinux、固件 ELF/map 不做补造。
归档内的历史 QEMU 信息和发布前本地 CI 记录不作为本轮下载或新流水线证明。

本次发布、空缓存下载及当前源码视频组重跑的证据位于 workspace
`test-artifacts/virtio-video-jf-publish-20261116/`：
`publish-inputs.published.json` 记录远端 metadata，
`cold-download/asset-evidence/virtio-video.json` 记录八项 `jf-verified` 来源，
`run/reports/virtio-video/` 保存六个用例及其验收断言。来源归档、两份锁文件、
manifest、SHA256SUMS 和本轮验证索引也在同一 JF 版本目录发布。
下载使用现有用户 JF 认证；GitLab 专用只读 token 和线上 pipeline 尚未验收。
旧 pipeline 重试仍使用旧锁文件，须在包含本次锁文件的新提交上运行。

## Kunminghu checkpoint 输入

`kmh-checkpoint-linux-ext4` 复用已发布的 `video_kernel` 和
`video_socket_firmware`，另固定 `kmh_checkpoint_initrd`：
`hejian-workspace/guoyaxing/qemu-ci/checkpoint/kunminghu/20261116/718411d17729/initramfs.cpio`。
大小为 1,873,920 bytes，SHA256 为
`718411d17729997a2258f6b1646b564da8be25673bdf59035017f140f1bec547`。
该输入与 `iommu_kernel` 记录的 initramfs hash 相同。CI 只提取静态 BusyBox，
使用当前源码编译测试 helper 和生成新的 /init，不运行归档中的原始 /init。
2026-11-16 已独立发布并校验远端 metadata；同目录 `provenance.json` 记录来源。
没有上传切片或可写盘作为 CI 的固定输入：每次均由当前 QEMU 制作并恢复。

## Kunminghu KVM + STREAM checkpoint 工作负载（2026-11-18）

`kmh_h_stream_workload` 使用已验收的原始 `workload.ext4`，发布字节不变：

| 项目 | 固定值 |
| --- | --- |
| JF 版本目录 | `hejian-workspace/guoyaxing/qemu-ci/checkpoint/kunminghu/h-stream/20261118/c01efcc14a7c/` |
| 文件 | `workload.ext4` |
| 大小 | 100,663,296 bytes（96 MiB） |
| SHA256 | `c01efcc14a7cfe88fb4310bc674040d5dc82b088ebeb816326cbe9e22e226178` |

发布前检查全部目标，上传后核验远端 size/SHA256；已有不同内容时拒绝覆盖。
锁文件保留原离线 `path`、size/SHA256、组件和 fixture 源码 hash，仅补入
真实 `jf_path` 和发布状态。`fw_jump`、`rootfs`、`kmh_h_stream_kernel`
继续复用锁定的 v0.9.99 输入，无需重新发布或本地覆盖。全部 checkpoint
用例仍为 manual，不参与自动 MR、schedule 或 `--full` 选测。

同目录的 `provenance.json` 和 `source-evidence.tar.gz` 保存组件逐项校验、
QEMU `6b21b8c3c203b34b78beca769cb6e83c85c28322` 的准备脚本/CI 源码及许可证、
workload-builder helper 源码快照、历史准备命令/日志和验收来源。内层 QEMU、
Linux、BusyBox、STREAM 均为固定预编译组件；本轮未保留其完整原始构建源码、
准确构建 commit、ELF/map 和完整构建日志，不声称可从干净源码精确复现。
历史 `preparer-final02` 验证打包流程，其 ext4 UUID/时间/hash 与发布文件不同；
重新生成镜像必须显式更新锁，不能替换已验收的固定字节。

本次发布和正式 CI 验证记录位于 workspace
`test-artifacts/kmh-h-stream-jf-publish-20261118/`。
`publish-inputs.published.json` 保存上传后的远端 metadata；
`ci/asset-evidence/kmh-checkpoint.json`、`ci/reports/kmh-checkpoint/` 和
`validation.json` 分别记录空缓存下载、当前源码运行及汇总。
JF 版本目录中的锁文件、manifest、SHA256SUMS 和验证索引保存发布契约。
下载使用现有用户 JF 认证；GitLab 专用只读 token、线上 pipeline 和 PLDM
硬件验收需要分别核验。旧 pipeline 重试仍使用旧锁文件，须使用包含本次
发布更新的新提交。

## appcov 五段式输入（2026-11-26）

`kmh-appcov-five-stage` 复用现有 `fw_jump`、`kmh_h_stream_kernel`、`rootfs`，
三项远端 metadata 与原锁一致；不重复上传。新增 `appcov_workload` 和
`appcov_elf` 发布在
`hejian-workspace/guoyaxing/qemu-ci/appcov/20261126/022e8e1e9f70/`，
同目录保留 source archive、provenance、manifest 和 SHA256SUMS。发布前后逐项
核对 size/SHA256，不覆盖不同内容；文件身份由 `images.lock.json` 锁定，
guest 启动器来自 workload-builder `74fdf80fb3f2c0338d348a599df312d7d1080dda`。
只使用自由测试程序，不包含 SPEC。验收口径见
[TEST-CASES.md](TEST-CASES.md#应用覆盖率kmh-appcov-five-stage)。

本地证据：workspace `build/appcov/ci-20261126/` 中 `published.json` 为远端
metadata，`boot-check/checks.json` 为基础镜像兼容性及手工预期核对；
`ci/asset-evidence/appcov.json` 与 `ci/reports/` 为正式 CI 下载和当前源码实跑。
现有用户 JF 认证用于此次下载/发布；GitLab 专用 token 与线上 pipeline 未由这些
本地证据证明。
