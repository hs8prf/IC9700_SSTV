import asyncio
from collections import deque
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager, suppress
import json
import logging
import threading
import time
import wave


RADIO_MODES = ("USB", "LSB", "FM", "AM", "CW", "CW-R", "RTTY", "RTTY-R", "DV")
SSTV_TX_MODES = ("USB", "LSB", "FM")
MOD_INPUTS = ("MIC", "ACC", "MIC + ACC", "USB", "MIC + USB", "LAN")
LOG = logging.getLogger(__name__)
MONITOR_LEASE = 15
SCOPE_RETRY = 10


class RadioError(Exception):
    pass


@asynccontextmanager
async def connection(path):
    from rigplane import AudioCodec, LanBackendConfig, create_radio

    settings = path if isinstance(path, dict) else json.loads(path.read_text())
    config = LanBackendConfig(**settings, model="IC-9700", radio_addr=0xA2,
                              audio_codec=AudioCodec.PCM_1CH_16BIT, audio_sample_rate=48000)
    async with create_radio(config) as radio:
        yield radio


async def read_radio(radio):
    frequency = await radio.get_freq()
    mode, _ = await radio.get_mode()
    return {"frequency": frequency, "mode": mode.replace("_", "-")}


async def optional_read(method, *args, **kwargs):
    from rigplane.core.exceptions import RigplaneError

    try:
        return await asyncio.wait_for(method(*args, **kwargs), timeout=.65)
    except (RigplaneError, OSError, TimeoutError, ValueError):
        return None


async def read_details(radio):
    _, filter_number = await optional_read(radio.get_mode) or (None, None)
    sub = await optional_read(radio.get_mode, 1)
    return {
        "filter": filter_number, "sub_frequency": await optional_read(radio.get_freq, 1),
        "sub_mode": sub[0].replace("_", "-") if sub else None, "sub_filter": sub[1] if sub else None,
        "split": await optional_read(radio.get_split, strict=True), "data": await optional_read(radio.get_data_mode),
        "rf_power": await optional_read(radio.get_rf_power), "rf_gain": await optional_read(radio.get_rf_gain),
        "af_gain": await optional_read(radio.get_af_level), "squelch": await optional_read(radio.get_squelch),
        "step": await optional_read(radio.get_tuning_step), "preamp": await optional_read(radio.get_preamp, strict=True),
        "attenuator": await optional_read(radio.get_attenuator, strict=True), "vox": await optional_read(radio.get_vox),
        "rit": await optional_read(radio.get_rit_status), "rit_offset": await optional_read(radio.get_rit_frequency),
        "data_off_input": await optional_read(radio.get_data_off_mod_input),
        "data_input": await optional_read(radio.get_data1_mod_input),
    }


async def read_full_status(radio):
    reading = await read_radio(radio)
    reading["details"] = await read_details(radio)
    return reading


def rated_power_watts(frequency):
    if frequency is None:
        return None
    for lower_mhz, upper_mhz, watts in ((144, 148, 100), (430, 450, 75), (1240, 1300, 10)):
        if lower_mhz * 1_000_000 <= frequency <= upper_mhz * 1_000_000:
            return watts
    return None


def meter_scale(raw, points):
    if raw is None:
        return None
    for (left, low), (right, high) in zip(points, points[1:]):
        if raw <= right:
            return round(low + (high - low) * max(0, raw - left) / (right - left), 2)
    return points[-1][1]


async def read_meters(radio, tx_frequency=None):
    ptt = await optional_read(radio.read_transmit_state)
    tx = ptt.value if ptt else None
    vd = await optional_read(radio.get_vd_meter)
    current = await optional_read(radio.get_id_meter)
    raw_power = await optional_read(radio.get_power_meter) if tx else None
    swr = await optional_read(radio.get_swr_meter) if tx else None
    if tx and tx_frequency is None and await optional_read(radio.get_split, strict=True) is False:
        tx_frequency = await optional_read(radio.get_freq, bypass_cache=True)
    max_watts = rated_power_watts(tx_frequency)
    power = meter_scale(raw_power, ((0, 0), (143, 50), (213, 100)))
    return {
        "tx": tx, "power": power, "power_max_watts": max_watts,
        "power_watts": round(max_watts * power / 100, 1) if max_watts is not None and power is not None else None,
        "swr": meter_scale(swr, ((0, 1), (48, 1.5), (80, 2), (120, 3))), "swr_over": swr is not None and swr > 120,
        "voltage": meter_scale(vd, ((0, 0), (13, 10), (241, 16), (255, 16.37))),
        "current": meter_scale(current, ((0, 0), (121, 10), (241, 20), (255, 21.17))),
        "signal": await optional_read(radio.get_s_meter) if tx is False else None,
        "alc": await optional_read(radio.get_alc_meter) if tx else None,
        "comp": await optional_read(radio.get_comp_meter) if tx else None,
    }


