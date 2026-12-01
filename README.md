<a id="readme-top"></a>

# kobra-x-mcp: an MCP server to control an Anycubic Kobra X from Claude and other AI assistants

[![License: MIT](https://img.shields.io/github/license/fralapo/kobra-x-mcp)](LICENSE)
[![Python 3.13+](https://img.shields.io/badge/python-3.13%2B-blue)](pyproject.toml)
[![MCP server](https://img.shields.io/badge/MCP-server-8A2BE2)](https://modelcontextprotocol.io)
[![Unofficial](https://img.shields.io/badge/unofficial-not%20affiliated%20with%20Anycubic-lightgrey)](#disclaimer)

**kobra-x-mcp** is an unofficial [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server that lets an
AI assistant such as Claude Code monitor and control an **Anycubic Kobra X** 3D printer over your local network.
It talks to the printer in **LAN mode** (MQTT over TLS on port 9883, HTTP on port 18910), runs locally over stdio and
connects only to the printer address you give it. No Anycubic account and no cloud are involved.

You can ask your assistant things like "is the printer idle?", "what temperature is the nozzle?", "home the axes",
"turn the light off", "upload this file and start it" or "switch the print to sport speed". Reading is always available. Anything that heats, moves or
starts the machine needs `confirm=true` and, by default, a confirmation from you.

Last checked against a real printer on **2026-12-01**, Kobra X firmware **2.0.2.8** (model id 20030).

## Disclaimer

> [!WARNING]
> **Unofficial project.** This software is not affiliated with, endorsed by or supported by Anycubic. "Anycubic"
> and "Kobra" are trademarks of their respective owners.
>
> The protocol was **reverse-engineered** and observed only on Kobra X firmware **2.0.2.8**. Other firmware versions
> or models may behave differently.
>
> **This server commands a physical machine** with hot parts (nozzle up to 260 °C, heated bed) and moving axes. A
> wrong command can damage the printer, the print or the surroundings, or hurt someone. Do not leave a printer that an
> AI controls unattended. **Use it at your own risk**; the software is provided "as is", without warranty of any
> kind (see [LICENSE](LICENSE)).

## At a glance

| | |
|---|---|
| What it is | A local MCP server (stdio, Python 3.13+) for the Anycubic Kobra X |
| Connection | Printer LAN mode: MQTT over TLS (9883) and HTTP (18910). No cloud, no account |
| Tested on | Kobra X, firmware 2.0.2.8, model id 20030. Other models are untested |
| Reads | Status, temperatures, current job, stored files, filament slots, device info |
| Actions | Light, temperatures, home, jog, motors off, fan, print speed mode, file upload, start, pause, resume, stop |
| Confirmation | `ask` (default): you approve each physical action. `auto`: opt-in, no prompt |
| Always enforced | Strict `confirm=true`, temperature and movement limits, state checks, no retries |
| Verified on a real printer | Reads, light, fan, temperatures, home, jog on X/Y/Z, motors off, upload, start (one complete print), speed mode, pause, resume, stop, a single-colour start mapped to a chosen rack slot, and a two-colour start (a colour change from slot 3 to slot 0). Not yet: a full multi-colour print to the end |
| License | MIT |

## Contents

- [Quick start](#quick-start)
- [What you can ask](#what-you-can-ask)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Confirmation modes](#confirmation-modes)
- [Tools](#tools)
- [Safety model](#safety-model)
- [Human confirmation: what it does and does not guarantee](#human-confirmation-what-it-does-and-does-not-guarantee)
- [Limitations](#limitations)
- [Frequently asked questions](#frequently-asked-questions)
- [How it compares with other Anycubic tools](#how-it-compares-with-other-anycubic-tools)
- [Response format](#response-format)
- [Testing](#testing)
- [Protocol notes](#protocol-notes)
- [Troubleshooting](#troubleshooting)
- [Contributing](#contributing)
- [Acknowledgements](#acknowledgements)
- [Citation](#citation)
- [License](#license)

## Quick start

1. On the printer, turn on **LAN mode** (this disconnects it from the Anycubic cloud while it is on).
2. Install the server:

   ```bash
   git clone https://github.com/fralapo/kobra-x-mcp.git
   cd kobra-x-mcp
   uv venv --python 3.13
   uv pip install -r requirements.lock
   ```

3. Register it with your MCP client. For Claude Code:

   ```bash
   claude mcp add kobra -e KOBRA_HOST=192.168.1.50 -- "$PWD/.venv/bin/python" "$PWD/server.py"
   ```

   Replace `192.168.1.50` with the printer's IP address (shown in its network settings).

4. Restart the client and ask: *"What is the state of my Kobra X?"* The assistant should call `get_status`.

## What you can ask

These are examples of requests a connected assistant can turn into tool calls:

- "Is the printer free? What are the nozzle and bed temperatures?"
- "How far along is the current print, and how long is left?"
- "List the files stored on the printer."
- "Which filaments are in the slots?"
- "Turn the light off." / "Set the part fan to 30 %."
- "Heat the nozzle to 200 °C." (only while idle, up to 260 °C)
- "Home the axes, then raise Z by 5 mm."
- "Upload `bracket.gcode` and start it." (plain G-code in the storage root; no filament mapping)
- "Start `bracket.gcode` with the red PLA in slot 3." (filament mapping, see [Filament mapping](#filament-mapping))
- "Switch the current print to sport speed." (`set_print_speed`, only while printing)
- "Pause the print." / "Stop the print."
- "Upload `bracket.gcode` and show me the exact message you would send first." (`dry_run`)

## Requirements

- **Python 3.13** or newer.
- An Anycubic Kobra X with **LAN mode** enabled. While it is enabled, the printer's Anycubic cloud connection is off.
- The printer and the computer running the server on the same, **trusted** local network (see
  [Limitations](#limitations)).
- An MCP client that supports **form elicitation**, if you want physical actions in the default `ask` mode. Read-only
  tools work with any MCP client.

## Installation

```bash
git clone https://github.com/fralapo/kobra-x-mcp.git
cd kobra-x-mcp

# with uv
uv venv --python 3.13
uv pip install -r requirements.lock

# or with the standard library
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.lock
```

The direct dependencies are pinned in `pyproject.toml`. `requirements.lock` pins the exact versions of the whole
environment that the test suite passes with.

## Configuration

`KOBRA_HOST` is **required** and has no default value: there is no printer address anywhere in the code. If it is
missing, the server still starts, but every tool answers with an error that says so and no connection is attempted.

### Claude Code

```bash
claude mcp add kobra -e KOBRA_HOST=<printer-ip> -- /path/to/kobra-x-mcp/.venv/bin/python /path/to/kobra-x-mcp/server.py
```

### Other MCP clients (stdio)

Most clients accept a JSON configuration like this one:

```json
{
  "mcpServers": {
    "kobra": {
      "command": "/path/to/kobra-x-mcp/.venv/bin/python",
      "args": ["/path/to/kobra-x-mcp/server.py"],
      "env": { "KOBRA_HOST": "192.168.1.50" }
    }
  }
}
```

A static DHCP lease for the printer is recommended, so the address does not change.

## Confirmation modes

The environment variable `KOBRA_CONFIRM_MODE` selects how physical actions are approved. It is read once, when the
server starts. Any value other than `ask` or `auto` falls back to `ask` with a warning in the log.

| Mode | What happens |
|---|---|
| `ask` (default) | Every physical action asks a person to confirm it through MCP elicitation. If the client does not support elicitation, the server **fails closed**: physical actions are refused. |
| `auto` (opt-in) | No confirmation prompt. The server approves the action itself and logs a warning to stderr for every action approved this way. The response field `human_confirmation` says `automatic (KOBRA_CONFIRM_MODE=auto)`. |

You choose the mode when you configure the server. A tool call cannot change it, and a client cannot fake the
server's internal approval.

> [!CAUTION]
> **`auto` removes the human prompt for each action.** A bug or a mistake of the AI client can then turn directly into
> a physical action: a hot nozzle, moving axes, a print started or stopped. Use it only if you accept that risk and
> stay near the printer.

To use `auto` with Claude Code:

```bash
claude mcp add kobra -e KOBRA_HOST=<printer-ip> -e KOBRA_CONFIRM_MODE=auto -- /path/to/kobra-x-mcp/.venv/bin/python /path/to/kobra-x-mcp/server.py
```

In a JSON configuration, add `"KOBRA_CONFIRM_MODE": "auto"` to `env`. When `auto` is active, the server's
`instructions` tell the client so.

Every other safeguard stays on in `auto` mode: the strict `confirm=true` boolean, the limits (nozzle at most 260 °C,
bed at most 100 °C, jog at most 10 mm, Z only upwards), the state checks (idle only, home before jogging), the recheck
of the plan inside the action lock right before sending, no retries, and `dry_run`.

The first real print (upload, start and speed mode, 2026-12-01) was run through this server in `auto` mode, in a
supervised session. The earlier real-printer results for the light, fan, temperatures, home, jog and motors
off were obtained in `ask` mode. Everything else about `auto` mode has been tested only against the in-memory fake
printer.

## Tools

"Verified" means that the behaviour was observed on a real Kobra X running firmware 2.0.2.8 (model id 20030), on
2026-12-01. The light, temperature, home, jog, motors off and fan results come from an idle printer, through this
server in `ask` mode, with a person confirming each action in an interactive Claude Code session. The upload, start
and speed mode results come from one complete print run through this server in `auto` mode (see
[First real print](#first-real-print)). Every action has also been tested against the in-memory fake printer and
with `dry_run`; that is not counted as verification here.

| Tool | Kind | What it does | Verified on Kobra X fw 2.0.2.8 |
|---|---|---|---|
| `get_status` | read-only | state, temperatures, current job, light, fans, position, home in this session | yes |
| `get_temperatures` | read-only | nozzle and bed, current and target | yes |
| `get_current_job` | read-only | file, progress, layers, elapsed and remaining minutes | yes |
| `list_files` | read-only | files in the internal storage (`path`, e.g. `/test_model`) | yes |
| `get_filaments` | read-only | filament slots: material, colour, status | yes |
| `get_printer_info` | read-only | model, firmware, IP, peripherals, features | yes |
| `set_light` | **physical action** | light on/off, brightness 0-100 | yes: accepted; state read back: off (for brightness see [Limitations](#limitations)) |
| `set_temperature` | **physical action** | nozzle up to 260 °C and/or bed up to 100 °C, only while idle | yes: nozzle target 40 °C observed in the status, then 0 |
| `home_axes` | **physical action** | home X, Y and Z (up to ~45 s) | yes: position after the home X 120, Y 120, Z 4 then 8 mm; the server waited for the return to idle |
| `jog_axis` | **physical action** | 1-10 mm, only after a home in this session; Z only upwards | yes, on X, Y and Z: Z +5 mm (8 → 13), X +5 mm (120 → 125, Y unchanged), Y +5 mm (120 → 125), then X −5 and Y −5 back. Axis codes confirmed: 1 = X, 2 = Y, 3 = Z |
| `motors_off` | **physical action** | turns the stepper motors off (homing must be redone) | yes: accepted; the homed flag was reset |
| `set_fan` | **physical action** | part cooling fan 0-100 % | yes: 30 % observed in the status, then 0 % |
| `set_print_speed` | **physical action** | speed mode of the print in progress: 1 quiet, 2 standard, 3 sport (`print/update` on the `web` channel), only while printing | yes, once: mode 3 accepted (`updated`, code 200) and read back as 3 after about 8 s |
| `upload_file` | **action** | uploads a local `.gcode`/`.3mf` (up to 300 MB, never overwrites) | yes, once: a plain `.gcode` from OrcaSlicer was accepted. A `.gcode.3mf` is accepted too but the printer unpacks it and stores it as `.gcode`, over any file with that name, so the server checks both names. Starting a `.gcode.3mf` is not verified |
| `start_print` | **physical action** | starts a file from the storage root. Without `filament_mapping`: `use_ams=false`. With it: `use_ams=true` and the chosen rack slot for each filament of the file (see [Filament mapping](#filament-mapping)) | without mapping: yes, once, the print completed and the printer loaded slot 0 by itself. With mapping: yes, once, one filament mapped to slot 3, the printer fed slot 3 and completed the print. Two or more filaments: not verified |
| `pause_print` | **physical action** | pause | yes, once: `pausing`/10401, state `paused`, the head parks and stays still for 67 s |
| `resume_print` | **physical action** | resume | yes, once: `resuming`/200, then the nozzle reheats (about 100 s) and the print goes on to the end |
| `stop_print` | **physical action** | cancels the print (irreversible) | yes, several times: `stopping`/10601, free again in about 2 s during heating and in about 26 s from a pause; a second stop sent while stopping is accepted too |

Acceptance test of 2026-12-01: stop during heating, pause, a 67 s pause, resume and a natural end (a 30×30×4 mm test piece, 20 layers) all worked on a real printer. Not verified: a stop while the print is moving and a pause longer than a few minutes. The printer lowers the nozzle target to 140 °C by itself during a pause, so a resume is not instant.

### First real print

On 2026-12-01 this server printed a file on a real Kobra X (firmware 2.0.2.8, model id 20030), running in `auto` mode:

- **File.** Two complete sets (6 parts) of a downloaded model, sliced with OrcaSlicer (Kobra X profile, PLA) and
  exported as plain G-code (`.gcode`, not `.gcode.3mf`).
- **Upload and start.** `upload_file` was accepted. `start_print` with `use_ams=false` and no filament mapping was
  accepted; with the 4-slot rack mounted, the printer loaded slot 0 (the first PLA slot) by itself.
- **Preparation** took about 5.5 minutes: heating, purge, leveling, Z offset calibration and a frequency sweep.
- **Print.** About 83 minutes, no errors in 220 status reads, maximum nozzle 216 °C and bed 63 °C. The owner reported
  the result as perfect.
- **Speed mode.** `set_print_speed` with mode 3 (sport) sent `print/update` with `print_speed_mode: 3` on the `web`
  channel. The printer answered `updated` with code 200 and the value read back as 3 after about 8 seconds; the
  mode went back to 2 after the print ended. At that moment the server's readback was too short and the call returned
  `uncertain`; the readback was then made longer (up to 7 reads, 2 s apart), and that change is tested only against
  the fake printer. The estimated total time dropped by about 5 minutes after the change, a gain that cannot be
  separated from the slicer's estimation error (there was no comparison print).

The human confirmation through elicitation was verified in an interactive Claude Code session: the dialog appeared
and the action ran only after it was accepted. It has not been verified in other MCP clients.

### Filament mapping

`start_print` takes an optional `filament_mapping`: one entry for each filament of the file, saying which slot of the
4-slot rack feeds it.

```json
{"filename": "bracket.gcode", "filament_mapping": [{"filament": 0, "slot": 3, "material": "PLA", "color": "#e10600"}]}
```

- `filament` is the tool number in the G-code (`T0` is 0). The entries must name the filaments 0 to n-1, each once.
- `slot` is the slot index 0-3 that `get_filaments` reports for the rack (box id `-1`). A slot may feed one filament.
- `material` and `color` are optional checks: the start is refused if the slot holds something else.
- The server reads the rack right before the start and refuses a slot that does not exist, is not loaded (status other
  than 5), holds a material other than PLA, or has no colour. It also refuses when no rack is reported or when an ACE
  unit is reported, because the slot numbering with an ACE is not verified.
- The confirmation (and `dry_run`) shows the table `filament 0 (T0) -> slot 3: PLA #e10600`. If the rack changes
  after the confirmation, nothing is sent.
- The server cannot read the file. Name every filament the G-code uses: what the printer does with a filament that has
  no entry is not known.
- Without `filament_mapping` the message is the same as before (`use_ams=false`, empty mapping).

What is sent, in `ams_settings` of `print/start`:

```json
{"use_ams": true, "ams_box_mapping": [
  {"paint_index": 0, "ams_index": 3, "paint_color": [225, 6, 0, 255], "ams_color": [225, 6, 0, 255], "material_type": "PLA"}]}
```

`paint_index` is the filament of the file and `ams_index` the rack slot. Both colours are the slot's colour as the
printer reports it, with alpha 255.

| Point | Source | State |
|---|---|---|
| Entry fields `paint_index`, `ams_index`, `paint_color`, `ams_color`, `material_type` | kobracontrol `docs/protocol.md` and `ace.py`, Kobralink `types.ts`, Rinkhals `mqtt.md`, anycubic-lan `PROTOCOL.md` | read in four sources; accepted by the Kobra X |
| Colours as `[r, g, b, a]` | kobracontrol, Kobralink, Rinkhals. The anycubic-lan example (a Kobra S1) uses `[r, g, b]` | the sources differ; `[r, g, b, 255]` was accepted by the Kobra X. `[r, g, b]` was not tried |
| `ams_index` with the rack only (no ACE): the slot index 0-3 | kobracontrol and Kobralink agree | verified for slots 3 and 0 |
| `ams_index` with an ACE: rack 0-2, ACE `4 + unit * 4 + slot` | kobracontrol, Kobralink; anycubic-lan does not know | not verified, so refused |

Test of 2026-12-01 on a real Kobra X (firmware 2.0.2.8, rack only, four PLA spools entered by hand): the 30×30×4 mm
test piece, a plain single-filament `.gcode` from OrcaSlicer, started with `[{"filament": 0, "slot": 3}]`.

- The printer accepted the start and reported `extfilbox_filament_feeding` and `nozzle_purging` with `channel_no` 4
  (channels count from 1), `current_filament` `"0-3"` and `loaded_slot` 3. `get_filaments` read active slot 3 in all
  19 logged reads with the job state `printing`.
- The print ran its 20 layers and finished in about 10 minutes from the start, with no errors.
- The slot was read from the printer's reports. Nobody looked at the colour of the piece.

Second test of 2026-12-01: a real part (a 375-layer spool attachment) sliced with OrcaSlicer, one colour change after the
first layer, started with `[{"filament": 0, "slot": 3}, {"filament": 1, "slot": 0}]`. The printer reported both
filaments of the file (`paint_infos`: red, white), fed slot 3 (`extfilbox_filament_feeding`), printed the first layer,
unfed (`extfilbox_filament_unfeeding`) and read active slot 0 from layer 2 on, then ran in sport mode set with
`set_print_speed`. The colour change was confirmed by eye. At layer 66 the printer paused
by itself with "Channel 1 clog detected" (code 11833, slot 0): the white spool was tangled. The print was stopped; it was not
finished, so a full multi-colour print to the end is still not verified.

Not verified: slots 1 and 2 through the mapping, a mapping with fewer entries than the file has filaments, a
multi-colour print finished to the end, an ACE unit, and a `.gcode.3mf`.

## Safety model

Every physical action goes through three barriers, all inside the server. In `auto` mode the second one is replaced
by the server's own approval (see [Confirmation modes](#confirmation-modes)).

1. **`confirm=true`**, as a strict boolean: `"true"`, `1` and similar values are rejected by the tool schema.
   Without it, the tool only returns a preview.
2. **Human confirmation** requested by the server through MCP elicitation. The question describes the action and
   its exact values. The action is not sent if the client does not declare elicitation support (the server **fails
   closed**), if the person declines or cancels, if the "confirm" box is not ticked, or if the client fails.
3. **Recheck after the confirmation.** Right before sending, inside the action lock, the state is read again and the
   action rebuilt. If the message, or what the person read (for example the file being printed), no longer matches
   what was confirmed, the action is not sent. A confirmed action that had to wait for another one (an upload can
   take minutes, a home up to ~90 s) never runs on a stale state.

Limits enforced in code and covered by the tests:

- Nozzle at most **260 °C**, bed at most **100 °C**. Temperatures can be set **only while the printer is idle**.
- Jogging: whole millimetres from **1 to 10**, **Z only upwards**, and only after a successful `home_axes` **in the
  same session**.
- Home, jog, motors off, temperatures, upload and start are allowed **only while the printer is idle**. Before acting
  the server reads the state again and refuses if it is unknown or unsuitable.
- **Speed mode** is allowed **only while a print is running** (not paused), with mode 1, 2 or 3 as a real integer,
  and is sent with that print's taskid.
- **Stop** is the exception: it uses the known taskid or `"-1"`, refuses only when the printer is clearly idle, and
  does **not** wait for the action lock, so it can interrupt a running home or upload.
- **One physical action at a time.** No action is ever **retried**. **An action never opens a connection**: if the
  connection is missing or lost, the outcome is `not_sent`. If the connection drops during an action, the outcome
  becomes `uncertain`.

<details>
<summary>More detail on the safety rules (homed state, late replies, readback, start window, uploads, dry run)</summary>

- **Home validity.** The home stops counting when the MCP session ends, when the connection drops or resumes
  (including paho's automatic reconnection), as soon as a report shows the printer not idle or with another print, and
  after `motors_off`, `start_print` or a new `home_axes`.
- **Signature.** The recheck signature covers the description shown, not only the message: LAN prints all have
  `taskid` -1, so pausing, resuming or stopping two different prints produces the same message. For the stop, the
  signature covers only the identity of the print (file and taskid), not the "state not confirmed" note: a missed read
  between question and confirmation must not block a stop. With the newer protocol (`InputRequiredResult`) the plan is
  rebuilt on every round: if the state changed, the question is **asked again** about the new action, and only what was
  confirmed last is sent. The server uses the SDK's `Resolve`/`Elicit`, which works both with the server-initiated
  request protocol (revisions up to 2025-11-25) and with `InputRequiredResult` (2026-07-28).
- **Late replies.** A report carrying the msgid of one of this server's commands counts only for that command. On
  firmware 2.0.2.8, however, reports carry a msgid made up by the printer (only the ack on `/response` echoes ours),
  so an old reply cannot always be told apart. That is why the readback has the final word.
- **Readback.** Temperatures, fan, light and speed mode are verified by reading the values back (up to 3 readbacks,
  0.5 s apart; for the speed mode up to 7, 2 s apart, because the Kobra X updates it a few seconds after replying). If the
  requested value is read back and it was different before, the effect is proven and the outcome becomes `accepted`
  even without a direct reply. If the value read back differs from the requested one, an `accepted` becomes
  `uncertain` (`read_back_value` shows what is there). If the value was already equal before the command, the readback
  proves nothing (`verified_by_readback: false` with a note).
- **Start.** After `start_print` the server judges every `print` report in a window of about 6 s. A stop (for example
  `stop/stoped` 10111) gives `rejected`, even when it arrives alone or after a preparation phase. `accepted` needs a
  preparation phase or `printing` and no stop until the window ends. `checking`, `updated` and `init` alone give
  `uncertain`.
- **Stop code.** Code **10601** ("user initiated") counts as success for a stop.
- **Uploads** never overwrite: the root listing is read first, and if it is incomplete (more than 1000 entries, or a
  repeated full page from a firmware that ignores paging) the upload is refused because an existing name cannot be
  ruled out. The sha256 shown in the question is computed once. While sending, it is computed again on the bytes
  actually read, and if it differs the body stops before the end (shorter than the declared `Content-Length`) and the
  outcome is `uncertain`, never `accepted`. Size and modification time must still match the confirmed ones. Redirects
  are never followed, so the file and the upload token go only to the configured host. The upload timeout is 300 s and
  grows with the size (minimum speed 250 kB/s, about 21 minutes for 300 MB).
- **Dry run.** `dry_run=true` returns the exact topic and message without sending anything and without asking for
  confirmation. The device id is masked. For `upload_file` the HTTP request is shown with the token hidden.
- Only reads reopen the connection (a new handshake), one at a time.

</details>

## Human confirmation: what it does and does not guarantee

> [!IMPORTANT]
> The human confirmation through elicitation has been verified against the MCP SDK's test client (in memory and
> over a real stdio transport) and in an interactive **Claude Code** session with a real Kobra X. It has **not** been
> verified in other MCP clients.
>
> The confirmation proves that *the client* answered "yes", not that a person did. **A client, an agent or a hook
> that answers elicitation requests automatically defeats this protection.** Do not configure any automatic answer
> to elicitation for this server.
>
> If the client does not support elicitation, the server **fails closed**: physical actions are refused and only
> read-only tools and `dry_run` work.
>
> `KOBRA_CONFIRM_MODE=auto` turns this protection off on purpose; see [Confirmation modes](#confirmation-modes).

## Limitations

- **A pause started by the printer shows no error in `get_status`.** During the "clog detected" pause (code 11833) `open_errors` stayed
  empty: a client that watches a long print must look at the state (`paused`) and not wait for an error entry.
- **No raw G-code.** The LAN protocol has no command for arbitrary G-code, and this server does not expose one.
  There are also no tools for the Z offset, free extrusion, firmware updates, or filament drying.
- **Filament mapping works with one colour change.** With `filament_mapping`, `start_print` chooses the rack slot of
  each filament; a single-colour print on slot 3 and a two-colour print (slot 3, then slot 0) were started. **No
  multi-colour print was finished to the end** (the second one stopped at layer 66 on a tangled spool). Only the
  4-slot rack with no ACE unit and only PLA are accepted. Without `filament_mapping` the printer loads slot 0 by itself.
- **Uploads and starts work only with files in the root** of the internal storage. The `filepath` value needed to
  start a file in a subfolder (for example `/test_model`) is not verified, so `start_print` refuses folders.
- **Only plain `.gcode` was printed.** A `.gcode.3mf` can be uploaded but the printer stores it as `.gcode`, and starting one is not verified.
- **Speed mode only while printing.** `set_print_speed` accepts only 1, 2 or 3 and refuses when no print is running.
  The printer resets the mode to 2 at the end of a print.
- **TLS without certificate verification.** The printer's MQTT broker uses a self-signed certificate that differs
  from printer to printer; both the `anycubic-lan` library and `kobra_own.py` accept it without verification
  (`CERT_NONE`). The link is encrypted but not authenticated: someone on the local network able to impersonate the
  printer could read the credentials and commands. Pinning the certificate fingerprint would require storing it on
  disk at the first connection; this project stores nothing, so it does not do it. The handshake and the file upload
  use plain HTTP, as the LAN protocol requires. **Use it only on a network you trust.**
- **Axis codes.** One source swaps the X and Y codes of `axis/move`. The map in the `AXIS_CODES` constant
  (1 = X, 2 = Y, 3 = Z) was confirmed on firmware 2.0.2.8 by reading the position after real jogs on each axis.
- **Readback can lag behind.** For some actions (fan, temperature, speed mode) the immediate readback returned
  `verified_by_readback: false` although the state did change a few seconds later: the first status read after a
  command can be stale. The outcome is still reported from the printer's reply. Read the state again before drawing conclusions.
- **Temperature overshoot.** While heating to a 40 °C target, the nozzle went a few degrees past the target.
- **Light brightness.** On the Kobra X the light was once reported at 100% after a request for 5%. If that happens
  again, `set_light` with a brightness other than 100 returns `uncertain`.
- **Other models are untested.** Several other Anycubic printers use the same LAN protocol family, but their messages
  differ in places (for example the light type). Nothing here has been verified on them.

## Frequently asked questions

### Can Claude control an Anycubic Kobra X?

Yes, through this MCP server. Claude Code is the client it was tested with. The server exposes the printer as tools
(status, temperatures, files, light, fan, home, jog, upload, start, speed mode, pause, resume, stop). Any other MCP client that
supports stdio can use the read-only tools, and the actions too if it supports form elicitation.

### Does it need the Anycubic cloud or an Anycubic account?

No. It uses the printer's LAN mode and talks to the printer directly. While LAN mode is on, the printer is not
connected to the Anycubic cloud, so it shows as offline under "Cloud Printer" in Anycubic Slicer Next.

### Is it safe to let an AI control my 3D printer?

It reduces the risk but does not remove it. Every physical action needs a strict `confirm=true`, is limited (nozzle
at most 260 °C, bed at most 100 °C, jogs of 1-10 mm with Z only upwards), is checked against a fresh printer state
and is never retried. By default it also asks you to confirm each action. The printer still heats and moves, so stay
near it. See [Safety model](#safety-model) and [Confirmation modes](#confirmation-modes).

### What is the difference between `ask` and `auto` mode?

In `ask` (the default) the server asks you to approve every physical action through MCP elicitation, and refuses the
action if your client cannot ask. In `auto` the server approves its own actions without asking you. You pick the mode
in the server configuration with `KOBRA_CONFIRM_MODE`. The other safeguards stay active in both modes.

### Does it work with the Kobra S1, Kobra 3, Kobra 4 or other Anycubic printers?

It has been tested only on the Kobra X (firmware 2.0.2.8). Other Kobra models use a related LAN protocol, but their
messages differ in places, and nothing here has been verified on them. Older Kobra models and the Photon resin
printers are outside the scope of this project.

### Can it print a file?

Yes, verified once. On 2026-12-01 the server uploaded a plain `.gcode` sliced with OrcaSlicer, started it, and the
Kobra X completed an 83-minute print with no errors (see [First real print](#first-real-print)). It starts only files
in the root of the printer's storage. Without `filament_mapping` the printer loaded slot 0 by itself. Starting a
`.gcode.3mf` is not verified. `pause_print`, `resume_print` and `stop_print` were tested on a
real print on 2026-12-01 (see the tools table).

### Can it choose the filament or print in several colours?

It can choose the slot for a single-colour print: pass `filament_mapping` to `start_print`, for example
`[{"filament": 0, "slot": 3}]`. That was verified once on 2026-12-01: the printer fed slot 3 and completed the print.
A print with several colours was not made through this server, so treat it as untested. See
[Filament mapping](#filament-mapping).

### Can it change the print speed?

Yes, while a print is running. `set_print_speed` sets the speed mode: 1 quiet, 2 standard, 3 sport. On a real Kobra X
mode 3 was accepted and read back after about 8 seconds, and the printer went back to mode 2 when the print ended. The
time gained (about 5 minutes on an 83-minute print) could not be separated from the slicer's estimation error.

### Can it send raw G-code?

No. The printer's LAN protocol has no command for arbitrary G-code, and the server does not offer one.

### Does it work from outside my home network?

No. It talks to the printer on the local network and does not open any remote access. LAN mode and the cloud are
mutually exclusive on this printer.

### Which ports does it use?

Port 18910 (HTTP) for the handshake and file uploads, and port 9883 (MQTT over TLS) for status and commands. Both are
on the printer. The server opens no listening port.

### How do I test changes without risking my printer?

Run the test suite against the in-memory fake printer: `env KOBRA_HOST=127.0.0.1 .venv/bin/python -m unittest
discover -s tests`. The suite refuses to start unless the host is a loopback address. See [Testing](#testing).

## How it compares with other Anycubic tools

This is a short, factual map of related open-source projects, not a ranking. They solve different problems.

| Project | What it is | Connection | Notes |
|---|---|---|---|
| **kobra-x-mcp** (this repo) | MCP server for AI assistants | LAN | Kobra X only, MIT license |
| [0xnolanyu/anycubic-mcp](https://github.com/0xnolanyu/anycubic-mcp) | MCP server for Anycubic cloud printers | Anycubic cloud | Its author reports testing on a Kobra X; works through the cloud, so it is not meant for LAN mode |
| [bloodf/kobracontrol](https://github.com/bloodf/kobracontrol) | OrcaSlicer plugin for the Kobra X | LAN | Device tab, ACE slots, camera and Spoolman; not an MCP server; GPL-3.0 |
| [nathacks/Kobralink](https://github.com/nathacks/Kobralink) | Moonraker bridge for Kobra X and Kobra 4 | LAN | Lets OrcaSlicer, Mainsail and Home Assistant talk to the printer; GPL-3.0 |
| [Nino6689/anycubic-lan](https://github.com/Nino6689/anycubic-lan) | Async Python library for Anycubic printers in LAN mode | LAN | The library this server builds on; MIT |

Choose this project if you want an AI assistant to read and control a Kobra X over LAN with limits and confirmations.
Choose one of the others if you want a slicer plugin, a Moonraker bridge, cloud access or a Python library.

## Response format

Every tool returns a JSON object with English snake_case keys.

- Read-only tools include `data_fresh`: `true` when the printer answered the queries just sent, `false` when the
  values may be stale.
- Physical actions include `executed: false` with a `refused`, `preview`, `human_confirmation` or
  `after_confirmation` field when nothing was sent, or an `outcome` when a command went out.
- `outcome` is one of:

| Outcome | Meaning |
|---|---|
| `accepted` | the printer accepted the command, or the readback proves the effect |
| `rejected` | the printer explicitly refused the command |
| `uncertain` | no conclusive answer: **read the state again before repeating the action** |
| `not_sent` | nothing left the server (no connection, failed publish, stale file) |

## Testing

```bash
env KOBRA_HOST=127.0.0.1 .venv/bin/python -m unittest discover -s tests
```

> [!CAUTION]
> **Never run the tests against a real printer, and especially not during a print.** The suite refuses to start
> unless `KOBRA_HOST` is a loopback address (`127.0.0.1`, `::1` or `localhost`).

The tests never touch a real printer. They use:

- `tests/spy.py`: an in-memory fake printer (a "spy" that records every message). `WireClient` exercises the real
  `publish_wire` on top of a fake paho client. Any real handshake attempt makes the test fail;
- a fake HTTP server on 127.0.0.1 for uploads;
- `tests/fake_lan.py`: a signed HTTP handshake and an MQTT broker over TLS, on 127.0.0.1, for `kobra_own.py`.

| File | What it covers |
|---|---|
| `test_server.py` | validation, barriers (confirm, elicitation, strict types), actions (speed mode included: only while printing, only 1-3, late readback), elicitation over stdio |
| `test_confirm_mode.py` | `KOBRA_CONFIRM_MODE`: `auto` skips the prompt but keeps `confirm=true`, strict types, limits, state checks and `dry_run`; `ask` unchanged; the internal marker cannot be forged; parsing of the variable |
| `test_regressions.py` | recheck inside the lock, no reconnection from actions, home invalidation, signature, late replies, start window |
| `test_upload.py` | single-pass digest, changed file, reply in pieces, redirects, truncated listing |
| `test_wire.py` | single MQTT exit, real `publish_wire`, required `KOBRA_HOST`, loopback-only suite, event-driven waits |
| `test_own.py` | `kobra_own.py`: complete handshake, read only, timeouts |

## Protocol notes

<details>
<summary>Topics, channels, exits towards the printer and observations on firmware 2.0.2.8</summary>

Topics have the form `anycubic/anycubicCloud/v1/{slicer|web}/printer/<modelId>/<deviceId>/<type>`. The
`COMMAND_CHANNEL` table in `server.py` fixes the channel of each command:

- `slicer`: axes, fan and print (start/pause/resume/stop), as in the sources tested on the Kobra X;
- `web`: `tempature/set` (sic, the protocol's spelling), the light (observed accepted), `print/update` (speed mode
  only, observed accepted) and the file listing.

A command missing from the table is refused. `multiColorBox/setInfo` is not in it because no tool uses it. The read queries are those of the `anycubic-lan` library (`web` channel), in the same form.

**Exits towards the printer.** MQTT has a single exit, `_Client.publish_wire`: commands, the file listing and the
library's read queries (`query_all` and the automatic queries after each connection) all go through it. The library's
own commands (`pause`, `stop`, `set_light`, ...) are blocked there, so physical actions leave only after the barriers.
HTTP: `Printer._perform_upload` for files, plus the library's handshake when the connection is opened.

**Own read-only client.** `kobra_own.py` is a minimal client independent of the library (signed HTTP handshake on port
18910, MQTT with `paho-mqtt`). It can publish only the queries in its `READ_ACTIONS` allowlist; any other command
raises `PermissionError`. The server does not use it yet; it is kept as a second, read-only implementation. It
validates the `/info` document and the control reply, never follows redirects, always uses the configured host as the
MQTT broker (only the port is taken from the reply), and stops paho's thread when a connection times out or is refused.

Observations on firmware 2.0.2.8:

- The **light** has type 3, while the library assumes 2. The server uses the type reported by the printer.
- **Axis positions** arrive without the `coordinates` block. The server reads the raw data.
- The **filament** report showed only the 4-slot rack on the toolhead (box id `-1`). In some reads `loaded_slot` was
  -1 with every slot at status 5: in that case the active slot is reported as `unknown`.
- **LAN prints** have `task_id` -1.
- With `use_ams=false` and the rack mounted, the printer loads slot 0 by itself. The active slot reads 0 only at times
  (loading, purge); otherwise it stays `unknown`.
- With `use_ams=true` and one filament mapped to slot 3, `loaded_slot` read 3 during the first feed and purge, -1
  during leveling and calibration (the filament is retracted), 3 again for the whole print, and -1 after the end.
  `print` reports carried `channel_no` 4 (counted from 1) and an `extfilbox` report `current_filament` `"0-3"`.
- During that print, `print` reports with action `getSliceParam` were seen: they list the filaments the printer read
  from the file (`paint_infos` with `paint_index`, `paint_color`, `material_type`) and `ams_settings.use_ams` true.
- Preparation phases seen in the job state during the first print: `nozzle_heating`, `extfilbox_filament_feeding`,
  `nozzle_purging`, `nozzle_wiping`, `nozzle_cooling`, `auto_leveling`, `z_offset_calibrating`, `frequency_sweeping`,
  then `printing` and `nozzle_cooling_off`.
- `print/update` with `settings.print_speed_mode` answers `updated` (code 200) at once; `print_speed_mode` in `info`
  changes a few seconds later.
- A `print/start` with `filepath` set to `"/<name>"` ends with error 10111. The server sends the folder `"/"`.
- Reports carry a msgid made up by the printer. Only the ack on `/response` echoes the msgid that was sent.

</details>

## Troubleshooting

| Symptom | What to check |
|---|---|
| Every tool says `KOBRA_HOST is not set` | Pass `KOBRA_HOST` in the MCP server configuration and restart the client. |
| Handshake or connection errors | Enable LAN mode on the printer, check the IP address, and check that ports 18910 (HTTP) and 9883 (MQTT/TLS) are reachable from the computer. |
| Physical actions answer that the client does not support elicitation | Use an MCP client with form elicitation support, or act from the printer's panel. Read-only tools and `dry_run` still work. |
| `data_fresh: false` | The printer did not answer every query within 4 s; the values may be stale. Try again. |
| An action returned `uncertain` | Read the state (`get_status`, `get_current_job`, `list_files`) before repeating anything. |
| An action was refused with "state changed after the confirmation" | Something changed on the printer while you were confirming. Read the state and ask again. |
| `jog_axis` refuses with "Run home_axes first" | Home the axes in the same MCP session; the home stops counting after reconnections, other prints or `motors_off`. |

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first: any new physical command must go
through the same pattern (validated builder, fresh state, confirmation step, recheck under the lock, tests against the
fake printer). To report a security problem, see [SECURITY.md](SECURITY.md). If you test this on another Anycubic
model, an issue with what you observed is the most useful contribution.

## Acknowledgements

The printer's LAN protocol is not documented by Anycubic. This project used the public protocol documentation of
[Nino6689/anycubic-lan](https://github.com/Nino6689/anycubic-lan),
[bloodf/kobracontrol](https://github.com/bloodf/kobracontrol) and
[nathacks/Kobralink](https://github.com/nathacks/Kobralink) as **reference only**, and compared every payload with what a
real printer did. No code was copied from them. The server depends on the MIT-licensed `anycubic-lan` library
(pinned to 0.1.3).

## Citation

If you use this project in research or documentation, you can cite it with the metadata in
[CITATION.cff](CITATION.cff).

## License

[MIT](LICENSE) © 2026 fralapo

<p align="right">(<a href="#readme-top">back to top</a>)</p>
