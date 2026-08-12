# ts-view

A small read-only web page for **your own** task-spooler queue: see the job
list, open a job, read its log. Turn it on when you want it, forward the port,
look, turn it off.

```sh
python3 viewer/ts-view.py
ssh -L 8577:127.0.0.1:8577 user@machine     # then open http://localhost:8577
```

Python 3 standard library only — nothing to install, no build step, no
dependencies in the page either.

Everything it shows is a **snapshot at request time**. Nothing streams; the
page re-fetches when you press Refresh or on the auto-refresh interval you pick
in the top bar.

## What it shows

**Jobs** — everything in the queue right now: state, label, command, when it
was enqueued, runtime, GPU ids. Click a row (or link straight to
`#/jobs/<id>`) to open the drawer: full command, exit code and signal, real and
CPU time, pid, slots, dependencies, output path, and the tail of the log with a
stdout/stderr switch, a size selector and a download link.

**GPUs** — a card per device with utilization and memory from `nvidia-smi`,
and the ts queue sitting on it: what is running there now, and what is pinned
behind it. See below for what "pinned" means and what cannot be shown.

**History** — the permanent JSONL history of every finished job, newest first,
with a text filter over command and label, a state filter, a failed-only
toggle, and summary stats.

### What the GPUs tab can and cannot tell you

A job's GPU ids are only definite once it starts. `ts` assigns devices at
launch, so a job submitted with `ts -G 2` ("give me any 2 free GPUs") carries
placeholder ids until then — literally `-1`, memset at submit time in
`jobs.c`. A job submitted with `ts -g 0,1` names its devices up front and is a
real queue on those GPUs even while it waits.

The tab reflects that split rather than papering over it:

- **On a card**: running jobs, plus jobs explicitly pinned there and waiting.
- **In "Not on any GPU yet"**: jobs that asked for a *number* of GPUs, which no
  card can honestly claim, and jobs pinned to a GPU `nvidia-smi` does not
  report — hidden by `TS_VISIBLE_DEVICES`, or fallen off the bus. Those would
  otherwise disappear from this view entirely.

Memory in use on a card with no ts job is not a bug: it belongs to another
user, a non-ts process, or a GPU `ts` cannot see. `nvidia-smi` reports every
device; `ts` only schedules onto the visible ones.

GPU ids line up because `gpu.c` stores real NVML device indices, which is what
`nvidia-smi --query-gpu=index` reports.

If a job sits in `allocating` forever, that is `ts`, not the viewer:
`getGpuList()` only counts a device as free when **more than 90% of its memory
is free**, so a card with a few GB held by anything else never becomes
allocatable to a `-G` job. Pinning with `ts -g <id>` skips that check.

### The `ts -g` cross-check

`ts -g` prints exactly the running job → GPU mapping:

```
ID   GPU-IDs
304  3
347  0
```

It reads the same `p->gpu_ids` the state file persists (`s_list_gpu` in
`jobs.c` walks `RUNNING && num_gpus`), so the two normally agree and the
overlay is a no-op. It earns its place when they *don't*: the snapshot can be
stale, or turned off entirely — `state.c` disables snapshots on a write error
— while the server itself is perfectly healthy. Then `ts -g` is the only place
the mapping still exists. On a conflict the running server wins, and the tab
says so rather than quietly resolving it.

The viewer only runs `ts` **after the unix socket answers a probe**. That is
what makes it safe: `ensure_server_up()` only forks a server when it cannot
connect, so if we just connected there is nothing left for it to start, and
loading a page can never bring a queue into existence. With no server
listening, the tab silently falls back to the state file. `--gpu-source state`
turns the cross-check off entirely.

`nvidia-smi` runs once per request to `/api/gpus`, so leaving auto-refresh on
while sitting on this tab invokes it on that interval. Point `--nvidia-smi` at
a specific binary, or pass `--nvidia-smi ''` to disable the lookup entirely
(the tab then shows only the waiting jobs).

### Sorting

The **ID** and **State** headers sort; click again to reverse. Your choice on
the Jobs tab is remembered across reloads.

Sorting by state means the *lifecycle* order — running, allocating, queued,
finished, skipped — not alphabetical, so what is happening now stays at the
top; within one state the newest job comes first. Sorting by id starts at
newest-first, since ids only ever go up.

On the History tab the sort is applied by the server (`?sort=id|state` and
`?dir=asc|desc` on `/api/history`) before paging, so a page is a window onto
the sorted whole rather than a sorted window onto one page.

## Where the data comes from

The ts server's own state snapshot, **not** the `ts` client:

```
~/.local/state/ts/state-<socket>-<hash>.json      the current queue
~/.local/state/ts/history-<socket>-<hash>.jsonl   every job that ever finished
```

Those files carry more than `ts -M json` does — labels, timestamps, pid, slots,
dependencies, and the *untruncated* output path (the plain `ts` listing shortens
it to 20 characters, and cuts the command to ~20 characters when stdout is a
pipe). They also outlive the server, so the queue stays viewable after a crash
or a reboot.

The viewer finds them the way the server names them: from `$TS_SOCKET`, else
`$TMPDIR/socket-ts.<uid>`, hashed with the same djb2 the server uses. Override
with `--socket`, `--state-file` or `--history-file`; `$TS_STATE_FILE` and
`$TS_HISTORY_FILE` are honoured too.

