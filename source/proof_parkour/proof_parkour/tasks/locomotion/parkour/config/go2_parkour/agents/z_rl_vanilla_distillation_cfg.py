from isaaclab.utils import configclass

from proof_rl.rl_cfg import (
    VanillaGruStudentLatentSpecCfg,
    VanillaRssmStudentLatentSpecCfg,
    VanillaStudentDistillationAlgorithmCfg,
)
from z_rl.adaptor.isaaclab import ZRlComposableModelCfg, ZRlDistillationRunnerCfg

from .z_rl_vanilla_ppo_cfg import VanillaHeightmapParkourPPORunnerCfg

_TEACHER_ACTOR = VanillaHeightmapParkourPPORunnerCfg().actor
_HEIGHTMAP_LATENT_DIM = int(_TEACHER_ACTOR.encoder_cfgs["heightmap"]["output_dim"])


@configclass
class VanillaVisionParkourDistillationRunnerCfg(ZRlDistillationRunnerCfg):
    """Distill the vanilla heightmap teacher into a GRU depth student.

    ``mu`` is a GRU over the prop latent and the depth CNN latent, and its width matches the
    heightmap latent. The head sees ``[prop_latent, mu, last_prop]``, the same layout as the
    vanilla teacher. Loading an RL checkpoint copies the prop encoder, its normalizer, and the head.
    """

    num_steps_per_env = 24
    max_iterations = 10000
    save_interval = 500
    experiment_name = "parkour_vanilla_vision_distill"
    obs_groups = {
        "student": ["prop", "depth_image"],
        "teacher": ["prop", "heightmap"],
    }
    student = ZRlComposableModelCfg(
        class_name="proof_rl.models.vanilla_student_gru_model:VanillaGruStudentVisionModel",
        hidden_dims=[512, 256, 128],
        activation="elu",
        obs_normalization=_TEACHER_ACTOR.obs_normalization,  # Default for vector observations only.
        init_weights=0.01,
        latent_spec=VanillaGruStudentLatentSpecCfg(
            prop_encoder_cfg=dict(_TEACHER_ACTOR.encoder_cfgs["prop"]),
            rnn_hidden_dim=_HEIGHTMAP_LATENT_DIM,
            cnn_projection_cfg={
                "hidden_dims": [128],
                "output_dim": _HEIGHTMAP_LATENT_DIM,
                "activation": "relu",
            },
        ),
    )
    teacher = _TEACHER_ACTOR.copy()
    algorithm = VanillaStudentDistillationAlgorithmCfg(
        class_name="proof_rl.algorithms.vanilla_student_distillation:VanillaStudentDistillation",
        num_learning_epochs=5,
        learning_rate=1.0e-4,
        gradient_length=24,
        max_grad_norm=1.0,
        loss_type="mse",
        behaviour_loss_coef=1.0,
        latent_loss_coef=1.0,
        student_stochastic_output=False,
        use_muon=True,
        frozen_prop_encoder=True,
        warmup_iters=500,
        initialize_student_from_teacher=True,
    )


@configclass
class VanillaRssmVisionParkourDistillationRunnerCfg(VanillaVisionParkourDistillationRunnerCfg):
    """Vanilla distillation with posterior-mean RSSM memory and a bounded terrain readout.

    Retains the GRU student's CNN, prop encoder, head and training losses.
    """

    experiment_name = "parkour_vanilla_rssm_vision_distill"
    student = VanillaVisionParkourDistillationRunnerCfg().student.replace(
        class_name="proof_rl.models.vanilla_student_rssm_model:VanillaRssmStudentVisionModel",
        latent_spec=VanillaRssmStudentLatentSpecCfg(
            prop_encoder_cfg=dict(_TEACHER_ACTOR.encoder_cfgs["prop"]),
            rnn_hidden_dim=_HEIGHTMAP_LATENT_DIM,
        ),
    )
