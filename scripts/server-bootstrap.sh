#!/usr/bin/env bash
# One-time, idempotent server bootstrap. Run manually by the owner as root ONCE
# on a fresh Debian/Ubuntu VPS. It is never executed by CI.
#
# Usage:
#   sudo REPO_URL=git@github.com:<owner>/kambhaau-django.git ./scripts/server-bootstrap.sh
#
# Optional env:
#   APP_DIR      checkout location (default /opt/kambhaau-django)
#   DEPLOY_USER  SSH deploy user (default: $SUDO_USER, else ubuntu)
#
# What it does (safe to re-run):
#   - installs docker + compose plugin (docker.io fallback) + git + openssl + ufw
#   - allows OpenSSH, 80/tcp and 443/tcp in ufw and enables ufw
#   - adds DEPLOY_USER to the docker group
#   - creates an ed25519 GitHub deploy key (read-only) usable by git over SSH
#   - clones REPO_URL into APP_DIR when APP_DIR/.git is absent
#   - creates .env from .env.production.example with random secrets ONLY when
#     .env does not exist yet (existing .env is never overwritten)
set -euo pipefail

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi

APP_DIR="${APP_DIR:-/opt/kambhaau-django}"
DEPLOY_USER="${DEPLOY_USER:-${SUDO_USER:-ubuntu}}"
REPO_URL="${REPO_URL:-}"

echo "==> Installing base packages (docker, compose plugin, git, openssl, ufw)"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y ca-certificates git openssl openssh-client ufw

if ! command -v docker >/dev/null 2>&1; then
  # Distro packages only: never pipe a remote script into a shell. If docker.io
  # is unavailable, add Docker's apt repository manually
  # (https://docs.docker.com/engine/install/) and re-run this script.
  if ! apt-get install -y docker.io; then
    echo "ERROR: could not install docker.io from the distro repositories." >&2
    echo "       Add Docker's apt repository (or install Docker CE) manually, then re-run." >&2
    exit 1
  fi
fi
if ! docker compose version >/dev/null 2>&1; then
  apt-get install -y docker-compose-v2 2>/dev/null \
    || apt-get install -y docker-compose-plugin 2>/dev/null \
    || apt-get install -y docker-compose 2>/dev/null \
    || true
fi
if ! docker compose version >/dev/null 2>&1 && ! command -v docker-compose >/dev/null 2>&1; then
  echo "ERROR: no Docker Compose plugin could be installed (tried docker-compose-v2, docker-compose-plugin, docker-compose)." >&2
  echo "       Install Docker Compose manually and re-run this script." >&2
  exit 1
fi
if command -v systemctl >/dev/null 2>&1; then
  systemctl enable --now docker >/dev/null 2>&1 || true
fi

echo "==> Configuring firewall (ufw: OpenSSH, 80/tcp, 443/tcp)"
if command -v ufw >/dev/null 2>&1; then
  ufw allow OpenSSH >/dev/null
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
  ufw --force enable >/dev/null
fi

USER_EXISTS=1
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  USER_EXISTS=0
  echo "WARNING: deploy user '${DEPLOY_USER}' does not exist; create it and re-run with DEPLOY_USER=<user>" >&2
else
  usermod -aG docker "$DEPLOY_USER"
fi
DEPLOY_HOME="$(getent passwd "$DEPLOY_USER" 2>/dev/null | cut -d: -f6 || true)"
DEPLOY_HOME="${DEPLOY_HOME:-/root}"

run_as_deploy_user() {
  if [ "$(id -u "$DEPLOY_USER")" -eq 0 ]; then
    "$@"
  else
    runuser -u "$DEPLOY_USER" -- "$@"
  fi
}

mkdir -p "$APP_DIR"
if [ "$USER_EXISTS" = "1" ]; then
  chown "$DEPLOY_USER":"$DEPLOY_USER" "$APP_DIR"
fi

echo "==> GitHub deploy key (read-only; add the public key under repo Settings > Deploy keys)"
SSH_DIR="${DEPLOY_HOME}/.ssh"
DEPLOY_KEY="${SSH_DIR}/kambhaau_deploy"
mkdir -p "$SSH_DIR"
chmod 700 "$SSH_DIR"
if [ "$USER_EXISTS" = "1" ]; then
  chown "$DEPLOY_USER":"$DEPLOY_USER" "$SSH_DIR"
fi
if [ ! -f "$DEPLOY_KEY" ]; then
  ssh-keygen -t ed25519 -N "" -C "kambhaau-deploy@$(hostname)" -f "$DEPLOY_KEY" >/dev/null
  chmod 600 "$DEPLOY_KEY"
  chmod 644 "${DEPLOY_KEY}.pub"
  if [ "$USER_EXISTS" = "1" ]; then
    chown "$DEPLOY_USER":"$DEPLOY_USER" "$DEPLOY_KEY" "${DEPLOY_KEY}.pub"
  fi
