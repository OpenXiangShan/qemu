Kunminghu native checkpoint 与 virtio-blk
========================================

``xiangshan-kunminghu`` 使用与 BOSC native-v3 相同的 192 字节目录和 CPU
record 布局，平台 ID 为 ``0x33564d4b``。文件是完整 DDR 的单个 Zstd frame。
所有状态使用显式 little-endian 编码；不包含 QEMU VMState、C 对象、指针、BH、
后端句柄或协程栈。旧 Xiangshan 64 字节头的实验切片需要重新制作。

恢复分工
--------

恢复分为两个阶段，使用同一个镜像：

#. 宿主装载 DDR，校验目录、内嵌固件和 backing image，创建新的 virtio 后端，
   导入 virtio 协议状态。此时 CPU 尚未执行。
#. CPU 从 ``0x80000000`` 执行镜像内入口和固件，先还原被入口覆盖的原始
   64 字节（所有 hart 先通过 barrier，固定 leader 为 hart0），再通过真实
   MMIO/CSR 指令恢复 UART、APLIC、IMSIC、CLINT、CPU GPR/FPR/vector/CSR，
   最后执行设置 MPP/MPV 的真实 ``mret`` 返回保存的 U/S 或 VS/VU 上下文。

QEMU 不回填 AIA/timer 或修补返回后的 CSR，也不重注入外部 stub。恢复完成的
逐核观察在 ``mret`` 返回目标 PC/特权级/V 时发生，先于随后可能到达的正常中断；回调只维护指令统计与原子完成 bitmap；全部 hart 返回保存上下文后
才允许再次制片。XSV 可以直接执行同一镜像，只有 virtio 的协议状态
由 ``lib/dpi_modules`` 的启动前入口导入；普通 DMA 仍经过珠江。

内存布局
--------

* ``0x80000000``：64 字节临时入口，原始字节备份在 native section。
* ``[0x80300000, 0x80400000)``：恢复代码、栈和同步空间。
* ``[0x92000000, 0x92400000)``：192 字节头、section 表和 portable 数据。
* DDR 尾部 64 MiB：CPU record，每条 1 MiB，按物理 hart ID 索引。

生成 DT 时自动为工作区、目录和 CPU record 添加 ``no-map`` 保留区。
制片端必须在启动 guest 前启用 ``checkpoint-path``，才能让 Linux 避开这些区域；
QMP 保存也需要此启动参数，即使实际输出路径由 QMP 命令指定。

目录的 native section（type 5）保存 UART/APLIC/IMSIC 的架构操作和 DDR 映射。
virtio-blk section（type 2）保存 MMIO 配置、features、队列地址和索引；
backing identity section（type 3）保存磁盘字节数和 SHA256，不保存路径或磁盘内容。
恢复端从复位设备开始；制作端省略复位值为零的未使用 IRQ 项，保留所有已配置的
source、target、enable 和 pending 位，避免 RTL 逐项执行大量空操作。
CRC32C 使用初始值 0、最终异或 ``0xffffffff``，与 BOSC native-v3 一致。

限制与制片
----------

当前支持 TCG、1～16 个连续 hart（从 hart0 开始）、每核 VLEN=128、至少
512 MiB DDR；每核保存点可以独立为 V=0 或 V=1 的 U/S 态。virtio 首轮支持单个、
无 IOMMU 的 my-virtio-blk；请求必须完成且中断已应答。UART 必须静默，APLIC/IMSIC 的所有 interrupt files 不得有 pending 中断。全部五个 VS files 的
delivery、threshold 和 enable 可以非零，并分别恢复；软件虚拟 IRQ 注入与 timer/IMSIC
产生的硬件状态分开处理。不能把未覆盖的外设运行状态视为已保存。

支持 marker ``0x0000006b``、指令 interval，以及 QMP
``x-xiangshan-checkpoint-save``。marker 保存的是下一条指令的位置；interval 在
hart0 指令计数达到阈值后的 TB 边界尝试保存，并非精确退休指令计数。
保存时停住全部 vCPU、排空 BH、屏蔽 doorbell、确认设备静默，再写入 portable 状态。完整 DDR 压缩到
临时文件，fsync 后 rename。入口和固件只覆盖输出流，正常运行的原内存不会被
替换，因此支持保存后继续运行和再次制片。

