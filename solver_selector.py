"""
solver_selector.py:database driven solver and preprocessing selection for OpenFOAM cases.

    facts=gather_case_facts(case_path, db)      # read the case
    selection=select_solver(facts, db)              # check against database
    plan=build_run_sequence(mesh_workflow_result, selection)

All case knowledge is defined in solver_database.json. This file only gathers
facts and evaluates the database rules against them.

this file was heavily vibecoded
"""

from fnmatch import fnmatch
from pathlib import Path
import json
import os
import re
import shlex
import subprocess


#load data base
def load_database(path=None):

    path = Path(path) if path else Path(__file__).with_name("solver_database.json")

    with open(path) as handle:
        return json.load(handle)


#foam dict helper func
def read_foam_entry(dictionary_path, entry):
    """Entry value as a string, or None if missing/unreadable."""

    if not Path(dictionary_path).is_file():
        return None

    try:
        result = subprocess.run(
            ["foamDictionary", str(dictionary_path), "-entry", entry, "-value"],
            capture_output=True, text=True
        )
    except FileNotFoundError:
        return None

    return result.stdout.strip() if result.returncode == 0 else None


def foam_entry_exists(dictionary_path, entry):
    """True /False, or None if foamDictionary is unavailable."""

    if not Path(dictionary_path).is_file():
        return False

    try:
        result = subprocess.run(
            ["foamDictionary", str(dictionary_path), "-entry", entry],
            capture_output=True, text=True
        )
    except FileNotFoundError:
        return None

    return result.returncode == 0


#Collects all information obtained
def _referenced_paths_and_entries(db):
    """Every file and dictionary entry mentioned anywhere in the database."""

    files, entries = set(), set()

    blocks = [s.get("requires", {}) for s in db["solvers"].values()]
    blocks += [s.get("requires", {}) for s in db["preprocessing"].values()]
    blocks += [r["then"].get("requires", {}) for r in db.get("rules", [])]

    for block in blocks:
        for group in block.get("files", []):
            files.update([group] if isinstance(group, str) else group)
        for item in block.get("entries", []):
            files.add(item["file"])
            entries.add((item["file"], item["entry"]))

    return files, entries


def _initial_fields(case_path):
    """Field names in 0/ (falls back to 0.orig/). None if neither exists."""

    for name in ("0", "0.orig"):
        folder = case_path / name
        if folder.is_dir():
            return sorted(
                path.name.removesuffix(".gz")
                for path in folder.iterdir()
                if path.is_file()
            )

    return None


def _later_time_directories(case_path):
    times=[]

    for path in case_path.iterdir():
        try:
            value = float(path.name)
        except ValueError:
            continue
        if path.is_dir() and value > 0:
            times.append(value)

    return sorted(times)


def _time_treatment(case_path, db):

    raw = read_foam_entry(case_path / "system" / "fvSchemes", "ddtSchemes/default")

    if not raw:
        return None, None

    words = [w for w in raw.replace(";", " ").split() if w != "bounded"]
    scheme = words[0] if words else None

    return scheme, db["ddt_schemes"].get(scheme)


def _flow_regime(case_path, fields):

    constant = case_path / "constant"
    physical = constant / "physicalProperties"
    transport = constant / "transportProperties"

    # Multiphase: declared phases, or phase-fraction fields
    for dictionary in (physical, transport):
        if foam_entry_exists(dictionary, "phases"):
            return "multiphase"
    if fields and any(fnmatch(f, "alpha.*") for f in fields):
        return "multiphase"

    # Compressible: thermophysical model present
    if (constant / "thermophysicalProperties").is_file():
        return "compressible"
    if foam_entry_exists(physical, "thermoType"):
        return "compressible"

    # Incompressible: kinematic viscosity model present
    for dictionary in (physical, transport):
        if foam_entry_exists(dictionary, "viscosityModel") or foam_entry_exists(dictionary, "nu"):
            return "incompressible"

    return None


def _declared_solver(case_path):
    """The module that the case itself asks for in controlDict."""

    control_dict = case_path / "system" / "controlDict"

    if foam_entry_exists(control_dict, "regionSolvers"):
        return "modular", None, True

    module = read_foam_entry(control_dict, "solver")
    if module:
        return "modular", module, False

    application = read_foam_entry(control_dict, "application")
    if application == "foamRun":
        return "modular", None, False
    if application:
        return "legacy", application, False

    # Nothing declared: infer style from the sourced OpenFOAM version
    version = os.environ.get("WM_PROJECT_VERSION", "")
    if version.startswith("v"):
        return "legacy", None, False          # ESI / openfoam.com, for legacy versions
    if version.split(".")[0].isdigit():
        return ("modular" if int(version.split(".")[0]) >= 11 else "legacy"), None, False

    return None, None, False


