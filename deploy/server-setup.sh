#!/usr/bin/env bash
# ONE-TIME setup of a fresh Ubuntu 24.04 server (AWS EC2). Run as the default user (ubuntu):
#   curl -fsSL https://raw.githubusercontent.com/rakesh-508/AI-GATEWAY/main/deploy/server-setup.sh | bash
# Installs Docker, a firewall, swap, automatic security updates, the code, and the daily DB backup.
set -euo pipefail

REPO=https://github.com/rakesh-508/AI-GATEWAY.git
APP_DIR=/opt/tomato

echo "==> System updates"
sudo apt-get update -y
sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -y
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y git curl ufw unattended-upgrades

echo "==> Docker"
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sudo sh
fi
sudo usermod -aG docker "$USER"
sudo systemctl enable --now docker

echo "==> Firewall: only SSH, HTTP, HTTPS"
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 443/udp
sudo ufw --force enable

echo "==> 2 GB swap (safety net for 4 GB RAM during image builds)"
if [ ! -f /swapfile ]; then
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "==> Automatic security updates"
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

echo "==> Code in $APP_DIR"
sudo mkdir -p "$APP_DIR" && sudo chown "$USER":"$USER" "$APP_DIR"
if [ ! -d "$APP_DIR/.git" ]; then git clone "$REPO" "$APP_DIR"; else git -C "$APP_DIR" pull --ff-only; fi

echo "==> Daily database backup at 02:30 (keeps 7 days)"
sudo mkdir -p /opt/tomato-backups && sudo chown "$USER":"$USER" /opt/tomato-backups
# a new server has no crontab yet: "crontab -l" fails and grep may find nothing, both fine here
{ crontab -l 2>/dev/null | grep -v tomato-backup || true
  echo "30 2 * * * bash $APP_DIR/deploy/backup.sh >> /opt/tomato-backups/backup.log 2>&1 # tomato-backup"; } | crontab -

cat <<MSG

Done. Next:
  1. Log out and back in (so 'docker' works without sudo).
  2. cd $APP_DIR && cp deploy/.env.production.example .env && nano .env    (fill in the values)
  3. bash deploy/deploy.sh
MSG
