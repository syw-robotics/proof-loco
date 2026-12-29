"""One-second failure replay for on-policy PROOF parkour training."""

from typing import Any

import torch
import warp as wp

from ..mdp.terrain import terrain_type_mask


LAG = 50  # One second at the teacher's 50 Hz control rate.
PRIORITY = ("gap", "climb")
PRIORITY_RATE = 0.50
DEFAULT_RATE = 0.10


@wp.kernel
def _choose(
    steps: wp.array(dtype=int),
    failed: wp.array(dtype=bool),
    active: wp.array(dtype=bool),
    age: wp.array(dtype=int),
    seed: int,
    push_interval: int,
    terrain: wp.array(dtype=wp.int64),
    selected: wp.array(dtype=bool),
    eligible: wp.array(dtype=bool),
    retry: wp.array(dtype=bool),
):
    w = wp.tid()
    # Global pushes occur after commit and would invalidate a restored observation.
    push = False
    if push_interval > 0:
        push = steps[w] % push_interval == 0
    eligible[w] = failed[w] and not active[w] and age[w] >= LAG and not push
    rate = wp.where(selected[terrain[w]], PRIORITY_RATE, DEFAULT_RATE)
    retry[w] = eligible[w] and wp.randf(wp.rand_init(steps[w] + seed, w)) < rate


@wp.kernel
def _transfer(
    live: wp.array2d(dtype=Any),
    ring: wp.array3d(dtype=Any),
    slot: wp.array(dtype=int),
    mask: wp.array(dtype=bool),
    save: bool,
):
    w, j = wp.tid()
    if save:
        ring[slot[0], w, j] = live[w, j]
    elif mask[w]:
        live[w, j] = ring[slot[0], w, j]


class FailureReplay:
    """Save the last second of live state. A retry cannot request another retry."""

    def __init__(self, env, push):
        assert env.step_dt * LAG == 1.0
        self.num_envs = env.num_envs
        self.device = env.device
        self.push_interval = round(push.interval_range_s[0] / env.step_dt) if push else 0
        self.terrain = wp.from_torch(env.scene.terrain.env_terrain_indices)
        self.priority = wp.from_torch(terrain_type_mask(env, PRIORITY))
        self.active = torch.zeros(env.num_envs, dtype=torch.bool, device=env.device)
        self.retry = torch.zeros_like(self.active)
        self.age = torch.zeros_like(self.active, dtype=torch.int32)
        self.eligible = torch.zeros_like(self.active)
        self.slot = torch.zeros(1, device=self.device, dtype=torch.int32)
        # Eligible failures, requests, replay steps, failed retries and low-clearance steps.
        self.totals = torch.zeros(5, device=self.device, dtype=torch.long)

    def bind(self, env):
        # Native MDP2 allocates the state, command and sensor buffers while building the task.
        arrays = {str(k): v for k, v in env.state.arrays.items()}
        self.steps = arrays["mdp.steps"].torch
        fields = ("root_link_pose_w", "root_com_vel_w", "joint_pos", "joint_vel")
        assert set(fields) <= {s.field for s in env.mdp.final_reset_writes if s.entity == "robot"}
        state = [arrays["robot." + f].torch for f in fields]
        state.extend(
            arrays[key].torch
            for key in (
                "robot.joint_pos_target",
                "mdp.episode_length",
                "mdp.last_action",
                "commands.base_velocity",
                "rewards.action_rate_l2.previous_actions",
                "rewards.action_smoothness_l2.older",
            )
        )
        state.extend(v.torch for k, v in arrays.items() if k.startswith("contact_forces."))
        state.extend(self.manager_state(env))
        # History slots use global steps. LAG is a multiple of every ring length.
        obs = list(env.observations.values())
        for key, buf in env.state.arrays.items():
            if isinstance(key, tuple) and key[0] == "timer":
                state.append(buf.torch)
            if isinstance(key, tuple) and key[0] == "history":
                assert LAG % buf.shape[1] == 0
                obs.append(buf.torch)
        self.physical = self._buffers(state)
        self.sensory = self._buffers(obs)

    @staticmethod
    def manager_state(env):
        act = env.action_manager.get_term("joint_pos")
        cmd = env.command_manager.get_term("base_velocity")
        return [
            env.scene["contact_forces"].data.current_air_time.torch,
            env.action_manager.prev_action,
            act.raw_actions,
            act.processed_actions,
            act.action_history,
            act.delay_steps,
            cmd.heading_target,
            cmd.is_heading_env,
            cmd.is_standing_env,
            cmd.command_counter,
            env._exterio_latent_mask,
        ]

    def _buffers(self, tensors):
        buffers = []
        for t in tensors:
            x = wp.from_torch(t.view(self.num_envs, -1))
            buffers.append((x, wp.empty((LAG, *x.shape), dtype=x.dtype, device=self.device)))
        return buffers

    def _move(self, buffers, save=False):
        for x, bank in buffers:
            wp.launch(
                _transfer,
                x.shape,
                [x, bank, wp.from_torch(self.slot), wp.from_torch(self.retry), save],
                device=self.device,
            )

    def reset(self):
        self.slot.zero_()
        self.retry.zero_()
        self.active.zero_()
        self.age.zero_()

    def choose(self, env, failed):
        wp.launch(
            _choose,
            self.num_envs,
            [
                wp.from_torch(self.steps),
                wp.from_torch(failed),
                wp.from_torch(self.active),
                wp.from_torch(self.age),
                env.cfg.seed,
                self.push_interval,
                self.terrain,
                self.priority,
                wp.from_torch(self.eligible),
                wp.from_torch(self.retry),
            ],
            device=self.device,
        )

    def record(self, failed, clearance):
        for i, x in enumerate((self.eligible, self.retry, self.active, self.active & failed)):
            self.totals[i].add_(x.sum())
        self.totals[4].add_((clearance < 0.05).sum())

    def advance(self, resets):
        self.active.masked_fill_(resets, False).logical_or_(self.retry)
        self.age.add_(1).masked_fill_(resets, 0)

    def restore_physics(self):
        self._move(self.physical)

    def store(self, resets):
        # The original termination stays visible to PPO. Each retry starts a fresh on-policy segment.
        self._move(self.sensory)
        self.advance(resets)
        self._move(self.physical, save=True)
        self._move(self.sensory, save=True)
        self.slot.add_(1).remainder_(LAG)
