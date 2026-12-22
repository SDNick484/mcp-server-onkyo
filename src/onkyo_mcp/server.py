"""MCP tools for Onkyo receivers.

How a decorated function becomes a tool (same as the sibling projects):
  - ``@mcp.tool()`` registers it; it then appears in the client's ``tools/list``.
  - The *docstring* becomes the tool's description. It is the model's only
    documentation, so it is written for the model, not for us.
  - The *signature* becomes the ``inputSchema`` (JSON Schema): ``Literal``
    turns into an enum, ``Field(ge=..., le=...)`` into minimum/maximum, and
    defaults make arguments optional. The SDK validates every call against it.

The layers underneath: eiscp.py speaks the protocol, receivers.py decides
which receiver a call means and gives one call at a time exclusive use of it,
config.py says which receivers exist and what the limits are.

Run (stdio transport, which is what Claude Code uses for local servers):
    ONKYO_HOST=192.168.1.50 mcp-server-onkyo        # or: python -m onkyo_mcp

Inspect interactively (shows tools/list, lets you call tools by hand):
    npx @modelcontextprotocol/inspector mcp-server-onkyo

Log MCP and eISCP traffic to stderr (either works; also with --discover):
    ONKYO_DEBUG=1 mcp-server-onkyo
    mcp-server-onkyo --debug
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal
from xml.etree import ElementTree

from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from . import eiscp
from .codes import (
    CODE_MODES,
    CODE_NET_SERVICES,
    CODE_SOURCES,
    MODE_CODES,
    NET_SERVICE_CODES,
    PLAY_STATES,
    SOURCE_CODES,
    ZONE_CODES,
    ZONE_LABELS,
    AudioSignal,
    ListeningMode,
    NetService,
    Source,
    VideoSignal,
    Zone,
    parse_audio_info,
    parse_video_info,
    raw_to_volume,
    volume_to_raw,
)
from .config import Settings, load_settings
from .logsafe import RedactingFormatter
from .lookup import unknown_with_suggestions
from .ratelimit import TokenBucket, refusal
from .receivers import Receiver, ReceiverError, Registry, Session, Unreachable
from .remote import request_state_security, tier
from .tools import ACT, ACT_IDEMPOTENT, OPEN_WORLD_READ, READ_ONLY, trim_tools

# Everything goes through this logger (and its children), which writes to
# stderr: on the stdio transport, stdout belongs to JSON-RPC. Silent
# (WARNING) unless debugging.
log = logging.getLogger("onkyo_mcp")


def enable_debug(redacted: bool = True) -> None:
    """Log every MCP message and eISCP packet to stderr, at DEBUG level.
    LAN addresses are redacted unless redacted=False; secrets always are."""
    handler = logging.StreamHandler()  # defaults to sys.stderr
    handler.setFormatter(RedactingFormatter("%(asctime)s %(message)s", "%H:%M:%S", addresses=redacted))
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    log.propagate = False  # the SDK configures the root logger too; don't log twice


# --- the registry, built once per server run -------------------------------------------
# Tests replace settings_factory to point the server at fake receivers.
settings_factory: Callable[[], Settings] = load_settings
_registry: Registry | None = None


def registry() -> Registry:
    assert _registry is not None, "server lifespan has not started"
    return _registry


# The lifespan runs once per server run (once per process over HTTP, shared by
# every session): the code before `yield` at startup, after it at shutdown.
@asynccontextmanager
async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
    global _registry
    settings = settings_factory()
    for problem in settings.problems:
        log.warning("Config: %s", problem)
    _registry = Registry(settings)
    try:
        yield
    finally:
        _registry = None


# The name is what the client sees in the initialize handshake (serverInfo.name);
# `instructions` is typically added to the model's context.
mcp = MCPServer(
    "onkyo",
    instructions=(
        "Controls Onkyo/Integra AV receivers on the local network. "
        "In a home theater signal chain the receiver is the audio switcher and the master "
        "volume owner: sources (a streaming box, a console, a disc player) feed its HDMI inputs "
        "(e.g. 'strm-box'), and it passes video on to the display while driving the speakers "
        "itself. Always adjust volume here via "
        "onkyo_set_volume rather than on the display. Call onkyo_get_status first: it shows each "
        "receiver's zones (main, zone2, zone3) with power, volume, mute, and input. Pass "
        "`receiver` when multiple units are present, and `zone` for secondary rooms. "
        "Each receiver features one hardware network streaming player, shared by every "
        "zone whose input is 'net'. A universal remote hub (a Harmony or Sofabaton server, when "
        "one is connected) may run a receiver. Before changing a receiver's power or input, check "
        "each hub server's device list for that receiver. If a hub runs it, use the hub's activity "
        "or power-off instead of this server: a hub tracks the state of its devices and loses track "
        "when one is changed behind its back. A receiver that no hub runs is controlled here "
        "directly, and volume is always set here."
    ),
    lifespan=lifespan,
    request_state_security=request_state_security(),
)


# ---------------------------------------------------------------------------
# Debug logging of MCP traffic.
#
# Middleware wraps every request and notification the client sends us, after
# the SDK has parsed the JSON-RPC envelope but before it dispatches to a
# handler. So it sees the same method/params/result the wire carries, e.g.
#   MCP <- [3] tools/call {"name": "set_volume", "arguments": {"level": 30}}
#   MCP -> [3] {"content": [{"type": "text", "text": "Volume is now 30.0"}], ...}
# The [3] is the JSON-RPC id that pairs a response with its request;
# notifications (like notifications/initialized) have none and get no reply.
# Using middleware instead of tapping stdin/stdout means it also works
# unchanged on other transports (e.g. streamable HTTP).
# ---------------------------------------------------------------------------


def to_json(value: object) -> str:
    if isinstance(value, BaseModel):
        # by_alias: inputSchema rather than input_schema, as on the wire
        value = value.model_dump(mode="json", by_alias=True, exclude_none=True)
    return json.dumps(value, default=str)


async def log_traffic(ctx: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
    if not log.isEnabledFor(logging.DEBUG):
        return await call_next(ctx)
    tag = f"[{ctx.request_id}] " if ctx.request_id is not None else ""
    log.debug("MCP <- %s%s %s", tag, ctx.method, to_json(ctx.params or {}))
    try:
        result = await call_next(ctx)
    except Exception as exc:  # protocol errors (unknown method, bad params) arrive as exceptions
        log.debug("MCP -> %serror: %r", tag, exc)
        raise
    if ctx.request_id is not None:
        log.debug("MCP -> %s%s", tag, to_json(result))
    return result


mcp.middleware.append(log_traffic)


# ---------------------------------------------------------------------------
# Talking to a receiver from a tool.
#
# Every tool runs its exchange inside `async with call(receiver) as c:`. That
# picks the receiver (receivers.py's never-guess rule), holds its lock, and
# keeps one TCP connection for the whole call. c.ask() turns network failures
# into a ReceiverError (a ToolError) whose message says what went wrong.
#
# Why ToolError: when a tool raises any other exception, the SDK treats it as
# a crash and keeps the details on the server. The model only sees
# "Error executing tool set_volume", so it can't tell the user anything
# useful. A ToolError is a failure we raised on purpose, and its message is
# sent to the model as an isError result.
# ---------------------------------------------------------------------------

_READ_ERRORS = (OSError, ValueError, asyncio.IncompleteReadError)  # OSError includes TimeoutError


def is_write(command: str) -> bool:
    """Does this command change anything? Queries ("PWRQSTN") and menu-list
    reads ("NLAL...") don't; everything else is treated as a write."""
    return not (command.endswith("QSTN") or command.startswith("NLA"))


