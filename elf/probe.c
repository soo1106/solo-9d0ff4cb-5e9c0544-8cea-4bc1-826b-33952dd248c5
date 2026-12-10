/*
 * probe.c - 按片号“未防护试读”的独立验片 ELF 子进程（一次性）
 *
 * 与常驻 bin/inspect 不同：本进程映射完整的 GSB_MAX_SLOTS 全槽布局后，
 * 不做任何槽位/帧区长度边界检查，按片号查目录得到“原槽号”就直接
 * 解引用槽页读取上/下两行。用途：
 *
 *   - 片号未采集（目录无此项）：回 ERR not-found，正常退出；
 *   - 原槽仍开放：回 OK TARGET + 两行 OK ROW（实读灰度与来源片号）；
 *   - 原槽已随共享帧区缩短被回收：对应槽页已不在文件内，直读触发
 *     SIGBUS（Linux x86-64 信号 7），进程被内核终止——服务据此上报
 *     信号名/信号号与原槽号。
 *
 * 用法：bin/probe <film_no>
 * 每条输出行都立即 flush，保证崩溃前的 OK TARGET 行已被服务读到。
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "shared.h"

static gsb_shared_t *g_shm;

static gsb_shared_t *shm_attach_full(void)
{
    int fd = -1;
    for (int i = 0; i < 50 && fd < 0; i++) {
        fd = shm_open(GSB_SHM_NAME, O_RDONLY, 0600);
        if (fd < 0) {
            struct timespec ts = { 0, 100 * 1000 * 1000 };
            nanosleep(&ts, NULL);
        }
    }
    if (fd < 0) {
        perror("probe shm_open");
        exit(2);
    }
    /* 故意映射完整布局（全槽映射），长度不随当前 ret_open 缩短。 */
    void *p = mmap(NULL, sizeof(gsb_shared_t), PROT_READ, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED) {
        perror("probe mmap");
        exit(2);
    }
    close(fd);
    g_shm = (gsb_shared_t *)p;
    for (int i = 0; i < 50 && g_shm->magic != GSB_MAGIC; i++) {
        struct timespec ts = { 0, 100 * 1000 * 1000 };
        nanosleep(&ts, NULL);
    }
    if (g_shm->magic != GSB_MAGIC) {
        fprintf(stderr, "probe bad magic\n");
        exit(2);
    }
    return g_shm;
}

static int dir_find(uint32_t film_no, uint32_t *slot)
{
    for (int i = 0; i < GSB_DIR_CAP; i++) {
        if (g_shm->dir[i].film_no == film_no) {
            *slot = g_shm->dir[i].slot;
            return 0;
        }
    }
    return -1;
}

static void print_gray(const uint16_t *g)
{
    for (int i = 0; i < GSB_ROW_LEN; i++)
        printf("%s%u", i ? "," : "", g[i]);
}

int main(int argc, char **argv)
{
    if (argc != 2) {
        fprintf(stderr, "usage: %s <film_no>\n", argv[0]);
        return 2;
    }
    unsigned long film = strtoul(argv[1], NULL, 10);
    if (film == 0 || film > 0x7fffffffUL) {
        printf("ERR bad-args film=%s\n", argv[1]);
        fflush(stdout);
        return 0;
    }

    shm_attach_full();

    uint32_t slot;
    if (dir_find((uint32_t)film, &slot) < 0) {
        printf("ERR not-found film=%lu\n", film);
        fflush(stdout);
        return 0;
    }

    /* 崩溃前先把目标槽号送出去；下面的直读没有任何防护。 */
    printf("OK TARGET film=%lu slot=%u ret_open=%u pid=%ld\n",
           film, slot, g_shm->ret_open, (long)getpid());
    fflush(stdout);

    const gsb_slot_t *s = &g_shm->slots[slot].data; /* 回收槽在此 SIGBUS */

    printf("OK ROW row=upper film=%lu slot=%u src=%u gray=",
           film, slot, s->upper_film);
    print_gray(s->upper);
    printf("\n");
    fflush(stdout);

    printf("OK ROW row=lower film=%lu slot=%u src=%u gray=",
           film, slot, s->lower_film);
    print_gray(s->lower);
    printf("\n");
    fflush(stdout);

    return 0;
}
