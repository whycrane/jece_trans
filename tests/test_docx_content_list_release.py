import re
import shlex
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
ACTIVE_DOCS = (
    "README.md",
    "docs/DOCKPILOT_DEPLOYMENT.md",
    "AGENTS.md",
    "CLAUDE.md",
)
OPERATOR_DOCS = ("README.md", "docs/DOCKPILOT_DEPLOYMENT.md")

_SETTING_NAME = r"[A-Z][A-Z0-9_-]*"
_AUTH_FIELD_NAME = re.compile(
    r"^(?:[A-Z0-9]+[_-])*(?:PASSWORD|API[_-]?KEY|SECRET|TOKEN)$",
    re.IGNORECASE,
)
_BIND_DN_FIELD_NAME = re.compile(
    r"^(?:LDAP[_-])?BIND[_-]DN$",
    re.IGNORECASE,
)
_QUOTED_OR_PLAIN_VALUE = (
    r'''(?:"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'|[^#\n]+?)'''
)
_SENSITIVE_LINE_ASSIGNMENT = re.compile(
    rf"""^\s*(?:-\s*)?(?:export\s+)?[\"'`]?
    (?P<name>{_SETTING_NAME})[\"'`]?\s*[:=]\s*
    (?P<value>{_QUOTED_OR_PLAIN_VALUE})(?:\s+\#.*)?\s*$""",
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
_SENSITIVE_MAPPING_ASSIGNMENT = re.compile(
    rf"""(?:[{{,])\s*[\"']?(?P<name>{_SETTING_NAME})[\"']?\s*:\s*
    (?P<value>"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'|[^,}}\n]+)""",
    re.IGNORECASE | re.VERBOSE,
)
_SENSITIVE_CLI_ARGUMENT = re.compile(
    rf"""(?:^|\s)--(?P<name>{_SETTING_NAME})
    (?:\s*=\s*|\s+)(?P<value>"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'|[^\s#]+)""",
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
_LDAP_URL = re.compile(
    r"(?<![A-Za-z0-9_])ldaps?://"
    r"(?P<host>\[[^\]\s/]+\]|<[^>\s/]+>|[^\s/:,;`\"']+)"
    r"(?::\d+)?",
    re.IGNORECASE,
)
_LDAP_DN_COMPONENT = re.compile(
    r"(?<![A-Za-z0-9_])(?P<name>CN|OU|DC)\s*=\s*"
    r'''(?P<value>"(?:\\.|[^"\n])*"|'(?:\\.|[^'\n])*'|<[^>\n]+>|[^,\s"'`;\n]+)''',
    re.IGNORECASE,
)
_RAW_MODEL_ENVELOPE = re.compile(
    r"(?:^|[,{\s-])[\"']?"
    r"(?P<name>choices|tool_calls|reasoning_content|raw_response|raw_model_response)"
    r"[\"']?\s*[:=]",
    re.IGNORECASE | re.MULTILINE,
)
_ENV_FILENAME = r"(?:\./)?\.env\.dockpilot"
_ENV_PATH = rf'''(?:["'`]?{_ENV_FILENAME}["'`]?)(?![A-Za-z0-9_.-])'''
_MANUAL_ENV_ACTION = re.compile(
    rf"(?:(?:手工|手动|直接)\s*(?:新建|创建|编辑|维护|编写|填写|修改)|新建)"
    rf"[^。；\n]{{0,24}}?{_ENV_PATH}"
)
_DOC_TOKEN = re.compile(
    r"(?<![A-Za-z])DOCX?(?![A-Za-z])",
    re.IGNORECASE,
)
_MINERU_TOKEN = re.compile(r"MinerU(?:_api)?", re.IGNORECASE)
_DOCUMENT_IR_TOKEN = re.compile(r"`?DocumentIR`?", re.IGNORECASE)
_DOC_TO_MINERU_ACTION = re.compile(
    r"调用|使用|依赖|交给|交由|提交(?:给|至)?|发送(?:给|至)?|送(?:给|入)|"
    r"进入|通过|由|借助|经过|经由|用于|→|->"
)
_MINERU_TO_DOC_ACTION = re.compile(r"解析|处理|接收|读取|翻译|负责|用于")
_MINERU_TO_IR_ACTION = re.compile(
    r"建立|生成|构建|创建|产生|输出|返回|形成|组装|产出|"
    r"转换(?:为|成)?|转(?:为|成)|投影(?:为|成)?"
)
_ARCHITECTURE_ACTION = re.compile(
    rf"(?:{_MINERU_TO_IR_ACTION.pattern}|{_DOC_TO_MINERU_ACTION.pattern}|"
    rf"{_MINERU_TO_DOC_ACTION.pattern})"
)
_ARCHITECTURE_SUBJECT = re.compile(
    r"(?P<doc>(?<![A-Za-z])DOCX?(?![A-Za-z]))|"
    r"(?P<mineru>MinerU(?:_api)?)|"
    r"(?P<local>(?:本地\s*)?(?:adapter|writer))|"
    r"(?P<pdf>(?<![A-Za-z])PDF(?![A-Za-z]))",
    re.IGNORECASE,
)
_PARALLEL_PDF_DOCX_MAPPING = re.compile(
    r"PDF\s*与\s*DOCX?\s*分别\s*"
    r"(?:通过|借助|经过|经由|使用)\s*"
    r"MinerU\s*与\s*(?:本地\s*)?adapter\s*解析",
    re.IGNORECASE,
)


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _strip_markdown_leaders(raw_line: str) -> str:
    line = raw_line.lstrip()
    while line:
        if line.startswith(">"):
            line = line[1:].lstrip()
            continue
        bullet = re.match(r"(?:[-*+]|\d+[.)])\s+", line)
        if bullet is None:
            break
        line = line[bullet.end() :].lstrip()
    return line


def _normalize_document_line(raw_line: str) -> str:
    line = _strip_markdown_leaders(raw_line)
    if re.match(r"^\$\s+", line):
        line = re.sub(r"^\$\s+", "", line, count=1)
    return line


def _normalized_document_text(text: str) -> str:
    return "\n".join(_normalize_document_line(line) for line in text.splitlines())


def _is_sensitive_field_name(name: str) -> bool:
    return _AUTH_FIELD_NAME.fullmatch(name.strip("'\"`")) is not None


def _is_bind_dn_field_name(name: str) -> bool:
    return _BIND_DN_FIELD_NAME.fullmatch(name.strip("'\"`")) is not None


def _strip_outer_quotes(value: str) -> str:
    normalized = value.strip().rstrip(",;}").strip()
    if (
        len(normalized) >= 2
        and normalized[0] in "'\"`"
        and normalized[-1] == normalized[0]
    ):
        return normalized[1:-1].strip()
    return normalized


def _is_safe_placeholder(value: str) -> bool:
    normalized = _strip_outer_quotes(value)
    return bool(
        not normalized
        or re.fullmatch(r"\*{4,}", normalized)
        or re.fullmatch(r"<[A-Za-z][A-Za-z0-9_.:/-]*>", normalized)
        or re.fullmatch(r"\$\{?[A-Z][A-Z0-9_]*\}?", normalized)
        or normalized.upper()
        in {"REDACTED", "[REDACTED]", "MASKED", "[MASKED]", "GENERATED"}
    )


def _is_safe_bind_dn(value: str) -> bool:
    normalized = _strip_outer_quotes(value)
    if _is_safe_placeholder(normalized):
        return True
    components = [component.strip() for component in normalized.split(",")]
    if not components:
        return False
    for component in components:
        match = re.fullmatch(
            r"(?:CN|OU|DC)\s*=\s*(?P<value>.+)",
            component,
            re.IGNORECASE,
        )
        if match is None or not _is_safe_placeholder(match.group("value")):
            return False
    return True


def _real_sensitive_examples(text: str) -> list[str]:
    normalized_text = _normalized_document_text(text)
    findings = []
    for pattern in (_SENSITIVE_LINE_ASSIGNMENT, _SENSITIVE_MAPPING_ASSIGNMENT):
        for match in pattern.finditer(normalized_text):
            name = match.group("name")
            value = match.group("value")
            if _is_sensitive_field_name(name) and not _is_safe_placeholder(value):
                findings.append(match.group(0).strip())
            elif _is_bind_dn_field_name(name) and not _is_safe_bind_dn(value):
                findings.append(match.group(0).strip())
    for name, value, assignment in _shell_assignment_candidates(normalized_text):
        if _is_sensitive_field_name(name) and not _is_safe_placeholder(value):
            findings.append(assignment)
        elif _is_bind_dn_field_name(name) and not _is_safe_bind_dn(value):
            findings.append(assignment)
    for match in _SENSITIVE_CLI_ARGUMENT.finditer(normalized_text):
        if _is_sensitive_field_name(match.group("name")) and not _is_safe_placeholder(
            match.group("value")
        ):
            findings.append(match.group(0).strip())
    for match in _LDAP_URL.finditer(normalized_text):
        if match.group("host").casefold() != "<ldap-host>":
            findings.append(match.group(0))
    for match in _LDAP_DN_COMPONENT.finditer(normalized_text):
        if not _is_safe_placeholder(match.group("value")):
            findings.append(match.group(0).strip())
    findings.extend(
        match.group(0).strip()
        for match in _RAW_MODEL_ENVELOPE.finditer(normalized_text)
    )
    findings.extend(
        match.group(0)
        for pattern in (
            re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
            re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}\b", re.IGNORECASE),
        )
        for match in pattern.finditer(normalized_text)
    )
    return findings


def _is_explicitly_negated(prefix: str) -> bool:
    tail = re.split(r"[，,。！？；\n]", prefix)[-1][-72:].rstrip()
    if re.search(
        r"(?:不能不|不可不|不得不|无法不|难以不|不(?:仅|只)|未(?:仅|只))"
        r"\s*(?:再|直接|主动|负责|参与|将结果)?\s*$",
        tail,
    ):
        return False
    if re.search(
        r"(?:并非|不是|未必|非)\s*[^，,。！？；\n]{0,48}"
        r"(?:绝不|不要|不得|不会|没有|从不|从未|不|未|禁止|不可)"
        r"\s*(?:再|直接|主动|负责|参与|将结果)?\s*$",
        tail,
    ):
        return False
    if re.search(
        r"(?:绝不|不要|不得|不会|没有|从不|从未|不|未|禁止|不可|"
        r"严禁|切勿|请勿|无需|无须)"
        r"\s*(?:再|直接|主动|负责|参与|将结果)?\s*$",
        tail,
    ):
        return True
    return bool(
        re.search(r"(?:^|\s)(?:并非|不是)\s+[^，,。！？；\n]{1,48}$", tail)
    )


def _shell_tokens(command: str) -> list[str] | None:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;<>")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return None


def _skip_shell_wrapper_options(
    tokens: list[str], index: int, wrapper: str
) -> int | None:
    declaration_option_chars = {
        "export": set("fnp"),
        "readonly": set("aAfp"),
        "declare": set("aAfFgiIlnprtux"),
        "typeset": set("aAfFgiIlnprtux"),
    }
    env_options_without_value = {
        "-i",
        "--ignore-environment",
        "-0",
        "--null",
    }
    env_options_with_value = {
        "-u",
        "--unset",
        "-C",
        "--chdir",
        "-S",
        "--split-string",
    }
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if wrapper == "env":
            if token in env_options_without_value:
                index += 1
                continue
            if token in env_options_with_value:
                if index + 1 >= len(tokens):
                    return None
                index += 2
                continue
            if re.fullmatch(r"-(?:u|C|S).+", token) or re.fullmatch(
                r"--(?:unset|chdir|split-string)=.+",
                token,
            ):
                index += 1
                continue
            if token.startswith("-"):
                return None
        elif token.startswith(("-", "+")):
            option_chars = declaration_option_chars[wrapper]
            if len(token) == 1 or not set(token[1:]) <= option_chars:
                return None
            index += 1
            continue
        break
    return index


def _shell_assignment_candidates(text: str) -> list[tuple[str, str, str]]:
    candidates = []
    assignment_pattern = re.compile(
        r"^(?P<name>[A-Za-z][A-Za-z0-9_-]*)=(?P<value>.*)$"
    )
    wrappers = {"export", "readonly", "declare", "typeset", "env"}
    for line in text.splitlines():
        tokens = _shell_tokens(line)
        if not tokens:
            continue
        wrapper = tokens[0].casefold() if tokens[0].casefold() in wrappers else None
        index = 1 if wrapper is not None else 0
        if wrapper is not None:
            index = _skip_shell_wrapper_options(tokens, index, wrapper)
            if index is None:
                for token in tokens[1:]:
                    match = assignment_pattern.fullmatch(token)
                    if match is not None:
                        candidates.append(
                            (match.group("name"), match.group("value"), token)
                        )
                continue
        while index < len(tokens):
            match = assignment_pattern.fullmatch(tokens[index])
            if match is None:
                break
            candidates.append(
                (match.group("name"), match.group("value"), tokens[index])
            )
            index += 1
    return candidates


def _looks_like_shell_command(line: str) -> bool:
    tokens = _shell_tokens(line)
    if not tokens:
        return "prepare_dockpilot_env.py" in line
    initial_executable = tokens[0].replace("\\", "/").rsplit("/", 1)[-1]
    if initial_executable in {"sudo", "command", "env", "sh", "bash", "zsh"}:
        return True
    while tokens and tokens[0] in {"sudo", "command"}:
        tokens = tokens[1:]
    if not tokens:
        return False
    executable = tokens[0].replace("\\", "/").rsplit("/", 1)[-1]
    script_index = next(
        (
            index
            for index, token in enumerate(tokens)
            if token.strip("`'\"").replace("\\", "/").endswith(
                "scripts/prepare_dockpilot_env.py"
            )
        ),
        None,
    )
    if script_index is not None:
        return bool(
            script_index == 0
            or executable
            in {"python", "python3", "uv", "poetry", "pipenv", "env", "bash", "sh"}
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0])
        )
    return executable in {
        "prepare_dockpilot_env.py",
        "cp",
        "touch",
        "mv",
        "install",
        "truncate",
        "echo",
        "printf",
        "cat",
        "tee",
        "sed",
        "perl",
        "vi",
        "vim",
        "nvim",
        "nano",
        "emacs",
        "code",
        "subl",
        "sublime",
        "dd",
        ":",
    }


