/* mavens-clipwatch — persistent Wayland clipboard helper.
 *
 * One long-lived process for the lifetime of the daemon: it holds the
 * Wayland connection, so there is no per-read process spawning. The
 * daemon drives it over stdin/stdout with a line protocol and receives
 * OFFER events when the selection changes.
 *
 * Protocol (one command per stdin line, LF-terminated):
 *   READ <mime> <maxbytes>       -> READOK <mime> <b64> [TRUNC]
 *                                   READFAIL <mime> <reason>
 *   WRITE <mime> <b64data>      -> WRITEOK | WRITEFAIL <reason>
 *   QUIT
 *
 * Unsolicited events (emitted as stdout lines at any time):
 *   READY                         ready line emitted once at startup
 *   OFFER <mime1>;<mime2>;...    selection changed (empty = cleared)
 *   DEAD                         fatal error; process is exiting
 *
 * Build:
 *   gcc -O2 -Wall -o mavens-clipwatch mavens-clipwatch.c \
 *       $(pkg-config --cflags --libs wayland-client)
 */
#define _GNU_SOURCE
#include <wayland-client.h>
#include <errno.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* ------------------------------------------------------------------ */
/* base64                                                              */
/* ------------------------------------------------------------------ */

static const char B64_CHARS[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static char *b64encode(const unsigned char *in, size_t n)
{
    size_t out_cap = 4 * ((n + 2) / 3) + 1;
    char *out = malloc(out_cap);
    if (!out)
        return NULL;
    size_t o = 0;
    size_t i = 0;
    while (i + 3 <= n) {
        /* standard big-endian packing: byte 0 in the high bits */
        unsigned v = ((unsigned)in[i] << 16) | ((unsigned)in[i + 1] << 8) | (unsigned)in[i + 2];
        out[o++] = B64_CHARS[(v >> 18) & 0x3F];
        out[o++] = B64_CHARS[(v >> 12) & 0x3F];
        out[o++] = B64_CHARS[(v >> 6) & 0x3F];
        out[o++] = B64_CHARS[v & 0x3F];
        i += 3;
    }
    if (i < n) { /* 1 or 2 trailing bytes */
        unsigned v = ((unsigned)in[i] << 16) | (i + 1 < n ? ((unsigned)in[i + 1] << 8) : 0);
        out[o++] = B64_CHARS[(v >> 18) & 0x3F];
        out[o++] = B64_CHARS[(v >> 12) & 0x3F];
        out[o++] = i + 1 < n ? B64_CHARS[(v >> 6) & 0x3F] : '=';
        out[o++] = '=';
    }
    out[o] = 0;
    return out;
}

static const int B64_REV[256] = {
    [0 ... 255] = -1,
    ['A'] = 0,  ['B'] = 1,  ['C'] = 2,  ['D'] = 3,  ['E'] = 4,  ['F'] = 5,
    ['G'] = 6,  ['H'] = 7,  ['I'] = 8,  ['J'] = 9,  ['K'] = 10, ['L'] = 11,
    ['M'] = 12, ['N'] = 13, ['O'] = 14, ['P'] = 15, ['Q'] = 16, ['R'] = 17,
    ['S'] = 18, ['T'] = 19, ['U'] = 20, ['V'] = 21, ['W'] = 22, ['X'] = 23,
    ['Y'] = 24, ['Z'] = 25,
    ['a'] = 26, ['b'] = 27, ['c'] = 28, ['d'] = 29, ['e'] = 30, ['f'] = 31,
    ['g'] = 32, ['h'] = 33, ['i'] = 34, ['j'] = 35, ['k'] = 36, ['l'] = 37,
    ['m'] = 38, ['n'] = 39, ['o'] = 40, ['p'] = 41, ['q'] = 42, ['r'] = 43,
    ['s'] = 44, ['t'] = 45, ['u'] = 46, ['v'] = 47, ['w'] = 48, ['x'] = 49,
    ['y'] = 50, ['z'] = 51,
    ['0'] = 52, ['1'] = 53, ['2'] = 54, ['3'] = 55, ['4'] = 56, ['5'] = 57,
    ['6'] = 58, ['7'] = 59, ['8'] = 60, ['9'] = 61,
    ['+'] = 62, ['/'] = 63,
};

static unsigned char *b64decode(const char *in, size_t *out_n)
{
    size_t n = strlen(in);
    unsigned char *out = malloc(n / 4 * 3 + 3);
    if (!out)
        return NULL;
    size_t o = 0;
    unsigned acc = 0;
    int bits = 0;
    for (size_t i = 0; i < n; i++) {
        int c = B64_REV[(unsigned char)in[i]];
        if (c < 0)
            continue; /* '=' padding and whitespace: no data */
        acc = (acc << 6) | (unsigned)c;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out[o++] = (acc >> bits) & 0xFF;
            /* keep only the unconsumed low bits */
            acc &= (1u << bits) - 1u;
        }
    }
    *out_n = o;
    return out;
}

