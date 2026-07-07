---
title: "Linux 0.12 内核初始化：main() 到第一个进程"
date: 2026-07-07
bookHidden: true
---

## 概述

`boot/head.s` 开启分页后跳转到 `init/main.c` 中的 `main()` 函数，这是 C 语言内核的入口。`main()` 负责初始化全部内核子系统，最终创建进程 1（init 进程）并进入用户态。

## 一、main() 函数全貌

```c
void main(void)
{
    // 1. 读取 setup 保存的 BIOS 参数
    ROOT_DEV = ORIG_ROOT_DEV;
    memory_end = (1 << 20) + (EXT_MEM_K << 10);   // 1MB + 扩展内存

    // 2. 计算内存边界（最大 16MB）
    if (memory_end > 16 * 1024 * 1024)
        memory_end = 16 * 1024 * 1024;

    // 3. 分配缓冲区内存（1M/2M/4M 取决于总内存）
    if (memory_end > 12 * 1024 * 1024)
        buffer_memory_end = 4 * 1024 * 1024;
    else if (memory_end > 6 * 1024 * 1024)
        buffer_memory_end = 2 * 1024 * 1024;
    else
        buffer_memory_end = 1 * 1024 * 1024;
    main_memory_start = buffer_memory_end;

    // 4. 依次初始化各子系统
    mem_init(main_memory_start, memory_end);   // 物理内存管理
    trap_init();                                // 异常处理
    blk_dev_init();                             // 块设备
    chr_dev_init();                             // 字符设备
    tty_init();                                 // TTY 终端
    time_init();                                // 系统时间
    sched_init();                               // 进程调度
    buffer_init(buffer_memory_end);             // 缓冲区高速缓存
    hd_init();                                  // 硬盘驱动
    floppy_init();                              // 软盘驱动

    sti();                                      // 开中断
    move_to_user_mode();                        // 切换到用户态
    if (!fork())                                // 创建进程 1
        init();
    for (;;) pause();                           // 进程 0 进入 idle 循环
}
```

## 二、内存布局规划

Linux 0.12 最大支持 **16MB 物理内存**。内存被划分为三个区域：

```
0x000000 ──────────── 内核代码/数据（包括页表）
         ...          （约 640KB，head.s 之后的部分）
0x0????? ──────────── main_memory_start（缓冲区开始）
         ...          高速缓冲区（buffer cache）
0x?????? ──────────── buffer_memory_end
         ...          主内存区（供进程使用）
0xFFFFFF ──────────── memory_end（最大 16MB）
```

`mem_init()` 从 `main_memory_start` 开始管理物理页，而 `buffer_init()` 管理 `0x0????-buffer_memory_end` 之间的缓冲区。

## 三、各子系统初始化详解

### 3.1 mem_init() — 物理页管理

```c
void mem_init(long start_mem, long end_mem)
{
    int i;
    HIGH_MEMORY = end_mem;
    for (i=0 ; i<PAGING_PAGES ; i++)
        mem_map[i] = USED;
    i = MAP_NR(start_mem);          // 起始页号
    end_mem -= start_mem;
    end_mem >>= 12;                 // 可管理页数
    while (end_mem-- > 0)
        mem_map[i++] = 0;           // 标记为空闲
}
```

使用 `mem_map[]` 数组（位图）管理物理页：每个字节对应一个 4KB 物理页，`0` 表示空闲，`100` 表示被占用（引用计数）。

### 3.2 trap_init() — 异常处理

设置 IDT 中的异常处理项，包括：
- 除零异常（int 0）
- 调试异常（int 1）
- NMI（int 2）
- 断点（int 3）
- 溢出（int 4）
- 非法指令（int 6）
- 设备不存在（int 7）—— 用于 **协处理器延迟加载**
- 页错误（int 14）—— 用于 **缺页异常处理**（demand paging）
- 协处理器错误（int 16）

```c
void trap_init(void) {
    set_trap_gate(0, &divide_error);
    set_trap_gate(14, &page_fault);
    set_trap_gate(7, &device_not_available);  // FPU lazy loading
    ...
}
```

### 3.3 blk_dev_init() / chr_dev_init() — 设备框架

```c
void blk_dev_init(void) {
    for (int i=0; i<NR_BLK_DEV; i++)
        blk_dev[i].request_fn = NULL;
}
```

块设备和字符设备都使用数组驱动的设计：`blk_dev[MAJOR_NR]` 和 `chrdev[MAJOR_NR]` 通过主设备号索引，每个驱动初始化时将自己注册到对应槽位。

### 3.4 tty_init() — 终端初始化

初始化三个串行终端 + 4 个虚拟控制台：

