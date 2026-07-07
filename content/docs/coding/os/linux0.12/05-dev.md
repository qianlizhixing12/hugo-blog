---
title: "Linux 0.12 设备驱动：块设备、字符设备与控制台"
date: 2026-07-07
bookHidden: true
---

## 概述

Linux 0.12 的设备驱动分为两大类：

- **块设备**（`kernel/blk_drv/`）—— 硬盘（`hd.c`）、软盘（`floppy.c`）、RAM 盘（`ramdisk.c`）
- **字符设备**（`kernel/chr_drv/`）—— 控制台（`console.c`）、键盘（`keyboard.S`）、串口（`serial.c`）、TTY（`tty_io.c`）、伪终端（`pty.c`）

两者都采用主设备号 + 数组驱动的注册模型，全部代码量约 4000 行。

## 一、块设备驱动框架

### 1.1 请求队列机制

块设备 I/O 不直接执行，而是将请求放入队列，由统一的 `ll_rw_block()` 调度：

```c
// kernel/blk_drv/ll_rw_blk.c
struct blk_dev_struct {
    void (*request_fn)(void);         // 设备请求处理函数
    struct request *current_request;  // 当前请求
};

struct blk_dev_struct blk_dev[NR_BLK_DEV];

struct request {
    int dev;                          // 设备号
    int cmd;                          // READ 或 WRITE
    int errors;                       // 错误计数
    unsigned long sector;             // 起始扇区号
    unsigned long nr_sectors;         // 扇区数
    char *buffer;                     // 数据缓冲区
    struct task_struct *waiting;      // 等待此请求完成的任务
    struct buffer_head *bh;           // 缓冲区头
    struct request *next;             // 链表下一个
};
```

### 1.2 ll_rw_block() — 统一入口

```c
void ll_rw_block(int rw, struct buffer_head *bh) {
    unsigned int major = MAJOR(bh->b_dev);

    // 数据必须在 1MB 以内（DMA 限制）
    if (major == 2 && (bh->b_data - 1024) < (char *)0x100000)
        panic("DMA buffer below 1MB");

    make_request(major, rw, bh);
}

static void make_request(int major, int rw, struct buffer_head *bh) {
    struct request *req;

    // 查找或创建请求
    // ... 将请求加入链表

    // 如果设备空闲，立即执行
    if (!blk_dev[major].current_request)
        blk_dev[major].request_fn();
}
```

请求处理的核心宏：

```c
#define INIT_REQUEST \
    if (!CURRENT) return;              \
    while (CURRENT->cmd == -1) {       \
        struct task_struct *tsk = CURRENT->waiting; \
        CURRENT->waiting = NULL;       \
        wake_up(&tsk);                 \
        CURRENT = CURRENT->next;       \
        if (!CURRENT) return;          \
    }
```

每个驱动在 `do_xxx_request()` 开头调用 `INIT_REQUEST`，自动跳过已完成的请求并唤醒等待任务。

### 1.3 请求完成：end_request()

```c
extern inline void end_request(int uptodate) {
    DEVICE_OFF(CURRENT->dev);
    if (CURRENT->bh) {
        CURRENT->bh->b_uptodate = uptodate;
        CURRENT->bh->b_dirt = 0;
        unlock_buffer(CURRENT->bh);
    }
    if (!uptodate)
        printk("I/O error: dev %04x, block %d\n", CURRENT->dev, CURRENT->sector);
    wake_up(&CURRENT->waiting);
    CURRENT->cmd = -1;      // 标记为已完成
    CURRENT = CURRENT->next; // 下一个请求
}
```

## 二、硬盘驱动（hd.c）

### 2.1 硬件接口

Linux 0.12 使用 **PIO 模式**与 IDE/ATA 硬盘通信（非 DMA 模式），通过 I/O 端口读写：

