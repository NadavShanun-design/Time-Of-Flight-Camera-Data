"""Tests for the ToF Depth Quality Inspector."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

import tof_inspect as ti

ROOT = Path(__file__).resolve().parents[1]
INSPECTOR = ROOT / "tools" / "tof_inspect.py"

BUNDLED = {
    "fragment.ply": ROOT / "fragment.ply",
    "hardware_data/test_simple.ply": ROOT / "hardware_data" / "test_simple.ply",
    "hardware_data/test_complex.ply": ROOT / "hardware_data" / "test_complex.ply",
}

EXPECTED_COUNTS = {
    "fragment.ply": 196133,
    "hardware_data/test_simple.ply": 1000,
    "hardware_data/test_complex.ply": 3000,
}


def _write_ascii_ply(path: Path, xyz: np.ndarray, colors: np.ndarray | None = None) -> None:
    n = len(xyz)
    lines = [
        "ply",
        "format ascii 1.0",
        f"element vertex {n}",
        "property float x",
        "property float y",
        "property float z",
    ]
    if colors is not None:
        lines += ["property uchar red", "property uchar green", "property uchar blue"]
    lines.append("end_header")
    for i in range(n):
        row = f"{xyz[i, 0]} {xyz[i, 1]} {xyz[i, 2]}"
        if colors is not None:
            row += f" {int(colors[i, 0])} {int(colors[i, 1])} {int(colors[i, 2])}"
        lines.append(row)
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def _write_binary_ply(path: Path, xyz: np.ndarray, colors: np.ndarray | None = None) -> None:
    n = len(xyz)
    header = [
        "ply",
        "format binary_little_endian 1.0",
        f"element vertex {n}",
        "property float x",
        "property float y",
        "property float z",
    ]
    if colors is not None:
        header += ["property uchar red", "property uchar green", "property uchar blue"]
    header.append("end_header\n")
    with path.open("wb") as handle:
        handle.write(("\n".join(header)).encode("ascii"))
        for i in range(n):
            handle.write(np.asarray(xyz[i], dtype="<f4").tobytes())
            if colors is not None:
                handle.write(bytes(int(c) for c in colors[i]))


def _synthetic_noisy_plane(
    n: int = 4000,
    noise_std: float = 0.01,
    seed: int = 11,
) -> tuple[np.ndarray, np.ndarray, float]:
    rng = np.random.default_rng(seed)
    normal = np.array([0.3, -0.5, 0.81], dtype=np.float64)
    normal /= np.linalg.norm(normal)
    helper = np.array([1.0, 0.0, 0.0]) if abs(normal[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    axis_u = np.cross(normal, helper)
    axis_u /= np.linalg.norm(axis_u)
    axis_v = np.cross(normal, axis_u)
    uv = rng.uniform(-1.0, 1.0, size=(n, 2))
    xyz = uv[:, 0:1] * axis_u + uv[:, 1:2] * axis_v
    xyz = xyz + rng.normal(0.0, noise_std, size=n)[:, None] * normal
    return xyz, normal, noise_std


@pytest.mark.parametrize("name", list(BUNDLED))
def test_load_bundled_ply(name: str) -> None:
    path = BUNDLED[name]
    assert path.is_file(), f"missing bundled PLY {path}"
    cloud = ti.load_ply(str(path))
    assert cloud["format"] == "binary_little_endian"
    assert len(cloud["xyz"]) == EXPECTED_COUNTS[name]
    assert cloud["xyz"].shape == (EXPECTED_COUNTS[name], 3)
    assert np.isfinite(cloud["xyz"]).all()
    assert cloud["has_colors"] is True
    assert cloud["colors"] is not None
    assert cloud["colors"].shape == (EXPECTED_COUNTS[name], 3)
    assert cloud["colors"].dtype == np.uint8


@pytest.mark.parametrize("name", list(BUNDLED))
def test_inspect_bundled_ply(name: str) -> None:
    cloud = ti.load_ply(str(BUNDLED[name]))
    result = ti.inspect_cloud(cloud)
    n = EXPECTED_COUNTS[name]
    assert result["point_count"] == n
    bounds = result["bounds"]
    for axis in range(3):
        assert bounds["min"][axis] <= bounds["max"][axis]
        assert bounds["extent"][axis] >= 0
        assert np.isclose(bounds["min"][axis], cloud["xyz"][:, axis].min())
        assert np.isclose(bounds["max"][axis], cloud["xyz"][:, axis].max())
    hist = result["histogram"]
    assert sum(hist["counts"]) == n
    assert hist["z_min"] == pytest.approx(float(cloud["xyz"][:, 2].min()))
    assert hist["z_max"] == pytest.approx(float(cloud["xyz"][:, 2].max()))
    plane = result["plane"]
    normal = np.asarray(plane["normal"], dtype=np.float64)
    assert normal.shape == (3,)
    assert np.linalg.norm(normal) == pytest.approx(1.0, abs=1e-6)
    assert 0.0 < plane["inlier_ratio"] <= 1.0
    assert plane["inlier_count"] == pytest.approx(plane["inlier_ratio"] * n, abs=1)
    assert plane["flatness_rms"] >= 0.0
    outliers = result["outliers"]
    assert 0.0 <= outliers["outlier_ratio"] <= 1.0
    assert outliers["evaluated_points"] <= n
    assert result["depth_noise"] >= 0.0
    report = ti.format_terminal_report(result)
    assert "Point count:" in report
    assert "Depth (z) histogram" in report
    assert "Dominant plane (RANSAC)" in report
    assert "Statistical outliers" in report
    assert "Depth noise estimate" in report


def test_ascii_and_binary_roundtrip(tmp_path: Path) -> None:
    xyz = np.array(
        [
            [0.0, 0.0, 1.0],
            [1.0, 0.0, 1.1],
            [0.0, 1.0, 0.9],
            [1.0, 1.0, 1.05],
        ],
        dtype=np.float64,
    )
    colors = np.array(
        [[255, 0, 0], [0, 255, 0], [0, 0, 255], [10, 20, 30]],
        dtype=np.uint8,
    )
    ascii_path = tmp_path / "ascii.ply"
    binary_path = tmp_path / "binary.ply"
    _write_ascii_ply(ascii_path, xyz, colors)
    _write_binary_ply(binary_path, xyz, colors)

    ascii_cloud = ti.load_ply(str(ascii_path))
    binary_cloud = ti.load_ply(str(binary_path))
    assert ascii_cloud["format"] == "ascii"
    assert binary_cloud["format"] == "binary_little_endian"
    np.testing.assert_allclose(ascii_cloud["xyz"], xyz, atol=1e-6)
    np.testing.assert_allclose(binary_cloud["xyz"], xyz, atol=1e-6)
    np.testing.assert_array_equal(ascii_cloud["colors"], colors)
    np.testing.assert_array_equal(binary_cloud["colors"], colors)


def test_ascii_without_colors(tmp_path: Path) -> None:
    xyz = np.array([[0.0, 0.0, 0.5], [0.2, 0.1, 0.5], [0.1, 0.2, 0.51]], dtype=np.float64)
    path = tmp_path / "nocolor.ply"
    _write_ascii_ply(path, xyz, colors=None)
    cloud = ti.load_ply(str(path))
    assert cloud["has_colors"] is False
    assert cloud["colors"] is None
    np.testing.assert_allclose(cloud["xyz"], xyz)


def test_synthetic_noisy_plane_normal_and_noise(tmp_path: Path) -> None:
    xyz, true_normal, true_noise = _synthetic_noisy_plane()
    path = tmp_path / "noisy_plane.ply"
    _write_ascii_ply(path, xyz)
    cloud = ti.load_ply(str(path))
    result = ti.inspect_cloud(cloud)

    recovered = np.asarray(result["plane"]["normal"], dtype=np.float64)
    alignment = abs(float(np.dot(recovered, true_normal)))
    assert alignment > 0.99, f"recovered normal {recovered} vs {true_normal}, |dot|={alignment}"
    assert result["plane"]["inlier_ratio"] > 0.95
    assert result["depth_noise"] == pytest.approx(true_noise, rel=0.25, abs=0.003)
    assert result["plane"]["flatness_rms"] == pytest.approx(true_noise, rel=0.25, abs=0.003)


def test_html_report_is_self_contained(tmp_path: Path) -> None:
    cloud = ti.load_ply(str(BUNDLED["hardware_data/test_simple.ply"]))
    result = ti.inspect_cloud(cloud)
    html_path = tmp_path / "report.html"
    ti.write_html_report(str(html_path), result, cloud)
    html = html_path.read_text(encoding="utf-8")
    assert "<svg" in html
    assert "<canvas" in html
    assert "mousedown" in html
    assert "Point count" in html
    assert "Flatness RMS" in html
    lowered = html.lower()
    assert "<script src" not in lowered
    assert "<link " not in lowered
    assert "cdn." not in lowered
    assert "https://" not in lowered
    # SVG namespace URIs are identifiers, not fetched resources.
    stripped = html.replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in stripped


def test_cli_terminal_and_html(tmp_path: Path) -> None:
    html_path = tmp_path / "cli_report.html"
    proc = subprocess.run(
        [
            sys.executable,
            str(INSPECTOR),
            str(BUNDLED["hardware_data/test_simple.ply"]),
            "--html",
            str(html_path),
        ],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    assert "Point count:" in proc.stdout
    assert "1000" in proc.stdout
    assert html_path.is_file()
    html = html_path.read_text(encoding="utf-8")
    assert "<svg" in html and "<canvas" in html


def test_cli_missing_file() -> None:
    proc = subprocess.run(
        [sys.executable, str(INSPECTOR), "does-not-exist.ply"],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert proc.returncode != 0
    assert "error:" in proc.stderr
