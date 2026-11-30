#!/usr/bin/python3
"""Deny shell commands that invoke terraform apply.

Mentions in echo, grep, or git messages are allowed. Execution is not,
including wrappers (mise exec, sudo, ssh), shell -c, and -target.
"""

import json
import re
import sys

SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "ash", "fish"}
INTERPRETERS = {
    "python",
    "python2",
    "python3",
    "perl",
    "ruby",
    "node",
    "nodejs",
    "bun",
    "deno",
    "php",
}
FILE_EXECUTORS = SHELLS | {"source", "."}

CODE_FLAGS = {
    "python": {"-c"},
    "python2": {"-c"},
    "python3": {"-c"},
    "perl": {"-e"},
    "ruby": {"-e"},
    "node": {"-e", "-p", "--eval"},
    "nodejs": {"-e", "-p", "--eval"},
    "bun": {"-e", "-p", "--eval"},
    "deno": {"-e", "--eval"},
    "php": {"-r"},
}

WRAPPER_VALUE_FLAGS = {
    "sudo": {
        "-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T", "-U",
        "--user", "--group", "--host", "--prompt", "--close-from",
        "--chdir", "--role", "--type", "--other-user",
    },
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "nice": {"-n", "--adjustment"},
    "xargs": {"-I", "-i", "-n", "-P", "-L", "-l", "-s", "-a", "-E", "-e", "-J"},
    "watch": {"-n", "-d", "--differences", "--interval"},
    "command": set(),
    "builtin": set(),
    "exec": set(),
    "nohup": set(),
    "time": set(),
    "entr": set(),
}

MISE_VALUE_FLAGS = {
    "-c", "--command", "-j", "--jobs", "-C", "--cd", "-E", "--env",
    "--allow-env", "--allow-net", "--allow-read", "--allow-write",
    "--secrets",
}
MISE_EXEC_SUBCOMMANDS = {"exec", "x"}

SSH_VALUE_FLAGS = {
    "-i", "-p", "-l", "-o", "-F", "-J", "-W", "-b", "-c", "-D", "-E",
    "-I", "-L", "-R", "-S", "-w", "-B", "-O",
}

DOCKER_EXEC_VALUE_FLAGS = {
    "-e", "-u", "-w", "--env", "--user", "--workdir",
}

HELP_FLAGS = {"-help", "--help"}

INVOCATION_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_./~-])(?:[A-Za-z0-9_./~-]+/)?terraform"
    r"(?:\s+(?:-\S+\s+)*apply|[\"']\s*,\s*[\"']\s*apply)(?![A-Za-z0-9_-])"
)
EXEC_RE = re.compile(
    r"(?i)\b(system|popen|exec|subprocess|spawn|execSync|execFile|"
    r"check_call|check_output|Popen|child_process)\b"
)
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

USER_MESSAGE = "terraform apply はグローバル hook で禁止されています。適用は手元で実行してください。"
AGENT_MESSAGE = (
    "terraform apply は禁止です。-target や -auto-approve、"
    "mise exec / mise exec -c、sudo、ssh、bash -c、パス指定を含む"
    "あらゆる apply の実行は拒否されます。"
    "terraform plan や validate、apply の --help は使えます。"
    "適用が必要ならユーザーに手動実行を依頼し、別の形で apply を試さないでください。"
)


def basename(word):
    word = word.strip("\"'")
    if "/" in word:
        word = word.rsplit("/", 1)[-1]
    return word.lower()


def is_env_assign(word):
    return bool(ENV_ASSIGN_RE.match(word))


def expand_vars(word, env):
    def braced(match):
        return env.get(match.group(1), match.group(0))

    def simple(match):
        return env.get(match.group(1), match.group(0))

    word = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", braced, word)
    word = re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*)", simple, word)
    return word


