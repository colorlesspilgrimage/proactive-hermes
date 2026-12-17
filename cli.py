"""`hermes proactive ...`: set up, inspect and remove Proactive Hermes.

    hermes proactive setup                      interactive: pick "Juan's setup" or "My own", answer a few questions
    hermes proactive setup --preset juan --answers answers.json   non-interactive (the setup skill uses this)
    hermes proactive setup --dry-run            show what would be created, change nothing
    hermes proactive status                     config summary and the jobs this plugin owns
    hermes proactive remove                     remove every job this plugin created (config and state stay)
    hermes proactive watch {add,list,remove}     manage scheduled watches

When plugin CLI registration is disabled, run the same subcommands with `python3 cli.py ...`.
"""
from __future__ import annotations

from hashlib import sha256
import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

HERE = Path(__file__).resolve().parent
if __package__:   # loaded by Hermes as hermes_plugins.<slug>.cli: this profile's own copy, no sys.path
    from .runtime import phconf
else:             # `python3 cli.py ...` (documented fallback) and flat test imports
    sys.path.insert(0, str(HERE / "runtime"))
    sys.path.insert(0, str(HERE))
    import phconf  # noqa: E402

PRESETS = HERE / "presets"

# (path, question, default-from-config, kind). Asked in this order by the CLI and by the setup skill.
QUESTIONS = [
    ("owner.name", "What should I call you?", None, "str"),
    ("timezone", "Your timezone (IANA, e.g. Europe/Berlin)?", "timezone", "tz"),
    ("quiet_hours", "Quiet hours, when only urgent things may reach you (e.g. 23-7)?", "quiet_hours", "hours"),
    ("holidays", "Public holidays to skip, as country codes (e.g. DE,US), or none?", "holidays", "list"),
    ("owner.work_emails", "Your work email addresses (comma separated), so drafts never mix work and personal?", None, "list"),
    ("decisions.enabled", "Use a fast decision model to filter noise and spot promises? Needs a plugin decision key (OpenAI, or OpenRouter for Jev; see README), about 3 cents per 1,000 emails. (y/n)", "decisions.enabled", "bool"),
    ("mail.gmail_api", "Read Gmail and Google Calendar? (y/n)", "mail.gmail_api", "bool"),
    ("google.backend", "Read Google through your connected Nous Portal Gmail/Google Calendar connectors, or through the google-workspace skill? Say yes for the Nous Portal connector (no Google Cloud project, OAuth client or app passwords needed), no for the google-workspace skill. (y/n)", "google.backend", "google_backend"),
    ("mail.himalaya_accounts", "Other mail accounts set up in himalaya to read (names, comma separated), or none?", None, "list"),
    ("calendar.enabled", "May I put private focus blocks on your calendar for key tasks? (y/n)", "calendar.enabled", "bool"),
    ("authority.auto", "Which may I do without asking? calendar_blocks, reminders, alarms (urgent only), leave_time (block + 'leave now' reminder for trips), cleanup (remove my own blocks and alerts and tick off my own reminders once an item is closed). Comma separated, or none", "authority.auto", "list"),
    ("mobile.enabled", "Do you use the Hermes mobile app with reminders, alarms and location shared? (y/n)", "mobile.enabled", "bool"),
    ("slack.enabled", "Do you use Slack through Nous Portal connectors? (y/n)", "slack.enabled", "bool"),
    ("slack.channels", "Slack channels to watch for asks to you (e.g. #team,#product), or none?", None, "list"),
    ("linear.enabled", "Do you use Linear through Nous Portal connectors? (y/n)", "linear.enabled", "bool"),
    ("daily_call.enabled", "Does your team have a daily call with notes or a transcript posted in Slack? (y/n)", "daily_call.enabled", "bool"),
    ("daily_call.timezone", "Timezone the daily call is scheduled in?", "daily_call.timezone", "tz"),
    ("daily_call.poll_start", "When should I start looking for the call notes (HH:MM, that timezone)?", "daily_call.poll_start", "hhmm"),
    ("daily_call.poll_end", "Latest time to keep looking (HH:MM)?", "daily_call.poll_end", "hhmm"),
    ("daily_call.channels", "Channel where the call notes land (e.g. #dev-team)?", None, "list"),
]