/* ------------------------------------------------------------------ */
/* state                                                               */
/* ------------------------------------------------------------------ */

static struct wl_display *disp;
static struct wl_registry *reg;
static struct wl_data_device_manager *ddm;
static struct wl_seat *seat;
static struct wl_data_device *dev;

struct offer_info {
    struct wl_data_offer_listener listener;
    char mimes[4096];
};

static struct wl_data_offer *cur_offer; /* clipboard offer (or NULL) */
static struct offer_info *last_offer_info;

/* clipboard data we own (WRITE mode). */
static struct wl_data_source *cur_source;
static unsigned char *src_data;
static size_t src_len;
static char cur_source_mime[256];

static char *line_buf;

/* ------------------------------------------------------------------ */
/* wl_data_offer                                                       */
/* ------------------------------------------------------------------ */

static void offer_offer_cb(void *data, struct wl_data_offer *offer,
                           const char *mime)
{
    (void)offer;
    struct offer_info *info = data;
    char *buf = info->mimes + strlen(info->mimes);
    int first = buf == info->mimes;
    size_t need = strlen(mime) + 2;
    if (buf + need > info->mimes + sizeof(info->mimes))
        return;
    *buf++ = first ? 0 : ';';
    strcpy(buf, mime);
}

static void offer_source_actions_cb(void *data, struct wl_data_offer *o,
                                    uint32_t actions)
{
    (void)data; (void)o; (void)actions;
}

static void offer_action_cb(void *data, struct wl_data_offer *o,
                            uint32_t dnd_action)
{
    (void)data; (void)o; (void)dnd_action;
}

static void offer_destroy_cb(void *data, struct wl_data_offer *o)
{
    (void)o;
    free(data);
}

static void device_data_offer_cb(void *data, struct wl_data_device *d,
                                 struct wl_data_offer *id)
{
    (void)data;
    (void)d;
    /* A new offer proxy arrives; its offer events follow before the
       selection event that uses it. Attach a per-offer listener that
       records the mime types. */
    struct offer_info *info = calloc(1, sizeof(*info));
    if (!info)
        return;
    info->listener.offer = offer_offer_cb;
    info->listener.source_actions = offer_source_actions_cb;
    info->listener.action = offer_action_cb;
    wl_data_offer_add_listener(id, &info->listener, info);
    last_offer_info = info;
}

static void emit_offer_line(const char *mimes)
{
    fprintf(stdout, "OFFER %s\n", mimes ? mimes : "");
    fflush(stdout);
}

/* ------------------------------------------------------------------ */
/* reading an offer                                                    */
/* ------------------------------------------------------------------ */

