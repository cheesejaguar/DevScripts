"""Read the workflow fields and GitHub expression subset used by the gate checker."""

import re
import shlex
from itertools import product
from typing import NamedTuple


KEY = re.compile(r"""^ *(?P<key>[\w-]+|'[\w-]+'|"[\w-]+") *:(?: +|$)(?P<value>.*)""")
BLOCK = re.compile(r"[|>](?:[1-9][+-]?|[+-][1-9]?)?$")
COMMENT = re.compile(r"(?<!\S)#.*$")


class Field(NamedTuple):
    value: str
    lines: list[str]
    indent: int


EMPTY = Field("", [], 0)


def uncomment(line):
    return COMMENT.sub("", line).rstrip()


def content(line):
    return line.strip() not in ("", "---", "...") and not line.lstrip().startswith(("#", "%"))


def indent(line):
    return len(line) - len(line.lstrip(" "))


def mapping(lines):
    """Read direct block mapping entries, retaining nested lines for later reads."""
    fields = {}
    level = next((indent(line) for line in lines if content(line)), 0)
    current = None
    for line in lines:
        if indent(line) == level and (match := KEY.match(line)):
            current = []
            fields[match["key"].strip("'\x22")] = Field(match["value"], current, level)
        elif current is not None:
            current.append(line)
    return fields


def sequence(lines):
    """Read block sequence items, converting their first line to mapping indent."""
    level = next((indent(line) for line in lines if content(line)), 0)
    prefix = " " * level + "-"
    items = []
    for line in lines:
        if line == prefix or line.startswith(prefix + " "):
            value = line[len(prefix):]
            items.append([" " * (len(prefix) + len(value) - len(value.lstrip())) + value.lstrip()])
        elif items:
            items[-1].append(line)
    return items


YAML_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v",
    "f": "\f", "r": "\r", "e": "\x1b", " ": " ", '"': '"', "/": "/",
    "\\": "\\", "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
}


def fold_flow(lines):
    return re.sub(r"\n+", lambda match: " " if len(match[0]) == 1 else match[0][1:],
                  "\n".join(line.strip() for line in lines))


def scalar(field):
    raw, lines, parent_indent = field
    value = uncomment(raw)
    if BLOCK.fullmatch(value):
        # Comments under the scalar's indentation belong to the scalar body.
        explicit = next((int(char) for char in value if char.isdigit()), None)
        level = parent_indent + explicit if explicit else next(
            (indent(line) for line in lines if line.strip()), parent_indent + 1
        )
        body = []
        for line in lines:
            if line.strip() and (indent(line) <= parent_indent or indent(line) < level):
                break
            body.append(line[level:])
        if value.startswith(">"):
            folded = []
            for index, line in enumerate(body):
                folded.append(line)
                if index + 1 == len(body):
                    continue
                following = body[index + 1]
                if line and following and not line[0].isspace() and not following[0].isspace():
                    folded.append(" ")
                elif not line or line[0].isspace() or (following and following[0].isspace()):
                    folded.append("\n")
            result = "".join(folded)
        else:
            result = "\n".join(body)
        if "-" in value:
            return result.rstrip("\n")
        if "+" in value:
            return result + "\n" if body else ""
        return result.rstrip("\n") + "\n" if body else ""

    # Decode the outer YAML quotes before parsing GitHub expression strings.
    if raw.startswith(("'", '"')):
        quote = raw[0]
        pattern = r"'(?:[^']|'')*'" if quote == "'" else r'"(?:[^"\\]|\\[\s\S])*"'
        match = re.match(pattern, "\n".join([raw, *lines]))
        if not match:
            raise ValueError("unterminated quoted scalar")
        body = match[0][1:-1]
        if quote == "'":
            return fold_flow(body.split("\n")).replace("''", "'")
        body = re.sub(r"(?<!\\)((?:\\\\)*)\\[ \t]*\n[ \t]*", r"\1", body)
        return re.sub(
            r"\\(?:x[\da-fA-F]{2}|u[\da-fA-F]{4}|U[\da-fA-F]{8}|.)",
            lambda escape: YAML_ESCAPES[escape[0][1:]] if len(escape[0]) == 2
            else chr(int(escape[0][2:], 16)),
            fold_flow(body.split("\n")),
        )

    return fold_flow([value, *(uncomment(line) for line in lines)]).strip()


