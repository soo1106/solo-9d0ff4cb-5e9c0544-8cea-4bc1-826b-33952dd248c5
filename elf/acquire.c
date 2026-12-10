/*
 * acquire.c - 采集进程（试扫样例，Linux ELF，常驻，PID 不变）
 *
 * 创建并独占初始化 POSIX 共享帧区，按 stdin 命令逐行工作：
 *
 *   FILM <片号> <上行g0,..,g7> <下行g0,..,g7>
 *       常规片：分配下一个常规槽（0、1 轮转，seq % 2），登记片号目录，
 *       先写该槽上行灰度（连同上行片号标签），随后停在上下行之间等 STEP。
 *   RFILM <片号> <槽号> <上行...> <下行...>
 *       留样片：槽号由服务按序分配在开放的留样槽 2、3 中，
 *       不占常规轮转（不动 seq）；行间暂停语义与 FILM 相同。
 *   STEP
 *       把当前片的下行灰度写入同一槽（连同下行片号标签）。
 *   RESIZE <0..2>
 *       在线调整开放留样槽数：从尾部收槽，清零被裁槽页并按页缩短
 *       共享帧区（ftruncate）。采集进程自身不重启、PID 不变。
 *       若当前正停在某张片的行间且其槽属于待裁槽，回 ERR busy-held。
 *   PING / QUIT
 *
 * 每条命令回一行：OK ... 或 ERR ...，便于驱动程序同步。
 */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#include "shared.h"

static gsb_shared_t *g_shm;
static int g_shm_fd = -1;

static void die(const char *msg)
{
    perror(msg);
    exit(1);
}

/* 采集进程是帧区的属主：每次启动都重建为干净状态（默认开放两个留样槽）。 */
static gsb_shared_t *shm_create(void)
{
    int fd = shm_open(GSB_SHM_NAME, O_RDWR | O_CREAT, 0600);
    if (fd < 0)
        die("shm_open");
    if (ftruncate(fd, sizeof(gsb_shared_t)) < 0)
        die("ftruncate");
    void *p = mmap(NULL, sizeof(gsb_shared_t), PROT_READ | PROT_WRITE,
                   MAP_SHARED, fd, 0);
    if (p == MAP_FAILED)
        die("mmap");
    g_shm_fd = fd; /* 保留 fd，RESIZE 时还要 ftruncate */
    g_shm = (gsb_shared_t *)p;
    memset(p, 0, sizeof(gsb_shared_t));
    g_shm->magic = GSB_MAGIC;
    g_shm->ret_open = GSB_RET_SLOTS; /* 默认 2、3 号留样槽全开放 */
    return g_shm;
}

/* 解析 "g0,g1,...,g7" 共 GSB_ROW_LEN 个 0..65535 的灰度值 */
static int parse_row(const char *s, uint16_t *out)
{
    for (int i = 0; i < GSB_ROW_LEN; i++) {
        char *end;
        long v = strtol(s, &end, 10);
        if (end == s || v < 0 || v > 65535)
            return -1;
        out[i] = (uint16_t)v;
        if (i < GSB_ROW_LEN - 1) {
            if (*end != ',')
                return -1;
            s = end + 1;
        } else if (*end != '\0' && *end != '\n' && *end != ' ') {
            return -1;
        }
    }
    return 0;
}

static int dir_put(uint32_t film_no, uint32_t slot)
{
    int free_idx = -1;
    for (int i = 0; i < GSB_DIR_CAP; i++) {
        if (g_shm->dir[i].film_no == film_no) {
            g_shm->dir[i].slot = slot;
            return 0;
        }
        if (g_shm->dir[i].film_no == 0 && free_idx < 0)
            free_idx = i;
    }
    if (free_idx < 0)
        return -1;
    g_shm->dir[free_idx].film_no = film_no;
    g_shm->dir[free_idx].slot = slot;
    return 0;
}

/* 开始一张片的上行写入（FILM/RFILM 共用）。返回 0 成功。 */
static int begin_film(unsigned long film, uint32_t slot,
                     const uint16_t *up, const uint16_t *lo,
                     uint32_t *cur_film, uint32_t *cur_slot,
                     uint16_t *pending_lower, int *held)
{
    if (*held) {
        printf("ERR held film=%u\n", *cur_film);
        return -1;
    }
    if (film == 0 || film > 0x7fffffffUL) {
        printf("ERR bad-args\n");
        return -1;
    }
    if (!gsb_slot_is_open(slot, g_shm->ret_open)) {
        printf("ERR bad-slot slot=%u ret_open=%u\n", slot, g_shm->ret_open);
        return -1;
    }
    if (dir_put((uint32_t)film, slot) < 0) {
        printf("ERR dir-full\n");
        return -1;
    }
    /* 只写上行：下行仍保留该槽上一张片的灰度与片号标签 */
    g_shm->slots[slot].data.upper_film = (uint32_t)film;
    memcpy(g_shm->slots[slot].data.upper, up, GSB_ROW_LEN * sizeof(uint16_t));
    memcpy(pending_lower, lo, GSB_ROW_LEN * sizeof(uint16_t));
    *cur_film = (uint32_t)film;
    *cur_slot = slot;
    *held = 1;
    printf("OK UPPER film=%u slot=%u\n", *cur_film, *cur_slot);
    return 0;
}

