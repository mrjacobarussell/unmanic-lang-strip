#!/usr/bin/env python3
"""
unmanic-lang-strip

Interactively strip non-English audio/subtitle tracks (and all ASS/SSA
subtitle tracks, which are known to cause Plex playback problems) from a
media library, driven entirely through Unmanic's REST API.

No dependencies beyond the Python 3 standard library.
"""

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_UNMANIC_URL = os.environ.get("UNMANIC_URL", "http://localhost:8888")
DEFAULT_SHARES_ROOT = os.environ.get("UNMANIC_SHARES_ROOT", "/mnt/user")
DEFAULT_APPDATA = os.environ.get("UNMANIC_APPDATA", "/mnt/user/appdata/unmanic")
DEFAULT_CONTAINER_NAME = os.environ.get("UNMANIC_CONTAINER", "unmanic")
LIBRARY_NAME = "LANG_STRIP_RUNNER"
COMMUNITY_REPO_URL = "https://raw.githubusercontent.com/Josh5/unmanic-plugins/repo/repo.json"

# Required for the core strip. file_size_metrics is cosmetic (adds a
# before/after size panel in Unmanic's own UI) and skipped if install fails.
REQUIRED_PLUGINS = ["keep_stream_by_language", "remove_streams_by_codec"]
OPTIONAL_PLUGINS = ["file_size_metrics"]

VIDEO_EXT_RE = re.compile(r".*\.(mkv|mp4|avi|ts|m2ts)$", re.IGNORECASE)


# --------------------------------------------------------------------------
# Unmanic API
# --------------------------------------------------------------------------

