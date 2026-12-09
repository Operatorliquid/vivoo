from __future__ import annotations

from collections.abc import Callable, Iterator
from collections import deque
from dataclasses import dataclass, replace
import os
from pathlib import Path
import threading
import time

from camera.frames import FramePacer, stream_timed_frames
from inference.arms_up import PoseAssessment, assess_arms_up


class PoseDetectorUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class RawPerson:
    """One detection in full-frame pixel coordinates, before any gesture logic."""

    keypoints: list[list[float]]
    box: tuple[float, float, float, float]
    score: float = 1.0


@dataclass(frozen=True)
class PosePerson:
    raised: bool
    confidence: float
    inside_roi: bool
    body_height_ratio: float
    left_wrist: tuple[float, float] | None = None
    right_wrist: tuple[float, float] | None = None
    local_motion_score: float = 0.0
    center: tuple[float, float] | None = None
    # Arms wide open in a V (see ``assess_arms_up``): judged by its own, shorter hold.
    open_arms: bool = False
    # Arms that look raised but not clearly enough to count (blurry keypoints,
    # a far player): worth a second look in the full-quality recording.
    maybe_raised: bool = False
    # The 17 body points as (x, y, confidence), 0-1 across the picture: kept
    # only to build training examples (see ``inference.samples``).
    keypoints: tuple[tuple[float, float, float], ...] | None = None


@dataclass(frozen=True)
class PoseFrame:
    raised: bool
    confidence: float
    people: int
    tracked_people: int = 0
    inference_ms: float = 0.0
    persons: tuple[PosePerson, ...] = ()
    # When the frame was filmed, on a steady clock (live sources only): frames
    # that arrived in a burst keep the spacing they were filmed with.
    observed_at: float | None = None


# Live frames the detector analyses between two predictions of a waiting second look.
LIVE_BURST = 2