int main(void)
{
    uint32_t cur_film = 0, cur_slot = 0;
    uint16_t pending_lower[GSB_ROW_LEN];
    int held = 0; /* 1 = 停在上/下行之间，下行待写 */
    char line[1024];

    shm_create();
    printf("READY acquire pid=%ld\n", (long)getpid());
    fflush(stdout);

    while (fgets(line, sizeof line, stdin)) {
        if (strncmp(line, "FILM ", 5) == 0) {
            unsigned long film;
            char upper_s[128], lower_s[128];
            uint16_t up[GSB_ROW_LEN], lo[GSB_ROW_LEN];
            uint32_t slot;

            if (sscanf(line + 5, "%lu %127s %127s", &film, upper_s, lower_s) != 3) {
                printf("ERR bad-args\n");
                goto out;
            }
            if (parse_row(upper_s, up) < 0 || parse_row(lower_s, lo) < 0) {
                printf("ERR bad-row\n");
                goto out;
            }
            slot = g_shm->seq % GSB_REG_SLOTS; /* 常规两个槽轮转 */
            if (begin_film(film, slot, up, lo, &cur_film, &cur_slot,
                           pending_lower, &held) == 0)
                g_shm->seq++; /* 留样片不占常规轮转计数 */
        } else if (strncmp(line, "RFILM ", 6) == 0) {
            unsigned long film;
            unsigned long slot_in;
            char upper_s[128], lower_s[128];
            uint16_t up[GSB_ROW_LEN], lo[GSB_ROW_LEN];

            if (sscanf(line + 6, "%lu %lu %127s %127s",
                       &film, &slot_in, upper_s, lower_s) != 4) {
                printf("ERR bad-args\n");
                goto out;
            }
            if (slot_in >= GSB_MAX_SLOTS) {
                printf("ERR bad-slot slot=%lu\n", slot_in);
                goto out;
            }
            if (parse_row(upper_s, up) < 0 || parse_row(lower_s, lo) < 0) {
                printf("ERR bad-row\n");
                goto out;
            }
            begin_film(film, (uint32_t)slot_in, up, lo, &cur_film,
                       &cur_slot, pending_lower, &held);
        } else if (strncmp(line, "STEP", 4) == 0) {
            if (!held) {
                printf("ERR not-held\n");
                goto out;
            }
            if (!gsb_slot_is_open(cur_slot, g_shm->ret_open)) {
                /* 防御：理论上缩容前服务已拦截待裁槽上的行间暂停 */
                held = 0;
                printf("ERR reclaimed film=%u slot=%u\n", cur_film, cur_slot);
                goto out;
            }
            g_shm->slots[cur_slot].data.lower_film = cur_film;
            memcpy(g_shm->slots[cur_slot].data.lower, pending_lower,
                   sizeof pending_lower);
            held = 0;
            printf("OK LOWER film=%u slot=%u\n", cur_film, cur_slot);
        } else if (strncmp(line, "RESIZE", 6) == 0) {
            unsigned long n_in;
            if (sscanf(line + 6, "%lu", &n_in) != 1 || n_in > GSB_RET_SLOTS) {
                printf("ERR bad-args resize n=0..%u\n", GSB_RET_SLOTS);
                goto out;
            }
            uint32_t n = (uint32_t)n_in;
            /* 待裁槽上若有本进程停在行间的片，拒绝（否则随后 STEP 会直读收走页）。 */
            if (held && cur_slot >= GSB_REG_SLOTS + n) {
                printf("ERR busy-held film=%u slot=%u\n", cur_film, cur_slot);
                goto out;
            }
            if (n < g_shm->ret_open) {
                /* 从尾部收槽：只清零“本次新裁”的槽页 [REG+n, REG+old)。
                 * 更早一次缩容已收走的尾部槽页不在文件内，绝不能再写，
                 * 否则常驻采集进程会因旧映射直写已回收页而 SIGBUS 退出。 */
                uint32_t old_open_count = GSB_REG_SLOTS + g_shm->ret_open;
                for (uint32_t k = GSB_REG_SLOTS + n; k < old_open_count; k++)
                    memset(&g_shm->slots[k], 0, sizeof(g_shm->slots[k]));
            }
            g_shm->ret_open = n;
            uint32_t new_size = gsb_region_size(n);
            if (ftruncate(g_shm_fd, (off_t)new_size) < 0) {
                perror("ftruncate-resize");
                printf("ERR resize-failed n=%u\n", n);
                goto out;
            }
            printf("OK RESIZE ret_open=%u size=%u pid=%ld\n",
                   n, new_size, (long)getpid());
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
