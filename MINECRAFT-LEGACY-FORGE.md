# Legacy Forge (Minecraft 1.7.10–1.16.5)

This update is Engine-only. It uses the existing Client version and loader selectors. No new Python packages, SQL migration, sudo permissions or systemd units are required. The actual list comes from the official Forge Maven metadata; duplicate old branch coordinates are normalized (for example `10.13.4.1614` for `1.7.10-10.13.4.1614-1.7.10`). Forge versions below Minecraft 1.7.10 are not enabled. The newest numeric legacy Forge builds are shown first; not every listed historical installer is functional today.

## Install on Ubuntu

After reviewing the patch and applying it to the source repository, deploy the four changed Python modules using the usual installer (`bash ops/install.sh` from the Engine source as root). Restart `adaptive-engine` when no deployments or downloads are in progress. Existing worlds, users, configuration, and already-running Minecraft processes are unchanged. The updated worker is used at the next build/start. No Client rebuild is necessary.

## Deployment behavior

- Download the Minecraft server from Mojang and verify the checksum; obtain the requested Forge installer from the exact published Maven coordinate and verify its SHA-1.
- For old Forge, prepopulate `minecraft_server.<game>.jar` with the verified Mojang server, then run `--installServer` as the existing isolated slot UID. Resolve only the expected `forge-<coordinate>.jar` or `forge-<coordinate>-universal.jar`, require a runnable manifest, and copy it to `adaptive-forge-server.jar` in the same directory. The old launcher and libraries are retained. The plan selects `-jar adaptive-forge-server.jar` instead of `@unix_args.txt`.
- Java is still selected by Mojang version metadata (defaults to Java 8 if not specified). The existing automatic installer can install Java 8 if the package is available. If unavailable, install a maintained Java 8 runtime through the administrator's normal package/vendor workflow and configure `minecraft.java_paths["8"]` to its absolute java executable.
- Old FML mod uploads accept `mcmod.info`, or recognizable `@Mod` class / `FMLCorePlugin` markers when metadata is absent. Basic exact version and range checks are used; full compatibility/dependencies are determined by Forge at runtime. The existing ZIP safety checks, ClamAV scans and upload limits still apply. Forge 1.13+ continues using `mods.toml`. Existing CurseForge/Modrinth pack rules still apply: only supported pack archives with compatible server files are installed; nested version-specific mod folders, ZIP mods and pack-supplied launch scripts are not enabled by this change.
- For legacy Forge, a successful startup requires a current `Done (...)! For help ...` log entry in addition to the listening TCP port. Recognizable old FML errors (e.g. `MissingModsException`) are surfaced in the panel. Firewall management remains unchanged.

## Security and verification

Legacy versions are not generally secure for public hosting. This update downloads and checks the SHA-1 of Mojang's official older Log4j configuration files and passes the corresponding JVM flag at startup, following the [Mojang advisory](https://www.minecraft.net/en-us/article/important-message--security-vulnerability-java-edition). This mitigation does not guarantee protection from all vulnerabilities in old Forge, Java, or third-party mods. Use a maintained Java 8 build, patched mods from trusted sources, and prefer restricted network access or a separate VM for legacy servers. Whitelist alone is not a security boundary. Existing automatic firewall behavior is unchanged; do not assume public legacy hosting is safe. Some old installer libraries are no longer available, as noted in the [Forge installer announcement](https://forums.minecraftforge.net/announcement/13-some-old-installers-currently-do-not-work-use-latest-for-your-version/). Start with recent/recommended Forge builds for each game release; no third-party replacement installers or certificate-check bypasses are used.

Run:

```bash
python -m unittest discover -s tests -q
```

The new tests exercise mocked provider downloads, exact legacy coordinates, worker build/launch with synthetic runnable JARs, uploaded mod metadata, and the modern launch plan. They do not execute real Java/Forge or perform a live ClamAV scan.
