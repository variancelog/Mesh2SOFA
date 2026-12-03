"""Tests for core/run_numcalc_full.py: Memory.txt parsing, the done-rule,
the reservation scheduler, the RAM watchdog and the CLI (driven by a fake
NumCalc Python script and injected memory probes)."""
import json
import os
import re
import signal
import subprocess
import sys
import textwrap

import psutil
import pytest

import binary_paths
import run_numcalc_full as rnf

GB = 1024 ** 3
SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "core", "run_numcalc_full.py")

# Fake NumCalc: -estimate_ram writes Memory.txt (FAKE_NC_MEM); -istart N sleeps,
# writes NC<N>-<N>.out + be.out/be.N/pEvalGrid and records concurrency markers
# in FAKE_NC_MARK (starts.log: "<proj>_<step>|<markers running now>").
FAKE_NUMCALC = textwrap.dedent('''
    import os, sys, time
    a = sys.argv[1:]
    if "-estimate_ram" in a:
        with open("Memory.txt", "w") as fh:
            fh.write(os.environ.get("FAKE_NC_MEM", ""))
        sys.exit(0)
    n = a[a.index("-istart") + 1]
    proj = os.path.basename(os.path.dirname(os.path.dirname(os.getcwd())))
    key = proj + "_" + n
    mark = os.environ.get("FAKE_NC_MARK")
    delay = float(os.environ.get("FAKE_NC_DELAY", "0.2"))
    first = True
    if mark:
        started = os.path.join(mark, "started_" + key)
        first = not os.path.exists(started)
        open(started, "w").close()
    be = os.path.join("be.out", "be." + n)
    os.makedirs(be, exist_ok=True)
    if first:
        open(os.path.join(be, "partial.txt"), "w").close()
    if mark:
        run = os.path.join(mark, "run")
        os.makedirs(run, exist_ok=True)
        with open(os.path.join(run, key), "w") as fh:
            fh.write(str(os.getpid()))
        with open(os.path.join(mark, "starts.log"), "a") as fh:
            fh.write(key + "|" + ",".join(sorted(os.listdir(run))) + chr(10))
    time.sleep(delay)
    if n in os.environ.get("FAKE_NC_FAIL", "").split(","):
        sys.exit(3)
    if n in os.environ.get("FAKE_NC_FAIL_ONCE", "").split(",") and first:
        sys.exit(3)
    with open("NC%s-%s.out" % (n, n), "w") as fh:
        fh.write("Start time: x" + chr(10) + "End time: y" + chr(10))
    open(os.path.join(be, "pEvalGrid"), "w").close()
    if mark:
        os.remove(os.path.join(run, key))
''')


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = tmp_path / "fake_numcalc.py"
    fake.write_text(FAKE_NUMCALC)
    mark = tmp_path / "mark"
    mark.mkdir()
    monkeypatch.setenv("FAKE_NC_MARK", str(mark))
    monkeypatch.setenv("FAKE_NC_DELAY", "0.3")
    return tmp_path, str(fake), mark


def make_project(root, name, rows, memory=True):
    proj = root / "Exports" / name
    src = proj / "NumCalc" / "source_1"
    src.mkdir(parents=True)
    if memory:
        (src / "Memory.txt").write_text(
            "".join(f"{s} {f} {g}\n" for s, f, g in rows))
    return str(proj)


def jobs_for(projects):
    jobs = []
    for p in projects:
        todo, _, err = rnf.discover_project(p, "unused", lambda l: None)
        assert err is None, err
        jobs.extend(todo)
    return jobs


def run(jobs, fake, **kw):
    lines = []
    opts = dict(total_ram=64 * GB, budget=40 * GB, min_free=1 * GB,
                watchdog_floor=0.5 * GB, max_instances=8, launch_gap_s=0,
                poll_s=0.02, heartbeat_s=0, starve_timeout_s=30, grace_s=0,
                avail_mem_fn=lambda: 64 * GB, rss_fn=lambda pid: None,
                swap_fn=None, pressure_fn=lambda: None)
    opts.update(kw)

    def build(job):
        return [sys.executable, fake, "-istart", str(job.step),
                "-iend", str(job.step)]
    res = rnf.run_jobs(jobs, build, out=lines.append, **opts)
    return res, lines


def starts(mark):
    """[(key, set_of_markers_running_at_start)]"""
    p = mark / "starts.log"
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        key, _, rest = line.partition("|")
        out.append((key, set(filter(None, rest.split(",")))))
    return out


def max_conc(mark):
    return max((len(s) for _, s in starts(mark)), default=0)


def rows(n, gb, start=1):
    return [(i, 150 * i, gb) for i in range(start, start + n)]


# --------------------------------------------------------------------------
# Memory.txt, done-rule, discovery
# --------------------------------------------------------------------------

