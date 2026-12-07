# VirtIO console 后端与多路输入输出 CI

通过现有 `ci.py` 的选测、固定资产、当前源码构建、worker、实时日志与报告执行，
不调用工作区 `test-artifacts` 的旧脚本。GitLab job 为 `bosc:virtio-console`，
独立构建 job 为 `bosc:build-console`，使用 `bundle-console/`。

## 用例及通过条件

| Case ID | 层级 | 验收 |
| --- | --- | --- |
| `virtio-console-backend` | MR | 从当前 vendored 库源码编译并运行 smoke；8 种端点集合、二进制 TX/RX、stdio 独占、重连、慢端点、文件偏移、RX 背压 |
| `virtio-console-config` | MR | QEMU 创建三种单端、三种双端、三端、none、external、fd；确认暂停、reset 不恢复执行、QMP 正常退出；拒绝 6 种无效选择 |
| `kmh-virtio-console-fanout` | MR | Linux PTY+Telnet+stdio 启动与交互，三端输出逐字节一致，分别输入 shell 命令、重连、768 字节并发原始输入 |
| `kmh-virtio-console-pty` | extended | Linux 单 PTY 输入输出 |
| `kmh-virtio-console-telnet` | extended | Linux 单 Telnet 输入输出与重连 |
| `kmh-virtio-console-stdio` | extended | Linux 单 stdio 输入输出 |
| `kmh-virtio-console-pty-telnet` | extended | Linux 双端输入合并、输出一致、重连 |
| `kmh-virtio-console-pty-stdio` | extended | Linux 双端输入合并、输出一致 |
| `kmh-virtio-console-telnet-stdio` | extended | Linux 双端输入合并、输出一致、重连 |
| `kmh-virtio-console-fd` | extended | QEMU 打开 host PTY 的输入/输出路径；通过 FD backend 与 Linux 交互 |
| `kmh-virtio-console-external` | extended | 通过第三路 QEMU serial socket 和 EXTERNAL 回调与 Linux 交互 |

普通 MR 对 KMH/console 相关修改选择前三项；default branch、schedule、full
包括 extended。显式 `--group virtio-console` 选择组内全部 11 项。
FD 与 EXTERNAL 测试的是独立模式，不意味着 `fd+pty` 等组合已支持。

Linux 每例为 `xiangshan-kunminghu`、1 hart、TCG、16 GiB；生成 DTB 的
`stdout-path` 必须为 `/soc/virtio0@310a0000`。VM 先暂停，连接选中的全部端点，
再经 QMP 恢复，捕获启动输出。内核 `hvc0` 为 SBI，交互用 `hvc1`。

guest `/init` 启动最小 shell 并输出 READY，不依赖 Bash/BusyBox 提示符。
shell 展开每次随机 token，CPU 集合必须为 `0`，`uname -r` 必须匹配固定内核；
每端输入的命令都须在每个输出出现执行结果，不能以输入回显作证。

原始输入阶段运行当前源码编译的 `/console-probe`，将终端改为 raw，等待每端
256 字节。宿主线程同时发送互不重叠的字节序列，验证源内顺序、准确总长度及
guest 返回的原始字节在所有端点相同，包含 NUL/IAC。Telnet 的协商和 IAC 使用
跨 socket read 的解码状态；比较解码后的字节，原网络字节另存。

每个 case 必须正常 QMP 退出，超时/异常只清理本次 QEMU；worker 外层 deadline
仍可以清理其继承进程组。选中结果缺失、缺检查、输入源遗漏、hash/内核不匹配、
输出不一致、异常退出都阻塞最终 JSON/JUnit 报告。

## 构建与固定输入

独立 `console` profile 启用 `--enable-my-virtio`，基础 system profile 仍关闭
my-virtio。构建纳入 `BACKEND_CONSOLE=y`，编译当前 vendored 库 smoke；Linux
用例还需 `riscv64-linux-gnu-gcc/objcopy/ld` 编译静态 guest probe 和包装 kernel。
这是构建测试程序，不重新构建 Linux 或 OpenSBI。

Linux 复用现有 `images.lock.json`，不增加或发布新资产：

- `iommu_kernel`：已固定的 Linux Image，含 HVC SBI 和 VirtIO console 驱动。
- `video_socket_firmware`：已固定的 OpenSBI fw_dynamic；名称来自已有资产，
  本组不启用 video 设备。
- `kmh_checkpoint_initrd`：提取并校验其中的静态 RV64 BusyBox；生成确定性的
  外部 initramfs，加入本组 `/init` 和当前源码的 probe。

原 Image 保持锁定 bytes，通过 ELF 包装固定入口 `0x80400000`，避免 raw Image
与不同 QEMU 加载地址的差异。kernel/CPIO 等较大中间文件保留在当前 run 的
`scratch/<case>/`，不混入结果日志 artifacts。无需 pmem/rootfs，不能把该组
PASS 解释为基础 Linux 用例的 pmem/overlay root 验收。

## 运行与证据

在 QEMU checkout 根目录执行，选用新的 work-dir：

```bash
python3 -m unittest discover -s tests/ci/bosc -p test_ci.py -v
python3 tests/ci/bosc/lint_ci.py
python3 tests/ci/bosc/ci.py all --work-dir /absolute/new-console-run \
  --case virtio-console-backend --case virtio-console-config \
  --case kmh-virtio-console-fanout --jobs 8 \
  --cache-dir /srv/bosc-ci/cache/assets
```

组内全测用 `all --group virtio-console`；完全离线时按现有框架提供
`--assets-dir` 与 `--dependencies-dir`。既有缓存也必须通过锁定 hash 校验。

每例 `results/<case>/` 保存 `result.json`、`assets.json`、`command.json`、
`process.json`、`cleanup.json`、`qemu.log`、`uart0.log`、端点原始 `.log`，
Linux 另有解码流、DTB/DTS 和 shell probe。配置矩阵各子次启动在 `config-*/`。
命令中含临时 QMP socket 和外部继承 FD，不能直接复制到另一个终端；使用上述
标准 case 入口重新生成端点和输入。`reports/virtio-console/` 或 `reports/all/`
保留汇总、逐项检查与 JUnit，记录构建 bundle 及输入 SHA256。

这些用例覆盖 my-virtio-console；不代表 QEMU 原生 UART、XSV/VCS/PLDM 或在线
GitLab Runner 已验收。实际慢端点溢出与 RX 背压由库 smoke 覆盖，Linux 小流量
交互本身不能证明这些边界。
