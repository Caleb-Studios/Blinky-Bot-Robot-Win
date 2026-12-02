import sys
import ctypes
import struct
import time
import threading
import tkinter as tk
from tkinter import ttk, messagebox
import json
from datetime import datetime
import queue
import subprocess
import shutil
import os
import wave
import re
import tempfile
try:
    import audioop          # available in Python 3.12
except ImportError:
    audioop = None

# Try to import pygame for Xbox controller support
try:
    import pygame
    PYGAME_AVAILABLE = True
except ImportError:
    PYGAME_AVAILABLE = False

# Try to import image libs for video display
try:
    from PIL import Image, ImageTk, ImageDraw
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    import cv2
    import numpy as np
    CV2_AVAILABLE = True
except ImportError:
    CV2_AVAILABLE = False

# ══════════════════════════════════════════════════════════════════════
# CONFIGURATION
#   Robot ID + password are NOT stored in this file. They live in
#   blinky_config.json next to App.py (created by the ROBOT SETUP window).
# ══════════════════════════════════════════════════════════════════════
if getattr(sys, "frozen", False):                 # running as the packaged .exe
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))     # settings live next to the .exe
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)                 # DLL/ffmpeg packed inside
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR
CONFIG_PATH = os.path.join(APP_DIR, "blinky_config.json")
INIT_KEY = "EEGDFHBBKAIEGEJJEPHFFIEAHDNJHKNAGNFLBDCEACJDLJKNDNANCCPKGIKGIJLIAKNAKDDLOJNJBLCKIC\x00"


def load_config():
    cfg = {"did": "", "password": "", "dll_path": ""}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        for k in cfg:
            cfg[k] = str(data.get(k, "")).strip()
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
        return True
    except Exception:
        return False


CONFIG = load_config()


def find_dll():
    """PPCS_API.dll: saved path first, then next to App.py, then current folder."""
    cands = [CONFIG.get("dll_path", ""),
             os.path.join(BUNDLE_DIR, "PPCS_API.dll"),
             os.path.join(APP_DIR, "PPCS_API.dll"),
             os.path.join(os.getcwd(), "PPCS_API.dll")]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ""


DATA_HAND = 1987479688

# PTZ Direction codes
STOP = 0
FORWARD = 1
BACKWARD = 2
LEFT = 3
RIGHT = 6
TILT_UP = 1       # PTZ 4097 with lens byte = 1
TILT_DOWN = 2

DIRECTION_NAMES = {
    STOP: "STOP",
    FORWARD: "FORWARD",
    BACKWARD: "BACKWARD",
    LEFT: "LEFT",
    RIGHT: "RIGHT"
}

# ══════════════════════════════════════════════════════════════════════
# PPCS API SETUP
# ══════════════════════════════════════════════════════════════════════
ppcs = None


def load_ppcs(path):
    """Load the DLL and set up its function signatures. Returns (ok, message)."""
    global ppcs
    try:
        lib = ctypes.CDLL(path)
    except OSError as e:
        if "193" in str(e):
            return False, ("That DLL is 32-bit/64-bit mismatched with this Python.\n"
                           "Start the app with the 32-bit Python:  py -3.12-32 App.py")
        return False, f"Couldn't load the DLL: {e}"
    lib.PPCS_Initialize.restype = ctypes.c_int
    lib.PPCS_Connect.restype = ctypes.c_int
    lib.PPCS_Close.restype = ctypes.c_int
    lib.PPCS_DeInitialize.restype = ctypes.c_int
    lib.PPCS_Write.restype = ctypes.c_int
    lib.PPCS_Write.argtypes = [ctypes.c_int, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_int]
    lib.PPCS_Read.argtypes = [ctypes.c_int, ctypes.c_ubyte, ctypes.c_char_p,
                              ctypes.POINTER(ctypes.c_int), ctypes.c_uint]
    ppcs = lib
    return True, "ok"


PPCS_HINTS = {
    -3: "Timed out. Is the robot on, and is it connected to your Wi-Fi?",
    -4: "That robot ID isn't valid. Check it in ROBOT SETUP.",
    -6: "The robot isn't online. Turn it on and check its Wi-Fi.",
    -8: "That robot ID has an unknown prefix. Check it in ROBOT SETUP.",
}


# ══════════════════════════════════════════════════════════════════════
# LIVE VIDEO (PPCS channel 2, HEVC) - protocol from the V360 Pro projects
#   ch0 = commands/replies (24-byte header, magic == DATA_HAND)
#   ch2 = live frames: 32-byte header + payload (video HEVC Annex B / audio G711)
# ══════════════════════════════════════════════════════════════════════
CH_CMD = 0
CH_LIVE = 2
CH_BACK = 5                    # rear camera stream (found with probe_back.py)
CMD_LIVE_START = 0x0001
CMD_LIVE_STOP = 0x0003
CMD_KEEP_LIVE = 914
FLAG_VIDEO_KEY = 428213528     # first/key frame flag seen in capture
FLAG_VIDEO = 428216305
FLAG_AUDIO = 428216306         # G.711A, 8 kHz mono, 320 bytes = 40 ms


def _build_alaw_table():
    out = bytearray()
    for a in range(256):
        v = a ^ 0x55
        t = (v & 0x0F) << 4
        seg = (v & 0x70) >> 4
        if seg == 0:
            t += 8
        else:
            t = (t + 0x108) << (seg - 1)
        if not (v & 0x80):
            t = -t
        out += struct.pack("<h", t)
    return bytes(out)


_ALAW = _build_alaw_table()      # 256 entries x int16


def alaw_to_pcm16(data):
    tbl = _ALAW
    return b"".join(tbl[b * 2:b * 2 + 2] for b in data)

VIDEO_W, VIDEO_H = 960, 540    # ffmpeg scales the 1920x1080 stream to this


def find_ffmpeg():
    for d in (BUNDLE_DIR, APP_DIR):
        local = os.path.join(d, "ffmpeg.exe")
        if os.path.exists(local):
            return local
    return shutil.which("ffmpeg")


def read_exact(session, ch, size, total_ms, alive):
    """Read exactly `size` bytes from a PPCS channel. None on timeout/stop/error."""
    got = b""
    end = time.time() + total_ms / 1000.0
    while len(got) < size and time.time() < end and alive():
        want = size - len(got)
        buf = ctypes.create_string_buffer(want)
        n = ctypes.c_int(want)
        r = ppcs.PPCS_Read(session, ch, buf, ctypes.byref(n), 500)
        if n.value > 0:
            got += buf.raw[:n.value]
        if r not in (0, -3):           # -3 = timeout, keep waiting
            return None
    return got if len(got) == size else None


class AudioPlayer:
    """Jitter-buffered playback: prebuffer ~300 ms, then keep one chunk queued."""
    PREBUFFER = 4800     # bytes of 8 kHz 16-bit mono = 300 ms
    CHUNK = 1600         # 100 ms per queued sound
    MAX_BUF = 16000      # cap at ~1 s so latency never builds up

    def __init__(self, channel, rate=8000, chans=1):
        self.ch = channel
        self.rate = rate
        self.chans = chans
        self.state = None
        bps = rate * 2 * chans                       # bytes per second of output
        align = 2 * chans
        self.PREBUFFER = int(bps * 0.12) // align * align
        self.CHUNK = int(bps * 0.05) // align * align
        self.MAX_BUF = int(bps * 0.35) // align * align
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.playing = False
        self.alive = True
        threading.Thread(target=self._run, daemon=True, name="audio-out").start()

    def feed(self, pcm):
        if (self.rate != 8000 or self.chans != 1) and audioop:
            pcm, self.state = audioop.ratecv(pcm, 2, 1, 8000, self.rate, self.state)
            if self.chans == 2:
                pcm = audioop.tostereo(pcm, 2, 1, 1)
        with self.lock:
            self.buf += pcm
            if len(self.buf) > self.MAX_BUF:
                del self.buf[:len(self.buf) - self.MAX_BUF]

    def flush(self):
        with self.lock:
            self.buf.clear()
        self.playing = False
        try:
            self.ch.stop()
        except Exception:
            pass

    def close(self):
        self.alive = False
        self.flush()

    def _run(self):
        while self.alive:
            time.sleep(0.01)
            try:
                with self.lock:
                    n = len(self.buf)
                if not self.playing:
                    if n >= self.PREBUFFER:
                        self.playing = True
                    else:
                        continue
                if n == 0 and not self.ch.get_busy():
                    self.playing = False          # underrun: rebuffer
                    continue
                if n >= self.CHUNK and self.ch.get_queue() is None:
                    with self.lock:
                        chunk = bytes(self.buf[:self.CHUNK])
                        del self.buf[:self.CHUNK]
                    snd = pygame.mixer.Sound(buffer=chunk)
                    if self.ch.get_busy():
                        self.ch.queue(snd)
                    else:
                        self.ch.play(snd)
            except Exception:
                pass


