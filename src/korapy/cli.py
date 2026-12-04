"""The `korapy` command."""

import argparse
import os
import sys
from collections.abc import Sequence

from korapy import (
    accounts,
    agentcli,
    answercli,
    boardcli,
    coordcli,
    decisioncli,
    deps,
    diskcli,
    doctor,
    drivehub,
    freezecli,
    gccli,
    githubcli,
    heavycli,
    hubcli,
    init,
    lanecli,
    launch,
    launchcli,
    leakcli,
    mergecli,
    mirrorcli,
    new,
    paths,
    pausecli,
    profilecli,
    projects,
    promptscli,
    quotacli,
    registry,
    repocli,
    reviewcli,
    serve,
    settings,
    snapshot,
    syncli,
    takeoffcli,
    ticketlint,
    units,
    verbs,
    why,
)
from korapy.github import ghcli

# Exit codes are a public interface (AGENTS.md).
OK, NO, RACE, UNREACHABLE, USAGE, NO_SLOT = 0, 1, 2, 3, 4, 75


def cmd_deps(args: argparse.Namespace) -> int:
    text, ok = deps.report(deps.check_all(deps.load()))
    sys.stdout.write(text)
    problems = accounts.check()
    problems.extend(projects.check())
    for problem in problems:
        print(f"korapy: {problem}", file=sys.stderr)
    if problems:
        return USAGE
    return OK if ok else NO


def cmd_config(args: argparse.Namespace) -> int:
    if args.root and not os.path.isfile(os.path.join(args.root, settings.PROJECT_FILE)):
        print(f"korapy: no {settings.PROJECT_FILE} in --root {args.root}", file=sys.stderr)
        return USAGE
    root = args.root or settings.find_root(os.getcwd())
    if args.repo and not root:
        print("korapy: --repo needs an ops root (korapy.toml)", file=sys.stderr)
        return USAGE
    try:
        resolved = settings.load(root=root, repo=args.repo)
    except settings.SettingsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        return USAGE
    sys.stdout.write(settings.render(resolved, origin=args.origin))
    return OK


PATHS = {
    "state": paths.state_dir,
    "config": paths.config_dir,
    "cache": paths.cache_dir,
    "sessions": paths.sessions_dir,
}


def cmd_paths(args: argparse.Namespace) -> int:
    names = [args.name] if args.name else list(PATHS)
    resolved = {name: PATHS[name]() for name in names}
    if args.mkdir:
        for path in resolved.values():
            try:
                paths.ensure_dir(path)
            except OSError as err:
                print(f"korapy: cannot create {path}: {err.strerror}", file=sys.stderr)
                return USAGE
    if args.name:
        print(resolved[args.name])
    else:
        for name, path in resolved.items():
            print(f"{name} = {path}")
    return OK


def _projects_live_counts(registered):
    """`{name: live}` per registered project, from the host registry settings."""
    if not registered:
        return {}
    try:
        return launch.project_live_counts(registered, units.list_units, registry.config())
    except units.UnitsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        raise
    except settings.SettingsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        raise


def cmd_projects(args: argparse.Namespace) -> int:
    import json

    if getattr(args, "projects_verb", None) == "share":
        return cmd_projects_share(
            list(getattr(args, "assignments", None) or []), json_flag=args.json
        )
    try:
        registered = projects.load_all()
    except projects.ProjectsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        return USAGE
    try:
        counts = _projects_live_counts(registered)
    except (units.UnitsError, settings.SettingsError) as err:
        return getattr(err, "exit_code", USAGE)
    rows = [
        {
            "name": project.name,
            "unit_prefix": project.unit_prefix,
            "root": project.root,
            "floor": project.floor,
            "ceiling": project.ceiling,
            "live": counts.get(project.name, 0),
        }
        for project in registered
    ]
    if args.json:
        print(json.dumps({"projects": rows}, indent=2, sort_keys=True))
        return OK
    for row in rows:
        ceiling = "none" if row["ceiling"] is None else row["ceiling"]
        print(
            f"{row['name']} prefix={row['unit_prefix']} root={row['root']} "
            f"floor={row['floor']} ceiling={ceiling} live={row['live']}"
        )
    return OK


