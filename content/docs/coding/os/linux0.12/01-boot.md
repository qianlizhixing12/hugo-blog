---
title: "Linux 0.12 启动流程：从加电到保护模式"
date: 2026-07-07
bookHidden: true
---

## 概述

Linux 0.12 的启动过程分为三个阶段：

1. **`bootsect.S`** — BIOS 加载引导扇区，将自己从 0x7C00 搬迁到 0x90000，然后加载 setup 和 system 模块
2. **`setup.S`** — 收集 BIOS 硬件信息，进入保护模式，跳转到 32 位内核
3. **`head.s`** — 设置 IDT/GDT，开启分页，最终跳转 `main()`

涉及地址空间变化，核心要点是理解 **实模式 → 保护模式** 的切换和**内存布局**的变化。

## 一、bootsect.S：引导扇区

### 1.1 BIOS 加载

机器加电后，BIOS 将软盘（或硬盘）的第一个扇区（512 字节）读入内存 `0x07C0:0x0000`（物理地址 0x7C00）并跳转执行。这个扇区就是 `bootsect.S`。

### 1.2 自搬迁：0x7C00 → 0x90000

bootsect 并不直接在 0x7C00 执行——它先把自己复制到 0x90000，然后跳过去。目的有二：
- 腾出低地址空间给后续的 system 模块（system 最终要放在 0x00000）
- 0x90000 后面紧跟 setup 模块（0x90200），形成连续布局

```asm
.equ BOOTSEG,  0x07C0          # BIOS 加载 bootsect 的位置
.equ INITSEG,  0x9000          # bootsect 搬迁目标

movw    $BOOTSEG, %ax
movw    %ax, %ds
movw    $INITSEG, %ax
movw    %ax, %es
movw    $256, %cx              # 复制 256 字 = 512 字节
xorw    %si, %si
xorw    %di, %di
cld
rep movsw
ljmp    $INITSEG, $go          # 跳转到新位置继续执行
```

### 1.3 修改软盘参数表

为了每次读取更多扇区（提高加载速度），bootsect 修改了 BIOS 的软盘参数表（int 0x1E），将每磁道最大扇区数改为 18：

```asm
movw    $0x78, %bx             # int 0x1E 向量在 0:0x78
lgs     %fs:(%bx), %si         # 取原参数表远指针
movw    $0xfef4, %di           # 复制到 0x9fef4（bootsect 栈上方）
movw    $6, %cx
rep movsw %gs:(%si), %es:(%di)
movb    $18, %es:4(%di)        # 修改最大扇区数为 18
```

### 1.4 加载 setup 和 system

```asm
.equ SETUPSEG, 0x9020          # setup 模块加载到 0x90200
.equ SYSSEG,   0x1000          # system 模块加载到 0x10000
```

- **setup 模块**：固定 4 个扇区（`SETUPLEN=4`），从第 2 扇区开始读，放到 0x90200
- **system 模块**：较大，逐段读入，放到 0x10000。`read_it` 函数通过 BIOS int 0x13 循环读取，每次自动处理 64KB 边界和磁道切换

```asm
load_setup:
    movw    $0x0002, %cx        # CH=0(磁道), CL=2(起始扇区)
    movw    $0x0200, %bx        # ES:BX = 0x9000:0x0200
    movw    $(0x0200+SETUPLEN), %ax  # AH=2(读), AL=4(扇区数)
    int     $0x13
    jnc     load_system         # 成功则继续加载 system
```

### 1.5 自动选择根设备

bootsect 根据每磁道扇区数自动判断软盘类型，设置根设备号：

```asm
movw    sectors, %bx
movw    $0x0208, %ax           # /dev/ps0 — 1.2M (15 扇区/磁道)
cmpw    $15, %bx
je      root_defined
movw    $0x021c, %ax           # /dev/PS0 — 1.44M (18 扇区/磁道)
cmpw    $18, %bx
je      root_defined
```

最后跳转到 setup 模块：`ljmp $SETUPSEG, $0`。

### 1.6 bootsect 内存布局总结

```
0x00000 ───────────────────────  (暂空，system 将被搬到此)
0x07C00 ───────────────────────  bootsect 原始位置（已废弃）
0x10000 ───────────────────────  system 模块
0x90000 ───────────────────────  bootsect（搬迁后）
0x90200 ───────────────────────  setup 模块
0x90A00 ───────────────────────  setup 之后（BIOS 参数存放区）
```

## 二、setup.S：进入保护模式

### 2.1 收集 BIOS 硬件信息

setup 利用实模式下的 BIOS 中断，收集系统参数并保存到 0x90000 区域（该区域在进入保护模式后仍可访问）。采集的信息包括：

