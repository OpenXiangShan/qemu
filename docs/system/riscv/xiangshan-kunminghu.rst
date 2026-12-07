BOSC Xiangshan Kunminghu FPGA prototype platform (``xiangshan-kunminghu``)
==========================================================================

The ``xiangshan-kunminghu`` machine is compatible with our FPGA prototype
platform.

XiangShan is an open-source high-performance RISC-V processor project.
The third generation processor is called Kunminghu. Kunminghu is a 64-bit
RV64GCBSUHV processor core. More information can be found in our Github
repository:
https://github.com/OpenXiangShan/XiangShan

Supported devices
-----------------

The ``xiangshan-kunminghu`` machine supports the following devices:

* Up to 16 xiangshan-kunminghu cores
* Core Local Interruptor (CLINT)
* Incoming MSI Controller (IMSIC)
* Advanced Platform-Level Interrupt Controller (APLIC)
* 1 UART
* PCIe host bridge
* Optional system IOMMU platform device
* Optional my-virtio MMIO iommu/blk/net/console/gpu/input/genirq devices

Boot options
------------

本机型当前支持四种常用启动方式：

* ``-kernel Image``：QEMU 使用内置的 KMH OpenSBI
  ``opensbi-riscv64-xiangshan-kmh-fw_dynamic.bin``，并自动生成设备树。
* ``-accel kvm -cpu host -bios none -kernel Image``：在 RISC-V KVM host
  上把 Linux 直接加载到 S-mode，不经过内层 OpenSBI。
* ``-bios fw_jump.bin`` + ``-device loader``：外部 OpenSBI ``fw_jump.bin``
  作为固件，Linux ``Image`` 由 loader 放到指定物理地址，设备树仍由
  QEMU 生成。
* ``autotest-dtb=on``：在 QEMU 生成的设备树中额外加入自动测试需要的
  reserved-memory、pmem/nvdimm 和 trigger bootargs。

老的 ``fw_payload.bin`` 方式仍可通过 ``-bios`` 使用，但如果固件里已经
打包了 DTB，则不会使用 QEMU 当前生成的设备树。

Machine options
---------------

可以用下面的命令查看本机型支持的 machine 属性：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 -M xiangshan-kunminghu,help

常用属性如下：

``generated-dtb=auto|on|off``
   是否使用 QEMU 生成的设备树。默认是 ``auto``：使用 ``-kernel`` 启动
   或打开 ``autotest-dtb=on`` 时自动生成；使用普通 ``-bios`` 且没有
   ``-kernel`` 时默认不生成。需要用 ``fw_jump.bin`` 加 loader 启动内核时，
   建议显式设置 ``generated-dtb=on``。

``generated-acpi=on|off``
   是否生成 ACPI 表并把它们写入 DDR handoff 区域，默认 ``off``。打开后
   QEMU 会生成 RSDP、XSDT、FADT、DSDT、MADT、RHCT 和 SPCR 等基础表。
   如果同时使用 QEMU 生成设备树，设备树会加入 compatible 为
   ``bosc,kmh-acpi-handoff`` 的 reserved-memory 节点，固件可通过该节点
   找到 ACPI handoff 区域。当前路径不使用 ``fw_cfg``，需要 UEFI 从 DDR
   handoff 区域安装 ACPI 表。

``acpi-handoff-addr=<addr>``
   generated ACPI handoff 区域的 DDR 基地址，默认 ``0x90200000``。该地址
   必须 16-byte 对齐，并且落在 guest DDR 范围内。

``acpi-handoff-size=<size>``
   generated ACPI handoff 区域大小，默认 ``0x20000``。该大小必须 16-byte
   对齐，并且能够容纳 QEMU 生成的 ACPI blob。

``autotest-dtb=on|off``
   是否在 QEMU 生成的设备树里加入自动测试节点。打开后会隐含需要
   QEMU 生成设备树，并且不能同时使用 ``-dtb``。

``kvm-m-mode=on|off``
   让 RISC-V KVM vCPU 从软件模拟的 M-mode 启动，默认 ``off``。该属性只有
   QEMU 配置时使用了 ``--enable-kvm-m-mode`` 才会注册，而且运行时必须同时
   使用 ``-accel kvm``。打开后 QEMU 会要求 host 提供
   ``KVM_CAP_RISCV_M_MODE`` 并显式启用 capability；host 不支持时启动失败，
   不会退回 TCG。没有编译该功能时，请求此属性会返回标准 QOM
   ``Property 'xiangshan-kunminghu-machine.kvm-m-mode' not found`` 错误。

``dw-pcie=on|off``
   是否创建 DWC PCIe RC0 和 RC1 设备。默认 ``off``。如果 QEMU 当前使用
   生成的设备树，打开后会在设备树里加入两个 DWC PCIe host 节点；使用
   外部 ``-dtb`` 时，需要外部设备树自己描述同样的 PCIe host。

``iommu-sys=auto|on|off``
   是否创建两个独立的 RISC-V IOMMU platform device。默认 ``auto``，当前等同于
   ``off``。如果 QEMU 当前使用生成的设备树，打开 ``on`` 后会加入
   ``riscv,iommu`` 节点；如果同时打开 ``dw-pcie=on``，PCIe 节点会加入
   ``iommu-map``，每个 root 指向自己的 IOMMU，DID 保留原始 PCI RID。
   root0 使用原有 ``0x311f0000/0x1000``、IRQ ``0x24..0x27``；root1 使用
   QEMU 模型新增的 ``0x311f1000/0x1000``、IRQ ``0x28..0x2b``。
   两个 root 的 ``linux,pci-domain`` 固定为 0、1，均使用从 0 开始、覆盖
   ``0x10000`` 个 RID 的映射。使用外部 ``-dtb`` 时，需要同步描述两个 IOMMU
   及各自的 PCIe 绑定；原先将两个 root 绑定到同一 IOMMU 的 DT 不再适用。

``my-virtio-devices=<list>``
   所有已启用 my-virtio 设备的有序列表。支持 ``blk``、``net``、
   ``console``、``gpu``、``keyboard``、``mouse``、``tablet``、
   ``genirq`` 和 ``iommu``。启用任意 ``my-virtio-*=on`` 时必须提供此属性，列表必须与
   启用集合完全一致，且不能包含未知、重复或未启用的设备。slot N 使用
   ``0x310a0000 + N * 0x1000`` 和 IRQ ``15 + N``，最多 16 个 slot。
   QEMU 的选项语法用两个逗号表示字符串值中的一个逗号，因此两设备示例写成
   ``-M 'xiangshan-kunminghu,my-virtio-blk=on,my-virtio-genirq=on,my-virtio-devices=blk,,genirq'``；
   machine 属性实际收到的值是 ``blk,genirq``。

``my-virtio-iommu=on|off``
   创建标准 virtio-iommu v0.12 MMIO 设备。设备提供 request VQ
   （ATTACH/DETACH/MAP/UNMAP/PROBE）和 event VQ（fault），后端直接调用
   ``my-virtio-lib/third_party/iommu_refmodel`` 中 vendored 的 RISC-V IOMMU
   reference model。只需要使用 ``--enable-my-virtio`` 构建 QEMU；该设备不
   依赖 ``io-system-lib``。

