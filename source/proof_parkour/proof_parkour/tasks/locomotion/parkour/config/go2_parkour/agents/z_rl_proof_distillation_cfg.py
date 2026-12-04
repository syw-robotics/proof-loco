from isaaclab.utils import configclass

from proof_rl.rl_cfg import (
    ProofGateDistillationAlgorithmCfg,
    ProofGateGruStudentLatentSpecCfg,
    ProofGateRssmStudentLatentSpecCfg,
)
from z_rl.adaptor.isaaclab import ZRlComposableModelCfg, ZRlDistillationRunnerCfg

from .z_rl_proof_ppo_cfg import ProofHeightmapParkourPPORunnerCfg

_TEACHER_ACTOR = ProofHeightmapParkourPPORunnerCfg().actor
_HEIGHTMAP_LATENT_DIM = int(_TEACHER_ACTOR.encoder_cfgs["heightmap"]["output_dim"])


@configclass
class ProofVisionParkourDistillationRunnerCfg(ZRlDistillationRunnerCfg):
    """Distill the PROOF heightmap teacher into a depth student with a variance net and a gate."""

    num_steps_per_env = 24
    max_iterations = 10000
    save_interval = 500
    experiment_name = "parkour_proof_vision_distill"
    obs_groups = {
        "student": ["prop", "depth_image"],
        "teacher": ["prop", "heightmap", "depth_corrupt"],
    }
    student = ZRlComposableModelCfg(
        class_name="proof_rl.models.proof_gate_student_gru_model:ProofGateGruStudentVisionModel",
        hidden_dims=[512, 256, 128],
        activation="elu",
        obs_normalization=_TEACHER_ACTOR.obs_normalization,  # Default for vector observations only.
        init_weights=0.01,
        latent_spec=ProofGateGruStudentLatentSpecCfg(
            prop_encoder_cfg=dict(_TEACHER_ACTOR.encoder_cfgs["prop"]),
            rnn_hidden_dim=_HEIGHTMAP_LATENT_DIM,
            cnn_projection_cfg={
                "hidden_dims": [128],
                "output_dim": _HEIGHTMAP_LATENT_DIM,
                "activation": "relu",
            },
        ),
    )
    # Heightmap PPO uses ``exterio_mask``; vision distill feeds the same flag as ``depth_corrupt``.
    teacher = _TEACHER_ACTOR.replace(mask_obs_group="depth_corrupt")
    algorithm = ProofGateDistillationAlgorithmCfg(
        num_learning_epochs=5,
        learning_rate=1.0e-4,
        gradient_length=24,
        max_grad_norm=1.0,
        loss_type="mse",
        behavior_loss_coef=2.0,
        nll_loss_coef=1.0,
        gate_loss_coef=1.0,
        latent_loss_coef=2.0,
        latent_warmup_iterations=500,
        initialize_student_from_teacher=True,
        teacher_mask_obs_group="depth_corrupt",
        frozen_prop_encoder=True,
        student_stochastic_output=False,
        use_muon=True,
    )


@configclass
class ProofGateRssmVisionParkourDistillationRunnerCfg(ProofVisionParkourDistillationRunnerCfg):
    """PROOF distillation with posterior-mean RSSM memory and a bounded terrain readout.

    Retains the GRU student's CNN, prop encoder, head and training losses.
    """

    experiment_name = "parkour_proof_rssm_vision_distill"
    student = ProofVisionParkourDistillationRunnerCfg().student.replace(
        class_name="proof_rl.models.proof_gate_student_rssm_model:ProofGateRssmStudentVisionModel",
        latent_spec=ProofGateRssmStudentLatentSpecCfg(
            prop_encoder_cfg=dict(_TEACHER_ACTOR.encoder_cfgs["prop"]),
            rnn_hidden_dim=_HEIGHTMAP_LATENT_DIM,
        ),
    )
