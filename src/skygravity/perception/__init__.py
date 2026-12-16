"""SkyGravity perception package: Live UI Scene Graph, visual diff/hash capture, and 3-tier target resolution."""

from .capture import (
    FrameRingBuffer,
    compute_dhash,
    compute_diff_box,
    crop_frame,
    hamming_distance,
)
from .resolver import (
    PIDQueryLimiter,
    ResolvedTarget,
    TargetResolver,
)
from .scene_graph import (
    CANONICAL_ROLES,
    SceneGraph,
    canonicalize_role,
    classify_node_risk,
    make_stable_node_id,
)

__all__ = [
    "CANONICAL_ROLES",
    "FrameRingBuffer",
    "PIDQueryLimiter",
    "ResolvedTarget",
    "SceneGraph",
    "TargetResolver",
    "canonicalize_role",
    "classify_node_risk",
    "compute_dhash",
    "compute_diff_box",
    "crop_frame",
    "hamming_distance",
    "make_stable_node_id",
]
