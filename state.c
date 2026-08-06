/*
    Task Spooler - a task queue system for the unix user

    Please find the license in the provided COPYING file.

    Persistence of the job list across server restarts. The server keeps its
    queues in RAM only, so a crash or a reboot used to erase the job history
    and the jobid -> output file mapping, making old logs unfindable. This
    file maintains two on-disk artifacts:

      - a JSON snapshot of the whole job list, rewritten atomically after
        every queue mutation and loaded back at server startup;
      - an append-only JSONL history, one line per finished job, never
        trimmed (the in-memory finished list is capped by TS_MAXFINISHED).

    jobs.c owns the (de)serialization since it owns the queue statics; this
    file only decides where the files live and reads/writes them safely.
    Nothing here may call error(): a persistence problem must never take the
    server down, so every failure path warns and disables the feature.
*/
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>
#include <errno.h>
#include <sys/stat.h>
#include <sys/types.h>

#include "main.h"

static char *state_path = 0; /* NULL: snapshots disabled */
static char *state_tmp_path = 0;
static char *state_dir = 0; /* kept for fsyncing the rename */
static char *history_path = 0; /* NULL: history disabled */
static int state_dirty = 0;

static unsigned int hash_string(const char *s) {
    /* djb2 */
    unsigned int h = 5381;
    while (*s)
        h = h * 33 + (unsigned char) *s++;
    return h;
}

/* mkdir -p, best effort: errors surface later as an open() failure */
static void make_dirs(const char *path) {
    char *copy = strdup(path);
    char *sep;

    if (copy == 0)
        return;

    for (sep = copy + 1; *sep != '\0'; ++sep) {
        if (*sep != '/')
            continue;
        *sep = '\0';
        mkdir(copy, 0700);
        *sep = '/';
    }
    mkdir(copy, 0700);
    free(copy);
}

/* The server chdirs into the socket directory right after state_init(), so
 * a relative path from the environment must be pinned to the original cwd. */
static char *absolutize(const char *p) {
    char *cwd;
    char *res;

    if (p[0] == '/')
        return strdup(p);

    cwd = getcwd(0, 0);
    if (cwd == 0)
        return strdup(p);

    res = malloc(strlen(cwd) + strlen(p) + 2);
    if (res != 0)
        sprintf(res, "%s/%s", cwd, p);
    free(cwd);
    return res;
}

static char *dirname_dup(const char *p) {
    const char *slash = strrchr(p, '/');
    char *d;

    if (slash == 0 || slash == p)
        return strdup("/");

    d = malloc(slash - p + 1);
    if (d != 0) {
        memcpy(d, p, slash - p);
        d[slash - p] = '\0';
    }
    return d;
}

void state_init(const char *socket_path) {
    /* Set but empty means "disabled"; unset means "use the default". */
    const char *sf = getenv("TS_STATE_FILE");
    const char *hf = getenv("TS_HISTORY_FILE");

    if (sf != 0 && sf[0] != '\0')
        state_path = absolutize(sf);
    if (hf != 0 && hf[0] != '\0')
        history_path = absolutize(hf);

    if (sf == 0 || hf == 0) {
        /* Default directory: $XDG_STATE_HOME/ts, else ~/.local/state/ts.
         * Never /tmp - that is wiped on boot, which is exactly the event
         * these files have to survive. */
        const char *xdg = getenv("XDG_STATE_HOME");
        const char *home = getenv("HOME");
        const char *base;
        char *dir = 0;
        unsigned int h = hash_string(socket_path);

        if (xdg != 0 && xdg[0] == '/') {
            dir = malloc(strlen(xdg) + sizeof "/ts");
            if (dir != 0)
                sprintf(dir, "%s/ts", xdg);
        } else if (home != 0 && home[0] == '/') {
            dir = malloc(strlen(home) + sizeof "/.local/state/ts");
            if (dir != 0)
                sprintf(dir, "%s/.local/state/ts", home);
        }

        if (dir == 0) {
            if (sf == 0 && hf == 0)
                warning("Job state will not be persisted: neither "
                        "XDG_STATE_HOME nor HOME is usable, and no "
                        "TS_STATE_FILE was given.");
        } else {
            /* Distinct sockets (TS_SOCKET) are distinct queues and must
             * never share a state file, so key it by the socket path. */
            base = strrchr(socket_path, '/');
            base = base ? base + 1 : socket_path;
            make_dirs(dir);

            if (sf == 0) {
                state_path = malloc(strlen(dir) + strlen(base) + 32);
                if (state_path != 0)
                    sprintf(state_path, "%s/state-%s-%08x.json", dir, base, h);
            }
            if (hf == 0) {
                history_path = malloc(strlen(dir) + strlen(base) + 32);
                if (history_path != 0)
                    sprintf(history_path, "%s/history-%s-%08x.jsonl", dir,
                            base, h);
            }
            free(dir);
        }
    }

    if (state_path != 0) {
        state_tmp_path = malloc(strlen(state_path) + sizeof ".tmp");
        if (state_tmp_path == 0) {
            free(state_path);
            state_path = 0;
            return;
        }
        sprintf(state_tmp_path, "%s.tmp", state_path);
        state_dir = dirname_dup(state_path);
    }
}