def test_parse_memory_txt_tolerates_garbage():
    text = "1 150 13.7046\n\nnot a line\n2 300 abc\n3 450 1.5 extra\n  \n-1 5 5\n4 600\n"
    assert rnf.parse_memory_txt(text) == [(1, 150.0, 13.7046), (3, 450.0, 1.5)]


def test_step_done_rule(tmp_path):
    src = str(tmp_path)
    assert not rnf.step_done(src, 1)
    os.makedirs(tmp_path / "be.out" / "be.1")
    assert not rnf.step_done(src, 1)                 # no pEvalGrid
    (tmp_path / "be.out" / "be.1" / "pEvalGrid").write_text("x")
    assert rnf.step_done(src, 1)                     # no .out at all -> done
    (tmp_path / "NC1-1.out").write_text("Start time: x\n")
    assert not rnf.step_done(src, 1)                 # .out without End time
    (tmp_path / "NC1-1.out").write_text("End time: y\n")
    assert rnf.step_done(src, 1)


def test_resume_skips_finished_steps(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(3, 1.0))
    src = os.path.join(p, "NumCalc", "source_1")
    for s, end in ((1, True), (2, False), (3, None)):
        os.makedirs(os.path.join(src, "be.out", f"be.{s}"))
        open(os.path.join(src, "be.out", f"be.{s}", "pEvalGrid"), "w").close()
        if end is not None:
            with open(os.path.join(src, f"NC{s}-{s}.out"), "w") as fh:
                fh.write("End time: z\n" if end else "Start time: z\n")
    todo, total, err = rnf.discover_project(p, "unused", lambda l: None)
    assert err is None and total == 3
    assert [j.step for j in todo] == [2]


def test_estimate_ram_when_memory_txt_missing(env, monkeypatch):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    monkeypatch.setenv("FAKE_NC_MEM", "1 150 0.5\ngarbage\n2 300 0.7\n")
    calls = []

    def est(exe, src):
        calls.append(src)
        subprocess.run([sys.executable, fake, "-estimate_ram"], cwd=src, check=True)
    todo, total, err = rnf.discover_project(p, "x", lambda l: None, estimate_fn=est)
    assert err is None and len(calls) == 1 and total == 2
    assert [(j.step, j.est_gb) for j in todo] == [(1, 0.5), (2, 0.7)]


def test_estimate_ram_that_writes_nothing_fails_project(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    todo, total, err = rnf.discover_project(p, "x", lambda l: None,
                                            estimate_fn=lambda e, s: None)
    assert todo == [] and "Memory.txt still missing" in err


# --------------------------------------------------------------------------
# Scheduling decision (pure)
# --------------------------------------------------------------------------

def test_real_check_subtracts_unrealised_reservations():
    # one running instance promised 11 GB but uses 1 GB -> 10 GB not really free
    running = [(11 * GB, 1 * GB)]
    assert not rnf.real_check_ok(20 * GB, running, 11 * GB, 1 * GB)   # 10 < 12
    assert rnf.real_check_ok(23 * GB, running, 11 * GB, 1 * GB)       # 13 >= 12
    assert rnf.real_check_ok(None, running, 11 * GB, 1 * GB)
    # fully grown instance reserves nothing extra
    assert rnf.real_check_ok(14 * GB, [(11 * GB, 12 * GB)], 11 * GB, 1 * GB)


def test_can_launch_limits():
    kw = dict(budget=25 * GB, min_free=1 * GB, max_instances=3)
    assert rnf.can_launch(11 * GB, [(11 * GB, 11 * GB)], 64 * GB, **kw)
    assert not rnf.can_launch(11 * GB, [(11 * GB, 11 * GB)] * 2, 64 * GB, **kw)  # budget
    assert not rnf.can_launch(1 * GB, [(1 * GB, 1 * GB)] * 3, 64 * GB, **kw)     # count


# --------------------------------------------------------------------------
# Scheduler with fake NumCalc
# --------------------------------------------------------------------------

def test_reservation_caps_concurrency_even_if_avail_never_drops(env):
    """The upstream bug: free RAM looks fine because instances haven't grown."""
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(6, 10.0))
    # reservation 11 GB, budget 40 GB -> floor(40/11) = 3. This test is about
    # the reservation arithmetic, so the provisional factor is switched off.
    res, lines = run(jobs_for([p]), fake, provisional_factor=1.0)
    assert res.ok
    assert max_conc(mark) == 3 == res.max_concurrent


def test_max_instances_cap(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(5, 0.5))
    res, _ = run(jobs_for([p]), fake, max_instances=2)
    assert res.ok and max_conc(mark) == 2


def test_real_system_check_blocks_second_launch(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(3, 10.0))
    # budget would allow 5; avail 20 GB - 11 GB promised-but-unused < 11 + 1
    res, _ = run(jobs_for([p]), fake, budget=60 * GB,
                 avail_mem_fn=lambda: 20 * GB)
    assert res.ok and max_conc(mark) == 1


