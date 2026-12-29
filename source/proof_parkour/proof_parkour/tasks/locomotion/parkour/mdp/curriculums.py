"""PROOF PATR. Borrow within a command group and sample difficulty by tile success."""

from dataclasses import replace
from functools import wraps

import torch
import warp as wp
from isaaclab.managers import ManagerTermBase
from isaaclab.utils.string import string_to_callable
from isaaclab_experimental import mdp2
from isaaclab_experimental.mdp2.eager import TermContext
from locolab.tasks.manager_based.locomotion.velocity.mdp import terrain_levels_patr
from locolab.tasks.manager_based.locomotion.velocity.mdp2 import patr
from locolab.utils.curriculum import resume_fields

from .terrain import terrain_type_mask


def uses_patr(env, patr_type=terrain_levels_patr):
    levels = getattr(env.cfg.curriculum, "terrain_levels", None)
    if levels is None:
        return False
    func = string_to_callable(levels.func) if isinstance(levels.func, str) else levels.func
    return isinstance(func, type) and issubclass(func, patr_type)


@wp.func
def _finished(
    world: int, terminated: wp.array(dtype=bool), timeout: wp.array(dtype=bool), finished: wp.array(dtype=float)
):
    # Reset sees the outgoing episode's state, but its length has already been cleared.
    # -1 is a physical failure, +1 is a clean timeout (including the map boundary).
    finished[world] = wp.where(terminated[world], -1.0, float(timeout[world]))


@wp.kernel
def _collect(
    mask: wp.array(dtype=bool),
    distance: wp.array(dtype=float),
    commanded: wp.array(dtype=float),
    grid: patr._Grid,
    state: patr._Progress,
    rng: wp.array(dtype=int),
    active: wp.array(dtype=bool),
    promote: float,
    rho_down: float,
):
    w = wp.tid()
    if not mask[w] or active[w] or state.finished[w] == 0.0:
        return
    wp.atomic_max(state.any_done, 0, 1)
    col = int(grid.assigned[w])
    row = int(grid.levels[w])
    success = distance[w] > promote
    if commanded[w] > 0.0 or success:
        wp.atomic_add(state.delta, row, col, 0, 1.0)
        # Only the allocation score requires survival. Preserve the home-level curriculum.
        if success and state.finished[w] > 0.0:
            wp.atomic_add(state.delta, row, col, 1, 1.0)

    kind = int(grid.types[grid.home_columns[w]])
    if int(grid.types[col]) == kind:
        level = state.home[w]
        if success:
            level += 1.0
        elif distance[w] < rho_down * commanded[w]:
            level = wp.max(level - 1.0, 0.0)
        if level >= float(state.delta.shape[0]):
            level = wp.floor(wp.randf(wp.rand_init(rng[w], 0)) * float(state.delta.shape[0]))
        wp.atomic_add(state.sums, kind, level - state.home[w])
        state.home[w] = level


@wp.func
def _destination(
    grid: patr._Grid,
    scores: wp.array(dtype=float),
    seed: int,
    s_cut: float,
    alpha: float,
    forward: wp.array(dtype=bool),
    kind: int,
):
    # Never compare command families with different net-displacement distributions.
    deficit = float(0.0)
    total = float(0.0)
    for k in range(scores.shape[0]):
        if forward[k] == forward[kind] and grid.starts[k] != grid.starts[k + 1]:
            priority = wp.max(s_cut - scores[k], 0.0)
            deficit += priority
            total += priority * priority
    if wp.randf(wp.rand_init(seed, 1)) >= (1.0 - alpha) * wp.min(deficit / s_cut, 1.0):
        return -1

    target = total * wp.randf(wp.rand_init(seed, 2))
    cdf = float(0.0)
    for k in range(scores.shape[0]):
        start = int(grid.starts[k])
        size = int(grid.starts[k + 1]) - start
        if forward[k] == forward[kind] and size > 0:
            priority = wp.max(s_cut - scores[k], 0.0)
            cdf += priority * priority
            if cdf > target:
                return start + int(wp.randf(wp.rand_init(seed, 3)) * float(size))
    return -1