``my-virtio-iommu-relay=on|off``
   在 KVM 模式下使用 Linux 内核中的 virtio-mmio relay。relay 仍然实现
   同一个标准 request/event VQ 接口；当前已实现 request VQ，inner fault
   event 的异步注入仍是后续工作。KVM relay 通过
   ``ioremap(0x311e0000, 0x1000)`` 访问 outer TCG QEMU 的物理 relay
   MMIO mailbox；outer TCG QEMU 捕获这些 ``writel/readl`` 操作并同步调用
   RISC-V IOMMU refmodel。该选项要求 ``my-virtio-iommu=on`` 和 KVM；
   outer TCG QEMU 的 userspace virtio-iommu 负责 outer Linux/VFIO 的 S2
   控制面，inner KVM QEMU 只呈现 KVM relay 的 S1 控制面。该窗口是
   host-only 管理接口，
   不是传给 KVM 的 userspace 虚拟地址。每个 inner QEMU 使用自己的
   namespace（由 QEMU 进程 ID 派生），并通过 KVM device 属性指定 outer
   物理 endpoint；inner 请求中的逻辑 endpoint 只用于校验，不会直接作为
   outer refmodel 的 endpoint。

``my-virtio-iommu-devices=<list>``
   指定哪些已启用的 my-virtio endpoint 的 ring 和 payload DMA 先经过
   virtio-iommu；例如 ``blk`` 使用固定 endpoint ID ``0x10``。生成 DTB
   会给所选设备加入 ``iommus``，IOMMU 自身始终走 raw memory path。

``my-virtio-iommu-mode=s1|s2|two-stage``
   选择 refmodel translation stage，默认 ``s1``。当前 ``s1`` 和 ``s2``
   adapter 已实现；``two-stage`` 的 inner KVM relay 已提供标准协议、KVM
   device 桥和物理 MMIO mailbox handoff，并已通过 outer TCG Linux 到
   inner KVM Linux 的单 VM ``/dev/vda`` mount/read/write/umount 验证。运行
   环境中的 outer RISC-V Linux 必须提供 ``/dev/kvm``、AIA
   hardware-accelerated KVM，并能访问 ``0x311e0000`` relay window。

``my-virtio-vfio-platform=on|off``
   为 S2-only 直通在 guest 地址 ``0x310a1000``、IRQ 16 创建一个
   ``vfio-platform`` 窗口，并在 QEMU 生成的 DT 中加入不带 ``iommus``
   的 ``virtio,mmio`` 节点。该窗口保留 my-virtio slot 1；需配合
   ``-device vfio-platform,host=<outer-platform-device>`` 使用。inner Linux
   只看到直通的 virtio-blk，不看到 virtio-iommu。

``my-virtio-blk=on|off``
   是否创建基于 libMyVirtio 的 virtio-mmio blk 设备，默认 ``off``。
   其节点、地址和 IRQ 由 ``my-virtio-devices`` 中的 slot 决定。blk backend
   使用 ``my-virtio-blk-image`` 指定的 raw image 文件。

``my-virtio-blk-image=<path>``
   my-virtio blk 后端镜像路径，默认 ``disk.img``。建议运行时使用绝对路径。

``my-virtio-packed=on|off``
   是否让 my-virtio MMIO 设备报告 packed virtqueue transport 能力，默认
   ``off``，保持旧的 virtio-mmio v1 legacy split ring 行为。打开后 transport
   使用 virtio-mmio v2，并报告 ``VIRTIO_F_VERSION_1`` 和
   ``VIRTIO_F_RING_PACKED``；实际使用 packed 还是 modern split 由 guest
   driver 最终协商的 feature 决定。

``my-virtio-net=on|off``
   是否创建基于 libMyVirtio 的 virtio-mmio net 设备，默认 ``off``。
   其节点、地址和 IRQ 由 ``my-virtio-devices`` 中的 slot 决定。net backend
   默认使用 libslirp user-mode 网络，也可选择 VDE；两者均可在不创建
   宿主 TAP 的情况下运行。

``my-virtio-net-backend=slirp|vde``
   网络后端，默认 ``slirp``。``vde`` 将原始以太网帧接到外部 VDE 网络，
   不创建本实例的 slirp/DHCP。VDE-2 客户端从 my-virtio-lib 的
   ``third_party/vde2`` 源码编译，静态合入 ``libMyVirtio_backend.a``；
   QEMU 无需安装或加载 ``libvdeplug.so``。

``my-virtio-net-vde-url=<path>``
   VDE 模式必填：用户自己的本地 ``vde_switch`` socket 目录，可加
   ``vde://`` 前缀。不接受 ``slirp://``、``vxlan://`` 等插件 URL；
   交换机、跨机链路和 slirp 网关由外部工具提供。
   交换机断连会记录错误，恢复后需要重建后端，不会自动切回 slirp。

``my-virtio-net-mac=<mac>``
   设置 guest 可见的单播 MAC，默认保持 ``52:54:00:12:34:56``。
   连接同一 VDE 网络的每个实例必须显式配置不同 MAC 和不同 IP。

``my-virtio-net-hostfwd=<rules>``
   my-virtio net 的 libslirp hostfwd 规则，默认空字符串表示不占用宿主端口。
   VDE 模式不接受此参数，应在外部 slirp 网关配置转发。
   格式示例：``tcp:0.0.0.0:2222:10.0.2.15:22``。
   也可以省略 host bind IP 和 guest IP，例如 ``tcp::2222::22``；
   host bind IP 默认 ``0.0.0.0``，guest IP 默认使用当前
   ``my-virtio-net-dhcp-start``。

``my-virtio-net-network=<ipv4>``
   my-virtio net 的 libslirp IPv4 network，默认使用 backend 默认值
   ``10.0.2.0``。

``my-virtio-net-netmask=<ipv4>``
   my-virtio net 的 libslirp IPv4 netmask，默认使用 backend 默认值
   ``255.255.255.0``。

``my-virtio-net-host-ip=<ipv4>``
   my-virtio net 的 libslirp host IPv4 地址，默认使用 backend 默认值
   ``10.0.2.2``。

``my-virtio-net-dhcp-start=<ipv4>``
   my-virtio net 的 libslirp DHCP 起始地址，默认使用 backend 默认值
   ``10.0.2.15``。这个地址也是 hostfwd 规则省略 guest IP 时使用的默认值。

``my-virtio-net-dns-ip=<ipv4>``
   my-virtio net 的 libslirp DNS IPv4 地址，默认使用 backend 默认值
   ``10.0.2.3``。

``my-virtio-console-backend=pty+telnet+stdio`` 会将 guest 的同一份输出发送到
所有选中的端点，并将各端点的输入合并为一条送入 guest 的字节流。支持选择
任意子集；``none`` 禁用所有宿主端点。默认的 ``external`` 保留原有的第三路
``-serial`` chardev，``fd`` 保留显式指定输入和输出路径的配置方式。
不同端点的输入可能交错，但每个输入源内部的字节顺序保持不变。后端自身不回显输入。

