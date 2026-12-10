/*
 * shared.h - 试扫共享帧区布局（采集/验片/未防护试读进程共用）
 *
 * 帧区由一块 1 页的头区（魔数、轮转计数、片号目录、在线留样槽数）
 * 和 GSB_MAX_SLOTS 个“每槽独占一页”的槽页组成：
 *
 *   槽 0、1：常规轮转槽（采集进程按 seq % 2 轮转，始终开放）
 *   槽 2、3：留样槽（/v1/films 标 retain 后按序存入，默认两槽全开放；
 *            在线把开放留样槽数 ret_open 设为 0..2 时，从尾部收槽）
 *
 * 缩容时采集进程按整页 ftruncate 缩短帧区并清零被裁槽页：
 * 被收走的尾部槽页不再落在文件内，任何持有“全槽映射”的旧进程
 * 直接解引用该槽都会收到 SIGBUS（未防护试读子进程正是用来复现/上报它）；
 * 常驻验片进程先读头区的 ret_open 做边界判断，命中已回收槽时只回
 * “槽已回收 + 原槽号”，不会直读、不会退出。
 *
 * 每个槽的上、下两行各自带“写入者片号”标签：覆写只动一行时，
 * 另一行的标签仍是旧片号，验片端据此判断每一行实读灰度属于哪张片。
 */
#ifndef GSB_SHARED_H
#define GSB_SHARED_H

#include <stddef.h>
#include <stdint.h>

#define GSB_SHM_NAME "gsb_trial_scan"
#define GSB_MAGIC 0x47534232u /* "GSB2"：本版页对齐可缩容布局 */

#define GSB_PAGE_SIZE 4096u   /* 每个槽页独占一个系统页，保证整页收槽可触发 SIGBUS */
#define GSB_HEADER_PAGES 1u   /* 头区占 1 页 */
#define GSB_ROW_LEN 8         /* 每行灰度采样点数 */
#define GSB_DIR_CAP 64        /* 片号目录容量 */

#define GSB_REG_SLOTS 2                       /* 常规轮转槽：0、1 */
#define GSB_RET_SLOTS 2                       /* 留样槽上限：2、3（默认开放两个） */
#define GSB_MAX_SLOTS (GSB_REG_SLOTS + GSB_RET_SLOTS) /* 全槽映射覆盖 4 个槽 */

typedef struct {
    uint32_t film_no; /* 0 = 空项 */
    uint32_t slot;    /* 该片最初写入的槽号（回收/覆写后仍是原槽号） */
} gsb_dir_entry_t;

typedef struct {
    uint32_t upper_film; /* 写入上行灰度的片号，0 = 尚未写 */
    uint32_t lower_film; /* 写入下行灰度的片号，0 = 尚未写 */
    uint16_t upper[GSB_ROW_LEN];
    uint16_t lower[GSB_ROW_LEN];
} gsb_slot_t;

/* 一个槽页：实际槽数据 + 页内保留，保证每个槽恰好占 GSB_PAGE_SIZE。 */
typedef struct {
    gsb_slot_t data;
    uint8_t reserved[GSB_PAGE_SIZE - sizeof(gsb_slot_t)];
} gsb_slot_page_t;

typedef struct {
    uint32_t magic;
    uint32_t seq;      /* 已开始的常规片数；第 n 个常规片进槽 n % GSB_REG_SLOTS */
    uint32_t ret_open; /* 当前开放的留样槽数 0..GSB_RET_SLOTS；开放留样槽号为 2 .. 2+ret_open-1 */
    uint32_t _pad0;
    gsb_dir_entry_t dir[GSB_DIR_CAP];
    uint8_t header_reserved[GSB_PAGE_SIZE - 16 - sizeof(gsb_dir_entry_t) * GSB_DIR_CAP];
    gsb_slot_page_t slots[GSB_MAX_SLOTS];
} gsb_shared_t;

/* 给定开放留样槽数时，帧区文件应有的字节数（页对齐）。 */
static inline uint32_t gsb_region_size(uint32_t ret_open)
{
    if (ret_open > GSB_RET_SLOTS)
        ret_open = GSB_RET_SLOTS;
    return (GSB_HEADER_PAGES + GSB_REG_SLOTS + ret_open) * GSB_PAGE_SIZE;
}

/* 槽号当前是否落在缩短后的帧区内（常规槽始终开放）。 */
static inline int gsb_slot_is_open(uint32_t slot, uint32_t ret_open)
{
    if (ret_open > GSB_RET_SLOTS)
        ret_open = GSB_RET_SLOTS;
    return slot < GSB_REG_SLOTS + ret_open;
}

_Static_assert(sizeof(gsb_dir_entry_t) == 8, "dir entry must be 8 bytes");
_Static_assert(sizeof(gsb_slot_t) == 40, "slot data layout changed");
_Static_assert(sizeof(gsb_slot_page_t) == GSB_PAGE_SIZE,
               "each slot must occupy exactly one page");
_Static_assert(offsetof(gsb_shared_t, slots) == GSB_PAGE_SIZE,
               "header must occupy exactly one page");
_Static_assert(sizeof(gsb_shared_t) ==
                   (GSB_HEADER_PAGES + GSB_MAX_SLOTS) * GSB_PAGE_SIZE,
               "full shared region must be page aligned");

#endif /* GSB_SHARED_H */
