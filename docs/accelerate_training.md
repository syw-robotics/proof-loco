# PROOF Go2 training acceleration

## Benchmarks

The runs used one NVIDIA RTX 4090 and 4,096 parallel environments. Each rollout collected 24 steps per environment, or 98,304 samples. FPS counts environment steps once, even though the optimizer used each rollout for five epochs.

### Full training runs

Each run collected 983,040,000 environment steps over 10,000 iterations. Wall time includes startup and checkpoint saves.

| Policy | Environment and update | Wall time | Mean FPS |
| --- | --- | ---: | ---: |
| Heightmap teacher | Newton Steel, MDP2, BF16 PPO with CUDA graphs | 30 min 34 s | 536,009 |
| RSSM student | Newton Steel, Torch MDP, FP32 with frame reuse | 1 h 50 min 37 s | 148,115 |
| RSSM student | Newton Steel, MDP2, FP32 with frame reuse and batched updates | **1 h 11 min 32 s** | **229,040** |

The teacher spent 1,500 iterations on rough terrain and 8,500 on parkour. Both students used the same parkour teacher checkpoint and seed 42. The teacher controlled the first 500 iterations, then the student controlled the remaining 9,500.

The MDP2 student run took **35.3% less time** and processed **54.6% more steps per second**. After warmup, mean rollout time fell from 372.73 to 219.81 ms and mean update time fell from 277.14 to 206.00 ms. This comparison includes both the environment and update changes. The backends also differ in initial terrain levels and random events.

### Short runs

| Workload | Baseline FPS | Optimized FPS | Speedup |
| --- | ---: | ---: | ---: |
| Teacher on rough terrain | 199,170 | 571,148 | 2.87× |
| Teacher on parkour terrain | 195,371 | 565,378 | 2.89× |
| RSSM student on Torch MDP, frame reuse alone | 116,720 | 150,277 | 1.29× |

The teacher comparison measured 500 iterations after 10 warmup iterations. It compared Torch MDP and FP32 PPO with Newton Steel, MDP2 and BF16 PPO using CUDA graphs and GEMM autotuning. Both parkour runs started from the same weights.

The student comparison kept Torch MDP, the teacher checkpoint and seed fixed. It measured iterations 80–199 of two 200-iteration runs with 10 warmup iterations. Frame reuse reduced mean update time from 467.83 to 272.98 ms.

### GPU memory

**RSSM student.** In the same Torch MDP comparison, peak PyTorch allocation fell by **2,140 MiB (29.5%)** with frame reuse. The CNN stores fewer activations for backpropagation while the rollout retains all 24 time steps. Camera resolution and control frequency stayed fixed.

| Metric | Frame reuse off | Frame reuse on |
| --- | ---: | ---: |
| Peak PyTorch allocation | 7,252 MiB | 5,112 MiB |


### Student evaluation

Both final checkpoints ran in the same Torch playback environment. Each evaluation covered the first episode in 352 environments for each of five seeds (42–46).

| Metric | Torch training | MDP2 training with batched updates |
| --- | ---: | ---: |
| Mean return | 44.617 | 44.958 |
| Mean episode duration | 18.848 s | 19.012 s |
| Episodes reaching the time limit | 84.94% | 86.53% |
| Episodes ending in illegal contact | 11.65% | 9.72% |

In a separate paired evaluation, both students saw identical observation sequences. When depth was invalid, the gate opened on 0.083% of steps for the Torch-trained student and 0.137% for the MDP2-trained student. Each configuration used one training seed, so these measurements do not establish a general improvement in policy quality.

## Implementation details

### Teacher

The [shared MDP2 environment](../source/proof_parkour/proof_parkour/tasks/locomotion/parkour/envs/base_mdp2.py) handles height scans, foot heights, tracking rewards and pushes. [ProofTeacherEnv](../source/proof_parkour/proof_parkour/tasks/locomotion/parkour/envs/teacher_mdp2.py) adds parkour rewards, virtual obstacles and the terrain curriculum. Each 20 ms control step contains four 5 ms physics steps. The environment refreshes height scans at the control rate and evaluates foot penetration after the last physics step.

LocoLab indexes each edge cylinder in every grid cell touched by its radius-expanded bounds. A sample point then needs to check only its own cell. On the seed-42 map, the grid had 244 × 256 × 6 cells and at most nine candidate cylinders per cell out of 7,166 cylinders. A Warp kernel transforms the foot samples, finds the deepest penetration per point and sums the penalty per environment. With 2,252 of 4,096 environments checking obstacles and 16 samples per environment, median CUDA graph replay time was 18.8 µs per control step, including the sum. The previous sensor refresh alone took 59.3 µs.

The [teacher PPO configuration](../source/proof_parkour/proof_parkour/tasks/locomotion/parkour/config/go2_parkour/agents/z_rl_proof_ppo_cfg.py) enables BF16 autocast and CUDA graph replay. Z_RL reuses symmetry-augmented samples and fixed critic inputs within each rollout. Each minibatch recomputes the trainable actor encoders and velocity estimation loss. Gradients, clipping and optimizer updates stay in FP32.

### RSSM student

[ProofStudentEnv](../source/proof_parkour/proof_parkour/tasks/locomotion/parkour/envs/student_mdp2.py) captures physics, sensor clocks and scene resets in a CUDA graph. After replay it clears frame history for reset environments and reads cameras due for an update. It computes `depth_image` before `depth_corrupt` so the validity mask matches the delayed image. Student training skips virtual obstacles because its rewards do not use penetration.

The camera updates every 50 ms while the policy runs every 20 ms. Consecutive steps can therefore share the same pair of depth frames. The [distillation algorithm](../source/z_rl_proof/proof_rl/algorithms/vanilla_student_distillation.py) reuses frames when `reuse_repeated_frames` is enabled and the gradient window spans the full rollout.

- **Once per rollout**, `compact_sequence` keeps the first input and each change within each environment. For `A A A B B A`, it keeps `A B A` and records indices `0 0 0 1 1 2`.
- **Once per epoch**, `encode_sequence` runs the trainable CNN on the retained inputs and restores the original time order. Backpropagation sums gradients from repeated uses. The next epoch recomputes features with the updated weights.
- **At every step**, the [RSSM student](../source/z_rl_proof/proof_rl/models/proof_gate_student_rssm_model.py) advances its recurrent state and gate in time order, including episode resets. With a frozen proprioception encoder and FP32 updates, it caches proprioceptive features once per rollout and batches the variance, gate and action heads in groups of four steps. Warmup skips the action head.

Across four sampled rollouts, frame reuse retained 32,745–33,819 of 98,304 inputs per rollout. On six batches comparing stepwise and batched updates, the final hidden states and gates matched. The largest relative L2 gradient difference was 5.30 × 10⁻⁶.
