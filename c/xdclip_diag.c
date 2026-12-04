/* mavens-xclip — persistent X11/XWayland clipboard owner.
 *
 * The X11 selection protocol is push-free: a background client sees every
 * copy as "the selection owner changed" and can read the new value in
 * process. This helper therefore:
 *
 *   1. watches XGetSelectionOwner(CLIPBOARD);
 *   2. when another client owns it, reads text + image in process via
 *      XConvertSelection on a private window;
 *   3. takes the selection back (XSetSelectionOwner) so the value PERSISTS
 *      (Windows-style) and the helper answers paste requests for it.
 *
 * Protocol (line-based over stdin/stdout):
 *
 *   helper -> daemon:
 *     READY
 *     NEW <mime> <b64>          a copy was captured and re-owned
 *     DEAD                       fatal (display closed); exiting
 *
 *   daemon -> helper:
 *     SET <mime> <b64>          store + take ownership (write-back)
 *     QUIT
 *
 * Build:
 *   gcc -O2 -Wall -o mavens-xclip mavens-xclip.c $(pkg-config --cflags --libs x11)
 */
#define _GNU_SOURCE
#include <X11/Xlib.h>
#include <X11/Xatom.h>
#include <X11/Xutil.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define MAX_DATA (4 * 1024 * 1024)
/* No event-mask bits select selection events: SelectionRequest and
   SelectionClear are delivered automatically to the selection-owner
   window, and SelectionNotify replies are addressed to the window we
   pass to XConvertSelection. This XWayland server even rejects the
   input-extension bits 24-27, so we select none of them. */

/* ------------------------------------------------------------------ */
/* base64 (identical, tested implementation from mavens-clipwatch)      */
/* ------------------------------------------------------------------ */

static const char B64_CHARS[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

static char *b64encode(const unsigned char *in, size_t n)
{
    char *out = malloc(4 * ((n + 2) / 3) + 1);
    if (!out)
        return NULL;
    size_t o = 0;
    size_t i = 0;
    while (i + 3 <= n) {
        unsigned v = ((unsigned)in[i] << 16) | ((unsigned)in[i + 1] << 8) |
                     (unsigned)in[i + 2];
        out[o++] = B64_CHARS[(v >> 18) & 0x3F];
        out[o++] = B64_CHARS[(v >> 12) & 0x3F];
        out[o++] = B64_CHARS[(v >> 6) & 0x3F];
        out[o++] = B64_CHARS[v & 0x3F];
        i += 3;
    }
    if (i < n) {
        unsigned v = ((unsigned)in[i] << 16) |
                     (i + 1 < n ? ((unsigned)in[i + 1] << 8) : 0);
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
    ['6'] = 58, ['7'] = 59, ['8'] = 60, ['9'] = 61, ['+'] = 62, ['/'] = 63,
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
            continue;
        acc = (acc << 6) | (unsigned)c;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out[o++] = (acc >> bits) & 0xFF;
            acc &= (1u << bits) - 1u;
        }
    }
    *out_n = o;
    return out;
}

/* ------------------------------------------------------------------ */
/* state                                                               */
/* ------------------------------------------------------------------ */

static Display *dpy;
static int screen;
static Window owner_win; /* we own the selection on this window */
static Window req_win;   /* conversions are targeted at this window */
static Atom atom_clipboard;
static Atom atom_targets;
static Atom atom_utf8, atom_text, atom_string, atom_compound, atom_png;
static Atom atom_png_name; /* "PNG" atom, distinct from "image/png" */

static char *stored_text = NULL;
static size_t stored_text_len = 0;
static unsigned char *stored_img = NULL;
static size_t stored_img_len = 0;

/* ------------------------------------------------------------------ */
/* selection ownership / answering paste requests                       */
/* ------------------------------------------------------------------ */

static void take_ownership(void)
{
    XSetSelectionOwner(dpy, atom_clipboard, owner_win, CurrentTime);
    XSync(dpy, False);
}

/* Send the selection reply to a requesting client (standard dance). */
static void send_reply(Window requestor, Atom target, Time time,
                       Atom property)
{
    XEvent ev;
    memset(&ev, 0, sizeof(ev));
    ev.type = SelectionNotify;
    ev.xselection.time = time;
    ev.xselection.requestor = requestor;
    ev.xselection.selection = atom_clipboard;
    ev.xselection.target = target;
    ev.xselection.property = property;
    XSendEvent(dpy, requestor, False, 0, &ev);
}

