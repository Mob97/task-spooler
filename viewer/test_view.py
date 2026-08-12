#!/usr/bin/env python3
"""Tests for ts-view. Stdlib only, no ts server needed.

    cd viewer && python3 -m unittest test_view -v
"""

import gzip
import http.client
import importlib.util
import json
import os
import shutil
import socket
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))

# The module filename has a hyphen, so it cannot be imported by name.
_spec = importlib.util.spec_from_file_location("ts_view", os.path.join(HERE, "ts-view.py"))
tv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tv)


def job(**kw):
    """A state-file job object as jobs.c job_to_json() would write it."""
    j = {"id": 1, "state": "finished", "command": "echo hi", "store_output": 1,
         "pid": 0, "should_keep_finished": 1, "num_slots": 1, "num_gpus": 0,
         "wait_free_gpus": 0, "dependency_errorlevel": 0,
         "enqueue_time": 1700000000, "start_time": 1700000001,
         "end_time": 1700000003}
    j.update(kw)
    return j


def result(**kw):
    r = {"errorlevel": 0, "died_by_signal": 0, "signal": 0,
         "user_ms": 0.1, "system_ms": 0.2, "real_ms": 2.5, "skipped": 0}
    r.update(kw)
    return r


class TestDiscovery(unittest.TestCase):
    def test_djb2_matches_a_real_state_filename(self):
        # This name was produced by the ts server itself for uid 1000.
        self.assertEqual("%08x" % tv.djb2("/tmp/socket-ts.1000"), "f2e2b020")

    def test_djb2_is_uint32(self):
        # A long string overflows 32 bits; without the mask Python's bignums
        # would give a different (and wrong) digest.
        self.assertLess(tv.djb2("/tmp/" + "x" * 200), 1 << 32)

    def test_default_socket_path_prefers_ts_socket(self):
        old = os.environ.get("TS_SOCKET")
        os.environ["TS_SOCKET"] = "/tmp/custom.socket"
        try:
            self.assertEqual(tv.default_socket_path(), "/tmp/custom.socket")
        finally:
            if old is None:
                del os.environ["TS_SOCKET"]
            else:
                os.environ["TS_SOCKET"] = old

    def test_default_socket_path_falls_back_to_tmpdir(self):
        old = os.environ.pop("TS_SOCKET", None)
        try:
            self.assertEqual(tv.default_socket_path("/var/tmp"),
                             "/var/tmp/socket-ts.%d" % os.getuid())
        finally:
            if old is not None:
                os.environ["TS_SOCKET"] = old


