"""
Solver executable + potentialFoam preprocessing selection.

Drop these functions into the prototype script (they rely on the existing
read_foam_entry helper) or import this module alongside it.
"""

from pathlib import Path
import re
import shlex
import subprocess


# ============================================================
# CONFIGURATION
# ============================================================

# potentialFoam solves for an incompressible potential flow, so it is only
# a sensible initialiser for incompressible solvers.
POTENTIAL_FOAM_MODULES = {
    "incompressibleFluid"          # foamRun solver module (OpenFOAM 11+)
}

POTENTIAL_FOAM_LEGACY_APPS = {
    "simpleFoam",                  # legacy executables (OpenFOAM <= 10, ESI)
    "pimpleFoam",
    "pisoFoam"
}


# ============================================================
# HELPERS
# ============================================================

def read_foam_entry(dictionary_path, entry):
    """Read an entry value from an OpenFOAM dictionary (same as prototype)."""

    try:
        result = subprocess.run(
            ["foamDictionary", str(dictionary_path), "-entry", entry, "-value"],
            capture_output=True,
            text=True
        )
    except FileNotFoundError:
        return None

    if result.returncode != 0:
        return None

    return result.stdout.strip()


def foam_entry_exists(dictionary_path, entry):
    """
    True/False if the entry exists, None if foamDictionary is unavailable.
    Works for sub-dictionaries too (no -value flag).
    """

    try:
        result = subprocess.run(
            ["foamDictionary", str(dictionary_path), "-entry", entry],
            capture_output=True,
            text=True
        )
    except FileNotFoundError:
        return None

    return result.returncode == 0


def find_time_directories(case_path):
    """Return numeric time directories > 0, sorted."""

    times = []

    for path in Path(case_path).iterdir():
        if not path.is_dir():
            continue
        try:
            value = float(path.name)
        except ValueError:
            continue
        if value > 0:
            times.append(value)

    return sorted(times)


# ============================================================
# EXECUTABLE SELECTION
# ============================================================

def find_executable(case_path):
    """
    Decide which executable runs the case, based on controlDict:

      regionSolvers present -> foamMultiRun   (multi-region, OpenFOAM 11+)
      solver present        -> foamRun        (single-region module, 11+)
      application only      -> that app       (legacy, e.g. simpleFoam)
    """

    control_dict = Path(case_path) / "system" / "controlDict"

    if not control_dict.is_file():
        return {
            "status": "unknown",
            "reason": "controlDict not found"
        }

    # Multi-region cases
    if foam_entry_exists(control_dict, "regionSolvers"):
        return {
            "status": "detected",
            "style": "modular",
            "executable": "foamMultiRun",
            "solver_module": None,
            "reason": "regionSolvers entry in controlDict"
        }

    # Single-region modular solver
    module = read_foam_entry(control_dict, "solver")

    if module:
        return {
            "status": "detected",
            "style": "modular",
            "executable": "foamRun",
            "solver_module": module,
            "reason": "solver entry in controlDict"
        }

    # Legacy application
    application = read_foam_entry(control_dict, "application")

    if application:
        return {
            "status": "detected",
            "style": "legacy",
            "executable": application,
            "solver_module": None,
            "reason": "application entry in controlDict"
        }

    return {
        "status": "unknown",
        "reason": "No solver, regionSolvers or application entry in controlDict"
    }


# ============================================================
# ALLRUN INSPECTION
# ============================================================

def find_potential_foam_in_allrun(case_path):
    """
    Look for a potentialFoam call in the case's Allrun scripts.
    Tutorials encode the intended workflow there, including flags.
    """

    for script_name in ("Allrun", "Allrun.pre"):

        script = Path(case_path) / script_name

        if not script.is_file():
            continue

        for line in script.read_text(errors="ignore").splitlines():

            line = line.split("#", 1)[0].strip()

            match = re.search(r"\bpotentialFoam\b(.*)", line)

            if not match:
                continue

            try:
                args = shlex.split(match.group(1))
            except ValueError:
                args = match.group(1).split()

            # Drop shell redirections / trailing operators
            args = [
                arg for arg in args
                if not arg.startswith((">", "2>", "|", "&", ";"))
            ]

            return {
                "found": True,
                "script": script_name,
                "args": args,
                "parallel": "runParallel" in line
            }

    return {"found": False}


# ============================================================
# POTENTIALFOAM DECISION
# ============================================================

def decide_potential_foam(case_path, executable_info, user_override=None):
    """
    Decide whether to run potentialFoam before the main solver.

    Order of precedence:
      1. Explicit user override (True / False)
      2. Allrun calls potentialFoam -> follow it (with its flags)
      3. Solver is not incompressible -> skip
      4. fvSolution lacks potentialFlow dict -> skip (it would fail)
      5. Restart from an existing later time -> skip (would reset fields)
      6. Otherwise -> run with default flags
    """

    case_path = Path(case_path)

    def decision(run, reason, args=None, source="heuristic"):
        return {
            "run": run,
            "args": args or [],
            "source": source,
            "reason": reason
        }

    # 1. User override
    if user_override is not None:
        return decision(
            user_override,
            "Set explicitly by user",
            source="user"
        )

    # 2. Allrun
    allrun = find_potential_foam_in_allrun(case_path)

    if allrun["found"]:
        return decision(
            True,
            f"potentialFoam is called in {allrun['script']}",
            args=allrun["args"],
            source="allrun"
        )

    # 3. Solver applicability
    if executable_info.get("status") != "detected":
        return decision(False, "Executable unknown, cannot judge applicability")

    module = executable_info.get("solver_module")
    executable = executable_info.get("executable")

    incompressible = (
        module in POTENTIAL_FOAM_MODULES
        or executable in POTENTIAL_FOAM_LEGACY_APPS
    )

    if not incompressible:
        return decision(
            False,
            f"potentialFoam not applicable to {module or executable}"
        )

    # 4. Required fvSolution settings
    fv_solution = case_path / "system" / "fvSolution"

    if not fv_solution.is_file():
        return decision(False, "fvSolution not found")

    has_potential_flow = foam_entry_exists(fv_solution, "potentialFlow")

    if has_potential_flow is None:
        return decision(False, "foamDictionary not found, cannot check fvSolution")

    if not has_potential_flow:
        return decision(
            False,
            "No potentialFlow dict in fvSolution (potentialFoam would fail)"
        )

    # 5. Restart check: potentialFoam would overwrite developed fields
    control_dict = case_path / "system" / "controlDict"
    start_from = read_foam_entry(control_dict, "startFrom")

    if start_from == "latestTime" and find_time_directories(case_path):
        return decision(
            False,
            "Restarting from an existing later time, fields already initialised"
        )

    # 6. Default
    return decision(
        True,
        "Incompressible solver with potentialFlow settings in fvSolution"
    )


# ============================================================
# RUN SEQUENCE
# ============================================================

def build_run_sequence(mesh_workflow_result, potential_foam, executable_info):
    """Combine mesh workflow, preprocessing and solver into one ordered list."""

    if executable_info.get("status") != "detected":
        return {
            "status": "unknown_executable",
            "sequence": []
        }

    if mesh_workflow_result["status"] not in ("ready", "reuse_existing"):
        return {
            "status": "mesh_not_ready",
            "sequence": []
        }

    sequence = list(mesh_workflow_result["workflow"])

    if potential_foam["run"]:
        sequence.append(" ".join(["potentialFoam", *potential_foam["args"]]))

    sequence.append(executable_info["executable"])

    return {
        "status": "ready",
        "sequence": sequence
    }