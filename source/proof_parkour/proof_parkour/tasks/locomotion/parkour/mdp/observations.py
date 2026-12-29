from __future__ import annotations

import math
from typing import TYPE_CHECKING

import torch
import warp as wp
from isaaclab.envs.mdp.observations import height_scan as isaaclab_height_scan
from isaaclab.managers import ManagerTermBase, ManagerTermBaseCfg, SceneEntityCfg
from locolab.tasks.manager_based.locomotion.velocity.mdp import symmetry
from locolab.utils.symmetry import MirrorTransform

if TYPE_CHECKING:
    from isaaclab.envs import ManagerBasedRLEnv


# Base-frame bounds (m) match the URDF body_clearance visual.
_BOX_MIN = wp.vec3(-0.15, -0.10, -0.09)
_BOX_MAX = wp.vec3(0.35, 0.10, 0.11)
_GRID = (6, 3, 3)
_STEP = wp.vec3(*((hi - lo) / (n - 1) for lo, hi, n in zip(_BOX_MIN, _BOX_MAX, _GRID)))
# Extend the search by half a grid cell diagonal to cover gaps between probes.
_CAP = 0.20
_SEARCH_RADIUS = _CAP + 0.5 * math.hypot(*_STEP)


@wp.kernel
def _clearance(
    root: wp.array(dtype=wp.transform),
    mesh: wp.uint64,
    distance: wp.array(dtype=float),
):
    # Each thread queries the nearest terrain point for one probe.
    w, i, j, k = wp.tid()
    probe = _BOX_MIN + wp.cw_mul(_STEP, wp.vec3(float(i), float(j), float(k)))
    p = wp.transform_point(root[w], probe)
    q = wp.mesh_query_point_no_sign(mesh, p, _SEARCH_RADIUS)
    if q.result:
        hit = wp.mesh_eval_position(mesh, q.face, q.u, q.v)
        # Clamp the hit to the box in the base frame. Interior hits give zero.
        local = wp.transform_point(wp.transform_inverse(root[w]), hit)
        d = wp.length(local - wp.min(wp.max(local, _BOX_MIN), _BOX_MAX))
        if d < _CAP:
            wp.atomic_min(distance, w, d)


def _terrain_mesh(scanner):
    if getattr(scanner, "_ground_mesh", None) is not None:
        return scanner._ground_mesh
    # Newton stores the shared terrain mesh in the global world (-1).
    if hasattr(scanner, "backend"):
        model = scanner.backend.model
        enabled = model.bvh_shape_enabled.numpy()[: model.bvh_shape_count_enabled]
        (ground,) = enabled[model.shape_world.numpy()[enabled] == -1]
        return wp.uint64(int(model.shape_source_ptr.numpy()[ground]))
    return wp.uint64(scanner.meshes[scanner.cfg.mesh_prim_paths[0], scanner.device].id)


def body_clearance(env):
    """Minimum base-to-terrain distance in meters, capped at 20 cm."""
    # Torch calls this critic observation directly. MDP2 refreshes the buffer after reset or replay.
    if not hasattr(env, "body_clearance"):
        env._clearance_mesh = _terrain_mesh(env.scene["height_scanner"])
        env.body_clearance = torch.empty(env.num_envs, device=env.device)
    # Start each query at the cap so missed probes leave 20 cm.
    env.body_clearance.fill_(_CAP)
    wp.launch(
        _clearance,
        (env.num_envs, *_GRID),
        [
            env.scene["robot"].data.root_link_pose_w.warp,
            env._clearance_mesh,
            wp.from_torch(env.body_clearance),
        ],
        device=env.device,
    )
    return env.body_clearance[:, None]


def joint_friction(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg) -> torch.Tensor:
    """Read the current per-joint friction values from the articulation."""
    return env.scene[asset_cfg.name].data.joint_friction_coeff.torch[:, asset_cfg.joint_ids]


def joint_armature(env: ManagerBasedRLEnv, asset_cfg: SceneEntityCfg) -> torch.Tensor:
    """Read the current per-joint armature values from the articulation."""
    return env.scene[asset_cfg.name].data.joint_armature.torch[:, asset_cfg.joint_ids]


def joint_scalar_symmetry(*, env, term_cfg, **_) -> MirrorTransform:
    """Swap matching left and right joints while preserving scalar values."""
    transform = symmetry.joint_space(env=env, term_cfg=term_cfg)
    return MirrorTransform.from_sequences(transform.index, (1.0,) * len(transform.index))


class depth_image_valid_mask(ManagerTermBase):
    """Return the valid-depth mask aligned with the delayed image observation."""

    def __init__(self, cfg: ManagerTermBaseCfg, env: ManagerBasedRLEnv):
        super().__init__(cfg, env)
        self.sensor_cfg = cfg.params.get("sensor_cfg", SceneEntityCfg("camera"))
        self.height_sensor_cfg = cfg.params.get("height_sensor_cfg", SceneEntityCfg("height_scanner"))
        self.data_type = cfg.params["data_type"]
        self.reference_data_type = cfg.params["reference_data_type"]
        self.sensor = env.scene.sensors[self.sensor_cfg.name]

    def __call__(
        self,
        env: ManagerBasedRLEnv,
        data_type: str,
        reference_data_type: str,
        sensor_cfg: SceneEntityCfg = SceneEntityCfg("camera"),
        height_sensor_cfg: SceneEntityCfg = SceneEntityCfg("height_scanner"),
    ) -> torch.Tensor:
        del sensor_cfg, height_sensor_cfg
        if data_type not in self.sensor.data.output:
            return torch.ones(env.num_envs, 1, device=env.device)

        indices_by_type = getattr(self.sensor, "_delayed_frame_indices_by_data_type", {})
        if reference_data_type not in indices_by_type:
            raise RuntimeError(f"`{reference_data_type}` must be evaluated before its depth-valid mask.")

        masks = self.sensor.data.output[data_type]
        latest_indices = indices_by_type[reference_data_type][:, -1]
        batch_indices = torch.arange(masks.shape[0], device=masks.device)
        mask = masks[batch_indices, latest_indices].view(-1, 1)
        height_sensor = (
            env.scene.sensors[self.height_sensor_cfg.name]
            if self.height_sensor_cfg.name in env.scene.sensors
            else None
        )
        if height_sensor is not None and hasattr(height_sensor, "set_heightmap_blind_mask"):
            height_sensor.set_heightmap_blind_mask(mask.view(-1) <= 0.0)
        return mask


def exterio_latent_mask(env: ManagerBasedRLEnv) -> torch.Tensor:
    """Return the episode-level mask used to gate the exteroceptive latent."""
    # "_exterio_latent_mask" is triggered by the "resample_exterio_latent_mask" event
    mask = getattr(env, "_exterio_latent_mask", None)
    if mask is None:
        return torch.ones(env.num_envs, 1, device=env.device)
    return mask.to(device=env.device, dtype=torch.float32).view(-1, 1)


#  def front_height_scan(
#      env: ManagerBasedRLEnv,
#      sensor_cfg: SceneEntityCfg = SceneEntityCfg("front_height_scanner"),
#  ) -> torch.Tensor:
#      """Return front ray-hit x/z positions relative to the sensor."""
#      sensor: RayCaster = env.scene.sensors[sensor_cfg.name]
#      ray_points = sensor.data.ray_hits_w - sensor.data.pos_w.unsqueeze(1)
#      return torch.cat((ray_points[..., 0], ray_points[..., 2]), dim=-1)