def field_value(fields, key):
    return scalar(fields.get(key, EMPTY))


def names(fields, key):
    """Read a scalar, a flow list/mapping, or a block list/mapping of names."""
    field = fields.get(key, EMPTY)
    if not uncomment(field.value):
        block_keys = mapping(field.lines)
        if block_keys:
            return set(block_keys)
        return {
            scalar(Field(item[0].lstrip(), item[1:], indent(item[0])))
            for item in sequence(field.lines)
        }
    value = scalar(field)
    if value.startswith(("[", "{")):
        # Only top-level entries count. Nested event filters are irrelevant.
        tokens = re.findall(r"""'(?:[^']|'')*'|"(?:[^"\\]|\\.)*"|[\[\]{},:]|[\w.-]+""", value)
        depth = 0
        take_name = False
        result = set()
        for token in tokens:
            if token in ("{", "["):
                depth += 1
                take_name = depth == 1
            elif token in ("}", "]"):
                depth -= 1
            elif depth == 1 and token == ",":
                take_name = True
            elif depth == 1 and take_name:
                result.add(token.strip("'\x22"))
                take_name = False
        return result
    return {value.strip()}


def job_fields(workflow):
    return {
        name: mapping(field.lines)
        for name, field in mapping(workflow.get("jobs", EMPTY).lines).items()
    }


def step_fields(job):
    return [mapping(item) for item in sequence(job.get("steps", EMPTY).lines)]


def block_mapping_supported(lines):
    entries = [line for line in lines if content(line)]
    level = min((indent(line) for line in entries), default=0)
    return all(KEY.match(line) for line in entries if indent(line) == level)


def env_clock_problems(text, workflow, jobs):
    """Check the supported env scopes and look for decoded clock overrides."""
    key = "shabbat_guard_now"
    scopes = [("workflow", workflow)]
    for name, job in jobs.items():
        label = f"job {name!r}"
        scopes.append((label, job))
        scopes.append((f"{label} container", mapping(job.get("container", EMPTY).lines)))
        scopes.extend((f"{label} service {service!r}", mapping(field.lines))
                      for service, field in mapping(job.get("services", EMPTY).lines).items())
        scopes.extend((f"{label} step {index}", step)
                      for index, step in enumerate(step_fields(job), 1))

    problems = set()
    # A flow mapping, alias, anchor or tag here hides env from the line reader.
    unreadable = ("{", "[", "*", "&", "!")
    for name, job in jobs.items():
        container = job.get("container", EMPTY)
        if uncomment(container.value).startswith(unreadable):
            problems.add(f"job {name!r} container")
        services = job.get("services", EMPTY)
        if uncomment(services.value).startswith(unreadable):
            problems.add(f"job {name!r} services")
        for service, field in mapping(services.lines).items():
            if uncomment(field.value).startswith(unreadable):
                problems.add(f"job {name!r} service {service!r}")
    for label, fields in scopes:
        if "env" not in fields:
            continue
        field = fields["env"]
        inline = uncomment(field.value)
        env_lines = [line for line in field.lines if content(line)]
        if ((inline and (inline != "{}" or env_lines))
                or (not inline and (not env_lines or not block_mapping_supported(env_lines)))
                or any(name.casefold() == key for name in mapping(env_lines))):
            problems.add(label)

    try:
        import yaml
    except ImportError:
        return sorted(problems)

    def entries(node, name):
        if isinstance(node, yaml.MappingNode):
            for field, value in node.value:
                if isinstance(field, yaml.ScalarNode) and field.value == name:
                    yield value

    def check_node(label, node):
        for env in entries(node, "env"):
            if not isinstance(env, yaml.MappingNode) or any(
                isinstance(field, yaml.ScalarNode) and field.value.casefold() == key
                for field, _ in env.value
            ):
                problems.add(label)

    try:
        tree = yaml.compose(text, Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        return sorted(problems)  # The workflow structure check reports invalid YAML.

    pending = [tree]
    seen = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.ScalarNode) and node.value.strip().casefold() == key:
            problems.add(f"YAML line {node.start_mark.line + 1}")
        elif isinstance(node, yaml.MappingNode):
            for field, value in node.value:
                pending.extend((field, value))
        elif isinstance(node, yaml.SequenceNode):
            pending.extend(node.value)

    check_node("workflow", tree)
    for job_map in entries(tree, "jobs"):
        if not isinstance(job_map, yaml.MappingNode):
            continue
        for job_name, job in job_map.value:
            if not isinstance(job_name, yaml.ScalarNode):
                continue
            label = f"job {job_name.value!r}"
            check_node(label, job)
            for steps in entries(job, "steps"):
                if isinstance(steps, yaml.SequenceNode):
                    for index, step in enumerate(steps.value, 1):
                        check_node(f"{label} step {index}", step)
    return sorted(problems)