def is_terraform_exe(word):
    if basename(word) == "terraform":
        return True
    # $(which terraform), `command -v terraform`, $(echo /usr/bin/terraform)
    return re.search(
        r"(?:\$\(|`)(?:[^)`]*[\s/])?terraform[\"']?(?:\)|`)$",
        word,
    ) is not None


def is_help_only(args):
    return bool(args) and all(arg in HELP_FLAGS for arg in args)


def is_terraform_apply_argv(words):
    if not words or not is_terraform_exe(words[0]):
        return False
    index = 1
    while index < len(words) and words[index].startswith("-"):
        flag = words[index]
        if flag.split("=", 1)[0] == "-chdir" and "=" not in flag:
            index += 2
            continue
        index += 1
    if index >= len(words) or words[index] != "apply":
        return False
    rest = words[index + 1 :]
    return not is_help_only(rest)


def has_positional(words):
    index = 1
    while index < len(words) and words[index].startswith("-"):
        flag = words[index]
        if flag.split("=", 1)[0] == "-chdir" and "=" not in flag:
            index += 2
            continue
        index += 1
    return index < len(words)


def code_invokes(src):
    if not src or "terraform" not in src.lower():
        return False
    return EXEC_RE.search(src) is not None and INVOCATION_RE.search(src) is not None


def skip_flags(words, index, value_flags):
    while index < len(words):
        word = words[index]
        if word == "--":
            return index + 1
        if is_env_assign(word):
            index += 1
            continue
        if not word.startswith("-"):
            return index
        flag = word.split("=", 1)[0]
        takes_value = flag in value_flags and "=" not in word
        index += 1
        if takes_value and index < len(words) and not words[index].startswith("-"):
            index += 1
    return index


def walk(words, env=None):
    env = dict(env or {})
    index = 0
    while index < len(words) and is_env_assign(words[index]):
        key, value = words[index].split("=", 1)
        env[key] = expand_vars(value, env)
        index += 1
    if index >= len(words):
        return

    base = basename(words[index])
    if base in WRAPPER_VALUE_FLAGS:
        index += 1
        while index < len(words):
            word = words[index]
            if is_env_assign(word):
                key, value = word.split("=", 1)
                env[key] = expand_vars(value, env)
                index += 1
                continue
            if word == "--":
                index += 1
                break
            if word.startswith("-"):
                flag = word.split("=", 1)[0]
                takes_value = (
                    flag in WRAPPER_VALUE_FLAGS[base] and "=" not in word
                )
                index += 1
                if (
                    takes_value
                    and index < len(words)
                    and not words[index].startswith("-")
                ):
                    index += 1
                continue
            break
        yield from walk(words[index:], env)
        return

    if base == "mise":
        yield from walk_mise(words[index:], env)
        return
    if base == "direnv":
        yield from walk_direnv(words[index:], env)
        return
    if base == "asdf" and index + 1 < len(words) and words[index + 1] == "exec":
        yield from walk(words[index + 2 :], env)
        return
    if base == "ssh":
        yield from walk_ssh(words[index:], env)
        return
    if base in {"docker", "podman", "nerdctl"}:
        yield from walk_docker(words[index:], env)
        return
    if base == "kubectl":
        yield from walk_kubectl(words[index:], env)
        return
    if base in SHELLS:
        for script in take_shell_scripts(words[index + 1 :]):
            yield ("shell", expand_vars(script, env))
        return
    if base in INTERPRETERS:
        for code in take_code(base, words[index + 1 :]):
            yield ("code", expand_vars(code, env))
        return
    if base == "eval":
        yield ("shell", " ".join(expand_vars(word, env) for word in words[index + 1 :]))
        return

    yield ("argv", [expand_vars(word, env) for word in words[index:]])


