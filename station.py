import asyncio
from dataclasses import dataclass
from datetime import datetime, time as clock_time, timedelta, timezone
from io import BytesIO
import hmac
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from urllib.parse import quote, urlsplit
import wave

from flask import Flask, abort, jsonify, render_template, request, send_file
from PIL import Image
import serial
import ic9700
import sstv_rx
from waitress import serve

from encode import MODES, RATE, prepare_image


ROOT = Path(__file__).resolve().parent
CAMERA_PATH = re.compile(r"(.*/streaming/channels/)([1-8])(0[12])(/.*)?", re.IGNORECASE)
USB_TTY = re.compile(r"tty(?:USB|ACM)[0-9]+")
THAILAND = timezone(timedelta(hours=7))
PI_THERMAL_SENSOR = Path("/sys/class/thermal/thermal_zone0/temp")
# Schedule results from installations that used the previous Thai dashboard.
LEGACY_SCHEDULE_RESULTS = {
    "ข้ามรอบส่ง: ": "Transmission skipped. ",
    "ยกเลิกตารางส่งแล้ว": "Transmission schedule canceled.",
    "เลยเวลาส่งของรอบนี้": "The scheduled time has passed.",
    "สถานีกำลังทำงานอยู่": "The station is busy.",
    "เริ่มงานส่งตามเวลาแล้ว": "Scheduled transmission started.",
    "ยังไม่ได้เปิดใช้งาน PTT ในการตั้งค่าของ Raspberry Pi": "PTT is disabled in the Raspberry Pi configuration.",
    "เลือกพอร์ต COM เพื่อใช้ PTT ของวิทยุ": "Select a COM port for radio PTT.",
    "ไม่พบสาย USB-to-RS232 ที่ตั้งค่าไว้": "The configured USB-to-RS232 adapter was not detected.",
    "บริการ SSTV ยังไม่มีสิทธิ์เข้าถึงพอร์ต PTT": "The SSTV service cannot access the PTT port.",
    "รอตั้งค่า USB sound card บน Raspberry Pi": "Configure the USB sound card on the Raspberry Pi.",
    "NVR ต้องการบัญชีที่มีสิทธิ์ดูภาพช่องนี้": "The NVR requires an account with access to this camera.",
    " (หมดเวลารอ)": " (timed out)",
    "จับภาพไม่ได้ ตรวจ URL, ช่อง, บัญชี และการเชื่อมต่อ NVR": "Capture failed. Check the NVR URL, channel, credentials and connection.",
    "เปิดเสียงผ่าน USB sound card ไม่สำเร็จ": "Could not play audio through the USB sound card.",
    "ควบคุม PTT ไม่สำเร็จ ตรวจสาย USB-to-RS232 และสิทธิ์เข้าถึงพอร์ต": "PTT control failed. Check the USB-to-RS232 adapter and port permissions.",
    "ปล่อย PTT ผ่านพอร์ตไม่ได้ ตรวจสถานะ TX ที่วิทยุทันที": "Serial PTT release failed. Check TX on the radio immediately.",
    "แปลงภาพเป็น WAV ไม่สำเร็จ": "Could not encode the image as a WAV file.",
    "เล่นเสียง SSTV ครบแล้วและปล่อย PTT แล้ว": "SSTV playback finished and PTT released.",
    "หยุดงานแล้ว": "Job stopped.",
    "งานไม่สำเร็จ ตรวจสถานะกล้องหรืออุปกรณ์บน Raspberry Pi": "Job failed. Check the camera and Raspberry Pi hardware.",
}


@dataclass(frozen=True)
class Settings:
    camera_url: str = ""
    camera_host: str = "203.150.33.194"
    audio_device: str = ""
    ptt_port: str = ""
    ptt_line: str = "off"
    ptt_active_high: bool = True
    ptt_lead_ms: int = 400
    ptt_tail_ms: int = 200
    callsign: str = ""
    grid_locator: str = ""
    station_location: str = ""

    @property
    def image_labels(self):
        return self.grid_locator, self.station_location

    def __post_init__(self):
        if self.camera_url:
            url = urlsplit(self.camera_url)
            if url.scheme not in {"rtsp", "http", "https"} or not url.hostname:
                raise ValueError("camera_url must be a complete RTSP or HTTP(S) URL")
        if self.ptt_line not in {"off", "rts", "dtr"}:
            raise ValueError("ptt_line must be off, rts or dtr")
        if self.ptt_port and not self.ptt_port.startswith("/dev/"):
            raise ValueError("ptt_port must be under /dev/")
        if type(self.ptt_active_high) is not bool:
            raise ValueError("ptt_active_high must be a Boolean")
        for delay in (self.ptt_lead_ms, self.ptt_tail_ms):
            if type(delay) is not int or not 0 <= delay <= 2000:
                raise ValueError("PTT delays must be between 0 and 2000 ms")
        if not re.fullmatch(r"[A-Za-z0-9/\-]{0,20}", self.callsign):
            raise ValueError("callsign may contain up to 20 letters, digits, slashes or hyphens")
        if any(not isinstance(text, str) or "\n" in text or "\r" in text for text in self.image_labels):
            raise ValueError("grid_locator and station_location must be single lines of text")


class StationError(Exception):
    pass


class Cancelled(Exception):
    pass


