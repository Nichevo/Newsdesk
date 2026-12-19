# Pausing Newsdesk's GPU use from another program (such as Forge)

Another program can tell Newsdesk to keep off the graphics card and give it back when it is done.
It works with one small file. There's nothing to install, no port and no password. It follows the
same format as the other local apps, so a tool that pauses those can pause Newsdesk too, just with
a different folder.

- **Pause:** write `%LOCALAPPDATA%\Newsdesk\gpu-pause.json`
- **Resume:** delete that file (or let its `until` time pass)
- **Watch:** read `%LOCALAPPDATA%\Newsdesk\gpu-state.json`

The program has to run as the same Windows user as Newsdesk. The environment variable
`NEWSDESK_GPU_DIR` moves the folder; without `LOCALAPPDATA` it is `var/state`.

## What stops and what goes on

Pausing stops the local model calls: **translation** (chat model) and **vectors for grouping**
(embedding model). Collecting news, the fast path, grouping itself (CPU maths), GDELT history and
the Desk all carry on. The Desk shows "GPU in use by Forge · AI waiting" with the time and reason.
Work that waited is picked up again after the pause.

## Pause file `gpu-pause.json` (the other program writes it)

Newsdesk is paused while this file exists, or until its `until` time. It can be empty. If it
isn't, it's a JSON object, and every field is optional:

| Field | Default | Meaning |
|---|---|---|
| `by` | `"another program"` | Who asked, shown on the Desk (max 40 characters) |
| `reason` | none | Why, shown on the Desk (max 200 characters) |
| `until` | none | When the pause ends by itself: ISO 8601 time, or epoch seconds or milliseconds |
| `now` | `true` | `true` stops a running translation at its next streamed piece (usually well under a second, longer only while a model is still loading). A vector batch takes about a second and just finishes. `false` lets the running call finish |
| `unload` | `true` | Ask Ollama to unload the models Newsdesk used (`keep_alive: 0`). Models anything else loaded are left alone |

UTF-8 with or without a BOM. If the file doesn't parse as JSON, it still counts as a pause with
the defaults. Overwrite it to change the pause. The worker checks every 2 seconds.

## State file `gpu-state.json` (Newsdesk writes it)

Rewritten whenever Newsdesk's GPU use or pause state changes, and at least once a minute. It is
written to a temp file and renamed, so a reader never sees half a file.

```json
{"v": 1, "helper": "0.3.1", "app": "newsdesk", "pid": 12345, "busy": false, "busySince": null,
 "provider": null, "model": null, "paused": true, "pausedBy": "Forge",
 "pausedSince": "2026-12-19T00:20:00.000Z", "pausedUntil": null, "pauseFileExpired": false,
 "ts": "2026-12-19T00:20:01.000Z"}
```

- **GPU free:** `paused` is true and `busy` is false, or about 3 seconds after the pause file is
  written.
- **Not running:** `ts` is more than about 2 minutes old.
- **Expired pause:** `pauseFileExpired` true means the file is still there but its `until` has
  passed. Tidy it away.

`busy` covers the whole of Newsdesk: the worker (translation, vectors, slant, events) and the Desk's
reader (translating an article someone opened). The Desk marks its use in `<home>/state/gpu-desk.json`
and the worker folds it into this file; the reader also stops its own request as soon as a pause file
appears.

`GET http://127.0.0.1:8020/api/gpu` shows both files as Newsdesk reads them.

## PowerShell

```powershell
$dir = Join-Path $env:LOCALAPPDATA 'Newsdesk'
$until = (Get-Date).ToUniversalTime().AddHours(2).ToString('o')
@{ by = 'Forge'; reason = 'Render job'; until = $until } | ConvertTo-Json |
  Set-Content -Path (Join-Path $dir 'gpu-pause.json') -Encoding UTF8
# ... GPU work ...
Remove-Item (Join-Path $dir 'gpu-pause.json') -ErrorAction SilentlyContinue
```
