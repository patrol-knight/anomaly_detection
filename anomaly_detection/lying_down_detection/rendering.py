from typing import Sequence, Tuple

import cv2
import numpy as np


BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
GREEN = (0, 255, 0)
RED = (0, 0, 255)


def _reshape_joints(flat_joints: Sequence[float]) -> np.ndarray:
    if not flat_joints:
        return np.empty((0, 3), dtype=np.float32)

    if len(flat_joints) % 3 != 0:
        raise ValueError(
            f"Expected joints length to be divisible by 3, got {len(flat_joints)}"
        )

    return np.asarray(flat_joints, dtype=np.float32).reshape((-1, 3))


def _reshape_connections(flat_connections: Sequence[int]) -> np.ndarray:
    if not flat_connections:
        return np.empty((0, 2), dtype=np.int32)

    if len(flat_connections) % 2 != 0:
        raise ValueError(
            "Expected connections length to be divisible by 2, "
            f"got {len(flat_connections)}"
        )

    return np.asarray(flat_connections, dtype=np.int32).reshape((-1, 2))


def _scale_point(
    x: float,
    y: float,
    scale_x: float,
    scale_y: float,
    frame_width: int,
    frame_height: int,
) -> Tuple[int, int]:
    scaled_x = int(round(x * scale_x))
    scaled_y = int(round(y * scale_y))
    clipped_x = int(np.clip(scaled_x, 0, max(frame_width - 1, 0)))
    clipped_y = int(np.clip(scaled_y, 0, max(frame_height - 1, 0)))
    return clipped_x, clipped_y


def _scale_bbox(
    bbox: Sequence[float],
    scale_x: float,
    scale_y: float,
    frame_width: int,
    frame_height: int,
) -> Tuple[int, int, int, int]:
    x, y, width, height = [float(value) for value in bbox]
    x1, y1 = _scale_point(x, y, scale_x, scale_y, frame_width, frame_height)
    x2, y2 = _scale_point(
        x + width,
        y + height,
        scale_x,
        scale_y,
        frame_width,
        frame_height,
    )
    return x1, y1, x2, y2


def _draw_man_down_label(frame: np.ndarray, x: int, y: int, text: str) -> None:
    font = cv2.FONT_HERSHEY_SIMPLEX
    font_scale = 0.6
    thickness = 2
    padding = 6
    (text_width, text_height), baseline = cv2.getTextSize(
        text, font, font_scale, thickness
    )

    max_left = max(frame.shape[1] - (text_width + 2 * padding), 0)
    label_left = int(np.clip(x, 0, max_left))
    label_top = max(y - text_height - baseline - 2 * padding, 0)
    label_right = label_left + text_width + 2 * padding
    label_bottom = label_top + text_height + baseline + 2 * padding

    cv2.rectangle(
        frame,
        (label_left, label_top),
        (label_right, label_bottom),
        RED,
        thickness=-1,
    )
    cv2.putText(
        frame,
        text,
        (label_left + padding, label_bottom - baseline - padding),
        font,
        font_scale,
        WHITE,
        thickness,
        cv2.LINE_AA,
    )


def render_man_down_frame(
    persons,
    output_size: Tuple[int, int],
    source_size: Tuple[int, int],
) -> np.ndarray:
    output_width, output_height = output_size
    source_width, source_height = source_size
    source_width = max(int(source_width), 1)
    source_height = max(int(source_height), 1)

    frame = np.zeros((output_height, output_width, 3), dtype=np.uint8)
    scale_x = output_width / float(source_width)
    scale_y = output_height / float(source_height)

    for person in persons:
        joints = _reshape_joints(person.joints)
        connections = _reshape_connections(person.connections)

        for start_index, end_index in connections:
            if start_index < 0 or end_index < 0:
                continue
            if start_index >= len(joints) or end_index >= len(joints):
                continue
            if joints[start_index, 2] <= 0.0 or joints[end_index, 2] <= 0.0:
                continue

            start_point = _scale_point(
                joints[start_index, 0],
                joints[start_index, 1],
                scale_x,
                scale_y,
                output_width,
                output_height,
            )
            end_point = _scale_point(
                joints[end_index, 0],
                joints[end_index, 1],
                scale_x,
                scale_y,
                output_width,
                output_height,
            )
            cv2.line(frame, start_point, end_point, GREEN, 2, cv2.LINE_AA)

        for joint_x, joint_y, joint_confidence in joints:
            if joint_confidence <= 0.0:
                continue

            joint_center = _scale_point(
                joint_x,
                joint_y,
                scale_x,
                scale_y,
                output_width,
                output_height,
            )
            cv2.circle(frame, joint_center, 4, WHITE, thickness=-1, lineType=cv2.LINE_AA)

        bbox = tuple(float(value) for value in person.bbox)
        if len(bbox) != 4:
            continue

        _, _, bbox_width, bbox_height = bbox
        if bbox_width <= 0.0 or bbox_height <= 0.0 or bbox_width <= bbox_height:
            continue

        x1, y1, x2, y2 = _scale_bbox(
            bbox,
            scale_x,
            scale_y,
            output_width,
            output_height,
        )
        cv2.rectangle(frame, (x1, y1), (x2, y2), RED, 2, cv2.LINE_AA)
        _draw_man_down_label(frame, x1, y1, "man down!")

    return frame
