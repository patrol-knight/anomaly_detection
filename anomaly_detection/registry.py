import itertools
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from . import camera_health
from .common import OUTCOME_NORMAL, AnomalyEvent
from temporal.frames import to_ns, to_seconds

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

# Persistent tracking. Once triggered, a pending or confirmed episode of these types no longer needs its rule:
# it follows the person's latest valid map XY (same device session, same stable ID) and ends TRACK_HOLD_SEC of
# host monotonic time after the last such observation, on deny, or with its device session's tracking state.
TRACKED_TYPES = ("trespassing",)
TRACK_HOLD_SEC = 60.0
MIN_DEGRADE_SEC = 0.1         # publish contract: degrade_sec > 0 (only reached in the last instant of a hold)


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
    # TRACKED_TYPES only: last valid observation of the person (any position, rule or not).
    observed_ns: int | None = None          # its source time; only a newer frame advances it
    observed_at: float | None = None        # host monotonic time it was processed; the hold runs from here

    @property
    def tracked(self) -> bool:
        """Kept and followed without its rule: a triggered TRACKED_TYPES episode that is not denied."""
        return self.key.anomaly_type in TRACKED_TYPES and self.ai.status != DENY

    @property
    def present(self) -> bool:
        """Part of the person's event: rule-active, or tracked."""
        return self.rule_active or self.tracked

    @property
    def expires_at(self) -> float | None:
        """Host monotonic end of the hold of a tracked episode."""
        return self.observed_at + TRACK_HOLD_SEC if self.tracked and self.observed_at is not None else None


@dataclass
class ActiveAnomaly:
    """One merged published event for one (device_id, person_id). Published fields are derived, not stored."""

    anomaly_id: str
    detected_at: float                      # Host wall clock, set once when the event starts.
    observations: dict[str, AnomalyEvent]   # anomaly_type -> latest rule-active observation (all, incl. denied)
    resolved: bool = False                  # Operator resolved it: keep tracking, never publish again.


@dataclass
class DetachedTrack:
    """A tracked episode whose device session ended (silent device, source-time reset). It stays at its last
    observed XY under its own event id until its hold ends; nothing of a later session ever updates it."""

    episode: TypeEpisode
    entry: ActiveAnomaly                    # the person's event (id, detected_at, resolved), this type only


