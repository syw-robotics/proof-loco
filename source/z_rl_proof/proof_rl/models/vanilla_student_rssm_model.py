"""Vanilla depth student with posterior-mean RSSM memory."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import torch.nn as nn

from ..modules.rssm_memory import DeterministicRSSMMemory
from .vanilla_student_gru_model import (
    VanillaGruLatent,
    VanillaGruStudentLatentSpec,
    VanillaGruStudentVisionModel,
)


@dataclass
class VanillaRssmStudentLatentSpec(VanillaGruStudentLatentSpec):
    """RSSM features project to the teacher terrain width, ``rnn_hidden_dim``."""

    rssm_cfg: dict[str, Any] = field(default_factory=lambda: {"deter_dim": 128, "stoch_dim": 32})

    def build(self, model: nn.Module) -> nn.Module:
        return VanillaRssmLatent(self, model)


class VanillaRssmStudentVisionModel(VanillaGruStudentVisionModel):
    """Vanilla vision student with the RSSM terrain estimate in the heightmap slot."""

    latent_spec_class = VanillaRssmStudentLatentSpec


class VanillaRssmLatent(VanillaGruLatent):
    def make_memory(self, input_dim: int, output_dim: int) -> nn.Module:
        return DeterministicRSSMMemory(
            input_dim,
            output_dim,
            deter_dim=self.spec.rssm_cfg["deter_dim"],
            stoch_dim=self.spec.rssm_cfg["stoch_dim"],
        )