**It never starts a ts server.** Any `ts` invocation auto-starts one via
`ensure_server_up()`, and loading a web page must not do that. So liveness is
established first with a bare `connect()` on the unix socket — which cannot
spawn anything — and `ts` is only run *after* that probe succeeds, when there
is by definition nothing left to start. Everything the viewer needs comes from
files; `ts` is only ever a cross-check (`ts -g`, see below) or an explicit
fallback (`--live-fallback`).

### Two cases that look like breakage but are not

- **`ts -K` makes the page go blank.** A clean shutdown deliberately discards
  the snapshot — "the queue is gone" is what `-K` has always meant
  (`end_server()` in `server.c`). The state file exists to survive *crashes and
  reboots*, not an explicit kill. Kill the server process instead and the job
  list stays readable.
- **A queued job shows no log.** The server only creates the log file when the
  job starts, so a queued job has no output path yet. That is different from a
  job submitted with `-n`, and the page says which one you are looking at.

## Requirements

Python 3.8+ and a `ts` server you can reach.

The state file only exists since the persistence feature (`80d09ca`). An older
`ts` still works — add `--live-fallback` and the viewer asks the running server
directly with `ts -M json`, which every version answers. You just get less:

| | state file | `--live-fallback` (older ts) |
|---|---|---|
| job list, states, commands | yes | yes |
| **job logs** | yes | yes |
| exit code / runtime of finished jobs | yes | yes |
| GPU assignment of *running* jobs | yes | yes, via `ts -g` |
| GPU assignment of *pinned but queued* jobs | yes | no |
| labels (`ts -L`) | yes | no — `ts -M json` omits them |
| enqueue / start / end times | yes | no |
| pid, slots, dependencies, signal | yes | no |
| History tab | yes | no — nothing writes the history file |
| works while the server is down | yes | no |

So rebuilding buys labels, timestamps, history and offline viewing. If you only
want to glance at what is running and read a log, an old `ts` is enough.

## Flags

| flag | default | meaning |
|---|---|---|
| `--listen` | `127.0.0.1` | address to bind; non-loopback is refused unless `--allow-nonlocal` |
| `--port` | `8577` | port to bind |
| `--socket` | `$TS_SOCKET`, else `$TMPDIR/socket-ts.<uid>` | which queue's files to look for |
| `--tmpdir` | `$TMPDIR`, else `/tmp` | where `socket-ts.<uid>` lives |
| `--state-file` | derived from the socket path | read this snapshot instead |
| `--history-file` | derived from the socket path | read this history instead |
| `--tail-kb` | 64 | default log tail size |
| `--history-max-mb` | 32 | how much history one request may scan |
| `--decomp-max-mb` | 256 | cap on decompressed bytes from a gzipped log |
| `--download-max-mb` | 512 | cap on log downloads |
| `--gpu-source` | `auto` | `auto` cross-checks the state file against `ts -g` when a server is listening; `state` never runs ts |
| `--live-fallback` | off | fall back to `ts -M json` if the state file is unreadable (only when a server is already listening) |
| `--ts-bin` | `ts` | ts binary for `--live-fallback` |
| `--nvidia-smi` | found on `PATH` | binary for the GPUs tab; `''` disables it |
| `--exec-timeout` | 5s | timeout for `nvidia-smi` and `--live-fallback` calls |
| `--probe-timeout` | 0.5s | socket liveness probe timeout |
| `-v`, `--verbose` | off | log every request |

## Security

**The server authenticates nobody.** It binds loopback and refuses to bind
anything else without `--allow-nonlocal`, but loopback TCP carries no caller
identity: any local process that can reach the port — not just you over SSH,
but any daemon account or any foothold like `www-data` — can read every command
line and every byte of job output in your queue. Job output files are mode
0600 for a reason; this hands them out over an open port.

Reach it over SSH port forwarding rather than widening the bind address, and
turn it off when you are done.

Two things it does do: it rejects requests whose `Host` header is not
localhost, which is the realistic attack on a loopback service (a page on any
origin can make your browser send a request to `127.0.0.1:8577`; DNS rebinding
is how it reads the answer), and it serves no `POST` routes at all, so there is
nothing to CSRF.

It is **read-only by construction** — no kill, no remove, no run-next, no
slots, no job submission. Submitting from a web daemon would be actively wrong:
a ts job inherits the environment and working directory of whoever enqueued it,
so a job submitted here would run with the daemon's environment instead of your
shell's venv and cwd. Submit from your shell; watch from the browser.

## Tests

```sh
cd viewer && python3 -m unittest test_view -v
```

Stdlib `unittest` over `http.client` against temp fixtures — no ts server
needed, and it never touches your real queue.

For an end-to-end check against a live server, always use a private socket so
you cannot disturb your own jobs (there is one ts server per user, shared
across every shell):

```sh
export TS_SOCKET=/tmp/ts-view-test.socket
export TS_STATE_FILE=/tmp/ts-view-test-state.json
export TS_HISTORY_FILE=/tmp/ts-view-test-history.jsonl
ts bash -c 'for i in $(seq 12); do echo "line $i"; sleep 1; done'
ts false
ts -E bash -c 'echo out; echo err >&2'
python3 viewer/ts-view.py --port 18577
```

## Credits

The frontend is adapted from `ts-webui`, cut down to one read-only queue.
