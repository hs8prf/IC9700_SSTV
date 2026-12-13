"""Streaming decoder for the station's analog SSTV modes."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from io import BytesIO
import os
from pathlib import Path
from queue import Full, Queue
import re
import secrets
from tempfile import NamedTemporaryFile
import threading
import time

import numpy as np
from PIL import Image

from encode import MODES, RATE


def samples(milliseconds):
    return round(milliseconds * RATE / 1000)


@dataclass(frozen=True)
class ImageMode:
    name: str
    width: int
    height: int
    family: str
    sync: float
    scan: float
    porch: float

    @property
    def period(self):
        if self.family == "robot":
            return 150
        if self.family == "pd":
            return self.sync + self.porch + 4 * self.scan
        gaps = 4 if self.family == "martin" else 3
        return self.sync + gaps * self.porch + 3 * self.scan

    @property
    def sync_offset(self):
        return 2 * (self.porch + self.scan) if self.family == "scottie" else 0


def image_modes():
    modes = {}
    for key, (encoder, name, _) in MODES.items():
        family = "pd" if key.startswith("PD") else {
            "Robot36": "robot", "MartinM1": "martin", "ScottieS1": "scottie",
        }[key]
        scan = encoder.PIXEL * encoder.WIDTH if family == "pd" else (
            encoder.Y_SCAN if family == "robot" else encoder.SCAN
        )
        porch = encoder.PORCH if family in {"pd", "robot"} else encoder.INTER_CH_GAP
        modes[encoder.VIS_CODE] = ImageMode(name, encoder.WIDTH, encoder.HEIGHT, family, encoder.SYNC, scan, porch)
    return modes


VIS_MODES = image_modes()
ARCHIVE_MODES = {mode.name.replace(" ", ""): mode for mode in VIS_MODES.values()}
ARCHIVE_TIME = "%Y%m%dT%H%M%S%fZ"
ARCHIVE_NAME = re.compile(r"([0-9]{8}T[0-9]{12}Z)_([A-Za-z0-9]+)_([0-9a-f]{24})\.png")
DEMOD_BLOCK = samples(100)
DEMOD_OVERLAP = samples(10)
DEMOD_SIZE = DEMOD_BLOCK + 2 * DEMOD_OVERLAP
DEMOD_FREQUENCIES = np.fft.fftfreq(DEMOD_SIZE, 1 / RATE)
DEMOD_FILTER = 2 * np.clip((DEMOD_FREQUENCIES - 650) / 200, 0, 1) * np.clip(
    (3500 - DEMOD_FREQUENCIES) / 600, 0, 1
)


def png_bytes(image, compression):
    output = BytesIO()
    image.save(output, format="PNG", compress_level=compression)
    return output.getvalue()


class Decoder:
    def __init__(self):
        self.audio = np.zeros(DEMOD_OVERLAP, dtype=np.float32)
        self.tones = np.empty(0, dtype=np.float32)
        self.mode = None
        self.rows = 0
        self.image = None
        self.offset = 0
        self.line_start = 0
        self.missed_syncs = 0

    def feed(self, pcm):
        data = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        self.audio = np.concatenate((self.audio, data))
        images = []
        while len(self.audio) >= DEMOD_SIZE:
            analytic = np.fft.ifft(np.fft.fft(self.audio[:DEMOD_SIZE]) * DEMOD_FILTER)
            start = DEMOD_OVERLAP
            end = start + DEMOD_BLOCK
            frequency = np.angle(analytic[start + 1:end + 1] * analytic[start:end].conj()) * (RATE / (2 * np.pi))
            frequency[np.abs(analytic[start:end]) < 24] = 0
            self.tones = np.concatenate((self.tones, frequency.astype(np.float32)))
            self.audio = self.audio[DEMOD_BLOCK:]
            images.extend(self.scan())
        return images

    def find_header(self):
        step = samples(5)
        bins = np.median(self.tones[:len(self.tones) // step * step].reshape(-1, step), axis=1)
        if len(bins) < 90:
            return None
        # A start bit follows a sustained 1900 Hz leader, then seven VIS bits,
        # even parity and the 1200 Hz stop bit.
        for start in np.flatnonzero((bins[:-1] > 1680) & (bins[1:] < 1440)) + 1:
            if start < 26 or start + 60 > len(bins):
                continue
            leader = bins[start - 26:start - 3]
            offset = float(np.median(leader)) - 1900
            if abs(offset) > 125 or np.count_nonzero(np.abs(leader - 1900 - offset) < 55) < len(leader) - 2:
                continue
            tones = np.array([np.median(bins[start + bit * 6 + 1:start + bit * 6 + 5]) for bit in range(10)])
            tones -= offset
            if abs(tones[0] - 1200) > 55 or abs(tones[9] - 1200) > 55:
                continue
            bits = tones[1:9] < 1200
            if np.any(np.abs(tones[1:9] - np.where(bits, 1100, 1300)) > 55) or sum(bits) % 2:
                continue
            vis = sum(int(bit) << index for index, bit in enumerate(bits[:7]))
            if vis in VIS_MODES:
                # Match the actual falling edge, rather than quantizing the image start to a VIS bin.
                edge = start * step
                around = self.tones[edge - 2 * step:edge + step]
                candidates = np.flatnonzero((around[:-1] > 1500 + offset) & (around[1:] <= 1500 + offset))
                if candidates.size:
                    edge = edge - 2 * step + int(candidates[-1]) + 1
                return VIS_MODES[vis], edge + samples(300), offset
        return None

    def sync_near(self, target, radius, duration):
        lower = max(0, target - radius)
        upper = target + radius + samples(duration)
        chunk = self.tones[lower:upper]
        flags = np.abs(chunk - self.offset - 1200) < 95
        # Smooth small gaps in the tone before looking for complete pulses.
        count = np.convolve(flags, np.ones(17, dtype=np.int16), mode="same")
        edges = np.flatnonzero(np.diff(count >= 9, prepend=False, append=False))
        proposals = [lower + end - samples(duration) for begin, end in zip(edges[::2], edges[1::2])
                     if end - begin >= samples(duration * .65) and end < len(chunk)]
        proposals = [value for value in proposals if abs(value - target) <= radius]
        return min(proposals, key=lambda value: abs(value - target), default=None)

    def align_line(self):
        mode = self.mode
        target = round(self.line_start) + samples(mode.sync_offset)
        actual = self.sync_near(target, samples(16 if self.rows == 0 else 5), mode.sync)
        if actual is not None:
            self.missed_syncs = 0
            return actual - samples(mode.sync_offset)
        self.missed_syncs += 1
        return self.line_start

    def check_scottie_timing(self):
        mode = self.mode
        first = self.sync_near(round(self.line_start) + samples(mode.sync_offset), samples(16), mode.sync)
        if first is None:
            return
        # Some encoders count the inter-channel gap inside Scottie's scan time.
        midpoint = samples(mode.period + 1.5 * mode.porch)
        second = self.sync_near(first + midpoint, samples(7), mode.sync)
        if second is not None and second - first > midpoint:
            self.mode = replace(mode, scan=mode.scan + mode.porch)
        self.line_start = first - samples(self.mode.sync_offset)

    def component(self, start_ms, duration):
        step = duration * RATE / (1000 * self.mode.width)
        position = self.line_start + start_ms * RATE / 1000 + (np.arange(self.mode.width) + .5) * step
        lower = np.clip(position.astype(np.int32), 0, len(self.tones) - 2)
        fraction = np.clip(position - lower, 0, 1)
        frequency = self.tones[lower] * (1 - fraction) + self.tones[lower + 1] * fraction
        return np.clip(np.rint((frequency - self.offset - 1500) * 255 / 800), 0, 255)

    def decode_line(self):
        mode = self.mode
        row = self.rows
        if mode.family == "robot":
            self.image[row, :, 0] = self.component(12, 88)
            chroma = self.component(106, 44)
            if row % 2:
                self.image[row - 1:row + 1, :, 1] = chroma
            else:
                self.image[row:row + 2, :, 2] = chroma
        elif mode.family == "pd":
            start = mode.sync + mode.porch
            self.image[row, :, 0] = self.component(start, mode.scan)
            self.image[row:row + 2, :, 2] = self.component(start + mode.scan, mode.scan)
            self.image[row:row + 2, :, 1] = self.component(start + 2 * mode.scan, mode.scan)
            self.image[row + 1, :, 0] = self.component(start + 3 * mode.scan, mode.scan)
        else:
            start = mode.porch + (mode.sync if mode.family == "martin" else 0)
            stride = mode.scan + mode.porch
            self.image[row, :, 1] = self.component(start, mode.scan)
            self.image[row, :, 2] = self.component(start + stride, mode.scan)
            red = start + 2 * stride + (mode.sync if mode.family == "scottie" else 0)
            self.image[row, :, 0] = self.component(red, mode.scan)

    def snapshot(self):
        mode = self.mode
        colorspace = "YCbCr" if mode.family in {"pd", "robot"} else "RGB"
        return Image.frombytes(colorspace, (mode.width, mode.height), self.image.tobytes()).convert("RGB")

    def scan(self):
        if self.mode is None:
            header = self.find_header()
            if header is None:
                self.tones = self.tones[-RATE:]
                return []
            self.mode, self.line_start, self.offset = header
            self.rows = self.missed_syncs = 0
            self.image = np.full((self.mode.height, self.mode.width, 3), 128, dtype=np.uint8)
        mode = self.mode
        if mode.family == "scottie" and self.rows == 0:
            needed = self.line_start + samples(mode.sync_offset + mode.period + mode.sync + 32)
            if len(self.tones) < needed:
                return []
            self.check_scottie_timing()
            mode = self.mode
        images = []
        period = mode.period * RATE / 1000
        while self.line_start + period + samples(20 if self.rows == 0 else 6) <= len(self.tones):
            self.line_start = self.align_line()
            if self.missed_syncs >= 8:
                self.mode = None
                break
            self.decode_line()
            self.rows += 2 if mode.family == "pd" else 1
            self.line_start += period
            if self.rows == mode.height:
                images.append((mode.name, self.snapshot()))
                self.mode = None
                break
        keep = max(0, int(self.line_start) - samples(30))
        self.tones = self.tones[keep:]
        self.line_start -= keep
        return images


class Receiver:
    def __init__(self, directory=None):
        self.lock = threading.Lock()
        self.packets = Queue(maxsize=160)
        self.enabled = False
        self.thread = None
        self.generation = 0
        self.last_audio = 0
        self.mode = None
        self.progress = 0
        self.directory = directory
        self.storage_error = False
        self.latest = self.load_latest()
        self.live = None

    def load_latest(self):
        if self.directory is None:
            return None
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            paths = sorted(self.directory.glob("*.png"), reverse=True)
        except OSError:
            self.storage_error = True
            return None
        for path in paths:
            match = ARCHIVE_NAME.fullmatch(path.name)
            if not match or match[2] not in ARCHIVE_MODES:
                continue
            try:
                stamp = datetime.strptime(match[1], ARCHIVE_TIME).replace(tzinfo=timezone.utc)
                mode = ARCHIVE_MODES[match[2]]
                png = path.read_bytes()
                with Image.open(BytesIO(png), formats=("PNG",)) as image:
                    if image.size != (mode.width, mode.height):
                        continue
                    image.verify()
            except (OSError, ValueError, SyntaxError):
                continue
            return ({"id": match[3], "mode": mode.name, "width": mode.width, "height": mode.height,
                     "received_at": stamp.isoformat(), "filename": path.name}, png)
        return None

    def save_image(self, capture, png):
        stamp = datetime.fromisoformat(capture["received_at"]).strftime(ARCHIVE_TIME)
        mode = capture["mode"].replace(" ", "")
        name = f"{stamp}_{mode}_{capture['id']}.png"
        pending = None
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=self.directory, prefix=".receiving-", delete=False) as output:
                pending = Path(output.name)
                output.write(png)
                output.flush()
                os.fsync(output.fileno())
            pending.replace(self.directory / name)
        finally:
            if pending:
                pending.unlink(missing_ok=True)
        capture["filename"] = name

    def set_enabled(self, enabled):
        with self.lock:
            if self.enabled != enabled:
                self.enabled = enabled
                self.reset_capture()
            if enabled and self.thread is None:
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    def active(self):
        with self.lock:
            return self.enabled

    def reset_capture(self):
        self.generation += 1
        self.last_audio = self.progress = 0
        self.mode = None
        self.live = None

    def interrupt(self):
        with self.lock:
            if self.enabled and self.last_audio:
                self.reset_capture()

    def feed(self, pcm):
        with self.lock:
            if not self.enabled:
                return
            now = time.monotonic()
            if self.last_audio and now - self.last_audio > .45:
                self.reset_capture()
            self.last_audio = now
            try:
                self.packets.put_nowait((self.generation, pcm))
            except Full:
                self.reset_capture()

    def status(self):
        with self.lock:
            audio = self.enabled and time.monotonic() - self.last_audio < 2
            return {"enabled": self.enabled, "audio": audio, "mode": self.mode, "progress": self.progress,
                    "image": self.latest[0] if self.latest else None,
                    "preview": self.live[0] if audio and self.live else None,
                    "storage_error": self.storage_error}

    def image(self, identifier):
        with self.lock:
            if self.latest and self.latest[0]["id"] == identifier:
                capture, png = self.latest
                return png, capture.get("filename", f"sstv-received-{identifier}.png")
        if self.directory is not None and re.fullmatch(r"[0-9a-f]{24}", identifier):
            for path in self.directory.glob(f"*_{identifier}.png"):
                if ARCHIVE_NAME.fullmatch(path.name):
                    try:
                        return path.read_bytes(), path.name
                    except OSError:
                        return None
        return None

    def preview(self, identifier):
        with self.lock:
            if self.live and self.live[0]["id"] == identifier and time.monotonic() - self.last_audio < 2:
                return self.live[1]
        return None

    def run(self):
        previous = None
        while True:
            generation, pcm = self.packets.get()
            with self.lock:
                if generation != self.generation:
                    continue
            if generation != previous:
                decoder = Decoder()
                previous = generation
                preview_image = None
            try:
                images = decoder.feed(pcm)
                captures = []
                for mode, image in images:
                    capture = {"id": secrets.token_hex(12), "mode": mode, "width": image.width, "height": image.height,
                               "received_at": datetime.now(timezone.utc).isoformat()}
                    captures.append((capture, png_bytes(image, 3)))
                live_frame = None
                if decoder.mode:
                    if preview_image is not decoder.image:
                        preview_image = decoder.image
                        preview_id, preview_rows, preview_at = secrets.token_hex(12), -1, 0
                    now = time.monotonic()
                    if decoder.rows != preview_rows and now >= preview_at:
                        snapshot = decoder.snapshot()
                        snapshot.thumbnail((640, 496))
                        live_frame = ({
                            "id": preview_id, "revision": decoder.rows, "mode": decoder.mode.name,
                            "width": decoder.mode.width, "height": decoder.mode.height,
                        }, png_bytes(snapshot, 1))
                        preview_rows, preview_at = decoder.rows, now + .45
            except (ValueError, OSError, FloatingPointError):
                self.interrupt()
                continue
            with self.lock:
                if generation == self.generation:
                    self.mode = decoder.mode.name if decoder.mode else None
                    self.progress = int(decoder.rows * 100 / decoder.mode.height) if decoder.mode else 0
                    for capture, png in captures:
                        if self.directory is not None:
                            try:
                                self.save_image(capture, png)
                                self.storage_error = False
                            except OSError as error:
                                print(f"SSTV PNG archive write failed: {error}", flush=True)
                                self.storage_error = True
                        self.latest = capture, png
                    if live_frame or not decoder.mode or captures:
                        self.live = live_frame