def workflow_yaml_supported(text, workflow, jobs):
    """Reject workflow structure the line reader cannot represent."""
    jobs_field = workflow.get("jobs", EMPTY)
    if (not block_mapping_supported(text.splitlines()) or uncomment(jobs_field.value)
            or not block_mapping_supported(jobs_field.lines)):
        return False

    for job in jobs.values():
        steps = job.get("steps", EMPTY)
        if (uncomment(steps.value)
                or any(not block_mapping_supported(item) for item in sequence(steps.lines))):
            return False

    try:
        import yaml
    except ImportError:
        return True

    try:
        # BaseLoader preserves YAML keys such as "on" as strings.
        parsed = yaml.load(text, Loader=yaml.BaseLoader)
    except yaml.YAMLError:
        return False
    if not isinstance(parsed, dict) or not isinstance(parsed.get("jobs"), dict):
        return False
    triggers = parsed.get("on", [])
    if isinstance(triggers, str):
        triggers = [triggers]
    return (
        isinstance(triggers, (list, dict))
        and all(isinstance(trigger, str) for trigger in triggers)
        and set(triggers) == names(workflow, "on")
        and parsed["jobs"].keys() == jobs.keys()
    )


COMMAND_PREFIXES = {"if", "then", "elif", "else", "while", "until", "do", "!", "{"}
WRAPPERS = {"env", "sudo", "nohup", "time", "timeout", "nice", "xargs", "stdbuf", "setsid",
            "ionice", "command", "exec", "builtin"}
SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "ash"}
SHELL_OPTIONS_WITH_VALUE = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
VARIABLE = re.compile(r"\$(?:([a-zA-Z_]\w*)|\{([a-zA-Z_]\w*)\})")
ASSIGNMENT = re.compile(r"([a-zA-Z_]\w*)(\[[^\]]*\])?(\+?)=(.*)", re.S)
DYNAMIC_NAME = re.compile(r"(?:\$[a-zA-Z_]\w*|\$)+")
DYNAMIC_SUBSTITUTION = re.compile(r"\$\(|`")
SEPARATORS = "\n;&|()"
HEREDOC = re.compile(r"""<<(-?)[ \t]*(?:'([^']*)'|"([^"]*)"|(\\?[\w.-]+))""")
REDIRECT_OPERATOR = re.compile(r"&>>?|<<<|<<-|<<|<>|<&|<|>>|>&|>\||>")
REDIRECT = re.compile(r"([0-9]*(?:" + REDIRECT_OPERATOR.pattern + r"))(.*)", re.S)


def expansion_span(text, position):
    if text[position] == "`":
        return position + 1, "`"
    if text.startswith("$(", position):
        return position + 2, ")"
    if text.startswith("${", position):
        return position + 2, "}"
    return None


