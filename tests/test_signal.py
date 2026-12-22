"""The audio and video signal in onkyo_get_status (IFA, IFV). ASSUMPTION O-SIGNAL-INFO.

The parsers are pure, so they are tested on their own. The status tests use the fake
receiver, including its fault switch: a receiver that never answers IFA/IFV must not
make the status fail, and must cost one short timeout, not one per query.
"""

from __future__ import annotations

import time

import pytest
from mcp import Client

from onkyo_mcp import server
from onkyo_mcp.codes import parse_audio_info, parse_video_info
from onkyo_mcp.sim.fake_receiver import FakeReceiver, make

from .conftest import settings_for

# --- the parsers -------------------------------------------------------------------------

FULL_AUDIO = "HDMI 1,Dolby TrueHD,48 kHz,7.1 ch,Dolby Surround,5.1.2 ch,48 kHz,On,12 ms,Normal,Dolby Surround,"
FULL_VIDEO = "HDMI 2,3840x2160 60Hz,RGB,8bit,HDMI MAIN,3840x2160 60Hz,RGB,8bit,Through,HDR10,"


def test_audio_full_reply_names_every_field():
    assert parse_audio_info(FULL_AUDIO) == {
        "audio_input_port": "HDMI 1",
        "input_signal_format": "Dolby TrueHD",
        "input_frequency": "48 kHz",
        "input_channels": "7.1 ch",
        "listening_mode": "Dolby Surround",
        "output_channels": "5.1.2 ch",
        "output_frequency": "48 kHz",
        "precision_quartz_lock_system": "On",
        "auto_phase_control_delay": "12 ms",
        "auto_phase_control_phase": "Normal",
        "upmix_mode": "Dolby Surround",
    }


def test_video_full_reply_names_every_field():
    assert parse_video_info(FULL_VIDEO) == {
        "video_input_port": "HDMI 2",
        "input_resolution": "3840x2160 60Hz",
        "input_color_schema": "RGB",
        "input_color_depth": "8bit",
        "video_output_port": "HDMI MAIN",
        "output_resolution": "3840x2160 60Hz",
        "output_color_schema": "RGB",
        "output_color_depth": "8bit",
        "picture_mode": "Through",
        "input_hdr": "HDR10",
    }


def test_a_short_reply_leaves_the_missing_trailing_fields_none():
    audio = parse_audio_info("HDMI 1,PCM,48 kHz,2 ch,")
    assert audio is not None
    assert (audio["audio_input_port"], audio["input_channels"]) == ("HDMI 1", "2 ch")
    assert audio["listening_mode"] is None and audio["upmix_mode"] is None
    video = parse_video_info("HDMI 1,1920x1080 60Hz,")
    assert video is not None
    assert video["input_resolution"] == "1920x1080 60Hz" and video["input_hdr"] is None


def test_an_empty_field_is_kept_as_the_receiver_sent_it():
    audio = parse_audio_info("Analog,,,,Stereo,,,,,,,")
    assert audio is not None
    assert audio["input_signal_format"] == "" and audio["listening_mode"] == "Stereo"
    assert audio["upmix_mode"] == ""


def test_a_missing_trailing_comma_is_tolerated():
    audio = parse_audio_info("HDMI 1,PCM")
    assert audio is not None and audio["input_signal_format"] == "PCM"


def test_text_is_passed_through_unchanged():
    audio = parse_audio_info(" HDMI 1 ,Dolby® TrueHD,")
    assert audio is not None
    assert audio["audio_input_port"] == " HDMI 1 " and audio["input_signal_format"] == "Dolby® TrueHD"


def test_more_fields_than_listed_are_ignored():
    audio = parse_audio_info(FULL_AUDIO + "extra,more,")
    assert audio is not None and audio["upmix_mode"] == "Dolby Surround"
    video = parse_video_info(FULL_VIDEO + "extra,")
    assert video is not None and video["input_hdr"] == "HDR10"


@pytest.mark.parametrize("reply", ["", "N/A", ",", ",,,,,"])
def test_a_reply_with_nothing_in_it_is_none(reply):
    assert parse_audio_info(reply) is None
    assert parse_video_info(reply) is None


# --- the status --------------------------------------------------------------------------


async def status_of(fake: FakeReceiver, configure, args: dict | None = None, **settings: object):
    """onkyo_get_status's only receiver, and how long the call took."""
    configure(settings_for(fake, **settings))
    async with Client(server.mcp) as c:
        started = time.monotonic()
        result = await c.call_tool("onkyo_get_status", args or {})
        elapsed = time.monotonic() - started
    assert not result.is_error
    (r,) = result.structured_content["receivers"]
    return r, {z["zone"]: z for z in r["zones"]}, elapsed


@pytest.mark.anyio
@pytest.mark.parametrize("model", ["TX-NR6050", "TX-NR7100"])
async def test_both_profiles_report_the_signal(configure, model):
    fake = await make(model).start()
    try:
        _, zones, _ = await status_of(fake, configure)
    finally:
        await fake.stop()
    signal = zones["main"]["signal"]
    assert signal["audio"]["output_channels"] in ("5.1.2 ch", "5.2.4 ch")
    assert signal["video"]["output_resolution"].startswith(("3840x2160", "1920x1080"))
    assert "IFAQSTN" in fake.received and "IFVQSTN" in fake.received
    assert zones["zone2"]["signal"] is None  # only the main zone has one


