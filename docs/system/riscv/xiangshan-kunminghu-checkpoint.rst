Kunminghu native checkpoint 与 virtio-blk
========================================

``xiangshan-kunminghu`` 使用与 BOSC native-v3 相同的 192 字节目录和 CPU
record 布局，平台 ID 为 ``0x33564d4b``。文件是完整 DDR 的单个 Zstd frame。
所有状态使用显式 little-endian 编码；不包含 QEMU VMState、C 对象、指针、BH、
后端句柄或协程栈。

编译 QEMU
---------

制片和恢复 Zstd 切片需要宿主的 ``libzstd`` 开发库（版本至少 1.4.0，包含
``zstd.h`` 和 pkg-config 信息）。configure 的 Zstd 默认值为 ``auto``，安装了
开发库时可以自动启用；这里显式传入 ``--enable-zstd``，保证缺少依赖时在配置
阶段报错。宿主还需准备 QEMU 常规构建依赖，包括 C 编译器、Python、Ninja、
pkg-config、GLib 和 pixman 开发库。

在 QEMU 源码根目录执行以下命令，使用新的构建目录，生成
``build/qemu-system-riscv64``。此配置用于本文不带 my-virtio-blk 的主流程：

.. code-block:: bash

   set -e
   pkg-config --atleast-version=1.4.0 libzstd
   mkdir build
   cd build
   ../configure --target-list=riscv64-softmmu --enable-zstd
   ninja -j8 qemu-system-riscv64
   cd ..

确认 configure 摘要显示 ``zstd support: YES``；也可在构建后检查生成的配置：

.. code-block:: bash

   grep '^#define CONFIG_ZSTD' build/config-host.h

若需要文末的可选 my-virtio-blk 场景，在 configure 命令中添加
``--enable-my-virtio``，重新配置并构建。guest 查询指令 ``0x000b006b`` 和连续
marker 制片不需要额外的 configure 开关。

恢复分工
--------

恢复分为两个阶段，使用同一个镜像：

#. 宿主装载 DDR，校验目录和内嵌固件。启用 my-virtio-blk 的切片还需校验
   backing image，创建新的 virtio 后端并导入协议状态。此时 CPU 尚未执行。
#. CPU 从 ``0x80000000`` 执行镜像内入口和固件，先还原被入口覆盖的原始
   64 字节（所有 hart 先通过 barrier，固定 leader 为 hart0），再通过真实
   MMIO/CSR 指令恢复 UART、APLIC、IMSIC、CLINT、CPU GPR/FPR/vector/CSR，
   最后执行设置 MPP/MPV 的真实 ``mret`` 返回保存的 U/S 或 VS/VU 上下文。

QEMU 不回填 AIA/timer 或修补返回后的 CSR，也不重注入外部 stub。恢复完成的
逐核观察在 ``mret`` 返回目标 PC/特权级/V 时发生，先于随后可能到达的正常中断；
回调只维护指令统计与原子完成 bitmap；全部 hart 返回保存上下文后才允许再次制片。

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
512 MiB DDR；每核保存点可以独立为 V=0 或 V=1 的 U/S 态。不要求挂载外部块设备；
可选保存单个、无 IOMMU 的 my-virtio-blk，其请求必须完成且中断已应答。
UART 必须静默，APLIC/IMSIC 的所有 interrupt files 不得有 pending 中断。全部五个 VS files 的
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

选择 guest 能在静默的 U/S 或 VS/VU 保存点触发 marker 的场景；保存时 UART
静默且 APLIC/IMSIC 无 pending 中断。以下主流程不启用 my-virtio-blk，切片保存
DDR、CPU 和受支持的平台状态，不需要外部磁盘。先准备包含 OpenSBI 和 guest
的 ``images/fw_payload.bin``，guest 需能在上述保存点执行 marker。若固件使用
内嵌 DTB，其中也需包含前述 checkpoint 保留区。启动时配置输出路径：

