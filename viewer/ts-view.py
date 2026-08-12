#!/usr/bin/env python3
"""ts-view - a small read-only web viewer for your own task-spooler queue.

Turn it on, forward the port, look at your jobs and their logs:

    python3 viewer/ts-view.py
    ssh -L 8577:127.0.0.1:8577 user@machine     # then open http://localhost:8577

Everything it shows is a *snapshot at request time*. Nothing streams; the page
re-fetches when you press Refresh or on the auto-refresh interval.

Where the data comes from
-------------------------
The primary source is the ts server's own state snapshot, not the `ts` client.
Since the persistence feature (state.c) the server rewrites
`~/.local/state/ts/state-<socket>-<hash>.json` after every queue mutation, and
that file carries strictly more than `ts -M json` does: labels, enqueue/start/
end timestamps, pid, slots, dependencies, and the *untruncated* output path.
It also survives the server exiting, so the queue stays viewable while nothing
is running.

We deliberately do not exec `ts` to render a page. On this branch any `ts`
invocation auto-spawns a server (ensure_server_up(), server_start.c), and a
viewer must not start one as a side effect of a page load. Server liveness is
probed with a bare AF_UNIX connect(), which cannot spawn anything, and
`ts -M json` is only consulted behind the opt-in --live-fallback flag.

This runs as *you*, for *your* queue only. That is why it carries none of the
uid/symlink hardening a root-run multi-user dashboard would need: every path it
opens came out of a file only you can write. The checks that remain guard
against hangs and memory blowups, not against a privilege boundary.
"""

import argparse
import errno
import glob
import gzip
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# The ts server caps its own state file at 64 MiB (state.c); no point reading
# further than it is willing to write.
STATE_FILE_CAP = 64 << 20

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}

GZIP_MAGIC = b"\x1f\x8b"


# --------------------------------------------------------------------------
# Locating this user's queue files
# --------------------------------------------------------------------------

def djb2(s):
    """Mirror hash_string() in state.c exactly.

    C `unsigned int` arithmetic, so the mask is not optional: without it
    Python's bignums produce a different digest and the filename will not
    match the one the server wrote.
    """
    h = 5381
    for b in s.encode("utf-8", "surrogateescape"):
        h = (h * 33 + b) & 0xFFFFFFFF
    return h


def default_socket_path(tmpdir=None):
    """Mirror create_socket_path() in server_start.c."""
    env = os.environ.get("TS_SOCKET")
    if env:
        return env
    if tmpdir is None:
        tmpdir = os.environ.get("TMPDIR") or "/tmp"
    return os.path.join(tmpdir, "socket-ts.%d" % os.getuid())


def state_dir():
    """Mirror the directory choice in state_init(), state.c."""
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg and xdg.startswith("/"):
        return os.path.join(xdg, "ts")
    home = os.environ.get("HOME") or os.path.expanduser("~")
    return os.path.join(home, ".local", "state", "ts")


class Discovery(object):
    """Which files this viewer reads, and how we ended up choosing them."""

    def __init__(self, socket_path, state_file, history_file, notes):
        self.socket_path = socket_path
        self.state_file = state_file
        self.history_file = history_file
        self.notes = notes

    def socket_state(self, timeout=0.5):
        """alive / stale / missing, without ever spawning a server.

        A bare connect()+close is all we need: the server accepts, sees EOF and
        drops the connection. No request is sent.
        """
        if not self.socket_path:
            return "missing"
        try:
            st = os.stat(self.socket_path)
        except OSError:
            return "missing"
        if not stat.S_ISSOCK(st.st_mode):
            return "stale"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            s.connect(self.socket_path)
            return "alive"
        except OSError:
            return "stale"
        finally:
            s.close()


def discover(args):
    """Resolve the socket, state and history paths for this user's queue."""
    notes = []
    sock = args.socket or default_socket_path(args.tmpdir)
    d = state_dir()
    h = djb2(sock)
    base = os.path.basename(sock)

    def pick(kind, explicit, env_name, ext):
        if explicit:
            return os.path.abspath(explicit)
        env = os.environ.get(env_name)
        if env:  # set-but-empty means "disabled" to the server; treat it as unset
            return os.path.abspath(env)
        guess = os.path.join(d, "%s-%s-%08x.%s" % (kind, base, h, ext))
        if os.path.exists(guess):
            return guess
        # The socket may have moved since the server wrote its files. If the
        # directory holds exactly one candidate it is unambiguous; otherwise
        # make the user say which.
        found = sorted(glob.glob(os.path.join(d, "%s-*.%s" % (kind, ext))))
        if len(found) == 1:
            notes.append("%s not found at the expected path; using the only "
                         "%s file in %s" % (kind, kind, d))
            return found[0]
        if len(found) > 1:
            notes.append("several %s files in %s (%s) - pass --%s-file to pick "
                         "one" % (kind, d, ", ".join(os.path.basename(f) for f in found),
                                  kind))
        return guess  # report the expected path even though it is absent

    return Discovery(sock,
                     pick("state", args.state_file, "TS_STATE_FILE", "json"),
                     pick("history", args.history_file, "TS_HISTORY_FILE", "jsonl"),
                     notes)


