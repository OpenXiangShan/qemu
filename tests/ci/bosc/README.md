# BOSC/KMH 本地回归与 GitLab 薄入口

第一阶段先在 Linux x86_64 服务器本地运行。不需要 Docker、GitLab Runner 或
st-downloader。普通启动组不需要 RISC-V 交叉编译器；blk/console Linux 和 checkpoint
组编译当前源码的 guest 测试程序时需要交叉工具链。只有当前 QEMU/qtest 和测试程序在本轮编译；MCU、QSPI、
ITGen、OpenSBI、Linux 和 rootfs 都是 `images.lock.json` 锁定的输入。

测试清单和执行器是本地与 GitLab 的同一份代码。当前范围不是两个 machine 的全部
功能覆盖，详见 `cases.json` 的 deferred 字段。既有 JF 制品已发布并完成真实下载验证；新增 mapper 资产的发布状态见 ASSETS.md；
本机用户模式 Runner 已注册；目标 GitLab CI Lint 和线上调度仍需部署验收。
Docker 化留到后续单独评估。

VDE 已加入独立 `vde` profile 和 `virtio-net-vde` 测试组，分别覆盖同宿主双 QEMU
共享交换机和跨宿主互通。Runner 在 31 就连接 32，在 32 就连接 31；
两机共用 NFS，无需复制 QEMU 或镜像。无 root 的宿主工具准备、SSH、
DHCP/互 ping、slirp TCP 出口和 EP 重启验收见 [VDE.md](VDE.md)。

## 服务器环境

基线工具：Python >= 3.10、GCC/G++、GNU make、Ninja、pkg-config、Git、ldd、
GLib/pixman/zlib/libfdt 开发包，以及 dtc/fdtget/fdtput。需要 Unix socket、
正常的 `/tmp` 和足够磁盘空间。128 GiB DDR qtest 使用稀疏虚拟内存映射，不能把
QEMU 的 `-m` 或 vCPU 数直接当作宿主常驻内存/CPU 需求；先串行测量再调整并发。

`doctor` 只检查，不自动安装系统包。Ubuntu 24.04 的管理员可参考依赖包名：
`build-essential ninja-build pkg-config libglib2.0-dev libpixman-1-dev libfdt-dev
zlib1g-dev device-tree-compiler python3-venv python3-pip git`。
干净 checkout 缺少的三个 subprojects 由 `dependencies.lock.json` 从 JF 恢复，
按固定 revision/大小/SHA256 核验，再应用当前源码的 Meson packagefiles。已有 Git
checkout 必须匹配锁定 revision 且无 tracked 修改，不会 reset 或覆盖。configure
继续使用 `--disable-download`。修改 wrap revision 时必须审查并更新依赖锁。
完全离线时另设 `BOSC_CI_DEPENDENCIES_DIR`，目录按依赖锁的 `path` 布局；
`--assets-dir` 只指定运行镜像，不自动提供构建依赖。