.. code-block:: bash

   QEMU=/path/to/qemu-system-riscv64
   OUT=/absolute/path/to/checkpoint-run
   SLICE="$OUT/smoke.zst"
   mkdir -p "$OUT"
   set -e
   "$QEMU" \
     -M "xiangshan-kunminghu,generated-dtb=on,\
   checkpoint-path=$SLICE,checkpoint-marker=on,checkpoint-exit=on" \
     -accel tcg -cpu xiangshan-kunminghu -smp 1 -m 512M \
     -bios images/fw_payload.bin \
     -display none -serial mon:stdio

   test -s "$SLICE"
   sha256sum "$SLICE"

guest 在合适的 S/U 态保存点执行以下指令；保存点是这条 32-bit marker 后的下一条
指令。默认 ``checkpoint-exit=on``，成功写出 ``SLICE`` 后 QEMU 退出。串口和
宿主诊断直接显示在终端，确认出现 ``checkpoint: portable checkpoint committed``
并检查切片文件后保留切片：

.. code-block:: c

   register unsigned long a0 __asm__("a0") = 0;
   __asm__ volatile(".word 0x0000006b" : "+r"(a0) :: "memory");

interval 制片不需要 guest marker。将 machine 参数改为
``checkpoint-marker=off,checkpoint-interval=100000000``（并保留
``checkpoint-path``）；计数达到阈值后在 TB 边界保存。阈值和停止位置是工作负载
相关的，使用前确认该位置满足上述静默和特权级要求。默认退出时输出到
``checkpoint-path``；若设 ``checkpoint-exit=off``，guest 会继续运行，interval
输出名为 ``FILE.<count>.zst``。启用可选块设备时，还需在保存时另行冻结后端磁盘。

QMP 适合在交互式 guest 已到达静默保存点时触发。沿用上例的 ``QEMU``、``OUT``、
``SLICE``，在第一终端关闭 marker，保留 ``checkpoint-path`` 供 DT 预留，
并创建 QMP socket：

.. code-block:: bash

   QMP="$OUT/checkpoint.qmp"
   rm -f "$QMP"
   set -e
   "$QEMU" \
     -M "xiangshan-kunminghu,generated-dtb=on,\
   checkpoint-path=$SLICE,checkpoint-marker=off,checkpoint-exit=on" \
     -accel tcg -cpu xiangshan-kunminghu -smp 1 -m 512M \
     -bios images/fw_payload.bin \
     -display none -serial mon:stdio \
     -qmp unix:"$QMP",server=on,wait=off

在另一终端连接 QMP socket。收到 QMP greeting 后，先发送能力协商命令并等待响应，
再发送保存命令。将 socket 和切片路径替换为第一终端使用的绝对路径：

.. code-block:: bash

   socat - UNIX-CONNECT:/absolute/path/to/checkpoint-run/checkpoint.qmp

在 ``socat`` 会话中逐行输入以下 JSON，每行按回车；等到能力协商响应后再发送保存命令：

.. code-block:: json

   {"execute":"qmp_capabilities"}
   {"execute":"x-xiangshan-checkpoint-save","arguments":{"path":"/absolute/path/to/checkpoint-run/smoke.zst"}}

QMP 命令返回后保存已完成。默认 ``checkpoint-exit=on`` 会让 QEMU 随后退出；若设为
``off``，QEMU 会恢复 guest 执行。本例没有外部块盘，恢复只需切片文件。
启用 my-virtio-blk 时的配对磁盘要求见文末的可选块设备说明。

恢复示例
--------

.. code-block:: bash

   qemu-system-riscv64 \
     -M xiangshan-kunminghu,generated-dtb=off \
     -accel tcg -cpu xiangshan-kunminghu -smp 1 -m 512M \
     -bios checkpoint.zst -nographic -monitor none

多核制片与恢复均使用相同的 ``-smp N``；例如双核用 ``-smp 2 -bios checkpoint.zst``。
目录记录核数、连续 bitmap、hart0 leader 和 1 MiB record 步长；恢复逐核校验
ABI、VLEN、hart ID 和模式。已有单核 native-v3 切片继续使用 ``-smp 1``。
共享 mtime 只采样一次，每核分别保存 msip 和 mtimecmp。

也支持 ``checkpoint-load=FILE,-bios none``，该接口接受 Zstd 或完整 raw DDR。
不要重新传入原固件、kernel、rootfs、DTB 或 workload。仅在制作时启用了
my-virtio-blk 的情况下，恢复还需配置对应磁盘的独立副本。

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