CONNECTOR_PROBES = (("gmail", "GMAIL_LIST_LABELS"), ("googlecalendar", "GOOGLECALENDAR_LIST_CALENDARS"))
CONNECTOR_DETECT_TIMEOUT = 8.0


def detect_connectors() -> dict[str, bool]:
    """Read-only detection of connected Nous Portal Gmail/Google Calendar connectors. Fails open: a missing
    Hermes install, missing connector bridge, disconnected connector or gateway fault all count as not detected;
    no credentials, bodies, subjects or connect links are read or logged."""
    found = {"gmail": False, "calendar": False}
    try:
        bridge = phconf.sibling("connector_bridge")
    except Exception:
        return found
    for (connector, tool), key in zip(CONNECTOR_PROBES, ("gmail", "calendar")):
        try:
            bridge.call_connector(connector, tool, {}, timeout=CONNECTOR_DETECT_TIMEOUT)
            found[key] = True
        except Exception:
            pass
    return found


def detect() -> dict:
    """What we can know without asking: owner name, timezone, mail accounts, connected services."""
    import os
    import pwd
    import shutil
    import subprocess
    found: dict = {}
    home = phconf.hermes_home()
    for f in (home / "memories" / "USER.md", home / "USER.md"):
        try:
            for line in f.read_text().splitlines():
                low = line.lower()
                for tag in ("name:", "user's name is", "name is"):
                    if tag in low:
                        name = line[low.index(tag) + len(tag):].strip(" .*").split(",")[0].split(" (")[0]
                        if 0 < len(name) < 40:
                            found.setdefault("owner.name", name)
        except OSError:
            pass
    if "owner.name" not in found:
        try:
            gecos = pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].strip()
            if gecos:
                found["owner.name"] = gecos.split()[0]
        except Exception:
            pass
    try:
        link = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in link:
            found["timezone"] = link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    if os.environ.get("TZ") and "/" in os.environ["TZ"]:
        found["timezone"] = os.environ["TZ"]
    if shutil.which("himalaya"):
        try:
            out = subprocess.run(["himalaya", "account", "list", "-o", "json"], capture_output=True, text=True, timeout=15)
            names = [a.get("name") for a in json.loads(out.stdout or "[]") if a.get("name")]
            if names:
                found["mail.himalaya_accounts"] = names
        except Exception:
            pass
    connectors = detect_connectors()
    if connectors.get("gmail") or phconf.google_api().exists():
        found["mail.gmail_api"] = True
    if connectors.get("gmail") or connectors.get("calendar"):
        found["google.backend"] = "connector"
    try:
        ea_decide = phconf.sibling("ea_decide")
        found["decisions.enabled"] = ea_decide.key_status()[0]   # what the scheduled jobs will see
    except Exception:
        pass
    return found


def _get(d: dict, path: str):
    for part in path.split("."):
        if not isinstance(d, dict):
            return None
        d = d.get(part)
    return d


def _set(d: dict, path: str, value) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        d = d.setdefault(part, {})
    d[parts[-1]] = value


def parse_google_backend(value) -> str:
    """Yes/connector -> 'connector' (Nous Portal connectors); no/skill -> 'skill' (google-workspace skill)."""
    if isinstance(value, bool):
        return "connector" if value else "skill"
    raw = str(value or "").strip().lower()
    if raw in ("y", "yes", "true", "1", "si", "s\u00ed", "connector", "portal", "nous"):
        return "connector"
    if raw in ("n", "no", "false", "0", "skill", "google-workspace", "google_workspace", "workspace"):
        return "skill"
    raise ValueError("google.backend expects yes (Nous Portal Google connector) or no (google-workspace skill)")


