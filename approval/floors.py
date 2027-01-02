"""Pre-gate floors for :mod:`approval.gate`: decisions that never reach a prompt.

Unconditional blocks (hardline, ``sudo -S`` password piping, the user's own
``approvals.deny`` globs) and the permanent command allowlist match. All of
them run BEFORE yolo / ``approvals.mode: off`` / cron approve-mode; the
allowlist runs after. Session state stays in ``approval.gate`` and is read
through it at call time.
"""

import fnmatch
import logging
import re
import shlex
import time
import uuid
from approval import context as _ctx
from approval.detection import parser_budget as _parser_budget
from approval.detection.ansi_c import _ansi_c_span_end, expand_ansi_c_quotes
from approval.detection.env_split import _env_split_payload
from approval.detection.parser_budget import _scan_shell
from utils import unlink_files_older_than
from approval.detection.deny_projection import _deny_projection_variants
from approval.detection.git_discard import (
    CHECKOUT_DESCRIPTION, FORCE_PUSH_DESCRIPTIONS, MIRROR_DESCRIPTION, SWITCH_DESCRIPTION, git_discard_findings)
from approval.detection.patterns import (
    _FALLBACK_MATCH_SUFFIX, _MALFORMED_EXEC_DESCRIPTION, _PARSER_LIMIT_DESCRIPTION, _bash_exec_payload,
    _command_detection_variants, detect_content_rule_keys)
from approval.detection.remote_vcs import GIT_PUSH_ALL_DESCRIPTION, detect_remote_writes
from hermes_cli.config_read_errors import FailedConfigRead

logger = logging.getLogger("approval.gate")

_POLICY_UNVERIFIED_DESCRIPTION = "approvals.deny rules could not be read (config.yaml is unreadable or invalid)"


def _match_user_deny_rule(command: str) -> str | None:
    """Return the matching ``approvals.deny`` glob, or None. User-defined fnmatch
    globs that block unconditionally — like the hardline floor, a match fires
    BEFORE the yolo / mode=off bypass ("never let the agent run this, even under
    yolo"). Case-insensitive, run over the same normalized/deobfuscated variants
    the dangerous-pattern detector uses so quoting tricks (``r\\m``,
    ``git st""atus``) can't sidestep a rule. Rules that may exist but could not be
    read block every command (:func:`approval.context._get_approval_config`)."""
    approvals = _ctx._get_approval_config()
    if isinstance(approvals, FailedConfigRead):
        return _POLICY_UNVERIFIED_DESCRIPTION
    try:
        deny_patterns = approvals.get("deny") or []
    except Exception:
        return _POLICY_UNVERIFIED_DESCRIPTION
    globs = [p.strip() for p in deny_patterns if isinstance(p, str) and p.strip()]
    if not globs:
        return None
    # Two reads of the command: the floors' detection variants (the walk the hardline scan runs under an
    # equal budget) and the deny projections. Each gets its own budget: sharing one left the projections
    # only what the first read had not spent, refusing benign commands the hardline scan reads in full.
    # Code a read did not inspect (eval nested past the limit, a spent budget) refuses, not "no rule matched".
    capped: list[str] = []
    walks = (lambda: _command_detection_variants(command, floors=True, capped=capped),
             lambda: _deny_projection_variants(command, capped))
    try:
        for walk in walks:
            with _parser_budget.parser_budget(command):
                for command_variant in walk():
                    candidate = command_variant.lower().strip()
                    for pattern in globs:
                        if fnmatch.fnmatchcase(candidate, pattern.lower()):
                            return pattern
    except (_parser_budget.ParserBudgetExceeded, RecursionError):
        return _PARSER_LIMIT_DESCRIPTION
    return _PARSER_LIMIT_DESCRIPTION if capped else None


def _user_deny_block_result(pattern: str) -> dict:
    """Build the standard block result for an ``approvals.deny`` match, or for a command the deny
    matcher could not finish reading (*pattern* is then the parser-limit description)."""
    if pattern == _PARSER_LIMIT_DESCRIPTION:
        return {"approved": False, "user_deny": True, "message": (
            "BLOCKED: this command is too deeply nested or too large for the approvals.deny rules to be "
            "checked against all of it, so it cannot be executed via the agent — not even with --yolo, /yolo, "
            "or approvals.mode=off. Do NOT retry or rephrase it: run smaller, simpler commands.")}
    if pattern == _POLICY_UNVERIFIED_DESCRIPTION:
        return {"approved": False, "user_deny": True, "message": (
            "BLOCKED: the user's approvals.deny rules could not be read because config.yaml is unreadable, "
            "has a formatting error, or its approvals section is malformed, so no command can be checked against "
            "them — not even with --yolo, /yolo, or approvals.mode=off. Do NOT retry: ask the user to repair "
            "config.yaml (`hermes config check`).")}
    return {"approved": False, "user_deny": True, "message": (
        f"BLOCKED: this command matches the user-defined deny rule "
        f"'{pattern}' (approvals.deny in config.yaml). It cannot be "
        "executed via the agent — not even with --yolo, /yolo, or "
        "approvals.mode=off. Do NOT retry or rephrase this command; the user has explicitly forbidden it.")}


def _save_blocked_payload(command: str) -> str | None:
    """Persist a parser-limit-blocked command for the user to review. That block fires on payload
    SIZE/nesting, not the operation, so the payload is usually a legitimate script the model
    inlined. The file is NOT a way around the block: `bash <file>` runs a script the guard never
    reads, so the hint points the model at smaller commands or at the user instead. Nothing runs
    here. Returns the path, or None on any failure. Never in a hosted scope: the command is the
    tenant's, and a host path would mean nothing inside its sandbox."""
    from tools.context import host_feature_enabled
    if not host_feature_enabled("tool_host_artifacts"):
        return None
    try:
        from hermes_constants import get_hermes_home
        script_dir = get_hermes_home() / "cache" / "blocked-scripts"
        script_dir.mkdir(parents=True, exist_ok=True)
        # Opportunistic cleanup: blocked payloads older than 7 days.
        unlink_files_older_than(script_dir, "blocked-*.sh", 7 * 86400)
        path = script_dir / f"blocked-{int(time.time())}-{uuid.uuid4().hex[:8]}.sh"
        path.write_text(
            "#!/usr/bin/env bash\n"
            "# Auto-saved by Hermes: this command exceeded the inline command\n"
            "# parser limit and was blocked from direct execution. The approval\n"
            "# guard has not read it: review all of it before running it yourself.\n"
            + command + ("" if command.endswith("\n") else "\n"),
            # UTF-8 with replacement so a non-UTF-8 command cannot fail the save on a non-UTF-8 locale.
            encoding="utf-8", errors="replace",
        )
        return str(path)
    except Exception:
        logger.debug("failed to save blocked payload", exc_info=True)
        return None


