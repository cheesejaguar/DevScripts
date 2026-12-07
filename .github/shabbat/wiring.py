"""Read the workflow fields and GitHub expression subset used by the gate checker."""

import re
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


# Keep quoted words intact and consume comments before scanning command separators.
SHELL_TOKEN = re.compile(
    r"""(?P<comment>\#[^\n]*)|(?P<separator>[\n;&|()]+)|(?P<word>"""
    r"""(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.|[^\s;&|()'"\\])+)|[^ \t\r]""",
    re.DOTALL,
)
COMMAND_PREFIXES = {"if", "then", "elif", "else", "while", "until", "do", "!", "{", "command", "exec"}
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}


def runs_git_push(script):
    """Find direct git push commands in shell command lists."""
    command_start = True
    git_options = None
    for token in SHELL_TOKEN.finditer(script.replace("\\\n", "")):
        if token["comment"]:
            continue
        if token["separator"]:
            command_start = True
            git_options = None
            continue
        word = token[0]
        if command_start:
            if word in COMMAND_PREFIXES or re.match(r"[a-zA-Z_]\w*=", word):
                continue
            git_options = word.strip("'\x22").rsplit("/", 1)[-1] == "git"
            command_start = False
        elif git_options == "value":
            git_options = True
        elif git_options:
            if word.strip("'\x22") == "push":
                return True
            if word in GIT_OPTIONS_WITH_VALUE:
                git_options = "value"
            elif not word.startswith("-"):
                git_options = False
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
