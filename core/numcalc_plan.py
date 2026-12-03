"""Pure helpers behind the Full Sim settings dialog (no GUI imports, no
NumCalc launching): project progress, last-run text, erasing results,
remembered settings and the dialog's texts. stdlib + optional psutil."""
import datetime
import json
import math
import os
import re
import shutil

import app_settings
from project_store import frequency_plan, resolution_mode
from run_numcalc_full import (DEFAULT_SAFETY, GB, LOCK_NAME, PROVISIONAL_FACTOR,
                              auto_instances, default_min_free,
                              dedupe_rows, lock_holder_alive, nc_out_path,
                              parse_memory_txt, step_done)
from run_numcalc_test import parse_nc_log, read_test_index

try:
    import psutil
except ImportError:
    psutil = None

SETTINGS_KEY = "numcalc"
DEFAULT_RAM_PERCENT = 80
MIN_RAM_PERCENT, MAX_RAM_PERCENT = 40, 90

_RE_SOURCE = re.compile(r"^source_\d+$")
_RE_BE = re.compile(r"^be\.\d+$")
_RE_OUT = re.compile(r"^NC\d+-\d+\.out$")
_RE_LOG = re.compile(r"^NC\d+-\d+_log\.txt$")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep",
           "Oct", "Nov", "Dec")


# --------------------------------------------------------------------------
# Machine
# --------------------------------------------------------------------------

def machine_info():
    """dict(logical, physical, total_gb, free_gb), or None without psutil."""
    if psutil is None:
        return None
    try:
        vm = psutil.virtual_memory()
        logical = psutil.cpu_count(logical=True) or os.cpu_count() or 1
        return {"logical": logical,
                "physical": psutil.cpu_count(logical=False) or logical,
                "total_gb": vm.total / 1024 ** 3,
                "free_gb": vm.available / 1024 ** 3}
    except Exception:
        return None


# --------------------------------------------------------------------------
# Progress
# --------------------------------------------------------------------------

def _source_dirs(project_dir):
    base = os.path.join(project_dir, "NumCalc")
    try:
        names = os.listdir(base)
    except OSError:
        return []
    out = [os.path.join(base, n) for n in names
           if _RE_SOURCE.match(n) and os.path.isdir(os.path.join(base, n))]
    return sorted(out, key=lambda p: int(os.path.basename(p)[7:]))


def _memory_rows(src):
    try:
        with open(os.path.join(src, "Memory.txt"), "r", errors="replace") as fh:
            return dedupe_rows(parse_memory_txt(fh.read()))
    except OSError:
        return []


def project_progress(project_dir):
    """dict(done, total, est_min_gb, est_max_gb, computing_s, sources).
    total is None when neither parameters.json nor Memory.txt tells it (the
    dialog then shows an error). Never runs NumCalc."""
    sources = _source_dirs(project_dir)
    try:
        n_freq = read_test_index(project_dir)[0]
    except Exception:
        n_freq = None
    rows = {s: _memory_rows(s) for s in sources}
    if n_freq and sources:
        total = n_freq * len(sources)
        steps = {s: list(range(1, n_freq + 1)) for s in sources}
    elif any(rows.values()):
        total = sum(len(r) for r in rows.values())
        steps = {s: [r[0] for r in rows[s]] for s in sources}
    else:
        total, steps = None, {s: [] for s in sources}
    done = 0
    computing = 0.0
    remaining_est, all_est = [], []
    for s in sources:
        valid = rows[s] and (n_freq is None
                             or [r[0] for r in rows[s]] == list(range(1, n_freq + 1)))
        by_step = {r[0]: r[2] for r in rows[s]} if valid else {}
        for step in steps[s]:
            if step_done(s, step):
                done += 1
                try:
                    with open(nc_out_path(s, step), "r", errors="replace") as fh:
                        w = parse_nc_log(fh.read())["whole_job_s"]
                    computing += w or 0
                except OSError:
                    pass
            elif step in by_step:
                remaining_est.append(by_step[step])
            if step in by_step:
                all_est.append(by_step[step])
    est = remaining_est or all_est
    return {"done": done, "total": total, "sources": len(sources),
            "est_min_gb": min(est) if est else None,
            "est_max_gb": max(est) if est else None,
            "computing_s": computing}