```c
void tty_init(void) {
    rs_init();        // 串行终端
    con_init();       // 控制台（显示器+键盘）
}
```

`con_init()` 从 `0x90000` 区域读取 setup 阶段保存的显示参数（列数、行数、显示类型），定位显存基址（MDA=0xB0000, CGA=0xB8000, EGA/VGA=0xA0000/0xB8000）。

### 3.5 time_init() — 系统时间

通过 CMOS 端口读取实时时钟：

```c
#define CMOS_READ(addr) ({ outb_p(0x80|addr, 0x70); inb_p(0x71); })

static void time_init(void) {
    struct tm time;
    do {
        time.tm_sec  = CMOS_READ(0);
        time.tm_min  = CMOS_READ(2);
        time.tm_hour = CMOS_READ(4);
        time.tm_mday = CMOS_READ(7);
        time.tm_mon  = CMOS_READ(8);
        time.tm_year = CMOS_READ(9);
    } while (time.tm_sec != CMOS_READ(0));  // 防止跨秒读取
    startup_time = kernel_mktime(&time);
}
```

`do-while` 循环确保秒值在读取前后一致（不是跨秒读到的半截数据）。

### 3.6 sched_init() — 进程调度

这是最关键的子系统初始化：

```c
void sched_init(void) {
    // 1. 在 GDT 中为任务 0 设置 TSS 和 LDT 描述符
    set_tss_desc(gdt+FIRST_TSS_ENTRY, &(inittask.task.tss));
    set_ldt_desc(gdt+FIRST_LDT_ENTRY, &(inittask.task.ldt));

    // 2. 初始化 task[] 数组
    for (i=1; i<NR_TASKS; i++)
        task[i] = NULL;

    // 3. 清除 NT 标志
    __asm__("pushfl ; andl $0xffffbfff,(%esp) ; popfl");

    // 4. 加载任务 0 的 TSS 和 LDT
    ltr(0);
    lldt(0);

    // 5. 设置 8253 定时器（100Hz）
    outb_p(0x36, 0x43);
    outb_p(LATCH & 0xff, 0x40);
    outb(LATCH >> 8, 0x40);

    // 6. 注册时钟中断和系统调用
    set_intr_gate(0x20, &timer_interrupt);
    outb(inb_p(0x21) & ~0x01, 0x21);        // 开启 IRQ0
    set_system_gate(0x80, &system_call);
}
```

关键点：**任务 0 的 TSS/LDT 在 GDT 中占据前两个槽位**，后续 fork 创建的任务依次往后排。

### 3.7 buffer_init() — 缓冲区高速缓存

```c
void buffer_init(long buffer_end) {
    struct buffer_head *h = start_buffer;
    struct buffer_head *b;
    int i;

    // 缓冲区紧随内核 BSS 之后
    b = (struct buffer_head *) ((buffer_end - BLOCK_SIZE) & PAGE_MASK);

    while ((b -= BLOCK_SIZE) >= (struct buffer_head *)(h + NR_BUFFERS)) {
        h->b_dev = 0;
        h->b_dirt = 0;
        h->b_count = 0;
        h->b_lock = 0;
        h->b_uptodate = 0;
        h->b_wait = NULL;
        h->b_next = NULL;
        h->b_prev = NULL;
        h->b_data = (char *)b;
        h->b_prev_free = h - 1;
        h->b_next_free = h + 1;
        h++;
        NR_BUFFERS++;
    }
    free_list = start_buffer;
    hash_table[0] = NULL;
}
```

缓冲区从 `buffer_memory_end` 向下分配（与内核堆增长方向相反），每个 buffer 包含 `buffer_head`（元数据）和 `b_data`（1KB 数据区）。所有空闲 buffer 组成双向链表 `free_list`，已使用的 buffer 按设备号+块号 hash 到 `hash_table[]`。

### 3.8 hd_init() / floppy_init() — 磁盘驱动

硬盘驱动注册 `do_hd_request` 为请求处理函数，并设置 int 0x2E 为硬盘中断处理入口：

```c
void hd_init(void) {
    blk_dev[MAJOR_NR].request_fn = DEVICE_REQUEST;
    set_intr_gate(0x2E, &hd_interrupt);     // IRQ14 (硬盘中断)
    outb_p(inb_p(0x21) & 0xfb, 0x21);      // 开启主 8259A IRQ2 (级联)
    outb(inb_p(0xA1) & 0xbf, 0xA1);        // 开启从 8259A IRQ6
}
```

## 四、任务 0 → 任务 1（init 进程）

### 4.1 move_to_user_mode()