def parse(kind: str, raw: str):
    raw = (raw or "").strip()
    if kind == "google_backend":
        return parse_google_backend(raw)
    if kind == "bool":
        return raw.lower() in ("y", "yes", "true", "1", "si", "s\u00ed")
    if kind == "list":
        if raw.lower() in ("", "none", "no", "-"):
            return []
        return [x.strip() for x in raw.split(",") if x.strip()]
    if kind == "hours":
        a, b = raw.replace(" ", "").replace(":00", "").split("-")
        return {"start": int(a), "end": int(b)}
    if kind == "tz":
        from zoneinfo import ZoneInfo
        ZoneInfo(raw)
        return raw
    if kind == "hhmm":
        h, m = raw.split(":")
        return f"{int(h):02d}:{int(m):02d}"
    return raw


AUTHORITY_KEYS = tuple(f"authority.{name}" for name in phconf.AUTHORITY_LISTS)


def parse_answer(path: str, kind: str, value):
    if kind == "google_backend":
        value = parse_google_backend(value)
    elif isinstance(value, str) and kind != "str":
        value = parse(kind, value)
    if path in AUTHORITY_KEYS:
        if not isinstance(value, list):
            raise ValueError(f"authority config malformed: {path} must be a list of action names (a comma-separated "
                             f"list or a JSON array), not {json.dumps(value)}")
        valid = phconf.AUTO_ACTIONS if path == "authority.auto" else phconf.ACTIONS
        invalid = [repr(action) for action in value if not isinstance(action, str) or action not in valid]
        if invalid:
            raise ValueError(f"{path}: invalid action(s) {', '.join(invalid)}; choose from {', '.join(sorted(valid))}")
        value = list(dict.fromkeys(value))
    if path == "mobile.enabled" and not isinstance(value, bool):
        raise ValueError("mobile.enabled expects yes or no")
    return value


def show(kind: str, value) -> str:
    if value is None:
        return ""
    if kind == "bool":
        return "y" if value else "n"
    if kind == "list":
        return ",".join(value)
    if kind == "hours":
        return f'{value["start"]}-{value["end"]}'
    return str(value)


def skip(path: str, cfg: dict) -> bool:
    if path.startswith("slack.channels"):
        return not cfg["slack"].get("enabled")
    if path.startswith("daily_call.") and path != "daily_call.enabled":
        return not (cfg["daily_call"].get("enabled") and cfg["slack"].get("enabled"))
    if path == "daily_call.enabled":
        return not cfg["slack"].get("enabled")
    return False


def base_config(preset: str) -> dict:
    cfg = phconf.merge(phconf.DEFAULTS, {})
    if preset == "juan":
        data = json.loads((PRESETS / "juan.json").read_text())
        data.pop("_about", None)
        cfg = phconf.merge(cfg, data)
    else:
        cfg["preset"] = "custom"
    return cfg


def interview(cfg: dict) -> dict:
    known = detect()
    if known:
        print("Here is what I already know (press Enter to keep each one):")
        for k, v in known.items():
            print(f"  {k}: {', '.join(v) if isinstance(v, list) else v}")
            _set(cfg, k, v)
    for path, q, default_path, kind in QUESTIONS:
        if skip(path, cfg):
            continue
        cur = show(kind, _get(cfg, default_path or path))
        while True:
            raw = input(f"{q}{f' [{cur}]' if cur else ''} ").strip() or cur
            try:
                _set(cfg, path, parse_answer(path, kind, raw))
                break
            except Exception as exc:  # bad timezone, hours or authority
                print(f"  That did not work ({exc}). Try again.")
    return finish_setup(cfg)


def recap_cron(cfg: dict) -> str:
    a = int(cfg["daily_call"]["poll_start"].split(":")[0])
    b = int(cfg["daily_call"]["poll_end"].split(":")[0])
    days = ",".join(str((d + 1) % 7) for d in cfg.get("workdays", [0, 1, 2, 3, 4]))
    return f"*/5 {a}-{b} * * {days}"


