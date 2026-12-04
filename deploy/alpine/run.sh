#!/bin/sh
# What the OpenRC service runs (as user mcp-onkyo). Loads the environment
# file, then replaces itself with the server, so supervise-daemon watches the
# server process itself. Run it by hand to see exactly what the service does:
#   su -s /bin/sh mcp-onkyo -c /opt/mcp-server-onkyo/run.sh
set -eu
ENV_FILE="${MCP_ONKYO_ENV:-/etc/mcp-server-onkyo/env}"
if [ -r "$ENV_FILE" ]; then
	set -a  # export every variable the file sets
	# shellcheck disable=SC1090
	. "$ENV_FILE"
	set +a
fi
export ONKYO_CONFIG_DIR="${ONKYO_CONFIG_DIR:-/etc/mcp-server-onkyo}"
# MCP_SERVE_ARGS is split into words on purpose (e.g. "--dry-run --no-redact")
# shellcheck disable=SC2086
# The venv beside this script: /opt/mcp-server-onkyo/venv after install.sh, or the release's own
# under ha-deploy's release mode, where this is /opt/mcp-server-onkyo/current/run.sh (a link
# to the running release, hence readlink). `python -m`, not the venv's mcp-server-onkyo script:
# that script names the interpreter by the path the venv was built at, and a release is built in
# one place and run from another.
here=$(dirname "$(readlink -f "$0")")
exec "$here/venv/bin/python" -m onkyo_mcp serve --http ${MCP_SERVE_ARGS:-}
