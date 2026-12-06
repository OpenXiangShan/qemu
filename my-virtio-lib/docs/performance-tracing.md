# Linux 与 my-virtio-blk 性能跟踪

设备侧跟踪全部位于 `libMyVirtio.a`，QEMU、GBUS 和 FPGA 可以使用同一套
请求、guest-memory 回调和后端计时。当前验收对象是单设备、单队列、split
virtqueue；Linux 使用普通中断完成路径。packed ring 和 polling batch 完成
尚未实现跨侧关联，分析器会因缺少锚点拒绝这些输入。

## 开启和收集

无需改平台 wrapper，启动主机进程前设置：

```sh
export MY_VIRTIO_PERF=memory      # off / request / memory，默认 off
export MY_VIRTIO_PERF_FILE=/absolute/path/new-host-trace.jsonl
```

`request` 记录请求、后端、used 发布、通知和批次；`memory` 另外记录逻辑
访存、每次实际平台回调及 GBUS CSR 访问。环境变量自动配置只用于 blk。
输出文件必须不存在。多个设备通过下述 API 配置不同的文件。

事件先存入预分配缓冲，默认 524288 条，占 80 MiB；配置时预先触页，避免
测量期间首次缺页。请求处理期间不写文件。正常进程退出或 device destroy
时导出；强制 kill 不保证得到完整日志。分析器要求最终 checkpoint 且
`dropped=0`。长期 FPGA 服务应在测量间隔显式 flush，或扩大缓冲。

```c
#include "virtio_perf.h"

struct virtio_perf_config config = {
    .level = VPERF_MEMORY,
    .path = "/tmp/fpga-blk-run01.jsonl",
    .capacity = 1048576,
};
int error = virtio_perf_configure(handle, &config);
/* 检查 error。之后运行设备；测量结束、设备停止处理请求时： */
error = virtio_perf_flush(handle);
virtio_perf_close(handle);
```

配置、flush、close 与设备处理在同一 owning thread 执行。flush 会做文件
I/O，不能放在被测请求中。调用后缓冲可复用，序号和丢失计数继续累积。
`libvirtio_ops`、现有 create API 和 virtio 协议保持不变。

`config.clock_ns` 可替换默认 `CLOCK_MONOTONIC_RAW`，回调必须返回单调递增
的纳秒，零是有效时间戳；`clock_opaque` 为回调上下文。FPGA/GBUS 主机的
默认时钟测到主机进程经历的时间。若 FPGA 可提供与 Linux 共用的硬件
计数器，可在此换算为纳秒；计数器跨 PCIe/GBUS 的读取延迟仍需校准。

## 测量语义

| 事件 | 边界与含义 |
| --- | --- |
| request | 取 avail 项之前至该笔请求处理分支结束；不含首次 queue-available 探测 |
| consume | 读取并验证该 avail 项之后，是 Linux 发布与设备观察的因果锚点 |
| memory_read/write | `libvirtio_gphys_*` 逻辑访问，包含库内翻译与平台回调 |
| dma_read/write | 单次实际 `guest_mem_*` 回调，记录逻辑及实际地址，可一对多 |
| backend | `submit_blk_io` 回调进入至返回；包含该平台的后端存储等待 |
| used_publish | 写 used 索引之前至回调返回，是完成发布锚点 |
| notify | 公共 `dev->vn->notify()` 边界，涵盖 GBUS 的 HOST_IRQ_SET |
| batch | 一次 `virtio_process_req()`，可处理多笔请求 |
| gbus_poll / csr | GBUS 附加测量；poll 包含嵌套请求，不能与 request 相加 |

地址方向以设备为准：块读使设备向 guest memory **write**，块写使设备
从 guest memory **read**。1 字节状态、2 字节 ring 索引、16 字节 descriptor
与 payload 分别分类。未绑定请求的队列探测保留在完整回调表中，不会被
误归给上一笔请求。

回调耗时是否包含实际 DMA 完成由平台实现决定：同步完成回调可以测完整
等待；异步提交回调只测提交。平台回调内部拆分的 burst/beat 不在此抽象
层可见。日志不记录 payload 内容。

请求汇总中的 `dma_ns` 只累计实际回调，逻辑访存是其父层，避免重复累计。
`other_ns` 为请求总时间减回调、后端和通知，包含 descriptor 解析、分配释放、
逻辑访存包装、翻译及跟踪记录开销；它不等于纯 CPU 指令执行时间。

