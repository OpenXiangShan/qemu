# virtio-netctl：用户态 VDE 网络部署与管理

`virtio-netctl` 用一份 JSON 配置部署和管理共享 VDE 网络。网络独立于
QEMU、VCS、FPGA 设备存在：先启动网络，设备后端再连接本机交换机；停止一个
设备不会停止其他设备正在使用的网络。

工具使用 Linux、Python 3.8+ 标准库和 OpenSSH，不需要 pip、root、TAP、
宿主 bridge、iptables 或 systemd。当前不提供 systemd unit 或开机自启配置。

## 1. 管理的进程

```text
宿主 A                                      宿主 B
监督进程 A                                  监督进程 B
  ├─ vde_switch A ← 本机多个设备后端            └─ vde_switch B ← 本机多个设备后端
  ├─ vde_plug + slirp 共享网关
  └─ vde_plug A ── SSH ── vde_plug B ───────────────┘
```

- 每个宿主、每个网络实例一份监督进程和交换机。
- 同一网络只部署一份共享 slirp 网关，可配置在任意参与节点。
- 每条跨机链路指定唯一发起方。它监督本地 plug 和 SSH；SSH 在对端执行
  受管理的端点，端点登记 PID 后 `exec vde_plug`，没有额外常驻 Python 端点。
- 同一宿主上的两个测试节点可以用 `vde_plug SWITCH_A SWITCH_B` 连接。
- 配置拒绝重复链路和二层环路。多宿主通常配置成以网关节点为中心的树。
- 本工具只管理网络进程。QEMU、仿真器、FPGA 宿主程序及 guest 的生命周期
  由各自原有启动流程管理。

my-virtio 的 **VDE 客户端**已经静态合入 `libMyVirtio_backend.a`。本工具管理的
外部交换机和网关仍使用独立运行包，网关动态加载
`libvdeplug_slirp.so → libvdeslirp.so.0 → libslirp.so.0`。

## 2. 准备外部运行包

控制端需要一份与目标宿主兼容的用户目录运行包，例如：

```text
runtime/usr/
├── bin/vde_switch
├── bin/vde_plug
└── lib/x86_64-linux-gnu/
    ├── libvdeplug.so.*
    ├── libvdeplug_mod.so.*
    ├── libexecs.so.*
    ├── libvdeslirp.so.*
    ├── libslirp.so.*
    └── vdeplug/libvdeplug_slirp.so
```

只有 my-virtio-lib 的编译产物还不足以提供这些外部工具，需要先准备运行包。
下面的命令适用于 **Ubuntu 24.04、x86_64（amd64）** 控制端，使用已经配置好的
APT 软件源和包索引，将软件包下载、解包到自己的 home 目录，全程不需要 root。
控制端需已有 `apt`、`dpkg-deb`；这些命令不执行系统安装，也不运行包维护脚本。

```bash
VDE_RUNTIME_ROOT="$HOME/.local/share/my-virtio-vde-runtime"
mkdir -p "$VDE_RUNTIME_ROOT/packages" "$VDE_RUNTIME_ROOT/runtime"

(
  set -e
  cd "$VDE_RUNTIME_ROOT/packages"
  apt download \
    vde-switch vdeplug libvdeplug2t64 libexecs1 \
    libvdeplug-slirp libvdeslirp0 libslirp0

  for pkg in ./*.deb; do
    dpkg-deb -x "$pkg" "$VDE_RUNTIME_ROOT/runtime"
  done
)
```

完成后，示例配置里的 `/path/to/private/runtime/usr` 就替换为下面的路径。
`runtime.source` 支持 `~`，由控制端展开：

```json
"runtime": {
  "source": "~/.local/share/my-virtio-vde-runtime/runtime/usr",
  "lib_dir": "lib/x86_64-linux-gnu"
}
```

在同一终端检查关键文件和动态库依赖：

