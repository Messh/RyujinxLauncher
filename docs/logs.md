# Central logs: Vector → VictoriaLogs

```
Gaming PC (Windows)                                        Server
┌───────────────────────────────────────────┐             ┌──────────────────────────┐
│ <Name>Launcher.exe                        │             │ vmauth (VL_USER: only    │
│   ├─ <Name>Launcher.log    (text)         │  HTTP POST  │   /insert/)              │
│   └─ <Name>Launcher.jsonl  (JSON)         │ ──────────► │        │                 │
│ emulator: eden_log.txt, Ryujinx_*.log ... │  /insert/   │        ▼                 │
│ Vector (task "RetroLauncher Vector")      │  jsonline   │ VictoriaLogs             │
└───────────────────────────────────────────┘             └──────────────────────────┘
```

- Only Vector is installed on the PC; nothing on the server.
- The password of `VL_USER` is encrypted in `vector\.env` (`VL_PASSWORD_ENC`) for your Windows
  user. Vector asks `vector.ps1` for it at startup.
- If the server is off, Vector keeps the logs on disk
  (`C:\ProgramData\RetroLauncher\vector`) and retries, also after a reboot.
- Logs contain file paths, so your Windows user name and game names travel with them. Over
  `http://` the password is not encrypted: put TLS in front if the server leaves your home.
- AppData is never used.

## Setup

1. Install Vector: <https://vector.dev/download/>.
2. Update the launchers (they must write `<Name>Launcher.jsonl`).
3. Copy the `vector\` folder of this repository to the PC, to a place where it can stay.
4. Copy `.env.example` to `.env` and fill in `VL_URL`, `VL_USER` and `LOG_ROOTS`
   (folders separated by `;`, subfolders included, no quotes).
5. In PowerShell **as administrator**, with your usual Windows user, inside that folder:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\vector.ps1 vl-password-save     # password of VL_USER (not shown)
.\vector.ps1 vl-test              # sends a test line (kind:test): must say OK
.\vector.ps1 vector-validate      # writes and validates Vector's configuration
.\vector.ps1 vector-install       # starts now and at every logon
.\vector.ps1 vector-status
```

After changing `.env` or the password, or adding an emulator: `vector-install` again.
Emulators without one of these launchers are ignored: nothing of theirs is sent.

## What is sent

| kind | Source | Content |
| --- | --- | --- |
| `event` | `<Name>Launcher.jsonl` | Structured events (below) |
| `raw` | `<Name>Launcher.jsonl` (`origin:launcher`) | Every line of `<Name>Launcher.log`, as is |
| `raw` | the emulator's log (`origin:emulator`) | Every line, if it is in the launcher's log folder: Eden, yuzu, Citron, Azahar, Ryujinx |
| `test` | `vl-test` | Test line |

Streams (`_stream_fields`): `job` (always `retro-launcher`), `host`, `kind` and `emulator`
(`eden`, `yuzu`, `ryujinx`, `pcsx2`...). The launcher's lines also carry `run_id`, one per start.
The emulator's do not, and their `_time` is when Vector read them.

| event | Fields |
| --- | --- |
| `start` | version, os |
| `player` | player, controller, profile (one per player, when launching) |
| `unsupported_pad` | controller (launch stopped: a player uses a Switch Pro Controller outside a Switch emulator) |
| `launch` | players |
| `end` | result (ok/failed/killed), exit_code, duration_s, error |

`level` is `info`, `warn` or `error`. Some emulators exit with a code other than 0 when closed
normally; that also shows as `failed`.

## LogsQL examples

```
job:retro-launcher kind:event event:end                           # every session and how it ended
job:retro-launcher kind:event event:player emulator:eden          # which profile each player got
job:retro-launcher level:error _time:1d                           # everything that failed today
job:retro-launcher run_id:20261215-210000 | sort by (_time)       # one full launcher run
job:retro-launcher emulator:eden | sort by (_time)                # launcher and emulator together
job:retro-launcher emulator:eden file:~"eden-nightly"             # one of two copies of an emulator
```

## Problems

| Symptom | Look at |
| --- | --- |
| `vl-test` → 401/403 | `vl-password-save`; the user needs `/insert/.*` in vmauth |
| `vl-test` → no connection | `VL_URL`, network, firewall |
| `Folder not found` | `LOG_ROOTS` in `.env` |
| Vector does not start | `vector-status`, `vector-log` |
| An emulator is missing | `vector-validate` lists the launchers found in each folder of `LOG_ROOTS`; nothing arrives until its launcher has been started once |

`python3 vector/test_vector.py` tests the template on macOS/Linux with a real Vector.