class YoloPoseDetector:
    def __init__(
        self,
        model_name: str = "yolo26n-pose.pt",
        device: str = "cpu",
        image_size: int = 960,
        person_confidence: float = 0.30,
        keypoint_confidence: float = 0.35,
        rotation_degrees: int = 0,
        roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
        min_person_height_ratio: float = 0.06,
        min_wrist_spread_ratio: float = 0.45,
        far_zoom: bool = True,
        far_zone: tuple[float, float, float, float] | None = None,
        near_image_size: int = 0,
        shoulder_confidence_factor: float = 0.5,
        max_arm_asymmetry_ratio: float = 0.45,
        min_wrist_height_ratio: float = 0.0,
        open_bent_height_ratio: float = 0.0,
        open_bent_spread_ratio: float = 0.0,
        open_high_spread_ratio: float = 0.0,
        engine_device: str = "auto",
        inference_threads: int = 0,
        torch_threads: int = 1,
    ) -> None:
        # Where the accelerated engine runs: "auto" (it chooses), "cpu" or "gpu"
        # (the processor's integrated graphics). ``inference_threads`` caps the
        # processor threads one inference may use (0 = the engine decides): a
        # detector that takes every core leaves none for recording and heats
        # the computer until it slows itself down.
        self.engine_device = engine_device if engine_device in {"auto", "cpu", "gpu"} else "auto"
        self.inference_threads = max(0, int(inference_threads))
        # Threads of the library that prepares each picture and reads the
        # result (0 = leave them alone). It takes one per core by default and,
        # on Windows, each keeps spinning for a fifth of a second after every
        # frame: at the live pace they never rest, and a computer with eight
        # threads sits at 100% while the inference waits for a free core.
        self.torch_threads = max(0, int(torch_threads))
        self.helper_threads: int | None = None          # what that library really uses
        self.engine_device_name: str | None = None      # what it actually runs on, e.g. "CPU" or "GPU.0"
        self.engine_threads: int | None = None
        self.far_zoom = far_zoom
        self.far_zone = far_zone
        self.near_image_size = near_image_size if near_image_size > 0 else image_size
        self.model_name = model_name
        self.device = device
        self._predict_device = device
        self.image_size = image_size
        # Set by the runtime: every decoded frame for the live view, the decoded
        # size (None = derived from the model size) and the decoding rate.
        self.frame_tap = None
        self.frame_size: tuple[int, int] | None = None
        self.decode_fps = 5
        # Steadiness of the live feed (bursts, silences); read by the health report.
        self.feed: FramePacer | None = None
        self.person_confidence = person_confidence
        self.keypoint_confidence = keypoint_confidence
        self.rotation_degrees = rotation_degrees
        self.roi = roi
        self.min_person_height_ratio = min_person_height_ratio
        self.min_wrist_spread_ratio = min_wrist_spread_ratio
        self._model = None
        # The live detector and the second look share the model: one at a time.
        self._predict_lock = threading.Lock()
        # Whose turn the model is. The live detector and the second look share
        # it; a plain lock let the second look's tight loop keep it for the
        # whole 20-30 s of a look while the live detector got a frame now and
        # then (10 FPS fell to 2-3 with looks queued). The live detector goes
        # first; a waiting second look gets one prediction every LIVE_BURST
        # live frames, and the model freely whenever the live one is not asking.
        self._turn = threading.Condition()
        self._model_busy = False
        self._live_waiting = 0
        self._background_waiting = 0
        self._live_since_background = 0
        # "openvino" when the accelerated copy of the model is in use, "torch"
        # otherwise; ``engine_error`` keeps why the accelerated one was skipped.
        self.engine = "torch"
        self.engine_error: str | None = None
        self._builder = PoseFrameBuilder(
            keypoint_confidence,
            roi,
            min_person_height_ratio,
            min_wrist_spread_ratio,
            shoulder_confidence_factor=shoulder_confidence_factor,
            max_arm_asymmetry_ratio=max_arm_asymmetry_ratio,
            min_wrist_height_ratio=min_wrist_height_ratio,
            open_bent_height_ratio=open_bent_height_ratio,
            open_bent_spread_ratio=open_bent_spread_ratio,
            open_high_spread_ratio=open_high_spread_ratio,
        )

    def new_builder(self) -> "PoseFrameBuilder":
        """Same thresholds as the live detector, for a cut-out of the picture (no court zone)."""
        live = self._builder
        return PoseFrameBuilder(
            live.keypoint_confidence, (0.0, 0.0, 1.0, 1.0), live.min_person_height_ratio,
            live.min_wrist_spread_ratio,
            shoulder_confidence_factor=live.shoulder_confidence_factor,
            max_arm_asymmetry_ratio=live.max_arm_asymmetry_ratio,
            min_wrist_height_ratio=live.min_wrist_height_ratio,
            open_bent_height_ratio=live.open_bent_height_ratio,
            open_bent_spread_ratio=live.open_bent_spread_ratio,
            open_high_spread_ratio=live.open_high_spread_ratio,
        )

    def _load_model(self):
        if self._model is not None:
            return self._model
        try:
            from ultralytics import YOLO
        except ImportError as error:
            raise PoseDetectorUnavailable(
                "Falta instalar el paquete de visión: pip install '.[vision]'"
            ) from error
        accelerated = openvino_model_dir(self.model_name)
        if accelerated is not None and self.device == "cpu" and os.environ.get("VIVOO_POSE_ENGINE") != "torch":
            # Same network compiled for the processor: about twice the frames
            # per second with identical detections. Anything going wrong (a
            # processor it does not support, a damaged install) falls back to
            # the standard engine, so the detector always starts.
            # The graphics chip may not be there or may not take the model: the
            # processor is tried next, and only then the standard engine.
            failed: str | None = None
            for choice in dict.fromkeys([self.engine_device, "cpu"] if self.engine_device == "gpu" else [self.engine_device]):
                try:
                    model = YOLO(str(accelerated), task="pose")
                    self._predict_device = {"cpu": "intel:cpu", "gpu": "intel:gpu"}.get(choice, self.device)
                    self._warm_up(model)
                    if self._tune_openvino(model, accelerated):
                        self._warm_up(model)      # proves the re-compiled engine works too
                    self._model, self.engine, self.engine_error = model, "openvino", failed
                    self._calm_helper_threads()
                    return self._model
                except Exception as error:
                    failed = str(error)[:200] or error.__class__.__name__
            self.engine_error = failed
        self._predict_device = self.device
        self.engine_device_name, self.engine_threads = None, None
        self._model = YOLO(self.model_name)
        self.engine = "torch"
        return self._model

    def _calm_helper_threads(self) -> None:
        """One helper thread once the accelerated engine does the inference.

        Called after the warm-up: preparing the first prediction is when the
        library sets its own thread count. Not applied to the standard engine,
        which runs the inference itself on those threads.
        """
        try:
            import torch

            if self.torch_threads > 0:
                torch.set_num_threads(self.torch_threads)
            self.helper_threads = int(torch.get_num_threads())
        except Exception:
            self.helper_threads = None

    def _tune_openvino(self, model: object, folder: Path) -> bool:
        """Cap the processor threads of the compiled engine and note where it runs.

        Returns True when the engine was compiled again (so it must be warmed up
        again). Anything unexpected leaves the engine exactly as it was loaded.
        """
        tuned = False
        try:
            backend = model.predictor.model.backend  # type: ignore[attr-defined]
            compiled = backend.ov_compiled_model
            devices = [str(name) for name in compiled.get_property("EXECUTION_DEVICES")]
            if self.inference_threads > 0 and devices and all(name.startswith("CPU") for name in devices):
                from functools import partial

                import openvino as ov

                core = ov.Core()
                xml = folder if folder.is_file() else next(folder.glob("*.xml"))
                network = core.read_model(model=str(xml), weights=str(xml.with_suffix(".bin")))
                if network.get_parameters()[0].get_layout().empty:
                    network.get_parameters()[0].set_layout(ov.Layout("NCHW"))
                config = dict(backend.compile_model.keywords.get("config") or {})
                config["INFERENCE_NUM_THREADS"] = int(self.inference_threads)
                compile_model = partial(core.compile_model, device_name="CPU", config=config)
                recompiled = compile_model(network)
                backend.compile_model, backend.ov_compiled_model = compile_model, recompiled
                backend.input_name = recompiled.input().get_any_name()
                compiled, tuned = recompiled, True
                devices = [str(name) for name in compiled.get_property("EXECUTION_DEVICES")]
            self.engine_device_name = ",".join(devices) or None
            try:
                self.engine_threads = int(compiled.get_property("INFERENCE_NUM_THREADS"))
            except Exception:
                self.engine_threads = None
        except Exception as error:
            if tuned:
                raise
            self.engine_device_name = self.engine_device_name or None
            self.engine_error = f"ajuste del motor: {str(error)[:160] or error.__class__.__name__}"
        return tuned

    def _warm_up(self, model: object) -> None:
        """Run both inference passes once on an empty picture (also proves the engine works)."""
        import numpy as np

        width, height = self.frame_size or (1920, 1080)
        self.detect(model, np.zeros((height, width, 3), dtype=np.uint8))

    def stream(
        self,
        source: str,
        stop_event: threading.Event,
        clock: Callable[[], float] = time.monotonic,
        realtime: bool = False,
    ) -> Iterator[PoseFrame]:
        model = self._load_model()
        self._builder.reset()
        # Frames of the last second and a half, whatever the frame rate: the
        # motion check needs one that is a full second old. (A fixed count of
        # 7 covered a second at 5 FPS but only half a second at 12 FPS, which
        # left the check without a baseline and rejected every gesture.)
        frame_history: deque[tuple[float, object]] = deque()
        # The far zoom crops the decoded picture, so it needs more pixels than
        # the model input. 1920 px keeps a far player at twice the size the
        # single-pass detector saw, without the cost of decoding raw 2K/4K.
        detector_width = max(640, self.image_size, 1920 if self.far_zoom else 0)
        detector_height = max(360, round(detector_width * 9 / 16))
        if self.frame_size:
            # The light stream is analysed at its own size: enlarging it first
            # costs time and adds no detail.
            detector_width, detector_height = self.frame_size
        self.feed = FramePacer(self.decode_fps)
        for frame, filmed_at in stream_timed_frames(
            source,
            stop_event,
            width=detector_width,
            height=detector_height,
            fps=self.decode_fps,
            rotation_degrees=self.rotation_degrees,
            on_frame=self.frame_tap,
            realtime=realtime,
            pacer=self.feed,
        ):
            if stop_event.is_set():
                break
            # Live frames carry the moment they were filmed; files use the clock.
            now = filmed_at if filmed_at is not None else clock()
            reference_frame = reference_for(frame_history, now)
            remember_frame(frame_history, now, frame)
            inference_started = time.perf_counter()
            people = self.detect(model, frame)
            inference_ms = (time.perf_counter() - inference_started) * 1000
            built = self._builder.build(people, frame, reference_frame, inference_ms)
            yield replace(built, observed_at=filmed_at) if filmed_at is not None else built

    def detect(self, model: object, frame: object) -> list[RawPerson]:
        """Run the full-frame pass and, when enabled, the zoomed pass over the far band."""
        with self._turn:
            self._live_waiting += 1
            try:
                while self._model_busy or (self._background_waiting and self._live_since_background >= LIVE_BURST):
                    self._turn.wait(0.5)
            finally:
                self._live_waiting -= 1
            self._model_busy = True
        try:
            return self._detect(model, frame)
        finally:
            with self._turn:
                self._model_busy = False
                self._live_since_background += 1
                self._turn.notify_all()

    def predict_background(self, model: object, image: object, image_size: int) -> list[RawPerson]:
        """One prediction for work that is in no hurry (the second look): the live detector goes first."""
        with self._turn:
            self._background_waiting += 1
            try:
                while self._model_busy or (self._live_waiting and self._live_since_background < LIVE_BURST):
                    self._turn.wait(0.5)
            finally:
                self._background_waiting -= 1
            self._model_busy = True
        try:
            return self._predict(model, image, 0, 0, image_size)
        finally:
            with self._turn:
                self._model_busy = False
                self._live_since_background = 0
                self._turn.notify_all()

    def _detect(self, model: object, frame: object) -> list[RawPerson]:
        band = far_band(self.roi, self.far_zone, frame.shape[1], frame.shape[0]) if self.far_zoom else None
        if band is None:
            return merge_detections(self._predict(model, frame, 0, 0, self.image_size), [], None)
        # With the far side covered by the zoomed pass, the full picture only
        # has to find near players, who are large: it can run at a smaller size.
        people = self._predict(model, frame, 0, 0, self.near_image_size)
        left, top, right, bottom = band
        zoomed = self._predict(model, _contiguous(frame[top:bottom, left:right]), left, top, self.image_size)
        return merge_detections(people, zoomed, band)

    def _predict(self, model: object, image: object, offset_x: int, offset_y: int, image_size: int) -> list[RawPerson]:
        with self._predict_lock:
            results = model.predict(
                source=image,
                imgsz=image_size,
                conf=self.person_confidence,
                device=self._predict_device,
                verbose=False,
            )
        if not results:
            return []
        result = results[0]
        keypoints = getattr(result, "keypoints", None)
        boxes = getattr(result, "boxes", None)
        if keypoints is None or keypoints.data is None:
            return []
        points = keypoints.data.detach().cpu().tolist()
        rectangles = boxes.xyxy.detach().cpu().tolist() if boxes is not None else []
        scores = boxes.conf.detach().cpu().tolist() if boxes is not None else []
        people: list[RawPerson] = []
        for index, person in enumerate(points):
            shifted = [[point[0] + offset_x, point[1] + offset_y, *point[2:]] for point in person]
            if index < len(rectangles):
                x1, y1, x2, y2 = rectangles[index]
                box = (x1 + offset_x, y1 + offset_y, x2 + offset_x, y2 + offset_y)
            else:
                box = keypoint_box(shifted)
            people.append(RawPerson(shifted, box, float(scores[index]) if index < len(scores) else 1.0))
        return people