static int read_offer(struct wl_data_offer *offer, const char *mime,
                      size_t max_bytes, unsigned char **out, size_t *out_len)
{
    size_t cap = max_bytes + 1; /* extra byte -> truncation flag */
    unsigned char *buf = malloc(cap);
    if (!buf)
        return -1;
    size_t len = 0;

    int fds[2];
    if (pipe(fds)) {
        free(buf);
        return -1;
    }
    wl_data_offer_receive(offer, mime, fds[1]);
    close(fds[1]);
    wl_display_flush(disp);

    int wlfd = wl_display_get_fd(disp);
    long deadline = 300; /* ~30s at 100ms polls */
    int closed = 0;
    while (!closed) {
        struct pollfd pf[2] = {
            [0] = { wlfd, POLLIN, 0 },
            [1] = { fds[0], POLLIN, 0 },
        };
        int r = poll(pf, 2, 100);
        if (r < 0 && errno == EINTR)
            continue;
        if (pf[0].revents & POLLIN) {
            if (wl_display_dispatch(disp) < 0) {
                free(buf);
                return -1;
            }
            if (wl_display_get_error(disp) != 0) {
                free(buf);
                return -1;
            }
        }
        if (pf[1].revents & POLLIN) {
            ssize_t got = read(fds[0], buf + len, cap - len);
            if (got > 0)
                len += (size_t)got;
            else
                closed = 1; /* EOF or error: writer side done */
        }
        if (deadline-- <= 0)
            break;
    }
    close(fds[0]);
    *out = buf;
    *out_len = len;
    return 0;
}

/* ------------------------------------------------------------------ */
/* wl_data_device                                                      */
/* ------------------------------------------------------------------ */

static void device_enter_cb(void *data, struct wl_data_device *d,
                            uint32_t serial, struct wl_surface *surface,
                            wl_fixed_t x, wl_fixed_t y,
                            struct wl_data_offer *id)
{
    (void)data; (void)d; (void)serial; (void)surface;
    (void)x; (void)y; (void)id;
}

static void device_leave_cb(void *data, struct wl_data_device *d)
{
    (void)data; (void)d;
}

static void device_motion_cb(void *data, struct wl_data_device *d,
                             uint32_t time, wl_fixed_t x, wl_fixed_t y)
{
    (void)data; (void)d; (void)time; (void)x; (void)y;
}

static void device_drop_cb(void *data, struct wl_data_device *d)
{
    (void)data; (void)d;
}

static void device_selection_cb(void *data, struct wl_data_device *d,
                                struct wl_data_offer *id)
{
    (void)data;
    (void)d;
    if (cur_offer && cur_offer != id)
        wl_data_offer_destroy(cur_offer);
    cur_offer = id;
    /* Our own WRITE also triggers a new selection (with our source);
       its offer events filled last_offer_info before this callback. */
    emit_offer_line(last_offer_info ? last_offer_info->mimes : "");
}

static const struct wl_data_device_listener device_listener = {
    .data_offer = device_data_offer_cb,
    .enter = device_enter_cb,
    .leave = device_leave_cb,
    .motion = device_motion_cb,
    .drop = device_drop_cb,
    .selection = device_selection_cb,
};

/* ------------------------------------------------------------------ */
/* wl_data_source (our WRITE ownership)                                 */
/* ------------------------------------------------------------------ */

static void source_send_cb(void *data, struct wl_data_source *src,
                           const char *mime, int fd)
{
    (void)data;
    (void)src;
    if (strcmp(mime, cur_source_mime)) {
        close(fd); /* reject mimes we don't have */
        return;
    }
    size_t off = 0;
    while (off < src_len) {
        ssize_t w = write(fd, src_data + off, src_len - off);
        if (w <= 0)
            break;
        off += (size_t)w;
    }
    close(fd);
}

static void source_noop_cb(void *data, struct wl_data_source *src)
{
    (void)data;
    (void)src;
}

static void source_target_cb(void *data, struct wl_data_source *src,
                             const char *mime_type)
{
    (void)data;
    (void)src;
    (void)mime_type;
}

static void source_action_cb(void *data, struct wl_data_source *src,
                             uint32_t dnd_action)
{
    (void)data; (void)src; (void)dnd_action;
}

static const struct wl_data_source_listener source_listener = {
    .target = source_target_cb,
    .send = source_send_cb,
    .cancelled = source_noop_cb,
    .dnd_drop_performed = source_noop_cb,
    .dnd_finished = source_noop_cb,
    .action = source_action_cb,
};

