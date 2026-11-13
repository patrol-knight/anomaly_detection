import itertools
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import NamedTuple

from .common import OUTCOME_NORMAL, AnomalyEvent
from temporal.frames import to_ns

# Application policy, not transport policy. Not user-facing config.
# Grace period (min_sec, max_sec) per type, mapped linearly over [MIN_CONFIDENCE, 1.0].
DEGRADE_SEC_RANGE = {
    "lying_down": (15.0, 30.0),
    "trespassing": (5.0, 10.0),
    "loitering": (3.0, 4.0),
}
MIN_CONFIDENCE = 0.80  # Every detector only activates at a vote ratio >= 0.80.

# AI confirmation (local only, never published).
PENDING, CONFIRM, DENY = "pending", "confirm", "deny"
CONFIRM_WEIGHT = 0.5          # confirm: combined = rule + 0.5 * (1 - rule). Not a calibrated probability.
NORMAL_CLEAR_SEC = 3.0        # continuous valid-normal source time that ends an episode / lifts a deny
NORMAL_CLEAR_NS = to_ns(NORMAL_CLEAR_SEC)
MAX_NOTICES = 8               # short-lived display notices (viewer), oldest dropped


def compute_degrade_sec(type_confidences: dict) -> float:
    """Each type's grace period grows linearly with its confidence; a merged event keeps the longest."""
    def per_type(anomaly_type: str, confidence: float) -> float:
        min_sec, max_sec = DEGRADE_SEC_RANGE[anomaly_type]
        normalized = (min(max(confidence, MIN_CONFIDENCE), 1.0) - MIN_CONFIDENCE) / (1.0 - MIN_CONFIDENCE)
        return min_sec + normalized * (max_sec - min_sec)

    return max(per_type(t, c) for t, c in type_confidences.items())


def combined_score(rule_score: float, ai_status: str) -> float:
    """pending: the rule score; confirm: rule + 0.5 * (1 - rule). A denied type is never published."""
    if ai_status == CONFIRM:
        return rule_score + CONFIRM_WEIGHT * (1.0 - rule_score)
    return rule_score


def new_uuid4() -> str:
    return str(uuid.uuid4())


class EpisodeKey(NamedTuple):
    """Identity of one local episode of one anomaly type. Async results are accepted only for this exact key."""

    session: str        # device session (a new one after silence or a source-time reset)
    device_id: str
    person_id: int
    anomaly_type: str
    generation: int     # process-wide counter: a re-triggered episode never matches an old result


@dataclass
class AIState:
    """Local AI review state of one episode. `status` is the only state that matters for publishing;
    `stage` is a display hint while pending (queued, requesting, retry_wait, failed, cancelled, insufficient)."""

    status: str = PENDING
    stage: str = "new"
    detail: str = ""
    stage_since: float = 0.0          # monotonic
    retry_at: float | None = None     # monotonic
    attempt_id: int | None = None     # the only attempt whose result is accepted
    explanation: str = ""
    decided_at: float | None = None   # monotonic, set once on confirm / deny


@dataclass
class TypeEpisode:
    key: EpisodeKey
    started_at: float                       # monotonic (display only)
    rule_active: bool
    observation: AnomalyEvent | None        # latest active observation (kept while inactive, for display only)
    rule_score: float                       # raw detector ratio of the latest active observation
    ai: AIState = field(default_factory=AIState)
    normal_since_ns: int | None = None      # start of the current run of NORMAL outcomes (source time)
    geofence_hash: str | None = None        # trespassing: boundaries the evidence was judged against


@dataclass
class ActiveAnomaly:
    """One merged published event for one (device_id, person_id). Published fields are derived, not stored."""

    anomaly_id: str
    detected_at: float                      # Host wall clock, set once when the event starts.
    observations: dict[str, AnomalyEvent]   # anomaly_type -> latest rule-active observation (all, incl. denied)
    resolved: bool = False                  # Operator resolved it: keep tracking, never publish again.