```bash
VDE_RUNTIME_USR="$VDE_RUNTIME_ROOT/runtime/usr"
VDE_RUNTIME_LIB="$VDE_RUNTIME_USR/lib/x86_64-linux-gnu"

test -x "$VDE_RUNTIME_USR/bin/vde_switch"
test -x "$VDE_RUNTIME_USR/bin/vde_plug"
test -f "$VDE_RUNTIME_LIB/vdeplug/libvdeplug_slirp.so"

for target in \
  "$VDE_RUNTIME_USR/bin/vde_switch" \
  "$VDE_RUNTIME_USR/bin/vde_plug" \
  "$VDE_RUNTIME_LIB/vdeplug/libvdeplug_slirp.so"; do
  LD_LIBRARY_PATH="$VDE_RUNTIME_LIB" ldd "$target"
done
```

`test` 成功时不输出内容；`ldd` 输出应没有 `not found`。如果 `apt download`
提示找不到包，先检查控制端的 Ubuntu 软件源和包索引，其中 VDE 包位于
`universe`。其他发行版、架构应使用匹配的软件包或自行源码构建，并相应调整
`runtime.lib_dir`。目标宿主仍需提供兼容的 libc、GLib 等系统库，控制端的
`ldd` 检查通过不代表不兼容的远端也能运行。

`runtime.source` 指向上述 `runtime/usr`。`up` 自动将两个可执行文件、指定
库目录和工具自身打包，按内容 SHA256 发布到各宿主的用户目录。正常重跑会
复用同一内容版本，不重复启动进程。因此只需在控制端准备一份运行包，不需要
在每个远端重复下载。运行包限制为 64 MiB，请使用整理过的私有目录，避免将
整个系统 `/usr` 当作运行包。

本工作区已使用的运行包为：

```text
/nfs/home/guoyaxing/my-workspace/test-artifacts/vde-net-20261206/runtime/usr
```

这是本地实验路径，不是仓库自带依赖。配置中不保存 SSH 密码；运行包也不包含
guest 内核、固件、磁盘镜像或 QEMU 二进制。

## 3. 配置与一键启动

从库仓库根目录执行：

```bash
NETCTL="$PWD/tools/vde-net/virtio-netctl"
mkdir -p "$HOME/.config/my-virtio-net"
CONFIG="$HOME/.config/my-virtio-net/lab77.json"
cp tools/vde-net/examples/two-hosts.json "$CONFIG"
```

编辑配置中的 `runtime.source` 和 SSH 目标。单机多个设备共用
一个交换机时，使用 [examples/local.json](examples/local.json)；两台服务器
使用 [examples/two-hosts.json](examples/two-hosts.json)。后者默认在
`172.19.20.32` 运行控制命令，以 `guoyaxing@172.28.9.106` 为远端。

配置主要字段：

| 字段 | 含义 |
| --- | --- |
| `version`、`name` | 当前格式版本为 1；网络名用于实例隔离 |
| `runtime.source` | 控制端的运行包目录，相对路径基于配置文件所在目录；支持控制端环境变量和 `~` |
| `runtime.lib_dir` | 相对 `source` 的库目录，例如 `lib/x86_64-linux-gnu`；省略时根据 slirp 插件定位 |
| `nodes` | 节点表；每个节点选择 `local: true` 或一个 `ssh` 登录目标 |
| `nodes.*.python` | 目标节点的 Python 命令，默认 `python3` |
| `nodes.*.install_dir` | 默认 `~/.local/share/my-virtio-net`；`~` 在该节点展开 |
| `nodes.*.run_dir` | 可选的运行目录，默认 `~/.my-virtio-net/网络名/节点名`；`~` 在该节点展开，部署时自动创建 |
| `ssh_options` | 全局 SSH 参数列表；节点也可追加自己的列表 |
| `links` | `from` 是链路发起节点，`to` 是对端；同一链路只写一次 |
| `gateway` | 网关节点、IPv4 地址/前缀、DHCP 起始地址、虚拟 DNS，可选 TCP 转发 |
| `guests` | 兼容旧版 `env CONFIG --guest NAME` 的设备配置；新流程使用独立 EP 记录，不影响网络部署签名 |
| `ready_timeout` | 等待各组件就绪的秒数，默认 30，允许 1–300 |

`local` 始终指运行控制命令的宿主，不是自动按 hostname 匹配。集中从同一台
控制端操作同一份配置。`install_dir`、`run_dir` 使用绝对路径或 `~/` 路径。
默认将交换机接口、管理 socket、状态和日志放在 home 下的隐藏目录，EP 使用
`~/.my-virtio-net/网络名/节点名/sw` 的展开后绝对路径接入。例如：

