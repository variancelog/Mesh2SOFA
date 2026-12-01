import argparse
import os
import sys
import shutil
import json
import re

# Mesh2HRTF's export_vtk writes "frequency_step_<N>.vtk" into
# <project>/Output2HRTF/vtk/<object>_<mode>/ and never clears that folder.
STEP_FILE_RE = re.compile(r"^frequency_step_(\d+)\.vtk$")


def ensure_mesh2hrtf_import(m2h_path):
    """Safely import mesh2hrtf from a user-specified path."""
    try:
        import mesh2hrtf as m2h
        print("[+] Mesh2HRTF library imported successfully.")
        return m2h
    except ImportError:
        print(f"[i] Library not found. Adding path: {m2h_path}")
        # Standard Mesh2HRTF directory structure
        sys.path.append(m2h_path)
        sys.path.append(os.path.dirname(m2h_path))

        try:
            import mesh2hrtf as m2h
            print("[+] Mesh2HRTF library imported successfully after path update.")
            return m2h
        except ImportError as e:
            print(f"[FATAL] Could not import mesh2hrtf. Check your path.\nError: {e}")
            sys.exit(1)


def get_freq_steps(proj_path, min_freq, max_freq):
    """Map a Hz range to Mesh2HRTF's 1-based frequency step indices.

    Returns ``(steps, step_to_freq)``. Step N is ``frequencies[N-1]`` of the
    export's parameters.json, in ASCENDING order: NumCalc solves "Step N" at
    the N-th frequency of NC.inp and writes it to be.out/be.N, and
    mesh2hrtf.export_vtk writes the data of be.N to frequency_step_N.vtk.
    (Verified against NC.out "Step N, Frequency = ..." and the be.N data.)
    """
    params_path = os.path.join(proj_path, "parameters.json")
    if not os.path.exists(params_path):
        print(f"[!] Warning: {params_path} not found.")
        return [], {}

    try:
        with open(params_path, 'r') as f:
            freqs = [float(x) for x in json.load(f).get("frequencies", [])]
    except Exception as e:
        print(f"[ERROR] Could not read frequencies from {params_path}: {e}")
        return [], {}

    step_to_freq = {i + 1: freq for i, freq in enumerate(freqs)
                    if min_freq <= freq <= max_freq}
    return sorted(step_to_freq), step_to_freq


def clear_dir(path):
    """Remove a folder tree if present. Returns an error string or None."""
    try:
        if os.path.exists(path):
            shutil.rmtree(path)
        return None
    except OSError as e:
        return f"could not clear {path} (is a file open in ParaView/Explorer?): {e}"


def freq_filename(freq):
    """Output name for one frequency, e.g. 600.0 -> '00600Hz.vtk'."""
    return f"{int(round(freq)):05d}Hz.vtk"


def collect_vtk_files(src_vtk_dir, dst_vtk_dir, step_to_freq):
    """Copy ONLY the requested steps from src to dst, renamed to <freq>Hz.vtk.

    Mesh2HRTF leaves files from earlier exports in its vtk folder, so copying
    the whole folder would carry stale, un-renamed frequency_step_N.vtk files
    (from a wider earlier range, or an earlier simulation) into the output.
    dst_vtk_dir is recreated from scratch. Returns (copied, missing_steps).
    Raises OSError if dst_vtk_dir cannot be cleared.
    """
    err = clear_dir(dst_vtk_dir)
    if err:
        raise OSError(err)
    os.makedirs(dst_vtk_dir)

    copied = 0
    found = set()
    for root, _dirs, files in os.walk(src_vtk_dir):
        rel = os.path.relpath(root, src_vtk_dir)
        for filename in files:
            m = STEP_FILE_RE.match(filename)
            if not m or int(m.group(1)) not in step_to_freq:
                continue
            step = int(m.group(1))
            out_dir = os.path.normpath(os.path.join(dst_vtk_dir, rel))
            os.makedirs(out_dir, exist_ok=True)
            shutil.copy2(os.path.join(root, filename),
                         os.path.join(out_dir, freq_filename(step_to_freq[step])))
            found.add(step)
            copied += 1
    missing = sorted(set(step_to_freq) - found)
    return copied, missing


def _range_text(step_to_freq):
    freqs = sorted(step_to_freq.values())
    return f"{freqs[0]:g}-{freqs[-1]:g} Hz" if freqs else "no frequencies"