def _allrun_calls(case_path, step_names):
    """Find preprocessing steps called in Allrun scripts, with their flags."""

    calls = {}

    for script_name in ("Allrun", "Allrun.pre"):

        script = case_path / script_name
        if not script.is_file():
            continue

        for line in script.read_text(errors="ignore").splitlines():

            line = line.split("#", 1)[0].strip()

            for step in step_names:
                match = re.search(rf"\b{re.escape(step)}\b(.*)", line)
                if not match or step in calls:
                    continue
                try:
                    args = shlex.split(match.group(1))
                except ValueError:
                    args = match.group(1).split()
                calls[step] = {
                    "args": [a for a in args if not a.startswith((">", "2>", "|", "&", ";"))],
                    "parallel": "runParallel" in line,
                    "script": script_name
                }

    return calls


def gather_case_facts(case_path, db):
    """Collect every case parameter the database rules can refer to."""

    case_path = Path(case_path).expanduser().resolve()
    momentum = case_path / "constant" / "momentumTransport"
    if not momentum.is_file():
        momentum = case_path / "constant" / "turbulenceProperties"

    simulation_type = read_foam_entry(momentum, "simulationType")
    turbulence_model = None
    if simulation_type in ("RAS", "LES"):
        turbulence_model = read_foam_entry(momentum, f"{simulation_type}/model")

    ddt_scheme, time_treatment = _time_treatment(case_path, db)
    fields = _initial_fields(case_path)
    style, declared, multi_region = _declared_solver(case_path)

    start_from = read_foam_entry(case_path / "system" / "controlDict", "startFrom")
    restart = start_from == "latestTime" and bool(_later_time_directories(case_path))

    files, entries = _referenced_paths_and_entries(db)

    return {
        "case_path": str(case_path),
        "style": style,
        "declared_solver": declared,
        "multi_region": multi_region,
        "flow_regime": _flow_regime(case_path, fields),
        "simulation_type": simulation_type,
        "turbulence_model": turbulence_model,
        "ddt_scheme": ddt_scheme,
        "time_treatment": time_treatment,
        "restart": restart,
        "fields": fields,
        "files": {f: (case_path / f).is_file() for f in sorted(files)},
        "entries": {
            f"{file}::{entry}": foam_entry_exists(case_path / file, entry)
            for file, entry in sorted(entries)
        },
        "allrun": _allrun_calls(case_path, list(db["preprocessing"]))
    }


# ============================================================
# RULE EVALUATION (pure: works only on facts + database)
# ============================================================

def check_conditions(conditions, facts):
    """Parameter conditions, e.g. time_treatment must be one of [...]."""

    errors, warnings = [], []

    for key, allowed in conditions.items():
        value = facts.get(key)
        if value is None:
            warnings.append(f"{key} unknown, could not verify (allowed: {allowed})")
        elif value not in allowed:
            errors.append(f"{key} is '{value}', needs one of {allowed}")

    return errors, warnings


def check_requirements(requires, facts):
    """Dependency checks: fields in 0/, files, dictionary entries."""

    errors, warnings = [], []

    fields = facts.get("fields")
    for pattern in requires.get("fields", []):
        if fields is None:
            errors.append(f"no 0/ directory, field '{pattern}' missing")
        elif not any(fnmatch(name, pattern) for name in fields):
            errors.append(f"missing field 0/{pattern}")

    for group in requires.get("files", []):
        group = [group] if isinstance(group, str) else group
        if not any(facts["files"].get(path) for path in group):
            errors.append(f"missing file {' or '.join(group)}")

    for item in requires.get("entries", []):
        state = facts["entries"].get(f"{item['file']}::{item['entry']}")
        if state is None:
            warnings.append(f"could not check {item['entry']} in {item['file']}")
        elif not state:
            errors.append(f"missing '{item['entry']}' in {item['file']}")

    return errors, warnings


def _matches(selector, facts):
    """True if every key in an 'if' / 'skip_if' block matches the facts."""

    return all(facts.get(key) in allowed for key, allowed in selector.items())


def evaluate_case_rules(facts, db):
    """Solver-independent checks: cross-parameter rules and turbulence model."""

    errors, warnings = [], []

    for rule in db.get("rules", []):
        if not _matches(rule["if"], facts):
            continue
        e, w = check_conditions(rule["then"].get("conditions", {}), facts)
        e2, w2 = check_requirements(rule["then"].get("requires", {}), facts)
        errors += [f"{rule['message']}: {msg}" for msg in e + e2]
        warnings += w + w2

    simulation_type = facts.get("simulation_type")
    model = facts.get("turbulence_model")

    if simulation_type in ("RAS", "LES"):
        info = db["turbulence_models"].get(model)
        if model is None:
            warnings.append(f"{simulation_type} model could not be read")
        elif info is None:
            warnings.append(f"turbulence model '{model}' not in database, fields not checked")
        else:
            if info["type"] != simulation_type:
                errors.append(f"'{model}' is a {info['type']} model but simulationType is {simulation_type}")
            e, w = check_requirements({"fields": info["fields"]}, facts)
            errors += [f"{model}: {msg}" for msg in e]
            warnings += w

    return errors, warnings