def test_oversized_job_runs_alone(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [(1, 150, 30.0)] + rows(4, 1.0, start=2))
    res, lines = run(jobs_for([p]), fake, total_ram=64 * GB, budget=20 * GB)
    assert res.ok
    assert any("running it alone" in l for l in lines)
    st = starts(mark)
    big = [s for k, s in st if k.endswith("_1")]
    assert big == [{"Left_Project_1"}]
    for k, s in st:
        if "Left_Project_1" in s:
            assert s == {"Left_Project_1"}           # nothing started beside it


def test_estimate_above_total_ram_is_failed_without_launch(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [(1, 150, 100.0)] + rows(2, 1.0, start=2))
    res, lines = run(jobs_for([p]), fake)
    assert not res.ok
    bad = [j for j in res.jobs if not j.done]
    assert [j.step for j in bad] == [1] and "exceeds total RAM" in bad[0].failed
    assert not any(k.endswith("_1") for k, _ in starts(mark))
    assert sum(j.done for j in res.jobs) == 2


def test_learned_factor_rises_when_rss_exceeds_estimate(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(2, 1.0))
    res, lines = run(jobs_for([p]), fake, max_instances=1,
                     rss_fn=lambda pid: int(2.5 * GB))
    assert res.ok
    assert res.factor == pytest.approx(2.5)
    assert any("learned correction factor" in l for l in lines)


def test_learned_factor_never_lowers_and_is_capped(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(1, 1.0))
    res, _ = run(jobs_for([p]), fake, rss_fn=lambda pid: 10 * GB)
    assert res.factor == pytest.approx(rnf.MAX_FACTOR)


def test_watchdog_kills_newest_cleans_requeues(env, monkeypatch):
    root, fake, mark = env
    # Long enough that the kill always lands mid-run, even on a busy machine
    # (a victim that finishes first is counted done, not killed).
    monkeypatch.setenv("FAKE_NC_DELAY", "2.0")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    state = {"fired": False}

    def avail():
        run_dir = mark / "run"
        n = len(os.listdir(run_dir)) if run_dir.exists() else 0
        if n >= 2 and not state["fired"]:
            state["fired"] = True
            return int(0.1 * GB)
        return 64 * GB
    res, lines = run(jobs_for([p]), fake, avail_mem_fn=avail)
    assert res.ok and res.watchdog_kills == 1
    assert res.max_instances == 1
    text = "\n".join(lines)
    killed = int(re.search(r"killed step (\d+)", text).group(1))
    src = os.path.join(p, "NumCalc", "source_1")
    # partial output of the killed run is gone; the re-run completed
    assert not os.path.exists(os.path.join(src, "be.out", f"be.{killed}", "partial.txt"))
    assert rnf.step_done(src, killed)
    keys = [k for k, _ in starts(mark)]
    assert keys.count(f"Left_Project_{killed}") == 2
    assert keys[1] == f"Left_Project_{killed}"      # the victim was the NEWEST


def test_watchdog_never_kills_last_instance(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(2, 1.0))
    res, lines = run(jobs_for([p]), fake, avail_mem_fn=lambda: int(0.1 * GB),
                     starve_timeout_s=0.05)
    assert res.ok                                   # still completes
    text = "\n".join(lines)
    assert "not killing it" in text
    assert all(j.done for j in res.jobs)