def openvino_model_dir(model_name: str) -> Path | None:
    """Folder with the OpenVINO copy shipped next to ``<name>.pt``, if any."""
    path = Path(model_name)
    folder = path.with_name(f"{path.stem}_openvino_model")
    try:
        return folder if any(folder.glob("*.xml")) else None
    except OSError:
        return None


def reference_for(history: deque[tuple[float, object]], now: float, seconds: float = 1.0) -> object | None:
    """Return the newest frame that is at least ``seconds`` old (motion baseline)."""
    reference = None
    for captured_at, frame in history:
        if now - captured_at >= seconds:
            reference = frame
        else:
            break
    return reference


HISTORY_SECONDS = 1.6
HISTORY_INTERVAL_SECONDS = 0.18


def remember_frame(history: deque[tuple[float, object]], now: float, frame: object) -> None:
    """Keep about 1.6 s of frames, at most ~5 per second so memory stays flat."""
    if not history or now - history[-1][0] >= HISTORY_INTERVAL_SECONDS:
        history.append((now, frame))
    while len(history) > 1 and now - history[1][0] >= HISTORY_SECONDS:
        history.popleft()


def keypoint_box(keypoints: list[list[float]]) -> tuple[float, float, float, float]:
    xs = [float(point[0]) for point in keypoints]
    ys = [float(point[1]) for point in keypoints]
    return (min(xs), min(ys), max(xs), max(ys)) if xs else (0.0, 0.0, 0.0, 0.0)


