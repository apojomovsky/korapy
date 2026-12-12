"""`korapy hub`: the multi-host hub service and its operator verbs.

H1 ships two verbs: `add-host` mints a host id and its bearer token
(printed once), and `serve` runs the claim service. H4 adds
`remove-host`, `release` and `rotate-token`. H6 adds three operations
verbs: `export` writes the movable state as JSON (hosts, claims with
epochs, no token material), `import` loads it into a fresh hub, and
`backup` copies the database file. `heartbeat` renews this host's held
claims every `hub.heartbeat_s` (`--once` posts one beat), and
`install-timer` installs the user timer that posts that beat beside
the drive timer. Every verb except `heartbeat` and `install-timer`
acts on the hub database from `paths.hub_db_path`, never on a worker
host's state; `heartbeat` reads the worker's board store instead and
never touches the hub database. Exit codes follow the public table:
0 ok, 2 a held port, 3 the hub is unreachable, 4 a usage or
configuration error.
"""

import argparse
import errno
import json
import os
import signal
import sys
import time

OK, RACE, DOWN, USAGE = 0, 2, 3, 4

#: The user timer that posts one heartbeat beat per gap, and the
#: service it starts. One fact, one place: the install step writes
#: these exact file names, and the timer pairs with the service by
#: the shared basename, exactly like the drive units.
HEARTBEAT_TIMER_NAME = "korapy-hub-heartbeat.timer"
HEARTBEAT_SERVICE_NAME = "korapy-hub-heartbeat.service"


def heartbeat_service_text(korapy_bin=None) -> str:
    """The shipped heartbeat service unit: one `--once` beat, then exit. Pure.

    `korapy_bin` is the binary the unit starts; None resolves the
    shipped `make install` location from the drive units, so the one
    binary fact stays in one place. The service posts exactly one
    beat: the timer refires it every `hub.heartbeat_s`, so a hung
    beat never blocks the next one and no daemon needs
    supervising. The long-lived `korapy hub heartbeat` daemon stays
    for foreground runs only; the operated path is this unit. The
    unit carries the unit binary's directory on PATH through the
    shared `drivestate.unit_path_line`, like the drive unit, so a
    later bare-binary spawn keeps working under the user manager's
    thin PATH.
    """
    if korapy_bin is None:
        from korapy import drive

        korapy_bin = drive.TIMER_KORAPY_BIN
    from korapy import drivestate

    return (
        "[Unit]\n"
        "Description=post one hub heartbeat beat (one shot, then exit)\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={korapy_bin} hub heartbeat --once\n"
        f"{drivestate.unit_path_line(korapy_bin)}"
    )


