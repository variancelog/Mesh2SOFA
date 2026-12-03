"""Step 6 full simulation: reservation-based NumCalc scheduler.

Replaces Mesh2HRTF's manage_numcalc_script.py for the full run. That script
launches a new NumCalc whenever *instantaneous* free RAM looks sufficient, 15 s
after the previous launch, although NumCalc needs minutes to grow to its peak
memory; it never reserves RAM for instances that are already running, so it
can overcommit badly (10 instances / 75+ GB on a 32 GB machine).

This worker instead:

* reads each step's RAM estimate (NumCalc -estimate_ram -> Memory.txt);
* gives every running instance a RESERVATION = max(estimate * safety * learned
  factor, observed peak RSS) and only launches a job if the reservations fit
  into a budget (fraction of total RAM) AND the real free RAM, after
  subtracting what running instances have been promised but not yet used,
  still covers the job plus a safety margin;
* caps concurrency at logical threads - 1 (adjustable), launches largest-first with a
  stagger, and runs oversized jobs alone;
* has a RAM/swap watchdog that kills the newest instance under pressure,
  cleans its partial outputs, re-queues it and lowers the concurrency cap;
* resumes: finished steps (be.out/be.N/pEvalGrid + "End time:" in the NC log)
  are skipped.

Usage:
    run_numcalc_full.py --numcalc <exe> <project> [<project> ...]

Exit code 0 only if every step of every project is done; 2 on setup errors.
"""
import argparse
import atexit
import datetime
import glob
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

try:
    import psutil
except ImportError:  # fatal in main(): the safety logic depends on it
    psutil = None

from run_numcalc_test import (CREATE_NO_WINDOW, _kill_tree, ear_tag, fmt_bytes,
                              fmt_duration, format_cmd, read_test_index,
                              safe_print)

GB = 1024 ** 3

DEFAULT_RAM_FRACTION = 0.80
DEFAULT_SAFETY = 1.10
DEFAULT_LAUNCH_GAP_S = 3.0
DEFAULT_POLL_S = 1.0
DEFAULT_HEARTBEAT_S = 60.0
DEFAULT_STARVE_TIMEOUT_S = 600.0
DEFAULT_GRACE_S = 30.0
SWAP_GROWTH_LIMIT = 2 * GB
MAX_FACTOR = 3.0
PROVISIONAL_FACTOR = 1.5    # estimate correction until the first step has finished
DEFAULT_CAP_RECOVER_S = 900.0
PRESSURE_SAMPLE_S = 10.0    # macOS pressure probe interval (spawns a process)
DEFAULT_SUSTAIN_S = 10.0    # a RAM breach must persist this long before a kill
MAX_WATCHDOG_KILLS = 3      # after this many kills a job may only run alone
ESTIMATE_TIMEOUT_S = 1800


# --------------------------------------------------------------------------
# Memory.txt / done-rule / discovery (pure file logic)
# --------------------------------------------------------------------------

def parse_memory_txt(text):
    """[(step, freq_hz, est_gb)] from Memory.txt text: whitespace-separated
    lines "step freq_hz ram_gb". Blank/garbage lines are ignored."""
    # NumCalc writes decimal GB (1e9 bytes); we convert with 1024**3 below, which
    # is a deliberate ~7% extra safety margin, not an oversight.
    rows = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            step = int(parts[0])
            freq = float(parts[1])
            gb = float(parts[2])
        except ValueError:
            continue
        if step < 1 or gb != gb or gb < 0:
            continue
        rows.append((step, freq, gb))
    return rows


def nc_out_path(source_dir, step):
    return os.path.join(source_dir, f"NC{step}-{step}.out")


def step_done(source_dir, step):
    """Same rule as Mesh2HRTF's manage_numcalc: be.out/be.<step>/pEvalGrid
    exists and, if NC<step>-<step>.out exists, it contains "End time:"."""
    if not os.path.exists(os.path.join(source_dir, "be.out", f"be.{step}",
                                       "pEvalGrid")):
        return False
    out = nc_out_path(source_dir, step)
    if not os.path.isfile(out):
        return True
    try:
        with open(out, "r", errors="replace") as fh:
            return "End time:" in fh.read()
    except OSError:
        return False


def clean_partial(source_dir, step, include_log=True):
    """Remove a step's partial outputs so it re-runs cleanly. pEvalGrid goes
    first and NC<step>-<step>.out only if be.<step> is really gone, so a locked
    leftover can never look finished to step_done (pEvalGrid but no .out).
    Returns True if be.<step> was removed."""
    be = os.path.join(source_dir, "be.out", f"be.{step}")
    try:
        os.remove(os.path.join(be, "pEvalGrid"))
    except OSError:
        pass
    shutil.rmtree(be, ignore_errors=True)
    gone = not os.path.exists(be)
    paths = [os.path.join(source_dir, f"NC{step}-{step}_log.txt")] if include_log else []
    if gone:
        paths.append(nc_out_path(source_dir, step))
    for p in paths:
        try:
            os.remove(p)
        except OSError:
            pass
    return gone