class Call:
    """One tool call's exchange with one receiver."""

    def __init__(self, receiver: Receiver, session: Session, settings: Settings) -> None:
        self.receiver = receiver
        self.session = session
        self.settings = settings
        self.steps = settings.steps_for(receiver.settings)
        self.dry_run = settings.dry_run
        self.sent: list[str] = []  # commands that change something, as sent (for ActionResult.sent)

    @property
    def host(self) -> str:
        return self.receiver.host

    def who(self, zone: Zone = "main") -> str:
        """Starts error messages: "The receiver at 10.0.0.2", "Zone 2 of Den (10.0.0.2)"."""
        name = self.receiver.settings.name
        subject = f"{name} ({self.host})" if name else f"the receiver at {self.host}"
        text = subject if zone == "main" else f"{ZONE_LABELS[zone]} of {subject}"
        return text[0].upper() + text[1:]

    async def ask(
        self,
        command: str,
        expect: str,
        *,
        zone: Zone = "main",
        timeout: float | None = None,
        no_reply: str | None = None,
        until: Callable[[str], bool] | None = None,
    ) -> str:
        """Send `command` and return the reply's value, or raise a ReceiverError.

        `no_reply` replaces the guesswork below with a specific message, for
        commands where silence has an obvious meaning."""
        power_code = ZONE_CODES[zone]["power"]
        if is_write(command):
            # Setters check dry-run before calling ask(); this is the backstop.
            assert not self.dry_run, f"dry-run must not send {command}"
            self.sent.append(command)
        try:
            return await self.session.request(command, expect, timeout, until)
        except TimeoutError as exc:
            # Connected, but no reply. Work out the likeliest reason.
            if no_reply:
                raise ReceiverError(no_reply) from exc
            if expect == power_code and zone != "main":
                # A working zone answers its power command even in standby. So
                # silence means it doesn't exist (TX-NR6050 zone 3), or isn't set
                # up (TX-NR7100 zone 3 answers queries but ignores power-on).
                label = ZONE_LABELS[zone]
                raise ReceiverError(
                    f"{self.who()} didn't answer for {label}: it doesn't have {label}, or {label} isn't set up in "
                    "its speaker configuration."
                ) from exc
            if expect != power_code and not command.endswith("QSTN"):
                # A setter got no reply. A zone in standby still answers queries,
                # but some receivers (TX-NR7100) silently ignore setters, so ask
                # the zone's power state. ASSUMPTION O-STANDBY-SILENT
                try:
                    power: str | None = await self.session.request(f"{power_code}QSTN", power_code)
                except _READ_ERRORS:
                    power = None
                if power == "00":
                    how = "onkyo_set_power" if zone == "main" else f"onkyo_set_power with zone={zone!r}"
                    raise ReceiverError(f"{self.who(zone)} is in standby. Turn it on with {how} first.") from exc
            raise Unreachable(
                f"{self.who(zone)} didn't reply in time. If it was just turned on, it may still be starting up "
                "(some models take about 15 seconds): wait a few seconds and try again."
            ) from exc
        except asyncio.IncompleteReadError as exc:
            raise Unreachable(
                f"{self.who()} closed the connection before answering {command[:3]}. It may be restarting, or "
                "busy with another controller: try again in a few seconds."
            ) from exc
        except ValueError as exc:
            raise ReceiverError(
                f"{self.who()} sent a reply that couldn't be read ({exc}). Try again; if it keeps happening, run "
                "with --debug and look at the eISCP traffic."
            ) from exc
        except OSError as exc:
            raise Unreachable(
                f"Can't connect to {self.who()[0].lower()}{self.who()[1:]} ({exc}). Check the address, and that the "
                "receiver is on the network."
            ) from exc

    async def tell(self, command: str) -> None:
        """Send without waiting for a reply."""
        if is_write(command):
            assert not self.dry_run, f"dry-run must not send {command}"
            self.sent.append(command)
        try:
            await self.session.write(command)
        except OSError as exc:
            raise ReceiverError(f"Can't send to {self.host} ({exc}).") from exc


@asynccontextmanager
async def call(receiver: str | None) -> AsyncIterator[Call]:
    reg = registry()
    r = await reg.pick(receiver)
    async with r.session(reg.settings.timeout) as session:
        yield Call(r, session, reg.settings)


# ---------------------------------------------------------------------------
# MCP layer: each @mcp.tool() becomes an entry in tools/list.
#
# Tool annotations are hints about a tool's *behavior*, sent in tools/list:
#   {"name": "set_volume", "title": "Set volume",
#    "annotations": {"readOnlyHint": false, "destructiveHint": false,
#                    "idempotentHint": true, "openWorldHint": false}, ...}
# Clients use them to decide how careful to be, e.g. auto-approving read-only
# tools but asking the user before destructive ones. They are only hints: a
# client should not trust them from a server it doesn't trust, and they are
# no substitute for real server-side limits like the volume cap.
#
# The spec's defaults are deliberately pessimistic (a tool with no
# annotations counts as destructive, non-idempotent and open-world), so it
# pays to state them.
# ---------------------------------------------------------------------------

# Rate limiter protecting mechanical power relays from rapid on/off cycling:
# Capacity of 2 cycles, refills 1 token every 30 seconds.
_POWER_BUCKET = TokenBucket(capacity=2.0, rate=1.0 / 30.0)


class FoundReceiver(TypedDict):
    host: str
    model: str
    port: int
    region: str
    mac: str


@mcp.tool(title="Discover receivers", annotations=OPEN_WORLD_READ)
@tier("read")
async def onkyo_discover_receivers() -> list[FoundReceiver]:
    """
    <use_case>
    Find Onkyo, Integra, and Pioneer AV receivers on the local network.
    Returns each receiver's IP address, model, eISCP port, and MAC address.
    </use_case>
    <important_notes>
    - Broadcasts UDP packets to the LAN subnet; not needed when receivers are explicitly configured.
    - Use `onkyo_get_status` instead to query configured receivers by name.
    </important_notes>
    """
    s = registry().settings
    found = await eiscp.discover(s.discovery_addr, s.discovery_port)
    return [{"host": r.host, "model": r.model, "port": r.port, "region": r.region, "mac": r.mac} for r in found]


# Optional: with one receiver configured (or found), it's the default.
# The Field description lands in the tool's JSON Schema next to the type.
ReceiverArg = Annotated[
    str | None,
    Field(
        description="Which receiver: its name or IP address. Omit when there is only one; with several, a "
        "call without it is refused rather than guessed."
    ),
]

# Constraints in the type become JSON Schema the model sees ("minimum": 0,
# "maximum": 100), and the SDK rejects anything outside before our code runs.
VolumeLevel = Annotated[float, Field(ge=0, le=100, description="Volume on the front panel's 0-100 scale.")]

# "off" is standby: on these receivers nothing turns fully off over the network
# (Network Standby keeps the network side listening, so "on" works later).
PowerState = Literal["on", "off"]

# Optional too, defaulting to the main zone (the room the receiver is in)
ZoneArg = Annotated[
    Zone,
    Field(
        description='Which zone: "main" is the room the receiver is in; "zone2" and '
        '"zone3" are speakers in other rooms. Not every receiver has zone3.'
    ),
]


# --- status -----------------------------------------------------------------------------
# get_status returns TypedDicts rather than dict[str, Any]: the SDK then
# publishes an outputSchema, so clients know the fields without guessing, and
# sends the value as structured content. They come from typing_extensions: on
# Python 3.11, Pydantic rejects typing.TypedDict and the SDK silently drops
# the schema (seen in mcp-server-shieldtv).
class Signal(TypedDict):
    """What the main zone is receiving and sending (ASSUMPTION O-SIGNAL-INFO). Each half is
    None when the receiver had nothing for it. The text is the receiver's own."""

    audio: AudioSignal | None  # IFA: input format and channels, listening mode, output channels
    video: VideoSignal | None  # IFV: input and output resolution, color, HDR


