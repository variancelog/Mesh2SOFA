"""Where Mesh2HRTF tool binaries (NumCalc, ...) may live (stdlib only, pure)."""
import os
import sys


def binary_candidates(root, tool_name, platform=None):
    """Candidate paths for a Mesh2HRTF tool under the Mesh2HRTF root folder:
    '<tool>.exe' on Windows, the bare '<tool>' on macOS/Linux."""
    plat = sys.platform if platform is None else platform
    name = f"{tool_name}.exe" if plat == "win32" else tool_name
    return [
        os.path.join(root, tool_name, "bin", name),
        os.path.join(root, "mesh2hrtf", tool_name, "bin", name),
        os.path.join(root, tool_name, name),
    ]