def cmd_projects_share(items: list, json_flag: bool = False) -> int:
    """Show or set the fleet shares between projects (percentages of weight)."""
    import json

    try:
        registered = projects.load_all()
    except projects.ProjectsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        return USAGE
    if items:
        changes = {}
        for item in items:
            name, sep, text = item.partition("=")
            if not sep or not name or not text:
                print(
                    f"korapy projects: {item!r} is not NAME=VALUE",
                    file=sys.stderr,
                )
                return USAGE
            if name in changes:
                print(
                    f"korapy projects: {name!r} is named twice",
                    file=sys.stderr,
                )
                return USAGE
            try:
                changes[name] = projects.parse_share(text, f"korapy projects share {item}")
            except projects.ProjectsError as err:
                print(f"korapy: {err}", file=sys.stderr)
                return USAGE
        try:
            changed = projects.set_weights(changes)
        except projects.ProjectsError as err:
            print(f"korapy: {err}", file=sys.stderr)
            return USAGE
        except settings.SettingsError as err:
            print(f"korapy: {err}", file=sys.stderr)
            return USAGE
        if json_flag:
            try:
                rows = _share_rows_with_live(projects.load_all())
            except (units.UnitsError, settings.SettingsError) as err:
                return getattr(err, "exit_code", USAGE)
            print(json.dumps({"changed": changed, "shares": rows}, indent=2, sort_keys=True))
            return OK
        for row in changed:
            print(
                f"{row['name']}: "
                f"{projects.format_share(row['old'])} -> {projects.format_share(row['new'])}"
            )
        return OK
    try:
        rows = _share_rows_with_live(registered)
    except (units.UnitsError, settings.SettingsError) as err:
        return getattr(err, "exit_code", USAGE)
    if json_flag:
        print(json.dumps({"shares": rows}, indent=2, sort_keys=True))
        return OK
    for row in rows:
        ceiling = "none" if row["ceiling"] is None else row["ceiling"]
        print(
            f"{row['name']} configured={projects.format_share(row['configured'])} "
            f"effective={projects.format_share(row['effective'])} "
            f"live={row['live']} ceiling={ceiling}"
        )
    return OK


def _share_rows_with_live(registered):
    """Share rows with live counts; failures print once and keep their exit code."""
    counts = _projects_live_counts(registered)
    try:
        total = projects.total_cap()
    except settings.SettingsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        raise
    return [
        {**row, "live": counts.get(row["name"], 0)}
        for row in projects.share_rows(registered, total_cap=total)
    ]


def cmd_prose(args: argparse.Namespace) -> int:
    from korapy import diffscope, prose

    cwd = os.getcwd()
    base = diffscope.default_base(args.base)
    try:
        if args.verify:
            found = prose.verify(base, cwd=cwd)
            print(prose.render_violations(found))
            return NO if found else OK
        blocks = prose.extract(base, cwd=cwd)
    except diffscope.DiffError as exc:
        print(f"korapy prose: {exc}", file=sys.stderr)
        return USAGE
    print(prose.render_blocks(blocks))
    return OK


def cmd_push(args: argparse.Namespace) -> int:
    from korapy import push, pushenv, worktrees

    try:
        extra = pushenv.launch_env(os.getcwd(), git=worktrees.git)
    except pushenv.PushRefused as err:
        print(f"korapy push: {err}", file=sys.stderr)
        return USAGE
    return push.verified_push(
        os.getcwd(), remote=args.remote, branch=args.branch, env=extra or None
    )


def cmd_budget(args: argparse.Namespace) -> int:
    from korapy import budget

    from korapy import diffscope

    try:
        root, repo = budget.resolve_root_repo(args.root, args.repo)
        cfg = budget.load_numbers(root=root, repo=repo)
        text = budget.dispatch_block(diffscope.default_base(args.base), cfg=cfg)
    except settings.SettingsError as err:
        print(f"korapy: {err}", file=sys.stderr)
        return USAGE
    print(text)
    return OK