class TestNormalize(unittest.TestCase):
    def test_ms_fields_are_renamed_to_sec(self):
        j = tv.normalize_job(job(result=result(real_ms=12.5, user_ms=1.5,
                                               system_ms=0.25)))
        self.assertEqual(j["result"]["real_sec"], 12.5)
        self.assertEqual(j["result"]["user_sec"], 1.5)
        self.assertEqual(j["result"]["system_sec"], 0.25)
        self.assertNotIn("real_ms", j["result"])

    def test_int_flags_become_booleans(self):
        j = tv.normalize_job(job(result=result(died_by_signal=1, signal=9, skipped=1)))
        self.assertIs(j["result"]["died_by_signal"], True)
        self.assertIs(j["result"]["skipped"], True)
        self.assertEqual(j["result"]["signal"], 9)

    def test_zero_timestamps_become_null(self):
        j = tv.normalize_job(job(state="queued", start_time=0, end_time=0))
        self.assertEqual(j["enqueue_time"], 1700000000)
        self.assertIsNone(j["start_time"])
        self.assertIsNone(j["end_time"])

    def test_optional_fields_are_omitted_when_empty(self):
        j = tv.normalize_job(job())
        for key in ("label", "output", "gpu_ids", "depend_on", "result", "pid"):
            self.assertNotIn(key, j)

    def test_optional_fields_survive_when_present(self):
        j = tv.normalize_job(job(label="train", output="/tmp/ts-out.aBcDeF",
                                 gpu_ids=[0, 1], num_gpus=2, depend_on=[3, 4],
                                 pid=4242))
        self.assertEqual(j["label"], "train")
        self.assertEqual(j["output"], "/tmp/ts-out.aBcDeF")
        self.assertEqual(j["gpu_ids"], [0, 1])
        self.assertEqual(j["depend_on"], [3, 4])
        self.assertEqual(j["pid"], 4242)

    def test_state_file_version_is_checked(self):
        with self.assertRaises(ValueError):
            tv.parse_state_file(b'{"version":2,"jobs":[]}')

    def test_one_bad_job_does_not_blank_the_list(self):
        data = json.dumps({"version": 1, "last_jobid": 2,
                           "jobs": [job(id=1), "not-an-object", job(id=2)]}).encode()
        self.assertEqual([j["id"] for j in tv.parse_state_file(data)], [1, 2])

    def test_live_list_uses_the_other_schema(self):
        # ts -M json: capitalized keys, Time_ms holds seconds, no timestamps.
        jobs = tv.parse_live_list(json.dumps([
            {"ID": 7, "State": "finished", "Output": "/tmp/ts-out.x",
             "E-Level": 2, "Time_ms": 1.75, "GPUs": 0, "Command": "false"},
            {"ID": 8, "State": "queued", "Output": "", "E-Level": None,
             "Time_ms": None, "GPUs": 0, "Command": "echo"},
        ]).encode())
        self.assertEqual(jobs[0]["result"]["errorlevel"], 2)
        self.assertEqual(jobs[0]["result"]["real_sec"], 1.75)
        self.assertIsNone(jobs[0]["enqueue_time"])
        self.assertNotIn("result", jobs[1])
        self.assertNotIn("output", jobs[1])

    def test_sort_jobs_by_state_orders_by_lifecycle(self):
        jobs = [{"id": 1, "state": "finished"}, {"id": 2, "state": "queued"},
                {"id": 3, "state": "running"}, {"id": 4, "state": "skipped"},
                {"id": 5, "state": "allocating"}]
        self.assertEqual([j["id"] for j in tv.sort_jobs(jobs, "state", False)],
                         [3, 5, 2, 1, 4])

    def test_sort_jobs_by_state_keeps_newest_first_within_a_state(self):
        jobs = [{"id": 1, "state": "queued"}, {"id": 9, "state": "queued"},
                {"id": 5, "state": "queued"}]
        self.assertEqual([j["id"] for j in tv.sort_jobs(jobs, "state", False)],
                         [9, 5, 1])

    def test_sort_jobs_ignores_unknown_keys(self):
        jobs = [{"id": 3, "state": "queued"}, {"id": 1, "state": "queued"}]
        self.assertEqual([j["id"] for j in tv.sort_jobs(jobs, "command", False)],
                         [3, 1])

    def test_counts_bucket_holding_client_as_queued(self):
        c = tv.count_states([{"state": "running"}, {"state": "holding_client"},
                             {"state": "queued"}, {"state": "finished"}])
        self.assertEqual(c["running"], 1)
        self.assertEqual(c["queued"], 2)
        self.assertEqual(c["finished"], 1)