```text
~/.my-virtio-net/lab77/host32/
├── sw/                 # EP 的 VDE 接入目录，运行时包含 ctl 等 socket
├── management.sock     # 交换机管理 socket
├── network.json        # 本节点接入信息，供 ep 命令读取
├── virtio-netctl        # 指向已发布工具的稳定入口
├── eps/                # EP 身份记录，设备离线后保留
├── owner.json          # 网络、节点和用户归属
├── desired.json        # 部署配置
├── state.json          # 进程状态
└── *.log               # 监督进程和组件日志
```

部署自动创建运行目录并设置为 `0700`；无需 EP 自己建立或删除。home 可以位于
支持 UNIX socket 的 NFS 文件系统，但各服务器必须使用独立的节点目录，且 EP
只能连接本机进程创建的 socket；共享文件路径不能代替 plug/SSH 跨宿主链路。
路径过长会在部署前报错，可用 `run_dir` 指定更短的目录。
交换机重启或停止时，工具先将旧接口目录移入 `.retired-switch-*`，再恢复固定
接入路径；NFS 上仍被旧 EP 打开的 `.nfs` socket 延迟清理，不强制终止 EP。
旧后端关闭后由监督进程定期回收，或再次执行 `down` 清理。

从旧版 `/tmp` 默认目录迁移时，先用显式指定旧 `run_dir` 的配置执行 `down`，
再切换到新目录执行 `up`，并更新 EP 的连接路径、重建后端连接。

IPv4 地址、MAC、转发端口会校验；连接同一网络的 guest 不可使用相同 MAC/IP。
示例静态 guest 地址 `.11`、`.12` 放在 DHCP 起始地址 `.100` 之前。

准备好 SSH 认证后执行：

```bash
"$NETCTL" up "$CONFIG"
"$NETCTL" status "$CONFIG"
"$NETCTL" status "$CONFIG" --json
"$NETCTL" commands "$CONFIG"
```

`up` 自动发布运行包、启动监督进程和交换机、启动网关与链路，再等待各节点
就绪。初次启动失败时，只回收本次新启动的节点，不停止此前已经运行的节点。
重复 `up` 复用原有 PID。运行中的配置或工具版本发生变化时，拒绝直接替换；
应在合适时间显式 `down`，再应用新配置并重新接入设备。
修改节点列表或运行目录前，先用原配置停止网络；保留启动时的配置，避免新配置
遗漏旧节点，导致无法从新配置发现那些节点上的服务。

`READY` 表示进程、交换机 socket、SSH 端点以及已记录的重新接入要求都满足
检查条件，**不代表已经替用户执行 guest 互 ping 或外网验收**。

### SSH 认证

默认使用 `BatchMode=yes`，支持已有密钥、ssh-agent 或已认证的 ControlMaster。
先确认控制端能以非交互方式执行远端命令。示例使用直连，所以包含
`-o ProxyCommand=none`；需要跳板机时按实际环境修改。

只有密码认证时，可以先手工建立认证连接，密码由 SSH 正常提示输入：

```bash
mkdir -p "$HOME/.my-virtio-net"
AUTH_DIR=$(mktemp -d "$HOME/.my-virtio-net/auth.XXXXXX")
ssh -M -N -f -S "$AUTH_DIR/master" -o ControlPersist=3600 \
  -o ProxyCommand=none guoyaxing@172.28.9.106
```

然后在配置 `ssh_options` 中追加 `"-S", "/实际home/.my-virtio-net/auth.实际后缀/master"`。JSON 中填写
展开后的路径，不会在 SSH 参数中自动展开 shell 变量。这个认证连接由用户
建立，`down` 不会关闭它；使用结束后可以执行：

```bash
ssh -S "$AUTH_DIR/master" -O exit guoyaxing@172.28.9.106
```

远端到远端的链路由 `from` 节点发起，该节点也必须能认证到 `to`；相关 SSH
路径和参数在发起节点解释。通常让本地控制/网关节点发起所有跨机链路最简单。
SSH 会话断开后由监督进程退避重试，不会弹出密码交互窗口。

### 当前运行包的容量边界