def heartbeat_timer_text(beat_s) -> str:
    """The shipped heartbeat timer unit: one beat per `hub.heartbeat_s`. Pure.

    `beat_s` is the `OnUnitInactiveSec=` gap in seconds, baked from
    the `hub.heartbeat_s` setting at install time, so a changed gap
    needs a reinstall, exactly like `drive.period`. A non-positive
    gap raises `drive.TimerError` (exit 4) before anything is
    written: the seam fails closed no matter which caller passes it.
    There is no catch-up: a beat that outlasts the gap delays the
    next one instead of stacking behind it.
    """
    from korapy import drive

    if isinstance(beat_s, bool) or not isinstance(beat_s, int) or beat_s <= 0:
        raise drive.TimerError(f"hub.heartbeat_s {beat_s!r} must be a positive number of seconds")
    return (
        "[Unit]\n"
        "Description=post a hub heartbeat beat every hub.heartbeat_s\n"
        "\n"
        "[Timer]\n"
        f"OnUnitInactiveSec={beat_s}s\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def heartbeat_unit_paths(env=None) -> tuple:
    """(service path, timer path) the heartbeat install step writes. Pure.

    The directory is the drive timer's systemd user dir: one
    resolver for the dir, different file names for the units.
    """
    from korapy import drive

    directory = drive.timer_dir(env)
    return (
        os.path.join(directory, HEARTBEAT_SERVICE_NAME),
        os.path.join(directory, HEARTBEAT_TIMER_NAME),
    )


def _heartbeat_systemctl(args, run):
    """Run one `systemctl --user` step of the heartbeat install: raise on failure.

    A dead bus or a missing binary raises `units.Unreachable` (exit
    3); any other failure raises `drive.TimerError` (exit 4) naming
    the step. The heartbeat install owns this seam, exactly like the
    drive install owns its own: no module but `drive` itself reaches
    a private `drive._` name.
    """
    from korapy import drive, units

    import subprocess

    argv = ["systemctl", "--user", *args]
    try:
        proc = run(argv, timeout=drive.TIMER_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as err:
        raise units.Unreachable(f"cannot run {' '.join(argv)}: {err}") from err
    if proc.returncode == 127:
        detail = (proc.stderr or "").strip() or "systemctl not found (exit 127)"
        raise units.Unreachable(f"cannot run {' '.join(argv)}: {detail}")
    if proc.returncode != 0:
        tail = ((proc.stderr or "").strip().splitlines() or ["failed"])[-1]
        if "failed to connect to bus" in tail.lower() or "no medium found" in tail.lower():
            raise units.Unreachable(f"cannot run {' '.join(argv)}: {tail}")
        raise drive.TimerError(f"cannot run {' '.join(argv)}: {tail}")


def install_heartbeat_timer(*, env=None, run=None, korapy_bin=None, beat_s) -> tuple:
    """Install and enable the heartbeat timer: the one explicit operator step.

    Writes the service and timer units, reloads the manager, then
    `enable --now` the timer. Returns the (service, timer) paths.
    Only this function writes or enables heartbeat units: beats never
    call it, and the CLI reaches it only through
    `korapy hub install-timer`. The gap is the `hub.heartbeat_s`
    value the caller resolved; a reinstall picks up a changed gap,
    overwriting hand edits, exactly like the drive timer. A refused
    gap writes nothing. A dead bus or a missing binary raises
    `units.Unreachable` (exit 3); any other failure raises
    `drive.TimerError` (exit 4) naming the step. The unit dir is
    created through `paths.ensure_dir`, so it stays owner-only
    whatever the umask is.
    """
    from korapy import drive, paths, units

    if run is None:
        run = units.default_run
    if korapy_bin is None:
        korapy_bin = drive.TIMER_KORAPY_BIN
    text = heartbeat_timer_text(beat_s)
    directory = drive.timer_dir(env)
    try:
        paths.ensure_dir(directory)
    except OSError as err:
        raise drive.TimerError(f"cannot create {directory}: {err}") from None
    service_path, timer_path = heartbeat_unit_paths(env)
    try:
        paths.atomic_write_text(service_path, heartbeat_service_text(korapy_bin))
        paths.atomic_write_text(timer_path, text)
    except OSError as err:
        raise drive.TimerError(f"cannot write the heartbeat timer units: {err}") from None
    _heartbeat_systemctl(["daemon-reload"], run)
    _heartbeat_systemctl(["enable", "--now", HEARTBEAT_TIMER_NAME], run)
    return service_path, timer_path


def cmd_install_heartbeat_timer(args: argparse.Namespace) -> int:
    """Install and enable the heartbeat timer: the explicit operator step.

    The only path that writes or enables heartbeat units. Beats never
    reach it: the `hub` verb calls it only for `install-timer`. The
    gap comes from the `hub.heartbeat_s` setting, resolved here: a
    reinstall picks up a changed gap. Single-host mode (no `hub.url`)
    or a missing host id refuses with exit 4 before anything is
    written: a timer whose every beat would fail closed is never
    installed.
    """
    from korapy import drive, settings, units

    _ = args
    try:
        resolved = settings.load()
    except settings.SettingsError as problem:
        _err(str(problem))
        return USAGE
    if not str(resolved["hub.url"] or "").strip():
        _err("hub.url is empty: heartbeat needs a hub, register this host first")
        return USAGE
    if not str(resolved["hub.host_id"] or "").strip():
        _err("hub.host_id is empty: heartbeat needs an id, register this host first")
        return USAGE
    beat_s = resolved["hub.heartbeat_s"]
    if isinstance(beat_s, bool) or not isinstance(beat_s, int) or beat_s <= 0:
        _err(f"hub.heartbeat_s {beat_s!r} must be a positive number of seconds")
        return USAGE
    try:
        service_path, timer_path = install_heartbeat_timer(beat_s=beat_s)
    except units.Unreachable as problem:
        _err(str(problem))
        return DOWN
    except drive.TimerError as problem:
        _err(str(problem))
        return USAGE
    sys.stdout.write(
        f"installed {service_path}\ninstalled {timer_path}\nenabled {HEARTBEAT_TIMER_NAME}\n"
    )
    return OK


def _err(text: str) -> None:
    print(f"korapy: {text}", file=sys.stderr)


def cmd_add_host(args: argparse.Namespace) -> int:
    from korapy import hub, paths

    try:
        db_path = paths.hub_db_path()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    try:
        store = hub.open_db(db_path)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    try:
        token = hub.add_host(store, args.id)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    finally:
        store.close()
    print(token)
    return OK


def cmd_serve(args: argparse.Namespace) -> int:
    from korapy import hub, paths, settings

    if args.port < 0 or args.port > 65535:
        _err(f"--port {args.port!r} must be 0-65535")
        return USAGE
    try:
        db_path = paths.hub_db_path()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    try:
        resolved = settings.load()
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    lease_ttl_s = resolved["hub.lease_ttl_s"]
    if lease_ttl_s <= 0:
        _err(f"hub.lease_ttl_s {lease_ttl_s!r} must be positive")
        return USAGE
    stale_after_s = resolved["hub.stale_after_s"]
    if stale_after_s <= 0:
        _err(f"hub.stale_after_s {stale_after_s!r} must be positive")
        return USAGE
    try:
        server = hub.make_server(
            args.bind, args.port, db_path, lease_ttl_s=lease_ttl_s, stale_after_s=stale_after_s
        )
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    except OSError as err:
        if err.errno == errno.EADDRINUSE:
            _err(f"hub bind {args.bind}:{args.port} is already in use")
            return RACE
        _err(f"cannot bind hub to {args.bind}:{args.port}: {err.strerror or err}")
        return USAGE
    warning = hub.bind_warning(args.bind)
    if warning is not None:
        print(f"korapy: {warning}", file=sys.stderr)
    host, port = server.server_address[:2]
    print(f"listening on {host}:{port}")

    def _stop(signum: int, frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return OK


def _open_store():
    from korapy import hub, paths

    try:
        db_path = paths.hub_db_path()
    except paths.PathError as err:
        return None, str(err)
    try:
        return hub.open_db(db_path), ""
    except hub.HubError as err:
        return None, str(err)


def cmd_remove_host(args: argparse.Namespace) -> int:
    from korapy import hub

    store, err = _open_store()
    if store is None:
        _err(err)
        return USAGE
    try:
        epoch = hub.remove_host(store, args.id, now=time.time())
    except hub.HubError as exc:
        _err(str(exc))
        return USAGE
    finally:
        store.close()
    print(f"removed {args.id} (membership epoch {epoch})")
    return OK


def cmd_release(args: argparse.Namespace) -> int:
    from korapy import hub

    store, err = _open_store()
    if store is None:
        _err(err)
        return USAGE
    try:
        epoch = hub.release_claim(
            store, args.repo, args.number, now=time.time(), reason=args.reason
        )
    except hub.HubError as exc:
        _err(str(exc))
        return USAGE
    finally:
        store.close()
    print(f"released {args.repo}#{args.number} (epoch {epoch} kept for the next mint)")
    return OK


def cmd_rotate_token(args: argparse.Namespace) -> int:
    from korapy import hub

    store, err = _open_store()
    if store is None:
        _err(err)
        return USAGE
    try:
        token = hub.rotate_token(store, args.id)
    except hub.HubError as exc:
        _err(str(exc))
        return USAGE
    finally:
        store.close()
    print(token)
    return OK


def cmd_export(args: argparse.Namespace) -> int:
    from korapy import hub, paths

    try:
        db_path = paths.hub_db_path()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    try:
        store = hub.open_db(db_path)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    try:
        document = hub.export_hub(store)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    finally:
        store.close()
    raw = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if not args.file:
        sys.stdout.write(raw)
        return OK
    try:
        with open(args.file, "w", encoding="utf-8") as handle:
            handle.write(raw)
    except OSError as err:
        _err(f"cannot write export {args.file}: {err}")
        return USAGE
    return OK


def cmd_import(args: argparse.Namespace) -> int:
    from korapy import hub, paths

    try:
        with open(args.file, encoding="utf-8") as handle:
            raw = handle.read()
    except OSError as err:
        _err(f"cannot read import {args.file}: {err}")
        return USAGE
    try:
        document = json.loads(raw)
    except ValueError as err:
        _err(f"cannot parse import {args.file}: {err}")
        return USAGE
    try:
        db_path = paths.hub_db_path()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    try:
        store = hub.open_db(db_path)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    try:
        claims, host_ids = hub.import_hub(store, document)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    finally:
        store.close()
    print(f"loaded {claims} claims; re-add {len(host_ids)} hosts with their minted tokens:")
    for host_id in host_ids:
        print(f"  korapy hub add-host --id {host_id}")
    return OK


def cmd_backup(args: argparse.Namespace) -> int:
    from korapy import hub, paths

    try:
        db_path = paths.hub_db_path()
    except paths.PathError as err:
        _err(str(err))
        return USAGE
    try:
        dest = hub.backup_hub(db_path, args.to)
    except hub.HubError as err:
        _err(str(err))
        return USAGE
    print(dest)
    return OK


def _beat_once(mode, store, stop_unit) -> int:
    from korapy import drive

    try:
        mode.heartbeat(
            store,
            stop_unit=stop_unit,
            out=sys.stdout,
            err=sys.stderr,
            now=time.time(),
        )
    except drive.HubGone as gone:
        print(f"korapy hub heartbeat: hub unreachable, keeping held work ({gone})")
        return DOWN
    except drive.HubConfigError as problem:
        _err(str(problem))
        return USAGE
    return OK


def cmd_heartbeat(args: argparse.Namespace) -> int:
    from korapy import board, drive, drivehub, paths, projects, settings
    from korapy import syncli

    try:
        resolved = settings.load()
    except settings.SettingsError as err:
        _err(str(err))
        return USAGE
    if not str(resolved["hub.url"] or "").strip():
        _err("hub.url is empty: heartbeat needs a hub, register this host first")
        return USAGE
    if not str(resolved["hub.host_id"] or "").strip():
        _err("hub.host_id is empty: heartbeat needs an id, register this host first")
        return USAGE
    beat_s = resolved["hub.heartbeat_s"]
    if isinstance(beat_s, bool) or not isinstance(beat_s, int) or beat_s <= 0:
        _err(f"hub.heartbeat_s {beat_s!r} must be a positive number of seconds")
        return USAGE
    try:
        store = board.open_store()
    except board.StoreError as err:
        _err(str(err))
        return USAGE
    with store:
        try:
            mode = drivehub.hub_mode_for(resolved, token_path=paths.hub_token_path())
        except (drive.HubConfigError, paths.PathError) as problem:
            _err(str(problem))
            return USAGE
        try:
            registered = projects.load_all()
        except projects.ProjectsError as problem:
            _err(str(problem))
            return USAGE
        try:
            entries: dict = {}
            for project in registered:
                try:
                    names = settings.repo_names(project.root)
                except settings.SettingsError as err:
                    _err(str(err))
                    return USAGE
                operators, problem = syncli.repo_operators(project.root, names, syncli.git)
                if problem is not None:
                    _err(str(problem))
                    return USAGE
                entries[project.root] = operators
            repo_map = drive.production_repo_maps(registered, resolved=entries)
        except settings.SettingsError as problem:
            _err(str(problem))
            return USAGE
        stop_unit = drive.production_stopper(registered, mapping=repo_map)
        if args.once:
            try:
                return _beat_once(mode, store, stop_unit)
            except KeyboardInterrupt:
                return OK

        # The daemon loop contract: refused configuration exits 4 at
        # once (before the first beat above, or instead of the next
        # one), never retried and never slept on. A down hub instead
        # retries every beat: the daemon prints one line and sleeps
        # `hub.heartbeat_s`, so renewals resume on their own when the
        # hub is back, inside the lease. Ctrl-C and SIGTERM both stop
        # the daemon with exit 0.
        def _stop(signum, frame) -> None:
            raise SystemExit(0)

        previous = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _stop)
        try:
            while True:
                try:
                    result = _beat_once(mode, store, stop_unit)
                except KeyboardInterrupt:
                    return OK
                if result == USAGE:
                    return USAGE
                try:
                    time.sleep(beat_s)
                except KeyboardInterrupt:
                    return OK
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)


def cmd_hub(args: argparse.Namespace) -> int:
    if args.hub_verb == "add-host":
        return cmd_add_host(args)
    if args.hub_verb == "serve":
        return cmd_serve(args)
    if args.hub_verb == "heartbeat":
        return cmd_heartbeat(args)
    if args.hub_verb == "install-timer":
        return cmd_install_heartbeat_timer(args)
    if args.hub_verb == "remove-host":
        return cmd_remove_host(args)
    if args.hub_verb == "release":
        return cmd_release(args)
    if args.hub_verb == "rotate-token":
        return cmd_rotate_token(args)
    if args.hub_verb == "export":
        return cmd_export(args)
    if args.hub_verb == "import":
        return cmd_import(args)
    if args.hub_verb == "backup":
        return cmd_backup(args)
    _err(f"unknown hub verb {args.hub_verb!r}")
    return USAGE


def add_parser(sub) -> None:
    """Register `hub` and its verbs on the top-level subparsers."""
    hub_cmd = sub.add_parser(
        "hub", help="the multi-host hub: the claim service and its operator verbs"
    )
    verbs = hub_cmd.add_subparsers(dest="hub_verb", required=True)
    p = verbs.add_parser(
        "add-host", help="mint a host id and its bearer token (prints the token once)"
    )
    p.add_argument("--id", required=True, help="stable operator-assigned host id")
    p = verbs.add_parser(
        "remove-host", help="drop a host: bump the membership epoch and release its claims"
    )
    p.add_argument("--id", required=True, help="stable operator-assigned host id")
    p = verbs.add_parser("release", help="force-release one ticket's claim (operator override)")
    p.add_argument("repo", help="repository holding the ticket")
    p.add_argument("number", type=int, help="ticket number")
    p.add_argument("--reason", default="", help="why the claim is released (logged)")
    p = verbs.add_parser("rotate-token", help="revoke one host's token and mint its replacement")
    p.add_argument("--id", required=True, help="stable operator-assigned host id")
    p = verbs.add_parser(
        "heartbeat",
        help="renew this host's held hub claims every hub.heartbeat_s (one beat with --once)",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="post one heartbeat beat and exit",
    )
    p = verbs.add_parser(
        "install-timer",
        help="install the heartbeat timer: post `hub heartbeat --once` every hub.heartbeat_s",
    )
    p = verbs.add_parser("serve", help="run the hub claim service")
    p.add_argument("--bind", default="127.0.0.1", help="address to bind (default 127.0.0.1)")
    p.add_argument(
        "--port", type=int, default=0, help="port to bind (default 0, an ephemeral port)"
    )
    p = verbs.add_parser(
        "export",
        help="write the hub's movable state as JSON (hosts, claims with epochs, no secrets)",
    )
    p.add_argument("--file", default="", help="write to PATH instead of stdout")
    p = verbs.add_parser("import", help="load an export into a fresh hub, keeping epochs")
    p.add_argument("--file", required=True, help="the JSON file `hub export` wrote")
    p = verbs.add_parser("backup", help="copy the hub database to PATH (never clobbers)")
    p.add_argument("--to", required=True, help="destination path for the copy")
    hub_cmd.set_defaults(func=cmd_hub)
