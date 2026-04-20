from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description() -> LaunchDescription:
    share_dir = Path(get_package_share_directory("lying_down_detection"))
    params_file = share_dir / "config" / "lying_down_detection.yaml"

    return LaunchDescription(
        [
            Node(
                package="lying_down_detection",
                executable="lying_down_node",
                name="lying_down_node",
                output="screen",
                parameters=[str(params_file)],
            )
        ]
    )