def last_run_text(exports_dir, complete):
    """"Last run stopped on 2 Dec 2026 at 18:41." / "Finished on ..." from the
    newest run log (numcalc_run_*, else manage_numcalc_*, else NC*-*.out)."""
    def newest(paths):
        best = None
        for p in paths:
            try:
                m = os.path.getmtime(p)
            except OSError:
                continue
            best = m if best is None or m > best else best
        return best

    def listing(d, rx):
        try:
            return [os.path.join(d, n) for n in os.listdir(d) if rx.match(n)]
        except OSError:
            return []
    m = newest(listing(exports_dir, re.compile(r"^numcalc_run_.*\.txt$")))
    if m is None:
        m = newest(listing(exports_dir, re.compile(r"^manage_numcalc_.*\.txt$")))
    if m is None:
        outs = []
        try:
            projects = [os.path.join(exports_dir, n) for n in os.listdir(exports_dir)]
        except OSError:
            projects = []
        for pr in projects:
            for src in _source_dirs(pr):
                outs += listing(src, _RE_OUT)
        m = newest(outs)
    if m is None:
        return ""
    d = datetime.datetime.fromtimestamp(m)
    when = f"{d.day} {_MONTHS[d.month - 1]} {d.year} at {d.hour:02d}:{d.minute:02d}"
    return f"Finished on {when}." if complete else f"Last run stopped on {when}."


# --------------------------------------------------------------------------
# Erase
# --------------------------------------------------------------------------

def _is_link(path):
    isj = getattr(os.path, "isjunction", None)
    return os.path.islink(path) or bool(isj and isj(path))


class EraseError(RuntimeError):
    """erase refused or failed. partial=True if something was already deleted."""

    def __init__(self, message, partial=False):
        super().__init__(message)
        self.partial = partial


BUSY_MESSAGE = ("Another task is still running. Wait for it to finish or press "
                "Stop first.")


def _numcalc_processes(projects):
    """[(pid, cwd)] of NumCalc processes whose working directory is inside any
    of the projects (processes whose cwd cannot be read are ignored)."""
    if psutil is None:
        return []
    roots = [os.path.normcase(os.path.abspath(p)) for p in projects]
    found = []
    for proc in psutil.process_iter(["name"]):
        try:
            if not (proc.info.get("name") or "").lower().startswith("numcalc"):
                continue
            cwd = proc.cwd()
        except Exception:
            continue
        c = os.path.normcase(os.path.abspath(cwd))
        if any(c == r or c.startswith(r + os.sep) for r in roots):
            found.append((proc.pid, cwd))
    return found


def _lock_pid(project_dir):
    return (live_lock_info(project_dir) or (None,))[0]


def start_blockers(is_running, projects):
    """Reasons why a Full Sim start/resume/restart must not proceed right now
    (empty list = go): another GUI task running, a live run lock, or NumCalc
    still running inside a project."""
    reasons = []
    if is_running:
        reasons.append(BUSY_MESSAGE)
    for pr in projects:
        pid = _lock_pid(pr)
        if pid is not None:
            reasons.append(f"A full NumCalc simulation (PID {pid}) is still "
                           f"active on this project. Stop it first.")
    for pid, _cwd in _numcalc_processes(projects):
        reasons.append(f"NumCalc is still running in this project (PID {pid}). "
                       f"Stop it first.")
    return reasons


def _preflight(projects):
    """Refuse before anything is deleted in ANY project."""
    for pr in projects:
        pid = _lock_pid(pr)
        if pid is not None:
            raise EraseError(f"a NumCalc run (PID {pid}) is still active on "
                             f"this project; stop it first")
    procs = _numcalc_processes(projects)
    if procs:
        raise EraseError(f"NumCalc is still running in this project "
                         f"(PID {procs[0][0]}). Stop it first.")


def _erase_one(project_dir, counts):
    """Delete one project's results. Per step: pEvalGrid first (a failure there
    leaves the step fully intact), then the rest of be.<n>; NC files last, so a
    failure midway never leaves a step that still counts as done with data
    missing."""
    for src in _source_dirs(project_dir):
        if _is_link(src):
            continue
        be_out = os.path.join(src, "be.out")
        if os.path.isdir(be_out) and not _is_link(be_out):
            for name in sorted(os.listdir(be_out)):
                p = os.path.join(be_out, name)
                if not (_RE_BE.match(name) and os.path.isdir(p) and not _is_link(p)):
                    continue
                try:
                    grid = os.path.join(p, "pEvalGrid")
                    if os.path.lexists(grid) and not os.path.isdir(grid):
                        os.remove(grid)
                    shutil.rmtree(p)
                except OSError as e:
                    raise EraseError(f"could not delete {p}: {e}",
                                     partial=sum(counts.values()) > 0)
                counts["be_dirs"] += 1
        for name in sorted(os.listdir(src)):
            p = os.path.join(src, name)
            key = ("out_files" if _RE_OUT.match(name) else
                   "log_files" if _RE_LOG.match(name) else None)
            if key and os.path.isfile(p) and not _is_link(p):
                try:
                    os.remove(p)
                except OSError as e:
                    raise EraseError(f"could not delete {p}: {e}",
                                     partial=sum(counts.values()) > 0)
                counts[key] += 1