class ZoneStatus(TypedDict):
    zone: Zone
    power: Literal["on", "standby"] | None  # None: the zone didn't answer
    volume: float | None  # front-panel scale; None in standby or without volume control
    volume_cap: float  # the most set_volume will set in this zone
    volume_control: bool  # False: fixed-level output, or its amplifier drives other speakers
    muted: bool | None
    input: str | None  # a set_input name, or the raw code ("SLI2C") for inputs not in the table
    listening_mode: str | None  # main zone only
    signal: Signal | None  # main zone only, and only while it is on; None: not asked, or no answer


class ReceiverStatus(TypedDict):
    receiver: str  # its name, or its address: what to pass as `receiver`
    host: str
    model: str | None
    reachable: bool
    error: str | None  # why it's unreachable, when it is
    zones: list[ZoneStatus]
    # Zones that are on with input "net". They all play the receiver's one
    # network player, so a station started for one plays in all of them.
    net_zones: list[Zone]


class Status(TypedDict):
    dry_run: bool  # true: setters report what they would send, and send nothing
    receivers: list[ReceiverStatus]


ZoneFilter = Annotated[
    Zone | None,
    Field(description="Only this zone. Omit for every zone the receiver has (main, and zone2/zone3 if present)."),
]


def _value(reply: str) -> str | None:
    return None if reply in ("", "N/A") else reply


async def zone_status(c: Call, zone: Zone, volume_control: bool) -> ZoneStatus:
    codes = ZONE_CODES[zone]
    power = await c.ask(f"{codes['power']}QSTN", codes["power"], zone=zone)
    if power == "N/A":
        raise ReceiverError(f"{c.who()} doesn't have {ZONE_LABELS[zone]}.")
    volume = _value(await c.ask(f"{codes['volume']}QSTN", codes["volume"], zone=zone)) if volume_control else None
    mute = _value(await c.ask(f"{codes['mute']}QSTN", codes["mute"], zone=zone))
    source = _value(await c.ask(f"{codes['input']}QSTN", codes["input"], zone=zone))
    mode = _value(await c.ask("LMDQSTN", "LMD")) if zone == "main" else None  # zones 2/3 have no surround
    return {
        "zone": zone,
        "power": "on" if power == "01" else "standby",
        "volume": raw_to_volume(volume, c.steps) if volume else None,
        "volume_cap": c.settings.cap(zone),
        "volume_control": volume_control,
        "muted": None if mute is None else mute == "01",
        # Unknown codes (not in our tables) are shown raw, e.g. "SLI2C"
        "input": CODE_SOURCES.get(source, f"{codes['input']}{source}") if source else None,
        "listening_mode": CODE_MODES.get(mode, f"LMD{mode}") if mode else None,
        "signal": None,  # receiver_status fills in the main zone's, last
    }


# The most one signal query may wait, however long the tool call's timeout is. Status asks
# for the signal after everything else and gives up on the first silence, so a receiver
# that doesn't answer IFA/IFV costs one of these, not one per query.
SIGNAL_TIMEOUT = 3.0


async def signal_of(c: Call) -> Signal | None:
    """The main zone's audio and video signal, or None. Never raises: this is extra
    detail, and a receiver that ignores IFA/IFV (older models, one still starting up)
    must not cost the rest of the status. ASSUMPTION O-SIGNAL-INFO"""
    timeout = min(c.settings.timeout, SIGNAL_TIMEOUT)
    audio: AudioSignal | None = None
    video: VideoSignal | None = None
    try:
        audio = parse_audio_info(await c.session.request("IFAQSTN", "IFA", timeout))
        # Only reached when IFA got an answer (maybe N/A): after silence IFV would
        # only wait out a second timeout.
        video = parse_video_info(await c.session.request("IFVQSTN", "IFV", timeout))
    except _READ_ERRORS:
        pass
    if audio is None and video is None:
        return None
    return {"audio": audio, "video": video}


async def zones_of(c: Call) -> dict[Zone, bool]:
    """The zones this receiver has, each with whether it has volume control,
    from its self-description. Without one (older models), just the main zone."""
    try:
        layout = await c.session.layout()
    except _READ_ERRORS:
        layout = None
    zones: dict[Zone, bool] = {"main": True}
    if layout is not None:
        zones.update({z: info.volume for z, info in layout.zones.items() if info.present and z != "main"})
    return zones


async def receiver_status(c: Call, only: Zone | None) -> ReceiverStatus:
    zones = await zones_of(c)
    if only is not None:
        await check_zone(c, only)
        zones = {only: zones.get(only, True)}
    statuses = [await zone_status(c, z, control) for z, control in zones.items()]
    for status in statuses:
        if status["zone"] == "main" and status["power"] == "on":
            status["signal"] = await signal_of(c)
    return {
        "receiver": c.receiver.label,  # so the model can tell answers from different receivers apart
        "host": c.host,
        "model": c.receiver.model,
        "reachable": True,
        "error": None,
        "zones": statuses,
        "net_zones": [z["zone"] for z in statuses if z["power"] == "on" and z["input"] == "net"],
    }


# --- the shared network player -----------------------------------------------------------
# A receiver has ONE network player (ASSUMPTION O-NET-SHARED). Every zone whose input is "net" plays
# it, so a service or station chosen "for Zone 2" also changes what the main
# zone hears if the main zone is on "net" too. The eISCP commands (NSV, NLS,
# NTC) don't name a zone, so there is no way to give zones different network
# audio; the tools say so instead of letting it surprise anyone.
async def zones_on_net(c: Call) -> list[Zone]:
    """The zones that are on with input "net". Best effort: a zone that
    doesn't answer is left out (this only feeds warnings)."""
    on_net: list[Zone] = []
    for zone in await zones_of(c):
        codes = ZONE_CODES[zone]
        try:
            power = await c.session.request(f"{codes['power']}QSTN", codes["power"])
            source = await c.session.request(f"{codes['input']}QSTN", codes["input"])
        except _READ_ERRORS:
            continue
        if power == "01" and source == SOURCE_CODES["net"]:
            on_net.append(zone)
    return on_net


def shared_player_note(on_net: list[Zone]) -> str:
    """One sentence about who will hear the network player, or ""."""
    names = [ZONE_LABELS[z] for z in on_net]
    if not names:
        return (
            'No zone is on input "net" yet, so nothing will be heard: use onkyo_set_input with source="net" for the '
            "zone that should play it."
        )
    if len(names) > 1:
        return (
            f'Note: {" and ".join(names)} are both on "net", and a receiver has one network player, so both '
            "hear this. To keep one zone out, give it another input."
        )
    return ""


@mcp.tool(title="Get receiver status", annotations=READ_ONLY)
@tier("read")
async def onkyo_get_status(receiver: ReceiverArg = None, zone: ZoneFilter = None) -> Status:
    """
    <use_case>
    Query the operational status of configured AV receivers and their zones (main, zone2, zone3).
    </use_case>
    <important_notes>
    - Start here before issuing control commands to inspect power, volume, input, and mute status.
    - Without `receiver`, queries every configured receiver.
    - Unreachable receivers report reachable=false alongside failure details.
    - The main zone's `signal`, while it is on, says what the receiver is getting and sending: `audio` (input
      format and channels, output channels) and `video` (input and output resolution, color, HDR), in the
      receiver's own words. It is null when the receiver doesn't report it.
    - `net_zones` identifies which zones currently share the receiver's single network audio player.
    </important_notes>
    """
    reg = registry()
    targets = [await reg.pick(receiver)] if receiver is not None or len(reg.receivers) <= 1 else reg.all()
    results: list[ReceiverStatus] = []
    for r in targets:
        try:
            async with r.session(reg.settings.timeout) as session:
                results.append(await receiver_status(Call(r, session, reg.settings), zone))
        except ReceiverError as exc:
            # An unreachable receiver is a status, reported alongside the rest.
            # Anything else about an explicitly requested zone (e.g. a zone the
            # receiver doesn't have) is the caller's mistake: say so.
            if zone is not None and not isinstance(exc, Unreachable):
                raise
            results.append(
                {
                    "receiver": r.label,
                    "host": r.host,
                    "model": r.model,
                    "reachable": False,
                    "error": str(exc),
                    "zones": [],
                    "net_zones": [],
                }
            )
    return {"dry_run": reg.settings.dry_run, "receivers": results}


