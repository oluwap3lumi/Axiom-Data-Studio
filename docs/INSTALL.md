# Install and run Axiom Data Studio

Axiom runs on your own computer and is reachable only from it. No account, cloud service or Docker is needed.

## Before you start

Install these two tools:

| Tool | Version | Where |
|---|---|---|
| uv | 0.13 or later | https://docs.astral.sh/uv/ |
| Node.js | 22 or later | https://nodejs.org |

uv downloads Python 3.11 if your computer does not have it.

## Install

1. If a `.sha256` file came with the archive, compare it with the archive's checksum:
   - Windows: `Get-FileHash axiom-data-studio-0.1.0.zip`
   - Linux or macOS: `shasum -a 256 axiom-data-studio-0.1.0.zip`
2. Unzip the archive into a folder you can write to.
3. Start Axiom from that folder:
   - Windows: double-click `axiom.cmd`
   - Linux or macOS: `sh axiom.sh`

The first start downloads the Python packages, so it needs the internet and can take a few minutes. Each package is checked against a recorded checksum. Later starts work offline. Your browser opens when Axiom is ready.

To stop Axiom, press **Ctrl+C** in its window. Scheduled runs happen only while Axiom is running.

**Desktop shortcut on Windows (optional):** right-click `axiom.cmd`, then choose **Show more options > Send to > Desktop (create shortcut)**.

## Where your data is

| System | Folder |
|---|---|
| Windows | `%LOCALAPPDATA%\AxiomDataStudio` |
| macOS | `~/Library/Application Support/AxiomDataStudio` |
| Linux | `~/.local/share/axiom-data-studio` |

Your data is separate from the program folder, so you can replace or delete the program folder without losing it. Set `AXIOM_HOME` to use another folder. Keep it on a local disk, not a network share.

If a port is already in use, set `AXIOM_WEB_PORT` (default 3000) or `AXIOM_API_PORT` (default 8000). `.env.example` lists all settings; set them as environment variables before starting.

## Back up and restore

Run these from the program folder. On Linux and macOS, use `.venv/bin/axiom-admin`.

```powershell
.venv\Scripts\axiom-admin backup D:\backups\axiom.zip --home "$env:LOCALAPPDATA\AxiomDataStudio"
.venv\Scripts\axiom-admin verify D:\backups\axiom.zip
.venv\Scripts\axiom-admin restore D:\backups\axiom.zip --home D:\axiom-restored
```

- You can back up while Axiom is running.
- Restore needs an empty folder. To use the restored data, set `AXIOM_HOME` to that folder and start Axiom.
- A backup contains your data, unencrypted. Store it as carefully as the data itself.
- The key that signs trained models is not in the backup. After restoring to another folder, train models again before scoring with them.

## Update

1. Make a backup.
2. Unzip the new version into a new folder and start it. It uses the same data folder and updates the database if needed.

An older version may not open a database that a newer version has updated. To go back, restore the backup.

## Remove

Delete the program folder. To delete your data too, delete the data folder listed above.

## If something goes wrong

| What you see | What to do |
|---|---|
| `uv was not found` | Install uv, then open a new window so that the command is found. |
| `node` is not recognized | Install Node.js, then open a new window. |
| `Port 3000 (web) ... is in use` | Close the other program, or set `AXIOM_WEB_PORT` to another number. |
| The first start stopped halfway | Start again. It repeats the installation. |

The window shows the log of all three services. Next, see the [walkthroughs](WALKTHROUGHS.md).
