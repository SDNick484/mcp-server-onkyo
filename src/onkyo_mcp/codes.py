"""eISCP command codes and the names the tools use for them. Pure data, no I/O.

Each table pairs a `Literal` (what the model sees: it becomes a JSON Schema
enum, so the model can only pick one of these names) with a dict of codes
(what is sent). tests/test_protocol.py checks the two stay in sync.

Codes marked ``# ASSUMPTION <id>`` are not confirmed on hardware; see
assumptions.py.
"""

from __future__ import annotations

import math
import re
from typing import Literal

from typing_extensions import TypedDict

# Input selector (SLI) codes, named after the TX-NR7100/6050 front-panel labels.
# ASSUMPTION O-SOURCE-CODES
# The Literal type becomes a JSON Schema "enum", so the model can only pick
# one of these names. Keep the two in sync.
Source = Literal[
    "bd-dvd",
    "game",
    "cbl-sat",
    "strm-box",
    "pc",
    "aux",
    "tv",
    "phono",
    "cd",
    "fm",
    "am",
    "net",
    "bluetooth",
    "same-as-main",
]
SOURCE_CODES: dict[str, str] = {
    "bd-dvd": "10",
    "game": "02",
    "cbl-sat": "01",
    "strm-box": "11",
    "pc": "05",
    "aux": "03",
    "tv": "12",
    "phono": "22",
    "cd": "23",
    "fm": "24",
    "am": "25",
    "net": "2B",
    "bluetooth": "2E",
    "same-as-main": "80",  # zones 2/3 only: play whatever the main zone plays
}
# Reverse lookup, for turning the receiver's replies back into names
CODE_SOURCES = {code: name for name, code in SOURCE_CODES.items()}

# Listening mode (LMD) codes. Reading and setting are separate tables:
#
# - CODE_MODES names every code the receiver can report, so status never shows
#   a raw LMD code for a mode that is in the table. It covers aioonkyo 0.4.0's
#   `ListeningModeParam` (read as data, not imported) plus what onkyo-eiscp
#   has. Where a code has an older and a newer meaning, the name is the 2021
#   model's (80 = Dolby Surround, 82 = DTS Neural:X, 03 = Game-RPG, 06 =
#   Game-Rock, 0E = Game-Sports); an alias in a comment is the other meaning.
# - ListeningMode and MODE_CODES are the modes onkyo_set_listening_mode offers.
#   They are a subset: only modes a 2021 or later model has. A model that has
#   not got one answers N/A, which the tool reports. Add a mode here only after
#   it is in the read table, and name it the same.
# ASSUMPTION O-LMD-CODES
ListeningMode = Literal[
    "stereo",
    "direct",
    "pure-audio",
    "all-ch-stereo",
    "full-mono",
    "theater-dimensional",
    "dolby-surround",
    "dts-neural-x",
    "dts-virtual-x",
    "straight-decode",
    "game-rpg",
    "game-action",
    "game-rock",
    "game-sports",
]
MODE_CODES: dict[str, str] = {
    "stereo": "00",
    "direct": "01",
    "pure-audio": "11",
    "all-ch-stereo": "0C",
    "full-mono": "13",
    "theater-dimensional": "0D",
    "dolby-surround": "80",
    "dts-neural-x": "82",
    "dts-virtual-x": "17",
    "straight-decode": "40",
    "game-rpg": "03",
    "game-action": "05",
    "game-rock": "06",
    "game-sports": "0E",
}
CODE_MODES: dict[str, str] = {
    "00": "stereo",
    "01": "direct",
    "02": "surround",
    "03": "game-rpg",  # older models: Film
    "04": "thx",
    "05": "game-action",  # older models: Action
    "06": "game-rock",  # older models: Musical
    "07": "mono-movie",
    "08": "orchestra",  # also Classical
    "09": "unplugged",
    "0A": "studio-mix",  # also Entertainment Show
    "0B": "tv-logic",  # also Drama
    "0C": "all-ch-stereo",  # also Extended Stereo
    "0D": "theater-dimensional",  # also Front Stage Surround
    "0E": "game-sports",  # older models: Enhanced 7 / Sports
    "0F": "mono",
    "11": "pure-audio",  # also Pure Direct
    "12": "multiplex",
    "13": "full-mono",  # also Mono Music
    "14": "dolby-virtual",  # also Surround Enhancer
    "15": "dts-surround-sensation",
    "16": "audyssey-dsx",
    "17": "dts-virtual-x",  # not in onkyo-eiscp
    "1F": "whole-house",  # also Multi Zone Music
    "23": "stage-japan",  # Japan genre control
    "25": "action-japan",
    "26": "music-japan",
    "2E": "sports-japan",
    "40": "straight-decode",  # also 5.1 Ch Surround
    "41": "dolby-ex-dts-es",
    "42": "thx-cinema",
    "43": "thx-surround-ex",
    "44": "thx-music",
    "45": "thx-games",
    "50": "thx-u2-s2-i-s-cinema",
    "51": "thx-u2-s2-i-s-music",
    "52": "thx-u2-s2-i-s-games",
    "80": "dolby-surround",  # older models: PLII/PLIIx Movie
    "81": "pliix-music",
    "82": "dts-neural-x",  # older models: Neo:6 / Neo:X Cinema
    "83": "neo-x-music",
    "84": "dolby-surround-thx-cinema",  # older models: PLII/PLIIx THX Cinema
    "85": "dts-neural-x-thx-cinema",  # older models: Neo:6 / Neo:X THX Cinema
    "86": "pliix-game",
    "87": "neural-surr",
    "88": "neural-thx-surround",
    "89": "dolby-surround-thx-games",
    "8A": "dts-neural-x-thx-games",
    "8B": "dolby-surround-thx-music",
    "8C": "dts-neural-x-thx-music",
    "8D": "neural-thx-cinema",
    "8E": "neural-thx-music",
    "8F": "neural-thx-games",
    "90": "pliiz-height",
    "91": "neo6-cinema-dts-surround-sensation",
    "92": "neo6-music-dts-surround-sensation",
    "93": "neural-digital-music",
    "94": "pliiz-height-thx-cinema",
    "95": "pliiz-height-thx-music",
    "96": "pliiz-height-thx-games",
    "97": "pliiz-height-thx-u2-s2-cinema",
    "98": "pliiz-height-thx-u2-s2-music",
    "99": "pliiz-height-thx-u2-s2-games",
    "9A": "neo-x-game",
    "A0": "pliix-movie-audyssey-dsx",
    "A1": "pliix-music-audyssey-dsx",
    "A2": "pliix-game-audyssey-dsx",
    "A3": "neo6-cinema-audyssey-dsx",
    "A4": "neo6-music-audyssey-dsx",
    "A5": "neural-surround-audyssey-dsx",
    "A6": "neural-digital-music-audyssey-dsx",
    "A7": "dolby-ex-audyssey-dsx",
    "FF": "auto-surround",
}

