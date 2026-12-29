"""Teacher-only rewards, terrain curriculum and observation masking for MDP2."""

import copy
import math

import torch
import warp as wp
from isaaclab_experimental import mdp2
from locolab.tasks.manager_based.locomotion.velocity.mdp2.curriculums import TerrainLevelLog
from locolab.utils.mdp2.conversion import warp_for
from locolab.utils.mdp2.sensors.volume_points import ControlStepVolumePoints

from .. import mdp
from .base_mdp2 import ProofParkourEnv, bind_parkour_mask, bind_terrain_mask
from .failure_replay import FailureReplay


@warp_for(mdp.body_clearance, bind=lambda env, p: {"distance": wp.from_torch(env.body_clearance)})
@wp.func
def _clearance_obs(world: int, col: int, distance: wp.array(dtype=float)):
    return distance[world]


@warp_for(mdp.joint_torques_l2_soft_limit)
@wp.func
def _torque(
    world: int,
    computed_effort: wp.array2d(dtype=float),
    joint_ids: wp.array(dtype=int),
    torque_limit_nominal: float,
    soft_joint_torque_limit_factor: float,
    hard_joint_torque_limit_factor: float,
    over_soft_limit_scale: float,
    over_hard_limit_scale: float,
    torque_clip: float,
):
    total = float(0)
    for k in range(joint_ids.shape[0]):
        t = wp.min(wp.abs(computed_effort[world, joint_ids[k]]), torque_clip)
        excess = wp.max(t - soft_joint_torque_limit_factor * torque_limit_nominal, 0.0)
        hard = wp.where(t >= hard_joint_torque_limit_factor * torque_limit_nominal, over_hard_limit_scale, 0.0)
        total += t * t + over_soft_limit_scale * excess * excess + hard * t * t
    return total


@warp_for(mdp.feet_air_time_variance_when_parkour, bind=bind_parkour_mask)
@wp.func
def _variance(
    world: int,
    last_air_time: wp.array2d(dtype=float),
    last_contact_time: wp.array2d(dtype=float),
    sensor_ids: wp.array(dtype=int),
    terrain: wp.array(dtype=wp.int64),
    selected: wp.array(dtype=bool),
):
    if selected[terrain[world]]:
        return 0.0
    mean = wp.vec2(0.0)
    total = float(0)
    for k in range(sensor_ids.shape[0]):
        j = sensor_ids[k]
        t = wp.vec2(wp.min(last_air_time[world, j], 0.5), wp.min(last_contact_time[world, j], 0.5))
        delta = t - mean
        mean += delta / float(k + 1)
        total += wp.dot(delta, t - mean)
    return total / float(sensor_ids.shape[0] - 1)


@warp_for(mdp.stuck_penalty, bind=lambda env, p: {"threshold": p.get("velocity_threshold", 0.1)})
@wp.func
def _stuck(
    world: int,
    command: wp.array2d(dtype=float),
    root_link_pose_w: wp.array(dtype=wp.transform),
    root_com_vel_w: wp.array(dtype=wp.spatial_vector),
    threshold: float,
):
    v = wp.quat_rotate_inv(wp.transform_get_rotation(root_link_pose_w[world]), wp.spatial_top(root_com_vel_w[world]))
    moving = wp.length(wp.vec2(command[world, 0], command[world, 1])) > threshold
    return wp.where(moving and wp.length(wp.vec2(v[0], v[1])) < threshold, 1.0, 0.0)


def _bind_cheat(env, params):
    mask = bind_parkour_mask(env, params)
    return {**mask, "limit": math.tan(params.get("limit_angle", 0.8))}


@warp_for(mdp.cheat, bind=_bind_cheat)
@wp.func
def _cheat(
    world: int,
    root_link_pose_w: wp.array(dtype=wp.transform),
    terrain: wp.array(dtype=wp.int64),
    selected: wp.array(dtype=bool),
    limit: float,
):
    q = wp.transform_get_rotation(root_link_pose_w[world])
    x = 1.0 - 2.0 * (q[1] * q[1] + q[2] * q[2])
    y = 2.0 * (q[0] * q[1] + q[3] * q[2])
    return wp.where(selected[terrain[world]] and wp.abs(y) > x * limit, 1.0, 0.0)


def _bind_penetration_cost(env, params):
    # Bind the persistent output once. _simulate writes it before reward evaluation.
    sensor = env.scene[params["sensor_cfg"].name]
    edges = env.scene.terrain.virtual_obstacles["edges"]
    mask = bind_terrain_mask(env, edges.cfg.selected_terrain_names())
    return {**mask, "cost": wp.from_torch(sensor.penetration_cost)}