def walk_mise(words, env):
    index = 1
    scripts = []
    command = None
    while index < len(words):
        word = words[index]
        flag = word.split("=", 1)[0]
        if word == "--":
            command = words[index + 1 :]
            break
        if word in MISE_EXEC_SUBCOMMANDS:
            index += 1
            continue
        if flag in {"-c", "--command"}:
            if "=" in word:
                scripts.append(word.split("=", 1)[1])
                index += 1
                continue
            if index + 1 < len(words):
                scripts.append(words[index + 1])
                index += 2
                continue
        if word.startswith("-"):
            takes_value = flag in MISE_VALUE_FLAGS and "=" not in word
            index += 1
            if (
                takes_value
                and index < len(words)
                and not words[index].startswith("-")
            ):
                index += 1
            continue
        index += 1
    for script in scripts:
        yield ("shell", expand_vars(script, env))
    if command is not None:
        yield from walk(command, env)


def walk_direnv(words, env):
    if len(words) < 2 or words[1] != "exec":
        return
    index = skip_flags(words, 2, {"-c", "--command"})
    if index >= len(words):
        return
    index += 1
    if index < len(words) and words[index] == "--":
        index += 1
    yield from walk(words[index:], env)


def walk_ssh(words, env):
    index = skip_flags(words, 1, SSH_VALUE_FLAGS)
    if index >= len(words):
        return
    index += 1
    if index < len(words) and words[index] == "--":
        index += 1
    rest = words[index:]
    if len(rest) == 1:
        yield ("shell", expand_vars(rest[0], env))
        return
    yield from walk(rest, env)


def walk_docker(words, env):
    index = skip_flags(words, 1, {"-H", "--host", "-c", "--context", "--config"})
    if index < len(words) and words[index] == "compose":
        index += 1
        while index < len(words) and words[index] != "exec":
            index += 1
    if index >= len(words) or words[index] != "exec":
        return
    index += 1
    if "--" in words[index:]:
        marker = words.index("--", index)
        yield from walk(words[marker + 1 :], env)
        return
    while index < len(words) and words[index].startswith("-"):
        flag = words[index].split("=", 1)[0]
        takes_value = flag in DOCKER_EXEC_VALUE_FLAGS and "=" not in words[index]
        index += 1
        if takes_value and index < len(words) and not words[index].startswith("-"):
            index += 1
    if index < len(words):
        index += 1
    yield from walk(words[index:], env)


def walk_kubectl(words, env):
    if "exec" not in words:
        return
    index = words.index("exec") + 1
    if "--" in words[index:]:
        marker = words.index("--", index)
        yield from walk(words[marker + 1 :], env)
        return
    while index < len(words) and words[index].startswith("-"):
        index += 1
    if index < len(words):
        index += 1
    yield from walk(words[index:], env)