static void do_write(const char *mime, const unsigned char *data, size_t len)
{
    if (!ddm || !dev)
        return;
    struct wl_data_source *src =
        wl_data_device_manager_create_data_source(ddm);
    if (!src)
        return;
    if (cur_source) {
        wl_data_source_destroy(cur_source);
        free(src_data);
    }
    cur_source = src;
    snprintf(cur_source_mime, sizeof(cur_source_mime), "%s", mime);
    src_data = malloc(len ? len : 1);
    if (src_data) {
        memcpy(src_data, data, len);
        src_len = len;
    }
    wl_data_source_add_listener(src, &source_listener, NULL);
    wl_data_source_offer(src, mime);
    wl_data_device_set_selection(dev, src, 0);
    wl_display_flush(disp);
}

/* ------------------------------------------------------------------ */
/* wl_seat / wl_registry                                               */
/* ------------------------------------------------------------------ */

static void seat_name_cb(void *data, struct wl_seat *s, const char *name)
{
    (void)data; (void)s; (void)name;
}

static void seat_capabilities_cb(void *data, struct wl_seat *s, uint32_t caps)
{
    (void)data;
    if (!(caps & WL_SEAT_CAPABILITY_POINTER) || !ddm)
        return;
    if (dev) {
        wl_data_device_destroy(dev);
        dev = NULL;
    }
    dev = wl_data_device_manager_get_data_device(ddm, s);
    if (dev)
        wl_data_device_add_listener(dev, &device_listener, NULL);
}

static const struct wl_seat_listener seat_listener = {
    .name = seat_name_cb,
    .capabilities = seat_capabilities_cb,
};

static void registry_global_cb(void *data, struct wl_registry *r,
                               uint32_t name, const char *iface,
                               uint32_t version)
{
    (void)data;
    (void)version;
    if (!strcmp(iface, "wl_data_device_manager"))
        ddm = wl_registry_bind(r, name, &wl_data_device_manager_interface, 3);
    else if (!strcmp(iface, "wl_seat")) {
        seat = wl_registry_bind(r, name, &wl_seat_interface, 1);
        if (seat)
            wl_seat_add_listener(seat, &seat_listener, NULL);
    }
}