class Job:
    """One NumCalc step of one project/source."""

    def __init__(self, project, source_dir, step, freq, est_gb):
        self.project = project
        self.tag = ear_tag(project)
        self.source_dir = source_dir
        self.step = step
        self.freq = freq
        self.est_gb = est_gb
        self.est_bytes = max(est_gb, 0.05) * GB
        self.fail_retries = 0
        self.kills = 0
        self.alone_only = False
        self.done = False
        self.failed = None        # message once given up

    @property
    def label(self):
        src = os.path.basename(self.source_dir)
        extra = "" if src == "source_1" else f" {src}"
        return f"[{self.tag}]{extra}"

    @property
    def log_path(self):
        return os.path.join(self.source_dir, f"NC{self.step}-{self.step}_log.txt")


def run_estimate(numcalc_exe, source_dir):
    """Run NumCalc -estimate_ram in source_dir (output discarded)."""
    subprocess.run([numcalc_exe, "-estimate_ram"], cwd=source_dir,
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
                   timeout=ESTIMATE_TIMEOUT_S)


def _natural(path):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", path)]


def dedupe_rows(rows):
    """One row per step (the last one wins), sorted by step."""
    last = {}
    for step, freq, gb in rows:
        last[step] = (step, freq, gb)
    return [last[s] for s in sorted(last)]


def _load_memory(mem):
    try:
        with open(mem, "r", errors="replace") as fh:
            return dedupe_rows(parse_memory_txt(fh.read()))
    except OSError:
        return []


def _expected_steps(project):
    """numFrequencies from the export's parameters.json, or None."""
    try:
        return read_test_index(project)[0]
    except Exception:
        return None


def discover_project(project, numcalc_exe, out, estimate_fn=run_estimate):
    """Return (todo_jobs, n_total_steps, error). todo_jobs excludes steps that
    are already done (resume). error is a string if the project cannot run.

    Memory.txt is validated: duplicate steps are collapsed (last wins); if the
    project has a parameters.json whose numFrequencies N is known, the steps must
    be exactly 1..N. A missing/empty/wrong file is deleted and re-estimated once;
    if it is still wrong the project fails."""
    tag = ear_tag(project)
    n_exp = _expected_steps(project)
    sources = sorted((d for d in glob.glob(os.path.join(project, "NumCalc",
                                                        "source_*"))
                      if os.path.isdir(d)), key=_natural)
    if not sources:
        return [], 0, f"no NumCalc/source_* folder in {project}"

    def bad(rows):
        if not rows:
            return "no usable lines"
        if n_exp is not None and [r[0] for r in rows] != list(range(1, n_exp + 1)):
            return (f"has steps {rows[0][0]}..{rows[-1][0]} ({len(rows)} rows), "
                    f"expected exactly 1..{n_exp}")
        return None

    jobs, total = [], 0
    for src in sources:
        name = os.path.basename(src)
        mem = os.path.join(src, "Memory.txt")
        rows = _load_memory(mem) if os.path.isfile(mem) else None
        problem = None if rows is None else bad(rows)
        if rows is None or problem:
            if rows is None:
                out(f"[{tag}] Memory.txt missing in {name}; running NumCalc "
                    "-estimate_ram ...")
            else:
                out(f"[{tag}] Memory.txt in {name} is unusable ({problem}); "
                    "deleting it and running NumCalc -estimate_ram ...")
                try:
                    os.remove(mem)
                except OSError as e:
                    return [], 0, f"cannot delete bad {mem}: {e}"
            try:
                estimate_fn(numcalc_exe, src)
            except Exception as e:
                return [], 0, f"NumCalc -estimate_ram failed in {src}: {e}"
            if not os.path.isfile(mem):
                return [], 0, (f"Memory.txt still missing in {src} after "
                               "-estimate_ram")
            rows = _load_memory(mem)
            problem = bad(rows)
            if problem:
                return [], 0, (f"Memory.txt in {src} is still unusable after "
                               f"-estimate_ram ({problem})")
        for step, freq, gb in rows:
            total += 1
            if not step_done(src, step):
                jobs.append(Job(project, src, step, freq, gb))
    return jobs, total, None


# --------------------------------------------------------------------------
# Scheduling decision (pure)
# --------------------------------------------------------------------------

def real_check_ok(avail, running, job_res, min_free):
    """The real-system check. running = [(reservation, current_rss)].
    RAM promised to instances that have not yet grown into it is NOT free:
        avail - sum(max(0, reservation - rss)) >= job_res + min_free."""
    if avail is None:
        return True
    unrealised = sum(max(0, res - rss) for res, rss in running)
    return avail - unrealised >= job_res + min_free


def can_launch(job_res, running, avail, *, budget, min_free, max_instances):
    """Normal (non-exclusive) launch test. running = [(reservation, rss)]."""
    if len(running) >= max_instances:
        return False
    if sum(res for res, _ in running) + job_res > budget:
        return False
    return real_check_ok(avail, running, job_res, min_free)