def shell_commands(script, position=0, terminator=None):
    """Split command lists while retaining substitution text inside its word."""
    commands = []
    words = []
    word = []
    substitutions = []
    quote = None
    depth = 0
    heredocs = []
    while position < len(script):
        char = script[position]
        if char == "\\" and quote != "'" and position + 1 < len(script):
            word.append(script[position:position + 2])
            position += 2
            continue
        if char == terminator and not quote and depth == 0:
            break
        if char == quote or (char == "'" and quote == "$'"):
            quote = None
        elif not quote and script.startswith("$'", position):
            quote = "$'"
            word.append(quote)
            position += 2
            continue
        elif not quote and char in ("'", '"'):
            quote = char
        elif quote not in ("'", "$'") and (span := expansion_span(script, position)):
            begin, closing = span
            nested, inner, end = shell_commands(script, begin, closing)
            if closing != "}":
                substitutions.append(nested)
            substitutions.extend(inner)
            word.append(script[position:end + 1])
            position = end + 1
            continue
        elif not quote and (operator := REDIRECT_OPERATOR.match(script, position)):
            if word and (not re.fullmatch(r"[0-9]+", "".join(word)) or char == "&"):
                words.append("".join(word))
                word = []
            heredoc = HEREDOC.match(script, position) if operator[0] in ("<<", "<<-") else None
            if heredoc:
                # Remember the delimiter. The body is read after the end of this line.
                quoted = heredoc[2] is not None or heredoc[3] is not None or heredoc[4].startswith("\\")
                delimiter = next(group for group in heredoc.groups()[1:] if group is not None).lstrip("\\")
                heredocs.append((bool(heredoc[1]), delimiter, quoted))
                words.append("".join(word) + heredoc[0])
                word = []
                position = heredoc.end()
            else:
                word.append(operator[0])
                position = operator.end()
            continue
        elif not quote and char == "(" and word and word[-1] == "=":
            # An array literal such as FILES=(a "b") is one assignment word. Its elements
            # are data, but substitutions inside them still run.
            _, inner, end = shell_commands(script, position + 1, ")")
            substitutions.extend(inner)
            word.append(script[position:end + 1])
            position = end + 1
            continue
        elif not quote and char == "#" and not word:
            newline = script.find("\n", position)
            position = len(script) if newline == -1 else newline
            continue
        elif not quote and (char.isspace() or char in SEPARATORS):
            if word:
                words.append("".join(word))
                word = []
            if char in SEPARATORS and words:
                commands.append(words)
                words = []
            if char == "(":
                depth += 1
            elif char == ")" and depth:
                depth -= 1
            position += 1
            if char == "\n":
                for strip_tabs, delimiter, quoted in heredocs:
                    lines = []
                    while True:
                        if position >= len(script):
                            raise ValueError("unterminated here-document")
                        end = script.find("\n", position)
                        end = len(script) if end == -1 else end
                        line = script[position:end].rstrip("\r")
                        position = min(end + 1, len(script))
                        if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                            break
                        lines.append(line)
                    if not quoted:
                        # An unquoted here-document still runs $(...) and backticks.
                        body = "\n".join(lines).replace("\\", "\\\\").replace('"', '\\"')
                        substitutions.extend(shell_commands('"' + body + '"')[1])
                heredocs = []
            continue
        word.append(char)
        position += 1

    if quote or (terminator and position == len(script)):
        raise ValueError("unclosed shell quote or substitution")
    if word:
        words.append("".join(word))
    if words:
        commands.append(words)
    return commands, substitutions, position


ANSI_ESCAPE = re.compile(
    r"""\\(?:[abefEnrtv\\'"?]|[0-7]{1,3}|x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}"""
    r"""|U[0-9a-fA-F]{1,8}|c[\s\S]|[\s\S])"""
)
ANSI_SIMPLE = dict(zip("abefEnrtv\\'\"?", "\a\b\x1b\f\x1b\n\r\t\v\\'\"?"))


def decode_ansi_escape(match):
    escape = match[0][1:]
    if escape in ANSI_SIMPLE:
        return ANSI_SIMPLE[escape]
    if escape[0] in "01234567":
        return chr(int(escape, 8) % 256)
    if len(escape) > 1:
        if escape[0] == "c":
            if escape[1] == "?":
                return "\x7f"
            return chr(ord(escape[1].upper()) & 31) if escape[1].isascii() else match[0]
        return chr(int(escape[1:], 16))
    return match[0]


def unquote(word):
    """Remove shell quoting from one word without expanding it."""
    result = []
    position = 0
    quote = None
    while position < len(word):
        char = word[position]
        if char == quote or (char == "'" and quote == "$'"):
            quote = None
        elif not quote and word.startswith(("$'", '$"'), position):
            quote = "$'" if word[position + 1] == "'" else '"'
            position += 2
            continue
        elif not quote and char in ("'", '"'):
            quote = char
        elif char == "\\" and quote != "'":
            if quote == "$'":
                escape = ANSI_ESCAPE.match(word, position)
                if escape is None:
                    raise ValueError("unfinished ANSI-C escape")
                result.append(decode_ansi_escape(escape))
                position = escape.end()
                continue
            if position + 1 == len(word):
                raise ValueError("unfinished shell escape")
            following = word[position + 1]
            if not quote or following in '$`"\\\n':
                if following != "\n":
                    result.append(following)
                position += 2
                continue
            result.append(char)
        elif quote not in ("'", "$'") and (span := expansion_span(word, position)):
            begin, end = span
            _, _, stop = shell_commands(word, begin, end)
            result.append(word[position:stop + 1])
            position = stop + 1
            continue
        else:
            result.append(char)
        position += 1
    if quote:
        raise ValueError("unclosed shell quote")
    return "".join(result)


