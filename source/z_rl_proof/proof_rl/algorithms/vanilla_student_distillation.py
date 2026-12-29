"""Distillation that seeds the student head and prop encoder from the teacher."""

from __future__ import annotations

import torch
import torch.nn as nn
from tensordict import TensorDict
from z_rl.algorithms.distillation import Distillation
from z_rl.modules.sequence import compact_sequence, encode_sequence
from z_rl.utils.checkpoint import module_state_dict_from_checkpoint


class VanillaStudentDistillation(Distillation):
    """Fit the teacher's heightmap latent and add action MSE after warmup."""

    def __init__(
        self,
        *args,
        behaviour_loss_coef: float = 1.0,
        latent_loss_coef: float = 1.0,
        frozen_prop_encoder: bool = False,
        warmup_iters: int = 0,
        initialize_student_from_teacher: bool = True,
        teacher_exterio_obs_group: str = "heightmap",
        use_muon: bool = True,
        muon_adamw_weight_decay: float = 0.01,
        **kwargs,
    ) -> None:
        if warmup_iters < 0:
            raise ValueError(f"`warmup_iters` must be >= 0, got {warmup_iters}.")
        kwargs["loss_type"] = "mse"
        kwargs["student_stochastic_output"] = False
        # Build the optimizer while every parameter is still trainable so warmup can toggle requires_grad.
        super().__init__(*args, use_muon=use_muon, muon_adamw_weight_decay=muon_adamw_weight_decay, **kwargs)

        self.behaviour_loss_coef = behaviour_loss_coef
        self.latent_loss_coef = latent_loss_coef
        self.frozen_prop_encoder = bool(frozen_prop_encoder)
        self.warmup_iters = int(warmup_iters)
        self.initialize_student_from_teacher = bool(initialize_student_from_teacher)

        spec = self._raw_student.latent_spec
        # Only a full-rollout gradient can share a CNN computation graph across all steps.
        self._reuse_frames = spec.reuse_repeated_frames and self.gradient_length == self.storage.num_transitions_per_env

        self._teacher_exterio_slice = self._raw_teacher.latent_adapter.group_latent_slices[teacher_exterio_obs_group]
        self._student_exterio_slice = self._raw_student.latent_adapter.group_latent_slices[spec.image_obs_group]

        if self.frozen_prop_encoder:
            _, prop_encoder = self._prop_checkpoint_modules()["encoder"]
            prop_encoder.requires_grad_(False)
            print(f"[{type(self).__name__}] prop encoder stays fixed.")

        if self.warmup_iters > 0:
            self._set_trainable(False)
            print(
                f"[{type(self).__name__}] warmup for {self.warmup_iters} iterations keeps prop encoder and head fixed."
            )

    def act(self, obs: TensorDict) -> torch.Tensor:
        if self.num_updates < self.warmup_iters:
            self.student.get_latent(obs)
            student_actions = None
        else:
            student_actions = self.student(obs, stochastic_output=False)
        return self.record_transition(obs, student_actions)

    def record_transition(self, obs: TensorDict, student_actions: torch.Tensor | None) -> torch.Tensor:
        with torch.no_grad():
            teacher_actions, teacher_ctx = self.teacher.forward_with_context(obs)
            target = teacher_ctx["latent"][..., self._teacher_exterio_slice]

        actions = teacher_actions if student_actions is None else student_actions.to(dtype=teacher_actions.dtype)
        self.transition.actions = actions.detach()
        self.transition.teacher_actions = teacher_actions.detach()
        self.transition.teacher_latent_target = target.detach()
        self.transition.observations = obs
        return actions

    def update(self) -> dict[str, float]:
        """Run distillation on the collected rollout."""
        warmup = self.num_updates < self.warmup_iters
        if self.num_updates == self.warmup_iters and self.warmup_iters > 0:
            self._set_trainable(True)

        self.num_updates += 1
        spec = self._raw_student.latent_spec
        packed = None
        if self._reuse_frames:
            packed = compact_sequence(self.storage.observations[spec.image_obs_group])

        use_sequence = (
            packed is not None
            and self.frozen_prop_encoder
            and not self.use_mixed_precision
            and hasattr(self.student, "forward_sequence")
        )
        prop_features = None
        if use_sequence:
            prop_features = self.student.encode_frozen_prop(self.storage.observations[spec.prop_obs_group])
            rollout = self.storage.Batch(
                observations=self.storage.observations,
                teacher_actions=self.storage.teacher_actions,
                teacher_latent_target=self.storage.teacher_latent_targets,
                dones=self.storage.dones.bool(),
            )

        autocast = torch.amp.autocast(
            device_type=torch.device(self.device).type, enabled=self.use_mixed_precision, dtype=torch.bfloat16
        )
        metric_sums: dict[str, torch.Tensor] = {}
        batch_count = 0
        loss = 0
        for _ in range(self.num_learning_epochs):
            self.student.reset(hidden_state=self.last_hidden_states[0])
            self.student.detach_hidden_state()

            # Frame indices survive optimizer steps. The trainable CNN output does not.
            features = None
            if packed is not None:
                with autocast:
                    features = encode_sequence(self._raw_student.latent_adapter.image_encoder, *packed)

            batches = (rollout,) if use_sequence else self.storage.generator()
            for step, batch in enumerate(batches):
                with autocast:
                    batch_loss, metrics = self._batch_loss(batch, step, features, prop_features, warmup)
                # Preserve the sum of per-step means before clipping. Metrics stay as means.
                loss = loss + (batch_loss * self.gradient_length if use_sequence else batch_loss)
                batch_count += 1
                for key, value in metrics.items():
                    metric_sums[key] = metric_sums.get(key, 0) + value.detach().float()

                if use_sequence or batch_count % self.gradient_length == 0:
                    self.gradient_step(loss)
                    loss = 0

                # The sequence model already applied resets in temporal order.
                if not use_sequence:
                    dones = batch.dones.view(-1)
                    self.student.reset(dones)
                    self.student.detach_hidden_state(dones)

        # Store the last hidden states for next update
        self.last_hidden_states = (self.student.get_hidden_state(), self.teacher.get_hidden_state())
        self.student.detach_hidden_state()

        # Update the normalizer from the collected rollout after optimization
        self.student.update_normalization(self.storage.observations.flatten(0, 1))

        # Clear the storage
        self.storage.clear()

        # Return the average metrics over all batches
        averages = {key: (value / batch_count).item() for key, value in metric_sums.items()}
        averages["warmup"] = float(warmup)
        return averages

    def _batch_loss(self, batch, step, features, prop_features, warmup):
        """Fit the latent during warmup, then also imitate the teacher's actions."""
        obs = batch.observations
        if prop_features is not None:
            actions, context = self.student.forward_sequence(prop_features, features, batch.dones, warmup=warmup)
        else:
            image = features[step] if features is not None else None
            actions, context = self.student.forward_with_context(obs, stochastic_output=False, image_features=image)

        loss, metrics = self.compute_latent_recon_loss(obs, context, batch.teacher_latent_target)
        if not warmup:
            metrics["behavior"] = self.loss_fn(actions, batch.teacher_actions)
            loss = loss + self.behaviour_loss_coef * metrics["behavior"]

        return loss, metrics

    def compute_latent_recon_loss(
        self, obs: TensorDict, student_ctx: dict[str, torch.Tensor], target: torch.Tensor
    ) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        latent_loss = self.loss_fn(student_ctx["latent"][..., self._student_exterio_slice], target)
        return self.latent_loss_coef * latent_loss, {"latent": latent_loss}

    def save(self) -> dict:
        saved_dict = super().save()
        saved_dict["num_updates"] = self.num_updates
        return saved_dict

    def load(self, loaded_dict: dict, load_cfg: dict | None, strict: bool) -> bool:
        from_teacher = self.initialize_student_from_teacher and (
            load_cfg is None
            and "student_state_dict" not in loaded_dict
            and ("actor_state_dict" in loaded_dict or "teacher_state_dict" in loaded_dict)
        )
        if from_teacher:
            load_cfg = {"teacher": True, "iteration": False, "student_modules": {"head": "teacher"}}

        loaded_iteration = super().load(loaded_dict, load_cfg, strict)

        if from_teacher:
            state = module_state_dict_from_checkpoint(loaded_dict, "latent_adapter", role="teacher")
            for prefix, module in self._prop_checkpoint_modules().values():
                prop_state = {key.removeprefix(prefix): value for key, value in state.items() if key.startswith(prefix)}
                module.load_state_dict(prop_state, strict=True)
            print(f"[{type(self).__name__}] initialized head and prop encoder from teacher.")
        elif loaded_iteration:
            self.num_updates = int(
                loaded_dict["num_updates"] if "num_updates" in loaded_dict else loaded_dict["iter"] + 1
            )

        if self.warmup_iters > 0:
            self._set_trainable(self.num_updates >= self.warmup_iters)

        return loaded_iteration

    def _prop_checkpoint_modules(self) -> dict[str, tuple[str, nn.Module]]:
        adapter = self._raw_student.latent_adapter
        group = self._raw_student.latent_spec.prop_obs_group
        return {
            "encoder": (f"encoders.{group}.", adapter.prop_encoder),
            "normalizer": (f"obs_normalizers.{group}.", adapter.prop_normalizer),
        }

    def _set_trainable(self, trainable: bool) -> None:
        self._raw_student.head.requires_grad_(trainable)
        if not self.frozen_prop_encoder:
            _, prop_encoder = self._prop_checkpoint_modules()["encoder"]
            prop_encoder.requires_grad_(trainable)
