"""Run with `python -m app.worker`; inference stays outside the web process."""
import argparse
import fcntl
import json
import math
import time
from datetime import datetime, timezone
from uuid import uuid4

from .geometry import PassageCounter, UniqueTrackCounter, inside
from .sampling import FrameSampler, budgeted_fps
from .storage import ROOT, connection, init, resolve_data_path, resolve_model_path


CATEGORY_BY_CLASS = {
    0: "pedestrian",
    1: "bicycle",
    2: "car",
    3: "motorcycle",
    5: "bus",
    7: "truck",
}

DUPLICATE_IOU_THRESHOLD = 0.85
DUPLICATE_CONTAINMENT_THRESHOLD = 0.90


def clean_detection(identity, class_id, xyxy, confidence, width, height):
    """Validate and clip one tracker result before geometry/JSON processing."""
    try:
        raw_identity = float(identity)
        raw_class_id = float(class_id)
        confidence = float(confidence)
        x1, y1, x2, y2 = (float(value) for value in xyxy)
    except (TypeError, ValueError, OverflowError):
        return None
    if (not math.isfinite(raw_identity) or not raw_identity.is_integer()
            or not math.isfinite(raw_class_id) or not raw_class_id.is_integer()
            or raw_identity < 0
            or not math.isfinite(confidence)
            or not all(math.isfinite(value) for value in (x1, y1, x2, y2))
            or width <= 0 or height <= 0):
        return None
    identity, class_id = int(raw_identity), int(raw_class_id)
    if class_id not in CATEGORY_BY_CLASS:
        return None
    x1, x2 = max(0.0, min(float(width), x1)), max(0.0, min(float(width), x2))
    y1, y2 = max(0.0, min(float(height), y1)), max(0.0, min(float(height), y2))
    if x2 <= x1 or y2 <= y1:
        return None
    return identity, class_id, (x1, y1, x2, y2), min(1.0, max(0.0, confidence))


def _box_overlap(first, second):
    """Return IoU and the intersection share of the smaller bounding box."""
    ax1, ay1, ax2, ay2 = first
    bx1, by1, bx2, by2 = second
    width = max(0.0, min(ax2, bx2) - max(ax1, bx1))
    height = max(0.0, min(ay2, by2) - max(ay1, by1))
    intersection = width * height
    if intersection <= 0:
        return 0.0, 0.0
    first_area = (ax2 - ax1) * (ay2 - ay1)
    second_area = (bx2 - bx1) * (by2 - by1)
    union = first_area + second_area - intersection
    return intersection / union, intersection / min(first_area, second_area)


class DuplicateTrackFilter:
    """Suppress near-identical same-class tracks and retain one stable identity.

    YOLO normally applies NMS before ByteTrack, but noisy footage can still
    produce two tracker IDs for one object. Once that pair is observed with a
    very strong overlap, the younger ID remains an alias of the older one on
    later frames. This prevents automatic counting from accepting both IDs.
    """

    def __init__(self, iou_threshold=DUPLICATE_IOU_THRESHOLD,
                 containment_threshold=DUPLICATE_CONTAINMENT_THRESHOLD):
        self.iou_threshold = float(iou_threshold)
        self.containment_threshold = float(containment_threshold)
        self.aliases = {}
        self.ranks = {}
        self.suppressed = 0
        self._next_rank = 0

    def canonical(self, identity):
        trail = []
        while identity in self.aliases:
            trail.append(identity)
            identity = self.aliases[identity]
        for alias in trail:
            self.aliases[alias] = identity
        return identity

    def _rank(self, identity):
        identity = self.canonical(identity)
        if identity not in self.ranks:
            self.ranks[identity] = self._next_rank
            self._next_rank += 1
        return self.ranks[identity]

    def _duplicates(self, first, second):
        iou, containment = _box_overlap(first, second)
        return (iou >= self.iou_threshold
                or containment >= self.containment_threshold)

    def process(self, detections):
        detections = list(detections)
        # Preserve the tracker output order. The first observed identity is
        # canonical; existing identities retain their older rank even if a
        # duplicate is temporarily more confident.
        new = [item for item in detections
               if self.canonical(item[0]) not in self.ranks]
        for item in new:
            self._rank(item[0])
        ordered = sorted(detections,
                         key=lambda item: (self._rank(item[0]), -item[3], item[0]))
        kept = []
        for raw_identity, class_id, box, confidence in ordered:
            identity = self.canonical(raw_identity)
            match = next((index for index, item in enumerate(kept)
                          if item[0] == identity
                          or (item[1] == class_id and self._duplicates(item[2], box))), None)
            if match is None:
                kept.append((identity, class_id, box, confidence))
                continue
            canonical, kept_class, _kept_box, kept_confidence = kept[match]
            if identity != canonical:
                self.aliases[identity] = canonical
                self.suppressed += 1
            if confidence > kept_confidence:
                kept[match] = (canonical, kept_class, box, confidence)
        return kept