制作切片
--------

选择 guest 能在静默的 U/S 或 VS/VU 保存点触发 marker 的场景。若保存 virtio-blk
状态，guest 必须已完成至少一次真实队列请求，并在 marker 前排空请求、应答中断；
保存时 UART 静默且 APLIC/IMSIC 无 pending 中断。先准备 raw 磁盘和 guest ELF，
然后在启动 guest 时配置输出路径、virtio-blk 后端和保留区：

.. code-block:: bash

   QEMU=/path/to/qemu-system-riscv64
   OUT=/absolute/path/to/checkpoint-run
   SLICE="$OUT/smoke.zst"
   DISK="$OUT/disk.raw"
   mkdir -p "$OUT"
   set -e
   # 启动前初始化 DISK；不要复用已经被恢复运行写入过的磁盘。
   "$QEMU" \
     -M "xiangshan-kunminghu,generated-dtb=on,\
   checkpoint-path=$SLICE,checkpoint-marker=on,checkpoint-exit=on,\
   my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=$DISK" \
     -accel tcg -cpu xiangshan-kunminghu -smp 1 -m 512M \
     -bios none -kernel /absolute/path/to/guest.elf \
     -display none -serial stdio -monitor none -no-reboot \
     >"$OUT/create.log" 2>&1

grep -Fq "checkpoint: portable checkpoint committed: $SLICE" "$OUT/create.log"
cp --reflink=auto --sparse=always "$DISK" "$OUT/disk.frozen"
sha256sum "$SLICE" "$OUT/disk.frozen"

guest 在合适的 S/U 态保存点执行以下指令；保存点是这条 32-bit marker 后的下一条
指令。默认 ``checkpoint-exit=on``，成功写出 ``SLICE`` 后 QEMU 退出。检查日志中的
``checkpoint: portable checkpoint committed``，再保留切片和冻结盘：

.. code-block:: c

   __asm__ volatile(".word 0x0000006b" ::: "memory");

interval 制片不需要 guest marker。将 machine 参数改为
``checkpoint-marker=off,checkpoint-interval=100000000``（并保留
``checkpoint-path``）；计数达到阈值后在 TB 边界保存。阈值和停止位置是工作负载
相关的，使用前确认该位置满足上述静默和特权级要求。默认退出时输出到
``checkpoint-path``；若设 ``checkpoint-exit=off``，guest 会继续运行，interval
输出名为 ``FILE.<count>.zst``，需要在保存时另行冻结后端磁盘。

QMP 适合在交互式 guest 已到达静默保存点时触发。沿用上例的 ``QEMU``、``OUT``、
``SLICE`` 和 ``DISK``，在第一终端关闭 marker，保留 ``checkpoint-path`` 供 DT 预留，
并创建 QMP socket：

.. code-block:: bash

   QMP="$OUT/checkpoint.qmp"
   rm -f "$QMP"
   set -e
   "$QEMU" \
     -M "xiangshan-kunminghu,generated-dtb=on,\
   checkpoint-path=$SLICE,checkpoint-marker=off,checkpoint-exit=on,\
   my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=$DISK" \
     -accel tcg -cpu xiangshan-kunminghu -smp 1 -m 512M \
     -bios none -kernel /absolute/path/to/interactive-guest.elf \
     -display none -serial stdio -monitor none -no-reboot \
     -qmp unix:"$QMP",server=on,wait=off \
     >"$OUT/create.log" 2>&1

在另一终端连接 QMP socket。收到 QMP greeting 后，先发送能力协商命令并等待响应，
再发送保存命令。将 socket 和切片路径替换为第一终端使用的绝对路径：

.. code-block:: bash

   socat - UNIX-CONNECT:/absolute/path/to/checkpoint-run/checkpoint.qmp

在 ``socat`` 会话中逐行输入以下 JSON，每行按回车；等到能力协商响应后再发送保存命令：