def authority_answers(answers: dict) -> dict:
    """Every authority input in an answers file, validated before anything is merged: dotted keys
    (authority.auto, authority.ask_first, authority.never) and a nested {"authority": {...}} object. An unknown
    level or action, or one action given two levels, is an error, never silently dropped. Returns {level: list}."""
    out: dict = {}
    if "authority" in answers:   # an explicit null is malformed too, never "keep the defaults"
        nested = answers["authority"]
        if not isinstance(nested, dict):
            raise ValueError("authority config malformed: authority must be an object with auto, ask_first and "
                             f"never lists, not {json.dumps(nested)}")
        for level, value in nested.items():
            if level not in phconf.AUTHORITY_LISTS:
                raise ValueError(f"authority: unknown approval level {level!r}; use auto, ask_first or never")
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"authority config malformed: authority.{level} must be a list of action names, "
                                 f"not {json.dumps(value)}")
            out[level] = parse_answer(f"authority.{level}", "list", value)
    for key in answers:
        if key.startswith("authority."):
            if key not in AUTHORITY_KEYS:
                raise ValueError(f"unknown answer key {key!r}; use authority.auto, authority.ask_first or "
                                 "authority.never")
            level = key.split(".", 1)[1]
            value = parse_answer(key, "list", answers[key])
            if level in out and out[level] != value:
                raise ValueError(f"{key} is given twice with different values (dotted and nested)")
            out[level] = value
    return out


def apply_answers(cfg: dict, answers: dict) -> dict:
    asked = {path for path, *_ in QUESTIONS}
    unknown = [k for k in answers if "." in k and k not in asked and k not in AUTHORITY_KEYS
               and not k.startswith("authority.")]
    if unknown:
        raise ValueError(f"unknown answer key(s) {', '.join(map(repr, unknown))}: use a question key "
                         "(`hermes proactive questions`) or a nested object like {\"features\": {...}}")
    authority = authority_answers(answers)
    flat = {}
    for path, _q, _d, kind in QUESTIONS:
        if path in answers and path not in AUTHORITY_KEYS:
            flat[path] = parse_answer(path, kind, answers[path])
    for path, v in flat.items():
        _set(cfg, path, v)
    nested = {k: v for k, v in answers.items() if "." not in k and k not in asked and k != "authority"}
    cfg = phconf.merge(cfg, nested)
    for level, actions in authority.items():
        cfg.setdefault("authority", {})[level] = actions
    return finish_setup(cfg)


def check_authority(cfg: dict) -> None:
    """Refuse a malformed approval policy (e.g. "never": "calendar_blocks"), an unknown level or action, or an
    action in two levels, instead of writing it."""
    problem = phconf.authority_problem(cfg)
    if problem:
        raise ValueError(f"authority config malformed: {problem}")
    errors = phconf.authority_errors(cfg)
    if errors:
        raise ValueError("authority: " + "; ".join(errors))


def finish_setup(cfg: dict) -> dict:
    check_authority(cfg)
    phconf.google_backend(cfg)   # reject an unknown google.backend instead of saving it
    provider = str((cfg.get("decisions") or {}).get("provider") or "openai").strip().lower()
    if provider not in ("openai", "openrouter", "jev"):
        raise ValueError(f"decisions.provider must be 'openai' or 'openrouter', not {provider!r}")
    auto = parse_answer("authority.auto", "list", _get(cfg, "authority.auto"))
    mobile = parse_answer("mobile.enabled", "bool", _get(cfg, "mobile.enabled"))
    cfg["authority"]["auto"] = auto if mobile else [action for action in auto if action not in phconf.MOBILE_ACTIONS]
    cfg["mobile"]["enabled"] = mobile
    cfg["reminders"]["enabled"] = mobile
    cfg["features"]["slack_sweep"] = bool(cfg["slack"].get("enabled"))
    cfg["features"]["work_recap"] = bool(cfg["slack"].get("enabled") and cfg["daily_call"].get("enabled"))
    if cfg["daily_call"].get("enabled"):
        cfg["schedule"]["work_recap_after_daily"] = recap_cron(cfg)
    return cfg