# --------------------------------------------------------------------------
# System probes
# --------------------------------------------------------------------------

def _avail_bytes():
    try:
        return psutil.virtual_memory().available
    except Exception:
        return None


def _total_bytes():
    return psutil.virtual_memory().total


def _swap_used_bytes():
    if sys.platform == "win32":
        return None
    try:
        return psutil.swap_memory().used
    except Exception:
        return None


_PRESSURE_TEXT = {1: "normal", 2: "warn", 4: "critical"}


def pressure_text(level):
    """Text for a macOS kern.memorystatus_vm_pressure_level value (None stays
    None; unknown numbers print as the raw number)."""
    if level is None:
        return None
    return _PRESSURE_TEXT.get(level, str(level))


def _pressure_level():
    """macOS memory-pressure level (1 normal, 2 warn, 4 critical) via sysctl,
    or None on other platforms / any failure. Never raises."""
    if sys.platform != "darwin":
        return None
    try:
        r = subprocess.run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                           stdin=subprocess.DEVNULL, capture_output=True,
                           text=True, timeout=2)
        return int(r.stdout.strip())
    except Exception:
        return None


def default_min_free(total_bytes):
    """Default keep-free margin: max(2 GB, 5 % of total RAM)."""
    return max(2 * GB, 0.05 * total_bytes)


def _rss_bytes(pid):
    try:
        p = psutil.Process(pid)
        total = p.memory_info().rss
        for c in p.children(recursive=True):
            try:
                total += c.memory_info().rss
            except psutil.Error:
                pass
        return total
    except Exception:
        return None


def auto_instances(logical_cores):
    """Default instance cap: all logical threads but one (hyper-threaded
    instances measured ~13 % more throughput when RAM allows; one thread stays
    free so the computer remains usable)."""
    return max(1, int(logical_cores or 1) - 1)


def default_max_instances():
    n = None
    if psutil is not None:
        n = psutil.cpu_count(logical=True)
    return auto_instances(n or os.cpu_count() or 1)


_ACTIVE = []     # live Popen objects, for the atexit kill


def _kill_all_active():
    for p in list(_ACTIVE):
        _kill_tree(p)


atexit.register(_kill_all_active)


# --------------------------------------------------------------------------
# Scheduler
# --------------------------------------------------------------------------

class Inst:
    """A running NumCalc instance."""

    def __init__(self, job, proc, logfh, seq, start, exclusive):
        self.job = job
        self.proc = proc
        self.logfh = logfh
        self.seq = seq
        self.start = start
        self.exclusive = exclusive
        self.rss = 0
        self.peak = 0


class RunResult:
    def __init__(self, jobs, max_concurrent, factor, max_instances, kills):
        self.jobs = jobs
        self.max_concurrent = max_concurrent
        self.factor = factor
        self.max_instances = max_instances
        self.watchdog_kills = kills

    @property
    def ok(self):
        return all(j.done for j in self.jobs)