def git_push_args(args):
    option = None
    for word in args:
        if option:
            if option == "-c" and re.search(r"^alias\.[^=]+=.*push", word, re.S):
                return True
            option = None
        elif not word.startswith("-"):
            return word == "push" or any(char in word for char in "$`*?[")
        elif word.startswith("-calias.") and re.search(r"=.*push", word, re.S):
            return True
        elif word in GIT_OPTIONS_WITH_VALUE:
            option = word
    return False


def strip_redirects(raw_words):
    args = []
    words = iter(raw_words)
    for word in words:
        redirect = REDIRECT.fullmatch(word)
        if redirect is None:
            args.append(unquote(word))
        elif not redirect[2]:
            next(words, None)
    return args


def shell_push_args(args):
    command_string = False
    stdin = False
    options = iter(args)
    for word in options:
        if word in SHELL_OPTIONS_WITH_VALUE:
            next(options, None)
        elif word == "--":
            break
        elif word == "-" or not word.startswith(("-", "+")):
            break
        elif word.startswith("-") and not word.startswith("--"):
            command_string |= "c" in word[1:]
            stdin |= "s" in word[1:]
    else:
        return True  # A missing command string or a shell reading stdin.

    if word == "--":
        word = next(options, "-")
    if command_string:
        return (bool(VARIABLE.fullmatch(word) or DYNAMIC_SUBSTITUTION.search(word))
                or runs_git_push(word))
    return stdin or word == "-" or bool(
        re.fullmatch(r"/dev/stdin|/(?:dev/fd|proc/self/fd)/[0-9]+", word)
    )


def command_name(command):
    """Find the basename without treating slashes in expansions as path separators."""
    parts = []
    position = 0
    while position < len(command):
        if span := expansion_span(command, position):
            begin, end = span
            _, _, stop = shell_commands(command, begin, end)
            parts.append("$")
            position = stop + 1
        else:
            parts.append(command[position])
            position += 1
    return "".join(parts).rsplit("/", 1)[-1]


def command_push(words, assignments):
    while words and (words[0] in COMMAND_PREFIXES or ASSIGNMENT.fullmatch(words[0])):
        words = words[1:]
    if not words:
        return False

    command, *args = words
    variable = VARIABLE.fullmatch(command)
    if variable and (variable_name := variable[1] or variable[2]) in assignments:
        resolved = shlex.split(assignments[variable_name])
        return command_push(resolved + args, assignments) if resolved else command_push(args, assignments)

    name = command_name(command)
    if name in SHELLS:
        return shell_push_args(args)
    if name == "git-push":
        return True
    if name == "git":
        return git_push_args(args)
    if name == "eval":
        return (any(VARIABLE.fullmatch(word) or DYNAMIC_SUBSTITUTION.search(word) for word in args)
                or runs_git_push(" ".join(args)))
    # Only a name made purely of expansions can hide git or a shell: GIT:-git, SH, A then B.
    dynamic = DYNAMIC_NAME.fullmatch(name) is not None
    if dynamic and (git_push_args(args) or shell_push_args(args)):
        return True
    return (dynamic or name in WRAPPERS) and any(
        command_push(words[index:], assignments) for index in range(1, len(words))
    )


def runs_git_push(script):
    """Detect git pushes in inline shell commands, including indirect calls."""
    # Script files, composite actions, uses: steps, aliases in Git config files,
    # and pushes via other programs (such as gh or the HTTP API) are outside this scan.
    try:
        commands, substitutions, _ = shell_commands(script.replace("\\\n", ""))
        for command_list in [*substitutions, commands]:
            assignments = {}
            for raw_words in command_list:
                words = strip_redirects(raw_words)
                if command_push(words, assignments):
                    return True
                if words and words[0] in {"export", "local", "declare", "readonly", "typeset"}:
                    words = [word for word in words[1:] if not word.startswith(("-", "+"))]
                    matches = list(filter(None, map(ASSIGNMENT.fullmatch, words)))
                else:
                    matches = [ASSIGNMENT.fullmatch(word) for word in words]
                    if not words or not all(matches):
                        continue
                for match in matches:
                    name, element, append, value = match.groups()
                    if element or append or "$" in value or "`" in value:
                        assignments.pop(name, None)
                    else:
                        assignments[name] = value
    except (ValueError, RecursionError):
        return True
    return False

