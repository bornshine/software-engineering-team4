"""Recognize the explicit interaction-copy read forms used by L3 modules."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass


COPY_KEY = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
COPY_READ_INSTRUCTIONS = (
    "读取界面文案时使用 readInteractionCopy('键')（JavaScript）、"
    "read_interaction_copy(\"键\")（GDScript），或直接从 interaction_copy 用字面量键读取。"
    "这些函数由模块实现，读取加载好的 narrative.interaction_copy。"
    "有多个条件分支时，每个分支用自己的字面量键读取；事件名、内部状态和动作 ID 独立使用。"
)

_READERS = {"readInteractionCopy", "read_interaction_copy", "copyText", "copy_text"}
_IDENTIFIER = re.compile(r"[a-zA-Z_$][a-zA-Z0-9_$]*")
_INTERPOLATION = re.compile(r"\\[\s\S]|\$\{")
_CODE_TOKENS = (
    r"""'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|'(?:\\[\s\S]|[^'\\])*'|"(?:\\[\s\S]|[^"\\])*"|`(?:\\[\s\S]|[^`\\])*`"""
    r"|[a-zA-Z_$][a-zA-Z0-9_$]*|\?\.|=>|===?|!==?|\?\?=|\|\|=|&&=|[+*/%-]=|[^\s]"
)
_JS_TOKENS = re.compile(r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|" + _CODE_TOKENS)
_GD_TOKENS = re.compile(r"(?P<comment>\#[^\n]*)|" + _CODE_TOKENS)
_REGEX_LITERAL = re.compile(r"/(?:\\[^\n]|\[(?:\\[^\n]|[^\]\\\n])*\]|[^/\[\\\n])+/[a-z]*")
_REGEX_PREFIXES = {"", "(", "[", "{", "=", "=>", ":", ";", ",", "!", "?", "return", "case", "throw"}


@dataclass(frozen=True)
class CopyRead:
    line: int
    key: str | None


def _code_tokens(source: str, start: int, end: int, gdscript: bool) -> Iterator[re.Match[str]]:
    pattern = _GD_TOKENS if gdscript else _JS_TOKENS
    previous = ""
    while match := pattern.search(source, start, end):
        start = match.end()
        if match.lastgroup == "comment":
            continue
        if not gdscript and match[0] == "/" and previous in _REGEX_PREFIXES:
            literal = _REGEX_LITERAL.match(source, match.start(), end)
            if literal is not None:
                match = literal
                start = match.end()
        previous = match[0]
        yield match


def _closing_tokens(tokens: list[str]) -> dict[int, int]:
    openings: list[int] = []
    closings: dict[int, int] = {}
    for index, token in enumerate(tokens):
        if token in ("(", "[", "{"):
            openings.append(index)
        elif token in (")", "]", "}") and openings:
            start = openings[-1]
            if token == {"(": ")", "[": "]", "{": "}"}[tokens[start]]:
                closings[openings.pop()] = index
    return closings


def _key_argument(tokens: list[str]) -> str | None:
    if len(tokens) != 1:
        return None
    token = tokens[0]
    if token[:3] in ("'''", '"""'):
        return token[3:-3]
    if token[:1] in ("'", '"', "`") and "\\" not in token and "${" not in token:
        return token[1:-1]
    return None


def _template_copy_reads(template: str, line: int) -> list[CopyRead]:
    reads: list[CopyRead] = []
    cursor = 1
    while marker := _INTERPOLATION.search(template, cursor):
        cursor = marker.end()
        if marker[0] != "${":
            continue
        depth = 1
        for part in _code_tokens(template, cursor, len(template) - 1, gdscript=False):
            if part[0] == "{":
                depth += 1
            elif part[0] == "}":
                depth -= 1
                if depth == 0:
                    offset = line - 1 + template.count("\n", 0, cursor)
                    expression = template[cursor:part.start()]
                    reads.extend(CopyRead(offset + read.line, read.key) for read in find_copy_reads(expression))
                    cursor = part.end()
                    break
    return reads


def find_copy_reads(source: str, *, gdscript: bool = False) -> list[CopyRead]:
    matches = list(_code_tokens(source, 0, len(source), gdscript))
    tokens = [match[0] for match in matches]
    closings = _closing_tokens(tokens)
    source_lines = source.splitlines()
    line = 1
    previous = 0
    lines: list[int] = []
    for match in matches:
        line += source.count("\n", previous, match.start())
        lines.append(line)
        previous = match.start()

    # A reader forwards its own parameter to the table. Its callers are
    # checked at the call site. Scope the exemption to that reader's body.
    definitions: set[int] = set()
    forwarded: list[tuple[int, int, str]] = []
    for index, token in enumerate(tokens):
        if token not in _READERS:
            continue
        previous_token = tokens[index - 1] if index else ""
        assignment = tokens[index + 1:index + 2] == ["="]
        start = index + (2 if assignment else 1)
        if assignment and tokens[start:start + 1] == ["function"]:
            start += 1
        if assignment and tokens[start + 1:start + 2] == ["=>"]:
            params = tokens[start:start + 1]
            body = start + 2
        else:
            end = closings.get(start)
            if end is None or tokens[start] != "(":
                continue
            following = tokens[end + 1:end + 2]
            arrow = assignment and following == ["=>"]
            if previous_token not in {"function", "func"} and following != ["{"] and not arrow:
                continue
            params = tokens[start + 1:end]
            body = end + 2 if arrow else end + 1
        definitions.add(index)
        if not params or not _IDENTIFIER.fullmatch(params[0]):
            continue
        limit = closings.get(body)
        if limit is None:
            # An indented GDScript body, or an expression-bodied JS arrow.
            indent = len(source_lines[lines[index] - 1]) - len(source_lines[lines[index] - 1].lstrip())
            limit = len(tokens)
            for pos in range(body + 1, len(tokens)):
                if assignment and tokens[pos] == ";" and lines[pos] == lines[index]:
                    limit = pos
                    break
                text = source_lines[lines[pos] - 1]
                if lines[pos] > lines[index] and len(text) - len(text.lstrip()) <= indent:
                    limit = pos
                    break
        forwarded.append((body, limit, params[0]))

    reads: list[CopyRead] = []
    for index, token in enumerate(tokens):
        if token.startswith("`"):
            reads.extend(_template_copy_reads(token, lines[index]))
            continue
        start = index + 1
        table = token == "interaction_copy"
        if token in ('"interaction_copy"', "'interaction_copy'"):
            table = tokens[index - 1:index] == ["["] and tokens[start:start + 1] == ["]"]
            if table:
                start += 1
        member = tokens[start:start + 1]
        if member == ["?."]:
            start += 1
            member = tokens[start:start + 1]
            if table and member and _IDENTIFIER.fullmatch(member[0]):
                start -= 1
                member = ["."]
        if table and member == ["."]:
            name = tokens[start + 1:start + 2]
            if name == ["get"] and tokens[start + 2:start + 3] == ["("]:
                start += 2
            elif name and _IDENTIFIER.fullmatch(name[0]):
                if tokens[start + 2:start + 3] != ["="]:
                    reads.append(CopyRead(lines[index], name[0]))
                continue
        elif not (table and member == ["["]) and not (
            token in _READERS and index not in definitions and member == ["("]
        ):
            continue
        end = closings.get(start)
        if end is None:
            continue
        if table and tokens[start] == "[" and tokens[end + 1:end + 2] == ["="]:
            continue
        arg_start = start + 1
        arg_end = arg_start
        while arg_end < end and tokens[arg_end] != ",":
            arg_end = closings.get(arg_end, arg_end) + 1
        arg = tokens[arg_start:arg_end]
        key = _key_argument(arg)
        if table and key is None and any(
            left <= index < right and arg == [parameter] for left, right, parameter in forwarded
        ):
            continue
        reads.append(CopyRead(lines[index], key))
    return sorted(reads, key=lambda read: read.line)