# --------------------------------------------------------------------------
# Reading files
# --------------------------------------------------------------------------

class FileRejected(Exception):
    pass


def open_regular(path):
    """Open a file for reading, refusing anything that is not a regular file.

    O_NONBLOCK matters: without it, opening a FIFO blocks forever and wedges
    the handler thread. With it we get an fd back immediately and can reject
    it on the *fd* (not on a racy pre-open stat).
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileRejected("not a regular file")
    except Exception:
        os.close(fd)
        raise
    # Clear O_NONBLOCK again so reads behave normally (it is a no-op for
    # regular files, but the fd may outlive this function).
    return os.fdopen(fd, "rb"), st


def read_capped(path, cap):
    f, st = open_regular(path)
    with f:
        if st.st_size > cap:
            raise FileRejected("file too large (%d bytes)" % st.st_size)
        return f.read(cap)


# --------------------------------------------------------------------------
# Job normalization
# --------------------------------------------------------------------------

def _ts_or_none(v):
    """The server writes 0 for timestamps that never happened."""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return None
    return v if v else None


def normalize_job(raw):
    """Normalize one job_to_json() object (jobs.c) into the shape the UI eats.

    The renames are load-bearing, not cosmetic:
      - result.*_ms -> *_sec. The C field names say milliseconds but the values
        are seconds - list.c feeds real_ms straight into an s/m/h/d scale.
      - died_by_signal / skipped are C ints; the UI wants booleans.
      - a 0 timestamp becomes null so the UI renders an em dash, not 1970.
    """
    if not isinstance(raw, dict):
        raise ValueError("job is not an object")
    job = {
        "id": int(raw.get("id", -1)),
        "state": str(raw.get("state", "")),
        "command": str(raw.get("command", "")),
        "enqueue_time": _ts_or_none(raw.get("enqueue_time")),
        "start_time": _ts_or_none(raw.get("start_time")),
        "end_time": _ts_or_none(raw.get("end_time")),
    }
    for key in ("label", "output"):
        if raw.get(key):
            job[key] = str(raw[key])
    for key in ("pid", "num_slots", "num_gpus"):
        if raw.get(key):
            job[key] = int(raw[key])
    v = raw.get("depend_on")
    if isinstance(v, list) and v:
        job["depend_on"] = [int(x) for x in v]
    # A job that has not started yet carries gpu_ids filled with -1 unless the
    # user pinned them explicitly with `ts -g` (jobs.c: the array is memset to
    # -1 at submit time and only filled in when the job actually starts).
    # Those placeholders are not GPU ids and must never be shown or joined on.
    v = raw.get("gpu_ids")
    if isinstance(v, list):
        real = [int(x) for x in v if int(x) >= 0]
        if real:
            job["gpu_ids"] = real
    job["store_output"] = bool(raw.get("store_output", 0))
    # 0 means "the user named the GPUs"; 1 means "give me any N free ones".
    job["wait_free_gpus"] = bool(raw.get("wait_free_gpus", 1))

    r = raw.get("result")
    if isinstance(r, dict):
        job["result"] = {
            "errorlevel": int(r.get("errorlevel", 0)),
            "died_by_signal": bool(r.get("died_by_signal", 0)),
            "signal": int(r.get("signal", 0)),
            "real_sec": float(r.get("real_ms", 0.0)),
            "user_sec": float(r.get("user_ms", 0.0)),
            "system_sec": float(r.get("system_ms", 0.0)),
            "skipped": bool(r.get("skipped", 0)),
        }
    return job


def parse_state_file(data):
    """Parse a state-*.json snapshot: {"version":1,"last_jobid":N,"jobs":[...]}."""
    raw = json.loads(data.decode("utf-8", "replace"))
    if not isinstance(raw, dict):
        raise ValueError("bad state json: not an object")
    version = raw.get("version")
    if version != 1:
        raise ValueError("unsupported state version %r" % (version,))
    jobs = []
    for item in raw.get("jobs") or []:
        try:
            jobs.append(normalize_job(item))
        except (ValueError, TypeError):
            continue  # one malformed job must not blank the whole page
    return jobs


def parse_live_list(data):
    """Parse `ts -M json` output.

    Its schema is unrelated to the state file's (add_job_to_json_array in
    jobs.c): capitalized keys, no label, no timestamps, and Time_ms is in
    seconds despite the name.
    """
    raw = json.loads(data.decode("utf-8", "replace"))
    jobs = []
    for r in raw or []:
        job = {
            "id": int(r.get("ID", -1)),
            "state": str(r.get("State", "")),
            "command": str(r.get("Command", "")),
            "enqueue_time": None, "start_time": None, "end_time": None,
            "store_output": bool(r.get("Output")),
        }
        if r.get("Output"):
            job["output"] = str(r["Output"])
        if r.get("GPUs"):
            job["num_gpus"] = int(r["GPUs"])
        if r.get("E-Level") is not None:
            job["result"] = {
                "errorlevel": int(r["E-Level"]),
                "died_by_signal": False, "signal": 0,
                "real_sec": float(r.get("Time_ms") or 0.0),
                "user_sec": 0.0, "system_sec": 0.0, "skipped": False,
            }
        jobs.append(job)
    return jobs


# Sorting by state means the job lifecycle order, not alphabetical.
STATE_ORDER = {"running": 0, "allocating": 1, "queued": 2, "holding_client": 3,
               "finished": 4, "skipped": 5}


def sort_jobs(jobs, key, descending):
    """Sort in place by 'id' or 'state'; any other key leaves the order alone."""
    if key == "id":
        jobs.sort(key=lambda j: j["id"], reverse=descending)
    elif key == "state":
        # Within one state, newest first regardless of direction.
        jobs.sort(key=lambda j: (STATE_ORDER.get(j["state"], 9), -j["id"]),
                  reverse=descending)
    return jobs


def count_states(jobs):
    c = {"queued": 0, "allocating": 0, "running": 0, "finished": 0, "skipped": 0}
    for j in jobs:
        st = j.get("state")
        if st == "holding_client":
            c["queued"] += 1  # a client blocked waiting for room; closest bucket
        elif st in c:
            c[st] += 1
    return c


# --------------------------------------------------------------------------
# GPUs
# --------------------------------------------------------------------------

SMI_QUERY = "index,name,memory.used,memory.total,utilization.gpu"


def _int_or(s, default=-1):
    try:
        return int(s)
    except ValueError:
        return default


def parse_smi_csv(out):
    """Parse `nvidia-smi --format=csv,noheader,nounits` output.

    Tolerates junk lines and "[N/A]" fields, which become -1 (the UI shows
    those as "n/a" rather than pretending the GPU is idle).
    """
    gpus = []
    for line in out.strip().splitlines():
        f = line.split(",")
        if len(f) < 5:
            continue
        idx = _int_or(f[0].strip(), None)
        if idx is None:
            continue
        gpus.append({
            "index": idx,
            "name": f[1].strip(),
            "mem_used_mb": _int_or(f[2].strip()),
            "mem_total_mb": _int_or(f[3].strip()),
            "util_pct": _int_or(f[4].strip()),
            "jobs": [],
        })
    return gpus


def attach_jobs(gpus, jobs):
    """Join each GPU with the queue sitting on it, and return the rest.

    A running job's gpu_ids are definite. A job that has not started only has
    ids if the user pinned them with `ts -g`; one that asked for "any N free
    GPUs" cannot be attributed to a device yet, so it goes in the returned
    waiting list instead of being guessed onto a card.

    A job whose ids match no reported GPU also lands in the waiting list, with
    its ids kept. That happens for real - a GPU hidden by TS_VISIBLE_DEVICES,
    or one that fell off the bus - and dropping it would make a job that exists
    disappear from this view entirely.
    """
    by_index = {g["index"]: g for g in gpus}
    waiting = []
    for j in jobs:
        if not j.get("num_gpus"):
            continue
        if j["state"] not in ("running", "queued", "allocating", "holding_client"):
            continue
        ids = j.get("gpu_ids") or []
        matched = False
        for i in ids:
            g = by_index.get(i)
            if g is not None:
                matched = True
                g["jobs"].append({"job_id": j["id"], "state": j["state"],
                                  "label": j.get("label", ""),
                                  "command": j["command"],
                                  "pinned": not j.get("wait_free_gpus", True)})
        if not matched:
            w = {"job_id": j["id"], "num_gpus": j["num_gpus"],
                 "label": j.get("label", ""), "command": j["command"],
                 "state": j["state"]}
            if ids:
                w["gpu_ids"] = ids
            waiting.append(w)
    # Running first, then by id, so what is executing is at the top of a card.
    for g in gpus:
        g["jobs"].sort(key=lambda x: (x["state"] != "running", x["job_id"]))
    waiting.sort(key=lambda x: x["job_id"])
    return waiting


def parse_ts_g(text):
    """Parse `ts -g` output.

        ID   GPU-IDs
        304  3
        349  2 5

    A header line, then one line per job: `%-4i %s` with the ids
    space-separated (print_gpu in list.c). Only RUNNING jobs appear at all -
    s_list_gpu walks `state == RUNNING && num_gpus` (jobs.c).
    """
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) < 2 or not f[0].isdigit():
            continue  # the header, and anything unexpected
        ids = [int(x) for x in f[1:] if x.lstrip("-").isdigit() and int(x) >= 0]
        if ids:
            out[int(f[0])] = ids
    return out


def apply_live_gpu_map(jobs, live):
    """Overlay `ts -g` onto the jobs read from the state file.

    Both come from the same `p->gpu_ids` in the server, so they normally
    agree and this is a no-op. It is worth doing anyway: the snapshot can be
    stale or turned off entirely (state.c disables snapshots on write errors)
    while the server itself is perfectly healthy, and then `ts -g` is the only
    place the mapping still exists.

    The live server wins on conflict. Returns (filled, corrected, late) counts
    for the caller to report rather than hide.
    """
    filled, corrected, late = 0, 0, []
    for j in jobs:
        ids = live.get(j["id"])
        if ids is None:
            continue
        if j["state"] != "running":
            # ts -g only lists running jobs, so the snapshot is behind.
            late.append(j["id"])
        have = j.get("gpu_ids") or []
        if not have:
            j["gpu_ids"] = ids
            filled += 1
        elif sorted(have) != sorted(ids):
            j["gpu_ids"] = ids
            corrected += 1
    return filled, corrected, late


def query_gpus(smi_path, jobs, timeout, live=None, job_source="state"):
    """Snapshot every GPU and the ts jobs sitting on it. Read-only.

    `live` is an optional {job_id: [gpu_ids]} map from `ts -g`.
    `job_source` is where `jobs` came from, so the label we report is true:
    in live mode there is no state file to have cross-checked against, and
    `ts -g` is then the only source of GPU ids there is.
    """
    base = "state file" if job_source == "state" else "ts -M json"
    rep = {"available": False, "gpus": [], "waiting": [], "note": "",
           "source": base, "stale_note": ""}
    if live is not None:
        filled, corrected, late = apply_live_gpu_map(jobs, live)
        rep["source"] = base + " + ts -g"
        bits = []
        if filled:
            bits.append("%d job(s) had no GPU ids in the snapshot; `ts -g` "
                        "supplied them" % filled)
        if corrected:
            bits.append("%d job(s) disagreed with the snapshot; the running "
                        "server won" % corrected)
        if late:
            bits.append("job(s) %s are running per `ts -g` but the snapshot "
                        "has not caught up"
                        % ", ".join(str(i) for i in sorted(late)))
        rep["stale_note"] = "; ".join(bits)
    if not smi_path:
        rep["note"] = "nvidia-smi was not found on this machine."
        rep["waiting"] = attach_jobs([], jobs)
        return rep
    try:
        p = subprocess.run([smi_path, "--query-gpu=" + SMI_QUERY,
                            "--format=csv,noheader,nounits"],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        rep["note"] = "nvidia-smi timed out."
        rep["waiting"] = attach_jobs([], jobs)
        return rep
    except OSError as e:
        rep["note"] = "cannot run nvidia-smi: %s" % e
        rep["waiting"] = attach_jobs([], jobs)
        return rep
    if p.returncode != 0:
        rep["note"] = ("nvidia-smi failed: %s"
                       % (p.stderr.decode("utf-8", "replace").strip()
                          or "exit %d" % p.returncode))
        rep["waiting"] = attach_jobs([], jobs)
        return rep

    rep["gpus"] = parse_smi_csv(p.stdout.decode("utf-8", "replace"))
    rep["available"] = bool(rep["gpus"])
    rep["waiting"] = attach_jobs(rep["gpus"], jobs)
    if not rep["available"]:
        rep["note"] = "nvidia-smi reported no GPUs."
    return rep


# --------------------------------------------------------------------------
# Output snapshots
# --------------------------------------------------------------------------

def looks_binary(b):
    """Is this sample mostly non-text?

    It has to tolerate the occasional control byte, because ts writes the
    command line plus a NUL as the first line of every output file
    (execute.c). The absolute floor matters: in a short log ("id -u\\n\\0
    1001\\n") that one header NUL is already 8% of the bytes.
    """
    b = b[:8192]
    if not b:
        return False
    bad = 0
    for c in b:
        if c in (0x09, 0x0A, 0x0D):
            continue
        if c < 0x20 or c == 0x7F:
            bad += 1
    return bad > 4 and bad * 100 > len(b) * 5


def _tail_of_reader(r, n, cap):
    """Stream r to EOF (or cap bytes) keeping only the last n bytes.

    Returns (bytes, truncated, capped). `capped` means we stopped early, so
    what we are holding is the *start* of the stream rather than its tail -
    the caller has to say so, because silently showing the head of a log under
    a "tail" label is worse than showing nothing.
    """
    buf = bytearray()
    truncated = False
    read = 0
    while read < cap:
        chunk = r.read(min(64 * 1024, cap - read))
        if not chunk:
            return bytes(buf), truncated, False
        read += len(chunk)
        buf += chunk
        if len(buf) > n:
            del buf[:len(buf) - n]
            truncated = True
    return bytes(buf), truncated, bool(r.read(1))


def output_snapshot(path, tail_bytes, decomp_cap):
    """The tail of a job's output file, as of right now."""
    snap = {"path": path, "exists": False, "size": 0, "gzip": False,
            "binary": False, "truncated": False, "read_from_offset": 0,
            "mtime": 0, "content": ""}
    try:
        f, st = open_regular(path)
    except FileRejected as e:
        snap["note"] = "file rejected: %s" % e
        return snap
    except OSError as e:
        if e.errno == errno.ENOENT:
            snap["note"] = "output file does not exist (yet)"
        else:
            snap["note"] = "cannot open: %s" % e.strerror
        return snap

    with f:
        snap["exists"] = True
        snap["size"] = st.st_size
        snap["mtime"] = int(st.st_mtime)

        head = f.read(2)
        if head == GZIP_MAGIC:
            snap["gzip"] = True
            f.seek(0)
            try:
                with gzip.GzipFile(fileobj=f) as zf:
                    tail, trunc, capped = _tail_of_reader(zf, tail_bytes,
                                                          decomp_cap)
            except (OSError, EOFError) as e:
                snap["note"] = "gzip read failed: %s" % e
                return snap
            snap["truncated"] = trunc or capped
            snap["note"] = (
                "gzip file; stopped after %d MB of decompressed data - this is "
                "the START of the log, not its tail (raise --decomp-max-mb)"
                % (decomp_cap >> 20) if capped
                else "gzip file; showing decompressed tail")
        else:
            off = 0
            if st.st_size > tail_bytes:
                off = st.st_size - tail_bytes
                snap["truncated"] = True
            f.seek(off)
            snap["read_from_offset"] = off
            tail = f.read(tail_bytes + 1)

    if looks_binary(tail):
        snap["binary"] = True
        snap["note"] = "binary content; use download"
        return snap
    snap["content"] = tail.replace(b"\x00", b"").decode("utf-8", "replace")
    return snap


def stream_path(job, stream):
    """stdout is the job's output file; stderr is that name + '.e' (ts -E)."""
    out = job.get("output")
    if not out:
        return None
    return out + ".e" if stream == "stderr" else out


def no_output_reason(job):
    """Why a job has no output path - the two cases are not the same thing.

    A queued job has store_output set but no filename yet: the server only
    mkstemp()s the log when the job starts (execute.c), which is why the
    plain listing prints "(file)" rather than a path for QUEUED jobs.
    """
    if not job.get("store_output"):
        return "this job does not store output (-n)"
    if job.get("state") in ("queued", "allocating", "holding_client"):
        return "no output yet - the log file is created when the job starts"
    return "the output filename is not recorded for this job"


# --------------------------------------------------------------------------
# History
# --------------------------------------------------------------------------

def read_history(path, cap):
    """Read the tail of the append-only history JSONL, newest job first.

    Every line is one job_to_json() object (jobs.c). A malformed line is
    skipped rather than failing the request - the file is appended to live and
    the last line may be a partial write.
    """
    try:
        f, st = open_regular(path)
    except (OSError, FileRejected):
        return [], False
    with f:
        off = 0
        truncated = False
        if st.st_size > cap:
            off = st.st_size - cap
            truncated = True
            f.seek(off)
        data = f.read(cap)
    if off:
        nl = data.find(b"\n")  # drop the partial line we started mid-way into
        data = data[nl + 1:] if nl >= 0 else b""
    jobs = []
    for line in data.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            jobs.append(normalize_job(json.loads(line.decode("utf-8", "replace"))))
        except (ValueError, TypeError):
            continue
    jobs.reverse()
    return jobs, truncated


def job_failed(j):
    r = j.get("result")
    if not r:
        return False
    return bool(r["errorlevel"]) or r["died_by_signal"]


def filter_history(jobs, q, state, errorlevel):
    out = jobs
    if q:
        needle = q.lower()
        out = [j for j in out
               if needle in j["command"].lower()
               or needle in j.get("label", "").lower()]
    if state:
        out = [j for j in out if j["state"] == state]
    if errorlevel == "nonzero":
        out = [j for j in out if job_failed(j)]
    return out


def history_stats(jobs):
    skipped = sum(1 for j in jobs
                  if j["state"] == "skipped" or (j.get("result") or {}).get("skipped"))
    failed = sum(1 for j in jobs if job_failed(j))
    times = [j["result"]["real_sec"] for j in jobs if j.get("result")]
    total = sum(times)
    return {
        "count": len(jobs),
        "ok": len(jobs) - failed - skipped,
        "failed": failed,
        "skipped": skipped,
        "total_real_sec": total,
        "avg_real_sec": (total / len(times)) if times else 0.0,
    }


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def loopback_host(hostport):
    """DNS-rebinding guard: only accept requests addressed to localhost.

    A page on any origin can make the browser send a request to
    127.0.0.1:8577; what it cannot do is set the Host header to something we
    accept while pointing its own name at us.
    """
    host = hostport or ""
    if host.startswith("["):  # [::1]:8577
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host in ("localhost", "127.0.0.1", "::1")


class ViewerError(Exception):
    def __init__(self, status, code, msg, detail=""):
        Exception.__init__(self, msg)
        self.status = status
        self.code = code
        self.msg = msg
        self.detail = detail


ROUTES = [
    ("meta", re.compile(r"^/api/meta$")),
    ("jobs", re.compile(r"^/api/jobs$")),
    ("gpus", re.compile(r"^/api/gpus$")),
    ("history", re.compile(r"^/api/history$")),
    ("download", re.compile(r"^/api/jobs/(\d+)/output/download$")),
    ("output", re.compile(r"^/api/jobs/(\d+)/output$")),
]


class Handler(BaseHTTPRequestHandler):
    server_version = "ts-view"
    protocol_version = "HTTP/1.1"

    # -- plumbing ----------------------------------------------------------

    def log_message(self, fmt, *a):
        if self.server.cfg.verbose:
            BaseHTTPRequestHandler.log_message(self, fmt, *a)

    def _send(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, status, code, msg, detail=""):
        self._json(status, {"error": msg, "code": code, "detail": detail})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not loopback_host(self.headers.get("Host")):
            self._error(403, "forbidden", "bad Host header")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path in STATIC_FILES:
                self.serve_static(path)
                return
            if path == "/favicon.ico":
                self._send(404, b"", "text/plain")
                return
            for name, rx in ROUTES:
                m = rx.match(path)
                if m:
                    getattr(self, "api_" + name)(query, *m.groups())
                    return
            self._error(404, "not_found", "no such endpoint", path)
        except ViewerError as e:
            self._error(e.status, e.code, e.msg, e.detail)
        except Exception as e:  # never leak a traceback to the browser
            self.log_error("%s %s: %r", self.command, self.path, e)
            self._error(500, "internal", "internal error", str(e))

    def serve_static(self, path):
        name, ctype = STATIC_FILES[path]
        try:
            with open(os.path.join(STATIC_DIR, name), "rb") as f:
                body = f.read()
        except OSError as e:
            self._error(500, "internal", "cannot read %s" % name, str(e))
            return
        self._send(200, body, ctype)

    # -- data --------------------------------------------------------------

    def _run_ts(self, args, timeout):
        """Run the ts client against this queue, or return None.

        Every caller is gated on a live socket probe, which is what makes this
        safe: ensure_server_up() only forks a server when it cannot connect,
        so if we have just connected there is nothing left for it to start.
        A page load can never bring a queue into existence.
        """
        cfg = self.server.cfg
        env = dict(os.environ, TS_SOCKET=self.server.disc.socket_path)
        try:
            p = subprocess.run([cfg.ts_bin] + args, env=env,
                               stdin=subprocess.DEVNULL, capture_output=True,
                               timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            return None
        if p.returncode != 0:
            return None
        return p.stdout.decode("utf-8", "replace")

    def _live_gpu_map(self):
        """{job_id: [gpu_ids]} from `ts -g`, or None if we must not/cannot ask."""
        cfg = self.server.cfg
        if cfg.gpu_source == "state":
            return None
        if self.server.disc.socket_state(cfg.probe_timeout) != "alive":
            return None
        out = self._run_ts(["-g"], cfg.exec_timeout)
        # A CPU-only ts has no -g at all; that is a None, not an empty queue.
        return None if out is None else parse_ts_g(out)

    def _load(self):
        """Current jobs plus how we got them. Never spawns a ts server."""
        cfg = self.server.cfg
        disc = self.server.disc
        notes = list(disc.notes)
        try:
            return parse_state_file(read_capped(disc.state_file,
                                                STATE_FILE_CAP)), "state", notes
        except OSError as e:
            reason = ("no state file at %s" % disc.state_file
                      if e.errno == errno.ENOENT else
                      "cannot read %s: %s" % (disc.state_file, e.strerror))
        except (FileRejected, ValueError) as e:
            reason = "cannot parse %s: %s" % (disc.state_file, e)

        if not cfg.live_fallback:
            raise ViewerError(503, "no_state", reason,
                              "Start a job to create the state file, or pass "
                              "--state-file, or --live-fallback to query the "
                              "running server with `ts -M json` instead.")
        if disc.socket_state(cfg.probe_timeout) != "alive":
            raise ViewerError(503, "no_state", reason,
                              "No server is listening on %s either, so there is "
                              "nothing to fall back to. (The viewer will not "
                              "start one.)" % disc.socket_path)
        notes.append(reason)
        out = self._run_ts(["-M", "json"], cfg.exec_timeout)
        if out is None:
            raise ViewerError(503, "no_state", reason,
                              "the `ts -M json` fallback failed too")
        try:
            return parse_live_list(out.encode("utf-8")), "live", notes
        except ValueError as e:
            raise ViewerError(503, "no_state", reason,
                              "could not parse `ts -M json`: %s" % e)

    def _find_job(self, jobid):
        for j in self._load()[0]:
            if j["id"] == jobid:
                return j
        raise ViewerError(404, "not_found", "no job %d in this queue" % jobid)

    # -- endpoints ---------------------------------------------------------

    def api_meta(self, query):
        disc = self.server.disc
        self._json(200, {
            "readonly": True,
            "user": self.server.cfg.user,
            "socket": disc.socket_path,
            "socket_state": disc.socket_state(self.server.cfg.probe_timeout),
            "state_file": disc.state_file,
            "history_file": disc.history_file,
            "notes": disc.notes,
        })

    def api_jobs(self, query):
        disc = self.server.disc
        jobs, source, notes = self._load()
        self._json(200, {
            "queue": {
                "user": self.server.cfg.user,
                "socket": disc.socket_path,
                "socket_state": disc.socket_state(self.server.cfg.probe_timeout),
                "state_file": disc.state_file,
            },
            "jobs": jobs,
            "counts": count_states(jobs),
            "source": source,
            "notes": notes,
        })

    def api_gpus(self, query):
        cfg = self.server.cfg
        try:
            jobs, job_source, _ = self._load()
        except ViewerError:
            jobs, job_source = [], "none"  # no jobs: still show the hardware
        self._json(200, query_gpus(cfg.nvidia_smi, jobs, cfg.exec_timeout,
                                   self._live_gpu_map(), job_source))

    def api_output(self, query, jobid):
        cfg = self.server.cfg
        job = self._find_job(int(jobid))
        stream = "stderr" if _one(query, "stream") == "stderr" else "stdout"
        path = stream_path(job, stream)
        if not path:
            self._json(200, {"path": "", "exists": False, "size": 0,
                             "gzip": False, "binary": False, "truncated": False,
                             "read_from_offset": 0, "mtime": 0, "content": "",
                             "note": no_output_reason(job)})
            return
        tail_kb = _int(query, "tail_kb", cfg.tail_kb, 1, 16384)
        self._json(200, output_snapshot(path, tail_kb * 1024,
                                        cfg.decomp_max_mb << 20))

    def api_download(self, query, jobid):
        cfg = self.server.cfg
        job = self._find_job(int(jobid))
        stream = "stderr" if _one(query, "stream") == "stderr" else "stdout"
        path = stream_path(job, stream)
        if not path:
            raise ViewerError(404, "no_output", "nothing to download",
                              no_output_reason(job))
        try:
            f, st = open_regular(path)
        except FileRejected as e:
            raise ViewerError(400, "bad_file", "output file rejected", str(e))
        except OSError as e:
            raise ViewerError(404, "no_output", "cannot open output file", e.strerror)
        with f:
            cap = cfg.download_max_mb << 20
            if st.st_size > cap:
                raise ViewerError(413, "too_large",
                                  "output is %d bytes, over the %d MB download cap"
                                  % (st.st_size, cfg.download_max_mb),
                                  "raise --download-max-mb to fetch it")
            name = os.path.basename(path) or "output"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(st.st_size))
            self.send_header("Content-Disposition",
                             'attachment; filename="%s"' % name.replace('"', ""))
            self.end_headers()
            if self.command == "HEAD":
                return
            sent = 0
            while sent < st.st_size:
                chunk = f.read(min(256 * 1024, st.st_size - sent))
                if not chunk:
                    # The file shrank under us; pad so the body matches the
                    # Content-Length we already promised.
                    self.wfile.write(b"\0" * (st.st_size - sent))
                    return
                self.wfile.write(chunk)
                sent += len(chunk)

    def api_history(self, query):
        cfg = self.server.cfg
        jobs, truncated = read_history(self.server.disc.history_file,
                                       cfg.history_max_mb << 20)
        jobs = filter_history(jobs, _one(query, "q"), _one(query, "state"),
                              _one(query, "errorlevel"))
        stats = history_stats(jobs)
        # Sort the whole filtered set before paging: sorting a page would
        # reorder a window of the history and look like the whole thing.
        sort_jobs(jobs, _one(query, "sort"), _one(query, "dir") == "desc")
        limit = _int(query, "limit", 100, 1, 1000)
        cursor = _int(query, "cursor", 0, 0, 1 << 30)
        page = jobs[cursor:cursor + limit]
        nxt = cursor + limit
        self._json(200, {
            "jobs": page,
            "next_cursor": str(nxt) if nxt < len(jobs) else "",
            "stats": stats,
            "truncated_scan": truncated,
        })


def _one(query, key, default=""):
    v = query.get(key)
    return v[0] if v else default


def _int(query, key, default, lo, hi):
    try:
        n = int(_one(query, key))
    except ValueError:
        return default
    return max(lo, min(hi, n))


class Viewer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, cfg, disc):
        self.cfg = cfg
        self.disc = disc
        ThreadingHTTPServer.__init__(self, addr, Handler)


