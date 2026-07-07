---
title: "Linux 0.12 进程管理：调度、切换与系统调用"
date: 2026-07-07
bookHidden: true
---

## 概述

Linux 0.12 最大支持 **64 个任务**（`NR_TASKS=64`），每个任务拥有：

- 独立的 4GB 虚拟地址空间（通过 LDT + 页表实现隔离）
- 一个 **TSS**（任务状态段），保存全部寄存器快照
- 一个 **LDT**（局部描述符表），定义私有代码段和数据段
- 一个内核栈（位于任务结构体末尾）

核心文件：`kernel/sched.c`、`kernel/fork.c`、`kernel/exit.c`、`kernel/sys_call.s`、`kernel/asm.s`。

## 一、task_struct — 进程描述符

```c
struct task_struct {
    long state;                          // 任务状态
    long counter;                        // 时间片剩余
    long priority;                       // 优先级
    long signal;                         // 信号位图
    struct sigaction sigaction[32];      // 信号处理函数表
    long blocked;                        // 阻塞的信号
    int exit_code;                       // 退出码
    unsigned long start_code, end_code;  // 代码段范围
    unsigned long end_data, start_stack; // 数据段、栈
    long pid, pgrp;                      // 进程ID、进程组
    long alarm;                          // 闹钟定时（jiffies）
    long utime, stime;                   // 用户态/内核态时间
    int tty;                             // 控制终端
    struct m_inode *pwd, *root;          // 工作目录、根目录 inode
    unsigned long close_on_exec;         // exec 时关闭的 fd
    struct file *filp[NR_OPEN];          // 打开文件表
    struct desc_struct ldt[3];           // 局部描述符表
    struct tss_struct tss;               // 任务状态段
};
```

### 任务状态

```c
#define TASK_RUNNING          0       // 可运行
#define TASK_INTERRUPTIBLE    1       // 可中断睡眠
#define TASK_UNINTERRUPTIBLE  2       // 不可中断睡眠
#define TASK_ZOMBIE           3       // 僵尸态
#define TASK_STOPPED          4       // 暂停态
```

### 任务联合体

```c
union task_union {
    struct task_struct task;
    char stack[PAGE_SIZE];  // 4096 字节内核栈
};
```

内核栈位于 `task_struct` 之后，栈从高地址向低地址增长。这正是为什么 `task_struct` 不能太大 — 它共享一个 4KB 页。

## 二、任务调度：schedule()

### 2.1 调度算法

Linux 0.12 使用基于优先级的**简单轮转 + 时间片**调度：

```c
void schedule(void) {
    int i, next, c;
    struct task_struct **p;

    // 第一步：检查 alarm 和信号
    for (p = &LAST_TASK; p > &FIRST_TASK; --p)
        if (*p) {
            // 超时唤醒
            if ((*p)->timeout && (*p)->timeout < jiffies) {
                (*p)->timeout = 0;
                if ((*p)->state == TASK_INTERRUPTIBLE)
                    (*p)->state = TASK_RUNNING;
            }
            // alarm 到期 → 发送 SIGALRM
            if ((*p)->alarm && (*p)->alarm < jiffies) {
                (*p)->signal |= (1 << (SIGALRM - 1));
                (*p)->alarm = 0;
            }
            // 有未阻塞的信号 → 唤醒
            if (((*p)->signal & ~(_BLOCKABLE & (*p)->blocked)) &&
                (*p)->state == TASK_INTERRUPTIBLE)
                (*p)->state = TASK_RUNNING;
        }

    // 第二步：选 counter 最大的可运行任务
    while (1) {
        c = -1;
        next = 0;
        i = NR_TASKS;
        p = &task[NR_TASKS];
        while (--i) {
            if (!*--p) continue;
            if ((*p)->state == TASK_RUNNING && (*p)->counter > c)
                c = (*p)->counter, next = i;
        }
        if (c) break;  // 找到 counter > 0 的任务

        // 第三步：所有任务 counter 都为 0 → 重新分配时间片
        for (p = &LAST_TASK; p > &FIRST_TASK; --p)
            if (*p)
                (*p)->counter = ((*p)->counter >> 1) + (*p)->priority;
    }
    switch_to(next);  // 切换到选中的任务
}
```

### 2.2 时间片计算规则

```
counter = (counter >> 1) + priority
```

- 之前 counter 较大的进程（说明它用不完时间片，是 I/O 密集型），向右移 1 位后变小但不为零
- priority 初始值通常为 15
- 效果：I/O 密集型进程优先响应，CPU 密集型进程也能获得公平份额

### 2.3 任务 0（idle）的特殊性

```c
for (;;)
    __asm__ volatile("int $0x80" ::"a"(__NR_pause) : "memory");
```

