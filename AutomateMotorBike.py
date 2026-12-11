from pathlib import Path
import os
import re
import shlex
import subprocess
import argparse
from solver_selector import (load_database,gather_case_facts,select_solver,build_run_sequence)


#######################################################################
# CONFIGURATION########################################################
#######################################################################
SUPPORTED_MESHING = [
    "blockMeshDict",
    "snappyHexMeshDict",
    "surfaceFeaturesDict"
]
SUPPORTED_TURBULENCE_MODELS = [
    "RAS",
    "LES",
    "laminar"
]
#Mesh tool are the default dictionary name in system/
MESH_TOOLS = {
    "blockMesh": "blockMeshDict",
    "snappyHexMesh": "snappyHexMeshDict",
    "surfaceFeatures": "surfaceFeaturesDict"
}
#optional parameter
ALLRUN_SCRIPTS = [
    "Allrun",
    "Allrun.pre"
]
##################################################################
def confirm(question):
    try:
        answer=input(question)
    except EOFError:
        #no terminal to answer from(e.g. run from a script or pipe)
        return False
    return answer.strip().lower() in ("y", "yes")
##################################################################
#Read an entry from an OpenFOAM dictionary########################
def read_foam_entry(dictionary_path, entry):
    
    #uses OpenFOAM utiliity to parse

    try:
        result = subprocess.run(
            [
                "foamDictionary",
                str(dictionary_path),
                "-entry", entry,
                "-value"
            ],
            capture_output=True,
            text=True
        )

    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()
###################################################################

##################################################################
#find simulation type and turbulence model
#################################################################
def find_turbulence_model(momentum_file, simulation_type):
#Find turbulence model 
    if simulation_type=="RAS":
        entry="RAS/model"
    elif simulation_type=="LES":
        entry="LES/model"
    elif simulation_type == "laminar":
        return None
    #turbulence type not applicable
    else:
        return None
    return read_foam_entry(momentum_file, entry)


def find_simulation_type(case_path):

    case_path=Path(case_path).expanduser().resolve()
    if not case_path.is_dir():
        return {
            "status": "error",
            "reason": "Case folder doesn't exist"
        }

    momentum_file = (
        case_path/"constant"/"momentumTransport")

    if not momentum_file.is_file():
        return {
            "status": "unknown",
            "reason": "momentumTransport file not found"
        }

    try:
        result = subprocess.run(
            [
                "foamDictionary",
                str(momentum_file),
                "-entry", "simulationType",
                "-value"
            ],
            capture_output=True,
            text=True,
            check=True
        )

    except FileNotFoundError:
        return {
            "status": "error",
            "reason": "foamDictionary not found. Check OpenFOAM environment or PATH"
        }

    except subprocess.CalledProcessError as error:
        return {
            "status": "unknown",
            "reason": error.stderr.strip()
            or "Could not read simulationType"
        }

    simulation_type = result.stdout.strip()

    if simulation_type not in SUPPORTED_TURBULENCE_MODELS:
        return {
            "status": "unsupported",
            "simulation_type": simulation_type,
            "reason": "Simulation type not implemented"
        }

    model = find_turbulence_model(
        momentum_file,
        simulation_type
    )

    return {
        "status": "detected",
        "simulation_type": simulation_type,
        "turbulence_model": model
    }

#find time treatement
def find_time_treatment(case_path):

    fv_schemes = (
        Path(case_path) / "system" / "fvSchemes"
    )

    if not fv_schemes.is_file():
        return {
            "status": "unknown",
            "reason": "fvSchemes not found"
        }

    raw_scheme = read_foam_entry(
        fv_schemes,
        "ddtSchemes/default"
    )

    if not raw_scheme:
        return {
            "status": "unknown",
            "reason": "Could not read ddtSchemes/default"
        }

    scheme = raw_scheme.split()[0]

    if scheme == "steadyState":
        treatment = "steady"

    elif scheme in (
        "Euler",
        "backward",
        "CrankNicolson"
    ):
        treatment = "transient"

    elif scheme == "localEuler":
        treatment = "pseudo-transient"

    else:
        treatment = "unknown"

    return {
        "status": "detected",
        "ddt_scheme": scheme,
        "time_treatment": treatment
    }


#find solver module from declaration in controlDict
def find_solver_module(case_path):

    control_dict = (
        Path(case_path) / "system" / "controlDict"
    )

    if not control_dict.is_file():
        return {
            "status": "unknown",
            "reason": "controlDict not found"
        }

    module = read_foam_entry(
        control_dict,
        "solver"
    )

    if not module:
        return {
            "status": "unknown",
            "reason": "Could not read solver entry"
        }

    return {
        "status": "detected",
        "solver_module": module
    }