TOKEN = re.compile(
    r"""\s*(\|\||&&|==|!=|<=|>=|[<>!(),.\[\]]|'(?:[^']|'')*'|"""
    r"""-?(?:0[xX][0-9a-fA-F]+|\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|[A-Za-z_*][\w-]*)"""
)
IDENTIFIER = re.compile(r"[A-Za-z_*][\w-]*$")
PRECEDENCE = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 4, ">": 4, "<=": 4, ">=": 4}


class Expression:
    def __init__(self, text):
        text = text.strip()
        if text.startswith("${{") and text.endswith("}}"):
            text = text[3:-2].strip()
        self.tokens = []
        position = 0
        while position < len(text):
            match = TOKEN.match(text, position)
            if not match:
                raise ValueError("unsupported expression token")
            self.tokens.append(match[1])
            position = match.end()
        self.tokens.reverse()

    def peek(self):
        return self.tokens[-1] if self.tokens else None

    def take(self, expected=None):
        token = self.peek()
        if token is None or (expected is not None and token != expected):
            raise ValueError("unexpected expression token")
        return self.tokens.pop()

    def parse(self, minimum=1):
        left = self.operand()
        while PRECEDENCE.get(self.peek(), 0) >= minimum:
            operator = self.take()
            right = self.parse(PRECEDENCE[operator] + 1)
            if operator in ("==", "!="):
                # Equality is symmetric. Canonicalize both spellings of the atom.
                left, right = sorted((left, right), key=repr)
            left = (operator, left, right)
        return left

    def operand(self):
        token = self.take()
        if token == "!":
            return ("!", self.operand())
        if token == "(":
            value = self.parse()
            self.take(")")
        elif token.startswith("'"):
            value = ("string", token[1:-1].replace("''", "'").lower())
        elif IDENTIFIER.fullmatch(token):
            name = token.lower()
            if self.peek() == "(":
                self.take("(")
                arguments = []
                if self.peek() != ")":
                    arguments.append(self.parse())
                    while self.peek() == ",":
                        self.take(",")
                        arguments.append(self.parse())
                self.take(")")
                value = ("call", name, tuple(arguments))
            elif name in ("true", "false", "null"):
                value = ("constant", name == "true")
            else:
                value = ("context", name)
        elif token[0].isdigit() or token.startswith("-"):
            value = ("number", token)
        else:
            raise ValueError("expected expression operand")
        while self.peek() in (".", "["):
            if self.take() == ".":
                name = self.take()
                if not IDENTIFIER.fullmatch(name):
                    raise ValueError("expected property name")
                key = ("string", name.lower())
            else:
                key = self.parse()
                self.take("]")
            value = ("property", value, key)
        return value


def parse_expression(text):
    expression = Expression(text)
    tree = expression.parse()
    if expression.peek() is not None:
        raise ValueError("unexpected trailing expression tokens")
    return tree


def atoms(tree):
    operator, *terms = tree
    if operator in ("||", "&&", "!"):
        return set().union(*(atoms(term) for term in terms))
    if operator in ("constant", "string", "number"):
        return set()
    return {tree}


def evaluate(tree, assignment):
    operator, *terms = tree
    if operator == "&&":
        return all(evaluate(term, assignment) for term in terms)
    if operator == "||":
        return any(evaluate(term, assignment) for term in terms)
    if operator == "!":
        return not evaluate(terms[0], assignment)
    if operator in ("constant", "string"):
        return bool(terms[0])
    if operator == "number":
        number = terms[0]
        return bool(int(number, 16) if "x" in number.lower() else float(number))
    return assignment[tree]


def gated(fields, guard):
    try:
        tree = parse_expression(field_value(fields, "if"))
        target = parse_expression(guard)
        free = list(atoms(tree) - {target})
        for values in product((False, True), repeat=len(free)):
            assignment = dict(zip(free, values))
            assignment[target] = False
            if evaluate(tree, assignment):
                return False
        return True
    except (ValueError, KeyError, RecursionError):
        return False
