"""`curious-download`: interactive (or scripted) download of Curious answer data."""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Any

import httpx
import questionary
import typer
from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

from . import __version__
from .client import EXPORT_ROLES, ApiError, CuriousClient, MfaRequiredError, Participant
from .crypto import AppletDecryptor, AppletPasswordError
from .csvout import file_slug, write_csv
from .dictionary import INDEX_COLUMNS, build_dictionaries, fetch_history, write_dictionaries
from .export import DEFAULT_PAGE_SIZE, ExportFilters, build_export, download_answers, write_jsonl
from .journey import JOURNEY_COLUMNS, JOURNEY_FILE_NAME, journey_info
from .media import STATUS_DOWNLOADED, STATUS_FAILED, STATUS_FROM_ANSWER, download_media, write_manifest
from .report import REPORT_COLUMNS

console = Console(stderr=True)
SETTINGS_PATH = Path.home() / ".config" / "curious-download" / "settings.json"
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class UsageError(Exception):
    """A problem with the user's input; printed without a traceback."""


# -- small helpers ----------------------------------------------------------


def _load_settings() -> dict:
    try:
        return json.loads(SETTINGS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def _save_settings(**values: str) -> None:
    settings = _load_settings() | values
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(settings, indent=2))
    except OSError:
        pass


def _ask(question: questionary.Question) -> Any:
    """Ask, turning Ctrl-C into a clean exit."""
    return question.unsafe_ask()


def _parse_day(text: str, *, end_of_day: bool) -> datetime:
    """Parse YYYY-MM-DD (or YYYY-MM-DDTHH:MM[:SS]) in local time and convert to naive UTC."""
    text = text.strip()
    try:
        if "T" in text or " " in text:
            moment = datetime.fromisoformat(text)
        else:
            day = date.fromisoformat(text)
            moment = datetime.combine(day, time(23, 59, 59) if end_of_day else time(0, 0, 0))
    except ValueError as e:
        raise UsageError(f"Not a valid date: {text!r} (use YYYY-MM-DD)") from e
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(UTC).replace(tzinfo=None)


def _valid_day(text: str) -> bool | str:
    if not text.strip():
        return True
    try:
        _parse_day(text, end_of_day=False)
    except UsageError as e:
        return str(e)
    return True


# -- steps ------------------------------------------------------------------


def _login(client: CuriousClient, email: str, password: str | None, mfa_code: str | None, interactive: bool) -> None:
    attempts = 3 if interactive else 1
    for attempt in range(1, attempts + 1):
        if password is None:
            if not interactive:
                raise UsageError("No password given. Set CURIOUS_PASSWORD or run interactively.")
            password = _ask(questionary.password(f"Curious password for {email}:"))
        code_source: Any = mfa_code
        if code_source is None and interactive:
            code_source = lambda: _ask(questionary.text("Two-factor code (6 digits, or a recovery code):"))
        try:
            client.login(email, password, code_source)
            return
        except MfaRequiredError as e:
            raise UsageError(f"{e} Pass --mfa-code or run interactively.") from e
        except ApiError as e:
            if e.status_code in (400, 401) and attempt < attempts:
                console.print(f"[red]Login failed:[/red] {e.message}")
                password = None
                continue
            raise


def _choose_workspace(client: CuriousClient, workspace: str | None, interactive: bool) -> dict:
    workspaces = client.workspaces()
    if not workspaces:
        raise UsageError("Your account has no workspaces.")
    names = ", ".join(repr(w.get("workspaceName") or w["ownerId"]) for w in workspaces)
    if workspace:
        for candidate in workspaces:
            if candidate["ownerId"] == workspace or (candidate.get("workspaceName") or "").lower() == workspace.lower():
                return candidate
        raise UsageError(f"No workspace called {workspace!r}. Available: {names}")
    if len(workspaces) == 1:
        return workspaces[0]
    if not interactive:
        raise UsageError(f"You have several workspaces; pass --workspace (name or owner ID). Available: {names}")
    return _ask(
        questionary.select(
            "Workspace:",
            choices=[questionary.Choice(w.get("workspaceName") or w["ownerId"], w) for w in workspaces],
        )
    )


