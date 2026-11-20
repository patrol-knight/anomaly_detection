"""Fixed request content for the AI review: instructions, per-type definitions, output schema, parsing.

The definitions restate the project's documented anomaly definitions (docs/anomaly_detection_v2.1.md and
docs/ai_confirmation.md section "Definitions") in words, with the same numbers. They are not tuned per
scenario and do not tell the model that a rule fired as a reason to agree.
"""

import json

PROMPT_VERSION = "ai-confirmation-v1"
MAX_EXPLANATION_CHARS = 300

SYSTEM_PROMPT = """You review short sensor recordings of one person from a camera-based monitoring system and decide whether \
the recording shows a specific anomaly, using only the definition given and the data given.

Data:
- Positions are in a fixed map frame in metres: x and y are horizontal, z points up and z = 0 is the floor.
- Times are seconds relative to t = 0, the moment being reviewed. Frames come from a uniform grid.
- Joints follow the listed 17-joint order as [x, y, z, confidence]. Null coordinates mean the joint was not \
measured in that frame; never assume a value for it.
- "person_not_observed" runs mean the device produced frames but this person was not detected in them. \
"device_no_frame" runs mean the device produced no frames at all. "position_unknown" means the person was \
detected but too few joints were measured to place them.
- The coverage object says how much of the requested window actually exists. Do not assume anything about \
times outside it.
- The data comes from real sensors and can contain noise, missing joints, depth errors and tracking errors. \
Check whether the measurements are physically consistent with one real human body and plausible human motion.

Rules:
- An automatic rule selected this recording for review. Such rules produce both true and false alarms; judge \
the evidence independently against the definition.
- Do not infer identity, authorisation, intent, health or medical state, or objects and surroundings that are \
not in the data.
- Set evidence_sufficient to false (and verdict to "none") when the data cannot establish whether the \
definition is met or not.
- Otherwise set verdict to "confirm" if the evidence shows the definition is met, or "deny" if it shows the \
definition is not met. This includes the case where the apparent match is explained by measurement or \
tracking errors that are not consistent with a real person, and the remaining reliable evidence does not \
meet the definition.
- explanation: one or two short sentences citing the specific evidence (times, heights, distances, joints). \
No long reasoning, no confidence score."""

DEFINITIONS = {
    "lying_down": (
        "lying_down: the person's body is lying down on any surface (floor, bed, bench). The torso, from the "
        "midpoint of the hips to the midpoint of the shoulders, is close to horizontal: at most about 30 degrees "
        "above the horizontal plane, during most (at least 80%) of the last 2 s before t = 0. Sitting, and "
        "bending or stooping over while the body stays supported upright on the legs and feet, are not lying "
        "down."
    ),
    "trespassing": (
        "trespassing: the person is inside a restricted zone. The person's location is their map XY; a person "
        "counts as inside when that location is inside a restricted-zone polygon (a point on the boundary "
        "counts as inside) during most (at least 80%) of the last 2 s before t = 0. Only the listed zones are "
        "restricted. Judge where the person actually is, using the joints as well as position_xy."
    ),
    "loitering": (
        "loitering: the person stays within a small area for a long time: during the 30 s before t = 0, at "
        "least 80% of the person's positions are within 2.0 m of where the person was at the start of those 30 "
        "s. Standing still, waiting, or moving around inside that area all count; there is no speed, purpose "
        "or activity requirement."
    ),
}

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "evidence_sufficient": {"type": "boolean"},
        "verdict": {"type": "string", "enum": ["confirm", "deny", "none"]},
        "explanation": {"type": "string"},
    },
    "required": ["evidence_sufficient", "verdict", "explanation"],
    "additionalProperties": False,
}

MODEL = "claude-opus-5-5"
EFFORT = "low"
MAX_TOKENS = 2000  # includes adaptive thinking


def user_message(anomaly_type: str, evidence_json: str) -> str:
    return (f"Definition to check:\n{DEFINITIONS[anomaly_type]}\n\n"
            f"Recording (JSON):\n{evidence_json}")


def request_body(anomaly_type: str, payload: dict) -> dict:
    """Keyword arguments for messages.create(). No tools, no web search, no code execution, no fallbacks."""
    evidence_json = json.dumps(payload, separators=(",", ":"))
    return {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": EFFORT, "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA}},
        "messages": [{"role": "user", "content": user_message(anomaly_type, evidence_json)}],
    }


def shorten(text: str, limit: int = MAX_EXPLANATION_CHARS) -> str:
    """Whitespace-normalised; beyond `limit`, cut after the last full sentence that fits, else at a word, + "…"."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    head = text[:limit]
    end = max(head.rfind(". "), head.rfind("; "))
    if end >= limit // 3:
        return head[:end + 1] + " …"
    return head[:head.rfind(" ")].rstrip(",;:") + " …"


class InvalidResponse(ValueError):
    pass


def parse_verdict(text: str) -> tuple:
    """(outcome, explanation): outcome is "confirm", "deny" or "insufficient". Raises InvalidResponse."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise InvalidResponse(f"response is not JSON ({exc.__class__.__name__})") from None
    if not isinstance(data, dict) or set(data) != {"evidence_sufficient", "verdict", "explanation"}:
        raise InvalidResponse("response does not match the schema")
    sufficient, verdict, explanation = data["evidence_sufficient"], data["verdict"], data["explanation"]
    if not isinstance(sufficient, bool) or verdict not in ("confirm", "deny", "none") or not isinstance(explanation, str):
        raise InvalidResponse("response fields have the wrong types")
    explanation = shorten(explanation)
    if not sufficient:
        return "insufficient", explanation
    if verdict == "none":
        raise InvalidResponse("evidence_sufficient=true without a confirm/deny verdict")
    return verdict, explanation