@wp.func
def _guest_level(totals: wp.array3d(dtype=float), col: int, seed: int, s_cut: float, minimum: float, fallback: float):
    # One weighted sample within the selected column. Cold columns keep the mean home level.
    rng = wp.rand_init(seed, 4)
    level = fallback
    total = float(0.0)
    for row in range(totals.shape[0]):
        n = totals[row, col, 0]
        if n >= minimum:
            rate = totals[row, col, 1] / n
            weight = rate * wp.max(s_cut - rate, 0.0)
            total += weight
            if wp.randf(rng) * total < weight:
                level = float(row)
    return level


@wp.kernel
def _assign(
    mask: wp.array(dtype=bool),
    grid: patr._Grid,
    state: patr._Progress,
    rng: wp.array(dtype=int),
    env_origins: wp.array(dtype=wp.vec3),
    forward: wp.array(dtype=bool),
    retry: wp.array(dtype=bool),
    s_cut: float,
    alpha: float,
    min_episodes: float,
):
    w = wp.tid()
    if not mask[w]:
        return
    col = int(grid.home_columns[w])
    kind = int(grid.types[col])
    # Explicit resets, including resume, reapply the saved tile without scoring it.
    if state.finished[w] != 0.0 and not retry[w]:
        row = state.home[w]
        if state.scores[kind] >= s_cut:
            index = _destination(grid, state.scores, rng[w], s_cut, alpha, forward, kind)
            if index >= 0:
                col = int(grid.columns[index])
                dest = int(grid.types[col])
                row = wp.rint(state.sums[dest] / float(grid.home_counts[dest]))
                row = _guest_level(state.totals, col, rng[w], s_cut, min_episodes, row)
        state.column[w] = float(col)
        state.level[w] = row

    col = int(state.column[w])
    previous = int(grid.terrain_ids[w])
    current = int(grid.types[col])
    if previous != current:
        wp.atomic_sub(state.counts, previous, 0, 1.0)
        wp.atomic_add(state.counts, current, 0, 1.0)
        if previous != kind:
            wp.atomic_sub(state.counts, previous, 2, 1.0)
        if current != kind:
            wp.atomic_add(state.counts, current, 2, 1.0)
    wp.atomic_sub(state.counts, previous, 1, float(grid.levels[w]))
    wp.atomic_add(state.counts, current, 1, state.level[w])
    grid.assigned[w] = wp.int64(col)
    grid.levels[w] = wp.int64(state.level[w])
    grid.terrain_ids[w] = grid.types[col]
    env_origins[w] = grid.origins[int(state.level[w]), col]


def _reset(
    mask,
    cache,
    distance,
    commanded,
    steps,
    env_origins,
    forward,
    retry,
    active,
    rng,
    promote,
    rho_down,
    s_cut,
    alpha,
    stats_decay,
    min_episodes,
):
    grid, state = cache["grid"], cache["state"]
    state.delta.zero_()
    state.any_done.zero_()
    n = mask.shape[0]
    wp.launch(_collect, n, [mask, distance, commanded, grid, state, rng, active, promote, rho_down], device=mask.device)
    wp.launch(
        patr._score,
        state.scores.shape[0],
        [grid, state, steps, stats_decay, cache["horizon"], min_episodes],
        device=mask.device,
    )
    wp.launch(
        _assign,
        n,
        [mask, grid, state, rng, env_origins, forward, retry, s_cut, alpha, min_episodes],
        device=mask.device,
    )
    wp.launch(patr._report, 1, [grid, state], device=mask.device)