class TestGPUs(unittest.TestCase):
    SMI = ("0, NVIDIA GeForce RTX 3090, 3027, 24576, 5\n"
           "1, NVIDIA GeForce RTX 3090, 21000, 24576, 98\n")

    def test_parse_smi_csv(self):
        g = tv.parse_smi_csv(self.SMI)
        self.assertEqual(len(g), 2)
        self.assertEqual(g[0], {"index": 0, "name": "NVIDIA GeForce RTX 3090",
                                "mem_used_mb": 3027, "mem_total_mb": 24576,
                                "util_pct": 5, "jobs": []})

    def test_parse_smi_tolerates_junk_and_na(self):
        g = tv.parse_smi_csv("garbage\n\n0, GPU, [N/A], [N/A], [N/A]\nx, y, 1, 2, 3\n")
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["mem_used_mb"], -1)
        self.assertEqual(g[0]["util_pct"], -1)

    def test_running_jobs_attach_to_their_gpus(self):
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [
            tv.normalize_job(job(id=1, state="running", num_gpus=2,
                                 gpu_ids=[0, 1], command="train")),
        ])
        self.assertEqual(waiting, [])
        self.assertEqual([j["job_id"] for j in gpus[0]["jobs"]], [1])
        self.assertEqual([j["job_id"] for j in gpus[1]["jobs"]], [1])

    def test_queued_auto_alloc_job_is_waiting_not_on_a_card(self):
        # `ts -G 2` leaves gpu_ids as [-1, -1] until the job starts. Those are
        # placeholders, not GPU 0 and 1.
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [
            tv.normalize_job(job(id=2, state="queued", num_gpus=2,
                                 gpu_ids=[-1, -1], wait_free_gpus=1,
                                 command="sweep")),
        ])
        self.assertEqual([w["job_id"] for w in waiting], [2])
        self.assertEqual(gpus[0]["jobs"], [])
        self.assertEqual(gpus[1]["jobs"], [])

    def test_queued_explicitly_pinned_job_shows_on_its_gpu(self):
        # `ts -g 1` names the device up front, so it is a real queue on GPU 1.
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [
            tv.normalize_job(job(id=3, state="queued", num_gpus=1,
                                 gpu_ids=[1], wait_free_gpus=0, command="eval")),
        ])
        self.assertEqual(waiting, [])
        self.assertEqual(gpus[1]["jobs"][0]["job_id"], 3)
        self.assertTrue(gpus[1]["jobs"][0]["pinned"])

    def test_running_sorts_above_waiting_on_a_card(self):
        gpus = tv.parse_smi_csv(self.SMI)
        tv.attach_jobs(gpus, [
            tv.normalize_job(job(id=9, state="queued", num_gpus=1, gpu_ids=[0],
                                 wait_free_gpus=0, command="b")),
            tv.normalize_job(job(id=5, state="running", num_gpus=1, gpu_ids=[0],
                                 command="a")),
        ])
        self.assertEqual([(j["job_id"], j["state"]) for j in gpus[0]["jobs"]],
                         [(5, "running"), (9, "queued")])

    def test_cpu_jobs_and_finished_jobs_are_ignored(self):
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [
            tv.normalize_job(job(id=1, state="running", num_gpus=0, command="cpu")),
            tv.normalize_job(job(id=2, state="finished", num_gpus=1, gpu_ids=[0],
                                 command="done", result=result())),
        ])
        self.assertEqual(waiting, [])
        self.assertEqual(gpus[0]["jobs"], [])

    def test_gpu_id_outside_the_reported_set_is_surfaced_not_dropped(self):
        # TS_VISIBLE_DEVICES or a driver reload can leave an id with no card.
        # The job still exists, so it must not silently vanish from this view.
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [tv.normalize_job(
            job(id=1, state="running", num_gpus=1, gpu_ids=[7], command="x"))])
        self.assertEqual(gpus[0]["jobs"], [])
        self.assertEqual(gpus[1]["jobs"], [])
        self.assertEqual(waiting[0]["job_id"], 1)
        self.assertEqual(waiting[0]["gpu_ids"], [7])

    def test_partially_matching_ids_still_land_on_the_known_gpu(self):
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [tv.normalize_job(
            job(id=2, state="running", num_gpus=2, gpu_ids=[1, 7], command="x"))])
        self.assertEqual([j["job_id"] for j in gpus[1]["jobs"]], [2])
        self.assertEqual(waiting, [])

    def test_waiting_jobs_that_want_any_gpu_carry_no_ids(self):
        gpus = tv.parse_smi_csv(self.SMI)
        waiting = tv.attach_jobs(gpus, [tv.normalize_job(
            job(id=3, state="queued", num_gpus=2, gpu_ids=[-1, -1],
                wait_free_gpus=1, command="x"))])
        self.assertNotIn("gpu_ids", waiting[0])
        self.assertEqual(waiting[0]["num_gpus"], 2)

    def test_normalize_strips_placeholder_gpu_ids(self):
        self.assertNotIn("gpu_ids", tv.normalize_job(
            job(state="queued", num_gpus=2, gpu_ids=[-1, -1])))
        self.assertEqual(tv.normalize_job(
            job(state="running", num_gpus=1, gpu_ids=[3]))["gpu_ids"], [3])

    def test_missing_nvidia_smi_still_reports_waiting_jobs(self):
        rep = tv.query_gpus("", [tv.normalize_job(
            job(id=4, state="queued", num_gpus=1, gpu_ids=[-1]))], 5)
        self.assertFalse(rep["available"])
        self.assertIn("not found", rep["note"])
        self.assertEqual([w["job_id"] for w in rep["waiting"]], [4])

    def test_failing_nvidia_smi_is_reported_not_raised(self):
        rep = tv.query_gpus("/bin/false", [], 5)
        self.assertFalse(rep["available"])
        self.assertIn("failed", rep["note"])