static void answer_selection_request(XSelectionRequestEvent *rq)
{
    Atom target = rq->target;
    Window req = rq->requestor;

    if (target == atom_targets) {
        Atom list[9];
        int n = 0;
        list[n++] = atom_png;
        if (stored_text_len || !stored_img_len) {
            list[n++] = atom_utf8;
            list[n++] = atom_text;
            list[n++] = atom_string;
            list[n++] = atom_compound;
        }
        XChangeProperty(dpy, req, rq->property, XA_ATOM, 32,
                        PropModeReplace, (unsigned char *)list, n);
        send_reply(req, target, rq->time, rq->property);
        return;
    }

    Atom write_prop = rq->property;
    if (write_prop == None) {
        /* let the requester pick a property name */
        write_prop = XInternAtom(dpy,
                                 "MAVENS_XCLIP_REPLY_"
                                 "49351763",
                                 True);
    }

    if (target == atom_png || target == atom_png_name) {
        if (stored_img) {
            XChangeProperty(dpy, req, write_prop, XA_STRING, 8,
                           PropModeReplace, stored_img,
                           (int)stored_img_len);
            send_reply(req, target, rq->time, write_prop);
        } else {
            send_reply(req, target, rq->time, None);
        }
        return;
    }
    if (target == atom_utf8 || target == atom_text ||
        target == atom_string || target == atom_compound) {
        if (stored_text) {
            XChangeProperty(dpy, req, write_prop, XA_STRING, 8,
                           PropModeReplace,
                           (unsigned char *)stored_text,
                           (int)stored_text_len);
            send_reply(req, target, rq->time, write_prop);
        } else {
            send_reply(req, target, rq->time, None);
        }
        return;
    }
    send_reply(req, target, rq->time, None);
}

/* ------------------------------------------------------------------ */
/* reading from a new owner                                            */
/* ------------------------------------------------------------------ */

static int pending_text = 0;
static int pending_img = 0;

static void start_reads(void)
{
    pending_text = 1;
    pending_img = 1;
    XConvertSelection(dpy, req_win, atom_clipboard, atom_utf8, req_win,
                      CurrentTime);
    XConvertSelection(dpy, req_win, atom_clipboard, atom_png, req_win,
                      CurrentTime);
    XSync(dpy, False);
}

static void on_selection_event(XSelectionEvent *sel)
{
    if (sel->requestor != req_win)
        return;

    if (sel->target == atom_utf8 && pending_text) {
        pending_text = 0;
        if (sel->property != None) {
            Atom type;
            int format;
            unsigned char *data = NULL;
            unsigned long nitems = 0, bytes_after = 0;
            XGetWindowProperty(dpy, sel->requestor, sel->property, 0,
                               MAX_DATA, False, atom_utf8, &type, &format,
                               &nitems, &bytes_after, &data);
            if (data && nitems > 0) {
                free(stored_text);
                stored_text = malloc(nitems + 1);
                if (stored_text) {
                    memcpy(stored_text, data, nitems);
                    stored_text[nitems] = 0;
                    stored_text_len = nitems;
                }
            }
            free(data);
        }
    } else if ((sel->target == atom_png || sel->target == atom_png_name) &&
               pending_img) {
        pending_img = 0;
        if (sel->property != None) {
            Atom type;
            int format;
            unsigned char *data = NULL;
            unsigned long nitems = 0, bytes_after = 0;
            XGetWindowProperty(dpy, sel->requestor, sel->property, 0,
                               MAX_DATA, False, atom_png, &type, &format,
                               &nitems, &bytes_after, &data);
            if (data && nitems > 0) {
                free(stored_img);
                stored_img = malloc(nitems);
                if (stored_img) {
                    memcpy(stored_img, data, nitems);
                    stored_img_len = nitems;
                }
            }
            free(data);
        }
    }

    if (!pending_text && !pending_img) {
        /* both conversions answered — emit what actually arrived */
        int anything = 0;
        if (stored_text_len) {
            char *b = b64encode((unsigned char *)stored_text,
                                stored_text_len);
            if (b) {
                fprintf(stdout, "NEW text/plain;charset=utf-8 %s\n", b);
                free(b);
                anything = 1;
            }
        }
        if (stored_img_len) {
            char *b = b64encode(stored_img, stored_img_len);
            if (b) {
                fprintf(stdout, "NEW image/png %s\n", b);
                free(b);
                anything = 1;
            }
        }
        fflush(stdout);
        /* Hold the value so it PERSISTS (X11 selections die with their
           owner; we become the owner now). */
        if (anything)
            take_ownership();
    }
}

static void on_selection_clear(XSelectionClearEvent *ev)
{
    /* We just lost the selection: someone else copied new data.
       Read it back in process and re-own it. */
    (void)ev;
    start_reads();
}

/* ------------------------------------------------------------------ */
/* stdin commands                                                      */
/* ------------------------------------------------------------------ */