def far_band(
    roi: tuple[float, float, float, float],
    far_zone: tuple[float, float, float, float] | None,
    frame_width: int,
    frame_height: int,
) -> tuple[int, int, int, int] | None:
    """Pixel rectangle of the far side of the court, analysed a second time zoomed in.

    Fixed court cameras look along the court: far players are at the top of the
    calibrated zone, several times smaller than near players, and perspective
    squeezes the far baseline towards the centre. Without an explicit zone the
    band is the top 40 % of the calibrated zone and its central 64 %.
    """
    if far_zone is not None:
        left, top, right, bottom = far_zone
    else:
        roi_left, roi_top, roi_right, roi_bottom = roi
        width = roi_right - roi_left
        left = roi_left + width * 0.18
        right = roi_right - width * 0.18
        top = roi_top
        bottom = roi_top + (roi_bottom - roi_top) * 0.40
    rectangle = (
        max(0, int(left * frame_width)),
        max(0, int(top * frame_height)),
        min(frame_width, int(right * frame_width)),
        min(frame_height, int(bottom * frame_height)),
    )
    if rectangle[2] - rectangle[0] < 64 or rectangle[3] - rectangle[1] < 64:
        return None
    return rectangle


def _iou(first: tuple[float, float, float, float], second: tuple[float, float, float, float]) -> float:
    width = min(first[2], second[2]) - max(first[0], second[0])
    height = min(first[3], second[3]) - max(first[1], second[1])
    if width <= 0 or height <= 0:
        return 0.0
    intersection = width * height
    union = (first[2] - first[0]) * (first[3] - first[1]) + (second[2] - second[0]) * (second[3] - second[1]) - intersection
    return intersection / union if union > 0 else 0.0