def _document_commands(text: str) -> list[str]:
    commands = []
    continuation = []
    fence_character = None
    fence_length = 0
    for raw_line in text.splitlines():
        markdown_line = _strip_markdown_leaders(raw_line)
        fence = re.match(r"(?P<marker>`{3,}|~{3,})", markdown_line)
        if fence is not None:
            marker = fence.group("marker")
            if fence_character is None:
                fence_character = marker[0]
                fence_length = len(marker)
            elif marker[0] == fence_character and len(marker) >= fence_length:
                if continuation:
                    commands.append(" ".join(continuation))
                    continuation = []
                fence_character = None
                fence_length = 0
            continue

        indented_code = raw_line.startswith("    ") or raw_line.startswith("\t")
        prompted = re.match(r"^\$\s+", markdown_line) is not None
        stripped = re.sub(r"^\$\s+", "", markdown_line, count=1).strip()
        if not stripped or stripped.startswith("#"):
            continue
        is_command = bool(
            fence_character is not None
            or indented_code
            or prompted
            or continuation
            or _looks_like_shell_command(stripped)
        )
        if not is_command:
            continue
        if stripped.endswith("\\"):
            continuation.append(stripped[:-1].rstrip())
            continue
        if continuation:
            stripped = " ".join((*continuation, stripped))
            continuation = []
        commands.append(stripped)
    if continuation:
        commands.append(" ".join(continuation))
    return commands