@warp_for(mdp.volume_points_penetration, bind=_bind_penetration_cost)
@wp.func
def _penetration(
    world: int, cost: wp.array(dtype=float), terrain: wp.array(dtype=wp.int64), selected: wp.array(dtype=bool)
):
    return wp.where(selected[terrain[world]], cost[world], 0.0)


@wp.func
def _dropout(
    world: int,
    terrain: wp.array(dtype=wp.int64),
    selected: wp.array(dtype=bool),
    keep: wp.array(dtype=float),
    probability: float,
    rng: wp.int32,
):
    keep[world] = wp.where(selected[terrain[world]] and wp.randf(wp.rand_init(rng)) < probability, 0.0, 1.0)


@warp_for(mdp.exterio_latent_mask, bind=lambda env, p: {"keep": wp.from_torch(env._exterio_latent_mask)})
@wp.func
def _mask(world: int, col: int, keep: wp.array(dtype=float)):
    return keep[world]


class ProofTeacherEnv(ProofParkourEnv):
    """Train on rough terrain first, then add virtual obstacles for parkour."""

    def __init__(self, cfg, **kwargs):
        cfg = copy.deepcopy(cfg)
        if cfg.scene.feet_volume_points is not None:
            cfg.scene.feet_volume_points.class_type = ControlStepVolumePoints
        self._penetration_reward = cfg.rewards.volume_points_penetration
        self._obstacles = cfg.events.register_virtual_obstacles
        self._drop = cfg.events.resample_exterio_latent_mask
        cfg.events.register_virtual_obstacles = None
        cfg.events.resample_exterio_latent_mask = None
        super().__init__(cfg, **kwargs)
        if self.replay is not None:
            self.replay.bind(self)

    def reset(self, seed=None, options=None):
        levels = getattr(self.curriculum_manager.cfg, "terrain_levels", None)
        if levels is not None and isinstance(levels.func, mdp.ProofPATR):
            levels.func.restore_progress()
        if self.replay is not None:
            self.replay.reset()
        return super().reset(seed, options)

    def checkpoint(self):
        saved = super().checkpoint()
        saved["proof_pretrain"] = self._obstacles is None
        if self.replay is not None:
            saved["replay_counts"] = self.replay.totals.clone()
        return saved

    def restore(self, saved):
        # Rough and parkour levels refer to different terrain columns. Start a new course at level zero.
        if saved.get("proof_pretrain") == (self._obstacles is None):
            if self.replay is not None:
                self.replay.totals.copy_(saved["replay_counts"])
            super().restore(saved)

    def _manager_task(self, previous):
        self.replay = None
        self._exterio_latent_mask = torch.ones(self.num_envs, device=self.device)
        if self._obstacles:
            self._obstacles.func(self, None, **self._obstacles.params)
        task = super()._manager_task(previous)
        if self.cfg.failure_replay and mdp.uses_patr(self, mdp.ProofPATR):
            self.replay = FailureReplay(self, self._push)
        params = self._drop.params
        task.events["resample_exterio_latent_mask"] = mdp2.Event(
            mdp2.Term(warp=_dropout, random=True),
            params={
                **bind_terrain_mask(self, params["non_parkour_names"]),
                "keep": wp.from_torch(self._exterio_latent_mask),
                "probability": params["probability"],
            },
        )
        return task

    def _build_curricula(self, task):
        levels = getattr(self.curriculum_manager.cfg, "terrain_levels", None)
        if levels is None or not isinstance(levels.func, mdp.ProofPATR):
            return super()._build_curricula(task)
        self._velocity_levels = False
        levels.func.bind(task)
        for reward in task.rewards.values():
            if reward.scale is None:
                reward.weight = mdp2.Tunable(reward.weight)
        return TerrainLevelLog("terrain_levels", levels.params["log_by_terrain_type"])

    def _simulate(self):
        super()._simulate()
        if self._penetration_reward is not None:
            params = self._penetration_reward.params
            sensor = self.scene[params["sensor_cfg"].name]
            sensor.update_penetration_cost(params.get("min_speed", 0.0))

    def _after_evaluate(self):
        super()._after_evaluate()
        if self.replay is not None:
            failed = self.transition.terminated.torch
            self.replay.choose(self, failed)
            self.replay.record(failed, self.body_clearance)

    def _commit(self, mask):
        if self.replay is not None and mask is self._resets:
            self.replay.restore_physics()
        super()._commit(mask)
        # Observe the pose after reset or replay, before the captured observation reads it.
        mdp.body_clearance(self)

    def _step_work(self):
        work = super()._step_work()
        if self.replay is not None:
            work.append((True, lambda: self.replay.store(self._resets.torch)))
        return work