# Network services (NSV codes): the services the Onkyo Controller app offers
# for a TX-NR6050/7100, plus TuneIn and the music server (DLNA), which both
# receivers list though the app doesn't show them. Codes as the receivers
# list them in their own description (NRIQSTN, <netservicelist>);
# onkyo-eiscp's tables have TIDAL as 19, AirPlay as 18 and no Amazon Music.
# All verified on a TX-NR6050. Most must be signed in on the receiver first.
# ASSUMPTION O-NSV-CODES
NetService = Literal["pandora", "spotify", "deezer", "tidal", "amazon-music", "airplay", "tunein", "music-server"]
NET_SERVICE_CODES: dict[str, str] = {
    "pandora": "04",
    "spotify": "0A",
    "deezer": "12",
    "tidal": "1B",
    "amazon-music": "1C",
    "airplay": "44",
    "tunein": "0E",
    "music-server": "00",
}
CODE_NET_SERVICES = {code: name for name, code in NET_SERVICE_CODES.items()}
# Other sources the network player can be playing (NMS service icons; AirPlay
# shows as 18 there even though it is selected as 44)
CODE_NET_SERVICES |= {"18": "airplay", "F0": "usb", "F1": "usb", "F4": "bluetooth"}
# NST play state: first character of the reply ("Pxx1" = playing). ASSUMPTION O-PLAY-STATE
PLAY_STATES = {"P": "playing", "p": "paused", "S": "stopped", "F": "fast-forward", "R": "rewind", "E": "end"}

# Zones 2 and 3 drive speakers in other rooms. Each zone has its own power,
# volume, mute and input, with its own 3-letter command for each. Volumes and
# input codes use the same scale and table as the main zone.
# ASSUMPTION O-ZONE2-CODES, O-ZONE3-CODES
Zone = Literal["main", "zone2", "zone3"]
ZONE_CODES: dict[str, dict[str, str]] = {
    "main": {"power": "PWR", "volume": "MVL", "mute": "AMT", "input": "SLI"},
    "zone2": {"power": "ZPW", "volume": "ZVL", "mute": "ZMT", "input": "SLZ"},
    "zone3": {"power": "PW3", "volume": "VL3", "mute": "MT3", "input": "SL3"},
}
ZONE_LABELS = {"main": "Main zone", "zone2": "Zone 2", "zone3": "Zone 3"}


# --- volume -------------------------------------------------------------------
# Volumes are hex raw steps. With 2 steps per display unit (2021+ models,
# ASSUMPTION O-VOLUME-STEPS),
# raw 0x00-0xC8 is 0.0-100.0 on the front panel: "50" -> 80 raw -> 40.0.
def raw_to_volume(raw: str, steps: int) -> float:
    return int(raw, 16) / steps


def to_steps(volume: float, steps: int) -> int:
    """The nearest raw step, halves rounding up: 30.25 -> 61 (30.5), 30.75 -> 62 (31.0).

    Not round(): Python rounds halves to the nearest *even* number, so 30.25
    became 30.0 but 30.75 became 31.0, which reads as random to a person.
    The small epsilon absorbs float error (30.25 * 2 can be 60.49999...).
    """
    return math.floor(volume * steps + 0.5 + 1e-9)