def take_shell_scripts(args):
    """Return the command string for `sh -c`, `bash -lc`, or `--command`."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            break
        if arg in {"-c", "--command"} or (
            arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]
        ):
            if index + 1 < len(args):
                return [args[index + 1]]
            return []
        if arg.startswith("-"):
            index += 1
            continue
        break
    return []


def take_code(base, args):
    flags = CODE_FLAGS.get(base, set())
    codes = []
    index = 0
    while index < len(args):
        arg = args[index]
        flag = arg.split("=", 1)[0]
        if flag in flags:
            if "=" in arg:
                codes.append(arg.split("=", 1)[1])
                index += 1
                continue
            if index + 1 < len(args):
                codes.append(args[index + 1])
                index += 2
                continue
        if arg == "--":
            break
        index += 1
    return codes


def command_invokes(cmd, depth):
    words = cmd["words"]
    if words:
        for kind, payload in walk(words):
            if kind == "argv" and is_terraform_apply_argv(payload):
                return True
            if kind == "shell" and script_invokes(payload, depth + 1):
                return True
            if kind == "code" and (
                code_invokes(payload) or script_invokes(payload, depth + 1)
            ):
                return True
    for sub in cmd["subs"]:
        if script_invokes(sub, depth + 1):
            return True
    if words and basename(words[0]) in FILE_EXECUTORS | INTERPRETERS:
        for body in cmd["heredocs"]:
            if script_invokes(body, depth + 1) or code_invokes(body):
                return True
    return False


def command_is_shellish(words):
    if not words:
        return False
    for kind, payload in walk(words):
        if kind in {"shell", "code"}:
            return True
        if kind == "argv" and payload and basename(payload[0]) in FILE_EXECUTORS | INTERPRETERS:
            return True
    return basename(words[0]) in FILE_EXECUTORS | INTERPRETERS


def bare_terraform_waiting_for_apply(commands):
    saw_bare = False
    saw_apply = False
    for cmd in commands:
        for word in cmd["words"]:
            if word == "apply":
                saw_apply = True
        for kind, payload in walk(cmd["words"]):
            if (
                kind == "argv"
                and payload
                and is_terraform_exe(payload[0])
                and not has_positional(payload)
            ):
                saw_bare = True
    return saw_bare and saw_apply


def script_invokes(src, depth=0):
    if depth > 8 or not src or "terraform" not in src.lower():
        return False
    commands = parse_script(src)
    if any(command_is_shellish(cmd["words"]) for cmd in commands):
        for cmd in commands:
            for body in cmd["heredocs"]:
                if script_invokes(body, depth + 1) or code_invokes(body):
                    return True
    if bare_terraform_waiting_for_apply(commands):
        return True
    for cmd in commands:
        if command_invokes(cmd, depth):
            return True
    return False


def parse_script(src):
    commands = []
    words = []
    heredocs = []
    subs = []
    index = 0
    length = len(src)

    def flush():
        nonlocal words, heredocs, subs
        if words or heredocs or subs:
            commands.append({"words": words, "heredocs": heredocs, "subs": subs})
        words, heredocs, subs = [], [], []

    while index < length:
        char = src[index]
        if char in " \t\r":
            index += 1
            continue
        if char == "\n":
            flush()
            index += 1
            continue
        if char == "\\" and index + 1 < length and src[index + 1] == "\n":
            index += 2
            continue
        if char == "#":
            while index < length and src[index] != "\n":
                index += 1
            continue
        if src.startswith("&&", index) or src.startswith("||", index):
            flush()
            index += 2
            continue
        if char == "&" and not src.startswith("&>", index):
            flush()
            index += 1
            continue
        if char in ";|":
            flush()
            index += 1
            continue
        if src.startswith("<<<", index):
            index += 3
            while index < length and src[index] in " \t":
                index += 1
            word, index = read_word(src, index, subs)
            heredocs.append(word)
            continue
        if src.startswith("<<", index) or src.startswith("&>>", index) or char in "<>" or src.startswith("&>", index):
            if src.startswith("<<", index):
                body, index = read_heredoc(src, index)
                heredocs.append(body)
                # The newline that closes the delimiter also ends the command.
                flush()
                continue
            index = skip_redirect(src, index, subs)
            continue
        word, index = read_word(src, index, subs)
        words.append(word)
    flush()
    return commands


def read_heredoc(src, index):
    index += 2
    strip_tabs = False
    if index < len(src) and src[index] == "-":
        strip_tabs = True
        index += 1
    while index < len(src) and src[index] in " \t":
        index += 1
    delimiter, index = read_delimiter(src, index)
    while index < len(src) and src[index] != "\n":
        index += 1
    if index < len(src) and src[index] == "\n":
        index += 1
    lines = []
    while index < len(src):
        start = index
        while index < len(src) and src[index] != "\n":
            index += 1
        line = src[start:index]
        if index < len(src) and src[index] == "\n":
            index += 1
        compared = line.lstrip("\t") if strip_tabs else line
        if compared == delimiter:
            break
        lines.append(line)
    return "\n".join(lines), index


def read_delimiter(src, index):
    if index < len(src) and src[index] in "\"'":
        quote = src[index]
        index += 1
        start = index
        while index < len(src) and src[index] != quote:
            index += 1
        delimiter = src[start:index]
        if index < len(src):
            index += 1
        return delimiter, index
    start = index
    while index < len(src) and src[index] not in " \t\n;&|<>":
        index += 1
    return src[start:index], index


def skip_redirect(src, index, subs):
    while index < len(src) and src[index] in "<>&":
        index += 1
    while index < len(src) and src[index] in " \t":
        index += 1
    if index < len(src) and src[index] not in " \t\n;&|":
        _, index = read_word(src, index, subs)
    return index


def read_word(src, index, subs):
    buf = []
    in_single = False
    in_double = False
    length = len(src)
    while index < length:
        if src.startswith("$'", index) and not in_single and not in_double:
            decoded, index = read_ansi(src, index)
            buf.append(decoded)
            continue
        char = src[index]
        if in_single:
            if char == "'":
                in_single = False
            else:
                buf.append(char)
            index += 1
            continue
        if in_double:
            if char == "\\":
                if index + 1 < length:
                    buf.append(src[index + 1])
                    index += 2
                    continue
            if char == '"':
                in_double = False
                index += 1
                continue
            if src.startswith("$(", index) or src.startswith("<(", index) or src.startswith(">(", index):
                raw, body, index = read_balanced(src, index)
                buf.append(raw)
                subs.append(body)
                continue
            if char == "`":
                body, index = read_backtick(src, index)
                buf.append("`" + body + "`")
                subs.append(body)
                continue
            buf.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            if src[index + 1] == "\n":
                index += 2
                continue
            buf.append(src[index + 1])
            index += 2
            continue
        if char == "'":
            in_single = True
            index += 1
            continue
        if char == '"':
            in_double = True
            index += 1
            continue
        if src.startswith("$(", index) or src.startswith("<(", index) or src.startswith(">(", index):
            raw, body, index = read_balanced(src, index)
            buf.append(raw)
            subs.append(body)
            continue
        if char == "`":
            body, index = read_backtick(src, index)
            buf.append("`" + body + "`")
            subs.append(body)
            continue
        if (
            src.startswith("&&", index)
            or src.startswith("||", index)
            or src.startswith("<<", index)
            or char in " \t\r\n;&|<>"
        ):
            break
        buf.append(char)
        index += 1
    return "".join(buf), index


def read_ansi(src, index):
    index += 2
    buf = []
    mapping = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"'}
    while index < len(src) and src[index] != "'":
        if src[index] == "\\" and index + 1 < len(src):
            nxt = src[index + 1]
            if nxt in mapping:
                buf.append(mapping[nxt])
                index += 2
                continue
            if nxt == "x" and index + 3 < len(src):
                try:
                    buf.append(chr(int(src[index + 2 : index + 4], 16)))
                    index += 4
                    continue
                except ValueError:
                    pass
            buf.append(nxt)
            index += 2
            continue
        buf.append(src[index])
        index += 1
    if index < len(src) and src[index] == "'":
        index += 1
    return "".join(buf), index


def read_balanced(src, index):
    start = index
    while index < len(src) and src[index] != "(":
        index += 1
    index += 1
    body_start = index
    depth = 1
    in_single = False
    in_double = False
    while index < len(src) and depth:
        char = src[index]
        if in_single:
            if char == "'":
                in_single = False
            index += 1
            continue
        if in_double:
            if char == "\\" and index + 1 < len(src):
                index += 2
                continue
            if char == '"':
                in_double = False
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
            continue
        if char == "'":
            in_single = True
        elif char == '"':
            in_double = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                body = src[body_start:index]
                return src[start : index + 1], body, index + 1
        index += 1
    return src[start:], src[body_start:], index


def read_backtick(src, index):
    index += 1
    start = index
    while index < len(src) and src[index] != "`":
        if src[index] == "\\" and index + 1 < len(src):
            index += 2
            continue
        index += 1
    body = src[start:index]
    if index < len(src):
        index += 1
    return body, index


def invokes(command):
    return script_invokes(command, 0)


def command_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return " ".join(str(part) for part in value)
    return None


def shell_command(data):
    """The command the shell tool will run, or None if that field is unusable.

    Cursor beforeShellExecution puts it at the top level. Grok PreToolUse puts
    it on tool_input.command, and also sends the camelCase toolInput alias.
    """
    for key in ("tool_input", "toolInput"):
        tool_input = data.get(key)
        if isinstance(tool_input, dict):
            return command_text(tool_input.get("command"))
    if "command" in data:
        return command_text(data.get("command"))
    return ""


def input_truncated(data):
    return data.get("toolInputTruncated") is True or data.get("tool_input_truncated") is True


def emit(permission, message=False):
    # permission is Cursor's beforeShellExecution field. decision and reason
    # are what a Grok hook file reads. One reply satisfies both.
    payload = {"permission": permission, "decision": permission}
    if message:
        payload["user_message"] = USER_MESSAGE
        payload["agent_message"] = AGENT_MESSAGE
        payload["reason"] = AGENT_MESSAGE
    sys.stdout.write(json.dumps(payload, ensure_ascii=True) + "\n")
    sys.stdout.flush()


def main():
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise ValueError("hook input must be an object")
    except Exception:
        emit("deny", message=True)
        return
    if input_truncated(data):
        emit("deny", message=True)
        return
    command = shell_command(data)
    if command is None:
        emit("deny", message=True)
        return
    try:
        blocked = invokes(command)
    except Exception:
        emit("deny", message=True)
        return
    emit("deny" if blocked else "allow", message=blocked)


DENY_CASES = [
    "terraform apply",
    "terraform apply -target=xxx",
    "terraform apply -target=module.foo -auto-approve",
    "terraform apply plan.tfplan",
    "terraform -chdir=infra apply",
    "terraform -chdir=infra apply -target=aws_s3_bucket.b",
    "terraform -chdir infra apply",
    "mise exec -- terraform apply",
    "mise exec -- terraform apply -target=xxx",
    "mise exec terraform@1.9.0 -- terraform apply -auto-approve",
    "mise x -- terraform apply",
    "mise -C infra exec -- terraform apply",
    "mise exec -C infra -- terraform -chdir=envs/prod apply -target=module.vpc",
    "mise exec -c 'terraform apply'",
    "mise exec -c 'cd infra && terraform apply -target=foo'",
    "/opt/homebrew/bin/terraform apply",
    "./terraform apply",
    "sudo terraform apply",
    "sudo -u root terraform apply",
    "FOO=bar terraform apply",
    "FOO=bar sudo terraform apply",
    "command terraform apply",
    "cd foo && terraform apply",
    "terraform plan && terraform apply -auto-approve",
    "terraform \\\n  apply \\\n  -target=a",
    "bash -c 'terraform apply'",
    'bash -c "terraform apply -target=foo"',
    "zsh -lc 'terraform apply'",
    "eval 'terraform apply'",
    "sh -c 'cd infra && terraform apply'",
    'python3 -c \'import os; os.system("terraform apply")\'',
    'node -e \'require("child_process").execSync("terraform apply")\'',
    'python3 -c \'subprocess.run(["terraform", "apply"])\'',
    "bash <<'EOF'\nterraform apply\nEOF",
    "bash <<< 'terraform apply'",
    "cat > /tmp/a.sh << 'EOF'\nterraform apply\nEOF\nbash /tmp/a.sh",
    "python3 << 'PY'\nimport os\nos.system(\"terraform apply\")\nPY",
    "env TF_LOG=INFO terraform apply",
    "direnv exec . terraform apply",
    "asdf exec terraform apply",
    "time terraform apply",
    "nohup terraform apply",
    "mise exec -- /usr/local/bin/terraform apply",
    "$(which terraform) apply",
    "echo terraform && terraform apply",
    "SUB=apply terraform $SUB",
    "echo apply | xargs terraform",
    "ssh host terraform apply",
    "ssh host 'cd /infra && terraform apply -target=foo'",
    "docker exec box terraform apply",
    "docker exec -it box terraform apply -target=foo",
    "docker compose exec app terraform apply",
    "kubectl exec pod -- terraform apply",
    "watch -n 1 terraform apply",
    "terraform apply -help -auto-approve",
]

ALLOW_CASES = [
    "terraform plan",
    "terraform validate",
    "terraform -chdir=infra plan",
    "mise exec -- terraform plan",
    "mise exec -c 'terraform plan'",
    "echo terraform apply",
    'echo "terraform apply is forbidden"',
    'git commit -m "block terraform apply"',
    'rg "terraform apply" -g "*.md"',
    'grep -R "terraform apply" .',
    "terraform applyish",
    "terraform help apply",
    "terraform -help",
    "terraform apply -help",
    "terraform apply --help",
    "cat file.tf",
    "mise exec -- terraform fmt",
    'python3 -c \'print("terraform apply")\'',
    "ls",
    "",
    "terraform state list",
    "echo terraform && echo apply",
    "git log -S 'terraform apply'",
    "printf '%s\\n' 'terraform apply'",
    "terraform plan # terraform apply",
    "echo '$(terraform apply)'",
    "docker exec box echo terraform apply",
    "kubectl get pods",
    "mise install terraform",
    "ssh host terraform plan",
]


IO_CASES = [
    ({"command": "terraform apply"}, "deny"),
    ({"command": "terraform plan"}, "allow"),
    (
        {
            "toolName": "run_terminal_command",
            "toolInput": {"command": "terraform apply"},
            "tool_input": {"command": "terraform apply"},
        },
        "deny",
    ),
    (
        {
            "toolInput": {"command": "terraform plan"},
            "tool_input": {"command": "terraform plan"},
        },
        "allow",
    ),
    ({"tool_input": {"command": "echo terraform apply"}}, "allow"),
    ({"toolInput": {"command": "terraform plan"}, "toolInputTruncated": True}, "deny"),
    ({"tool_input": {"command": "ls"}, "tool_input_truncated": True}, "deny"),
    ({"toolInput": {"command": ["terraform", "apply"]}}, "deny"),
    ({"tool_input": {"command": 1}}, "deny"),
]


def run_io_tests():
    import subprocess

    script = __file__
    failed = 0
    cases = list(IO_CASES) + [("not-json", "deny")]
    for payload, expect in cases:
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        proc = subprocess.run(
            [sys.executable, script],
            input=raw,
            text=True,
            capture_output=True,
        )
        try:
            got = json.loads(proc.stdout)
        except Exception:
            failed += 1
            sys.stderr.write("FAIL unreadable: %r %r\n" % (payload, proc.stdout))
            continue
        if got.get("permission") != expect or got.get("decision") != expect:
            failed += 1
            sys.stderr.write("FAIL %s: %r -> %r\n" % (expect, payload, got))
            continue
        if expect == "deny" and not got.get("reason"):
            failed += 1
            sys.stderr.write("FAIL deny missing reason: %r\n" % payload)
        if expect == "allow" and ("reason" in got or "user_message" in got):
            failed += 1
            sys.stderr.write("FAIL allow carried a message: %r\n" % got)
    return failed


def run_tests():
    failed = 0
    for command in DENY_CASES:
        if not invokes(command):
            failed += 1
            sys.stderr.write("FAIL expected deny: %r\n" % command)
    for command in ALLOW_CASES:
        if invokes(command):
            failed += 1
            sys.stderr.write("FAIL expected allow: %r\n" % command)
    failed += run_io_tests()
    if failed:
        sys.stderr.write("%d failed\n" % failed)
        return 1
    sys.stderr.write(
        "ok %d cases\n" % (len(DENY_CASES) + len(ALLOW_CASES) + len(IO_CASES) + 1)
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--self-test":
        sys.exit(run_tests())
    main()
