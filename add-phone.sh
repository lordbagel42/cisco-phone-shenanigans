#!/usr/bin/env bash
# Register another Cisco SCCP phone with the lab PBX.
#
#   ./add-phone.sh <MAC> <EXTENSION> [MODEL]
#
# Example:
#   ./add-phone.sh 00:11:22:33:44:55 6739 7945
#
# It writes the phone's TFTP config and appends a device+line to sccp.conf,
# then hot-reloads Asterisk. Point the new phone's TFTP server at PBX_IP and
# clear its ITL (see README) exactly as you did for the first phone.
set -euo pipefail

PBX_IP="${PBX_IP:-192.168.0.105}"
HERE="$(cd "$(dirname "$0")" && pwd)"

MAC_RAW="${1:?usage: add-phone.sh <MAC> <EXTENSION> [MODEL]}"
EXT="${2:?usage: add-phone.sh <MAC> <EXTENSION> [MODEL]}"
MODEL="${3:-7945}"

# Normalise MAC -> 12 uppercase hex chars.
MAC="$(echo "$MAC_RAW" | tr -d ':-.' | tr '[:lower:]' '[:upper:]')"
if ! [[ "$MAC" =~ ^[0-9A-F]{12}$ ]]; then
  echo "error: '$MAC_RAW' is not a 12-hex-digit MAC" >&2; exit 1
fi

SCCP_CONF="$HERE/asterisk/sccp.conf"
CNF="$HERE/tftp/files/SEP${MAC}.cnf.xml"

if grep -q "SEP${MAC}" "$SCCP_CONF"; then
  echo "SEP${MAC} already present in sccp.conf; nothing to do." >&2; exit 0
fi

# 1) TFTP config for the phone.
cat > "$CNF" <<XML
<device>
  <fullConfig>true</fullConfig>
  <deviceProtocol>SCCP</deviceProtocol>
  <devicePool>
    <callManagerGroup>
      <name>LabPBX</name>
      <members>
        <member priority="0">
          <callManager>
            <name>${PBX_IP}</name>
            <description>LabPBX</description>
            <ports><ethernetPhonePort>2000</ethernetPhonePort></ports>
            <processNodeName>${PBX_IP}</processNodeName>
          </callManager>
        </member>
      </members>
    </callManagerGroup>
  </devicePool>
  <loadInformation></loadInformation>
</device>
XML

# 2) Line + device in sccp.conf (line only if the extension is new).
if ! grep -qE "^\[${EXT}\]" "$SCCP_CONF"; then
  cat >> "$SCCP_CONF" <<CONF

[${EXT}]
type            = line
id              = ${EXT}
label           = ${EXT}
description     = Phone ${EXT}
context         = sccp-internal
cid_num         = ${EXT}
cid_name        = Phone ${EXT}
CONF
fi

cat >> "$SCCP_CONF" <<CONF

[SEP${MAC}]
type            = device
description     = Cisco ${MODEL} (${EXT})
devicetype      = ${MODEL}
button          = line, ${EXT}
CONF

echo "Wrote $CNF"
echo "Appended SEP${MAC} / line ${EXT} to sccp.conf"

# 3) Hot-reload if the PBX is running; also add the dialplan entry.
if docker ps --format '{{.Names}}' | grep -q '^sccp-pbx$'; then
  docker exec sccp-pbx asterisk -rx "dialplan reload" >/dev/null 2>&1 || true
  docker exec sccp-pbx asterisk -rx "sccp reload" || true
  echo "Reloaded Asterisk."
else
  echo "PBX container not running; start it with 'docker compose up -d'."
fi

echo
echo "Next on the phone:"
echo "  Clear the ITL in Settings > Security Configuration > Trust List."
echo "  Set Alternate TFTP = Yes and TFTP Server 1 = ${PBX_IP}."
echo "  Before any factory reset, prepare model-specific firmware and DHCP option 150 (see recovery/README.md)."