static int cmd_set(const char *line)
{
    char buf[4096];
    if (strlen(line) > sizeof(buf) - 1)
        return 0;
    strcpy(buf, line);
    char *sp = strchr(buf, ' ');
    if (!sp)
        return 0;
    *sp++ = 0;
    char *mime = sp;
    sp = strchr(mime, ' ');
    if (!sp)
        return 0;
    *sp++ = 0;
    size_t len = 0;
    unsigned char *data = b64decode(sp, &len);
    if (!data)
        return 0;
    if (strcmp(mime, "image/png") == 0) {
        free(stored_img);
        stored_img = data;
        stored_img_len = len;
    } else {
        free(stored_text);
        stored_text = malloc(len + 1);
        if (stored_text) {
            memcpy(stored_text, data, len);
            stored_text[len] = 0;
            stored_text_len = len;
        }
        free(data);
    }
    take_ownership();
    fprintf(stdout, "OK\n");
    fflush(stdout);
    return 1;
}

/* ------------------------------------------------------------------ */
/* main loop                                                             */
/* ------------------------------------------------------------------ */

int main(void)
{
    dpy = XOpenDisplay(NULL);
    if (!dpy) {
        fprintf(stderr,
                "mavens-xclip: cannot open X display (DISPLAY set? "
                "XAUTHORITY?); capture degrades to panel-open only\n");
        return 1;
    }
    screen = DefaultScreen(dpy);
    atom_clipboard = XInternAtom(dpy, "CLIPBOARD", False);
    atom_targets = XInternAtom(dpy, "TARGETS", False);
    atom_utf8 = XInternAtom(dpy, "UTF8_STRING", False);
    atom_text = XInternAtom(dpy, "TEXT", False);
    atom_string = XInternAtom(dpy, "STRING", False);
    atom_compound = XInternAtom(dpy, "COMPOUND_TEXT", False);
    atom_png = XInternAtom(dpy, "image/png", False);
    atom_png_name = XInternAtom(dpy, "PNG", False);

    owner_win = XCreateWindow(dpy, RootWindow(dpy, screen), 0, 0, 1, 1, 0,
                              CopyFromParent, InputOutput,
                              DefaultVisual(dpy, screen), 0, NULL);
    /* As the selection owner this window receives SelectionRequest and
       SelectionClear with no event-mask selection. */
    XSelectInput(dpy, owner_win, StructureNotifyMask);
    req_win = XCreateWindow(dpy, RootWindow(dpy, screen), 0, 0, 1, 1, 0,
                            CopyFromParent, InputOutput,
                            DefaultVisual(dpy, screen), 0, NULL);
    /* SelectionNotify replies for our XConvertSelection conversions are
       addressed to this event window regardless of its event mask. */
    XSelectInput(dpy, req_win, 0);
    /* Both windows stay unmapped: selection ownership and conversion
       work on withdrawn windows, so nothing is ever visible. */
    XSync(dpy, False);

    take_ownership();
    fprintf(stdout, "READY\n");
    fflush(stdout);

    char *line = malloc(8 * 1024 * 1024);
    int xfd = ConnectionNumber(dpy);

    for (;;) {
        struct pollfd pf[2] = {
            [0] = { xfd, POLLIN, 0 },
            [1] = { 0, POLLIN, 0 },
        };
        int r = poll(pf, 2, 200);
        if (r < 0 && errno == EINTR)
            continue;

        if (pf[0].revents & POLLNVAL)
            break;
        if (pf[0].revents & POLLIN) {
            XEvent xev;
            while (XPending(dpy)) {
                XNextEvent(dpy, &xev);
                {
                    const char *name = "?";
                    switch (xev.type) {
                        case SelectionNotify: name = "SelectionNotify"; break;
                        case SelectionRequest: name = "SelectionRequest"; break;
                        case SelectionClear: name = "SelectionClear"; break;
                    }
                    fprintf(stderr, "[ev] %s\n", name);
                    fflush(stderr);
                }
                if (xev.type == SelectionNotify) {
                    on_selection_event(&xev.xselection);
                } else if (xev.type == SelectionRequest) {
                    answer_selection_request(&xev.xselectionrequest);
                } else if (xev.type == SelectionClear) {
                    on_selection_clear(&xev.xselectionclear);
                }
            }
        }

        if (pf[1].revents & POLLIN) {
            if (!fgets(line, 8 * 1024 * 1024, stdin))
                break;
            size_t n = strlen(line);
            if (n && line[n - 1] == '\n')
                line[n - 1] = 0;
            if (!strcmp(line, "QUIT"))
                break;
            cmd_set(line);
        }
    }

    free(stored_text);
    free(stored_img);
    free(line);
    XCloseDisplay(dpy);
    return 0;
}