class TestTsG(unittest.TestCase):
    # Verbatim output from a real 8-GPU queue.
    REAL = """ID   GPU-IDs
304  3
314  4
324  5
334  6
345  7
347  0
348  1
349  2
"""

    def test_parses_real_output(self):
        m = tv.parse_ts_g(self.REAL)
        self.assertEqual(m, {304: [3], 314: [4], 324: [5], 334: [6],
                             345: [7], 347: [0], 348: [1], 349: [2]})

    def test_header_is_not_a_job(self):
        self.assertNotIn("ID", tv.parse_ts_g(self.REAL))
        self.assertEqual(len(tv.parse_ts_g(self.REAL)), 8)

    def test_multi_gpu_job(self):
        self.assertEqual(tv.parse_ts_g("ID   GPU-IDs\n12  2 5 6\n"), {12: [2, 5, 6]})

    def test_wide_job_ids_still_split(self):
        # "%-4i %s" stops padding past 4 digits but always emits the space.
        self.assertEqual(tv.parse_ts_g("ID   GPU-IDs\n123456 7\n"), {123456: [7]})

    def test_empty_and_garbage(self):
        self.assertEqual(tv.parse_ts_g("ID   GPU-IDs\n"), {})
        self.assertEqual(tv.parse_ts_g(""), {})
        self.assertEqual(tv.parse_ts_g("ts: no server\n"), {})

    def test_overlay_fills_missing_ids(self):
        jobs = [tv.normalize_job(job(id=304, state="running", num_gpus=1,
                                     gpu_ids=[-1]))]
        filled, corrected, late = tv.apply_live_gpu_map(jobs, {304: [3]})
        self.assertEqual((filled, corrected, late), (1, 0, []))
        self.assertEqual(jobs[0]["gpu_ids"], [3])

    def test_overlay_corrects_a_stale_snapshot(self):
        jobs = [tv.normalize_job(job(id=304, state="running", num_gpus=1,
                                     gpu_ids=[9]))]
        filled, corrected, late = tv.apply_live_gpu_map(jobs, {304: [3]})
        self.assertEqual((filled, corrected), (0, 1))
        self.assertEqual(jobs[0]["gpu_ids"], [3])   # the live server wins

    def test_overlay_is_a_noop_when_they_agree(self):
        jobs = [tv.normalize_job(job(id=304, state="running", num_gpus=2,
                                     gpu_ids=[3, 4]))]
        # order must not matter
        self.assertEqual(tv.apply_live_gpu_map(jobs, {304: [4, 3]}), (0, 0, []))
        self.assertEqual(jobs[0]["gpu_ids"], [3, 4])

    def test_overlay_flags_a_job_the_snapshot_thinks_is_queued(self):
        jobs = [tv.normalize_job(job(id=304, state="queued", num_gpus=1,
                                     gpu_ids=[-1]))]
        _, _, late = tv.apply_live_gpu_map(jobs, {304: [3]})
        self.assertEqual(late, [304])

    def test_overlay_ignores_jobs_it_does_not_mention(self):
        jobs = [tv.normalize_job(job(id=1, state="running", num_gpus=1,
                                     gpu_ids=[0]))]
        self.assertEqual(tv.apply_live_gpu_map(jobs, {999: [7]}), (0, 0, []))
        self.assertEqual(jobs[0]["gpu_ids"], [0])

    def test_query_gpus_reports_the_source(self):
        self.assertEqual(tv.query_gpus("", [], 5)["source"], "state file")
        self.assertEqual(tv.query_gpus("", [], 5, {})["source"],
                         "state file + ts -g")

    def test_source_does_not_claim_a_state_file_in_live_mode(self):
        # Against an old ts there is no snapshot to have cross-checked, and
        # `ts -g` is the only source of GPU ids there is.
        self.assertEqual(tv.query_gpus("", [], 5, {}, "live")["source"],
                         "ts -M json + ts -g")
        self.assertEqual(tv.query_gpus("", [], 5, None, "live")["source"],
                         "ts -M json")