def _same_person(first: RawPerson, second: RawPerson) -> bool:
    if _iou(first.box, second.box) >= 0.45:
        return True
    # A truncated or partial box sits inside the complete one.
    for inner, outer in ((first, second), (second, first)):
        center_x = (inner.box[0] + inner.box[2]) / 2
        center_y = (inner.box[1] + inner.box[3]) / 2
        inside = outer.box[0] <= center_x <= outer.box[2] and outer.box[1] <= center_y <= outer.box[3]
        inner_area = max(1.0, (inner.box[2] - inner.box[0]) * (inner.box[3] - inner.box[1]))
        outer_area = max(1.0, (outer.box[2] - outer.box[0]) * (outer.box[3] - outer.box[1]))
        if inside and inner_area / outer_area >= 0.25:
            return True
    return False


def merge_detections(
    full_frame: list[RawPerson],
    zoomed: list[RawPerson],
    band: tuple[int, int, int, int] | None,
) -> list[RawPerson]:
    """Combine both passes into one detection per person.

    The zoomed pass wins inside the far band (it sees more detail) unless its
    box is cut by the lower edge of the band, where the full-frame pass has the
    whole body. Duplicates within a pass are collapsed to the best score.
    """
    ranked: list[tuple[float, RawPerson]] = []
    for person in full_frame:
        ranked.append((person.score, person))
    for person in zoomed:
        cut_by_band = band is not None and person.box[3] >= band[3] - 4
        ranked.append((person.score + (-1.0 if cut_by_band else 1.0), person))
    merged: list[RawPerson] = []
    for _, person in sorted(ranked, key=lambda item: item[0], reverse=True):
        if not any(_same_person(person, kept) for kept in merged):
            merged.append(person)
    return merged