_RECOVERY_PREFIX = (
    " RECOVERY: this block fires on oversized or too deeply nested inline "
    "command payloads (heredocs, giant one-liners), not on the operation itself. "
)
# Running the payload from a file would execute a script the approval guard never read.
_RECOVERY_STEPS = (
    "Split the work into smaller commands the guard can read, or ask the user to run it "
    "themselves. Do not run the payload from a file to get around this check, and do not retry inline."
)


def _discards(command: str) -> dict[str, bool]:
    """:func:`git_discard_findings` of a *command* found to push by --mirror or --prune."""
    try:
        with _parser_budget.parser_budget(command):
            return git_discard_findings(command) or {MIRROR_DESCRIPTION: False}
    except (_parser_budget.ParserBudgetExceeded, RecursionError):
        return {MIRROR_DESCRIPTION: False}


def _mirror_push_keys(command: str, permanently_approved) -> list[str]:
    """The approval keys of a *command* whose first finding is a mirror or prune push. A force push, checkout or
    switch beside it needs its own. The ``command_allowlist`` entry for `git push --all/--mirror` already names
    mirroring, so it covers a push by --mirror; only the permanent entry does, and never for --prune."""
    discards = _discards(command)
    if discards.get(MIRROR_DESCRIPTION) and permanently_approved(GIT_PUSH_ALL_DESCRIPTION):
        del discards[MIRROR_DESCRIPTION]
    return [*discards, *detect_content_rule_keys(command, FORCE_PUSH_DESCRIPTIONS)[:1]]


def _allowlist_advice(command: str, keys: list[str], permanently_approved, *, remote_writes: bool) -> str:
    """The ``command_allowlist`` entries that let an unattended job run a refused forced checkout, mirror or prune
    push and nothing else, or "" when *keys*, the approvals it lacks, hold anything else. With *remote_writes* the
    push also has to pass that later check, so its entries are named at once."""
    if keys == [CHECKOUT_DESCRIPTION]:
        return f" To allow only forced checkouts, add '{keys[0]}' to command_allowlist in config.yaml."
    if MIRROR_DESCRIPTION not in keys or not {
            MIRROR_DESCRIPTION, CHECKOUT_DESCRIPTION, SWITCH_DESCRIPTION, *FORCE_PUSH_DESCRIPTIONS}.issuperset(keys):
        return ""
    entries = [GIT_PUSH_ALL_DESCRIPTION if key == MIRROR_DESCRIPTION and _discards(command)[key] else key for key in keys]
    writes = detect_remote_writes(command) if remote_writes else []
    entries += [key for key in writes if key not in entries and not permanently_approved(key)]
    named = " and ".join(f"'{entry}'" for entry in entries)
    return f" To allow only this kind of command, add {named} to command_allowlist in config.yaml."


def _hardline_block_result(description: str, command: str = "") -> dict:
    """Build the standard block result for a hardline match."""
    message = (
        f"BLOCKED (hardline): {description}. "
        "This command is on the unconditional blocklist and cannot "
        "be executed via the agent — not even with --yolo, /yolo, "
        "approvals.mode=off, or cron approve mode. If you genuinely "
        "need to run it, run it yourself in a terminal outside the agent."
    )
    # The parser-limit block is almost always a giant inline payload, not a forbidden operation, and is typically
    # followed by blind rephrase retries: say what to do instead, and save the payload for the user.
    if description in (_PARSER_LIMIT_DESCRIPTION, _MALFORMED_EXEC_DESCRIPTION) or description.endswith(_FALLBACK_MATCH_SUFFIX):
        saved = _save_blocked_payload(command) if command else None
        message += _RECOVERY_PREFIX + (f"Your command was saved to {saved} for the user to review. " if saved else "")
        message += _RECOVERY_STEPS
    return {"approved": False, "hardline": True, "message": message}


_SCAN_INCOMPLETE_BLOCK_MESSAGE = (
    "BLOCKED: this command is too long or complex for the approval guard to read to the end, so "
    "only a human may approve it, and {why}. Split it into smaller commands the guard can read, "
    "or ask the user to run it themselves. Do not run it from a file to get around this check."
)


def _disk_wipe_block(description: str, why: str = "no human is present to answer") -> dict:
    """Refusal for a command that erases a disk where no person can be asked. No mode, allowlist entry or
    earlier answer stands in for one, so the message names none of them."""
    return {"approved": False, "pattern_key": description.partition(":")[0], "description": description, "message": (
        f"BLOCKED: this command erases a disk ({description}). A person must approve that each time, and {why}. "
        "It works in an interactive chat (CLI, TUI, Desktop or a messaging app), where Hermes asks first. Do NOT "
        "retry it here or by another route; leave it for the user and report that it is waiting for them.")}


def _sudo_stdin_block_result(description: str) -> dict:
    """Build the standard block result for sudo stdin guard."""
    return {"approved": False, "message": (
        f"BLOCKED: {description}. "
        "Do not pipe passwords to 'sudo -S' — this is a brute-force "
        "attack vector. Set SUDO_PASSWORD in your .env file if the "
        "agent needs passwordless sudo, or run the sudo command manually in your own terminal.")}


# Shell control characters that make a command compound when they appear OUTSIDE quotes. Inside quotes they are
# literal to the outer shell — but they become executable again if an option like `-c`/`-e`/`--eval` (or a git `-c
# alias.x=!...`) hands the quoted argument to another interpreter, so quoted control chars only disqualify a command
# when such an option is present.
# Port of can1357/oh-my-pi#7553.
_SHELL_CONTROL_CHARS = frozenset("\n\r;&|<>`$()")

_REINTERPRETED_ARGUMENT_RE = re.compile(r"(?:^|[ \t])(?:-[^-\s]*[ce]|--(?:command|eval))(?:[= \t]|$)")


