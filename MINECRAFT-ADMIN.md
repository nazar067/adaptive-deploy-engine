# Minecraft administration (v0.4)

Apply together with the matching client patch. Base Engine revision: `84f4b3e4986f984f3ade662edb3b5d442a271cb2`; base Client revision: `7bb33963845db2b3a20b6a59512cae2d085e8e10`. Review the changes, back up important worlds, and do not upgrade during a build/deletion/installation. No PostgreSQL or Nginx migration is required. Existing new-style instances (`minecraft-01` through `minecraft-10`) are retained. The legacy slot is hidden and inaccessible through the new Client; its data is not automatically deleted.

## Upgrade

1. Apply the patches using `git apply --check` and then `git apply` in the corresponding repositories. Commit/push the reviewed changes if distributing via Git.
2. On Ubuntu, as the unprivileged operator, pull both repositories, then build Client with `npm ci && npm run build`.
3. As root, review and run `bash ops/install.sh` in Engine and in Client. The Engine installer adds the root-owned `/usr/local/sbin/adaptive-mc-admin` helper, settings unit, sudo rules and private runtime directory configuration. It does not overwrite your existing `/etc/adaptive-engine/config.json`.
4. Merge `"auto_firewall": true` into the existing Minecraft configuration object, leaving the other templates untouched. Set `"bind_address": "0.0.0.0"` only for servers you want publicly reachable. Automatic firewall management is enabled by default for a public bind; it requires UFW active and a valid root-approved port range. The configuration must be owned by root, not writable by group/others.
5. Run `systemctl daemon-reload && systemctl restart adaptive-engine adaptive-web`. Existing game processes are not restarted automatically. In the new web panel, stop/start each existing Minecraft server once to connect its stdin FIFO and reconcile its firewall rule. This is a game-server restart, not a redeploy/world reset.

## Firewall and verification

Engine opens the game TCP port only after local readiness succeeds. The exact UFW rule is marked `AdaptiveDeploy-MC-<instance UUID>`. Existing equivalent public rules are treated as externally managed; they are not retagged or removed. Rules remain while a game server is merely stopped. On deletion, the game is stopped, only the matching managed rule is removed, then the instance is cleaned. If firewall cleanup fails, the instance remains for retry and world deletion is not performed. No UFW enable/reset or default-policy changes are performed. Do not edit UFW concurrently with these operations. The helper manages UFW only; provider firewalls/NAT and rule ordering may still affect connectivity. If UFW is inactive, operations that require inspecting its active rules fail safely; manage the firewall manually or enable it according to your own policy before retrying.

Example test (choose a currently unused port, e.g. 25567):

```bash
ufw status numbered | grep -E '25567/tcp|AdaptiveDeploy-MC-' || true
ss -lntp 'sport = :25567'
```

Create a temporary Minecraft instance on port 25567 from the panel, wait for the successful health check, and repeat the commands. A new IPv4 rule (and IPv6 if enabled) should have the UUID comment. Stop/start it; there should be no duplicate. Delete that temporary instance via the panel; after the instance disappears the tagged rule and listener should be gone. An untagged manual rule, if any, is intentionally preserved. Check connectivity externally with `nc -vz -w 5 <server IPv4> 25567` before deletion. A local health check is not an external reachability test.

For the already-open manual port 25566: if you want AdaptiveDeploy to manage it, stop that instance, verify that the exact public rule belongs only to it (`ufw status numbered`), remove the manual rule with `ufw delete allow 25566/tcp`, and start the instance via the web panel. It will add a tagged rule after readiness. Do not do this to another service's rule.

## Console and settings

The Console tab polls the last 120 journal records for the selected instance's build/run units every two seconds (bounded output, not lossless streaming). For older migrated records, history starts at the earliest available current control-file timestamp; an old build may be missing. The game receives single-line commands over a per-instance Linux FIFO; no shell, public RCON, or unrestricted journal-group access is granted. The root helper is restricted to fixed Minecraft slots and vetted UFW operations. All API requests still require the existing authenticated Client session and origin checks. Use panel buttons for stop/start; `stop`/`restart` are rejected in the console to keep lifecycle management in systemd. The send acknowledgement means delivered to stdin, not successfully executed; inspect the journal.

Try `list`, `whitelist list`, `whitelist add YourMinecraftName`, `whitelist on`, `say Hello`, or `op YourMinecraftName` in the console. The whitelist is on by default for new instances created in the updated UI, with an explicit checkbox to disable it. The whitelist tab uses Minecraft commands for live add/remove/on/off; refresh the list if command processing takes longer. Other settings are read from the actual `server.properties`, validated, and edited by the individual workload UID only while the server is stopped. Start again to apply. Common gameplay settings are editable; port/bind address, file paths, authentication, RCON/query/management/debugging, unrecognized mod-specific settings and potentially sensitive values are not generally editable or are masked. Unknown properties are preserved during a save. Some options differ by game version; e.g., newer versions use game rules instead of certain properties. Use `gamerule` in the console for applicable rules. Back up the world before changing generation settings. The editor deliberately keeps online authentication enabled and network management/debugging interfaces disabled.

## Legacy server removal

After the update, when no deployments are in progress, run as root. This stops only the legacy workload and briefly stops the management services while moving its files. The new-style directories are not touched.

```bash
systemctl disable --now adaptive-run@minecraft.service
systemctl stop adaptive-build@minecraft.service
systemctl stop adaptive-web adaptive-engine
legacy_backup=$(mktemp -d /root/adaptive-legacy-minecraft.XXXXXX)
if [ -d /var/lib/adaptive-workloads/minecraft ]; then
  mv -- /var/lib/adaptive-workloads/minecraft "$legacy_backup/workload"
fi
if [ -d /var/lib/adaptive-engine/control/minecraft ]; then
  mv -- /var/lib/adaptive-engine/control/minecraft "$legacy_backup/control"
fi
printf 'Legacy backup: %s\n' "$legacy_backup"
systemctl start adaptive-engine adaptive-web
```

Verify the backup, retain it until satisfied, and remove that exact backup directory only if you intentionally want to permanently delete the old world. Leave shared `adaptive-run@.service` and `adaptive-build@.service` templates in place; Telegram and website use them. The old UID/empty slot can remain and may be recreated by future installer runs. Do not remove any UFW rule for the old port until you confirm it is not used by another service.

## Diagnostics

```bash
journalctl -u adaptive-engine -n 100 --no-pager -l
journalctl -u adaptive-mc-build@minecraft-01.service -u adaptive-mc-run@minecraft-01.service -f
journalctl -u adaptive-mc-settings@minecraft-01.service -n 100 --no-pager -l
ls -l /run/adaptive-mc-minecraft-01/console.fifo
ufw status numbered
```

This update is unit-tested with mocked firewall operations and a real local FIFO, but not tested against a live Ubuntu UFW/systemd/Java deployment. The React/Express TypeScript syntax is checked; the complete dependency-based build must be run on your machine.
