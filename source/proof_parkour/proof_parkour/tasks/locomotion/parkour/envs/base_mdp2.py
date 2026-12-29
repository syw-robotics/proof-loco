"""Shared MDP2 terms and simulation hooks for PROOF Teacher and Student."""

import torch
import warp as wp
from locolab.utils.mdp2.conversion import warp_for
from locolab.utils.mdp2.envs.native import NativeManagerMDP2Env
from locolab.utils.mdp2.sensors.height_scanner import ControlStepRayCaster
from locolab.utils.physics.steel import overlap_steel_contacts, size_steel_contact_buffer

from isaaclab_newton.physics import SteelSolverCfg

from .. import mdp
from ..mdp.terrain import terrain_type_mask


def bind_terrain_mask(env, names):
    return {
        "terrain": wp.from_torch(env.scene.terrain.env_terrain_indices),
        "selected": wp.from_torch(terrain_type_mask(env, names)),
    }


def bind_parkour_mask(env, params):
    return bind_terrain_mask(env, params["parkour_terrains"])


@warp_for(mdp.track_lin_vel_xy_exp_relaxed_when_parkour, bind=bind_parkour_mask)
@wp.func
def _track(
    world: int,
    command: wp.array2d(dtype=float),
    root_link_pose_w: wp.array(dtype=wp.transform),
    root_com_vel_w: wp.array(dtype=wp.spatial_vector),
    terrain: wp.array(dtype=wp.int64),
    selected: wp.array(dtype=bool),
    std: float,
):
    rotation = wp.transform_get_rotation(root_link_pose_w[world])
    v = wp.quat_rotate_inv(rotation, wp.spatial_top(root_com_vel_w[world]))
    x = command[world, 0] - v[0]
    if selected[terrain[world]]:
        x = command[world, 0] - wp.min(v[0], command[world, 0] + 0.1)
    y = command[world, 1] - v[1]
    return wp.exp(-(x * x + y * y) / (std * std))


@warp_for(mdp.feet_height, bind=lambda env, p: {"heights": wp.from_torch(env._heights)})
@wp.func
def _foot_height(world: int, col: int, heights: wp.array2d(dtype=float)):
    return heights[world, col]


class ProofParkourEnv(NativeManagerMDP2Env):
    """Shared control-rate scans, foot heights and pushes for both training stages."""

    def __init__(self, cfg, **kwargs):
        cfg.commands.base_velocity.debug_vis = False
        self._feet = cfg.observations.priv.feet_height.params["feet_names"]
        for name in ["height_scanner", *(f"{foot}_height_scanner" for foot in self._feet)]:
            getattr(cfg.scene, name).class_type = ControlStepRayCaster
        self._push = cfg.events.push_robot_by_setting_velocity
        cfg.events.push_robot_by_setting_velocity = None
        steel = isinstance(cfg.sim.physics.solver_cfg, SteelSolverCfg)
        if steel:
            size_steel_contact_buffer(cfg)
        super().__init__(cfg, **kwargs)
        if steel:
            overlap_steel_contacts(self.sim.backend_manager.backend)

    def _manager_task(self, previous):
        self._heights = torch.zeros((self.num_envs, len(self._feet)), device=self.device)
        return super()._manager_task(previous)

    def _commit(self, mask):
        super()._commit(mask)
        # Read the new pose after any resets and before computing privileged observations.
        self._heights.copy_(mdp.feet_height(self, self._feet))

    def _reset_work(self, mask):
        work = super()._reset_work(mask)
        if mask is self._resets and self._push:
            work.append((False, self._global_push))
        return work

    def _global_push(self):
        # Global pushes occur after resets and before observations, independent of episode age.
        if (self.common_step_counter + 1) % round(self._push.interval_range_s[0] / self.step_dt) == 0:
            self._push.func(self, None, **self._push.params)