else
  echo "Existing deploy key kept: ${DEPLOY_KEY}"
fi
SSH_CONFIG="${SSH_DIR}/config"
touch "$SSH_CONFIG"
chmod 600 "$SSH_CONFIG"
if [ "$USER_EXISTS" = "1" ]; then
  chown "$DEPLOY_USER":"$DEPLOY_USER" "$SSH_CONFIG"
fi
if ! grep -q "Host github.com" "$SSH_CONFIG"; then
  {
    echo "Host github.com"
    echo "  IdentityFile ${DEPLOY_KEY}"
    echo "  IdentitiesOnly yes"
  } >> "$SSH_CONFIG"
fi
echo "Public deploy key (add it to the GitHub repo as a read-only Deploy key):"
echo "----------------------------------------------------------------------"
cat "${DEPLOY_KEY}.pub"
echo "----------------------------------------------------------------------"

if [ ! -d "$APP_DIR/.git" ]; then
  if [ -z "$REPO_URL" ] || [ "$REPO_URL" = "CHANGE-ME" ]; then
    echo "REPO_URL is not set; clone manually after adding the deploy key:"
    echo "  sudo -u ${DEPLOY_USER} git clone git@github.com:<owner>/kambhaau-django.git '${APP_DIR}'"
  else
    echo "==> Cloning ${REPO_URL} into ${APP_DIR}"
    if ! run_as_deploy_user git clone "$REPO_URL" "$APP_DIR"; then
      echo "ERROR: clone failed. Add the deploy key above to the GitHub repo (read-only) and re-run," >&2
      echo "or clone manually as ${DEPLOY_USER}: git clone ${REPO_URL} ${APP_DIR}" >&2
      exit 1
    fi
  fi
else
  echo "Repository already present in ${APP_DIR}; skipping clone."
fi

ENV_FILE="${APP_DIR}/.env"
EXAMPLE_FILE="${APP_DIR}/.env.production.example"
if [ -f "$ENV_FILE" ]; then
  echo "Existing ${ENV_FILE} kept untouched (never overwritten)."
elif [ -f "$EXAMPLE_FILE" ]; then
  echo "==> Creating ${ENV_FILE} from .env.production.example with random secrets"
  cp "$EXAMPLE_FILE" "$ENV_FILE"
  # Lock the file down immediately, before any secret is written into it.
  chmod 600 "$ENV_FILE"
  POSTGRES_PW="$(openssl rand -hex 24)"
  DJANGO_KEY="$(openssl rand -hex 32)"
  ADMIN_TOKEN_VALUE="$(openssl rand -hex 24)"
  REPLICATION_PW="$(openssl rand -hex 24)"
  sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${POSTGRES_PW}|" "$ENV_FILE"
  sed -i "s|^DJANGO_SECRET_KEY=.*|DJANGO_SECRET_KEY=${DJANGO_KEY}|" "$ENV_FILE"
  sed -i "s|^ADMIN_TOKEN=.*|ADMIN_TOKEN=${ADMIN_TOKEN_VALUE}|" "$ENV_FILE"
  sed -i "s|^POSTGRES_REPLICATION_PASSWORD=.*|POSTGRES_REPLICATION_PASSWORD=${REPLICATION_PW}|" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  if [ "$USER_EXISTS" = "1" ]; then
    chown "$DEPLOY_USER":"$DEPLOY_USER" "$ENV_FILE"
  fi
else
  echo "No ${EXAMPLE_FILE} yet; after cloning, copy it to ${ENV_FILE} and fill in the values."
fi

cat <<EOF

Next steps
----------
1. Edit ${ENV_FILE}: set DJANGO_ALLOWED_HOSTS, CORS_ORIGINS, CADDY_DOMAIN and
   CADDY_EMAIL to your real hostname. Optionally set ENABLE_REPLICA=1 and
   POSTGRES_REPLICA_HOST=postgres-replica for the same-server demo replica.
2. Point a DNS A record at this server and allow 80/443 in any cloud firewall.
3. Log out and back in (docker group), then from your machine push to main or
   run the GitHub "Deploy" workflow. It SSHes in as ${DEPLOY_USER}@<server>,
   resets to origin/main and runs scripts/deploy.sh.
4. Manual fallback: sudo -u ${DEPLOY_USER} bash -c 'cd ${APP_DIR} && ./scripts/deploy.sh'
5. HTTPS: docker compose --profile caddy up -d --build (with CADDY_DOMAIN set).
EOF
