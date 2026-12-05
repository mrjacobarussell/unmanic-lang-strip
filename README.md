# unmanic-lang-strip

Strip non-English audio/subtitle tracks (and all ASS/SSA subtitle tracks,
which can cause Plex playback problems) from a media library, driven
entirely through [Unmanic](https://unmanic.app)'s REST API. No video
re-encoding — every change is a fast stream-copy remux.

Interactive by default: pick a share, pick a scope (all titles / one title /
an alphabet range), and go. Safe to interrupt and re-run — already-finished
titles are skipped via the progress CSV.

## What it actually does to a file

For every video file in scope:
- Keeps only audio tracks tagged with a language you specify (default `eng`).
- Keeps only subtitle tracks tagged with a language you specify (default `eng`).
- Strips every ASS/SSA-format subtitle track regardless of its language tag.
- **Never touches a file whose only audio track(s) are in a language you
  don't keep** — if nothing matches, it leaves that file's audio alone
  rather than risk a silent file.
- Never strips an untagged/`und`-tagged track just because it's untagged —
  only tracks explicitly tagged with a non-kept language get removed.

## Prerequisites

- Unmanic already running and reachable (default assumed: `http://localhost:8888`).
- Default install location assumed: standard Unraid community-app layout —
  appdata at `/mnt/user/appdata/unmanic`, shares under `/mnt/user/<share>`.
  Both overridable (see Options below) if your setup differs.
- Two Unmanic plugins, installed automatically if missing (with your
  confirmation unless `--yes` is passed):
  - [`keep_stream_by_language`](https://github.com/Unmanic/unmanic-plugins) — does the actual audio/subtitle language filtering.
  - [`remove_streams_by_codec`](https://github.com/j7126/unmanic-remove_streams_by_codec) — strips ASS/SSA regardless of language.
  - [`file_size_metrics`](https://github.com/Unmanic/unmanic-plugins) (optional) — adds a before/after size panel in Unmanic's own UI.

## Usage

```
python3 unmanic_lang_strip.py
```

Fully interactive: prompts for which share to run on, then whether to
process all titles, one specific title (type 3+ letters to search, picks the
single match or lets you choose from a list; type more letters and search
again if nothing matched), or an alphabet range (e.g. `A` or `C-F`). Then
prompts for which worker group should run the job — pick an existing one or
create a new one with however many workers you want.

### Why a dedicated worker group matters

Unmanic routes a pending task to a worker group by matching tags — a task
only goes to a worker group if its library shares a tag with that group
(or, for a zero-tag group, only libraries with zero tags). This match
happens in the database query itself, filtering by tag *before* sorting by
priority — so a dedicated worker group assigned to this tool's library
never sits idle behind some unrelated higher-priority task from a
different library/tag. It's simply excluded from that query entirely, not
skipped over in a shared list. Picking (or creating) your own worker group
here is what guarantees this tool's jobs don't compete for the same worker
slots as any other Unmanic pipeline you're already running (e.g. a
transcode library watching the same share) — each runs fully isolated.

Non-interactive / scriptable:

```
python3 unmanic_lang_strip.py --yes --share TVSHOWS --scope alphabet --letters A-E
python3 unmanic_lang_strip.py --yes --share TVSHOWS --scope title --title "Breaking Bad (2008) {tvdb-81189} [tvdbid-81189]"
python3 unmanic_lang_strip.py --yes --share Movies --scope all
```

## Options

| Flag | Default | What it's for |
|---|---|---|
| `--unmanic-url` | `http://localhost:8888` | Where Unmanic's web UI/API lives |
| `--shares-root` | `/mnt/user` | Host path where your shares live |
| `--container-name` | `unmanic` | Name of the running Unmanic container, used to auto-detect its real bind mounts via `docker inspect` |
| `--container-root` | — (auto-detect) | Skip auto-detection — manually give the container-side path equivalent to the chosen share |
| `--appdata-path` | `/mnt/user/appdata/unmanic` | Unmanic's appdata dir, for the pip-cache fix below |
| `--audio-languages` | `eng` | Comma-separated language codes to keep for audio |
| `--subtitle-languages` | `eng` | Comma-separated language codes to keep for subtitles |
| `--strip-codecs` | `ass,ssa` | Comma-separated codecs to strip regardless of language |
| `--csv` | `strip_progress.csv` | Where per-title results get logged |
| `--yes` | off | Don't prompt — auto-install missing plugins, auto-fix the pip cache, skip the worker-group prompt (default routing) unless `--worker-group` is also given |
| `--worker-group` | — | Worker group name to run on. Created with `--worker-count` if it doesn't already exist. Skips the worker-group prompt. |
| `--worker-count` | — | Number of workers, only used when creating a new group via `--worker-group` |
| `--skip-worker-group` | off | Don't touch worker-group assignment at all — leave default routing |

## The pip-cache fix (and why it runs every single time)

Unmanic's container reinstalls every enabled plugin's Python dependencies
on **every boot** — not once ever. If any plugin needs something heavy
(torch, a full CUDA toolkit, etc.), and pip's own download cache isn't
persisted outside the container, every restart redownloads gigabytes from
scratch. This script creates a persistent cache dir and fixes its
ownership automatically each run.

Two things you need to do yourself, once:
1. Add a bind mount in your Unmanic container: `<appdata-path>/pip-cache` → `/root/.cache/pip`.
2. Give the Unmanic container enough memory (its default template caps it
   at 3GB, shared across every concurrent worker it runs — under real load
   this isn't enough and the kernel OOM-kills the whole process in a tight
   restart loop, independent of anything this script does). 8-16GB is a
   safer floor on a modern host.

The ownership quirk: that cache directory needs to be owned by **root**,
not whatever PUID/PGID the rest of Unmanic's appdata uses — pip's own
cache-safety check is strict about matching the UID that actually invokes
it, which is root during container init, not the service user. The
container's own init script also re-asserts PUID/PGID ownership on every
boot, which is why this fix has to re-run every time rather than being a
one-off — this script already does that automatically at the start of
every invocation.

## Host path vs. container path

Unmanic sees your share at whatever path its own bind mount uses inside
the container — which is often *not* the same as the host path, and (in
practice) doesn't follow any consistent naming pattern even across
different shares on the same container (e.g. host `/mnt/user/Movies` →
container `/library/movies`, but host `/mnt/user/TVSHOWS` → container
`/library/newtv` — no relation between the two). This script auto-detects
the real mapping via `docker inspect <container>` for whichever share you
pick, shows you what it found, and asks you to confirm before using it.
If nothing's detected (the share genuinely isn't mounted into the
container at all), it'll ask you to type the container-side path
manually — which usually means you need to add a bind mount for that
share first.

## Known limitations

- Collisions: if the same files are also pending in another Unmanic
  library (e.g. a separate transcode pipeline watching the same share),
  this script detects and skips them rather than double-processing. It
  distinguishes its own in-flight work (from an earlier interrupted run)
  from a genuine external collision, so it won't falsely skip its own
  queue forever.
- Completion is tracked by the actual task IDs this script itself
  created, not by matching title text against Unmanic's history-search
  API — that search is unreliable (breaks on colons, and completely on
  Movies' `"YYYY - Title"` folder naming vs. the file's own
  `"Title (YYYY)..."` name, which share no common substring at all). The
  fail *count* printed per title still uses that fragile search as a
  best-effort extra, but never affects whether a title is considered
  done.
- Subtitle-only savings are small in absolute terms (text streams are
  tiny) — the real space win is audio-track stripping on multi-dub files.
- Ctrl-C exits the script cleanly, but doesn't cancel anything already
  queued in Unmanic — those files keep processing regardless. Rerun and
  it picks up from the CSV.

## License

MIT, see [LICENSE](LICENSE).
