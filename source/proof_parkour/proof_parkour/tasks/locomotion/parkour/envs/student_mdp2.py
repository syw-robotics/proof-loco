"""MDP2 PROOF locomotion with asynchronous depth observations after graph replay."""

import copy

import gymnasium as gym
import numpy as np
from locolab.assets.sensors.noisy_camera.noisy_raycaster_camera import _NoisyRayCasterCameraMixin

from isaaclab_newton.sensors.ray_caster.legacy_ray_caster import LegacyRayCasterCamera

from .base_mdp2 import ProofParkourEnv


class _DepthCamera(_NoisyRayCasterCameraMixin, LegacyRayCasterCamera):
    # Capture the sensor clock and ray reset. Dynamic noise/history indices are handled after replay.
    reset = LegacyRayCasterCamera.reset

    def update(self, dt, force_recompute=False):
        # Keep the physics clock, but only read due frames at the control rate.
        super().update(dt, force_recompute=False)


class ProofStudentEnv(ProofParkourEnv):
    """Capture physics and sensor clocks, then sample the delayed depth history after replay."""

    # The validity mask uses the frame selected by depth_image, so order matters.
    deferred_observation_groups = ("depth_image", "depth_corrupt")

    def __init__(self, cfg, **kwargs):
        cfg = copy.deepcopy(cfg)
        cfg.scene.depth_camera.class_type = _DepthCamera
        offset = cfg.events.randomize_ray_offsets
        self._terrain_mask = cfg.events.enable_depth_dropout_on_non_parkour
        cfg.events.randomize_ray_offsets = None
        cfg.events.enable_depth_dropout_on_non_parkour = None
        super().__init__(cfg, **kwargs)
        self._camera = self.scene.sensors["depth_camera"]
        offset.func(self, None, **offset.params)
        for name in self.deferred_observation_groups:
            shape = self.observation_manager.group_obs_dim[name]
            self.single_observation_space[name] = gym.spaces.Box(-np.inf, np.inf, shape=shape, dtype=np.float32)
        self.observation_space = gym.vector.utils.batch_space(self.single_observation_space, self.num_envs)

    def _read_depth(self, env_ids):
        camera = self._camera
        if env_ids is None or env_ids.numel():
            ids = camera._ALL_INDICES if env_ids is None else env_ids
            camera.reset_noise_pipeline(ids)
            camera.reset_history_buffers(ids)
            self._terrain_mask.func(self, env_ids, **self._terrain_mask.params)
            self.observation_manager.reset(env_ids)
        # CUDA replay advances timestamps without running Python's sensor invalidation.
        camera._data_dirty = True
        for name in self.deferred_observation_groups:
            self.obs_buf[name] = self.observation_manager.compute_group(name, update_history=True)

    def reset(self, seed=None, options=None):
        result = super().reset(seed, options)
        self._read_depth(None)
        return result

    def step(self, action):
        result = super().step(action)
        self._read_depth(self.transition.done.torch.nonzero().flatten())
        return result