def _find_applet(client: CuriousClient, key: str, workspace: str | None) -> tuple[dict, str]:
    """Find an applet by ID or exact name. Returns (workspace applet row, workspace owner id)."""
    workspaces = [_choose_workspace(client, workspace, interactive=False)] if workspace else client.workspaces()
    for candidate in workspaces:
        for row in client.workspace_applets(candidate["ownerId"]):
            if row.get("type") == "folder":
                continue
            if row.get("id") == key or (row.get("displayName") or "").lower() == key.lower():
                return row, candidate["ownerId"]
    where = f"the workspace {workspace!r}" if workspace else "your workspaces"
    raise UsageError(f"No applet called {key!r} in {where}.")


def _resolve_applet(
    client: CuriousClient, applet: str | None, workspace: str | None, interactive: bool
) -> tuple[dict, str]:
    """Return (applet details, workspace owner id)."""
    if applet and _UUID.match(applet):
        details = client.applet(applet)
        owner_id = details.get("ownerId")
        if owner_id:
            return details, owner_id

    if applet:
        row, owner_id = _find_applet(client, applet, workspace)
        return client.applet(row["id"]), owner_id

    if not interactive:
        raise UsageError("No applet given. Pass --applet (ID or name).")

    chosen = _choose_workspace(client, workspace, interactive)
    rows = [row for row in client.workspace_applets(chosen["ownerId"]) if row.get("role") in EXPORT_ROLES]
    if not rows:
        raise UsageError("You don't have an owner, manager, or reviewer role on any applet in this workspace.")
    rows.sort(key=lambda row: (row.get("displayName") or "").lower())
    choice = _ask(
        questionary.select(
            "Applet:",
            choices=[questionary.Choice(f"{row.get('displayName')}  ({row.get('role')})", row) for row in rows],
            use_search_filter=len(rows) > 10,
            use_jk_keys=False,
        )
    )
    return client.applet(choice["id"]), chosen["ownerId"]


def _unlock_applet(details: dict, applet_password: str | None, interactive: bool) -> AppletDecryptor:
    encryption = details.get("encryption")
    if not encryption:
        raise UsageError("This applet has no encryption settings, so its answers cannot be decrypted.")
    attempts = 3 if interactive else 1
    for attempt in range(1, attempts + 1):
        if applet_password is None:
            if not interactive:
                raise UsageError("No applet password given. Set CURIOUS_APPLET_PASSWORD or run interactively.")
            applet_password = _ask(questionary.password(f"Applet password for {details.get('displayName')}:"))
        try:
            return AppletDecryptor.from_password(applet_password, encryption)
        except AppletPasswordError:
            if attempt == attempts:
                raise
            console.print("[red]That applet password is not correct.[/red]")
            applet_password = None
    raise AssertionError("unreachable")


def _choose_participants(available: list[Participant], wanted: list[str], ask: bool) -> list[Participant]:
    if wanted:
        by_key: dict[str, Participant] = {}
        for participant in available:
            by_key[participant.secret_id] = participant
            by_key[participant.subject_id] = participant
        lowered = {key.lower(): value for key, value in by_key.items()}
        chosen, missing = [], []
        for key in wanted:
            match = by_key.get(key) or lowered.get(key.lower())
            (chosen if match else missing).append(match or key)
        if missing:
            raise UsageError(f"Unknown participant(s): {', '.join(missing)}")
        return chosen
    if not ask or not available:
        return []
    mode = _ask(questionary.select("Participants:", choices=["All participants", "Choose participants…"]))
    if mode == "All participants":
        return []
    return _ask(
        questionary.checkbox(
            "Select participants (space to toggle, type to search, enter to confirm):",
            choices=[questionary.Choice(p.label, p) for p in available],
            validate=lambda picked: bool(picked) or "Select at least one participant.",
            use_search_filter=True,
            use_jk_keys=False,
        )
    )