def erase_results_all(projects):
    """Erase the NumCalc results of several projects (both ears) after ONE
    preflight covering all of them. Deletes only be.out/be.<int>, NC<i>-<j>.out
    and NC<i>-<j>_log.txt inside NumCalc/source_*; refuses (EraseError, nothing
    deleted) while a run lock or a NumCalc process is live in any project.
    Returns the list of per-project counts."""
    _preflight(projects)
    result, total = [], {"be_dirs": 0, "out_files": 0, "log_files": 0}
    for pr in projects:
        counts = {"be_dirs": 0, "out_files": 0, "log_files": 0}
        try:
            _erase_one(pr, counts)
        except EraseError as e:
            for k in total:
                total[k] += counts[k]
            raise EraseError(str(e), partial=sum(total.values()) > 0)
        for k in total:
            total[k] += counts[k]
        result.append(counts)
    return result


def erase_results(project_dir):
    """Single-project erase (see erase_results_all). Returns the counts."""
    return erase_results_all([project_dir])[0]


# --------------------------------------------------------------------------
# Remembered settings
# --------------------------------------------------------------------------

def sanitize_numcalc_settings(raw, logical_cores):
    """(instances, ram_percent) from the stored dict: invalid/null instances ->
    auto (threads - 1); ints clamped to 1..threads; percent snapped to 5s and
    clamped to 40..90 (default 80)."""
    logical = max(1, int(logical_cores or 1))
    raw = raw if isinstance(raw, dict) else {}
    n = raw.get("max_instances")
    if isinstance(n, bool) or not isinstance(n, int):
        n = auto_instances(logical)
    n = min(max(n, 1), logical)
    pct = raw.get("ram_percent")
    try:
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) \
                or not math.isfinite(pct):
            raise ValueError
        pct = int(round(pct / 5.0) * 5)
    except (ValueError, OverflowError):      # nan, inf, absurdly large ints
        pct = DEFAULT_RAM_PERCENT
    return n, min(max(pct, MIN_RAM_PERCENT), MAX_RAM_PERCENT)


def settings_to_store(n, pct, logical_cores):
    """The stored form: the auto value is stored as null (follows the machine)."""
    n, pct = sanitize_numcalc_settings({"max_instances": n, "ram_percent": pct},
                                       logical_cores)
    return {"max_instances": None if n == auto_instances(logical_cores) else n,
            "ram_percent": pct}


def load_numcalc_settings(logical_cores):
    settings, _ = app_settings.load()
    return sanitize_numcalc_settings(settings.get(SETTINGS_KEY), logical_cores)


def save_numcalc_settings(n, pct, logical_cores):
    """Persist via update_user (other keys survive). Returns error or None."""
    return app_settings.update_user(
        {SETTINGS_KEY: settings_to_store(n, pct, logical_cores)})


# --------------------------------------------------------------------------
# Texts
# --------------------------------------------------------------------------

def _steps(n):
    return f"{n} step" if n == 1 else f"{n} steps"


def machine_line(m):
    """'12 processor threads (6 cores)   -   63.8 GB RAM   -   49.0 GB free right now'"""
    t, c = m["logical"], m["physical"]
    return (f"{t} processor thread{'' if t == 1 else 's'} "
            f"({c} core{'' if c == 1 else 's'})   -   {m['total_gb']:.1f} GB RAM   "
            f"-   {m['free_gb']:.1f} GB free right now")


def instances_label(n, logical_cores):
    return f"{n}" + ("  (all threads)" if n == logical_cores else "")


def ram_label(pct, total_gb):
    return f"{pct}%  =  {total_gb * pct / 100:.0f} GB"


