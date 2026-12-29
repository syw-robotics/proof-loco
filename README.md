
<h1 align="center">PROOF: <u>P</u>erceptive <u>R</u>obustness via <u>O</u>ut-<u>o</u>f-Distribution <u>F</u>allback for Legged Locomotion</h1>

<p align="center"><b>Conference on Robot Learning (CoRL) 2026</b></p>

<div align="center">

[[Website]](https://syw-robotics.github.io/proof-loco/)
[[arXiv]](https://arxiv.org/pdf/2611.18305)
[[Online Demo]](https://syw-robotics.github.io/proof-loco/#interactive-demo)

<img src="./assets/sustech-tsinghua-hkustgz-pcl.png" height="60"/>

<br>

[![IsaacLab](https://img.shields.io/badge/IsaacLab-3.1-6F8575.svg?style=flat-square)](https://github.com/isaac-sim/IsaacLab) [![Python](https://img.shields.io/badge/python-3.12-6E8197.svg?style=flat-square)](https://docs.python.org/3/whatsnew/3.12.html) [![Linux platform](https://img.shields.io/badge/Platform-linux--64-9B866B.svg?style=flat-square)](https://releases.ubuntu.com/22.04/) [![License: BSD-3-Clause](https://img.shields.io/badge/License-BSD--3--Clause-7D828A.svg?style=flat-square)](LICENSE)


<br>

<!-- <img src="./assets/proof_teaser.png" style="max-width:800px; height:auto;"/> -->

</div>



## 🔈 Description

Considering Isaaclab has upgraded, this is a later re-implementation with:

- [LocoLab](https://github.com/syw-robotics/LocoLab): comprehensive manager based rl env for locomotion, built on IsaacLab 3.1
- [Z_RL](https://github.com/syw-robotics/z_rl): modular and flexible rl code, built on [rsl_rl](https://github.com/leggedrobotics/rsl_rl)

Additional features includes: muon optimizer, symmetry augmentation, more comprehensive terrains, student estimation warmup ...

## 📝 Todo List

- [x] Release training code
- [ ] Release deployment code


## ⚙️ Installation

Install [Isaac Lab 3.1](https://github.com/isaac-sim/IsaacLab), [LocoLab](https://github.com/syw-robotics/LocoLab), [Z_RL](https://github.com/syw-robotics/z_rl) and this repo:

We recommend using [uv](https://docs.astral.sh/uv/) to manage python envs.

For a first-time installation, run the commands below in order:

```bash
# Make sure uv is installed and create a workspace.
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"

mkdir -p ~/<directory-you-like>
cd ~/<directory-you-like>


# Clone dependencies and PROOF. The tested Isaac Lab revision pins Newton 7fe30483.
git clone --branch main https://github.com/isaac-sim/IsaacLab.git
git -C IsaacLab checkout b417cecc7e0
git clone https://github.com/syw-robotics/LocoLab.git
git clone https://github.com/syw-robotics/z_rl.git
git clone https://github.com/syw-robotics/proof-loco.git


# Create and activate Python 3.12, then install the stack.
uv venv --python 3.12 .venv
source .venv/bin/activate


# Install dependencies
bash LocoLab/install.sh "$PWD/IsaacLab" "$PWD/z_rl"


# Install this repo's packages
cd proof-loco
uv pip install -e source/proof_parkour -e source/z_rl_proof


# For later sessions
source ~/<directory-you-like>/.venv/bin/activate
cd ~/<directory-you-like>/proof-loco
```


### Registered tasks

- `Proof-Heightmap-Parkour-PPO-Go2`: Proof teacher with MLP encoders
- `Proof-Vision-Parkour-Distill-Go2` (alias `Proof-Vision-Parkour-GRU-Distill-Go2`): Proof student with CNN + GRU for exteroceptive estimation
- `Proof-Vision-Parkour-RSSM-Distill-Go2`: Proof student that uses a RSSM style deterministic memory to replace GRU, this latent estimation design outperforms a vanilla GRU a lot.

- `Vanilla-Heightmap-Parkour-PPO-Go2`: Vanilla teacher which fully observes exteroceptive heightmap without proprioceptive fallback
- `Vanilla-Vision-Parkour-Distill-Go2` (alias `Vanilla-Vision-Parkour-GRU-Distill-Go2`): Vanilla student which fully observe exteroceptive depth image without proprioceptive fallback
- `Vanilla-Vision-Parkour-RSSM-Distill-Go2`: Vanilla student that uses RSSM style deterministic memory to replace GRU.


## 🚀 Train & Play


https://github.com/user-attachments/assets/e9bedff1-a38e-41ad-8b9a-14969fff6c33

**🚧 Using `newton_steel` is prefered, while `physx` is also a stable choice (but mush slower)**
**🚧 `newton_mjwarp` is not yet as stable as `physx` for multi terrain locomotion (maybe mujoco 4.0 is better ?)**
**🚧 `newton_mjwarp`,`MDP2`, `BF16 mixed precision` and `PPO CUDA graph` together contribute the best GPU throughput. See [training benchmarks and implementation details](docs/accelerate_training.md) for details.**


### 1. PROOF Heightmap MLP Teacher Policy


The PROOF teacher uses Torch managers by default. The commands below select MDP2 acceleration with Newton. Use `--mdp_backend torch` or omit the flag to run with Torch. Both backends use the same clearance, PATR and failure replay rules. The default schedule is 1,500 rough-terrain iterations followed by 8,500 parkour iterations. Run the commands in order so `--resume` selects the new pretraining checkpoint.

- Pretrain on regular rough terrain.

```bash
python scripts/z_rl/train.py --task Proof-Heightmap-Parkour-PPO-Go2 --physics newton_steel --mdp_backend mdp2 --num_envs 4096 --pretrain_terrain --max_iterations 1500
```


- Resume on parkour terrain. Both stages train with the same critic inputs, including the estimated clearance between a simplified base box and the terrain (capped at 20 cm). Only the critic receives this distance.
```bash
python scripts/z_rl/train.py --task Proof-Heightmap-Parkour-PPO-Go2 --physics newton_steel --mdp_backend mdp2 --num_envs 4096 --resume --max_iterations 8500
```

In both teacher training stages, `ProofPATR` reassigns environments within the same command group and samples difficulty from tile success rates. Eligible failures rewind one second with 50% probability on gap and climb and 10% elsewhere. Retries cannot trigger another retry or affect curriculum scores. Both stages use a termination weight of −100. The hip deviation penalty stays active and the all-joint deviation penalty is disabled.

Torch and MDP2 share the curriculum checkpoint format. Resuming the same stage with the same number of environments restores terrain assignments, levels, success statistics and replay counters. Switching from pretraining to parkour starts a fresh curriculum.

- Play the teacher policy. Playback and evaluation load the full PPO checkpoint and use `ProofPATR`. The default play environment skips failure replay. `--train_env_cfg` keeps the teacher's training reset and replay behavior.

```bash
python scripts/z_rl/play.py --task Proof-Heightmap-Parkour-PPO-Go2 --physics newton_steel --num_envs 40 --viser
```

- Add `--select_terrain gap` to inspect jumps. Use `--checkpoint /path/to/model.pt` to play a specific checkpoint.
- Replace `--viser` with `--studio` for a fancy visualization, with `--viz newton_gl` or `--viz viser` to use an Isaac Lab viewer.
- Add `--info` or `--verbose` for more startup logs.

### 2. PROOF Vision Student Policy

**If student training failed or simulation is slow, see [Troubleshooting 1](#1-cudacudnn-library-conflicts-or-slow-cnn-initialization).**

- Train student distillation:

The RSSM studen replace a "peudo RSSM" structure with GRU, which has stronger memory capability and shows better latent estimation performance.

```bash
python scripts/z_rl/train.py --task Proof-Vision-Parkour-RSSM-Distill-Go2 --physics newton_steel --mdp_backend mdp2 --num_envs 4096 --teacher_checkpoint /absolute/path/to/teacher/model_xxxx.pt
```

- Play the RSSM student.

```bash
python scripts/z_rl/play.py --task Proof-Vision-Parkour-RSSM-Distill-Go2 --physics newton_steel --num_envs 40 --viser
```

- For the GRU student, use `Proof-Vision-Parkour-Distill-Go2`.


## 💛 Acknowledgement

- [IsaacLab](https://github.com/isaac-sim/IsaacLab) and [rsl_rl](https://github.com/leggedrobotics/rsl_rl)

- [InstinctLab](https://github.com/project-instinct/InstinctLab) for its camera obs pipeline and virtual obstacle implementation


## 🐛 Troubleshooting

### 1. CUDA/cuDNN library conflicts or slow CNN initialization

If student training encounters CUDA/cuDNN library conflicts or excessive convolution initialization time with dynamic batch sizes, activate your virtual environment and run the following in the same terminal before launching training or playback.

```bash
# Your uv env
export CURRENT_PY_ENV_SITE="$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"

# Prioritize the current virtual environment's cuDNN and CUDA 13 libraries.
export LD_LIBRARY_PATH="$CURRENT_PY_ENV_SITE/nvidia/cudnn/lib:$CURRENT_PY_ENV_SITE/nvidia/cu13/lib:$CURRENT_PY_ENV_SITE/torch/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

# Avoid high initialization overhead for dynamic-batch convolutions.
export TORCH_CUDNN_V8_API_DISABLED=1
```


## 📖 Citation

If you find this project useful, please consider citing:

```bibtex
@article{wang2026proof,
    title={PROOF: Perceptive Robustness via Out-of-Distribution Fallback for Legged Locomotion},
    author={Wang, Siyuan and Zhu, Dongjie and Lu, Jinxuan and Xu, Wenjun and Wang, Jiankun},
    booktitle={Conference on Robot Learning},
    year={2026}
}
```