五段式连续 marker 制片
---------------------

``checkpoint-series=on,checkpoint-exit=off`` 将 ``checkpoint-path`` 解释为
空的序列目录。每次 marker 成功后生成 ``000001/``、``000002/`` 等独立成员，
包含 ``checkpoint.zst``、启用 my-virtio-blk 时的 ``disk.frozen``，以及含大小、
SHA256、拓扑和各 hart 保存位置的 ``metadata.json``。磁盘在全核停止且设备
静默期间冻结，并与切片中的 backing identity 核对；整组文件同步并发布后才
恢复 guest。目录内 ``.producer`` 防止覆盖已有序列或并发写入。
series 模式要求非零 interval 关闭；旧的单片、interval、QMP 用法保持原义。

RV64 用户态私有查询指令 ``.word 0x000b006b`` 默认可用，无需 machine 开关：
输入 a0 为物理 hart ID，输出 a0 为返回码（0 或负 errno），
a1 为该 hart 的模拟执行计数，a2 为会话模式（0 未制片、1 制作、2 回放），
a3 为最近保存结果（0 初始、1 已提交、2 暂时忙、3 永久失败），a4 为成功提交
序号，a5 为查询 ABI 版本 1。该接口不修改标准 ``instret`` 语义。
所有 hart 默认计数，计数沿用 CPU record 保存/恢复；不承诺精确退休
数量或 Linux 进程归属。调用方比较阈值后执行原有 ``0x0000006b`` marker。
UART/IRQ/块请求静默条件不足或任一 hart 暂处 M 态时，调用方应继续运行后重试。

恢复仍使用同核数、内存和设备的 ``-bios checkpoint.zst``；仅启用 my-virtio-blk
时需要该片冻结盘的新可写副本。查询默认返回回放模式；未配置 ``checkpoint-path`` 时，后续
marker 为空操作，guest 调度器应取消后续触发，继续完成原测试。显式配置
``checkpoint-path`` 仍允许恢复后再次切片。
制片阈值无需出现在 QEMU 启动参数中，可由 workload 中的用户态程序从
``trigger.info`` 读取。以下给出直接启动 QEMU 的连续制作和恢复命令；
workload 打包及更多单核/双核/KVM 用例见 workload-builder 的
``CHECKPOINT_AUTOTEST_ZH.md``。

marker 可选携带 a0=``0x5853435054``、a1=物理 hart ID，
要求实际停核后该 hart 处于 V=1；条件不满足返回暂时忙。用户态
``--require-virt`` 据此等待内层 KVM 执行上下文，不依赖宿主轮询猜测保存位置。

可移植的单次制片返回状态
~~~~~~~~~~~~~~~~~~~~~~

``0x000b006b`` 是 QEMU 私有查询指令。需要将切片交给其他执行环境恢复时，
成功 marker 后的路径不得依赖该查询。``xs-checkpoint --one-shot`` 使用可选的
marker 返回状态接口；一次成功制片可以包含多次 BUSY 重试。

制片前，执行查询时额外设置 a6=``0x585343505451``、a7=1。支持本接口的
QEMU 返回 a5=2，其他查询字段不变；不携带该请求的旧调用仍返回 a5=1。
工具必须在启动测试和执行 marker 前确认支持，不能把旧 QEMU 未改写的寄存器
当作成功结果。

执行 ``0x0000006b`` 时设置 a6=``0x585343505453``、a7=1，a1 为目标物理
hart ID；a0 仍为 0，或使用前述条件 marker 的 ``0x5853435054``。
输出寄存器为：

* a2：保存结果，1 成功、2 BUSY、3 失败。
* a3：成功提交序号；BUSY 和失败均不增加。
* a4：目标 hart 的模拟执行计数。
* a5：marker 返回状态 ABI 版本，目前为 1。

返回值写入执行 marker 的 hart，即使 a1 选择的是另一个 hart。
QEMU 在序列化 CPU 状态前预置成功回复，使切片内的寄存器已经包含成功状态；
静默检查、状态编码或文件提交失败时，在恢复 guest 前写回 BUSY 或失败。
只有文件提交成功才恢复制作端的成功路径；``checkpoint-exit=on`` 则直接退出。
成功恢复后的工具只读取这些寄存器并走普通指令路径，不再执行查询。
BUSY 时让 guest 继续运行，等待后再次尝试 marker；超时或永久失败不能打印
``XS_CHECKPOINT_DONE``。宿主仍须检查最终切片文件，series 模式应检查已发布
成员，不把临时文件或 guest 日志作为交付凭据。该接口不改变 CPU record 格式。