def _is_generator_help_command(command: str) -> bool:
    tokens = _shell_tokens(_normalize_document_line(command))
    if tokens is None:
        return False
    if tokens and tokens[0] in {"python", "python3"}:
        tokens = tokens[1:]
    if len(tokens) != 2 or tokens[1] != "--help":
        return False
    script = tokens[0].strip("`'").replace("\\", "/")
    return script in {
        "scripts/prepare_dockpilot_env.py",
        "./scripts/prepare_dockpilot_env.py",
    }


def _is_env_path_token(token: str) -> bool:
    normalized = token.strip("'\"`").rstrip(",;")
    return normalized == ".env.dockpilot" or normalized.endswith(
        "/.env.dockpilot"
    )


def _shell_segments(tokens: list[str]) -> list[list[str]]:
    segments = []
    current = []
    for token in tokens:
        if token in {"|", "|&", "&", ";", "&&", "||"}:
            if current:
                segments.append(current)
                current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments


def _tokens_reference_environment(tokens: list[str]) -> bool:
    return any(
        _is_env_path_token(token)
        or (token.startswith("of=") and _is_env_path_token(token[3:]))
        for token in tokens
    )


def _unwrap_sudo(tokens: list[str]) -> tuple[list[str] | None, bool]:
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "sudo":
        return tokens, False
    options_with_value = {
        "-u",
        "--user",
        "-g",
        "--group",
        "-h",
        "--host",
        "-p",
        "--prompt",
        "-C",
        "--close-from",
        "-D",
        "--chdir",
        "-r",
        "--role",
        "-t",
        "--type",
        "-T",
        "--command-timeout",
    }
    no_value_short_options = set("nEHSkKbV")
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token in options_with_value:
            if index + 1 >= len(tokens):
                return None, True
            index += 2
            continue
        if any(
            token.startswith(f"{option}=")
            for option in options_with_value
            if option.startswith("--")
        ):
            index += 1
            continue
        if re.fullmatch(r"-[ughpCDrtT].+", token):
            index += 1
            continue
        if (
            token.startswith("-")
            and len(token) > 1
            and set(token[1:]) <= no_value_short_options
        ):
            index += 1
            continue
        if token.startswith("-"):
            return None, True
        break
    if index >= len(tokens):
        return None, True
    return tokens[index:], True


def _unwrap_env(tokens: list[str]) -> tuple[list[str] | None, bool]:
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "env":
        return tokens, False
    index = _skip_shell_wrapper_options(tokens, 1, "env")
    if index is None:
        return None, True
    assignment = re.compile(r"[A-Za-z][A-Za-z0-9_-]*=.*")
    while index < len(tokens) and assignment.fullmatch(tokens[index]):
        index += 1
    if index >= len(tokens):
        return None, True
    return tokens[index:], True


def _shell_command_string(tokens: list[str]) -> tuple[str | None, bool]:
    if not tokens or tokens[0].rsplit("/", 1)[-1] not in {"sh", "bash", "zsh"}:
        return None, False
    for index, token in enumerate(tokens[1:], start=1):
        if token == "-c" or (
            re.fullmatch(r"-[lc]+", token) and "c" in token[1:]
        ):
            if index + 1 >= len(tokens):
                return None, True
            return tokens[index + 1], True
        if not token.startswith("-"):
            break
    return None, True