``my-virtio-console-telnet=127.0.0.1:0`` 指定 IPv4 监听地址。端口号为 0 时，
系统会分配一个空闲端口。QEMU 启动时会报告 PTY 从端路径和实际的 Telnet
监听地址。Telnet 会协商二进制模式，并对 IAC 字节进行转义。每个端点都有独立且
有容量上限的输出队列，慢端点的队列溢出后，该端点会被禁用。Telnet 客户端重连后
可以接收后续的 guest 输出。libvirtio 使用 stdio 时，请使用 ``-serial null``；
同一进程内只能有一个 console 占用 stdio。

在已验证的 Linux 配置中启用 SBI 和 VirtIO console 驱动后，需要将 DTB 的
``/chosen/stdout-path`` 指向实际生成的 VirtIO console 节点。使用
``my-virtio-devices=console`` 时，该节点为 ``/soc/virtio0@310a0000``。
启动参数 ``console=hvc1 earlycon=sbi rdinit=/bin/sh`` 会启动临时交互式 shell。
此配置中，``hvc0`` 对应 SBI，本地固件不支持其输入；``hvc1`` 使用 Linux VirtIO
RX/TX 队列。在恢复处于暂停状态的虚拟机之前连接 PTY 和 Telnet，可以让所有端点
捕获完整的启动输出。从任意端点输入命令，其执行输出都会发送到所有已连接的端点。

``my-virtio-console=on|off``
   是否创建基于 libMyVirtio 的 virtio-mmio console 设备，默认 ``off``。
   其节点、地址和 IRQ 由 ``my-virtio-devices`` 中的 slot 决定，生成 DTB 时
   ``stdout-path`` 会指向对应的 ``/soc/virtioN@addr`` 节点。
   如果没有外部 command line，QEMU 会给生成 DTB 设置
   ``console=hvc1 earlycon=sbi vt.nr_consoles=6`` 这一类默认 bootargs。
   没有打开 ``my-virtio-console`` 时，默认 bootargs 使用 UART0：
   ``console=ttyS0,115200 earlycon=sbi loglevel=8``。
   该设备使用 QEMU 第三路 ``-serial`` 后端，也就是 ``serial_hd(2)``。
   ``hvc0`` 保留给 SBI HVC/earlycon；当前 OpenSBI virtio-console 只实现
   ``putc``，``getc`` 返回 ``-1``，所以登录控制台需要绑定到 Linux
   virtio-console 驱动注册出来的 ``hvc1``。

``my-virtio-gpu=on|off``
   是否创建基于 libMyVirtio 的 virtio-mmio GPU 设备，默认 ``off``。
   其节点、地址和 IRQ 由 ``my-virtio-devices`` 中的 slot 决定。GPU backend
   默认创建一个独立的 VNC server，不使用 QEMU 原生 ``-vnc``。

``my-virtio-vnc-listen=<host:port>``
   my-virtio GPU backend VNC server 的监听地址，默认
   ``127.0.0.1:5915``。打开默认 VNC input backend 时，keyboard、mouse
   和 tablet 复用这个 VNC server 收到的输入事件，因此需要同时打开
   ``my-virtio-gpu=on``。

``my-virtio-keyboard=on|off``
   是否创建标准 virtio-input keyboard 设备，默认 ``off``。如果 QEMU 当前
   使用生成的设备树，节点、地址和 IRQ 由 ``my-virtio-devices`` 中的 slot
   决定。guest Linux 需要启用 ``CONFIG_VIRTIO_INPUT``。

``my-virtio-mouse=on|off``
   是否创建标准 virtio-input relative mouse 设备，默认 ``off``。如果 QEMU
   当前使用生成的设备树，节点、地址和 IRQ 由 ``my-virtio-devices`` 中的
   slot 决定。这个设备上报 ``REL_X``、``REL_Y`` 和鼠标按键，适合需要
   相对移动输入的场景。

``my-virtio-tablet=on|off``
   是否创建标准 virtio-input absolute tablet 设备，默认 ``off``。如果 QEMU
   当前使用生成的设备树，节点、地址和 IRQ 由 ``my-virtio-devices`` 中的
   slot 决定。这个设备上报 ``ABS_X``、``ABS_Y`` 和鼠标按键，更适合 Linux
   桌面这类绝对光标场景。

``my-virtio-genirq=on|off``
   是否创建 virtio genirq MSI 压力测试设备，默认 ``off``。如果 QEMU 当前
   使用生成的设备树，节点、地址和 IRQ 由 ``my-virtio-devices`` 中的 slot
   决定。TCG 路径中该设备由 QEMU userspace my-virtio wrapper 执行 MSI 写；
   KVM 路径中 QEMU 创建 in-kernel genirq bridge，由 host KVM 把 L2 IMSIC
   GPA 转换成真实 VS interrupt file PA 后写入外层 genirq 寄存器。

``my-virtio-genirq-relay-delay-ms=N``
   仅用于 KVM genirq relay。非零值使 inner QueueNotify 先进入 KVM delayed
   work，再延迟 N 毫秒向 physical virtqueue 下发请求。TCG 设备模型和 outer
   QEMU/PLDM backend 不受影响；默认值为 0，保持同步 relay。

``my-virtio-keyboard-backend=vnc|evdev|ui``、``my-virtio-mouse-backend=vnc|evdev|ui``、``my-virtio-tablet-backend=vnc|evdev|ui``
   my-virtio input 的宿主输入来源，默认都是 ``vnc``。``vnc`` 和 ``ui``
   都表示从 my-virtio GPU backend VNC server 读取输入事件；``evdev``
   表示直接读取宿主机 Linux ``/dev/input/eventX``。

``my-virtio-keyboard-evdev=<path>``、``my-virtio-mouse-evdev=<path>``、``my-virtio-tablet-evdev=<path>``
   当对应 input backend 设置为 ``evdev`` 时使用的宿主 evdev 节点路径。
   如果不指定路径，backend 会扫描 ``/dev/input/event*``。直接访问宿主
   evdev 通常需要 root 权限，或者当前用户属于有读权限的 ``input`` 组。

``fw-jump-fdt-addr=<addr>``
   ``-bios fw_jump.bin`` + ``-device loader`` 启动时，QEMU 生成 DTB 的入口
   传入地址，默认 ``0x80200000``。这个地址需要和 OpenSBI ``fw_jump`` 能够
   接收的 FDT 源地址一致。OpenSBI 最终打印给 Linux 的 ``Next Arg1`` 可能是
   固件重定位后的地址，由 ``FW_JUMP_FDT_OFFSET`` 或 ``FW_JUMP_FDT_ADDR``
   决定。

``autotest-image-addr=<addr>``
   自动测试 Linux ``Image`` 的 loader 地址，默认 ``0x80400000``。

``autotest-rootfs-addr=<addr>``
   rootfs ext4 的 pmem/nvdimm 地址，默认 ``0x3c0000000``。

``autotest-rootfs-size=<size>``
   rootfs ext4 的 pmem/nvdimm 和 reserved-memory 大小，默认
   ``0x20000000``。