def decisions_note(cfg: dict) -> str:
    d = cfg.get("decisions", {})
    if not d.get("enabled"):
        return ""
    ea_decide = phconf.sibling("ea_decide")
    scheduled, _ = ea_decide.key_status()
    provider = str(d.get("provider") or "openai").strip().lower()
    if provider in ("openrouter", "jev"):
        if scheduled:
            return "Fast decisions: OpenRouter key found, Jev noise filter and promise checks are on."
        msg = ("Scheduled runs have no OpenRouter key. Set PROACTIVE_OPENROUTER_API_KEY in Settings -> Plugins -> "
               "Proactive Hermes (OpenRouter key for the Jev decision filter), or with `hermes plugins config "
               "proactive-hermes`. It can be the same key as OPENROUTER_API_KEY: Hermes hides OPENROUTER_API_KEY "
               "from scheduled scripts. A few dollars of credit on openrouter.ai lasts months. Until then the desk "
               "works without the fast filter.")
        return msg
    if scheduled:
        return "Fast decisions: PROACTIVE_OPENAI_API_KEY found, noise filter and promise checks are on."
    msg = ("Scheduled runs have no OpenAI key. Set PROACTIVE_OPENAI_API_KEY in Settings -> Plugins -> Proactive "
           "Hermes (OpenAI key for the decision filter), or with `hermes plugins config proactive-hermes`. It can be "
           "the same key as OPENAI_API_KEY: Hermes hides OPENAI_API_KEY from scheduled scripts. A few dollars of "
           "credit on platform.openai.com lasts months. Until then the desk works without the fast filter.")
    return ("Juan's setup is tuned for OpenAI's Decisions API. " + msg) if d.get("required") else msg


def write_config(cfg: dict) -> Path:
    check_authority(cfg)
    p = phconf.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cfg, indent=1, ensure_ascii=False)
    if not p.is_file() or p.read_text() != text:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=p.parent, prefix=".config-", delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(text)
                f.close()
                tmp.replace(p)
            finally:
                tmp.unlink(missing_ok=True)
    if p.stat().st_mode & 0o777 != 0o600:
        p.chmod(0o600)
    return p


_WATCH_ACTIONS = ("tell", "reminder", "alarm", "draft", "act")


def setup_parser(parser) -> None:
    sub = parser.add_subparsers(dest="proactive_command", metavar="<command>")
    s = sub.add_parser("setup", help="Set up or update Proactive Hermes")
    s.add_argument("--preset", choices=["juan", "custom"], help="juan = Juan's setup, custom = your own")
    s.add_argument("--answers", help="JSON file of answers (keys like owner.name, timezone, slack.channels)")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="show the jobs and saved watch fingerprint, change nothing")
    mode.add_argument("--expect-watches", metavar="FINGERPRINT", help="apply only if saved watches match this preview")
    sub.add_parser("status", help="Show config and the jobs this plugin owns")
    sub.add_parser("remove", help="Remove every job this plugin created")
    sub.add_parser("questions", help="Print the setup questions as JSON (for the setup skill)")
    d = sub.add_parser("doctor", help="Check gateway, Bot Chat, phone and keys; --send-test posts a test message")
    d.add_argument("--send-test", action="store_true", help="post one test message into this profile's Bot Chat")
    watch = sub.add_parser("watch", help="Manage user-defined scheduled watches")
    watch_sub = watch.add_subparsers(dest="watch_command", required=True)
    add = watch_sub.add_parser("add", help="Add a scheduled watch")
    add.add_argument("--name", required=True)
    add.add_argument("--schedule", required=True, help="Five-field cron expression")
    add.add_argument("--check", required=True)
    add.add_argument("--when", required=True)
    add.add_argument("--then", required=True, choices=_WATCH_ACTIONS)
    add.add_argument("--act", help="Exact action, required with --then act")
    add.add_argument("--urgent", action="store_true")
    watch_sub.add_parser("list", help="List watches and their conditions")
    watch_sub.add_parser("remove", help="Remove a watch and its managed job").add_argument("--name", required=True)


def _validate_watch_name(name) -> None:
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        raise ValueError("--name must be a nonblank, single-line name")


