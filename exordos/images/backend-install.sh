#!/usr/bin/env bash

# Copyright 2026 Genesis Corporation
#
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

set -eu
set -x
set -o pipefail

install -d -m 0755 /etc/workspace/workspace.conf.d /etc/nginx/workspace.d/locations

GC_PATH="/opt/workspace"
GC_CFG_DIR=/etc/workspace
VENV_PATH="$GC_PATH/.venv"

WORKSPACE_BINARIES=(
    workspace-api
    workspace-messenger-worker
    workspace-messenger-events
    workspace-push-handler
    workspace-push-sender
)
WORKSPACE_HELPERS=(
    backend-bootstrap.sh:workspace-bootstrap
    workspace-nginx-reload.sh:workspace-nginx-reload
    workspace-reload-config.sh:workspace-reload-config
    workspace-restart-services.sh:workspace-restart-services
)

disable_packaged_nginx_service() {
    if command -v systemctl >/dev/null 2>&1; then
        sudo systemctl disable --now nginx.service >/dev/null 2>&1 || true
        sudo systemctl reset-failed nginx.service >/dev/null 2>&1 || true
    fi

    sudo rm -f /etc/systemd/system/multi-user.target.wants/nginx.service
}

source "$GC_PATH/exordos/images/install-universal-agent-umask.sh"
source "$GC_PATH/exordos/images/configure-bootstrap-timeout.sh"

sudo env DEBIAN_FRONTEND=noninteractive apt-get \
    -o DPkg::Lock::Timeout=600 \
    update
sudo env DEBIAN_FRONTEND=noninteractive apt-get \
    -o DPkg::Lock::Timeout=600 \
    install -y \
    ca-certificates \
    curl \
    libev-dev \
    logrotate \
    nginx \
    openssh-server \
    postgresql-client \
    procps

sudo systemctl enable ssh.service

if ! getent group workspace >/dev/null; then
    sudo groupadd --system workspace
fi
if ! getent passwd workspace >/dev/null; then
    sudo useradd \
        --system \
        --gid workspace \
        --home-dir /var/lib/workspace \
        --shell /usr/sbin/nologin \
        workspace
fi

sudo mkdir -p \
    "$GC_CFG_DIR" \
    /etc/nginx/conf.d \
    /etc/nginx/sites-available \
    /etc/nginx/sites-enabled \
    /etc/nginx/workspace.d \
    /var/lib/workspace/messenger/files \
    /usr/local/bin
sudo cp "$GC_PATH/etc/workspace/logging.yaml" "$GC_CFG_DIR/"

cd "$GC_PATH"
# The copied checkout can inherit mode 0700. Workers drop privileges before
# psycopg imports its UUID loader on the first request.
sudo chmod a+x "$GC_PATH"
uv sync --locked --no-dev
sudo -u nobody "$VENV_PATH/bin/python" - <<'PY'
import psycopg


for fmt in psycopg.pq.Format:
    psycopg.adapt.Transformer().get_loader(2950, fmt)
PY

sudo rm -f /usr/bin/workspace-history-import /usr/bin/workspace-zulip-realtime \
    /usr/bin/workspace-zulip-incoming /usr/bin/workspace-zulip-history /usr/bin/workspace-zulip-outgoing

for binary in "${WORKSPACE_BINARIES[@]}"; do
    sudo ln -sf "$VENV_PATH/bin/$binary" "/usr/bin/$binary"
done

for helper in "${WORKSPACE_HELPERS[@]}"; do
    src="${helper%%:*}"
    dst="${helper##*:}"
    sudo install -m 0755 "$GC_PATH/exordos/images/$src" "/usr/local/bin/$dst"
done

sudo rm -f /etc/nginx/sites-enabled/default
disable_packaged_nginx_service

# Replace the package rules for these paths so logrotate reads each log once.
sudo install -m 0644 "$GC_PATH/exordos/images/workspace-rsyslog.logrotate" \
    /etc/logrotate.d/rsyslog
sudo install -m 0644 "$GC_PATH/exordos/images/workspace-nginx.logrotate" \
    /etc/logrotate.d/nginx
sudo install -D -m 0644 "$GC_PATH/exordos/images/workspace-logrotate-timer.conf" \
    /etc/systemd/system/logrotate.timer.d/workspace.conf
sudo install -D -m 0644 "$GC_PATH/exordos/images/workspace-logrotate-service.conf" \
    /etc/systemd/system/logrotate.service.d/workspace.conf
sudo install -m 0755 "$GC_PATH/exordos/images/workspace-prune-log-archives.py" \
    /usr/local/bin/workspace-prune-log-archives
sudo install -D -m 0644 "$GC_PATH/exordos/images/workspace-journald.conf" \
    /etc/systemd/journald.conf.d/50-workspace.conf
sudo systemctl daemon-reload
sudo systemctl enable logrotate.timer

# Only builds supplied with the pinned media artifact run an SFU.
rtc_archive="$GC_PATH/exordos/images/livekit_1.14.1_linux_amd64.tar.gz"
if [ -f "$rtc_archive" ]; then
    echo "29343c0fec9fd0ef87e68fd339eb7aae4b8c9c22217db7b5695bb0290f91eb54  $rtc_archive" | sha256sum -c -
    sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y nftables
    sudo install -m 0644 "$GC_PATH/exordos/images/livekit.nft" /etc/workspace/livekit.nft
    if ! sudo grep -Fxq 'include "/etc/workspace/livekit.nft"' /etc/nftables.conf; then
        printf '\ninclude "/etc/workspace/livekit.nft"\n' | sudo tee -a /etc/nftables.conf >/dev/null
    fi
    sudo tar -xzf "$rtc_archive" -C /usr/local/bin livekit-server
    sudo install -m 0644 "$GC_PATH/exordos/images/workspace-livekit.service" \
        /etc/systemd/system/workspace-livekit.service
    sudo systemctl daemon-reload
    sudo systemctl enable workspace-livekit.service
fi
