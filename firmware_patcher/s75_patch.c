/*
 * Sonix SN32F290 Bare-Metal Direct-GRAM v2.2 Patch for AULA S75 Pro (135x240)
 *
 * Target MCU: ARM Cortex-M0 (ARMv6-M, Thumb-1, 48 MHz, no HW div, strict alignment)
 * Stock FW  : s75pro_fw_v1.03.bin
 *             SHA-256 7ef0d72f267621beef543a8068602db253872a5a2a0291e4ccdb1a651e669e22
 * Compile   : arm-none-eabi-gcc -mcpu=cortex-m0 -mthumb -Os -ffreestanding
 *             -nostdlib -nostartfiles -fno-builtin -Wall -Wextra -Werror
 *
 * Supported USB HID vendor commands (64-byte EP0 feature reports, prefix 0x04):
 *   04 90 : FillRect(x0, y0, x1, y1, hi, lo)
 *   04 91 : PixelRun28(x, y, count<=28, rgb565_be[count])
 *   04 92 : Takeover control (mode 0=release+restore, 1=takeover+BL, 2=status)
 *   04 93 : Info/Capabilities -> 'S','7','5','P', ver 2.2, 135, 240, takeover, caps 0x1F
 *   04 94 : Start EP3 Bulk Direct-GRAM band/frame (x0, y0, w, h, chunks_le16)
 *   04 95 : Poll/drain rotary knob events (+ optional knob menu mode override)
 *   04 96 : Bounds-checked internal Flash readback (up to 56 bytes/report)
 *   04 97 : BatchRects(count<=9, {x0, y0, x1, y1, hi, lo}[count])
 *   04 98 : Start EP3 RLE Direct-GRAM transfer (x0, y0, w, h, chunks_le16, rle_bytes_le32)
 *
 * Safety:
 *   Auto-Release Watchdog in patch_tft_ui_gate automatically releases takeover,
 *   resets knob mode to Volume, and restores the stock screen on instant USB
 *   disconnect / suspend / wireless mode switch or after 5.0 s of host silence.
 *
 * Exported Thumb hook entrypoints (all AAPCS void(void)):
 *   patch_dispatch_hook  -> spliced at 0x00004638 (replaces bl 0x04330)
 *   patch_tft_ui_gate    -> spliced at 0x000007C8 (replaces bl 0x104E0)
 *   patch_tft_draw_gate  -> spliced at 0x000007CC (replaces bl 0x0EDFA)
 *   patch_ep3_bulk_hook  -> spliced at 0x0000465E (replaces bl 0x03D54)
 */

#include <stdint.h>
#include <stddef.h>

#if defined(__has_include)
#if __has_include("addrs.h")
#include "addrs.h"
#endif
#endif

/* ---- Verified Display & MCU Hardware Constants (v1.03 defaults) ---- */
#ifndef SCREEN_W
#define SCREEN_W 135u
#endif

#ifndef SCREEN_H
#define SCREEN_H 240u
#endif

#ifndef LCD_X_OFFSET
#define LCD_X_OFFSET 52u
#endif

#ifndef LCD_Y_OFFSET
#define LCD_Y_OFFSET 40u
#endif

#ifndef SN32_FLASH_SIZE
#define SN32_FLASH_SIZE 0x00040000u
#endif

#ifndef SN_SPI0_BASE
#ifdef SN32_SPI0_BASE
#define SN_SPI0_BASE SN32_SPI0_BASE
#else
#define SN_SPI0_BASE 0x4001C000u
#endif
#endif

#ifndef SN_GPIO0
#define SN_GPIO0 0x40044000u
#endif

#ifndef SN_GPIO1
#define SN_GPIO1 0x40046000u
#endif

#ifndef SN_GPIO3
#define SN_GPIO3 0x4004A000u
#endif

#ifndef GPIO_BSET_OFF
#define GPIO_BSET_OFF 0x24u
#endif

#ifndef GPIO_BCLR_OFF
#define GPIO_BCLR_OFF 0x28u
#endif

#ifndef LCD_CS_PORT
#define LCD_CS_PORT SN_GPIO1
#endif

#ifndef LCD_CS_PIN
#define LCD_CS_PIN 8u
#endif

#ifndef LCD_DC_PORT
#define LCD_DC_PORT SN_GPIO3
#endif

#ifndef LCD_DC_PIN
#define LCD_DC_PIN 14u
#endif

#ifndef SN_WDT_FEED
#define SN_WDT_FEED 0x4001000Cu
#endif

#ifndef SN_WDT_KEY
#define SN_WDT_KEY 0x5AFA55AAu
#endif

#ifndef ADDR_PATCH_SRAM
#define ADDR_PATCH_SRAM 0x20003F00u
#endif

/* 4-byte alignment gap inside stock .bss (zeroed by __scatterload on EVERY MCU reset!) */
#ifndef ADDR_BOOT_SENTINEL
#define ADDR_BOOT_SENTINEL 0x20002864u
#endif
#define BOOT_SENTINEL_MAGIC 0x53373542u /* 'S75B' */

/* ---- Verified Stock v1.03 Firmware Symbols (Thumb bit 0 = 1) ---- */
#ifndef ADDR_STOCK_HID_STATE0
#define ADDR_STOCK_HID_STATE0 0x00004331u
#endif

#ifndef ADDR_STOCK_EP3_STREAM
#define ADDR_STOCK_EP3_STREAM 0x00003D55u
#endif

#ifndef ADDR_STOCK_TFT_UI_TICK
#define ADDR_STOCK_TFT_UI_TICK 0x000104E1u
#endif

#ifndef ADDR_STOCK_TFT_DRAW_EXEC
#define ADDR_STOCK_TFT_DRAW_EXEC 0x0000EDFBu
#endif

#ifndef ADDR_STOCK_LCD_BL_ON
#define ADDR_STOCK_LCD_BL_ON 0x00007CD5u
#endif

#ifndef ADDR_STOCK_LCD_WAKE
#define ADDR_STOCK_LCD_WAKE 0x00007ED5u
#endif

#ifndef ADDR_STOCK_TFT_RELOAD_GIF
#define ADDR_STOCK_TFT_RELOAD_GIF 0x0001047Du
#endif

#ifndef ADDR_STOCK_TFT_REDRAW_HOME
#define ADDR_STOCK_TFT_REDRAW_HOME 0x0000FE97u
#endif

/* ---- Verified Stock v1.03 RAM Addresses ---- */
#ifndef ADDR_USB_EP0_FLAGS
#define ADDR_USB_EP0_FLAGS 0x2000003Cu
#endif

#ifndef ADDR_EP0_BUF
#define ADDR_EP0_BUF 0x2000135Cu
#endif

#ifndef ADDR_HID_CTX_STATE
#define ADDR_HID_CTX_STATE 0x200000BCu
#endif

#ifndef ADDR_HID_CTX_SUB_FLAGS
#define ADDR_HID_CTX_SUB_FLAGS (ADDR_HID_CTX_STATE + 0x05u)
#endif