## Linux 测点与时间对齐

配套 Linux 补丁增加 `virtio_perf/virtio_perf`、
`virtio_perf/virtio_perf_segment` 与 `virtio_perf/virtio_perf_op`。
生命周期事件记录驱动准备开始、入队前、avail 发布前、used 观察后、
descriptor 回收后和调用 `blk_mq_end_request()` 前。segment 事件可单独
打开，记录全部映射和描述符构建完成后的 DMA 地址、长度和 flags 快照；
它不是各段映射或构建操作的开始时间。payload 中保存
`ktime_get_raw_ns()`；不依赖 ftrace 文本时间戳的显示位数。

`virtio_perf_op` 单独记录操作的起止时间。结束时间在进入 ftrace 缓冲写入
之前读取。当前覆盖命令构建、SG 准备、start_request、队列锁获取、头和
状态 SG 组装、add_sgs、每段地址映射、每个描述符构建、avail 发布、kick
判定、transport 通知、vring IRQ 检查及驱动 callback、完成锁获取、
detach/unmap、SG 表释放、命令清理、end_request 返回，以及准备和取回的
父操作。每段映射的 detail bit 1 为设备写方向，bit 2 为 use_map_api，
bit 3 为 premapped，bit 4 为 indirect table。未走 mapping API 时测量
的是物理地址获取路径，不能称为 IOMMU 映射耗时。

这些是 Linux 本地时钟的**经过时间**，可能包含抢占、中断和等待。
父操作包含子测点记录开销，不能把所有操作相加作为 Linux CPU 时间。
end_request 为避免读取已释放的 request，保存 token，并在操作结束后
与它所包含的完成锚点关联；这段包含原 VP_COMPLETE 测点记录开销。
通知与 IRQ 是队列共享操作，只保存一份，再引用所服务的请求；不加入
逐请求操作的累加列。同步 transport notify 也可能包含设备处理等待。

当前边界是 virtio-blk 驱动和 virtqueue。驱动准备之前的系统调用、VFS、
ext4、bio/blk-mq 排队，以及 vring_interrupt 之前的中断控制器与 MMIO IRQ
状态读取/ACK、end_request 返回之后的任务调度和用户态恢复尚未细分。
`guest_driver_window_ns` 也包含设备等待，不能称为纯 Linux 操作开销。

默认无 IOMMU 的 virtio 路径可能直接使用物理地址并绕过 DMA mapping API，
因此仅打开 `dma_map_*` 跟踪既不能覆盖所有 descriptor，也不能测到设备
实际执行每次 memory rw 的时刻。这里用 virtqueue 测点跟踪软件发布和
回收，用库回调测点补齐实际访问。

```sh
mount -t tracefs tracefs /sys/kernel/tracing
echo 0 > /sys/kernel/tracing/tracing_on
echo 65536 > /sys/kernel/tracing/buffer_size_kb
echo mono_raw > /sys/kernel/tracing/trace_clock
echo > /sys/kernel/tracing/trace
echo 1 > /sys/kernel/tracing/events/virtio_perf/virtio_perf/enable
echo 1 > /sys/kernel/tracing/events/virtio_perf/virtio_perf_segment/enable
echo 1 > /sys/kernel/tracing/events/virtio_perf/virtio_perf_op/enable
echo 1 > /sys/kernel/tracing/tracing_on
# fio ...
echo 0 > /sys/kernel/tracing/tracing_on
cat /sys/kernel/tracing/trace > /run/linux.trace
cat /sys/kernel/tracing/per_cpu/cpu0/stats
```

先停止跟踪再导出，避免导出文件自身的块 I/O 混入窗口。统计必须确认
overrun 和 dropped events 为零。FPGA 若修改 timebase-frequency，分析时
传入相应的实际时间量化上界，不能把输出单位 ns 当作真实精度。
当前 1 MHz 时钟的正步进为 1000 ns。操作耗时为 0 表示低于可分辨粒度；
CSV 按起止各 ±quantum 给出保守耗时区间，不补造亚微秒精度。

请求通过 ring、avail 序号、head、元数据和单调的库请求序号匹配；地址区间
用于把回调映射到该请求的 descriptor。任何候选歧义、缺失、方向或字节数
不一致均失败，不使用“地址相同所以是同一笔”的猜测。库保存 reset 代次；
16 位 avail 回绕本身不会重置库的请求序号。首次抓取从队列中途开始也可
依靠 ring、当前 avail 序号及完整请求进行匹配。

