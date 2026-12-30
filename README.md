# Time-of-Flight Camera Data

This repository is a Time-of-Flight (ToF) camera workspace. It includes:

- A **C++ Qt desktop viewer** that simulates ToF frames, loads PLY point clouds, and visualizes depth.
- A **Python GUI** under `gui/` for interactive ToF image viewing, 3D point clouds, and hardware-style data streaming.
- Sample point clouds: `fragment.ply`, `hardware_data/test_simple.ply`, and `hardware_data/test_complex.ply`.
- A **ToF Depth Quality Inspector** (`tools/tof_inspect.py`) that scores a PLY cloud for bounds, depth distribution, plane flatness, outliers, and depth noise.

## Repository layout

```
CMakeLists.txt          C++ Qt viewer build
src/                    C++ sources (Qt Widgets viewer, PLY loader, ToF simulation)
gui/                    Python GUI applications and launchers
hardware_data/          Sample hardware PLY captures
fragment.ply            Larger sample point cloud
tools/tof_inspect.py    Depth quality inspector CLI
tests/                  Pytest suite for the inspector
```

## C++ Qt viewer

The desktop application is defined by `CMakeLists.txt` and the sources in `src/`. It builds a Qt 6 Widgets executable named `ToFSimulator`.

### Dependencies

- CMake 3.10 or newer
- A C++17 compiler
- Qt 6 Widgets (`find_package(Qt6 COMPONENTS Widgets REQUIRED)`)

On Debian/Ubuntu:

```bash
sudo apt-get install cmake g++ qt6-base-dev
```

### Build and run

```bash
cmake -S . -B build
cmake --build build
./build/ToFSimulator
```

On Windows with a Visual Studio generator, the binary is typically `build/Debug/ToFSimulator.exe` or `build/Release/ToFSimulator.exe`.

The viewer can open ToF images and PLY point clouds from the UI. Sample clouds live at the repository root and in `hardware_data/`.

## Python GUI

The `gui/` directory contains PyQt6 applications for ToF visualization.

### Install

```bash
cd gui
pip install -r requirements.txt
```

`requirements.txt` lists PyQt6, NumPy, Matplotlib, Open3D, and Pillow.

### Run

From the `gui/` directory:

```bash
python run_gui.py            # main tabbed GUI (gui/main.py)
python main.py               # same application, launched directly
python run_unified.py        # unified single-page GUI
python run_hardware.py       # hardware simulator GUI
python run_simple_hardware.py
```

`gui/README.md` documents the GUI tabs, supported image formats, and troubleshooting. Place extra PLY captures in `hardware_data/` if you want the hardware launchers to pick them up.

## ToF Depth Quality Inspector

`tools/tof_inspect.py` is a command-line inspector for ASCII and binary little-endian PLY files. It depends only on NumPy.

```bash
pip install numpy
python tools/tof_inspect.py file.ply
python tools/tof_inspect.py file.ply --html report.html
```

Examples with the bundled clouds:

```bash
python tools/tof_inspect.py fragment.ply
python tools/tof_inspect.py hardware_data/test_simple.ply --html simple_report.html
python tools/tof_inspect.py hardware_data/test_complex.ply --html complex_report.html
```

### Terminal report

The CLI prints:

- Point count and axis-aligned bounds
- A depth (`z`) histogram
- A RANSAC fit of the dominant plane: normal, inlier ratio, and flatness RMS
- Statistical outlier ratio from k-NN mean distances
- Depth noise estimate: residual standard deviation over the plane inliers

Vertex colors are loaded when the PLY includes them (`red`/`green`/`blue` or `r`/`g`/`b`).

### HTML report

`--html report.html` writes one self-contained file with:

- The same statistics
- An inline SVG depth histogram
- An interactive downsampled 3D preview on a canvas (drag to rotate)

The HTML report does not load a CDN or any other external resource.

### Tests

```bash
pip install numpy pytest
pytest tests/
```

The suite loads the bundled PLY files, checks ASCII and binary round-trips, and verifies that a synthetic noisy plane recovers the true normal and noise within tolerance.