#ifndef ADDR_HID_CTX_TIMEOUT
#define ADDR_HID_CTX_TIMEOUT (ADDR_HID_CTX_STATE + 0x0Eu) /* 0x200000CAu: +1 every 1.0 ms in 0x00466A */
#endif

#ifndef ADDR_CONN_MODE
#define ADDR_CONN_MODE 0x200000EAu /* uint8_t: 0=USB wired, non-zero=2.4G/BT */
#endif

#ifndef ADDR_USB_DISC_FLAG
#define ADDR_USB_DISC_FLAG 0x200000B8u /* uint8_t: non-zero on USB disconnect/loss (checked @ 0x00030E) */
#endif

#ifndef ADDR_USB_SUSPEND_REG
#define ADDR_USB_SUSPEND_REG 0x20001344u /* uint32_t: bit 1 (0x02) = USB Suspend active (checked @ 0x000306) */
#endif

#ifndef ADDR_EP3_READY
#define ADDR_EP3_READY 0x20000030u
#endif

#ifndef ADDR_EP4_ACK_FLAG
#define ADDR_EP4_ACK_FLAG 0x20000031u
#endif

#ifndef ADDR_EP3_PKT_CNT
#define ADDR_EP3_PKT_CNT 0x20000032u
#endif

#ifndef ADDR_EP3_BUF_4096
#define ADDR_EP3_BUF_4096 0x200002F4u
#endif

#ifndef ADDR_EP4_ACK_BUF
#define ADDR_EP4_ACK_BUF 0x200012F4u
#endif

#ifndef ADDR_SPI0_DMA_IDLE
#define ADDR_SPI0_DMA_IDLE 0x200002B4u
#endif

#ifndef ADDR_TFT_DRAW_HEAD
#define ADDR_TFT_DRAW_HEAD 0x20000218u
#endif

#ifndef ADDR_TFT_DRAW_TAIL
#define ADDR_TFT_DRAW_TAIL 0x20000219u
#endif

#ifndef ADDR_TFT_UI_HEAD
#define ADDR_TFT_UI_HEAD 0x20000235u
#endif

#ifndef ADDR_TFT_UI_TAIL
#define ADDR_TFT_UI_TAIL 0x20000236u
#endif

#ifndef ADDR_TFT_UI_RING
#define ADDR_TFT_UI_RING 0x200021A8u
#endif

#ifndef ADDR_KNOB_MENU_MODE
#define ADDR_KNOB_MENU_MODE 0x2000004Eu
#endif

#ifndef ADDR_TFT_PAGE
#define ADDR_TFT_PAGE 0x20000239u
#endif

#ifndef ADDR_TFT_SLOT
#define ADDR_TFT_SLOT 0x2000023Bu
#endif

/* ---- Register Bit Definitions & Protocol Constants ---- */
#ifndef SN_SYS1_AHBCLKEN
#define SN_SYS1_AHBCLKEN      0x4005E000u
#endif
#define AHBCLKEN_SPI0_BIT     (1u << 12)

#define SPI0_CTRL0_OFF        0x00u
#define SPI0_STAT_OFF         0x0Cu
#define SPI0_DR_OFF           0x1Cu
#define SPI0_CTRL0_SPIEN      (1u << 0)
#define SPI0_CTRL0_FIFO_FLUSH 0x000000C0u
#define SPI0_STAT_BUSY        (1u << 4)
#define SPI0_DMA_WAIT_GUARD   200000u
#define SPI0_BUSY_WAIT_GUARD  50000u

#define LCD_CS_MASK           (1u << LCD_CS_PIN)
#define LCD_DC_MASK           (1u << LCD_DC_PIN)

#define ST7789_CMD_CASET      0x2Au
#define ST7789_CMD_RASET      0x2Bu
#define ST7789_CMD_RAMWR      0x2Cu
#define ST7789_CMD_RAMWRC     0x3Cu

#define HID_PREFIX_VENDOR     0x04u
#define HID_REPORT_SIZE       64u
#define EP3_CHUNK_BYTES       4096u

#define CMD_FILL_RECT         0x90u
#define CMD_PIXEL_RUN_28      0x91u
#define CMD_TAKEOVER_CTRL     0x92u
#define CMD_INFO_CAPS         0x93u
#define CMD_EP3_BULK_START    0x94u
#define CMD_KNOB_EVENTS       0x95u
#define CMD_FLASH_READ        0x96u
#define CMD_BATCH_RECTS       0x97u
#define CMD_EP3_RLE_START     0x98u

#define PATCH_VER_MAJOR       0x02u
#define PATCH_VER_MINOR       0x02u
#define PATCH_CAPS_MASK       0x1Fu /* bit0: EP0, bit1: EP3 Bulk, bit2: 04 95 Knob, bit3: 04 97 BatchRects, bit4: 04 98 EP3 RLE */
#define PATCH_MAX_RUN_PIXELS  28u
#define PATCH_MAX_FLASH_READ  56u
#define PATCH_MAX_BATCH_RECTS 9u
#define PATCH_MAX_RLE_CHUNKS  16u
#define HOST_IDLE_TIMEOUT_MS  5000u
#define TFT_UI_RING_CAP       50u
#define KNOB_QUEUE_CAP        32u

#define KNOB_EVT_CW           0x08u
#define KNOB_EVT_CCW          0x09u
#define KNOB_EVT_PRESS        0x0Cu
#define KNOB_EVT_RELEASE      0x0Du

#define PATCH_STATE_MAGIC0    0x53373550u /* 'S75P' */
#define PATCH_STATE_MAGIC1    0xA5C35A22u /* v2.2 SRAM layout tag */

typedef void (*void_fn_t)(void);

/* Cold-boot safe persistent SRAM state at ADDR_PATCH_SRAM (0x20003F00) */
typedef struct {
    uint32_t magic0;
    uint32_t magic1;
    uint8_t  takeover;
    uint8_t  bulk_active;         /* 0=off, 1=raw EP3 bulk (04 94), 2=RLE EP3 (04 98) */
    uint8_t  bulk_x0;
    uint8_t  bulk_x1;
    uint8_t  bulk_cur_y;
    uint8_t  bulk_rows_rem;
    uint8_t  bulk_rows_per_chunk;
    uint8_t  reserved0;
    uint16_t bulk_row_bytes;
    uint16_t frame_count;
    uint16_t last_to_tick;
    uint16_t host_idle_ms;
    uint8_t  rle_y1;
    uint8_t  rle_started;
    uint8_t  rle_stage;           /* 0=tag, 1=rep_hi, 2=rep_lo, 3=lit_hi, 4=lit_lo */
    uint8_t  rle_count;           /* 1..127 remaining repeat or literal pixels */
    uint8_t  rle_hi;
    uint8_t  rle_chunks_rem;
    uint8_t  rle_pad[2];
    uint32_t rle_bytes_rem;
    uint32_t rle_pixels_rem;
    uint8_t  knob_head;
    uint8_t  knob_tail;
    uint8_t  knob_evts[KNOB_QUEUE_CAP];
} patch_state_t;