def cap_steps(cap: float, steps: int) -> int:
    """The highest raw step at or below the cap. Snapping *down* keeps a cap
    that isn't on the step grid (60.3) from being exceeded by rounding (60.5)."""
    return math.floor(cap * steps + 1e-9)


def volume_to_raw(volume: float, steps: int, cap: float = 100.0) -> str:
    """Display volume -> raw hex, clamped to 0..cap: 40.0 -> "50" with 2 steps.
    :02X is the two-digit uppercase hex the receiver expects."""
    return f"{max(0, min(to_steps(volume, steps), cap_steps(cap, steps))):02X}"


# --- setup queries ------------------------------------------------------------
# The receiver's setup menu is readable over eISCP through 4-character commands
# starting with a lowercase "s" (sAPC power, sCFC speakers, sVLC volume). Each
# reply is fields of a 2-character key and a 3-character value, back to back:
# "sAPCST000AP000..." is ST=000, AP=000, ... The TX-NR7100's sVLC has a field
# (VD) the TX-NR6050's doesn't, so a reply is read by key, never by position.
# ASSUMPTION O-SETUP-QUERIES
SETUP_QUERIES = ("sAPC", "sCFC", "sVLC")
_SETUP_FIELDS = re.compile(r"(?:[A-Z][A-Z0-9].{3})+")


def parse_setup_reply(value: str) -> dict[str, str]:
    """The value after the 4-character command, as {key: value}:
    "ST000NS001" -> {"ST": "000", "NS": "001"}. Anything that isn't whole
    5-character fields (an "N/A", an empty or cut-off reply) gives {}."""
    if not _SETUP_FIELDS.fullmatch(value):
        return {}
    return {value[i : i + 2]: value[i + 2 : i + 5] for i in range(0, len(value), 5)}


# --- audio and video signal information (IFA, IFV) ---------------------------------------
# ASSUMPTION O-SIGNAL-INFO
# IFAQSTN and IFVQSTN answer with comma-separated text and a trailing comma:
#   IFA: audio input port, input signal format, input frequency, input channels, listening
#        mode, output channels, output frequency, precision quartz lock system, auto phase
#        control delay, auto phase control phase, upmix mode (at most 11 fields)
#   IFV: video input port, input resolution, input color schema, input color depth, video
#        output port, output resolution, output color schema, output color depth, picture
#        mode, input HDR (at most 10 fields)
# The text is whatever the receiver shows on its own display, so it is passed through
# unchanged. A field the receiver left out is None; one it sent empty is "".
# Fewer fields than listed are normal (trailing ones missing), so the parsers fill
# the rest with None instead of failing.
class AudioSignal(TypedDict):
    audio_input_port: str | None
    input_signal_format: str | None
    input_frequency: str | None
    input_channels: str | None
    listening_mode: str | None  # the receiver's own text, unlike the LMD name in the zone status
    output_channels: str | None
    output_frequency: str | None
    precision_quartz_lock_system: str | None
    auto_phase_control_delay: str | None
    auto_phase_control_phase: str | None
    upmix_mode: str | None


class VideoSignal(TypedDict):
    video_input_port: str | None
    input_resolution: str | None
    input_color_schema: str | None
    input_color_depth: str | None
    video_output_port: str | None
    output_resolution: str | None
    output_color_schema: str | None
    output_color_depth: str | None
    picture_mode: str | None
    input_hdr: str | None


def _signal_fields(reply: str, count: int) -> list[str | None] | None:
    """The reply's comma-separated fields, `count` of them: extra ones are dropped, missing
    ones are None. None for a reply that carries nothing ("", "N/A", or only commas)."""
    if reply in ("", "N/A"):
        return None
    parts = reply.split(",")
    if parts[-1] == "":
        parts.pop()  # the trailing comma
    if not any(parts):
        return None
    fields: list[str | None] = list(parts[:count])
    return fields + [None] * (count - len(fields))


def parse_audio_info(reply: str) -> AudioSignal | None:
    """The value of an IFA reply as named fields, or None when it says nothing."""
    f = _signal_fields(reply, 11)
    if f is None:
        return None
    return AudioSignal(
        audio_input_port=f[0],
        input_signal_format=f[1],
        input_frequency=f[2],
        input_channels=f[3],
        listening_mode=f[4],
        output_channels=f[5],
        output_frequency=f[6],
        precision_quartz_lock_system=f[7],
        auto_phase_control_delay=f[8],
        auto_phase_control_phase=f[9],
        upmix_mode=f[10],
    )


def parse_video_info(reply: str) -> VideoSignal | None:
    """The value of an IFV reply as named fields, or None when it says nothing."""
    f = _signal_fields(reply, 10)
    if f is None:
        return None
    return VideoSignal(
        video_input_port=f[0],
        input_resolution=f[1],
        input_color_schema=f[2],
        input_color_depth=f[3],
        video_output_port=f[4],
        output_resolution=f[5],
        output_color_schema=f[6],
        output_color_depth=f[7],
        picture_mode=f[8],
        input_hdr=f[9],
    )