def run_jobs(jobs, build_cmd, *, total_ram, budget, min_free, watchdog_floor,
             max_instances, safety=DEFAULT_SAFETY, launch_gap_s=DEFAULT_LAUNCH_GAP_S,
             poll_s=DEFAULT_POLL_S, heartbeat_s=DEFAULT_HEARTBEAT_S,
             starve_timeout_s=DEFAULT_STARVE_TIMEOUT_S,
             grace_s=DEFAULT_GRACE_S, swap_growth_limit=SWAP_GROWTH_LIMIT,
             provisional_factor=PROVISIONAL_FACTOR,
             cap_recover_s=DEFAULT_CAP_RECOVER_S,
             watchdog_sustain_s=DEFAULT_SUSTAIN_S, already_done=0,
             avail_mem_fn=_avail_bytes, rss_fn=_rss_bytes,
             swap_fn=_swap_used_bytes, pressure_fn=_pressure_level,
             clock=time.monotonic, sleep=time.sleep, out=safe_print):
    """Run every job under the reservation scheduler; returns RunResult.

    build_cmd(job) -> argv (run with cwd=job.source_dir).
    avail_mem_fn() -> available bytes or None; rss_fn(pid) -> bytes or None;
    swap_fn() -> swap used bytes or None (swap check off);
    pressure_fn() -> macOS memory-pressure level or None (logging only,
    sampled at most every PRESSURE_SAMPLE_S; never affects scheduling).

    Until the first instance has finished successfully, reservations use
    provisional_factor; then the factor becomes max(1, worst peak/estimate
    seen) and from there only rises (cap MAX_FACTOR). After a watchdog kill
    the instance cap rises by 1 every cap_recover_s without a further kill."""
    max_instances = max(1, int(max_instances))
    orig_max = max_instances
    factor = float(provisional_factor)
    logged_factor = factor
    calibrated = False
    seen_ratio = 0.0
    cap_event = None
    kill_warned = False
    low_since = None
    pending, running = [], []
    seq = 0
    last_launch = None
    last_kill = None
    starve_since = None
    starve_noted = False
    last_only_warn = False
    kills = 0
    max_concurrent = 0
    done_count = 0
    swap0 = swap_fn() if swap_fn else None
    pressure = None
    pressure_at = None

    for j in jobs:
        if j.est_bytes > total_ram:
            j.failed = (f"estimate {j.est_gb:.1f} GB exceeds total RAM "
                        f"{fmt_bytes(total_ram)}; not launched")
            out(f"{j.label} [ERROR] step {j.step}: {j.failed}")
        else:
            pending.append(j)

    def order():
        pending.sort(key=lambda j: -j.est_bytes)

    order()

    def job_res(j):
        return j.est_bytes * safety * factor

    def inst_res(i):
        return max(job_res(i.job), i.peak)

    def reserved_total():
        return sum(inst_res(i) for i in running)

    def learn(job, peak):
        nonlocal factor, logged_factor, seen_ratio
        if peak and job.est_gb > 0:
            ratio = min(MAX_FACTOR, peak / (job.est_gb * GB))
            seen_ratio = max(seen_ratio, ratio)
            if ratio > factor:
                factor = ratio
                if factor >= logged_factor + 0.05:
                    logged_factor = factor
                    out(f"[i] RAM estimates are low (step {job.step} peaked at "
                        f"{fmt_bytes(peak)} vs estimate {job.est_gb:.1f} GB); "
                        f"learned correction factor now {factor:.2f}")

    def launch(job, exclusive=False, note=None):
        nonlocal seq, last_launch, max_concurrent, starve_since, starve_noted
        pending.remove(job)
        cmd = build_cmd(job)
        try:
            fh = open(job.log_path, "wb")
        except OSError as e:
            job.failed = f"cannot open log file: {e}"
            out(f"{job.label} [ERROR] step {job.step}: {job.failed}")
            return
        try:
            proc = subprocess.Popen(cmd, cwd=job.source_dir,
                                    stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=subprocess.STDOUT,
                                    creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            fh.close()
            job.failed = f"could not launch NumCalc: {e}"
            out(f"{job.label} [ERROR] step {job.step}: {job.failed}")
            return
        _ACTIVE.append(proc)
        seq += 1
        inst = Inst(job, proc, fh, seq, clock(), exclusive)
        running.append(inst)
        last_launch = inst.start
        starve_since = None
        starve_noted = False
        max_concurrent = max(max_concurrent, len(running))
        out(f"{job.label} start step {job.step} ({job.freq:g} Hz) est "
            f"{job.est_gb:.1f} GB reserve {fmt_bytes(job_res(job))} | running "
            f"{len(running)}/{max_instances} | reserved "
            f"{reserved_total() / GB:.1f}/{budget / GB:.1f} GB"
            + (f" | {format_cmd(cmd)}" if job.fail_retries or job.kills else ""))
        if note:
            out(f"{job.label} [!] {note}")

    def release(inst):
        inst.logfh.close()
        if inst.proc in _ACTIVE:
            _ACTIVE.remove(inst.proc)
        running.remove(inst)

    def finish_ok(job, peak, dur, note=""):
        nonlocal done_count, calibrated, factor, logged_factor
        job.done = True
        done_count += 1
        if not calibrated and seen_ratio > 0:
            calibrated = True
            factor = max(1.0, seen_ratio)
            logged_factor = factor
            out(f"[i] RAM estimates calibrated: factor {factor:.2f}")
        out(f"{job.label} done step {job.step} in {dur} | peak RSS "
            f"{fmt_bytes(peak)} (est {job.est_gb:.1f} GB){note}")

    def reap(inst):
        nonlocal max_instances, cap_event
        release(inst)
        job = inst.job
        rc = inst.proc.returncode
        learn(job, inst.peak)
        dur = fmt_duration(clock() - inst.start)
        if rc == 0 and step_done(job.source_dir, job.step):
            finish_ok(job, inst.peak, dur)
            return
        why = f"exit code {rc}" if rc != 0 else "no valid output (pEvalGrid/End time)"
        if rc is not None and rc < 0 and sys.platform != "win32":
            # Killed by a signal (OOM killer / jetsam): brake like the watchdog.
            max_instances = min(max_instances, max(1, len(running)))
            cap_event = clock()
            why += (f", killed by signal {-rc}; max instances now "
                    f"{max_instances}")
        if job.fail_retries < 1:
            job.fail_retries += 1
            job.alone_only = True       # retry with nothing running beside it
            clean_partial(job.source_dir, job.step)
            out(f"{job.label} [!] step {job.step} FAILED after {dur} ({why}); "
                "will retry alone")
            pending.append(job)
            order()
        else:
            job.failed = f"{why} (see {os.path.basename(job.log_path)})"
            out(f"{job.label} [ERROR] step {job.step} FAILED again after {dur} "
                f"({why}); giving up")

    def watchdog(avail, now):
        nonlocal last_kill, max_instances, kills, last_only_warn, cap_event
        nonlocal kill_warned, low_since
        if avail is None:
            return
        swap_bad = False
        if swap_fn is not None and swap0 is not None:
            s = swap_fn()
            swap_bad = (s is not None and s - swap0 > swap_growth_limit
                        and avail < min_free)
        if not (avail < watchdog_floor or swap_bad):
            last_only_warn = False
            low_since = None
            return
        if low_since is None:
            low_since = now
        if (avail >= watchdog_floor / 2
                and now - low_since < watchdog_sustain_s):
            return      # not sustained yet (and not a deep dip)
        live = [i for i in running if i.proc.poll() is None]
        if len(live) <= 1:
            if not last_only_warn:
                last_only_warn = True
                out(f"[!] low memory (available {fmt_bytes(avail)}) but only one "
                    "instance is running; not killing it")
            return
        if last_kill is not None and now - last_kill < grace_s:
            return
        victim = max(live, key=lambda i: i.seq)
        job = victim.job
        why = "swap growing" if swap_bad and not avail < watchdog_floor else \
            f"available {fmt_bytes(avail)} < {fmt_bytes(watchdog_floor)}"
        _kill_tree(victim.proc)
        try:
            victim.proc.wait(timeout=15)
        except Exception:
            pass
        if victim.proc.poll() is None:
            # The kill did not take: keep it running/tracked, retry next pass.
            if not kill_warned:
                kill_warned = True
                out(f"{job.label} [!] could not kill step {job.step}; "
                    "will retry")
            last_kill = now
            return
        learn(job, victim.peak)
        release(victim)
        if step_done(job.source_dir, job.step):
            # It finished just as the kill landed: keep the result.
            finish_ok(job, victim.peak, fmt_duration(clock() - victim.start),
                      note=" (finished while the watchdog fired; kept)")
            return
        clean_partial(job.source_dir, job.step)
        job.kills += 1
        kills += 1
        pending.append(job)
        order()
        max_instances = min(max_instances, max(1, len(running)))
        last_kill = now
        cap_event = now
        out(f"{job.label} [!] RAM watchdog ({why}, {len(live)} running): killed "
            f"step {job.step} (newest), partial outputs removed, re-queued; "
            f"max instances now {max_instances}")
        if job.kills >= MAX_WATCHDOG_KILLS and not job.alone_only:
            job.alone_only = True
            out(f"{job.label} [!] step {job.step} was killed {job.kills}x; "
                "it will only run alone")

    def try_launch(avail, now):
        nonlocal starve_since, starve_noted
        if not pending or any(i.exclusive for i in running):
            return
        if last_launch is not None and now - last_launch < launch_gap_s:
            return
        snap = [(inst_res(i), i.rss) for i in running]
        for job in list(pending):
            res = job_res(job)
            if (not job.alone_only and res > budget and not calibrated
                    and job.est_bytes * safety <= budget):
                # Only the provisional factor makes it look oversized.
                if running:
                    continue
                launch(job, note=f"step {job.step} is the calibration job "
                                 "(estimate x provisional factor exceeds the budget)")
                return
            if job.alone_only or res > budget:
                if running:
                    continue
                if job.alone_only:
                    note = f"step {job.step} runs alone (killed {job.kills}x by the watchdog)"
                else:
                    note = (f"step {job.step} needs {fmt_bytes(res)} which exceeds "
                            f"the RAM budget {fmt_bytes(budget)}; running it alone")
                launch(job, exclusive=True, note=note)
                return
            if can_launch(res, snap, avail, budget=budget, min_free=min_free,
                          max_instances=max_instances):
                launch(job)
                return
        if running:
            starve_since = None
            starve_noted = False
            return
        # Nothing running and nothing may start: other apps are using RAM.
        if starve_since is None:
            starve_since = now
        if not starve_noted:
            starve_noted = True
            out(f"[i] waiting for free RAM (available {fmt_bytes(avail)}, need "
                f"{fmt_bytes(job_res(min(pending, key=lambda j: j.est_bytes)) + min_free)} for the smallest "
                f"step); will start anyway after {fmt_duration(starve_timeout_s)}")
        if now - starve_since >= starve_timeout_s:
            job = min(pending, key=lambda j: j.est_bytes)
            launch(job, note=f"free RAM never recovered; starting step "
                             f"{job.step} anyway after {fmt_duration(starve_timeout_s)}")

    t0 = clock()
    last_hb = t0
    try:
        while pending or running:
            now = clock()
            for inst in list(running):
                if inst.proc.poll() is not None:
                    reap(inst)
            avail = avail_mem_fn()
            for inst in running:
                r = rss_fn(inst.proc.pid) if rss_fn else None
                if r is not None:
                    inst.rss = r
                    inst.peak = max(inst.peak, r)
                    learn(inst.job, inst.peak)
            watchdog(avail, now)
            if (max_instances < orig_max and cap_event is not None
                    and now - cap_event >= cap_recover_s):
                max_instances += 1
                cap_event = now
                out(f"[i] no RAM trouble for {fmt_duration(cap_recover_s)}; "
                    f"max instances back up to {max_instances}")
            try_launch(avail, now)
            if pressure_fn is not None and (
                    pressure_at is None or now - pressure_at >= PRESSURE_SAMPLE_S):
                pressure_at = now
                try:
                    lvl = pressure_fn()
                except Exception:       # logging only: never abort a run
                    lvl = None
                if lvl is not None and pressure is not None and lvl != pressure:
                    extra = []
                    if avail is not None:
                        extra.append(f"available {fmt_bytes(avail)}")
                    s = swap_fn() if swap_fn is not None else None
                    if s is not None and swap0 is not None:
                        extra.append(f"swap +{fmt_bytes(max(0, s - swap0))}")
                    out(f"[i] macOS memory pressure: {pressure_text(pressure)} -> "
                        f"{pressure_text(lvl)}"
                        + (f" ({', '.join(extra)})" if extra else ""))
                if lvl is not None:
                    pressure = lvl
            if heartbeat_s and now - last_hb >= heartbeat_s:
                last_hb = now
                n_done = sum(1 for j in jobs if j.done) + already_done
                total = len(jobs) + already_done
                eta = ""
                left = sum(1 for j in jobs if not j.done and not j.failed)
                if done_count >= 3 and left:
                    eta = f" | ETA {fmt_duration((now - t0) / done_count * left)}"
                oldest = ""
                if running:
                    o = min(running, key=lambda i: i.start)
                    oldest = (f" | oldest step {o.job.step} "
                              f"{fmt_duration(now - o.start)}")
                swap = ""
                if swap_fn is not None and swap0 is not None:
                    s = swap_fn()
                    if s is not None:
                        swap = f" | swap +{fmt_bytes(max(0, s - swap0))}"
                ptxt = (f" | pressure {pressure_text(pressure)}"
                        if pressure is not None else "")
                out(f"[i] {n_done}/{total} done | pending {len(pending)} | "
                    f"running {len(running)}{oldest} | reserved "
                    f"{reserved_total() / GB:.1f}/{budget / GB:.1f} GB | RSS "
                    f"{fmt_bytes(sum(i.rss for i in running))} | available "
                    f"{fmt_bytes(avail)}{swap}{ptxt} | elapsed "
                    f"{fmt_duration(now - t0)}{eta}")
            if pending or running:
                sleep(poll_s)
    finally:
        for inst in running:
            _kill_tree(inst.proc)
            try:
                inst.logfh.close()
            except Exception:
                pass
            if inst.proc in _ACTIVE:
                _ACTIVE.remove(inst.proc)
    return RunResult(jobs, max_concurrent, factor, max_instances, kills)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def prevent_sleep():
    """Best effort: keep the machine awake during the run. Never raises.
    Returns (message, release_fn)."""
    try:
        if sys.platform == "win32":
            import ctypes
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED)

            def release():
                try:
                    ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                except Exception:
                    pass
            return "sleep prevention active (Windows execution state)", release
        if sys.platform == "darwin":
            p = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)

            def release():
                try:
                    p.terminate()
                except Exception:
                    pass
            return "sleep prevention active (caffeinate)", release
    except Exception as e:
        return f"sleep prevention NOT active ({type(e).__name__}); keep the machine awake yourself", (lambda: None)
    return "sleep prevention not available on this OS; keep the machine awake yourself", (lambda: None)