#validates mesh
def check_mesh(case_path):

    case_path=Path(case_path)

    mesh_path=(
        case_path/"constant"/"polyMesh"
    )

    required_files = [
        "points",
        "faces",
        "owner",
        "neighbour",
        "boundary"
    ]

    #check whether polyMesh exists
    if not mesh_path.is_dir():
        return {
            "file_status": "missing",
            "mesh_status": "not_checked",
            "missing": required_files
        }

    #check individual mesh files(compressed files .gz included too)
    missing_files = [
        filename
        for filename in required_files
        if not (mesh_path / filename).is_file()
        and not (mesh_path / f"{filename}.gz").is_file()
    ]

    if missing_files:
        return {
            "file_status": "incomplete",
            "mesh_status": "not_checked",
            "missing": missing_files
        }

    #Run checkMesh
    try:
        result = subprocess.run(
            ["checkMesh"],
            cwd=case_path,
            capture_output=True,
            text=True
        )

    except FileNotFoundError:
        return {
            "file_status": "present",
            "mesh_status": "not_checked",
            "reason": "checkMesh not found"
        }

    output = result.stdout + result.stderr

    mesh_ok = (
        "Mesh OK." in output
        and result.returncode == 0
    )

    return {
        "file_status": "present",
        "mesh_status": "valid" if mesh_ok else "invalid",
        "missing": [],
        "mesh_ok": mesh_ok
    }


# ============================================================
# MESH DICTIONARY LOCATION
# ============================================================

def expand_foam_path(raw_path, case_path):
    
    #Expand $VAR and ~ in a path taken from an Allrun script so it becomes absolute
    #Returns path, unresolved_variables

    environment = dict(os.environ)

    #fallback when Python runs without the OpenFOAM environment sourced
    #but WM_PROJECT_DIR is known
    if "FOAM_TUTORIALS" not in environment and "WM_PROJECT_DIR" in environment:
        environment["FOAM_TUTORIALS"] = str(
            Path(environment["WM_PROJECT_DIR"]) / "tutorials"
        )

    unresolved = []

    def substitute(match):
        name = match.group(1) or match.group(2)
        if name in environment:
            return environment[name]
        unresolved.append(name)
        return match.group(0)

    expanded = re.sub(r"\$\{(\w+)\}|\$(\w+)", substitute, raw_path)
    path = Path(os.path.expanduser(expanded))

    if not path.is_absolute():
        path = Path(case_path) / path

    return path, unresolved

#checks if mesh path exists in Allrun
def find_allrun_dict_options(case_path):
    case_path = Path(case_path)
    options = {}

    for script_name in ALLRUN_SCRIPTS:

        script = case_path / script_name

        if not script.is_file():
            continue

        for line in script.read_text(errors="ignore").splitlines():

            line = line.split("#", 1)[0].strip()

            if not line:
                continue

            try:
                tokens = shlex.split(line)
            except ValueError:
                tokens = line.split()

            for tool in MESH_TOOLS:

                if tool not in tokens or tool in options:
                    continue

                tool_index = tokens.index(tool)

                if "-dict" not in tokens[tool_index:]:
                    continue

                dict_index = tokens.index("-dict", tool_index)

                if dict_index + 1 < len(tokens):
                    options[tool] = {
                        "raw": tokens[dict_index + 1],
                        "script": script_name
                    }

    return options


def locate_mesh_dictionaries(case_path):
    #Work out which dictionary each mesh tool will use

    #Order of precedence:
    #1. '-dict <path>' given in Allrun (if the file exists)
    #2. system/<tool>Dict in the case

    case_path = Path(case_path)
    allrun_options = find_allrun_dict_options(case_path)

    located = {}

    for tool, dict_name in MESH_TOOLS.items():

        entry = {
            "path": None,
            "source": None,
            "args": [],
            "allrun_dict": None,
            "error": None
        }

        #Allrun -dict option
        if tool in allrun_options:

            raw = allrun_options[tool]["raw"]
            path, unresolved = expand_foam_path(raw, case_path)

            #folder passed to -dict means "<folder>/<tool>Dict"
            if path.is_dir():
                path = path / dict_name

            entry["allrun_dict"] = raw

            if path.is_file():
                entry["path"] = path
                entry["source"] = allrun_options[tool]["script"]
                entry["args"] = ["-dict", str(path)]

            elif unresolved:
                entry["error"] = (
                    f"Could not expand {', '.join('$' + v for v in unresolved)} "
                    f"in '{raw}'. Source the OpenFOAM environment first"
                )

            else:
                entry["error"] = f"'{raw}' from Allrun not found ({path})"

        #Default location in system/
        default_path = case_path/"system"/dict_name

        if entry["path"] is None and default_path.is_file():
            entry["path"] = default_path
            entry["source"] = "system"

        located[tool] = entry

    return located

