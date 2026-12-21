import shlex
import sys
from pathlib import Path
from unittest import mock
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Mock the radical.* package hierarchy so tests can run on machines where
# radical-utils / radical-pilot cannot be installed (e.g. macOS, due to the
# netifaces dependency).  The mocks are inserted into sys.modules *before*
# any test module is collected, which means every ``import radical.utils``
# or ``import radical.pilot`` in the source tree will resolve to a Mock.
# ---------------------------------------------------------------------------
if "radical" not in sys.modules:
    _radical = MagicMock()

    # radical.utils helpers used at import-time in source modules
    _radical.utils.generate_id.return_value = "mock.0000"
    _radical.utils.ID_CUSTOM = 1
    _radical.utils.ID_PRIVATE = 2
    _radical.utils.Logger.return_value = MagicMock()
    _radical.utils.Profiler.return_value = MagicMock()
    _radical.utils.RLock.return_value = MagicMock()

    sys.modules["radical"] = _radical
    sys.modules["radical.utils"] = _radical.utils
    sys.modules["radical.pilot"] = _radical.pilot

# Also mock slurmise if not available (another HPC-only dependency).
if "slurmise" not in sys.modules:
    _slurmise = MagicMock()
    sys.modules["slurmise"] = _slurmise
    sys.modules["slurmise.api"] = _slurmise.api
    sys.modules["slurmise.job_data"] = _slurmise.job_data
    sys.modules["slurmise.job_parse"] = _slurmise.job_parse
    sys.modules["slurmise.job_parse.file_parsers"] = _slurmise.job_parse.file_parsers
    sys.modules["slurmise.slurm"] = _slurmise.slurm


@pytest.fixture
def mock_filemd5():
    """Create a fixture that returns a mock Context class."""
    with mock.patch("socm.bookkeeper.bookkeeper.FileMD5") as mocked:
        # Create the mock context behavior
        class MockContextImpl:
            def __init__(self):
                pass

            def parse_file(self, path: Path, gzip_file: bool = False):
                return "efca7302276bceac49b8326a7b88f008"

        # Set the side effect to use our implementation
        mocked.side_effect = MockContextImpl
        yield mocked


@pytest.fixture
def mock_queryfile(tmp_path):
    """Create a fixture that returns a mock Context class."""
    query = "1\n2\n3\n"
    p = tmp_path / "query.txt"
    p.write_text(query)
    return p


@pytest.fixture
def mock_slurmise():
    """Create a fixture that returns a mock Context class."""
    with mock.patch("socm.bookkeeper.bookkeeper.Slurmise") as mocked:
        # Create the mock context behavior
        class MockContextImpl:
            def __init__(self, toml_path):
                self._toml_path = toml_path

            def raw_record(self, job_data):
                assert dict(job_data) == {
                    "job_name": "ml_mapmaking_workflow",
                    "slurm_id": "1181754.5",
                    "categorical": {
                        "subcommand": "make-ml-map",
                        "area": "efca7302276bceac49b8326a7b88f008",
                        "comps": "TQU",
                        "bands": "f090",
                        "nmat": "corr",
                        "site": "act",
                    },
                    "numerical": {
                        "ranks": 1,
                        "threads": 32,
                        "datasize": 259864,
                        "downsample": 1,
                        "maxiter": 10,
                        "tiled": 1,
                    },
                    "memory": 41669,
                    "runtime": 2.05,
                    "cmd": "srun --cpu_bind=cores --export=ALL --ntasks-per-node=1 --cpus-per-task=8 so-site-pipeline make-ml-map obs_id='1575600533.1575611468.ar5_1' /scratch/gpfs/SIMONSOBS/so/science-readiness/footprint/v20250306/so_geometry_v20250306_lat_f090.fits /scratch/gpfs/SIMONSOBS/users/ip8725/git/so_mapmaking_campaign_manager/output --bands=f090 --comps=TQU --context=/scratch/gpfs/ACT/data/context-so-fixed/context.yaml --maxiter=10 --site=act --tiled=1 --wafer=ws0",
                }

        # Set the side effect to use our implementation
        mocked.side_effect = MockContextImpl
        yield mocked


