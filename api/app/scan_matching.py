"""Rigid alignment of overlapping planar laser observations."""
import math

import numpy as np


def align_scan(points, reference):
    """Return translation and yaw from this scan into the preceding scan frame."""
    if min(len(points), len(reference)) < 12:
        return None
    moved = points.copy()
    rotation = np.eye(2)
    translation = np.zeros(2)
    for _ in range(10):
        d2 = np.sum((moved[:, None] - reference[None, :]) ** 2, axis=2)
        nearest = d2.argmin(axis=1)
        errors = d2[np.arange(len(points)), nearest]
        keep = errors <= min(0.35**2, max(0.025**2, np.quantile(errors, .8)))
        if keep.sum() < max(10, len(points) * .55):
            return None
        a, b = moved[keep], reference[nearest[keep]]
        ac, bc = a.mean(axis=0), b.mean(axis=0)
        u, singular, vt = np.linalg.svd((a-ac).T @ (b-bc))
        if singular[1] < .015 * singular[0] or singular[0] < .01:
            return None
        correction = vt.T @ u.T
        if np.linalg.det(correction) < 0:
            return None
        offset = bc - correction @ ac
        moved = moved @ correction.T + offset
        translation = correction @ translation + offset
        rotation = correction @ rotation
        if np.linalg.norm(offset) < .002 and abs(correction[1, 0]) < .001:
            break
    residual = np.linalg.norm(moved[keep] - b, axis=1)
    angle = math.atan2(rotation[1, 0], rotation[0, 0])
    if np.median(residual) > .08 or np.linalg.norm(translation) > .5 or abs(angle) > .4:
        return None
    return translation, angle