``autotest-workload-addr=<addr>``
   测试集 ext4 的 pmem/nvdimm 地址，默认 ``0x3e0000000``。

``autotest-workload-size=<size>``
   测试集 ext4 的 pmem/nvdimm 和 reserved-memory 大小，默认
   ``0x80000000``。

``autotest-trigger-addr=<addr>``
   trigger 文件的 reserved-memory 地址，默认 ``0x90000000``。QEMU 只负责
   在设备树中保留这段内存；trigger 内容解析和 ``task=`` bootargs overlay
   由 OpenSBI 负责。

``autotest-trigger-size=<size>``
   trigger 文件的 reserved-memory 大小，默认 ``0x200000``。

``iommu-sys=auto|on|off``
   是否打开系统 IOMMU platform device。最小 Linux 和 autotest 启动流程
   不需要打开该选项。

Running
-------

下面示例假设当前目录为 QEMU 源码目录，QEMU 已构建到 ``build/``。示例中的
``/path/to/...`` 需要替换成自己的固件、内核、rootfs、workload 和 trigger
文件路径。

Build QEMU
~~~~~~~~~~

.. code-block:: bash

   $ ./configure --target-list=riscv64-softmmu --disable-werror --disable-docs
   $ ninja -C build qemu-system-riscv64

my-virtio 设备默认不参与编译。如果需要使用 ``my-virtio-*`` machine 属性，
configure 时需要显式加 ``--enable-my-virtio``：

.. code-block:: bash

   $ ./configure --target-list=riscv64-softmmu --disable-werror --disable-docs --enable-my-virtio
   $ ninja -C build qemu-system-riscv64

在 Linux 宿主上，该选项也会编译视频设备及其 backend，并自动构建库中固定版本的
FFmpeg/libvpx。视频设备是否实例化仍由 ``my-virtio-video`` 等 machine 属性决定。

启动四 endpoint 的视频 loopback 时，QOM backend 对象的 ``id`` 必须与
``my-virtio-video-backend`` 相同。下面示例使用 ``loop``，并通过 Linux initramfs
启动 guest：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M 'xiangshan-kunminghu,generated-dtb=on,my-virtio-video=on,my-virtio-video-backend=loop,my-virtio-devices=video,,video-tx,,video-enc,,video-rx' \
       -object bosc-video-loopback,id=loop \
       -m 1G -smp 2 \
       -bios /path/to/fw_jump.bin \
       -kernel /path/to/Image -initrd /path/to/initramfs.cpio \
       -append 'console=ttyS0,115200 earlycon=sbi loglevel=6 rdinit=/init cma=128M' \
       -display none -serial stdio

没有打开该选项时，运行时请求 ``my-virtio-*=on`` 会直接报错：
``my-virtio support is not compiled in; reconfigure QEMU with --enable-my-virtio``。

virtio-iommu 使用 my-virtio-lib 内置的 refmodel：

.. code-block:: bash

   $ ./configure --target-list=riscv64-softmmu --disable-docs \
       --enable-my-virtio

S1-only blk 示例中，逗号作为字符串值时需要写成双逗号：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M 'xiangshan-kunminghu,generated-dtb=on,my-virtio-iommu=on,my-virtio-blk=on,my-virtio-devices=iommu,,blk,my-virtio-iommu-devices=blk,my-virtio-iommu-mode=s1,my-virtio-blk-image=/path/to/disk.img' \
       -kernel /path/to/Image -nographic

S2-only inner KVM 示例（outer Linux 已将设备绑定到 vfio-platform）：

outer Linux 需要 ``vfio_platform.reset_required=0``；若平台不提供隔离的
MSI domain，还需要 ``vfio_iommu_type1.allow_unsafe_interrupts=1``。将
``310a1000.virtio1`` 从 ``virtio-mmio`` 解绑并通过 ``driver_override``
绑定到 ``vfio-platform`` 后，确认设备具有 ``iommu_group``，且对应的
``/dev/vfio/<group>`` 已创建。

.. code-block:: bash

   $ qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-vfio-platform=on \
       -accel kvm -cpu host -m 128M -smp 1 -bios none \
       -kernel /path/to/Image \
       -device vfio-platform,host=310a1000.virtio1,x-no-mmap=on,x-irqfd=off \
       -append 'console=ttyS0,115200 earlycon=sbi rdinit=/bin/sh loglevel=8' \
       -nographic -monitor none

``128M`` 是当前 4 KiB G-stage leaf 实现的推荐验收配置；更大内存会增加
VFIO 初始 MAP 请求的页表构建时间。inner DT 中的直通节点不得包含
``iommus``，其 DMA 地址由 outer VFIO MAP/UNMAP 通过 S2 refmodel 转换。

S1+S2 relay 验收使用 ``run-virtio-iommu-stage3-inner.sh``。该脚本运行在
outer TCG QEMU 启动的 RISC-V Linux 中：outer QEMU 先以
``my-virtio-iommu-mode=two-stage`` 创建 userspace refmodel 和 VFIO S2
控制面，脚本启动的 inner QEMU 再以
``my-virtio-iommu-relay=on`` 创建 KVM relay 和 inner S1 virtio-iommu。
inner DT 应同时包含 virtio-iommu 和 passed-through virtio-blk 的
``iommus`` 关系；脚本启动 inner shell 并在退出后恢复 outer 驱动，
inner shell 中应执行 ``/dev/vda`` 的 ext4 mount、读写和卸载检查。该路径必须在 outer RISC-V Linux 的
``/dev/kvm``、AIA hardware-accelerated KVM 和物理 ``0x311e0000`` relay
mailbox 都可用时运行。当前单 inner VM 验收已通过；relay fault event 异步
注入和多个 inner VM 的并发压力测试不在该验收结果内。

KVM software M-mode 也默认不参与编译。用于嵌套测试的 RISC-V host 版本需要
同时打开 KVM、M-mode 和 my-virtio：

.. code-block:: bash

   $ ./configure \
       --target-list=riscv64-softmmu \
       --enable-kvm \
       --enable-kvm-m-mode \
       --enable-my-virtio \
       --disable-werror --disable-docs
   $ ninja -C build qemu-system-riscv64

如果省略 ``--enable-kvm-m-mode``，普通 TCG 和 KVM direct-S 的编译及运行行为
保持不变，machine 类型中也不会出现 ``kvm-m-mode`` 属性。

Boot Linux with ``-kernel``
~~~~~~~~~~~~~~~~~~~~~~~~~~~

这是最小 Linux 启动路径。QEMU 会加载 KMH OpenSBI，并为 ``Image`` 生成
设备树：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu \
       -smp 4 -m 16G -nographic \
       -kernel /path/to/Image \
       -append "console=ttyS0,115200 earlycon loglevel=8"

这个模式只需要 CPU、串口、timer 和中断相关设备即可进入 Linux 命令行。
如果使用的是自动测试用 ``Image`` 或 initramfs，而没有打开
``autotest-dtb=on``，启动日志里出现 ``/dev/pmem0`` 不存在是预期现象。

Boot Linux directly with KVM
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

