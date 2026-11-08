"""Optional live 3D view for `main.py --visualize`.

Importing this package never imports a GUI toolkit: Qt, pyqtgraph and OpenGL are only imported in the
separate viewer process (visualization.viewer).
"""

from .bridge import Visualizer, start_visualizer

__all__ = ["Visualizer", "start_visualizer"]