async def check_zone(c: Call, zone: Zone, volume: bool = False) -> None:
    """Fail fast, with a clear reason, for a zone the receiver says it doesn't
    have (or, with volume=True, can't change the volume of). Without this, the
    receiver just stays silent and the model gets a timeout after seconds."""
    if zone == "main":
        return
    try:
        layout = await c.session.layout()
    except _READ_ERRORS:
        return  # can't tell: let the command itself find out
    info = layout.zones.get(zone) if layout else None
    if layout is None or info is None:
        return
    # Named the way the user knows it ("Theater (10.0.0.2)"), with the model
    # as the reason a zone is missing
    if not info.present:
        raise ReceiverError(f"{c.who()}, a {layout.model}, has no {ZONE_LABELS[zone]}.")
    if volume and not info.volume:
        raise ReceiverError(
            f"{c.who(zone)} has no volume control (fixed-level output, or its outputs are used for other speakers)."
        )


def zone_prefix(zone: Zone | None) -> str:
    # Main-zone details read plainly ("Volume is now 30.0"); other zones say
    # which one they're about ("Zone 2: Volume is now 30.0").
    return "" if zone in (None, "main") else f"{ZONE_LABELS[zone]}: "


async def rejected(c: Call, zone: Zone, otherwise: str) -> ReceiverError:
    """The error for a setter answered "N/A". Some receivers (TX-NR6050) answer
    N/A, rather than nothing, to volume and mute while the zone is in standby
    (ASSUMPTION O-STANDBY-SILENT), so ask the zone's power first: "turn it on"
    is the actionable answer when that's the reason."""
    code = ZONE_CODES[zone]["power"]
    try:
        power: str | None = await c.session.request(f"{code}QSTN", code)
    except _READ_ERRORS:
        power = None
    if power == "00":
        how = "onkyo_set_power" if zone == "main" else f"onkyo_set_power with zone={zone!r}"
        return ReceiverError(f"{c.who(zone)} is in standby. Turn it on with {how} first.")
    return ReceiverError(otherwise)


# --- what a setter returns ---------------------------------------------------------------
# Every tool that changes something returns an ActionResult (the same shape as
# the sibling servers' results): structured, so a client can read `outcome`
# and `sent` without parsing prose, and `detail` is one sentence for the user.
# Failures aren't an outcome: they're isError results (ReceiverError).
class ActionResult(TypedDict):
    receiver: str
    zone: Zone | None  # None: not about a zone (listening mode is main-only; network player is shared)
    outcome: Literal["done", "dry_run"]
    detail: str  # one sentence for the user
    sent: list[str]  # eISCP commands sent, in order (in dry-run: that would have been sent)
    warnings: list[str]  # things the user should know, e.g. two zones sharing the network player


def result(c: Call, zone: Zone | None, detail: str, warnings: list[str] | None = None) -> ActionResult:
    return {
        "receiver": c.receiver.label,
        "zone": zone,
        "outcome": "done",
        "detail": detail,
        "sent": list(c.sent),
        "warnings": warnings or [],
    }


def dry_run(c: Call, zone: Zone | None, would: str, commands: list[str]) -> ActionResult:
    """DRY RUN: what a setter would send, with nothing sent. Reads (zone checks,
    menus) still happen, so a dry run catches the same mistakes a real call would."""
    return {
        "receiver": c.receiver.label,
        "zone": zone,
        "outcome": "dry_run",
        "detail": f"DRY RUN, nothing sent: would {would}",
        "sent": commands,
        "warnings": [],
    }


@mcp.tool(title="Set power", annotations=ACT_IDEMPOTENT)
@tier(lambda args: "power-off" if args["state"] == "off" else "everyday")
async def onkyo_set_power(state: PowerState, receiver: ReceiverArg = None, zone: ZoneArg = "main") -> ActionResult:
    """
    <use_case>
    Turn an AV receiver zone on or put it into standby.
    </use_case>
    <important_notes>
    - Defaults to the main zone; target other rooms with `zone="zone2"` or `zone="zone3"`.
    - Zones operate independently (e.g., zone2 can play while main is in standby).
    - Hardware relays are rate-limited to avoid physical wear; rapid cycles will be refused.
    - Some models take up to 15 seconds after power-on before accepting audio/input commands.
    </important_notes>
    """
    wait = _POWER_BUCKET.take(1.0)
    if wait > 0:
        raise ReceiverError(refusal(f"turn {zone} {state}", wait, "Onkyo receiver"))
    async with call(receiver) as c:
        await check_zone(c, zone)
        code = ZONE_CODES[zone]["power"]
        command = f"{code}01" if state == "on" else f"{code}00"
        if c.dry_run:
            return dry_run(c, zone, f"turn {ZONE_LABELS[zone]} {state}", [command])
        # Power changes are slow to confirm (a TX-NR7100 takes ~10s to reach standby)
        reply = await c.ask(command, code, timeout=3 * c.settings.timeout, zone=zone)
        if reply == "N/A":
            raise ReceiverError(f"The receiver rejected the command: it may not have {ZONE_LABELS[zone]}.")
        if reply == "01":
            # The TX-NR7100 confirms power-on, then ignores commands for ~15s
            return result(
                c,
                zone,
                f"{zone_prefix(zone)}Power is now on",
                ["Some receivers need about 15 seconds to start up before they accept other commands."],
            )
        return result(c, zone, f"{zone_prefix(zone)}Power is now standby")


