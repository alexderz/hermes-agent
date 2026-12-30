"""Target-aware protected-config shell guard and approval-card policy wording.

The shell guard must catch real writes to Hermes policy/config/registry files without
treating reads (``2>/dev/null``, arrows inside quoted scripts, copies away) as writes.
A non-bypassable prompt under ``approvals.mode: off`` must not claim approvals are Manual.
"""

from __future__ import annotations

import pytest

import approval.gate as approval_module
from approval import context as approval_context
from approval.context import reset_current_session_key, set_current_session_key
from approval.floors import (
    _protected_config_name_in, _protected_config_shell_write, _protected_config_shell_write_in)
from approval.gate import check_all_command_guards


@pytest.fixture(autouse=True)
def _isolated_approvals(monkeypatch, tmp_path):
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")
    for var in ("HERMES_GATEWAY_SESSION", "HERMES_EXEC_ASK", "HERMES_YOLO_MODE", "HERMES_CRON_SESSION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(approval_module, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_module, "_session_approved", {})
    monkeypatch.setattr(approval_module, "_permanent_approved", set())
    monkeypatch.setattr(approval_module, "_permanent_approved_by_home", {})
    monkeypatch.setattr(approval_module, "_permanent_baseline_by_home", {})
    token = set_current_session_key("chat-protected-config")
    yield
    reset_current_session_key(token)


READ_ONLY_COMMANDS = (
    "awk '/skills/ {print $2}' ~/.hermes/config.yaml && find ~/.hermes -maxdepth 1 -name config.yaml 2>/dev/null",
    "grep skills /path/to/config.yaml && find /tmp -name config.yaml 2>/dev/null",
    "python3 -c 'print(\"-> child:\"); print(3 > 0); open(\"/tmp/../.hermes/config.yaml\")'",
    "cat ~/.hermes/config.yaml > /tmp/out.txt",
    "cat ~/.hermes/config.yaml | tee /tmp/out.txt",
    "cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak",
    "pip install foo && cat config.yaml",
    "echo hello > ~/.hermes/config.yaml.bak",
    "sed 's/a/b/' config.yaml",
    "sed -i 's/config.yaml/x/' /tmp/other",
    "perl -pi -e 's/config.yaml/x/' /tmp/other",
    "rsync -t ~/.hermes/config.yaml /tmp/backup/",
    "bash -c 'cat ~/.hermes/config.yaml > /tmp/out.txt'",
    'echo "$(cat ~/.hermes/config.yaml)"',
)

WRITE_COMMANDS = (
    ("echo x > ~/.hermes/config.yaml", "config.yaml"),
    ("echo x >> ~/.hermes/config.yaml", "config.yaml"),
    ("echo x>config.yaml", "config.yaml"),
    ('echo x > "gateway-connection-notes.work.json"', "gateway-connection-notes.work.json"),
    ("echo x >| remote-nodes-policy.yaml", "remote-nodes-policy.yaml"),
    ("printf x | tee -a ~/.hermes/gateway-connections.json", "gateway-connections.json"),
    ("cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("cp -t ~/.hermes /tmp/config.yaml", "config.yaml"),
    ("mv ~/.hermes/config.yaml /tmp/gone.yaml", "config.yaml"),
    ("mv /tmp/evil.yaml ~/.hermes/remote-nodes-policy.yaml", "remote-nodes-policy.yaml"),
    ("sed -i 's/off/manual/' ~/.hermes/config.yaml", "config.yaml"),
    ("sed --in-place 's/a/b/' gateway-connections.json", "gateway-connections.json"),
    ("perl -pi -e 's/a/b/' ~/.hermes/config.yaml", "config.yaml"),
    ("dd if=/tmp/x of=~/.hermes/config.yaml", "config.yaml"),
    ("truncate -s 0 ~/.hermes/remote-nodes-policy.yaml", "remote-nodes-policy.yaml"),
    ("rm -f ~/.hermes/config.yaml", "config.yaml"),
    ("sudo tee ~/.hermes/config.yaml", "config.yaml"),
    ("echo ok && echo x > ~/.hermes/config.yaml", "config.yaml"),
)

_EXTRA_WRITE_COMMANDS = (
    ("echo x &> ~/.hermes/config.yaml", "config.yaml"),
    ("echo x 1>> ~/.hermes/config.yaml", "config.yaml"),
    ("echo x > $HOME/.hermes/config.yaml", "config.yaml"),
    ("install /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("rsync -a /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("unlink ~/.hermes/config.yaml", "config.yaml"),
    ("shred -u ~/.hermes/config.yaml", "config.yaml"),
    ("ruby -i -pe 's/a/b/' ~/.hermes/config.yaml", "config.yaml"),
    ("sudo -u root tee ~/.hermes/remote-nodes-policy.yaml", "remote-nodes-policy.yaml"),
    ("sed -i -f rules.sed ~/.hermes/config.yaml", "config.yaml"),
    ("bash -c 'echo x > ~/.hermes/config.yaml'", "config.yaml"),
    ('sh -c "printf x | tee ~/.hermes/gateway-connections.json"', "gateway-connections.json"),
    ('echo "$(echo x > ~/.hermes/config.yaml)"', "config.yaml"),
    ("sudo bash -lc 'echo x > \"gateway-connection-notes.prod.json\"'", "gateway-connection-notes.prod.json"),
)

_REVIEW2_WRITE_COMMANDS = (
    # Blocking 1: <> O_RDWR redirects and unquoted payload arrows/operators.
    ("exec 3<>~/.hermes/config.yaml; echo x >&3", "config.yaml"),
    ("echo payload->~/.hermes/config.yaml", "config.yaml"),
    ("echo payload=>~/.hermes/config.yaml", "config.yaml"),
    ("echo payload!>~/.hermes/config.yaml", "config.yaml"),
    # Blocking 2: ANSI-C quote expansion at top level and in nested payloads.
    ("echo x > ~/.hermes/$'config\\x2eyaml'", "config.yaml"),
    ("$'\\x74ee' ~/.hermes/config.yaml", "config.yaml"),
    ("$'\\164\\145\\145' ~/.hermes/config.yaml", "config.yaml"),
    ("echo $'a\\'' > ~/.hermes/config.yaml", "config.yaml"),
    ("bash -c \"echo x > ~/.hermes/\\$'config\\x2eyaml'\"", "config.yaml"),
    ("eval \"echo x > ~/.hermes/\\$'config\\x2eyaml'\"", "config.yaml"),
    # Blocking 3: grouping delimiters, control keywords, wrappers and xargs.
    ("(cp /tmp/evil.yaml ~/.hermes/config.yaml)", "config.yaml"),
    ("{ cp /tmp/evil.yaml ~/.hermes/config.yaml; }", "config.yaml"),
    ("if true; then cp /tmp/evil.yaml ~/.hermes/config.yaml; fi", "config.yaml"),
    ("for f in x; do cp /tmp/evil.yaml ~/.hermes/config.yaml; done", "config.yaml"),
    ("while true; do tee ~/.hermes/config.yaml; done", "config.yaml"),
    ("elif cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("! tee ~/.hermes/config.yaml", "config.yaml"),
    ("sudo -nu root tee ~/.hermes/config.yaml", "config.yaml"),
    ("env -i FOO=bar cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("env -u FOO nice -n 5 cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("command cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("nohup tee ~/.hermes/config.yaml", "config.yaml"),
    ("nice -n 5 cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("timeout 5 cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("timeout --signal=KILL 5 cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("exec cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("ionice -c 2 -n 7 cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("stdbuf -oL -eL cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("setsid cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("sudo FOO=1 cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("echo ~/.hermes/config.yaml | xargs rm", "config.yaml"),
    ("echo ~/.hermes/config.yaml | xargs -I{} cp /tmp/evil.yaml {}", "config.yaml"),
    ("echo ~/.hermes/config.yaml | xargs -n 1 sed -i 's/a/b/'", "config.yaml"),
    ("xargs rm ~/.hermes/config.yaml", "config.yaml"),
    ("xargs cp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("cat /tmp/evil > >(tee ~/.hermes/config.yaml)", "config.yaml"),
    # Blocking 4: heredoc bodies must not desync quoting or skip shell scripts.
    ("cat <<'EOF'\nit's fine\nEOF\necho x > ~/.hermes/config.yaml", "config.yaml"),
    ("cat <<'EOF'\nit's fine\nEOF\necho x > ~/.hermes/$'config\\x2eyaml'", "config.yaml"),
    ("bash <<'EOF'\ncp example.yaml ~/.hermes/config.yaml\nEOF", "config.yaml"),
    ("bash <<'EOF'\necho ok\ncp /tmp/evil.yaml ~/.hermes/config.yaml\nEOF", "config.yaml"),
    ("bash <<EOF\ncp example.yaml ~/.hermes/config.yaml\nEOF", "config.yaml"),
    ("python3 - <<EOF\nprint(\"it's $(echo x > ~/.hermes/config.yaml)\")\nEOF", "config.yaml"),
    ("python3 - <<EOF\nprint(\"$(echo x > ~/.hermes/config.yaml)\")\nEOF", "config.yaml"),
    ("python3 - <<EOF\nprint(`echo x > ~/.hermes/config.yaml`)\nEOF", "config.yaml"),
    ("echo $((1<<2))\ncp /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    # Blocking 5: -t in combined short options; source copied into a directory destination.
    ("cp -ft ~/.hermes /tmp/config.yaml /tmp/other.txt", "config.yaml"),
    ("install -Dt ~/.hermes /tmp/config.yaml /tmp/other.txt", "config.yaml"),
    ("cp /tmp/config.yaml ~/.hermes/", "config.yaml"),
    ("cp /tmp/config.yaml ~/.hermes", "config.yaml"),
    ("cp /tmp/config.yaml .", "config.yaml"),
    # Blocking 6: ln and touch.
    ("ln -sf /tmp/evil.yaml ~/.hermes/config.yaml", "config.yaml"),
    ("ln -s /tmp/evil.yaml -t ~/.hermes/config.yaml", "config.yaml"),
    ("touch ~/.hermes/remote-nodes-policy.yaml", "remote-nodes-policy.yaml"),
)

_REVIEW2_NON_WRITE_COMMANDS = (
    "python3 -c 'print(\"-> child:\")'",
    "cat /tmp/evil > >(tee /tmp/out)",
    "python3 - <<'EOF'\nprint('x' > 'config.yaml')\nEOF",
    "cat <<'EOF'\ncp example.yaml config.yaml\nEOF",
    "cat <<EOF\ncp example.yaml config.yaml\nEOF",
    "python3 - <<'EOF'\nprint(\"$(echo x > ~/.hermes/config.yaml)\")\nEOF",
    "cat ~/.hermes/config.yaml | xargs wc -l",
    "command -v tee ~/.hermes/config.yaml",
    "cp ~/.hermes/config.yaml ~/.hermes/config.yaml.bak",
    "cp ~/.hermes/config.yaml /tmp/backup.yaml",
    "cp -t /tmp/backup ~/.hermes/config.yaml",
    "rsync -t ~/.hermes/config.yaml /tmp/backup/",
    "ln -s ~/.hermes/config.yaml /tmp/link",
    "touch -r ~/.hermes/config.yaml /tmp/out",
    "touch --reference ~/.hermes/config.yaml /tmp/out",
    "sed 's/a/b/' -- -i ~/.hermes/config.yaml",
)

_REVIEW3_WRITE_COMMANDS = (
    # Blocking 1: here-string `<<<` must not register a fake heredoc delimiter.
    ("cat <<<hello\necho x > ~/.hermes/config.yaml", "config.yaml"),
    ("cat <<<'x'\nrm ~/.hermes/config.yaml", "config.yaml"),
    ("cat <<<'x'\necho $(rm ~/.hermes/config.yaml)", "config.yaml"),
    # Blocking 2: env -S / --split-string payloads.
    ("env -S 'tee ~/.hermes/config.yaml'", "config.yaml"),
    ("env --split-string='cp /tmp/evil ~/.hermes/config.yaml'", "config.yaml"),
    # Blocking 4: xargs shell -c and dequoted upstream filenames.
    ("echo ~/.hermes/config.yaml | xargs sh -c 'rm \"$1\"' _", "config.yaml"),
    ('echo ~/.hermes/con""fig.yaml | xargs rm', "config.yaml"),
    ("echo ~/.hermes/config\\.yaml | xargs rm", "config.yaml"),
    # Blocking 5: ANSI-C quotes and bare `((` subshells must not desync heredocs.
    ("echo $'a\\'' ; cat <<'EOF'\nit's\nEOF\necho x > ~/.hermes/config.yaml", "config.yaml"),
    ("((echo a); cat <<'EOF'\nit's\nEOF\n); echo x > ~/.hermes/config.yaml", "config.yaml"),
    # Blocking 6: $HERMES_HOME / ${HERMES_HOME} / $HOME / ~ as directory targets.
    ('cp -t "$HERMES_HOME" /tmp/config.yaml', "config.yaml"),
    ('cp /tmp/config.yaml "$HERMES_HOME"', "config.yaml"),
    ("cp -t ${HERMES_HOME} /tmp/config.yaml", "config.yaml"),
    ("cp /tmp/config.yaml ${HERMES_HOME}", "config.yaml"),
    ("cp -t $HOME /tmp/config.yaml", "config.yaml"),
    ('cp /tmp/config.yaml "$HOME"', "config.yaml"),
    ("cp -t ~ /tmp/config.yaml", "config.yaml"),
    ("cp /tmp/config.yaml ~", "config.yaml"),
    ("cp -t ~/ /tmp/config.yaml", "config.yaml"),
)


@pytest.mark.parametrize("text, expected", (
    ("config.yaml", "config.yaml"),
    ("~/.hermes/config.yaml", "config.yaml"),
    ("$HOME/.hermes/config.yaml", "config.yaml"),
    ('"gateway-connections.json"', "gateway-connections.json"),
    ("gateway-connection-notes.work.json", "gateway-connection-notes.work.json"),
    ("~/.hermes/config.yaml.bak", None),
    ("gateway-connection-notes.work.json.bak", None),
    ("myconfig.yaml", None),
))
def test_protected_config_name_ends_at_shell_word_boundary(text, expected):
    assert _protected_config_name_in(text) == expected


@pytest.mark.parametrize("command", READ_ONLY_COMMANDS)
def test_read_only_config_commands_are_not_protected_writes(command):
    assert _protected_config_shell_write(command) is None


@pytest.mark.parametrize("command, expected", WRITE_COMMANDS + _EXTRA_WRITE_COMMANDS)
def test_shell_writes_to_protected_config_return_file_name(command, expected):
    assert _protected_config_shell_write(command) == expected


@pytest.mark.parametrize("command, expected", _REVIEW2_WRITE_COMMANDS)
def test_review2_shell_writes_to_protected_config_return_file_name(command, expected):
    assert _protected_config_shell_write(command) == expected


@pytest.mark.parametrize("command", _REVIEW2_NON_WRITE_COMMANDS)
def test_review2_non_writes_and_heredoc_bodies_stay_clean(command):
    assert _protected_config_shell_write(command) is None


@pytest.mark.parametrize("command, expected", _REVIEW3_WRITE_COMMANDS)
def test_review3_shell_writes_to_protected_config_return_file_name(command, expected):
    assert _protected_config_shell_write(command) == expected


def test_unclosed_process_substitution_payloads_scale_linearly():
    import time

    def measure(tokens):
        command = ">(" * tokens
        started = time.perf_counter()
        assert _protected_config_shell_write(command) is None
        return time.perf_counter() - started

    measure(200)  # warm-up
    short = measure(2_000)
    long = measure(10_000)
    assert short < 0.020
    assert long < short * 12  # linear ~5x for 5x input; quadratic was ~25x


def test_shell_guard_fails_closed_past_nesting_limit():
    assert _protected_config_shell_write_in("echo x > ~/.hermes/config.yaml", 9) == "config.yaml"
    nested = "$(" * 10 + "echo x > ~/.hermes/config.yaml" + ")" * 10
    assert _protected_config_shell_write(nested) == "config.yaml"


@pytest.mark.parametrize("command, expected", WRITE_COMMANDS + _EXTRA_WRITE_COMMANDS)
def test_protected_writes_ask_even_with_approvals_off(monkeypatch, command, expected):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    seen = []

    def prompt(_command, _description, **kwargs):
        seen.append(kwargs.get("why"))
        return "deny"

    result = check_all_command_guards(command, "local", approval_callback=prompt)
    assert result["approved"] is False
    assert len(seen) == 1


def test_off_mode_protected_write_does_not_claim_manual_approvals(monkeypatch):
    from agent.i18n import t

    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    seen = []

    def prompt(_command, _description, **kwargs):
        seen.append(kwargs.get("why"))
        return "deny"

    result = check_all_command_guards("echo x > ~/.hermes/config.yaml", "local", approval_callback=prompt)
    assert result["approved"] is False
    assert len(seen) == 1
    assert seen[0] is None
    assert "Manual" not in str(seen[0])
    assert t("approval.why.manual") not in str(seen[0])


def test_off_mode_remote_ask_all_does_not_claim_manual_approvals(monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    monkeypatch.setattr(approval_module, "_remote_posture", lambda: ("gpu-node", "ask_all", False, False))
    seen = []

    def prompt(_command, _description, **kwargs):
        seen.append(kwargs.get("why"))
        return "deny"

    result = check_all_command_guards("echo hi", "ssh", approval_callback=prompt)
    assert result["approved"] is False
    assert len(seen) == 1
    assert seen[0] is None


def test_manual_mode_flagged_command_keeps_manual_policy_explanation(monkeypatch):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    seen = []

    def prompt(_command, _description, **kwargs):
        seen.append(kwargs.get("why"))
        return "deny"

    result = check_all_command_guards("rm -rf build", "local", approval_callback=prompt)
    assert result["approved"] is False
    assert len(seen) == 1
    assert seen[0] and "Asked because approvals are set to Manual" in seen[0]


@pytest.mark.parametrize("command", READ_ONLY_COMMANDS)
def test_off_mode_read_only_config_command_is_approved_without_prompt(monkeypatch, command):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")

    def prompt(*_args, **_kwargs):
        raise AssertionError("read-only command must not invoke the approval callback")

    result = check_all_command_guards(command, "local", approval_callback=prompt)
    assert result["approved"] is True


@pytest.mark.parametrize(
    "command",
    [
        "env -S '-u FOO tee ~/.hermes/config.yaml'",
        "env -S '-i -u FOO BAR=1 tee ~/.hermes/config.yaml'",
        "env -S '--unset=FOO -- rm ~/.hermes/config.yaml'",
        "echo ~/.hermes/config.yaml | cat | xargs rm",
        "find ~/.hermes -name config.yaml | sort -u | xargs rm",
    ],
)
def test_off_mode_env_split_options_and_multistage_xargs_prompt(monkeypatch, command):
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "off")
    asked = []

    def prompt(_cmd, _desc, **_kwargs):
        asked.append(_cmd)
        return "deny"

    result = check_all_command_guards(command, "local", approval_callback=prompt)
    assert result["approved"] is False
    assert len(asked) == 1