def _segment_writes_environment(segment: list[str], depth: int) -> bool:
    if not segment:
        return False
    if depth >= 3:
        return _tokens_reference_environment(segment) or any(
            re.search(_ENV_PATH, token, re.IGNORECASE) for token in segment
        )

    if segment[0].rsplit("/", 1)[-1] == "command":
        segment = segment[1:]
        if segment and segment[0] == "--":
            segment = segment[1:]
        if not segment:
            return False

    unwrapped, was_sudo = _unwrap_sudo(segment)
    if was_sudo:
        if unwrapped is None:
            return _tokens_reference_environment(segment)
        return _tokens_write_environment(unwrapped, depth + 1)

    unwrapped, was_env = _unwrap_env(segment)
    if was_env:
        if unwrapped is None:
            return _tokens_reference_environment(segment)
        return _tokens_write_environment(unwrapped, depth + 1)

    command_string, was_shell = _shell_command_string(segment)
    if was_shell:
        if command_string is None:
            return _tokens_reference_environment(segment)
        nested_tokens = _shell_tokens(command_string)
        if nested_tokens is None:
            return re.search(_ENV_PATH, command_string, re.IGNORECASE) is not None
        return _tokens_write_environment(nested_tokens, depth + 1)

    executable = segment[0].replace("\\", "/").rsplit("/", 1)[-1]
    environment_args = [
        token for token in segment[1:] if _is_env_path_token(token)
    ]
    if executable in {"cp", "install"}:
        return _is_env_path_token(segment[-1])
    if executable == "mv":
        return bool(environment_args)
    if executable in {"touch", "truncate", "tee"}:
        return bool(environment_args)
    if executable in {
        "vi",
        "vim",
        "nvim",
        "nano",
        "emacs",
        "code",
        "subl",
        "sublime",
    }:
        return bool(environment_args)
    if executable in {"sed", "perl"}:
        return bool(
            any(option.startswith("-i") for option in segment[1:])
            and environment_args
        )
    if executable == "dd":
        return any(
            token.startswith("of=") and _is_env_path_token(token[3:])
            for token in segment[1:]
        )
    return False


def _tokens_write_environment(tokens: list[str], depth: int) -> bool:
    for index, token in enumerate(tokens):
        if token in {">", ">>", ">|", "<>", "&>", "&>>"}:
            if index + 1 < len(tokens) and _is_env_path_token(tokens[index + 1]):
                return True
    for segment in _shell_segments(tokens):
        if _segment_writes_environment(segment, depth):
            return True
    return False


def _command_writes_environment(command: str) -> bool:
    tokens = _shell_tokens(command)
    if tokens is None:
        return re.search(_ENV_PATH, command, re.IGNORECASE) is not None
    return _tokens_write_environment(tokens, 0)


def _operator_doc_violations(text: str) -> list[str]:
    violations = []
    for match in _MANUAL_ENV_ACTION.finditer(text):
        if not _is_explicitly_negated(text[: match.start()]):
            violations.append(match.group(0).strip())
    for command in _document_commands(text):
        if _command_writes_environment(command):
            violations.append(command)
        if "prepare_dockpilot_env.py" in command and not _is_generator_help_command(
            command
        ):
            violations.append(command)
    return list(dict.fromkeys(violations))


def _conflicting_manual_env_instructions(text: str) -> list[str]:
    return _operator_doc_violations(text)


def _architecture_subjects(clause: str) -> list[tuple[str, int, int]]:
    subjects = []
    for match in _ARCHITECTURE_SUBJECT.finditer(clause):
        kind = next(
            name
            for name in ("doc", "mineru", "local", "pdf")
            if match.group(name) is not None
        )
        subjects.append((kind, match.start(), match.end()))
    return subjects


def _predicate_subject(
    clause: str,
    subjects: list[tuple[str, int, int]],
    predicate_start: int,
    inherited_subject: str | None,
    previous_predicate_end: int | None,
    previous_action: str | None,
) -> str | None:
    preceding = [subject for subject in subjects if subject[2] <= predicate_start]
    if previous_predicate_end is None:
        return preceding[-1][0] if preceding else inherited_subject

    new_subjects = [
        subject for subject in preceding if subject[1] >= previous_predicate_end
    ]
    if previous_action == "由" and new_subjects:
        return new_subjects[-1][0]
    for subject in reversed(new_subjects):
        bridge = clause[previous_predicate_end : subject[1]]
        if re.search(r"(?:而|但|后由|由)\s*$", bridge):
            return subject[0]
    return inherited_subject


def _predicate_object_end(
    clause: str,
    predicate_end: int,
    next_predicate_start: int,
    subjects: list[tuple[str, int, int]],
) -> int:
    for _, subject_start, _ in subjects:
        if not predicate_end <= subject_start < next_predicate_start:
            continue
        bridge = clause[predicate_end:subject_start]
        if re.search(r"(?:而|但|后由|由)\s*$", bridge):
            return subject_start
    return next_predicate_start


def _passive_mineru_document_ir(
    clause: str,
    predicate,
    subjects: list[tuple[str, int, int]],
) -> bool:
    mineru_subjects = [
        subject
        for subject in subjects
        if subject[0] == "mineru" and subject[2] <= predicate.start()
    ]
    if not mineru_subjects:
        return False
    _, mineru_start, _ = mineru_subjects[-1]
    return any(
        ir_match.end() <= mineru_start
        and re.search(r"由\s*$", clause[ir_match.end() : mineru_start])
        for ir_match in _DOCUMENT_IR_TOKEN.finditer(clause)
    )


def _architecture_clause_is_unsafe(
    clause: str,
    inherited_subject: str | None,
) -> tuple[bool, str | None]:
    subjects = _architecture_subjects(clause)
    predicates = list(_ARCHITECTURE_ACTION.finditer(clause))
    current_subject = inherited_subject
    unsafe = False
    previous_predicate_end = None
    previous_action = None
    for index, predicate in enumerate(predicates):
        subject = _predicate_subject(
            clause,
            subjects,
            predicate.start(),
            current_subject,
            previous_predicate_end,
            previous_action,
        )
        if subject is not None:
            current_subject = subject
        next_predicate_start = (
            predicates[index + 1].start()
            if index + 1 < len(predicates)
            else len(clause)
        )
        object_end = _predicate_object_end(
            clause,
            predicate.end(),
            next_predicate_start,
            subjects,
        )
        object_text = clause[predicate.end() : object_end]
        action = predicate.group(0)
        positive = not _is_explicitly_negated(clause[: predicate.start()])
        if not positive:
            continue
        if (
            subject == "doc"
            and _DOC_TO_MINERU_ACTION.fullmatch(action)
            and _MINERU_TOKEN.search(object_text)
        ):
            unsafe = True
        elif (
            subject == "mineru"
            and _MINERU_TO_DOC_ACTION.fullmatch(action)
            and _DOC_TOKEN.search(object_text)
        ):
            unsafe = True
        elif subject == "mineru" and _MINERU_TO_IR_ACTION.fullmatch(action):
            if _DOCUMENT_IR_TOKEN.search(object_text) or _passive_mineru_document_ir(
                clause,
                predicate,
                subjects,
            ):
                unsafe = True
        previous_predicate_end = predicate.end()
        previous_action = action
    return unsafe, current_subject


