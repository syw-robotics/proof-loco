"""PROOF depth student with posterior-mean RSSM memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import torch
import torch.nn as nn

from ..modules.rssm_memory import DeterministicRSSMMemory
from .proof_gate_student_gru_model import (
    ProofGateGruLatent,
    ProofGateGruStudentLatentSpec,
    ProofGateGruStudentVisionModel,
    hysteresis_gate,
)


@dataclass
class ProofGateRssmStudentLatentSpec(ProofGateGruStudentLatentSpec):
    """RSSM features project to the teacher terrain width, ``rnn_hidden_dim``."""

    rssm_cfg: dict[str, Any] = field(default_factory=lambda: {"deter_dim": 128, "stoch_dim": 32})

    def build(self, model: nn.Module) -> nn.Module:
        return ProofGateRssmLatent(self, model)


def _batched_head(head, inputs: torch.Tensor) -> torch.Tensor:
    """Group four time steps at a time to limit FP32 rounding changes on large rollouts."""
    return torch.cat([head(chunk) for chunk in inputs.split(4)])


class ProofGateRssmStudentVisionModel(ProofGateGruStudentVisionModel):
    """PROOF vision student that gates the RSSM terrain estimate before the action head."""

    latent_spec_class = ProofGateRssmStudentLatentSpec

    @torch.no_grad()
    def encode_frozen_prop(self, prop: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        """Cache the fixed prop features until the normalizer updates after the rollout."""
        adapter = self.latent_adapter
        normalized = adapter.prop_normalizer(prop.flatten(0, 1))
        encoded = adapter.prop_encoder(normalized)
        last = adapter.append_obs.select(normalized)
        return encoded.unflatten(0, prop.shape[:2]), last.unflatten(0, prop.shape[:2])

    def forward_sequence(self, prop_features, image_features, dones, *, warmup):
        """Replay RSSM and hysteresis in time order. Only independent heads can batch steps."""
        adapter = self.latent_adapter
        spec = self.latent_spec
        prop, last = prop_features
        means = []
        for inputs, done in zip(torch.cat((prop, image_features), dim=-1), dones):
            means.append(adapter.rnn(inputs).squeeze(0))
            adapter.rnn.reset(done)
        mu = torch.stack(means)

        estimate = torch.cat((mu.detach(), image_features.detach(), prop), dim=-1)
        log_var = _batched_head(adapter.log_var_head, estimate).clamp(*spec.log_var_clip_range)
        gate_input = torch.cat((prop, log_var.detach(), mu.detach()), dim=-1)
        raw_gate = torch.sigmoid(_batched_head(adapter.gate, gate_input))
        # A terminal frame uses the current gate. Close it for the first frame of the next episode.
        opened = torch.zeros_like(raw_gate[0], dtype=torch.bool)
        gates = []
        for value, done in zip(raw_gate.detach(), dones):
            gate = hysteresis_gate(value, opened, *spec.gate_threshold_range)
            gates.append(gate)
            opened = gate & ~done
        adapter._gate_open = opened

        actions = None
        if not warmup:
            latent = torch.cat((prop, last, torch.stack(gates) * mu), dim=-1)
            actions = _batched_head(self.forward_from_latent, latent)
        return actions, {"mu": mu, "log_var": log_var, "raw_gate": raw_gate}


class ProofGateRssmLatent(ProofGateGruLatent):
    def make_memory(self, input_dim: int, output_dim: int) -> nn.Module:
        return DeterministicRSSMMemory(
            input_dim,
            output_dim,
            deter_dim=self.spec.rssm_cfg["deter_dim"],
            stoch_dim=self.spec.rssm_cfg["stoch_dim"],
        )