任务 0 永远在 `pause()` 中循环。`schedule()` 优先选择其他可运行任务，只有全部任务都不能运行时才回到任务 0。`pause()` 的语义在任务 0 身上被特殊处理：调度器发现只有任务 0 可运行时，直接返回而不将其状态置为睡眠。

## 三、任务切换：switch_to()

任务切换是整个内核中最核心的操作。Linux 0.12 利用 i386 的硬件任务切换机制（`ljmp` 到 TSS 描述符）：

```c
#define switch_to(n) { \
struct {long a,b;} __tmp; \
__asm__("cmpl %%ecx,current\n\t"    \
    "je 1f\n\t"                       \
    "movw %%dx,%1\n\t"               \
    "xchgl %%ecx,current\n\t"         \
    "ljmp *%0\n\t"                    \
    "cmpl %%ecx,last_task_used_math\n\t" \
    "jne 1f\n\t"                     \
    "clts\n"                          \
    "1:"                              \
    ::                             \
    "m" (*&__tmp.a),                  \
    "m" (*&__tmp.b),                  \
    "d" (_TSS(n)),                    \
    "c" ((long) task[n]));            \
}
```

步骤解析：

1. **`ljmp *%0`**：跳转到 `__tmp`，其中的段选择子指向目标任务的 TSS 描述符。i386 硬件自动：
   - 保存当前任务的所有寄存器到当前 TSS
   - 从目标 TSS 恢复所有寄存器
   - 切换 CR3（页目录基址），切换地址空间
   - 切换 LDT

2. **`xchgl %%ecx, current`**：更新 `current` 指针

3. **协处理器处理**：如果切换到的任务正在使用数学协处理器，且与上次使用的任务不同，则需要 `clts`（清除 CR0.TS 位），下次协处理器指令触发"设备不存在"异常时再 lazy 保存/恢复 FPU 状态。

### TSS 描述符设置

```c
#define _set_tssldt_desc(n,addr,type) \
__asm__ ("movw $104,%1\n\t" \
    "movw %%ax,%2\n\t" \
    "rorl $16,%%eax\n\t" \
    "movb %%al,%3\n\t" \
    "movb $" type ",%4\n\t" \
    "movb $0x00,%5\n\t" \
    "movb %%ah,%6\n\t" \
    "rorl $16,%%eax" \
    ::"a" (addr), "m" (*(n)), "m" (*(n+2)), "m" (*(n+4)), \
     "m" (*(n+5)), "m" (*(n+6)), "m" (*(n+7)) \
    )
```

TSS 描述符的类型字段 = `0x89`（32 位 TSS，可用），界限 = 104 字节（最小 TSS 大小）。

## 四、fork() — 进程创建

### 4.1 sys_fork() 调用链

```
用户态 fork()
  ↓ int 0x80
sys_fork (kernel/sys_call.s)
  ├─ find_empty_process()      // 在 task[] 中找空槽
  └─ copy_process()            // 复制父进程
       ├─ 分配新 task_struct
       ├─ 复制 task_struct 内容
       ├─ copy_page_tables()   // 页表写时复制
       ├─ 复制文件表
       ├─ 设置 TSS（内核栈、页目录等）
       └─ 设置 GDT 中的 TSS/LDT 描述符
```

### 4.2 copy_process() 核心逻辑

```c
int copy_process(int nr, long ebp, ...) {
    struct task_struct *p;
    p = (struct task_struct *)get_free_page();
    // 将父进程 task_struct 复制到子进程
    *p = *current;

    // 调整子进程特有字段
    p->pid = last_pid;
    p->p_pptr = current;           // 父进程指针
    p->p_cptr = NULL;              // 子进程指针
    p->state = TASK_UNINTERRUPTIBLE; // 暂不参与调度

    // 设置子进程的内核栈（从 task_struct 末尾开始）
    p->tss.esp0 = PAGE_SIZE + (long)p;
    p->tss.ss0 = 0x10;
    p->tss.eip = eip;              // 子进程从这里开始执行
    p->tss.eflags = eflags;
    p->tss.eax = 0;                // fork 子进程返回 0
    ...

    // 最重要的：复制页表（写时复制）
    copy_page_tables(current, p, DATA_SECTION_SIZE);

    // 在 GDT 中设置子进程的 TSS 和 LDT 描述符
    set_tss_desc(gdt + (nr << 1) + FIRST_TSS_ENTRY, &p->tss);
    set_ldt_desc(gdt + (nr << 1) + FIRST_LDT_ENTRY, &p->ldt);

    p->state = TASK_RUNNING;
    return last_pid;  // 父进程拿到子进程 pid
}
```

### 4.3 GDT 中的任务槽位

GDT 中的布局：