连续触发与五段式启动示例
~~~~~~~~~~~~~~~~~~~~~~~~

以下命令使用相对于当前目录的示例路径；将输入文件名替换成自己的构建产物。
不依赖宿主启动封装。先准备：

* ``build/qemu-system-riscv64``：启用 TCG 和 Zstd 的 QEMU。
* ``images/fw_jump.bin``：与 Kunminghu Linux 匹配的 OpenSBI，跳转到
  ``0x80400000``，使用 QEMU 生成的 DTB。
* ``images/Image``：支持 Kunminghu、pmem rootfs 和五段式 autotest 的 Linux。
* ``images/rootfs.ext4``：支持 ``console=hvc0`` 并启动 workload 运行时的 rootfs。
* ``images/workload.ext4``：包含 ``/opt/task_runner.sh``、静态 RV64
  ``/opt/xs-checkpoint`` 及其运行依赖，以及 workload-builder 的
  ``checkpoint-gcc166`` 包。包中的静态 RV64 gcc 和输入文件分别位于
  ``/opt/package/checkpoint-gcc166/inputs/gcc`` 和
  ``/opt/package/checkpoint-gcc166/inputs/166.i``。这些 ``/opt`` 路径均为 guest
  内的路径；此处 gcc 指 SPEC CPU2006 的 gcc 测试程序。

使用五段式的 ``-bios images/fw_jump.bin`` 启动，由 loader 将原始
``images/Image`` 直接加载到 ``0x80400000``。该地址与固件的跳转地址匹配，
并避开 ``[0x80300000, 0x80400000)`` 的恢复固件区。本例不启用 my-virtio-blk；
rootfs 和 workload 通过 loader 放入 DDR 并作为 pmem 使用，其内容随完整 DDR
一同保存，无需另外制作磁盘副本。

以下创建 ``images/trigger.info``，直接运行 gcc166，无需另写测试启动脚本。
本例在启动 gcc 后第 5、15、25 秒请求切片；gcc 必须持续运行到三次保存全部完成，
若当前环境执行较快，应相应减小触发阈值。helper、gcc 和 QEMU 的输出直接显示
在终端，不重定向到日志文件。``166.checkpoint.s`` 是 gcc 的编译结果，保存在
DDR 内的 guest 文件系统中：

.. code-block:: bash

   cat > images/trigger.info <<'TRIGGER'
   [cmd]
   start_addr: 0x90000000
   guest_start_addr: 0x90400000
   bootargs: "console=hvc0 earlycon=sbi loglevel=5 root=/dev/pmem0 rw nokaslr random.trust_cpu=on"
   [cmd_end]
   [task]
   GLOBAL_CFG="-h off -c x -r off -p on"
   CASE_CHECKPOINT_CMD<<EOF
   set -euo pipefail
   mkdir -p /tmp/checkpoint-gcc166
   cp /opt/package/checkpoint-gcc166/inputs/gcc /tmp/checkpoint-gcc166/gcc
   cp /opt/package/checkpoint-gcc166/inputs/166.i /tmp/checkpoint-gcc166/166.i
   cd /tmp/checkpoint-gcc166
   echo CHECKPOINT_GCC166_BEGIN
   /opt/xs-checkpoint --clock time --delay 5 --interval 10 --count 3 \
       -- ./gcc 166.i -o 166.checkpoint.s
   test -s 166.checkpoint.s
   echo CHECKPOINT_GCC166_END
   wc -c 166.checkpoint.s
   sha256sum 166.checkpoint.s
   echo CHECKPOINT_CASE_PASS
   EOF
   CASE_CHECKPOINT_CFG="-c x"
   [task_end]
   [guest_task]
   [guest_task_end]
   TRIGGER

