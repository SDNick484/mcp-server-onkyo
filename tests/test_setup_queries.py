"""The setup-block queries doctor sends (sAPC, sCFC, sVLC) and what it makes of the replies.

Replies are the ones seen on a TX-NR6050 and a TX-NR7100 on 2026-12-05.
ASSUMPTION O-SETUP-QUERIES, O-SETUP-POWER, O-SETUP-SPEAKERS, O-SETUP-VOLUME
"""

from __future__ import annotations

import pytest

from onkyo_mcp import eiscp
from onkyo_mcp.codes import parse_setup_reply
from onkyo_mcp.doctor import render, run_doctor, setup_checks

from .conftest import settings_for

# --- the parser ---------------------------------------------------------------------------
# The part of each reply after the 4-character command, as request() returns it
NR6050 = {
    "sAPC": "ST000AP000HT000PO001NS001WU001",
    "sCFC": "SC512SW001H1TMDH2RHIZS001ZP000SB000BA000IM004",
    "sVLC": "ML-ooMVOFFPVLSTHP000",
}
NR7100 = {
    "sAPC": "ST000AP000HT000PO001NS001WU001",
    "sCFC": "SC514SW001H1TFRH2TREZS000ZP000SB000BA000IM006",
    "sVLC": "VDABSML-ooMV176PVLSTHP000",
}


def test_parser_reads_the_tx_nr6050_replies():
    assert parse_setup_reply(NR6050["sAPC"]) == {
        "ST": "000",
        "AP": "000",
        "HT": "000",
        "PO": "001",
        "NS": "001",
        "WU": "001",
    }
    assert parse_setup_reply(NR6050["sCFC"])["SC"] == "512"
    assert parse_setup_reply(NR6050["sCFC"])["ZS"] == "001"
    assert parse_setup_reply(NR6050["sVLC"]) == {"ML": "-oo", "MV": "OFF", "PV": "LST", "HP": "000"}


def test_parser_reads_the_tx_nr7100_replies_by_key():
    assert parse_setup_reply(NR7100["sAPC"]) == parse_setup_reply(NR6050["sAPC"])
    assert parse_setup_reply(NR7100["sCFC"])["ZS"] == "000"
    vol = parse_setup_reply(NR7100["sVLC"])
    # The extra VD field shifts every position after it; the keys still find their values
    assert vol == {"VD": "ABS", "ML": "-oo", "MV": "176", "PV": "LST", "HP": "000"}


@pytest.mark.parametrize("bad", ["", "N/A", "ST000AP00", "ST000X", "st000ap000"])
def test_parser_gives_nothing_for_a_malformed_reply(bad):
    assert parse_setup_reply(bad) == {}


# --- the trap in Connection.request ------------------------------------------------------
@pytest.mark.anyio
async def test_expect_must_be_the_whole_four_character_command(fake):
    async with await eiscp.Connection.open(fake.host, fake.port, 0.5) as conn:
        assert await conn.request("sAPCQSTN", "sAPC", 0.5) == NR6050["sAPC"]
        # With the usual 3-character prefix "CQSTN" looks like a value we sent, so the
        # query is taken for a setter and its reply, which doesn't echo it, is skipped
        with pytest.raises(TimeoutError):
            await conn.request("sAPCQSTN", "sAP", 0.3)


# --- doctor against the simulator -----------------------------------------------------------
async def doctor(*fakes):
    report = await run_doctor(settings_for(*fakes), timeout=0.3)
    return report, {c.step: c for c in report.receivers[0].checks}


@pytest.mark.anyio
async def test_doctor_reports_the_tx_nr6050_setup(fake):
    report, checks = await doctor(fake)
    assert report.ok
    assert checks["standby"].ok and not checks["standby"].warn and "NS001" in checks["standby"].detail
    assert "assigned to Zone 2" in checks["speakers"].detail
    assert "MV=OFF" in checks["volume"].detail and "PV=LST" in checks["volume"].detail
    assert {"sAPCQSTN", "sCFCQSTN", "sVLCQSTN"} <= set(fake.received)


@pytest.mark.anyio
async def test_doctor_reports_the_tx_nr7100_setup(fake2):
    report, checks = await doctor(fake2)
    assert report.ok
    assert "no speakers are assigned to Zone 2" in checks["speakers"].detail
    assert "MV=176" in checks["volume"].detail  # raw: not converted


@pytest.mark.anyio
async def test_network_standby_off_is_a_warning_with_a_hint(fake):
    fake.setup["sAPC"] = fake.setup["sAPC"].replace("NS001", "NS000")
    report, checks = await doctor(fake)
    assert checks["standby"].warn and "NS000" in checks["standby"].detail
    assert "setup menu" in checks["standby"].hint and "step 14" in checks["standby"].hint
    assert report.ok  # a warning, not a failure
    text = render(report)
    assert "!  standby" in text and "OK" in text.splitlines()[-1]


@pytest.mark.anyio
async def test_zone_speakers_assigned_or_not_is_never_a_failure(fake):
    fake.setup["sCFC"] = fake.setup["sCFC"].replace("ZS001", "ZS000")
    report, checks = await doctor(fake)
    assert "no speakers are assigned" in checks["speakers"].detail
    assert checks["speakers"].ok and not checks["speakers"].warn and report.ok


@pytest.mark.anyio
async def test_silent_receiver_skips_the_setup_checks(fake):
    fake.faults.silent_setup = True
    report, checks = await doctor(fake)
    assert report.ok
    for step in ("standby", "speakers", "volume"):
        assert checks[step].ok and checks[step].detail.startswith("skipped: no reply")
    assert checks["zones"].ok  # the checks after them still ran


@pytest.mark.anyio
async def test_older_model_answering_na_is_skipped_too(fake):
    fake.setup.clear()  # no such command: the fake answers N/A, as an unknown one does
    report, checks = await doctor(fake)
    assert report.ok and checks["standby"].detail.startswith("skipped")


@pytest.mark.anyio
async def test_dump_includes_the_raw_setup_replies(fake, tmp_path):
    import json

    await run_doctor(settings_for(fake, names=("Den",)), timeout=0.3, dump=tmp_path)
    raw = json.loads((tmp_path / "Den.json").read_text())
    assert raw["setup"] == NR6050


def test_setup_checks_skip_a_reply_without_the_field():
    checks = {c.step: c for c in setup_checks({"sAPC": "ST000", "sCFC": "SC512", "sVLC": None})}
    assert checks["standby"].detail.startswith("skipped") and checks["speakers"].detail.startswith("skipped")
    assert checks["volume"].detail.startswith("skipped")
