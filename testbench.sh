#!/bin/bash

# Some simple tasks
./ts -K
./ts ls
./ts -n ls > /dev/null
./ts -f ls
./ts -nf ls > /dev/null
./ts ls
./ts cat
./ts -w

LINES=`./ts -l | grep finished | wc -l`
if [ $LINES -ne 5 ]; then
  echo "Error in simple tasks."
  exit 1
fi
if command -v jq > /dev/null
then
  LINES_JSON=`./ts -M json | jq '. | length'`
  if [ $LINES_JSON -ne 5 ]; then
    echo "Error in exporting JSON from simple tasks."
    exit 1
  fi
fi

./ts -K

# Check errorlevel 1
./ts -f ls
if [ $? -ne 0 ]; then
  echo "Error in errorlevel 1."
  exit 1
fi
# Check errorlevel 2
./ts -f patata
if [ $? -eq 0 ]; then
  echo "Error in errorlevel 2."
  exit 1
fi
# Check errorlevel 3
./ts patata
if [ $? -ne 0 ]; then
  echo "Error in errorlevel 3."
  exit 1
fi
# Check errorlevel 4
./ts ls
./ts -w
if [ $? -ne 0 ]; then
  echo "Error in errorlevel 4."
  exit 1
fi
# Check errorlevel 5
./ts patata
./ts -w
if [ $? -eq 0 ]; then
  echo "Error in errorlevel 5."
  exit 1
fi
./ts -K

# Check urgency
./ts sleep 1
./ts ls
./ts patata
./ts -w
if [ $? -eq 0 ]; then
  echo "Error in urgency 1."
  exit 1
fi

./ts sleep 1
./ts ls
./ts patata
./ts -u
./ts -w
if [ $? -ne 0 ]; then
  echo "Error in urgency 2."
  exit 1
fi

./ts -K
./ts sleep 1
./ts ls
./ts patata
./ts -u 2
./ts -w
if [ $? -ne 0 ]; then
  echo "Error in urgency 3."
  exit 1
fi

# Test remove job
./ts -K
./ts sleep 1 &&
./ts ls 1 &&
./ts ls 2 &&
./ts -r 1 &&
./ts -r &&
./ts sleep 1 &&
./ts -n ls > /dev/null &&
./ts -n ls 2 > /dev/null &&
./ts -r &&
./ts -w
if [ $? -ne 0 ]; then
  echo "Error in remove job."
  exit 1
fi

./ts -K

# Test not adding the job to finished.
./ts ls
./ts -w
LINES=`./ts -l | grep finished | wc -l`
if [ $LINES -ne 1 ]; then
  echo "Error in not adding the job to finished."
  exit 1
fi

./ts -nf ls > /dev/null
LINES=`./ts -l | grep finished | wc -l`
if [ $LINES -ne 1 ]; then
  echo "Error in not adding the job to finished."
  exit 1
fi

./ts -K

# Test clearing the finished jobs
./ts ls
./ts ls
./ts ls
./ts -nf ls > /dev/null
./ts -C

LINES=`./ts -l | wc -l`
if [ $LINES -ne 1 ]; then
  echo "Error clearing the finished jobs."
  exit 1
fi

./ts -K

# Test clearing the finished jobs
# We start the daemon
./ts > /dev/null
J1=`./ts sleep 1`
J2=`./ts sleep 2`
J3=`./ts sleep 3`
./ts -U $J2-$J3

if [ $? -ne 0 ]; then
  echo "Error clearing the finished jobs."
  exit 1
fi

./ts -K

# --- Regression tests for previously fixed crashes ------------------------

# A dead server is not directly visible: the next ts silently unlinks the stale
# socket and forks a fresh one. We detect it instead by leaving a job in the
# finished list, which only survives if the server itself survived.

# Cancelling a job that never ran used to kill the server: job_finished()
# started with `if (busy_slots <= 0) error(...)`, and error() is exit(-1).
# A job asking for more slots than the maximum stays QUEUED forever while
# busy_slots is still 0, so killing its client hit exactly that.
./ts -K
./ts -S 1
./ts ls > /dev/null
./ts -w
./ts -f -N 4 sleep 60 &
CLIENT=$!
sleep 1
kill $CLIENT 2> /dev/null
wait $CLIENT 2> /dev/null
sleep 1
LINES=`./ts -l | grep finished | wc -l`
if [ $LINES -lt 1 ]; then
  echo "Error: the server died after cancelling a queued job."
  exit 1
fi

./ts -K

# -E sized the stderr file name buffer with sizeof(char*) == 8 rather than the
# path length, so any realistic output path overflowed it.
JOBID=`./ts -E sh -c 'echo to_stdout; echo to_stderr >&2'`
./ts -w $JOBID
if [ $? -ne 0 ]; then
  echo "Error in -E: the job did not finish cleanly."
  exit 1
fi
OUTFILE=`./ts -o $JOBID`
# The output file opens with a line recording the command, and that line quotes
# the markers we are looking for, so skip it before inspecting the real output.
# grep -a because that header is terminated by a NUL byte.
if ! tail -n +2 "$OUTFILE" | grep -aq to_stdout; then
  echo "Error in -E: stdout was not captured."
  exit 1