def export_side(proj_path, side, output_dir, min_freq, max_freq, vtk_func):
    """Export and collect one ear. Returns (ok, message).

    Output/VTK/<side> has already been cleared by run_export, so a failed side
    is left empty rather than holding a previous batch.
    """
    print(f"\n=== Processing {side} Project: {os.path.basename(proj_path)} ===")
    steps, step_to_freq = get_freq_steps(proj_path, min_freq, max_freq)
    if not steps:
        return False, f"no simulated frequency lies in {min_freq:g}-{max_freq:g} Hz"
    print(f"--> {len(steps)} steps selected: {_range_text(step_to_freq)} "
          f"(steps {steps[0]}-{steps[-1]})")

    try:
        # frequency_steps is [first_step, last_step], 1-based, inclusive
        vtk_func(folder=proj_path, mode='pressure', dB=True,
                 frequency_steps=[steps[0], steps[-1]])
        print(f"[+] VTK export command successful for {side} ear.")
    except Exception as e:
        return False, f"Mesh2HRTF VTK export failed: {e}"

    src_vtk_dir = os.path.join(proj_path, "Output2HRTF", "vtk")
    if not os.path.isdir(src_vtk_dir):
        return False, f"no VTK output directory in {proj_path}"

    dst_vtk_dir = os.path.join(output_dir, "VTK", side)
    print(f"   --> Copying & renaming VTK files to: {dst_vtk_dir}")
    try:
        copied, missing = collect_vtk_files(src_vtk_dir, dst_vtk_dir, step_to_freq)
    except OSError as e:
        return False, str(e)
    if missing:
        return False, f"missing VTK files for steps {missing}"

    mapping_report = {
        "requested_range_hz": {"min": min_freq, "max": max_freq},
        "mesh2hrtf_step_range": {"min_step": steps[0], "max_step": steps[-1]},
        "total_files_expected": len(steps),
        "files_written": copied,
        "note": "frequency_step_N.vtk holds frequencies[N-1] (ascending, 1-based)",
        "step_to_freq_hz": step_to_freq,
    }
    try:
        with open(os.path.join(dst_vtk_dir, "step_to_freq_map.json"), 'w') as f:
            json.dump(mapping_report, f, indent=4)
    except OSError as e:
        print(f"   [!] Could not save step_to_freq_map.json: {e}")
    return True, f"{copied} files, {_range_text(step_to_freq)}"


def run_export(sides, output_dir, min_freq, max_freq, vtk_func):
    """Export every (proj_path, side) pair independently.

    Both Output/VTK/<side> folders are cleared FIRST, so after the run a side
    folder exists only if that side succeeded in this run (no stale batch next
    to a fresh one). Returns {side: (ok, message)}.
    """
    results = {}
    for _proj, side in sides:
        err = clear_dir(os.path.join(output_dir, "VTK", side))
        if err:
            results[side] = (False, err)
    for proj_path, side in sides:
        if side not in results:
            results[side] = export_side(proj_path, side, output_dir,
                                        min_freq, max_freq, vtk_func)
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Export Mesh2HRTF simulation results to VTK format.")
    parser.add_argument("--left", required=True, help="Path to Left Project folder")
    parser.add_argument("--right", required=True, help="Path to Right Project folder")
    parser.add_argument("--m2h_path", required=True, help="Root path to Mesh2HRTF")
    parser.add_argument("--output", required=True, help="Main project Output folder")
    parser.add_argument("--min_freq", type=float, required=True, help="Minimum frequency (Hz)")
    parser.add_argument("--max_freq", type=float, required=True, help="Maximum frequency (Hz)")
    args = parser.parse_args(argv)

    print(f"--> Requested frequency range: {args.min_freq:g} Hz to {args.max_freq:g} Hz")

    m2h = ensure_mesh2hrtf_import(args.m2h_path)
    vtk_func = getattr(m2h, 'vtk_export', getattr(m2h, 'export_vtk', None))
    if not vtk_func:
        print("[FATAL] Could not find 'vtk_export' or 'export_vtk' in mesh2hrtf package.")
        sys.exit(1)

    results = run_export([(args.left, "Left"), (args.right, "Right")],
                         args.output, args.min_freq, args.max_freq, vtk_func)

    print("")
    for side, (ok, msg) in results.items():
        print(f"[RESULT] {side}: {'OK' if ok else 'FAILED'} - {msg}")
    if not all(ok for ok, _ in results.values()):
        print("[ERROR] VTK export finished with problems (see above).")
        sys.exit(1)
    print("[SUCCESS] VTK export workflow complete.")


if __name__ == "__main__":
    main()