Python 运行器及 QEMU QMP 模块使用标准库，离线 YAML 静态检查另需 PyYAML。
VirtIO blk 换盘使用独立 `blk` profile 和 `bosc:virtio-blk` job，覆盖库回归、
Linux legacy/packed 经 my-virtio-net 控制及 QMP 换盘，见 [BLK.md](BLK.md)。
本组复用已锁定内核/固件/网络用户态，另需 RV64 GNU gcc/objcopy/ld 和
mke2fs/debugfs/e2fsck。
VirtIO console 使用独立 `console` profile 和 `bosc:virtio-console` job，包含
后端边界、参数/lifecycle、Linux 三端输入输出及 extended 组合测试，见
[CONSOLE.md](CONSOLE.md)。Linux case 还需 RISC-V GNU gcc、objcopy 和 ld，
复用现有锁定资产，不构建新的内核/固件。
应用覆盖率 CI 还需 Python >= 3.11、pyelftools 和 RISC-V GNU objdump；
用例及运行入口见 [TEST-CASES.md](TEST-CASES.md#应用覆盖率kmh-appcov-five-stage)，
固定软件输入见 [ASSETS.md](ASSETS.md#appcov-五段式输入2026-11-26)。
如服务器没有该依赖，在自己的工作目录准备 venv，不修改全局 Python：

```sh
python3 -m venv build/ci-env
build/ci-env/bin/pip install -r tests/ci/bosc/requirements.txt
source build/ci-env/bin/activate
python3 tests/ci/bosc/ci.py doctor --work-dir build/ci/preflight-01
```

QEMU configure 自己在本轮 build 目录创建 `pyvenv`，使用仓库提供的 Meson 1.8.1
和 pycotap 1.3.1 wheels。初始编译 `--jobs 8`，guest 用例串行；不自动使用整台
服务器所有逻辑 CPU。构建日志保留实际编译器和依赖版本。

## 一键本地全量

也可以直接使用与 Linux 仓库 `run-local.sh` 类似的入口。它默认创建新的工作目录，
执行当前 checkout 的完整 QEMU CI（包含 extended），不会删除旧结果：

```sh
tests/ci/bosc/run-local.sh
```

默认使用 `/nfs/home/guoyaxing/ci-bosc/cache/assets` 的 SHA256 缓存；缓存没有锁定制品时，
需要预先导出只读 `BOSC_CI_JF_TOKEN`，脚本会使用内网 JF origin 下载并逐项校验。也可以
显式提供离线目录和依赖目录：

```sh
tests/ci/bosc/run-local.sh \
  --assets-dir /srv/bosc-ci/assets \
  --dependencies-dir /srv/bosc-ci/dependencies \
  --jobs 8
```

只跑指定用例时重复 `--case`，例如：

```sh
tests/ci/bosc/run-local.sh \
  --case kmh-iommu-linux-dual-root \
  --case bosc-iommu-linux-all-roots
```

`BOSC_CI_WORK`、`BOSC_CI_JOBS`、`BOSC_CI_CACHE_DIR`、`BOSC_CI_CASES` 等环境变量可替代
对应选项。脚本不会写入 JF 凭据；每次运行使用新的 work directory，最终报告位于该目录
的 `reports/all/summary.json`。需要按提交范围做本地影响选测时，设置 `BOSC_CI_FULL=0`
并提供 `--base <ref> --head <ref>`。

在 QEMU 仓库根目录执行，资产目录按锁文件的 `path` 布局：

```sh
python3 tests/ci/bosc/ci.py all --assets-dir /srv/bosc-ci/assets --jobs 8
```

没有指定 `--work-dir` 时自动创建 `build/ci/run-...` 独立目录，并打印绝对路径。
也可指定一个尚未运行过的目录。`all` 依次选测、预检查、自测/YAML 检查、资产校验、
新构建、guest 执行和汇总。不会覆盖已有选测或用例日志；重跑请使用新目录。

已有文件不必为了布局再复制一次，可用 `--asset NAME=PATH` 提供本地映射，仍严格
匹配锁定 hash。ID 为 `fw_jump`、`kernel`、`iommu_kernel`、`did_mapper_kernel`、`did_mapper_modules`、`rootfs`、`mcu`、`qspi`、`itgen`：

```sh
python3 tests/ci/bosc/ci.py all --work-dir build/ci/local-01 \
  --assets-dir /data/software \
  --asset mcu=/data/validated/kmh-bosc-mcu.bin \
  --asset qspi=/data/validated/fw_payload.bin \
  --asset itgen=/data/validated/test_RISCV_AIA_aplic_irq_priority_cross_die.bin
```

工作目录不得包含空格、逗号或换行（QEMU loader 和 qtest 命令限制）。输入镜像复制
到本轮独立只读文件，然后由 loader 装入 guest RAM；guest 不直接写共享 ext4 文件。

## 分步运行与单用例复现

```sh
python3 tests/ci/bosc/ci.py select --work-dir build/ci/focused-01 \
  --case bosc-mcu-multi
python3 tests/ci/bosc/ci.py doctor --work-dir build/ci/focused-01
python3 tests/ci/bosc/ci.py assets --work-dir build/ci/focused-01 \
  --assets-dir /srv/bosc-ci/assets
python3 tests/ci/bosc/ci.py build --work-dir build/ci/focused-01 --jobs 8
python3 tests/ci/bosc/ci.py run --work-dir build/ci/focused-01 \
  --assets-dir /srv/bosc-ci/assets
python3 tests/ci/bosc/ci.py report --work-dir build/ci/focused-01
```

`run` 会重新验证输入，即使先运行过 `assets` 也不会直接信任旧记录。跨 GitLab
任务复制的是 `bundle/`，不是整棵 Meson build 树。相同源码的本地复现也可以把前一轮
完整 bundle 复制到新的已选测目录；运行前会检查 revision、tracked diff、二进制和
固件 hash，以及动态库。否则运行新的 `build`。每个 guest 目录中的
`replay-command.txt` 是不依赖已关闭 fd 的原始 QEMU 命令，原始 QMP argv 另存于
`process.json`；手动执行 replay 只是调试，不会更新验收结果。

`--base <revision> --head <revision>` 选择整个 merge-base 到 head 的差异，本地还会
合并 tracked/untracked 工作区修改，避免漏测未提交代码。缺少 diff 对象则全量。
`--case` 在 select/all 建立显式本地子集；`--group` 用于已经选测后的分组执行。

## JF：仅消费固定制品

设置以下环境变量（secret 由部署系统注入，不在命令行拼 token）：

| 变量 | 含义 |
| --- | --- |
| `BOSC_CI_JF_BASE_URL` | 制品根地址，默认要求 HTTPS，不含 token、userinfo、query 或 fragment |
| `BOSC_CI_JF_TOKEN` | 可选，只读 Bearer token；不应授予发布权限 |
| `BOSC_CI_ALLOW_HTTP_ORIGIN` | 内网 HTTP 的显式例外，必须精确匹配私有 IP 的 origin；通常不设置 |
| `BOSC_CI_CACHE_DIR` | 可选的 SHA256 地址化缓存目录 |
| `BOSC_CI_JF_PATHS` | 可选 JSON 文件，资产 ID 到真实 repo-relative 路径的映射 |
| `BOSC_CI_ASSETS_DIR` | 可选离线资产根目录，优先使用本地并严格校验 |
| `BOSC_CI_DEPENDENCIES_DIR` | 可选离线构建依赖目录，按 `dependencies.lock.json` 的 `path` 布局 |

锁文件的 `path` 保留离线布局，`jf_path` 是已核验的远端 repo-relative 路径。
现有 release 复用 `xs-sw/st-release/v0.9.99/`；新 MCU/QSPI/ITGen 和构建依赖位于
`hejian-workspace/guoyaxing/qemu-ci/`，更新后的 `iommu_kernel` 也位于该目录。
可用路径映射适配其他部署，但只能改变位置，
不能改变大小/hash。例：`{"kernel":"existing-repo/v0.9.99/minimal/Image"}`。
CI 不读取个人 JF 配置或推断认证信息。

当前 JF 仅提供内网 HTTP，需要同时设置：

```sh
export BOSC_CI_JF_BASE_URL=http://10.13.18.1:8082/artifactory
export BOSC_CI_ALLOW_HTTP_ORIGIN=http://10.13.18.1:8082
```

这不是关闭 TLS 校验；HTTPS 仍验证证书，HTTP 例外不接受其他 origin。HTTP 会明文
传输 token，只能在管理员认可的可信内网使用，建议配置 TLS 后撤掉例外。SHA256
防止镜像内容被替换，不保护传输中的凭据。token 使用 GitLab masked 变量安全注入，
不写进脚本、命令行、日志或仓库。

缓存命中也校验；缓存损坏、下载错误、缺文件、大小或 hash 不符均失败，不静默换
版本、不自动编译固件、不跳过选中测试。HTTPS 保持证书验证，拒绝重定向以避免
认证信息传到其他站点；每次下载 socket timeout 30 秒，绝对上限 600 秒。
release 升级通过独立制品验证和锁文件 MR，普通 MR 不使用 latest。
制品来源和发布要求见 [ASSETS.md](ASSETS.md)。

## 首批覆盖和结果

共 50 个自动执行单元（含 extended，不含 7 个 BOSC 和 11 个 Kunminghu 手动 checkpoint）：原有 9 个 Linux 配置、5 个原生 IOMMU Linux
配置、9 个 DID mapper Linux 配置、1 个 ITGen、4 个 qtest 可执行文件，以及
16 个 libqemu 用例，以及 6 个 virtio-video 用例；qtest 共 38 个子测试。MR 最多选中 39 个执行单元，
其余 11 个配置属于 extended；具体层级以 cases.json 为准。
JSON/JUnit 另外保留 qtest 容器结果与 3 个 MCU 已知缺陷断言，不能将行数等同于用例数。

Linux 检查实际在线 CPU 集合、固定 kernel release、机器 model、pmem0 挂载/overlay
根及有唯一标识的真实 shell 返回，不把回显或单个 PASS 当证据。BOSC single 地址不带
die-ID；multi 即使只开 die0 也带 ID。省略 mode 的 DT 与显式 multi 按字节比较。

MCU 用当前 QEMU 导出各自拓扑 DTB，再走外部 DTB MCU boot。这不是直接 generated-DTB
MCU 模式测试。预制 QSPI 组件通过额外 hash 检查，不在 CI 重组；各 die UART 分开保存。

`MCU-DIE-NUM-RESET` 是本地缺陷编号，不是假造的线上 issue。只有选中 MCU 的
`stage=start extra=0`（应为 1/4）可为 XFAIL；启动、copy、ready/release、online CPU
和 rootfs 仍必须通过。XPASS 阻塞并要求审查后移除旧豁免。启动 PASS 不证明 ready
barrier 正确。ITGen 只允许完整成功后的精确 `0x5006b` trap / double-fault 停车尾部。

默认阶段超时：DT 导出 30 秒、qtest 每个可执行文件 120 秒、ITGen 120 秒、DDR Linux
300 秒、MCU Linux 600 秒。worker 外层另有阶段预算加 120 秒的准备/清理硬上限。
QMP quit → TERM → KILL，只处理本次创建的进程/进程组；不会全局 pkill QEMU。

重要输出：

- `selected-tests.json`：路径与选测原因、revision、run ID、脚本/清单整体 hash。
- `doctor.json`、`configure.log`、`build.log`、`bundle/build.json`：环境及构建来源。
- `native-dependencies.json`：本次构建依赖的固定 revision 和实际来源。
- `results/<case>/`：完整 UART/QEMU 日志、命令、DTB/DTS、异常、清理和结果 JSON。
- `asset-evidence/`：本次使用的制品 hash/大小及 local/cache/JF 来源。
- `reports/all/summary.md`、`summary.json`、`junit.xml`：最终门禁报告。

PASS、FAIL、XFAIL、XPASS、NOT_SELECTED 分开统计。选中结果缺失、混入其他 run、
脚本变更、qtest 子结果缺失均不能全绿。失败由脚本退出码阻塞，JUnit 只是展示。

## libqemu 门禁

`bosc:build-libqemu` 在独立 build 目录开启 `--enable-libqemu`，传递
`bundle-libqemu/` 给 `bosc:libqemu`。后者执行 8 个原生 API/组装测试、start/split
两种 guest exit 检查、两种四核 KMH Linux boot/API shutdown，以及四种从零组装的
单核 Linux 拓扑（minimal、blk、NVMe、extended 双盘/profile）。库 profile 启用
my-virtio；组装存储用例从 RAM shell 执行真实 I/O、完全卸载、fd 关闭和 fsck。
普通 QEMU 构建显式关闭 libqemu；system、libqemu、video 和 kmh-checkpoint 四个 profile 的来源和 hash 分别校验。
用例表、PASS 条件、配置、复现命令和后续双盘覆盖条件见 [LIBQEMU.md](LIBQEMU.md)。

## 原生 system IOMMU Linux 门禁

`bosc:iommu` 使用 Linux `867b35c450d2` 的固定 Image（release `6.18.34`），
包含 IOHGATP Bare 下关闭 MSI page-table mode、iMSI-RX MSI 映射及 BOSC
专用 PCIe outbound iATU die-id 修正和 APP `+0x80000` MSI 锁存清除。
来源、JF 和离线路径见 [ASSETS.md](ASSETS.md)；所有输入逐次校验
大小/SHA256。设置了 `BOSC_CI_JF_PATHS` 的部署须更新旧 `iommu_kernel` 路径映射。

| 用例 | 拓扑 | 层级 |
| --- | --- | --- |
| kmh-iommu-linux | KMH，dw-pcie 上一个 NVMe，1 核 | mr |
| kmh-iommu-linux-dual-root | KMH，dw-pcie、dw-pcie1 各一个 NVMe，1 核 | mr |
| bosc-iommu-linux-single | BOSC single、die-mask=0x1，p0 一个 NVMe，1 核 | mr |
| bosc-iommu-linux-multi | BOSC multi、四 die，每 die p0 一个 NVMe、1 核 | extended |
| bosc-iommu-linux-all-roots | BOSC multi、四 die，每 die p0/p1/p2 各一个 NVMe、1 核，共 12 盘 | extended |

以上均使用 `dw-pcie=on,iommu-sys=on,generated-dtb=on`，要求 Linux translated
默认域、IOMMU 使用 MSIs、每个 endpoint 绑定 DMA/DMA-FQ group、controller live
且 I/O queue 初始化。按 serial 核对 bus/PCI segment/BDF，要求各 root 的 group
独立，并核对 sysfs IOMMU 归属与 DT phandle 一致。逐盘用随机 1 MiB 数据执行 `oflag=direct` 写入和
`iflag=direct` 读回，对比 SHA256，并核对该 controller 的非 admin 队列中断计数增长。
只枚举 IOMMU 或 `/dev/nvme*` 不会通过；UART/QEMU 中的 IOMMU fault、NVMe timeout、
I/O error、panic 都失败。四 die 不使用 XFAIL。

KMH 两个 root 各连接一个 system IOMMU，DID 均为原始 RID（endpoint `01:00.0`
为 `0x100`）；两个 DT `iommu-map` 均从 0 开始，但指向不同 phandle。
BOSC 每个 die 的三个 root 各连接独立 system IOMMU 和 mapper；segment 为
`die * 3 + port`，DID 保留 RID `0x100`。12 root 用例覆盖 segment 0 至 11。

每次在 `work/scratch/<case>/` 创建私有 64 MiB sparse raw 盘，避免写 JF/rootfs
源文件。worker finally 和父进程超时/取消清理会删除测试盘；scratch 不在 artifacts
路径中。结果保留 `nvme-disks.json`（总大小、bus、serial、路径和清理状态）、
`iommu-probe.sh`、DTB/DTS/逐 root iommu-map、BDF/DID/group、读写 hash、中断前后
快照和完整 UART/QEMU 日志。手动 replay 前按盘元数据重新创建已清理的测试盘。

qtest 组继续运行 AXI translation/requester/error 测试，并运行 PCIe Off/Bare、
iMSI receiver、跨 root 地址与 translated context 隔离测试。BOSC 为四个 root
的同 RID/IOVA 安装不同页表，防止 DID 碰撞回归；KMH 两个独立 IOMMU 使用相同
RID/PSCID/IOVA、不同物理页，验证实例隔离。PCIe qtest 在 KMH/BOSC 任一
平台改动时均选中；共享 IOMMU、PCI requester、PCIe host、NVMe 代码取两者并集。
两个平台还覆盖 G-stage Bare/Sv39x4 与 MSIPTP Off/Flat 的四种组合：
Bare + Flat 必须阻止 DMA 并上报 DDT misconfigured（cause 259），
其余组合允许 DMA；Off 模式保留非零 PPN，避免把整个 MSIPTP 非零误判为启用。
不包含 my-virtio-IOMMU、ITGen 65 项套件、nested KVM 或 RTL/VCS。

## 实时串口与失败诊断

`run` / `all` 默认同时保留完整原始文件，并把各用例的 `uart0.log`～`uart3.log`
实时显示到终端/CI job 日志；`qemu.log` 和 `qtest.log` 也实时显示。每行带用例及
通道前缀，例如：

```text
[bosc-mcu-multi][uart0] [kmh-mcu] die=0 ... stage=copy-begin ...
[bosc-mcu-multi][uart1] [kmh-mcu] die=1 ... stage=ready ...
[bosc-mcu-multi][uart0] [    0.000000] Linux version ...
```

父进程约每 100 ms 读取一次日志文件，不依赖被重定向的 worker stdout，也不改变
QMP/串口捕获、原始数据或判定逻辑。不同 UART 的展示顺序是轮询观察顺序，不代表
guest 中的精确跨 die 事件先后。新出现的文件、分段 UTF-8、无换行提示符和长行均
有界处理。页面展示清除终端控制序列，原始文件保持不变。GitLab 中按用例建立可
折叠的 live 日志段，默认展开；本地终端不输出 GitLab 段标记。

失败、超时或可处理的取消会在进程清理后展开 failure 段，显示原因和 UART、QEMU、
worker/exception、qtest/DT 导出等已有日志的尾部。每个文件最多取最后 16 KiB 中的
200 行，过长行只在页面截短，随后仍应下载 artifacts 查看完整内容。

| 参数/预算 | 默认及范围 |
| --- | --- |
| `BOSC_CI_LIVE_LOG_KIB` | 默认 1024，可设 0～2048；0 只关闭实时展示 |
| 失败尾部预算 | 每个 `run` / `all` 进程独立保留 512 KiB，不占实时展示预算 |
| 段标记/文件位置提示预算 | 64 KiB；RUN、结果及最终摘要另行打印 |

预算按 job/进程共享，不是每个 UART 或每个用例各自一份，前缀也计入字节数。
达到限额会提示查看 artifacts；不截断原始日志、不改变结果。若 Runner 管理员配置
了更小的 job 日志上限，应相应降低实时展示预算。折叠日志段不会减少实际字节数。
不要用开启 `CI_DEBUG_TRACE` 代替串口展示，以免泄露环境中的凭据。

## Shell Runner 过渡接入

只在可信专用服务器、独立非 root 账号、独立 checkout 上注册 Shell Runner。
不得把个人开发账号/目录用作不可信 MR 的自动执行环境。Shell 没有容器隔离，
MR 自带代码可以读取该账号可访问的数据；只读 JF token 仍是秘密。
不向不可信 fork MR 注入凭据，Runner/受保护变量策略需部署方明确审核。

使用本目录同样的预检查和依赖。示意配置（不含注册 token，不代表已部署）：

```toml
concurrent = 1
[[runners]]
  name = "bosc-tcg-host"
  executor = "shell"
  shell = "bash"
  limit = 1
```

在注册配置中赋予 `x86_64,tcg,bosc-ci` 标签；固定主机时设置其独有 tag，并令项目
变量 `BOSC_CI_RUNNER_TAG` 为该 tag。初始同一 Runner 一次一个 job。
将项目 custom CI configuration path 指向 `.gitlab-ci.d/bosc.yml`，不改上游顶层入口。
目标 GitLab CI Lint、在线 artifact 合并和实际 Runner 调度仍需部署验收。

MR 使用统一 Python 影响映射且默认仅选 `tier=mr`，未知路径或缺 diff 仍选中
全部 MR 用例。主分支、schedule、tag、本地无 base 的全量运行同时选择 extended；
普通 web pipeline 默认 MR 层级。`BOSC_CI_FULL=1` 或本地 `--full` 显式选择全量，
也可本地 `--case bosc-iommu-linux-multi` 独立验证。
固定任务 DAG；未选中的组输出 NOT_SELECTED，不取得软件镜像、不执行 guest。
流水线不包含 image/services、Docker、固件编译或 JF 上传。
任务 artifact 上限至少需容纳 bundle（以本机实际大小为准），不上传 rootfs/cache。

本服务器具体目录、Runner 标签、项目变量及首次上线验收步骤见
[172.19.20.31 部署说明](SERVER-172.19.20.31.md)。

## 框架自测

```sh
python3 -m unittest discover -s tests/ci/bosc -p test_ci.py -v
python3 tests/ci/bosc/lint_ci.py
```

`lint_ci.py` 是离线语法和清单一致性检查，不能替代服务器端 GitLab CI Lint。
自测包括选测、rename/delete、未知路径、缺失/损坏资产、假 PASS、缺核、panic、
精确 XFAIL/XPASS、缺失/陈旧结果、timeout/cancel 清理和不影响其他进程；还覆盖
实时可见性、多 UART、UTF-8/控制字符、长行、共享日志预算、失败尾部和折叠段闭合。

## DID mapper 专项

新增 `qtest-did-mapper`（10 子项）和 `bosc:did-mapper` Linux 组（9 个配置）。
MR 跑 single 首次绑定前配置；extended 覆盖三端口、四 die、12 root、稀疏 die、
multi 仅 die0、省略 mode，以及错误 DID/fault/observer/recovery。
覆盖表、验收条件和运行命令见 [DID-MAPPER.md](DID-MAPPER.md)。
新增 Image 和匹配 NVMe 模块 payload 已发布到锁定的 JF 版本目录，远端
size/hash 与实际下载验证见 [ASSETS.md](ASSETS.md)。本地可用精确 hash 的
`--asset` 覆盖。旧 mapper-disabled IOMMU case 保留。

### Checkpoint 回归

切片测试已迁入统一的 `checkpoint` 组，包含 v2 兼容、v3 原生 U/S、多核与
稀疏拓扑、raw 解压/恢复及 Linux 五段式场景。全部为手动 case，不参与 MR、
schedule、默认分支或 `--full` 自动选测。GitLab 点击 `bosc:checkpoint` 后独立
构建和执行；本地运行 `python3 tests/ci/bosc/ci.py all --group checkpoint`。
详见 [CHECKPOINT.md](CHECKPOINT.md)。Linux checkpoint 镜像已发布到锁文件
指定的 JF 版本目录，使用现有 JF 下载配置；也可提供锁定 hash 的离线输入。
发布及下载证据见 [ASSETS.md](ASSETS.md)。

## Virtio-video 专项

Virtio-video 已纳入统一 `ci.py all`，新增 6 个 MR 层级用例：QOM 生命周期、
双启动/reset 的 Linux 640 帧回环验收，以及四项 socket 故障。KMH/my-virtio
改动会按统一规则选测，默认本地全量、schedule/default branch 全量均包含视频组。
`bosc:build-video` 通过 `--enable-my-virtio` 构建独立 `bundle-video`；
`bosc:virtio-video` 执行测试，`bosc:report` 汇总缺结果、异常退出及验收失败。
普通 system profile 继续关闭 my-virtio。

只跑视频组：

```sh
python3 tests/ci/bosc/ci.py all --group virtio-video --jobs 8
```

普通 CI 使用 `images.lock.json` 中固定的 8 个 video guest 输入，
不重编 Linux/OpenSBI/workload。八项输入已于 2026-11-16 发布 JF；配置
`BOSC_CI_JF_BASE_URL`、`BOSC_CI_JF_TOKEN`，内网 HTTP 另需匹配的
`BOSC_CI_ALLOW_HTTP_ORIGIN`，即可按锁文件下载。离线也可通过
`--assets-dir` 或 `--asset ID=PATH` 提供精确匹配的输入；缺失/损坏会失败。
离线布局及独立重建工具见
[virtio-video/README.md](virtio-video/README.md) 和 [ASSETS.md](ASSETS.md)。

## Kunminghu checkpoint 专项

新增 `kmh-checkpoint` 组，包含 CPU/平台、virtio-blk 队列、错误输入和 Linux
ext4 四个单核用例、四个对应的双核用例，以及 16 核 CPU 短冒烟（共九个手动用例）。
GitLab 点击 `bosc:kmh-checkpoint`，或本地执行：

```sh
python3 tests/ci/bosc/ci.py all --group kmh-checkpoint --jobs 8
```

独立构建启用 my-virtio/Zstd，使用 512 MiB DDR。Linux 恢复后运行普通 shell 的
ls、O_DIRECT 读写、创建文件与 umount，再离线检查磁盘。镜像从固定 JF 输入取得；
逐项断言、覆盖边界、输入与清理方式见 [KMH-CHECKPOINT.md](KMH-CHECKPOINT.md)。

Kunminghu 手动组还包含 `kmh-checkpoint-cpu-v1`（VS/VU、混合 V、16 核）和
`kmh-checkpoint-h-stream`（外层双核 KVM、内层单 vCPU STREAM）。H + STREAM
工作负载固定输入已发布到 JF，正常 JF 配置下无需本地 `--asset` 覆盖；详见
[KMH-CHECKPOINT.md](KMH-CHECKPOINT.md#virtualized-cpu-and-h--stream-acceptance)。