```c
#define move_to_user_mode() \
__asm__ ( \
    "movl %%esp,%%eax\n\t"      \
    "pushl $0x17\n\t"           /* SS = 0x17 (用户数据段, LDT) */ \
    "pushl %%eax\n\t"           /* ESP */ \
    "pushfl\n\t"                /* EFLAGS */ \
    "pushl $0x0f\n\t"           /* CS = 0x0F (用户代码段, LDT) */ \
    "pushl $1f\n\t"             /* EIP */ \
    "iret\n"                    \
    "1:\tmovl $0x17,%%eax\n\t"  \
    "movw %%ax,%%ds\n\t"        /* 设置用户数据段 */ \
    "movw %%ax,%%es\n\t"        \
    "movw %%ax,%%fs\n\t"        \
    "movw %%ax,%%gs"            \
    :::"ax")
```

通过手工构造 iret 栈帧，模拟从用户态中断返回，将 CPL 从 0（内核态）切换到 3（用户态）。注意这里利用了任务 0 在 **LDT** 中定义的代码段（选择子 0x0F）和数据段（选择子 0x17）。

### 4.2 fork() 创建进程 1

```c
    sti();
    move_to_user_mode();
    if (!fork())
        init();
```

在用户态下调用 `fork()`，创建进程 1：
- **父进程（进程 0）**：`fork()` 返回子进程 pid（非 0），进入 `for(;;) pause()` 死循环，成为 idle 任务
- **子进程（进程 1）**：`fork()` 返回 0，执行 `init()`

### 4.3 init() — 第一个用户进程

```c
void init(void) {
    setup((void *)&drive_info);     // 加载硬盘分区表、挂载根文件系统
    (void) open("/dev/tty1", O_RDWR, 0);
    (void) dup(0);                  // 复制 fd → fd 1 (stdout)
    (void) dup(0);                  // 复制 fd → fd 2 (stderr)

    // 尝试执行 /etc/rc
    if (!(pid = fork())) {
        close(0);
        if (open("/etc/rc", O_RDONLY, 0))
            exit(1);                // 没有 /etc/rc 也不怕
        execve("/bin/sh", argv_rc, envp_rc);
        exit(2);
    }
    wait(&i);  // 等待 /etc/rc 执行完毕

    // 主循环：为每个 tty 启动 shell
    while (1) {
        if ((pid = fork()) < 0) {
            printf("Fork failed in init\r\n");
            continue;
        }
        if (!pid) {
            close(0); close(1); close(2);
            setsid();
            (void) open("/dev/tty1", O_RDWR, 0);
            (void) dup(0); (void) dup(0);
            exit(execve("/bin/sh", argv, envp));
        }
        wait(&i);  // shell 退出后重启
        printf("\n\rchild %d died with code %04x\n\r", pid, i);
        sync();
    }
}
```

init 进程的工作：
1. 调用 `setup()` 加载分区表
2. 打开 `/dev/tty1` 作为标准输入、标准输出、标准错误
3. 尝试执行 `/etc/rc` 启动脚本
4. 进入主循环：为每个退出的 shell 重新 `fork` + `execve`

## 五、初始化时序图

```
head.s                        main()                             进程 1
  │                             │
  ├─ 开启分页                   │
  └─ jmp main ─────────────────►│
                                ├─ 计算内存布局
                                ├─ mem_init()      物理页管理
                                ├─ trap_init()     异常处理
                                ├─ blk_dev_init()  块设备框架
                                ├─ chr_dev_init()  字符设备框架
                                ├─ tty_init()      终端
                                ├─ time_init()     系统时钟
                                ├─ sched_init()    进程调度
                                ├─ buffer_init()   缓冲区块缓存
                                ├─ hd_init()       硬盘
                                ├─ floppy_init()   软盘
                                ├─ sti()           开中断
                                ├─ move_to_user_mode()  切换到用户态
                                ├─ fork() ──────────────────────► init()
                                │                                      ├─ setup()
                                │  (进程 0 进入 idle)                  ├─ open /dev/tty1
                                │                                      ├─ fork + execve /bin/sh
                                │                                      └─ 循环维护 shell
```

## 六、关键设计点

1. **内存三段式布局**：内核代码/数据 → 缓冲区缓存 → 用户可用内存
2. **设备驱动数组化注册**：`blk_dev[]` / `chrdev[]` 通过主设备号索引，各驱动在 `xxx_init()` 中自我注册
3. **进程 0 作为 idle**：进程 0 在完成初始化后永远执行 `pause()`，当没有其他可运行任务时调度器选中它
4. **init 进程（pid=1）的特殊地位**：它是所有用户进程的祖先，负责维护 shell 生命周期
5. **内核态 → 用户态切换**：通过手工构造 `iret` 栈帧实现特权级切换，优雅且高效