def _choose_dates(from_text: str | None, to_text: str | None, ask: bool) -> tuple[datetime | None, datetime | None]:
    if from_text or to_text or not ask:
        start = _parse_day(from_text, end_of_day=False) if from_text else None
        end = _parse_day(to_text, end_of_day=True) if to_text else None
        if start and end and start > end:
            raise UsageError("--from is after --to.")
        return start, end
    mode = _ask(questionary.select("Date range:", choices=["All time", "Last 7 days", "Last 30 days", "Custom range…"]))
    today = datetime.now().astimezone().date()
    if mode == "All time":
        return None, None
    if mode in ("Last 7 days", "Last 30 days"):
        days = 7 if mode == "Last 7 days" else 30
        return (
            _parse_day((today - timedelta(days=days)).isoformat(), end_of_day=False),
            _parse_day(today.isoformat(), end_of_day=True),
        )
    start_text = _ask(questionary.text("From (YYYY-MM-DD, blank for no limit):", validate=_valid_day))
    end_text = _ask(questionary.text("To (YYYY-MM-DD, blank for no limit):", validate=_valid_day))
    return _choose_dates(start_text or None, end_text or None, ask=False) if (start_text or end_text) else (None, None)


def _choose_activities(details: dict, activities: list[str], flows: list[str], ask: bool) -> tuple[set, set, list]:
    """Return (activity ids, flow ids, labels)."""
    applet_activities = details.get("activities") or []
    applet_flows = details.get("activityFlows") or []

    def resolve(wanted: list[str], pool: list[dict], kind: str) -> list[dict]:
        found = []
        for key in wanted:
            match = next((e for e in pool if e.get("id") == key or (e.get("name") or "").lower() == key.lower()), None)
            if match is None:
                names = ", ".join(repr(e.get("name")) for e in pool) or "none"
                raise UsageError(f"Unknown {kind} {key!r}. Available: {names}")
            found.append(match)
        return found

    if activities or flows:
        picked_activities = resolve(activities, applet_activities, "activity")
        picked_flows = resolve(flows, applet_flows, "flow")
    elif ask and (len(applet_activities) + len(applet_flows)) > 1:
        mode = _ask(questionary.select("Activities:", choices=["All activities", "Choose activities…"]))
        if mode == "All activities":
            return set(), set(), []
        choices = [questionary.Choice(a.get("name"), ("activity", a)) for a in applet_activities]
        choices += [questionary.Choice(f"Flow: {f.get('name')}", ("flow", f)) for f in applet_flows]
        picked = _ask(
            questionary.checkbox(
                "Select activities (space to toggle, enter to confirm):",
                choices=choices,
                validate=lambda chosen: bool(chosen) or "Select at least one activity.",
            )
        )
        picked_activities = [entry for kind, entry in picked if kind == "activity"]
        picked_flows = [entry for kind, entry in picked if kind == "flow"]
    else:
        return set(), set(), []

    labels = [a.get("name") for a in picked_activities] + [f"Flow: {f.get('name')}" for f in picked_flows]
    return {a["id"] for a in picked_activities}, {f["id"] for f in picked_flows}, labels


def _progress(label: str) -> Progress:
    return Progress(TextColumn(label), BarColumn(), MofNCompleteColumn(), TimeElapsedColumn(), console=console)


