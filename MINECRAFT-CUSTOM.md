# Custom Minecraft mods

Select custom in the creation form, add up to 500 `.jar` files, choose a loader (Fabric, Forge or NeoForge), Minecraft version and the compatible loader build. The form submits all selected files in one authenticated multipart request. Upload and initial request validation errors leave the form intact. The instance is then queued, and JAR validation and scanning run as deployment steps. Existing pack/Vanilla deployments are unchanged. No editing of an already-created instance's loader/mods is provided here.

## Administrator setup

Install ClamAV and its signature updater, and install the new Python dependency in the existing venv:

```sh
apt update
apt install clamav clamav-freshclam clamav-daemon clamdscan
bash ops/configure-clamav.sh
/opt/adaptive-deploy-engine/.venv/bin/python -m pip install -r /home/nazar067/adaptive-deploy-engine/requirements.txt
```

Ensure the updater has obtained current databases (`clamdscan --version`, `journalctl -u clamav-freshclam -n 40`). If initial update is required, stop the updater service, run `freshclam`, then start it again. Run `ops/install.sh` and restart Engine when jobs are idle. See `MINECRAFT-ANTIVIRUS.md` for the daemon policy, cache and diagnostic commands. The scanner fails closed on errors, detection, timeout or stale signatures. No API credentials are passed to the scanner.

Add the **exact** `location = /api/minecraft/instances/custom` from the client repo's `ops/nginx.conf` into the active HTTPS virtual host, not a second conflicting server block. Validate with `nginx -t`, reload. Other endpoints retain 32 KiB request limits. The request must have Content-Length. Upload limits: 500 files, 128 MiB per file, 512 MiB total, 513 MiB including multipart overhead, 256 MiB expanded per JAR and 2 GiB aggregate top-level expanded size. One multipart upload at a time. Temporary input is spooled to disk; keep sufficient free space for both upload and payload copies. Antivirus scanning has a 20-minute overall batch budget, independently of the HTTP upload. If the browser loses its connection while uploading or saving files, the accepted operation may still create a server; refresh the instance list before retrying.

To permit 16 GiB Java heap, set `minecraft.max_heap_mb` to `16384` in `/etc/adaptive-engine/config.json`. Existing default is 4096. Check actual RAM and the slice limit first. If appropriate, set a systemd drop-in for `adaptive-mc-run@.service` with `[Service]` and `MemoryMax=20G` (JVM native overhead is additional to heap). Run `systemctl daemon-reload`; existing servers retain their configured heap. The shared slice remains bounded at 50% of host RAM, and can prevent concurrent large servers from starting. Do not disable it blindly.

## Safety and compatibility

Filenames, actual ZIP/JAR format, archive entry paths, duplicate names, encryption, top-level expanded sizes and CRC are checked. Basic Fabric JSON and Forge/NeoForge TOML metadata checks detect clear loader, game-version and client-only Fabric mismatches; complex version ranges, nested libraries and cross-mod dependencies are left to the actual loader. NeoForge build choices use official Maven metadata, and the installer manifest is checked against the selected game version. Uploaded JARs are stored in the private Engine-owned slot; the deployment worker validates and scans them before they can be copied into a workload payload or executed. This does not certify trust, detect all malware, or constitute a security sandbox. Mods execute as the existing unprivileged per-instance UID and can still access permitted files and the network. Only install mods from trusted sources; use a separate VM for genuinely untrusted code. Never run as root. No uploaded installer/scripts are executed by Engine.

For custom servers a successful start requires the Minecraft Done message from the current launch and a stable local TCP listener. Known loader/runtime errors are summarized on the overview; full journal lines are in Console. Missing dependencies are not downloaded automatically for custom mods. Fix errors by correcting the selected files/versions and creating a new instance; delete a failed instance only after checking whether its world needs preserving. Existing mods.zip exports work unchanged.