def _validate_watch(watch: dict, jobs) -> str:
    name = watch.get("name")
    _validate_watch_name(name)
    for field in ("check", "when"):
        value = watch.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"--{field} must not be blank and must be a string")
    then, act = watch.get("then"), watch.get("act")
    if then not in _WATCH_ACTIONS:
        raise ValueError(f"--then must be one of {', '.join(_WATCH_ACTIONS)}")
    if then == "act" and (not isinstance(act, str) or not act.strip()):
        raise ValueError("--then act requires an exact action in --act")
    if then != "act" and act is not None:
        raise ValueError("--act is only valid with --then act")
    schedule = watch.get("schedule")
    if not isinstance(schedule, str):
        raise ValueError("--schedule must be a five-field cron expression")
    jobs.validate_watch_schedule(schedule)
    return jobs.watch_id(name)


def _validate_watches(watches, jobs) -> None:
    if not isinstance(watches, list):
        raise ValueError("watches must be a list")
    names, slugs = set(), {}
    for index, watch in enumerate(watches, 1):
        if not isinstance(watch, dict):
            raise ValueError(f"watches[{index}] must be an object")
        name = watch.get("name")
        try:
            slug = _validate_watch(watch, jobs)
            if name in names:
                raise ValueError("duplicate name")
            if slug in slugs:
                raise ValueError(f"same slug as {slugs[slug]!r}; choose a distinct name")
        except ValueError as exc:
            raise ValueError(f"watches[{index}] ({name!r}): {exc}") from exc
        names.add(name)
        slugs[slug] = name


