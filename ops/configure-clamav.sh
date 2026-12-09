#!/usr/bin/env bash
# Configure Ubuntu's existing ClamAV service. Run only while AdaptiveDeploy jobs are idle.
set -euo pipefail
[[ $EUID == 0 ]] || { echo 'Run as root'; exit 1; }
cd "$(dirname "$0")/.."
command -v clamdscan >/dev/null || { echo 'Install clamav-daemon and clamdscan first'; exit 1; }
id adaptive-engine >/dev/null || { echo 'Install AdaptiveDeploy Engine first'; exit 1; }
conf=/etc/clamav/clamd.conf
[[ -f "$conf" ]] || { echo "Missing $conf"; exit 1; }
backup="$conf.adaptive-backup.$(date +%Y%m%d-%H%M%S)"
cp -a "$conf" "$backup"
echo "Backup: $backup"
# Preserve unrelated package settings; remove duplicates of the policy keys.
/usr/bin/python3 - "$conf" <<'PY'
import sys
from pathlib import Path
from mc_antivirus import REQUIRED
p=Path(sys.argv[1])
policy=dict(REQUIRED, LocalSocketGroup='clamav',LocalSocketMode='660',FixStaleSocket='yes',User='clamav')
remove=set(policy)|{'TCPSocket','TCPAddr'}
lines=[line for line in p.read_text().splitlines() if not line.strip() or line.strip().split()[0] not in remove]
p.write_text('\n'.join(lines+['', '# AdaptiveDeploy local scanning policy']+[f'{k} {v}' for k,v in policy.items()])+'\n')
PY
# Some Ubuntu packages use socket activation. Make its permissions agree with clamd.conf.
if systemctl cat clamav-daemon.socket >/dev/null 2>&1; then
    install -d -m 0755 /etc/systemd/system/clamav-daemon.socket.d
    cat > /etc/systemd/system/clamav-daemon.socket.d/adaptive-deploy.conf <<'EOF'
[Socket]
ListenStream=
ListenStream=/run/clamav/clamd.ctl
SocketUser=clamav
SocketGroup=clamav
SocketMode=0660
EOF
    systemctl daemon-reload
    systemctl stop clamav-daemon.service clamav-daemon.socket
    systemctl enable --now clamav-daemon.socket
fi
usermod -aG clamav adaptive-engine
systemctl enable --now clamav-freshclam.service
systemctl enable clamav-daemon.service
systemctl restart clamav-daemon.service
runuser -u adaptive-engine -- clamdscan --ping=60:2
# Validate the actual loaded signatures and configuration as the Engine user.
# Use the installed module later; here the source directory must be readable by the Engine UID.
echo 'ClamAV is listening. Install the updated Engine and restart it to pick up the new group.'
