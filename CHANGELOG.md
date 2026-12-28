# Changelog

## [Unreleased]

### Fixed

- README.md and HARDWARE_VALIDATION.md use the tools' real names (`onkyo_set_power`, not `set_power`), so the example `call` commands work. A test keeps them in step with the server.

### Changed

- The minimum `mcp` is now 2.4 (was 2.3), the release the tests run on, so an upgrade of an existing install moves to it. The minimum PyJWT is now 2.15 (was 2.10): older versions can raise a `RecursionError` in the key lookup of the Cloudflare Access check (GHSA-42vr-xj54-vc7v).

## [0.3.0] - 2026-12-22

### Added

- `doctor` reads three of the receiver's setup blocks (`sAPCQSTN`, `sCFCQSTN`, `sVLCQSTN`, queries only) and reports Network Standby (off is a warning with a hint), whether speakers are assigned to Zone 2, and the receiver's own Maximum Volume and Power On Volume as raw fields. A receiver that doesn't answer them gets those checks skipped. The raw replies go into `--dump`. New assumptions `O-SETUP-QUERIES`, `O-SETUP-POWER`, `O-SETUP-SPEAKERS`, and `O-SETUP-VOLUME`; HARDWARE_VALIDATION.md step 14 compares them with the receiver's own setup menu. The simulator's TX-NR6050 and TX-NR7100 profiles answer them, and `Faults.silent_setup` silences them.
- Continuous deployment with [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode: `deploy/app.toml` (the manifest), `deploy/release/build.sh` (an unprivileged build of one release), and a CI `release` job (`deploy/release/rehearse.sh`) that runs a real adopt, deploy, and rollback in an Alpine container. A test covers `python -m onkyo_mcp`.
- CI `audit` job: pip-audit scans the runtime dependencies for known vulnerabilities on every push, PR, and weekly run.
- `deploy/docker/`: the container now has a `/data` volume, a health check, and `ENTRYPOINT` plus `CMD` so `--version` and one-off commands work; adds `.dockerignore`, a CI `docker` job that builds it and checks it serves (`smoke-test.sh`), and a README section.
- `GET /onkyo/mcp/healthz`, the health check under the MCP path (the only one a tunnel routing `/onkyo/mcp` reaches), and both health routes report the installed `commit` and `repo` from `/opt/mcp-server-onkyo/COMMIT`, which `deploy/alpine/install.sh` now writes (pinning the default source to `main`'s current commit first). `remote.py` and the new `deploy/alpine/commit.sh` synced from mcp-server-shared a48209b; the install needs `git`.
- Every tool has an authorization tier (`read`, `power-off`, `everyday` or `costly`). `set_power` is `power-off` for `state="off"` and `everyday` for `on`. None is costly; no tool asks for confirmation (a costly tool would ask the person to confirm, and refuse where the app can't show the prompt).
- `MCP_ALLOWED_SERVICE_TOKENS` and `MCP_AUTOMATION_TIERS` settings.
- `get_status` names every listening mode code in aioonkyo 0.4.0's table (73 codes, such as `LMD0B` and `LMD17`) instead of showing it raw; a code in no table is still shown raw. `set_listening_mode` also offers `dts-virtual-x` and `straight-decode`. Names are from a table, not from hardware: see `O-LMD-CODES` and HARDWARE_VALIDATION.md step 8.
- `get_status` reports the audio and video signal of the main zone while it is on, as `signal` with `audio` (`IFAQSTN`: input format and channels, output channels, and the receiver's other audio fields) and `video` (`IFVQSTN`: input and output resolution, color, HDR), in the receiver's own words. Fields the receiver leaves out are `null`; a receiver that answers N/A or doesn't answer gets `signal: null`, after at most one short wait (3 seconds, or the timeout if shorter), and the rest of the status is unaffected. The fake receiver's two profiles answer both queries and `Faults.silent` can silence them. New assumption `O-SIGNAL-INFO` (simulator-only); HARDWARE_VALIDATION.md step 16 compares it with the receiver's info display (step 15 is reserved).

### Changed

- The Alpine service starts the server with `python -m onkyo_mcp` from the venv beside `run.sh`, and the init script uses `/opt/mcp-server-onkyo/current` when it exists (release mode). A plain `install.sh` install behaves as before.
- The server instructions and the `set_input` description no longer name particular products (a streaming box brand, a TV brand): they describe the receiver's place in the signal chain in general terms.
- The server instructions say that a universal remote hub (Harmony or Sofabaton) may run a receiver: before a power or input change the model checks each hub server's device list and uses the hub's activity or power-off when a hub runs the receiver. Volume is still always set here. The wording was tried in mcp-server-shared's routing eval, where requests for devices under a hub went to the hub with it.
- A Cloudflare Access service token now gets 403 unless its client ID is in `MCP_ALLOWED_SERVICE_TOKENS`, and automated callers get only `MCP_AUTOMATION_TIERS` (default `read,power-off`). Deployments that use a service token must set the variable.
- `tools/list` is about 18% smaller: input schemas leave out generated titles and show optional arguments as plain types, and descriptions lose their wrapper tags and hard line wraps. The arguments each tool accepts are unchanged.
- Health requests share one run of the health check, and its answer stands for 5 seconds, so the open `/healthz` routes can't be used to flood a receiver.
- Shared files synced to mcp-server-shared `cf452c3`.

### Fixed

- The docker-compose example keeps `/data` across a recreate and sets only variables the server reads.

### Security

- Log redaction runs in linear time, so a long crafted request path or header can't stall the server, and a log entry is cut at 8192 characters. A secret or address that a cut leaves unfinished is redacted or dropped.
- Values a client controls (request method and path, token errors, caller names) are cut to 256 characters in the HTTP transport's own log lines, with control characters escaped, so they can't forge a log line.

## [0.2.0]

First release on PyPI.

### Added

- MCP server for Onkyo AV receivers over eISCP (TCP 60128): power, volume (capped per zone by the server), mute, input, listening mode, network services, stations, playback and now playing, for one or more receivers and their zones, never guessing between them.
- Resources (`onkyo://...`) and prompts, including movie night and all off.
- CLI: `serve` (stdio, or `--http` behind Cloudflare Access), `discover`, `doctor`, `call` and `simulate` (simulated TX-NR6050 and TX-NR7100 receivers, no hardware needed).
- `deploy/alpine/`: OpenRC service and install script.