@mcp.tool(title="Set volume", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_set_volume(level: VolumeLevel, receiver: ReceiverArg = None, zone: ZoneArg = "main") -> ActionResult:
    """
    <use_case>
    Set the volume level for a specific AV receiver zone.
    </use_case>
    <important_notes>
    - Onkyo is the master audio owner in the signal chain; use this tool rather than TV
      volume when external speakers/AVR are used.
    - Accepts 0-100 on the front-panel scale (supports 0.5 increments on newer receivers).
    - Levels exceeding the configured zone safety cap are automatically clamped.
    - Zones feeding fixed-level amplifiers will reject volume adjustments.
    </important_notes>
    """
    async with call(receiver) as c:
        await check_zone(c, zone, volume=True)
        cap = c.settings.cap(zone)
        code = ZONE_CODES[zone]["volume"]
        raw = volume_to_raw(level, c.steps, cap)
        capped = [f"Requested {level:g}, capped at {cap:g} (the owner's limit for this zone)."] if level > cap else []
        if c.dry_run:
            return dry_run(c, zone, f"set {ZONE_LABELS[zone]} volume to {raw_to_volume(raw, c.steps)}", [code + raw])
        reply = await c.ask(code + raw, code, zone=zone)
        if reply == "N/A":
            raise await rejected(
                c,
                zone,
                f"{zone_prefix(zone)}The receiver rejected the volume change. Its volume may be fixed in the "
                "receiver's setup (zones that feed another amplifier often are).",
            )
        return result(c, zone, f"{zone_prefix(zone)}Volume is now {raw_to_volume(reply, c.steps)}", capped)


@mcp.tool(title="Set mute", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_set_mute(muted: bool, receiver: ReceiverArg = None, zone: ZoneArg = "main") -> ActionResult:
    """
    <use_case>
    Mute or unmute the audio output of an AV receiver zone.
    </use_case>
    <important_notes>
    - Defaults to the main zone; pass `zone` to mute secondary speaker zones.
    - Does not alter volume level settings, only toggles mute state.
    </important_notes>
    """
    async with call(receiver) as c:
        await check_zone(c, zone)
        code = ZONE_CODES[zone]["mute"]
        command = f"{code}01" if muted else f"{code}00"
        if c.dry_run:
            return dry_run(c, zone, f"{'mute' if muted else 'unmute'} {ZONE_LABELS[zone]}", [command])
        reply = await c.ask(command, code, zone=zone)
        if reply == "N/A":
            raise await rejected(c, zone, f"{zone_prefix(zone)}The receiver rejected the mute change.")
        return result(c, zone, zone_prefix(zone) + ("Muted" if reply == "01" else "Unmuted"))


@mcp.tool(title="Select input", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_set_input(source: Source, receiver: ReceiverArg = None, zone: ZoneArg = "main") -> ActionResult:
    """
    <use_case>
    Switch the active input source for an AV receiver zone.
    </use_case>
    <important_notes>
    - Names correspond to physical inputs: "bd-dvd", "cbl-sat", "game", "strm-box", "tv", "net", etc.
    - In home theater setups, a streaming media player usually feeds an input such as "strm-box".
    - "same-as-main" is valid only for zone2 and zone3.
    - Secondary zones may require being powered on prior to switching inputs.
    </important_notes>
    """
    if source == "same-as-main" and zone == "main":
        raise ReceiverError('"same-as-main" only applies to zone2 and zone3.')
    async with call(receiver) as c:
        await check_zone(c, zone)
        code = ZONE_CODES[zone]["input"]
        command = f"{code}{SOURCE_CODES[source]}"
        if c.dry_run:
            return dry_run(c, zone, f"switch {ZONE_LABELS[zone]} to {source}", [command])
        reply = await c.ask(command, code, zone=zone)
        if reply == "N/A":
            raise ReceiverError(
                f"{zone_prefix(zone)}The receiver rejected input {source!r}. Is the zone on, and does this model "
                "have that input?"
            )
        warnings = []
        if source == "net":
            others = [z for z in await zones_on_net(c) if z != zone]
            if others:
                listing = " and ".join(ZONE_LABELS[z] for z in others)
                warnings.append(
                    f"It now plays the same network audio as {listing}: a receiver has one network player, so "
                    'changing the service or station changes it in every zone on "net".'
                )
        return result(c, zone, f"{zone_prefix(zone)}Input is now {CODE_SOURCES.get(reply, code + reply)}", warnings)


@mcp.tool(title="Set listening mode", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_set_listening_mode(mode: ListeningMode, receiver: ReceiverArg = None) -> ActionResult:
    """
    <use_case>
    Set the main zone's surround sound or listening mode.
    </use_case>
    <important_notes>
    - Applies only to the main zone (surround audio processing).
    - "direct" and "pure-audio" bypass DSP; "dolby-surround" and "dts-neural-x" upmix audio to spatial layouts.
    - "straight-decode" plays the stream's own channels without upmixing; "dts-virtual-x" adds height effects
      without height speakers.
    - Receiver may reject modes that are incompatible with the incoming audio stream.
    </important_notes>
    """
    async with call(receiver) as c:
        command = f"LMD{MODE_CODES[mode]}"
        if c.dry_run:
            return dry_run(c, "main", f"set the listening mode to {mode}", [command])
        reply = await c.ask(command, "LMD")
        if reply == "N/A":
            raise ReceiverError(
                f"The receiver rejected listening mode {mode!r}: it may be off, or the mode may not suit the "
                "current input signal (e.g. dts-neural-x on a PCM stereo source)."
            )
        return result(c, "main", f"Listening mode is now {CODE_MODES.get(reply, f'LMD{reply}')}")
    async with call(receiver) as c:
        command = f"LMD{MODE_CODES[mode]}"
        if c.dry_run:
            return dry_run(c, "main", f"set the listening mode to {mode}", [command])
        reply = await c.ask(command, "LMD")
        if reply == "N/A":
            raise ReceiverError(
                f"The receiver rejected listening mode {mode!r}: it may be off, or the mode may not suit the "
                "current input signal (e.g. dts-neural-x on a PCM stereo source)."
            )
        return result(c, "main", f"Listening mode is now {CODE_MODES.get(reply, f'LMD{reply}')}")


@mcp.tool(title="Select network service", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_select_net_service(service: NetService, receiver: ReceiverArg = None) -> ActionResult:
    """
    <use_case>
    Select a streaming audio service (e.g., Pandora, Spotify, TuneIn) on the receiver's network player.
    </use_case>
    <important_notes>
    - The receiver has one network player shared across all zones whose input is set to "net".
    - To hear audio, set the desired zone's input to "net" via `onkyo_set_input`.
    - The requested service must be configured and authenticated on the receiver.
    - Call `onkyo_get_now_playing` to monitor playback after selection.
    </important_notes>
    """
    code = NET_SERVICE_CODES[service]
    async with call(receiver) as c:
        command = f"NSV{code}0"  # "0": no account details included
        if c.dry_run:
            return dry_run(c, None, f"switch the network player to {service}", [command])
        # NSV gets no reply of its own. The receiver confirms by pushing the title
        # of its new menu: "NLT" + the service code + 20 status characters + the
        # service's name, e.g. "NLT0401000000480100FF0400Pandora".
        reply = await c.ask(
            command,
            f"NLT{code}",
            no_reply=f"The receiver didn't switch to {service}. It may not offer {service}, "
            "or it isn't signed in: check in the Onkyo Controller app.",
        )
        if reply[:1] in ("3", "4"):  # the screen is a popup or keyboard, not the service's menu
            raise ReceiverError(not_ready(service, reply[20:]))
        note = shared_player_note(await zones_on_net(c))
        return result(c, None, f"Network service is now {reply[20:] or service}", [note] if note else [])


class NetServiceInfo(TypedDict):
    code: str  # the receiver's NSV code
    receiver_name: str  # what the receiver calls it
    name: str | None  # what onkyo_select_net_service calls it; None if this server has no name for it
    selectable: bool


class NetServices(TypedDict):
    receiver: str
    services: list[NetServiceInfo]


@mcp.tool(title="List network services", annotations=READ_ONLY)
@tier("read")
async def onkyo_list_net_services(receiver: ReceiverArg = None) -> NetServices:
    """
    <use_case>
    List the available streaming network services supported and reported by the receiver.
    </use_case>
    <important_notes>
    - Entries marked `selectable: true` can be passed to `onkyo_select_net_service`.
    - Older models without self-description describe only standard services.
    </important_notes>
    """
    async with call(receiver) as c:
        try:
            layout = await c.session.layout()
        except _READ_ERRORS:
            layout = None
        label = c.receiver.label
    if layout is None or not layout.net_services:
        raise ReceiverError(
            f"{label} doesn't list its network services (older models don't describe themselves). "
            f"onkyo_select_net_service still accepts: {', '.join(NET_SERVICE_CODES)}."
        )
    names = {code: name for name, code in NET_SERVICE_CODES.items()}
    return {
        "receiver": label,
        "services": [
            {"code": code, "receiver_name": shown, "name": names.get(code), "selectable": code in names}
            for code, shown in sorted(layout.net_services.items())
        ],
    }


def not_ready(service: str, screen: str) -> str:
    # A signed-out service opens a popup instead of its menu: "TIDAL Login",
    # "Amazon Music Sign In", "Try Deezer Premium+" (no account)
    return (
        f'{service} isn\'t ready: the receiver shows "{screen}". It needs '
        "signing in (or a subscription), which you can do in the Onkyo "
        "Controller app."
    )


class NowPlaying(TypedDict):
    receiver: str
    service: str | None  # onkyo_select_net_service name ("pandora"), "usb"/"bluetooth", or None at the top menu
    station: str | None  # e.g. "Pearl Jam Radio"
    menu: str | None  # the menu on the receiver's screen; can differ from what plays
    state: str | None  # playing, paused, stopped, fast-forward, rewind, end
    title: str | None
    artist: str | None
    album: str | None
    position: str | None  # "00:04:31/00:05:38"


@mcp.tool(title="Get now playing", annotations=READ_ONLY)
@tier("read")
async def onkyo_get_now_playing(receiver: ReceiverArg = None) -> NowPlaying:
    """
    <use_case>
    Retrieve metadata and playback state from the receiver's internal network player.
    </use_case>
    <important_notes>
    - Reports active service, station, track title, artist, album, and playback elapsed time.
    - Applicable to all zones configured with input="net".
    - Menu on screen may differ from active playback during background browsing.
    </important_notes>
    """
    async with call(receiver) as c:
        # NMS (menu status) ends with the playing service's icon code, e.g.
        # "MxxxxS104" = Pandora. NLT is the menu on screen, e.g. "...NET" when
        # someone has gone back to the top menu while Pandora keeps playing.
        menu_status = await c.ask("NMSQSTN", "NMS")
        menu = await c.ask("NLTQSTN", "NLT")
        state = await c.ask("NSTQSTN", "NST")
        title = await c.ask("NTIQSTN", "NTI")
        artist = await c.ask("NATQSTN", "NAT")
        album = await c.ask("NALQSTN", "NAL")
        position = await c.ask("NTMQSTN", "NTM")
        station = await c.ask("NDNQSTN", "NDN")  # e.g. "Pearl Jam Radio"
        label = c.receiver.label
    return {
        "receiver": label,
        "service": CODE_NET_SERVICES.get(menu_status[-2:]),  # None at the top menu ("F3")
        "station": None if station in ("", "N/A") else station.strip() or None,
        # NLT: service code, 20 status characters, then the menu's title
        "menu": menu[22:] or None,
        "state": PLAY_STATES.get(state[:1], state or None),
        "title": title.strip() or None,
        "artist": artist.strip() or None,
        "album": album.strip() or None,
        "position": None if position.startswith("--") else position,  # "00:04:31/00:05:38"
    }


# ---------------------------------------------------------------------------
# Stations and playback (ASSUMPTION O-MENU-LISTS). A service's top menu (for
# Pandora: your stations) comes from two commands:
#   NSV0401 -> pushes "NLT0401000000480100FF0400Pandora": service 04, list UI
#              (0), service top layer (1), 0x48 = 72 items, layer number 01
#   NLAL0001 01 0000 0048 -> "NLAX0001S000<?xml ...><item icontype="M"
#              title="Pearl Jam Radio" .../>..." (every item, as XML)
# Items with icontype "M" are music (stations, "Shuffle"), and "0" marks the
# one playing now; the rest are things like "Create new station" (G) and
# "Account Info"/"Sign Out" (-), which must never be selected. "NLSI00003"
# plays item 3 (counting from 1).
# ---------------------------------------------------------------------------

# A list item: (position from 1, icontype, title)
Item = tuple[int, str, str]
LIST_PAGE = 100  # items per NLA request


async def read_list(c: Call, nlt: str) -> list[Item]:
    """Every item of the menu the receiver is showing. `nlt` is its NLT title
    info: service (2), UI type, layer type, cursor (4 hex), item count (4 hex),
    layer number (2 hex), ..."""
    try:
        count, layer = min(int(nlt[8:12], 16), 0xFFF), nlt[12:14]
    except ValueError:
        raise ReceiverError(f"The receiver described its menu in a way this server can't read ({nlt!r}).") from None
    items: list[Item] = []
    # In pages: a TX-NR6050 takes 5.3s to send 700 albums in one reply (over
    # the timeout), but 0.3s per 100.
    for start in range(0, count, LIST_PAGE):
        # Expect "NLAX", not "NLA": the setter rule would take "NLAL..." as
        # the command echoed back, which never happens.
        reply = await c.ask(f"NLAL0001{layer}{start:04X}{min(LIST_PAGE, count - start):04X}", "NLAX")
        if reply[4:5] != "S":  # "0001S000<?xml..." = success
            raise ReceiverError("The receiver couldn't list this menu.")
        try:
            page = ElementTree.fromstring(reply[8:]).iter("item")
        except ElementTree.ParseError as exc:
            raise ReceiverError(f"The receiver sent a menu list that isn't valid XML ({exc}).") from None
        items += [
            (position, item.get("icontype", ""), item.get("title", ""))
            for position, item in enumerate(page, start=start + 1)
        ]
    return items


def pick(wanted: str, items: list[Item], what: str) -> Item:
    """The item named `wanted`: an exact match (ignoring case), else the only
    one containing it. Duplicates (same title twice) count as one."""
    key = wanted.casefold().strip()
    matches = [i for i in items if i[2].casefold() == key] or [i for i in items if key in i[2].casefold()]
    names = list(dict.fromkeys(title for _, _, title in matches))
    if not names:
        candidates = [title for _, _, title in items]
        msg = unknown_with_suggestions(
            f"Active {what} menu",
            wanted,
            candidates,
            limit=5,
            fallback=f"Available: {', '.join(candidates[:15])}.",
        )
        raise ReceiverError(msg)
    if len(names) > 1:
        raise ReceiverError(f"{wanted!r} matches several {what}s: {', '.join(names[:10])}. Please specify which one.")
    return matches[0]


async def open_menu(c: Call, service: NetService, folder: tuple[str, ...]) -> tuple[str, list[Item]]:
    """Open a service's top menu, then each folder in `folder` in turn.
    Returns the NLT title info and items of the menu reached."""
    code = NET_SERVICE_CODES[service]
    # "NLT<code>01": a list (0) at the service's top layer (1). The playback
    # screen pushes "NLT<code>22..." while music plays, which isn't the menu.
    try:
        rest = await c.ask(
            f"NSV{code}0",
            f"NLT{code}01",
            no_reply=f"The receiver didn't open {service}. It may not offer {service}, "
            "or it isn't signed in: check in the Onkyo Controller app.",
        )
    except ReceiverError:
        # Maybe it opened a popup instead ("NLT1B31...TIDAL Login")
        shown = await c.ask("NLTQSTN", "NLT")
        if shown.startswith(code) and shown[2:3] in ("3", "4"):
            raise ReceiverError(not_ready(service, shown[22:])) from None
        raise
    nlt = f"{code}01{rest}"
    items = await read_list(c, nlt)
    for name in folder:
        position, _, title = pick(name, [i for i in items if i[1] == "F"], "folder")
        # The receiver announces the folder it opened with its title info,
        # but the previous menu's info keeps arriving too, with the same
        # prefix and screen type. So wait for the layer number one deeper.
        # Opening can take a few seconds (a music server answering), hence
        # the longer timeout.
        layer = f"{int(nlt[12:14], 16) + 1:02X}"

        def one_deeper(value: str, layer: str = layer) -> bool:
            return value[10:12] == layer  # value: what follows "NLT" + code

        rest = await c.ask(
            f"NLSI{position:05d}",
            f"NLT{code}",
            timeout=3 * c.settings.timeout,
            until=one_deeper,
            no_reply=f"The receiver didn't open the folder {title!r}.",
        )
        nlt = code + rest
        items = await read_list(c, nlt)
    return nlt, items


FolderPath = Annotated[
    tuple[str, ...],
    Field(
        description="Folders to open from the service's top menu, in order, e.g. "
        '["My Presets"] or ["MiniDLNA Server", "Music", "Album", "21"]. '
        "A distinctive part of each name is enough. Empty for the top menu."
    ),
]
LIST_LIMIT = 300  # names per kind; a music server's Album folder can hold thousands


Interrupt = Annotated[
    bool,
    Field(
        description="Browse even though it stops what another service is playing. Ask the user first; "
        "without it, this refuses rather than stop the music."
    ),
]


async def playing_service(c: Call) -> str | None:
    """The network service that is playing right now (by code), or None if
    nothing plays. NMS ends with the service's icon code; NST starts with "P"
    while playing."""
    state = await c.ask("NSTQSTN", "NST")
    if not state.startswith("P"):
        return None
    status = await c.ask("NMSQSTN", "NMS")
    return status[-2:] if len(status) >= 2 else None


class StationList(TypedDict):
    service: str
    folder: list[str]
    playable: list[str]  # names onkyo_play_station accepts (with the same folder)
    folders: list[str]  # names to add to `folder` to look inside
    truncated: str | None
    message: str | None


@mcp.tool(title="List stations", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_list_stations(
    service: NetService = "pandora",
    folder: FolderPath = (),
    receiver: ReceiverArg = None,
    interrupt: Interrupt = False,
) -> StationList:
    """
    <use_case>
    Browse content, station playlists, and folders within a network streaming service.
    </use_case>
    <important_notes>
    - Navigate hierarchies by supplying intermediate directory names in `folder`.
    - Playable items returned can be passed directly to `onkyo_play_station`.
    - Switching away from an active playing service will stop music unless `interrupt=True` is provided.
    </important_notes>
    """
    async with call(receiver) as c:
        code = NET_SERVICE_CODES[service]
        if c.dry_run:
            # Browsing means NSV and NLSI, which change the receiver's screen
            # (and, for another service, stop the music): not in a dry run.
            would = [f"NSV{code}0", *(f"NLSI<position of {name!r}>" for name in folder), "NLAL..."]
            return {
                "service": service,
                "folder": list(folder),
                "playable": [],
                "folders": [],
                "truncated": None,
                "message": "DRY RUN, nothing sent: browsing would send " + ", ".join(would),
            }
        playing = await playing_service(c)
        if playing is not None and playing != code and not interrupt:
            name = CODE_NET_SERVICES.get(playing, f"service {playing}")
            raise ReceiverError(
                f"{name} is playing. Browsing {service} would stop it. Ask the user, then call again with "
                "interrupt=true, or wait until nothing plays."
            )
        _, items = await open_menu(c, service, folder)
    # "M" = music, "0" = playing now, "F" = folder; anything else is a
    # message ("No Favorites available") or an account item ("Sign Out")
    playable = list(dict.fromkeys(t for _, kind, t in items if kind in ("M", "0")))
    folders = list(dict.fromkeys(t for _, kind, t in items if kind == "F"))
    truncated = None
    if len(playable) > LIST_LIMIT or len(folders) > LIST_LIMIT:
        truncated = (
            f"There are {len(playable)} playable items and {len(folders)} folders; only the first {LIST_LIMIT} "
            "of each are listed. Names further down still work."
        )
    message = None
    if not playable and not folders:
        message = ", ".join(t for _, _, t in items) or "This menu is empty."
    return {
        "service": service,
        "folder": list(folder),
        "playable": playable[:LIST_LIMIT],
        "folders": folders[:LIST_LIMIT],
        "truncated": truncated,
        "message": message,  # what the receiver shows when there's nothing to list, e.g. "No stations available"
    }


@mcp.tool(title="Play station", annotations=ACT_IDEMPOTENT)
@tier("everyday")
async def onkyo_play_station(
    station: str, service: NetService = "pandora", folder: FolderPath = (), receiver: ReceiverArg = None
) -> ActionResult:
    """
    <use_case>
    Initiate playback of a specific station, track, or preset from a network service.
    </use_case>
    <important_notes>
    - Station names can be discovered via `onkyo_list_stations`.
    - For nested content, supply the identical `folder` hierarchy used during browsing.
    - Audio routes to every zone currently switched to input "net".
    </important_notes>
    """
    async with call(receiver) as c:
        if c.dry_run:
            code = NET_SERVICE_CODES[service]
            would = [
                f"NSV{code}0",
                *(f"NLSI<position of {name!r}>" for name in folder),
                f"NLSI<position of {station!r}>",
            ]
            return dry_run(c, None, f"open {service} and play the item matching {station!r}", would)
        _, items = await open_menu(c, service, folder)
        playable = [i for i in items if i[1] in ("M", "0")]  # never "Sign Out" and the like
        if not playable:
            folders = [t for _, kind, t in items if kind == "F"]
            hint = f" It has folders: {', '.join(folders[:30])}; add one to `folder` to look inside." if folders else ""
            raise ReceiverError(f"Nothing here can be played.{hint}")
        position, _, title = pick(station, playable, "station")
        # Confirmed when the player reports "playing" (NST "P..."), after ~3s
        await c.ask(
            f"NLSI{position:05d}",
            "NSTP",
            timeout=3 * c.settings.timeout,
            no_reply=f"{title} was selected but didn't start playing.",
        )
        note = shared_player_note(await zones_on_net(c))
        return result(c, None, f"Playing {title} on {service}", [note] if note else [])


PlaybackAction = Literal["play", "pause", "stop", "next", "previous"]
# The NTC command for each action, and the NST play state that confirms it
PLAYBACK_CODES: dict[str, tuple[str, str | None]] = {
    "play": ("PLAY", "P"),
    "pause": ("PAUSE", "p"),
    "stop": ("STOP", "S"),
    "next": ("TRUP", None),
    "previous": ("TRDN", None),
}


@mcp.tool(title="Control playback", annotations=ACT)
@tier("everyday")
async def onkyo_control_playback(action: PlaybackAction, receiver: ReceiverArg = None) -> ActionResult:
    """
    <use_case>
    Send transport playback commands (play, pause, stop, next, previous) to the network player.
    </use_case>
    <important_notes>
    - Controls the single shared network media player.
    - "play" resumes paused media; use `onkyo_play_station` to launch new stations.
    - Track skip availability is contingent on service rules (e.g., Pandora hourly skip quotas).
    </important_notes>
    """
    code, state = PLAYBACK_CODES[action]
    async with call(receiver) as c:
        if c.dry_run:
            return dry_run(c, None, f"{action} on the network player", [f"NTC{code}"])
        if state:
            await c.ask(
                f"NTC{code}",
                f"NST{state}",
                no_reply=f"The player didn't {action}. Is something selected? Start a station with onkyo_play_station.",
            )
            return result(c, None, {"play": "Playing", "pause": "Paused", "stop": "Stopped"}[action])
        # A skip has no state to wait for: watch for the title to change
        before = await c.ask("NTIQSTN", "NTI")
        await c.tell(f"NTC{code}")
        for _ in range(int(c.settings.timeout / 0.5)):
            await asyncio.sleep(0.5)
            title = await c.ask("NTIQSTN", "NTI")
            if title != before:
                return result(c, None, f"Now playing {title.strip()}")
    raise ReceiverError(
        "The track didn't change. The service may not allow that "
        "right now (Pandora limits skips per hour and can't go back)."
    )


# Every tool is registered by now: shorten what tools/list sends (see tools.py).
trim_tools(mcp)


# ---------------------------------------------------------------------------
# Resources: context a *client* reads, as opposed to tools the *model* calls.
#
# A client lists them (resources/list, resources/templates/list) and reads one
# (resources/read) to attach it to the conversation, e.g. by @-mentioning
# "onkyo://receivers" in Claude Code. The model never "calls" a resource, so
# they carry reference data that is useful up front: which receivers exist,
# which zones each has, and the names the tools accept. Nothing here sends a
# setter; reading a receiver's layout is one NRIQSTN, cached afterwards.
#
#   onkyo://catalog              names the tools accept (no receiver involved)
#   onkyo://receivers            every configured receiver, its zones, caps, services
#   onkyo://receivers/{receiver} one receiver, by name or address (URL-encoded:
#                                onkyo://receivers/Family%20Room)
#
# Subscriptions (resources/subscribe) aren't offered: the Claude apps don't use
# them, and the receiver's layout changes only when someone rewires it.
# ---------------------------------------------------------------------------
CATALOG_ASSUMPTIONS = {
    "zones": "O-ZONE2-CODES, O-ZONE3-CODES",
    "inputs": "O-SOURCE-CODES",
    "listening_modes": "O-LMD-CODES",
    "net_services": "O-NSV-CODES",
}


@mcp.resource(
    "onkyo://catalog",
    name="catalog",
    title="Zones, inputs, listening modes and network services the tools accept",
    mime_type="application/json",
)
def catalog_resource() -> str:
    """Static: what the tools' enum arguments mean, with the eISCP code each
    sends and the assumption (see assumptions.py) the code depends on."""
    return json.dumps(
        {
            "zones": {z: {"label": ZONE_LABELS[z], "commands": ZONE_CODES[z]} for z in ZONE_CODES},
            "inputs": SOURCE_CODES,
            "listening_modes": MODE_CODES,
            "net_services": NET_SERVICE_CODES,
            "assumptions": CATALOG_ASSUMPTIONS,
        },
        indent=1,
    )


async def _receiver_doc(r: Receiver, settings: Settings) -> dict[str, object]:
    """One receiver as the resources describe it. Its layout comes from the
    cache, or one NRIQSTN; an unreachable receiver is described as such."""
    doc: dict[str, object] = {
        "receiver": r.label,
        "name": r.settings.name,
        "host": r.host,
        "port": r.port,
        "model": r.model,
        "reachable": None,  # None: not contacted (layout was cached)
        "error": None,
    }
    known, layout = r.layout_cached()
    if not known:
        try:
            async with r.session(settings.timeout) as session:
                layout = await session.layout()
            doc["reachable"] = True
        except _READ_ERRORS as exc:
            doc["reachable"], doc["error"] = False, f"{type(exc).__name__}: {exc}".rstrip(": ")
    doc["model"] = r.model
    # Without a self-description (older model, or unreachable) only the main
    # zone is certain; tools still accept zone2/zone3 and find out.
    zones: dict[Zone, bool] = {"main": True}
    if layout is not None:
        zones.update({z: i.volume for z, i in layout.zones.items() if i.present and z != "main"})
    doc["described"] = layout is not None
    doc["zones"] = {
        z: {"label": ZONE_LABELS[z], "volume_control": control, "volume_cap": settings.cap(z)}
        for z, control in zones.items()
    }
    names = {code: name for name, code in NET_SERVICE_CODES.items()}
    doc["net_services"] = (
        [{"code": c, "receiver_name": n, "name": names.get(c)} for c, n in sorted(layout.net_services.items())]
        if layout is not None
        else None
    )
    return doc


@mcp.resource(
    "onkyo://receivers",
    name="receivers",
    title="Configured receivers, their zones, volume caps and network services",
    mime_type="application/json",
)
async def receivers_resource() -> str:
    reg = registry()
    docs = [await _receiver_doc(r, reg.settings) for r in reg.all()]
    note = (
        None
        if docs
        else "No receivers are configured: tools use the one receiver that answers discovery "
        "(call onkyo_discover_receivers to see what answers)."
    )
    return json.dumps({"dry_run": reg.settings.dry_run, "receivers": docs, "note": note}, indent=1)


@mcp.resource(
    "onkyo://receivers/{receiver}",
    name="receiver",
    title="One receiver's zones, volume caps and network services",
    mime_type="application/json",
)
async def receiver_resource(receiver: str) -> str:
    from urllib.parse import unquote

    from mcp.server.mcpserver.exceptions import ResourceNotFoundError

    reg = registry()
    # pick() applies the same rules as the tools: a name or an address, never a guess.
    # Its ReceiverError is a ToolError, which a resource read would report as an
    # opaque internal error; ResourceNotFoundError keeps the message (and the
    # JSON-RPC code says "bad params" rather than "server bug").
    try:
        r = await reg.pick(unquote(receiver))
    except ReceiverError as exc:
        raise ResourceNotFoundError(str(exc)) from exc
    return json.dumps(await _receiver_doc(r, reg.settings), indent=1)


# ---------------------------------------------------------------------------
# Prompts: workflows the *user* picks (e.g. as /mcp__onkyo__onkyo_play_music in
# Claude Code). A prompt is just text with arguments filled in; the model then
# carries it out with the tools, so each one names the tools in order and the
# traps to watch for. They are deliberately about this server only: a
# cross-device "movie night" (Harmony/Sofabaton activity, Shield app, Onkyo
# input) is a README example, so no server depends on another being connected.
# ---------------------------------------------------------------------------
def _target(receiver: str, zone: str = "") -> str:
    where = f"the receiver {receiver!r}" if receiver else "the receiver (ask me which if there are several)"
    return f"{ZONE_LABELS.get(zone, zone)} of {where}" if zone and zone != "main" else where


@mcp.prompt(title="Play music in a room")
def onkyo_play_music(room: str, service: str = "", station: str = "", volume: str = "") -> str:
    """Turn on the zone for a room, switch it to the network player and start a service or station."""
    want = f"{service} " if service else ""
    want += f"station {station!r}" if station else "(whatever I choose; ask me if unsure)"
    return (
        f"Play {want} in the {room}. Please:\n"
        f"1. Call onkyo_get_status. Work out which receiver and zone is the {room!r} from the receiver names and "
        "zones; if it's ambiguous, ask me instead of guessing.\n"
        '2. If that zone is in standby, call onkyo_set_power with state="on" (and its zone). A receiver can take '
        "about 15 seconds after power-on before it accepts other commands; if one times out, wait and retry.\n"
        '3. Call onkyo_set_input with source="net" for that zone.\n'
        + (
            f"4. Call onkyo_select_net_service with service={service!r}. If it says the service needs signing in, "
            "stop and tell me.\n"
            if service
            else "4. If I didn't name a service, call onkyo_list_net_services and ask me which.\n"
        )
        + (
            f"5. Call onkyo_list_stations, then onkyo_play_station with the closest match to {station!r}.\n"
            if station
            else (
                "5. If the service has stations, call onkyo_list_stations and onkyo_play_station with the one I want.\n"
            )
        )
        + (
            f"6. Call onkyo_set_volume with level={volume} for that zone.\n"
            if volume
            else "6. Leave the volume alone.\n"
        )
        + "7. Tell me what's playing (onkyo_get_now_playing), and repeat any warning the tools gave: a receiver has "
        'one network player, so every zone on "net" hears the same thing.'
    )


@mcp.prompt(title="Set up for a movie")
def onkyo_movie_night(receiver: str = "", source: str = "", listening_mode: str = "", volume: str = "") -> str:
    """The receiver's part of a movie night: main zone on, the video input, a surround mode, a sensible volume."""
    return (
        f"Get {_target(receiver)} ready for a movie. Please:\n"
        "1. Call onkyo_get_status for it and note the main zone's power, input and listening mode.\n"
        '2. If the main zone is in standby, call onkyo_set_power with state="on". Allow ~15 seconds before the next '
        "command if it was off.\n"
        + (
            f"3. Call onkyo_set_input with source={source!r}.\n"
            if source
            else "3. Keep the current input if it's a video source (bd-dvd, strm-box, cbl-sat, game, tv); "
            "otherwise ask me which input the player is on. Don't guess the wiring.\n"
        )
        + (
            f"4. Call onkyo_set_listening_mode with mode={listening_mode!r}.\n"
            if listening_mode
            else "4. Leave the listening mode as it is unless I asked for one.\n"
        )
        + (
            f"5. Call onkyo_set_volume with level={volume}.\n"
            if volume
            else "5. Leave the volume where it is, and tell me its level.\n"
        )
        + "6. Summarize the main zone's final state. Don't touch other zones."
    )


@mcp.prompt(title="Turn everything off")
def onkyo_all_off(receiver: str = "") -> str:
    """Put every zone that is on into standby, then confirm."""
    where = f"the receiver {receiver!r}" if receiver else "every configured receiver"
    status = (
        f"onkyo_get_status with receiver={receiver!r}"
        if receiver
        else "onkyo_get_status (without a receiver: it covers them all)"
    )
    return (
        f"Turn off every zone of {where}. Please:\n"
        f"1. Call {status}.\n"
        '2. For each zone whose power is "on", call onkyo_set_power with state="off", that receiver and that zone. '
        "Turn each zone off separately: don't assume the main zone takes the others with it.\n"
        "3. Call onkyo_get_status again and tell me which zones are now in standby. Some receivers take up to 10 "
        "seconds to confirm standby; a timeout on power-off is worth one retry, not more."
    )