本次使用的外部 libslirp 4.7.0 运行包实测只有 **16 个 DHCP 租约条目，整个网络
共享**。从 `.100` 开始时依次提供 `.100` 到 `.115`，第 17、18 个不同 MAC
没有收到 OFFER。EP 配置登记不占租约，但离线也不立即释放旧 MAC 的租约。
需要更多 EP 时不能只扩大子网或增加 switch；DHCP 容量需要另外扩展，或采用
明确规划的静态地址。网关重启清空内存租约表后，现有 guest 应先续租再加入新客户端。

当前 VDE switch 默认 32 个端口，每个 EP、跨机 plug 和共享网关连接都会占用
端口，32 个端口不等于可连接 32 个 EP。首版部署工具未增加端口容量配置。

## 4. 部署后独立管理 EP

EP（Endpoint）对应一张虚拟网卡及其宿主侧 VDE 后端连接。`ep create` 只保存
身份，不启动设备；启动原 QEMU/FPGA/PLDM/VCS 程序才建立连接，关闭程序释放连接。
各节点可独立创建 EP，控制端不必在线，EP 操作也不通过 SSH 查询其他服务器。

部署后，在各服务器使用本节点的稳定工具入口。例如 host32：

```bash
NETCTL="$HOME/.my-virtio-net/lab77/host32/virtio-netctl"
"$NETCTL" ep create --network lab77 --name qemu32 --kind qemu
"$NETCTL" ep env --network lab77 --name qemu32

eval "$("$NETCTL" ep env --network lab77 --name qemu32)"
```

host106 将入口中的节点名改为 `host106`，在当地创建自己的 EP。名称查找只选择
当前宿主和用户的 `network.json`，共享 NFS home 不会把远端描述文件当成本机。
同机同网络存在多个节点时加 `--node NODE`。自定义 `run_dir` 时，`--network`
也可直接传入该目录下 `network.json` 的绝对路径。

`network.json` 由部署工具生成，保存实际 socket 绝对路径、网络地址、网关、DNS、
DHCP 模式和本节点 MAC 前缀；`ep env` 将它与 `eps/NAME.json` 的身份合并。
QEMU、VDE switch 和 guest 都不直接读取该 JSON。网络 `down` 保留这些文件，
再次 `up` 可继续使用。描述文件中的配置不表示网络当前一定就绪。

工具按网络、节点生成不同 MAC 前缀，在节点锁内分配并持久化后缀；同名同类型
重复创建返回原 MAC，不同类型报错。删除记录后不立即重用旧 MAC。EP 记录和
旧版 `guests` 均不进入网络部署签名，增删身份不重启共享服务。

`ep env` 默认输出可供 shell 使用的 `export`，`--json` 输出对应键值：

| 输出 | 用途 |
| --- | --- |
| `VIRTIO_NET_BACKEND` | `vde` |
| `VIRTIO_NET_VDE_URL`、`VIRTIO_NET_MAC` | 各平台已有后端配置接口的输入 |
| `VIRTIO_NET_NETWORK`、`VIRTIO_NET_NODE`、`VIRTIO_NET_EP` | 身份信息 |
| `VIRTIO_NET_ADDRESS_MODE` | 有共享网关时为 `dhcp`，纯二层网络为 `none` |
| `VIRTIO_NET_IPV4` | DHCP 下为空，实际地址在 guest 内查询 |
| `VIRTIO_NET_GATEWAY`、`VIRTIO_NET_DNS` | 网络公共信息 |
| `VIRTIO_NET_QEMU_MACHINE` | QEMU machine 网络参数片段，不覆盖其他设备选择 |

### QEMU 启动及 guest DHCP

下方使用一段式 `-bios fw_payload.bin` 启动，直接使用前面 `ep env` 导出的
网络参数；工具不托管 QEMU 进程。`fw_payload.bin` 应已打包 Linux、initramfs
和匹配的设备树，设备树中的网卡地址及中断应与 QEMU 的设备布局一致。
Kunminghu 的 `my-virtio-devices` 列表须包含 `net`，设备顺序也应与固件内设备树
一致。下方单网卡示例显式设置为 `net`；已有其他设备时保留自己的完整列表。
导出的网络片段不会替换这份列表。

在已执行 `eval "$("$NETCTL" ep env --network lab77 --name qemu32)"` 的
同一宿主终端启动：