#inspect mesh dicts
def inspect_mesh_dictionaries(case_path):

    case_path = Path(case_path)

    located = locate_mesh_dictionaries(case_path)

    results = {}

    #dictionary availability
    for tool, dict_name in MESH_TOOLS.items():

        info = located[tool]

        results[dict_name] = {
            "available": info["path"] is not None,
            "path": str(info["path"]) if info["path"] else None,
            "source": info["source"],
            "args": info["args"],
            "allrun_dict": info["allrun_dict"],
            "error": info["error"],
            "dependencies": [],
            "settings": {}
        }

   
    #inspect snappyHexMeshDict

    snappy_path = located["snappyHexMesh"]["path"]

    if snappy_path:

        geometry_text = read_foam_entry(
            snappy_path,
            "geometry"
        )

        if geometry_text:

            geometry_files = re.findall(
                r'\bfile\s+"?([^"\s;]+)"?\s*;',
                geometry_text
            )

            results["snappyHexMeshDict"]["dependencies"] = (
                geometry_files
            )

        #extract relevant settings
        for setting in [
            "castellatedMesh",
            "snap",
            "addLayers",
            "features"
        ]:

            setting_value = read_foam_entry(
                snappy_path,
                setting
            )

            if setting_value is not None:
                results["snappyHexMeshDict"]["settings"][setting] = (
                    setting_value
                )

    
    #inspect surfaceFeaturesDict
    surface_path = located["surfaceFeatures"]["path"]

    if surface_path:

        surfaces = read_foam_entry(
            surface_path,
            "surfaces"
        )

        if surfaces is not None:
            results["surfaceFeaturesDict"]["settings"]["surfaces"] = (
                surfaces
            )

    return results


#check if geometry dependancies exist
def check_geometry_dependencies(case_path, geometry_files):

    case_path = Path(case_path)

    missing_files = []
    existing_files = []

    if not geometry_files:
        return {
            "status": "complete",
            "existing": [],
            "missing": []
        }

    for filename in geometry_files:

        matches = [
            path
            for path in case_path.rglob("*")
            if path.is_file()
            and path.name.removesuffix(".gz") == filename
        ]

        if matches:

            existing_files.append({
                "filename": filename,
                "path": str(matches[0])
            })

        else:
            missing_files.append(filename)

    return {
        "status": "complete" if not missing_files else "missing",
        "existing": existing_files,
        "missing": missing_files
    }


#mesh workflow resolve
def mesh_command(tool, mesh_info):
    """Tool name plus its -dict option when the dictionary is outside system/."""

    args = mesh_info[MESH_TOOLS[tool]]["args"]

    return shlex.join([tool, *args])


def resolve_mesh_workflow(
    case_path,
    mesh_status,
    remesh_requested,
    mesh_info,
    geometry_status
):

    case_path = Path(case_path)
    workflow = []

    #reuse existing valid mesh
    if mesh_status == "valid" and not remesh_requested:
        return {
            "status": "reuse_existing",
            "workflow": []
        }

    #check dictionary availability
    block_mesh = mesh_info["blockMeshDict"]["available"]
    snappy = mesh_info["snappyHexMeshDict"]["available"]
    surface = mesh_info["surfaceFeaturesDict"]["available"]

    #dictionaries named in Allrun but not found
    broken = {
        name: info["error"]
        for name, info in mesh_info.items()
        if info["error"] and not info["available"]
    }

    #check required dictionaries
    if not block_mesh:

        if "blockMeshDict" in broken:
            return {
                "status": "missing_dictionary",
                "missing": broken,
                "workflow": []
            }

        return {
            "status": "unsupported",
            "workflow": []
        }

    #blockMesh only cases
    if not snappy:

        if "snappyHexMeshDict" in broken:
            return {
                "status": "missing_dictionary",
                "missing": broken,
                "workflow": []
            }

        return {
            "status": "ready",
            "workflow": [
                mesh_command("blockMesh", mesh_info),
                "checkMesh"
            ]
        }

    #Check geometry dependencies
    if geometry_status["missing"]:
        return {
            "status": "missing_geometry",
            "missing": geometry_status["missing"],
            "workflow": []
        }

    #Check feature extraction dependencies
    features = (
        mesh_info["snappyHexMeshDict"]["settings"].get(
            "features", ""
        )
    )

    feature_files = re.findall(
        r'file\s+"([^"]+\.eMesh)"',
        features
    )

    if feature_files:

        feature_status = check_geometry_dependencies(
            case_path,
            feature_files
        )

        if feature_status["missing"]:

            if surface:
                workflow.append(
                    mesh_command("surfaceFeatures", mesh_info)
                )

            else:
                return {
                    "status": "missing_feature_configuration",
                    "missing": feature_status["missing"],
                    "workflow": []
                }

    #Generate background mesh
    workflow.append(mesh_command("blockMesh", mesh_info))

    #Generate refined mesh
    workflow.append(mesh_command("snappyHexMesh", mesh_info))

    #Validate resulting mesh
    workflow.append("checkMesh")

    return {
        "status": "ready",
        "workflow": workflow
    }


