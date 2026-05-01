# wps7

A single-file Python terminal app for controlling a **Digital Loggers Web
Power Switch 7** through its legacy HTTP API.

![product image](productimage.png)

This will run in batch mode suitable for scripting/cron or interactively via a textualize/textual TUI.

![app image](appimage.png)

## Contents

- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Batch mode](#batch-mode)
- [Interactive mode](#interactive-mode)
- [Plug selection](#plug-selection)
- [Exit codes](#exit-codes)
- [Implementation notes](#implementation-notes)
- [Troubleshooting](#troubleshooting)

## Requirements

- Python 3.9+ on the host running the app.
- Network reachability to a Digital Loggers Web Power Switch 7 controller
  with the **legacy HTTP interface enabled** (the modern REST API is *not*
  used).
- Outbound HTTPS access on first run, so the bootstrap step can `pip install`
  dependencies into a local virtualenv.

The runtime dependencies (installed automatically — see *Installation*):

| Package          | Purpose                                |
|------------------|----------------------------------------|
| `requests`       | HTTP client (Basic / Digest auth)      |
| `beautifulsoup4` | Parses `/index.htm` for plug labels    |
| `textual`        | Cross-platform terminal UI             |

## Installation

There is nothing to install manually. The first invocation of `wps.py` will:

1. Create a `.venv/` next to the script if one doesn't exist.
2. `pip install` the three dependencies above into that venv.
3. Re-`exec` itself using the venv's Python interpreter.

Subsequent runs skip steps 1–2 and re-exec immediately. To force a clean
rebuild, delete `.venv/`.

```
python wps.py --help
```

![help image](helpimage.png)]


## Configuration

Three connection settings are required: **host**, **user**, **password**.
They can be supplied via command-line flags (which take precedence) or
environment variables.

| Setting           | Flag                  | Environment variable |
|-------------------|-----------------------|----------------------|
| Hostname / IP     | `-H`, `--host`        | `WPS_HOST`           |
| Username          | `-u`, `--user`        | `WPS_USER`           |
| Password          | `-p`, `--password`    | `WPS_PASSWORD`       |

`--host` is a bare hostname or IP — for example `powerstrip.example.com`.
Do not prefix it with `http://` or `https://`. The Digital Loggers
controllers only speak plain HTTP, and the app always connects over HTTP on
the standard port.

If a setting is missing:

- **Batch mode** exits with an error listing the missing settings.
- **Interactive mode** prompts at the terminal (with `getpass` masking the
  password).

## Batch mode

Any subcommand on the command line selects batch mode. The exit code
reflects success/failure (see *Exit codes*).

```
python wps.py status                       # show controller state + all plugs
python wps.py on 3                         # power plug 3 ON
python wps.py off "cam-frontdoor"          # power off by label
python wps.py cycle 5                      # power-cycle plug 5
```

Add `-j` / `--json` to emit machine-readable JSON instead of the human table
(ignored in interactive mode):

```
python wps.py -j status
python wps.py -j on cam-frontdoor
```

`status` JSON shape:

```json
{
  "host": "powerstrip.example.com",
  "reachable": true,
  "status": "online",
  "plugs": [
    {"number": 1, "label": "cam-frontdoor", "state": "ON"},
    {"number": 2, "label": "cam-backyard",  "state": "OFF"}
  ]
}
```

Action JSON shape (success):

```json
{"ok": true, "noop": false, "host": "...", "action": "ON", "plug": {"number": 1, "label": "cam-frontdoor"}}
```

Action JSON shape (already in requested state — no-op, exit 0):

```json
{"ok": true, "noop": true, "warning": "plug 1 (cam-frontdoor) is already ON; nothing to do",
 "host": "...", "action": "ON", "plug": {"number": 1, "label": "cam-frontdoor", "state": "ON"}}
```

Action JSON shape (failure — exit code 2):

```json
{"ok": false, "action": "ON", "error": "no plug with label 'foo'", "host": "...", "plug_spec": "foo"}
```

`status` text output:

```
Controller: powerstrip.example.com
Status:     online

   #  Label          State
  --  -------------  -----
   1  cam-frontdoor  ON
   2  cam-backyard   OFF
   ...
```

## Interactive mode

Running `wps.py` with no subcommand launches a Textual UI:

```
python wps.py
```

The UI shows:

- A header with the controller host and reachability status.
- A `DataTable` listing plug number, label, and current state.
- Action buttons (ON / OFF / Cycle / Refresh / Quit) and matching keybindings.

Default keybindings:

| Key | Action               |
|-----|----------------------|
| `o` | ON the selected plug |
| `f` | OFF the selected plug|
| `c` | Cycle the selected plug |
| `r` | Refresh from controller |
| `q` | Quit                 |

Use the arrow keys to move the row cursor; the highlighted plug is the one
the action targets.

## Plug selection

In **batch mode** the `<plug>` argument resolves as follows:

- If it is a digit, it must be `1`–`8` and present on the controller.
- Otherwise it is matched against plug labels (case-insensitive, **exact**
  match — no substring or prefix matching).
- If the label matches more than one plug the lookup is **ambiguous** and the
  command fails without sending anything to the controller.
- Unknown numbers and unknown labels also fail without sending anything.

In **interactive mode** plug selection is by row cursor in the table, so
ambiguity does not arise.

## Idempotent ON / OFF

Issuing `on` against a plug that is already ON (or `off` against a plug that
is already OFF) is treated as a no-op: the app prints a warning to stderr
(or, in `--json` mode, emits an object with `"noop": true` and a `warning`
field) and exits 0 without sending a control request to the controller.
`cycle` is always sent, regardless of current state.

## Exit codes

| Code | Meaning                                                       |
|------|---------------------------------------------------------------|
| 0    | Success                                                       |
| 1    | `status` ran but the controller was unreachable               |
| 2    | Bad arguments, missing config, controller unreachable for an action, unknown/ambiguous plug |

## Implementation notes

- **API surface used.** Only the legacy endpoints documented at
  <https://www.digital-loggers.com/curl.html> are used:
  - `GET /index.htm` — fetched and parsed for plug numbers, labels, and
    current ON/OFF state. The legacy API exposes no dedicated label
    endpoint, so the HTML page is the source of truth for labels.
  - `GET /outlet?N=ON|OFF|CCL` — control. `CCL` is the legacy code for
    *cycle*; the CLI accepts the friendlier verb `cycle`. After a cycle the
    outlet ends up in the ON state; whether a `status` issued immediately
    afterward catches the brief OFF window depends on the controller's
    configured sequence delay.
- **Authentication.** HTTP Basic is tried first. On a `401` response the
  client transparently retries the same request with HTTP Digest, which
  newer firmware revisions require.
- **HTML parsing.** `parse_index_html` walks each `<tr>` and keeps rows
  whose first cell is a digit 1–8 *and* whose markup contains an
  `outlet?N=` link, then reads the second cell as label and the third as
  state. This is resilient to cosmetic differences (zebra striping, font
  tags) but assumes the standard DLI table layout.
- **Bootstrap.** The script self-bootstraps a `.venv/` and re-execs into it
  with `os.execv`, so callers always invoke a single file (`python wps.py
  …`) rather than activating an env.

## Troubleshooting

- *Controller unreachable.* Check the host, that the legacy HTTP interface
  is enabled in the WPS web UI (Setup → Network), and that nothing is
  blocking the port.
- *401 Unauthorized.* Verify the credentials in the controller's web UI.
  Both Basic and Digest are tried automatically; if both fail the password
  is wrong or the user does not have outlet-control permission.
- *`could not enumerate plugs`* on `status`. The controller answered, but
  `/index.htm` did not contain the expected outlet table — usually a sign
  of a substantially different firmware revision. Open an issue with the
  page source so the parser can be widened.
- *Behind a reverse proxy.* The app always issues `http://` requests, so the
  proxy must accept plain HTTP from the client and forward both `/index.htm`
  and `/outlet?...` paths verbatim while preserving the `Authorization`
  header.

## Files

- `wps.py` — the entire application (bootstrap + CLI + parser + UI).
- `README.md` — this document.
- `.venv/` — created on first run; safe to delete to force a rebuild.
