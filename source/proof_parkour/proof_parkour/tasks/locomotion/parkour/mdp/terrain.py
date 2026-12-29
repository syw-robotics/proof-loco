"""Terrain selection shared by Torch terms and MDP2 bindings."""

import torch


def terrain_type_mask(env, names):
    # PATR changes each world's type in place. Only the lookup by type is constant.
    terrain = env.scene.terrain
    if not hasattr(terrain, "_proof_terrain_masks"):
        terrain._proof_terrain_masks = {}
    masks = terrain._proof_terrain_masks
    key = None if names is None else tuple(names)
    if key not in masks:
        types = terrain.cfg.terrain_generator.sub_terrains
        masks[key] = torch.tensor([names is None or name in names for name in types], device=env.device)
    return masks[key]


def terrain_mask(env, names):
    return terrain_type_mask(env, names)[env.scene.terrain.env_terrain_indices]