_Static_assert(sizeof(patch_state_t) <= 256u, "patch_state_t exceeds 256-byte SRAM slot");
_Static_assert((offsetof(patch_state_t, rle_bytes_rem) & 3u) == 0u, "rle_bytes_rem misaligned");
_Static_assert((offsetof(patch_state_t, rle_pixels_rem) & 3u) == 0u, "rle_pixels_rem misaligned");

/* ---- Low-Level Cortex-M0 Helpers (zero libgcc / libc dependencies) ---- */
static inline void wdt_kick(void) {
    *(volatile uint32_t *)(uintptr_t)SN_WDT_FEED = SN_WDT_KEY;
}

static inline uint32_t irq_save(void) {
    uint32_t primask;
    __asm__ volatile ("mrs %0, primask\n\tcpsid i" : "=r"(primask) :: "memory");
    return primask;
}

static inline void irq_restore(uint32_t primask) {
    __asm__ volatile ("msr primask, %0" :: "r"(primask) : "memory");
}

static inline void ep0_flags_clear(uint8_t mask) {
    uint32_t pm = irq_save();
    volatile uint8_t *flags = (volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS;
    *flags = (uint8_t)(*flags & (uint8_t)(~mask));
    irq_restore(pm);
}

static inline void write_u32_le(volatile uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

/* Inline unsigned integer division (avoids __aeabi_uidiv under -nostdlib) */
static uint32_t udiv32(uint32_t num, uint32_t den) {
    if (den == 0u) {
        return 0u;
    }
    uint32_t quot = 0u;
    uint32_t rem = 0u;
    for (int32_t bit = 31; bit >= 0; --bit) {
        rem = (rem << 1) | ((num >> (uint32_t)bit) & 1u);
        if (rem >= den) {
            rem -= den;
            quot |= (1u << (uint32_t)bit);
        }
    }
    return quot;
}

static void zero_buf64(volatile uint8_t *buf) {
    for (uint32_t i = 0u; i < HID_REPORT_SIZE; ++i) {
        buf[i] = 0u;
    }
}

/* Atomically commit a short EP0 response under IRQ mask; never clobber a new SET_REPORT */
static void commit_ep0_short(
    volatile uint8_t *buf,
    const uint8_t *hdr,
    uint32_t hdr_len
) {
    if (hdr_len > HID_REPORT_SIZE) {
        hdr_len = HID_REPORT_SIZE;
    }
    uint32_t pm = irq_save();
    if ((*(volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS & 1u) == 0u) {
        for (uint32_t i = 0u; i < hdr_len; ++i) {
            buf[i] = hdr[i];
        }
        for (uint32_t i = hdr_len; i < HID_REPORT_SIZE; ++i) {
            buf[i] = 0u;
        }
    }
    irq_restore(pm);
}

static patch_state_t *get_state(void) {
    volatile patch_state_t *st = (volatile patch_state_t *)(uintptr_t)ADDR_PATCH_SRAM;
    volatile uint32_t *boot_sentinel = (volatile uint32_t *)(uintptr_t)ADDR_BOOT_SENTINEL;
    if (*boot_sentinel != BOOT_SENTINEL_MAGIC ||
        st->magic0 != PATCH_STATE_MAGIC0 ||
        st->magic1 != PATCH_STATE_MAGIC1) {
        volatile uint8_t *raw = (volatile uint8_t *)(uintptr_t)ADDR_PATCH_SRAM;
        for (uint32_t i = 0u; i < (uint32_t)sizeof(patch_state_t); ++i) {
            raw[i] = 0u;
        }
        st->magic0 = PATCH_STATE_MAGIC0;
        st->magic1 = PATCH_STATE_MAGIC1;
        *boot_sentinel = BOOT_SENTINEL_MAGIC;
    }
    return (patch_state_t *)(uintptr_t)ADDR_PATCH_SRAM;
}

static inline void touch_host_activity(patch_state_t *st) {
    st->host_idle_ms = 0u;
    st->last_to_tick = *(volatile uint16_t *)(uintptr_t)ADDR_HID_CTX_TIMEOUT;
}

/* Atomically arm EP3 state 5 and commit EP0 ACK in a single IRQ-masked section */
static void arm_ep3_and_commit_ack(
    patch_state_t *st,
    volatile uint8_t *buf,
    uint8_t bulk_mode,
    const uint8_t *resp,
    uint32_t resp_len
) {
    if (resp_len > HID_REPORT_SIZE) {
        resp_len = HID_REPORT_SIZE;
    }
    uint32_t pm = irq_save();
    if ((*(volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS & 1u) == 0u) {
        st->takeover    = 1u;
        st->bulk_active = bulk_mode;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_PKT_CNT      = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_READY        = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP4_ACK_FLAG     = 0u;
        *(volatile uint16_t *)(uintptr_t)ADDR_HID_CTX_TIMEOUT = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE    = 5u;
        touch_host_activity(st);

        for (uint32_t i = 0u; i < resp_len; ++i) {
            buf[i] = resp[i];
        }
        for (uint32_t i = resp_len; i < HID_REPORT_SIZE; ++i) {
            buf[i] = 0u;
        }
    } else {
        /* A newer SET_REPORT preempted during wait_spi0_dma_idle(); stay in state 0 */
        st->bulk_active    = 0u;
        st->rle_chunks_rem = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE = 0u;
    }
    irq_restore(pm);
}

/* ---- SN32F290 GPIO & SPI0 Safety Helpers ---- */
static inline void gpio_bset(uint32_t port_base, uint32_t mask) {
    volatile uint32_t *reg = (volatile uint32_t *)(uintptr_t)(port_base + GPIO_BSET_OFF);
    *reg |= mask;
}

static inline void gpio_bclr(uint32_t port_base, uint32_t mask) {
    volatile uint32_t *reg = (volatile uint32_t *)(uintptr_t)(port_base + GPIO_BCLR_OFF);
    *reg |= mask;
}

static inline void lcd_cs_low(void) {
    gpio_bclr(LCD_CS_PORT, LCD_CS_MASK);
}

static inline void lcd_cs_high(void) {
    gpio_bset(LCD_CS_PORT, LCD_CS_MASK);
}

static inline void lcd_dc_low(void) {
    gpio_bclr(LCD_DC_PORT, LCD_DC_MASK);
}

static inline void lcd_dc_high(void) {
    gpio_bset(LCD_DC_PORT, LCD_DC_MASK);
}

static void wait_spi0_dma_idle(void) {
    volatile uint8_t *dma_idle = (volatile uint8_t *)(uintptr_t)ADDR_SPI0_DMA_IDLE;
    for (uint32_t guard = 0u; guard < SPI0_DMA_WAIT_GUARD; ++guard) {
        if (*dma_idle != 0u) {
            return;
        }
        if ((guard & 0x3FFu) == 0u) {
            wdt_kick();
        }
    }
}

static inline void spi0_wait_idle(void) {
    volatile uint32_t *stat = (volatile uint32_t *)(uintptr_t)(SN_SPI0_BASE + SPI0_STAT_OFF);
    for (uint32_t guard = 0u; guard < SPI0_BUSY_WAIT_GUARD; ++guard) {
        if ((*stat & SPI0_STAT_BUSY) == 0u) {
            return;
        }
    }
}

static void spi0_flush_fifo(void) {
    *(volatile uint32_t *)(uintptr_t)SN_SYS1_AHBCLKEN |= AHBCLKEN_SPI0_BIT;
    spi0_wait_idle();
    volatile uint32_t *ctrl0 = (volatile uint32_t *)(uintptr_t)(SN_SPI0_BASE + SPI0_CTRL0_OFF);
    *ctrl0 |= SPI0_CTRL0_SPIEN;
    *ctrl0 |= SPI0_CTRL0_FIFO_FLUSH;
}

static inline void spi0_tx_u8(uint8_t byte) {
    volatile uint32_t *stat = (volatile uint32_t *)(uintptr_t)(SN_SPI0_BASE + SPI0_STAT_OFF);
    volatile uint32_t *dr   = (volatile uint32_t *)(uintptr_t)(SN_SPI0_BASE + SPI0_DR_OFF);
    *dr = (uint32_t)byte;
    for (uint32_t g = 0u; g < SPI0_BUSY_WAIT_GUARD && (*stat & SPI0_STAT_BUSY) != 0u; ++g) {
    }
    (void)*dr; /* drain RX FIFO after each byte */
}

static inline void spi0_tx_u16_be(uint16_t word) {
    spi0_tx_u8((uint8_t)(word >> 8));
    spi0_tx_u8((uint8_t)(word & 0xFFu));
}

static void lcd_send_cmd(uint8_t cmd) {
    lcd_dc_low();
    spi0_tx_u8(cmd);
    lcd_dc_high();
}

/* Sets ST7789 RAM window with panel offsets and leaves CS LOW + DC HIGH */
static void lcd_begin_ramwr(uint16_t x0, uint16_t y0, uint16_t x1, uint16_t y1) {
    uint16_t ax0 = (uint16_t)(x0 + LCD_X_OFFSET);
    uint16_t ax1 = (uint16_t)(x1 + LCD_X_OFFSET);
    uint16_t ay0 = (uint16_t)(y0 + LCD_Y_OFFSET);
    uint16_t ay1 = (uint16_t)(y1 + LCD_Y_OFFSET);

    spi0_flush_fifo();
    lcd_cs_low();

    lcd_send_cmd(ST7789_CMD_CASET);
    spi0_tx_u16_be(ax0);
    spi0_tx_u16_be(ax1);

    lcd_send_cmd(ST7789_CMD_RASET);
    spi0_tx_u16_be(ay0);
    spi0_tx_u16_be(ay1);

    lcd_send_cmd(ST7789_CMD_RAMWR);
}

/* Continue ST7789 RAM write from internal address counter; leaves CS LOW + DC HIGH */
static void lcd_continue_ramwr(void) {
    spi0_flush_fifo();
    lcd_cs_low();
    lcd_send_cmd(ST7789_CMD_RAMWRC);
}

static inline void lcd_end_ramwr(void) {
    spi0_wait_idle();
    lcd_cs_high();
}

static void lcd_fill_rect_raw(
    uint8_t x0,
    uint8_t y0,
    uint8_t x1,
    uint8_t y1,
    uint8_t hi,
    uint8_t lo
) {
    uint32_t w = (uint32_t)(x1 - x0) + 1u;
    uint32_t h = (uint32_t)(y1 - y0) + 1u;

    lcd_begin_ramwr((uint16_t)x0, (uint16_t)y0, (uint16_t)x1, (uint16_t)y1);
    for (uint32_t row = 0u; row < h; ++row) {
        if ((row & 0x0Fu) == 0u) {
            wdt_kick();
        }
        for (uint32_t col = 0u; col < w; ++col) {
            spi0_tx_u8(hi);
            spi0_tx_u8(lo);
        }
    }
    lcd_end_ramwr();
}

/* Restore stock GIF or home page after leaving host takeover */
static void restore_stock_screen(void) {
    ((void_fn_t)(uintptr_t)ADDR_STOCK_LCD_WAKE)();
    if (*(volatile uint8_t *)(uintptr_t)ADDR_TFT_SLOT == 8u) {
        ((void_fn_t)(uintptr_t)ADDR_STOCK_TFT_RELOAD_GIF)();
    } else {
        *(volatile uint8_t *)(uintptr_t)ADDR_TFT_PAGE = 1u;
        ((void_fn_t)(uintptr_t)ADDR_STOCK_TFT_REDRAW_HOME)();
    }
}

/* Atomically release host takeover, reset knob mode, quiesce SPI0, and optionally restore screen */
static void release_takeover_and_restore(patch_state_t *st, uint8_t restore_screen) {
    uint32_t pm = irq_save();
    st->takeover = 0u;
    st->bulk_active = 0u;
    st->rle_chunks_rem = 0u;
    st->host_idle_ms = 0u;
    st->knob_head = 0u;
    st->knob_tail = 0u;
    *(volatile uint8_t *)(uintptr_t)ADDR_KNOB_MENU_MODE = 0u;
    *(volatile uint8_t *)(uintptr_t)ADDR_TFT_DRAW_HEAD = 0u;
    *(volatile uint8_t *)(uintptr_t)ADDR_TFT_DRAW_TAIL = 0u;
    *(volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_HEAD = 0u;
    *(volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_TAIL = 0u;
    if (*(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE == 5u) {
        *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_PKT_CNT = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_READY = 0u;
    }
    irq_restore(pm);

    wait_spi0_dma_idle();
    spi0_wait_idle();
    lcd_cs_high();

    if (restore_screen != 0u) {
        restore_stock_screen();
    }
}

/* Drain stock TFT UI event ring (0x200021A8, cap 50) and capture genuine knob events */
static void drain_ui_ring_to_knob_queue(patch_state_t *st) {
    volatile uint8_t *ui_head = (volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_HEAD;
    volatile uint8_t *ui_tail = (volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_TAIL;
    const volatile uint8_t *ui_ring = (const volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_RING;
    uint32_t guard = TFT_UI_RING_CAP;

    while (*ui_tail != *ui_head && guard--) {
        uint8_t t = *ui_tail;
        if (t >= TFT_UI_RING_CAP) {
            t = 0u;
        }
        uint8_t ev = ui_ring[t];
        t = (uint8_t)(t + 1u);
        if (t >= TFT_UI_RING_CAP) {
            t = 0u;
        }
        *ui_tail = t;
        if (ev == KNOB_EVT_CW ||
            ev == KNOB_EVT_CCW ||
            ev == KNOB_EVT_PRESS ||
            ev == KNOB_EVT_RELEASE) {
            uint8_t h = (uint8_t)(st->knob_head & (KNOB_QUEUE_CAP - 1u));
            uint8_t next_h = (uint8_t)((h + 1u) & (KNOB_QUEUE_CAP - 1u));
            if (next_h != (uint8_t)(st->knob_tail & (KNOB_QUEUE_CAP - 1u))) {
                st->knob_evts[h] = ev;
                st->knob_head = next_h;
            }
        }
    }
}

/* ---- Command Handlers (in-place on shared EP0 buffer 0x2000135C) ---- */

/* 04 90: FillRect(x0, y0, x1_incl, y1_incl, hi, lo) */
__attribute__((noinline))
static void handle_fill_rect(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t x0 = buf[2];
    uint8_t y0 = buf[3];
    uint8_t x1 = buf[4];
    uint8_t y1 = buf[5];
    uint8_t hi = buf[6];
    uint8_t lo = buf[7];
    uint8_t ok = 0u;

    if (x0 <= x1 && y0 <= y1 && x1 < SCREEN_W && y1 < SCREEN_H) {
        st->takeover = 1u;
        wait_spi0_dma_idle();
        lcd_fill_rect_raw(x0, y0, x1, y1, hi, lo);
        ok = 1u;
    }

    uint8_t resp[4];
    resp[0] = HID_PREFIX_VENDOR;
    resp[1] = CMD_FILL_RECT;
    resp[2] = 0x00u;
    resp[3] = ok ? 0x01u : 0xFFu;
    commit_ep0_short(buf, resp, 4u);
}

/* 04 91: PixelRun28(x, y, count<=28, rgb565_be[count]) */
__attribute__((noinline))
static void handle_pixel_run_28(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t x     = buf[2];
    uint8_t y     = buf[3];
    uint8_t count = buf[4];
    uint8_t ok    = 0u;

    if (count >= 1u && count <= PATCH_MAX_RUN_PIXELS &&
        y < SCREEN_H &&
        ((uint32_t)x + (uint32_t)count) <= SCREEN_W) {
        uint8_t px[PATCH_MAX_RUN_PIXELS * 2u];
        uint32_t nbytes = (uint32_t)count * 2u;
        for (uint32_t i = 0u; i < nbytes; ++i) {
            px[i] = buf[5u + i];
        }

        st->takeover = 1u;
        wait_spi0_dma_idle();
        wdt_kick();

        lcd_begin_ramwr(
            (uint16_t)x,
            (uint16_t)y,
            (uint16_t)((uint32_t)x + (uint32_t)count - 1u),
            (uint16_t)y
        );
        for (uint32_t i = 0u; i < nbytes; ++i) {
            spi0_tx_u8(px[i]);
        }
        lcd_end_ramwr();
        ok = 1u;
    }

    uint8_t resp[4];
    resp[0] = HID_PREFIX_VENDOR;
    resp[1] = CMD_PIXEL_RUN_28;
    resp[2] = 0x00u;
    resp[3] = ok ? 0x01u : 0xFFu;
    commit_ep0_short(buf, resp, 4u);
}

/* 04 92: Takeover / Release / Ping */
__attribute__((noinline))
static void handle_takeover_ctrl(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t mode = buf[2];

    if (mode == 0x00u) {
        release_takeover_and_restore(st, 0u);

        /* Commit release ACK BEFORE potentially blocking 50ms stock screen restore */
        uint8_t resp[5];
        resp[0] = HID_PREFIX_VENDOR;
        resp[1] = CMD_TAKEOVER_CTRL;
        resp[2] = 0x00u;
        resp[3] = 0x01u;
        resp[4] = 0x00u;
        commit_ep0_short(buf, resp, 5u);

        restore_stock_screen();
        return;
    }

    if (mode == 0x01u) {
        st->takeover = 1u;
        touch_host_activity(st);
        wait_spi0_dma_idle();
        spi0_flush_fifo();
        ((void_fn_t)(uintptr_t)ADDR_STOCK_LCD_WAKE)();
        ((void_fn_t)(uintptr_t)ADDR_STOCK_LCD_BL_ON)();

        uint32_t pm = irq_save();
        st->knob_head = 0u;
        st->knob_tail = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_TFT_DRAW_HEAD = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_TFT_DRAW_TAIL = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_HEAD = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_TFT_UI_TAIL = 0u;
        if (*(volatile uint8_t *)(uintptr_t)ADDR_TFT_PAGE == 0u) {
            *(volatile uint8_t *)(uintptr_t)ADDR_TFT_PAGE = 1u;
        }
        touch_host_activity(st);
        irq_restore(pm);

        uint8_t resp[5];
        resp[0] = HID_PREFIX_VENDOR;
        resp[1] = CMD_TAKEOVER_CTRL;
        resp[2] = 0x01u;
        resp[3] = 0x01u;
        resp[4] = 0x01u;
        commit_ep0_short(buf, resp, 5u);
        return;
    }

    if (mode == 0x02u) {
        uint16_t fc = st->frame_count;
        uint8_t resp[7];
        resp[0] = HID_PREFIX_VENDOR;
        resp[1] = CMD_TAKEOVER_CTRL;
        resp[2] = 0x02u;
        resp[3] = 0x01u;
        resp[4] = st->takeover;
        resp[5] = (uint8_t)(fc & 0xFFu);
        resp[6] = (uint8_t)((fc >> 8) & 0xFFu);
        commit_ep0_short(buf, resp, 7u);
        return;
    }

    uint8_t resp[4];
    resp[0] = HID_PREFIX_VENDOR;
    resp[1] = CMD_TAKEOVER_CTRL;
    resp[2] = mode;
    resp[3] = 0xFFu;
    commit_ep0_short(buf, resp, 4u);
}

/* 04 93: Info / Capabilities */
__attribute__((noinline))
static void handle_info_caps(const patch_state_t *st, volatile uint8_t *buf) {
    uint8_t resp[14];
    resp[0]  = HID_PREFIX_VENDOR;
    resp[1]  = CMD_INFO_CAPS;
    resp[2]  = 0x00u;
    resp[3]  = 0x01u;
    resp[4]  = (uint8_t)'S';
    resp[5]  = (uint8_t)'7';
    resp[6]  = (uint8_t)'5';
    resp[7]  = (uint8_t)'P';
    resp[8]  = PATCH_VER_MAJOR;
    resp[9]  = PATCH_VER_MINOR;
    resp[10] = (uint8_t)SCREEN_W;
    resp[11] = (uint8_t)SCREEN_H;
    resp[12] = st->takeover;
    resp[13] = PATCH_CAPS_MASK;
    commit_ep0_short(buf, resp, 14u);
}

/* 04 94: Start EP3 Bulk Direct-GRAM Band/Frame */
__attribute__((noinline))
static void handle_ep3_bulk_start(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t  x0     = buf[2];
    uint8_t  y0     = buf[3];
    uint8_t  w      = buf[4];
    uint8_t  h      = buf[5];
    uint16_t chunks = (uint16_t)buf[6] | ((uint16_t)buf[7] << 8);

    uint8_t  ok = 0u;
    uint8_t  rpc_out = 0u;
    uint16_t chunks_out = 0u;

    if (w > 0u && h > 0u &&
        ((uint32_t)x0 + (uint32_t)w) <= SCREEN_W &&
        ((uint32_t)y0 + (uint32_t)h) <= SCREEN_H) {
        uint32_t row_bytes = (uint32_t)w * 2u;
        uint32_t rows_per_chunk = udiv32(EP3_CHUNK_BYTES, row_bytes);
        if (rows_per_chunk > SCREEN_H) {
            rows_per_chunk = SCREEN_H;
        }
        if (rows_per_chunk > 0u) {
            uint32_t expected_chunks = udiv32((uint32_t)h + rows_per_chunk - 1u, rows_per_chunk);
            if ((uint32_t)chunks == expected_chunks) {
                wait_spi0_dma_idle();

                st->bulk_x0             = x0;
                st->bulk_x1             = (uint8_t)((uint32_t)x0 + (uint32_t)w - 1u);
                st->bulk_cur_y          = y0;
                st->bulk_rows_rem       = h;
                st->bulk_row_bytes      = (uint16_t)row_bytes;
                st->bulk_rows_per_chunk = (uint8_t)rows_per_chunk;

                rpc_out = (uint8_t)rows_per_chunk;
                chunks_out = (uint16_t)expected_chunks;
                ok = 1u;
            }
        }
    }

    uint8_t resp[7];
    resp[0] = HID_PREFIX_VENDOR;
    resp[1] = CMD_EP3_BULK_START;
    resp[2] = 0x00u;
    resp[3] = ok ? 0x01u : 0xFFu;
    resp[4] = rpc_out;
    resp[5] = (uint8_t)(chunks_out & 0xFFu);
    resp[6] = (uint8_t)((chunks_out >> 8) & 0xFFu);

    if (ok != 0u) {
        arm_ep3_and_commit_ack(st, buf, 1u, resp, 7u);
    } else {
        commit_ep0_short(buf, resp, 4u);
    }
}

/* 04 95: Poll/drain rotary knob events (+ optional knob menu mode override) */
__attribute__((noinline))
static void handle_knob_events(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t subcmd = buf[2];
    uint8_t arg = buf[3];

    if (subcmd == 0x01u) {
        *(volatile uint8_t *)(uintptr_t)ADDR_KNOB_MENU_MODE = (arg != 0u) ? 1u : 0u;
    }

    uint8_t knob_mode = *(volatile uint8_t *)(uintptr_t)ADDR_KNOB_MENU_MODE;
    if (st->takeover != 0u) {
        drain_ui_ring_to_knob_queue(st);
    }

    uint8_t drained[KNOB_QUEUE_CAP];
    uint8_t cnt = 0u;
    uint8_t tail = (uint8_t)(st->knob_tail & (KNOB_QUEUE_CAP - 1u));
    uint8_t head = (uint8_t)(st->knob_head & (KNOB_QUEUE_CAP - 1u));
    while (tail != head && cnt < KNOB_QUEUE_CAP) {
        drained[cnt++] = st->knob_evts[tail];
        tail = (uint8_t)((tail + 1u) & (KNOB_QUEUE_CAP - 1u));
    }

    uint32_t pm = irq_save();
    if ((*(volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS & 1u) == 0u) {
        st->knob_tail = tail;
        buf[0] = HID_PREFIX_VENDOR;
        buf[1] = CMD_KNOB_EVENTS;
        buf[2] = 0x00u;
        buf[3] = 0x01u;
        buf[4] = knob_mode;
        buf[5] = st->takeover;
        buf[6] = cnt;
        for (uint32_t i = 0u; i < (uint32_t)cnt; ++i) {
            buf[7u + i] = drained[i];
        }
        for (uint32_t i = 7u + (uint32_t)cnt; i < HID_REPORT_SIZE; ++i) {
            buf[i] = 0u;
        }
    }
    irq_restore(pm);
}

/* 04 96: Safe Flash Readback (atomic IRQ-safe commit directly into EP0 buffer) */
__attribute__((noinline))
static void handle_flash_read(volatile uint8_t *buf) {
    uint32_t addr = (uint32_t)buf[2]
                  | ((uint32_t)buf[3] << 8)
                  | ((uint32_t)buf[4] << 16)
                  | ((uint32_t)buf[5] << 24);
    uint8_t req_len = buf[6];

    uint8_t status = 0xFFu;
    uint32_t actual = 0u;
    if (addr < SN32_FLASH_SIZE && req_len != 0u) {
        uint32_t avail = SN32_FLASH_SIZE - addr;
        actual = (uint32_t)req_len;
        if (actual > PATCH_MAX_FLASH_READ) {
            actual = PATCH_MAX_FLASH_READ;
        }
        if (actual > avail) {
            actual = avail;
        }
        status = 0x00u;
    }

    uint32_t pm = irq_save();
    if ((*(volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS & 1u) == 0u) {
        buf[0] = HID_PREFIX_VENDOR;
        buf[1] = CMD_FLASH_READ;
        buf[2] = status;
        buf[3] = (uint8_t)actual;
        write_u32_le(&buf[4], addr);

        if (actual > 0u) {
            const volatile uint8_t *flash_ptr = (const volatile uint8_t *)(uintptr_t)addr;
            for (uint32_t i = 0u; i < actual; ++i) {
                buf[8u + i] = flash_ptr[i];
            }
        }
        for (uint32_t i = 8u + actual; i < HID_REPORT_SIZE; ++i) {
            buf[i] = 0u;
        }
    }
    irq_restore(pm);
}

/* 04 97: BatchRects(count<=9, {x0, y0, x1_incl, y1_incl, hi, lo}[count]) */
__attribute__((noinline))
static void handle_batch_rects(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t count = buf[2];
    uint8_t ok = 0u;
    uint8_t drawn = 0u;

    if (count >= 1u && count <= PATCH_MAX_BATCH_RECTS) {
        uint8_t rects[PATCH_MAX_BATCH_RECTS * 6u];
        uint32_t nbytes = (uint32_t)count * 6u;
        for (uint32_t i = 0u; i < nbytes; ++i) {
            rects[i] = buf[3u + i];
        }

        st->takeover = 1u;
        wait_spi0_dma_idle();

        for (uint32_t i = 0u; i < (uint32_t)count; ++i) {
            uint32_t off = i * 6u;
            uint8_t x0 = rects[off];
            uint8_t y0 = rects[off + 1u];
            uint8_t x1 = rects[off + 2u];
            uint8_t y1 = rects[off + 3u];
            uint8_t hi = rects[off + 4u];
            uint8_t lo = rects[off + 5u];

            if (x0 <= x1 && y0 <= y1 && x1 < SCREEN_W && y1 < SCREEN_H) {
                wdt_kick();
                lcd_fill_rect_raw(x0, y0, x1, y1, hi, lo);
                drawn = (uint8_t)(drawn + 1u);
            }
        }
        ok = 1u;
    }

    uint8_t resp[5];
    resp[0] = HID_PREFIX_VENDOR;
    resp[1] = CMD_BATCH_RECTS;
    resp[2] = 0x00u;
    resp[3] = ok ? 0x01u : 0xFFu;
    resp[4] = drawn;
    commit_ep0_short(buf, resp, 5u);
}

/* 04 98: Start EP3 RLE Direct-GRAM Band/Frame */
__attribute__((noinline))
static void handle_ep3_rle_start(patch_state_t *st, volatile uint8_t *buf) {
    uint8_t  x0        = buf[2];
    uint8_t  y0        = buf[3];
    uint8_t  w         = buf[4];
    uint8_t  h         = buf[5];
    uint16_t chunks    = (uint16_t)buf[6] | ((uint16_t)buf[7] << 8);
    uint32_t rle_bytes = (uint32_t)buf[8]
                       | ((uint32_t)buf[9] << 8)
                       | ((uint32_t)buf[10] << 16)
                       | ((uint32_t)buf[11] << 24);

    uint8_t ok = 0u;
    if (w > 0u && h > 0u &&
        ((uint32_t)x0 + (uint32_t)w) <= SCREEN_W &&
        ((uint32_t)y0 + (uint32_t)h) <= SCREEN_H &&
        chunks >= 1u && chunks <= PATCH_MAX_RLE_CHUNKS &&
        rle_bytes > 0u &&
        rle_bytes <= (uint32_t)chunks * EP3_CHUNK_BYTES) {
        wait_spi0_dma_idle();

        st->bulk_x0        = x0;
        st->bulk_x1        = (uint8_t)((uint32_t)x0 + (uint32_t)w - 1u);
        st->bulk_cur_y     = y0;
        st->rle_y1         = (uint8_t)((uint32_t)y0 + (uint32_t)h - 1u);
        st->rle_started    = 0u;
        st->rle_stage      = 0u;
        st->rle_count      = 0u;
        st->rle_hi         = 0u;
        st->rle_chunks_rem = (uint8_t)chunks;
        st->rle_bytes_rem  = rle_bytes;
        st->rle_pixels_rem = (uint32_t)w * (uint32_t)h;
        ok = 1u;
    }

    uint16_t chunks_out = ok ? chunks : 0u;
    uint8_t resp[6];
    resp[0] = HID_PREFIX_VENDOR;
    resp[1] = CMD_EP3_RLE_START;
    resp[2] = 0x00u;
    resp[3] = ok ? 0x01u : 0xFFu;
    resp[4] = (uint8_t)(chunks_out & 0xFFu);
    resp[5] = (uint8_t)((chunks_out >> 8) & 0xFFu);

    if (ok != 0u) {
        arm_ep3_and_commit_ack(st, buf, 2u, resp, 6u);
    } else {
        commit_ep0_short(buf, resp, 6u);
    }
}

/* =========================================================================
 * Exported AAPCS void(void) Hook Entrypoints
 * ========================================================================= */

/* Hook 1: spliced at 0x00004638 (replaces bl 0x04330 in hid_state_machine case 0) */
__attribute__((section(".text.entry"), used))
void patch_dispatch_hook(void) {
    patch_state_t *st = get_state();

    /* If a previous EP3 bulk/RLE transfer timed out back to state 0, disarm bulk mode */
    if (st->bulk_active != 0u) {
        uint32_t pm = irq_save();
        st->bulk_active = 0u;
        st->rle_chunks_rem = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_PKT_CNT = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_READY = 0u;
        irq_restore(pm);
    }

    uint8_t flags = *(volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS;
    volatile uint8_t *buf = (volatile uint8_t *)(uintptr_t)ADDR_EP0_BUF;

    if ((flags & 1u) != 0u && buf[0] == HID_PREFIX_VENDOR) {
        uint8_t cmd = buf[1];
        if (cmd >= CMD_FILL_RECT && cmd <= CMD_EP3_RLE_START) {
            ep0_flags_clear(3u);
            /* Valid USB EP0 traffic proves bus is awake; clear stale suspend bit 1 */
            uint32_t pm_s = irq_save();
            *(volatile uint32_t *)(uintptr_t)ADDR_USB_SUSPEND_REG &= ~2u;
            irq_restore(pm_s);
            *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_SUB_FLAGS = 0u;
            *(volatile uint16_t *)(uintptr_t)ADDR_HID_CTX_TIMEOUT = 0u;
            st->bulk_active = 0u;
            st->rle_chunks_rem = 0u;
            touch_host_activity(st);

            if (cmd == CMD_FILL_RECT) {
                handle_fill_rect(st, buf);
            } else if (cmd == CMD_PIXEL_RUN_28) {
                handle_pixel_run_28(st, buf);
            } else if (cmd == CMD_TAKEOVER_CTRL) {
                handle_takeover_ctrl(st, buf);
            } else if (cmd == CMD_INFO_CAPS) {
                handle_info_caps(st, buf);
            } else if (cmd == CMD_EP3_BULK_START) {
                handle_ep3_bulk_start(st, buf);
            } else if (cmd == CMD_KNOB_EVENTS) {
                handle_knob_events(st, buf);
            } else if (cmd == CMD_BATCH_RECTS) {
                handle_batch_rects(st, buf);
            } else if (cmd == CMD_EP3_RLE_START) {
                handle_ep3_rle_start(st, buf);
            } else {
                handle_flash_read(buf);
            }
            return;
        }
    }

    /* Clear stale GET_REPORT bit 1 from prior custom commands so stock Phase 2 cannot misfire */
    if ((flags & 2u) != 0u &&
        ((*(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_SUB_FLAGS) & 0x10u) == 0u) {
        ep0_flags_clear(2u);
    }

    ((void_fn_t)(uintptr_t)ADDR_STOCK_HID_STATE0)();
}

/* Hook 2: spliced at 0x000007C8 (replaces bl 0x104E0 in main() loop) */
__attribute__((used))
void patch_tft_ui_gate(void) {
    patch_state_t *st = get_state();
    if (st->takeover != 0u) {
        uint16_t cur_to = *(volatile uint16_t *)(uintptr_t)ADDR_HID_CTX_TIMEOUT;
        if (cur_to != st->last_to_tick) {
            uint16_t dt = (cur_to > st->last_to_tick)
                        ? (uint16_t)(cur_to - st->last_to_tick)
                        : (uint16_t)1u;
            st->last_to_tick = cur_to;
            if (st->host_idle_ms < 60000u) {
                st->host_idle_ms = (uint16_t)(st->host_idle_ms + dt);
            }
        }

        uint8_t usb_gone = (uint8_t)(
            (*(volatile uint8_t *)(uintptr_t)ADDR_CONN_MODE != 0u) ||
            (*(volatile uint8_t *)(uintptr_t)ADDR_USB_DISC_FLAG != 0u) ||
            ((*(volatile uint32_t *)(uintptr_t)ADDR_USB_SUSPEND_REG & 2u) != 0u)
        );
        if (usb_gone != 0u || st->host_idle_ms >= HOST_IDLE_TIMEOUT_MS) {
            release_takeover_and_restore(st, 1u);
            return;
        }

        drain_ui_ring_to_knob_queue(st);
        return;
    }
    ((void_fn_t)(uintptr_t)ADDR_STOCK_TFT_UI_TICK)();
}

/* Hook 3: spliced at 0x000007CC (replaces bl 0x0EDFA in main() loop) */
__attribute__((used))
void patch_tft_draw_gate(void) {
    if (get_state()->takeover != 0u) {
        return;
    }
    ((void_fn_t)(uintptr_t)ADDR_STOCK_TFT_DRAW_EXEC)();
}

/* Hook 4: spliced at 0x0000465E (replaces bl 0x03D54 in hid_state_machine case 5) */
__attribute__((used))
void patch_ep3_bulk_hook(void) {
    patch_state_t *st = get_state();
    if (st->bulk_active != 1u && st->bulk_active != 2u) {
        ((void_fn_t)(uintptr_t)ADDR_STOCK_EP3_STREAM)();
        return;
    }

    /* Instant EP0 preemption out of EP3 bulk/RLE mode (zero 2.0s lockout) */
    if ((*(volatile uint8_t *)(uintptr_t)ADDR_USB_EP0_FLAGS & 1u) != 0u) {
        uint32_t pm = irq_save();
        st->bulk_active = 0u;
        st->rle_chunks_rem = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_PKT_CNT = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_EP3_READY = 0u;
        *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE = 0u;
        irq_restore(pm);
        patch_dispatch_hook();
        return;
    }

    volatile uint8_t *ep3_ready = (volatile uint8_t *)(uintptr_t)ADDR_EP3_READY;
    if (*ep3_ready == 0u) {
        return;
    }

    *ep3_ready = 0u;
    *(volatile uint16_t *)(uintptr_t)ADDR_HID_CTX_TIMEOUT = 0u;
    touch_host_activity(st);
    wdt_kick();
    wait_spi0_dma_idle();

    if (st->bulk_active == 1u) {
        uint8_t rows_now = (st->bulk_rows_rem < st->bulk_rows_per_chunk)
                         ? st->bulk_rows_rem
                         : st->bulk_rows_per_chunk;

        if (rows_now > 0u) {
            uint32_t nbytes = (uint32_t)rows_now * (uint32_t)st->bulk_row_bytes;
            const volatile uint8_t *src = (const volatile uint8_t *)(uintptr_t)ADDR_EP3_BUF_4096;

            lcd_begin_ramwr(
                (uint16_t)st->bulk_x0,
                (uint16_t)st->bulk_cur_y,
                (uint16_t)st->bulk_x1,
                (uint16_t)((uint32_t)st->bulk_cur_y + (uint32_t)rows_now - 1u)
            );
            for (uint32_t i = 0u; i < nbytes; ++i) {
                if ((i & 0x1FFu) == 0u) {
                    wdt_kick();
                }
                spi0_tx_u8(src[i]);
            }
            lcd_end_ramwr();

            st->bulk_cur_y = (uint8_t)(st->bulk_cur_y + rows_now);
            st->bulk_rows_rem = (uint8_t)(st->bulk_rows_rem - rows_now);
        }

        if (st->bulk_rows_rem == 0u) {
            st->bulk_active = 0u;
            st->frame_count = (uint16_t)(st->frame_count + 1u);
            *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE = 0u;
        }
    } else {
        /* st->bulk_active == 2u: EP3 RLE stream decoder (04 98) */
        if (st->rle_chunks_rem > 0u) {
            st->rle_chunks_rem = (uint8_t)(st->rle_chunks_rem - 1u);
        }

        uint32_t chunk_len = (st->rle_bytes_rem < EP3_CHUNK_BYTES)
                           ? st->rle_bytes_rem
                           : EP3_CHUNK_BYTES;
        if (st->rle_pixels_rem > 0u && st->rle_bytes_rem > 0u) {
            const volatile uint8_t *src = (const volatile uint8_t *)(uintptr_t)ADDR_EP3_BUF_4096;

            if (st->rle_started == 0u) {
                lcd_begin_ramwr(
                    (uint16_t)st->bulk_x0,
                    (uint16_t)st->bulk_cur_y,
                    (uint16_t)st->bulk_x1,
                    (uint16_t)st->rle_y1
                );
                st->rle_started = 1u;
            } else {
                lcd_continue_ramwr();
            }

            for (uint32_t i = 0u; i < chunk_len && st->rle_pixels_rem > 0u; ++i) {
                if ((i & 0x7Fu) == 0u) {
                    wdt_kick();
                }
                uint8_t b = src[i];
                uint8_t stage = st->rle_stage;

                if (stage == 0u) {
                    if (b == 0x00u) {
                        st->rle_pixels_rem = 0u;
                        st->rle_bytes_rem = 0u;
                        break;
                    } else if (b < 0x80u) {
                        st->rle_count = b;
                        st->rle_stage = 1u;
                    } else if (b > 0x80u) {
                        st->rle_count = (uint8_t)(b & 0x7Fu);
                        st->rle_stage = 3u;
                    }
                    /* b == 0x80u: no-op */
                } else if (stage == 1u) {
                    st->rle_hi = b;
                    st->rle_stage = 2u;
                } else if (stage == 2u) {
                    uint32_t emit = (uint32_t)st->rle_count;
                    if (emit > st->rle_pixels_rem) {
                        emit = st->rle_pixels_rem;
                    }
                    uint8_t hi = st->rle_hi;
                    for (uint32_t k = 0u; k < emit; ++k) {
                        spi0_tx_u8(hi);
                        spi0_tx_u8(b);
                    }
                    st->rle_pixels_rem -= emit;
                    st->rle_stage = 0u;
                } else if (stage == 3u) {
                    st->rle_hi = b;
                    st->rle_stage = 4u;
                } else {
                    /* stage == 4u: literal pixel lo byte */
                    spi0_tx_u8(st->rle_hi);
                    spi0_tx_u8(b);
                    st->rle_pixels_rem -= 1u;
                    st->rle_count = (uint8_t)(st->rle_count - 1u);
                    if (st->rle_count == 0u) {
                        st->rle_stage = 0u;
                    } else {
                        st->rle_stage = 3u;
                    }
                }
            }
            lcd_end_ramwr();
        }

        if (st->rle_bytes_rem >= chunk_len) {
            st->rle_bytes_rem -= chunk_len;
        } else {
            st->rle_bytes_rem = 0u;
        }

        if (st->rle_chunks_rem == 0u) {
            st->bulk_active = 0u;
            st->frame_count = (uint16_t)(st->frame_count + 1u);
            *(volatile uint8_t *)(uintptr_t)ADDR_HID_CTX_STATE = 0u;
        }
    }

    volatile uint8_t *ack = (volatile uint8_t *)(uintptr_t)ADDR_EP4_ACK_BUF;
    zero_buf64(ack);
    ack[0] = 0x01u;
    ack[1] = 0x5Au;
    ack[2] = 0x02u;
    ack[3] = 0x00u;
    *(volatile uint8_t *)(uintptr_t)ADDR_EP4_ACK_FLAG = 1u;
}