def _architecture_contradictions(text: str) -> list[str]:
    scrubbed = text.replace("`", "")
    contradictions = []
    for sentence in re.split(r"[。！？；\n]+", scrubbed):
        sentence = sentence.strip()
        if not sentence:
            continue
        if _PARALLEL_PDF_DOCX_MAPPING.fullmatch(sentence):
            continue
        inherited_subject = None
        for clause in re.split(r"[，,]+", sentence):
            clause = clause.strip()
            if not clause:
                continue
            unsafe, inherited_subject = _architecture_clause_is_unsafe(
                clause,
                inherited_subject,
            )
            if unsafe:
                contradictions.append(clause)
    return list(dict.fromkeys(contradictions))


def test_active_docs_publish_the_docx_doc_content_list_contract():
    for relative_path in ACTIVE_DOCS:
        text = _read(relative_path)
        assert "DOCX/DOC 使用本地安全 content-list adapter" in text, relative_path
        assert "DOCX/DOC 绝不调用 MinerU" in text, relative_path
        assert "受限的 LibreOffice" in text and "私有目录" in text, relative_path
        assert "共享 `pdf_trans` 翻译内核" in text, relative_path
        assert "DOC 译文产物固定为 DOCX" in text, relative_path
        assert "结果包保留原始 DOC" in text, relative_path
        assert "`content_list.json`" in text, relative_path
        assert "`docx_snapshot.json`" in text, relative_path
        assert "`assets/`" in text, relative_path
        assert "`translated_content_list.json`" in text, relative_path
        assert "writer 生成 `translated.docx`" in text, relative_path
        assert "`comparison_manifest.json`" in text, relative_path
        assert "图片只保留和展示，不发送给 `translation_model`" in text, relative_path
        assert "Markdown/TXT 仍保留 Phase 1 的现有本地 DocumentIR 路径" in text, relative_path


def test_active_docs_lock_the_canonical_pdf_contract():
    for relative_path in ACTIVE_DOCS:
        text = _read(relative_path)
        assert "PDF 固定使用 pinned `pdf_trans` 的 `/tasks -> status_url -> result_url`" in text, relative_path
        assert "`mineru_api` 每次整篇解析 PDF" in text, relative_path
        assert "`translated_content_list.json` 是权威译文" in text, relative_path
        assert "`DocumentIR` 只是在翻译完成后供下游导出兼容使用的派生投影" in text, relative_path
        assert "MinerU 不直接建立 `DocumentIR`" in text, relative_path
        assert "本地 PyMuPDF 只读取页数、尺寸并生成失败页预览与对比导航" in text, relative_path
        assert "不校正或替换 MinerU 文本" in text, relative_path
        assert "不参与翻译输入" in text, relative_path
        assert "原始图片只展示、不翻译" in text, relative_path
        assert "右侧译文按页码单向同步到左侧 PDF" in text, relative_path
        assert "左侧不反向驱动右侧" in text, relative_path
        assert "生产只有 `mineru_api` 与 `translation_model` 两个激活角色" in text, relative_path
        assert "`translation_model` 只处理英译中纯文本" in text, relative_path
        assert "PDF 通过 MinerU 整篇解析建立按页、有序的 `DocumentIR`" not in text, relative_path
        assert _architecture_contradictions(text) == [], relative_path


def test_active_docs_exclude_sensitive_examples_and_raw_model_responses():
    for relative_path in ACTIVE_DOCS:
        text = _read(relative_path)
        assert "不得记录密钥、业务内容或模型原始响应" in text, relative_path
        assert _real_sensitive_examples(text) == [], relative_path


def test_operator_docs_use_only_the_secure_environment_generator():
    for relative_path in OPERATOR_DOCS:
        text = _read(relative_path)
        assert "scripts/prepare_dockpilot_env.py --help" in text, relative_path
        generator_commands = [
            command
            for command in _document_commands(text)
            if "prepare_dockpilot_env.py" in command
        ]
        assert generator_commands, relative_path
        assert all(_is_generator_help_command(command) for command in generator_commands), relative_path
        assert "不要手工编辑 `.env.dockpilot`" in text, relative_path
        assert "--secrets-file" in text, relative_path
        assert "0600" in text, relative_path
        assert "SESSION_HTTPS_ONLY=true" in text, relative_path
        assert "输出路径的父目录不得使用符号链接" in text, relative_path
        assert _operator_doc_violations(text) == [], relative_path


def test_sensitive_example_detector_distinguishes_values_from_safe_references():
    unsafe = """
ADMIN_PASSWORD=hunter2
LLM_API_KEY: sk-examplevalue
export SESSION_SECRET='plain-secret'
--admin-token bearer-examplevalue
"""
    safe = """
`ADMIN_PASSWORD`、`LLM_API_KEY` 与 `SESSION_SECRET` 仅是变量名。
ADMIN_PASSWORD=<generated>
LLM_API_KEY=********
SESSION_SECRET=${SESSION_SECRET}
--secrets-file /controlled/path/to/secrets
不要记录 PASSWORD、API_KEY、SECRET 或 TOKEN 的值。
"""
    findings = _real_sensitive_examples(unsafe)
    assert any("ADMIN_PASSWORD" in finding for finding in findings)
    assert any("LLM_API_KEY" in finding for finding in findings)
    assert any("SESSION_SECRET" in finding for finding in findings)
    assert any("--admin-token" in finding for finding in findings)
    assert _real_sensitive_examples(safe) == []


def test_manual_env_detector_allows_only_negative_safety_language():
    unsafe = "请手工创建 `.env.dockpilot`，再手动编辑 `.env.dockpilot`。"
    safe = "不要手工创建 `.env.dockpilot`；不得手动编辑 `.env.dockpilot`。"
    assert len(_conflicting_manual_env_instructions(unsafe)) == 2
    assert _conflicting_manual_env_instructions(safe) == []


