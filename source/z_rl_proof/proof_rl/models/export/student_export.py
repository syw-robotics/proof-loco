"""ONNX export for Vanilla and PROOF vision students.

The split actor reads ``obs = concat(prop, depth_image_latent)``. Feed each
recurrent state output back into its corresponding input on the next step.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

import torch
import torch.nn as nn

from ...modules.rssm_memory import DeterministicRSSMMemory
from ..proof_gate_student_gru_model import ProofGateGruLatent

if TYPE_CHECKING:
    from ..vanilla_student_gru_model import VanillaGruStudentVisionModel


class StudentDepthEncoderExport(nn.Module):
    """CNN and projection used by ``depth_encoder.onnx``."""

    def __init__(self, model: VanillaGruStudentVisionModel) -> None:
        super().__init__()
        latent = model.latent_adapter
        image_group = latent.spec.image_obs_group
        self.image_encoder = copy.deepcopy(latent.image_encoder)
        self.image_shape = tuple(int(dim) for dim in model.obs_group_shapes[image_group])

    def forward(self, depth_image: torch.Tensor) -> torch.Tensor:
        return self.image_encoder(depth_image)

    def get_dummy_inputs(self) -> tuple[torch.Tensor, ...]:
        return (next(self.parameters()).new_zeros(1, *self.image_shape),)

    @property
    def input_names(self) -> list[str]:
        return ["depth_image"]

    @property
    def output_names(self) -> list[str]:
        return ["depth_image_latent"]


class StudentActorExport(nn.Module):
    """Single-step actor with explicit recurrent state and optional PROOF gate state."""

    def __init__(self, model: VanillaGruStudentVisionModel) -> None:
        super().__init__()
        latent = model.latent_adapter
        self.prop_normalizer = copy.deepcopy(latent.prop_normalizer)
        self.prop_encoder = copy.deepcopy(latent.prop_encoder)
        self.head = copy.deepcopy(model.head)
        if model.distribution is None:
            self.deterministic_output = nn.Identity()
        else:
            self.deterministic_output = copy.deepcopy(model.distribution.as_deterministic_output_module())
        self.prop_dim = int(self.prop_normalizer.input_shape[-1])
        self.cnn_latent_dim = int(latent.spec._cnn_latent_dim)
        index = latent.append_obs.meta
        device = next(self.prop_encoder.parameters()).device
        if isinstance(index, slice):
            index = torch.arange(self.prop_dim, dtype=torch.long, device=device)[index]
        else:
            index = index.detach().to(device=device, dtype=torch.long).reshape(-1).clone()
        self.register_buffer("append_index", index)

        memory = latent.rnn
        if isinstance(memory, DeterministicRSSMMemory):
            # Exclude the live state, which may hold tensors with autograd history.
            memory = copy.copy(memory)
            memory.hidden_state = None
            self.memory = copy.deepcopy(memory)
            self.state_names = ("deter", "stoch")
            self.state_shapes = ((1, memory.deter_dim), (1, memory.stoch_dim))
        else:
            self.memory = copy.deepcopy(memory.rnn)
            self.state_names = ("h",)
            self.state_shapes = ((self.memory.num_layers, 1, self.memory.hidden_size),)

        self.gate = None
        if isinstance(latent, ProofGateGruLatent):
            self.gate = copy.deepcopy(latent.gate)
            self.log_var_head = copy.deepcopy(latent.log_var_head)
            self.close_threshold, self.open_threshold = latent.spec.gate_threshold_range
            self.log_var_min, self.log_var_max = latent.spec.log_var_clip_range

    def forward(self, obs: torch.Tensor, *state: torch.Tensor) -> tuple[torch.Tensor, ...]:
        prop = self.prop_normalizer(obs[..., : self.prop_dim])
        prop_latent = self.prop_encoder(prop)
        cnn_latent = obs[..., self.prop_dim :]
        embed = torch.cat([prop_latent, cnn_latent], dim=-1)
        if isinstance(self.memory, DeterministicRSSMMemory):
            deter_in, stoch_in, *gate_state = state
            mu, deter_out, stoch_out = self.memory.step(embed, deter_in, stoch_in)
            state_out = (deter_out, stoch_out)
        else:
            h_in, *gate_state = state
            sequence, h_out = self.memory(embed.unsqueeze(0), h_in)
            mu = sequence[0]
            state_out = (h_out,)

        last_prop = prop.index_select(1, self.append_index)
        gate_outputs: tuple[torch.Tensor, ...] = ()
        if self.gate is None:
            latent = torch.cat([prop_latent, mu, last_prop], dim=-1)
        else:
            gate_in, gate_valid_in, gate_open_in = gate_state
            features = torch.cat([mu, cnn_latent, prop_latent], dim=-1)
            log_var = self.log_var_head(features).clamp(self.log_var_min, self.log_var_max)
            raw_gate = torch.sigmoid(self.gate(torch.cat([prop_latent, log_var, mu], dim=-1)))
            # The demo runtime requires float arithmetic for hysteresis.
            previous = gate_open_in.to(dtype=raw_gate.dtype)
            above_close = (raw_gate >= self.close_threshold).to(dtype=raw_gate.dtype)
            above_open = (raw_gate >= self.open_threshold).to(dtype=raw_gate.dtype)
            gate = previous * above_close + (1.0 - previous) * above_open
            latent = torch.cat([prop_latent, last_prop, gate * mu], dim=-1)
            # The demo feeds gate_in and gate_valid_in and expects both values echoed.
            gate_outputs = (gate, gate_valid_in, gate >= 0.5, gate_in)
        actions = self.deterministic_output(self.head(latent))
        return actions, *state_out, *gate_outputs

    def get_dummy_inputs(self) -> tuple[torch.Tensor, ...]:
        obs = next(self.prop_encoder.parameters()).new_zeros(1, self.prop_dim + self.cnn_latent_dim)
        state = tuple(obs.new_zeros(shape) for shape in self.state_shapes)
        if self.gate is None:
            return obs, *state
        gate = obs.new_zeros(1, 1)
        return obs, *state, gate, torch.zeros_like(gate), torch.zeros_like(gate, dtype=torch.bool)

    @property
    def input_names(self) -> list[str]:
        names = ["obs", *(f"{name}_in" for name in self.state_names)]
        if self.gate is not None:
            names.extend(["gate_in", "gate_valid_in", "gate_open_in"])
        return names

    @property
    def output_names(self) -> list[str]:
        names = ["actions", *(f"{name}_out" for name in self.state_names)]
        if self.gate is not None:
            names.extend(["gate_out", "gate_valid_out", "gate_open_out", "gate_in_out"])
        return names


class StudentPolicyExport(nn.Module):
    """Full policy with proprioception and raw depth as separate inputs."""

    def __init__(self, model: VanillaGruStudentVisionModel) -> None:
        super().__init__()
        self.encoder = StudentDepthEncoderExport(model)
        self.actor = StudentActorExport(model)

    def forward(self, obs: torch.Tensor, depth_image: torch.Tensor, *state: torch.Tensor) -> tuple[torch.Tensor, ...]:
        packed_obs = torch.cat([obs, self.encoder(depth_image)], dim=-1)
        return self.actor(packed_obs, *state)

    def get_dummy_inputs(self) -> tuple[torch.Tensor, ...]:
        obs, *state = self.actor.get_dummy_inputs()
        return (obs[..., : self.actor.prop_dim], *self.encoder.get_dummy_inputs(), *state)

    @property
    def input_names(self) -> list[str]:
        return ["obs", *self.encoder.input_names, *self.actor.input_names[1:]]

    @property
    def output_names(self) -> list[str]:
        return self.actor.output_names