# --------------------------------------------------------------------------

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="ts-view",
        description="Read-only web viewer for your own task-spooler queue.")
    p.add_argument("--listen", default="127.0.0.1",
                   help="address to bind (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=8577,
                   help="port to bind (default: 8577)")
    p.add_argument("--allow-nonlocal", action="store_true",
                   help="permit binding a non-loopback address (see README)")
    p.add_argument("--socket", help="ts socket path (default: $TS_SOCKET, "
                                    "else $TMPDIR/socket-ts.<uid>)")
    p.add_argument("--tmpdir", help="where socket-ts.<uid> lives (default: $TMPDIR or /tmp)")
    p.add_argument("--state-file", help="state-*.json to read (default: derived "
                                        "from the socket path)")
    p.add_argument("--history-file", help="history-*.jsonl to read")
    p.add_argument("--tail-kb", type=int, default=64,
                   help="default output tail size in KB (default: 64)")
    p.add_argument("--history-max-mb", type=int, default=32,
                   help="how much of the history file one request may scan (default: 32)")
    p.add_argument("--decomp-max-mb", type=int, default=256,
                   help="cap on decompressed bytes from a gzip output file (default: 256)")
    p.add_argument("--download-max-mb", type=int, default=512,
                   help="cap on output downloads (default: 512)")
    p.add_argument("--gpu-source", choices=("auto", "state"), default="auto",
                   help="where GPU assignments come from: 'auto' cross-checks the "
                        "state file against `ts -g` when a server is listening, "
                        "'state' never runs ts (default: auto)")
    p.add_argument("--live-fallback", action="store_true",
                   help="if the state file is unreadable, fall back to `ts -M json` "
                        "(only when a server is already listening; off by default)")
    p.add_argument("--ts-bin", default="ts", help="ts binary for --live-fallback")
    p.add_argument("--nvidia-smi", default=None,
                   help="path to nvidia-smi for the GPUs tab (default: found on "
                        "PATH; pass an empty string to disable)")
    p.add_argument("--exec-timeout", type=float, default=5.0,
                   help="timeout for nvidia-smi and --live-fallback calls "
                        "(default: 5s)")
    p.add_argument("--probe-timeout", type=float, default=0.5,
                   help="socket liveness probe timeout (default: 0.5s)")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="log every request")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.listen not in ("127.0.0.1", "localhost", "::1") and not args.allow_nonlocal:
        sys.stderr.write(
            "ts-view: refusing to bind %s. This server has no authentication, "
            "and it serves your command lines and job output to anyone who can "
            "reach the port. Use SSH port forwarding:\n"
            "    ssh -L %d:127.0.0.1:%d user@machine\n"
            "Pass --allow-nonlocal if you really mean it.\n"
            % (args.listen, args.port, args.port))
        return 2

    try:
        args.user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        args.user = str(os.getuid())

    if args.nvidia_smi is None:
        args.nvidia_smi = shutil.which("nvidia-smi") or ""
    elif args.nvidia_smi:
        args.nvidia_smi = shutil.which(args.nvidia_smi) or args.nvidia_smi

    disc = discover(args)
    httpd = Viewer((args.listen, args.port), args, disc)

    shown = "[%s]" % args.listen if ":" in args.listen else args.listen
    print("ts-view  http://%s:%d/" % (shown, args.port))
    print("  socket:  %s (%s)" % (disc.socket_path, disc.socket_state(args.probe_timeout)))
    print("  state:   %s%s" % (disc.state_file,
                               "" if os.path.exists(disc.state_file) else "  [missing]"))
    print("  history: %s%s" % (disc.history_file,
                               "" if os.path.exists(disc.history_file) else "  [missing]"))
    print("  gpus:    %s%s" % (args.nvidia_smi or "(nvidia-smi not found)",
                               "" if args.gpu_source == "state"
                               else ", cross-checked with `ts -g` when the "
                                    "server is up"))
    for n in disc.notes:
        print("  note:    %s" % n)
    sys.stdout.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