```bash
QEMU=/path/to/qemu-system-riscv64
FW=/path/to/fw_payload.bin
env -u LD_LIBRARY_PATH -u VDEPLUGIN_PATH -u LD_PRELOAD \
  "$QEMU" \
  -M "xiangshan-kunminghu,generated-dtb=off,autotest-dtb=off,dw-pcie=off,iommu-sys=off,my-virtio-devices=net,$VIRTIO_NET_QEMU_MACHINE" \
  -accel tcg,thread=single -cpu xiangshan-kunminghu -smp 1 -m 16G \
  -bios "$FW" \
  -display none -serial mon:stdio -no-reboot
```

启动后，在**宿主**运行：

```bash
"$NETCTL" ep env --network lab77 --name qemu32 --guest-script
```

将输出整段粘贴到 **guest shell** 执行，或保存、传入 guest 后用 `sh` 执行。
输出是一个独立 shell 子进程块，包含 udhcpc 租约处理脚本；检查 `udhcpc` 和 `ip`，
在 `/run/my-virtio-net` 写入本接口的 hook/PID 文件，申请 DHCP、应用地址和默认
路由、写入 DHCP 返回的 DNS，客户端继续后台续租。重复执行复用已有客户端，
地址申请失败返回非零。重复执行会保留客户端 PID、更新 hook 并触发续租。
`--interface NAME` 可以选择其他 guest 网卡。
默认采用 DHCP 返回的 DNS。如果宿主上游 DNS 不可用，可显式覆盖 guest DNS：

```bash
"$NETCTL" ep env --network lab77 --name qemu32 --guest-script --dns 114.114.114.114
```

`--dns` 可重复指定多个 IPv4 解析器，仍然由 DHCP 配置 IP 和路由；工具不修改
宿主 `/etc/resolv.conf`，也不替用户选择默认公共 DNS。上例解析器需在自己的
网络中验证可达。替换脚本后再次执行，会续租并应用新的 DNS 配置。
先确保 guest 已挂载 `/proc`、`/sys`、`/dev`，且提供可写的 `/run`、`/etc/resolv.conf`。

这不修改原始 Image、DTB 或开机初始化，也不会自动登录 guest 执行脚本。
DHCP 服务来自共享 slirp 网关，跨机请求通过已有二层链路到达。网关进程重启
会丢失其内存租约表；应先在现有 guest 重新执行脚本续租，再引入新 DHCP 客户端。
MAC 保留，但
IP 允许变化；可用 `ip -4 addr show eth0` 查看当前租约地址。

### 状态、下线及再次上线

```bash
"$NETCTL" ep list --network lab77
"$NETCTL" ep status --network lab77 --name qemu32 --json
```

`ep status` 通过本地交换机管理 socket 的 `port/print` 查询真实后端连接，按
连接描述中的 MAC 匹配。后端使用 VDE 原有的描述字段，不修改第三方 VDE
源码、不改变数据帧。即使 guest 没发包，也能显示连接；不依赖会老化的 MAC 表。

| 状态 | 含义 |
| --- | --- |
| `connected` | 当前有一个匹配的后端连接，附端口、端点、宿主 PID |
| `offline` | 管理查询成功，当前没有匹配连接 |
| `conflict` | 同一身份有多个连接，检查重复启动的设备 |
| `unknown` | 管理查询失败，或有无法关联 MAC 的旧客户端 |
| `network-down` | 网络进程和接口已停止，身份仍保留 |

没有 MAC 描述的旧后端、未登记的后端连接单独列在 `unidentified_connections`。
`ep status` 仅在 `connected` 时退出 0，其余状态退出 1；`ep list` 返回完整清单。
这些状态不证明 guest 已获得 DHCP 地址或可以 ping；IPv4 显示为未知，不从配置
或连接描述中编造租约地址。新状态识别要求使用更新后重新编译的后端。

停止 QEMU 即完成下线，原记录保留；用同一环境再次启动、在 guest 申请 DHCP
即可重新上线。无需调用网络 `down/up`，其他 EP 和共享服务继续运行。
明确不再使用该身份时执行：

```bash
"$NETCTL" ep remove --network lab77 --name qemu32
```