def _watches_fingerprint(watches: list) -> str:
    return sha256(json.dumps(watches, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _watch_recorded(name, reg, jobs) -> bool:
    key = f"watch:{name}"
    return key in reg or key in jobs.ph_jobs.pending_swaps(reg) or key in reg.get(jobs.CREATING, {})


def handle_watch(args, jobs) -> int:
    if args.watch_command == "list":
        print(json.dumps(phconf.load()["watches"], ensure_ascii=False, indent=2))
        return 0
    # A missing removal is read-only, including on a profile with no lock file yet.
    if (args.watch_command == "remove" and (name := getattr(args, "name", ""))
            and name.strip() and name.isprintable()):
        if (not any(watch["name"] == name for watch in phconf.load()["watches"])
                and not _watch_recorded(name, jobs._load_registry(), jobs)):
            print(f"No watch named {name}.")
            return 0
    try:
        with jobs.registry_lock():   # read, change and save the watches, and apply them, as one run
            return _change_watch(args, jobs)
    except jobs.RegistryBusy as exc:
        print(f"Watch: {exc}", file=sys.stderr)
        return 1


def _change_watch(args, jobs) -> int:
    cfg = phconf.load()
    watches = cfg["watches"]
    name = args.name
    try:
        _validate_watch_name(name)
        existing = next((watch for watch in watches if watch["name"] == name), None)
        reg = jobs._load_registry()
        if args.watch_command == "remove" and existing is None and not _watch_recorded(name, reg, jobs):
            print(f"No watch named {name}.")
            return 0
        # A cleanup journal is not a current managed-job registration.
        installed = any(isinstance(jid := jobs._job_id(entry), str) and jid for entry in reg.values())
        if args.watch_command == "add":
            watch = {"name": name, "schedule": args.schedule, "check": args.check,
                     "when": args.when, "then": args.then, "urgent": args.urgent}
            if args.act is not None:
                watch["act"] = args.act
            slug = _validate_watch(watch, jobs)
            if existing is not None and existing != watch:
                raise ValueError(f"watch {name!r} already exists; remove it before changing it")
            if existing is None:
                if any(jobs.watch_id(w["name"]) == slug for w in watches):
                    raise ValueError("another watch name has the same slug; choose a distinct name")
                watches.append(watch)
        elif existing is not None:
            watches.remove(existing)
        if not installed:
            try:
                write_config(cfg)
            except OSError as exc:
                print(f"Watch: {exc}", file=sys.stderr)
                return 1
            print("Saved. Run `hermes proactive setup` to start the desk.")
            return 0
        jobs.preflight()       # a Hermes without the public cron API leaves config.json unchanged
        jobs.runtime_paths()   # a refused runtime destination leaves config.json unchanged
        check_authority(cfg)
    except (ValueError, jobs.IncompatibleHermes, jobs.UnsafeRuntimeDestination) as exc:
        print(f"Watch: {exc}", file=sys.stderr)
        return 2
    path = None

    def publish():
        nonlocal path
        path = write_config(cfg)

    try:
        rows = jobs.apply(cfg, publish=publish)
    except (OSError, RuntimeError) as exc:
        prefix = "Watch config saved, but cron reconciliation failed" if path else "Watch reconciliation failed"
        print(f"{prefix}: {exc}", file=sys.stderr)
        return 1
    removing = args.watch_command == "remove"
    target_deferred = any(row["deferred"] for row in rows if row["job"] == jobs.ph_jobs.job_name(f"watch:{name}"))
    action = ("revoked" if target_deferred else "removed") if removing else "installed"
    print(f"Watch {name!r}: {action}.")
    if removing:
        print(f"Jobs: {_removal_summary(rows)}.")
    return 0


def _removal_summary(rows) -> str:
    return _removal_counts(sum(row["removed"] for row in rows), sum(row["deferred"] for row in rows))


def _removal_counts(removed: int, deferred: int) -> str:
    return f"removed {removed}, deferred {deferred}" + (" (paused, history kept)" if deferred else "")


def handle(args) -> int:
    if __package__:
        from . import jobs
    else:
        import jobs

    cmd = getattr(args, "proactive_command", None)
    if cmd == "watch":
        return handle_watch(args, jobs)
    if cmd == "doctor":
        ph_doctor = phconf.sibling("ph_doctor")
        print(json.dumps(ph_doctor.report(getattr(args, "send_test", False)), indent=1, ensure_ascii=False))
        return 0
    if cmd == "questions":
        try:
            ph_doctor = phconf.sibling("ph_doctor")
            delivery = ph_doctor.report()["checks"]
        except Exception:
            delivery = {}
        print(json.dumps({"known": detect(), "delivery": delivery,
                          "questions": [{"key": p, "question": q, "kind": k} for p, q, _d, k in QUESTIONS]}, indent=1))
        return 0
    if cmd == "status":
        cfg = phconf.load()
        print(f"Config: {phconf.config_path()} ({'found' if phconf.config_path().exists() else 'not set up yet'})")
        print(f"Preset: {cfg.get('preset')}  Owner: {cfg['owner'].get('name')}  Timezone: {cfg.get('timezone')}")
        for problem in jobs.recurring_schedule_problems(cfg):
            print(f"  Problem: {problem}")
        for row in jobs.apply(cfg, dry_run=True):
            action = "installed" if row["action"] == "keep" else row["action"]
            print(f"  {row['job']}: {action}  {row['schedule']}")
        return 0
    if cmd == "remove":
        try:
            result = jobs.remove_all()
        except (OSError, RuntimeError) as exc:   # registry persistence, lock or a cron step failed
            print(f"Remove: {exc}", file=sys.stderr)
            return 1
        print(f"Jobs: {_removal_counts(len(result.removed), len(result.paused))}. "
              f"Config and private state kept in {phconf.data_dir()}.")
        if result.paused:
            print(f"uninstall incomplete: {len(result.paused)} jobs paused, run `hermes proactive remove` again later",
                  file=sys.stderr)
            return 1
        return 0
    if cmd != "setup":
        print(__doc__)
        return 0
    preset = args.preset
    if not preset:
        print("Proactive Hermes setup.\n  1. Juan's setup (proven defaults: briefs, promise tracker, drafts first, work recap)\n  2. My own (start from scratch)")
        preset = "juan" if input("Pick 1 or 2 [1] ").strip() in ("", "1") else "custom"
    cfg = base_config(preset)
    # Watches are user-defined, not preset defaults. Remember what setup previewed.
    preview_watches = phconf.load()["watches"]
    cfg["watches"] = preview_watches
    explicit_watches = False
    if args.answers:
        try:
            answers = json.loads(Path(args.answers).read_text())
            explicit_watches = "watches" in answers
            if explicit_watches:
                _validate_watches(answers["watches"], jobs)
            cfg = apply_answers(cfg, answers)
        except (OSError, ValueError, KeyError) as exc:
            print(f"Setup answers: {exc}", file=sys.stderr)
            return 2
    elif sys.stdin.isatty():
        cfg = interview(cfg)
    else:
        print("No terminal and no --answers file: run the setup skill in chat, or pass --answers.")
        return 2
    if args.dry_run:
        try:
            rows = jobs.apply(cfg, dry_run=True)
        except jobs.OneShotSchedule as exc:
            print(f"Setup: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(cfg, indent=1))
        for row in rows:
            if row["action"] not in ("keep", "skip"):
                print(f"  would {row['action']}: {row['job']}  {row['schedule']}  ({row['timezone']})")
        print(f"Watches fingerprint: {_watches_fingerprint(preview_watches)}")
        return 0
    try:
        jobs.preflight()       # the public cron API, before config.json is written: a refusal changes nothing
        jobs.runtime_paths()   # checked before config.json is written, so a refused install changes nothing
    except (jobs.IncompatibleHermes, jobs.UnsafeRuntimeDestination) as exc:
        print(f"Setup: {exc}", file=sys.stderr)
        return 1
    key_note = decisions_note(cfg)
    if key_note:
        print(key_note)
    path = None

    def publish():
        nonlocal path
        path = write_config(cfg)
        phconf.CFG = cfg

    try:
        with jobs.registry_lock():   # one setup, remove or watch change at a time: config.json and the jobs together
            current_watches = phconf.load()["watches"]
            expected = getattr(args, "expect_watches", None)
            if expected is not None and expected != _watches_fingerprint(current_watches):
                print("Setup: watches changed since preview; run setup --dry-run again before applying.", file=sys.stderr)
                return 1
            if not explicit_watches:
                cfg["watches"] = current_watches
            elif current_watches != preview_watches and current_watches != cfg["watches"]:
                print("Setup: watches changed during setup; review the current watches and retry.", file=sys.stderr)
                return 1
            rows = jobs.apply(cfg, publish=publish)
    except jobs.OneShotSchedule as exc:
        print(f"Setup: {exc}", file=sys.stderr)
        return 2
    except (jobs.IncompatibleHermes, jobs.UnsafeRuntimeDestination) as exc:
        print(f"Setup: {exc}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError) as exc:   # registry lock, persistence or a `hermes cron` step failed
        print(f"Setup: {exc}", file=sys.stderr)
        return 1
    print(f"Config: {path}")
    actions = [row["action"] for row in rows]
    for row in rows:
        if row["action"] not in ("keep", "skip"):
            print(f"  {row['action']}: {row['job']}  {row['schedule']}  ({row['timezone']})")
    checked = len(rows) - actions.count("skip")
    reapplied = sum(bool(row.get("reapplied")) for row in rows)
    print(f"Jobs: {checked} jobs checked, settings reapplied to {reapplied} in place "
          f"({actions.count('update')} detected changes); {actions.count('create')} created, "
          f"{actions.count('replace')} replaced, {_removal_summary(rows)}.")
    print("Done. Setup saved.")
    try:
        ph_doctor = phconf.sibling("ph_doctor")
        rep = ph_doctor.report()
        for name, row in rep["checks"].items():
            if not row["ok"] and name in ("gateway", "bot_chat", "mobile", "say_job"):
                print(f"  To do ({name}): {row['fix']}")
        if rep["ready"]:
            print("Check it now: `hermes proactive doctor --send-test` posts a test message to your Bot Chat and phone.")
    except Exception as exc:
        print(f"  (could not run the delivery check: {type(exc).__name__})")
    return 0


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Set up, inspect or remove Proactive Hermes.")
    setup_parser(parser)
    sys.exit(handle(parser.parse_args()))