DOUBT_CONFIDENCE_FACTOR = 0.4
DOUBT_ASYMMETRY_RATIO = 0.6


class PoseFrameBuilder:
    """Pure post-processing: raw keypoints of one frame -> tracked, assessed people."""

    def __init__(
        self,
        keypoint_confidence: float = 0.35,
        roi: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0),
        min_person_height_ratio: float = 0.06,
        min_wrist_spread_ratio: float = 0.45,
        shoulder_confidence_factor: float = 0.5,
        max_arm_asymmetry_ratio: float = 0.45,
        min_wrist_height_ratio: float = 0.0,
        open_bent_height_ratio: float = 0.0,
        open_bent_spread_ratio: float = 0.0,
        open_high_spread_ratio: float = 0.0,
    ) -> None:
        self.keypoint_confidence = keypoint_confidence
        self.roi = roi
        self.min_person_height_ratio = min_person_height_ratio
        self.min_wrist_spread_ratio = min_wrist_spread_ratio
        self.shoulder_confidence_factor = shoulder_confidence_factor
        self.max_arm_asymmetry_ratio = max_arm_asymmetry_ratio
        self.min_wrist_height_ratio = min_wrist_height_ratio
        self.open_bent_height_ratio = open_bent_height_ratio
        self.open_bent_spread_ratio = open_bent_spread_ratio
        self.open_high_spread_ratio = open_high_spread_ratio

    def reset(self) -> None:
        return

    def build(
        self,
        people: list[RawPerson] | list[list[list[float]]],
        frame: object,
        reference_frame: object | None,
        inference_ms: float = 0.0,
    ) -> PoseFrame:
        frame_height, frame_width = frame.shape[:2]
        keypoint_sets = [person.keypoints if isinstance(person, RawPerson) else person for person in people]
        assessments: list[PoseAssessment] = [
            assess_arms_up(
                person,
                self.keypoint_confidence,
                frame_size=(frame_width, frame_height),
                roi=self.roi,
                min_person_height_ratio=self.min_person_height_ratio,
                min_wrist_spread_ratio=self.min_wrist_spread_ratio,
                shoulder_confidence_factor=self.shoulder_confidence_factor,
                max_arm_asymmetry_ratio=self.max_arm_asymmetry_ratio,
                min_wrist_height_ratio=self.min_wrist_height_ratio,
                open_bent_height_ratio=self.open_bent_height_ratio,
                open_bent_spread_ratio=self.open_bent_spread_ratio,
                open_high_spread_ratio=self.open_high_spread_ratio,
            )
            for person in keypoint_sets
        ]
        # The same pose judged leniently: keypoints at 40% of the usual
        # confidence, arms at any height. It never makes a highlight; it only
        # says where a second look is worth it.
        doubtful = [
            assessment.raised or assessment.open_arms or assess_arms_up(
                person,
                self.keypoint_confidence * DOUBT_CONFIDENCE_FACTOR,
                frame_size=(frame_width, frame_height),
                roi=self.roi,
                min_person_height_ratio=self.min_person_height_ratio * 0.66,
                min_wrist_spread_ratio=self.min_wrist_spread_ratio,
                shoulder_confidence_factor=self.shoulder_confidence_factor,
                max_arm_asymmetry_ratio=DOUBT_ASYMMETRY_RATIO,
            ).raised
            for person, assessment in zip(keypoint_sets, assessments)
        ]
        persons = tuple(
            PosePerson(
                raised=assessment.raised,
                confidence=assessment.confidence,
                inside_roi=assessment.inside_roi,
                body_height_ratio=assessment.body_height_ratio,
                left_wrist=assessment.left_wrist,
                right_wrist=assessment.right_wrist,
                local_motion_score=local_patch_motion(
                    frame,
                    reference_frame,
                    assessment.left_wrist,
                    assessment.right_wrist,
                    assessment.body_height_ratio,
                ),
                center=assessment.center,
                open_arms=assessment.open_arms,
                maybe_raised=maybe,
                keypoints=_normalized(keypoints, frame_width, frame_height),
            )
            for assessment, maybe, keypoints in zip(assessments, doubtful, keypoint_sets)
            if assessment.center is not None
        )
        raised = [assessment for assessment in assessments if assessment.raised]
        best = max(raised, key=lambda item: item.confidence, default=None)
        return PoseFrame(
            bool(best),
            best.confidence if best else 0.0,
            len(people),
            tracked_people=len(persons),
            inference_ms=inference_ms,
            persons=persons,
        )