@dataclass
class CameraFault:
    """One continuous camera fault of one device: a device-level event with its own id and no person. It starts
    with the first valid unhealthy measurement and ends only with a valid healthy one (or the device going
    offline). Changing reasons, skipped states and operator resolution all keep the same id."""

    device_id: str
    anomaly_id: str
    detected_at: float                      # host wall clock, set once
    started_at: float                       # host monotonic (display only)
    reasons: tuple                          # current valid fault flags, camera_health.FLAGS order (local only)
    xy: tuple | None                        # the tower's latest map XY (None until it reports a pose)
    resolved: bool = False                  # operator resolved: no longer published, still a fault locally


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
      UUID. An operator-resolved event keeps the original rule: tracked until no type is present.

    Tracked types (TRACKED_TYPES, i.e. trespassing): the rule only starts the episode. While it is pending
    or confirmed it stays present without the rule, follows the person's latest valid map XY (same device
    session, same stable ID) and ends TRACK_HOLD_SEC of host monotonic time after the last such observation
    (`expire()`, which needs no input). A deny ends the tracking and the existing deny handling takes over.
    When the device session ends, a tracked episode moves to `detached`: frozen in place, still published,
    still open to its AI result, until its hold ends.

    Camera health (`cameras[device_id]`): one CameraFault per device while its edge monitor reports a fault. It
    is independent of the person layers above (no episode, no AI review) and of device sessions: skeleton
    silence never ends it. While a device has a fault, every human event with that source device is
    *suspended*: kept and updated here as usual, but the caller must not publish it (`suspended()`).
    """

    def __init__(self, new_id=new_uuid4, clock=time.time, mono=time.monotonic) -> None:
        self.active: dict[tuple[str, int], ActiveAnomaly] = {}
        self.episodes: dict[tuple[str, int, str], TypeEpisode] = {}
        self.detached: dict[EpisodeKey, DetachedTrack] = {}
        self.sessions: dict[str, str] = {}
        self.geofence_hash: str | None = None
        self.notices: deque = deque(maxlen=MAX_NOTICES)  # (monotonic, device_id, person_id, type, text)
        self.cameras: dict[str, CameraFault] = {}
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
        """The device session ends. Tracked episodes are detached (kept until their hold ends); the rest goes."""
        for key in [k for k in self.episodes if k[0] == device_id]:
            episode = self.episodes.pop(key)
            entry = self.active.get((key[0], key[1]))
            if episode.tracked and episode.observed_at is not None and entry is not None:
                self.detached[episode.key] = DetachedTrack(episode, ActiveAnomaly(
                    entry.anomaly_id, entry.detected_at, {key[2]: episode.observation}, entry.resolved))
        for key in [k for k in self.active if k[0] == device_id]:
            del self.active[key]
        self.sessions.pop(device_id, None)

    def forget_persons(self, device_id: str, person_ids) -> None:
        """Persons the detectors no longer track (stale): their episodes and suppressions go too; tracked
        episodes stay until their hold ends."""
        person_ids = set(person_ids)
        for key in [k for k, e in self.episodes.items() if k[0] == device_id and k[1] in person_ids and not e.tracked]:
            self._end_episode(key)
        self._reconcile(device_id, [])

    # --- detector state ---

    def sync(self, device_id: str, observations, outcomes=(), tracked=None, positions=None) -> list:
        """Mirror all of one device's active observations, then apply this frame's detector outcomes
        ((person_id, type, ts_ns, outcome), ...). `tracked` (optional) is the set of person IDs the device
        still tracks; episodes of anyone else are dropped (person left), except tracked-type episodes.
        `positions` (optional) is this frame's (ts_ns, {person_id: (x, y)}) of every person with a known map
        XY: tracked-type episodes follow it. Returns newly created event keys."""
        session = self.sessions.get(device_id) or self.start_session(device_id)
        now = self._mono()
        rule_active = {}
        for event in observations:
            rule_active[(event.person_id, event.anomaly_type)] = event

        for (person_id, anomaly_type), event in rule_active.items():
            key = (device_id, person_id, anomaly_type)
            episode = self.episodes.get(key)
            if episode is None:
                episode = TypeEpisode(
                    EpisodeKey(session, device_id, person_id, anomaly_type, next(self._generations)),
                    now, True, event, event.confidence,
                    geofence_hash=self.geofence_hash if anomaly_type == "trespassing" else None,
                )
                episode.ai.stage_since = now
                self.episodes[key] = episode
                self._new_episodes.append(episode.key)
            episode.rule_active, episode.rule_score = True, event.confidence
            if episode.tracked:
                self._observe(episode, to_ns(event.timestamp), event.x, event.y, now)
            else:
                episode.observation = event
        for key, episode in self.episodes.items():
            if key[0] == device_id and (key[1], key[2]) not in rule_active:
                episode.rule_active = False
        if positions is not None:
            ts_ns, xy = positions
            for (d, person_id, _), episode in self.episodes.items():
                if d == device_id and episode.tracked and xy.get(person_id) is not None:
                    self._observe(episode, ts_ns, *xy[person_id], now)

        for person_id, anomaly_type, ts_ns, outcome in outcomes:
            episode = self.episodes.get((device_id, person_id, anomaly_type))
            if episode is None:
                continue
            if outcome != OUTCOME_NORMAL or episode.rule_active:
                episode.normal_since_ns = None  # Missing, occluded or still-positive data breaks the run.
                continue
            if episode.normal_since_ns is None:
                episode.normal_since_ns = ts_ns
            elif ts_ns - episode.normal_since_ns >= NORMAL_CLEAR_NS and not episode.tracked:
                self._end_episode((device_id, person_id, anomaly_type))
        if tracked is not None:
            for key in [k for k, e in self.episodes.items() if k[0] == device_id and k[1] not in tracked
                        and not e.tracked]:
                self._end_episode(key)
        return self._reconcile(device_id, {person_id for person_id, _ in rule_active})

    @staticmethod
    def _observe(episode: TypeEpisode, ts_ns: int, x: float, y: float, now: float) -> None:
        """A valid observation of a tracked episode's person. Only a newer source frame moves it or its hold:
        repeated old observations, refreshes and AI results never do."""
        if episode.observed_ns is not None and ts_ns <= episode.observed_ns:
            return
        episode.observation = replace(episode.observation, timestamp=to_seconds(ts_ns), x=x, y=y)
        episode.observed_ns, episode.observed_at = ts_ns, now

    def expire(self, now: float | None = None) -> list:
        """End every tracked episode whose hold is over (host monotonic, no input needed) and every detached one
        that is no longer tracked. Returns their episode keys."""
        now = self._mono() if now is None else now
        expired, devices = [], set()
        for key, episode in list(self.episodes.items()):
            if episode.expires_at is not None and now >= episode.expires_at:
                self._notice(episode.key, f"tracking ended: not observed for {TRACK_HOLD_SEC:g} s")
                self._end_episode(key)
                expired.append(episode.key)
                devices.add(key[0])
        for key, track in list(self.detached.items()):
            expires_at = track.episode.expires_at
            if expires_at is None or now >= expires_at:
                del self.detached[key]
                if expires_at is not None:
                    self._notice(key, f"tracking ended: not observed for {TRACK_HOLD_SEC:g} s")
                expired.append(key)
        for device_id in devices:
            self._reconcile(device_id, [])
        return expired

    def take_new_episodes(self) -> list:
        """Episode keys created since the last call (the caller snapshots evidence and submits them)."""
        new, self._new_episodes = self._new_episodes, []
        return [k for k in new if self.episode(k) is not None]

    def episode(self, key: EpisodeKey) -> TypeEpisode | None:
        episode = self.episodes.get((key.device_id, key.person_id, key.anomaly_type))
        if episode is not None and episode.key == key:
            return episode
        track = self.detached.get(key)
        return track.episode if track is not None else None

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
            if d == device_id and p == person_id and episode.present:
                rule_types[anomaly_type] = episode.observation
                if episode.ai.status != DENY:
                    publishable[anomaly_type] = episode.observation
        return rule_types, publishable

    # --- camera health (device level) ---

    def camera_health(self, device_id: str, reasons: tuple, xy: tuple | None = None) -> str | None:
        """Apply one *valid* measurement of a device's camera (skipped states never reach here). `reasons` are
        the true fault flags, () when healthy; `xy` the tower's map XY if this state has a pose.
        Returns "created", "changed" (reasons), "recovered", or None when nothing changed that matters."""
        fault = self.cameras.get(device_id)
        if not reasons:
            if fault is None:
                return None
            del self.cameras[device_id]  # Explicit recovery: the suspension of its human events ends too.
            return "recovered"
        if fault is None:
            self.cameras[device_id] = CameraFault(device_id, self._new_id(), self._clock(), self._mono(),
                                                  tuple(reasons), xy)
            return "created"
        if xy is not None:
            fault.xy = xy
        if tuple(reasons) == fault.reasons:
            return None
        fault.reasons = tuple(reasons)  # Same id and detected_at; resolved stays resolved.
        return "changed"

    def camera_offline(self, device_id: str) -> CameraFault | None:
        """The device itself stopped reporting state: its fault ends with it (a later fault gets a new id)."""
        return self.cameras.pop(device_id, None)

    def suspended(self, device_id: str) -> bool:
        """Whether human events from this source device must not be published (camera fault, resolved or not)."""
        return device_id in self.cameras

    @staticmethod
    def camera_payload(fault: CameraFault) -> dict | None:
        """Keyword arguments for ZenohTransport.publish_anomaly(); None while the tower has no known pose."""
        if fault.xy is None:
            return None
        return {
            "anomaly_id": fault.anomaly_id,
            "detected_at": fault.detected_at,
            "source_device_id": fault.device_id,
            "types": [camera_health.CAMERA_UNHEALTHY],
            "x": fault.xy[0],
            "y": fault.xy[1],
            "confidence": camera_health.CONFIDENCE,
            "degrade_sec": camera_health.DEGRADE_SEC,
        }

    def camera_payloads(self) -> list:
        """Payloads of every unresolved camera fault with a known tower position."""
        return [p for p in (self.camera_payload(f) for f in self.cameras.values() if not f.resolved) if p]

    # --- operator ---

    def resolve(self, anomaly_id: str) -> bool:
        """Suppress the event with this id. False if it isn't ours or has already ended."""
        for fault in self.cameras.values():
            if fault.anomaly_id == anomaly_id:
                fault.resolved = True  # Not published again; the fault and the suspension last until recovery.
                return True
        entries = [*self.active.values(), *(track.entry for track in self.detached.values())]
        for entry in entries:  # Small registry: a linear scan is enough.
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
                if update.episode in self.detached:
                    del self.detached[update.episode]  # Its session is gone: nobody left to suppress.
                else:
                    # A tracking episode's 3 s normal run (lifting the deny) starts at the decision.
                    if update.episode.anomaly_type in TRACKED_TYPES:
                        episode.normal_since_ns = None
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
        return self._payload(key[0], entry, {t: self.episodes[(key[0], key[1], t)] for t in types})

    def detached_payload(self, track: DetachedTrack) -> dict:
        return self._payload(track.episode.key.device_id, track.entry,
                             {track.episode.key.anomaly_type: track.episode})

    def _payload(self, device_id: str, entry: ActiveAnomaly, episodes: dict) -> dict:
        newest = max((e.observation for e in episodes.values()), key=lambda event: event.timestamp)
        return {
            "anomaly_id": entry.anomaly_id,
            "detected_at": entry.detected_at,
            "source_device_id": device_id,
            "types": sorted(episodes),
            "x": newest.x,
            "y": newest.y,
            "confidence": max(combined_score(e.rule_score, e.ai.status) for e in episodes.values()),
            "degrade_sec": self._degrade_sec(episodes),
        }

    def _degrade_sec(self, episodes: dict) -> float:
        """The original per-type formula, merged by max. A tracked type is capped at the time left in its hold:
        Mission Manager keeps an event until max(receive_time + degrade_sec) over its refreshes, so the cap makes
        it end with the local hold instead of each refresh adding a further hold (or more than the formula)."""
        now, per_type = self._mono(), []
        for anomaly_type, episode in episodes.items():
            sec = compute_degrade_sec({anomaly_type: episode.rule_score})
            if episode.expires_at is not None:
                sec = min(sec, max(episode.expires_at - now, MIN_DEGRADE_SEC))
            per_type.append(sec)
        return max(per_type)

    def payloads(self) -> list:
        """Payloads of every unresolved active event (and unresolved detached track), for the periodic refresh.
        Suspended source devices are included: the caller filters what it sends (`suspended()`)."""
        return [self.payload(key) for key, entry in self.active.items()
                if not entry.resolved and self.published_types(key)] + [
            self.detached_payload(track) for track in self.detached.values()
            if not track.entry.resolved and track.episode.tracked]