@pytest.fixture
def mock_parse_slurm_job_metadata():
    """Create a fixture that returns a mock Context class."""
    with mock.patch("socm.bookkeeper.bookkeeper.parse_slurm_job_metadata") as mocked:
        # Create the mock context behavior
        # Set the side effect to use our implementation
        mocked.return_value = {
            "slurm_id": 1181754,
            "step_id": "5",
            "job_name": "interactive",
            "state": "RUNNING",
            "partition": "cpu",
            "elapsed_seconds": 123,
            "CPUs": 112,
            "memory_per_cpu": {"set": True, "infinite": False, "number": 8000},
            "memory_per_node": {"set": False, "infinite": False, "number": 0},
            "max_rss": 41669,
        }

        yield mocked


@pytest.fixture
def real_slurmise_parser(monkeypatch):
    """Use the installed slurmise's ``parse_slurm_job_metadata`` instead of the mock above."""
    for name in ("slurmise", "slurmise.slurm"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    slurm = pytest.importorskip("slurmise.slurm")
    monkeypatch.setattr("socm.bookkeeper.bookkeeper.parse_slurm_job_metadata", slurm.parse_slurm_job_metadata)
    return slurm


@pytest.fixture
def mock_context():
    """Create a fixture that returns a mock Context class."""
    with mock.patch("socm.workflows.ml_mapmaking.Context") as mocked:
        # Create the mock context behavior
        class MockContextImpl:
            def __init__(self, context_file):
                self.obsdb = mock.Mock()
                self.obsdb.query = mock.Mock(
                    return_value=[
                        {"obs_id": "1575600533.1575611468.ar5_1", "n_samples": 259584}
                    ]
                )

            def get_meta(self, obs_id):
                return mock.Mock(samps=mock.Mock(count=1000))

        # Set the side effect to use our implementation
        mocked.side_effect = MockContextImpl
        yield mocked


@pytest.fixture
def simple_config():
    """Return a dictionary with test configuration instead of a TOML file path."""
    config = {
        "campaign": {
            "deadline": "2d",
            "resource": "tiger3",
            "execution_schema": "batch",
            "requested_resources": 1119,
            "resources": {"nodes": 4, "cores-per-node": 112},
            "ml-mapmaking": {
                "context": "context.yaml",
                "area": "so_geometry_v20250306_lat_f090.fits",
                "output_dir": "output",
                "bands": "f090",
                "wafer": "ws0",
                "comps": "TQU",
                "maxiter": 10,
                "query": "obs_id='1575600533.1575611468.ar5_1'",
                "preprocess_config": "preprocess.yaml",
                "tiled": 1,
                "site": "act",
                "resources": {
                    "ranks": 8,
                    "threads": 8,
                    "memory": "80000",
                    "runtime": "80000",
                },
                "environment": {
                    "DOT_MOBY2": "act_dot_moby2",
                    "SOTODLIB_SITECONFIG": "site.yaml",
                },
            },
            "ml-null-tests.mission-tests": {
                "chunk_nobs": 5,
                "nsplits": 4,
                "resources": {
                    "ranks": 4,
                    "threads": 8,
                    "memory": "80000",
                    "runtime": "80000",
                },
                "context": "context.yaml",
                "area": "so_geometry_v20250306_lat_f090.fits",
                "output_dir": "output/null_tests",
                "preprocess_config": "preprocess.yaml",
                "bands": "f090",
                "wafer": "ws0",
                "comps": "TQU",
                "maxiter": 10,
                "query": "obs_id IN ('1551468569.1551475843.ar5_1')",
                "tiled": 1,
                "site": "act",
                "environment": {
                    "DOT_MOBY2": "act_dot_moby2",
                    "SOTODLIB_SITECONFIG": "site.yaml",
                },
            },
        }
    }
    return config


@pytest.fixture
def lite_config():
    """
    A lightweight configuration for testing ML mapmaking workflows.
    """
    config = {
        "campaign": {
            "ml-mapmaking": {
                "context": "context.yaml",
                "preprocess_config": "preprocess.yaml",
                "area": "so_geometry_v20250306_lat_f090.fits",
                "output_dir": "output",
                "query": "obs_id='1575600533.1575611468.ar5_1'",
                "site": "act",
                "resources": {
                    "ranks": 8,
                    "threads": 1,
                },
            },
            "sat-sims": {
                "context": "context.yaml",
                "schedule": "schedule0002.txt",
                "output_dir": "output",
                "filterbin_name": "filterbin_01_schedule0002",
                "resources": {
                    "ranks": 8,
                    "threads": 1,
                },
            },
        }
    }

    return config


@pytest.fixture
def campaign_config():
    config = {
        "campaign": {
            "deadline": "2d",
            "resources": {"nodes": 4, "cores-per-node": 112},
            "ml-mapmaking": {
                "context": "context.yaml",
                "area": "so_geometry_v20250306_lat_f090.fits",
                "output_dir": "output",
                "bands": "f090",
                "wafer": "ws0",
                "comps": "TQU",
                "maxiter": 10,
                "query": "obs_id IN ('1551468569.1551475843.ar5_1')",
                "tiled": 1,
                "site": "act",
                "resources": {
                    "ranks": 8,
                    "threads": 8,
                    "memory": "80000",
                    "runtime": "80000",
                },
            },
            "ml-null-tests": {
                "context": "context.yaml",
                "area": "so_geometry_v20250306_lat_f090.fits",
                "output_dir": "output/null_tests",
                "bands": "f090",
                "wafer": "ws0",
                "comps": "TQU",
                "maxiter": 10,
                "query": "obs_id IN ('1551468569.1551475843.ar5_1')",
                "tiled": 1,
                "site": "act",
                "environment": {
                    "DOT_MOBY2": "act_dot_moby2",
                    "SOTODLIB_SITECONFIG": "site.yaml",
                },
                "mission-tests": {
                    "chunk_nobs": 5,
                    "nsplits": 4,
                    "resources": {
                        "ranks": 4,
                        "threads": 8,
                        "memory": "80000",
                        "runtime": "80000",
                    },
                },
                "wafer-tests": {
                    "chunk_nobs": 10,
                    "nsplits": 8,
                    "resources": {
                        "ranks": 1,
                        "threads": 32,
                        "memory": "80000",
                        "runtime": "80000",
                    },
                },
                "direction-tests": {
                    "chunk_nobs": 10,
                    "nsplits": 8,
                    "resources": {
                        "ranks": 1,
                        "threads": 32,
                        "memory": "80000",
                        "runtime": "80000",
                    },
                },
                "pwv-tests": {
                    "chunk_nobs": 10,
                    "nsplits": 8,
                    "resources": {
                        "ranks": 1,
                        "threads": 32,
                        "memory": "80000",
                        "runtime": "80000",
                    },
                },
            },
        },
    }
    return config


# ---------------------------------------------------------------------------
# Fake SLURM commands for the native pilot tests.
# ---------------------------------------------------------------------------
_FAKE_SRUN = r"""#!/bin/bash
# Record the srun options, then run the payload (everything after the options).
opts=()
chdir=""
while [[ $# -gt 0 && "$1" == --* ]]; do
    opts+=("$1")
    case "$1" in --chdir=*) chdir="${1#--chdir=}";; esac
    shift
done
echo "${opts[*]}" >> "$FAKE_SLURM_DIR/srun.log"
export SLURM_STEP_ID=$$ SLURM_PROCID=0
[ -n "$chdir" ] && cd "$chdir"
exec "$@"
"""

_FAKE_SBATCH = r"""#!/bin/bash
# Run the batch script in the background as job 4242.
script="${@: -1}"
if [ -n "$FAKE_SBATCH_FAIL" ]; then echo "sbatch: error: $FAKE_SBATCH_FAIL" >&2; exit 1; fi
cp "$script" "$FAKE_SLURM_DIR/last.sbatch"
out=$(grep -- '--output=' "$script" | sed 's/.*--output=//')
SLURM_JOB_ID=4242 nohup bash "$script" > "$out" 2>&1 &
echo $! > "$FAKE_SLURM_DIR/job.pid"
echo "4242;fakecluster"
"""

_FAKE_SQUEUE = r"""#!/bin/bash
pid=$(cat "$FAKE_SLURM_DIR/job.pid" 2>/dev/null)
if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then echo RUNNING; fi
"""

_FAKE_SCANCEL = r"""#!/bin/bash
echo "$1" >> "$FAKE_SLURM_DIR/scancel.log"
pid=$(cat "$FAKE_SLURM_DIR/job.pid" 2>/dev/null)
[ -n "$pid" ] && kill -TERM "$pid" 2>/dev/null
exit 0
"""


@pytest.fixture
def fake_slurm(tmp_path, monkeypatch):
    """
    Put fake ``sbatch``/``squeue``/``scancel``/``srun`` first on ``PATH``.

    ``sbatch`` runs the script in the background as job 4242, ``squeue``
    reports it ``RUNNING`` while that process lives, ``scancel`` sends it
    SIGTERM, and ``srun`` logs its options to ``srun.log`` and runs the
    payload locally. The allocation looks like one node with 8 CPUs.
    """
    import os

    fake_dir = tmp_path / "fake_slurm"
    bin_dir = fake_dir / "bin"
    bin_dir.mkdir(parents=True)
    for name, body in (
        ("srun", _FAKE_SRUN),
        ("sbatch", _FAKE_SBATCH),
        ("squeue", _FAKE_SQUEUE),
        ("scancel", _FAKE_SCANCEL),
    ):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SLURM_DIR", str(fake_dir))
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)
    monkeypatch.setenv("SLURM_JOB_NUM_NODES", "1")
    monkeypatch.setenv("SLURM_CPUS_ON_NODE", "8")
    monkeypatch.delenv("SLURM_MEM_PER_NODE", raising=False)
    monkeypatch.delenv("SLURM_MEM_PER_CPU", raising=False)
    for var in ("SOCM_SLURM_ACCOUNT", "SOCM_SLURM_PARTITION", "SOCM_SLURM_QOS", "SOCM_PILOT_SANDBOX"):
        monkeypatch.delenv(var, raising=False)
    # Lmod exports ``module`` as a shell function, which would hide a fake one.
    monkeypatch.delenv("BASH_FUNC_module%%", raising=False)
    yield fake_dir

    # Make sure no fake job outlives the test.
    pid_file = fake_dir / "job.pid"
    if pid_file.exists():
        try:
            os.kill(int(pid_file.read_text()), 9)
        except (OSError, ValueError):
            pass


_FAKE_MODULE = r"""#!/bin/bash
echo "$*" >> "$FAKE_SLURM_DIR/module.log"
case "$2" in broken*) exit 1 ;; esac
exit 0
"""


@pytest.fixture
def fake_module(fake_slurm):
    """
    Put a fake ``module`` command and a ``python3`` in the fake SLURM ``bin``.

    ``module`` logs its arguments to ``module.log`` and fails for names
    starting with ``broken``. ``python3`` logs its arguments to
    ``python3.log`` and runs the test's interpreter.
    """
    bin_dir = fake_slurm / "bin"
    python3 = (
        "#!/bin/bash\n"
        'echo "$*" >> "$FAKE_SLURM_DIR/python3.log"\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n'
    )
    for name, body in (("module", _FAKE_MODULE), ("python3", python3)):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)
    return fake_slurm