仍连接、连接冲突或状态无法确认时拒绝删除，不强杀设备进程。网络完整停止后
可以删除身份。只在某个 EP 下线时，不要停止共享 switch 或 SSH 链路。

### 旧版配置导出

旧 `env CONFIG --guest NAME` 仍可用于手动 MAC/IP 配置；新流程推荐前面的
`ep create/env`，上面的 QEMU 命令可直接消费两者导出的变量。

以下旧命令仅适用于仍包含相应 `guests` 记录的旧配置；新示例请使用前面的 EP 命令：

```bash
"$NETCTL" env "$CONFIG" --guest qemu32
"$NETCTL" env "$CONFIG" --guest qemu106 --json
eval "$("$NETCTL" env "$CONFIG" --guest qemu32)"
```

输出 `VIRTIO_NET_VDE_URL`、`VIRTIO_NET_MAC`、`VIRTIO_NET_IPV4`、
`VIRTIO_NET_GATEWAY`、`VIRTIO_NET_DNS`，以及 QEMU machine 参数片段
`VIRTIO_NET_QEMU_MACHINE`。远端设备的输出使用远端 socket 路径，应在远端
设备启动环境中使用。

VCS/FPGA 的宿主侧接入程序使用同样的 switch 路径和 MAC，将它们传给各自已有
的 my-virtio 配置接口。工具不替这些前端新增命令行属性，也不替 guest 配 IP。
当前 VDE 后端接受本地路径和 `vde://` 路径；共享网关的 `slirp://` URL 不应
传入设备后端。

guest 使用自己的 DHCP 客户端取地址，或配置静态地址。例如第一个 guest：

```sh
export PATH=/sbin:/usr/sbin:/bin:/usr/bin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev
ip link set lo up
ip link set eth0 mtu 1500 up
ip addr replace 10.77.0.11/24 dev eth0
ip route replace default via 10.77.0.2
printf 'nameserver 10.77.0.3\n' >/etc/resolv.conf
```

另一个 guest 使用 `.12`。宿主首选 DNS 若返回 SERVFAIL，可以在确认可达后
配置其他 DNS；测试环境中 `114.114.114.114` 可用，其查询仍通过 slirp UDP。

`10.77.0.2` 表示共享网关所在宿主的别名。访问另一台宿主使用其真实 IP，
例如 `172.28.9.106` 和该宿主实际监听的服务端口。

## 5. 裸命令、状态和故障恢复

`commands` 按当前配置展开各节点的 VDE 命令、私有库环境和链路命令；它只读取
配置/状态，不部署或启动服务。已运行实例的实际 argv 以 `status --json` 中的
`units` 为准；配置一致时两者相同。输出引用按 SHA256 发布的目录，手工执行前先
用 `up` 发布运行包。同一节点上的交换机由监督进程保持 stdin pipe 打开，
因此以普通前台方式运行；手工复制时可在终端前台运行，后台使用可改为
`vde_switch -d -p /path/to/pid`，并自行管理进程，避免与受管理实例重复启动。

网关 URL 中 `addr='10.77.0.2/24'` 的内部引号由工具保留。链路命令包含
`vde_plug -- ... = ssh ...`，其中 `--` 防止 plug 错误解析 SSH 的选项。
SSH 远端先通过 `_endpoint` 登记所属网络和 PID，再执行真正的远端
`vde_plug SWITCH`。

每个运行目录保留：

```text
owner.json          网络、节点及 UID 标记
desired.json        本节点的已应用配置
state.json          监督进程、组件 PID/启动时刻、心跳、重启次数和状态
supervisor.log      监督进程错误
switch.log          交换机日志
gateway.log         本节点有网关时的插件日志
link-*.log          本节点发起的链路日志
endpoints/          SSH 对端进程记录
sw/                 本机交换机 socket
```

工具使用 PID、Linux boot ID 和进程启动时刻检查身份，避免陈旧 PID 文件误杀
复用同一 PID 的其他进程。它只接受属于该网络/节点的运行目录。

| 故障 | 行为 |
| --- | --- |
| 网关或链路退出 | 以 1、2、4…秒退避重启，最长间隔 15 秒；保留交换机和设备 |
| 交换机退出 | 重启交换机及其附属服务，并记录 `needs_device_reconnect` |
| 监督进程被 SIGKILL | 单元主进程通过 Linux parent-death signal 退出；再次 `up` 清理遗留记录并重建本节点，提示设备重新接入 |
| 配置或工具版本变化 | 运行中的实例保持原样，`up` 拒绝隐式替换 |
| 启动部分失败 | 回收这次新启动的节点，保留已经存在的正常实例 |

