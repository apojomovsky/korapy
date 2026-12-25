"""A command line as a message may show it: environment names, never values.

A command can carry the environment of what it starts, for example one
`--setenv=NAME=value` per variable, and a value can be a token. Every
message, log line and exception that quotes a command goes through here.
Only the display changes: the command that runs is never touched.

Covered: `--setenv` and `-E` (a unit start), `--env` and `-e` (docker), in
their joined and separate spellings, an `Environment=` property, and the
assignments of an `env` prefix or at the start of the command. A script
inside one word (`sh -c "..."`) is shown as it is.
"""

import os
import re
import shlex

HIDDEN = "<redacted>"
UNREADABLE = "<unreadable command>"

#: `--setenv` is also accepted shortened, as far as it stays unambiguous.
_LONG = r"--(?:set(?:e(?:nv?)?)?|env)"
_FLAG = re.compile(rf"{_LONG}|-[Ee]")
_JOINED = re.compile(rf"((?:{_LONG}=|-[Ee])[^=]+=).*", re.DOTALL)
_PROPERTY = re.compile(r"((?:--property=|-p)?Environment=[^=]*=).*", re.DOTALL)
_ASSIGNMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*=).*", re.DOTALL)
_SPLIT_STRING = re.compile(r"(-S|--split-string=).+", re.DOTALL)
#: The options of `env` that take their value from the next word.
_ENV_VALUE_OPTS = ("-u", "--unset", "-C", "--chdir")


def _hide(pattern, word):
    match = pattern.fullmatch(word)
    return match.group(1) + HIDDEN if match else word


def redact(argv):
    """The words of `argv` as a list, with every environment value hidden.

    A string is split as a shell splits it; one that cannot be split is
    hidden whole, since nothing tells its values apart.
    """
    if isinstance(argv, (str, bytes, os.PathLike)):
        try:
            words = shlex.split(os.fsdecode(argv))
        except ValueError:
            return [UNREADABLE]
    else:
        words = [
            os.fsdecode(word) if isinstance(word, (bytes, os.PathLike)) else str(word)
            for word in argv or ()
        ]
    shown = []
    assigns = True  # assignments may stand here: at the start, or after `env`
    in_env = False
    previous = ""
    for word in words:
        text = word
        if in_env and previous in ("-S", "--split-string"):
            text = HIDDEN
        elif in_env and previous in _ENV_VALUE_OPTS:
            pass
        elif in_env and word.startswith("-"):
            text = _hide(_SPLIT_STRING, word)
        elif assigns and _ASSIGNMENT.fullmatch(word):
            text = _hide(_ASSIGNMENT, word)
        elif in_env and "=" in word:
            text = word.partition("=")[0] + "=" + HIDDEN  # env takes any name
        else:
            assigns = in_env = os.path.basename(word) == "env"
            if _FLAG.fullmatch(previous) and "=" in word:
                text = word.partition("=")[0] + "=" + HIDDEN
            else:
                text = _hide(_PROPERTY, _hide(_JOINED, word))
        shown.append(text)
        previous = word
    return shown


def render(argv):
    """`argv` as one printable line for a message, environment values hidden."""
    text = " ".join(redact(argv))
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def error_text(exc):
    """`str(exc)`, with the command that a subprocess error quotes rendered.

    `TimeoutExpired` and `CalledProcessError` put the whole command in
    their text. They are told by their fields, so that a module that may
    not import `subprocess` can still call this.
    """
    cmd = getattr(exc, "cmd", None)
    if cmd is None:
        return str(exc)
    if hasattr(exc, "timeout"):
        how = f"timed out after {exc.timeout} seconds"
    elif hasattr(exc, "returncode"):
        how = f"returned non-zero exit status {exc.returncode}"
    else:
        how = "failed"
    return f"Command '{render(cmd)}' {how}"