四个时间戳为 Linux 发布前 G1、库观察后 H2、库写 used 前 H3、Linux 观察
完成后 G4。段内假设 `H=aG+b`，结合非负传递延迟给出偏移和速率的可行
区间；不假设正反方向延迟相等。暂停或漂移导致整段不可行时递归分段，
小段仍无法解释则失败。段内仿射关系及输入的量化界是明确假设，不能把
拟合误差范围当作硬件时钟同步证书。

对齐后保留原始时间、估计位置和保守上下界。协议相关操作的因果先后
确定；无因果关系且时间范围重叠的操作仍为顺序不确定。跨侧 dispatch、
completion 耗时以区间输出，各侧原生耗时保持原值。

## 离线分析与输出

```sh
python3 tools/virtio-perf-analyze.py \
  --host /path/host.jsonl --guest /path/linux.trace \
  --guest-quantum-ns 1000 --out /path/analysis
```

- `requests.csv`：逐请求耗时、回调数、Linux 操作分类累计和跨时钟等待区间。
  `guest_enqueue_to_pre_end_ns` 是旧区间的准确名称；兼容字段
  `guest_prepare_to_complete_ns` 保留相同数值，并不包括全部准备和完成。
  新字段 `guest_driver_window_ns` 从驱动准备开始至 end_request 返回。
- `descriptors.csv`：逐 descriptor 地址、方向及快照至回收的可访问区间。
- `linux-operations.csv`：全部 Linux 操作，保留本地起止、耗时、量化区间、
  地址、映射路径和对应请求；父子区间可能重叠，不能直接累加所有行。
  每段 map/build 额外核对地址、长度和方向，其 descriptor_index 与
  descriptors.csv 及 memory.csv 的 descriptor 序号相同。
- `linux-shared-operations.csv`：kick/notify/IRQ 等共享操作的子集；事件 ID
  是唯一的，多个请求引用同一 ID 时，统计只计算一遍。
- `memory.csv`：窗口内请求的实际平台回调，含所对应的 descriptor 序号。
- `all-memory.csv`：进程采集到的全部平台回调，保留窗口外与 queue probe。
- `logical-memory.csv`：库逻辑访问，与实际回调区分。
- `transport.csv`：批次、GBUS poll 和 CSR 访问；没有做嵌套相加。
- `clock-models.json`、`summary.json`：映射假设、误差区间和汇总分位数。
- `timeline.html`：离线交互瀑布表，将 Linux 和库内操作按对齐后的开始时间
  估计值混排在一张表内，共用横轴，并保留各侧原始耗时。包含 request、
  逻辑 memory rw、实际 DMA 回调、后端、used 发布和通知，GBUS 捕获还可
  显示 poll、批次和请求内 CSR 操作。
- `trace.json`：可导入支持 Chrome Trace Event 格式的时间线工具。

HTML 缩进表示时间区间包含，可逐项折叠或只显示顶层。同侧使用原始时间
和事件记录顺序；起止完全相等时，仅已知包装关系允许缩进，避免把低于
时钟分辨率的相邻操作误认为嵌套。跨侧只有父区间最晚起点不晚于子区间
最早起点、父区间最早终点不早于子区间最晚终点时才缩进，并标记为跨侧
包含。时间包含不证明函数调用关系。部分重叠不强制嵌套，起点映射范围
重叠时有单独提示，不能根据表格行号认定跨侧先后。

横轴默认聚焦本请求，可切换到共享事件的完整范围；共享 batch、poll、
通知和 IRQ 保留相同事件 ID，多个请求引用不代表多个独立操作。父层耗时
包含子层和部分插桩开销，所有行不可直接相加。锚点显示为点，零耗时的
Linux 操作显示“低于分辨率”。used_publish 保留现有区间，起点仍为写
used 索引之前的 H3。悬停可查看原始时间、映射上下界、返回结果和父事件。
生成命令和所需的两份 trace 不变，无需重新采集或浏览器联网。

本工作区完整复现入口是 `test-artifacts/virtio-perf-20261127/build.py` 和
`run.py`；后者对已存在 ext4 做独立副本，按 off/request/memory 交错运行
三轮。具体测量结论及限制见该产物目录中的 README。
新增 Linux 操作测量使用独立的
`test-artifacts/virtio-perf-linux-ops-20261127/build.py` 和 `run.py`，
原测量包保持不变。两者不能混用旧内核的追踪能力与新操作统计结果。