@pytest.mark.parametrize(
    "sample",
    (
        pytest.param("API_KEY=value # production", id="shell-inline-comment"),
        pytest.param(
            "$ export ADMIN_PASSWORD=production-value # prompt",
            id="shell-prompt-export",
        ),
        pytest.param("> API_KEY: production-value", id="blockquote-assignment"),
        pytest.param(
            "> - SECRET: production-value",
            id="blockquote-bullet-assignment",
        ),
        pytest.param(
            "> > - api_key: production-value",
            id="nested-blockquote-assignment",
        ),
        pytest.param(
            "* export SESSION_SECRET=production-value",
            id="star-bullet-export",
        ),
        pytest.param(
            "readonly API_KEY=production-value",
            id="readonly-secret-assignment",
        ),
        pytest.param(
            "declare -x ACCESS_TOKEN=production-value",
            id="declare-secret-assignment",
        ),
        pytest.param(
            "typeset -gx SESSION_SECRET=production-value",
            id="typeset-secret-assignment",
        ),
        pytest.param(
            "env API_KEY=production-value command",
            id="env-secret-assignment",
        ),
        pytest.param("SERVICE_API_KEY=production-value", id="api-key-field-suffix"),
        pytest.param("ACCESS_TOKEN=production-value", id="auth-token-field-suffix"),
        pytest.param(
            "PASSWORD_POLICY_SECRET=production-value",
            id="secret-suffix-after-policy",
        ),
        pytest.param(
            "MAX_TOKENS_SECRET=production-value",
            id="secret-suffix-after-nonsecret-token-name",
        ),
        pytest.param("- api_key: production-value", id="yaml-list"),
        pytest.param('{"api_key":"production-value"}', id="json-assignment"),
        pytest.param("{'api_key':'production-value'}", id="python-repr-assignment"),
        pytest.param("translator --api-key production-value", id="cli-space-value"),
        pytest.param("translator --api-key=production-value", id="cli-equals-value"),
        pytest.param("ldaps://10.20.30.40:636", id="ldap-ipv4"),
        pytest.param("ldap://directory.example.internal:389", id="ldap-hostname"),
        pytest.param("ldaps://[fd00::1]:636", id="ldap-ipv6"),
        pytest.param("ldaps://目录.公司:636", id="ldap-unicode-idn"),
        pytest.param("ldaps://<directory>:636", id="ldap-noncanonical-placeholder"),
        pytest.param(
            'LDAP_BIND_DN="CN=svc-reader"',
            id="quoted-ldap-bind-dn-assignment",
        ),
        pytest.param("LDAP_BIND_DN=uid=svc-reader", id="ldap-bind-dn-shell"),
        pytest.param(
            'ldap_bind_dn: "uid=svc-reader"',
            id="ldap-bind-dn-yaml",
        ),
        pytest.param(
            'LDAP_BIND_DN="uid=svc-reader,CN=<service-account>"',
            id="mixed-real-and-placeholder-bind-dn",
        ),
        pytest.param(
            "CN=svc-reader,OU=Operations,DC=example,DC=internal",
            id="literal-ldap-dn",
        ),
        pytest.param(
            'CN="svc-reader",OU=\'Operations\'',
            id="quoted-literal-ldap-components",
        ),
        pytest.param('{"choices":[{"message":{"content":"internal"}}]}', id="raw-json"),
        pytest.param("choices:\n  - message: internal", id="raw-yaml"),
        pytest.param(
            "> choices:\n>   - message: internal",
            id="blockquote-raw-yaml",
        ),
        pytest.param("{'tool_calls': [{'name': 'internal'}]}", id="raw-python-repr"),
        pytest.param("reasoning_content: internal reasoning", id="raw-reasoning"),
        pytest.param("raw_response = {'result': 'internal'}", id="raw-response"),
    ),
)
def test_sensitive_detector_rejects_assignment_url_and_raw_envelope_variants(sample):
    assert _real_sensitive_examples(sample), sample


@pytest.mark.parametrize(
    "sample",
    (
        pytest.param("仅引用变量 `LDAP_BIND_PASSWORD`，不提供其值。", id="variable-reference"),
        pytest.param("CN=<service-account>,OU=<org>,DC=<domain>", id="placeholder-dn"),
        pytest.param("API_KEY=<api-key>", id="angle-placeholder"),
        pytest.param("SESSION_SECRET=${SESSION_SECRET}", id="environment-placeholder"),
        pytest.param("LLM_API_KEY=********", id="masked-placeholder"),
        pytest.param("LDAP_URL=ldaps://<ldap-host>:636", id="ldap-host-placeholder"),
        pytest.param(
            'LDAP_BIND_DN="CN=<service-account>,OU=<org>"',
            id="quoted-placeholder-bind-dn",
        ),
        pytest.param(
            'CN="<service-account>",OU=\'<org>\'',
            id="quoted-placeholder-dn-components",
        ),
        pytest.param("MAX_TOKENS=4096", id="plural-token-count"),
        pytest.param('{"max_tokens":4096}', id="plural-token-count-json"),
        pytest.param("PASSWORD_POLICY=minimum-length", id="password-policy"),
        pytest.param("TOKENIZER_MODEL=local", id="tokenizer-setting"),
        pytest.param("tokenizer=cl100k_base", id="tokenizer-field"),
        pytest.param(
            "translator --tokenizer cl100k_base",
            id="tokenizer-cli-option",
        ),
        pytest.param("TOKEN_COUNT=512", id="token-count-setting"),
        pytest.param("readonly MAX_TOKENS=4096", id="readonly-nonsecret"),
        pytest.param(
            "declare -x PASSWORD_POLICY=minimum-length",
            id="declare-nonsecret",
        ),
        pytest.param(
            "env MAX_TOKENS=4096 command",
            id="env-nonsecret",
        ),
        pytest.param("不得记录 `raw_response` 字段。", id="raw-name-reference"),
    ),
)
def test_sensitive_detector_allows_names_and_explicit_placeholders(sample):
    assert _real_sensitive_examples(sample) == [], sample