static void registry_global_remove_cb(void *data, struct wl_registry *r,
                                      uint32_t name)
{
    (void)data;
    (void)r;
    (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global_cb,
    .global_remove = registry_global_remove_cb,
};

/* ------------------------------------------------------------------ */
/* command protocol                                                    */
/* ------------------------------------------------------------------ */

static void cmd_read(const char *mime, size_t max_bytes)
{
    /* When WE own the selection (our own WRITE), there is no offer to
       read — Wayland only offers data owned by another client. Return
       our bytes directly. */
    if (!cur_offer && cur_source && !strcmp(mime, cur_source_mime)) {
        size_t copy_len = src_len > max_bytes ? max_bytes : src_len;
        char *b64 = b64encode(src_data, copy_len);
        if (!b64) {
            fprintf(stdout, "READFAIL %s oom\n", mime);
            fflush(stdout);
            return;
        }
        if (src_len > max_bytes)
            fprintf(stdout, "READOK %s %s TRUNC\n", mime, b64);
        else
            fprintf(stdout, "READOK %s %s\n", mime, b64);
        free(b64);
        fflush(stdout);
        return;
    }
    if (!cur_offer) {
        fprintf(stdout, "READFAIL %s no-offer\n", mime);
        fflush(stdout);
        return;
    }
    unsigned char *out = NULL;
    size_t out_len = 0;
    int rc = read_offer(cur_offer, mime, max_bytes, &out, &out_len);
    if (rc) {
        /* read failed — if we own the selection, fall back to our bytes */
        free(out);
        if (cur_source && !strcmp(mime, cur_source_mime)) {
            size_t copy_len = src_len > max_bytes ? max_bytes : src_len;
            char *b64 = b64encode(src_data, copy_len);
            if (!b64) {
                fprintf(stdout, "READFAIL %s oom\n", mime);
                fflush(stdout);
                return;
            }
            if (src_len > max_bytes)
                fprintf(stdout, "READOK %s %s TRUNC\n", mime, b64);
            else
                fprintf(stdout, "READOK %s %s\n", mime, b64);
            free(b64);
            fflush(stdout);
            return;
        }
        fprintf(stdout, "READFAIL %s error\n", mime);
        fflush(stdout);
        return;
    }
    int trunc = out_len > max_bytes;
    size_t copy_len = trunc ? max_bytes : out_len;
    char *b64 = b64encode(out, copy_len);
    free(out);
    if (!b64) {
        fprintf(stdout, "READFAIL %s oom\n", mime);
        fflush(stdout);
        return;
    }
    if (trunc)
        fprintf(stdout, "READOK %s %s TRUNC\n", mime, b64);
    else
        fprintf(stdout, "READOK %s %s\n", mime, b64);
    free(b64);
    fflush(stdout);
}

static int process_line(char *line)
{
    char *sp = strchr(line, ' ');
    char *cmd = line;
    if (sp)
        *sp++ = 0;

    if (!strcmp(cmd, "QUIT"))
        return 1;

    if (!strcmp(cmd, "READ")) {
        if (*sp == 0)
            return 0;
        char *mime = sp;
        sp = strchr(mime, ' ');
        if (!sp)
            return 0;
        *sp++ = 0;
        size_t max_bytes = strtoul(sp, NULL, 10);
        if (max_bytes < 1 || max_bytes > 64 * 1024 * 1024)
            max_bytes = 8 * 1024 * 1024;
        cmd_read(mime, max_bytes);
        return 0;
    }

    if (!strcmp(cmd, "WRITE")) {
        if (*sp == 0)
            return 0;
        char *mime = sp;
        sp = strchr(mime, ' ');
        if (!sp)
            return 0;
        *sp++ = 0;
        size_t data_len = 0;
        unsigned char *data = b64decode(sp, &data_len);
        if (!data) {
            fprintf(stdout, "WRITEFAIL b64\n");
            fflush(stdout);
            return 0;
        }
        do_write(mime, data, data_len);
        free(data);
        fprintf(stdout, "WRITEOK\n");
        fflush(stdout);
        return 0;
    }

    return 0;
}

int main(void)
{
    disp = wl_display_connect(NULL);
    if (!disp) {
        fprintf(stderr,
                "mavens-clipwatch: cannot connect to Wayland display "
                "(is WAYLAND_DISPLAY set?)\n");
        return 1;
    }
    line_buf = malloc(64 * 1024 * 1024);
    if (!line_buf)
        return 1;

    reg = wl_display_get_registry(disp);
    wl_registry_add_listener(reg, &registry_listener, NULL);
    wl_display_dispatch(disp);
    wl_display_roundtrip(disp);
    wl_display_flush(disp);
    fprintf(stdout, "READY\n");
    fflush(stdout);

    for (;;) {
        int wlfd = wl_display_get_fd(disp);
        struct pollfd pf[2] = {
            [0] = { wlfd, POLLIN, 0 },
            [1] = { 0, POLLIN, 0 },
        };
        int r = poll(pf, 2, 100);
        if (r < 0 && errno == EINTR)
            continue;

        if (pf[0].revents & POLLIN) {
            if (wl_display_dispatch(disp) < 0)
                break;
        }
        if (wl_display_get_error(disp) != 0) {
            fputs("DEAD\n", stdout);
            fflush(stdout);
            break;
        }
        if (pf[1].revents & POLLIN) {
            if (!fgets(line_buf, 16 * 1024 * 1024 + 1, stdin))
                break;
            size_t n = strlen(line_buf);
            if (n && line_buf[n - 1] == '\n')
                line_buf[n - 1] = 0;
            if (process_line(line_buf))
                break;
        }
    }

    wl_display_disconnect(disp);
    return 0;
}