def test_failed_instance_retried_once_then_reported(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_FAIL", "2")
    p = make_project(root, "Left_Project", rows(3, 1.0))
    res, lines = run(jobs_for([p]), fake)
    assert not res.ok
    bad = [j for j in res.jobs if not j.done]
    assert [j.step for j in bad] == [2] and "exit code 3" in bad[0].failed
    assert [k for k, _ in starts(mark)].count("Left_Project_2") == 2
    assert any("will retry alone" in l for l in lines)


def test_failed_once_then_success(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_FAIL_ONCE", "1")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    res, _ = run(jobs_for([p]), fake)
    assert res.ok
    assert [k for k, _ in starts(mark)].count("Left_Project_1") == 2


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _exe_wrapper(tmp_path, fake):
    if sys.platform == "win32":
        w = tmp_path / "fake_numcalc_exe.cmd"
        w.write_text('@"%s" -u "%s" %%*' % (sys.executable, fake) + os.linesep)
    else:
        w = tmp_path / "fake_numcalc_exe.sh"
        w.write_text(os.linesep.join(["#!/bin/sh",
                                      'exec "%s" -u "%s" "$@"' % (sys.executable, fake), ""]))
        w.chmod(0o755)
    return str(w)


def _cli(exe, projects, *extra):
    cmd = [sys.executable, "-u", SCRIPT, "--numcalc", exe, "--launch-gap", "0",
           "--poll", "0.05", "--heartbeat", "0", "--max-instances", "4"] + list(extra) + projects
    return subprocess.run(cmd, capture_output=True, text=True, timeout=120)


def test_cli_smoke_two_projects(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.1")
    monkeypatch.setenv("FAKE_NC_MEM", "1 150 0.1\n2 300 0.1\n3 450 0.1\n")
    left = make_project(root, "Left_Project", rows(3, 0.1))
    right = make_project(root, "Right_Project", [], memory=False)   # -estimate_ram path
    r = _cli(_exe_wrapper(root, fake), [left, right])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[L] PASS" in r.stdout and "[R] PASS" in r.stdout
    for p in (left, right):
        src = os.path.join(p, "NumCalc", "source_1")
        assert all(rnf.step_done(src, s) for s in (1, 2, 3))
    logs = [f for f in os.listdir(root / "Exports") if f.startswith("numcalc_run_")]
    assert len(logs) == 1
    log_text = (root / "Exports" / logs[0]).read_text()
    assert "Full simulation summary" in log_text
    assert log_text.startswith("Run started 20")            # full date first
    stamped = [l for l in r.stdout.splitlines() if l.strip()]
    assert stamped and all(re.match(r"\d\d:\d\d:\d\d ", l) for l in stamped)
    assert "sleep prevention" in r.stdout
    # second run: everything resumes as done
    r = _cli(_exe_wrapper(root, fake), [left, right])
    assert r.returncode == 0 and "already done" in r.stdout


def test_cli_failure_exit_code_and_setup_errors(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.05")
    monkeypatch.setenv("FAKE_NC_FAIL", "2")
    left = make_project(root, "Left_Project", rows(2, 0.1))
    r = _cli(_exe_wrapper(root, fake), [left])
    assert r.returncode == 1 and "[L] FAIL" in r.stdout and "unfinished: 2" in r.stdout
    r = _cli(str(root / "nope.exe"), [left])
    assert r.returncode == 2 and "[ERROR]" in r.stdout
    empty = root / "Exports" / "Right_Project"
    empty.mkdir()
    r = _cli(_exe_wrapper(root, fake), [str(empty)])
    assert r.returncode == 2


# --------------------------------------------------------------------------
# calibration, cap recovery, starvation (injected clock)
# --------------------------------------------------------------------------

def fake_clock(step):
    """(clock, sleep): each sleep advances the fake clock by step seconds and
    also waits briefly in real time so the fake NumCalc processes progress."""
    import time as _t
    t = [0.0]

    def clock():
        return t[0]

    def sleep(_s):
        t[0] += step
        _t.sleep(0.02)
    return clock, sleep


def test_calibration_provisional_factor_until_first_finish(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(6, 10.0))
    # provisional 1.5: reservation 16.5 GB -> 2 fit in 40 GB; once a step has
    # finished with peak == estimate the factor drops to 1.0 -> 3 fit.
    res, lines = run(jobs_for([p]), fake, rss_fn=lambda pid: 10 * GB)
    assert res.ok
    first_done = next(i for i, l in enumerate(lines) if " done step " in l)
    assert sum(1 for l in lines[:first_done] if " start step " in l) == 2
    assert any("RAM estimates calibrated: factor 1.00" in l for l in lines)
    assert res.factor == pytest.approx(1.0)
    assert res.max_concurrent == 3


def test_calibration_keeps_provisional_without_rss_data(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(3, 10.0))
    res, lines = run(jobs_for([p]), fake)           # rss_fn gives no data
    assert res.ok and res.factor == pytest.approx(rnf.PROVISIONAL_FACTOR)
    assert not any("calibrated" in l for l in lines)
    assert max_conc(mark) == 2


def test_provisional_only_oversized_job_is_not_exclusive(env):
    root, fake, mark = env
    # 30 GB * 1.1 = 33 <= 40 budget, but x1.5 = 49.5 > 40
    p = make_project(root, "Left_Project", [(1, 150, 30.0)] + rows(2, 1.0, start=2))
    res, lines = run(jobs_for([p]), fake, rss_fn=lambda pid: 30 * GB)
    text = "\n".join(lines)
    assert res.ok
    assert "calibration job" in text and "running it alone" not in text


def test_cap_recovers_after_watchdog_kill(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(3, 1.0))
    state = {"fired": False}

    def avail():
        run_dir = mark / "run"
        n = len(os.listdir(run_dir)) if run_dir.exists() else 0
        if n >= 2 and not state["fired"]:
            state["fired"] = True
            return int(0.1 * GB)
        return 64 * GB
    clock, sleep = fake_clock(100.0)
    res, lines = run(jobs_for([p]), fake, avail_mem_fn=avail, max_instances=3,
                     poll_s=100.0, cap_recover_s=250.0, clock=clock, sleep=sleep)
    assert res.ok and res.watchdog_kills == 1
    rises = [l for l in lines if "max instances back up to" in l]
    assert rises and rises[-1].endswith("3")
    assert res.max_instances == 3


def test_starve_timeout_launches_smallest_job(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [(1, 150, 2.0), (2, 300, 0.5)])
    clock, sleep = fake_clock(100.0)
    res, lines = run(jobs_for([p]), fake, avail_mem_fn=lambda: 1 * GB,
                     starve_timeout_s=500.0, poll_s=100.0, clock=clock, sleep=sleep)
    assert res.ok
    first = next(i for i, l in enumerate(lines) if " start step " in l)
    assert " start step 2 " in lines[first]          # the 0.5 GB step goes first
    waits = [i for i, l in enumerate(lines) if "waiting for free RAM" in l]
    assert waits and waits[0] < first
    assert "free RAM never recovered" in "\n".join(lines)


# --------------------------------------------------------------------------
# heartbeat, watchdog debounce / swap / completion race
# --------------------------------------------------------------------------

def one_shot_avail(mark, low, high=64 * GB):
    """low once, the first time >= 2 instances are running; high otherwise."""
    state = {"fired": False}

    def avail():
        run_dir = mark / "run"
        n = len(os.listdir(run_dir)) if run_dir.exists() else 0
        if n >= 2 and not state["fired"]:
            state["fired"] = True
            return low
        return high
    return avail


def test_heartbeat_line_format(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.6")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    clock, sleep = fake_clock(100.0)
    res, lines = run(jobs_for([p]), fake, heartbeat_s=150.0, poll_s=100.0,
                     clock=clock, sleep=sleep, already_done=5,
                     swap_fn=lambda: 5 * GB)
    hb = [l for l in lines if " done | pending " in l]
    assert hb, lines
    assert re.fullmatch(
        r"\[i\] 5/7 done \| pending 0 \| running 2 \| oldest step \d+ \S+ \| "
        r"reserved [\d.]+/40\.0 GB \| RSS \S+ \S+ \| available 64\.0 GB \| "
        r"swap \+0 MB \| elapsed \S+", hb[0]), hb[0]


def test_pressure_text_mapping():
    assert rnf.pressure_text(1) == "normal"
    assert rnf.pressure_text(2) == "warn"
    assert rnf.pressure_text(4) == "critical"
    assert rnf.pressure_text(8) == "8"
    assert rnf.pressure_text(None) is None


def test_pressure_probe_is_none_off_macos_and_spawns_nothing(monkeypatch):
    monkeypatch.setattr(rnf.sys, "platform", "linux")

    def boom(*a, **k):
        raise AssertionError("must not spawn")
    monkeypatch.setattr(rnf.subprocess, "run", boom)
    assert rnf._pressure_level() is None


def test_pressure_probe_parses_and_never_raises_on_macos(monkeypatch):
    monkeypatch.setattr(rnf.sys, "platform", "darwin")

    class R:
        stdout = "2\n"
    monkeypatch.setattr(rnf.subprocess, "run", lambda *a, **k: R())
    assert rnf._pressure_level() == 2
    R.stdout = "garbage"
    assert rnf._pressure_level() is None

    def boom(*a, **k):
        raise OSError("no sysctl")
    monkeypatch.setattr(rnf.subprocess, "run", boom)
    assert rnf._pressure_level() is None


def test_default_min_free_rule():
    assert rnf.default_min_free(8 * GB) == 2 * GB
    assert rnf.default_min_free(64 * GB) == pytest.approx(3.2 * GB)


def test_heartbeat_shows_pressure_and_logs_transition(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.8")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    clock, sleep = fake_clock(100.0)
    levels = iter([1, 1, 2, 2, 2, 2, 2, 2])

    def pressure():
        return next(levels, 2)
    res, lines = run(jobs_for([p]), fake, heartbeat_s=150.0, poll_s=100.0,
                     clock=clock, sleep=sleep, pressure_fn=pressure)
    assert any(re.fullmatch(r"\[i\] macOS memory pressure: normal -> warn "
                            r"\(available 64\.0 GB\)", l) for l in lines), lines
    hb = [l for l in lines if " done | pending " in l]
    assert hb and all(" | pressure " in l for l in hb), lines
    assert hb[-1].count(" | pressure warn | elapsed ") == 1


def test_pressure_none_keeps_heartbeat_unchanged(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.6")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    clock, sleep = fake_clock(100.0)
    res, lines = run(jobs_for([p]), fake, heartbeat_s=150.0, poll_s=100.0,
                     clock=clock, sleep=sleep, pressure_fn=lambda: None)
    assert not any("pressure" in l for l in lines), lines


def test_watchdog_swap_branch(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(2, 1.0))
    calls = {"n": 0}

    def swap():
        calls["n"] += 1
        return 0 if calls["n"] == 1 else 3 * GB      # first call = baseline

    # 0.8 GB: above the floor (0.5) and not deep, but below min_free (1 GB)
    res, lines = run(jobs_for([p]), fake, swap_fn=swap, watchdog_sustain_s=0,
                     avail_mem_fn=one_shot_avail(mark, int(0.8 * GB)))
    assert res.ok and res.watchdog_kills == 1
    assert any("swap growing" in l for l in lines)


def test_watchdog_debounce_single_dip_does_not_kill(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "1.0")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    clock, sleep = fake_clock(1.0)
    res, lines = run(jobs_for([p]), fake, poll_s=1.0, clock=clock, sleep=sleep,
                     watchdog_sustain_s=10.0,
                     avail_mem_fn=one_shot_avail(mark, int(0.3 * GB)))
    assert res.ok and res.watchdog_kills == 0


def test_watchdog_debounce_sustained_breach_kills(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "1.0")
    p = make_project(root, "Left_Project", rows(2, 1.0))
    clock, sleep = fake_clock(1.0)

    def avail():
        run_dir = mark / "run"
        n = len(os.listdir(run_dir)) if run_dir.exists() else 0
        return int(0.3 * GB) if (n >= 2 and clock() < 40) else 64 * GB
    res, lines = run(jobs_for([p]), fake, poll_s=1.0, clock=clock, sleep=sleep,
                     watchdog_sustain_s=10.0, avail_mem_fn=avail)
    assert res.ok and res.watchdog_kills == 1


def test_watchdog_deep_dip_kills_immediately(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(2, 1.0))
    res, lines = run(jobs_for([p]), fake, watchdog_sustain_s=1000.0,
                     avail_mem_fn=one_shot_avail(mark, int(0.1 * GB)))
    assert res.ok and res.watchdog_kills == 1


def test_victim_finished_during_kill_is_kept(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setattr(rnf, "_kill_tree", lambda proc: proc.wait())  # lands too late
    p = make_project(root, "Left_Project", rows(2, 1.0))
    res, lines = run(jobs_for([p]), fake,
                     avail_mem_fn=one_shot_avail(mark, int(0.1 * GB)))
    text = "\n".join(lines)
    assert res.ok and res.watchdog_kills == 0
    assert "finished while the watchdog fired" in text
    assert "re-queued" not in text
    assert res.max_instances == 8                    # cap untouched
    keys = [k for k, _ in starts(mark)]
    assert len(keys) == len(set(keys)) == 2          # nothing ran twice


def test_alone_only_after_three_kills(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", rows(2, 1.0))
    jobs = jobs_for([p])
    for j in jobs:
        j.kills = 2
    res, lines = run(jobs, fake, avail_mem_fn=one_shot_avail(mark, int(0.1 * GB)))
    assert res.ok and res.watchdog_kills == 1
    victims = [j for j in jobs if j.kills == 3]
    assert len(victims) == 1 and victims[0].alone_only
    assert any("only run alone" in l for l in lines)


def test_retry_runs_alone(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_FAIL_ONCE", "1")
    p = make_project(root, "Left_Project", rows(3, 0.1))
    res, lines = run(jobs_for([p]), fake)
    assert res.ok
    assert any("will retry alone" in l for l in lines)
    second = [s for k, s in starts(mark) if k == "Left_Project_1"][1]
    assert second == {"Left_Project_1"}


# --------------------------------------------------------------------------
# Memory.txt validation
# --------------------------------------------------------------------------

def _write_params(project, n):
    with open(os.path.join(project, "parameters.json"), "w") as fh:
        json.dump({"numFrequencies": n,
                   "frequencies": [150 * i for i in range(1, n + 1)]}, fh)


def _estimator(text, calls):
    def est(exe, src):
        calls.append(src)
        with open(os.path.join(src, "Memory.txt"), "w") as fh:
            fh.write(text)
    return est


def _mem(project, text):
    with open(os.path.join(project, "NumCalc", "source_1", "Memory.txt"), "w") as fh:
        fh.write(text)


GOOD3 = "1 150 1.0\n2 300 1.0\n3 450 1.0\n"


def test_memory_duplicates_keep_last_without_parameters_json(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    _mem(p, "1 150 1.0\n1 150 2.0\n2 300 1.5\n")
    calls = []
    todo, total, err = rnf.discover_project(p, "x", lambda l: None,
                                            estimate_fn=_estimator(GOOD3, calls))
    assert err is None and not calls and total == 2
    assert [(j.step, j.est_gb) for j in todo] == [(1, 2.0), (2, 1.5)]


def test_memory_empty_is_re_estimated_once(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    _mem(p, "\n  \n")
    calls = []
    todo, total, err = rnf.discover_project(p, "x", lambda l: None,
                                            estimate_fn=_estimator(GOOD3, calls))
    assert err is None and len(calls) == 1 and total == 3


def test_memory_truncated_with_parameters_json_is_re_estimated(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    _write_params(p, 3)
    _mem(p, "1 150 1.0\n2 300 1.0\n")                # truncated
    calls, lines = [], []
    todo, total, err = rnf.discover_project(p, "x", lines.append,
                                            estimate_fn=_estimator(GOOD3, calls))
    assert err is None and len(calls) == 1 and total == 3
    assert any("unusable" in l for l in lines)


def test_memory_with_gap_is_re_estimated_and_still_wrong_fails(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    _write_params(p, 3)
    _mem(p, "1 150 1.0\n3 450 1.0\n")                # gap
    calls = []
    todo, total, err = rnf.discover_project(
        p, "x", lambda l: None,
        estimate_fn=_estimator("1 150 1.0\n2 300 1.0\n", calls))
    assert todo == [] and len(calls) == 1
    assert "still unusable" in err and "1..3" in err


def test_memory_matching_parameters_json_is_not_re_estimated(env):
    root, fake, mark = env
    p = make_project(root, "Left_Project", [], memory=False)
    _write_params(p, 3)
    _mem(p, GOOD3)
    calls = []
    todo, total, err = rnf.discover_project(p, "x", lambda l: None,
                                            estimate_fn=_estimator("", calls))
    assert err is None and not calls and total == 3


# --------------------------------------------------------------------------
# clean_partial ordering, binary discovery, interrupts
# --------------------------------------------------------------------------

def test_clean_partial_keeps_out_when_dir_cannot_be_removed(tmp_path, monkeypatch):
    be = tmp_path / "be.out" / "be.1"
    be.mkdir(parents=True)
    (be / "pEvalGrid").write_text("x")
    (be / "locked.bin").write_text("x")
    (tmp_path / "NC1-1.out").write_text("End time: y\n")
    monkeypatch.setattr(rnf.shutil, "rmtree", lambda *a, **k: None)
    assert rnf.clean_partial(str(tmp_path), 1) is False
    assert not (be / "pEvalGrid").exists()
    assert (tmp_path / "NC1-1.out").exists()         # kept: dir not really gone
    assert not rnf.step_done(str(tmp_path), 1)       # and never reads as done


def test_clean_partial_removes_everything_normally(tmp_path):
    be = tmp_path / "be.out" / "be.1"
    be.mkdir(parents=True)
    (be / "pEvalGrid").write_text("x")
    (tmp_path / "NC1-1.out").write_text("End time: y\n")
    (tmp_path / "NC1-1_log.txt").write_text("x")
    assert rnf.clean_partial(str(tmp_path), 1) is True
    assert not be.exists()
    assert not (tmp_path / "NC1-1.out").exists()
    assert not (tmp_path / "NC1-1_log.txt").exists()


def test_binary_candidates_per_platform():
    win = binary_paths.binary_candidates("R", "NumCalc", platform="win32")
    mac = binary_paths.binary_candidates("R", "NumCalc", platform="darwin")
    lin = binary_paths.binary_candidates("R", "NumCalc", platform="linux")
    assert len(win) == len(mac) == 3
    assert all(p.endswith("NumCalc.exe") for p in win)
    assert all(p.endswith("NumCalc") for p in mac + lin)
    assert [os.path.dirname(p) for p in win] == [os.path.dirname(p) for p in mac]
    assert os.path.join("R", "NumCalc", "bin", "NumCalc") in mac


def test_keyboard_interrupt_in_run_jobs_kills_children(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "30")
    procs = []
    real_popen = subprocess.Popen

    def spy(*a, **k):
        p = real_popen(*a, **k)
        procs.append(p)
        return p
    monkeypatch.setattr(rnf.subprocess, "Popen", spy)
    p = make_project(root, "Left_Project", rows(2, 0.1))
    n = {"calls": 0}

    def sleep(_s):
        import time as _t
        n["calls"] += 1
        _t.sleep(0.05)
        if n["calls"] >= 4:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(jobs_for([p]), fake, sleep=sleep)
    assert len(procs) == 2
    for pr in procs:
        pr.wait(timeout=15)                          # raises if still running
        assert pr.returncode != 0
    assert rnf._ACTIVE == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_cli_sigterm_kills_children_and_logs_interrupted(env, monkeypatch):
    import time as _t
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "30")
    left = make_project(root, "Left_Project", rows(2, 0.1))
    exe = _exe_wrapper(root, fake)
    proc = subprocess.Popen(
        [sys.executable, "-u", SCRIPT, "--numcalc", exe, "--launch-gap", "0",
         "--poll", "0.05", "--heartbeat", "0", "--max-instances", "4", left],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    pids = []
    deadline = _t.time() + 30
    while _t.time() < deadline and len(pids) < 2:
        _t.sleep(0.1)
        run_dir = mark / "run"
        pids = []
        if run_dir.exists():
            for f in run_dir.iterdir():
                txt = f.read_text().strip()
                if txt.isdigit():
                    pids.append(int(txt))
    assert len(pids) == 2, "NumCalc instances did not start"
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=30)
    assert "Interrupted" in out and proc.returncode == 1
    deadline = _t.time() + 15
    while _t.time() < deadline and any(psutil.pid_exists(p) for p in pids):
        _t.sleep(0.1)
    assert not any(psutil.pid_exists(p) for p in pids)
    log = next(f for f in os.listdir(root / "Exports") if f.startswith("numcalc_run_"))
    assert "Interrupted" in (root / "Exports" / log).read_text()


# --------------------------------------------------------------------------
# run lock
# --------------------------------------------------------------------------

def _holder(marker="run_numcalc_full"):
    """A real, idle python process whose command line contains marker."""
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", marker])


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _write_lock(project, pid, started="2026-01-02T03:04:05"):
    path = os.path.join(project, rnf.LOCK_NAME)
    with open(path, "w") as fh:
        json.dump({"pid": pid, "started": started}, fh)
    return path


def test_lock_holder_alive_helper():
    assert not rnf.lock_holder_alive(os.getpid())      # ours is never "another"
    assert not rnf.lock_holder_alive(None)
    assert not rnf.lock_holder_alive(_dead_pid())
    live = _holder()
    other = _holder("something_else")
    try:
        assert rnf.lock_holder_alive(live.pid)
        assert not rnf.lock_holder_alive(other.pid)    # python, but not our worker
    finally:
        live.kill()
        other.kill()


def test_live_lock_blocks_second_run_without_touching_anything(env):
    root, fake, mark = env
    left = make_project(root, "Left_Project", rows(2, 0.1))
    right = make_project(root, "Right_Project", rows(2, 0.1))
    holder = _holder()
    try:
        lock = _write_lock(right, holder.pid)
        before = open(lock).read()
        r = _cli(_exe_wrapper(root, fake), [left, right])
        assert r.returncode == 2, r.stdout
        assert "already running" in r.stdout and str(holder.pid) in r.stdout
        assert open(lock).read() == before                      # untouched
        assert not os.path.exists(os.path.join(left, rnf.LOCK_NAME))  # ours released
        assert not (mark / "starts.log").exists()               # nothing launched
        assert not os.path.exists(os.path.join(left, "NumCalc", "source_1", "be.out"))
    finally:
        holder.kill()


def test_stale_lock_is_taken_over_and_removed_after_run(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.05")
    left = make_project(root, "Left_Project", rows(2, 0.1))
    _write_lock(left, _dead_pid())
    r = _cli(_exe_wrapper(root, fake), [left])
    assert r.returncode == 0, r.stdout
    assert "stale run lock" in r.stdout
    assert not os.path.exists(os.path.join(left, rnf.LOCK_NAME))


def test_lock_exists_during_run_and_removed_after_normal_and_failed_run(env, monkeypatch):
    root, fake, mark = env
    monkeypatch.setenv("FAKE_NC_DELAY", "0.05")
    left = make_project(root, "Left_Project", rows(2, 0.1))
    lock = os.path.join(left, rnf.LOCK_NAME)
    # lock present while NumCalc runs (the fake records it)
    monkeypatch.setenv("FAKE_NC_DELAY", "0.5")
    proc = subprocess.Popen(
        [sys.executable, "-u", SCRIPT, "--numcalc", _exe_wrapper(root, fake),
         "--launch-gap", "0", "--poll", "0.05", "--heartbeat", "0", left],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    import time as _t
    deadline = _t.time() + 20
    while _t.time() < deadline and not os.path.exists(lock):
        _t.sleep(0.05)
    assert os.path.exists(lock) and json.load(open(lock))["pid"] == proc.pid
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode == 0, out
    assert not os.path.exists(lock)
    # failed run
    left2 = make_project(root, "Right_Project", rows(1, 0.1))
    monkeypatch.setenv("FAKE_NC_DELAY", "0.05")
    monkeypatch.setenv("FAKE_NC_FAIL", "1")
    r = _cli(_exe_wrapper(root, fake), [left2])
    assert r.returncode == 1
    assert not os.path.exists(os.path.join(left2, rnf.LOCK_NAME))


def test_interrupt_during_discovery_exits_cleanly(env, monkeypatch, capsys):
    root, fake, mark = env
    left = make_project(root, "Left_Project", rows(1, 0.1))

    def boom(*a, **k):
        raise KeyboardInterrupt
    monkeypatch.setattr(rnf, "discover_project", boom)
    rc = rnf.main(["--numcalc", fake, left])
    assert rc == 1
    assert "Interrupted" in capsys.readouterr().out
    assert not os.path.exists(os.path.join(left, rnf.LOCK_NAME))