def now():
    return datetime.now(timezone.utc).isoformat()


def claim():
    with connection() as db:
        db.execute("BEGIN IMMEDIATE")
        job = db.execute("SELECT * FROM runs WHERE status='queued' ORDER BY created_at LIMIT 1").fetchone()
        if job:
            db.execute("UPDATE runs SET status='running', started_at=?, heartbeat=? WHERE id=?", (now(), now(), job["id"]))
            return dict(job)


def run(job):
    return _run_local(job)


def _run_local(job):
    import av
    from .runtime import configure_runtime
    from .vision.frames import PrefetchFrames
    from .vision.lighting import LowLightProcessor
    from .clustering import cluster_tracks

    settings = configure_runtime()
    configuration = json.loads(job["model"]) if job["model"].startswith("{") else {}
    lighting = LowLightProcessor(configuration.get("lighting", "day"))
    with connection() as db:
        video = db.execute("SELECT * FROM videos WHERE id=?", (job["video_id"],)).fetchone()
        if not video:
            raise ValueError("Видеозапись удалена")
        video = dict(video)
    geometry = json.loads(job["geometry"])
    automatic = geometry.get("mode") == "automatic"
    counting_roi = geometry.get("roi", []) if automatic else []
    if automatic:
        counter = UniqueTrackCounter()
    else:
        entry = {item["name"]: item["points"] for item in geometry["entries"]}
        exit_ = {item["name"]: item["points"] for item in geometry["exits"]}
        counter = PassageCounter(entry, exit_, geometry.get("roi", []), confirmation=2)
    ensemble = job["tracker"] == "supervision-bytetrack"
    sampler = None
    effective_fps = None
    if ensemble:
        from .ensemble import EnsembleFrameProcessor, FastFrameProcessor

        configuration = json.loads(job["model"])
        if configuration.get("pipeline") == "fast" and len(configuration.get("models", [])) == 1:
            target_fps = float(configuration["sample_fps"])
            effective_fps = target_fps
            sampler = FrameSampler(target_fps)
            weights = resolve_model_path(configuration["models"][0])
            processor = FastFrameProcessor(weights, fps=target_fps,
                                           image_size=int(configuration["imgsz"]))
        elif configuration.get("fusion") == "wbf" and len(configuration.get("models", [])) == 2:
            weights = [resolve_model_path(value) for value in configuration["models"]]
            processor = EnsembleFrameProcessor(*weights, fps=video["fps"] or 25)
        else:
            raise ValueError("Некорректная конфигурация ансамбля")
    else:
        # Runs queued before the ensemble upgrade retain their Ultralytics tracker.
        from .model import load_yolo

        weights = resolve_model_path(job["model"])
        if not weights.is_file():
            raise FileNotFoundError(f"Нет весов модели: {weights}. Скопируйте yolo11m.pt в data/models/.")
        model = load_yolo(weights)
    if ensemble and configuration.get("night_model"):
        from .model import load_yolo
        processor.night_model = load_yolo(resolve_model_path(configuration["night_model"]))
    container = av.open(str(resolve_data_path(video["path"])))
    stream = container.streams.video[0]
    stream.codec_context.thread_count = settings["decode_threads"]
    total = max(video["duration"] or 0, 0.001)
    diagnostics = ROOT / "runs" / job["id"]
    diagnostics.mkdir(parents=True, exist_ok=True)
    duplicate_filter = DuplicateTrackFilter()
    seen_tracks = set()
    track_paths = {}
    last_update = 0.0
    processed_frames = 0
    decoded_frames = 0
    started_wall = time.monotonic()
    first_sample_pts = None
    last_budget_check = None
    timestamp_origin = None

    def update_progress(pts):
        nonlocal last_update
        if pts - last_update < 1:
            return False
        last_update = pts
        with connection() as db:
            state = db.execute("SELECT cancelled FROM runs WHERE id=?", (job["id"],)).fetchone()
            if state and state["cancelled"]:
                db.execute("UPDATE runs SET status='cancelled',finished_at=?,message=? WHERE id=?",
                           (now(), "Остановлено пользователем", job["id"]))
                return True
            db.execute("UPDATE runs SET progress=?,heartbeat=? WHERE id=?",
                       (min(0.99, pts / total), now(), job["id"]))
        return False

    frame_index = {}
    with PrefetchFrames(container, stream, settings["prefetch_frames"]) as decoded, \
         (diagnostics / "trajectories.jsonl").open("w", encoding="utf-8") as traces, \
         (diagnostics / "detections.jsonl").open("wb") as frames_file:
        for frame_num, frame in enumerate(decoded):
            decoded_frames += 1
            raw_pts = (float(frame.pts * frame.time_base) if frame.pts is not None
                       else frame_num / float(video["fps"] or 25))
            if timestamp_origin is None:
                timestamp_origin = raw_pts
            # Uploaded video playback and the HTTP API use a zero-based clock;
            # container PTS may start at an arbitrary or negative offset.
            pts = max(0.0, raw_pts - timestamp_origin)
            if sampler is not None and not sampler.accept(pts):
                if update_progress(pts):
                    return
                continue
            image, dark = lighting.process(frame.to_ndarray(format="bgr24"))
            if ensemble:
                processor.use_night = dark
            processed_frames += 1
            if first_sample_pts is None:
                first_sample_pts = pts
                last_budget_check = pts
            if ensemble:
                detections = processor.process_frame(image)
                if (detections.tracker_id is None or detections.class_id is None
                        or detections.confidence is None):
                    tracked = iter(())
                else:
                    tracked = ((identity, class_id, box, confidence)
                               for box, confidence, class_id, identity in zip(
                                   detections.xyxy, detections.confidence,
                                   detections.class_id, detections.tracker_id))
            else:
                result = model.track(image, persist=True, tracker=job["tracker"], verbose=False,
                                     conf=0.10, iou=0.7,
                                     classes=list(CATEGORY_BY_CLASS))[0]
                tracked = ((box.id.item(), box.cls.item(), box.xyxy[0].tolist(),
                            box.conf.item()) for box in result.boxes if box.id is not None)
            # A malformed model row must never poison geometry or JSON with
            # NaN/Inf.  If a tracker emits the same ID twice, keep its strongest
            # detection so one video frame counts as one observation.
            cleaned = {}
            for raw_identity, raw_class, raw_box, raw_confidence in tracked:
                item = clean_detection(raw_identity, raw_class, raw_box, raw_confidence,
                                       frame.width, frame.height)
                if item is None:
                    continue
                previous = cleaned.get(item[0])
                if previous is None or item[3] > previous[3]:
                    cleaned[item[0]] = item
            objects = []
            for identity, class_id, xyxy, confidence in duplicate_filter.process(cleaned.values()):
                category = CATEGORY_BY_CLASS[class_id]
                x1, y1, x2, y2 = xyxy
                anchor = ((x1 + x2) / (2 * frame.width), y2 / frame.height)
                seen_tracks.add(identity)
                path = track_paths.setdefault(str(identity), {"start": anchor, "first_s": pts,
                                                            "end": anchor, "last_s": pts, "seen": 0, "points": []})
                path["end"] = anchor
                path["last_s"] = pts
                path["seen"] += 1
                if not path["points"] or math.dist(anchor, path["points"][-1]) >= 0.005:
                    path["points"].append(anchor)
                    if len(path["points"]) > 256:
                        path["points"] = path["points"][::2] + [anchor]
                objects.append({"id": identity, "tracker_id": identity, "class_id": class_id,
                                "category": category, "xyxy": [x1, y1, x2, y2],
                                "box": [round(x1 / frame.width, 5), round(y1 / frame.height, 5),
                                        round(x2 / frame.width, 5), round(y2 / frame.height, 5)],
                                "confidence": round(confidence, 3)})
                traces.write(json.dumps({"t": pts, "id": identity, "tracker_id": identity,
                                         "class_id": class_id, "class": category,
                                         "point": anchor, "box": [x1, y1, x2, y2],
                                         "confidence": confidence}, ensure_ascii=False) + "\n")
                box_size = ((x2 - x1) / frame.width, (y2 - y1) / frame.height)
                if counting_roi and not inside(anchor, counting_roi):
                    continue
                for event in counter.feed(
                        identity, anchor, pts, category, confidence, box_size=box_size):
                    details = {"trail": event["trail"]}
                    if event.get("motion"):
                        details["motion"] = event["motion"]
                    with connection() as db:
                        db.execute("""INSERT INTO events(id,run_id,tracker_id,category,from_direction,
                            to_direction,time_s,start_s,confidence,status,origin,details,created_at,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (str(uuid4()), job["id"], identity, event["category"], event["from_direction"],
                             event["to_direction"], event["time_s"], event["start_s"],
                             event["confidence"],
                             "auto_accept" if automatic else "review", "automatic",
                             json.dumps(details), now(), now()))
            frame_index.setdefault(str(int(pts)), frames_file.tell())
            frames_file.write((json.dumps({"t": pts, "objects": objects}) + "\n").encode("utf-8"))
            if (sampler is not None and total >= 120 and
                    pts - last_budget_check >= 30):
                last_budget_check = pts
                adjusted = budgeted_fps(effective_fps, pts - first_sample_pts,
                                        time.monotonic() - started_wall)
                if adjusted < effective_fps:
                    sampler.set_rate(adjusted)
                    effective_fps = adjusted
                    set_frame_rate = getattr(processor, "set_frame_rate", None)
                    if set_frame_rate is not None:
                        set_frame_rate(effective_fps)
                    with connection() as db:
                        db.execute("UPDATE runs SET message=? WHERE id=?",
                                   (f"Для соблюдения времени частота анализа снижена до "
                                    f"{effective_fps:g} кадр/с. Короткие объекты могут быть пропущены.", job["id"]))
            if update_progress(pts):
                return
    container.close()
    elapsed = max(0.001, time.monotonic() - started_wall)
    performance = {"elapsed_s": elapsed, "video_seconds": video["duration"],
                   "processed_frames": processed_frames, "decoded_frames": decoded_frames,
                   "inference_fps": processed_frames / elapsed, "runtime": settings,
                   "lighting": lighting.mode, "enhanced_frames": lighting.enhanced_frames,
                   "night_model": configuration.get("night_model"),
                   "suppressed_duplicate_tracks": duplicate_filter.suppressed,
                   "effective_sample_fps": effective_fps}
    for name, data in (("detections-index.json", frame_index), ("tracks.json", track_paths),
                       ("clusters.json", cluster_tracks(track_paths)), ("performance.json", performance)):
        temporary = diagnostics / (name + ".tmp")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(diagnostics / name)
    with connection() as db:
        if db.execute("SELECT cancelled FROM runs WHERE id=?", (job["id"],)).fetchone()[0]:
            db.execute("UPDATE runs SET status='cancelled',finished_at=?,message=? WHERE id=?",
                       (now(), "Остановлено пользователем", job["id"]))
            return
        count = db.execute("SELECT COUNT(*) FROM events WHERE run_id=?", (job["id"],)).fetchone()[0]
        elapsed = max(0.001, time.monotonic() - started_wall)
        db.execute("UPDATE runs SET status='completed',progress=1,finished_at=?,message=? WHERE id=?",
                   (now(), f"Треков: {len(seen_tracks)}; кандидатов: {count}; "
                    f"кадров: {processed_frames}/{decoded_frames}; обработано за {elapsed:.0f} с"
                    + (f"; подавлено дублей: {duplicate_filter.suppressed}"
                       if duplicate_filter.suppressed else "")
                    + (f"; частота: до {effective_fps:g} кадр/с" if sampler else ""), job["id"]))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    options = parser.parse_args()
    init()
    lock_path = ROOT / "worker.lock"
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Другой worker уже выполняется")
        with connection() as db:
            db.execute("UPDATE runs SET status='failed', message='Worker interrupted', finished_at=? WHERE status='running'", (now(),))
        while True:
            job = claim()
            if job:
                try:
                    run(job)
                except Exception as exc:
                    with connection() as db:
                        db.execute("UPDATE runs SET status='failed', message=?, finished_at=? WHERE id=?",
                                   (str(exc)[:500], now(), job["id"]))
            elif options.once:
                return
            else:
                time.sleep(1)


if __name__ == "__main__":
    main()