def api(unmanic_url, path, payload=None, method="POST", timeout=20):
    url = f"{unmanic_url}/unmanic/api/v2{path}"
    data = json.dumps(payload if payload is not None else {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def check_connection(unmanic_url):
    try:
        api(unmanic_url, "/settings/libraries", method="GET")
        return True
    except Exception as e:
        print(f"Cannot reach Unmanic at {unmanic_url}: {e}")
        return False


def list_installed_plugin_ids(unmanic_url):
    d = api(unmanic_url, "/plugins/installed", {"start": 0, "length": 500})
    return {p["plugin_id"] for p in d.get("results", [])}


def ensure_plugin_repo(unmanic_url):
    try:
        api(unmanic_url, "/plugins/repos/update", {"repos_list": [COMMUNITY_REPO_URL]})
    except Exception:
        pass  # likely already registered by default on a fresh Unmanic install


def install_plugin(unmanic_url, plugin_id):
    api(unmanic_url, "/plugins/install", {"plugin_id": plugin_id})


def ensure_plugins_installed(unmanic_url, auto_yes):
    installed = list_installed_plugin_ids(unmanic_url)
    missing_required = [p for p in REQUIRED_PLUGINS if p not in installed]
    missing_optional = [p for p in OPTIONAL_PLUGINS if p not in installed]
    if not missing_required and not missing_optional:
        return True

    print("Missing Unmanic plugins:")
    for p in missing_required:
        print(f"  (required) {p}")
    for p in missing_optional:
        print(f"  (optional) {p}")

    if not auto_yes:
        if input("Install missing plugins now? [y/N] ").strip().lower() != "y":
            print("Required plugins must be installed (manually, or rerun with --yes) before continuing.")
            return not missing_required
    ensure_plugin_repo(unmanic_url)
    for p in missing_required + missing_optional:
        try:
            install_plugin(unmanic_url, p)
            print(f"  installed {p}")
        except Exception as e:
            print(f"  FAILED to install {p}: {e}")
            if p in REQUIRED_PLUGINS:
                return False
    return True


def build_enabled_plugins(unmanic_url):
    installed = list_installed_plugin_ids(unmanic_url)
    plugins = list(REQUIRED_PLUGINS)
    plugins += [p for p in OPTIONAL_PLUGINS if p in installed]
    return [{"plugin_id": p} for p in plugins]


def get_or_create_library(unmanic_url, name, initial_path):
    d = api(unmanic_url, "/settings/libraries", method="GET")
    for lib in d.get("libraries", []):
        if lib["name"] == name:
            return lib["id"]

    api(unmanic_url, "/settings/library/write", {
        "library_config": {
            "id": 0, "name": name, "path": initial_path,
            "enable_remote_only": False, "enable_scanner": False, "enable_inotify": False,
            "priority_score": 0,
        },
        "plugins": {"enabled_plugins": build_enabled_plugins(unmanic_url)},
    })
    d = api(unmanic_url, "/settings/libraries", method="GET")
    for lib in d.get("libraries", []):
        if lib["name"] == name:
            return lib["id"]
    raise RuntimeError("Failed to create library")


def set_library_path(unmanic_url, library_id, name, path, tags=None):
    library_config = {
        "id": library_id, "name": name, "path": path,
        "enable_remote_only": False, "enable_scanner": False, "enable_inotify": False,
        "priority_score": 0,
    }
    # Omitting "tags" preserves whatever's already set - only pass it when
    # actually changing the worker-group assignment.
    if tags is not None:
        library_config["tags"] = tags
    # Must always resend the FULL enabled-plugins list, not just the
    # required ones - this call replaces it outright, so omitting
    # file_size_metrics here would silently drop it after the first title.
    api(unmanic_url, "/settings/library/write", {
        "library_config": library_config,
        "plugins": {"enabled_plugins": build_enabled_plugins(unmanic_url)},
    })


# --------------------------------------------------------------------------
# Worker group assignment
#
# Unmanic routes a pending task to a worker group by matching tags: a task
# is only eligible for a worker group if the task's library shares at
# least one tag with that group (or, if the group has zero tags, only
# libraries with zero tags). This match happens in the DB query itself
# (WHERE tag IN (...) before ORDER BY priority), so a dedicated worker
# group never sits idle behind a higher-priority task belonging to some
# other tag - that task is excluded from its query entirely, not skipped
# over in a shared list.
# --------------------------------------------------------------------------

def list_worker_groups(unmanic_url):
    return api(unmanic_url, "/settings/worker_groups", method="GET").get("worker_groups", [])


def write_worker_group(unmanic_url, group_id, name, number_of_workers, tags):
    api(unmanic_url, "/settings/worker_group/write", {
        "id": group_id, "locked": False, "name": name, "number_of_workers": number_of_workers,
        "tags": tags, "worker_event_schedules": [],
    })


def create_worker_group(unmanic_url, name, number_of_workers, tag):
    write_worker_group(unmanic_url, 0, name, number_of_workers, [tag])


def pick_or_create_worker_group(unmanic_url, tag, auto_yes, existing_group_name=None, new_worker_count=None):
    """Assigns `tag` to whichever worker group the user picks/creates, so
    tasks from our library route to it (see routing note above)."""
    groups = list_worker_groups(unmanic_url)
    if existing_group_name:
        for g in groups:
            if g["name"] == existing_group_name:
                if tag not in g["tags"]:
                    write_worker_group(unmanic_url, g["id"], g["name"], g["number_of_workers"], g["tags"] + [tag])
                return
        if new_worker_count is None:
            print(f"No worker group named '{existing_group_name}' found (pass --worker-count to create it).")
            sys.exit(1)
        create_worker_group(unmanic_url, existing_group_name, new_worker_count, tag)
        print(f"Created worker group '{existing_group_name}' with {new_worker_count} worker(s), tagged '{tag}'.")
        return

    options = [f"{g['name']} ({g['number_of_workers']} worker(s), tags={g['tags'] or 'none'})" for g in groups]
    options.append("[create a new worker group]")
    choice = prompt_numbered_choice(options, "Which worker group should process this?")
    if choice == options[-1]:
        name = input("New worker group name: ").strip()
        count = input("Number of workers [1]: ").strip()
        count = int(count) if count.isdigit() else 1
        create_worker_group(unmanic_url, name, count, tag)
        print(f"Created worker group '{name}' with {count} worker(s), tagged '{tag}'.")
    else:
        g = groups[options.index(choice)]
        if tag not in g["tags"]:
            write_worker_group(unmanic_url, g["id"], g["name"], g["number_of_workers"], g["tags"] + [tag])
        print(f"Assigned tag '{tag}' to worker group '{g['name']}'.")


def configure_plugin_settings(unmanic_url, library_id, audio_langs, sub_langs, strip_codecs):
    info = api(unmanic_url, "/plugins/info", {"plugin_id": "keep_stream_by_language", "library_id": library_id})
    settings = info.get("settings", [])
    updates = {
        "audio_languages": audio_langs,
        "subtitle_languages": sub_langs,
        # keep_undefined MUST be True: with False, a file that has one
        # correctly-tagged kept-language audio track AND a second track
        # that's actually also a kept language but mistagged 'und' would
        # have that second track wrongly stripped. True only ever strips
        # tracks explicitly tagged as a language NOT in the keep list.
        "keep_undefined": True,
        # fail_safe=True is the literal "don't touch a file whose only
        # audio is a language we don't keep" guard - if nothing matches,
        # it keeps all audio untouched rather than risking a silent file.
        "fail_safe": True,
    }
    for s in settings:
        if s["key"] in updates:
            s["value"] = updates[s["key"]]
    api(unmanic_url, "/plugins/settings/update", {"plugin_id": "keep_stream_by_language", "library_id": library_id, "settings": settings})

    info2 = api(unmanic_url, "/plugins/info", {"plugin_id": "remove_streams_by_codec", "library_id": library_id})
    settings2 = info2.get("settings", [])
    for s in settings2:
        if s["key"] == "Codecs":
            s["value"] = strip_codecs
    api(unmanic_url, "/plugins/settings/update", {"plugin_id": "remove_streams_by_codec", "library_id": library_id, "settings": settings2})


# --------------------------------------------------------------------------
# Pip cache fix (same bug found/fixed live this session)
# --------------------------------------------------------------------------

def fix_pip_cache(appdata_path, auto_yes):
    cache_dir = os.path.join(appdata_path, "pip-cache")
    if not os.path.isdir(cache_dir):
        if not auto_yes and input(f"Create persistent pip cache at {cache_dir}? [y/N] ").strip().lower() != "y":
            return
        try:
            os.makedirs(cache_dir, exist_ok=True)
        except OSError as e:
            print(f"Could not create {cache_dir}: {e}")
            return
        print(f"Created {cache_dir} — add it to your Unmanic container as a bind mount:")
        print(f"  host:{cache_dir}  ->  container:/root/.cache/pip")

    try:
        st = os.stat(cache_dir)
    except OSError:
        return
    # pip's own cache-ownership check is strict about UID match - the
    # process that actually runs pip during container init is root, not
    # the service's PUID/PGID, even though the rest of appdata uses PUID/PGID.
    if st.st_uid != 0 and auto_yes:
        os.chown(cache_dir, 0, 0)
        print(f"Fixed ownership of {cache_dir} to root (pip requires UID match, not just write permission).")
    elif st.st_uid != 0:
        if input(f"{cache_dir} isn't owned by root (pip needs this exact match) - fix now? [y/N] ").strip().lower() == "y":
            os.chown(cache_dir, 0, 0)
            print("Fixed.")


# --------------------------------------------------------------------------
# Share / title discovery
# --------------------------------------------------------------------------

def list_shares(shares_root):
    try:
        return sorted(d for d in os.listdir(shares_root) if os.path.isdir(os.path.join(shares_root, d)))
    except OSError as e:
        print(f"Cannot list {shares_root}: {e}")
        return []


def list_titles(share_path):
    try:
        return sorted(d for d in os.listdir(share_path) if os.path.isdir(os.path.join(share_path, d)))
    except OSError as e:
        print(f"Cannot list {share_path}: {e}")
        return []


def prompt_numbered_choice(options, prompt_text):
    for i, opt in enumerate(options, 1):
        print(f"  {i}) {opt}")
    while True:
        raw = input(f"{prompt_text} ").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return options[int(raw) - 1]
        print("Invalid choice, try again.")


def search_titles_interactive(titles):
    """Returns a list of one or more picked titles."""
    min_len = 3
    while True:
        term = input(f"Type {min_len}+ letters to search title names: ").strip()
        if len(term) < min_len:
            print(f"Need at least {min_len} letters.")
            continue
        matches = [s for s in titles if term.lower() in s.lower()]
        if not matches:
            print(f"No match for '{term}'. Try more/different letters (4+).")
            min_len = max(min_len, len(term) + 1)
            continue
        if len(matches) == 1:
            return matches
        print(f"{len(matches)} matches:")
        for i, m in enumerate(matches, 1):
            print(f"  {i}) {m}")
        raw = input("Pick one or more, comma-separated (e.g. '3' or '3,6,7'), or 's' to search again: ").strip()
        if raw.lower() == "s":
            continue
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if parts and all(p.isdigit() and 1 <= int(p) <= len(matches) for p in parts):
            return [matches[int(p) - 1] for p in parts]
        print("Invalid choice, try again.")


def pick_alphabet_range(titles):
    raw = input("Letter or range (e.g. 'A' or 'C-F'): ").strip().upper()
    if "-" in raw:
        lo, hi = raw.split("-", 1)
    else:
        lo = hi = raw
    lo, hi = lo[:1], hi[:1]
    return [s for s in titles if lo <= s[:1].upper() <= hi]


# --------------------------------------------------------------------------
# Processing (adapted from the session's strip_runner.py, with the two
# real bugs found there already fixed)
# --------------------------------------------------------------------------

def search_term_for(title_name):
    # Unmanic's task_label only contains the episode filename, not a
    # folder's "(year) {tvdb-X} [tvdbid-Y]" suffix - searching with the
    # full folder name against task history/pending always returns zero
    # matches. Strip down to the bare title. Titles containing ':' still
    # won't match reliably - this is an unresolved Unmanic search quirk,
    # not something fixable client-side; false timeouts on those titles
    # should be verified by disk size, not trusted blindly.
    return title_name.split(" (")[0]


def get_video_files(title_path):
    out = subprocess.run(["find", title_path, "-type", "f"], capture_output=True, text=True)
    return [p for p in out.stdout.splitlines() if VIDEO_EXT_RE.match(p)]


def dir_size(path):
    out = subprocess.run(["du", "-sb", path], capture_output=True, text=True)
    return int(out.stdout.split()[0]) if out.stdout.strip() else 0


def pending_collision_count(unmanic_url, library_id, container_title_path):
    # Match by real path prefix, not title-text search - the text search
    # breaks on colons and on Movies' "YYYY - Title" folder naming vs the
    # file's own "Title (YYYY)..." name entirely, which would silently
    # report zero collisions (false negative) even when a real one exists.
    d = api(unmanic_url, "/pending/tasks", {"start": 0, "length": 5000})
    prefix = container_title_path.rstrip("/") + "/"
    # Only count tasks NOT in our own library as real collisions - a match
    # against our own library_id is just our own in-flight work from an
    # earlier (crashed) run still draining, not an external block.
    return sum(1 for t in d.get("results", [])
               if t.get("library_id") != library_id and t.get("abspath", "").startswith(prefix))


def get_container_mounts(container_name):
    """Real bind mounts of the running Unmanic container, via `docker
    inspect` - returns [] (fail soft) if docker isn't available, the
    container isn't found, or we're not actually running alongside it."""
    try:
        out = subprocess.run(["docker", "inspect", container_name, "--format", "{{json .Mounts}}"],
                              capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return []
        mounts = json.loads(out.stdout)
        return [m for m in mounts if m.get("Type") == "bind" and m.get("Source") and m.get("Destination")]
    except Exception:
        return []


def translate_via_mounts(host_path, mounts):
    # Pick the longest matching Source so a nested mount wins over a
    # broader parent one, mirroring how Docker itself resolves overlaps.
    best = None
    for m in mounts:
        src = m["Source"].rstrip("/")
        if host_path == src or host_path.startswith(src + "/"):
            if best is None or len(src) > len(best["Source"].rstrip("/")):
                best = m
    if best is None:
        return None
    return best["Destination"].rstrip("/") + host_path[len(best["Source"].rstrip("/")):]


def find_container_by_port(unmanic_url):
    """Fallback discovery when the given/default --container-name doesn't
    resolve: find whichever running container actually publishes the port
    this Unmanic URL is pointed at, so forgetting --container-name (the
    default is a placeholder, not any real container's name) doesn't
    silently fall through to the manual-path prompt."""
    try:
        port = urllib.parse.urlparse(unmanic_url).port
        if not port:
            return None
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, timeout=10)
        if out.returncode != 0:
            return None
        for name in out.stdout.strip().splitlines():
            port_out = subprocess.run(["docker", "inspect", name, "--format", "{{json .NetworkSettings.Ports}}"],
                                       capture_output=True, text=True, timeout=10)
            if port_out.returncode != 0:
                continue
            try:
                ports = json.loads(port_out.stdout) or {}
            except Exception:
                continue
            for bindings in ports.values():
                for b in bindings or []:
                    if b.get("HostPort") == str(port):
                        return name
    except Exception:
        pass
    return None


def resolve_container_mapping(container_name, share_path, auto_yes, unmanic_url=None):
    """Figure out the real container-side path for this share, via the
    container's actual bind mounts rather than assuming any naming
    convention - different mounts can (and do, in practice) use
    completely unrelated destination paths for the same share."""
    mounts = get_container_mounts(container_name)
    if not mounts and unmanic_url:
        real_name = find_container_by_port(unmanic_url)
        if real_name and real_name != container_name:
            print(f"'{container_name}' isn't a real container - found '{real_name}' publishing this Unmanic's port instead.")
            container_name = real_name
            mounts = get_container_mounts(container_name)
    detected = translate_via_mounts(share_path, mounts)
    if detected:
        prompt = f"Detected mount: host '{share_path}' -> container '{detected}'. Use this? [Y/n] "
        if auto_yes or input(prompt).strip().lower() in ("", "y"):
            def to_container(host_path):
                return detected + host_path[len(share_path):]
            return to_container, container_name
        print("Rejected the detected mount.")

    print(f"No usable auto-detected mount for '{share_path}'.")
    manual = input(f"What's the equivalent path INSIDE the Unmanic container for '{share_path}'? ").strip()
    if not manual:
        print("No path given - cannot continue.")
        sys.exit(1)

    def to_container(host_path):
        return manual.rstrip("/") + host_path[len(share_path):]
    return to_container, container_name


def queue_file(unmanic_url, library_id, host_path, to_container):
    container_path = to_container(host_path)
    try:
        resp = api(unmanic_url, "/pending/create", {"path": container_path, "library_id": library_id, "type": "local"})
        return resp.get("id")
    except Exception as e:
        print(f"  WARN: failed to queue {container_path}: {e}")
        return None


def bump_to_top(unmanic_url, task_ids):
    if task_ids:
        try:
            api(unmanic_url, "/pending/reorder", {"id_list": task_ids, "position": "top"})
        except Exception as e:
            print(f"  WARN: failed to bump tasks to top: {e}")


def pending_ids_still_queued(unmanic_url, task_ids):
    # Fragile to match completion by title-text search against Unmanic's
    # history (breaks on colons, and completely on Movies' "YYYY - Title"
    # folder naming vs the file's own "Title (YYYY)..." name - unrelated
    # word order, zero substring overlap). Tracking our own real task IDs
    # against the pending queue instead is naming-convention-independent:
    # once a task we created is no longer pending, it's finished one way
    # or another, full stop.
    d = api(unmanic_url, "/pending/tasks", {"start": 0, "length": 5000})
    still_pending = {t["id"] for t in d.get("results", [])}
    return [tid for tid in task_ids if tid in still_pending]


def wait_for_completion(unmanic_url, title_name, task_ids, start_ts, timeout_s=1800):
    expected_count = len(task_ids)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        remaining = pending_ids_still_queued(unmanic_url, task_ids)
        if not remaining:
            # All our tasks left the pending queue - best-effort fail
            # count via history text search (only used for the printed
            # number, never for the done/not-done decision above).
            term = search_term_for(title_name)
            try:
                d = api(unmanic_url, "/history/tasks", {"start": 0, "length": max(expected_count, 20), "search_value": term})
                fails = sum(1 for t in d.get("results", []) if t.get("finish_time", 0) > start_ts and not t.get("task_success"))
            except Exception:
                fails = -1  # unknown - history search didn't match, but the tasks genuinely finished
            return expected_count, fails
        time.sleep(10)
    return None, None


UNDEFINED_LANG_TAGS = {"und", "zxx", "mul", ""}


def needs_processing(container_name, container_path, audio_langs, sub_langs, strip_codecs):
    """Pre-check via the Unmanic container's own ffprobe (same binary it
    already has installed - no new host dependency) so a file with only
    kept-language audio/subtitles and no strippable subtitle codecs never
    gets queued at all, instead of running a full no-op remux through
    Unmanic just to find out nothing needed to change. Fails OPEN
    (returns True, i.e. "queue it") on any error - never silently skip a
    file we couldn't actually inspect."""
    keep_audio = {s.strip().lower() for s in audio_langs.split(",") if s.strip()}
    keep_subs = {s.strip().lower() for s in sub_langs.split(",") if s.strip()}
    strip_set = {s.strip().lower() for s in strip_codecs.split(",") if s.strip()}
    try:
        out = subprocess.run(
            ["docker", "exec", container_name, "ffprobe", "-v", "quiet",
             "-print_format", "json", "-show_streams", container_path],
            capture_output=True, text=True, timeout=30)
        if out.returncode != 0:
            return True
        data = json.loads(out.stdout)
    except Exception:
        return True
    streams = data.get("streams", [])
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    # Fail-safe case - no audio stream in a kept language at all (e.g. the
    # file is entirely Italian). Matches our own "don't touch audio-only-
    # foreign files" rule, AND sidesteps a real crash in the third-party
    # keep_stream_by_language plugin's keep-all-audio fallback path
    # (KeyError on streams with no tags.title - confirmed live 2026-12-10
    # on American Dad! S16E01, an Italian-only episode).
    has_kept_audio = any(
        (s.get("tags") or {}).get("language", "").lower() in keep_audio
        or (s.get("tags") or {}).get("language", "").lower() in UNDEFINED_LANG_TAGS
        for s in audio_streams
    )
    if has_kept_audio:
        for s in audio_streams:
            lang = (s.get("tags") or {}).get("language", "").lower()
            if lang not in UNDEFINED_LANG_TAGS and lang not in keep_audio:
                return True

    for s in streams:
        if s.get("codec_type") == "subtitle":
            if (s.get("codec_name") or "").lower() in strip_set:
                return True
            lang = (s.get("tags") or {}).get("language", "").lower()
            if lang not in UNDEFINED_LANG_TAGS and lang not in keep_subs:
                return True
    return False


SUBTITLE_SIDECAR_EXTENSIONS = {"srt", "ass", "ssa", "sub", "idx", "vtt", "sup"}

# Common 2/3-letter language codes seen in sidecar subtitle filenames
# (e.g. "Movie.fre.srt"). Deliberately not exhaustive - an unrecognized
# filename component is left alone (fail-safe) rather than guessed at.
KNOWN_LANG_CODES = {
    "en", "eng", "es", "spa", "fr", "fre", "fra", "de", "ger", "deu",
    "it", "ita", "pt", "por", "ru", "rus", "zh", "chi", "zho", "ja", "jpn",
    "ko", "kor", "ar", "ara", "hin", "nl", "dut", "nld", "sv", "swe",
    "no", "nor", "da", "dan", "fi", "fin", "pl", "pol", "tr", "tur",
    "el", "gre", "ell", "he", "heb", "th", "tha", "vi", "vie", "id", "ind",
    "cs", "cze", "ces", "hu", "hun", "ro", "rum", "ron", "uk", "ukr",
    "bg", "bul", "hr", "hrv", "sr", "srp", "sk", "slo", "slk", "sl", "slv",
    "et", "est", "lv", "lav", "lt", "lit", "is", "ice", "isl", "ca", "cat",
    "fil", "tl", "ms", "may", "msa", "bn", "ben", "ta", "tam", "te", "tel",
    "ur", "urd", "fa", "per", "fas",
    # Deliberately excludes "hi" (Hindi) - collides with the extremely
    # common ".hi.srt" Hearing-Impaired/SDH marker convention, which is
    # not a language tag at all. Better to miss real Hindi sidecars than
    # delete someone's English HI subtitles.
}


def clean_subtitle_sidecars(title_path, keep_langs):
    """Deletes standalone subtitle sidecar files (.srt/.ass/.ssa/.sub/.idx/
    .vtt/.sup) whose filename carries a recognized non-kept language code
    (e.g. 'Movie.fre.srt'). These sit next to the video file, outside any
    container stream, so Unmanic's plugins never touch them."""
    keep = {s.strip().lower() for s in keep_langs.split(",") if s.strip()}
    removed_files = []
    for root, _, files in os.walk(title_path):
        for fname in files:
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            if ext not in SUBTITLE_SIDECAR_EXTENSIONS:
                continue
            parts = fname.lower().split(".")
            lang_found = next((p for p in parts[:-1] if p in KNOWN_LANG_CODES), None)
            if lang_found and lang_found not in keep:
                fpath = os.path.join(root, fname)
                try:
                    os.remove(fpath)
                    removed_files.append(fname)
                except OSError:
                    pass
    return removed_files


def process_title(unmanic_url, library_id, title_path, title_name, to_container, csv_writer,
                   container_name, audio_langs, sub_langs, strip_codecs):
    collision = pending_collision_count(unmanic_url, library_id, to_container(title_path))
    if collision > 0:
        print(f"  SKIP - {collision} tasks already pending under another library")
        csv_writer.writerow([title_name, "skipped_collision", "", "", "", "", ""])
        return

    files = get_video_files(title_path)
    if not files:
        csv_writer.writerow([title_name, "no_video_files", "", "", "", "", ""])
        return

    before = dir_size(title_path)

    removed_sidecars = clean_subtitle_sidecars(title_path, sub_langs)
    if removed_sidecars:
        print(f"  Removed {len(removed_sidecars)} non-English subtitle sidecar file(s): {', '.join(removed_sidecars)}")

    files_to_queue = [f for f in files if needs_processing(container_name, to_container(f), audio_langs, sub_langs, strip_codecs)]
    if not files_to_queue:
        after = dir_size(title_path)
        saved = before - after
        status = "complete" if removed_sidecars else "skipped_no_change"
        print(f"  SKIP (no embedded stream changes needed) - sidecars_removed={len(removed_sidecars)} saved={saved}")
        csv_writer.writerow([title_name, status, before, after, saved, len(files), 0])
        return

    set_library_path(unmanic_url, library_id, LIBRARY_NAME, to_container(title_path))
    time.sleep(1)

    start_ts = time.time()
    queued_ids = []
    for f in files_to_queue:
        tid = queue_file(unmanic_url, library_id, f, to_container)
        if tid is not None:
            queued_ids.append(tid)
    bump_to_top(unmanic_url, queued_ids)

    if not queued_ids:
        csv_writer.writerow([title_name, "queue_failed", before, "", "", len(files), ""])
        return

    done, fails = wait_for_completion(unmanic_url, title_name, queued_ids, start_ts)
    if done is None:
        print(f"  TIMEOUT waiting for {title_name}")
        csv_writer.writerow([title_name, "timeout", before, "", "", len(queued_ids), ""])
        return

    after = dir_size(title_path)
    saved = before - after
    print(f"  done={done}/{len(queued_ids)} fails={fails} before={before} after={after} saved={saved}")
    csv_writer.writerow([title_name, "complete", before, after, saved, len(queued_ids), fails])


def run_batch(unmanic_url, library_id, share_path, titles, to_container, csv_path,
              container_name, audio_langs, sub_langs, strip_codecs):
    # queue_failed/timeout are transient - do NOT count as "done", or a
    # one-off failure (DB contention, a slow probe, etc) would permanently
    # block that title from ever being retried on a rerun with the same
    # CSV. Everything else (complete, skipped_*, no_video_files) is a
    # real terminal result worth keeping.
    RETRYABLE_STATUSES = {"queue_failed", "timeout"}
    already_done = set()
    write_header = not os.path.exists(csv_path)
    if not write_header:
        with open(csv_path) as f:
            for row in csv.reader(f):
                if row and row[0] != "title" and row[1] not in RETRYABLE_STATUSES:
                    already_done.add(row[0])

    with open(csv_path, "a", newline="") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(["title", "status", "before_bytes", "after_bytes", "saved_bytes", "episodes", "failures"])
        for title in titles:
            if title in already_done:
                continue
            print(f"=== {title} ===")
            process_title(unmanic_url, library_id, os.path.join(share_path, title), title, to_container, writer,
                          container_name, audio_langs, sub_langs, strip_codecs)
            f.flush()


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main():
    # Otherwise stdout is fully buffered (not line-buffered) whenever it's
    # not attached to a real terminal - e.g. redirected to a log file for
    # a long background run - making progress look stuck when it isn't.
    sys.stdout.reconfigure(line_buffering=True)

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--unmanic-url", default=DEFAULT_UNMANIC_URL)
    ap.add_argument("--shares-root", default=DEFAULT_SHARES_ROOT, help="Host path where shares live, e.g. /mnt/user")
    ap.add_argument("--container-name", default=DEFAULT_CONTAINER_NAME, help="Name of the running Unmanic container, used to auto-detect its real bind mounts")
    ap.add_argument("--container-root", default=None, help="Skip auto-detection - manually specify the container-side path equivalent to the chosen share")
    ap.add_argument("--appdata-path", default=DEFAULT_APPDATA, help="Unmanic's appdata dir (for the pip cache fix)")
    ap.add_argument("--audio-languages", default="eng")
    ap.add_argument("--subtitle-languages", default="eng")
    ap.add_argument("--strip-codecs", default="ass,ssa")
    ap.add_argument("--csv", default="strip_progress.csv")
    ap.add_argument("--yes", action="store_true", help="Don't prompt - auto-install plugins and auto-fix pip cache ownership")
    ap.add_argument("--share", help="Skip the share-picker prompt")
    ap.add_argument("--scope", choices=["all", "title", "alphabet"], help="Skip the scope-picker prompt")
    ap.add_argument("--title", help="With --scope title: exact title folder name")
    ap.add_argument("--letters", help="With --scope alphabet: e.g. 'A' or 'C-F'")
    ap.add_argument("--worker-group", help="Worker group name to run on (created with --worker-count if it doesn't exist). Skips the worker-group prompt.")
    ap.add_argument("--worker-count", type=int, help="Number of workers, only used when creating a new group via --worker-group")
    ap.add_argument("--skip-worker-group", action="store_true", help="Don't prompt for/assign a worker group - leave default routing")
    args = ap.parse_args()

    if not check_connection(args.unmanic_url):
        sys.exit(1)

    if not ensure_plugins_installed(args.unmanic_url, args.yes):
        print("Cannot continue without the required plugins.")
        sys.exit(1)

    fix_pip_cache(args.appdata_path, args.yes)

    shares = list_shares(args.shares_root)
    if not shares:
        sys.exit(1)
    share = args.share or prompt_numbered_choice(shares, "Pick a share to run on:")
    share_path = os.path.join(args.shares_root, share)

    # Namespace the Unmanic library per-share - a single shared library name
    # meant two concurrent runs (e.g. Movies while a TVSHOWS batch is still
    # in progress) would race on the same library's path, stomping on each
    # other and making it look like shares weren't "detected" at all.
    global LIBRARY_NAME
    LIBRARY_NAME = f"LANG_STRIP_RUNNER_{share}"

    if args.container_root:
        container_share_path = args.container_root
        to_container = lambda host_path: container_share_path + host_path[len(share_path):]
        resolved_container_name = args.container_name
    else:
        to_container, resolved_container_name = resolve_container_mapping(args.container_name, share_path, args.yes, args.unmanic_url)

    titles = list_titles(share_path)
    if not titles:
        print(f"No titles found under {share_path}")
        sys.exit(1)

    scope = args.scope or prompt_numbered_choice(["all", "title", "alphabet"], "Run on all titles, one picked title, or an alphabet range?")

    if scope == "all":
        target_titles = titles
    elif scope == "title":
        target_titles = [args.title] if args.title else search_titles_interactive(titles)
    else:
        target_titles = pick_alphabet_range(titles) if not args.letters else [
            s for s in titles if (args.letters.split("-")[0][:1] <= s[:1].upper() <= (args.letters.split("-")[-1][:1]))
        ]

    print(f"Processing {len(target_titles)} title(s) from '{share}'.")

    initial_container_path = to_container(os.path.join(share_path, target_titles[0]))
    library_id = get_or_create_library(args.unmanic_url, LIBRARY_NAME, initial_container_path)
    configure_plugin_settings(args.unmanic_url, library_id, args.audio_languages, args.subtitle_languages, args.strip_codecs)

    if not args.skip_worker_group:
        tag = f"{LIBRARY_NAME.lower()}"
        if args.worker_group:
            pick_or_create_worker_group(args.unmanic_url, tag, args.yes, existing_group_name=args.worker_group, new_worker_count=args.worker_count)
        elif not args.yes:
            pick_or_create_worker_group(args.unmanic_url, tag, args.yes)
        else:
            print("--yes set with no --worker-group - leaving default worker routing (pass --worker-group or --skip-worker-group to silence this).")
        set_library_path(args.unmanic_url, library_id, LIBRARY_NAME, initial_container_path, tags=[tag])

    run_batch(args.unmanic_url, library_id, share_path, target_titles, to_container, args.csv,
              resolved_container_name, args.audio_languages, args.subtitle_languages, args.strip_codecs)
    print("Done. See", args.csv, "for per-title results.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted - exiting. Already-queued files will keep processing in Unmanic; rerun to pick up where the CSV left off.")
        sys.exit(130)