网关重启后已有 NAT 连接可能中断，新连接可重新建立。交换机重启后，当前
my-virtio VDE 客户端**不会自动重新连接**。监督进程只恢复网络服务，不能修复
设备内部已经失效的 VDE 连接；需要重新创建对应后端。本轮 QEMU 验证采用
重启受影响实例的方式恢复；VCS/FPGA 需要按各自前端生命周期处理并另做验证。

恢复设备连接后，显式确认并清除提示：

```bash
"$NETCTL" ack-reconnect "$CONFIG" --node host106
"$NETCTL" status "$CONFIG"
```

`ack-reconnect` 只确认操作者已处理设备接入，不执行 guest 重启或证明流量恢复。
应再执行 guest 互 ping。组件已恢复但仍待设备重新接入时，`up` 保留已恢复的
网络并返回非零，不将它当作启动失败回滚。

`up/status` 返回 0 表示 READY，1 表示未就绪或需要设备重新接入；参数错误、
认证/部署失败、等待就绪超时返回 2。`down` 返回 0 表示已停止，1 表示部分
节点操作失败；仍会尝试停止其他可达节点。`--json` 适合启动脚本读取。

## 6. 停止和清理

```bash
"$NETCTL" down "$CONFIG"
"$NETCTL" down "$CONFIG" --node host106
```

完整 `down` 回收网络的监督进程、交换机、网关、链路及登记的远端端点。
重复执行有效；它不会终止 QEMU 或 FPGA 宿主程序，已有设备会失去网络接入。
单节点停止会导致连接该节点的链路暂时重试，不等同于完整网络停止。

停止后保留小型状态和日志，便于诊断。确认进程全部退出且已保存所需日志后，
可删除本网络专属运行目录。安装缓存中的 `releases/SHA256` 可能被其他网络
实例共用，只有确认不再被使用的版本才能删除。工具不会自动清空用户目录或
删除仍在使用的运行包。

后台服务在部署命令退出后继续运行；退出全部登录会话后是否保留，还受宿主
会话/作业管理策略影响。当前没有配置 linger 或跨重启自启。

## 7. 验证

真实 VDE 生命周期回归，运行时指定自己的运行包：

```bash
make BACKEND_NET=y
mkdir -p build/tests
cc -Ibackend tools/vde-net/tests/backend_client.c output/libMyVirtio_backend.a \
  $(pkg-config --libs glib-2.0) -pthread -o build/tests/vde_backend_client
VDE_NET_RUNTIME=/path/to/private/runtime/usr \
VDE_NET_TEST_CLIENT="$PWD/build/tests/vde_backend_client" \
  python3 tools/vde-net/tests/test_netctl.py -v
```

未设置 `VDE_NET_RUNTIME` 时只执行配置和 PID 身份检查，真实 VDE 用例会明确
显示 skipped。设置后还会检查只读命令、确定性运行包、重复启停、网关/链路
重启、交换机重启提示、监督进程 SIGKILL 后恢复、失败回滚和多网络隔离。所有
测试使用专属临时目录，结束后停止进程并清理测试运行包。EP 用例还覆盖
并发身份分配、描述文件归属、离线参数导出、真实空闲连接、重复连接及拒绝在线删除。
未设置 `VDE_NET_TEST_CLIENT` 会明确跳过三项真实后端连接测试。
真实生命周期测试目录创建在当前 home，以覆盖 NFS socket 的故障恢复及延迟清理。

实际 guest 验收应分别测试：

```sh
ping -c 10 -W 3 10.77.0.12
ping -c 3 -s 1472 -W 3 10.77.0.12
busybox nslookup example.com
wget -T 15 -q -O - http://example.com/
```

对端做反向 ping。访问宿主还应建立实际 HTTP 服务并校验返回内容，覆盖两台
宿主真实 IP 和网关别名。`READY` 与旧的 fixture 端口都不能代替这一步。