static void disable_snapshots(const char *why) {
    warning("Job state snapshots disabled: %s (%s)", why,
            state_path ? state_path : "?");
    free(state_path);
    free(state_tmp_path);
    free(state_dir);
    state_path = 0;
    state_tmp_path = 0;
    state_dir = 0;
}

void state_mark_dirty() {
    state_dirty = 1;
}

static int write_all(int fd, const char *data, size_t len) {
    while (len > 0) {
        ssize_t res = write(fd, data, len);
        if (res == -1) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        data += res;
        len -= res;
    }
    return 0;
}

void state_save_if_dirty() {
    char *text;
    int fd;

    if (state_dirty == 0 || state_path == 0)
        return;
    /* Cleared even if this attempt fails: the next mutation re-marks it, and
     * a persistent failure disables the feature below anyway. */
    state_dirty = 0;

    text = jobs_state_to_string();
    if (text == 0)
        return; /* already warned */

    fd = open(state_tmp_path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd == -1) {
        free(text);
        disable_snapshots("cannot create the temporary file");
        return;
    }
    if (write_all(fd, text, strlen(text)) == -1) {
        close(fd);
        unlink(state_tmp_path);
        free(text);
        disable_snapshots("write failed");
        return;
    }
    free(text);
    fsync(fd);
    if (close(fd) == -1 || rename(state_tmp_path, state_path) == -1) {
        unlink(state_tmp_path);
        disable_snapshots("cannot move the snapshot into place");
        return;
    }
    /* Best effort: make the rename itself survive a power cut. */
    if (state_dir != 0) {
        int dfd = open(state_dir, O_RDONLY);
        if (dfd != -1) {
            fsync(dfd);
            close(dfd);
        }
    }
}

void state_load() {
    int fd;
    struct stat st;
    char *buf;
    off_t off = 0;

    if (state_path == 0)
        return;

    fd = open(state_path, O_RDONLY);
    if (fd == -1)
        return; /* usually ENOENT: first run, or after a clean `ts -K` */

    if (fstat(fd, &st) == -1 || st.st_size <= 0 ||
        st.st_size > 64 * 1024 * 1024) {
        if (st.st_size > 0)
            warning("State file %s has an unreasonable size; ignoring it",
                    state_path);
        close(fd);
        return;
    }

    buf = malloc(st.st_size + 1);
    if (buf == 0) {
        close(fd);
        return;
    }
    while (off < st.st_size) {
        ssize_t got = read(fd, buf + off, st.st_size - off);
        if (got == -1 && errno == EINTR)
            continue;
        if (got <= 0)
            break;
        off += got;
    }
    close(fd);
    buf[off] = '\0';

    jobs_state_from_string(buf);
    free(buf);
}

/* A clean `ts -K` keeps its historical meaning: the queue is gone. Only a
 * crash, SIGKILL or the reboot's SIGTERM leave the snapshot behind. */
void state_discard() {
    if (state_path != 0)
        unlink(state_path);
}

void history_append(const struct Job *p) {
    char *line;
    int fd;

    if (history_path == 0)
        return;

    line = job_to_history_line(p);
    if (line == 0)
        return;

    fd = open(history_path, O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd == -1) {
        free(line);
        warning("Job history disabled: cannot open %s", history_path);
        free(history_path);
        history_path = 0;
        return;
    }
    if (write_all(fd, line, strlen(line)) == 0)
        fsync(fd);
    close(fd);
    free(line);
}