OpenSBI 读取 ``[cmd]`` 的 ``bootargs`` 更新设备树，并根据 task 段的位置
填入实际 ``task=``、``guest_task=`` 地址。本例关闭 task_runner heartbeat，
减少周期性串口输出。``xs-checkpoint`` 先通过
``0x000b006b`` 查询接口，在达到阈值后执行 ``0x0000006b``；时间使用 guest 的
``CLOCK_MONOTONIC``，不含 QEMU 暂停保存的宿主耗时。保存条件暂不满足时会继续
运行并重试，因此实际保存点可能晚于阈值。默认每 1000 微秒 guest 时间重试，
每个触发点最多重试 30 秒 guest 时间，可用 ``--poll-us``、``--retry-timeout``
调整；永久错误或测试提前结束均使 helper 失败。

可以在同一 trigger 中替换 helper 命令的调度参数；以下三种写法分别替换上例的
周期时间命令，均在 guest 的 ``/tmp/checkpoint-gcc166`` 工作目录中执行：

.. code-block:: bash

   # 指定时间点，单位为 guest 秒。
   /opt/xs-checkpoint --clock time --at 5,15,30 -- ./gcc 166.i -o 166.checkpoint.s
   # hart0 相对开始计数，每增加一千万条请求一次，共三片。
   /opt/xs-checkpoint --clock insns --hart 0 \
     --delay 10000000 --interval 10000000 --count 3 -- ./gcc 166.i -o 166.checkpoint.s
   # hart0 相对开始计数的三个指定点。
   /opt/xs-checkpoint --clock insns --hart 0 \
     --at 10000000,30000000,60000000 -- ./gcc 166.i -o 166.checkpoint.s

指令模式包含指定 hart 上所有上下文的模拟执行计数，不是 Linux 进程计数。
``--at`` 与 ``--delay/--interval/--count`` 互斥。保存时仍检查 UART 是否静默；
gcc 不需要逐步打印编译进度，helper 的逐片结果在全部计划完成后输出。其他串口
活动造成的暂时忙由 helper 重试处理。

创建新的输出目录，然后直接启动五段式 autotest
（OpenSBI、Linux、rootfs、workload、trigger）：

.. code-block:: bash

   set -e
   mkdir checkpoint-run
   build/qemu-system-riscv64 \
     -M "xiangshan-kunminghu,dw-pcie=off,iommu-sys=off,generated-dtb=on,autotest-dtb=on,checkpoint-path=checkpoint-run/slices,checkpoint-series=on,checkpoint-marker=on,checkpoint-exit=off" \
     --cpu xiangshan-kunminghu -smp 1 -m 16G \
     -bios images/fw_jump.bin \
     -device loader,file=images/Image,addr=0x80400000 \
     -device loader,file=images/rootfs.ext4,addr=0x3c0000000 \
     -device loader,file=images/workload.ext4,addr=0x3e0000000 \
     -device loader,file=images/trigger.info,addr=0x90000000 \
     -display none -no-reboot \
     -serial mon:stdio

此五段式地址布局使用 16 GiB DDR，不能直接改成前面裸机示例的 512 MiB。
``checkpoint-series=on`` 要求 ``checkpoint-exit=off``、非空输出路径且
``checkpoint-interval=0``（默认值）；首次运行时 ``slices`` 不存在或为空。
每次保存成功后 QEMU 继续执行，并依次发布：

.. code-block:: text

   checkpoint-run/slices/
     .producer
     000001/
       checkpoint.zst
       metadata.json
     000002/
       checkpoint.zst
       metadata.json
     000003/
       checkpoint.zst
       metadata.json

终端应有三次 ``checkpoint: series member committed``，随后看到
``XS_CHECKPOINT_DONE count=3``、``CHECKPOINT_GCC166_END``、编译结果的字节数
和 SHA256。等待完整的 ``CHECKPOINT_CASE_PASS`` 和随后外层 ``TEST DONE``，
再按 Ctrl-a、x 退出 QEMU。
不能在第一片生成后退出。``checkpoint-exit=off`` 不会主动在计划结束时退出；
用例应自行关机，或由操作者在测试完成后退出。核对三片及测试自己的结果，
保留各片的 ``checkpoint.zst`` 和 ``metadata.json``。