```
索引 0:   NULL 描述符
索引 1-2: 内核代码段、内核数据段（全局）
索引 3:   TEMPORARY（未使用）
索引 4-(4+NR_TASKS*2-1): 每任务 2 个描述符
    [偶数位] = 任务的 LDT 描述符
    [奇数位] = 任务的 TSS 描述符
```

`FIRST_TSS_ENTRY = 4`，`FIRST_LDT_ENTRY = 5`。任务 n 的：
- TSS 在 GDT[FIRST_TSS_ENTRY + n*2]（即第 4 + 2n 项）
- LDT 在 GDT[FIRST_LDT_ENTRY + n*2]（即第 5 + 2n 项）

## 五、系统调用机制

### 5.1 int 0x80 入口

```asm
# kernel/sys_call.s
_system_call:
    cmpl $nr_system_calls-1, %eax
    ja bad_sys_call
    pushw %ds
    pushw %es
    pushw %fs
    pushl %edx
    pushl %ecx
    pushl %ebx          # 系统调用参数
    movl $0x10, %edx    # 切换到内核数据段
    movw %dx, %ds
    movw %dx, %es
    movw %dx, %fs
    call *sys_call_table(,%eax,4)   # 调用对应的处理函数
    pushl %eax           # 保存返回值
    movl current, %eax
    cmpl $0, state(%eax)  # 检查是否需要重新调度
    jne reschedule
    cmpl $0, counter(%eax)
    je reschedule
    ret_from_sys_call:   # 返回用户态
    popl %eax
    popl %ebx
    popl %ecx
    popl %edx
    popw %fs
    popw %es
    popw %ds
    iret
```

### 5.2 系统调用表

```c
// include/linux/sys.h
fn_ptr sys_call_table[] = {
    sys_setup, sys_exit, sys_fork, sys_read, sys_write,
    sys_open, sys_close, sys_waitpid, sys_creat, sys_link,
    ...
};
```

通过 `eax` 选择对应函数，参数通过 `ebx, ecx, edx` 传递。最多 3 个参数（32 位系统调用惯例）。

### 5.3 信号处理

系统调用返回前检查是否有待处理信号：

```asm
    movl signal(%eax), %ebx
    andl blocked(%eax), %ebx
    bsfl %ebx, %ecx         # 找最低位的置位信号
    je 3f
    btrl %ecx, %ebx         # 清除该信号位
    movl %ebx, signal(%eax)
    # 构造信号处理栈帧，返回时执行用户态信号处理函数
```

信号处理的核心是在返回用户态之前，在用户栈上构造一个假的返回地址，让用户进程先执行信号处理函数，执行完后再通过 `sigreturn()` 系统调用恢复原始上下文。

## 六、sleep_on() / wake_up() — 同步原语

### 6.1 等待队列

```c
void sleep_on(struct task_struct **p) {
    struct task_struct *tmp;
    if (current == &(inittask.task))
        panic("task[0] trying to sleep");

    tmp = *p;            // 保存旧的等待者
    *p = current;        // 自己成为等待队列头
    current->state = TASK_UNINTERRUPTIBLE;
    schedule();          // 调度出去

    // 被唤醒后
    if (tmp)
        tmp->state = 0;  // 唤醒队列中的下一个
}
```

### 6.2 唤醒

```c
void wake_up(struct task_struct **p) {
    if (p && *p) {
        (**p).state = 0;    // 只唤醒队列头
    }
}
```

`wake_up()` 只唤醒等待队列的第一个任务，该任务被唤醒后在 `sleep_on()` 中会再唤醒下一个 — 连锁唤醒。

## 七、进程生命周期

```
                     fork()
  (none) ─────────────────────► TASK_RUNNING
                                     │
                  schedule()  ◄──────┘
                                     │
            ┌────────────────────────┤
            ▼                        ▼
    TASK_INTERRUPTIBLE        TASK_UNINTERRUPTIBLE
    (可被信号唤醒)              (只能被 wake_up 唤醒)
            │                        │
            └────────┬───────────────┘
                     ▼  wake_up() / 信号
               TASK_RUNNING
                     │
              exit() ▼
            TASK_ZOMBIE ──► wait() → 释放
```

## 八、关键设计点

1. **硬件任务切换**：利用 i386 TSS + `ljmp` 实现原子任务切换，硬件自动保存/恢复寄存器
2. **写时复制 fork**：不复制内存，共享物理页 + 只读标记，延迟触发时才真正复制
3. **时间片二次分配**：所有进程 counter 耗尽后重新计算，兼顾公平性和 I/O 响应
4. **连锁唤醒**：`sleep_on()` 隐式维护等待队列链表，head 被唤醒后依次唤醒后续
5. **信号延迟处理**：不在内核态立即处理信号，而是在返回用户态前检查并处理
6. **64 任务硬限制**：受 GDT 大小（256 项）和 NR_TASKS 宏限制
