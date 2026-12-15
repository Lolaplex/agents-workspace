# Live Host Migration Runbook (`~/.agents`)

Operator procedure for migrating a real `~/.agents` host directory from the legacy flat layout to the workspace-first + user-plane layout (`agents-workspace#13`).

> [!IMPORTANT]
> Never run `--yes` directly on a live host before taking a full cold backup and inspecting `--dry-run` output.

## 1. Pre-flight: Stop Live Daemons & Back Up `~/.agents`

Stop `klanker serve`, scheduled runners, and any active agent sessions touching `~/.agents`.

**PowerShell (Windows):**
```powershell
$ts = Get-Date -Format "yyyyMMdd-HHmmss"
Copy-Item -Recurse -Force "$env:USERPROFILE\.agents" "$env:USERPROFILE\.agents-backup-$ts"
```

**Bash (macOS / Linux):**
```bash
ts=$(date +%Y%m%d-%H%M%S)
cp -a ~/.agents ~/.agents-backup-"$ts"
```

Verify the backup exists and contains `keys/`, `memory/`, and `workspaces/` (if already initialized).

## 2. Dry-Run Inspection (Read-Only)

Preview legacy flat-layout migration:
```bash
python -m agents_workspace migrate --dry-run
```

If migrating personal artifacts out of a workspace into the owner user plane (`<host>/users/<uid>/`):
```bash
python -m agents_workspace migrate --user-split --dry-run
```

Check the planned move list carefully:
- Confirm `keys/`, `secrets.json`, `users.json`, and device credentials stay strictly host-local (never moved into synced workspace folders).
- Confirm target workspace ID (`--workspace <id>`) and user ID (`--user <uid>`) match expectations.

## 3. Apply Migration

Execute and note the JSON log path printed by the command:
```bash
python -m agents_workspace migrate --yes
# Optional user-plane split if not already split:
python -m agents_workspace migrate --user-split --yes
```

Keep the emitted migration log file path — it is the exact input required for rollback.

## 4. Post-Migration Verification

1. Run diagnostics:
   ```bash
   python -m agents_workspace doctor
   lolaplex doctor
   ```
2. Spot-check the resulting layout:
   - `<host>/agents.json` lists valid `home_workspace` / `default_workspace`.
   - `<host>/workspaces/<id>/workspace.json` and `memory/`, `traces/`, `docs/` exist cleanly.
   - `<host>/users/<uid>/memory/` holds personal memory (when `--user-split` was applied).
   - `<host>/keys/` permissions remain restrictive (`0600` on POSIX) and untouched.
3. Start `klanker serve` and verify workspaces, personas, memories, and notifications load normally.

## 5. Rollback Procedure

If anything looks wrong during verification, stop `klanker serve` and roll back using the recorded JSON migration log:

```bash
python -m agents_workspace migrate --rollback /path/to/migration-log.json
```

If the log is unavailable or partial state remains, restore the cold backup from Step 1 verbatim:
```powershell
# PowerShell
Remove-Item -Recurse -Force "$env:USERPROFILE\.agents"
Move-Item "$env:USERPROFILE\.agents-backup-$ts" "$env:USERPROFILE\.agents"
```

## 6. Cleanup

Only after 24–48 hours of verified normal operation (including sync and backups), remove any leftover legacy directories and the temporary `~/.agents-backup-<timestamp>` archive.