class _VersionAction(argparse.Action):
    """Print the version and build commit, then exit 0.

    A custom action (not `action="version"`) so the line is composed only
    when asked: building it reads the install metadata and shells out to
    git, which no other invocation should pay for.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        from korapy import version

        print(version.describe())
        raise SystemExit(0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="korapy", description=__doc__)
    parser.add_argument(
        "--version",
        action=_VersionAction,
        nargs=0,
        help="print the version and the commit it was built from",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser(
        "deps",
        help="check the host programs korapy needs; print how to install what is missing",
    )
    p.set_defaults(func=cmd_deps)
    config = sub.add_parser("config", help="resolved settings")
    config_verbs = config.add_subparsers(dest="config_verb", required=True)
    p = config_verbs.add_parser("show", help="every setting with its resolved value")
    p.add_argument("--origin", action="store_true", help="name the layer each value came from")
    p.add_argument("--repo", default=None, help="resolve for this [[repo]] entry")
    p.add_argument(
        "--root", default=None, help="the ops root (default: nearest korapy.toml upward)"
    )
    p.set_defaults(func=cmd_config)
    p = sub.add_parser("paths", help="the directories korapy keeps on this host")
    p.add_argument("name", nargs="?", choices=list(PATHS), help="print only this one")
    p.add_argument("--mkdir", action="store_true", help="create the directories first")
    p.set_defaults(func=cmd_paths)
    p = sub.add_parser(
        "projects",
        help="the registered projects and their live agents (counted with the host registry settings)",
    )
    p.add_argument("--json", action="store_true", help="print the stable document")
    project_verbs = p.add_subparsers(dest="projects_verb", required=False)
    share = project_verbs.add_parser(
        "share",
        help="show or set the fleet shares between projects (weight percentages)",
    )
    share.add_argument("--json", action="store_true", help="print the stable document")
    share.add_argument(
        "assignments",
        nargs="*",
        help="NAME=VALUE ...: set the shares (percentages, normalised to 100)",
    )
    p.set_defaults(func=cmd_projects)
    from korapy import budget
    from korapy.diffscope import BASE_HELP

    base_help = f"base ref to diff against ({BASE_HELP})"
    p = sub.add_parser("prose", help="list and verify added comment blocks")
    p.add_argument(
        "--verify",
        action="store_true",
        help="exit 1 with the fix list when blocks are violating the prose rules",
    )
    p.add_argument("--base", default=None, help=base_help)
    p.set_defaults(func=cmd_prose)
    p = sub.add_parser("push", help="push the branch, verify the remote ref, retry once")
    p.add_argument("branch", nargs="?", default=None, help="branch to push (default: current)")
    p.add_argument("--remote", default="origin", help="remote to push to (default: origin)")
    p.set_defaults(func=cmd_push)
    p = sub.add_parser(
        "budget",
        help=budget.BUDGET_HELP,
        epilog=budget.BUDGET_EPILOG,
    )
    budget.add_flags(p)
    p.set_defaults(func=cmd_budget)
    init.add_parser(sub)
    answercli.add_parser(sub)
    coordcli.add_parser(sub)
    decisioncli.add_parser(sub)
    diskcli.add_parser(sub)
    drivehub.add_parser(sub)
    freezecli.add_parser(sub)
    hubcli.add_parser(sub)
    gccli.add_parser(sub)
    reviewcli.add_parser(sub)
    mergecli.add_parser(sub)
    agentcli.add_parser(sub)
    pausecli.add_parser(sub)
    boardcli.add_parser(sub)
    ghcli.add_parser(sub)
    githubcli.add_parser(sub)
    heavycli.add_parser(sub)
    quotacli.add_parser(sub)
    repocli.add_parser(sub)
    serve.add_parser(sub)
    snapshot.add_parser(sub)
    syncli.add_parser(sub)
    lanecli.add_parser(sub)
    leakcli.add_parser(sub)
    ticketlint.add_parser(sub)
    takeoffcli.add_parser(sub)
    mirrorcli.add_parser(sub)
    why.add_parser(sub, why.production_seams())
    new.add_parser(sub)
    profilecli.add_parser(sub, profilecli.production_seams())
    promptscli.add_parser(sub)
    verbs.add_parser(sub)
    launchcli.add_parser(sub, launchcli.production_seams())
    doctor.add_parser(sub, doctor.production_env)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        os.umask(0o077)
    except OSError as err:
        print(f"korapy: cannot set a private umask: {err}", file=sys.stderr)
        return USAGE
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as err:
        return OK if err.code == 0 else USAGE
    try:
        return args.func(args)
    except (paths.PathError, accounts.AccountsError, projects.ProjectsError) as err:
        print(f"korapy: {err}", file=sys.stderr)
        return USAGE