class MeterMonitor:
    def __init__(self, receiver):
        self.lock = threading.Lock()
        self.link = threading.Lock()
        self.paused = threading.Event()
        self.thread = None
        self.path = None
        self.until = 0
        self.sample = None
        self.rx_confirmed_at = None
        self.audio_until = 0
        self.audio_sequence = 0
        self.audio_frames = deque(maxlen=128)
        self.audio_packet_size = 0
        self.receiver = receiver
        self.scope_until = 0
        self.scope_frames = {}
        self.session_path = None
        self.pending_read = None
        self.scope_retry_at = 0
        self.closed = False

    def subscribe(self, path, *, audio=False, scope=False):
        with self.lock:
            if self.closed:
                return
            now = time.monotonic()
            self.path, self.until = path, now + MONITOR_LEASE
            if audio:
                self.audio_until = now + 5
            if scope:
                self.scope_until = now + 12
            if not self.thread or not self.thread.is_alive():
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    def close(self):
        with self.lock:
            self.closed = True
            self.until = 0
            thread = self.thread
        if thread:
            thread.join(timeout=3)

    def unsubscribe(self):
        with self.lock:
            self.until = self.audio_until = self.scope_until = 0
            self.sample = None
            self.rx_confirmed_at = None
            self.audio_frames.clear()
            self.scope_frames.clear()

    def publish_scope(self, frame):
        with self.lock:
            self.scope_frames[frame.receiver] = (time.monotonic(), frame)

    def current_scope(self):
        with self.lock:
            now = time.monotonic()
            for receiver in (0, 1):
                sample = self.scope_frames.get(receiver)
                if sample and now - sample[0] < 2:
                    return sample[1]
        return None

    def read_status(self, path):
        with self.lock:
            if (self.session_path != path or self.paused.is_set() or not self.sample or not self.sample[1]
                    or time.monotonic() - self.sample[0] >= 3 or self.pending_read is not None):
                return None
            pending = self.pending_read = Future()
        try:
            return pending.result(timeout=16)
        except TimeoutError as error:
            pending.cancel()
            raise RadioError("The current IC-9700 session did not return its status in time.") from error

    async def serve_status_read(self, radio):
        with self.lock:
            pending, self.pending_read = self.pending_read, None
        if pending is not None and pending.set_running_or_notify_cancel():
            try:
                pending.set_result(await asyncio.wait_for(read_full_status(radio), timeout=13))
            except Exception as error:
                pending.set_exception(error)

    def publish_audio(self, packet):
        data = packet.data if packet is not None else None
        with self.lock:
            if data and len(data) % 2 == 0:
                self.audio_packet_size = len(data)
                self.audio_sequence += 1
                self.audio_frames.append((self.audio_sequence, time.monotonic(), data))
            elif packet is None and self.audio_packet_size:
                data = bytes(self.audio_packet_size)
            else:
                return
            receiving = self.rx_confirmed_at is not None and time.monotonic() - self.rx_confirmed_at < 3
        if receiving:
            self.receiver.feed(data)

    def audio_since(self, after):
        with self.lock:
            if after > self.audio_sequence:
                after = 0
            cutoff = time.monotonic() - (.45 if after else .20)
            return self.audio_sequence, b"".join(
                data for sequence, received, data in self.audio_frames
                if sequence > after and received >= cutoff
            )

    def publish(self, values):
        now = time.monotonic()
        with self.lock:
            self.sample = (now, values)
            if values and values.get("tx") is False:
                self.rx_confirmed_at = now
            elif not values or values.get("tx") is True:
                self.rx_confirmed_at = None
            receiving = self.rx_confirmed_at is not None and now - self.rx_confirmed_at < 3
        if not receiving:
            self.receiver.interrupt()

    def current(self):
        with self.lock:
            return self.sample[1] if self.sample and time.monotonic() - self.sample[0] < 3 else None

    @contextmanager
    def exclusive(self):
        self.paused.set()
        self.receiver.interrupt()
        try:
            with self.link:
                with self.lock:
                    self.sample = None
                    self.rx_confirmed_at = None
                    self.audio_frames.clear()
                    self.scope_frames.clear()
                yield
        finally:
            self.paused.clear()

    def run(self):
        retry_delay = .5
        while True:
            with self.lock:
                if self.closed or (time.monotonic() >= self.until and not self.receiver.active()):
                    self.thread = None
                    return
            if self.paused.is_set():
                time.sleep(.15)
                continue
            with self.link:
                try:
                    if not self.paused.is_set():
                        asyncio.run(self.poll())
                    retry_delay = .5
                except Exception as error:
                    LOG.warning("IC-9700 monitoring session ended: %s", type(error).__name__)
                    self.publish(None)
                    retry_delay = min(retry_delay * 2, 8)
            time.sleep(retry_delay)

    async def poll(self):
        from rigplane.core.exceptions import RigplaneError

        path = self.path
        async with connection(path) as radio:
            receiving = False
            scope_started = None
            next_audio_attempt = next_meter = 0
            unready_since = None
            was_ready = False
            with self.lock:
                self.session_path = path
            try:
                while not self.closed and not self.paused.is_set() and self.path == path and (
                    time.monotonic() < self.until or self.receiver.active()
                ):
                    now = time.monotonic()
                    if not radio.radio_ready:
                        if unready_since is None:
                            unready_since = now
                            self.publish(None)
                        elif was_ready and now - unready_since >= 45:
                            self.scope_retry_at = now + SCOPE_RETRY if scope_started is not None else self.scope_retry_at
                            raise RadioError("The radio did not recover its CI-V session.")
                        await asyncio.sleep(.25)
                        continue
                    was_ready = True
                    unready_since = None
                    await self.serve_status_read(radio)
                    wants_audio = now < self.audio_until or self.receiver.active()
                    if wants_audio and not receiving and now >= next_audio_attempt:
                        try:
                            await radio.start_rx(self.publish_audio)
                            receiving = True
                        except (RigplaneError, OSError, TimeoutError):
                            next_audio_attempt = time.monotonic() + 2
                    elif receiving and not wants_audio:
                        with suppress(RigplaneError, OSError, TimeoutError):
                            await radio.stop_rx()
                        receiving = False
                    wants_scope = now < self.scope_until
                    if scope_started is not None and (
                        not wants_scope or self.scope_stalled(scope_started, now)
                    ):
                        await self.release_scope(radio)
                        scope_started = None
                        if wants_scope:
                            self.scope_retry_at = time.monotonic() + SCOPE_RETRY
                    elif wants_scope and scope_started is None and now >= self.scope_retry_at:
                        radio.on_scope_data(self.publish_scope)
                        try:
                            await radio.enable_scope(policy="fast")
                            scope_started = time.monotonic()
                        except (RigplaneError, OSError, TimeoutError) as error:
                            LOG.warning("IC-9700 scope start failed: %s", type(error).__name__)
                            await self.release_scope(radio)
                            self.scope_retry_at = time.monotonic() + SCOPE_RETRY
                    if now >= next_meter:
                        self.publish(await read_meters(radio))
                        next_meter = time.monotonic() + (1.25 if scope_started is not None else .55)
                    await asyncio.sleep(.12)
            finally:
                self.receiver.interrupt()
                with self.lock:
                    self.session_path = None
                    pending, self.pending_read = self.pending_read, None
                    self.audio_frames.clear()
                    self.audio_packet_size = 0
                if pending is not None and pending.set_running_or_notify_cancel():
                    pending.set_exception(RadioError("The IC-9700 connection closed before reading status."))
                try:
                    if scope_started is not None:
                        await self.release_scope(radio)
                finally:
                    if receiving:
                        with suppress(RigplaneError, OSError, TimeoutError):
                            await radio.stop_rx()

    def scope_stalled(self, started, now):
        with self.lock:
            if self.sample and self.sample[1] and self.sample[1].get("tx") is True:
                return False
            newest = max((sample[0] for sample in self.scope_frames.values()), default=started)
        return now - newest >= 8

    async def release_scope(self, radio):
        from rigplane.core.exceptions import RigplaneError

        radio.on_scope_data(None)
        with self.lock:
            self.scope_frames.clear()
        try:
            await radio.disable_scope()
        except (RigplaneError, OSError, TimeoutError) as error:
            LOG.warning("IC-9700 scope cleanup could not complete: %s", type(error).__name__)