def _equivalent_command(
    server: str,
    email: str,
    applet_id: str,
    participants,
    start,
    end,
    activity_labels,
    output,
    media: bool,
    journey: bool = False,
):
    parts = ["curious-download", "--server", server, "--email", email, "--applet", applet_id]
    for participant in participants:
        parts += ["--participant", participant.secret_id or participant.subject_id]
    if start:
        parts += ["--from", start.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%dT%H:%M:%S")]
    if end:
        parts += ["--to", end.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%dT%H:%M:%S")]
    for label in activity_labels:
        if label.startswith("Flow: "):
            parts += ["--flow", label.removeprefix("Flow: ")]
        else:
            parts += ["--activity", label]
    if media:
        parts.append("--media")
    if journey:
        parts.append("--journey")
    parts += ["--output", str(output)]
    return " ".join(shlex.quote(part) for part in parts)


def dictionary_command(
    server: str, email: str, rows: list[dict], whole_workspace: dict | None, output, current_only: bool = False
) -> str:
    """The data dictionary command that repeats a download without the questions."""
    parts = ["curious-download", "--dictionary", "--server", server, "--email", email]
    if whole_workspace:
        parts += ["--all-applets", "--workspace", whole_workspace["ownerId"]]
    else:
        for row in rows:
            parts += ["--applet", row["id"]]
    parts += ["--current-only" if current_only else "--all-versions", "--output", str(output)]
    return " ".join(shlex.quote(part) for part in parts)


# -- data dictionaries --------------------------------------------------------


def _choose_dictionary_applets(
    client: CuriousClient, applets: list[str], all_applets: bool, workspace: str | None, interactive: bool
) -> tuple[list[dict], str, dict | None]:
    """Return (workspace applet rows, a name for the output folder, the workspace if all its applets were chosen)."""
    if applets and all_applets:
        raise UsageError("Use either --applet or --all-applets, not both.")
    if applets:
        found = {}
        for key in applets:
            row, _ = _find_applet(client, key, workspace)
            found[row["id"]] = row
        rows = list(found.values())
        return rows, (rows[0].get("displayName") or rows[0]["id"]) if len(rows) == 1 else "applets", None
    if not all_applets and not interactive:
        raise UsageError("No applet given. Pass --applet (repeat for several) or --all-applets.")

    chosen = _choose_workspace(client, workspace, interactive)
    workspace_name = chosen.get("workspaceName") or chosen["ownerId"]
    rows = [row for row in client.workspace_applets(chosen["ownerId"]) if row.get("type") != "folder"]
    rows.sort(key=lambda row: (row.get("displayName") or "").lower())
    if not rows:
        raise UsageError(f"The workspace {workspace_name!r} has no applets.")
    if all_applets:
        return rows, workspace_name, chosen
    mode = _ask(questionary.select("Applets:", choices=["All applets in this workspace", "Choose applets…"]))
    if mode == "All applets in this workspace":
        return rows, workspace_name, chosen
    picked = _ask(
        questionary.checkbox(
            "Select applets (space to toggle, type to search, enter to confirm):",
            choices=[questionary.Choice(f"{row.get('displayName')}  ({row.get('role')})", row) for row in rows],
            validate=lambda selected: bool(selected) or "Select at least one applet.",
            use_search_filter=True,
            use_jk_keys=False,
        )
    )
    return picked, (picked[0].get("displayName") or picked[0]["id"]) if len(picked) == 1 else workspace_name, None


def _download_dictionaries(
    client: CuriousClient,
    server: str,
    email: str,
    applets: list[str],
    all_applets: bool,
    workspace: str | None,
    output: Path,
    interactive: bool,
    current_only: bool | None = None,
) -> None:
    """Write one data dictionary CSV per activity of each chosen applet, plus index.csv."""
    rows, scope, whole_workspace = _choose_dictionary_applets(client, applets, all_applets, workspace, interactive)
    if current_only is None:
        current_only = interactive and _ask(
            questionary.select(
                "Which versions?",
                choices=[
                    questionary.Choice("All saved versions (shows how each item changed over time)", False),
                    questionary.Choice("Only the current version (faster: one request per applet)", True),
                ],
            )
        )
    folder = output / f"data_dictionary_{file_slug(scope)}_{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}"
    folder.mkdir(parents=True, exist_ok=True)

    index_rows: list[dict] = []
    applet_info: list[dict] = []
    used_names: set[str] = set()
    with _progress("{task.description}") as progress:
        for row in rows:
            name = row.get("displayName") or row["id"]
            task = progress.add_task(escape(name), total=None)
            try:
                history = fetch_history(
                    client,
                    row["id"],
                    name,
                    on_progress=lambda done, total, task=task: progress.update(task, completed=done, total=total),
                    current_only=current_only,
                )
            except ApiError as e:
                note = "no access to this applet" if e.status_code == 403 else f"error: {e}"
                index_rows.append({"applet_id": row["id"], "applet_name": name, "note": note})
                applet_info.append({"id": row["id"], "name": name, "error": note})
                progress.remove_task(task)
                continue
            dictionaries = build_dictionaries(history)
            written = write_dictionaries(folder, history, dictionaries, used_names)
            index_rows += written or [{"applet_id": row["id"], "applet_name": name, "note": "no activities"}]
            applet_info.append(
                {
                    "id": row["id"],
                    "name": name,
                    "versions": len(history.versions),
                    "current_version": history.versions[-1] if history.versions else None,
                    "activities": len(dictionaries),
                }
            )
    write_csv(folder / "index.csv", index_rows, INDEX_COLUMNS)

    files = sum(1 for index_row in index_rows if index_row.get("file"))
    command = dictionary_command(server, email, rows, whole_workspace, output, current_only)
    info = {
        "tool": f"curious-download {__version__}",
        "created": datetime.now().astimezone().isoformat(timespec="seconds"),
        "command": command,
        "server": server,
        "kind": "data dictionary",
        "versions": "current" if current_only else "all",
        "workspace": (whole_workspace.get("workspaceName") or whole_workspace["ownerId"]) if whole_workspace else None,
        "applets": applet_info,
        "files": files,
    }
    (folder / "export_info.json").write_text(json.dumps(info, indent=2, ensure_ascii=False))

    failed = [applet for applet in applet_info if applet.get("error")]
    console.print(
        f"[green]Done.[/green] {files} data dictionaries from {len(rows) - len(failed)} applet(s) in [bold]{folder}[/bold]"
    )
    for applet in failed:
        console.print(f"[yellow]{escape(applet['name'])}: {escape(applet['error'])}[/yellow]")
    if interactive:
        console.print("\nTo repeat this download without the questions:")
        console.print(command, soft_wrap=True, highlight=False)


# -- command ----------------------------------------------------------------


def download(
    server: Annotated[
        str | None,
        typer.Option(envvar="CURIOUS_API_URL", help="Curious API address (the backend, not the admin site)."),
    ] = None,
    email: Annotated[str | None, typer.Option(envvar="CURIOUS_EMAIL", help="Your Curious login email.")] = None,
    applet: Annotated[
        list[str] | None,
        typer.Option("--applet", help="Applet ID or exact name. Repeat for several data dictionaries."),
    ] = None,
    dictionary: Annotated[
        bool,
        typer.Option(
            "--dictionary",
            help="Download data dictionaries: the items of every activity, for every saved version or the current one.",
        ),
    ] = False,
    all_applets: Annotated[
        bool, typer.Option("--all-applets", help="With --dictionary: every applet in the workspace.")
    ] = False,
    workspace: Annotated[str | None, typer.Option(help="Workspace name or owner ID.")] = None,
    current_only: Annotated[
        bool | None,
        typer.Option(
            "--current-only/--all-versions",
            help="With --dictionary: only the applet's current version, or every saved version (the default).",
        ),
    ] = None,
    convert_redcap: Annotated[
        Path | None,
        typer.Option("--convert-redcap", help="Convert a REDCap data dictionary (CSV) into Curious data dictionaries."),
    ] = None,
    decisions: Annotated[
        Path | None,
        typer.Option(help="With --convert-redcap: the answers of an earlier conversion (redcap_decisions.json)."),
    ] = None,
    upload: Annotated[
        Path | None,
        typer.Option("--upload", help="Upload a data dictionary (CSV file or folder) into an existing applet."),
    ] = None,
    remove_missing: Annotated[
        bool | None,
        typer.Option(
            "--remove-missing/--keep-missing",
            help="With --upload: remove an activity's items that the dictionary doesn't list (default: keep).",
        ),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="With --upload or --restore and --no-input: save without asking.")
    ] = False,
    restore: Annotated[
        Path | None,
        typer.Option("--restore", help="Put an applet back as it was before an upload (its applet_before.json)."),
    ] = None,
    participant: Annotated[
        list[str] | None, typer.Option("--participant", "-p", help="Participant secret ID (repeat for several).")
    ] = None,
    from_date: Annotated[str | None, typer.Option("--from", help="First day, YYYY-MM-DD in local time.")] = None,
    to_date: Annotated[str | None, typer.Option("--to", help="Last day, YYYY-MM-DD in local time.")] = None,
    activity: Annotated[
        list[str] | None, typer.Option("--activity", "-a", help="Activity name or ID (repeat for several).")
    ] = None,
    flow: Annotated[list[str] | None, typer.Option("--flow", help="Activity flow name or ID (repeat).")] = None,
    output: Annotated[Path, typer.Option("--output", "-o", help="Folder to write exports into.")] = Path(
        "curious_exports"
    ),
    page_size: Annotated[int, typer.Option(min=1, max=10000, help="Answers per API request.")] = DEFAULT_PAGE_SIZE,
    save_decrypted: Annotated[
        bool, typer.Option(help="Also save the decrypted answers as JSON lines (for debugging).")
    ] = False,
    subscale_null_when_skipped: Annotated[
        bool, typer.Option(help="Score skipped items as missing instead of 0 (admin feature flag).")
    ] = False,
    media: Annotated[
        bool | None,
        typer.Option(
            "--media/--no-media",
            help="Also download photos, video, audio, drawings (SVG and point CSVs), and Unity task files.",
        ),
    ] = None,
    journey: Annotated[
        bool | None,
        typer.Option(
            "--journey/--no-journey",
            help="Also write activity_user_journey.csv: each next, back, undo, skip, answer, and done action with its time.",
        ),
    ] = None,
    mfa_code: Annotated[str | None, typer.Option(help="Two-factor code, if your account uses MFA.")] = None,
    no_input: Annotated[bool, typer.Option(help="Never prompt; anything not given means 'all'.")] = False,
    version: Annotated[bool, typer.Option("--version", help="Show the version and exit.")] = False,
) -> None:
    """Download and decrypt Curious answers into an admin-compatible responses.csv,
    download data dictionaries of applets (--dictionary), convert REDCap data
    dictionaries (--convert-redcap), or upload a data dictionary into an applet (--upload).

    Run it without options for a step-by-step wizard. Every answer can also be
    given as an option, so the same download can be scripted and re-run.
    Passwords are never saved; for scripts use CURIOUS_PASSWORD and
    CURIOUS_APPLET_PASSWORD.
    """
    if version:
        console.print(f"curious-download {__version__}")
        raise typer.Exit()

    interactive = not no_input and sys.stdin.isatty()
    # Ask about filters only when the user didn't give any on the command line.
    ask_filters = interactive and not (participant or from_date or to_date or activity or flow)
    answer_options = [
        name
        for name, given in (
            ("--participant", participant),
            ("--from", from_date),
            ("--to", to_date),
            ("--activity", activity),
            ("--flow", flow),
            ("--media", media),
            ("--journey", journey),
            ("--save-decrypted", save_decrypted),
        )
        if given
    ]
    settings = _load_settings()

    try:
        modes = [
            (mode, flag)
            for mode, given, flag in (
                ("dictionary", dictionary, "--dictionary"),
                ("convert", convert_redcap, "--convert-redcap"),
                ("upload", upload, "--upload"),
                ("restore", restore, "--restore"),
            )
            if given
        ]
        if len(modes) > 1:
            raise UsageError(f"Use one of {', '.join(flag for _, flag in modes)} at a time.")
        mode = modes[0][0] if modes else "answers"
        if not modes and interactive and not answer_options and not all_applets:
            mode = _ask(
                questionary.select(
                    "What would you like to do?",
                    choices=[
                        questionary.Choice("Download answers (responses.csv)", "answers"),
                        questionary.Choice(
                            "Download data dictionaries (the items of each activity)",
                            "dictionary",
                        ),
                        questionary.Choice("Convert a REDCap data dictionary for Curious", "convert"),
                        questionary.Choice("Upload a data dictionary into an applet", "upload"),
                    ],
                )
            )
        flag = dict(modes).get(mode) or f"--{mode}"
        if mode != "answers" and answer_options:
            raise UsageError(f"{', '.join(answer_options)} only apply to answer downloads, not {flag}.")
        if mode != "dictionary" and all_applets:
            raise UsageError("--all-applets only applies to --dictionary.")
        if mode != "dictionary" and current_only is not None:
            raise UsageError("--current-only and --all-versions only apply to --dictionary.")
        if mode != "dictionary" and applet and len(applet) > 1:
            what = "Answers are downloaded from" if mode == "answers" else "Uploads go into"
            raise UsageError(f"{what} one applet at a time; pass a single --applet.")
        if decisions and mode != "convert":
            raise UsageError("--decisions only applies to --convert-redcap.")
        if (remove_missing is not None or yes) and mode not in ("upload", "restore", "convert"):
            raise UsageError("--yes and --remove-missing only apply to --upload and --restore.")

        if mode == "convert":
            from .upload_cli import run_convert

            folder = run_convert(convert_redcap, decisions, output, interactive)
            if not interactive or not _ask(
                questionary.confirm("Upload the converted dictionary into an applet now?", default=False)
            ):
                return
            mode, upload = "upload", folder

        # Read the files first, so problems with them show up before the login questions.
        if mode == "upload":
            from .upload_cli import load_upload

            upload, upload_rows = load_upload(upload, interactive)
        elif mode == "restore":
            from .upload_cli import load_backup

            backup = load_backup(restore)

        if not server:
            if not interactive:
                raise UsageError("No server given. Pass --server or set CURIOUS_API_URL.")
            server = _ask(
                questionary.text(
                    "Curious API address:",
                    default=settings.get("server", ""),
                    validate=lambda v: v.startswith(("http://", "https://")) or "Start with https://",
                )
            )
        if not email:
            if not interactive:
                raise UsageError("No email given. Pass --email or set CURIOUS_EMAIL.")
            email = _ask(questionary.text("Email:", default=settings.get("email", "")))

        with CuriousClient(server) as client:
            _login(client, email, os.environ.get("CURIOUS_PASSWORD"), mfa_code, interactive)
            _save_settings(server=server, email=email)
            console.print(f"[green]Logged in[/green] as {email}")

            if mode == "dictionary":
                _download_dictionaries(
                    client, server, email, applet or [], all_applets, workspace, output, interactive, current_only
                )
                return
            if mode in ("upload", "restore"):
                from .upload_cli import run_restore, run_upload

                if mode == "upload":
                    first = applet[0] if applet else None
                    run_upload(
                        client,
                        server,
                        email,
                        upload,
                        upload_rows,
                        first,
                        workspace,
                        output,
                        interactive,
                        yes,
                        remove_missing,
                    )
                else:
                    run_restore(client, backup, output, interactive, yes)
                return

            details, owner_id = _resolve_applet(client, applet[0] if applet else None, workspace, interactive)
            applet_name = details.get("displayName") or details["id"]
            decryptor = _unlock_applet(details, os.environ.get("CURIOUS_APPLET_PASSWORD"), interactive)
            console.print(f"[green]Applet unlocked:[/green] {applet_name}")

            participants = _choose_participants(
                client.participants(owner_id, details["id"]) if (participant or ask_filters) else [],
                participant or [],
                ask_filters,
            )
            start, end = _choose_dates(from_date, to_date, ask_filters)
            activity_ids, flow_ids, activity_labels = _choose_activities(
                details, activity or [], flow or [], ask_filters
            )
            filters = ExportFilters(
                target_subject_ids=[p.subject_id for p in participants],
                from_utc=start,
                to_utc=end,
                activity_ids=activity_ids,
                flow_ids=flow_ids,
            )
            if media is None:
                media = ask_filters and _ask(
                    questionary.confirm("Also download media files (photos, video, audio, drawings)?", default=False)
                )
            if journey is None:
                journey = ask_filters and _ask(
                    questionary.confirm(
                        "Also download the participant journey (activity_user_journey.csv)?", default=False
                    )
                )

            summary = Table(show_header=False, box=None)
            summary.add_row("Applet", applet_name)
            summary.add_row("Participants", ", ".join(p.label for p in participants) or "all")
            summary.add_row("From (UTC)", filters.api_from or "beginning")
            summary.add_row("To (UTC)", filters.api_to or "now")
            summary.add_row("Activities", ", ".join(activity_labels) or "all")
            summary.add_row("Media files", "yes" if media else "no")
            summary.add_row("Participant journey", "yes" if journey else "no")
            console.print(summary)
            if interactive and not _ask(questionary.confirm("Download now?", default=True)):
                raise typer.Exit(1)

            with _progress("Downloading answers") as progress:
                task = progress.add_task("download", total=None)
                answers, activity_defs = download_answers(
                    client,
                    details["id"],
                    filters,
                    page_size=page_size,
                    on_progress=lambda done, total: progress.update(task, completed=done, total=total),
                )

            result = build_export(
                answers,
                activity_defs,
                decryptor,
                filters,
                null_when_skipped=subscale_null_when_skipped,
                keep_decrypted=save_decrypted,
                include_media=bool(media),
                include_journey=bool(journey),
            )

            export_dir = output / f"{file_slug(applet_name)}_{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}"
            export_dir.mkdir(parents=True, exist_ok=True)
            write_csv(export_dir / "responses.csv", result.rows, REPORT_COLUMNS)
            if journey:
                write_csv(export_dir / JOURNEY_FILE_NAME, result.journey, JOURNEY_COLUMNS)
            if save_decrypted:
                write_jsonl(export_dir / "decrypted_answers.jsonl", result.decrypted)

            media_outcomes = []
            if media:
                if result.media:
                    with _progress("Downloading media") as progress:
                        task = progress.add_task("media", total=len(result.media))
                        media_outcomes = download_media(
                            client,
                            details["id"],
                            result.media,
                            export_dir,
                            on_progress=lambda done, total: progress.update(task, completed=done, total=total),
                        )
                write_manifest(export_dir / "media_files.csv", media_outcomes)

        media_counts = Counter(outcome.status for outcome in media_outcomes)
        command = _equivalent_command(
            server, email, details["id"], participants, start, end, activity_labels, output, bool(media), bool(journey)
        )
        info = {
            "tool": f"curious-download {__version__}",
            "created": datetime.now().astimezone().isoformat(timespec="seconds"),
            "command": command,
            "server": server,
            "applet": {"id": details["id"], "name": applet_name, "version": details.get("version")},
            "filters": {
                "participants": [p.secret_id for p in participants] or "all",
                "from_utc": filters.api_from,
                "to_utc": filters.api_to,
                "activities": activity_labels or "all",
            },
            "answers_downloaded": result.answers_downloaded,
            "answers_after_activity_filter": result.answers_kept,
            "rows_written": len(result.rows),
            "key_variant": decryptor.key_variant,
            "decryption_failures": [vars(f) for f in result.failures],
            "media": {
                "requested": bool(media),
                "files": len(media_outcomes),
                **{
                    status: media_counts.get(status, 0)
                    for status in (STATUS_DOWNLOADED, STATUS_FROM_ANSWER, STATUS_FAILED)
                },
            },
            "journey": journey_info(bool(journey), result.journey, result.journey_failures),
        }
        (export_dir / "export_info.json").write_text(json.dumps(info, indent=2, ensure_ascii=False))

        console.print(
            f"[green]Done.[/green] {result.answers_kept} submissions → {len(result.rows)} rows in "
            f"[bold]{export_dir / 'responses.csv'}[/bold]"
        )
        if result.failures:
            console.print(
                f"[yellow]{len(result.failures)} submission(s) could not be decrypted; see export_info.json.[/yellow]"
            )
        if media:
            saved = media_counts[STATUS_DOWNLOADED] + media_counts[STATUS_FROM_ANSWER]
            console.print(f"Media: {saved} of {len(media_outcomes)} files saved in [bold]{export_dir}[/bold]")
            if media_counts[STATUS_FAILED]:
                console.print(
                    f"[yellow]{media_counts[STATUS_FAILED]} media file(s) could not be downloaded; "
                    f"see media_files.csv.[/yellow]"
                )
        if journey:
            console.print(f"Participant journey: {len(result.journey)} actions in [bold]{JOURNEY_FILE_NAME}[/bold]")
            if result.journey_failures:
                console.print(
                    f"[yellow]The actions of {len(result.journey_failures)} submission(s) could not be decrypted; "
                    f"see export_info.json.[/yellow]"
                )
        if interactive:
            console.print("\nTo repeat this download without the questions:")
            console.print(
                command,
                soft_wrap=True,
                highlight=False,
            )
    except KeyboardInterrupt:
        console.print("\nCancelled.")
        raise typer.Exit(130) from None
    except (UsageError, AppletPasswordError) as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(2) from None
    except ApiError as e:
        console.print(f"[red]The Curious server refused the request:[/red] {e}")
        raise typer.Exit(1) from None
    except httpx.HTTPError as e:
        console.print(f"[red]Could not reach {server}:[/red] {e}")
        raise typer.Exit(1) from None


def main() -> None:
    typer.run(download)
