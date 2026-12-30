#!/usr/bin/env python3
"""ToF Depth Quality Inspector.

Load an ASCII or binary little-endian PLY point cloud and report depth
quality metrics: bounds, a z histogram, a RANSAC dominant plane, a
statistical k-NN outlier ratio, and a depth-noise estimate.

Depends only on NumPy (plus the Python standard library).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
from typing import Any

import numpy as np

PLY_SCALAR_DTYPES = {
    "char": "i1",
    "int8": "i1",
    "uchar": "u1",
    "uint8": "u1",
    "short": "<i2",
    "int16": "<i2",
    "ushort": "<u2",
    "uint16": "<u2",
    "int": "<i4",
    "int32": "<i4",
    "uint": "<u4",
    "uint32": "<u4",
    "float": "<f4",
    "float32": "<f4",
    "double": "<f8",
    "float64": "<f8",
}

COLOR_NAME_SETS = (
    ("red", "green", "blue"),
    ("r", "g", "b"),
    ("diffuse_red", "diffuse_green", "diffuse_blue"),
)

HISTOGRAM_BINS = 24
RANSAC_ITERATIONS = 250
RANSAC_SEED = 7
KNN_K = 16
KNN_STD_MULT = 2.0
KNN_MAX_POINTS = 12000
PREVIEW_MAX_POINTS = 2800


class PLYError(ValueError):
    """Raised when a PLY file cannot be parsed."""


def _parse_header(raw: bytes) -> tuple[dict[str, Any], int]:
    if b"end_header" not in raw:
        raise PLYError("PLY header is missing end_header")
    header_end = raw.index(b"end_header") + len(b"end_header")
    while header_end < len(raw) and raw[header_end] in (10, 13):
        header_end += 1

    try:
        text = raw[:header_end].decode("ascii")
    except UnicodeDecodeError as exc:
        raise PLYError("PLY header is not ASCII") from exc

    lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if ln]
    if not lines or lines[0] != "ply":
        raise PLYError("File is not a PLY (missing ply magic)")

    fmt = None
    elements: list[dict[str, Any]] = []
    current = None
    for line in lines[1:]:
        if line.startswith("comment") or line.startswith("obj_info"):
            continue
        if line.startswith("format "):
            parts = line.split()
            if len(parts) < 2:
                raise PLYError("Invalid format line")
            fmt = parts[1]
            continue
        if line.startswith("element "):
            parts = line.split()
            if len(parts) != 3:
                raise PLYError(f"Invalid element line: {line}")
            current = {"name": parts[1], "count": int(parts[2]), "properties": []}
            elements.append(current)
            continue
        if line.startswith("property "):
            if current is None:
                raise PLYError("property declared before any element")
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "list":
                if len(parts) != 5:
                    raise PLYError(f"Invalid list property: {line}")
                current["properties"].append(
                    {"list": True, "count_type": parts[2], "item_type": parts[3], "name": parts[4]}
                )
            else:
                if len(parts) != 3:
                    raise PLYError(f"Invalid property: {line}")
                current["properties"].append({"list": False, "type": parts[1], "name": parts[2]})
            continue
        if line == "end_header":
            break
        raise PLYError(f"Unrecognized header line: {line}")

    if fmt not in ("ascii", "binary_little_endian"):
        raise PLYError(
            f"Unsupported PLY format {fmt!r}; expected ascii or binary_little_endian"
        )
    vertex = next((el for el in elements if el["name"] == "vertex"), None)
    if vertex is None:
        raise PLYError("PLY has no vertex element")
    names = [p["name"] for p in vertex["properties"] if not p["list"]]
    for axis in ("x", "y", "z"):
        if axis not in names:
            raise PLYError(f"Vertex element is missing {axis}")
    return {"format": fmt, "elements": elements, "vertex": vertex}, header_end


def _color_keys(prop_names: list[str]) -> tuple[str, str, str] | None:
    lower = {n.lower(): n for n in prop_names}
    for keys in COLOR_NAME_SETS:
        if all(k in lower for k in keys):
            return lower[keys[0]], lower[keys[1]], lower[keys[2]]
    return None


def _as_uint8_colors(values: np.ndarray) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    if arr.size == 0:
        return np.zeros((0, 3), dtype=np.uint8)
    finite = arr[np.isfinite(arr)]
    if finite.size and finite.max() <= 1.0 + 1e-6 and finite.min() >= 0.0:
        arr = arr * 255.0
    return np.clip(np.rint(arr), 0, 255).astype(np.uint8)


def _load_ascii_vertices(payload: str, vertex: dict[str, Any]) -> tuple[np.ndarray, np.ndarray | None]:
    props = vertex["properties"]
    if any(p["list"] for p in props):
        raise PLYError("List properties on vertices are not supported")
    names = [p["name"] for p in props]
    count = vertex["count"]
    rows: list[list[float]] = []
    for line in payload.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) < len(props):
            raise PLYError("ASCII vertex row has fewer values than declared properties")
        rows.append([float(parts[i]) for i in range(len(props))])
        if len(rows) == count:
            break
    if len(rows) != count:
        raise PLYError(f"Expected {count} ASCII vertices, found {len(rows)}")
    table = np.asarray(rows, dtype=np.float64)
    xyz = np.column_stack([table[:, names.index("x")], table[:, names.index("y")], table[:, names.index("z")]])
    color_keys = _color_keys(names)
    colors = None
    if color_keys is not None:
        colors = _as_uint8_colors(
            np.column_stack([table[:, names.index(k)] for k in color_keys])
        )
    return xyz, colors


def _binary_vertex_dtype(vertex: dict[str, Any]) -> np.dtype:
    fields = []
    for prop in vertex["properties"]:
        if prop["list"]:
            raise PLYError("List properties on vertices are not supported")
        type_name = prop["type"]
        if type_name not in PLY_SCALAR_DTYPES:
            raise PLYError(f"Unsupported PLY property type {type_name}")
        fields.append((prop["name"], PLY_SCALAR_DTYPES[type_name]))
    return np.dtype(fields)


def _load_binary_vertices(payload: bytes, vertex: dict[str, Any]) -> tuple[np.ndarray, np.ndarray | None]:
    dtype = _binary_vertex_dtype(vertex)
    count = vertex["count"]
    needed = dtype.itemsize * count
    if len(payload) < needed:
        raise PLYError(
            f"Binary PLY is truncated: need {needed} vertex bytes, found {len(payload)}"
        )
    table = np.frombuffer(payload[:needed], dtype=dtype, count=count)
    xyz = np.column_stack(
        [
            table["x"].astype(np.float64),
            table["y"].astype(np.float64),
            table["z"].astype(np.float64),
        ]
    )
    names = list(table.dtype.names or ())
    color_keys = _color_keys(names)
    colors = None
    if color_keys is not None:
        colors = _as_uint8_colors(np.column_stack([table[k] for k in color_keys]))
    return xyz, colors


def load_ply(path: str) -> dict[str, Any]:
    """Load vertex XYZ and optional RGB colors from an ASCII or binary LE PLY."""
    with open(path, "rb") as handle:
        raw = handle.read()
    header, offset = _parse_header(raw)
    vertex = header["vertex"]
    if header["format"] == "ascii":
        payload = raw[offset:].decode("ascii", errors="replace")
        xyz, colors = _load_ascii_vertices(payload, vertex)
    else:
        xyz, colors = _load_binary_vertices(raw[offset:], vertex)

    finite = np.isfinite(xyz).all(axis=1)
    if not np.any(finite):
        raise PLYError("PLY contains no finite vertices")
    xyz = xyz[finite]
    if colors is not None:
        colors = colors[finite]
    return {
        "path": path,
        "format": header["format"],
        "xyz": xyz,
        "colors": colors,
        "has_colors": colors is not None,
    }


def _bounds(xyz: np.ndarray) -> dict[str, list[float]]:
    mins = xyz.min(axis=0)
    maxs = xyz.max(axis=0)
    return {
        "min": [float(mins[0]), float(mins[1]), float(mins[2])],
        "max": [float(maxs[0]), float(maxs[1]), float(maxs[2])],
        "extent": [float(maxs[i] - mins[i]) for i in range(3)],
    }


def depth_histogram(z: np.ndarray, bins: int = HISTOGRAM_BINS) -> dict[str, Any]:
    z = np.asarray(z, dtype=np.float64)
    zmin = float(z.min())
    zmax = float(z.max())
    if not math.isfinite(zmin) or not math.isfinite(zmax):
        raise PLYError("Depth values are not finite")
    if zmax <= zmin:
        edges = np.array([zmin, zmin + 1e-9], dtype=np.float64)
        counts = np.array([len(z)], dtype=np.int64)
    else:
        counts, edges = np.histogram(z, bins=bins, range=(zmin, zmax))
    return {
        "bins": int(len(counts)),
        "z_min": zmin,
        "z_max": zmax,
        "counts": [int(c) for c in counts],
        "edges": [float(e) for e in edges],
    }


def _fit_plane(points: np.ndarray) -> tuple[np.ndarray, float] | None:
    if len(points) < 3:
        return None
    centroid = points.mean(axis=0)
    centered = points - centroid
    try:
        _, _, vh = np.linalg.svd(centered, full_matrices=False)
    except np.linalg.LinAlgError:
        return None
    normal = vh[-1]
    norm = np.linalg.norm(normal)
    if norm < 1e-12:
        return None
    normal = normal / norm
    # Keep the normal pointing toward +z when possible for stable reports.
    if normal[2] < 0:
        normal = -normal
    offset = -float(np.dot(normal, centroid))
    return normal, offset


def _median_nn_distance(xyz: np.ndarray, rng: np.random.Generator, sample: int = 800) -> float:
    n = len(xyz)
    if n < 2:
        return 0.0
    idx = rng.choice(n, size=min(n, sample), replace=False)
    pts = xyz[idx]
    # Brute-force nearest neighbor on the subsample.
    nn = np.empty(len(pts), dtype=np.float64)
    chunk = 256
    for start in range(0, len(pts), chunk):
        block = pts[start : start + chunk]
        delta = block[:, None, :] - pts[None, :, :]
        dist = np.sqrt(np.einsum("ijk,ijk->ij", delta, delta))
        dist[np.arange(len(block)), start + np.arange(len(block))] = np.inf
        nn[start : start + len(block)] = dist.min(axis=1)
    finite = nn[np.isfinite(nn)]
    if finite.size == 0:
        return 0.0
    return float(np.median(finite))


def ransac_plane(
    xyz: np.ndarray,
    iterations: int = RANSAC_ITERATIONS,
    seed: int = RANSAC_SEED,
) -> dict[str, Any]:
    """Fit the dominant plane with RANSAC and refine on inliers."""
    n = len(xyz)
    rng = np.random.default_rng(seed)
    bounds = _bounds(xyz)
    diag = float(np.linalg.norm(bounds["extent"]))
    nn = _median_nn_distance(xyz, rng)
    threshold = 3.0 * nn if nn > 0 else 0.01 * max(diag, 1e-6)
    if diag > 0:
        threshold = float(np.clip(threshold, 1e-4 * diag, 0.05 * diag))
    threshold = max(threshold, 1e-9)

    best_inliers = None
    best_count = -1
    best_model = None
    if n < 3:
        raise PLYError("Need at least 3 points to fit a plane")

    for _ in range(iterations):
        sample_idx = rng.choice(n, size=3, replace=False)
        p0, p1, p2 = xyz[sample_idx]
        normal = np.cross(p1 - p0, p2 - p0)
        norm = np.linalg.norm(normal)
        if norm < 1e-12:
            continue
        normal = normal / norm
        offset = -float(np.dot(normal, p0))
        dist = np.abs(xyz @ normal + offset)
        inliers = dist <= threshold
        count = int(inliers.sum())
        if count > best_count:
            best_count = count
            best_inliers = inliers
            best_model = (normal, offset)

    if best_inliers is None or best_count < 3:
        fitted = _fit_plane(xyz)
        if fitted is None:
            raise PLYError("Failed to fit a plane")
        normal, offset = fitted
        dist = np.abs(xyz @ normal + offset)
        best_inliers = dist <= threshold
        best_count = int(best_inliers.sum())
    else:
        refined = _fit_plane(xyz[best_inliers])
        if refined is not None:
            normal, offset = refined
            dist = np.abs(xyz @ normal + offset)
            best_inliers = dist <= threshold
            best_count = int(best_inliers.sum())
            # One more refit on the updated inlier set.
            if best_count >= 3:
                refined = _fit_plane(xyz[best_inliers])
                if refined is not None:
                    normal, offset = refined
                    dist = np.abs(xyz @ normal + offset)
                    best_inliers = dist <= threshold
                    best_count = int(best_inliers.sum())

    signed = xyz[best_inliers] @ normal + offset
    rms = float(np.sqrt(np.mean(signed ** 2))) if best_count else 0.0
    noise = float(np.std(signed, ddof=1)) if best_count > 1 else 0.0
    if normal[2] < 0:
        normal = -normal
        offset = -offset
    return {
        "normal": [float(normal[0]), float(normal[1]), float(normal[2])],
        "offset": float(offset),
        "inlier_count": best_count,
        "inlier_ratio": float(best_count / n) if n else 0.0,
        "flatness_rms": rms,
        "depth_noise": noise,
        "distance_threshold": float(threshold),
        "iterations": int(iterations),
    }


def _chunked_knn_mean_distance(xyz: np.ndarray, k: int) -> np.ndarray:
    n = len(xyz)
    k_eff = min(k, n - 1)
    means = np.empty(n, dtype=np.float64)
    chunk = 256
    for start in range(0, n, chunk):
        block = xyz[start : start + chunk]
        delta = block[:, None, :] - xyz[None, :, :]
        dist = np.sqrt(np.einsum("ijk,ijk->ij", delta, delta))
        rows = np.arange(len(block))
        dist[rows, start + rows] = np.inf
        part = np.partition(dist, k_eff - 1, axis=1)[:, :k_eff]
        means[start : start + len(block)] = part.mean(axis=1)
    return means


def _spatial_knn_mean_distance(xyz: np.ndarray, k: int, voxel: float) -> np.ndarray:
    n = len(xyz)
    k_eff = min(k, n - 1)
    origin = xyz.min(axis=0)
    keys = np.floor((xyz - origin) / voxel).astype(np.int32)
    buckets: dict[tuple[int, int, int], list[int]] = defaultdict(list)
    for i, key in enumerate(keys):
        buckets[(int(key[0]), int(key[1]), int(key[2]))].append(i)

    means = np.empty(n, dtype=np.float64)
    max_radius = 12
    for i in range(n):
        cx, cy, cz = (int(keys[i, 0]), int(keys[i, 1]), int(keys[i, 2]))
        candidates: list[int] = []
        radius = 1
        while radius <= max_radius:
            candidates = []
            for dx in range(-radius, radius + 1):
                for dy in range(-radius, radius + 1):
                    for dz in range(-radius, radius + 1):
                        bucket = buckets.get((cx + dx, cy + dy, cz + dz))
                        if bucket:
                            candidates.extend(bucket)
            if len(candidates) >= k_eff + 1:
                break
            radius += 1
        if len(candidates) < 2:
            means[i] = 0.0
            continue
        pts = xyz[candidates]
        dist = np.linalg.norm(pts - xyz[i], axis=1)
        dist.sort()
        # Drop the query point itself when present.
        start = 1 if dist[0] <= 1e-15 else 0
        nn = dist[start : start + k_eff]
        if nn.size == 0:
            means[i] = 0.0
        else:
            means[i] = float(nn.mean())
    return means


def statistical_outlier_ratio(
    xyz: np.ndarray,
    k: int = KNN_K,
    std_mult: float = KNN_STD_MULT,
    max_points: int = KNN_MAX_POINTS,
    seed: int = RANSAC_SEED,
) -> dict[str, Any]:
    """PCL-style statistical outlier ratio using mean k-NN distance."""
    n = len(xyz)
    rng = np.random.default_rng(seed)
    if n <= k + 1:
        sample = xyz
        sampled = False
    elif n > max_points:
        idx = rng.choice(n, size=max_points, replace=False)
        sample = xyz[idx]
        sampled = True
    else:
        sample = xyz
        sampled = False

    m = len(sample)
    if m < 3:
        return {
            "k": int(k),
            "std_mult": float(std_mult),
            "evaluated_points": int(m),
            "subsampled": sampled,
            "outlier_count": 0,
            "outlier_ratio": 0.0,
            "mean_knn_distance": 0.0,
            "std_knn_distance": 0.0,
            "threshold": 0.0,
        }

    if m <= 7000:
        means = _chunked_knn_mean_distance(sample, k)
    else:
        nn = _median_nn_distance(sample, rng)
        voxel = max(nn * 2.5, 1e-9)
        means = _spatial_knn_mean_distance(sample, k, voxel)

    mu = float(means.mean())
    sigma = float(means.std(ddof=1)) if m > 1 else 0.0
    cutoff = mu + std_mult * sigma
    outliers = means > cutoff
    count = int(outliers.sum())
    return {
        "k": int(min(k, m - 1)),
        "std_mult": float(std_mult),
        "evaluated_points": int(m),
        "subsampled": sampled,
        "outlier_count": count,
        "outlier_ratio": float(count / m) if m else 0.0,
        "mean_knn_distance": mu,
        "std_knn_distance": sigma,
        "threshold": float(cutoff),
    }


def inspect_cloud(cloud: dict[str, Any]) -> dict[str, Any]:
    xyz = cloud["xyz"]
    hist = depth_histogram(xyz[:, 2])
    plane = ransac_plane(xyz)
    outliers = statistical_outlier_ratio(xyz)
    return {
        "path": cloud["path"],
        "format": cloud["format"],
        "point_count": int(len(xyz)),
        "has_colors": bool(cloud["has_colors"]),
        "bounds": _bounds(xyz),
        "histogram": hist,
        "plane": plane,
        "outliers": outliers,
        "depth_noise": plane["depth_noise"],
    }


def _ascii_histogram(hist: dict[str, Any], width: int = 40) -> str:
    counts = hist["counts"]
    edges = hist["edges"]
    peak = max(counts) if counts else 1
    peak = max(peak, 1)
    lines = []
    for i, count in enumerate(counts):
        bar_len = int(round(width * count / peak))
        bar = "#" * bar_len
        lines.append(f"  [{edges[i]:9.4f}, {edges[i + 1]:9.4f}) {count:8d} |{bar}")
    return "\n".join(lines)


def format_terminal_report(result: dict[str, Any]) -> str:
    b = result["bounds"]
    plane = result["plane"]
    outliers = result["outliers"]
    nrm = plane["normal"]
    lines = [
        "ToF Depth Quality Inspector",
        "=" * 40,
        f"File:            {result['path']}",
        f"PLY format:      {result['format']}",
        f"Point count:     {result['point_count']}",
        f"Vertex colors:   {'yes' if result['has_colors'] else 'no'}",
        "",
        "Bounds",
        f"  X: [{b['min'][0]:.6f}, {b['max'][0]:.6f}]  extent {b['extent'][0]:.6f}",
        f"  Y: [{b['min'][1]:.6f}, {b['max'][1]:.6f}]  extent {b['extent'][1]:.6f}",
        f"  Z: [{b['min'][2]:.6f}, {b['max'][2]:.6f}]  extent {b['extent'][2]:.6f}",
        "",
        "Depth (z) histogram",
        _ascii_histogram(result["histogram"]),
        "",
        "Dominant plane (RANSAC)",
        f"  Normal:        [{nrm[0]: .6f}, {nrm[1]: .6f}, {nrm[2]: .6f}]",
        f"  Offset:        {plane['offset']:.6f}",
        f"  Inliers:       {plane['inlier_count']} / {result['point_count']}"
        f"  ({100.0 * plane['inlier_ratio']:.2f}%)",
        f"  Flatness RMS:  {plane['flatness_rms']:.6f}",
        f"  Threshold:     {plane['distance_threshold']:.6f}",
        "",
        "Statistical outliers (k-NN mean distance)",
        f"  k:             {outliers['k']}",
        f"  Evaluated:     {outliers['evaluated_points']}"
        + (" (subsampled)" if outliers["subsampled"] else ""),
        f"  Outliers:      {outliers['outlier_count']}"
        f"  ({100.0 * outliers['outlier_ratio']:.2f}%)",
        f"  Mean k-NN d:   {outliers['mean_knn_distance']:.6f}",
        f"  Cutoff:        {outliers['threshold']:.6f}",
        "",
        "Depth noise estimate",
        f"  Residual std over plane inliers: {result['depth_noise']:.6f}",
    ]
    return "\n".join(lines) + "\n"


def _svg_histogram(hist: dict[str, Any], width: int = 720, height: int = 220) -> str:
    counts = hist["counts"]
    edges = hist["edges"]
    pad_l, pad_r, pad_t, pad_b = 48, 16, 16, 36
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    peak = max(counts) if counts else 1
    peak = max(peak, 1)
    n = max(len(counts), 1)
    gap = 2
    bar_w = max((plot_w - gap * (n - 1)) / n, 1)
    bars = []
    for i, count in enumerate(counts):
        h = plot_h * (count / peak)
        x = pad_l + i * (bar_w + gap)
        y = pad_t + (plot_h - h)
        bars.append(
            f'<rect x="{x:.2f}" y="{y:.2f}" width="{bar_w:.2f}" height="{h:.2f}" '
            f'fill="#3aa0ff"><title>[{edges[i]:.4f}, {edges[i + 1]:.4f}): {count}</title></rect>'
        )
    zmin = hist["z_min"]
    zmax = hist["z_max"]
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" aria-label="Depth histogram">
  <rect x="0" y="0" width="{width}" height="{height}" fill="#10161f"/>
  <line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#8aa0b8"/>
  <line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{pad_l + plot_w}" y2="{pad_t + plot_h}" stroke="#8aa0b8"/>
  {''.join(bars)}
  <text x="{pad_l}" y="{height - 12}" fill="#c5d4e4" font-size="12" font-family="sans-serif">{zmin:.4f}</text>
  <text x="{pad_l + plot_w}" y="{height - 12}" fill="#c5d4e4" font-size="12" font-family="sans-serif" text-anchor="end">{zmax:.4f}</text>
  <text x="{width / 2:.1f}" y="{height - 12}" fill="#c5d4e4" font-size="12" font-family="sans-serif" text-anchor="middle">depth z</text>
  <text x="14" y="{pad_t + 10}" fill="#c5d4e4" font-size="12" font-family="sans-serif">{peak}</text>
</svg>'''
    return svg


def _preview_payload(cloud: dict[str, Any], seed: int = RANSAC_SEED) -> dict[str, Any]:
    xyz = cloud["xyz"]
    n = len(xyz)
    rng = np.random.default_rng(seed)
    if n > PREVIEW_MAX_POINTS:
        idx = np.sort(rng.choice(n, size=PREVIEW_MAX_POINTS, replace=False))
    else:
        idx = np.arange(n)
    pts = xyz[idx]
    center = pts.mean(axis=0)
    centered = pts - center
    scale = float(np.max(np.linalg.norm(centered, axis=1))) if len(centered) else 1.0
    scale = max(scale, 1e-9)
    payload: dict[str, Any] = {
        "points": np.round(centered / scale, 5).tolist(),
        "count": int(len(pts)),
        "source_count": int(n),
    }
    colors = cloud["colors"]
    if colors is not None:
        payload["colors"] = colors[idx].tolist()
    else:
        z = pts[:, 2]
        zmin, zmax = float(z.min()), float(z.max())
        span = max(zmax - zmin, 1e-9)
        t = (z - zmin) / span
        rgb = np.column_stack(
            [
                np.clip(1.5 * t, 0, 1),
                np.clip(1.5 * (1.0 - np.abs(t - 0.5) * 2.0), 0, 1),
                np.clip(1.5 * (1.0 - t), 0, 1),
            ]
        )
        payload["colors"] = np.rint(rgb * 255).astype(int).tolist()
    return payload


def _html_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def render_html_report(result: dict[str, Any], cloud: dict[str, Any]) -> str:
    b = result["bounds"]
    plane = result["plane"]
    outliers = result["outliers"]
    nrm = plane["normal"]
    preview = _preview_payload(cloud)
    preview_json = json.dumps(preview, separators=(",", ":"))
    title = _html_escape(os.path.basename(result["path"]))
    svg = _svg_histogram(result["histogram"])
    rows = [
        ("File", result["path"]),
        ("PLY format", result["format"]),
        ("Point count", str(result["point_count"])),
        ("Vertex colors", "yes" if result["has_colors"] else "no"),
        ("X bounds", f"[{b['min'][0]:.6f}, {b['max'][0]:.6f}]"),
        ("Y bounds", f"[{b['min'][1]:.6f}, {b['max'][1]:.6f}]"),
        ("Z bounds", f"[{b['min'][2]:.6f}, {b['max'][2]:.6f}]"),
        ("Plane normal", f"[{nrm[0]:.6f}, {nrm[1]:.6f}, {nrm[2]:.6f}]"),
        ("Plane offset", f"{plane['offset']:.6f}"),
        ("Inlier ratio", f"{100.0 * plane['inlier_ratio']:.2f}% ({plane['inlier_count']} points)"),
        ("Flatness RMS", f"{plane['flatness_rms']:.6f}"),
        ("Outlier ratio", f"{100.0 * outliers['outlier_ratio']:.2f}% ({outliers['outlier_count']} / {outliers['evaluated_points']})"),
        ("Depth noise (inlier residual std)", f"{result['depth_noise']:.6f}"),
    ]
    table = "\n".join(
        f"<tr><th>{_html_escape(k)}</th><td>{_html_escape(v)}</td></tr>" for k, v in rows
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>ToF Depth Quality Inspector — {title}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ margin: 0; font-family: sans-serif; background: #0b1016; color: #e6eef7; }}
  main {{ max-width: 980px; margin: 0 auto; padding: 24px; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 8px; }}
  h2 {{ font-size: 1.05rem; margin: 28px 0 10px; color: #9ecbff; }}
  p.lead {{ color: #9fb0c3; margin-top: 0; }}
  table {{ width: 100%; border-collapse: collapse; background: #121a24; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #243140; vertical-align: top; }}
  th {{ width: 280px; color: #9ecbff; font-weight: 600; }}
  .panel {{ background: #121a24; border: 1px solid #243140; border-radius: 8px; padding: 12px; }}
  canvas {{ width: 100%; height: 480px; display: block; background: #070b10; border-radius: 6px; cursor: grab; }}
  canvas:active {{ cursor: grabbing; }}
  .hint {{ color: #9fb0c3; font-size: 0.9rem; margin: 8px 0 0; }}
</style>
</head>
<body>
<main>
  <h1>ToF Depth Quality Inspector</h1>
  <p class="lead">Self-contained report for {_html_escape(result["path"])}. Drag the preview to rotate.</p>
  <h2>Statistics</h2>
  <table>
    {table}
  </table>
  <h2>Depth (z) histogram</h2>
  <div class="panel">{svg}</div>
  <h2>3D point preview</h2>
  <div class="panel">
    <canvas id="preview" width="920" height="480"></canvas>
    <p class="hint">Showing {preview["count"]} of {preview["source_count"]} points. Drag to rotate.</p>
  </div>
</main>
<script>
const PREVIEW = {preview_json};
(function () {{
  const canvas = document.getElementById("preview");
  const ctx = canvas.getContext("2d");
  const pts = PREVIEW.points;
  const cols = PREVIEW.colors;
  let rotX = 0.45;
  let rotY = 0.7;
  let dragging = false;
  let lastX = 0;
  let lastY = 0;

  function resize() {{
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.floor(rect.width * dpr));
    canvas.height = Math.max(1, Math.floor(rect.height * dpr));
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    draw();
  }}

  function project(p, cx, cy, scale) {{
    const x = p[0], y = p[1], z = p[2];
    const cosy = Math.cos(rotY), siny = Math.sin(rotY);
    const cosx = Math.cos(rotX), sinx = Math.sin(rotX);
    const x1 = cosy * x + siny * z;
    const z1 = -siny * x + cosy * z;
    const y1 = cosx * y - sinx * z1;
    const z2 = sinx * y + cosx * z1;
    const persp = 2.6 / (2.6 + z2);
    return [cx + x1 * scale * persp, cy - y1 * scale * persp, z2];
  }}

  function draw() {{
    const w = canvas.clientWidth;
    const h = canvas.clientHeight;
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#070b10";
    ctx.fillRect(0, 0, w, h);
    const cx = w / 2, cy = h / 2;
    const scale = Math.min(w, h) * 0.38;
    const drawn = new Array(pts.length);
    for (let i = 0; i < pts.length; i++) {{
      drawn[i] = project(pts[i], cx, cy, scale);
      drawn[i].push(i);
    }}
    drawn.sort((a, b) => a[2] - b[2]);
    for (let i = 0; i < drawn.length; i++) {{
      const d = drawn[i];
      const c = cols[d[3]];
      ctx.fillStyle = "rgb(" + c[0] + "," + c[1] + "," + c[2] + ")";
      ctx.fillRect(d[0], d[1], 2.2, 2.2);
    }}
  }}

  canvas.addEventListener("mousedown", function (ev) {{
    dragging = true;
    lastX = ev.clientX;
    lastY = ev.clientY;
  }});
  window.addEventListener("mouseup", function () {{ dragging = false; }});
  window.addEventListener("mousemove", function (ev) {{
    if (!dragging) return;
    rotY += (ev.clientX - lastX) * 0.01;
    rotX += (ev.clientY - lastY) * 0.01;
    lastX = ev.clientX;
    lastY = ev.clientY;
    draw();
  }});
  canvas.addEventListener("touchstart", function (ev) {{
    if (!ev.touches.length) return;
    dragging = true;
    lastX = ev.touches[0].clientX;
    lastY = ev.touches[0].clientY;
  }}, {{passive: true}});
  window.addEventListener("touchend", function () {{ dragging = false; }});
  window.addEventListener("touchmove", function (ev) {{
    if (!dragging || !ev.touches.length) return;
    rotY += (ev.touches[0].clientX - lastX) * 0.01;
    rotX += (ev.touches[0].clientY - lastY) * 0.01;
    lastX = ev.touches[0].clientX;
    lastY = ev.touches[0].clientY;
    draw();
  }}, {{passive: true}});
  window.addEventListener("resize", resize);
  resize();
}})();
</script>
</body>
</html>
"""


def write_html_report(path: str, result: dict[str, Any], cloud: dict[str, Any]) -> None:
    html = render_html_report(result, cloud)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(html)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Inspect ToF / PLY depth quality: bounds, histogram, plane fit, outliers, noise."
    )
    parser.add_argument("ply", help="Input PLY file (ASCII or binary little endian)")
    parser.add_argument("--html", metavar="REPORT", help="Write a self-contained HTML report")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cloud = load_ply(args.ply)
        result = inspect_cloud(cloud)
    except (OSError, PLYError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(format_terminal_report(result))
    if args.html:
        try:
            write_html_report(args.html, result, cloud)
        except OSError as exc:
            print(f"error: could not write HTML report: {exc}", file=sys.stderr)
            return 1
        print(f"Wrote HTML report to {args.html}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
