# Custom-mod antivirus upgrade

The existing upload endpoint still requires administrator authentication, Content-Length and bounded multipart input. It stores files privately and queues a deployment. Structure, compatibility and malware checks are now worker steps, not a blocking HTTP request. The original JAR size/entry/CRC checks remain. A failed scan blocks Java/loader preparation and server launch. Retry a failed deployment with the same files after fixing the scanner; delete/recreate if the files themselves need changing. Failed instances reserve a slot and port until deleted.

## Install on Ubuntu (root, no active AdaptiveDeploy jobs)

```sh
apt update
apt install -y clamav-daemon clamdscan clamav-freshclam
cd /home/nazar067/adaptive-deploy-engine
bash ops/configure-clamav.sh
bash ops/install.sh
systemctl restart adaptive-engine
```

The configuration script backs up `/etc/clamav/clamd.conf`, updates only the relevant policy keys, disables TCP listening, grants `adaptive-engine` membership of `clamav`, and aligns the optional systemd socket unit with local socket mode 0660. Review it before running if this daemon serves other applications. Restarting Engine is needed to pick up group membership. Existing Nginx and Client upload routes do not need changing. Freshclam must have downloaded the current databases. If the daemon fails, inspect `journalctl -u clamav-daemon -n 80 --no-pager` and the freshclam journal. The implementation is intended for Ubuntu's standard `clamav-daemon.service`, `/etc/clamav/clamd.conf`, `/var/lib/clamav` and `/run/clamav/clamd.ctl`, with ClamAV 1.5.x (the observed server version was 1.5.4).

The policy keeps `AlertExceedsMax yes`, `AlertEncrypted yes`, archive scans, 256 MiB maximum file size, 512 MiB maximum expanded scan size, 40,000 entries, recursion limit 32, and signature age limit 7 days. `MaxScanTime 300000` is **milliseconds** (300 s per scan). Four parallel file requests are allowed; a batch has a 1,200-second budget. The daemon keeps signature databases in memory. Engine uses the official `clamdscan --stream` client over the local Unix socket (INSTREAM). This avoids the FILDES descriptor path, which returned intermittent `Not a regular file. ERROR` during parallel scans on the target server. `StreamMaxLength 256M` is required; the application still limits each upload to 128 MiB. No permissions on the private upload directory are granted to the daemon and no TCP listener is enabled. Re-run `ops/configure-clamav.sh` when upgrading from the descriptor-based policy. The policy revision invalidates previous cached verdicts. Only a complete `OK` response counts as clean; detections, heuristic limit alerts, missing responses and scan errors block deployment. No fallback to a weaker scanner or bypass for particular filenames.

## Verify and diagnose

```sh
systemctl status clamav-daemon clamav-freshclam adaptive-engine --no-pager -l
runuser -u adaptive-engine -- clamdscan --ping=5
runuser -u adaptive-engine -- /opt/adaptive-deploy-engine/.venv/bin/python -c "import sys; sys.path.insert(0,'/opt/adaptive-deploy-engine'); import mc_antivirus as a; print('ClamAV generation:',a.generation())"
time clamdscan --stream --no-summary /root/LOTRModv36.15.jar
```

The generation check validates the configured policy, live daemon and signature freshness and compares its loaded daily database version with the on-disk database. If an update is in progress, retry after clamd reloads its databases. A limit alert is an incomplete scan, not proof of malware or safety. A 300-second timeout may still be insufficient for unusual files; inspect the exact signature/error rather than adding an allowlist or disabling limit alerts.

## Cache and progress

The private SQLite cache is `/var/lib/adaptive-engine/jobs/antivirus-cache.sqlite3`. SHA-256 is calculated over full JAR contents. Identical bytes can reuse a successful result for up to 24 hours within the same daemon invocation, policy fingerprint and observed database generation. Cache is bounded to 10,000 rows, and failures are never cached as clean. The loaded daily version and on-disk database metadata are checked before and after each batch. When a non-daily database changes during an invocation, cache reuse is disabled until the daemon restarts. Restart clamd after manual changes to signatures or scanner configuration. Structural and loader compatibility checks still run for each deployment, even for cached files. An unavailable or corrupt SQLite cache only disables the optimization; the daemon is still required. To clear the cache, do so while Engine jobs are idle (remove the SQLite file as root).

The existing instance overview displays the progress `ClamAV: done/total ... (cache: hits)` and a clear failure reason. The shared deployment executor remains serial across deployments; scanning a batch uses four worker threads within that deployment. No separate daemon task is promised outside the existing job system. Neither a clean scan nor SHA-256 caching guarantees the mod is trustworthy. Mods remain third-party executable code; only use trusted sources, and prefer separate VMs for genuinely untrusted mods.