通过 slirp ping 宿主/公网是另一项能力，受宿主非特权 ICMP 权限限制；当前
工具没有增加 ICMP Echo 代理，也不修改 `ping_group_range`。TCP/UDP 出口
成功不代表外部 ping 成功。

若测试镜像以 `rdinit=/bin/sh` 启动，初始 shell 是 PID 1，可能没有控制终端，
导致 Ctrl-C 不能中断 ping。使用带次数/超时的测试，或在配置网络后切换到
BusyBox init/getty，让 guest shell 获得控制终端。
自动化连接 socket UART 时持续读取数据，不能只观察日志文件，否则可能因
socket 缓冲区写满而卡住启动输出。

### 2026-12-06 验收记录

| 验证 | 结果 |
| --- | --- |
| 配置、PID 身份、只读命令、真实 VDE 生命周期回归 | 10 项通过，未跳过真实 VDE 用例 |
| `172.19.20.32` 与 `172.28.9.106` 的自动部署 | 通过；两端普通用户，网络进程 `CapEff=0` |
| 两个真实 `xiangshan-kunminghu` guest | 29 项检查通过，两端使用相同静态 VDE 客户端 QEMU 二进制 |
| guest 间通信 | 双向各 10 次 ping、各 3 次 1472 字节 ICMP payload，均为 0% 丢包 |
| slirp 插件出口 | 两个 guest 分别访问两台宿主真实 IP、网关别名、DNS 和外网 HTTP，校验成功 |
| 杀死链路或网关 | 自动恢复；保留原交换机和 QEMU，流量复测通过 |
| 杀死远端交换机 | 报告需要设备重连，观察到旧 guest 连接失效；重建受影响 QEMU、确认重连后互 ping 恢复 |
| 停止网络 | 两台 QEMU 保持运行，随后由测试单独停止；网络进程及测试认证连接全部退出 |

本工作区的证据位于 `test-artifacts/vde-netctl-20261206/`，包括
`lifecycle-tests.log`、`guest-acceptance.json`、`capabilities.json`、
`dns-proof.json` 和 `cleanup.json`。早期失败或修正前的记录有独立文件名，
不作为最终 PASS。工具主程序验收时的 SHA256：

```text
f0fff1fbb1decb5166cbaa632227f82c7470ac591db7ec5fbfe76e63c57b84b6
```

本轮未执行 VCS/FPGA guest 运行验收。测试使用的远端 QEMU 副本、私有运行包
和临时目录均已删除，保留日志及来源记录；现有镜像和用户原有服务未改动。

### 2026-12-07 EP 与 DHCP 验收

- 16 项配置、并发分配及生命周期回归通过，真实 VDE 用例在当前 NFS home 下执行。
- 两台服务器 `172.19.20.32`、`172.28.9.106` 使用新静态后端 QEMU，52 项检查通过。
- 使用本地 `network.json` 创建 EP、导出参数，guest 实际通过 DHCP 得到不同 IP，
  验证地址、默认路由、DNS 写入、客户端续租和重复初始化不叠加客户端。
- 验证空闲时的真实连接、在线删除拒绝、QEMU 下线重启后 MAC 保留，以及网络
  `down` 不终止 QEMU；交换机重启后重建后端恢复通信，NFS 旧 socket 延迟清理。
- 两端双向普通和完整 MTU ping、两台宿主真实 IP HTTP、共享网关别名、DNS、外网
  HTTP 均通过；网络及 QEMU 进程为普通 UID，`CapEff=0`，QEMU 不映射 VDE 动态库。
- DHCP 返回的默认 DNS 代理因宿主上游对 `example.com` 返回 SERVFAIL；验收保留
  该诊断，使用生成脚本的 `--dns 114.114.114.114` 显式覆盖后解析及外网 HTTP 通过。
- 故障验收在重启网关后先对已有客户端续租，并始终检查两端 IP 不同，避免重复
  地址造成自 ping 假通过。真实运行包的 16 条 DHCP 容量另有独立报文验证。

证据位于工作区 `test-artifacts/vde-ep-20261207/`。其中 `attempt*` 为过程失败
诊断，不作为最终通过记录；最终以 `guest-acceptance.json`、生命周期日志和
`provenance.json` 为准。本次没有 FPGA、PLDM、VCS 实机验收。