class TestOutput(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ts-view-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def write(self, name, data):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_a_nul_headed_short_log_is_not_binary(self):
        # ts writes the command line plus a NUL as the first line of every
        # output file (execute.c), so one NUL in a tiny file must still read
        # as text.
        self.assertFalse(tv.looks_binary(b"id -u\n\x00 1001\n"))

    def test_real_binary_is_detected(self):
        self.assertTrue(tv.looks_binary(bytes(range(32)) * 40))

    def test_empty_is_not_binary(self):
        self.assertFalse(tv.looks_binary(b""))

    def test_whole_small_file_is_returned_untruncated(self):
        p = self.write("small", b"hello\nworld\n")
        snap = tv.output_snapshot(p, 64 * 1024, 1 << 20)
        self.assertTrue(snap["exists"])
        self.assertFalse(snap["truncated"])
        self.assertEqual(snap["read_from_offset"], 0)
        self.assertEqual(snap["content"], "hello\nworld\n")
        self.assertEqual(snap["size"], 12)

    def test_large_file_is_tailed(self):
        p = self.write("big", b"".join(b"line %04d\n" % i for i in range(1000)))
        snap = tv.output_snapshot(p, 100, 1 << 20)
        self.assertTrue(snap["truncated"])
        self.assertEqual(snap["read_from_offset"], os.path.getsize(p) - 100)
        self.assertEqual(len(snap["content"]), 100)
        self.assertTrue(snap["content"].endswith("line 0999\n"))

    def test_missing_file_is_reported_not_raised(self):
        snap = tv.output_snapshot(os.path.join(self.dir, "nope"), 1024, 1 << 20)
        self.assertFalse(snap["exists"])
        self.assertIn("does not exist", snap["note"])

    def test_gzip_output_is_decompressed(self):
        p = os.path.join(self.dir, "gz")
        with gzip.open(p, "wb") as f:
            f.write(b"compressed log line\n")
        snap = tv.output_snapshot(p, 64 * 1024, 1 << 20)
        self.assertTrue(snap["gzip"])
        self.assertEqual(snap["content"], "compressed log line\n")

    def test_gzip_decompression_is_capped_and_says_so(self):
        p = os.path.join(self.dir, "bomb")
        with gzip.open(p, "wb") as f:
            f.write(b"a" * (1 << 20))
        snap = tv.output_snapshot(p, 64 * 1024, 4096)  # stop after 4 KB
        self.assertTrue(snap["truncated"])
        self.assertEqual(len(snap["content"]), 4096)
        # Hitting the cap means we are holding the head, not the tail; that
        # must not be presented as a tail.
        self.assertIn("START of the log", snap["note"])

    def test_gzip_under_the_cap_is_a_real_tail(self):
        p = os.path.join(self.dir, "smallgz")
        with gzip.open(p, "wb") as f:
            f.write(b"".join(b"line %04d\n" % i for i in range(500)))
        snap = tv.output_snapshot(p, 100, 1 << 20)
        self.assertTrue(snap["truncated"])
        self.assertIn("showing decompressed tail", snap["note"])
        self.assertTrue(snap["content"].endswith("line 0499\n"))

    def test_nuls_are_stripped_from_the_content(self):
        p = self.write("nul", b"cmd\n\x00output\n")
        self.assertEqual(tv.output_snapshot(p, 1024, 1 << 20)["content"],
                         "cmd\noutput\n")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no mkfifo on this platform")
    def test_a_fifo_is_refused_instead_of_hanging(self):
        p = os.path.join(self.dir, "fifo")
        os.mkfifo(p)
        snap = tv.output_snapshot(p, 1024, 1 << 20)
        self.assertFalse(snap["exists"])
        self.assertIn("not a regular file", snap["note"])

    def test_stream_path_appends_e_for_stderr(self):
        j = {"output": "/tmp/ts-out.aBcDeF"}
        self.assertEqual(tv.stream_path(j, "stdout"), "/tmp/ts-out.aBcDeF")
        self.assertEqual(tv.stream_path(j, "stderr"), "/tmp/ts-out.aBcDeF.e")
        self.assertIsNone(tv.stream_path({}, "stdout"))

    def test_queued_job_is_not_reported_as_n(self):
        # A queued job has store_output set but no filename yet - the server
        # only creates the log when the job starts. Calling that "-n" would be
        # a lie about how the job was submitted.
        r = tv.no_output_reason({"store_output": True, "state": "queued"})
        self.assertIn("job starts", r)
        self.assertNotIn("-n", r)

    def test_n_job_is_reported_as_n(self):
        self.assertIn("-n", tv.no_output_reason({"store_output": False,
                                                 "state": "finished"}))

    def test_finished_job_with_no_recorded_path(self):
        self.assertIn("not recorded", tv.no_output_reason({"store_output": True,
                                                           "state": "finished"}))


class TestHostGuard(unittest.TestCase):
    def test_loopback_hosts_pass(self):
        for h in ("localhost", "localhost:8577", "127.0.0.1", "127.0.0.1:8577",
                  "[::1]:8577", "::1"):
            self.assertTrue(tv.loopback_host(h), h)

    def test_everything_else_fails(self):
        for h in ("evil.example", "evil.example:8577", "10.0.0.5:8577", "", None):
            self.assertFalse(tv.loopback_host(h), h)


class ServerTestCase(unittest.TestCase):
    """Boots a real ts-view on an ephemeral port against temp fixtures."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ts-view-test-")
        self.addCleanup(shutil.rmtree, self.dir, True)

        self.out1 = os.path.join(self.dir, "ts-out.one")
        with open(self.out1, "wb") as f:
            f.write(b"echo one\n\x00one\n")

        jobs = [
            # job 1 is the only one with output, so a missing-output job is
            # covered too.
            job(id=1, state="finished", command="echo one", label="alpha",
                output=self.out1, result=result(real_ms=1.0)),
            job(id=2, state="finished", command="false",
                result=result(errorlevel=1, real_ms=2.0)),
            job(id=3, state="running", command="sleep 100",
                start_time=1700000100, end_time=0, pid=999),
            job(id=4, state="queued", command="echo four", start_time=0,
                end_time=0),
        ]

        self.state_file = os.path.join(self.dir, "state.json")
        with open(self.state_file, "w") as f:
            json.dump({"version": 1, "last_jobid": 4, "jobs": jobs}, f)

        self.history_file = os.path.join(self.dir, "history.jsonl")
        with open(self.history_file, "w") as f:
            for i in range(1, 6):
                f.write(json.dumps(job(
                    id=i, command="cmd %d" % i,
                    label="alpha" if i == 1 else "",
                    end_time=1700000000 + i,
                    result=result(errorlevel=1 if i % 2 else 0,
                                  real_ms=float(i)))) + "\n")
            f.write(json.dumps(job(id=6, state="skipped",
                                   result=result(skipped=1))) + "\n")
            f.write("{ this line is corrupt\n")  # must be skipped, not fatal

        self.start_server()

    def start_server(self, extra=()):
        args = tv.parse_args(["--port", "0",
                              "--socket", os.path.join(self.dir, "socket-ts.test"),
                              "--state-file", self.state_file,
                              "--history-file", self.history_file] + list(extra))
        args.user = "tester"
        args.nvidia_smi = ""   # never touch real hardware from a unit test
        self.httpd = tv.Viewer((args.listen, 0), args, tv.discover(args))
        self.addCleanup(self.httpd.server_close)
        self.port = self.httpd.server_address[1]
        t = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        t.start()
        # Cleanups run LIFO, so register them in the reverse of the order they
        # must happen in: shutdown, then join, then close.
        self.addCleanup(t.join)
        self.addCleanup(self.httpd.shutdown)

    def request(self, path, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Host": host} if host else {}
            c.request("GET", path, headers=headers)
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def get(self, path):
        status, body = self.request(path)
        self.assertEqual(status, 200, body[:400])
        return json.loads(body)


class TestAPI(ServerTestCase):
    def test_meta(self):
        m = self.get("/api/meta")
        self.assertTrue(m["readonly"])
        self.assertEqual(m["user"], "tester")
        self.assertEqual(m["state_file"], self.state_file)
        self.assertEqual(m["socket_state"], "missing")

    def test_jobs_list(self):
        d = self.get("/api/jobs")
        self.assertEqual(d["source"], "state")
        self.assertEqual([j["id"] for j in d["jobs"]], [1, 2, 3, 4])
        self.assertEqual(d["counts"], {"queued": 1, "allocating": 0, "running": 1,
                                       "finished": 2, "skipped": 0})
        self.assertEqual(d["jobs"][0]["label"], "alpha")
        self.assertIsNone(d["jobs"][3]["start_time"])

    def test_output_snapshot_over_http(self):
        s = self.get("/api/jobs/1/output")
        self.assertTrue(s["exists"])
        self.assertEqual(s["content"], "echo one\none\n")
        self.assertFalse(s["binary"])

    def test_output_tail_kb_is_honoured(self):
        big = os.path.join(self.dir, "ts-out.one")
        with open(big, "wb") as f:
            f.write(b"x" * 4096)
        s = self.get("/api/jobs/1/output?tail_kb=1")
        self.assertTrue(s["truncated"])
        self.assertEqual(len(s["content"]), 1024)

    def test_stderr_stream_looks_for_the_dot_e_file(self):
        with open(self.out1 + ".e", "wb") as f:
            f.write(b"to stderr\n")
        self.assertEqual(self.get("/api/jobs/1/output?stream=stderr")["content"],
                         "to stderr\n")

    def test_queued_job_output_says_not_yet(self):
        s = self.get("/api/jobs/4/output")
        self.assertFalse(s["exists"])
        self.assertIn("job starts", s["note"])

    def test_download_returns_the_whole_file(self):
        status, body = self.request("/api/jobs/1/output/download")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"echo one\n\x00one\n")

    def test_unknown_job_is_404(self):
        status, body = self.request("/api/jobs/999/output")
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["code"], "not_found")

    def test_unknown_endpoint_is_404(self):
        self.assertEqual(self.request("/api/nope")[0], 404)

    def test_bad_host_header_is_rejected(self):
        status, body = self.request("/api/jobs", host="evil.example")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["code"], "forbidden")

    def test_gpus_endpoint_works_without_nvidia_smi(self):
        rep = self.get("/api/gpus")
        self.assertIn("available", rep)
        self.assertIn("gpus", rep)
        self.assertIn("waiting", rep)

    def test_gpus_endpoint_survives_a_missing_state_file(self):
        os.unlink(self.state_file)
        rep = self.get("/api/gpus")          # 200, not the 503 /api/jobs gives
        self.assertEqual(rep["waiting"], [])

    def test_static_files_are_served(self):
        for path, needle in (("/", b"ts-view"), ("/app.js", b"renderJobs"),
                             ("/style.css", b"--accent")):
            status, body = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertIn(needle, body, path)


class TestHistoryAPI(ServerTestCase):
    def test_newest_first_and_corrupt_lines_skipped(self):
        p = self.get("/api/history")
        self.assertEqual([j["id"] for j in p["jobs"]], [6, 5, 4, 3, 2, 1])

    def test_stats(self):
        s = self.get("/api/history")["stats"]
        self.assertEqual(s["count"], 6)
        self.assertEqual(s["failed"], 3)   # ids 1, 3, 5 have errorlevel 1
        self.assertEqual(s["skipped"], 1)  # id 6
        self.assertEqual(s["ok"], 2)       # ids 2, 4

    def test_text_filter_matches_command_and_label(self):
        self.assertEqual([j["id"] for j in self.get("/api/history?q=cmd%203")["jobs"]], [3])
        self.assertEqual([j["id"] for j in self.get("/api/history?q=alpha")["jobs"]], [1])

    def test_failed_only_filter(self):
        p = self.get("/api/history?errorlevel=nonzero")
        self.assertEqual([j["id"] for j in p["jobs"]], [5, 3, 1])
        self.assertEqual(p["stats"]["count"], 3)

    def test_state_filter(self):
        self.assertEqual([j["id"] for j in self.get("/api/history?state=skipped")["jobs"]], [6])

    def test_cursor_paging(self):
        first = self.get("/api/history?limit=2")
        self.assertEqual([j["id"] for j in first["jobs"]], [6, 5])
        self.assertEqual(first["next_cursor"], "2")
        second = self.get("/api/history?limit=2&cursor=2")
        self.assertEqual([j["id"] for j in second["jobs"]], [4, 3])
        last = self.get("/api/history?limit=2&cursor=4")
        self.assertEqual([j["id"] for j in last["jobs"]], [2, 1])
        self.assertEqual(last["next_cursor"], "")

    def test_sort_by_id(self):
        self.assertEqual([j["id"] for j in self.get("/api/history?sort=id&dir=asc")["jobs"]],
                         [1, 2, 3, 4, 5, 6])
        self.assertEqual([j["id"] for j in self.get("/api/history?sort=id&dir=desc")["jobs"]],
                         [6, 5, 4, 3, 2, 1])

    def test_sort_by_state_uses_lifecycle_order_not_alphabetical(self):
        # "finished" < "skipped" in lifecycle order; alphabetically it is the
        # other way round for several state pairs, so this pins the intent.
        ids = [j["id"] for j in self.get("/api/history?sort=state&dir=asc")["jobs"]]
        self.assertEqual(ids[-1], 6)              # the only skipped job, last
        self.assertEqual(ids[:5], [5, 4, 3, 2, 1])  # finished, newest first

    def test_sort_applies_before_paging(self):
        # A page must be a window onto the sorted whole, not a sorted window.
        p = self.get("/api/history?sort=id&dir=asc&limit=2")
        self.assertEqual([j["id"] for j in p["jobs"]], [1, 2])
        p2 = self.get("/api/history?sort=id&dir=asc&limit=2&cursor=2")
        self.assertEqual([j["id"] for j in p2["jobs"]], [3, 4])

    def test_sort_composes_with_filters(self):
        p = self.get("/api/history?errorlevel=nonzero&sort=id&dir=asc")
        self.assertEqual([j["id"] for j in p["jobs"]], [1, 3, 5])

    def test_unknown_sort_key_leaves_the_default_order(self):
        self.assertEqual([j["id"] for j in self.get("/api/history?sort=bogus")["jobs"]],
                         [6, 5, 4, 3, 2, 1])

    def test_missing_history_file_is_an_empty_page_not_an_error(self):
        os.unlink(self.history_file)
        p = self.get("/api/history")
        self.assertEqual(p["jobs"], [])
        self.assertEqual(p["stats"]["count"], 0)

    def test_oversized_history_is_scanned_from_the_end(self):
        cap = tv.parse_args([]).history_max_mb << 20
        with open(self.history_file, "w") as f:
            f.write(json.dumps(job(id=100, command="oldest")) + "\n")
            f.write("#" * cap + "\n")  # push the old line past the scan window
            f.write(json.dumps(job(id=200, command="newest")) + "\n")
        p = self.get("/api/history")
        self.assertTrue(p["truncated_scan"])
        self.assertEqual([j["id"] for j in p["jobs"]], [200])


class TestLiveGPUMap(ServerTestCase):
    """The `ts -g` overlay, with a real AF_UNIX socket and a fake ts client."""

    def make_fake_ts(self, body):
        path = os.path.join(self.dir, "fake-ts")
        with open(path, "w") as f:
            f.write("#!/bin/sh\necho \"$@\" >> %s/ts-calls.log\n%s\n"
                    % (self.dir, body))
        os.chmod(path, 0o755)
        return path

    def calls(self):
        try:
            with open(os.path.join(self.dir, "ts-calls.log")) as f:
                return [l.strip() for l in f if l.strip()]
        except OSError:
            return []

    def listen(self):
        """A real listening socket, so the liveness probe genuinely connects."""
        path = os.path.join(self.dir, "socket-ts.test")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(8)
        self.addCleanup(srv.close)
        return srv

    def restart(self, **kw):
        self.httpd.shutdown()
        extra = []
        for k, v in kw.items():
            extra += ["--" + k.replace("_", "-"), v]
        self.start_server(extra)

    def test_ts_g_fills_in_and_corrects_the_snapshot(self):
        self.listen()
        # job 3 is running in the fixture with no gpu_ids at all
        fake = self.make_fake_ts('[ "$1" = "-g" ] && printf "ID   GPU-IDs\\n3  2 5\\n"')
        self.restart(ts_bin=fake)
        rep = self.get("/api/gpus")
        self.assertEqual(rep["source"], "state file + ts -g")
        self.assertIn("-g", self.calls())
        self.assertIn("supplied them", rep["stale_note"])

    def test_no_ts_call_when_the_socket_is_dead(self):
        # No listener bound: the probe must fail and ts must never run.
        fake = self.make_fake_ts('printf "ID   GPU-IDs\\n3  2\\n"')
        self.restart(ts_bin=fake)
        rep = self.get("/api/gpus")
        self.assertEqual(rep["source"], "state file")
        self.assertEqual(self.calls(), [])

    def test_gpu_source_state_never_calls_ts_even_when_alive(self):
        self.listen()
        fake = self.make_fake_ts('printf "ID   GPU-IDs\\n3  2\\n"')
        self.restart(ts_bin=fake, gpu_source="state")
        self.assertEqual(self.get("/api/gpus")["source"], "state file")
        self.assertEqual(self.calls(), [])

    def test_a_failing_ts_degrades_to_the_state_file(self):
        self.listen()
        fake = self.make_fake_ts("exit 1")   # e.g. a CPU-only build has no -g
        self.restart(ts_bin=fake)
        rep = self.get("/api/gpus")
        self.assertEqual(rep["source"], "state file")
        self.assertEqual(rep["stale_note"], "")

    def test_live_fallback_refuses_to_run_ts_with_no_server(self):
        os.unlink(self.state_file)
        fake = self.make_fake_ts('printf "[]"')
        self.httpd.shutdown()
        self.start_server(["--ts-bin", fake, "--live-fallback"])
        status, body = self.request("/api/jobs")
        self.assertEqual(status, 503)
        self.assertIn("nothing to fall back to", json.loads(body)["detail"])
        self.assertEqual(self.calls(), [])


class TestNoState(ServerTestCase):
    def test_missing_state_file_is_503_with_advice(self):
        os.unlink(self.state_file)
        status, body = self.request("/api/jobs")
        self.assertEqual(status, 503)
        d = json.loads(body)
        self.assertEqual(d["code"], "no_state")
        self.assertIn("--live-fallback", d["detail"])

    def test_unparseable_state_file_is_503(self):
        with open(self.state_file, "w") as f:
            f.write("not json at all")
        self.assertEqual(self.request("/api/jobs")[0], 503)


if __name__ == "__main__":
    unittest.main()