KVM 模式要求 QEMU 运行在带有 RISC-V KVM 支持的 RISC-V Linux host 上，
``/dev/kvm`` 必须存在，并且 QEMU 需要用 ``--enable-kvm`` 构建。如果需要
使用下面示例中的 my-virtio blk 设备，还需要同时使用
``--enable-my-virtio``。

``xiangshan-kunminghu`` 的 KVM 路径只支持 direct-kernel boot。Linux 直接
从 S-mode 启动，不加载内层 M-mode OpenSBI。启动时必须使用 ``-kernel``，
并使用 ``-bios none``；任何其它 ``-bios`` 固件都会被拒绝。推荐显式指定
``-cpu host``，避免把只用于 TCG 的 ``xiangshan-kunminghu`` CPU model 传给
KVM。

下面示例通过 my-virtio blk 把 raw ext4 rootfs 提供为 ``/dev/vda``：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=/path/to/rootfs.ext4 \
       -accel kvm \
       -cpu host \
       -smp 1 -m 4G \
       -bios none \
       -kernel /path/to/Image \
       -append "console=ttyS0,115200 earlycon=sbi root=/dev/vda rootfstype=ext4 rw loglevel=7" \
       -nographic \
       -no-reboot

在 KVM 中使用 ``my-virtio-genirq=on`` 时，测试 MSI 必须走 AIA hwaccel
IMSIC：命令行需要使用 ``-accel kvm,riscv-aia=hwaccel``。genirq 的测试 MSI
路径不会调用 KVM 的软件 IMSIC 注入接口；软件注入只保留给 virtio transport
完成中断这类普通设备 IRQ。

使用带有内置 initramfs 的 ``Image`` 时，可以省略 ``my-virtio-blk``、
``my-virtio-blk-image`` 和 ``root=/dev/vda``。也可以通过 ``-initrd`` 加载
单独的 initramfs。

KVM 使用 QEMU 生成的专用 DTB：timebase frequency 来自 KVM vCPU，只描述
S-mode IMSIC/APLIC，不包含 M-mode IMSIC/APLIC 或 CLINT。Kunminghu 的
S-IMSIC 使用 3-bit guest index，并实现 5 个 guest interrupt files。启动
日志中预期可以看到类似输出：

.. code-block:: text

   riscv-imsic: imsics@3b000000: guest-index-bits: 3
   riscv-aplic 31120000.aplic: 96 interrupts forwarded to MSI base 0x000000003b000000
   virtio_blk virtio0: [vda]

进行外层 TCG、内层 KVM 的嵌套测试时，不要让两层 Linux 同时写同一个 ext4
文件系统。先在外层创建临时副本，再把副本传给内层 QEMU：

.. code-block:: bash

   # mkdir -p /mnt/inner-tmp
   # mount -t tmpfs -o size=1G tmpfs /mnt/inner-tmp
   # dd if=/dev/pmem0 of=/mnt/inner-tmp/inner-rootfs.ext4 bs=8M

外层和内层都使用 ``-nographic`` 时，默认 ``Ctrl-A`` 转义会冲突。可以给
内层命令增加 ``-echr 2``，这样使用 ``Ctrl-B x`` 退出内层，使用
``Ctrl-A x`` 退出外层。

Boot M-mode payloads with KVM
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

编译并打开 ``kvm-m-mode`` 后，``-kernel`` 不再表示 direct-S Linux Image，
而是一个从 DDR 基址 ``0x80000000`` 加载的 M-mode raw payload。QEMU 把 hart
ID 放在 ``a0``，把当前生成 DTB 的地址放在 ``a1``，并让所有 hart 初始为
runnable，后续冷启动和 HSM 管理由 OpenSBI 或 payload 自己完成。

这个模式会创建 CLINT、M/S IMSIC 和 M/S APLIC。外设 IRQ 物理连接到 M-APLIC，
M-APLIC 通过 ``riscv,children`` 和 ``riscv,delegate`` 把 sources 交给
S-APLIC；现有 S-IMSIC、S-APLIC 和 KVM AIA device 仍然保留。CLINT 与生成
DTB 的 ``timebase-frequency`` 都使用 KVM vCPU timer frequency，复位后
``mtime`` 继续使用同一个 KVM timer 时间原点。属性为 ``off`` 的普通 KVM
仍然只创建和描述 S 级 AIA，不包含 CLINT 或 M 级 AIA。

最小 Hello payload 从 M-mode 配置 PMP 后 ``mret`` 到 S-mode，并通过
``0x310b0000`` 的 Kunminghu UART 打印标记：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,kvm-m-mode=on \
       -accel kvm -cpu host -smp 1 -m 128M \
       -display none -monitor none -serial stdio \
       -bios none -kernel /path/to/kvm-m-mode-xiangshan-hello.bin \
       -no-reboot

GOS 的 ``fpga-h`` 镜像把 mysbi 放在 ``0x80000000``、GOS 放在
``0x80200000``，使用同一 raw payload 路径：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,kvm-m-mode=on \
       -accel kvm -cpu host -smp 1 -m 512M \
       -display none -monitor none -serial stdio \
       -bios none -kernel /path/to/gos/Image.bin \
       -no-reboot

generic OpenSBI ``fw_payload.bin`` 同样加载到 ``0x80000000``，嵌入的 Linux
位于 ``0x80200000``，但不嵌入固定 DTB。下面示例通过 my-virtio blk 把 outer
host 的独立 block device 作为 inner Linux ``/dev/vda``：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,kvm-m-mode=on,my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=/dev/vdb \
       -accel kvm -cpu host -smp 1 -m 4G \
       -display none -monitor none -serial stdio \
       -bios none -kernel /path/to/fw_payload.bin \
       -append 'earlycon=sbi console=ttyS0,115200 rdinit=/bin/sh -- -c "if [ ! -b /dev/vda ]; then mknod /dev/vda b 254 0 || exit 1; fi; mkdir -p /newroot && mount -t ext4 -o ro,noload /dev/vda /newroot && exec /sbin/switch_root /newroot /opt/run.sh"' \
       -no-reboot

这里使用 ``rdinit`` 是因为 release ``Image`` 自带 initramfs；命令直接复用其中
的 BusyBox，只读挂载独立 inner rootfs 后执行 ``/opt/run.sh``，不修改 release
``Image`` 或原始 ext4。

以上命令都需要显式 ``-accel kvm``。使用 TCG 请求 ``kvm-m-mode=on`` 会报
``'kvm-m-mode' requires KVM acceleration``；KVM capability 缺失会报
``KVM does not support RISC-V software M-mode``。两种情况都会退出，不会
改变或降级到普通 direct-S 启动。

Boot Linux with ``fw_jump.bin``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

外部 ``fw_jump.bin`` 启动时，内核需要用 loader 放到 OpenSBI 编译时配置的
跳转地址。当前默认示例使用 ``Image`` 地址 ``0x80400000``：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image,addr=0x80400000

