#!/usr/bin/env bash
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run from root after reviewing source'; exit 1; }
cd "$(dirname "$0")/.."
# Dependencies are installed separately by the administrator. A prepared venv is required.
[[ -x /opt/adaptive-deploy-engine/.venv/bin/python ]] || { echo 'Prepare /opt/adaptive-deploy-engine/.venv first (see README)'; exit 1; }
getent group adaptive-api >/dev/null || groupadd --system adaptive-api
id adaptive-engine >/dev/null 2>&1 || useradd --system --gid adaptive-api --no-create-home --shell /usr/sbin/nologin adaptive-engine
install -d -m 0755 /opt/adaptive-deploy-engine /opt/adaptive-deploy-engine/artifacts /etc/adaptive-engine /var/lib/adaptive-workloads /var/lib/adaptive-engine /var/lib/adaptive-engine/control
install -d -o adaptive-engine -g adaptive-api -m 0700 /var/lib/adaptive-engine/jobs
install -m 0644 main.py model.py planner.py worker.py minecraft.py mc_runtime.py mc_catalog.py mc_instances.py mc_worker.py mc_console.py mc_settings.py mc_mods.py mc_upload.py mc_antivirus.py /opt/adaptive-deploy-engine/
[[ -f /etc/adaptive-engine/config.json ]] || install -m 0644 config.example.json /etc/adaptive-engine/config.json
rules=$(mktemp); trap 'rm -f "$rules"' EXIT
install -o root -g root -m 0755 ops/adaptive-install-java /usr/local/sbin/adaptive-install-java
install -o root -g root -m 0755 ops/adaptive-mc-admin /usr/local/sbin/adaptive-mc-admin
# Helper validates every argument and enforces a root-owned port policy.
printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/local/sbin/adaptive-mc-admin firewall *\n' >> "$rules"
printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/local/sbin/adaptive-mc-admin logs *\n' >> "$rules"
for major in 8 11 16 17 21 25; do
  printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/local/sbin/adaptive-install-java %s\n' "$major" >> "$rules"
done
for slot in telegram website minecraft minecraft-{01..10}; do
  u=adaptive-$slot
  id "$u" >/dev/null 2>&1 || useradd --system --user-group --no-create-home --shell /usr/sbin/nologin "$u"
  usermod -aG "$u" adaptive-engine
  install -d -o adaptive-engine -g "$u" -m 2750 "/var/lib/adaptive-engine/control/$slot"
  install -d -o "$u" -g "$u" -m 0750 "/var/lib/adaptive-workloads/$slot"
  if [[ "$slot" == minecraft-?? ]]; then
    for verb in start stop; do
      printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/bin/systemctl %s adaptive-mc-run@%s.service\n' "$verb" "$slot" >> "$rules"
    done
    for kind in build clean settings; do
      printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/bin/systemctl start adaptive-mc-%s@%s.service\n' "$kind" "$slot" >> "$rules"
    done
    continue
  fi
  for verb in start stop restart; do
    printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/bin/systemctl %s adaptive-run@%s.service\n' "$verb" "$slot" >> "$rules"
  done
  printf 'adaptive-engine ALL=(root) NOPASSWD: /usr/bin/systemctl start adaptive-build@%s.service\n' "$slot" >> "$rules"
done
visudo -cf "$rules"
install -o root -g root -m 0440 "$rules" /etc/sudoers.d/adaptive-engine
install -m 0644 ops/*.service ops/adaptive-minecraft.slice /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now adaptive-engine.service
# Enable workload autostart manually after successful first deployment (see README).