def describe_settings(n, pct, total_gb, free_gb, logical_cores, est_range,
                      restart_only=False):
    """dict(summary, effect, warnings) for the chosen settings."""
    budget = total_gb * pct / 100
    # The worker also needs real free RAM minus the keep-free margin; the
    # tighter of the two limits what actually runs at once.
    keep_free = default_min_free(total_gb * GB) / GB
    free_room = free_gb - keep_free
    room = max(min(budget, free_room), 0.5)
    summary = (("If you restart: " if restart_only else "")
               + f"{_steps(n)} at once  -  up to {budget:.0f} GB of RAM ({pct}%)")
    if est_range:
        lo, hi = est_range
        big = max(1, int(room // (hi * DEFAULT_SAFETY)))
        small = max(1, int(room // (lo * DEFAULT_SAFETY)))
        if small < n:
            effect = (f"Expect about {min(n, big)} of the largest steps or up to "
                      f"{min(n, small)} of the smallest at once - RAM is the "
                      f"limit here, not the thread count.")
        elif big < n:
            effect = (f"Expect about {big} at once for the largest steps, "
                      f"rising to {n} for smaller ones.")
        else:
            effect = f"Expect {_steps(n)} at once throughout."
        # Until the first step finishes the worker reserves est x safety x
        # PROVISIONAL_FACTOR, so the first wave is smaller than the steady
        # state (which can be as large as the smallest steps allow).
        first = max(1, int(room // (hi * DEFAULT_SAFETY * PROVISIONAL_FACTOR)))
        if min(n, first) < min(n, max(big, small)):
            effect += (" Until the first step has finished, fewer run at once "
                       "(possibly just one) while its real RAM use is measured; "
                       "with a large step that can take a long while.")
    else:
        effect = f"Up to {_steps(n)} at once, fewer whenever RAM is the limit."
    warnings = []
    other = total_gb - free_gb
    if free_room < budget and other >= 2:
        warnings.append(f"Other programs are using {other:.0f} GB right now, so "
                        f"only about {max(free_room, 0):.0f} GB of the "
                        f"{budget:.0f} GB can be used. Closing other programs "
                        f"lets more steps run at once.")
    if pct > 80:
        warnings.append("Above 80% leaves little room for anything else on "
                        "this computer.")
    return {"summary": summary, "effect": effect, "warnings": warnings}


def ear_line(name, done, total):
    if done == 0:
        return f"{name} ear:  {total} steps to run"
    if done >= total:
        return f"{name} ear:  complete ({total}/{total})"
    return f"{name} ear:  {total - done} steps to run ({done}/{total} done)"


def run_plan(left, right):
    """Combine two project_progress dicts. state is fresh / partial / complete,
    or error if a total is unknown."""
    if left["total"] is None or right["total"] is None:
        return {"state": "error", "done": 0, "total": 0, "left": 0}
    done = left["done"] + right["done"]
    total = left["total"] + right["total"]
    left_n = max(0, total - done)
    state = "fresh" if done == 0 else ("complete" if left_n == 0 else "partial")
    return {"state": state, "done": done, "total": total, "left": left_n}


def est_line(est_range):
    if est_range:
        lo, hi = (round(v, 1) for v in est_range)
        return f"RAM per step: {lo:g} to {hi:g} GB (NumCalc's estimate)"
    return "RAM per step: estimated when the run starts (takes a few seconds)"


def short_boundary(desc):
    """'admittance on Skin, Hair' -> 'skin + hair boundary' (describe_export_boundary)."""
    d = (desc or "").strip()
    if d.startswith("admittance on"):
        mats = [m.strip().lower() for m in d[len("admittance on"):].split(",") if m.strip()]
        return (" + ".join(mats) or "absorbing") + " boundary"
    if d == "rigid":
        return "rigid boundary"
    return "boundary unknown"


def project_line(name, res_mode, step, exports_dir, boundary_desc):
    """'Project head_only  -  Low-Res @ 150 Hz, up to 16.05 kHz, skin boundary'
    (range and step read from the export's parameters.json, else the plan)."""
    plan = frequency_plan(res_mode, step)
    max_hz, step_hz = plan["max_hz"], plan["step_hz"]
    try:
        with open(os.path.join(exports_dir, "Left_Project", "parameters.json")) as fh:
            p = json.load(fh)
        max_hz, step_hz = float(p["maxFrequency"]), float(p["frequencyStepSize"])
    except Exception:
        pass
    mode = resolution_mode(res_mode)["label"].split(" (")[0]
    return (f"Project {name}  -  {mode} @ {step_hz:g} Hz, up to "
            f"{max_hz / 1000:g} kHz, {short_boundary(boundary_desc)}")


def computing_text(seconds):
    """'about 31 hours' / 'about 40 minutes', or None when unknown."""
    if not seconds or seconds <= 0:
        return None
    if seconds < 3600:
        return f"about {max(1, round(seconds / 60))} minutes"
    return f"about {round(seconds / 3600)} hours"


def restart_confirm_text(done, total, computing_s):
    when = computing_text(computing_s)
    extra = f" ({when} of computing)" if when else ""
    return (f"Restarting deletes the results of all {done} finished frequency "
            f"steps in this project{extra}.\n\n"
            f"All {total} steps will then be simulated again from the beginning.\n\n"
            "This cannot be undone. SOFA files you already generated in the "
            "Output folder are not touched.")


def resume_hint(left):
    return f"If you only want to finish the remaining {left} steps, choose Resume instead."


def live_lock_info(project_dir):
    """(pid, started) of a live full-run lock on the project, else None."""
    try:
        with open(os.path.join(project_dir, LOCK_NAME), "r", encoding="utf-8") as fh:
            info = json.load(fh)
    except Exception:
        return None
    pid = info.get("pid") if isinstance(info, dict) else None
    if lock_holder_alive(pid):
        return pid, info.get("started", "unknown")
    return None