#Execute workflow
def run_workflow(case_path, steps):
    """Run each step in the case folder, logging to log.<tool>."""

    case_path = Path(case_path)

    for step in steps:

        command = shlex.split(step)
        tool = command[0]

        # Write the refined mesh into constant/polyMesh
        if tool == "snappyHexMesh" and "-overwrite" not in command:
            command.append("-overwrite")

        log_file = case_path / f"log.{tool}"

        try:
            with open(log_file, "w") as log:
                result = subprocess.run(
                    command,
                    cwd=case_path,
                    stdout=log,
                    stderr=subprocess.STDOUT
                )

        except FileNotFoundError:
            return {
                "status": "failed",
                "step": step,
                "reason": f"{tool} not found. Check OpenFOAM environment"
            }

        if result.returncode != 0:
            return {
                "status": "failed",
                "step": step,
                "log": str(log_file)
            }

    return {
        "status": "complete"
    }


#main 
def main(case_path, remesh=True):

    # Inspect simulation
    case_inspect = {}

    case_inspect["Simulation type and turbulence model"] = (
        find_simulation_type(case_path)
    )

    case_inspect["Time treatment method"] = (
        find_time_treatment(case_path)
    )

    case_inspect["Solver module"] = (
        find_solver_module(case_path)
    )

    #inspect mesh dictionaries
    mesh_info=inspect_mesh_dictionaries(case_path)

    #inspect geometry dependencies
    geometry_files = (
        mesh_info["snappyHexMeshDict"]["dependencies"]
    )

    geometry_status = check_geometry_dependencies(
        case_path,
        geometry_files
    )

    #check existing mesh
    mesh_check = check_mesh(case_path)

    #resolve workflow
    workflow_result = resolve_mesh_workflow(
        case_path,
        mesh_check["mesh_status"],
        remesh,
        mesh_info,
        geometry_status
    )



    #print info
    print("\n################CASE INFORMATION##################")
    for category, information in case_inspect.items():

        print(f"\n{category}:")
        print(information)

    print("\n#################### MESH DICTIONARIES #####################")
    print(mesh_info)

    print("\n#################### GEOMETRY DEPENDENCIES #####################")
    print(geometry_status)

    print("\n####################### EXISTING MESH #######################")
    print(mesh_check)

    print("\n###################### RESOLVED MESH WORKFLOW ######################")
    print(workflow_result)
#select solver and preprocessing

    database = load_database()
    facts = gather_case_facts(case_path, database)
    selection = select_solver(facts, database)

    print("\n========== SOLVER SELECTION ==========")
    print(f"Status:     {selection['status']}")
    print(f"Solver:     {selection.get('solver')} ({selection.get('source')})")
    print(f"Command:    {selection.get('command')}")

    for message in selection.get("errors", []):
        print(f"ERROR:{message}")

    for message in selection.get("warnings", []):
        print(f"WARNING:{message}")

    if selection.get("alternatives"):
        print(f"Alternatives:{selection['alternatives']}")

    if selection.get("reason"):
        print(f"Reason:{selection['reason']}")

    print("\n#################### PREPROCESSING ###################")

    for step in selection.get("preprocessing", []):
        action="RUN " if step["run"] else "SKIP"
        print(f"{action} {step['step']} {' '.join(step['args'])} - {step['reason']}")

    #full run sequence print
    run_plan = build_run_sequence(workflow_result, selection)

    print("\n###############RUN SEQUENCE######################")
    print(f"Status: {run_plan['status']}")

    for number, step in enumerate(run_plan["sequence"], start=1):
        print(f"  {number}. {step}")

    
    #nothing to run
    if run_plan["status"] != "ready":
        print("\nWorkflow not ready, nothing will be run.")
        return run_plan

    #ask before running
    if not confirm("\nProceed with this workflow? [y/n]: "):
        print("Stopped. Nothing was run.")
        return run_plan

    print("\nExecuting..")
    print(run_workflow(case_path, run_plan["sequence"]))
    print("Completed")
    return run_plan




if __name__ == "__main__":
    parser = argparse.ArgumentParser(
    description="OpenFOAM case automation tool")

    parser.add_argument(
        "case_path",
        help="Path to the OpenFOAM case directory"
    )

    parser.add_argument(
        "--remesh",
        action="store_true",
        help="Unconditionally regenerate mesh"
    )

    args=parser.parse_args()

    case_path=args.case_path
    remesh=args.remesh

    main(
        case_path=case_path,
        remesh=remesh
    )

#implement multiple core run!