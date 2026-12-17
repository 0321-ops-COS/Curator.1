# curator.1 — Dan and Melisa team files and setup (all 3 devices)

This section makes the Mac, Dell and Surface Dan + Melisa team setup rebuildable
from the repository alone. It holds the sanitized config template, the Melisa
service template and the sanitized environment template for each device, one
manifest with source host, head and age per file, and the bootstrap steps.

The running team code is in this repository:

- `src/curator_team/` — COS-owned Curator, Melisa, Dan, bridge and review.
- `curator.1/` — this section: device templates, service definitions, manifest
  and bootstrap. It imports nothing and installs nothing by itself.
- `vendor/curator1/mac-builder/` — inert upstream Curator.1 reference snapshot.

## Devices

| Device | Platform | Service | Config path | Data dir | Batch checkout | Socket label | Slots | Capabilities |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Mac | launchd | `com.cos.melisa` (`com.hustler.macbuilder` is the old Curator.1 bot) | `~/.config/cos-team/team.toml` | `~/.local/share/cos-team` | `<data>/worktrees/j-dbafd76556bd` | `macbuilder` | 3 | code, tests, xcode |
| Dell | systemd user | `cos-melisa.service` | `~/.config/cos-team/team.toml` | `~/.local/share/cos-team` | `~/COS-batch` | `cos-dell` | 2 | code, tests |
| Surface | Windows task | `COS-Melisa` | `%LOCALAPPDATA%\cos-team\team.toml` | `%LOCALAPPDATA%\cos-team` | `C:\Users\<user>\COS-batch` | `cos-surface` | 3 | code, tests |

Shared batch branch: `cos/operational-status-20261203`. Fleet slots: 3 + 2 + 3 = 8.

## Files per device

- **Mac:** `mac/team.mac.toml.template`, `mac/com.cos.melisa.plist.template`,
  `mac/team.mac.env.template`.
- **Dell:** `dell/team.dell.toml.template`, `dell/cos-melisa.service.template`,
  `dell/team.dell.env.template`.
- **Surface:** `surface/team.surface.toml.template`,
  `surface/cos-melisa.ps1.template`, `surface/team.surface.env.template`.
- **Shared:** `manifest.json`, `bootstrap.md`, `README.md`.

## Ports

| Port | Use |
| --- | --- |
| 8765 | COS web dashboard (loopback) |
| 8771 | Status listener / peer status (loopback, or tailnet when configured) |
| 8770 | Signed team bridge (loopback) |
| 8772 | One list server |
| 11434 | Local Ollama (loopback only) |
| 3389 | RDP portal (Dell, Surface) |
| 5900 | VNC portal (Mac) |

Radio is OFF AIR.

## Secrets

No secret, token, password or account identifier is stored in this section. The
env templates have empty values only. Secrets live in each device's secure
storage only:

- Discord bot token: the device's owner keychain / Windows Credential Manager or
  the Approvals tab, then the device's own untracked environment file outside
  this repository.
- Team signing key: each device's own `~/.config/cos-team/signing.key` (0600),
  referenced by path in the config template only.
- Freebuff account config directories: local per-device `FREEBUFF_CONFIG_DIR`
  labels only, never emails or passwords.

No runtime state, job queue, database, log or worktree content is committed.

## Bootstrap (dry-run first, never against live setup)

Run from a fresh checkout of this repository:

```bash
# 1. Render config + Melisa service into a temporary dry-run directory.
PYTHONPATH=src python3 -m curator_team.curator1_team_setup \
  --dry-run-host mac --checkout-root . --json

# 2. The probe runs config render and setup dry-run for Mac, Dell and Surface.
PYTHONPATH=src python3 -m curator_team.curator1_team_setup --json
```

Then follow `bootstrap.md` on the target device. Service install commands are
printed as text only; nothing here starts, loads or installs a service.
