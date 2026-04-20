from typing import Tuple

import rclpy
from cv_bridge import CvBridge
from rclpy.node import Node
from sensor_msgs.msg import Image
from skeleton_detection.msg import SkeletonFrame

from .rendering import render_man_down_frame


class LyingDownNode(Node):
    def __init__(self) -> None:
        super().__init__("lying_down_node")

        self.declare_parameter("input_topic", "/skeleton_detection/frame")
        self.declare_parameter("output_topic", "/man_down")
        self.declare_parameter("source_width", 800)
        self.declare_parameter("source_height", 600)
        self.declare_parameter("output_width", 800)
        self.declare_parameter("output_height", 600)

        self.input_topic = str(self.get_parameter("input_topic").value)
        self.output_topic = str(self.get_parameter("output_topic").value)
        self.source_size: Tuple[int, int] = (
            max(int(self.get_parameter("source_width").value), 1),
            max(int(self.get_parameter("source_height").value), 1),
        )
        self.output_size: Tuple[int, int] = (
            max(int(self.get_parameter("output_width").value), 1),
            max(int(self.get_parameter("output_height").value), 1),
        )

        self.bridge = CvBridge()
        self.subscription = self.create_subscription(
            SkeletonFrame,
            self.input_topic,
            self._on_frame,
            10,
        )
        self.publisher = self.create_publisher(Image, self.output_topic, 10)

        self.get_logger().info(
            f"Listening on {self.input_topic}, publishing {self.output_topic}, "
            f"source_size={self.source_size}, output_size={self.output_size}"
        )

    def _on_frame(self, msg: SkeletonFrame) -> None:
        try:
            frame = render_man_down_frame(
                persons=msg.persons,
                output_size=self.output_size,
                source_size=self.source_size,
            )
            image_msg = self.bridge.cv2_to_imgmsg(frame, encoding="bgr8")
            image_msg.header = msg.header
            self.publisher.publish(image_msg)
        except ValueError as exc:
            self.get_logger().warning(
                f"Skipping malformed skeleton frame {msg.frame_index}: {exc}"
            )
        except Exception as exc:
            self.get_logger().error(
                f"Failed to render man-down frame {msg.frame_index}: {exc}"
            )


def main(args=None) -> None:
    rclpy.init(args=args)
    node = LyingDownNode()
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()