class AnomalyRegistry(object):
    """Process-wide anomaly state. Not thread-safe; use it from the main loop only.

    Two layers:
    - `episodes[(device_id, person_id, type)]`: one local episode per rule activation of one type, with
      its AI state. It starts on the rule's rising edge and ends only after NORMAL_CLEAR_SEC of continuous
      valid-normal detector outcomes (or when the person / device is forgotten), so short rule flicker
      keeps the same episode and never asks the AI twice. A denied episode is the deny suppression.
    - `active[(device_id, person_id)]`: the published event (UUID), as before. Its published types are
      the rule-active types whose episode is not denied. An unresolved event whose published types become
      empty ends (publishing stops; mission_manager lets it degrade); a later publishable type gets a new
      UUID. An operator-resolved event keeps the original rule: tracked until no type is rule-active.
    """

    def __init__(self, new_id=new_uuid4, clock=time.time, mono=time.monotonic) -> None:
        self.active: dict[tuple[str, int], ActiveAnomaly] = {}
        self.episodes: dict[tuple[str, int, str], TypeEpisode] = {}
        self.sessions: dict[str, str] = {}
        self.geofence_hash: str | None = None
        self.notices: deque = deque(maxlen=MAX_NOTICES)  # (monotonic, device_id, person_id, type, text)
        self._new_id = new_id
        self._clock = clock
        self._mono = mono
        self._generations = itertools.count(1)
        self._sessions = itertools.count(1)
        self._new_episodes: list = []

    # --- device sessions ---

    def start_session(self, device_id: str) -> str:
        """A fresh device session: everything the device had is dropped first."""
        self.drop_device(device_id)
        session = f"{device_id}#{next(self._sessions)}"
        self.sessions[device_id] = session
        return session

    def drop_device(self, device_id: str) -> None:
        for key in [k for k in self.active if k[0] == device_id]:
            del self.active[key]
        for key in [k for k in self.episodes if k[0] == device_id]:
            del self.episodes[key]
        self.sessions.pop(device_id, None)

    def forget_persons(self, device_id: str, person_ids) -> None:
        """Persons the detectors no longer track (stale): their episodes and suppressions go too."""
        person_ids = set(person_ids)
        for key in [k for k in self.episodes if k[0] == device_id and k[1] in person_ids]:
            self._end_episode(key)
        self._reconcile(device_id, [])

    # --- detector state ---

    def sync(self, device_id: str, observations, outcomes=(), tracked=None) -> list:
        """Mirror all of one device's active observations, then apply this frame's detector outcomes
        ((person_id, type, ts_ns, outcome), ...). `tracked` (optional) is the set of person IDs the device
        still tracks; episodes of anyone else are dropped (person left). Returns newly created event keys."""
        session = self.sessions.get(device_id) or self.start_session(device_id)
        rule_active = {}
        for event in observations:
            rule_active[(event.person_id, event.anomaly_type)] = event

        for (person_id, anomaly_type), event in rule_active.items():
            key = (device_id, person_id, anomaly_type)
            episode = self.episodes.get(key)
            if episode is None:
                episode = TypeEpisode(
                    EpisodeKey(session, device_id, person_id, anomaly_type, next(self._generations)),
                    self._mono(), True, event, event.confidence,
                    geofence_hash=self.geofence_hash if anomaly_type == "trespassing" else None,
                )
                episode.ai.stage_since = self._mono()
                self.episodes[key] = episode
                self._new_episodes.append(episode.key)
            episode.rule_active, episode.observation, episode.rule_score = True, event, event.confidence
        for key, episode in self.episodes.items():
            if key[0] == device_id and (key[1], key[2]) not in rule_active:
                episode.rule_active = False

        for person_id, anomaly_type, ts_ns, outcome in outcomes:
            episode = self.episodes.get((device_id, person_id, anomaly_type))
            if episode is None:
                continue
            if outcome != OUTCOME_NORMAL or episode.rule_active:
                episode.normal_since_ns = None  # Missing, occluded or still-positive data breaks the run.
                continue
            if episode.normal_since_ns is None:
                episode.normal_since_ns = ts_ns
            elif ts_ns - episode.normal_since_ns >= NORMAL_CLEAR_NS:
                self._end_episode((device_id, person_id, anomaly_type))
        if tracked is not None:
            for key in [k for k in self.episodes if k[0] == device_id and k[1] not in tracked]:
                self._end_episode(key)
        return self._reconcile(device_id, {person_id for person_id, _ in rule_active})

    def take_new_episodes(self) -> list:
        """Episode keys created since the last call (the caller snapshots evidence and submits them)."""
        new, self._new_episodes = self._new_episodes, []
        return [k for k in new if self.episode(k) is not None]

    def episode(self, key: EpisodeKey) -> TypeEpisode | None:
        episode = self.episodes.get((key.device_id, key.person_id, key.anomaly_type))
        return episode if episode is not None and episode.key == key else None

    def _end_episode(self, key: tuple) -> None:
        episode = self.episodes.pop(key)
        if episode.ai.status == PENDING and episode.ai.stage in ("queued", "requesting", "retry_wait"):
            self._notice(episode.key, "event ended before the AI answered")

    def _notice(self, key: EpisodeKey, text: str) -> None:
        self.notices.append((self._mono(), key.device_id, key.person_id, key.anomaly_type, text))

    def _reconcile(self, device_id: str, person_ids) -> list:
        """Create, update or end the published events of one device from its episodes."""
        persons = set(person_ids) | {k[1] for k in self.active if k[0] == device_id}
        created = []
        for person_id in sorted(persons):
            rule_types, publishable = self._types(device_id, person_id)
            key = (device_id, person_id)
            entry = self.active.get(key)
            if entry is None:
                if publishable:
                    self.active[key] = ActiveAnomaly(self._new_id(), self._clock(), rule_types)
                    created.append(key)
                continue
            entry.observations = rule_types  # Types come and go under the same UUID.
            if entry.resolved:
                if not rule_types:
                    del self.active[key]  # Original rule: a resolved event ends when no type is active.
            elif not publishable:
                if rule_types:
                    self._notice(self.episodes[(device_id, person_id, next(iter(rule_types)))].key,
                                 f"stopped publishing {entry.anomaly_id[:8]}: every active type denied")
                del self.active[key]
        return created

    def _types(self, device_id: str, person_id: int) -> tuple:
        rule_types, publishable = {}, {}
        for (d, p, anomaly_type), episode in self.episodes.items():
            if d == device_id and p == person_id and episode.rule_active:
                rule_types[anomaly_type] = episode.observation
                if episode.ai.status != DENY:
                    publishable[anomaly_type] = episode.observation
        return rule_types, publishable

    # --- operator ---

    def resolve(self, anomaly_id: str) -> bool:
        """Suppress the event with this id. False if it isn't ours or has already ended."""
        for entry in self.active.values():  # Small registry: a linear scan is enough.
            if entry.anomaly_id == anomaly_id:
                entry.resolved = True
                return True
        return False

    # --- AI results (main thread) ---

    def is_live(self, key: EpisodeKey) -> bool:
        """Whether a result for this episode would still be accepted."""
        episode = self.episode(key)
        if episode is None or episode.ai.status != PENDING:
            return False
        return key.anomaly_type != "trespassing" or episode.geofence_hash == self.geofence_hash

    def apply_ai_update(self, update) -> str | None:
        """Apply one dispatcher update. Returns a short log line when the update changed the final status."""
        episode = self.episode(update.episode)
        if episode is None:
            if update.kind not in ("cancelled",):
                k = update.episode
                self.notices.append((self._mono(), k.device_id, k.person_id, k.anomaly_type,
                                     f"late AI result ignored ({update.kind}): event no longer current"))
            return None
        ai = episode.ai
        if ai.status != PENDING:
            return None  # Final already; nothing overrides a confirm/deny.
        if update.kind in ("insufficient", "confirm", "deny") and (
                update.attempt_id is None or update.attempt_id != ai.attempt_id):
            return None  # An older attempt answered late.
        if update.kind == "requesting":
            ai.attempt_id = update.attempt_id
        if (update.kind in ("confirm", "deny") and update.episode.anomaly_type == "trespassing"
                and episode.geofence_hash != self.geofence_hash):
            ai.stage, ai.detail, ai.stage_since = "cancelled", "geofence changed: result discarded", update.at
            return None
        if update.kind in ("confirm", "deny"):
            ai.status = CONFIRM if update.kind == "confirm" else DENY
            ai.stage, ai.detail, ai.explanation, ai.decided_at = "done", "", update.detail, update.at
            ai.stage_since, ai.retry_at = update.at, None
            if ai.status == DENY:
                self._reconcile(update.episode.device_id, [update.episode.person_id])
            return f"AI {update.kind}"
        ai.stage, ai.stage_since = update.kind, update.at
        ai.retry_at = update.retry_at
        if update.kind == "insufficient":
            ai.detail, ai.explanation = "insufficient evidence", update.detail
        else:
            ai.detail = update.detail
        return None

    # --- published payloads ---

    def published_types(self, key: tuple) -> list:
        return sorted(self._types(*key)[1])

    def payload(self, key: tuple) -> dict:
        """Keyword arguments for ZenohTransport.publish_anomaly(): the published (non-denied) types only."""
        entry = self.active[key]
        types = self.published_types(key)
        if not types:
            raise ValueError(f"{entry.anomaly_id} has no publishable type")
        episodes = {t: self.episodes[(key[0], key[1], t)] for t in types}
        newest = max((episodes[t].observation for t in types), key=lambda event: event.timestamp)
        return {
            "anomaly_id": entry.anomaly_id,
            "detected_at": entry.detected_at,
            "source_device_id": key[0],
            "types": types,
            "x": newest.x,
            "y": newest.y,
            "confidence": max(combined_score(e.rule_score, e.ai.status) for e in episodes.values()),
            "degrade_sec": compute_degrade_sec({t: e.rule_score for t, e in episodes.items()}),
        }

    def payloads(self) -> list:
        """Payloads of every unresolved active event, for the periodic refresh."""
        return [self.payload(key) for key, entry in self.active.items()
                if not entry.resolved and self.published_types(key)]
