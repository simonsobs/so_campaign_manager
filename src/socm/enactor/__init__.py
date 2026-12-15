from .base import Enactor  # noqa: F401
from .dryrun_enactor import DryrunEnactor
from .rp_enactor import RPEnactor
from .slurm_enactor import SlurmEnactor

# Mapping of enactor name to class, for backend selection by the bookkeeper.
registered_enactors = {
    "rp": RPEnactor,
    "slurm": SlurmEnactor,
    "dryrun": DryrunEnactor,
}