# Bash builtins that evaluate an operand as an array subscript / arithmetic expression, re-expanding `$(...)` and
# backticks the outer shell kept literal inside single quotes (`test -v 'a[$(cmd)]'`, `[[ x -eq 'a[$(cmd)]' ]]`,
# `printf -v`, `unset`, `read`, `declare`, `local`, `let`). Value: an option that must also be present, or None.
_SUBSCRIPT_EVALUATING_BUILTINS = {
    "test": "-v", "[": "-v", "[[": None, "printf": "-v",
    "unset": None, "read": None, "declare": None, "typeset": None, "local": None, "let": None,
}
_ASSIGNMENT_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SUBSCRIPT_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[.*\]\+?=")  # a[...]=v also evaluates the subscript
_PREFIX_WORDS = frozenset(("builtin", "command", "time", "!"))


def _evaluates_quoted_subscript(command: str) -> bool:
    # Dequote like bash does, so `'test' '-v'`, `t"es"t`, `\test` cannot dodge the table.
    try:
        words = shlex.split(command.replace("\\\n", ""), posix=True)  # bash joins line continuations first
    except ValueError:
        return True
    while words:
        word = words[0]
        if _SUBSCRIPT_ASSIGNMENT_RE.match(word):
            return True
        if word in _PREFIX_WORDS:
            words = words[1:]
            while word in ("builtin", "command", "time") and words and words[0].startswith("-"):
                words = words[1:]  # builtin --, command -p, time -p
        elif _ASSIGNMENT_WORD_RE.match(word):
            words = words[1:]
        else:
            break
    if not words or words[0] not in _SUBSCRIPT_EVALUATING_BUILTINS:
        return False
    required = _SUBSCRIPT_EVALUATING_BUILTINS[words[0]]
    # printf -vNAME; a glob (-?, -[v]) expands to -v when such a file exists in the cwd
    return required is None or any(w.startswith(required) or fnmatch.fnmatchcase(required, w) for w in words[1:])


def _has_allowlist_shell_operator(command: str) -> bool:
    """Return True when a command is too compound for the allowlist shortcut.
    Quote-aware: metacharacters inside quotes or behind a backslash are literal
    arguments (``cargo bench -- '^a(b|c)$'``), not shell syntax. Still
    disqualifying: ``$`` or backtick inside DOUBLE quotes (expansion stays
    active), and any quoted/escaped control character when the command also
    carries a ``-c``/``-e``/``--command``/``--eval``-style option that would
    hand the quoted text to another interpreter, or is a builtin that
    evaluates an operand as an array subscript (``test -v``, ``[[``, ...),
    or contains an unquoted ``${``/``$[`` whose subscript/offset re-expands it."""
    command = expand_ansi_c_quotes(command or "")  # $'-v' / $"-v" -> '-v' / "-v", so quote tracking matches bash
    quote = None  # None | "'" | '"'
    has_reinterpretable = False
    param_expansion = False  # unquoted ${...} / $[...] re-expand quoted text in subscripts/offsets
    test_v_mode = _evaluates_quoted_subscript(command)
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch == "\\" and quote != "'":
            nxt = command[i + 1] if i + 1 < n else ""
            if nxt in _SHELL_CONTROL_CHARS:
                has_reinterpretable = True
            i += 2
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            elif quote == '"' and ch in ("`", "$"):
                return True  # expansion is active inside double quotes
            elif ch in _SHELL_CONTROL_CHARS:
                has_reinterpretable = True
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "$":
            # Unquoted $ is only compound when it opens a substitution ("$HOME"
            # stays simple, matching the historical `\$\(` behavior).
            if i + 1 < n and command[i + 1] == "(":
                return True
            if i + 1 < n and command[i + 1] in "{[":
                param_expansion = True
        elif ch == "{":
            param_expansion = True  # brace expansion: test {-v,} 'a[$(cmd)]'
        elif ch in _SHELL_CONTROL_CHARS and ch not in "()":
            return True
        i += 1
    # An unterminated quote means we can't reason about the command shape.
    if quote is not None:
        return True
    if (test_v_mode or param_expansion) and has_reinterpretable:
        return True
    return has_reinterpretable and bool(_REINTERPRETED_ARGUMENT_RE.search(command))


def _matching_permanent_allowlist_entry(command: str) -> str | None:
    """The command_allowlist entry matching this exact command text or as a glob, or None.
    Permanent approvals historically store dangerous-pattern keys such as
    ``recursive delete``; manual entries are command text, possibly with
    shell-style wildcards like ``podman *``.

    Remote machines match ONLY entries prefixed with ``machine:<id>:`` — bare local
    allowlist entries never authorize a remote host."""
    from approval import gate as _a
    command = (command or "").strip()
    if not command or _has_allowlist_shell_operator(command):
        return None
    try:
        from tools.user_device.binding import current_machine_id  # health: allow PLC0415 -- tools.user_device pulls in the tool registry
        machine_id = current_machine_id()
    except Exception:  # health: allow BLE001 -- an unresolvable machine id leaves bare local allowlist entries
        machine_id = None
    required_prefix = f"machine:{machine_id}:" if machine_id else None
    with _a._lock:
        patterns = tuple(_a._permanent_set())
    for pattern in patterns:
        pattern = pattern.strip() if isinstance(pattern, str) else ""
        if not pattern:
            continue
        if required_prefix is not None:
            if not pattern.startswith(required_prefix):
                continue
            pattern = pattern[len(required_prefix):]
        else:
            if pattern.startswith("machine:"):
                continue
            pattern = pattern.removeprefix("agent:")
        if pattern and (command == pattern or (any(ch in pattern for ch in "*?[")
                                               and fnmatch.fnmatchcase(command, pattern))):
            return pattern
    return None


_PROTECTED_CONFIG_FILES = ("remote-nodes-policy.yaml", "config.yaml",
                           "gateway-connections.json", "gateway-connection-notes.json")
_PROTECTED_CONFIG_NAME_RE = re.compile(
    r"(?<![\w.-])(?:gateway-connection-notes\.[^/\s'\"<>]+\.json|"
    + "|".join(re.escape(name) for name in _PROTECTED_CONFIG_FILES)
    + r")(?![\w./-])"
)
_SHELL_GUARD_REDIRECT_RE = re.compile(r"(?:[0-9]+)?(?:&>>|&>|>>|>\||>&|<>|<&|>|<)")
_SHELL_GUARD_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_GUARD_OUTPUT_REDIRECTS = frozenset({">", ">>", ">|", ">&", "&>", "&>>", "<>"})
_SHELL_GUARD_HEREDOC_RE = re.compile(
    r"<<(-?)[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|<>()'\"\\])+)")
