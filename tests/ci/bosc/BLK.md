# VirtIO MMIO blk 换盘 CI

正式入口为 `ci.py` 的 `virtio-blk` 组，使用独立 `blk` profile、`bundle-blk/`
和 GitLab 的 `bosc:build-blk` / `bosc:virtio-blk` job。普通 system profile
继续关闭 my-virtio；本组启用 my-virtio，关闭 QEMU 原生 VDE/slirp，网络由
my-virtio-net 自带的 slirp 后端提供。

| MR case | 测试内容 | 子检查数 |
| --- | --- | ---: |
| `virtio-blk-backend` | 当前库的 legacy/modern split/packed、候选/fsync 回滚、I/O/分配失败、FLUSH、checkpoint 和 64 位容量 | 1 |
| `kmh-virtio-blk-replace-legacy` | Linux legacy split 的完整换盘流程 | 8 |
| `kmh-virtio-blk-replace-packed` | Linux packed 的完整换盘流程，重绑后核对协商位 | 8 |

共三个执行单元、17 个子检查，全部成功时报告有 20 个 PASS 行（含三个 case
容器），不是 20 次 guest 启动。

```sh
python3 tests/ci/bosc/ci.py all --group virtio-blk \
  --work-dir /absolute/new-blk-run --jobs 8 \
  --cache-dir /nfs/home/guoyaxing/ci-bosc/cache/assets
```

离线镜像和原生依赖使用通用的 `--assets-dir`、`--asset`、`--dependencies-dir`，
仍校验锁定大小/hash。不重建或发布内核/固件，不部署 VDE/K3s。

## 固定输入与构建

复用 `images.lock.json` 已发布的三项输入，不新增 JF 资产：

- `iommu_kernel`：包含 blk/net/ext4 驱动，回应必须匹配锁定 kernel release。
- `video_socket_firmware`：OpenSBI fw_dynamic；本组不启用 video 设备。
- `vde_guest_initrd`：只复用锁定的网络 BusyBox 和配套 RV64 动态库，不启动 VDE。

构建当前源码的 `virtio-blk/guest.c` 为静态 RV64 测试 agent，并记录 bundle hash。
按锁定内核的链接地址 `0x80400000` 包装 raw Image。每次运行生成带随机 nonce
的 `/init`，与固定用户态一起组成 initramfs。root、agent、网络始终独立于
workload 磁盘。需要 RV64 GNU gcc/objcopy/ld 及 mke2fs/debugfs/e2fsck。

## 换盘通过条件

Linux 用例使用 `xiangshan-kunminghu`，一核，my-virtio-blk 和 my-virtio-net。
host 经 loopback TCP forward 调用 guest 的固定 HTTP 命令，QMP 使用独立 UNIX
socket。UART 仅用于诊断，不下发换盘指令。

1. 回应证明本次 nonce、锁定内核、在线 CPU 恰为 `0`，并从 QOM 确认实际
   my-virtio blk/net；guest 读取实际 packed feature，不能只检查 host 参数。
2. 驱动仍绑定时 QMP 换盘返回 busy；持有文件使 umount 返回 EBUSY，guest
   保持绑定和挂载，host 仍拒绝换盘。
3. guest 成功 umount/unbind 后，缺失和非扇区对齐候选失败，随后原盘重新
   bind、挂载及 workload 校验成功。
4. A→B→C→A 严格按 guest unbind 确认、QMP 替换、getter 确认、guest 保持
   unbound、guest bind/挂载/校验的次序进行。A 为 64 MiB，B/C 为 96 MiB，
   因此同时覆盖容量变化和同容量不同内容。
5. 每次校验 manifest、执行盘内 workload、写入并 fsync、卸载/重挂后读回。
   预期输出分别为 `A:42`、`B:74`、`C:106`。
6. 使用新盘期间旧盘的 hash 不变。
7. guest 最后 unbind、QMP quit、QEMU 正常退出后，三盘均通过只读离线 fsck，
   并分别保有预期写入凭证。
8. QEMU exit 0，无强制终止、fatal guest 输出或残留的测试进程；父执行器清理
   本次 scratch 磁盘，原始证据保留。

## 证据及失败门禁

`results/<case>/` 保存 UART、QEMU 日志、完整 argv、QMP/HTTP 原始事件、fsck、
凭证、cleanup 与 result。大镜像和临时 ELF/CPIO 留在 `scratch/<case>/`；正式
artifacts 不包含 workload 镜像。

报告重新校验日志 hash、检查列表、输入/bundle/agent 身份和完整事件顺序。
缺失 unbind/bind、错误 nonce/内核/capacity/packed、异常退出、旧盘变化、fsck
失败或伪造 `PASS` 都不能通过。每轮使用新 work-dir，不修改旧 provenance 以
复用其他提交的 binary。已有 PMEM 根文件系统启动组的验收不由本组代替。