- `0x1F0` (HD_DATA)：数据端口
- `0x1F1` (HD_ERROR)：错误码
- `0x1F2` (HD_NSECTOR)：扇区计数
- `0x1F3` (HD_SECTOR)：扇区号
- `0x1F4` (HD_LCYL)：柱面号低字节
- `0x1F5` (HD_HCYL)：柱面号高字节
- `0x1F6` (HD_CURRENT)：驱动器/磁头号
- `0x1F7` (HD_STATUS/HD_CMD)：状态/命令

### 2.2 出站指令

```c
static void hd_out(unsigned int drive, unsigned int nsect, unsigned int sect,
                   unsigned int head, unsigned int cyl, unsigned int cmd,
                   void (*intr_addr)(void)) {
    register int port asm("dx");
    SET_INTR(intr_addr);               // 设置中断处理函数
    outb_p(hd_info[drive].ctl, HD_CMD);
    port = HD_DATA;
    outb_p(hd_info[drive].wpcom >> 2, ++port);  // 预补偿
    outb_p(nsect, ++port);             // 扇区数
    outb_p(sect, ++port);              // 扇区号
    outb_p(cyl, ++port);               // 柱面低字节
    outb_p(cyl >> 8, ++port);          // 柱面高字节
    outb_p(0xA0 | (drive << 4) | head, ++port); // 驱动器+磁头
    outb(cmd, ++port);                 // 命令码
}
```

### 2.3 读写中断处理

读操作使用 `read_intr()`，写操作使用 `write_intr()`：

```c
static void read_intr(void) {
    if (win_result()) {                // 检查错误
        bad_rw_intr();
        do_hd_request();
        return;
    }
    port_read(HD_DATA, CURRENT->buffer, 256);  // 读 256 字 = 512 字节
    CURRENT->buffer += 512;
    CURRENT->sector++;
    if (--CURRENT->nr_sectors) {
        SET_INTR(&read_intr);           // 还有扇区 → 继续中断读
        return;
    }
    end_request(1);                     // 完成
    do_hd_request();                    // 处理下一个请求
}
```

**中断驱动**：每次读一个扇区后产生中断，在中断处理中判断是否还有剩余扇区 → 继续读或结束请求。

### 2.4 分区表解析

```c
int sys_setup(void *BIOS) {
    // 从 BIOS 参数表获取硬盘几何信息（柱面/磁头/扇区）
    // 读取第 0 块（MBR）的前 512 字节
    bh = bread(0x300 + drive * 5, 0);

    // 检查分区表魔数 0xAA55
    if (bh->b_data[510] != 0x55 || bh->b_data[511] != 0xAA) {
        panic("Bad partition table");
    }

    // 解析 4 个主分区
    p = 0x1BE + (void *)bh->b_data;
    for (i = 1; i < 5; i++, p++) {
        hd[i + 5*drive].start_sect = p->start_sect;
        hd[i + 5*drive].nr_sects = p->nr_sects;
    }
}
```

## 三、软盘驱动（floppy.c）

软盘驱动比硬盘复杂得多，因为需要处理：

1. **DMA 传输**：软盘使用 DMA 通道 2，且要求缓冲区在物理内存前 16MB 内
2. **马达控制**：马达有启动延迟，空闲后需定时关闭
3. **磁道寻道**：先寻道再读写，寻道需要校准延迟
4. **换盘检测**：需要检测用户是否换了软盘

### 3.1 DMA 缓冲区限制

```c
// boot/head.s
.org 0x5000
tmp_floppy_area:
    .fill 1024, 1, 0
```

当 DMA 缓冲区跨越 64KB 边界时，软盘驱动使用 `tmp_floppy_area` 作为中转缓冲区（先 DMA 到此，再拷贝到目标）。

### 3.2 请求处理流程图

```
do_fd_request()
    │
    ├─ 检查是否需要寻道
    │   ├─ YES → seek_interrupt()
    │   └─ NO ↓
    ├─ 计算扇区号（CHS → LBA → 物理扇区）
    ├─ 设置 DMA 通道
    ├─ 发命令到 FDC
    │   └─ rw_interrupt() → 传输完成
    ├─ 如果有剩余扇区：继续
    └─ end_request()
```

## 四、字符设备框架

### 4.1 TTY 子系统