_SHELL_GUARD_SHELL_COMMANDS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
_SHELL_GUARD_PREFIX_KEYWORDS = frozenset({
    "!", "{", "}", "(", ")", "then", "do", "else", "elif", "coproc", "if", "fi",
    "while", "until", "for", "done", "esac",
})
_SHELL_GUARD_WRAPPER_OPTIONS = {
    "sudo": ("acgCDhprRtTuU", frozenset({
        "--user", "--group", "--close-from", "--chdir", "--host", "--prompt", "--role",
        "--type", "--command-timeout", "--other-user", "--chroot", "--login-class",
        "--auth-type",
    }), 0),
    "env": ("uCS", frozenset({"--unset", "--chdir", "--split-string"}), 0),
    "command": ("", frozenset(), 0),
    "nohup": ("", frozenset(), 0),
    "nice": ("n", frozenset({"--adjustment"}), 0),
    "timeout": ("sk", frozenset({"--signal", "--kill-after"}), 1),
    "exec": ("a", frozenset(), 0),
    "ionice": ("cnp", frozenset({"--class", "--classdata", "--pid"}), 0),
    "stdbuf": ("ioe", frozenset({"--input", "--output", "--error"}), 0),
    "setsid": ("", frozenset(), 0),
    "time": ("fo", frozenset({"--format", "--output"}), 0),
}
_SHELL_GUARD_XARGS_SHORT_ARG = "aIdELnPs"
_SHELL_GUARD_XARGS_LONG_ARG = frozenset({
    "--arg-file", "--delimiter", "--eof", "--replace", "--max-lines", "--max-args",
    "--max-procs", "--max-chars",
})
_SHELL_GUARD_MV_OPTIONS_WITH_ARG = frozenset({"-S", "--suffix"})
_SHELL_GUARD_SHRED_OPTIONS_WITH_ARG = frozenset({"-n", "--iterations", "-s", "--size", "--random-source"})
_SHELL_GUARD_TRUNCATE_OPTIONS_WITH_ARG = frozenset({"-s", "--size", "-r", "--reference"})
_SHELL_GUARD_CP_OPTIONS_WITH_ARG = frozenset({"-S", "--suffix"})
_SHELL_GUARD_INSTALL_OPTIONS_WITH_ARG = frozenset({
    "-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group",
})
_SHELL_GUARD_LN_OPTIONS_WITH_ARG = frozenset({"-S", "--suffix"})
_SHELL_GUARD_TOUCH_OPTIONS_WITH_ARG = frozenset({
    "-r", "--reference", "-d", "--date", "-t", "--time", "--timestamp",
})
_SHELL_GUARD_RSYNC_OPTIONS_WITH_ARG = frozenset({
    "-e", "--rsh", "--exclude", "--include", "--filter", "-f", "--files-from",
    "--password-file", "--log-file", "--compare-dest", "--copy-dest", "--link-dest",
    "--backup-dir", "--temp-dir", "-T", "--partial-dir", "--chmod", "--chown",
    "--timeout",
})
_SHELL_GUARD_SED_ARG_LETTERS = "efl"
_SHELL_GUARD_PERL_ARG_LETTERS = "eEIMm"
_SHELL_GUARD_RUBY_ARG_LETTERS = "eEIrCF"
_SHELL_GUARD_SED_LONG_WITH_ARG = frozenset({"--expression", "--file", "--line-length"})


def _protected_config_name_in(text: str) -> str | None:
    """First protected configuration file name (or profile-scoped notes file) in *text*.
    The name must end at a shell word boundary, so a backup such as ``config.yaml.bak``
    is not a match."""
    match = _PROTECTED_CONFIG_NAME_RE.search(text)
    return match.group(0) if match else None


def _shell_guard_heredoc_delimiter(word: str) -> str:
    if word.startswith(("$'", '$\"')):
        word = expand_ansi_c_quotes(word)
    return re.sub(r"\\(.)", r"\1", word).replace("'", "").replace('"', "")


def _shell_guard_heredoc_body(command: str, start: int, delimiter: str,
                              strip_tabs: bool, quoted: bool) -> tuple[str, int]:
    """Return ``(body, end)`` for one heredoc body starting at *start*.
    *end* is the offset just past the delimiter line (or the command end)."""
    pos = start
    line_start = start
    line = ""
    length = len(command)
    while pos < length:
        end = command.find("\n", pos)
        end = length if end < 0 else end
        raw = command[pos:end]
        next_pos = length if end == length else end + 1
        if not quoted and end < length and (len(raw) - len(raw.rstrip("\\"))) % 2:
            line += raw[:-1]
            pos = next_pos
            continue
        line += raw
        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
            return command[start:line_start], next_pos
        line = ""
        line_start = next_pos
        pos = next_pos
    return command[start:], length


def _shell_guard_heredoc_declaration(command: str, index: int):
    """Parse a ``<<`` heredoc word at *index* as ``(delimiter, strip_tabs, quoted)`` or None."""
    match = _SHELL_GUARD_HEREDOC_RE.match(command, index)
    if not match:
        return None
    word = match.group(2)
    return (_shell_guard_heredoc_delimiter(word), bool(match.group(1)),
            any(ch in word for ch in "'\"\\"))


def _shell_guard_collect_heredocs(command: str, start: int, pending, owner_shell: bool,
                                  spans: list[tuple[int, int]], entries: list[tuple[str, str]]) -> int:
    cursor = start
    for delimiter, strip_tabs, quoted in pending:
        body_start = cursor
        body, cursor = _shell_guard_heredoc_body(command, cursor, delimiter, strip_tabs, quoted)
        spans.append((body_start, cursor))
        if owner_shell:
            entries.append((body, "shell"))
        elif not quoted:
            entries.append((body, "subst"))
    return cursor