LOCK_NAME = "numcalc_run.lock"
_LOCKS = []     # lock files created by this process


def lock_holder_alive(pid):
    """True if pid looks like a live run_numcalc_full worker: its command line
    contains "run_numcalc_full"; if the command line is unreadable, a live
    process whose name contains "python" counts as alive."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    try:
        if not psutil.pid_exists(pid):
            return False
        p = psutil.Process(pid)
        try:
            return "run_numcalc_full" in " ".join(p.cmdline())
        except psutil.NoSuchProcess:
            return False
        except Exception:
            try:
                return "python" in p.name().lower()
            except Exception:
                return False
    except Exception:
        return False


def _read_lock(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            info = json.load(fh)
        return info if isinstance(info, dict) else {}
    except Exception:
        return {}


def acquire_lock(project, out):
    """Create <project>/numcalc_run.lock ({pid, started}) atomically.
    Returns (path, None) or (None, error message). A lock held by a live
    worker is an error and is left untouched; a stale one is taken over."""
    path = os.path.join(project, LOCK_NAME)
    payload = json.dumps({"pid": os.getpid(),
                          "started": datetime.datetime.now().isoformat(
                              timespec="seconds")})
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            fd = None
        except OSError as e:
            return None, f"cannot create run lock {path}: {e}"
        if fd is not None:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            _LOCKS.append(path)
            return path, None
        info = _read_lock(path)
        pid = info.get("pid")
        if lock_holder_alive(pid):
            return None, (f"another full simulation (PID {pid}, started "
                          f"{info.get('started', 'unknown')}) is already running "
                          f"on this project ({project}); stop it first (Task "
                          f"Manager / kill {pid}) or wait for it to finish")
        out(f"[i] stale run lock in {project} (PID {pid}, not running); "
            "taking it over")
        try:
            os.remove(path)
        except OSError as e:
            return None, f"cannot remove stale run lock {path}: {e}"
    return None, f"could not take the run lock {path}"


def release_locks():
    """Remove the lock files this process created (only if the pid is ours)."""
    for path in list(_LOCKS):
        if _read_lock(path).get("pid") == os.getpid():
            try:
                os.remove(path)
            except OSError:
                pass
        _LOCKS.remove(path)


atexit.register(release_locks)


def default_command_builder(numcalc_exe):
    def build(job):
        return [numcalc_exe, "-istart", str(job.step), "-iend", str(job.step)]
    return build


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("projects", nargs="+", help="Mesh2HRTF project folder(s)")
    ap.add_argument("--numcalc", required=True, help="path to the NumCalc executable")
    ap.add_argument("--ram-fraction", type=float, default=DEFAULT_RAM_FRACTION,
                    help="fraction of total RAM to budget (default 0.80)")
    ap.add_argument("--max-ram-gb", type=float, default=None,
                    help="absolute RAM budget in GB (wins over --ram-fraction)")
    ap.add_argument("--safety-factor", type=float, default=DEFAULT_SAFETY,
                    help="multiplier on NumCalc's RAM estimate (default 1.10)")
    ap.add_argument("--max-instances", type=int, default=None,
                    help="max parallel NumCalc instances (default: logical threads - 1)")
    ap.add_argument("--min-free-gb", type=float, default=None,
                    help="RAM to keep free (default max(2 GB, 5%% of total))")
    ap.add_argument("--launch-gap", type=float, default=DEFAULT_LAUNCH_GAP_S,
                    help="minimum seconds between launches (default 3)")
    ap.add_argument("--heartbeat", type=float, default=DEFAULT_HEARTBEAT_S,
                    help="seconds between progress lines (default 60)")
    ap.add_argument("--poll", type=float, default=DEFAULT_POLL_S,
                    help="polling interval in seconds (default 1)")
    ap.add_argument("--starve-timeout", type=float, default=DEFAULT_STARVE_TIMEOUT_S,
                    help="seconds to wait for free RAM with nothing running "
                         "before starting a job anyway (default 600)")
    ap.add_argument("--cap-recover", type=float, default=DEFAULT_CAP_RECOVER_S,
                    help="seconds without a watchdog kill before the instance "
                         "cap rises by 1 again (default 900)")
    ap.add_argument("--watchdog-sustain", type=float, default=DEFAULT_SUSTAIN_S,
                    help="seconds a RAM breach must last before the watchdog "
                         "kills (default 10; below half the floor: immediately)")
    ap.add_argument("--watchdog-grace", type=float, default=DEFAULT_GRACE_S,
                    help="seconds between watchdog kills (default 30)")
    return ap.parse_args(argv)


def _install_signal_handlers():
    def handler(signum, frame):
        raise KeyboardInterrupt
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


def print_summary(projects, totals, jobs, out, elapsed, result):
    out("=== Full simulation summary ===")
    all_ok = True
    for p in projects:
        tag = ear_tag(p)
        mine = [j for j in jobs if j.project == p]
        bad = [j for j in mine if not j.done]
        total, err = totals[p]
        if err:
            all_ok = False
            out(f"[{tag}] FAIL  {err}")
            continue
        n_done = total - len(bad)
        if bad:
            all_ok = False
            out(f"[{tag}] FAIL  {n_done}/{total} steps done; unfinished: "
                + ", ".join(f"{j.step}" + (f" ({j.failed})" if j.failed else "")
                            for j in sorted(bad, key=lambda j: j.step)))
        else:
            out(f"[{tag}] PASS  {n_done}/{total} steps done")
    if result is not None:
        out(f"Peak concurrency {result.max_concurrent}, learned RAM factor "
            f"{result.factor:.2f}, watchdog kills {result.watchdog_kills}")
    out(f"Total wall time: {fmt_duration(elapsed)}")
    return all_ok


def _system_line():
    """One ASCII line describing the machine, for run logs sent for support."""
    parts = []
    try:
        parts.append(platform.platform())
        parts.append(platform.machine() or "unknown arch")
        parts.append(f"{psutil.cpu_count(logical=True)} logical / "
                     f"{psutil.cpu_count(logical=False)} physical cores")
        a = _avail_bytes()
        if a is not None:
            parts.append(f"available RAM {fmt_bytes(a)}")
        s = _swap_used_bytes()
        if s is not None:
            parts.append(f"swap used {fmt_bytes(s)}")
        p = pressure_text(_pressure_level())
        if p is not None:
            parts.append(f"memory pressure {p}")
    except Exception as e:
        parts.append(f"(incomplete: {type(e).__name__})")
    return ", ".join(str(p) for p in parts).encode("ascii", "replace").decode("ascii")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except Exception:
            pass
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if psutil is None:
        print("[ERROR] psutil is required for the NumCalc scheduler "
              "(pip install psutil).", flush=True)
        return 2
    _install_signal_handlers()

    projects = [os.path.abspath(p) for p in args.projects]
    lock = threading.Lock()
    log_dir = os.path.commonpath([os.path.dirname(p) for p in projects])
    stamp = datetime.datetime.now().strftime("%Y_%m_%d_%H-%M-%S")
    log_path = os.path.join(log_dir, f"numcalc_run_{stamp}.txt")
    try:
        log_fh = open(log_path, "a", encoding="utf-8", errors="replace")
        log_fh.write("Run started "
                     + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\n")
        log_fh.flush()
    except OSError:
        log_fh = None

    def out(line):
        line = time.strftime("%H:%M:%S ") + line
        with lock:
            # Log first: a closed stdout pipe must not lose the log line.
            if log_fh is not None:
                try:
                    log_fh.write(line + "\n")
                    log_fh.flush()
                except Exception:
                    pass
            try:
                safe_print(line)
            except (OSError, ValueError):
                pass

    def fail(msg):
        out(f"[ERROR] {msg}")
        return 2

    exe = args.numcalc
    if not os.path.isfile(exe):
        return fail(f"NumCalc executable not found: {exe}")
    if sys.platform != "win32" and not os.access(exe, os.X_OK):
        return fail(f"NumCalc is not executable: {exe}  (fix with: chmod +x \"{exe}\")")
    for p in projects:
        if not os.path.isdir(p):
            return fail(f"project folder not found: {p}")

    # Run lock first (covers discovery / -estimate_ram too), then keep awake.
    for p in projects:
        _, err = acquire_lock(p, out)
        if err:
            release_locks()
            return fail(err)
    msg, release_sleep = prevent_sleep()
    out(f"[i] {msg}")
    try:
        total_ram = _total_bytes()
        if args.max_ram_gb is not None:
            budget = args.max_ram_gb * GB
        else:
            budget = total_ram * min(max(args.ram_fraction, 0.05), 1.0)
        min_free = (args.min_free_gb * GB if args.min_free_gb is not None
                    else default_min_free(total_ram))
        floor = max(1.5 * GB, 0.04 * total_ram)
        if floor >= min_free:
            floor = min_free * 0.75
        max_inst = max(1, args.max_instances if args.max_instances is not None
                       else default_max_instances())

        out(f"NumCalc scheduler: total RAM {fmt_bytes(total_ram)}, budget "
            f"{fmt_bytes(budget)}, keep free {fmt_bytes(min_free)}, watchdog floor "
            f"{fmt_bytes(floor)}, max instances {max_inst}, safety x{args.safety_factor:g}, provisional "
            f"estimate factor x{PROVISIONAL_FACTOR:g} until the first step finishes")
        out(f"System: {_system_line()}")
        out(f"Log file: {log_path}")

        jobs, totals = [], {}
        for p in projects:
            todo, total, err = discover_project(p, exe, out)
            totals[p] = (total, err)
            if err:
                out(f"[{ear_tag(p)}] [ERROR] {err}")
                continue
            jobs.extend(todo)
            if todo:
                lo = min(j.est_gb for j in todo)
                hi = max(j.est_gb for j in todo)
                out(f"[{ear_tag(p)}] {len(todo)}/{total} steps to run, estimates "
                    f"{lo:.1f}..{hi:.1f} GB")
            else:
                out(f"[{ear_tag(p)}] all {total} steps already done")
        if all(t == 0 for t, _ in totals.values()):
            return fail("no NumCalc steps found in the given projects")

        already_done = sum(t - len([j for j in jobs if j.project == p])
                           for p, (t, e) in totals.items() if not e)
        t0 = time.monotonic()
        result = run_jobs(
            jobs, default_command_builder(exe), total_ram=total_ram,
            budget=budget, min_free=min_free, watchdog_floor=floor,
            max_instances=max_inst, safety=args.safety_factor,
            launch_gap_s=args.launch_gap, poll_s=args.poll,
            heartbeat_s=args.heartbeat, starve_timeout_s=args.starve_timeout,
            grace_s=args.watchdog_grace, cap_recover_s=args.cap_recover,
            watchdog_sustain_s=args.watchdog_sustain,
            already_done=already_done, out=out)
        ok = print_summary(projects, totals, jobs, out, time.monotonic() - t0, result)
        return 0 if ok else 1
    except KeyboardInterrupt:
        _kill_all_active()
        out("[!] Interrupted - NumCalc processes killed.")
        return 1
    finally:
        release_sleep()
        release_locks()


if __name__ == "__main__":
    sys.exit(main())
