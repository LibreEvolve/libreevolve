"""Bilinear interpolation followed by a per-block conservation correction."""

import numpy as np


# EVOLVE-BLOCK-START downscale
def downscale(
    coarse_grid: list[list[float]], fine_elevation: list[list[float]]
) -> list[list[float]]:
    """Interpolate between cell centers, extending edge values at the boundary."""
    coarse = np.asarray(coarse_grid)
    centers = np.arange(8)
    fine = (np.arange(32) + 0.5) / 4 - 0.5
    rows = np.array([np.interp(fine, centers, row) for row in coarse])
    field = np.array([np.interp(fine, centers, col) for col in rows.T]).T
    blocks = field.reshape(8, 4, 8, 4)
    correction = coarse - blocks.mean(axis=(1, 3))
    return (blocks + correction[:, None, :, None]).reshape(32, 32).tolist()
# EVOLVE-BLOCK-END
