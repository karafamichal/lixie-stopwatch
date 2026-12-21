#!/usr/bin/env bash
# install.sh — one-shot installer for the Lixie StopWatch server (Flask
# backend + built React dashboard) on a Debian/Ubuntu host.
#
# What it does (idempotent — safe to re-run after an upgrade):
#   1. Installs apt packages (python3-venv, nodejs/npm, build-essential)
#   2. Creates a system user + group "lixie"
#   3. Copies the repository into /opt/lixie-stopwatch
#   4. Sets up a Python virtualenv and installs requirements.txt, then
#      issues the HTTPS certificate (private CA kept in instance/tls)
#   5. Builds the dashboard (npm ci && npm run build) and copies the
#      compiled SPA into backend/static so Flask serves it on port 5000
#   6. Installs and enables the systemd unit lixie-stopwatch.service
#
# Run from the unpacked release directory as root:
#     sudo bash install.sh
#
# Re-run to update: in a git clone it pulls the latest code itself (set
# LIXIE_NO_PULL=1 to skip), with a release zip drop the new files in place
# first. Either way it rebuilds the dashboard and restarts the service
# without touching the database in /opt/lixie-stopwatch/backend/instance.

set -euo pipefail

# ── 0. sanity ───────────────────────────────────────────────────────────────
if [[ $EUID -ne 0 ]]; then
    echo "Please run as root:  sudo bash install.sh"
    exit 1
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="/opt/lixie-stopwatch"
LOG_DIR="/var/log/lixie-stopwatch"
SERVICE_USER="lixie"
SERVICE_GROUP="lixie"
SERVICE_NAME="lixie-stopwatch.service"

echo "==> Lixie StopWatch installer"
echo "    source:      $SRC_DIR"
echo "    destination: $INSTALL_DIR"
echo

# ── 0b. self-update ─────────────────────────────────────────────────────────
# Run from a git clone, a re-run first pulls the latest code, so updating is
# just `sudo bash install.sh`. Set LIXIE_NO_PULL=1 to install what is here.
if [[ -z "${LIXIE_NO_PULL:-}" && -d "$SRC_DIR/.git" ]] && command -v git >/dev/null; then
    owner="$(stat -c %U "$SRC_DIR")"   # pull as the clone's owner, not root
    echo "==> Pulling the latest code (git, as $owner)"
    before="$(sha256sum "$SRC_DIR/install.sh")"
    if runuser -u "$owner" -- git -C "$SRC_DIR" pull --ff-only; then
        # The installer itself may have changed: continue with the new one.
        if [[ "$before" != "$(sha256sum "$SRC_DIR/install.sh")" ]]; then
            LIXIE_NO_PULL=1 exec bash "$SRC_DIR/install.sh" "$@"
        fi
    else
        echo "    git pull failed (offline or local changes?) — installing the code that is here." >&2
    fi
    echo
elif [[ ! -d "$SRC_DIR/.git" ]]; then
    echo "    (not a git clone — skipping the automatic update)"
    echo
fi

# ── 1. apt deps ─────────────────────────────────────────────────────────────
echo "==> [1/6] Installing apt packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
# Node: keep an existing install. NodeSource's nodejs ships its own npm and
# conflicts with Debian's npm package, so only add both when npm is missing.
node_pkgs=()
command -v npm >/dev/null || node_pkgs=(nodejs npm)
apt-get install -y \
    python3 python3-venv python3-pip \
    build-essential \
    rsync openssl git curl \
    "${node_pkgs[@]}"

# ── 2. user / group ─────────────────────────────────────────────────────────
echo "==> [2/6] Ensuring service user '$SERVICE_USER' exists"
if ! getent group  "$SERVICE_GROUP" >/dev/null; then groupadd --system "$SERVICE_GROUP"; fi
if ! getent passwd "$SERVICE_USER"  >/dev/null; then
    useradd --system --gid "$SERVICE_GROUP" --home-dir "$INSTALL_DIR" \
            --shell /usr/sbin/nologin --comment "Lixie StopWatch service" "$SERVICE_USER"
fi

# ── 3. copy source ──────────────────────────────────────────────────────────
echo "==> [3/6] Copying source to $INSTALL_DIR"
install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0755 "$INSTALL_DIR" "$LOG_DIR"
rsync -a --delete \
      --exclude '__pycache__' \
      --exclude 'instance/'           `# keep DB if it already exists` \
      --exclude 'node_modules' \
      --exclude 'venv' \
      --exclude '.git' \
      "$SRC_DIR/web-dashboard/backend/"   "$INSTALL_DIR/backend/"
rsync -a --delete \
      --exclude 'node_modules' \
      --exclude 'dist' \
      "$SRC_DIR/web-dashboard/dashboard/" "$INSTALL_DIR/dashboard/"

