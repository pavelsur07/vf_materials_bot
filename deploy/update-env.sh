#!/usr/bin/env bash
set -euo pipefail

# Update .env on the production server from the local .env file.
# Run from the project root on your local machine.

SERVER_IP="109.73.204.179"
DEPLOY_USER="deploy_user"
WORK_DIR="/opt/vashfindir"
SERVICE_NAME="vf-materials-bot"
ADMIN_SERVICE_NAME="vf-materials-bot-admin"
LOCAL_ENV=".env"

# Apply a narrow patch from stdin on the target host, before the next deployment.
# No copying secrets between hosts, no restart of unrelated services.
if [[ "${1:-}" == "--editorial" ]]; then
    umask 077
    [[ -f "$LOCAL_ENV" && ! -L "$LOCAL_ENV" ]] || exit 1
    exec 9<"$LOCAL_ENV"
    flock -n 9
    tmp="$(mktemp .env.editorial.XXXXXXXX)"
    trap 'rm -f -- "$tmp"' EXIT
    awk '
        FILENAME == "-" {
            if ($0 !~ /^EDITORIAL_[A-Z_]+=/ || $0 ~ /[[:cntrl:]]/) exit 2
            key = substr($0,1,index($0,"=")-1)
            if (key in patch) exit 2
            patch[key]=$0
            next
        }
        {
            key = substr($0,1,index($0,"=")-1)
            if (!(key in patch)) print
        }
        END {
            if (!length(patch)) exit 2
            for (key in patch) print patch[key]
        }
    ' - "$LOCAL_ENV" > "$tmp"
    chown --reference="$LOCAL_ENV" "$tmp"
    chmod 600 "$tmp"
    mv -f -- "$tmp" "$LOCAL_ENV"
    trap - EXIT
    echo "Editorial settings updated. Restart API and worker on deployment."
    exit 0
fi
[[ $# == 0 ]] || exit 2

if [[ ! -f "$LOCAL_ENV" ]]; then
    echo "ERROR: $LOCAL_ENV not found in current directory"
    exit 1
fi

echo "==> Copying $LOCAL_ENV to server..."
scp -i "~/.ssh/vf_materials_bot_deploy" "$LOCAL_ENV" "$DEPLOY_USER@$SERVER_IP:$WORK_DIR/.env"

echo "==> Restarting services..."
ssh -i "~/.ssh/vf_materials_bot_deploy" -o StrictHostKeyChecking=no "$DEPLOY_USER@$SERVER_IP" \
    "sudo systemctl restart $SERVICE_NAME && \
if grep -qE '^ADMIN_SECRET_KEY=.+' $WORK_DIR/.env; then sudo systemctl restart $ADMIN_SERVICE_NAME; fi && \
sudo systemctl is-active $SERVICE_NAME"

echo "==> .env updated and services restarted."