这种模式不能使用 ``-append``，因为 QEMU 只允许 ``-append`` 和 ``-kernel``
一起使用。bootargs 来自 QEMU 生成的设备树或固件对设备树的修改。使用
QEMU 生成设备树且没有外部 command line 时，默认串口 bootargs 为
``console=ttyS0,115200 earlycon=sbi loglevel=8``；如果同时打开
``my-virtio-console=on``，默认改为 ``console=hvc1 earlycon=sbi``。

QEMU 默认会把生成的 DTB 加载到 ``0x80200000``，作为传给 KMH OpenSBI
``fw_jump`` 的入口 FDT 地址。这个默认值匹配常见的编译配置：

.. code-block:: bash

   FW_TEXT_START=0x80000000
   FW_JUMP_FDT_OFFSET=0x200000
   FW_JUMP_OFFSET=0x400000

如果修改 ``Image`` 加载地址，需要同步用匹配的 ``FW_JUMP_OFFSET`` 重新编译
``fw_jump.bin``。如果修改 ``FW_JUMP_FDT_OFFSET``，需要用
``fw-jump-fdt-addr`` 指定 QEMU 传给 OpenSBI 的 FDT 源地址，例如：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,fw-jump-fdt-addr=0x80200000 \
       ...

FDT handoff with ``fw_jump.bin``
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``generated-dtb=on`` 只表示 QEMU 会生成 DTB，并把 DTB 放到
``fw_jump`` 约定的位置；外部 ``fw_jump.bin`` 是否最终使用这份 DTB，仍然
取决于 OpenSBI 自身的编译参数和平台代码。

OpenSBI ``fw_jump`` 的通用逻辑如下：

* 如果编译时定义了 ``FW_JUMP_FDT_ADDR``，Linux 的 ``a1`` 固定使用该地址。
* 如果编译时定义了 ``FW_JUMP_FDT_OFFSET``，Linux 的 ``a1`` 固定使用
  ``FW_TEXT_START + FW_JUMP_FDT_OFFSET``。
* 只有两者都没有定义时，``fw_jump`` 才会把 QEMU 入口传入的 ``a1`` 原样
  传给 Linux。

OpenSBI 启动早期还会尝试把入口 ``a1`` 指向的 DTB 搬运到
``fw_next_arg1()`` 返回的目标地址。因此 QEMU 的 ``fw-jump-fdt-addr`` 是
OpenSBI 入口看到的 FDT 源地址；OpenSBI 打印的 ``Next Arg1`` 是传给 Linux
的目标地址，两者可以不同，只要固件能从入口 ``a1`` 正确搬运 DTB。

如果 ``fw_jump.bin`` 内部打包了旧 DTB，或者 KMH 平台代码固定从内嵌 DTB
地址、固定 ``FDT_ADDR``、或其它编译时地址读取设备树，那么即使 QEMU 设置了
``generated-dtb=on``，这份固件也可能绕开 QEMU 生成的 DTB。可以用下面的
命令检查固件里是否存在内嵌 DTB magic：

.. code-block:: bash

   $ grep -oba $'\xd0\x0d\xfe\xed' /path/to/fw_jump.bin

如果这里有输出，需要确认该 ``fw_jump.bin`` 的平台代码是否真的使用入口
``a1`` 或 OpenSBI scratch 中的 ``next_arg1`` 作为 FDT 来源。

Boot with generated ACPI tables
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``generated-acpi=on`` 会让 QEMU 在 DDR 中生成 ACPI handoff blob。UEFI 需要
从设备树中的 ``bosc,kmh-acpi-handoff`` 节点读取 handoff 地址和大小，扫描
RSDP，并通过 ``EFI_ACPI_TABLE_PROTOCOL`` 安装这些 ACPI 表。该机制仍需要
OpenSBI 正常把 FDT 传给 UEFI，因为 handoff 地址本身通过 FDT 描述。

使用 ``fw_jump.bin`` 启动 UEFI 并打开 generated ACPI 的示例：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,generated-acpi=on \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/uefi.fd,addr=0x80200000

如果固件没有使用 QEMU 生成的 DTB，仍可以通过外部 DTB 描述同一个 handoff
区域；该 DTB 需要包含 compatible 为 ``bosc,kmh-acpi-handoff`` 的节点，且
``reg`` 与 ``acpi-handoff-addr``、``acpi-handoff-size`` 一致。handoff 地址
或大小配置错误时，QEMU 会在启动早期报错。

Use DWC PCIe
~~~~~~~~~~~~

打开 ``dw-pcie=on`` 后，QEMU 会创建 DWC PCIe RC0 和 RC1 设备。如果当前
使用 QEMU 生成的设备树，设备树会加入 ``/soc/pcie@32000000`` 和
``/soc/pcie@40000000``，compatible 都为 ``snps,dw-pcie``。当前实现先建模
最小可用 PCIe host：

* RC0 DBI window：``0x32000000``，参考 KMH DTS 的 ``dbi`` reg。
* RC0 config window：``0x67ff0000``，大小 ``0x10000``。
* RC0 低 MMIO window：CPU ``0x60000000..0x67feffff`` 映射到 PCI
  ``0x40000000..0x47feffff``。
* RC1 DBI window：``0x40000000``，参考 KMH DTS 的 ``dbi`` reg。
* RC1 config window：``0x77ff0000``，大小 ``0x10000``。
* RC1 低 MMIO window：CPU ``0x70000000..0x77feffff`` 映射到 PCI
  ``0x40000000..0x47feffff``。
* MSI 使用生成 DTB 中的 ``msi-parent = <&imsics_s>``，也就是 RISC-V
  IMSIC 外部 MSI 域。
* 如果同时打开 ``iommu-sys=on``，PCIe 节点会加入指向 system IOMMU 的
  ``iommu-map``。

QEMU DWC root port 的下游 bus 名分别为 ``dw-pcie`` 和 ``dw-pcie1``。
例如在 RC0 挂一个 virtio PCIe 网卡：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,dw-pcie=on \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image,addr=0x80400000 \
       -netdev user,id=n0 \
       -device virtio-net-pci,netdev=n0,bus=dw-pcie

启动日志中预期可以看到类似输出：

.. code-block:: text

   dw-pcie 32000000.pcie: PCI host bridge to bus 0000:00
   pci 0000:01:00.0: [1af4:1041] type 00 class 0x020000 PCIe Endpoint

RC1 上的设备把 ``bus=dw-pcie`` 改成 ``bus=dw-pcie1`` 即可。当前生成 DTB 按
``kmh-v2-synps-pcie.dtsi`` 保留 RC0 ``interrupts = <12>, <13>``、RC1
``interrupts = <15>, <16>`` 和 ``interrupt-names = "msi", "hp"``，但暂不
生成 PCI legacy INTx ``interrupt-map``。因此 ``pcieport ...
of_irq_parse_pci: failed`` 这类 legacy INTx 解析日志是预期现象；优先使用
MSI/MSI-X 设备。真实 DTS 中 64-bit high MMIO window 还没有在 QEMU 生成 DTB
中打开。

Use my-virtio MMIO devices
~~~~~~~~~~~~~~~~~~~~~~~~~~

