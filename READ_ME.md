OpenFOAM case automation script V1
----------------------------------------------------------------------------------------------------------------------------------------
Function: Inspects an OpenFOAM case, works out the mesh, preprocessing and solver steps it needs, and optionally runs them in order.
---------------------------------------------------------------------------------------------------------------------------------------
REQUIREMENTS:
- OpenFOAM foundation release (code tested against version 14 modules)
- At least python 3.9(standard library only, no dependancies required)

CASE FOLDER STRUCTURE:
required: initial fields

├── constant/
│   ├── momentumTransport       required   simulationType and model
│   ├── physicalProperties      required   used to detect the flow type
│   ├── g                       VoF only
│   ├── geometry/               snappyHexMesh only (.obj, .stl, .gz allowed)
│   └── polyMesh/               optional   existing mesh to reuse
├── system/
│   ├── controlDict             required   solver (or application), startFrom
│   ├── fvSchemes               required   ddtSchemes/default
│   ├── fvSolution              required   add potentialFlow to enable potentialFoam
│   ├── blockMeshDict           required to mesh, unless Allrun gives -dict
│   ├── snappyHexMeshDict       optional   enables snappyHexMesh
│   ├── surfaceFeaturesDict     optional   needed if .eMesh feature files are missing
│   └── setFieldsDict           VoF only   enables setFields
├── Allrun                      optional   -dict paths, preprocessing flags
└── Allrun.pre                  optional   same as Allrun

SUPPORTED MODULES:
Meshing:blockMeshDict,snappyHexMeshDict,surfaceFeaturesDict
turbulence models:RAS,LES,laminar

----------------------------------------------------------------------------------------------------------------------------------------
SETUP:
1. Load the OpenFOAM environment
OpenFOAM environment must be sourced in the same terminal before running the script. The script calls OpenFOAM programs (foamDictionary, blockMesh, foamRun etc) directly and relies on the variables this sets(PATH, LD_LIBRARY_PATH, WM_PROJECT_DIR, FOAM_TUTORIALS).

Source default location: source ~/OpenFOAM/OpenFOAM-14/etc/bashrc
Ubuntu package install: source /opt/openfoam14/etc/bashrc

Check that environment is correct:
echo $WM_PROJECT_DIR #expected output print openfoam folder
which foamRun #expected output print a path
can config /.bashrc to have it automatically load every shell session

bin/tools/RunFunctions(used by many tutorial Allrun scripts) is not needed. The script runs each program directly and writes its own log.<tool> files

2. File structure

AutomateMotorBike.py: Main script, case inspection, mesh workflow, execution
solver_selector.py: Checks the case against the solver database
solver_database.json: Rules, solvers, turbulence models, preprocessing steps

all files must remain within same directory for script to function
----------------------------------------------------------------------------------------------------------------------------------------
USAGE:

run:
python AutomateMotorBike.py <case_filepath> --remesh
(remesh is optional)

Terminal will prompt before execution
----------------------------------------------------------------------------------------------------------------------------------------
DECISION ENGINE:

Meshing:
- Reuses a valid existing mesh unless remesh=True
- Uses -dict<path> from Allrun if given(example:$FOAM_TUTORIALS/resources/blockMesh/pitzDaily), otherwise searches system/ dir.
Supports blockMesh-only and blockMesh+snappyHexMesh cases,and adds surfaceFeatures when feature edge files are missing.

Solver(referenced from solver_database.json)
- Reads flow type,time treatment,simulation type,turbulence model,fields in 0 dir, required files and dictionary entries
- Decide the solver module from controlDict against the database, otherwise estimate most suitable solver if none are declared.

Preprocessing(referenced from solver_database.json)
- Follows Allrun when it calls a step(with the same flags).
- Otherwise runs a step only if it applies to the chosen solver and its dependencies are present (e.g. potentialFoam needs potentialFlow in fvSolution and is skipped on restarts), 
-----------------------------------------------------------------------------------------------------------------------------------------
EXTENDING THE DATABSE:
solver_database.json can be manually configured to log new solvers and no code changes are needed to:
- add a solver(parameter:solver)
- add a turbulence model and its fields(parameter: turbulence_models)
- add a cross-parameter rule (parameter:rules)
- add a preprocessing step (parameter:preprocessing)
----------------------------------------------------------------------------------------------------------------------------------------
Known limitations documentation: 
- Runs in SERIAL ONLY since decomposePar and mpirun are not implemented yet,even when Allrun uses runParallel.
- A checkMesh run inside the workflow does not stop execution when mesh checks fail since only the initial check_mesh() looks for Mesh OK message
- Multi-region cases(foamMultiRun) are currently unsupported
- Tutorials that requires copying geometry from resource folder must be done manually; the script reports them as missing_geometry.
- All preprocessing uses default args
----------------------------------------------------------------------------------------------------------------------------------------
PASSED TEST CASES:

pitzDailyLES
- simulation type: LES
- solver module:incompressibleFluid
- time treatment: transient
- turbulence model: dynamicKEqn

motorBike
- simulation type: RAS
- solver module:incompressibleFluid
- time treatment: steady
- turbulence model: SpalartAllmaras

motorBikeSteady
- simulation type: RAS
- solver module:incompressibleFluid
- time treatment: steady
- turbulence model: SpalartAllmaras

cavity
- simulation type: RAS
- solver module: incompressibleFluid
- time treatment: transient
- turbulence model: kEpsilon

pitzDaily
- simulation type: laminar
- solver module: incompressibleFluid
- time treatment: transient
- turbulence model: None
-----------------------------------------------------------------------------------------------------
Documented unresolved edge cases:
- laminar simulations soemtimes don't have momentumTransport 