# ── 4. python venv + requirements ──────────────────────────────────────────
echo "==> [4/6] Setting up Python virtualenv"
if [[ ! -d "$INSTALL_DIR/venv" ]]; then
    python3 -m venv "$INSTALL_DIR/venv"
fi
"$INSTALL_DIR/venv/bin/pip" install --upgrade pip wheel
"$INSTALL_DIR/venv/bin/pip" install -r "$INSTALL_DIR/backend/requirements.txt"

install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0755 \
    "$INSTALL_DIR/backend/instance"

# ── 4b. HTTPS certificates ─────────────────────────────────────────────────
# A private CA is made once and kept: the firmware pins it (SERVER_CA_PEM in
# config.h, copy it from Settings → HTTPS in the dashboard). The server
# certificate is re-issued by the CA on every run for the current local IPs,
# public IP and hostname, so an IP change needs only a re-run, never a
# reflash. Extra names (DNS name, another IP):
# LIXIE_TLS_NAMES="lixie.example.com,10.0.0.5".
echo "==> Issuing the HTTPS certificate"
TLS_DIR="$INSTALL_DIR/backend/instance/tls"
install -d -m 0700 "$TLS_DIR"
san="DNS:localhost,DNS:$(hostname),DNS:$(hostname).local,IP:127.0.0.1"
for ip in $(hostname -I); do san="$san,IP:$ip"; done
# Public IP too (devices or browsers reaching the server through NAT). One
# HTTPS request to ipify; LIXIE_TLS_PUBLIC_IP=0 skips it.
if [[ "${LIXIE_TLS_PUBLIC_IP:-1}" != 0 ]]; then
    pub="$(curl -fsS -m 5 https://api.ipify.org 2>/dev/null || true)"
    if [[ "$pub" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ && ",$san," != *",IP:$pub,"* ]]; then
        san="$san,IP:$pub"
    elif [[ -z "$pub" ]]; then
        echo "    (public IP lookup failed — add it with LIXIE_TLS_NAMES if needed)"
    fi
fi
IFS=',' read -ra extra <<< "${LIXIE_TLS_NAMES:-}"
for n in "${extra[@]}"; do
    n="$(echo "$n" | xargs)"
    [[ -z "$n" ]] && continue
    if [[ "$n" =~ ^[0-9.]+$ || "$n" == *:* ]]; then san="$san,IP:$n"; else san="$san,DNS:$n"; fi
done
cat > "$TLS_DIR/openssl.cnf" <<EOF
[req]
distinguished_name = dn
prompt = no
[dn]
CN = Lixie StopWatch
[ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
[srv]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = $san
EOF
if [[ ! -f "$TLS_DIR/ca.crt" ]]; then
    openssl req -x509 -new -config "$TLS_DIR/openssl.cnf" -extensions ca \
        -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
        -subj "/CN=Lixie StopWatch local CA" -days 7300 \
        -keyout "$TLS_DIR/ca.key" -out "$TLS_DIR/ca.crt"
    echo "    new CA created — flash devices with the CA shown under Settings → HTTPS"
fi
openssl req -new -config "$TLS_DIR/openssl.cnf" \
    -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
    -subj "/CN=$(hostname)" -keyout "$TLS_DIR/server.key" -out "$TLS_DIR/server.csr"
openssl x509 -req -in "$TLS_DIR/server.csr" -CA "$TLS_DIR/ca.crt" -CAkey "$TLS_DIR/ca.key" \
    -set_serial "0x$(openssl rand -hex 16)" -days 3650 \
    -extfile "$TLS_DIR/openssl.cnf" -extensions srv -out "$TLS_DIR/server.crt"
rm -f "$TLS_DIR/server.csr"
chmod 0600 "$TLS_DIR"/*.key
echo "    valid for: $san"

# ── 5. build dashboard ─────────────────────────────────────────────────────
echo "==> [5/6] Building the React dashboard"
pushd "$INSTALL_DIR/dashboard" >/dev/null
npm ci
# vite.config.js has outDir '../backend/static', so the build lands straight
# in the folder Flask serves — no copy step needed.
npm run build
popd >/dev/null

# Make sure everything is owned by the service user.
chown -R "$SERVICE_USER":"$SERVICE_GROUP" "$INSTALL_DIR" "$LOG_DIR"

# ── 6. systemd unit ────────────────────────────────────────────────────────
echo "==> [6/6] Installing systemd service"
install -m 0644 "$SRC_DIR/lixie-stopwatch.service" \
    "/etc/systemd/system/$SERVICE_NAME"
systemctl daemon-reload
systemctl enable  "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

echo
echo "==> Done. Service is running."
echo "    systemctl status $SERVICE_NAME"
echo "    journalctl -u $SERVICE_NAME -f"
echo
echo "    Dashboard:  https://$(hostname -I | awk '{print $1}'):5000/"
echo "    API base:   https://$(hostname -I | awk '{print $1}'):5000/api/v1"