``my-virtio-blk``、``my-virtio-net``、``my-virtio-console``、
``my-virtio-gpu`` 和 ``my-virtio-*`` input 的 machine 属性控制是否创建设备，
``my-virtio-devices`` 决定所有已启用设备的 slot 顺序。设备树仍然由
``-kernel``、``generated-dtb=on`` 或 ``autotest-dtb=on`` 这些已有路径决定；
使用外部 ``-dtb`` 时，需要外部设备树按相同 slot 顺序描述已打开的设备。

QEMU 为 my-virtio 预留 16 个 MMIO slot：

.. list-table::
   :header-rows: 1

   * - slot
     - DTB 节点
     - MMIO
     - IRQ
   * - 0
     - ``/soc/virtio0@310a0000``
     - ``0x310a0000``
     - ``15``
   * - N
     - ``/soc/virtioN@addr``
     - ``0x310a0000 + N * 0x1000``
     - ``15 + N``
   * - 15
     - ``/soc/virtio15@310af000``
     - ``0x310af000``
     - ``30``

例如 ``my-virtio-devices=blk,genirq`` 让 blk 占 slot 0、genirq 占 slot 1；
交换列表顺序也会交换两个设备的 MMIO 地址和 transport IRQ。生成 DTB 和
autotest DTB 使用 ``virtio0``、``virtio1`` 等通用节点名，ACPI 使用相同的
slot 数组生成 ``VR00``、``VR01`` 等设备。

``my-virtio-genirq=on`` 创建的设备用于向 IMSIC MSI 目标发送可编程 pattern。
Linux 驱动通过 debugfs 配置目标数量、pattern、repeat、seed 等参数，并检查
实际收到的 MSI 数量。外层 TCG Linux 使用 QEMU userspace 设备直接写 IMSIC；
内层 KVM Linux 使用 in-kernel genirq bridge，经 AIA hwaccel IMSIC 的真实 VS
interrupt file 完成中断触发。

blk 设备需要通过 ``my-virtio-blk-image`` 指定 raw image 文件：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-blk=on,my-virtio-devices=blk,my-virtio-blk-image=/path/to/disk.img \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio,addr=0x80400000

virtio-console 使用第三路 ``-serial`` 后端。下面的命令会让 UART0、UART1 和
my-virtio-console 分别监听三个 TCP 端口；连接第三个端口可以看到 Linux
virtio-console 的 ``hvc1`` 输出：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-console=on,my-virtio-devices=console \
       -smp 4 -m 16G -nographic \
       -serial tcp:127.0.0.1:2234,server,nowait \
       -serial tcp:127.0.0.1:2235,server,nowait \
       -serial tcp:127.0.0.1:2236,server,nowait \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio,addr=0x80400000

如果使用 ``fw_payload.bin``，bootargs 来自固件里打包的 DTB，需要确认该 DTB
同样使用 ``console=hvc1 earlycon=sbi``。旧的 ``console=hvc0`` 会把登录输入
绑定到 SBI HVC，而当前 OpenSBI 的 virtio-console ``getc`` 不会从 virtio RX
queue 取字符。

使用 ``Image-virtio`` 时还要确认 OpenSBI 的 FDT 位置没有覆盖内核镜像。当前
generic OpenSBI 常见配置 ``FW_JUMP_FDT_OFFSET=0x2200000`` 会让传给 Linux 的
FDT 落在 ``0x82200000``；如果 Image 从 ``0x80400000`` 加载且镜像约 60MiB，
这个位置会落在 Image/initramfs 区间内，Linux 会在解压 rootfs 时报
``uncompression error``。这种情况下需要重编 ``fw_jump.bin``，把
``FW_JUMP_FDT_OFFSET`` 或 ``FW_JUMP_FDT_ADDR`` 放到 Image 之后，或者调整
Image/FDT 的加载地址组合。

blk 和 console 可以一起打开：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-blk=on,my-virtio-console=on,my-virtio-devices=blk,,console,my-virtio-blk-image=/path/to/disk.img \
       -smp 4 -m 16G -nographic \
       -serial tcp:127.0.0.1:2234,server,nowait \
       -serial tcp:127.0.0.1:2235,server,nowait \
       -serial tcp:127.0.0.1:2236,server,nowait \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio,addr=0x80400000

``my-virtio-net=on`` 会创建 net 设备，并按 ``my-virtio-devices`` 指定的 slot
加入生成 DTB。如需从宿主机转发 SSH 到 guest，可以加上：

.. code-block:: bash

   -M xiangshan-kunminghu,generated-dtb=on,my-virtio-net=on,my-virtio-devices=net,my-virtio-net-hostfwd=tcp:0.0.0.0:2222:10.0.2.15:22

也可以让 hostfwd 的 guest IP 跟随当前 DHCP 配置：

.. code-block:: bash

   -M xiangshan-kunminghu,generated-dtb=on,my-virtio-net=on,my-virtio-devices=net,my-virtio-net-hostfwd=tcp::2222::22,my-virtio-net-network=10.10.0.0,my-virtio-net-netmask=255.255.255.0,my-virtio-net-host-ip=10.10.0.2,my-virtio-net-dhcp-start=10.10.0.15,my-virtio-net-dns-ip=10.10.0.3

VDE 共享网络可让多个实例直接互 ping，同时通过一个外部 slirp 网关访问
宿主和外网。以下示例要求用户路径中已有 ``vde_switch``、vdeplug4 和
``vdeplug_slirp`` 插件；可以把发行版软件包解包到用户目录，并为本次进程
设置 ``LD_LIBRARY_PATH`` 和 ``VDEPLUGIN_PATH``，无需系统安装。这两个
变量用于外部工具及其插件，QEMU 的静态 VDE 客户端不依赖它们。

.. code-block:: bash

   VDE_RUN=$(mktemp -d /tmp/myvirtio-vde.XXXXXX)
   vde_switch -s "$VDE_RUN/sw" -d -p "$VDE_RUN/switch.pid"
   vde_plug "$VDE_RUN/sw" "slirp:///v4/addr='10.77.0.2/24'/vnameserver=10.77.0.3"

网关的前缀中含 ``/``，需要把上例中的内部引号保留给插件解析器。
QEMU 启动时使用以下 machine 参数，并配上当前镜像匹配的固件和启动方式：

.. code-block:: bash

   -M "xiangshan-kunminghu,generated-dtb=on,my-virtio-net=on,my-virtio-devices=net,my-virtio-net-backend=vde,my-virtio-net-vde-url=$VDE_RUN/sw,my-virtio-net-mac=52:54:00:77:00:11"

另一实例配置不同 MAC，并在 guest 中分别设置 ``10.77.0.11/24``、
``10.77.0.12/24``，默认网关 ``10.77.0.2``。DNS 可以使用网关的
``10.77.0.3``；若网关宿主的首个 DNS 无法解析目标域名，可配置已验证
可达的外部 DNS，查询仍通过 slirp UDP 出口。

跨服务器时，两端各运行一个交换机，本机实例连接各自交换机。以下命令将
所有跨机帧放入一条 SSH 连接，远端需要配置匹配的可执行文件与运行库路径：

.. code-block:: bash

   vde_plug -- "$VDE_RUN/sw" = ssh -T user@remote-host \
     'vde_plug /path/to/remote/switch'

