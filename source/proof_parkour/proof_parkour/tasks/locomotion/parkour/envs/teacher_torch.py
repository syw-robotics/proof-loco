"""PROOF teacher reset and failure replay with Isaac Lab's Torch managers."""

from copy import deepcopy

import torch
from isaaclab.envs import ManagerBasedRLEnv

from ..mdp import ProofPATR, uses_patr
from .failure_replay import LAG, FailureReplay


class ProofTeacherEnv(ManagerBasedRLEnv):
    def load_managers(self):
        self.replay = None
        if self.cfg.failure_replay and uses_patr(self, ProofPATR):
            self.replay = FailureReplay(self, self.cfg.events.push_robot_by_setting_velocity)
            self._history = []
        super().load_managers()
        if self.replay is not None:
            self.replay.steps = self.curriculum_manager.cfg.terrain_levels.func.steps

    def checkpoint(self):
        levels = self.curriculum_manager.cfg.terrain_levels.func
        return {"mdp.steps": torch.full_like(levels.steps, self.common_step_counter), **deepcopy(levels.progress)}

    def restore(self, saved):
        levels = self.curriculum_manager.cfg.terrain_levels.func
        self.common_step_counter = int(saved["mdp.steps"].max())
        levels.progress = saved
        levels.restore_progress()

    def reset(self, env_ids=slice(None), *, seed=None, options=None):
        levels = getattr(self.curriculum_manager.cfg, "terrain_levels", None)
        if levels is not None and isinstance(levels.func, ProofPATR):
            levels.func.restore_progress()
        if self.replay is not None:
            self.replay.reset()
            self._history.clear()
        return super().reset(env_ids, seed=seed, options=options)

    def _reset_idx(self, env_ids):
        replay = self.replay
        if replay is not None and len(self._history) == LAG:
            replay.choose(self, self.termination_manager.terminated)
        super()._reset_idx(env_ids)
        if replay is None or len(self._history) < LAG:
            return
        # Write through the simulator before Isaac Lab calls forward() on the reset scene.
        ids = self._retry_ids = replay.retry.nonzero().flatten().int()
        if ids.numel():
            robot = self.scene["robot"]
            pose, velocity, q, qd, target = self._history[0][0]
            robot.write_root_pose_to_sim_index(root_pose=pose[ids], env_ids=ids)
            robot.write_root_velocity_to_sim_index(root_velocity=velocity[ids], env_ids=ids)
            robot.write_joint_position_to_sim_index(position=q[ids], env_ids=ids)
            robot.write_joint_velocity_to_sim_index(velocity=qd[ids], env_ids=ids)
            robot.set_joint_position_target_index(target=target[ids], env_ids=ids)

    def _state(self):
        # Torch replaces some tensors on each step, including delayed actions and observations.
        robot = self.scene["robot"].data
        cmd = self.command_manager.get_term("base_velocity")
        contacts = self.scene["contact_forces"].data
        smoothness = self.reward_manager.get_term_cfg("action_smoothness_l2").func
        physics = [
            robot.root_link_pose_w.torch,
            robot.root_com_vel_w.torch,
            robot.joint_pos.torch,
            robot.joint_vel.torch,
            robot.joint_pos_target.torch,
        ]
        managers = [
            *self.replay.manager_state(self),
            self.episode_length_buf,
            self.action_manager.action,
            smoothness._prev_prev_action,
            cmd.vel_command_b,
            cmd.time_left,
            contacts.net_forces_w.torch,
            contacts.net_forces_w_history.torch,
            contacts.last_air_time.torch,
            contacts.current_contact_time.torch,
            contacts.last_contact_time.torch,
            *self.obs_buf.values(),
        ]
        for group in self.observation_manager._group_obs_term_history_buffer.values():
            managers.extend(buf.buffer for buf in group.values())
        return physics, managers

    def step(self, action):
        replay = self.replay
        if replay is None:
            return super().step(action)
        replay.steps.fill_(self.common_step_counter + 1)
        replay.retry.zero_()
        replay.eligible.zero_()
        self._retry_ids = None
        # The observation manager overwrites this buffer during step().
        clearance = self.body_clearance.clone()
        result = super().step(action)
        replay.record(self.reset_terminated, clearance)
        physics, managers = self._state()
        if len(self._history) == LAG:
            old_physics, old_managers = self._history.pop(0)
            # Commands and observation histories advance after _reset_idx. Restore them last.
            ids = self._retry_ids
            if ids is not None and ids.numel():
                for live, saved in zip(managers, old_managers, strict=True):
                    live[ids] = saved[ids]
            for saved, live in zip(old_physics + old_managers, physics + managers, strict=True):
                saved.copy_(live)
        else:
            old_physics = [live.clone() for live in physics]
            old_managers = [live.clone() for live in managers]
        self._history.append((old_physics, old_managers))
        replay.advance(self.reset_buf)
        return result