class VideoReceiver:
    """Pulls live video over the existing PPCS session and decodes it with ffmpeg."""

    def __init__(self, robot, frame_callback=None, log_callback=None):
        self.robot = robot
        self.frame_callback = frame_callback
        self.log_callback = log_callback
        self.running = False
        self.proc = None
        self.proc2 = None          # rear camera decoder
        self.show_back = False
        self.audio_enabled = True
        self._achan = None
        self._aplayer = None

    def _log(self, msg):
        if self.log_callback:
            self.log_callback(msg)
        else:
            print(f"[VIDEO] {msg}")

    def start(self):
        if self.running:
            return True
        if not self.robot.connected:
            self._log("Connect to the robot first.")
            return False
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self._log("ffmpeg not found. Install it (winget install ffmpeg) or put ffmpeg.exe "
                      "next to App.py, then press START again.")
            return False

        cmd = [ffmpeg, "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay",
               "-f", "hevc", "-i", "pipe:0",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{VIDEO_W}x{VIDEO_H}", "pipe:1"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, creationflags=flags)
        self.running = True

        self._achan = None
        if PYGAME_AVAILABLE:
            try:
                pygame.mixer.quit()
                try:
                    pygame.mixer.init(frequency=8000, size=-16, channels=1,
                                      buffer=512, allowedchanges=0)
                except TypeError:
                    pygame.mixer.init(frequency=8000, size=-16, channels=1, buffer=512)
                freq, _fmt, chans = pygame.mixer.get_init()
                self._log(f"Audio device: {freq} Hz, {chans} ch")
                if (freq != 8000 or chans != 1) and not audioop:
                    self._log("Audio rate mismatch and audioop missing - sound will be wrong")
                self._achan = pygame.mixer.Channel(0)
                self._aplayer = AudioPlayer(self._achan, freq, chans)
            except Exception as e:
                self._log(f"Audio unavailable: {e}")

        threading.Thread(target=self._cmd_loop, daemon=True, name="vid-cmd").start()
        # live start: resolution=1, stream_type=2, lens=0 (worked in probe)
        payload = struct.pack("<III", 1, 2, 0) + b"\x00" * 8
        ret = self.robot.send_cmd(CMD_LIVE_START, payload)
        self._log(f"Live start sent (ret {ret})")
        threading.Thread(target=self._live_loop, daemon=True, name="vid-live").start()
        threading.Thread(target=self._back_loop, daemon=True, name="vid-back").start()
        threading.Thread(target=self._decode_loop, daemon=True, name="vid-dec").start()
        threading.Thread(target=self._keep_live_loop, daemon=True, name="vid-keep").start()
        return True

    def stop(self):
        was_running = self.running
        if self._aplayer:
            self._aplayer.close()
            self._aplayer = None
        self.running = False
        if was_running and self.robot.connected:
            try:
                self.robot.send_cmd(CMD_LIVE_STOP, b"\x00" * 4)
            except Exception:
                pass
        if self.proc:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None
        if self.proc2:
            try:
                self.proc2.stdin.close()
            except Exception:
                pass
            try:
                self.proc2.kill()
            except Exception:
                pass
            self.proc2 = None

    @property
    def rear_active(self):
        return bool(self.show_back and self.proc2 is not None)

    def _alive(self):
        return self.running and self.robot.connected

    def _cmd_loop(self):
        """Read and log command replies so the channel never backs up."""
        while self._alive():
            hdr = read_exact(self.robot.session, CH_CMD, 24, 1500, self._alive)
            if not hdr:
                continue
            magic, plen, cmd = struct.unpack("<III", hdr[:12])
            if magic != DATA_HAND or plen > (1 << 20):
                continue
            payload = read_exact(self.robot.session, CH_CMD, plen, 3000, self._alive) if plen else b""
            if cmd == CMD_LIVE_START + 1 and payload and len(payload) >= 24:
                off = 4 if len(payload) >= 28 else 0
                w, h = struct.unpack("<II", payload[off + 4:off + 12])
                self._log(f"Camera stream: {w}x{h}")

    def _live_loop(self):
        frames = 0
        while self._alive():
            h = read_exact(self.robot.session, CH_LIVE, 32, 2000, self._alive)
            if not h:
                continue
            flag, length = struct.unpack("<II", h[:8])
            if length > (8 << 20):
                self._log(f"Bad frame length {length}, resyncing")
                continue
            data = read_exact(self.robot.session, CH_LIVE, length, 4000, self._alive)
            if data is None:
                continue
            if flag in (FLAG_VIDEO_KEY, FLAG_VIDEO):
                try:
                    self.proc.stdin.write(data)
                    self.proc.stdin.flush()
                except Exception:
                    break
                frames += 1
                if frames == 1:
                    self._log("First video frame received")
            elif flag == FLAG_AUDIO and self.audio_enabled and self._aplayer:
                self._play_audio(data)

    def _decode_loop(self):
        size = VIDEO_W * VIDEO_H * 3
        while self.running and self.proc:
            try:
                raw = self.proc.stdout.read(size)
            except Exception:
                break
            if not raw or len(raw) < size:
                break
            if PIL_AVAILABLE and self.frame_callback:
                self.frame_callback(Image.frombytes("RGB", (VIDEO_W, VIDEO_H), raw), "front")
        if self.running:
            self._log("Video decoder stopped")

    # ── rear camera (PPCS channel 5) ────────────────────────────────

    def _spawn_back(self, codec):
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            return False
        fmt = "hevc" if codec == 5 else "h264"
        vf = (f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease,"
              f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2")
        cmd = [ffmpeg, "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay",
               "-f", fmt, "-i", "pipe:0", "-vf", vf,
               "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, creationflags=flags)
        self.proc2 = proc
        threading.Thread(target=self._back_decode_loop, args=(proc,), daemon=True,
                         name="vid-back-dec").start()
        self._log(f"Rear camera stream found ({fmt.upper()})")
        return True

    def _back_loop(self):
        while self._alive():
            h = read_exact(self.robot.session, CH_BACK, 32, 2000, self._alive)
            if not h:
                continue
            flag, length = struct.unpack("<II", h[:8])
            codec = struct.unpack("<I", h[24:28])[0]
            if length > (8 << 20):
                continue
            data = read_exact(self.robot.session, CH_BACK, length, 4000, self._alive)
            if data is None:
                continue
            if flag not in (FLAG_VIDEO_KEY, FLAG_VIDEO, 428213536):
                continue
            if self.proc2 is None and not self._spawn_back(codec):
                return
            try:
                self.proc2.stdin.write(data)
                self.proc2.stdin.flush()
            except Exception:
                break

    def _back_decode_loop(self, proc):
        size = VIDEO_W * VIDEO_H * 3
        while self.running:
            try:
                raw = proc.stdout.read(size)
            except Exception:
                break
            if not raw or len(raw) < size:
                break
            if PIL_AVAILABLE and self.frame_callback:
                self.frame_callback(Image.frombytes("RGB", (VIDEO_W, VIDEO_H), raw), "back")

    def _play_audio(self, alaw):
        if self._aplayer:
            self._aplayer.feed(alaw_to_pcm16(alaw))

    def mute_flush(self):
        if self._aplayer:
            self._aplayer.flush()

    def _keep_live_loop(self):
        """The official app periodically sends cmd 914 (int 10) while watching."""
        last = time.time()
        while self._alive():
            time.sleep(0.5)
            if time.time() - last >= 10:
                self.robot.send_cmd(CMD_KEEP_LIVE, struct.pack("<I", 10))
                last = time.time()


# ══════════════════════════════════════════════════════════════════════
# ROBOT SPEAKER (talk channel 1, G.711A 8 kHz, 320-byte / 40 ms frames)
#   start: cmd 0x0006 payload (0, 82, 320)   stop: cmd 0x0007
# ══════════════════════════════════════════════════════════════════════
CH_TALK = 1
CMD_SPEAKER_START = 0x0006
CMD_SPEAKER_STOP = 0x0007
AUDIO_CODEC_ALAW = 82


class SpeakerSender:
    """Sends microphone audio or an audio file to the robot's speaker."""

    def __init__(self, robot, log):
        self.robot = robot
        self.log = log
        self.active = False
        self._stop = threading.Event()
        self._stream = None
        self._thread = None
        self.output_device = None      # None = robot's own speaker, else a PC audio device name
        self._out = None               # local output stream (e.g. a Bluetooth speaker)
        self._out_rate = 8000
        self._rs = None
        self.gain = 2.5                # software boost for PC/Bluetooth output (1.0 = unchanged)

    def _find_device(self, sd, name):
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0 and d["name"] == name:
                return i
        return None

    def _begin(self):
        if self.output_device:
            import sounddevice as sd
            idx = self._find_device(sd, self.output_device)
            if idx is None:
                raise RuntimeError(f"Audio device not found: {self.output_device} (paired and on?)")
            self._out_rate = int(sd.query_devices(idx)["default_samplerate"])
            self._rs = None
            self._out = sd.RawOutputStream(samplerate=self._out_rate, channels=1,
                                           dtype='int16', device=idx, latency='low')
            self._out.start()
            return
        self.robot.send_cmd(CMD_SPEAKER_START, struct.pack("<III4x", 0, AUDIO_CODEC_ALAW, 320))
        time.sleep(0.15)

    def _end(self):
        if self.output_device:
            if self._out is not None:
                try:
                    self._out.stop()
                    self._out.close()
                except Exception:
                    pass
                self._out = None
            return
        self.robot.send_cmd(CMD_SPEAKER_STOP, struct.pack("<I", 0))

    def _write_frame(self, alaw, pts):
        if self.output_device:
            if self._out is None:
                return
            pcm = audioop.alaw2lin(alaw, 2)
            if self.gain != 1.0:
                pcm = audioop.mul(pcm, 2, self.gain)       # clips instead of wrapping
            if self._out_rate != 8000:
                pcm, self._rs = audioop.ratecv(pcm, 2, 1, 8000, self._out_rate, self._rs)
            self._out.write(pcm)
            return
        pkt = struct.pack("<IIII", FLAG_AUDIO, len(alaw), pts, AUDIO_CODEC_ALAW) + alaw
        ppcs.PPCS_Write(self.robot.session, CH_TALK, pkt, len(pkt))

    # ── microphone ──────────────────────────────────────────────
    def start_mic(self):
        if self.active:
            return
        if not audioop:
            self.log("Microphone needs Python 3.12 (audioop).")
            return
        try:
            import sounddevice as sd
        except ImportError:
            self.log("Install the mic library:  pip install sounddevice")
            return
        q = queue.Queue()

        def cb(indata, frames, t, status):
            q.put(bytes(indata))

        try:
            self._stream = sd.RawInputStream(samplerate=8000, channels=1, dtype='int16',
                                             blocksize=320, callback=cb)
            self._stream.start()
        except Exception as e:
            self._stream = None
            self.log(f"Microphone error: {e}")
            return

        self.active = True
        self._stop.clear()
        try:
            self._begin()
        except Exception as e:
            self.log(f"Speaker output error: {e}")
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
            self.active = False
            return
        self.log("🎤 Talking...")

        def run():
            pts, buf = 0, b""
            while not self._stop.is_set():
                try:
                    buf += q.get(timeout=0.1)
                except queue.Empty:
                    continue
                while len(buf) >= 640:                 # 320 samples = 40 ms
                    chunk, buf = buf[:640], buf[640:]
                    self._write_frame(audioop.lin2alaw(chunk, 2), pts)
                    pts += 40

        self._thread = threading.Thread(target=run, daemon=True, name="mic-send")
        self._thread.start()

    # ── audio file ──────────────────────────────────────────────
    def play_file(self, path, af=None, cleanup=False):
        if self.active:
            self.stop()
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            self.log("ffmpeg not found (needed to read audio files).")
            return
        self.active = True
        self._stop.clear()

        def run():
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                cmd = [ffmpeg, "-v", "error", "-i", path]
                if af:
                    cmd += ["-af", af]
                cmd += ["-f", "alaw", "-ar", "8000", "-ac", "1", "pipe:1"]
                proc = subprocess.run(cmd, capture_output=True, creationflags=flags)
                if cleanup:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                data = proc.stdout
                if not data:
                    self.log("Couldn't read that audio file.")
                    return
                self._begin()
                self.log(f"▶ Playing on {'your speaker' if self.output_device else 'robot'} ({len(data) // 8000}s)...")
                t0 = time.time()
                for i in range(len(data) // 320):
                    if self._stop.is_set():
                        break
                    wait = t0 + (i - 5) * 0.04 - time.time()      # stay ~200 ms ahead
                    if wait > 0:
                        time.sleep(wait)
                    self._write_frame(data[i * 320:(i + 1) * 320], i * 40)
                time.sleep(0.3)
                self._end()
            except Exception as e:
                self.log(f"Playback error: {e}")
            finally:
                self.active = False
                self.log("Speaker ready")

        self._thread = threading.Thread(target=run, daemon=True, name="file-send")
        self._thread.start()

    def stop(self):
        was_mic = self._stream is not None
        self._stop.set()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if was_mic and self.active:
            time.sleep(0.1)
            try:
                self._end()
            except Exception:
                pass
            self.active = False
            self.log("Speaker ready")


# ══════════════════════════════════════════════════════════════════════
# SETTINGS: speed, controller mapping, sound board (saved next to App.py)
# ══════════════════════════════════════════════════════════════════════
SETTINGS_PATH = os.path.join(APP_DIR, "blinky_settings.json")

HAT_UP, HAT_DOWN, HAT_LEFT, HAT_RIGHT = 100, 101, 102, 103     # d-pad directions
PAD_NAMES = {0: "A", 1: "B", 2: "X", 3: "Y", 4: "LB", 5: "RB", 6: "Back", 7: "Start",
             8: "Left stick click", 9: "Right stick click",
             HAT_UP: "D-pad Up", HAT_DOWN: "D-pad Down",
             HAT_LEFT: "D-pad Left", HAT_RIGHT: "D-pad Right"}

# (key, description)
PAD_ACTIONS = [
    ("talk", "Hold to talk through the robot"),
    ("rear", "Hold for full rear camera"),
    ("tilt_up", "Tilt camera up (hold)"),
    ("tilt_down", "Tilt camera down (hold)"),
    ("stop", "Stop everything"),
    ("fullscreen", "Toggle fullscreen"),
    ("mute", "Mute / unmute camera sound"),
]

DEFAULT_PAD_MAP = {
    "talk": 0, "rear": 1, "stop": 2, "fullscreen": 3,
    "tilt_up": None, "tilt_down": None, "mute": None,
}


def default_settings():
    return {"pad_map": dict(DEFAULT_PAD_MAP), "output_device": "", "pc_gain": 250}


def load_settings():
    s = default_settings()
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        s["output_device"] = str(data.get("output_device", ""))
        s["pc_gain"] = max(100, min(500, int(data.get("pc_gain", s["pc_gain"]))))
        pm = data.get("pad_map", {})
        for k in s["pad_map"]:
            if k in pm:
                s["pad_map"][k] = pm[k] if isinstance(pm[k], int) else None
    except Exception:
        pass
    return s


def save_settings(s):
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, indent=2)
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════
# ROBOT CONTROLLER CLASS
# ══════════════════════════════════════════════════════════════════════
class RobotController:
    def __init__(self):
        self.session = -1
        self.connected = False
        self.current_direction = STOP
        self.last_send_time = 0
        self.send_interval = 0.05
        self.keep_alive_thread = None
        self.running = False
        self.recording = []
        self.is_recording = False
        self.record_start_time = 0
        self.tilt_direction = 0
        self.last_tilt_time = 0
        self.drive_speed = 0       # PTZ speed byte for driving (0 = original default)
        self.tilt_speed = 3        # PTZ speed byte for camera tilt

    def build_cmd(self, cmd_type, payload):
        buf = bytearray(len(payload) + 24)
        struct.pack_into('<I', buf, 0, DATA_HAND)
        struct.pack_into('<I', buf, 4, len(payload))
        struct.pack_into('<I', buf, 8, cmd_type)
        struct.pack_into('<I', buf, 12, 0)
        struct.pack_into('<I', buf, 16, 0)
        struct.pack_into('<I', buf, 20, 0)
        buf[24:] = payload
        return bytes(buf)

    def send_cmd(self, cmd_type, payload, ch=0):
        if self.session < 0:
            return -1
        pkt = self.build_cmd(cmd_type, payload)
        return ppcs.PPCS_Write(ctypes.c_int(self.session), ctypes.c_ubyte(ch), pkt, ctypes.c_int(len(pkt)))

    def send_ptz(self, direction):
        ptz_payload = bytes([direction, 8, 0, 0, 0, 0, self.drive_speed, 0])
        return self.send_cmd(4097, ptz_payload)

    def send_tilt(self, direction):
        # Found with probe_tilt2: lens byte = 1, speed byte = 3 -> camera tilts
        return self.send_cmd(4097, bytes([direction, 8, 0, 0, 0, 1, self.tilt_speed, 0]))

    def tilt(self, direction):
        """direction: TILT_UP, TILT_DOWN or 0 to stop."""
        if not self.connected:
            return
        self.tilt_direction = direction
        self.send_tilt(direction)
        self.last_tilt_time = time.time()

    def login(self):
        pwd_bytes = CONFIG["password"].encode()
        login_payload = bytearray(72)
        login_payload[:min(len(pwd_bytes), 64)] = pwd_bytes[:64]
        login_payload[64] = 0
        return self.send_cmd(16, bytes(login_payload))

    def connect(self):
        if ppcs is None:
            return False, "PPCS_API.dll isn't loaded. Open ROBOT SETUP."
        if not CONFIG["did"]:
            return False, "No robot ID yet. Open ROBOT SETUP."
        ret = ppcs.PPCS_Initialize(INIT_KEY.encode())
        if ret != 0 and ret != -1:
            return False, f"Init failed: {ret}"

        time.sleep(1)

        self.session = ppcs.PPCS_Connect(CONFIG["did"].encode(), ctypes.c_int(0))
        if self.session < 0:
            hint = PPCS_HINTS.get(self.session, "")
            d = CONFIG["did"]
            shown = d[:3] + "..." + d[-3:] if len(d) > 8 else d
            return False, (f"Connection failed ({self.session}). {hint} "
                           f"[ID sent: {shown!r}, {len(d)} characters]").strip()

        time.sleep(1)
        self.login()
        time.sleep(1)

        self.connected = True
        self.running = True

        self.keep_alive_thread = threading.Thread(target=self._keep_alive_loop, daemon=True)
        self.keep_alive_thread.start()

        return True, "Connected!"

    def disconnect(self):
        self.running = False
        if self.session >= 0:
            self.send_ptz(STOP)
            self.send_tilt(0)
            ppcs.PPCS_Close(ctypes.c_int(self.session))
            self.session = -1
        ppcs.PPCS_DeInitialize()
        self.connected = False

    def move(self, direction):
        if not self.connected:
            return

        if self.is_recording and direction != self.current_direction:
            timestamp = time.time() - self.record_start_time
            self.recording.append({
                'time': timestamp,
                'direction': direction
            })

        self.current_direction = direction
        self.send_ptz(direction)
        self.last_send_time = time.time()

    def stop(self):
        self.move(STOP)

    def start_recording(self):
        self.recording = []
        self.is_recording = True
        self.record_start_time = time.time()

    def stop_recording(self):
        self.is_recording = False
        return self.recording

    def save_recording(self, filename):
        with open(filename, 'w') as f:
            json.dump(self.recording, f, indent=2)

    def load_recording(self, filename):
        with open(filename, 'r') as f:
            return json.load(f)

    def play_recording(self, recording, callback=None):
        if not self.connected:
            return
        threading.Thread(target=self._play_recording_thread, args=(recording, callback), daemon=True).start()

    def _play_recording_thread(self, recording, callback):
        start_time = time.time()

        for move in recording:
            target_time = start_time + move['time']
            wait_time = target_time - time.time()
            if wait_time > 0:
                time.sleep(wait_time)

            direction = move['direction']
            self.move(direction)

            if callback:
                callback(direction, move['time'])

        self.stop()
        if callback:
            callback(STOP, recording[-1]['time'] if recording else 0)

    def _keep_alive_loop(self):
        while self.running:
            if self.current_direction != STOP:
                if time.time() - self.last_send_time > self.send_interval:
                    self.send_ptz(self.current_direction)
                    self.last_send_time = time.time()
            if self.tilt_direction != 0:
                if time.time() - self.last_tilt_time > self.send_interval:
                    self.send_tilt(self.tilt_direction)
                    self.last_tilt_time = time.time()
            time.sleep(0.02)


# ══════════════════════════════════════════════════════════════════════
# GUI APPLICATION
# ══════════════════════════════════════════════════════════════════════
class RobotControllerGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("🤖 Blinky Bot PRO Controller")
        screen_h = self.root.winfo_screenheight()
        self.root.geometry(f"1100x{min(900, screen_h - 90)}+40+20")   # always fits the screen
        self.root.resizable(True, True)
        self.root.configure(bg='#1e1e1e')

        self.robot = RobotController()
        self.settings = load_settings()
        self.fullscreen = False
        self._learn = None
        self._button_action = {}
        self._btn_tilt_state = {"tilt_up": False, "tilt_down": False}
        self._rebuild_button_action()
        self.speaker = None
        self._talk_key = False
        self.keys_pressed = set()
        self.tilt_keys = set()
        self.joystick = None
        self.joystick_thread = None

        # Video state
        self.video = None
        self.video_running = False
        self.audio_on = True
        self.reversing = False       # True while driving backward -> rear PiP
        self.rear_hold = False       # True while B / REAR button held -> full rear view
        self._front_img = None
        self._rear_img = None
        self._current_photo = None   # keep reference so GC doesn't delete it
        self._video_log_lines = []

        # Initialize pygame if available
        if PYGAME_AVAILABLE:
            pygame.init()
            pygame.joystick.init()
            if pygame.joystick.get_count() > 0:
                self.joystick = pygame.joystick.Joystick(0)
                self.joystick.init()

        self.setup_ui()

        # Keyboard bindings
        self.root.bind('<KeyPress>', self.on_key_press)
        self.root.bind('<KeyRelease>', self.on_key_release)

        # Start joystick polling if available
        if self.joystick:
            self.joystick_thread = threading.Thread(target=self.poll_joystick, daemon=True)
            self.joystick_thread.start()

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def setup_ui(self):
        # ═══ HEADER ═══
        header = tk.Frame(self.root, bg='#FF0095', height=60)
        header.pack(fill=tk.X)
        header.pack_propagate(False)
        self.header_frame = header

        title = tk.Label(header, text="blinky bot thing controller idk",
                         font=('Segoe UI', 20, 'bold'),
                         bg="#FF0095", fg='white')
        title.pack(pady=12)

        # ═══ STATUS BAR ═══
        status_bar = tk.Frame(self.root, bg='#2d2d2d', padx=15, pady=8)
        status_bar.pack(fill=tk.X)
        self.status_frame = status_bar

        status_left = tk.Frame(status_bar, bg='#2d2d2d')
        status_left.pack(side=tk.LEFT)

        self.status_dot = tk.Label(status_left, text="●", font=('Arial', 14),
                                   bg='#2d2d2d', fg='#e74c3c')
        self.status_dot.grid(row=0, column=0, padx=(0, 5))

        self.status_label = tk.Label(status_left, text="Disconnected",
                                     font=('Segoe UI', 11),
                                     bg='#2d2d2d', fg='#ecf0f1')
        self.status_label.grid(row=0, column=1)

        status_right = tk.Frame(status_bar, bg='#2d2d2d')
        status_right.pack(side=tk.RIGHT)

        tk.Label(status_right, text="Direction:", font=('Segoe UI', 11),
                 bg='#2d2d2d', fg='#95a5a6').grid(row=0, column=0, padx=(0, 10))

        self.direction_label = tk.Label(status_right, text="STOP",
                                        font=('Segoe UI', 11, 'bold'),
                                        bg='#2d2d2d', fg='#3498db')
        self.direction_label.grid(row=0, column=1)

        # ═══ MAIN SPLIT LAYOUT ═══
        main = tk.Frame(self.root, bg='#1e1e1e')
        main.pack(fill=tk.BOTH, expand=True, padx=15, pady=10)
        self.main_frame = main

        # LEFT column — camera feed
        left = tk.Frame(main, bg='#1e1e1e')
        left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self._build_camera_panel(left)

        # RIGHT column — controls
        right = tk.Frame(main, bg='#1e1e1e', width=380)
        right.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
        right.pack_propagate(False)
        self.right_frame = right

        self._build_controls_panel(right)

    def _build_camera_panel(self, parent):
        cam_frame = tk.Frame(parent, bg='#2d2d2d', relief=tk.FLAT)
        cam_frame.pack(fill=tk.BOTH, expand=True)

        cam_header = tk.Frame(cam_frame, bg='#252525')
        cam_header.pack(fill=tk.X)

        tk.Label(cam_header, text="📷 CAMERA FEED",
                 font=('Segoe UI', 11, 'bold'),
                 bg='#252525', fg='#ecf0f1').pack(side=tk.LEFT, padx=12, pady=8)

        # Video toggle button
        self.cam_btn = tk.Button(cam_header, text="▶ START",
                                 command=self.toggle_video,
                                 font=('Segoe UI', 9, 'bold'),
                                 bg='#27ae60', fg='white',
                                 activebackground='#229954',
                                 relief=tk.FLAT, padx=10, pady=4,
                                 cursor='hand2')
        self.cam_btn.pack(side=tk.RIGHT, padx=10, pady=6)

        self.audio_btn = tk.Button(cam_header, text="🔊", command=self.toggle_audio,
                                   font=('Segoe UI', 9, 'bold'),
                                   bg='#3498db', fg='white',
                                   activebackground='#2980b9',
                                   relief=tk.FLAT, padx=8, pady=4,
                                   cursor='hand2')
        self.audio_btn.pack(side=tk.RIGHT, pady=6)

        self.rear_btn = tk.Button(cam_header, text="🔙 HOLD: REAR (B)",
                                  font=('Segoe UI', 9, 'bold'),
                                  bg='#f39c12', fg='white',
                                  activebackground='#e67e22',
                                  relief=tk.FLAT, padx=8, pady=4,
                                  cursor='hand2')
        self.rear_btn.pack(side=tk.RIGHT, padx=8, pady=6)
        self.rear_btn.bind('<ButtonPress-1>', lambda e: self.set_rear_hold(True))
        self.rear_btn.bind('<ButtonRelease-1>', lambda e: self.set_rear_hold(False))

        tk.Button(cam_header, text="⛶ FULLSCREEN", command=self.toggle_fullscreen,
                  font=('Segoe UI', 9, 'bold'), bg='#8e44ad', fg='white',
                  activebackground='#7d3c98', relief=tk.FLAT, padx=8, pady=4,
                  cursor='hand2').pack(side=tk.RIGHT, padx=(0, 4), pady=6)

        # Canvas for video frames
        self.cam_canvas = tk.Canvas(cam_frame, bg='#111111',
                                    highlightthickness=0)
        self.cam_canvas.pack(fill=tk.BOTH, expand=True)
        self.cam_canvas.bind('<Double-Button-1>', lambda e: self.toggle_fullscreen())

        # Placeholder text on canvas
        self.cam_canvas.bind('<Configure>', self._on_canvas_resize)
        self._no_feed_text = self.cam_canvas.create_text(
            320, 180,
            text="No video feed\nPress ▶ START to connect",
            fill='#444444',
            font=('Segoe UI', 14),
            justify=tk.CENTER
        )

        # Video log (small scrollable text at bottom of camera panel)
        log_frame = tk.Frame(cam_frame, bg='#1a1a1a')
        log_frame.pack(fill=tk.X)
        self.video_log_frame = log_frame

        self.video_log = tk.Text(log_frame, height=4, bg='#1a1a1a', fg='#55aa55',
                                 font=('Consolas', 8), state=tk.DISABLED,
                                 wrap=tk.WORD, relief=tk.FLAT)
        self.video_log.pack(fill=tk.X, padx=5, pady=4)

    def _build_controls_panel(self, parent):
        # Scrollable right panel
        canvas = tk.Canvas(parent, bg='#1e1e1e', highlightthickness=0)
        scrollbar = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        scroll_frame = tk.Frame(canvas, bg='#1e1e1e')

        scroll_frame.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )

        win_id = canvas.create_window((0, 0), window=scroll_frame, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)

        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # keep the content as wide as the visible panel (no sideways cut-off)
        canvas.bind("<Configure>", lambda e: canvas.itemconfig(win_id, width=e.width))

        # mouse wheel scrolls the panel while the pointer is over it
        def _on_wheel(event):
            w = self.root.winfo_containing(event.x_root, event.y_root)
            while w is not None:
                if w is parent:
                    canvas.yview_scroll(int(-event.delta / 120), "units")
                    return
                w = w.master
        self.root.bind_all("<MouseWheel>", _on_wheel)

        # ═══ CONNECT BUTTON ═══
        tk.Button(scroll_frame, text="⚙ ROBOT SETUP", command=self.open_robot_setup,
                  font=('Segoe UI', 9, 'bold'), bg='#34495e', fg='white',
                  activebackground='#2c3e50', relief=tk.FLAT, width=26, cursor='hand2'
                  ).pack(pady=(10, 2))
        self.connect_btn = tk.Button(scroll_frame, text="🔌 CONNECT",
                                     command=self.toggle_connection,
                                     font=('Segoe UI', 12, 'bold'),
                                     bg='#27ae60', fg='white',
                                     activebackground='#229954',
                                     activeforeground='white',
                                     relief=tk.FLAT,
                                     width=22, height=2,
                                     cursor='hand2')
        self.connect_btn.pack(pady=(5, 12))

        # ═══ KEYBOARD CONTROLS ═══
        controls_frame = tk.Frame(scroll_frame, bg='#2d2d2d', relief=tk.FLAT)
        controls_frame.pack(pady=5, fill=tk.X)

        tk.Label(controls_frame, text="⌨️ CONTROLS",
                 font=('Segoe UI', 11, 'bold'),
                 bg='#2d2d2d', fg='#ecf0f1').pack(pady=(12, 8))

        button_grid = tk.Frame(controls_frame, bg='#2d2d2d')
        button_grid.pack(pady=8)

        btn_style = {
            'font': ('Segoe UI', 13, 'bold'),
            'width': 6, 'height': 3,
            'bg': '#3498db', 'fg': 'white',
            'activebackground': '#2980b9',
            'activeforeground': 'white',
            'relief': tk.FLAT,
            'cursor': 'hand2'
        }

        self.btn_forward = tk.Button(button_grid, text="▲\nW", **btn_style)
        self.btn_forward.grid(row=0, column=1, padx=4, pady=4)
        self.btn_forward.bind('<ButtonPress-1>', lambda e: self.on_button_press(FORWARD))
        self.btn_forward.bind('<ButtonRelease-1>', lambda e: self.on_button_release(FORWARD))

        self.btn_left = tk.Button(button_grid, text="◄\nA", **btn_style)
        self.btn_left.grid(row=1, column=0, padx=4, pady=4)
        self.btn_left.bind('<ButtonPress-1>', lambda e: self.on_button_press(LEFT))
        self.btn_left.bind('<ButtonRelease-1>', lambda e: self.on_button_release(LEFT))

        self.btn_stop = tk.Button(button_grid, text="■\nX",
                                  font=('Segoe UI', 13, 'bold'),
                                  width=6, height=3,
                                  bg='#e74c3c', fg='white',
                                  activebackground='#c0392b',
                                  activeforeground='white',
                                  relief=tk.FLAT,
                                  cursor='hand2')
        self.btn_stop.grid(row=1, column=1, padx=4, pady=4)
        self.btn_stop.bind('<ButtonPress-1>', lambda e: self.on_button_press(STOP))

        self.btn_right = tk.Button(button_grid, text="►\nD", **btn_style)
        self.btn_right.grid(row=1, column=2, padx=4, pady=4)
        self.btn_right.bind('<ButtonPress-1>', lambda e: self.on_button_press(RIGHT))
        self.btn_right.bind('<ButtonRelease-1>', lambda e: self.on_button_release(RIGHT))

        self.btn_back = tk.Button(button_grid, text="▼\nS", **btn_style)
        self.btn_back.grid(row=2, column=1, padx=4, pady=4)
        self.btn_back.bind('<ButtonPress-1>', lambda e: self.on_button_press(BACKWARD))
        self.btn_back.bind('<ButtonRelease-1>', lambda e: self.on_button_release(BACKWARD))

        tilt_style = dict(btn_style, bg='#9b59b6', activebackground='#8e44ad')
        self.btn_tilt_up = tk.Button(button_grid, text="⤒\nR", **tilt_style)
        self.btn_tilt_up.grid(row=0, column=3, padx=(18, 4), pady=4)
        self.btn_tilt_up.bind('<ButtonPress-1>', lambda e: self.robot.tilt(TILT_UP))
        self.btn_tilt_up.bind('<ButtonRelease-1>', lambda e: self.robot.tilt(0))

        self.btn_tilt_down = tk.Button(button_grid, text="⤓\nF", **tilt_style)
        self.btn_tilt_down.grid(row=2, column=3, padx=(18, 4), pady=4)
        self.btn_tilt_down.bind('<ButtonPress-1>', lambda e: self.robot.tilt(TILT_DOWN))
        self.btn_tilt_down.bind('<ButtonRelease-1>', lambda e: self.robot.tilt(0))

        if self.joystick:
            tk.Label(controls_frame,
                     text=f"🎮 {self.joystick.get_name()} Connected   (see CONTROLLER MAPPING)",
                     font=('Segoe UI', 9),
                     bg='#2d2d2d', fg='#27ae60').pack(pady=(6, 12))
        else:
            tk.Label(controls_frame,
                     text="WASD drive · R/F tilt · T talk · B rear",
                     font=('Segoe UI', 9),
                     bg='#2d2d2d', fg='#7f8c8d').pack(pady=(6, 12))

        # ═══ RECORDING SECTION ═══
        record_frame = tk.Frame(scroll_frame, bg='#2d2d2d', relief=tk.FLAT)
        record_frame.pack(pady=8, fill=tk.X)

        tk.Label(record_frame, text="📹 RECORDING",
                 font=('Segoe UI', 11, 'bold'),
                 bg='#2d2d2d', fg='#ecf0f1').pack(pady=(12, 8))

        record_btns = tk.Frame(record_frame, bg='#2d2d2d')
        record_btns.pack(pady=6)

        record_btn_style = {
            'font': ('Segoe UI', 9, 'bold'),
            'width': 9, 'height': 2,
            'relief': tk.FLAT,
            'cursor': 'hand2'
        }

        self.record_btn = tk.Button(record_btns, text="⏺ REC",
                                    command=self.toggle_recording,
                                    bg='#e74c3c', fg='white',
                                    activebackground='#c0392b',
                                    **record_btn_style)
        self.record_btn.grid(row=0, column=0, padx=3)

        self.play_btn = tk.Button(record_btns, text="▶ PLAY",
                                  command=self.play_recording,
                                  bg='#27ae60', fg='white',
                                  activebackground='#229954',
                                  state=tk.DISABLED,
                                  **record_btn_style)
        self.play_btn.grid(row=0, column=1, padx=3)

        tk.Button(record_btns, text="💾 SAVE",
                  command=self.save_recording,
                  bg='#3498db', fg='white',
                  activebackground='#2980b9',
                  **record_btn_style).grid(row=1, column=0, padx=3, pady=4)

        tk.Button(record_btns, text="📂 LOAD",
                  command=self.load_recording,
                  bg='#9b59b6', fg='white',
                  activebackground='#8e44ad',
                  **record_btn_style).grid(row=1, column=1, padx=3, pady=4)

        self.record_status = tk.Label(record_frame, text="Ready to record",
                                      font=('Segoe UI', 9),
                                      bg='#2d2d2d', fg='#95a5a6')
        self.record_status.pack(pady=(4, 12))

        # ═══ SPEAKER SECTION ═══
        spk_frame = tk.Frame(scroll_frame, bg='#2d2d2d', relief=tk.FLAT)
        spk_frame.pack(pady=8, fill=tk.X)

        tk.Label(spk_frame, text="🔊 ROBOT SPEAKER",
                 font=('Segoe UI', 11, 'bold'),
                 bg='#2d2d2d', fg='#ecf0f1').pack(pady=(12, 8))

        out_row = tk.Frame(spk_frame, bg='#2d2d2d')
        out_row.pack(pady=(0, 6))
        self.out_combo = ttk.Combobox(out_row, state="readonly", width=30)
        self.out_combo.grid(row=0, column=0, padx=(0, 4))
        self.out_combo.bind("<<ComboboxSelected>>", self._on_output_selected)
        tk.Button(out_row, text="↻", command=self._refresh_outputs, font=('Segoe UI', 9, 'bold'),
                  width=3, bg='#555555', fg='white', relief=tk.FLAT, cursor='hand2').grid(row=0, column=1)
        tk.Label(spk_frame, text="Pick your paired Bluetooth speaker to play talk/files/voice there",
                 font=('Segoe UI', 8), bg='#2d2d2d', fg='#7f8c8d', wraplength=320).pack()
        self._refresh_outputs()
        tk.Label(spk_frame, text="Bluetooth/PC volume boost (%)", font=('Segoe UI', 8),
                 bg='#2d2d2d', fg='#95a5a6').pack()
        self.gain_scale = tk.Scale(spk_frame, from_=100, to=500, orient=tk.HORIZONTAL, length=260,
                                   resolution=10, command=self._on_pc_gain,
                                   bg='#2d2d2d', fg='#ecf0f1', troughcolor='#1e1e1e',
                                   highlightthickness=0)
        self.gain_scale.set(self.settings["pc_gain"])
        self.gain_scale.pack(pady=(0, 6))

        self.talk_btn = tk.Button(spk_frame, text="🎤 HOLD TO TALK  (T)",
                                  font=('Segoe UI', 11, 'bold'),
                                  bg='#e67e22', fg='white',
                                  activebackground='#d35400', activeforeground='white',
                                  relief=tk.FLAT, width=22, height=2, cursor='hand2')
        self.talk_btn.pack(pady=4)
        self.talk_btn.bind('<ButtonPress-1>', lambda e: self.start_talk())
        self.talk_btn.bind('<ButtonRelease-1>', lambda e: self.stop_talk())

        spk_row = tk.Frame(spk_frame, bg='#2d2d2d')
        spk_row.pack(pady=6)
        tk.Button(spk_row, text="📁 PLAY FILE", command=self.play_audio_file,
                  font=('Segoe UI', 9, 'bold'), width=11, height=2,
                  bg='#3498db', fg='white', activebackground='#2980b9',
                  relief=tk.FLAT, cursor='hand2').grid(row=0, column=0, padx=3)
        tk.Button(spk_row, text="⏹ STOP", command=self.stop_speaker,
                  font=('Segoe UI', 9, 'bold'), width=11, height=2,
                  bg='#e74c3c', fg='white', activebackground='#c0392b',
                  relief=tk.FLAT, cursor='hand2').grid(row=0, column=1, padx=3)

        tts_row = tk.Frame(spk_frame, bg='#2d2d2d')
        tts_row.pack(pady=(2, 6))
        self.tts_entry = tk.Entry(tts_row, width=24, font=('Segoe UI', 10),
                                  bg='#1e1e1e', fg='#ecf0f1', insertbackground='#ecf0f1', relief=tk.FLAT)
        self.tts_entry.grid(row=0, column=0, padx=(0, 4), ipady=4)
        self.tts_entry.bind('<Return>', lambda e: self.speak_text())
        tk.Button(tts_row, text="🗣 SPEAK", command=self.speak_text,
                  font=('Segoe UI', 9, 'bold'), width=9, bg='#8e44ad', fg='white',
                  activebackground='#6c3483', relief=tk.FLAT, cursor='hand2').grid(row=0, column=1)
        tk.Label(spk_frame, text="Type text -> robot says it in a higher voice",
                 font=('Segoe UI', 8), bg='#2d2d2d', fg='#7f8c8d').pack()

        self.speaker_status = tk.Label(spk_frame, text="Speaker ready",
                                       font=('Segoe UI', 9), bg='#2d2d2d', fg='#95a5a6',
                                       wraplength=320, justify=tk.CENTER)
        self.speaker_status.pack(pady=(4, 12))

        # ═══ CONTROLLER MAPPING ═══
        tk.Button(scroll_frame, text="🎮 CONTROLLER MAPPING", command=self.open_pad_mapping,
                  font=('Segoe UI', 10, 'bold'), bg='#34495e', fg='white',
                  activebackground='#2c3e50', relief=tk.FLAT, width=26, height=2,
                  cursor='hand2').pack(pady=(8, 16))

    # ── Camera / Video ──────────────────────────────────────────────

    # ── Robot speaker ───────────────────────────────────────────────

    def _get_speaker(self):
        local = bool(self.settings.get("output_device"))
        if not local and not self.robot.connected:
            messagebox.showinfo("Connect first", "Press CONNECT first.")
            return None
        if self.speaker is None:
            self.speaker = SpeakerSender(self.robot, self._speaker_msg)
        self.speaker.output_device = self.settings.get("output_device") or None
        self.speaker.gain = self.settings["pc_gain"] / 100.0
        return self.speaker

    ROBOT_OUT = "Robot's own speaker"

    def _list_outputs(self):
        names = []
        try:
            import sounddevice as sd
            api = sd.query_hostapis(sd.default.hostapi)["name"]
            apis = sd.query_hostapis()
            for d in sd.query_devices():
                if d["max_output_channels"] > 0 and apis[d["hostapi"]]["name"] == api \
                        and d["name"] not in names:
                    names.append(d["name"])
        except Exception:
            pass
        return [self.ROBOT_OUT] + names

    def _refresh_outputs(self):
        vals = self._list_outputs()
        self.out_combo["values"] = vals
        cur = self.settings.get("output_device") or self.ROBOT_OUT
        self.out_combo.set(cur if cur in vals else self.ROBOT_OUT)

    def _on_pc_gain(self, value):
        self.settings["pc_gain"] = int(float(value))
        if self.speaker:
            self.speaker.gain = self.settings["pc_gain"] / 100.0
        self._save_settings()

    def _on_output_selected(self, _e=None):
        v = self.out_combo.get()
        self.settings["output_device"] = "" if v == self.ROBOT_OUT else v
        self._save_settings()
        if self.speaker:
            self.speaker.output_device = self.settings["output_device"] or None
        self._speaker_msg("Sound goes to: " + v)

    def _speaker_msg(self, msg):
        self.root.after(0, lambda: self.speaker_status.config(text=msg))

    def start_talk(self):
        sp = self._get_speaker()
        if sp:
            sp.start_mic()

    def stop_talk(self):
        if self.speaker:
            self.speaker.stop()

    def play_audio_file(self):
        sp = self._get_speaker()
        if not sp:
            return
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Play audio on the robot",
            filetypes=(("Audio files", "*.wav *.mp3 *.ogg *.m4a *.flac *.aac"), ("All files", "*.*")))
        if path:
            sp.play_file(path)

    def speak_text(self):
        text = self.tts_entry.get().strip()
        if not text:
            return
        sp = self._get_speaker()
        if not sp:
            return
        self._speaker_msg("Making voice...")

        def work():
            try:
                wav = os.path.join(tempfile.gettempdir(), f"blinky_tts_{int(time.time() * 1000)}.wav")
                env = dict(os.environ, BLINKY_TTS_TEXT=text, BLINKY_TTS_OUT=wav)
                script = ("Add-Type -AssemblyName System.Speech;"
                          "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                          "$s.Rate = -1;"
                          "$s.SetOutputToWaveFile($env:BLINKY_TTS_OUT);"
                          "$s.Speak($env:BLINKY_TTS_TEXT);"
                          "$s.Dispose()")
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.run(["powershell", "-NoProfile", "-Command", script],
                               env=env, capture_output=True, creationflags=flags, timeout=30)
                with wave.open(wav, "rb") as w:
                    sr = w.getframerate()
                # raise the pitch (resample up, keep speed), then roll off the very top end
                factor = 1.25
                af = (f"asetrate={int(sr * factor)},aresample=16000,atempo={1 / factor:.4f},"
                      f"lowpass=f=3000,volume=0.8")
                self.root.after(0, lambda: sp.play_file(wav, af=af, cleanup=True))
            except Exception as e:
                msg = f"Text-to-speech failed: {e}"
                self.root.after(0, lambda: self._speaker_msg(msg))

        threading.Thread(target=work, daemon=True).start()

    def stop_speaker(self):
        if self.speaker:
            self.speaker.stop()

    # ── Settings: speed, sound board, fullscreen, controller mapping ─

    def _save_settings(self):
        save_settings(self.settings)

    def stop_all(self):
        self.robot.stop()
        self.robot.tilt(0)
        self.update_direction_label(STOP)

    # fullscreen

    def toggle_fullscreen(self):
        self.fullscreen = not self.fullscreen
        if self.fullscreen:
            for f in (self.header_frame, self.status_frame, self.right_frame, self.video_log_frame):
                f.pack_forget()
            self.main_frame.pack_configure(padx=0, pady=0)
            self.root.attributes('-fullscreen', True)
            self.cam_canvas.delete("fshint")
            self.cam_canvas.create_text(
                14, 12, anchor=tk.NW, text="Fullscreen: press F11 or Esc to exit",
                fill='#ffcc00', font=('Segoe UI', 11, 'bold'), tags="fshint")
            self.root.after(3000, lambda: self.cam_canvas.delete("fshint"))
        else:
            self.root.attributes('-fullscreen', False)
            self.header_frame.pack(fill=tk.X, before=self.main_frame)
            self.status_frame.pack(fill=tk.X, before=self.main_frame)
            self.main_frame.pack_configure(padx=15, pady=10)
            self.right_frame.pack(side=tk.RIGHT, fill=tk.Y, padx=(10, 0))
            self.video_log_frame.pack(fill=tk.X)

    # controller mapping

    def _rebuild_button_action(self):
        self._button_action = {b: a for a, b in self.settings["pad_map"].items() if b is not None}

    def _pad_name(self, btn):
        if btn is None:
            return "—"
        name = PAD_NAMES.get(btn, f"Button {btn}")
        return f"{name} ({btn})" if btn < 100 else name

    def open_pad_mapping(self):
        if not self.joystick:
            messagebox.showinfo("No controller", "No controller detected. Plug one in and restart the app.")
            return
        if getattr(self, "_map_win", None) is not None and self._map_win.winfo_exists():
            self._map_win.lift()
            return
        win = tk.Toplevel(self.root)
        win.title("Controller mapping")
        win.configure(bg='#1e1e1e')
        win.geometry("560x640")
        self._map_win = win

        tk.Label(win, text="🎮 Controller mapping", font=('Segoe UI', 14, 'bold'),
                 bg='#1e1e1e', fg='#ecf0f1').pack(pady=(12, 4))
        tk.Label(win, text="Click Set, then press the button on your controller.",
                 font=('Segoe UI', 9), bg='#1e1e1e', fg='#95a5a6').pack()
        status = tk.Label(win, text="", font=('Segoe UI', 10, 'bold'), bg='#1e1e1e', fg='#f1c40f')
        status.pack(pady=6)

        rows = tk.Frame(win, bg='#1e1e1e')
        rows.pack(padx=14, pady=4, fill=tk.X)
        self._map_labels = {}
        for r, (key, desc) in enumerate(PAD_ACTIONS):
            tk.Label(rows, text=desc, anchor='w', width=30, font=('Segoe UI', 10),
                     bg='#1e1e1e', fg='#ecf0f1').grid(row=r, column=0, pady=3, sticky='w')
            lab = tk.Label(rows, text=self._pad_name(self.settings["pad_map"].get(key)),
                           width=16, font=('Segoe UI', 10, 'bold'), bg='#2d2d2d', fg='#3498db')
            lab.grid(row=r, column=1, padx=4)
            self._map_labels[key] = lab
            tk.Button(rows, text="Set", width=5, relief=tk.FLAT, bg='#3498db', fg='white',
                      command=lambda k=key, d=desc: self._learn_button(k, d, status)).grid(row=r, column=2, padx=2)
            tk.Button(rows, text="Clear", width=5, relief=tk.FLAT, bg='#555555', fg='white',
                      command=lambda k=key: self._assign_button(k, None, status)).grid(row=r, column=3, padx=2)

        tk.Label(win, text="Left stick drives, right stick tilts (fixed). D-pad directions can be mapped too.",
                 font=('Segoe UI', 8), bg='#1e1e1e', fg='#7f8c8d', wraplength=500).pack(pady=(8, 2))
        tk.Button(win, text="Reset to defaults", relief=tk.FLAT, bg='#e67e22', fg='white',
                  command=lambda: self._reset_pad_map(status)).pack(pady=6)

        def close():
            self._learn = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)

    def _learn_button(self, key, desc, status):
        status.config(text=f"Press a button for:  {desc}")
        self._learn = lambda btn: self._assign_button(key, btn, status)

    def _assign_button(self, key, btn, status):
        pm = self.settings["pad_map"]
        if btn is not None:
            for k in pm:
                if pm[k] == btn:
                    pm[k] = None                # a button can only do one thing
        pm[key] = btn
        self._save_settings()
        self._rebuild_button_action()
        for k, lab in self._map_labels.items():
            lab.config(text=self._pad_name(pm.get(k)))
        status.config(text="Saved." if btn is not None else "Cleared.")

    def _reset_pad_map(self, status):
        self.settings["pad_map"] = dict(DEFAULT_PAD_MAP)
        self._save_settings()
        self._rebuild_button_action()
        for k, lab in self._map_labels.items():
            lab.config(text=self._pad_name(self.settings["pad_map"].get(k)))
        status.config(text="Defaults restored.")

    def _pad_button(self, btn, down):
        """Called from the controller thread for every button / d-pad change."""
        if self._learn is not None:
            if down:
                cb, self._learn = self._learn, None
                self.root.after(0, cb, btn)
            return
        action = self._button_action.get(btn)
        if not action:
            return
        after = self.root.after
        connected = self.robot.connected
        if action == "talk":
            if down:
                if connected:
                    after(0, self.start_talk)
            else:
                after(0, self.stop_talk)
        elif action == "rear":
            after(0, self.set_rear_hold, down)
        elif action in ("tilt_up", "tilt_down"):
            self._btn_tilt_state[action] = down
        elif not down:
            return
        elif action == "stop":
            after(0, self.stop_all)
        elif action == "fullscreen":
            after(0, self.toggle_fullscreen)
        elif action == "mute":
            after(0, self.toggle_audio)

    def set_rear_hold(self, value):
        self.rear_hold = bool(value)

    def toggle_audio(self):
        self.audio_on = not self.audio_on
        self.audio_btn.config(text="🔊" if self.audio_on else "🔇",
                              bg='#3498db' if self.audio_on else '#7f8c8d')
        if self.video:
            self.video.audio_enabled = self.audio_on
            if not self.audio_on:
                self.video.mute_flush()

    def toggle_video(self):
        if not self.video_running:
            if not self.robot.connected:
                messagebox.showinfo("Connect first", "Press CONNECT first, then START the camera.")
                return
            self.video = VideoReceiver(
                self.robot,
                frame_callback=self._on_video_frame,
                log_callback=self._video_log_msg
            )
            self.video.audio_enabled = self.audio_on
            if not self.video.start():
                self.video = None
                return
            self.video_running = True
            self.cam_btn.config(text="⏹ STOP", bg='#e74c3c', activebackground='#c0392b')
            self.cam_canvas.itemconfig(self._no_feed_text, text="Starting camera…")
        else:
            self.video_running = False
            self._front_img = self._rear_img = None
            self.cam_btn.config(text="▶ START", bg='#27ae60', activebackground='#229954')
            if self.video:
                self.video.stop()
                self.video = None
            self.cam_canvas.delete("frame")
            self.cam_canvas.itemconfig(self._no_feed_text,
                                       text="No video feed\nPress ▶ START to connect")

    def _on_video_frame(self, pil_img, kind="front"):
        """Called from video thread — schedule UI update on main thread."""
        self.root.after(0, self._display_frame, pil_img, kind)

    def _display_frame(self, pil_img, kind="front"):
        if not self.video_running:
            return
        if kind == "back":
            self._rear_img = pil_img
        else:
            self._front_img = pil_img

        full_rear = self.rear_hold and self._rear_img is not None
        # redraw only when a frame of the main view arrives (avoids double redraws)
        if full_rear != (kind == "back"):
            return
        main = self._rear_img if full_rear else self._front_img
        if main is None:
            return
        try:
            cw = self.cam_canvas.winfo_width()
            ch = self.cam_canvas.winfo_height()
            if cw > 1 and ch > 1:
                main = main.resize((cw, ch), Image.BILINEAR)
            else:
                main = main.copy()

            pip_pos = None
            if (not full_rear) and self.reversing and self._rear_img is not None and cw > 1 and ch > 1:
                pw, ph = max(cw // 3, 2), max(ch // 3, 2)
                pip = self._rear_img.resize((pw, ph), Image.BILINEAR)
                x0, y0 = cw - pw - 12, 12
                main.paste(pip, (x0, y0))
                ImageDraw.Draw(main).rectangle([x0 - 2, y0 - 2, x0 + pw + 1, y0 + ph + 1],
                                               outline=(255, 204, 0), width=3)
                pip_pos = (x0, y0)

            photo = ImageTk.PhotoImage(main)
            self._current_photo = photo   # prevent GC

            self.cam_canvas.delete("frame")
            self.cam_canvas.create_image(0, 0, image=photo, anchor=tk.NW, tags="frame")
            self.cam_canvas.delete("rear")
            if full_rear:
                self.cam_canvas.create_text(14, 12, anchor=tk.NW, text="REAR CAMERA",
                                            fill='#ffcc00', font=('Segoe UI', 13, 'bold'),
                                            tags="rear")
            elif pip_pos:
                self.cam_canvas.create_text(pip_pos[0] + 8, pip_pos[1] + 6, anchor=tk.NW,
                                            text="REAR", fill='#ffcc00',
                                            font=('Segoe UI', 10, 'bold'), tags="rear")
            self.cam_canvas.itemconfig(self._no_feed_text, text="")
        except Exception:
            pass

    def _video_log_msg(self, msg):
        """Called from video thread — schedule log append on main thread."""
        self.root.after(0, self._append_video_log, msg)

    def _append_video_log(self, msg):
        try:
            self.video_log.config(state=tk.NORMAL)
            self.video_log.insert(tk.END, msg + "\n")
            self.video_log.see(tk.END)
            # Keep last 100 lines
            lines = int(self.video_log.index('end-1c').split('.')[0])
            if lines > 100:
                self.video_log.delete('1.0', f'{lines - 100}.0')
            self.video_log.config(state=tk.DISABLED)
        except Exception:
            pass

    def _on_canvas_resize(self, event):
        """Reposition placeholder text when canvas is resized."""
        self.cam_canvas.coords(self._no_feed_text, event.width // 2, event.height // 2)

    # ── Recording ───────────────────────────────────────────────────

    def toggle_recording(self):
        if not self.robot.connected:
            messagebox.showwarning("Not Connected", "Connect to robot first!")
            return

        if not self.robot.is_recording:
            self.robot.start_recording()
            self.record_btn.config(text="⏹ STOP", bg='#f39c12', activebackground='#e67e22')
            self.record_status.config(text="🔴 Recording...", fg='#e74c3c')
        else:
            recording = self.robot.stop_recording()
            self.record_btn.config(text="⏺ REC", bg='#e74c3c', activebackground='#c0392b')
            self.record_status.config(text=f"Recorded {len(recording)} moves", fg='#27ae60')
            if recording:
                self.play_btn.config(state=tk.NORMAL)

    def play_recording(self):
        if not self.robot.recording:
            return

        def playback_callback(direction, timestamp):
            self.root.after(0, self.update_direction_label, direction)

        self.robot.play_recording(self.robot.recording, playback_callback)
        self.record_status.config(text="▶ Playing recording...", fg='#3498db')

    def save_recording(self):
        if not self.robot.recording:
            messagebox.showinfo("No Recording", "Record something first!")
            return

        filename = f"recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        filepath = rf"C:\Blinky Bot\{filename}"
        self.robot.save_recording(filepath)
        self.record_status.config(text=f"Saved: {filename}", fg='#27ae60')
        messagebox.showinfo("Saved", f"Recording saved to:\n{filepath}")

    def load_recording(self):
        from tkinter import filedialog
        filepath = filedialog.askopenfilename(
            initialdir=r"C:\Blinky Bot",
            title="Load Recording",
            filetypes=(("JSON files", "*.json"), ("All files", "*.*"))
        )
        if filepath:
            self.robot.recording = self.robot.load_recording(filepath)
            self.record_status.config(text=f"Loaded {len(self.robot.recording)} moves", fg='#27ae60')
            self.play_btn.config(state=tk.NORMAL)

    # ── Robot setup (ID, password, DLL) ─────────────────────────────

    def open_robot_setup(self):
        if self.robot.connected:
            messagebox.showinfo("Disconnect first", "Disconnect before changing the robot's details.")
            return
        win = tk.Toplevel(self.root)
        win.title("Robot setup")
        win.configure(bg='#2d2d2d')
        win.transient(self.root)
        win.resizable(False, False)

        def lbl(text, small=False):
            tk.Label(win, text=text, bg='#2d2d2d', fg='#95a5a6' if small else '#ecf0f1',
                     font=('Segoe UI', 8 if small else 10, '' if small else 'bold'),
                     wraplength=380, justify=tk.LEFT, anchor='w').pack(fill=tk.X, padx=16, pady=(10 if not small else 0, 0))

        def entry(show=None):
            e = tk.Entry(win, width=44, font=('Consolas', 10), bg='#1e1e1e', fg='#ecf0f1',
                         insertbackground='#ecf0f1', relief=tk.FLAT, show=show)
            e.pack(padx=16, pady=(2, 0), ipady=4)
            return e

        lbl("Robot ID (DID)")
        did_e = entry()
        did_e.insert(0, CONFIG["did"])
        lbl("Where is it? Turn the robot over: the ID is printed on the sticker on the bottom "
            "(next to the QR code, often labelled UID or DID). It looks like ABCDE-123456-FGHIJ: "
            "5 letters, 6 digits, 5 letters.", True)
        lbl("Copy it exactly. Watch for look-alikes (O and 0, I and 1) and swapped letters.", True)

        lbl("Robot password (optional - leave empty to try without)")
        pwd_e = entry(show="•")
        pwd_e.insert(0, CONFIG["password"])
        show_var = tk.BooleanVar(value=False)
        tk.Checkbutton(win, text="show", variable=show_var, bg='#2d2d2d', fg='#95a5a6',
                       selectcolor='#1e1e1e', activebackground='#2d2d2d', activeforeground='#ecf0f1',
                       command=lambda: pwd_e.config(show="" if show_var.get() else "•")
                       ).pack(anchor='w', padx=12)

        lbl("PPCS_API.dll")
        dll_e = entry()
        dll_e.insert(0, CONFIG["dll_path"] or find_dll())

        def browse():
            from tkinter import filedialog
            p = filedialog.askopenfilename(title="Find PPCS_API.dll",
                                           filetypes=(("DLL", "*.dll"), ("All files", "*.*")))
            if p:
                dll_e.delete(0, tk.END)
                dll_e.insert(0, p)
        tk.Button(win, text="Browse...", command=browse, bg='#555555', fg='white',
                  relief=tk.FLAT, cursor='hand2').pack(anchor='w', padx=16, pady=(4, 0))
        lbl("Saved only on this computer (blinky_config.json). Never share that file.", True)

        msg = tk.Label(win, text="", bg='#2d2d2d', fg='#e67e22', wraplength=380, justify=tk.LEFT)
        msg.pack(padx=16, pady=(8, 0), anchor='w')

        def save():
            did = did_e.get().strip().upper()
            pwd = pwd_e.get().strip()
            dll = dll_e.get().strip()
            if not did:
                msg.config(text="Enter the robot ID.")
                return
            if not re.fullmatch(r"[A-Z0-9]{3,8}-\d{5,7}-[A-Z0-9]{5,8}", did):
                if not messagebox.askyesno("Check the ID",
                        "That ID doesn't look like ABCDE-123456-FGHIJ. Save it anyway?", parent=win):
                    return
            if not dll or not os.path.isfile(dll):
                msg.config(text="Pick the PPCS_API.dll file.")
                return
            ok, err = load_ppcs(dll) if ppcs is None else (True, "")
            if not ok:
                msg.config(text=err)
                return
            CONFIG.update({"did": did, "password": pwd, "dll_path": dll})
            if not save_config(CONFIG):
                msg.config(text="Couldn't write blinky_config.json (is the folder read-only?).")
                return
            win.destroy()
            self.status_label.config(text="Ready - press CONNECT")

        row = tk.Frame(win, bg='#2d2d2d')
        row.pack(pady=14)
        tk.Button(row, text="SAVE", command=save, bg='#27ae60', fg='white', width=12,
                  relief=tk.FLAT, font=('Segoe UI', 10, 'bold'), cursor='hand2').pack(side=tk.LEFT, padx=4)
        tk.Button(row, text="Cancel", command=win.destroy, bg='#555555', fg='white', width=10,
                  relief=tk.FLAT, cursor='hand2').pack(side=tk.LEFT, padx=4)
        win.grab_set()

    # ── Connection ──────────────────────────────────────────────────

    def toggle_connection(self):
        if not self.robot.connected:
            self.connect_btn.config(state='disabled', text="⏳ CONNECTING...")
            self.root.update()

            success, msg = self.robot.connect()

            if success:
                self.status_label.config(text="Connected")
                self.status_dot.config(fg='#27ae60')
                self.connect_btn.config(text="🔌 DISCONNECT", bg='#e74c3c',
                                        activebackground='#c0392b', state='normal')
            else:
                self.status_label.config(text=f"Error: {msg}")
                self.connect_btn.config(text="🔌 CONNECT", state='normal')
        else:
            self.robot.disconnect()
            self.status_label.config(text="Disconnected")
            self.status_dot.config(fg='#e74c3c')
            self.direction_label.config(text="STOP")
            self.connect_btn.config(text="🔌 CONNECT", bg='#27ae60',
                                    activebackground='#229954')

    # ── Keyboard / Controller ───────────────────────────────────────

    def on_key_press(self, event):
        if isinstance(event.widget, tk.Entry):
            return
        key = event.char.lower() if event.char else event.keysym.lower()

        if event.keysym == 'F11':
            self.toggle_fullscreen()
            return
        if event.keysym == 'Escape' and self.fullscreen:
            self.toggle_fullscreen()
            return
        if key == 'b':                             # hold B for the full rear camera
            self.set_rear_hold(True)
            return

        if key == 't':                             # hold T to talk through the robot
            if not self._talk_key:
                self._talk_key = True
                self.start_talk()
            return

        if key in ('r', 'f'):                      # camera tilt: R = up, F = down
            if key not in self.tilt_keys:
                self.tilt_keys.add(key)
                self.robot.tilt(TILT_UP if key == 'r' else TILT_DOWN)
            return

        direction_map = {
            'w': FORWARD, 'up': FORWARD,
            's': BACKWARD, 'down': BACKWARD,
            'a': LEFT, 'left': LEFT,
            'd': RIGHT, 'right': RIGHT
        }

        if key in direction_map and key not in self.keys_pressed:
            self.keys_pressed.add(key)
            self.move_robot(direction_map[key])
        elif key == 'x':
            self.robot.stop()
            self.robot.tilt(0)
            self.update_direction_label(STOP)

    def on_key_release(self, event):
        if isinstance(event.widget, tk.Entry):
            return
        key = event.char.lower() if event.char else event.keysym.lower()


        if key == 'b':
            self.set_rear_hold(False)
            return

        if key == 't':
            self._talk_key = False
            self.stop_talk()
            return

        if key in ('r', 'f'):
            self.tilt_keys.discard(key)
            if not self.tilt_keys:
                self.robot.tilt(0)
            return
        if key in self.keys_pressed:
            self.keys_pressed.discard(key)
            if not self.keys_pressed:
                self.robot.stop()
                self.update_direction_label(STOP)

    def on_button_press(self, direction):
        self.move_robot(direction)

    def on_button_release(self, direction):
        if direction != STOP:
            self.robot.stop()
            self.update_direction_label(STOP)

    def move_robot(self, direction):
        if self.robot.connected:
            self.robot.move(direction)
            self.update_direction_label(direction)

    def update_direction_label(self, direction):
        self.reversing = (direction == BACKWARD)   # reversing: rear camera pops up top-right
        self.direction_label.config(text=DIRECTION_NAMES.get(direction, "UNKNOWN"))

    def poll_joystick(self):
        deadzone = 0.3
        last_direction = STOP
        last_tilt = 0
        prev = {}

        while True:
            try:
                pygame.event.pump()
                js = self.joystick

                # buttons + d-pad -> mapped actions (works even before CONNECT)
                now = {i: bool(js.get_button(i)) for i in range(js.get_numbuttons())}
                if js.get_numhats() > 0:
                    hx, hy = js.get_hat(0)
                    now[HAT_UP] = (hy == 1)
                    now[HAT_DOWN] = (hy == -1)
                    now[HAT_LEFT] = (hx == -1)
                    now[HAT_RIGHT] = (hx == 1)
                for i, down in now.items():
                    if down != prev.get(i, False):
                        self._pad_button(i, down)
                prev = now

                if self.robot.connected:
                    x_axis = js.get_axis(0)
                    y_axis = js.get_axis(1)

                    direction = STOP
                    if abs(y_axis) > deadzone or abs(x_axis) > deadzone:
                        if abs(y_axis) > abs(x_axis):
                            direction = BACKWARD if y_axis > 0 else FORWARD
                        else:
                            direction = RIGHT if x_axis > 0 else LEFT

                    if direction != last_direction:
                        self.robot.move(direction)
                        self.root.after(0, self.update_direction_label, direction)
                        last_direction = direction

                    # Right stick up/down (or mapped buttons) = camera tilt
                    ry = js.get_axis(3) if js.get_numaxes() > 3 else 0
                    tdir = 0
                    if ry < -deadzone:
                        tdir = TILT_UP
                    elif ry > deadzone:
                        tdir = TILT_DOWN
                    if tdir == 0:
                        if self._btn_tilt_state["tilt_up"]:
                            tdir = TILT_UP
                        elif self._btn_tilt_state["tilt_down"]:
                            tdir = TILT_DOWN
                    if tdir != last_tilt:
                        self.robot.tilt(tdir)
                        last_tilt = tdir
                else:
                    last_direction = STOP
                    last_tilt = 0
            except Exception:
                pass

            time.sleep(0.05)

    def on_close(self):
        if self.speaker:
            self.speaker.stop()
        if self.video_running and self.video:
            self.video.stop()
        if self.robot.connected:
            self.robot.disconnect()
        self.root.destroy()


# ══════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    if PYGAME_AVAILABLE:
        print("🎮 Pygame loaded - Xbox controller support enabled")
    else:
        print("⚠️  Pygame not found - controller will work with keyboard only")

    if not PIL_AVAILABLE:
        print("⚠️  Pillow not found - install with: pip install pillow")
        print("   Video display will not work without it")

    if not CV2_AVAILABLE:
        print("ℹ️  OpenCV not found - install with: pip install opencv-python numpy")
        print("   JPEG frames will still display if robot sends them")

    root = tk.Tk()
    dll = find_dll()
    if dll:
        ok, err = load_ppcs(dll)
        if not ok:
            messagebox.showerror("PPCS_API.dll", err)
    app = RobotControllerGUI(root)
    if ppcs is None or not CONFIG["did"]:
        root.after(400, app.open_robot_setup)      # first run: ask for the robot details
    root.mainloop()