``--`` 防止 vdeplug4 将 SSH 的 ``-T`` 等参数当作自己的选项解析。
同一广播域只配置一个 DHCP/slirp 网关；``10.77.0.2`` 代表该网关所在宿主，
访问其他宿主使用其真实 IP。宿主服务需监听可访问的地址。guest 间 ICMP
不经过 slirp；通过 slirp ping 宿主或公网还取决于宿主非特权 ICMP 权限，
TCP/UDP 出口正常不表示外部 ICMP 一定可用。

``my-virtio-gpu=on`` 会创建 GPU 设备并按 ``my-virtio-devices`` 指定的 slot
加入生成 DTB。GPU backend 会启动独立 VNC server，默认监听
``127.0.0.1:5915``：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-gpu=on,my-virtio-devices=gpu,my-virtio-vnc-listen=127.0.0.1:5915 \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio-gpu,addr=0x80400000

宿主机连接这个 backend VNC server：

.. code-block:: bash

   $ vncviewer 127.0.0.1:5915

默认 VNC input backend 复用 my-virtio GPU 创建的 VNC server，所以使用
``my-virtio-keyboard``、``my-virtio-mouse`` 或 ``my-virtio-tablet`` 的默认
输入后端时，需要同时打开 ``my-virtio-gpu=on``。guest 内核需要启用
``CONFIG_VIRTIO_GPU`` 和 ``CONFIG_VIRTIO_INPUT``。启动后可以检查：

.. code-block:: bash

   # ls -l /dev/fb0 /dev/input/event*
   # cat /proc/bus/input/devices
   # dmesg | grep -i 'virtio.*input\|virtio.*gpu'

Linux 桌面通常使用 keyboard + absolute tablet，这样 VNC 光标位置可以和
guest 桌面光标对齐：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-gpu=on,my-virtio-keyboard=on,my-virtio-tablet=on,my-virtio-devices=gpu,,keyboard,,tablet,my-virtio-vnc-listen=127.0.0.1:5915 \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio-gpu,addr=0x80400000

如果 guest 需要相对鼠标输入，可以使用 keyboard + relative mouse，不要同时
打开 tablet：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-gpu=on,my-virtio-keyboard=on,my-virtio-mouse=on,my-virtio-devices=gpu,,keyboard,,mouse,my-virtio-vnc-listen=127.0.0.1:5915 \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio-gpu,addr=0x80400000

如果不想通过 VNC 输入，也可以让 input backend 直接读取宿主机 evdev。下面
示例只演示 keyboard，mouse 和 tablet 使用同样的 ``*-backend=evdev`` 和
``*-evdev=`` 形式：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,generated-dtb=on,my-virtio-keyboard=on,my-virtio-devices=keyboard,my-virtio-keyboard-backend=evdev,my-virtio-keyboard-evdev=/dev/input/eventX \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image-virtio,addr=0x80400000

宿主机 evdev 后端读取真实 ``/dev/input/eventX``，通常需要 root 权限或
``input`` 组读权限。VNC backend 不需要宿主机 evdev 权限。

Run autotest with pmem/nvdimm
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

打开 ``autotest-dtb=on`` 后，QEMU 会在生成的设备树中加入：

* trigger reserved-memory：默认 ``0x90000000``，大小 ``0x200000``。
* rootfs pmem/nvdimm：默认 ``0x3c0000000``，大小 ``0x20000000``。
* workload pmem/nvdimm：默认 ``0x3e0000000``，大小 ``0x80000000``。
* ``/memory`` 会避开 rootfs 和 workload pmem 区间，避免 Linux 把它们当作
  System RAM 使用。

autotest 不依赖 QEMU 解析 trigger。trigger 文件仍然需要用 loader 放到
``autotest-trigger-addr``，OpenSBI 会解析 trigger 并对设备树做 overlay。
如果同时打开 ``my-virtio-console=on``，QEMU 生成 DTB 的默认 bootargs 会
包含 ``task=`` 占位符，最终值仍由 OpenSBI overlay 更新。

默认自动测试命令：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,autotest-dtb=on \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image,addr=0x80400000 \
       -device loader,file=/path/to/rootfs.ext4,addr=0x3c0000000 \
       -device loader,file=/path/to/workload.ext4,addr=0x3e0000000 \
       -device loader,file=/path/to/test.trigger,addr=0x90000000

启动后预期现象：

* OpenSBI 打印 ``Next Address=0x80400000``，并给 Linux 传入有效的
  ``Next Arg1``。
* Linux command line 中出现 OpenSBI 根据 trigger overlay 后的 ``task=...``。
* rootfs 通过 ``/dev/pmem0`` 挂载。
* workload/test data 通过 ``/dev/pmem1`` 挂载。
* 自动测试脚本从 trigger 指向的 task 配置启动测试。

Change autotest addresses and sizes
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

如果要改变 rootfs、workload 或 trigger 的加载地址，需要对应的 machine
属性和 loader 地址保持一致：

* rootfs：``autotest-rootfs-addr`` 对应 rootfs ext4 的 loader 地址。
* workload：``autotest-workload-addr`` 对应 workload ext4 的 loader 地址。
* trigger：``autotest-trigger-addr`` 对应 trigger 文件的 loader 地址。

如果对应文件大小超出默认保留区间，可以再配置大小属性；不配置时使用默认
大小。``autotest-rootfs-size`` 和 ``autotest-workload-size`` 同时影响
pmem/nvdimm 节点和 reserved-memory 区间，``autotest-trigger-size`` 只影响
trigger reserved-memory 区间。

例如把 rootfs 放到 ``0x3c0000000``，workload 放到 ``0x400000000``，
trigger 放到 ``0x90000000``：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,autotest-dtb=on,autotest-workload-addr=0x400000000 \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image,addr=0x80400000 \
       -device loader,file=/path/to/rootfs.ext4,addr=0x3c0000000 \
       -device loader,file=/path/to/workload.ext4,addr=0x400000000 \
       -device loader,file=/path/to/test.trigger,addr=0x90000000

上面 rootfs 和 trigger 使用的是默认地址，所以实际命令里可以省略
``autotest-rootfs-addr`` 和 ``autotest-trigger-addr``。只有改成非默认地址时
才需要显式传入对应 machine 属性。大小属性同理，只有需要覆盖默认大小时
才需要显式传入。

Dump generated DTB
~~~~~~~~~~~~~~~~~~

调试设备树时可以导出 QEMU 生成的 DTB：

.. code-block:: bash

   $ ./build/qemu-system-riscv64 \
       -M xiangshan-kunminghu,autotest-dtb=on,dumpdtb=/tmp/kmh.dtb \
       -smp 4 -m 16G -nographic \
       -bios /path/to/fw_jump.bin \
       -device loader,file=/path/to/Image,addr=0x80400000

``generated-dtb=on`` 或 ``autotest-dtb=on`` 不能和 ``-dtb`` 同时使用。
如果需要完全使用外部设备树，请关闭 QEMU 生成 DTB 的路径，并确认固件和内核
都使用同一份 DTB。