@resume_fields("curriculum.terrain_levels.func.progress")
class ProofPATR(terrain_levels_patr):
    """Use the same grouped, per-tile curriculum in Torch and native MDP2."""

    def __init__(self, cfg, env):
        ManagerTermBase.__init__(self, cfg, env)
        if getattr(env, "native_execution", False):
            return  # MDP2 allocates the event state when it compiles the task.

        event = self.bind(mdp2.TaskCfg())
        state = {}
        for name, field in event.term.state.items():
            shape = tuple(env.num_envs if dim == "worlds" else dim for dim in field.shape)
            state[name] = torch.full(shape, field.initial, device=env.device)
        steps = torch.zeros(env.num_envs, dtype=torch.int32, device=env.device)
        ctx = TermContext(env.num_envs, env.step_dt, {"steps": steps}, {}, state, None, {}, env)
        event.term.init(ctx, **event.params)
        self.cache = ctx.cache
        self.finished = state["finished"]
        self.params = dict(event.params)
        self.params.pop("duration")

    def bind(self, task):
        env = self._env
        params = self.cfg.params.copy()
        params.pop("log_by_terrain_type")
        asset = params.pop("asset_cfg")
        patr.add_patr(task, env.scene.terrain.cfg.terrain_generator, env.cfg.episode_length_s, asset=asset.name, **params)
        event = task.events["terrain_levels"]
        event.term = replace(event.term, init=self._init, warp=mdp2.Implementation(compute=_reset, update=_finished))
        self._saved_fields = [name for name, field in event.term.state.items() if field.checkpoint]
        forward = env.cfg.commands.base_velocity.terrain_groups["only_forward_terrains"]["terrain_names"]
        event.params["forward"] = wp.from_torch(terrain_type_mask(env, forward))
        if env.replay is None:
            event.params["retry"] = event.params["active"] = wp.zeros(env.num_envs, dtype=bool, device=env.device)
        else:
            event.params.update(retry=wp.from_torch(env.replay.retry), active=wp.from_torch(env.replay.active))
        return event

    def _init(self, ctx, *, duration, **params):
        patr._init(ctx, duration=duration)
        self.steps = ctx.inputs["steps"]
        # LocoLab snapshots the same live tensors on both backends, including replay statistics.
        self._live = {f"events.terrain_levels.{name}": ctx.state[name] for name in self._saved_fields}
        self._live["proof_pretrain"] = self._env.cfg.scene.feet_volume_points is None
        if self._env.replay is not None:
            self._live["replay_counts"] = self._env.replay.totals
        self.progress = self._live

    def restore_progress(self):
        # LocoLab replaces the saved field before reset. Keep Warp and captured graph views intact.
        if self.progress is self._live:
            return
        saved, self.progress = self.progress, self._live
        if saved["proof_pretrain"] != self._live["proof_pretrain"]:
            # Rough and parkour columns have different meanings. Start the new course at zero.
            self._env.common_step_counter = 0
        elif saved["events.terrain_levels.home"].numel() == self.num_envs:
            for name, value in self._live.items():
                if name != "proof_pretrain":
                    value.copy_(saved[name])
        self.steps.fill_(self._env.common_step_counter)

    @wraps(terrain_levels_patr.__call__)
    def __call__(self, env, env_ids, **params):
        if env.replay is None:
            self.steps.fill_(env.common_step_counter)
        mask = torch.zeros_like(env.reset_buf)
        mask[env_ids] = True
        done = env.reset_buf & (env.episode_length_buf > 0)
        self.finished.copy_(done.float()).masked_fill_(done & env.termination_manager.terminated, -1.0)
        origin = env.scene.env_origins
        position = env.scene[params["asset_cfg"].name].data.root_pos_w.torch
        command = env.command_manager.get_command("base_velocity")
        distance = torch.linalg.vector_norm(position[:, :2] - origin[:, :2], dim=1)
        commanded = torch.linalg.vector_norm(command[:, :2], dim=1) * env.max_episode_length_s
        rng = torch.randint(2**31, (env.num_envs,), dtype=torch.int32, device=env.device)
        _reset(
            wp.from_torch(mask), self.cache, wp.from_torch(distance), wp.from_torch(commanded),
            wp.from_torch(self.steps), wp.from_torch(origin, dtype=wp.vec3),
            rng=wp.from_torch(rng), **self.params,
        )
        tags, values = self.cache["curriculum_logs"]
        return dict(zip(tags, values)) if params["log_by_terrain_type"] else values[0]
