"""Desktop-only preview of the 3D court (the website does NOT use this file).

Run:  pip install -r requirements-desktop.txt   ->   python showcase.py
The website shows the same model at /showcase using the browser, no Python viewer needed.
"""
import sys
from pathlib import Path

try:
    import open3d as o3d
except ImportError:
    sys.exit("open3d is not installed. Run: pip install -r requirements-desktop.txt (needs Python 3.12 or older)")

MODEL = Path(__file__).resolve().parent / "static" / "models" / "tickleballs.glb"   # works from any folder
if not MODEL.is_file():
    sys.exit("Model not found: %s" % MODEL)

# Load the court with its textures and materials
model = o3d.io.read_triangle_model(str(MODEL))

# Open the viewer with balanced studio lighting
o3d.visualization.draw(model, bg_color=(0.1, 0.1, 0.1, 1.0), show_skybox=False, ibl_intensity=15000)
