# Modpack-first Minecraft creation

Apply this change together with the matching client patch. Existing instances, worlds, firewall rules and the database are unchanged. The client now searches modpack projects without a game-version or loader filter. Once a project is chosen it loads the project's actual files, derives available Forge/Fabric/NeoForge combinations, and filters game and pack releases by that selection. Load more versions to see older pages (50 source files per page). Vanilla creation remains unchanged. The custom/uploaded-pack UI is intentionally disabled. Older individual-mod API routes remain for compatibility.

## Provider compatibility

- CurseForge: Minecraft modpack class 4471. Catalog versions require a downloadable parent file with a published server pack ID. Actual server file availability, hashes, manifest and supported archive layout are checked during installation. Authors' restrictions are not bypassed.
- Modrinth: `.mrpack`, server-compatible project/version, supported loader and game release. The existing server content and allowed-host policy remains in effect.
- NeoForge: modern Minecraft 1.20.2+ modpacks only. The exact loader version is read from the selected pack manifest. The official NeoForge installer JAR is downloaded from its Maven host, SHA-1 verified, and its installation profile checked against the selected Minecraft version. It is executed as the assigned workload UID, not root or Engine. The launcher uses the generated `unix_args.txt`. No pack-supplied shell scripts are executed.
- Forge releases from Minecraft 1.7.10 can use the legacy server JAR layout (see `MINECRAFT-LEGACY-FORGE.md`). Quilt, Forge before 1.7.10 and older NeoForge layouts remain unsupported. A provider listing is not a guarantee of successful server installation; restricted files, nonstandard server packs, incompatible mods and resource requirements can still prevent it.
- CurseForge API headers now include `Accept: application/json` and use the user agent from the successful direct diagnostic request. Redirect/credential restrictions remain. This is not a confirmed fix for every HTTP 403.

## Optional limits for large packs

The existing defaults are unchanged: 4096 MiB max Java heap, 512 MiB per temporary pack archive, 3072 MiB total provider downloads and expanded files, 180 seconds startup timeout. A root administrator can explicitly raise these values in the existing `/etc/adaptive-engine/config.json` Minecraft object:

```json
"max_heap_mb": 8192,
"max_pack_archive_mb": 2048,
"max_pack_total_mb": 6144,
"startup_timeout_seconds": 600
```

The settings have hard upper bounds (12288 MiB heap, 2048 MiB archive, 8192 MiB total and 900 seconds). The ordinary individual-file limit remains 512 MiB. The existing expanded-file-count and ZIP-entry limits remain in place. The archive limit applies only to temporary pack archives. Ensure adequate free disk space for downloaded, expanded and staged files.

For an 8192 MiB Java heap, the existing systemd service memory cap of 6G is too low. As root, after checking available RAM, use `systemctl edit adaptive-mc-run@.service` and add a drop-in:

```ini
[Service]
MemoryMax=12G
```

`systemctl daemon-reload` is required. The aggregate `adaptive-minecraft.slice` limit remains in effect, and existing running instances may need a restart for changes to take effect. For a larger heap (up to 12288 MiB), select a correspondingly higher cgroup limit with headroom. Do not remove resource limits. A large modpack may need extra CPU/startup time and a client matching the exact pack release; this update does not guarantee that any specific ATM10 release runs.

## Upgrade and verification

Apply patches, build Client as the normal operator (`npm ci && npm run build`), install both using their existing reviewed `ops/install.sh` scripts as root, then restart `adaptive-engine` and `adaptive-web` while no deployment is active. No database or Nginx migration is required. Do not replace existing root configuration with the example file.

From the server, with Minecraft enabled:

```bash
curl --fail-with-body --unix-socket /run/adaptive-engine/engine.sock \
  'http://localhost/minecraft/instances/pack-search?provider=curseforge&q=All%20the%20Mods%2010'
# Substitute the project ID returned by the search:
curl --fail-with-body --unix-socket /run/adaptive-engine/engine.sock \
  'http://localhost/minecraft/instances/pack-versions?provider=curseforge&project=925200&index=0'
```

Repeat with `provider=modrinth` and a project ID from that provider. If `next_index` is non-null, use it for the next page. Check startup/build with `journalctl -u adaptive-mc-build@minecraft-01.service -u adaptive-mc-run@minecraft-01.service -f` (substitute the actual slot).