fi
if tail -n +2 "$OUTFILE" | grep -aq to_stderr; then
  echo "Error in -E: stderr was not split out of the main output."
  exit 1
fi
if ! grep -aq to_stderr "$OUTFILE.e"; then
  echo "Error in -E: stderr was not written to the .e file."
  exit 1
fi

./ts -K

# -z -E additionally asserted that dup2() returns 0, which it never does.
JOBID=`./ts -z -E sh -c 'echo to_stdout; echo to_stderr >&2'`
./ts -w $JOBID
if [ $? -ne 0 ]; then
  echo "Error in -z -E: the job did not finish cleanly."
  exit 1
fi

./ts -K

# GPU builds only: a job still waiting for GPUs has its gpu_ids filled with -1,
# and job_finished() released them unconditionally, writing to used_gpus[-1].
# Skipped on CPU builds and on hosts without a usable GPU.
if ./ts --get_gpu_free_perc > /dev/null 2>&1; then
  ./ts -S 1
  ./ts ls > /dev/null
  ./ts -w
  ./ts -G 99 -f sleep 60 &
  CLIENT=$!
  sleep 1
  kill $CLIENT 2> /dev/null
  wait $CLIENT 2> /dev/null
  sleep 1
  LINES=`./ts -l | grep finished | wc -l`
  if [ $LINES -lt 1 ]; then
    echo "Error: the server died after cancelling a job waiting for GPUs."
    exit 1
  fi
  ./ts -K
fi

# A client that announces a payload and then disconnects without sending it
# used to spin recv_bytes() forever. The server is single threaded, so that
# froze the whole queue with no way out but killing it.
SRCDIR=`dirname "$0"`
TRUNC_C=/tmp/ts_trunc_$$.c
TRUNC_BIN=/tmp/ts_trunc_$$
cat > "$TRUNC_C" <<'TRUNC_EOF'
#include <sys/socket.h>
#include <sys/un.h>
#include <string.h>
#include <stdio.h>
#include <unistd.h>
#include "main.h"
int main(int argc, char **argv) {
    int s;
    struct sockaddr_un addr;
    struct Msg m;
    if (argc < 2) return 2;
    s = socket(AF_UNIX, SOCK_STREAM, 0);
    addr.sun_family = AF_UNIX;
    strcpy(addr.sun_path, argv[1]);
    if (connect(s, (struct sockaddr *) &addr, sizeof(addr)) == -1) return 1;
    memset(&m, 0, sizeof(m));
    m.type = NEWJOB;
    m.u.newjob.command_size = 4096;   /* promised ... */
    m.u.newjob.store_output = 1;
    m.u.newjob.should_keep_finished = 1;
    m.u.newjob.wait_enqueuing = 1;
    m.u.newjob.num_slots = 1;
    m.u.newjob.wait_free_gpus = 1;
    if (send(s, &m, sizeof(m), 0) != (ssize_t) sizeof(m)) return 1;
    close(s);                         /* ... never delivered */
    return 0;
}
TRUNC_EOF
if ${CC:-cc} -std=c11 -D_XOPEN_SOURCE=500 -I"$SRCDIR" "$TRUNC_C" -o "$TRUNC_BIN" 2>/dev/null; then
  ./ts -K
  ./ts ls > /dev/null
  ./ts -w
  SOCK=${TS_SOCKET:-${TMPDIR:-/tmp}/socket-ts.`id -u`}
  "$TRUNC_BIN" "$SOCK"
  sleep 2
  # Two distinct failures to tell apart: a hang (ts blocks until the timeout),
  # and a death (ts silently forks a fresh server, so it answers but the
  # finished list from before is gone).
  if ! timeout 10 ./ts -l > /tmp/ts_l_$$.out 2>&1; then
    echo "Error: the server hung after a truncated message."
    rm -f /tmp/ts_l_$$.out
    exit 1
  fi
  if [ `grep -c finished /tmp/ts_l_$$.out` -lt 1 ]; then
    echo "Error: the server died after a truncated message (queue lost)."
    rm -f /tmp/ts_l_$$.out
    exit 1
  fi
  rm -f /tmp/ts_l_$$.out
  ./ts -K
else
  echo "  (skipping truncated-message test: helper did not build)"
fi
rm -f "$TRUNC_C" "$TRUNC_BIN"

# GPU builds only: when NVML cannot be queried at all, jobs that need no GPU
# must still run. An empty TS_VISIBLE_DEVICES makes getGpuList() return NULL,
# which used to make the scheduler skip every job in the queue.
if ./ts --get_gpu_free_perc > /dev/null 2>&1; then
  ./ts -K
  TS_VISIBLE_DEVICES=""
  export TS_VISIBLE_DEVICES
  ./ts ls > /dev/null
  if ! timeout 20 ./ts -w > /dev/null 2>&1; then
    echo "Error: a CPU-only job did not run while NVML was unavailable."
    unset TS_VISIBLE_DEVICES
    exit 1
  fi
  unset TS_VISIBLE_DEVICES
  ./ts -K
fi

echo "All tests passed."