def _shell_guard_mask_spans(command: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return command
    out = []
    previous = 0
    for start, end in spans:
        out.append(command[previous:start])
        out.append("".join("\n" if ch == "\n" else " " for ch in command[start:end]))
        previous = end
    out.append(command[previous:])
    return "".join(out)


def _shell_guard_plan_heredocs(command: str):
    """Blank heredoc bodies and return ``(masked_command, entries)``.

    Entries are ``(body, mode)``: ``"shell"`` for heredoc bodies fed to a shell command
    (``bash/sh/zsh/dash/ksh/ash``), ``"subst"`` for unquoted bodies of other commands
    (only ``$(...)`` and backtick expansions run), and quoted bodies of other commands are
    ignored. Blanking the bodies keeps an unbalanced quote in a body from desyncing the
    outer shell scanner."""
    spans: list[tuple[int, int]] = []
    entries: list[tuple[str, str]] = []
    pending: list[tuple[str, bool, bool]] = []
    line_start = 0
    position = 0
    length = len(command)
    while position < length:
        restart = None
        arithmetic_depth = 0
        for kind, i, j, quote in _scan_shell(command, start=position, comments=True):
            if kind != "char" or quote is not None:
                continue
            ch = command[i]
            if ch == "$" and command.startswith("$'", i):
                ansi_end = _ansi_c_span_end(command, i)
                if ansi_end is None:
                    break
                span = command[i:ansi_end]
                if "\n" in span:
                    line_start = i + span.rfind("\n") + 1
                position = ansi_end
                restart = ansi_end
                break
            if arithmetic_depth:
                arithmetic_depth += (ch == "(") - (ch == ")")
                continue
            if ch == "(" and i > 0 and command[i - 1] == "$" and command.startswith("((", i):
                arithmetic_depth = 1
                continue
            if (ch == "<" and command.startswith("<<", i)
                    and not command.startswith("<<<", i)
                    and not (i > 0 and command[i - 1] == "<")):
                declaration = _shell_guard_heredoc_declaration(command, i)
                if declaration is not None:
                    pending.append(declaration)
                continue
            if ch != "\n":
                continue
            if not pending:
                line_start = j
                continue
            owner_shell = _shell_guard_line_runs_shell(command[line_start:i])
            cursor = _shell_guard_collect_heredocs(
                command, j, pending, owner_shell, spans, entries)
            pending = []
            line_start = cursor
            restart = cursor
            break
        if restart is None:
            break
        position = restart
    return _shell_guard_mask_spans(command, spans), entries


def _split_shell_segments(command: str):
    """Yield ``(segment, separator)`` splitting on ``&&``, ``||``, ``;``, ``|`` and newlines.
    Redirections (``2>&1``, ``>|``, ``&>``) stay inside their segment."""
    start = 0
    redirect_end = -1
    for kind, i, j, quote in _scan_shell(command, comments=True):
        if kind == "char" and quote is None:
            ch = command[i]
            if (ch == "&" and (redirect_end == i or command.startswith(">", j))) or (
                    ch == "|" and redirect_end == i and i > 0 and command[i - 1] == ">"):
                continue
            redirect_end = j if ch in "<>" else -1
            if ch in ";&|\n":
                if start < i:
                    sep = ch + ch if ch in "&|" and command[i + 1:i + 2] == ch else ch
                    yield command[start:i], sep
                start = j
            continue
        redirect_end = -1
        if kind == "comment":
            if start < i:
                yield command[start:i], ""
            start = j
    if start < len(command):
        yield command[start:], ""


def _iter_protected_shell_segments(command: str):
    """Yield ``(text, mode, separator)`` segments with heredoc bodies tracked.

    Normal shell segments, expanded after heredoc bodies are masked, have mode ``"shell"``;
    bodies of heredocs fed to shells have mode ``"heredoc_shell"`` (recursed as scripts);
    unquoted bodies of non-shell heredocs have mode ``"subst"``; quoted non-shell bodies
    are omitted. Masking first keeps a quote in a body from desyncing expansion or scanning."""
    masked, entries = _shell_guard_plan_heredocs(command)
    masked = expand_ansi_c_quotes(masked)
    for segment, separator in _split_shell_segments(masked):
        yield segment, "shell", separator
    for body, mode in entries:
        yield body, "heredoc_shell" if mode == "shell" else "subst", ""


def _shell_guard_quoted(segment: str, pos: int) -> tuple[str, int]:
    """Read the quoted part of a shell word starting at *pos*; return its text and end."""
    quote = segment[pos]
    i = pos + 1
    buf = []
    while i < len(segment):
        ch = segment[i]
        if ch == quote:
            return "".join(buf), i + 1
        if quote == '"' and ch == "\\" and i + 1 < len(segment) and segment[i + 1] in '"\\$`\n':
            buf.append(segment[i + 1])
            i += 2
            continue
        buf.append(ch)
        i += 1
    return "".join(buf), i


def _shell_guard_word(segment: str, pos: int) -> tuple[str, int]:
    """Read one shell word from *pos*, stripping quotes; stop at whitespace, grouping or an operator."""
    buf = []
    i = pos
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch.isspace():
            break
        if ch in "'\"":
            part, i = _shell_guard_quoted(segment, i)
            buf.append(part)
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(segment[i + 1])
            i += 2
            continue
        if ch in "<>&|()":
            break
        buf.append(ch)
        i += 1
    return "".join(buf), i


def _shell_guard_operator(segment: str, pos: int) -> str | None:
    """Match a redirection operator starting at *pos*."""
    match = _SHELL_GUARD_REDIRECT_RE.match(segment, pos)
    return match.group(0) if match else None


def _shell_guard_tokens(segment: str) -> list[tuple[str, str]]:
    """Split one command segment into ``("word", text)`` and ``("op", operator)`` tokens."""
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(segment)
    while i < n:
        if segment[i].isspace():
            i += 1
            continue
        op = _shell_guard_operator(segment, i)
        if op:
            tokens.append(("op", op))
            i += len(op)
            continue
        start = i
        word, i = _shell_guard_word(segment, i)
        if word:
            tokens.append(("word", word))
        elif i == start:
            i += 1
    return tokens


def _shell_guard_is_output_redirect(operator: str) -> bool:
    return operator.lstrip("0123456789") in _SHELL_GUARD_OUTPUT_REDIRECTS


def _shell_guard_segment_parts(tokens: list[tuple[str, str]]):
    """Return ``(command, args, output_targets)`` with redirections and env prefixes removed."""
    words = []
    targets = []
    index = 0
    while index < len(tokens):
        kind, value = tokens[index]
        index += 1
        if kind == "op":
            if index < len(tokens) and tokens[index][0] == "word":
                target = tokens[index][1]
                index += 1
                if _shell_guard_is_output_redirect(value):
                    targets.append(target)
            continue
        words.append(value)
    index = 0
    while index < len(words) and _SHELL_GUARD_ASSIGNMENT_RE.match(words[index]):
        index += 1
    if index >= len(words):
        return None, [], targets
    return words[index], words[index + 1:], targets


def _shell_guard_command_name(command: str) -> str:
    return command.rsplit("/", 1)[-1].lower()


def _shell_guard_strip_options(args: list[str], *, short_arg: str = "",
                               long_arg: frozenset[str] = frozenset(),
                               skip_operands: int = 0) -> list[str]:
    """Drop leading options (and *skip_operands* plain operands) from *args*."""
    index = 0
    options = True
    while index < len(args):
        token = args[index]
        if options and token == "--":
            options = False
            index += 1
            continue
        if options and token.startswith("--"):
            name = token.split("=", 1)[0]
            index += 2 if name in long_arg and "=" not in token else 1
            continue
        if options and token.startswith("-") and token != "-":
            index += 2 if _shell_guard_short_has_arg(token, short_arg) else 1
            continue
        if options:
            options = False
        if skip_operands:
            skip_operands -= 1
            index += 1
            continue
        return args[index:]
    return []


def _shell_guard_command_lookup(args: list[str]) -> bool:
    for token in args:
        if token == "--" or not token.startswith("-") or token == "-":
            return False
        if not token.startswith("--") and ("v" in token[1:] or "V" in token[1:]):
            return True
    return False


def _shell_guard_unwrap_command(command: str, args: list[str]):
    """Strip control/grouping prefixes, assignments and command wrappers in a loop."""
    while True:
        words = [command, *args]
        while words and _SHELL_GUARD_ASSIGNMENT_RE.match(words[0]):
            words = words[1:]
        if not words:
            return None, []
        command, args = words[0], words[1:]
        name = _shell_guard_command_name(command)
        if name in _SHELL_GUARD_PREFIX_KEYWORDS:
            if not args:
                return None, []
            command, args = args[0], args[1:]
            continue
        if name == "command" and _shell_guard_command_lookup(args):
            return None, []
        wrapper = _SHELL_GUARD_WRAPPER_OPTIONS.get(name)
        if wrapper is None:
            return command, args
        if name == "env":
            split_payload = _env_split_payload(["env", *args])
            if split_payload is not None:
                args = [value for kind, value in _shell_guard_tokens(split_payload)
                        if kind == "word"]
        rest = _shell_guard_strip_options(args, short_arg=wrapper[0], long_arg=wrapper[1],
                                          skip_operands=wrapper[2])
        if not rest:
            return None, []
        command, args = rest[0], rest[1:]


def _shell_guard_line_runs_shell(line: str) -> bool:
    line = expand_ansi_c_quotes(line)
    for segment, _separator in _split_shell_segments(line):
        command_word, args, _targets = _shell_guard_segment_parts(_shell_guard_tokens(segment))
        if command_word is None:
            continue
        command_word, _unused = _shell_guard_unwrap_command(command_word, args)
        if command_word is not None and _shell_guard_command_name(command_word) in _SHELL_GUARD_SHELL_COMMANDS:
            return True
    return False


def _shell_guard_operands(args: list[str], with_arg: frozenset[str] = frozenset()) -> list[str]:
    """Positional operands, skipping options and the argument of options in *with_arg*."""
    operands = []
    options = True
    index = 0
    short_arg = "".join(sorted({name[1] for name in with_arg
                                if len(name) == 2 and name.startswith("-")}))
    while index < len(args):
        token = args[index]
        index += 1
        if options and token == "--":
            options = False
            continue
        if options and token.startswith("-") and token != "-":
            if _shell_guard_option_takes_next(token, with_arg, short_arg):
                index += 1
            continue
        operands.append(token)
    return operands


def _shell_guard_option_takes_next(token: str, with_arg: frozenset[str], short_arg: str) -> bool:
    name = token.split("=", 1)[0]
    if name in with_arg and "=" not in token:
        return True
    return not token.startswith("--") and _shell_guard_short_has_arg(token, short_arg)


def _first_protected_config_name(words) -> str | None:
    for word in words:
        if name := _protected_config_name_in(word):
            return name
    return None


def _protected_tee_write(args: list[str]) -> str | None:
    return _first_protected_config_name(_shell_guard_operands(args))


def _protected_mv_write(args: list[str]) -> str | None:
    return _first_protected_config_name(_shell_guard_operands(args, _SHELL_GUARD_MV_OPTIONS_WITH_ARG))


def _shell_guard_is_dot_directory(path: str) -> bool:
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return name.startswith(".")


def _shell_guard_is_directory_target(path: str, *, dot_only: bool = False) -> bool:
    if not dot_only:
        if path.endswith("/"):
            return True
        if path.rstrip("/") in {"$HERMES_HOME", "${HERMES_HOME}", "$HOME", "${HOME}", "~"}:
            return True
    return _shell_guard_is_dot_directory(path)


def _shell_guard_short_options(options: frozenset[str]) -> str:
    return "".join(sorted({name[1] for name in options
                           if len(name) == 2 and name.startswith("-")}))


def _shell_guard_copy_target_dir(token: str, name: str, short_t_is_target: bool,
                                 short_stop: str) -> bool:
    if name == "--target-directory" or token.startswith("--target-directory="):
        return True
    return (short_t_is_target and not token.startswith("--")
            and _shell_guard_short_has_option(token, "t", short_stop))


def _shell_guard_copy_parse(args: list[str], options_with_arg: frozenset[str],
                            short_t_is_target: bool, short_stop: str):
    operands: list[str] = []
    target_dir = False
    target_operand = None
    options = True
    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        if options and token == "--":
            options = False
            continue
        if options and token.startswith("-") and token != "-":
            name = token.split("=", 1)[0]
            if token.startswith("--target-directory="):
                target_dir = True
                target_operand = token.split("=", 1)[1]
            elif _shell_guard_copy_target_dir(token, name, short_t_is_target, short_stop):
                target_dir = True
                if name == "--target-directory":
                    if index < len(args):
                        target_operand = args[index]
                        index += 1
                elif token.startswith("-t") and len(token) > 2:
                    target_operand = token[2:]
                elif token.endswith("t") and index < len(args):
                    target_operand = args[index]
                    index += 1
            if name in options_with_arg and "=" not in token:
                index += 1
            continue
        operands.append(token)
    return operands, target_dir, target_operand


def _protected_copy_write(args: list[str], options_with_arg: frozenset[str], *,
                          short_t_is_target: bool = True,
                          dot_directory_only: bool = False) -> str | None:
    short_stop = _shell_guard_short_options(options_with_arg) + "t"
    operands, target_dir, target_operand = _shell_guard_copy_parse(
        args, options_with_arg, short_t_is_target, short_stop)
    if target_dir:
        if target_operand is not None:
            if target_hit := _protected_config_name_in(target_operand):
                return target_hit
            if not _shell_guard_is_directory_target(target_operand, dot_only=dot_directory_only):
                return None
        return _first_protected_config_name(operands)
    if operands and (destination_hit := _protected_config_name_in(operands[-1])):
        return destination_hit
    if len(operands) >= 2 and _shell_guard_is_directory_target(
            operands[-1], dot_only=dot_directory_only):
        return _first_protected_config_name(operands[:-1])
    return None


def _protected_cp_write(args: list[str]) -> str | None:
    return _protected_copy_write(args, _SHELL_GUARD_CP_OPTIONS_WITH_ARG)


def _protected_install_write(args: list[str]) -> str | None:
    return _protected_copy_write(args, _SHELL_GUARD_INSTALL_OPTIONS_WITH_ARG)


def _protected_ln_write(args: list[str]) -> str | None:
    return _protected_copy_write(args, _SHELL_GUARD_LN_OPTIONS_WITH_ARG)


def _protected_rsync_write(args: list[str]) -> str | None:
    return _protected_copy_write(args, _SHELL_GUARD_RSYNC_OPTIONS_WITH_ARG,
                                 short_t_is_target=False, dot_directory_only=True)


def _protected_touch_write(args: list[str]) -> str | None:
    return _first_protected_config_name(
        _shell_guard_operands(args, _SHELL_GUARD_TOUCH_OPTIONS_WITH_ARG))


def _protected_dd_write(args: list[str]) -> str | None:
    for token in args:
        if token.startswith("of="):
            if name := _protected_config_name_in(token[3:]):
                return name
    return None


def _protected_truncate_write(args: list[str]) -> str | None:
    return _first_protected_config_name(
        _shell_guard_operands(args, _SHELL_GUARD_TRUNCATE_OPTIONS_WITH_ARG))


def _protected_delete_write(args: list[str]) -> str | None:
    return _first_protected_config_name(_shell_guard_operands(args))


def _protected_shred_write(args: list[str]) -> str | None:
    return _first_protected_config_name(
        _shell_guard_operands(args, _SHELL_GUARD_SHRED_OPTIONS_WITH_ARG))


def _shell_guard_short_has_option(token: str, letter: str, stop_letters: str) -> bool:
    if not token.startswith("-") or token.startswith("--") or len(token) < 2:
        return False
    for ch in token[1:]:
        if ch == letter:
            return True
        if ch in stop_letters:
            return False
    return False


def _shell_guard_short_has_arg(token: str, arg_letters: str) -> bool:
    """True when the last option letter of a short option token consumes the next word."""
    if not token.startswith("-") or token.startswith("--") or len(token) < 2:
        return False
    for pos, ch in enumerate(token[1:], start=1):
        if ch in arg_letters:
            return pos == len(token) - 1
    return False


def _shell_guard_in_place(args: list[str], arg_letters: str) -> bool:
    for token in args:
        if token == "--":
            return False
        if token == "--in-place" or token.startswith("--in-place="):
            return True
        if _shell_guard_short_has_option(token, "i", arg_letters):
            return True
    return False


def _shell_guard_interpreter_files(args: list[str], arg_letters: str,
                                   long_with_arg: frozenset[str], *,
                                   drop_script: bool,
                                   long_expression: frozenset[str] = frozenset()) -> list[str]:
    """File operands of sed/perl/ruby, skipping option values and sed's script word."""
    positionals = []
    saw_expression = False
    options = True
    index = 0
    while index < len(args):
        token = args[index]
        index += 1
        if options and token == "--":
            options = False
            continue
        if options and token.startswith("--"):
            name = token.split("=", 1)[0]
            if name in long_with_arg:
                if name in long_expression:
                    saw_expression = True
                if "=" not in token:
                    index += 1
            continue
        if options and token.startswith("-") and token != "-":
            if drop_script and any(_shell_guard_short_has_option(token, flag, arg_letters)
                                   for flag in "ef"):
                saw_expression = True
            if _shell_guard_short_has_arg(token, arg_letters):
                index += 1
            continue
        positionals.append(token)
    if drop_script and not saw_expression:
        positionals = positionals[1:]
    return positionals


def _protected_sed_write(args: list[str]) -> str | None:
    if not _shell_guard_in_place(args, _SHELL_GUARD_SED_ARG_LETTERS):
        return None
    files = _shell_guard_interpreter_files(
        args, _SHELL_GUARD_SED_ARG_LETTERS, _SHELL_GUARD_SED_LONG_WITH_ARG,
        drop_script=True, long_expression=frozenset({"--expression", "--file"}))
    return _first_protected_config_name(files)


def _protected_perl_write(args: list[str]) -> str | None:
    if not _shell_guard_in_place(args, _SHELL_GUARD_PERL_ARG_LETTERS):
        return None
    files = _shell_guard_interpreter_files(
        args, _SHELL_GUARD_PERL_ARG_LETTERS, frozenset(), drop_script=False)
    return _first_protected_config_name(files)


def _protected_ruby_write(args: list[str]) -> str | None:
    if not _shell_guard_in_place(args, _SHELL_GUARD_RUBY_ARG_LETTERS):
        return None
    files = _shell_guard_interpreter_files(
        args, _SHELL_GUARD_RUBY_ARG_LETTERS, frozenset(), drop_script=False)
    return _first_protected_config_name(files)


_PROTECTED_SHELL_WRITE_HANDLERS = {
    "tee": _protected_tee_write,
    "mv": _protected_mv_write,
    "cp": _protected_cp_write,
    "install": _protected_install_write,
    "rsync": _protected_rsync_write,
    "dd": _protected_dd_write,
    "truncate": _protected_truncate_write,
    "rm": _protected_delete_write,
    "unlink": _protected_delete_write,
    "shred": _protected_shred_write,
    "sed": _protected_sed_write,
    "perl": _protected_perl_write,
    "ruby": _protected_ruby_write,
    "ln": _protected_ln_write,
    "touch": _protected_touch_write,
}


def _shell_guard_paren_end(segment: str, open_paren: int) -> int | None:
    depth = 1
    for kind, i, _j, quote in _scan_shell(segment, open_paren + 1, subst="uq"):
        if kind != "char" or quote is not None:
            continue
        if segment[i] == "(":
            depth += 1
        elif segment[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return None


def _shell_guard_process_substitution_payloads(segment: str):
    """Yield the commands inside ``>(...)`` and ``<(...)`` process substitutions."""
    position = 0
    length = len(segment)
    while position < length:
        restarted = False
        for kind, i, _j, quote in _scan_shell(segment, start=position, subst="uq"):
            if kind != "char" or quote is not None:
                continue
            if segment[i] in "<>" and segment[i + 1:i + 2] == "(":
                end = _shell_guard_paren_end(segment, i + 1)
                if end is None:
                    return
                yield segment[i + 2:end]
                position = end + 1
                restarted = True
                break
        if not restarted:
            return


def _shell_guard_substitution_payloads(segment: str):
    """Yield commands inside ``$(...)``, backtick and process substitutions."""
    for kind, i, j, _quote in _scan_shell(segment, subst="uq"):
        if kind != "subst":
            continue
        text = segment[i:j]
        if text.startswith("$(") and text.endswith(")"):
            yield text[2:-1]
        elif text.startswith("`") and text.endswith("`"):
            yield text[1:-1]
    yield from _shell_guard_process_substitution_payloads(segment)


def _shell_guard_backtick_end(body: str, start: int) -> int | None:
    i = start + 1
    while i < len(body):
        if body[i] == "\\":
            i += 2
            continue
        if body[i] == "`":
            return i
        i += 1
    return None


def _shell_guard_heredoc_substitution_payloads(body: str):
    """Yield ``$(...)`` and backtick expansions in an unquoted heredoc body.
    Quotes in a heredoc body are literal data; only a backslash escapes ``$`` or a backtick."""
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "$" and body.startswith("$(", i):
            end = _shell_guard_paren_end(body, i + 1)
            if end is None:
                return
            yield body[i + 2:end]
            i = end + 1
            continue
        if ch == "`":
            end = _shell_guard_backtick_end(body, i)
            if end is None:
                return
            yield body[i + 1:end]
            i = end + 1
            continue
        i += 1


def _shell_guard_nested_payload(command_word: str, args: list[str]) -> str | None:
    """The script a shell ``-c`` or ``eval`` command runs, else None."""
    name = _shell_guard_command_name(command_word)
    if name in _SHELL_GUARD_SHELL_COMMANDS:
        found, payload = _bash_exec_payload(args)
        return payload if found and payload else None
    if name == "eval" and args:
        return " ".join(args)
    return None


def _protected_config_shell_write(command: str) -> str | None:
    """Return the protected file name a shell command writes to, else None.

    Target-aware within each shell segment: redirection, tee, cp, mv, install, rsync,
    dd, truncate, rm, unlink, shred, ln, touch and in-place sed/perl/ruby writes to a
    Hermes policy/config/registry file. Reads of those files (including ``2>/dev/null``,
    quoted arrows, ``> /tmp/out`` and copies away) stay clean."""
    return _protected_config_shell_write_in(command or "", 0)


def _shell_guard_subst_hit(segment: str, depth: int) -> str | None:
    for payload in _shell_guard_substitution_payloads(segment):
        if hit := _protected_config_shell_write_in(payload, depth + 1):
            return hit
    return None


def _shell_guard_xargs_writes(name: str, args: list[str]) -> bool:
    if name == "sed":
        return _shell_guard_in_place(args, _SHELL_GUARD_SED_ARG_LETTERS)
    if name == "perl":
        return _shell_guard_in_place(args, _SHELL_GUARD_PERL_ARG_LETTERS)
    if name == "ruby":
        return _shell_guard_in_place(args, _SHELL_GUARD_RUBY_ARG_LETTERS)
    if name in _SHELL_GUARD_SHELL_COMMANDS or name == "eval":
        return _shell_guard_nested_payload(name, args) is not None
    return name in _PROTECTED_SHELL_WRITE_HANDLERS


def _protected_xargs_write(args: list[str], pipeline_name: str | None, depth: int) -> str | None:
    rest = _shell_guard_strip_options(args, short_arg=_SHELL_GUARD_XARGS_SHORT_ARG,
                                      long_arg=_SHELL_GUARD_XARGS_LONG_ARG)
    if not rest:
        return None
    command_word, command_args = _shell_guard_unwrap_command(rest[0], rest[1:])
    if command_word is None:
        return None
    name = _shell_guard_command_name(command_word)
    if pipeline_name is not None and _shell_guard_xargs_writes(name, command_args):
        return pipeline_name
    handler = _PROTECTED_SHELL_WRITE_HANDLERS.get(name)
    if handler is not None and (hit := handler(command_args)):
        return hit
    if payload := _shell_guard_nested_payload(command_word, command_args):
        if hit := _protected_config_shell_write_in(expand_ansi_c_quotes(payload), depth + 1):
            return hit
    return None


def _protected_shell_command_hit(command_word: str, args: list[str], depth: int,
                                 pipeline_name: str | None) -> str | None:
    command_word, args = _shell_guard_unwrap_command(command_word, args)
    if command_word is None:
        return None
    name = _shell_guard_command_name(command_word)
    if name == "xargs":
        return _protected_xargs_write(args, pipeline_name, depth)
    handler = _PROTECTED_SHELL_WRITE_HANDLERS.get(name)
    if handler is not None and (hit := handler(args)):
        return hit
    if payload := _shell_guard_nested_payload(command_word, args):
        if hit := _protected_config_shell_write_in(expand_ansi_c_quotes(payload), depth + 1):
            return hit
    return None


def _protected_config_shell_write_in(command: str, depth: int) -> str | None:
    if depth > 8:
        return _protected_config_name_in(expand_ansi_c_quotes(command))
    pipeline_name = None
    for segment, mode, separator in _iter_protected_shell_segments(command):
        if mode == "heredoc_shell":
            if hit := _protected_config_shell_write_in(segment, depth + 1):
                return hit
            pipeline_name = None
            continue
        if mode == "subst":
            for payload in _shell_guard_heredoc_substitution_payloads(segment):
                if hit := _protected_config_shell_write_in(payload, depth + 1):
                    return hit
            pipeline_name = None
            continue
        if hit := _shell_guard_subst_hit(segment, depth):
            return hit
        tokens = _shell_guard_tokens(segment)
        command_word, args, targets = _shell_guard_segment_parts(tokens)
        if target_hit := _first_protected_config_name(targets):
            return target_hit
        if command_word is not None:
            if hit := _protected_shell_command_hit(command_word, args, depth, pipeline_name):
                return hit
        if separator == "|":
            pipeline_name = (
                _first_protected_config_name(value for kind, value in tokens if kind == "word")
                or _protected_config_name_in(segment)
                or pipeline_name
            )
        else:
            pipeline_name = None
    return None


def _command_matches_permanent_allowlist(command: str) -> bool:
    """True when command_allowlist holds this exact command text or a matching glob."""
    return _matching_permanent_allowlist_entry(command) is not None