def evaluate_solver(name, entry, facts):

    errors, warnings = check_conditions(entry.get("conditions", {}), facts)
    e, w = check_requirements(entry.get("requires", {}), facts)

    return {
        "solver": name,
        "style": entry["style"],
        "executable": entry["executable"],
        "priority": entry.get("priority", 99),
        "compatible": not (errors + e),
        "errors": errors + e,
        "warnings": warnings + w
    }


def plan_preprocessing(solver_name, facts, db, overrides=None):
    """Decide each preprocessing step, in database order."""

    overrides = overrides or {}
    plan = []

    steps = sorted(db["preprocessing"].items(), key=lambda item: item[1].get("order", 99))

    for name, step in steps:

        allrun = facts["allrun"].get(name)
        errors, warnings = check_requirements(step.get("requires", {}), facts)

        def add(run, reason, source, args=None):
            plan.append({
                "step": name,
                "run": run,
                "args": args if args is not None else step.get("default_args", []),
                "source": source,
                "reason": reason,
                "warnings": warnings + (errors if run else [])
            })

        if name in overrides:
            add(bool(overrides[name]), "set by user", "user")
        elif allrun:
            add(True, f"called in {allrun['script']}", "allrun", allrun["args"])
        elif solver_name not in step.get("applies_to_solvers", []):
            add(False, f"not applicable to {solver_name}", "database")
        elif errors:
            add(False, "; ".join(errors), "database")
        elif step.get("skip_if") and _matches(step["skip_if"], facts):
            add(False, f"skip condition met: {step['skip_if']}", "database")
        else:
            add(True, "solver and dependencies match database", "database")

    return plan


#select solver
def select_solver(facts, db, preprocessing_overrides=None):

    if facts.get("multi_region"):
        return {"status": "unsupported", "reason": "multi-region (foamMultiRun) not implemented"}

    case_errors, case_warnings = evaluate_case_rules(facts, db)

    results = {
        name: evaluate_solver(name, entry, facts)
        for name, entry in db["solvers"].items()
        if facts.get("style") in (None, entry["style"])
    }

    compatible = sorted(
        (r for r in results.values() if r["compatible"]),
        key=lambda r: r["priority"]
    )

    declared = facts.get("declared_solver")

    if declared:
        if declared not in db["solvers"]:
            return {
                "status": "unknown_solver",
                "reason": f"'{declared}' is declared in controlDict but not in the database",
                "case_errors": case_errors,
                "case_warnings": case_warnings
            }
        chosen = results.get(declared) or evaluate_solver(declared, db["solvers"][declared], facts)
        status = "ready" if chosen["compatible"] else "incompatible"
        source = "controlDict"
    elif compatible:
        chosen = compatible[0]
        status = "suggested"
        source = "database"
    else:
        chosen = None
        status = "no_match"
        source = None

    if case_errors and status in ("ready", "suggested"):
        status = "blocked"

    selection = {
        "status": status,
        "source": source,
        "solver": chosen["solver"] if chosen else None,
        "executable": chosen["executable"] if chosen else None,
        "command": None,
        "errors": case_errors + (chosen["errors"] if chosen else []),
        "warnings": case_warnings + (chosen["warnings"] if chosen else []),
        "alternatives": [r["solver"] for r in compatible if not chosen or r["solver"] != chosen["solver"]],
        "rejected": {r["solver"]: r["errors"] for r in results.values() if not r["compatible"]},
        "preprocessing": []
    }

    if chosen:
        if chosen["style"] == "modular" and source != "controlDict":
            selection["command"] = ["foamRun", "-solver", chosen["solver"]]
        else:
            selection["command"] = [chosen["executable"]]
        selection["preprocessing"] = plan_preprocessing(
            chosen["solver"], facts, db, preprocessing_overrides
        )

    return selection


def build_run_sequence(mesh_workflow_result, selection):
    """Mesh workflow + preprocessing + solver, in order."""

    if mesh_workflow_result["status"] not in ("ready", "reuse_existing"):
        return {"status": "mesh_not_ready", "sequence": []}

    if selection["status"] not in ("ready", "suggested"):
        return {"status": f"solver_{selection['status']}", "sequence": []}

    sequence = list(mesh_workflow_result["workflow"])
    sequence += [" ".join([p["step"], *p["args"]]) for p in selection["preprocessing"] if p["run"]]
    sequence.append(" ".join(selection["command"]))

    return {"status": "ready", "sequence": sequence}