| 地址       | 内容             | BIOS 调用              |
| ---------- | ---------------- | ---------------------- |
| 0x90000    | 光标位置         | int 0x10 AH=03h        |
| 0x90002    | 扩展内存大小(KB) | int 0x15 AH=88h        |
| 0x90006    | 显示模式/列数    | int 0x10 AH=0Fh        |
| 0x90008-0C | EGA/VGA 参数     | int 0x10 AH=12h BL=10h |
| 0x90080    | 硬盘 0 参数表    | int 0x41 向量          |
| 0x90090    | 硬盘 1 参数表    | int 0x46 向量          |

这些数据供后续 `main()` 函数中的 `time_init`、`con_init`、`hd_init` 等使用。

### 2.2 搬运 system 到 0x00000

保护模式下内核运行在 0x00000，所以 setup 在进入保护模式前，用 `rep movsw` 将 system 从 0x10000 搬到 0x00000：

```asm
mov_system:
    cld
    movw    $0x0000, %ax
do_move:
    movw    %ax, %es           # 目标段 = ax
    addw    $0x1000, %ax
    cmpw    $0x9000, %ax       # 最多搬到 0x90000
    jz      a20
    movw    %ax, %ds           # 源段 = ax+0x1000
    xorw    %di, %di
    xorw    %si, %si
    movw    $0x8000, %cx       # 每次搬 64KB
    rep movsw
    jmp     do_move
```

每次循环搬 64KB（0x8000 字），源和目标段差 0x1000（即恰好 64KB 偏移）。

### 2.3 设置 GDT 和 IDT

```asm
lidt    idt_48                  # 加载空 IDT（暂不处理中断）
lgdt    gdt_48                  # 加载 GDT
```

GDT 中定义了两个段描述符（基址 0，界限 8MB）：
- 段 0：空描述符
- 段 1（8）：代码段，DPL=0，可读可执行
- 段 2（0x10）：数据段，DPL=0，可读可写

两个段都是**基址=0、界限=8MB**的平坦模型。

### 2.4 开启 A20 地址线

A20 是 8086 兼容遗留问题——实模式下只能访问 1MB，第 21 条地址线（A20）被强制拉低。进入保护模式前必须开启：

```asm
    call    empty_8042
    movb    $0xD1, %al         # 键盘控制器命令：写输出端口
    outb    %al, $0x64
    call    empty_8042
    movb    $0xDF, %al         # 开启 A20
    outb    %al, $0x60
```

### 2.5 重编程 8259A 中断控制器

PC 的 8259A 默认将 IRQ0-IRQ7 映射到 int 0x08-0x0F，IRQ8-IRQ15 映射到 int 0x70-0x77。但这些中断号与 Intel 保留的异常向量冲突。setup 将它们重新映射：

- 主 8259A：IRQ0-IRQ7 → int 0x20-0x27
- 从 8259A：IRQ8-IRQ15 → int 0x28-0x2F

```asm
    movb    $0x11, %al         # ICW1: 边沿触发、级联、需要 ICW4
    outb    %al, $0x20         # 主片
    outb    %al, $0xA0         # 从片
    movb    $0x20, %al         # ICW2: 主片起始中断号 0x20
    outb    %al, $0x21
    movb    $0x28, %al         # ICW2: 从片起始中断号 0x28
    outb    %al, $0xA1
    ...
```

### 2.6 进入保护模式

```asm
    movw    $0x0001, %ax       # CR0 的 PE 位（bit 0）
    lmsw    %ax                # 加载机器状态字 = 置 CR0.PE=1
    ljmp    $8, $0             # 跳转到段选择子 8、偏移 0 → 物理地址 0x00000
```

`lmsw` 是 80286 时代的指令，等价于 `mov %eax, %cr0`。这里进入保护模式并跳转到物理地址 0x00000 —— 也就是 `head.s` 的 `startup_32`。

## 三、head.s：32 位启动

### 3.1 初始化段寄存器和栈

```asm
startup_32:
    movl $0x10, %eax
    movw %ax, %ds              # 数据段选择子 = 0x10
    movw %ax, %es
    movw %ax, %fs
    movw %ax, %gs
    lss stack_start, %esp      # 设置系统栈
```

### 3.2 重新设置 IDT 和 GDT

setup 中设置的 IDT 是空的，head.s 重新构建一个包含 256 个中断门的 IDT，全部指向 `ignore_int`（默认中断处理——打印 "Unknown interrupt"）：