@pytest.mark.parametrize(
    "sample",
    (
        pytest.param("请直接编辑 `.env.dockpilot`。", id="direct-edit"),
        pytest.param("cp .env.example .env.dockpilot", id="copy"),
        pytest.param("touch .env.dockpilot", id="touch"),
        pytest.param("mv generated.env .env.dockpilot", id="move"),
        pytest.param("install generated.env .env.dockpilot", id="install"),
        pytest.param("truncate -s 0 .env.dockpilot", id="truncate"),
        pytest.param("echo SECRET=value > .env.dockpilot", id="echo-redirection"),
        pytest.param(
            'echo x > ".env.dockpilot"',
            id="quoted-echo-redirection",
        ),
        pytest.param(
            "printf x > '.env.dockpilot'",
            id="single-quoted-redirection",
        ),
        pytest.param(
            'echo x>".env.dockpilot"',
            id="attached-quoted-redirection",
        ),
        pytest.param("printf 'x' | tee .env.dockpilot", id="printf-tee"),
        pytest.param("tee .env.dockpilot < template", id="bare-tee"),
        pytest.param(": > .env.dockpilot", id="bare-redirection"),
        pytest.param("cat template > .env.dockpilot", id="cat-redirection"),
        pytest.param("sed -i 's/x/y/' .env.dockpilot", id="sed-in-place"),
        pytest.param("vim .env.dockpilot", id="editor-vim"),
        pytest.param("nano .env.dockpilot", id="editor-nano"),
        pytest.param("code .env.dockpilot", id="editor-code"),
        pytest.param("nvim '.env.dockpilot'", id="editor-nvim"),
        pytest.param("dd if=template of=.env.dockpilot", id="dd-output"),
        pytest.param(
            "sudo -u operator touch .env.dockpilot",
            id="sudo-option-write",
        ),
        pytest.param(
            'bash -c "touch .env.dockpilot"',
            id="bash-command-string-write",
        ),
        pytest.param(
            "sh -c 'touch .env.dockpilot'",
            id="sh-command-string-write",
        ),
        pytest.param(
            'zsh -c "touch .env.dockpilot"',
            id="zsh-command-string-write",
        ),
        pytest.param("请新建 `.env.dockpilot`。", id="natural-language-create"),
        pytest.param("并非不得手工编辑 `.env.dockpilot`。", id="double-negative"),
        pytest.param(
            "```bash\npython scripts/prepare_dockpilot_env.py --ldap-url ldap://host\n```",
            id="python-generator-real-args",
        ),
        pytest.param(
            "```sh\npython3 scripts/prepare_dockpilot_env.py --help --force\n```",
            id="python3-generator-extra-arg",
        ),
        pytest.param(
            "```bash\nscripts/prepare_dockpilot_env.py \\\n  --ldap-url ldap://host\n```",
            id="generator-continuation-real-args",
        ),
        pytest.param(
            "~~~bash\npython3 scripts/prepare_dockpilot_env.py --ldap-url ldap://host\n~~~",
            id="tilde-fence-generator-real-args",
        ),
        pytest.param(
            "    python scripts/prepare_dockpilot_env.py --ldap-url ldap://host",
            id="indented-generator-real-args",
        ),
        pytest.param(
            "$ python3 scripts/prepare_dockpilot_env.py --ldap-url ldap://host",
            id="prompted-generator-real-args",
        ),
        pytest.param(
            "python scripts/prepare_dockpilot_env.py --ldap-url ldap://host",
            id="plain-generator-command-real-args",
        ),
        pytest.param(
            "- python scripts/prepare_dockpilot_env.py --ldap-url ldap://host",
            id="bullet-generator-real-args",
        ),
        pytest.param(
            "FOO=1 python scripts/prepare_dockpilot_env.py --help",
            id="environment-prefixed-generator",
        ),
        pytest.param(
            "python -u scripts/prepare_dockpilot_env.py --help",
            id="python-option-generator",
        ),
        pytest.param(
            "uv run scripts/prepare_dockpilot_env.py --help",
            id="runner-prefixed-generator",
        ),
        pytest.param(
            "scripts/prepare_dockpilot_env.py --help > help.txt",
            id="generator-help-redirection",
        ),
        pytest.param(
            "scripts/prepare_dockpilot_env.py --help | head",
            id="generator-help-pipeline",
        ),
    ),
)
def test_operator_detector_rejects_manual_writes_and_generator_variants(sample):
    assert _operator_doc_violations(sample), sample


@pytest.mark.parametrize(
    "sample",
    (
        pytest.param("不要手工编辑 `.env.dockpilot`。", id="single-negative-edit"),
        pytest.param("不要手工维护 `.env.dockpilot`。", id="single-negative-maintain"),
        pytest.param("不要新建 `.env.dockpilot`。", id="single-negative-create"),
        pytest.param(
            "正文提及 `scripts/prepare_dockpilot_env.py` 是安全生成器。",
            id="prose-script-reference",
        ),
        pytest.param(
            "```bash\nscripts/prepare_dockpilot_env.py --help\n```",
            id="direct-help",
        ),
        pytest.param(
            "```bash\npython3 scripts/prepare_dockpilot_env.py --help\n```",
            id="python3-help",
        ),
        pytest.param(
            "```bash\npython scripts/prepare_dockpilot_env.py --help\n```",
            id="python-help",
        ),
        pytest.param(
            "~~~bash\n$ python3 scripts/prepare_dockpilot_env.py --help\n~~~",
            id="tilde-fence-prompt-help",
        ),
        pytest.param(
            "    python scripts/prepare_dockpilot_env.py --help",
            id="indented-help",
        ),
        pytest.param(
            "python3 scripts/prepare_dockpilot_env.py --help",
            id="plain-command-help",
        ),
        pytest.param(
            "$ python3 ./scripts/prepare_dockpilot_env.py --help # inspect only",
            id="prompted-help-with-comment",
        ),
        pytest.param(
            'python3 "scripts/prepare_dockpilot_env.py" --help',
            id="quoted-generator-help",
        ),
        pytest.param("cp .env.dockpilot backup.env", id="read-env-with-copy"),
        pytest.param(
            "dd if=.env.dockpilot of=backup.env",
            id="read-env-with-dd",
        ),
        pytest.param("cat .env.dockpilot", id="read-env-with-cat"),
        pytest.param(
            'echo "不要运行 > .env.dockpilot"',
            id="quoted-redirection-prose",
        ),
        pytest.param("touch .env.dockpilot.example", id="env-example-suffix"),
        pytest.param("cp template .env.dockpilot.bak", id="env-backup-suffix"),
        pytest.param(
            "echo x > .env.dockpilot.bak",
            id="redirect-to-env-backup",
        ),
    ),
)
def test_operator_detector_allows_single_negative_and_normalized_help(sample):
    assert _operator_doc_violations(sample) == [], sample


@pytest.mark.parametrize(
    ("sample", "expected"),
    (
        pytest.param(
            "~~~bash\n$ python3 scripts/prepare_dockpilot_env.py --help\n~~~",
            "python3 scripts/prepare_dockpilot_env.py --help",
            id="tilde-fence-prompt",
        ),
        pytest.param(
            "    python scripts/prepare_dockpilot_env.py --help",
            "python scripts/prepare_dockpilot_env.py --help",
            id="indented-code",
        ),
        pytest.param(
            "- python scripts/prepare_dockpilot_env.py --help",
            "python scripts/prepare_dockpilot_env.py --help",
            id="markdown-bullet-command",
        ),
        pytest.param(
            "python scripts/prepare_dockpilot_env.py \\\n  --help",
            "python scripts/prepare_dockpilot_env.py --help",
            id="plain-continuation",
        ),
    ),
)
def test_document_command_extractor_normalizes_supported_forms(sample, expected):
    assert _document_commands(sample) == [expected]