async def stream_meters(radio, publish, tx_frequency):
    while True:
        try:
            publish(await read_meters(radio, tx_frequency))
        except Exception:
            publish(None)
        await asyncio.sleep(.55)


async def control(path, frequency=None, mode=None, power=None, details=False, rf_level=None, squelch=None,
                  mod_input=None):
    from rigplane.core.exceptions import RadioNotReadyError

    async with connection(path) as radio:
        if power is not None:
            await radio.power_control(power)
            if not power:
                return {"frequency": None, "mode": None}
            for _ in range(24):
                if radio.radio_ready:
                    break
                await asyncio.sleep(.25)
        if frequency is not None:
            await radio.set_freq(frequency)
            await radio.set_mode(mode)
        if rf_level is not None or mod_input is not None:
            reading = await radio.read_transmit_state()
            if reading.value is not False:
                setting = "MOD Input" if mod_input is not None else "RF power"
                raise RadioError(f"Wait for the radio to return to RX before setting {setting}.")
        if rf_level is not None:
            await radio.set_rf_power(rf_level)
        if mod_input is not None:
            profile, source = mod_input
            setter, getter, field = (
                (radio.set_data_off_mod_input, radio.get_data_off_mod_input, "data_off_input")
                if profile == "off" else (radio.set_data1_mod_input, radio.get_data1_mod_input, "data_input")
            )
            await setter(source)
        if squelch is not None:
            await radio.set_squelch(squelch)
        try:
            reading = await read_radio(radio)
            if mode is not None and reading["mode"] != mode:
                raise RadioError(f"The radio reported {reading['mode']} after selecting {mode}.")
            if details:
                reading["details"] = await read_details(radio)
            if mod_input is not None:
                radio_details = reading.setdefault("details", {})
                observed = radio_details.get(field)
                for _ in range(2):
                    if observed == source:
                        break
                    observed = await optional_read(getter)
                if observed != source:
                    raise RadioError("The radio did not confirm the selected MOD Input.")
                radio_details[field] = observed
            return reading
        except RadioNotReadyError:
            if frequency is not None or mod_input is not None:
                raise
            return {"frequency": None, "mode": None}