@pytest.mark.anyio
async def test_the_signal_is_passed_through_as_the_receiver_sent_it(fake, configure):
    fake.state["IFA"] = "HDMI 3,DTS:X MSTR,96 kHz,7.1 ch,DTS Neural:X,5.1.2 ch,96 kHz,"
    _, zones, _ = await status_of(fake, configure)
    audio = zones["main"]["signal"]["audio"]
    assert audio["input_signal_format"] == "DTS:X MSTR" and audio["listening_mode"] == "DTS Neural:X"
    assert audio["upmix_mode"] is None  # the reply stopped after seven fields


@pytest.mark.anyio
async def test_a_receiver_that_answers_na_gets_signal_null(fake, configure):
    fake.state["IFA"], fake.state["IFV"] = "N/A", "N/A"
    r, zones, _ = await status_of(fake, configure)
    assert zones["main"]["signal"] is None and r["reachable"] is True


@pytest.mark.anyio
async def test_an_older_model_that_does_not_know_the_queries_gets_signal_null(fake, configure):
    del fake.state["IFA"], fake.state["IFV"]  # the fake answers an unknown command with N/A
    _, zones, _ = await status_of(fake, configure)
    assert zones["main"]["signal"] is None


@pytest.mark.anyio
async def test_one_half_alone_is_still_reported(fake, configure):
    fake.state["IFV"] = "N/A"
    _, zones, _ = await status_of(fake, configure)
    signal = zones["main"]["signal"]
    assert signal["video"] is None and signal["audio"]["input_signal_format"] == "Dolby TrueHD + Dolby Atmos"


@pytest.mark.anyio
async def test_it_is_not_asked_while_the_main_zone_is_in_standby(fake, configure):
    fake.state["PWR"] = "00"
    r, zones, _ = await status_of(fake, configure)
    assert zones["main"]["power"] == "standby" and zones["main"]["signal"] is None
    assert "IFAQSTN" not in fake.received and "IFVQSTN" not in fake.received


@pytest.mark.anyio
async def test_it_is_not_asked_for_another_zone(fake, configure):
    fake.state["ZPW"] = "01"
    _, zones, _ = await status_of(fake, configure, {"zone": "zone2"})
    assert list(zones) == ["zone2"] and zones["zone2"]["signal"] is None
    assert "IFAQSTN" not in fake.received


# The timeout is short so these stay quick; the claim is about its multiples.
TIMEOUT = 0.5


@pytest.mark.anyio
async def test_a_silent_receiver_costs_one_timeout_and_the_status_still_works(fake, configure):
    _, baseline_zones, baseline = await status_of(fake, configure, timeout=TIMEOUT)
    fake.received.clear()
    fake.faults.silent |= {"IFA", "IFV"}
    r, zones, elapsed = await status_of(fake, configure, timeout=TIMEOUT)
    assert zones["main"]["signal"] is None
    # Everything else is as before, including the zones queried after the silence
    assert {k: v for k, v in zones["main"].items() if k != "signal"} == {
        k: v for k, v in baseline_zones["main"].items() if k != "signal"
    }
    assert zones["zone2"] == baseline_zones["zone2"] and r["reachable"] is True
    # One timeout, not two: IFV is not asked after IFA got no answer
    assert "IFAQSTN" in fake.received and "IFVQSTN" not in fake.received
    assert TIMEOUT * 0.8 <= elapsed - baseline < TIMEOUT * 1.6, (elapsed, baseline)


@pytest.mark.anyio
async def test_only_video_silent_keeps_the_audio_and_costs_one_timeout(fake, configure):
    _, _, baseline = await status_of(fake, configure, timeout=TIMEOUT)
    fake.faults.silent.add("IFV")
    _, zones, elapsed = await status_of(fake, configure, timeout=TIMEOUT)
    signal = zones["main"]["signal"]
    assert signal["video"] is None and signal["audio"] is not None
    assert TIMEOUT * 0.8 <= elapsed - baseline < TIMEOUT * 1.6, (elapsed, baseline)


@pytest.mark.anyio
async def test_the_wait_is_capped_even_with_a_long_timeout(fake, configure):
    fake.faults.silent |= {"IFA", "IFV"}
    _, zones, elapsed = await status_of(fake, configure, timeout=30.0)
    assert zones["main"]["signal"] is None
    assert elapsed < server.SIGNAL_TIMEOUT + 2.0, elapsed


@pytest.mark.anyio
async def test_a_garbled_reply_does_not_fail_the_status(fake, configure):
    fake.faults.garble |= {"IFA"}
    r, zones, _ = await status_of(fake, configure, timeout=TIMEOUT)
    assert r["reachable"] is True and zones["main"]["signal"] is None
    assert zones["zone2"]["power"] == "standby"


@pytest.mark.anyio
async def test_a_dropped_connection_does_not_fail_the_status(fake, configure):
    fake.faults.drop_after = 1  # hangs up after every command
    r, zones, _ = await status_of(fake, configure, timeout=TIMEOUT)
    assert r["reachable"] is True and zones["main"]["power"] == "on"