```asm
setup_idt:
    leal ignore_int, %edx
    movl $0x00080000, %eax     # 段选择子 = 0x08
    movw %dx, %ax
    movw $0x8E00, %dx          # 中断门：DPL=0, Present
    leal idt, %edi
    movl $256, %ecx
rp_sidt:
    movl %eax, (%edi)
    movl %edx, 4(%edi)
    addl $8, %edi
    decl %ecx
    jne rp_sidt
```

### 3.3 检查 A20 和数学协处理器

```asm
    xorl %eax, %eax
1:  incl %eax
    movl %eax, 0x000000        # 写 0x000000
    cmpl %eax, 0x100000        # 读 0x100000 —— 如果 A20 未开，二者相同
    je 1b                      # 相同 → 死循环（A20 未开）
```

### 3.4 开启分页机制

Linux 0.12 使用两级页表（页目录 + 4 个页表），实现 0-16MB 的恒等映射（虚拟地址 = 物理地址）：

```asm
setup_paging:
    movl $1024*5, %ecx         # 清零 5 页（pg_dir + 4 page tables）
    xorl %eax, %eax
    xorl %edi, %edi
    cld; rep stosl

    movl $pg0+7, pg_dir        # 页目录[0] = pg0 物理地址 | 111b
    movl $pg1+7, pg_dir+4      # 页目录[1] = pg1 物理地址 | 111b
    movl $pg2+7, pg_dir+8
    movl $pg3+7, pg_dir+12

    movl $pg3+4092, %edi
    movl $0xfff007, %eax       # 最后一页：物理地址 0xFFF000 | 111b
    std
1:  stosl                      # 从高到低填充页表项
    subl $0x1000, %eax
    jge 1b

    xorl %eax, %eax
    movl %eax, %cr3            # CR3 = 页目录基址（0）
    movl %cr0, %eax
    orl $0x80000000, %eax      # 置 PG 位
    movl %eax, %cr0            # 开启分页！
```

页表组织（物理地址）：

```
0x0000 ──────────── pg_dir（页目录，4KB）
0x1000 ──────────── pg0（映射 0-4MB）
0x2000 ──────────── pg1（映射 4-8MB）
0x3000 ──────────── pg2（映射 8-12MB）
0x4000 ──────────── pg3（映射 12-16MB）
0x5000 ──────────── tmp_floppy_area（软盘 DMA 临时缓冲区）
```

注意：页目录和页表本身占据了 0x0000-0x4FFF，这正是 `startup_32` 代码所在区域 —— 分页建立后这些代码就被覆盖了，所以 `setup_paging` 是 head.s 中的最后一段代码。

### 3.5 跳转到 main()

```asm
after_page_tables:
    pushl $0                    # 参数 3: envp
    pushl $0                    # 参数 2: argv
    pushl $0                    # 参数 1: 预留
    pushl $L6                   # main 的返回地址
    pushl $main                 # main 的入口地址
    jmp setup_paging            # 设置分页，然后用 ret 跳转到 main
```

这里没有用 `call main`，而是用 `jmp setup_paging` → `ret` 方式进入 main。原因：分页开启后 `setup_paging` 的 `ret` 指令从栈上弹出 `main` 的地址，执行流程自然地跳转到 `main()`。如果 main 返回（理论上不会），则回到 `L6` 死循环。

## 四、启动流程整体视图

```
BIOS 加电自检
  │
  ▼
加载 bootsect 到 0x7C00
  │
  ├─ 复制自身到 0x90000
  ├─ 加载 setup 到 0x90200
  ├─ 加载 system 到 0x10000
  └─ 跳转 setup ───────────────────────┐
                                        ▼
                               setup 收集 BIOS 参数
                                 ├─ 存到 0x90000 区域
                                 ├─ 搬运 system: 0x10000 → 0x00000
                                 ├─ 设置 GDT/IDT
                                 ├─ 开启 A20
                                 ├─ 重编程 8259A
                                 └─ 进入保护模式 ──────────────────┐
                                                                    ▼
                                                          head.s 32 位启动
                                                            ├─ 初始化段寄存器
                                                            ├─ 重建 IDT/GDT
                                                            ├─ 开启分页
                                                            └─ 跳转 main() ──► 内核初始化
```

## 五、关键设计点

1. **实模式 → 保护模式的桥梁**：setup 是最后一段 16 位实模式代码，head 是第一段 32 位保护模式代码
2. **地址空间复用**：页目录建在 0x0000，恰好覆盖了 head 代码，分页开启后代码被覆盖，所以开启分页的代码必须将 ret 地址计算好放在栈上
3. **平坦内存模型**：GDT 中代码段和数据段基址都是 0，虚拟地址即物理地址（恒等映射）
4. **中断重映射**：保护模式下异常向量 0-31 已被 Intel 占用，必须把硬件中断映射到 0x20+ 以避免冲突
