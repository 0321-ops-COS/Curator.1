# Bootstrap — rebuild a Dan + Melisa team from the repository

All steps use text commands only. Nothing in this repo installs, starts or loads
a service, and no secret is written to any tracked file.

## 1. Fresh checkout

```bash
git clone <COS repo> COS
cd COS
```

The `curator.1/` section plus `src/curator_team/` is all the team needs. No
device state, queue, log or worktree is copied from the repository.

## 2. Dry-run on any host type (no live setup touched)

```bash
PYTHONPATH=src python3 -m curator_team.curator1_team_setup \
  --dry-run-host mac --checkout-root . --json
```

Replace `mac` with `dell` or `surface`. The dry-run writes the rendered
`team.toml` and Melisa service file into a temporary output directory only.
It validates the rendered config with `load_team_settings` and checks the
service text matches the host platform. It never writes to the live config or
service paths.

## 3. Mac (launchd)

1. Render config into `~/.config/cos-team/team.toml` (0600), created from
   `curator.1/mac/team.mac.toml.template` with `__HOME__` and `__CHECKOUT__`
   replaced on the Mac.
2. Render `curator.1/mac/com.cos.melisa.plist.template` into
   `~/Library/LaunchAgents/com.cos.melisa.plist`.
3. Put secrets in the Mac keychain only. Copy
   `curator.1/mac/team.mac.env.template` outside the repo and fill it from the
   keychain; never commit it.
4. Install (owner step, printed as text only):

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cos.melisa.plist
launchctl kickstart -k gui/$(id -u)/com.cos.melisa
```

## 4. Dell (systemd user unit)

1. Render config into `~/.config/cos-team/team.toml` (0600).
2. Render `curator.1/dell/cos-melisa.service.template` into
   `~/.config/systemd/user/cos-melisa.service`.
3. Fill `DISCORD_TOKEN` from the Dell's secure storage into its own untracked
   env file outside the repo.
4. Install (owner step, text only):

```bash
systemctl --user enable --now cos-melisa.service
loginctl enable-linger $USER
systemctl --user status cos-melisa.service
```

## 5. Surface (Windows per-user task)

1. Render config into `%LOCALAPPDATA%\cos-team\team.toml` (0600 equivalent ACL
   inherits from the per-user directory).
2. Render `curator.1/surface/cos-melisa.ps1.template` into
   `%LOCALAPPDATA%\cos-team\cos-melisa.ps1`.
3. Fill `DISCORD_TOKEN` from the Surface's secure storage (Approvals tab or
   Windows Credential Manager) into its own untracked env file outside the repo.
4. Install (owner step, text only):

```powershell
schtasks /Create /TN "COS-Melisa" /SC ONLOGON /TR "powershell -NoProfile -ExecutionPolicy Bypass -File %LOCALAPPDATA%\cos-team\cos-melisa.ps1" /RL LIMITED /F
schtasks /Run /TN "COS-Melisa"
schtasks /Query /TN "COS-Melisa" /V /FO LIST
```

## 6. Shared rules

- Each device's Melisa drives that device's Dan only (distinct service, socket
  label, data directory and Freebuff config).
- All devices fold into the batch branch `cos/operational-status-20261203`.
- Slots: Mac 3, Dell 2, Surface 3 (8 in total).
- App/iOS work runs on the Mac only; other work runs on any device.
- Secrets stay in secure storage only; no token, password or account
  identifier is ever committed.
- No runtime state, queue, log or worktree content is committed.