双核场景将制作和恢复命令都改为 ``-smp 2``，并使用适合双核的 trigger。
需要按 hart1 的执行量调度时使用 ``--hart 1``；它指物理 hart ID，不保证等同于
Linux CPU 编号。内层 KVM 场景仍由外层 QEMU TCG 制片，内层启动由 workload
负责；将内层 vCPU 绑定到目标 hart，helper 添加 ``--require-virt --hart 1``，
使实际停核时要求该 hart 为 V=1。可添加 ``--ready-file /tmp/test.ready``，由
内层测试启动流程创建该 guest 文件后再开始计时，避免把内层启动耗时算入计划。
V=1 条件只保证虚拟化状态，具体 workload 执行位置仍需测试自行约束。

逐片恢复
~~~~~~~~

制作进程退出后，直接加载第 1 片，保持制作时的核数、内存与设备拓扑。
本例没有外部块盘，不需要复制工作盘：

.. code-block:: bash

   build/qemu-system-riscv64 \
     -M "xiangshan-kunminghu,dw-pcie=off,iommu-sys=off,generated-dtb=off" \
     -accel tcg,thread=single -cpu xiangshan-kunminghu -smp 1 -m 16G \
     -bios checkpoint-run/slices/000001/checkpoint.zst \
     -display none -no-reboot \
     -chardev stdio,id=console,mux=on \
     -serial chardev:console -mon chardev=console,mode=readline

恢复不重新提供 OpenSBI、Linux、rootfs、workload 或 trigger，它们已包含在
checkpoint 的 DDR 中。回放模式下 helper 取消尚未完成的计划，继续等待原测试
完成；没有新 ``checkpoint-path`` 时，后续 marker 为空操作。显式设置新输出路径
仍可恢复后再次切片。

等待 ``CHECKPOINT_GCC166_END``、``CHECKPOINT_CASE_PASS`` 和外层 ``TEST DONE``
后退出 QEMU。gcc 和 helper 的输出直接显示在终端；核对每片恢复完成后的
``166.checkpoint.s`` 字节数和 SHA256 与完整制作运行一致。

恢复第 2、3 片时，将启动命令中所有 ``000001`` 同步替换为 ``000002``、
``000003``。每次使用新的 QEMU 进程，DDR 从对应切片重新加载。保留以后仍需
恢复的 ``checkpoint.zst`` 和 ``metadata.json``；不需要把整个 DDR 解压成 raw 文件。

可选的 my-virtio-blk 制片
-----------------------

需要同时保存 virtio-blk 状态时，使用启用 my-virtio 的 QEMU，在制作命令的
``-M`` 中追加以下属性，并准备对应的 raw 工作盘：

.. code-block:: text

   my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=checkpoint-run/producer.raw

例如，将已有 ext4 测试盘复制为本轮工作盘：

.. code-block:: bash

   cp --reflink=auto --sparse=always images/disk.raw checkpoint-run/producer.raw
   chmod u+w checkpoint-run/producer.raw

guest 可将 ``/dev/vda`` 挂载后用于测试。保存点要求已完成真实队列请求，所有
请求排空且设备中断已应答；不能把正在执行的设备请求当作静默状态保存。

series 模式自动在每片目录中额外生成该时刻的 ``disk.frozen``，与切片中的磁盘
大小和 SHA256 配对。单片退出模式则需在 QEMU 成功保存并退出后复制工作盘为
冻结盘；非 series 的继续运行模式需要另行在保存时冻结磁盘，不能在 guest
继续写盘后再复制并当作原切片的配对盘。

恢复带块盘的第 1 片之前，从该片冻结盘复制新的可写工作盘：

.. code-block:: bash

   cp --reflink=auto --sparse=always \
     checkpoint-run/slices/000001/disk.frozen checkpoint-run/replay-000001.raw
   chmod u+w checkpoint-run/replay-000001.raw

在对应恢复命令的 ``-M`` 中追加：

.. code-block:: text

   my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=checkpoint-run/replay-000001.raw

每片都必须使用自己的冻结盘，且每次恢复重新复制；不能复用制作结束后的盘或
上次运行过的 replay 盘。QEMU 退出后检查文件系统和测试结果，再删除 replay
工作盘。保留仍需恢复的 ``checkpoint.zst``、``disk.frozen`` 和 ``metadata.json``。