@pytest.mark.parametrize(
    "sample",
    (
        pytest.param("DOCX 调用 MinerU 解析。", id="docx-calls-mineru"),
        pytest.param("docx 调用 MinerU 解析。", id="lowercase-docx-calls-mineru"),
        pytest.param("DoC 借助 MinerU 解析。", id="mixed-case-doc-uses-mineru"),
        pytest.param("DOCX 借助 MinerU 解析。", id="docx-uses-mineru-as-aid"),
        pytest.param("DOCX 经过 MinerU 解析。", id="docx-goes-through-mineru"),
        pytest.param("DOC 用于 MinerU 解析。", id="doc-used-for-mineru"),
        pytest.param("DOC 使用 MinerU 解析。", id="doc-uses-mineru"),
        pytest.param("DOCX 依赖 MinerU。", id="docx-depends-mineru"),
        pytest.param("DOC 交给 MinerU 解析。", id="doc-handed-to-mineru"),
        pytest.param("DOCX 提交至 MinerU。", id="docx-submitted-to-mineru"),
        pytest.param("MinerU 解析 DOCX。", id="mineru-parses-docx"),
        pytest.param("MinerU 用于 DOCX 解析。", id="mineru-used-for-docx"),
        pytest.param("MinerU 用于解析 docx。", id="mineru-used-to-parse-docx"),
        pytest.param("MinerU 建立 DocumentIR。", id="mineru-builds-ir"),
        pytest.param("MinerU 生成 DocumentIR。", id="mineru-generates-ir"),
        pytest.param("MinerU 构建 DocumentIR。", id="mineru-constructs-ir"),
        pytest.param("MinerU 创建 DocumentIR。", id="mineru-creates-ir"),
        pytest.param("MinerU 产生 DocumentIR。", id="mineru-produces-ir"),
        pytest.param("MinerU 输出 DocumentIR。", id="mineru-outputs-ir"),
        pytest.param("MinerU 转换为 DocumentIR。", id="mineru-converts-ir"),
        pytest.param("MinerU 投影为 DocumentIR。", id="mineru-projects-ir"),
        pytest.param("DocumentIR 由 MinerU 产出。", id="passive-mineru-output-ir"),
        pytest.param("MinerU 返回 DocumentIR。", id="mineru-returns-ir"),
        pytest.param("MinerU 形成 DocumentIR。", id="mineru-forms-ir"),
        pytest.param("MinerU 组装 DocumentIR。", id="mineru-assembles-ir"),
        pytest.param("MinerU 产出 DocumentIR。", id="mineru-produces-output-ir"),
        pytest.param(
            "MinerU 将结果转成 DocumentIR。",
            id="mineru-turns-result-into-ir",
        ),
        pytest.param(
            "MinerU 将结果转为 DocumentIR。",
            id="mineru-turns-result-to-ir",
        ),
        pytest.param("MinerU 转成 DocumentIR。", id="mineru-turns-into-ir"),
        pytest.param("MinerU 转为 DocumentIR。", id="mineru-turns-to-ir"),
        pytest.param(
            "MinerU 不仅解析 PDF，还直接建立 DocumentIR。",
            id="not-only-is-positive",
        ),
        pytest.param(
            "并非 DOCX/DOC 绝不调用 MinerU。",
            id="inverted-canonical-docx-negative",
        ),
        pytest.param(
            "并非 MinerU 不直接建立 DocumentIR。",
            id="inverted-canonical-ir-negative",
        ),
        pytest.param(
            "DOCX 并非不借助 MinerU 解析。",
            id="inverted-docx-negative",
        ),
        pytest.param(
            "MinerU 不得不返回 DocumentIR。",
            id="forced-ir-return",
        ),
        pytest.param(
            "MinerU 不负责解析 PDF，但直接建立 DocumentIR。",
            id="mineru-inherited-subject-builds-ir",
        ),
        pytest.param(
            "DOCX 先本地预处理，再提交给 MinerU。",
            id="docx-inherited-subject-submitted-to-mineru",
        ),
        pytest.param(
            "DOCX 不调用本地 adapter，而调用 MinerU。",
            id="docx-inherited-subject-calls-mineru",
        ),
        pytest.param(
            "DOCX 无法不调用 MinerU。",
            id="docx-cannot-avoid-mineru",
        ),
    ),
)
def test_architecture_detector_rejects_doc_mineru_and_document_ir_claims(sample):
    assert _architecture_contradictions(sample), sample


@pytest.mark.parametrize(
    "sample",
    (
        pytest.param("DOCX/DOC 绝不调用 MinerU。", id="canonical-docx-negative"),
        pytest.param("DOCX/DOC 不使用、不依赖，也不提交给 MinerU 解析。", id="docx-negative-list"),
        pytest.param("MinerU 不直接建立 `DocumentIR`。", id="canonical-ir-negative"),
        pytest.param("MinerU 不会生成 DocumentIR。", id="ir-will-not-generate"),
        pytest.param("docx 不调用 MinerU。", id="lowercase-docx-negative"),
        pytest.param("DOCX 不借助 MinerU。", id="docx-aid-negative"),
        pytest.param("DOCX 未经过 MinerU。", id="docx-through-negative"),
        pytest.param("MinerU 不用于 DOCX。", id="mineru-for-docx-negative"),
        pytest.param("MinerU 不返回 DocumentIR。", id="ir-return-negative"),
        pytest.param("MinerU 不会形成 DocumentIR。", id="ir-form-negative"),
        pytest.param(
            "PDF 借助 MinerU 解析，DOCX 使用本地 adapter。",
            id="pdf-mineru-before-docx-local",
        ),
        pytest.param(
            "DOCX 使用本地 adapter，PDF 借助 MinerU 解析。",
            id="docx-local-before-pdf-mineru",
        ),
        pytest.param(
            "MinerU 返回 content list，由 adapter 组装为 DocumentIR。",
            id="adapter-builds-ir",
        ),
        pytest.param(
            "MinerU 返回 content list，writer 再将其转为 DocumentIR。",
            id="writer-builds-ir",
        ),
        pytest.param(
            "DOCX 与 MinerU 的名称仅用于架构对比。",
            id="architecture-name-comparison",
        ),
        pytest.param(
            "Docker、document 与 FIRST 都不是架构实体。",
            id="token-boundary-words",
        ),
        pytest.param(
            "PDF 与 DOCX 分别通过 MinerU 与本地 adapter 解析。",
            id="parallel-pdf-docx-mapping",
        ),
        pytest.param(
            "MinerU 返回 content list 后由 adapter 组装为 DocumentIR。",
            id="adapter-takes-subject-after-mineru",
        ),
        pytest.param(
            "DOCX 使用本地 adapter 而 MinerU 解析 PDF。",
            id="explicit-subject-switch-without-comma",
        ),
    ),
)
def test_architecture_detector_allows_explicit_negative_contracts(sample):
    assert _architecture_contradictions(sample) == [], sample
