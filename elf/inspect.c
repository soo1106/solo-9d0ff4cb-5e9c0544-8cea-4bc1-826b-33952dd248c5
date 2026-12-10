/*
 * inspect.c - 常驻验片进程（试扫样例，Linux ELF，PID 不变）
 *
 * 以只读方式挂接采集进程创建的共享帧区（映射覆盖全部 GSB_MAX_SLOTS 个
 * 槽页），按 stdin 命令逐行工作：
 *
 *   FILM <片号>
 *       查片号目录找到该片“原来的槽”。先读头区 ret_open 判断槽是否仍开放：
 *         - 已回收（槽页已被 ftruncate 收走）：只回
 *           ERR reclaimed film=.. slot=..，绝不解引用该槽，进程不退出；
 *         - 开放：读该槽上行灰度，回写实读灰度和上行来源片号标签，
 *           随后停在上/下行之间等 STEP。
 *   STEP
 *       读同一槽的下行灰度与来源片号标签（同样先做回收边界判断）。
 *   DUMP
 *       回显当前开放槽的行标签（只遍历未被收走的槽页）。
 *   PING / QUIT
 *
 * 每条命令回一行：OK ... 或 ERR ...。
 * 注意：本进程是“常驻、受保护”的验片端；对已回收槽的无防护直读复现
 * 由独立的 elf/probe.c 子进程承担（它会因 SIGBUS 被终止）。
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

static void die(const char *msg)
{
    perror(msg);
    exit(1);
}

/* 验片进程只读挂接；采集进程可能尚未建好帧区，稍等重试。
 * 映射长度取完整布局（全槽映射）；帧区缩短后旧映射仍然存在，
 * 但本进程只在边界检查通过后才解引用槽页。 */
static gsb_shared_t *shm_attach(void)
{
    int fd = -1;
    for (int i = 0; i < 50 && fd < 0; i++) {
        fd = shm_open(GSB_SHM_NAME, O_RDONLY, 0600);
        if (fd < 0) {
            struct timespec ts = { 0, 100 * 1000 * 1000 };
            nanosleep(&ts, NULL);
        }
    }
    if (fd < 0)
        die("shm_open");
    void *p = mmap(NULL, sizeof(gsb_shared_t), PROT_READ, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED)
        die("mmap");
    close(fd);
    g_shm = (gsb_shared_t *)p;
    for (int i = 0; i < 50 && g_shm->magic != GSB_MAGIC; i++) {
        struct timespec ts = { 0, 100 * 1000 * 1000 };
        nanosleep(&ts, NULL);
    }
    if (g_shm->magic != GSB_MAGIC) {
        fprintf(stderr, "bad magic\n");
        exit(1);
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

int main(void)
{
    uint32_t cur_film = 0, cur_slot = 0;
    int have_film = 0;
    char line[1024];

    shm_attach();
    printf("READY inspect pid=%ld\n", (long)getpid());
    fflush(stdout);

    while (fgets(line, sizeof line, stdin)) {
        if (strncmp(line, "FILM ", 5) == 0) {
            unsigned long film;
            uint32_t slot;

            if (sscanf(line + 5, "%lu", &film) != 1 || film == 0 ||
                film > 0x7fffffffUL) {
                printf("ERR bad-args\n");
                goto out;
            }
            if (dir_find((uint32_t)film, &slot) < 0) {
                printf("ERR not-found film=%lu\n", film);
                goto out;
            }
            /* 关键边界：槽已随缩容被回收时，只上报回收与原槽号，不直读。 */
            if (!gsb_slot_is_open(slot, g_shm->ret_open)) {
                printf("ERR reclaimed film=%lu slot=%u\n", film, slot);
                goto out;
            }
            cur_film = (uint32_t)film;
            cur_slot = slot;
            have_film = 1;
            const gsb_slot_t *s = &g_shm->slots[slot].data;
            printf("OK UPPER film=%u slot=%u src=%u gray=", cur_film, cur_slot,
                   s->upper_film);
            print_gray(s->upper);
            printf("\n");
        } else if (strncmp(line, "STEP", 4) == 0) {
            if (!have_film) {
                printf("ERR not-held\n");
                goto out;
            }
            if (!gsb_slot_is_open(cur_slot, g_shm->ret_open)) {
                have_film = 0;
                printf("ERR reclaimed film=%u slot=%u\n", cur_film, cur_slot);
                goto out;
            }
            const gsb_slot_t *s = &g_shm->slots[cur_slot].data;
            printf("OK LOWER film=%u slot=%u src=%u gray=", cur_film, cur_slot,
                   s->lower_film);
            print_gray(s->lower);
            printf("\n");
            have_film = 0;
        } else if (strncmp(line, "DUMP", 4) == 0) {
            uint32_t ret_open = g_shm->ret_open;
            uint32_t open_count = GSB_REG_SLOTS + ret_open;
            if (open_count > GSB_MAX_SLOTS)
                open_count = GSB_MAX_SLOTS;
            printf("OK DUMP ret_open=%u", ret_open);
            for (uint32_t i = 0; i < open_count; i++) {
                const gsb_slot_t *s = &g_shm->slots[i].data;
                printf(" s%du=%u s%dl=%u", i, s->upper_film, i, s->lower_film);
            }
            printf("\n");
        } else if (strncmp(line, "PING", 4) == 0) {
            printf("OK PONG pid=%ld\n", (long)getpid());
        } else if (strncmp(line, "QUIT", 4) == 0) {
            break;
        } else {
            printf("ERR unknown-command\n");
        }
out:
        fflush(stdout);
    }
    return 0;
}