Linux 0.12 的 TTY 子系统遵循 "行规程"（line discipline）设计：

```
用户进程 ←→ tty_io.c（读写接口）
            ↕
          tty_queue（缓冲队列）
            ↕
          console.c / serial.c / pty.c（硬件驱动）
```

核心数据结构：

```c
struct tty_struct {
    struct termios termios;             // 终端属性
    int pgrp;                           // 进程组
    struct tty_queue read_q;            // 读队列
    struct tty_queue write_q;           // 写队列
    struct tty_queue secondary;         // 辅助队列（加工后的数据）
    void (*write)(struct tty_struct *); // 输出函数指针
};
```

### 4.2 控制台驱动（console.c）

控制台是屏幕上能看到的文字界面，驱动负责：

- 检测显示卡类型（MDA/CGA/EGA/VGA）
- 定位显存基址
- 实现滚动、光标移动、字符输出
- VT102 转义序列解析

显示卡检测：

```c
void con_init(void) {
    // 读取 setup 保存的显示参数
    video_type = ORIG_VIDEO_MODE;

    if (ORIG_VIDEO_EGA_BX == 0x10) {
        // Monochrome: 基址 = 0xB0000
        video_mem_base = 0xB0000;
    } else {
        // Color: 基址 = 0xB8000（文本模式）
        video_mem_base = 0xB8000;
    }
}
```

画面上滚（scrup）：

```c
static void scrup(void) {
    // 从第 2 行开始复制到第 1 行（行数-1 行）
    // 最后一行填充空格
    // 如果支持硬件滚动（EGA+），使用硬件寄存器操作
}
```

### 4.3 键盘驱动（keyboard.S）

键盘驱动由两部分组成：

- `keyboard.S`：汇编中断处理，读取键盘扫描码
- `keyboard.c` 部分：将扫描码转换为 ASCII 或控制序列

键盘中断（int 0x21）：

```asm
_keyboard_interrupt:
    pushl %eax
    pushl %ebx
    pushl %ecx
    pushl %edx
    pushw %ds
    pushw %es

    inb $0x60, %al          # 读取扫描码
    testb $0x80, %al        # 判断按下还是释放
    jne key_release

    # 查表转码 → 放入 tty 读队列

    inb $0x61, %al          # 应答键盘
    outb %al, $0x61
    movb $0x20, %al         # EOI
    outb %al, $0x20
    popw %es
    popw %ds
    ...
    iret
```

## 五、设备驱动注册

所有设备驱动在 `main()` 中依次初始化：

```c
void main(void) {
    ...
    blk_dev_init();      // 块设备框架
    chr_dev_init();      // 字符设备框架
    tty_init();          // TTY + 串口 + 控制台
    buffer_init(...);    // 缓冲区高速缓存
    hd_init();           // 硬盘驱动 → 注册 blk_dev[3].request_fn
    floppy_init();       // 软盘驱动 → 注册 blk_dev[2].request_fn
    sti();               // 开中断，设备开始工作
    ...
}
```

注册过程：

```c
void hd_init(void) {
    blk_dev[MAJOR_NR].request_fn = DEVICE_REQUEST;  // 注册到块设备表
    set_intr_gate(0x2E, &hd_interrupt);              // 注册中断处理
    outb_p(inb_p(0x21) & 0xfb, 0x21);               // 开启 8259A 中断屏蔽
}
```

## 六、关键设计点

1. **请求队列解耦**：上层块 I/O 只负责生成请求，底层驱动负责执行，互不阻塞
2. **中断驱动 I/O**：硬盘和软盘都使用中断通知传输完成，不忙等
3. **PIO vs DMA**：硬盘用 PIO（端口直接读写），软盘用 DMA（DMA 控制器搬数据）
4. **统一的 blk_dev[] / chrdev[] 数组**：通过主设备号索引，驱动自注册
5. **TTY 行规程**：borrowed from Unix 的经典设计，raw 模式和 cooked 模式分离
6. **键盘扫描码的双重转译**：扫描码 → 键码（考虑 Shift/Ctrl/Alt） → ASCII/控制序列
