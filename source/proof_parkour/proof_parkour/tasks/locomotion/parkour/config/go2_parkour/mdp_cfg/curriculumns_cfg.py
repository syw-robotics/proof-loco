from isaaclab.managers import CurriculumTermCfg as CurrTerm
from isaaclab.utils import configclass
import locolab.tasks.manager_based.locomotion.velocity.mdp as mdp
from locolab.utils.curriculum import ResumableCurriculumTermCfg

from ....mdp import ProofPATR


@configclass
class ParkourCurriculumsCfg:
    """Curriculum terms for parkour training."""

    # terrain_levels = CurrTerm(func=mdp.terrain_levels, params={"log_by_terrain_type": True})

    terrain_levels = CurrTerm(func=mdp.terrain_levels_patr, params={"log_by_terrain_type": True})


@configclass
class ProofCurriculumsCfg:
    """PROOF teacher curriculum for both training stages and playback."""

    terrain_levels = ResumableCurriculumTermCfg(func=ProofPATR, params={"log_by_terrain_type": True})
