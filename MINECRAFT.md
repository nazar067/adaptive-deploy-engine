# Minecraft manager (v0.3)

Install together with the matching client patch. Existing `telegram`, `website`, and legacy `minecraft` slots remain unchanged; the existing Minecraft data is not automatically migrated or deleted. The web panel displays it separately if deployed. The new manager supports 10 additional preprovisioned slots, `minecraft-01` through `minecraft-10`; each has a different Linux UID, private control directory and workload directory. The instance UUID is independent of the display name and Linux slot. A deleted slot can be reused with a new UUID. Delete permanently removes the world and other workload files; there is no automatic backup. Copy any important world before deleting. New server specifications are fixed after creation; start/retry reuses the specification. Editing an existing version/mod list and world migration are not implemented in this update.

## Upgrade

1. Apply the Engine and Client patches on the matching source trees (first `git apply --check`), then commit/push if using Git for distribution. Do not force a patch over divergent code. Both source paths are `/home/nazar067/adaptive-deploy-{engine,client}` and installed paths are `/opt/adaptive-deploy-{engine,client}`.
2. Do not upgrade while a deployment, build, Java installation or cleanup is active. Back up important Minecraft worlds and `/etc/adaptive-engine/config.json`. Existing services do not need to be removed.
3. As root, review and run `bash ops/install.sh` from Engine. It creates the users/directories, three new systemd templates, the aggregate resource slice, and a root-owned Java installation helper. Existing `config.json` is intentionally preserved. Restart `adaptive-engine` after installation to reload supplementary groups and code.
4. As `nazar067`, `npm ci` and `npm run build` in Client. As root, run its `bash ops/install.sh`, then `systemctl restart adaptive-web`. No database schema change or Nginx change is required.

## Configuration

Merge these keys into the existing Minecraft object (do not replace unrelated templates):

```json
{
  "enabled": true,
  "port": 25565,
  "port_min": 25565,
  "port_max": 25575,
  "bind_address": "0.0.0.0",
  "auto_install_java": true,
  "java_paths": {
    "21": "/usr/lib/jvm/java-21-openjdk-amd64/bin/java",
    "25": "/usr/lib/jvm/java-25-openjdk-amd64/bin/java"
  }
}
```

Configured Java paths are optional overrides. Engine also detects the standard OpenJDK installation for the platform. Automatic installation is limited to 8, 11, 16, 17, 21, 25 and uses the Ubuntu-configured apt repositories; packages unavailable on the OS cannot be installed automatically. It does not run arbitrary package commands. Installation may affect the OS default `java` alternative (AdaptiveDeploy uses a version-specific path). Set `auto_install_java` false to prohibit package changes. Preserve any previous `sha256` if the legacy local artifact deployment still uses it. New instances obtain the Mojang SHA-1 and generate local SHA-256 values automatically; no manual SHA-256 is required. Fabric's generated bootstrap JAR is downloaded over HTTPS from Fabric Meta and hashed locally, not independently vendor-checksummed.

For CurseForge, obtain an API key from https://console.curseforge.com/ and store it as root in `/etc/adaptive-engine/curseforge.env` (root:root, 0600):

```text
CURSEFORGE_API_KEY=YOUR_API_KEY
```

The Engine service loads it; the web client and workload UIDs do not. Restart the Engine once after changing the key. Modrinth requires no API key for public catalog access. Only official provider domains are allowed for catalog and artifact downloads. CurseForge CDN downloads carry the key only to allowed CurseForge hosts. The Engine refuses unavailable or third-party-restricted files.

## Supported versions and packs

- Vanilla: official dedicated-server releases with an installed or available Java runtime.
- Fabric: compatible stable loader from Fabric Meta, official generated server launcher.
- Forge: Minecraft 1.7.10 through 1.16.5 use legacy server JARs; modern releases use the official verified installer and generated `unix_args.txt`. Not every historical installer or modpack is still operational; see `MINECRAFT-LEGACY-FORGE.md`.
- Individual mods: Modrinth/CurseForge exact files, game and loader matching, recursive required dependency selection, basic conflict detection. No complete compatibility solver or guarantee that arbitrary mods work together.
- Modrinth: `.mrpack`, verified SHA-512 entries from `cdn.modrinth.com`, server-required files, common and server overrides. Files that are client-only or optional on server are skipped. Unsupported hosts/paths are rejected. Supported content directories are `mods`, `config`, `defaultconfigs`, `kubejs`, `scripts`, `datapacks`, `resourcepacks`, `global_packs`, `patchouli_books`, `openloader`, `crafttweaker`, `serverconfig`.
- CurseForge: Forge/Fabric modpacks with a downloadable standard client manifest AND a published server ZIP containing directly installable mods. No arbitrary startup scripts, no downloads that authors have forbidden, and no client-only manifest fallback. The installer does not execute pack-supplied shell scripts. Packs with other layouts or NeoForge/Quilt are not supported.
- Maximum 512 MiB per artifact, 3 GiB of provider downloads/expanded content per preparation, 300 selected/resolved mods (100 directly selected), 3,000 payload files; 10,000 ZIP entries. Unsupported or very large packs fail explicitly.

## Paths and commands

New instance example:

```
/var/lib/adaptive-workloads/minecraft-01/data/
/var/lib/adaptive-engine/control/minecraft-01/instance.json
/var/lib/adaptive-engine/control/minecraft-01/launch.json
```

```bash
systemctl status adaptive-mc-run@minecraft-01.service --no-pager -l
journalctl -u adaptive-mc-build@minecraft-01.service -n 100 --no-pager
journalctl -u adaptive-mc-run@minecraft-01.service -n 100 --no-pager
journalctl -u adaptive-engine -n 100 --no-pager
```

Instances are not enabled for OS autostart by default. Per unit memory cap is 6 GiB (Java heap 512–4096 MiB), aggregate slice cap is 50% of physical RAM, MemoryHigh 40%, CPUQuota 600%; adjust root-owned unit/slice settings to suit the server. Installation jobs are serial; Minecraft servers run concurrently. Ports are reserved even when stopped; deletion releases the reservation. An external program may still race for a TCP port, so the Engine rechecks before launching. Firewalls and public port exposure stay under administrator control. `bind_address=127.0.0.1` keeps Minecraft local; set `0.0.0.0` and open only selected TCP ports if external players should connect.

This is isolation between local Unix users, not a fully sandboxed multi-tenant service. Mods are executable third-party Java code, even when checksums match. Make sure PostgreSQL and other localhost network services do not trust unauthenticated connections. For mutually untrusted workloads, stronger network isolation and containers/VMs are recommended. Do not give the web service root privileges.
