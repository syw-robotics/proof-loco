"""Depth student that estimates the PROOF heightmap latent with a variance net and a gate.

Latent layout matches the PROOF teacher: ``[prop_latent, last_prop, gate * mu]``.
The variance net and gate read detached features; intermediates are returned via
``forward_with_context``.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn as nn
from tensordict import TensorDict

from z_rl.modules import HiddenState, MLP

from .vanilla_student_gru_model import (
    VanillaGruLatent,
    VanillaGruStudentLatentSpec,
    VanillaGruStudentVisionModel,
)


@dataclass
class ProofGateGruStudentLatentSpec(VanillaGruStudentLatentSpec):
    """PROOF prop encoder, depth CNN, GRU mean, variance net, and hysteresis gate."""

    gate_hidden_dims: tuple[int, ...] = (64, 64)
    gate_activation: str = "elu"
    gate_threshold_range: tuple[float, float] = (0.5, 0.8)
    gate_alpha_range: tuple[float, float] = (0.8, 0.8)
    log_var_hidden_dims: tuple[int, ...] = (64, 64)
    log_var_activation: str = "elu"
    log_var_clip_range: tuple[float, float] = (-8.0, 5.0)

    def build(self, model: nn.Module) -> nn.Module:
        return ProofGateGruLatent(self, model)


class ProofGateGruStudentVisionModel(VanillaGruStudentVisionModel):
    """PROOF depth student whose action head reads the gated terrain latent."""

    latent_spec_class = ProofGateGruStudentLatentSpec

    def forward(
        self,
        obs: TensorDict,
        masks: torch.Tensor | None = None,
        hidden_state: HiddenState = None,
        stochastic_output: bool = False,
        force_open_gate: bool = False,
    ) -> torch.Tensor:
        del masks, hidden_state
        latent = self.latent_adapter(obs, force_open_gate=bool(force_open_gate))
        return self.forward_from_latent(latent, stochastic_output)

    def forward_with_context(
        self,
        obs: TensorDict,
        masks: torch.Tensor | None = None,
        hidden_state: HiddenState = None,
        stochastic_output: bool = False,
        force_open_gate: bool = False,
    ) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        del masks, hidden_state
        latent, context = self.latent_adapter.forward_with_context(obs, force_open_gate=bool(force_open_gate))
        return self.forward_from_latent(latent, stochastic_output), context

    def onnx_export_modules(self) -> list[tuple[str, nn.Module]]:
        from .export.proof_gate_student_export import proof_gate_onnx_modules

        return proof_gate_onnx_modules(self)


class ProofGateGruLatent(VanillaGruLatent):
    """``[prop_latent, last_prop, gate * mu]`` with a detached variance net and gate."""

    def __init__(self, spec: ProofGateGruStudentLatentSpec, model: nn.Module) -> None:
        close_thr, open_thr = spec.gate_threshold_range
        if not 0.0 <= close_thr <= open_thr <= 1.0:
            raise ValueError(f"Gate thresholds must satisfy 0 <= close <= open <= 1, got {spec.gate_threshold_range}.")
        super().__init__(spec, model)
        prop_dim, mu_dim, cnn_dim = spec.prop_latent_dim, spec.rnn_hidden_dim, spec._cnn_latent_dim
        self.log_var_head = MLP(
            mu_dim + cnn_dim + prop_dim,
            mu_dim,
            spec.log_var_hidden_dims,
            spec.log_var_activation,
            first_non_muon=True,
            last_non_muon=True,
        )
        self.gate = MLP(
            prop_dim + mu_dim + mu_dim,
            1,
            spec.gate_hidden_dims,
            spec.gate_activation,
            first_non_muon=True,
            last_non_muon=True,
        )
        self._gate_open: torch.Tensor | None = None
        # Output layout: [prop_latent, last_prop, gate * mu].
        self.group_latent_slices[spec.image_obs_group] = slice(
            prop_dim + spec.append_obs_dim, prop_dim + spec.append_obs_dim + mu_dim
        )

    def forward_with_context(
        self, obs: TensorDict, *, force_open_gate: bool = False
    ) -> tuple[torch.Tensor, dict[str, torch.Tensor]]:
        prop = self.prop_normalizer(obs[self.spec.prop_obs_group])
        prop_latent = self.prop_encoder(prop)
        cnn_latent = self.image_encoder(obs[self.spec.image_obs_group])
        mu = self.rnn(torch.cat([prop_latent, cnn_latent], dim=-1)).squeeze(0)
        detached = torch.cat([mu.detach(), cnn_latent.detach(), prop_latent.detach()], dim=-1)
        log_var = self.log_var_head(detached).clamp(*self.spec.log_var_clip_range)
        raw_gate, gate = self._compute_gate(prop_latent, log_var, mu, force_open_gate)
        latent = torch.cat([prop_latent, self.append_obs.select(prop), gate * mu], dim=-1)
        return latent, {"latent": latent, "mu": mu, "log_var": log_var, "raw_gate": raw_gate, "gate": gate}

    def forward(self, obs: TensorDict, *, force_open_gate: bool = False) -> torch.Tensor:
        latent, _ = self.forward_with_context(obs, force_open_gate=force_open_gate)
        return latent

    def reset(self, dones: torch.Tensor | None = None, hidden_state: HiddenState = None) -> None:
        super().reset(dones, hidden_state)
        if dones is None or self._gate_open is None:
            self._gate_open = None
        else:
            self._gate_open[dones.view(-1).bool()] = False

    def _compute_gate(
        self, prop_latent: torch.Tensor, log_var: torch.Tensor, mu: torch.Tensor, force_open: bool
    ) -> tuple[torch.Tensor, torch.Tensor]:
        if force_open:
            ones = log_var.new_ones(*log_var.shape[:-1], 1)
            self._gate_open = torch.ones_like(ones, dtype=torch.bool)
            return ones, ones
        gate_input = torch.cat([prop_latent.detach(), log_var.detach(), mu.detach()], dim=-1)
        raw_gate = torch.sigmoid(self.gate(gate_input))
        prev_open = (
            self._gate_open
            if self._gate_open is not None and self._gate_open.shape == raw_gate.shape
            else torch.zeros_like(raw_gate, dtype=torch.bool)
        )
        gate_open = hysteresis_gate(raw_gate, prev_open, *self.spec.gate_threshold_range)
        self._gate_open = gate_open.detach()
        return raw_gate, gate_open.to(dtype=raw_gate.dtype)


def hysteresis_gate(
    raw_gate: torch.Tensor, previous_open: torch.Tensor, close_threshold: float, open_threshold: float
) -> torch.Tensor:
    """Open at ``open_threshold`` and close at ``close_threshold``."""
    return torch.where(previous_open, raw_gate >= close_threshold, raw_gate >= open_threshold)