def _normalized(keypoints: object, width: int, height: int) -> tuple[tuple[float, float, float], ...] | None:
    try:
        return tuple(
            (float(point[0]) / max(width, 1), float(point[1]) / max(height, 1), float(point[2]) if len(point) > 2 else 1.0)
            for point in keypoints  # type: ignore[union-attr]
        )
    except (TypeError, ValueError, IndexError):
        return None


def local_patch_motion(
    frame: object,
    reference_frame: object | None,
    left_wrist: tuple[float, float] | None,
    right_wrist: tuple[float, float] | None,
    body_height_ratio: float = 0.0,
) -> float:
    """Measure real image change around both predicted wrists over about one second.

    The patch scales with the person: a fixed patch was larger than a whole
    far player, which diluted their arm movement below any usable threshold.
    """
    if reference_frame is None or left_wrist is None or right_wrist is None:
        return 0.0
    try:
        import numpy as np

        height, width = frame.shape[:2]
        if body_height_ratio > 0:
            radius = max(3, min(min(height, width) // 24, round(body_height_ratio * height * 0.12)))
        else:
            radius = max(6, min(height, width) // 32)
        scores: list[float] = []
        for normalized_x, normalized_y in (left_wrist, right_wrist):
            x = int(normalized_x * width)
            y = int(normalized_y * height)
            left, right = max(0, x - radius), min(width, x + radius + 1)
            top, bottom = max(0, y - radius), min(height, y + radius + 1)
            if right <= left or bottom <= top:
                return 0.0
            current_patch = frame[top:bottom, left:right].astype(np.int16)
            previous_patch = reference_frame[top:bottom, left:right].astype(np.int16)
            scores.append(float(np.mean(np.abs(current_patch - previous_patch))) / 255.0)
        return min(scores, default=0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _contiguous(image: object) -> object:
    try:
        import numpy as np

        return np.ascontiguousarray(image)
    except ImportError:  # pragma: no cover - numpy ships with the vision extra
        return image