def usb_serial_ports():
    devices = {}
    dev = Path("/dev")
    for directory in (dev / "serial/by-id", dev / "serial/by-path", dev):
        try:
            ports = sorted(directory.iterdir())
        except OSError:
            continue
        for port in ports:
            if directory == dev and not USB_TTY.fullmatch(port.name):
                continue
            try:
                target = port.resolve(strict=True)
                if target.parent == dev and USB_TTY.fullmatch(target.name) and target.is_char_device():
                    label = target.name if port == target else f"{target.name} · {port.name}"
                    devices.setdefault(target, {"path": str(port), "label": label})
            except (OSError, RuntimeError):
                continue
    return list(devices.values())


def save_json(destination, data):
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                         delete=False) as file:
            path = Path(file.name)
            json.dump(data, file)
        path.replace(destination)
    finally:
        if path:
            path.unlink(missing_ok=True)


def pi_temperature():
    try:
        return round(int(PI_THERMAL_SENSOR.read_text(encoding="ascii")) / 1000, 1)
    except (OSError, ValueError):
        return None


def next_transmission(plan, anchor, now):
    if plan["kind"] == "interval":
        interval = timedelta(minutes=plan["minutes"])
        return anchor + interval * ((now - anchor) // interval + 1)
    local = now.astimezone(THAILAND)
    times = [clock_time.fromisoformat(value) for value in plan["times"]]
    for send_time in times:
        candidate = datetime.combine(local.date(), send_time, THAILAND)
        if candidate > local:
            return candidate.astimezone(timezone.utc)
    return datetime.combine(local.date() + timedelta(days=1), times[0], THAILAND).astimezone(timezone.utc)


def transmission_options(data):
    mode, level = data.get("mode"), data.get("level")
    if not isinstance(mode, str) or mode not in MODES or type(level) is not int or not 5 <= level <= 100:
        raise StationError("Invalid SSTV mode or output volume.")
    return mode, level


class Station:
    def __init__(self, settings, auth_file=None, operator_file=None, schedule_file=None, icom_file=None,
                 icom_state=None, receive_directory=None):
        self.settings = settings
        self.icom_state = icom_state
        self.icom_file = icom_state if icom_state and icom_state.is_file() else icom_file
        self.icom_reading = None
        self.sstv_receiver = sstv_rx.Receiver(receive_directory)
        self.icom_meters = ic9700.MeterMonitor(self.sstv_receiver)
        self.ptt_lease = None
        self.lock = threading.Lock()
        self.icom_subscription_lock = threading.Lock()
        self.cancel = threading.Event()
        self.scheduler_stop = threading.Event()
        self.worker = None
        self.phase = "idle"
        self.message = "Ready to capture an image."
        self.frame = None
        self.wav = None
        self.playback = None
        self.closing = False
        self.auth_file = auth_file
        self.camera_auth = None
        if auth_file and auth_file.is_file():
            self.camera_auth = json.loads(auth_file.read_bytes())
        self.operator_file = operator_file
        saved = json.loads(operator_file.read_bytes()) if operator_file and operator_file.is_file() else {}
        self.icom_disconnected = saved.get("icom_disconnected") is True
        self.ptt_port = saved.get("ptt_port", settings.ptt_port)
        self.camera_path = CAMERA_PATH.fullmatch(urlsplit(settings.camera_url).path)
        self.camera_channel = None
        if self.camera_path:
            self.camera_channel = saved.get("camera_channel") or int(self.camera_path[2])
        self.started_at = datetime.now(timezone.utc)
        self.schedule_file = schedule_file
        state = json.loads(schedule_file.read_bytes()) if schedule_file and schedule_file.is_file() else {}
        usb_result = state.get("result")
        if usb_result:
            for old, translated in LEGACY_SCHEDULE_RESULTS.items():
                usb_result = usb_result.replace(old, translated)
            if re.search(r"[\u0e00-\u0e7f]", usb_result):
                usb_result = "The previous schedule result was recorded in Thai."
        self.schedules = {
            "usb": {"plan": state.get("plan"), "result": usb_result},
            "icom": state.get("icom") or {"plan": None, "result": None},
        }

    def save_schedule(self, plan, result, output="usb"):
        if not self.schedule_file:
            raise StationError("Transmission scheduling is unavailable on this station.")
        schedules = {**self.schedules, output: {"plan": plan, "result": result}}
        try:
            save_json(self.schedule_file, {**schedules["usb"], "icom": schedules["icom"]})
        except OSError as exc:
            raise StationError("Could not save the transmission schedule.") from exc
        self.schedules = schedules

    def schedule_radio_connection(self, expected=None):
        if self.icom_disconnected or not self.icom_file:
            raise StationError("Connect to the IC-9700 before scheduling a transmission.")
        try:
            settings = json.loads(self.icom_file.read_bytes())
            host, port = settings["host"], settings.get("port", 50001)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise StationError("Could not read the saved IC-9700 connection settings.") from exc
        if expected and (host, port) != (expected["host"], expected["port"]):
            raise StationError("The saved IC-9700 connection changed. Review and save the schedule again.")
        return settings

    def set_schedule(self, data, output="usb"):
        mode, level = transmission_options(data)
        kind = data.get("kind")
        plan = {"kind": kind, "mode": mode, "level": level, "id": secrets.token_hex(8)}
        if kind == "interval":
            minutes = data.get("minutes")
            if type(minutes) is not int or minutes < 1:
                raise StationError("Enter an interval of at least one whole minute.")
            plan["minutes"] = minutes
        elif kind == "daily":
            values = data.get("times")
            if not isinstance(values, str):
                raise StationError("Enter times in 24-hour format, such as 07:00 or 18:30.")
            times = re.split(r"[,\s]+", values.strip())
            if any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", send_time, re.ASCII) for send_time in times):
                raise StationError("Enter at least one time, such as 07:00 or 18:30.")
            plan["times"] = sorted(set(times))
        else:
            raise StationError("Choose a repeat schedule.")
        with self.lock:
            if self.closing or not self.settings.camera_url:
                raise StationError("Configure the camera before scheduling a transmission.")
            if output == "icom":
                settings = self.schedule_radio_connection()
                reading = self.icom_reading or {}
                frequency, radio_mode = reading.get("frequency"), reading.get("mode")
                if not frequency or radio_mode not in ic9700.SSTV_TX_MODES:
                    raise StationError("Read the radio status in USB, LSB or FM before starting an IC-9700 schedule.")
                if (data.get("frequency"), data.get("radio_mode")) != (frequency, radio_mode):
                    raise StationError("Radio status changed. Review the frequency and mode before saving the schedule.")
                plan["radio"] = {"host": settings["host"], "port": settings.get("port", 50001),
                                 "frequency": frequency, "mode": radio_mode}
            elif reason := self.tx_unavailable():
                raise StationError(reason)
            now = datetime.now(timezone.utc)
            plan["camera_channel"] = self.camera_channel
            try:
                plan["next_at"] = next_transmission(plan, now, now).isoformat()
            except OverflowError as exc:
                raise StationError("The next transmission is outside the supported date range.") from exc
            self.save_schedule(plan, None, output)

    def cancel_schedule(self, output="usb"):
        with self.lock:
            if self.schedules[output]["plan"]:
                self.save_schedule(None, "Transmission schedule canceled.", output)

    def run_due_schedule(self, now, output="usb"):
        with self.lock:
            plan = self.schedules[output]["plan"]
            if self.closing or not plan:
                return
            due = datetime.fromisoformat(plan["next_at"])
            if now < due:
                return
            next_plan = {**plan, "next_at": next_transmission(plan, due, now).isoformat()}
            reason = None
            if due <= self.started_at or now - due > timedelta(seconds=10):
                reason = "The scheduled time has passed."
            elif self.worker:
                reason = "The station is busy."
            elif output == "usb":
                reason = self.tx_unavailable()
            else:
                try:
                    self.schedule_radio_connection(plan["radio"])
                except StationError as exc:
                    reason = str(exc)
            # Advance the schedule before starting the job so a restart cannot repeat this occurrence.
            self.save_schedule(next_plan,
                               f"Transmission skipped. {reason}" if reason else "Scheduled transmission started.", output)
            if reason:
                return
            self.frame = self.wav = None
            self.phase, self.message = "capture", "Capturing a new image for scheduled transmission."
            action = "send-icom" if output == "icom" else "send"
            self.launch(action, (None, plan["mode"], plan["level"]), scheduled=plan)

    def schedule_loop(self):
        while not self.scheduler_stop.wait(.5):
            with self.lock:
                outputs = sorted(self.schedules, key=lambda output: (self.schedules[output]["plan"] or {}).get("next_at", ""))
            failed = False
            for output in outputs:
                try:
                    self.run_due_schedule(datetime.now(timezone.utc), output)
                except (StationError, ValueError, OverflowError) as error:
                    with self.lock:
                        self.schedules[output]["result"] = str(error)
                    failed = True
            if failed and self.scheduler_stop.wait(5):
                return

    def launch(self, action, args, scheduled=None):
        self.cancel.clear()
        self.worker = threading.Thread(target=self.work, args=(action, args, scheduled), daemon=True)
        self.worker.start()

    def start_capture(self):
        self.frame = self.wav = None
        self.phase, self.message = "capture", "Capturing an image from the camera."
        self.launch("capture", ())

    def save_operator_setting(self, key, value):
        with self.lock:
            if self.worker or self.closing:
                raise StationError("Wait for the current job to finish before changing settings.")
            if not self.operator_file:
                raise StationError("Could not save settings on the Raspberry Pi.")
            port, channel = self.ptt_port, self.camera_channel
            if key == "ptt_port":
                if not isinstance(value, str) or (value and value not in {p["path"] for p in usb_serial_ports()}):
                    raise StationError("This COM port was not detected.")
                port = value
            else:
                if not self.camera_path or type(value) is not int or not 1 <= value <= 8:
                    raise StationError("Choose Hikvision camera channel 1–8.")
                channel = value
            self.save_operator_state(port, channel, self.icom_disconnected)
            channel_changed = self.camera_channel != channel
            self.ptt_port, self.camera_channel = port, channel
            if channel_changed:
                self.start_capture()
                return
            message = "COM port saved." if key == "ptt_port" else f"Camera {channel} is already selected."
            self.phase, self.message = "idle", message

    def save_operator_state(self, port, channel, icom_disconnected):
        try:
            save_json(self.operator_file, {"ptt_port": port, "camera_channel": channel,
                                           "icom_disconnected": icom_disconnected})
        except OSError as exc:
            raise StationError("Could not save settings.") from exc

    def save_camera_auth(self, data):
        username, password = data.get("username"), data.get("password")
        if any(not isinstance(value, str) or not 1 <= len(value) <= 200 for value in (username, password)):
            raise StationError("Enter the NVR username and password.")
        with self.lock:
            if self.worker or self.closing:
                raise StationError("The station is busy.")
            if not self.auth_file or not self.settings.camera_url:
                raise StationError("Configure the camera URL on the Raspberry Pi.")
            credentials = {"username": username, "password": password}
            try:
                save_json(self.auth_file, credentials)
            except OSError as exc:
                raise StationError("Could not save NVR credentials.") from exc
            self.camera_auth = credentials
            self.frame = self.wav = None
            self.phase, self.message = "idle", "NVR credentials saved. Select Capture to test them."

    def tx_unavailable(self):
        cfg = self.settings
        if cfg.ptt_line == "off":
            return "PTT is disabled in the Raspberry Pi configuration."
        if not self.ptt_port:
            return "Select a COM port for radio PTT."
        if not Path(self.ptt_port).exists():
            return "The configured USB-to-RS232 adapter was not detected."
        if not os.access(self.ptt_port, os.R_OK | os.W_OK):
            return "The SSTV service cannot access the PTT port."
        if not cfg.audio_device or not shutil.which("aplay"):
            return "Configure the USB sound card on the Raspberry Pi."
        return ""

    def status(self):
        with self.lock:
            progress = None
            if self.playback:
                start, duration = self.playback
                progress = {"elapsed": min(time.monotonic() - start, duration), "duration": duration}
            return {
                "phase": self.phase, "message": self.message, "busy": self.worker is not None,
                "frame": {"id": self.frame[0], "captured_at": self.frame[1]} if self.frame else None,
                "wav": {"id": self.wav[0], "mode": self.wav[1]} if self.wav else None,
                "progress": progress, "tx_waiting": self.tx_unavailable(),
                "camera_ready": bool(self.settings.camera_url), "camera_configurable": self.auth_file is not None,
                "camera_channel": self.camera_channel, "operator_configurable": self.operator_file is not None,
                "ptt_port": self.ptt_port, "usb_serial_ports": usb_serial_ports() if self.operator_file else [],
                "schedule_configurable": self.schedule_file is not None, "send_schedule": self.schedules["usb"]["plan"],
                "schedule_result": self.schedules["usb"]["result"], "icom_send_schedule": self.schedules["icom"]["plan"],
                "icom_schedule_result": self.schedules["icom"]["result"],
                "icom_configured": bool(self.icom_file and self.icom_file.is_file()),
                "icom_disconnected": self.icom_disconnected,
                "icom_reading": self.icom_reading,
                "icom_meters": None if self.icom_disconnected else self.icom_meters.current(),
                "icom_connectable": self.icom_state is not None,
                "sstv_rx": self.sstv_receiver.status(),
                "pi_temperature": pi_temperature(),
            }

    def start(self, action, data):
        with self.lock:
            if self.worker or self.closing:
                raise StationError("The station is busy.")
            if action == "capture":
                if not self.settings.camera_url:
                    raise StationError("Configure the camera URL.")
                self.start_capture()
                return
            if not self.frame or self.frame[0] != data.get("frame"):
                raise StationError("The preview has changed. Review the latest image before sending.")
            mode, level = transmission_options(data)
            if action == "send" and (reason := self.tx_unavailable()):
                raise StationError(reason)
            if action == "send-icom" and (not self.icom_reading or self.icom_reading["mode"] not in ic9700.SSTV_TX_MODES):
                raise StationError("Read the radio frequency and select USB, LSB or FM before sending.")
            self.wav = None
            self.phase, self.message = "encode", "Encoding the image as SSTV audio."
            self.launch(action, (self.frame[2], mode, level))

    def control_icom(self, data, tune, power=None, set_rf=False, set_squelch=False, set_mod_input=False):
        frequency, mode = None, None
        rf_level = squelch = mod_input = None
        if set_mod_input:
            profile, source = data.get("profile"), data.get("source")
            if profile not in ("off", "data") or type(source) is not int or not 0 <= source < len(ic9700.MOD_INPUTS):
                raise StationError("Choose DATA OFF or DATA and a supported audio source.")
            mod_input = profile, source
        if set_rf or set_squelch:
            percent = data.get("percent")
            if type(percent) is not int or not 0 <= percent <= 100:
                raise StationError("Enter a whole number from 0 to 100%.")
            level = round(percent * 255 / 100)
            if set_rf:
                rf_level = level
            else:
                squelch = level
        if tune:
            frequency, mode = data.get("frequency"), data.get("mode")
            if type(frequency) is not int or not 0 < frequency <= 1_400_000_000 or mode not in ic9700.RADIO_MODES:
                raise StationError("Enter the frequency in Hz and choose a radio mode.")
        with self.lock:
            if self.worker or self.closing:
                raise StationError("Wait for the current job to finish before controlling the radio.")
            if not self.icom_file or not self.icom_file.is_file() or self.icom_disconnected:
                raise StationError("Select Connect to connect to the IC-9700.")
            self.icom_reading = None
            try:
                if not (tune or set_rf or set_squelch or set_mod_input) and power is None:
                    self.icom_reading = self.icom_meters.read_status(self.icom_file)
                if self.icom_reading is None:
                    with self.icom_meters.exclusive():
                        self.icom_reading = asyncio.run(ic9700.control(self.icom_file, frequency, mode, power=power,
                                                                      details=power is not False, rf_level=rf_level,
                                                                      squelch=squelch, mod_input=mod_input))
            except ic9700.RadioError as error:
                raise StationError(str(error)) from error
            except Exception as exc:
                print(f"IC-9700 control failed: {type(exc).__name__}", file=sys.stderr, flush=True)
                raise StationError("Could not reach the IC-9700. Check the IP address, Network User credentials and LAN connection.") from exc
            self.phase, self.message = "idle", ("IC-9700 status read." if self.icom_reading["frequency"] is not None
                                                else "LAN connected. The radio is in standby or has not replied over CI-V.")
            if power is False:
                self.message = "IC-9700 standby command sent."
            elif set_rf:
                self.message = "IC-9700 RF power setting applied."
            elif set_squelch:
                self.message = "IC-9700 squelch setting applied."
            elif set_mod_input:
                profile_name = "DATA OFF" if profile == "off" else "DATA"
                self.message = f"MOD Input ({profile_name}) set to {ic9700.MOD_INPUTS[source]}."

    def ptt_command(self, action, token):
        if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise StationError("Invalid PTT session.")
        with self.lock:
            now = time.monotonic()
            if action == "release":
                if self.ptt_lease and self.ptt_lease[0] == token:
                    self.ptt_lease = None
                    self.cancel.set()
                return
            if action == "keep":
                if not self.ptt_lease or self.ptt_lease[0] != token or self.ptt_lease[1] <= now or self.cancel.is_set():
                    raise StationError("PTT has been released.")
                self.ptt_lease = (token, now + 2, True)
                return
            if self.worker or self.closing or not self.icom_file or not (self.icom_reading or {}).get("frequency"):
                raise StationError("Read radio status and wait for the station to be idle before pressing PTT.")
            self.ptt_lease = (token, now + 2, False)
            self.phase, self.message = "keying", "Preparing PTT over LAN."
            self.cancel.clear()
            self.worker = threading.Thread(target=self.run_ptt, args=(token,), daemon=True)
            self.worker.start()

    def run_ptt(self, token):
        def active(require_keep=True):
            with self.lock:
                return (not self.cancel.is_set() and self.ptt_lease is not None
                        and self.ptt_lease[0] == token and time.monotonic() < self.ptt_lease[1]
                        and (self.ptt_lease[2] or not require_keep))

        phase, message = "idle", "LAN PTT ended."
        try:
            while active(require_keep=False) and not active():
                self.cancel.wait(.05)
            if active():
                with self.icom_meters.exclusive():
                    if active():
                        asyncio.run(ic9700.manual_ptt(self.icom_file, active, lambda: self.phase_update("ptt", "PTT active."),
                                                      self.icom_reading, self.icom_meters.publish))
        except Cancelled:
            pass
        except ic9700.RadioError as error:
            phase, message = "error", str(error)
        except Exception as error:
            print(f"IC-9700 PTT failed: {type(error).__name__}", file=sys.stderr, flush=True)
            phase, message = "error", "LAN PTT failed. Check the radio status."
        finally:
            with self.lock:
                self.ptt_lease = None
                self.worker = None
                self.phase, self.message = phase, message

    def connect_icom(self, data):
        config = None
        if data:
            try:
                host = str(IPv4Address(data.get("host", "")))
            except ValueError as exc:
                raise StationError("Enter the radio’s IPv4 address, such as 192.168.1.20.") from exc
            port, username, password = data.get("port"), data.get("username"), data.get("password")
            if type(port) is not int or not 1 <= port <= 65535 or any(
                    not isinstance(value, str) or not 1 <= len(value) <= 16 or not value.isascii()
                    for value in (username, password)):
                raise StationError("Check the UDP port and the radio’s Network User credentials.")
            config = dict(host=host, port=port, username=username, password=password)
        with self.lock:
            if self.worker or self.closing or (config is not None and not self.icom_state):
                raise StationError("The station is unavailable to change the radio connection.")
            if config is None and not (self.icom_file and self.icom_file.is_file()):
                raise StationError("Enter the IP address and Network User credentials.")
            try:
                with self.icom_meters.exclusive():
                    reading = asyncio.run(ic9700.control(config if config is not None else self.icom_file, details=True))
                    if config is not None:
                        save_json(self.icom_state, config)
                    if self.icom_disconnected and self.operator_file:
                        self.save_operator_state(self.ptt_port, self.camera_channel, False)
            except StationError:
                raise
            except Exception as exc:
                print(f"IC-9700 connect failed: {type(exc).__name__}", file=sys.stderr, flush=True)
                raise StationError("Could not connect to the IC-9700. Check the IP address, port and Network User credentials.") from exc
            self.icom_reading = reading
            with self.icom_subscription_lock:
                if config is not None:
                    self.icom_file = self.icom_state
                self.icom_disconnected = False
                if self.sstv_receiver.active():
                    self.icom_meters.subscribe(self.icom_file)
            self.phase, self.message = "idle", "IC-9700 connected."

    def disconnect_icom(self):
        with self.lock:
            if self.worker or self.closing:
                raise StationError("Wait for the current job to finish before disconnecting the radio.")
            if self.operator_file:
                self.save_operator_state(self.ptt_port, self.camera_channel, True)
            self.icom_reading = None
            with self.icom_subscription_lock:
                self.icom_disconnected = True
                self.sstv_receiver.set_enabled(False)
                self.icom_meters.unsubscribe()
            self.phase, self.message = "idle", "IC-9700 disconnected."

    def subscribe_icom(self, *, audio=False, scope=False):
        with self.icom_subscription_lock:
            if self.closing or self.icom_disconnected or not (self.icom_file and self.icom_file.is_file()):
                return False
            self.icom_meters.subscribe(self.icom_file, audio=audio, scope=scope)
            return True

    def set_sstv_receive(self, enabled):
        with self.lock:
            if enabled and (self.closing or self.icom_disconnected or not (self.icom_file and self.icom_file.is_file())):
                raise StationError("Connect to the IC-9700 before starting SSTV reception.")
            self.sstv_receiver.set_enabled(enabled)
            if enabled:
                self.icom_meters.subscribe(self.icom_file)

    def stop(self):
        with self.lock:
            if self.worker:
                self.cancel.set()
                self.phase, self.message = "stopping", "Stopping the current job."

    def shutdown(self):
        with self.lock:
            with self.icom_subscription_lock:
                self.closing = True
            self.scheduler_stop.set()
            worker = self.worker
            self.cancel.set()
        self.icom_meters.close()
        self.sstv_receiver.set_enabled(False)
        if worker:
            worker.join(timeout=6)

    def phase_update(self, phase, message, playback=None):
        with self.lock:
            if self.cancel.is_set():
                raise Cancelled
            self.phase, self.message, self.playback = phase, message, playback

    def run_process(self, command, timeout, error):
        if self.cancel.is_set():
            raise Cancelled
        deadline = time.monotonic() + timeout
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except OSError as exc:
            raise StationError(error) from exc
        try:
            while not self.cancel.is_set() and time.monotonic() < deadline:
                try:
                    _, diagnostics = process.communicate(timeout=0.1)
                except subprocess.TimeoutExpired:
                    continue
                if process.returncode == 0:
                    return
                if command[0] == "ffmpeg" and (b"401 Unauthorized" in diagnostics or b"403 Forbidden" in diagnostics):
                    raise StationError("The NVR requires an account with access to this camera.")
                raise StationError(error)
            if self.cancel.is_set():
                raise Cancelled
            raise StationError(error + " (timed out)")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=0.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()

    def capture(self, target, channel=None):
        parts = urlsplit(self.settings.camera_url)
        if self.camera_path:
            prefix, _, stream, suffix = self.camera_path.groups()
            parts = parts._replace(path=f"{prefix}{channel or self.camera_channel}{stream}{suffix or ''}")
        if self.camera_auth:
            username = quote(self.camera_auth["username"], safe="")
            password = quote(self.camera_auth["password"], safe="")
            address = parts.netloc.rsplit("@", 1)[-1]
            parts = parts._replace(netloc=f"{username}:{password}@{address}")
        url = parts.geturl()
        scheme = parts.scheme
        if scheme == "rtsp":
            options = ["-rtsp_transport", "tcp", "-timeout", "8000000"]
            if self.camera_path:
                # Wait for a keyframe rather than capturing an incomplete frame on RTSP startup.
                options += ["-skip_frame", "nokey"]
        else:
            options = ["-rw_timeout", "8000000"]
        if scheme == "https":
            options += ["-tls_verify", "1"]
        self.run_process(
            ["ffmpeg", "-nostdin", "-loglevel", "error", *options, "-i", url, "-map", "0:v:0",
             "-frames:v", "1", "-vf", "scale='min(1920,iw)':'min(1080,ih)':force_original_aspect_ratio=decrease",
             "-q:v", "2", "-update", "1", "-y", str(target)],
            25, "Capture failed. Check the NVR URL, channel, credentials and connection.",
        )
        with Image.open(target) as image:
            image.verify()
        return secrets.token_hex(8), datetime.now(timezone.utc).isoformat(), target.read_bytes()

    def transmit(self, audio, directory):
        cfg = self.settings
        playback = ["aplay", "-q", "-D", cfg.audio_device]
        audio_error = "Could not play audio through the USB sound card."
        silent = directory / "silence.wav"
        with wave.open(str(silent), "wb") as output:
            output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            output.writeframes(b"\x00\x00" * (RATE // 10))
        self.run_process([*playback, str(silent)], 4, audio_error)
        with wave.open(str(audio), "rb") as input_wave:
            seconds = input_wave.getnframes() / input_wave.getframerate()

        self.phase_update("keying", "Keying PTT.")
        port = serial.Serial(port=None, baudrate=9600, rtscts=False, dsrdtr=False, exclusive=True)
        port.port = self.ptt_port
        port.rts = False
        port.dtr = False
        setattr(port, cfg.ptt_line, not cfg.ptt_active_high)
        try:
            port.open()
            if self.cancel.is_set():
                raise Cancelled
            setattr(port, cfg.ptt_line, cfg.ptt_active_high)
            if self.cancel.wait(cfg.ptt_lead_ms / 1000):
                raise Cancelled
            self.phase_update("play", "Sending SSTV audio over USB.", (time.monotonic(), seconds))
            self.run_process([*playback, str(audio)], seconds + 8, audio_error)
            self.cancel.wait(cfg.ptt_tail_ms / 1000)
        except serial.SerialException as exc:
            raise StationError("PTT control failed. Check the USB-to-RS232 adapter and port permissions.") from exc
        finally:
            if port.is_open:
                try:
                    setattr(port, cfg.ptt_line, not cfg.ptt_active_high)
                except OSError as exc:
                    raise StationError("Serial PTT release failed. Check TX on the radio immediately.") from exc
                finally:
                    port.close()

    def work(self, action, args, scheduled=None):
        frame = wav = None
        try:
            with tempfile.TemporaryDirectory() as workdir:
                directory = Path(workdir)
                snapshot = directory / "camera.jpg"
                if action == "capture":
                    frame = self.capture(snapshot)
                    message = "Image captured. Review it before sending."
                else:
                    image, mode, level = args
                    if scheduled:
                        channel = scheduled["camera_channel"]
                        captured = self.capture(snapshot, channel)
                        if channel == self.camera_channel:
                            frame = captured
                        self.phase_update("encode", "Encoding the new image as SSTV audio.")
                    else:
                        snapshot.write_bytes(image)
                    target = directory / "sstv.wav"
                    self.run_process(
                        [sys.executable, str(ROOT / "encode.py"), str(snapshot), str(target), mode,
                         str(level), "--callsign", self.settings.callsign.upper(),
                         *(f"--label={label}" for label in self.settings.image_labels if label)],
                        90, "Could not encode the image as a WAV file.",
                    )
                    if action == "send":
                        self.transmit(target, directory)
                        message = "SSTV playback finished and PTT released."
                    elif action == "send-icom":
                        def playing(seconds):
                            self.phase_update("play", "Sending SSTV to the IC-9700 over LAN.", (time.monotonic(), seconds))
                        try:
                            radio = self.schedule_radio_connection(scheduled["radio"]) if scheduled else self.icom_file
                            with self.icom_meters.exclusive():
                                asyncio.run(ic9700.transmit(radio, target, self.cancel, playing,
                                                            scheduled["radio"] if scheduled else self.icom_reading,
                                                            self.icom_meters.publish))
                        except ic9700.RadioError as exc:
                            raise StationError(str(exc)) from exc
                        message = "IC-9700 SSTV playback finished and the PTT release command was sent."
                    else:
                        wav = secrets.token_hex(8), mode, target.read_bytes()
                        message = "WAV created. Use Download WAV to save it."
            result = "done"
        except Cancelled:
            result, message = "idle", "Job stopped."
        except StationError as error:
            result, message = "error", str(error)
        except Exception as error:
            print(f"SSTV job failed: {type(error).__name__}", file=sys.stderr, flush=True)
            result, message = "error", "Job failed. Check the camera and Raspberry Pi hardware."
        with self.lock:
            if self.cancel.is_set() and result != "error":
                result, message, frame, wav = "idle", "Job stopped.", None, None
            if frame:
                self.frame = frame
            if wav:
                self.wav = wav
            if scheduled:
                output = "icom" if action == "send-icom" else "usb"
                current = self.schedules[output]["plan"]
                if current and current.get("id") == scheduled.get("id"):
                    try:
                        self.save_schedule(current, message, output)
                    except StationError as error:
                        self.schedules[output]["result"] = f"{message} · {error}"
            self.phase, self.message, self.playback = result, message, None
            self.worker = None


def create_app(station):
    app = Flask(__name__)
    app.config.update(TRUSTED_HOSTS=["localhost", "127.0.0.1"], MAX_CONTENT_LENGTH=4096)
    csrf = secrets.token_urlsafe(32)

    @app.after_request
    def response_headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.get("/")
    @app.get("/icom")
    def dashboard():
        cfg = station.settings
        camera = urlsplit(cfg.camera_url).hostname or cfg.camera_host
        return render_template("index.html", csrf=csrf, camera=camera, modes=MODES,
                               icom=request.path == "/icom", radio_modes=ic9700.RADIO_MODES,
                               sstv_tx_modes=ic9700.SSTV_TX_MODES, mod_inputs=ic9700.MOD_INPUTS,
                               audio=cfg.audio_device, callsign=cfg.callsign.upper(),
                               ptt=cfg.ptt_line.upper() if cfg.ptt_line != "off" else "—")

    @app.get("/api/status")
    def status():
        if request.args.get("icom") == "1":
            station.subscribe_icom()
        return jsonify(station.status())

    @app.get("/api/icom-audio")
    def icom_audio():
        if not hmac.compare_digest(csrf.encode(), request.headers.get("X-SSTV-Token", "").encode()):
            abort(403)
        if not station.subscribe_icom(audio=True):
            abort(409)
        after = request.args.get("after", default=0, type=int)
        sequence, audio = station.icom_meters.audio_since(after)
        return app.response_class(audio, status=200 if audio else 204, mimetype="application/octet-stream",
                                  headers={"X-Audio-Sequence": str(sequence)})

    @app.get("/api/icom-spectrum")
    def icom_spectrum():
        if not hmac.compare_digest(csrf.encode(), request.headers.get("X-SSTV-Token", "").encode()):
            abort(403)
        if not station.subscribe_icom(scope=True):
            abort(409)
        frame = station.icom_meters.current_scope()
        if frame is None:
            return "", 204
        return jsonify(receiver=frame.receiver, start=frame.start_freq_hz, end=frame.end_freq_hz,
                       levels=list(frame.pixels), out_of_range=frame.out_of_range)

    @app.post("/api/<action>")
    def control(action):
        radio_power_actions = {"icom-wake": True, "icom-standby": False}
        ptt_actions = {"icom-ptt-start": "start", "icom-ptt-keep": "keep", "icom-ptt-release": "release"}
        radio_controls = {"icom-read", "icom-tune", "icom-rf-level", "icom-squelch", "icom-mod-input", *radio_power_actions}
        if action not in {"capture", "encode", "send", "stop", "camera-auth", "ptt-port", "camera-channel", "schedule",
                          "schedule-cancel", "icom-schedule", "icom-schedule-cancel", "icom-connect",
                          "icom-disconnect", "icom-receive", "send-icom", *radio_controls, *ptt_actions}:
            abort(404)
        if not hmac.compare_digest(csrf.encode(), request.headers.get("X-SSTV-Token", "").encode()):
            abort(403)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Invalid command format."), 400
        try:
            if action == "stop":
                station.stop()
            elif action == "camera-auth":
                station.save_camera_auth(data)
            elif action == "ptt-port":
                station.save_operator_setting("ptt_port", data.get("port"))
            elif action == "camera-channel":
                station.save_operator_setting("camera_channel", data.get("channel"))
            elif action in {"schedule", "icom-schedule"}:
                station.set_schedule(data, "icom" if action == "icom-schedule" else "usb")
            elif action in {"schedule-cancel", "icom-schedule-cancel"}:
                station.cancel_schedule("icom" if action == "icom-schedule-cancel" else "usb")
            elif action in radio_controls:
                station.control_icom(data, tune=action == "icom-tune", power=radio_power_actions.get(action),
                                     set_rf=action == "icom-rf-level", set_squelch=action == "icom-squelch",
                                     set_mod_input=action == "icom-mod-input")
            elif action in ptt_actions:
                station.ptt_command(ptt_actions[action], data.get("token"))
                return "", 204
            elif action == "icom-connect":
                station.connect_icom(data)
            elif action == "icom-disconnect":
                station.disconnect_icom()
            elif action == "icom-receive":
                enabled = data.get("enabled")
                if type(enabled) is not bool:
                    raise StationError("Choose Start receiving or Stop receiving.")
                station.set_sstv_receive(enabled)
            else:
                station.start(action, data)
        except StationError as error:
            return jsonify(error=str(error)), 409
        return jsonify(station.status()), 202

    @app.get("/api/sstv-received/<identifier>")
    def received_image(identifier):
        image = station.sstv_receiver.image(identifier)
        if image is None:
            abort(404)
        png, filename = image
        return send_file(BytesIO(png), mimetype="image/png", download_name=filename)

    @app.get("/api/sstv-preview/<identifier>")
    def live_sstv_image(identifier):
        image = station.sstv_receiver.preview(identifier)
        if image is None:
            abort(404)
        return send_file(BytesIO(image), mimetype="image/png")

    @app.get("/api/frame/<frame_id>/<mode>")
    def preview(frame_id, mode):
        with station.lock:
            frame = station.frame
        if not frame or frame[0] != frame_id or (mode not in MODES and mode != "full"):
            abort(404)
        contents = BytesIO()
        cfg = station.settings
        image = prepare_image(BytesIO(frame[2]), None if mode == "full" else mode, cfg.callsign.upper(), cfg.image_labels)
        image.save(contents, "PNG", compress_level=3)
        contents.seek(0)
        return send_file(contents, mimetype="image/png")

    @app.get("/api/wav/<wav_id>")
    def download(wav_id):
        with station.lock:
            audio = station.wav
        if not audio or audio[0] != wav_id:
            abort(404)
        return send_file(BytesIO(audio[2]), mimetype="audio/wav", as_attachment=True,
                         download_name=f"sstv-{audio[1]}.wav")

    return app


def interrupt(_signal, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    config = Path(os.environ.get("SSTV_CONFIG", ROOT / "config.example.toml"))
    raw_state = os.environ.get("STATE_DIRECTORY")
    state_directory = Path(raw_state) if raw_state else None
    with config.open("rb") as file:
        station = Station(Settings(**tomllib.load(file)),
                          state_directory / "camera-auth.json" if state_directory else None,
                          state_directory / "operator.json" if state_directory else None,
                          state_directory / "schedule.json" if state_directory else None,
                          Path(os.environ.get("SSTV_ICOM_CONFIG", "/etc/sstv/icom.json")),
                          state_directory / "icom.json" if state_directory else None,
                          receive_directory=state_directory / "received" if state_directory else None)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        if station.schedule_file:
            threading.Thread(target=station.schedule_loop, daemon=True).start()
        serve(create_app(station), host="127.0.0.1", port=int(os.environ.get("SSTV_PORT", "8080")),
              max_request_body_size=4096, expose_tracebacks=False)
    finally:
        station.shutdown()