.. code-block:: json

   {"execute":"qmp_capabilities"}
   {"execute":"x-xiangshan-checkpoint-save","arguments":{"path":"/absolute/path/to/checkpoint-run/smoke.zst"}}

QMP 命令返回后保存已完成。默认 ``checkpoint-exit=on`` 会让 QEMU 随后退出；若设为
``off``，QEMU 会恢复 guest 执行。制片后磁盘必须对应切片保存时的内容：在 QEMU
退出后把 ``DISK`` 复制为 ``disk.frozen`` 并保留为基准，以后每次恢复都从该冻结副本
创建新的可写 replay disk。不要在 guest 继续写盘后才把被修改的磁盘当作冻结盘；
切片记录磁盘字节数和 SHA256，任何内容或长度不匹配都会在恢复前失败。

恢复示例
--------

.. code-block:: bash

   qemu-system-riscv64 \
     -M xiangshan-kunminghu,generated-dtb=off,my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=disk-copy.raw \
     -accel tcg -cpu xiangshan-kunminghu -smp 1 -m 512M \
     -bios checkpoint.zst -nographic -monitor none

多核制片与恢复均使用相同的 ``-smp N``；例如双核用 ``-smp 2 -bios checkpoint.zst``。
目录记录核数、连续 bitmap、hart0 leader 和 1 MiB record 步长；恢复逐核校验
ABI、VLEN、hart ID 和模式。已有单核 native-v3 切片继续使用 ``-smp 1``。
共享 mtime 只采样一次，每核分别保存 msip 和 mtimecmp。

也支持 ``checkpoint-load=FILE,-bios none``，该接口接受 Zstd 或完整 raw DDR。
不要重新传入原固件、kernel、rootfs、DTB 或 workload。每次恢复使用 checkpoint
时磁盘的独立副本，避免前一次恢复写盘后与记录的 SHA256 不匹配。

CPU ABI3 与虚拟化
----------------

新的 Kunminghu 切片使用 CPU ABI3，BOSC 继续使用 ABI2。读取端兼容历史单核和
多核 V=0 ABI2 切片。native-v3 的目录头、24 字节 operation、1 MiB CPU record 和
所有既有字段偏移保持不变。ABI3 在每核 record 中新增：

* ``0xece10``：u32 ``saved_virt``，只能为 0 或 1。
* ``0xece14``：u32 已实现的 IMSIC guest-file 数量，必须与恢复平台的五个文件一致。
* ``0xece20``：512 字节 CSR 可读位图，bit N 表示 CSR N 已实现；固件据此跳过
  未实现的可选 CSR。只恢复固件明确列出的可写架构 CSR。

全核停止后，保存端暂时规范化为 M/V=0 视图，先交换 QEMU live/shadow HS/VS
bank，再读取独立的 HS/VS 地址转换、异常、counter/state-enable、虚拟中断和
时间状态。保存结束后完整还原原 CPU 数据，因此 continue 不会改变原来的 bank。
``htimedelta`` 先于 VS 比较器恢复，比较器和 HS/VS CSR 在共享时钟恢复之后重新
生效，最终执行 ``sfence.vma``、``hfence.gvma`` 和 ``hfence.vvma``。
``hgeip`` 等派生状态由恢复的 IMSIC 生成，不通过宿主修补。

新增 operation kind 5（VSIREG）：address 的高 32 位为从 1 开始的 guest-file
编号，低 32 位为 IMSIC selector。固件在每次访问前选择相应 VGEIN，保存和恢复
当前选中及未选中的全部 guest files。pending 和在途设备请求的静默条件保持有效。
M 态制片和 BOSC V=1 制片不在支持范围。

CPU-only 切片只有 native section；带块盘的切片有 native、blk、配对盘身份三段。
XSV importer 支持两种组合；CPU-only 不要求提供磁盘。使用外层双核 Linux/KVM、
内层单 vCPU Linux/STREAM 的五段式验收见 ``tests/ci/bosc/KMH-CHECKPOINT.md``。