async def manual_ptt(path, active, on_key, expected, publish):
    async with connection(path) as radio:
        expected = {key: expected[key] for key in ("frequency", "mode")}
        if await read_radio(radio) != expected or await radio.get_split(strict=True):
            raise RadioError("Check the frequency and mode, then turn off Split before pressing PTT.")
        reading = await radio.read_transmit_state()
        if reading.value is not False:
            raise RadioError("PTT is available once the radio confirms RX.")
        if not active():
            return
        on_key()
        meter_task = None
        try:
            await radio.set_ptt(True)
            meter_task = asyncio.create_task(stream_meters(radio, publish, expected["frequency"]))
            while active():
                await asyncio.sleep(.06)
        finally:
            if meter_task:
                meter_task.cancel()
            try:
                for _ in range(2):
                    await radio.set_ptt(False)
                    await asyncio.sleep(.07)
            except Exception as exc:
                raise RadioError("PTT release over LAN failed. Check TX on the radio immediately.") from exc
            finally:
                if meter_task:
                    with suppress(asyncio.CancelledError):
                        await meter_task


async def transmit(path, wav_file, cancelled, on_play, expected, publish=None):
    with wave.open(str(wav_file), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 48000):
            raise RadioError("Use a mono 48 kHz PCM WAV file.")
        async with connection(path) as radio:
            expected = {key: expected[key] for key in ("frequency", "mode")}
            if await read_radio(radio) != expected or await radio.get_split(strict=True):
                raise RadioError("Check the frequency and mode, then turn off Split before sending SSTV.")
            input_source = await (radio.get_data1_mod_input() if await radio.get_data_mode() else radio.get_data_off_mod_input())
            if input_source != 5:
                raise RadioError("Set MOD Input for the active profile to LAN before sending SSTV.")
            await radio.start_audio_tx_pcm(sample_rate=48000, channels=1, frame_ms=10)
            try:
                if cancelled.is_set():
                    return
                tx_state = await radio.read_transmit_state()
                if tx_state.value is not False:
                    raise RadioError("Wait for the IC-9700 to return to RX before sending SSTV.")
                if cancelled.is_set():
                    return
                on_play(audio.getnframes() / 48000)
                meter_task = None
                try:
                    await radio.set_ptt(True)
                    await asyncio.sleep(.35)
                    if publish:
                        meter_task = asyncio.create_task(stream_meters(radio, publish, expected["frequency"]))
                    clock = asyncio.get_running_loop().time
                    deadline = clock()
                    while not cancelled.is_set() and (frame := audio.readframes(480)):
                        await radio.push_audio_tx_pcm(frame.ljust(960, b"\0"))
                        deadline += .01
                        remaining = deadline - clock()
                        if remaining < -.15:
                            raise RadioError("LAN audio was interrupted. Transmission stopped.")
                        await asyncio.sleep(max(0, remaining))
                    if not cancelled.is_set():
                        await asyncio.sleep(.25)
                finally:
                    if meter_task:
                        meter_task.cancel()
                    try:
                        for _ in range(2):
                            await radio.set_ptt(False)
                            await asyncio.sleep(.07)
                    except Exception as exc:
                        raise RadioError("PTT release over LAN failed. Check TX on the radio immediately.") from exc
                    finally:
                        if meter_task:
                            with suppress(asyncio.CancelledError):
                                await meter_task
            finally:
                await radio.stop_audio_tx_pcm()
