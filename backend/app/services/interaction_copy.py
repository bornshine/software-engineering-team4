"""Trace interaction-copy reads to their statically visible key sources."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field


COPY_KEY = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
COPY_READ_INSTRUCTIONS = (
    "读取界面文案时使用 readInteractionCopy('键')（JavaScript）、"
    "read_interaction_copy(\"键\")（GDScript），或直接从 interaction_copy 用字面量键读取。"
    "这些函数由模块实现，读取加载好的 narrative.interaction_copy。"
    "允许通过可追踪的本地函数参数、返回值、对象属性和局部变量传递键，所有可能到达读取点的分支都必须使用冻结键。"
    "事件名、内部状态和动作 ID 独立使用。"
)

_READERS = {"readInteractionCopy", "read_interaction_copy", "copyText", "copy_text"}
_AUDIO_LOOKUPS = {
    "playSound", "playAudio", "playSfx", "playSFX", "playBgm", "playVoice", "getAudio",
    "play_sound", "play_audio", "play_sfx", "play_bgm", "play_voice", "get_audio",
}
_ASSET_LOOKUPS = _AUDIO_LOOKUPS | {
    "getEntry", "getImage", "getJson", "resolvePath", "getTexture", "getAsset", "loadAsset",
    "get_entry", "get_image", "get_json", "resolve_path", "get_texture", "get_asset", "load_asset",
}
_ASSET_ID = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
_IDENTIFIER = re.compile(r"[a-zA-Z_$][a-zA-Z0-9_$]*")
_INTERPOLATION = re.compile(r"\\[\s\S]|\$\{")
_CODE_TOKENS = (
    r"""'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|'(?:\\[\s\S]|[^'\\])*'|"(?:\\[\s\S]|[^"\\])*"|`(?:\\[\s\S]|[^`\\])*`"""
    r"|[a-zA-Z_$][a-zA-Z0-9_$]*|\?\.|=>|:=|===?|!==?|\?\?=|\|\|=|&&=|\+\+|--|\?\?|\|\||[+*/%-]=|[^\s]"
)
_JS_TOKENS = re.compile(r"(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)|" + _CODE_TOKENS)
_GD_TOKENS = re.compile(r"(?P<comment>\#[^\n]*)|" + _CODE_TOKENS)
_REGEX_LITERAL = re.compile(r"/(?:\\[^\n]|\[(?:\\[^\n]|[^\]\\\n])*\]|[^/\[\\\n])+/[a-z]*")
_REGEX_PREFIXES = {"", "(", "[", "{", "=", "=>", ":", ";", ",", "!", "?", "return", "case", "throw"}


@dataclass(frozen=True)
class CopyRead:
    line: int
    key: str | None
    trace: tuple[str, ...] = field(default=(), compare=False)
    reason: str = field(default="", compare=False)


@dataclass(frozen=True)
class AssetRead:
    asset_id: str
    line: int
    audio: bool
    trace: tuple[str, ...]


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


def _source_tokens(source: str, start: int, end: int, gdscript: bool) -> Iterator[tuple[str, int]]:
    for match in _code_tokens(source, start, end, gdscript):
        if not match[0].startswith("`") or not _INTERPOLATION.search(match[0]):
            yield match[0], match.start()
            continue
        # Expose interpolation expressions in their surrounding lexical
        # scope and model their string fragments as concatenation.
        yield "(", match.start()
        cursor = match.start() + 1
        fragment = cursor
        while marker := _INTERPOLATION.search(source, cursor, match.end() - 1):
            cursor = marker.end()
            if marker[0] != "${":
                continue
            depth = 1
            for part in _code_tokens(source, cursor, match.end() - 1, False):
                depth += (part[0] == "{") - (part[0] == "}")
                if depth == 0:
                    if marker.start() > fragment:
                        yield json.dumps(source[fragment:marker.start()], ensure_ascii=False), fragment
                        yield "+", marker.start()
                    yield "(", marker.start()
                    yield from _source_tokens(source, cursor, part.start(), False)
                    yield ")", part.start()
                    yield "+", part.end()
                    cursor = part.end()
                    fragment = cursor
                    break
        yield json.dumps(source[fragment:match.end() - 1], ensure_ascii=False), fragment
        yield ")", match.end() - 1


Span = tuple[int, int]
_ASSIGNMENTS = {"=", "+=", "-=", "*=", "/=", "%=", "??=", "||=", "&&=", "++", "--"}
_CONTROL_WORDS = {"if", "elif", "for", "while", "switch", "catch", "with", "match"}
_FUNCTION_KEYWORDS = {"function", "func"}


@dataclass(frozen=True)
class _Function:
    at: int
    name_at: int
    name: str
    params: tuple[str, ...]
    defaults: tuple[Span | None, ...]
    body: Span


@dataclass(frozen=True)
class _Binding:
    at: int
    value: Span
    function_scoped: bool


@dataclass(frozen=True)
class _Conditional:
    arms: tuple[Span, ...]
    end: int
    exhaustive: bool


class _CopyTrace:
    def __init__(self, source: str, gdscript: bool) -> None:
        self.gdscript = gdscript
        self.tokens: list[str] = []
        self.lines: list[int] = []
        self.source_lines = source.split("\n")
        line = 1
        last = 0
        for token, offset in _source_tokens(source, 0, len(source), gdscript):
            line += source.count("\n", last, offset)
            self.tokens.append(token)
            self.lines.append(line)
            last = offset
        self.closing = _closing_tokens(self.tokens)
        self.scopes: list[tuple[int, ...]] = []
        blocks: list[int] = []
        for at, token in enumerate(self.tokens):
            if blocks and self.closing[blocks[-1]] == at:
                blocks.pop()
            self.scopes.append(tuple(blocks))
            if token == "{" and at in self.closing:
                blocks.append(at)
        self.functions = self._functions()
        self.bindings: dict[str, list[_Binding]] = {}
        self.calls: dict[str, list[int]] = {}
        self.names: dict[str, list[int]] = {}
        definitions = {function.name_at for function in self.functions}
        for at, token in enumerate(self.tokens):
            if not _IDENTIFIER.fullmatch(token):
                continue
            self.names.setdefault(token, []).append(at)
            if self._call_open(at) is not None and at not in definitions and self._token(at - 1) not in _FUNCTION_KEYWORDS:
                self.calls.setdefault(token, []).append(at)
            if self._token(at - 1) in {"const", "let", "var"}:
                self._add_bindings(at)
        self.callers: dict[_Function, list[int]] = {}
        for name, positions in self.calls.items():
            for at in positions:
                function = self._called_function(name, at)
                if function is not None:
                    self.callers.setdefault(function, []).append(at)

    def _token(self, index: int) -> str:
        return self.tokens[index] if 0 <= index < len(self.tokens) else ""

    def _call_open(self, at: int) -> int | None:
        paren = at + 1 + (self._token(at + 1) == "?.")
        return paren if self._token(paren) == "(" and paren in self.closing else None

    def _top_level(self, span: Span) -> Iterator[int]:
        index, end = span
        while index < end:
            yield index
            index = self.closing.get(index, index) + 1

    def _split(self, span: Span) -> list[Span]:
        start, end = span
        args: list[Span] = []
        for index in self._top_level(span):
            if self.tokens[index] == ",":
                args.append((start, index))
                start = index + 1
        if start < end:
            args.append((start, end))
        return args

    def _expression_end(self, start: int) -> int:
        continuation = {".", "?.", "?", ":", "??", "||", "+"}
        if self.gdscript:
            continuation.update({"else", "if"})
        for at in self._top_level((start, len(self.tokens))):
            if self.tokens[at] in {";", ",", "}", ")", "]"}:
                return at
            if at > start and self.lines[at] > self.lines[at - 1]:
                if self.gdscript and self.tokens[at] in {"elif", "else"} and self._indent(at) <= self._indent(start):
                    return at
                if not {self.tokens[at], self.tokens[at - 1]} & continuation:
                    return at
        return len(self.tokens)

    def _add_bindings(self, at: int) -> None:
        function_scoped = not self.gdscript and self._token(at - 1) == "var"
        while _IDENTIFIER.fullmatch(self._token(at)):
            start = at + 1
            if self.gdscript and self._token(start) == ":":
                start += 2
            value_start = start + 1 if self._token(start) in {"=", ":="} else start
            end = self._expression_end(value_start) if value_start != start else start
            self.bindings.setdefault(self.tokens[at], []).append(_Binding(at, (value_start, end), function_scoped))
            if self.gdscript or self._token(end) != ",":
                break
            at = end + 1

    def _indent(self, at: int) -> int:
        text = self.source_lines[self.lines[at] - 1]
        return len(text) - len(text.lstrip())

    def _functions(self) -> list[_Function]:
        result: list[_Function] = []
        for at, token in enumerate(self.tokens):
            assignment = self._token(at + 1) == "="
            name_at = at
            if token in _FUNCTION_KEYWORDS:
                name_at = at + 1 if _IDENTIFIER.fullmatch(self._token(at + 1)) else -1
                if self._token(at - 1) == "=" and name_at < 0:
                    continue  # Handled at the variable binding.
                start = name_at + 1 if name_at >= 0 else at + 1
            elif assignment and _IDENTIFIER.fullmatch(token):
                start = at + 2
                if self._token(start) == "function":
                    start += 1 + bool(_IDENTIFIER.fullmatch(self._token(start + 1)))
            elif not self.gdscript and _IDENTIFIER.fullmatch(token) and token not in _CONTROL_WORDS:
                start = at + 1
                if self._token(at - 1) not in {"{", "}", ",", ";", "static", "async"}:
                    continue
            else:
                continue
            if token not in _FUNCTION_KEYWORDS and self._token(at - 1) in _FUNCTION_KEYWORDS:
                continue

            close = self.closing.get(start)
            if self._token(start) == "(" and close is not None:
                arguments = self._split((start + 1, close))
                params = tuple(self.tokens[left] for left, _ in arguments)
                defaults = tuple(
                    next(((i + 1, right) for i in self._top_level((left, right)) if self._token(i) == "="), None)
                    for left, right in arguments
                )
                body = close + 1
            elif assignment and self._token(start + 1) == "=>":
                params = (self._token(start),)
                defaults = (None,)
                body = start + 1
            else:
                continue
            if self._token(body) == "=>":
                body += 1
                end = self._expression_end(body)
            elif self.gdscript and token == "func":
                indent = self._indent(at)
                while body < len(self.tokens) and self.lines[body] == self.lines[at]:
                    body += 1
                end = next((i for i in range(body, len(self.tokens)) if self._indent(i) <= indent), len(self.tokens))
            elif self._token(body) == "{" and body in self.closing:
                if token not in _FUNCTION_KEYWORDS and not assignment and self.lines[body] != self.lines[body - 1]:
                    continue
                end = self.closing[body]
                body += 1
            else:
                continue
            if self._token(body) == "{" and not self.gdscript and body in self.closing:
                end = self.closing[body]
                body += 1
            # A parameter pattern cannot be mistaken for an identifier.
            result.append(_Function(at, name_at, self._token(name_at), params, defaults, (body, end)))
        return result

    def _owner(self, at: int) -> _Function | None:
        return next((f for f in reversed(self.functions) if f.body[0] <= at < f.body[1]), None)

    def _parameter_owner(self, name: str, at: int) -> _Function | None:
        return next((f for f in reversed(self.functions) if f.body[0] <= at < f.body[1] and name in f.params), None)

    def _visible(self, at: int, ref: int, function_scoped: bool = False) -> bool:
        owner = self._owner(at)
        scope = self.scopes[at]
        if not self.gdscript and not function_scoped and self.scopes[ref][:len(scope)] != scope:
            return False
        return owner is None or owner.body[0] <= ref < owner.body[1]

    def _binding(self, name: str, ref: int) -> _Binding | None:
        candidates = [
            binding for binding in self.bindings.get(name, ())
            if self._visible(binding.at, ref, binding.function_scoped)
        ]
        owner = self._parameter_owner(name, ref)
        if owner is not None:
            candidates = [binding for binding in candidates if owner.body[0] <= binding.at < owner.body[1]]
        return max(candidates, key=lambda b: (len(self.scopes[b.at]), b.at), default=None)

    def _qualified(self, at: int) -> bool:
        return self._token(at - 1) in {".", "?."}

    def _called_function(self, name: str, at: int) -> _Function | None:
        if self._qualified(at) and not (self.gdscript and self._token(at - 2) == "self"):
            receiver = self._token(at - 2)
            if not _IDENTIFIER.fullmatch(receiver) or self._qualified(at - 2):
                return None
            if receiver == "this":
                methods = [f for f in self.functions if f.name == name and f.at == f.name_at and self._visible(f.at, at)]
            else:
                receiver_binding = self._binding(receiver, at)
                if receiver_binding is None or self._reassigned(receiver_binding) is not None:
                    return None
                left, right = self._unwrap(receiver_binding.value)
                if self._token(left) != "{" or self.closing.get(left) != right - 1:
                    return None
                methods = [
                    f for f in self.functions if f.name == name and left < f.at < right
                    and self.scopes[f.at][-1:] == (left,)
                ]
            return methods[0] if len(methods) == 1 else None
        if self._parameter_owner(name, at) is not None:
            return None
        binding = self._binding(name, at)
        options = [f for f in self.functions if f.name == name and self._visible(f.at, at) and f.at != at]
        if binding is not None:
            options = [f for f in options if f.name_at == binding.at]
        if not options:
            if binding is None or binding.at >= at:
                return None
            left, right = binding.value
            if right == left + 1 and self._token(left) != name:
                # An alias to a named function at the declaration site.
                options = [f for f in self.functions if f.name == self._token(left) and self._visible(f.at, left)]
        if not options:
            return None
        deepest = max(len(self.scopes[f.at]) for f in options)
        scoped = [f for f in options if len(self.scopes[f.at]) == deepest]
        return scoped[0] if len(scoped) == 1 else None

    def _arguments(self, at: int) -> list[Span]:
        paren = self._call_open(at)
        return self._split((paren + 1, self.closing[paren])) if paren is not None else []

    def _reassigned(self, binding: _Binding, *, include_members: bool = True) -> int | None:
        name = self.tokens[binding.at]
        for at in self.names[name]:
            if not binding.at < at or self._qualified(at) or self._binding(name, at) != binding:
                continue
            end = at + 1
            if include_members and self._token(end) in {".", "?."}:
                end += 2
            elif include_members and self._token(end) == "[":
                end = self.closing.get(end, end) + 1
            if self._token(end) in _ASSIGNMENTS or self._token(at - 1) in {"++", "--"}:
                return at
        return None

    def _unwrap(self, span: Span) -> Span:
        left, right = span
        while self._token(left) == "(" and self.closing.get(left) == right - 1:
            left += 1
            right -= 1
        return left, right

    def _table_alias(self, at: int, seen: frozenset[int] = frozenset()) -> bool:
        binding = self._binding(self._token(at), at)
        if binding is None or binding.at in seen or self._reassigned(binding, include_members=False) is not None:
            return False
        left, right = self._unwrap(binding.value)
        if binding.at >= at or left >= right:
            return False
        if self._token(right - 1) == "interaction_copy" and self._token(right - 2) in {".", "?."}:
            return True
        if self.tokens[max(left, right - 3):right] in (["[", "'interaction_copy'", "]"], ["[", '"interaction_copy"', "]"]):
            return True
        return right == left + 1 and (
            self._token(left) == "interaction_copy" or self._table_alias(left, seen | {binding.at})
        )

    def _member(self, span: Span) -> str | Span | None:
        left, right = span
        name = self._token(left)
        if not _IDENTIFIER.fullmatch(name):
            return None
        if right - left == 3 and self._token(left + 1) in {".", "?."}:
            return self._token(left + 2)
        if self._token(left + 1) == "[" and self.closing.get(left + 1) == right - 1:
            return left + 2, right - 1
        return None

    def _field(self, span: Span, name: str) -> Span | None:
        left, right = self._unwrap(span)
        if self.tokens[left:left + 4] == ["Object", ".", "freeze", "("] and self.closing.get(left + 3) == right - 1:
            left += 4
            right -= 1
        if self._token(left) != "{" or self.closing.get(left) != right - 1:
            return None
        for key_at, end in reversed(self._split((left + 1, right - 1))):
            token = self._token(key_at)
            if token == ".":  # An object spread can override an earlier field.
                return None
            key_end = key_at
            if token == "[" and (close := self.closing.get(key_at)) is not None:
                key = _key_argument(self.tokens[key_at + 1:close])
                if key is None:
                    return None
                key_end = close
            else:
                key = _key_argument([token]) or token
            if key == name and self._token(key_end + 1) in {":", "="}:
                return key_end + 2, end
        return None

    def _branches(self, span: Span) -> tuple[Span, Span] | None:
        left, right = span
        if self.gdscript:
            branch = next((i for i in self._top_level(span) if self.tokens[i] == "if"), None)
            other = next((i for i in self._top_level((branch + 1, right)) if self.tokens[i] == "else"), None) if branch is not None else None
            return ((left, branch), (other + 1, right)) if branch is not None and other is not None else None
        question = next((i for i in self._top_level(span) if self.tokens[i] == "?"), None)
        if question is None:
            return None
        depth = 1
        for at in self._top_level((question + 1, right)):
            depth += (self.tokens[at] == "?") - (self.tokens[at] == ":")
            if depth == 0:
                return (question + 1, at), (at + 1, right)
        return None

    def _statement_end(self, at: int, end: int) -> int:
        if at >= end:
            return end
        if not self.gdscript and self._token(at) == "{" and at in self.closing:
            return min(end, self.closing[at] + 1)
        if self._token(at) == "if" and (conditional := self._conditional(at, end)):
            return conditional.end
        continuation = {".", "?.", "?", ":", "??", "||", "+", "=", ":="}
        for token_at in self._top_level((at, end)):
            token = self._token(token_at)
            if token == ";":
                return token_at + 1
            if not self.gdscript and token_at > at and token in {"else", "}"}:
                return token_at
            if token_at > at and self.lines[token_at] > self.lines[token_at - 1]:
                if self.gdscript and self._token(token_at - 1) == ":" and self._indent(token_at) > self._indent(at):
                    return next((i for i in range(token_at, end) if self._indent(i) <= self._indent(at)), end)
                if not {token, self._token(token_at - 1)} & continuation:
                    return token_at
        return end

    def _conditional(self, at: int, end: int) -> _Conditional | None:
        arms: list[Span] = []
        header = at
        exhaustive = False
        while header < end:
            keyword = self._token(header)
            if self.gdscript:
                colon = next((i for i in self._top_level((header + 1, end))
                              if self._token(i) == ":" or self.lines[i] > self.lines[header]), None)
                if colon is None or self._token(colon) != ":" or self.lines[colon] != self.lines[header]:
                    return None
                start = colon + 1
                if start >= end:
                    return None
                if self.lines[start] == self.lines[header]:
                    after = self._statement_end(start, end)
                else:
                    indent = self._indent(header)
                    after = next((i for i in range(start, end) if self._indent(i) <= indent), end)
                    if after == start:
                        return None
                arms.append((start, after))
                exhaustive = keyword == "else"
                if exhaustive or after >= end or self._indent(after) != self._indent(at) or self._token(after) not in {"elif", "else"}:
                    return _Conditional(tuple(arms), after, exhaustive)
                header = after
                continue

            if keyword == "if":
                if self._token(header + 1) != "(" or (close := self.closing.get(header + 1)) is None:
                    return None
                start = close + 1
            else:
                start = header + 1
                exhaustive = True
            if start >= end:
                return None
            after = self._statement_end(start, end)
            arms.append((start + 1, after - 1) if self._token(start) == "{" else (start, after))
            if exhaustive or self._token(after) != "else" or after >= end:
                return _Conditional(tuple(arms), after, exhaustive)
            header = after + (self._token(after + 1) == "if")
        return None

    def _flow_values(
        self, body: Span, read_at: int, writes: dict[int, Span | None], values: set[Span | None],
    ) -> set[Span | None]:
        at, end = body
        while values and at < min(read_at, end):
            if self._token(at) == "if" and (conditional := self._conditional(at, end)):
                selected = next((arm for arm in conditional.arms if arm[0] <= read_at < arm[1]), None)
                if selected is not None:
                    return self._flow_values(selected, read_at, writes, values)
                if read_at < conditional.end:
                    return values | {value for point, value in writes.items() if at <= point < read_at}
                outcomes = [self._flow_values(arm, arm[1], writes, values) for arm in conditional.arms]
                values = set().union(*outcomes) if conditional.exhaustive else values.union(*outcomes)
                at = conditional.end
                continue
            after = self._statement_end(at, end)
            if self._token(at) in {"return", "throw"} and after <= read_at:
                return set()
            if at in writes:
                values = {writes[at]}
            # Writes hidden within loops, callbacks or expressions are possible, not unconditional.
            values = values | {value for point, value in writes.items() if at < point < min(read_at, after)}
            at = after
        return values

    def _field_assignment(self, at: int, member: str) -> tuple[int, bool] | None:
        end = at + 1
        if self._token(end) == "[":
            close = self.closing.get(end)
            if close is None:
                return None
            field = _key_argument(self.tokens[end + 1:close])
            end = close + 1
        elif self._token(end) in {".", "?."}:
            field = self._token(end + 1)
            end += 2
        else:
            return None
        return (end, field is None) if field is None or field == member else None

    def _aliased_field_write(self, binding: _Binding, ref: int, member: str) -> bool:
        # A write via a local alias may change the object even if the base name was not reassigned.
        pending = [binding]
        seen = {binding}
        while pending:
            source = pending.pop()
            name = self._token(source.at)
            for use in self.names.get(name, ()):
                if use >= ref or self._qualified(use) or self._binding(name, use) != source:
                    continue
                alias_name = self._token(use - 2)
                if self._token(use - 1) == "=":
                    for alias in self.bindings.get(alias_name, ()):
                        if alias.value == (use, use + 1) and alias not in seen:
                            seen.add(alias)
                            pending.append(alias)
                if source == binding:
                    continue
                assignment = self._field_assignment(use, member)
                if assignment and (self._token(assignment[0]) in _ASSIGNMENTS or self._token(use - 1) == "delete"):
                    return True
        return False

    def _binding_values(
        self, binding: _Binding | None, ref: int, member: str | None, parameter_owner: _Function | None = None,
    ) -> set[Span | None]:
        if binding is not None and binding.at >= ref:
            return {None}
        initial = binding.value if binding is not None else None
        if member is not None and initial is not None:
            initial = self._field(initial, member)
        values: set[Span | None] = {initial if initial is not None and initial[0] < initial[1] else None}
        name = self._token(ref)
        owner = self._owner(ref)
        local_writes: dict[int, Span | None] = {}
        uncertain_write = False
        for at in self.names.get(name, ()):
            if self._qualified(at) or self._binding(name, at) != binding:
                continue
            if binding is not None and at <= binding.at:
                continue
            if binding is None and self._parameter_owner(name, at) != parameter_owner:
                continue
            end = at + 1
            dynamic = False
            if self._token(end) in {".", "?.", "["}:
                assignment = self._field_assignment(at, member) if member is not None else None
                if assignment is None:
                    continue
                end, dynamic = assignment
                field_write = True
            else:
                field_write = False
            op = self._token(end)
            if op not in _ASSIGNMENTS and self._token(at - 1) not in {"++", "--", "delete"}:
                continue
            if self._owner(at) != owner:
                uncertain_write = True
                continue
            if at >= ref:
                continue
            rhs = (end + 1, self._expression_end(end + 1)) if op in {"=", ":="} else None
            if rhs is not None and rhs[0] <= ref < rhs[1]:
                continue  # The RHS reads the previous value before its own write.
            if rhs is not None and member is not None and not field_write:
                rhs = self._field(rhs, member)
            if dynamic:
                uncertain_write = True
            else:
                local_writes[at] = rhs
        if local_writes:
            start = owner.body[0] if owner is not None else 0
            values = self._flow_values((start, owner.body[1] if owner else len(self.tokens)), ref, local_writes, values)
        if binding is not None and member is not None and self._aliased_field_write(binding, ref, member):
            uncertain_write = True
        return values | ({None} if uncertain_write else set())

    def _always_returns(self, body: Span) -> bool:
        at, end = body
        while at < end:
            if self._token(at) in {"return", "throw"}:
                return True
            if self._token(at) == "if" and (conditional := self._conditional(at, end)):
                if conditional.exhaustive and all(self._always_returns(arm) for arm in conditional.arms):
                    return True
                at = conditional.end
            else:
                at = self._statement_end(at, end)
        return False

    def _trace(
        self, span: Span, line: int, trace: tuple[str, ...], seen: frozenset[Span] = frozenset(),
        calls: tuple[tuple[_Function, int], ...] = (),
    ) -> Iterator[CopyRead]:
        span = self._unwrap(span)
        left, right = span
        if span in seen or len(seen) >= 24:
            yield CopyRead(line, None, trace, "参数或变量引用形成循环，或超过静态追踪深度")
            return
        seen = seen | {span}
        literal = _key_argument(self.tokens[left:right])
        if literal is not None:
            yield CopyRead(line, literal, trace)
            return
        if branches := self._branches(span):
            for index, branch in enumerate(branches, 1):
                yield from self._trace(branch, line, (*trace, f"第 {index} 个条件分支"), seen, calls)
            return
        pieces: list[Span] = []
        start = left
        for at in self._top_level(span):
            if self._token(at) == "+":
                pieces.append((start, at))
                start = at + 1
        if pieces:
            pieces.append((start, right))
            options: list[tuple[str, tuple[str, ...]]] = [("", trace)]
            for piece in pieces:
                values = list(self._trace(piece, line, trace, seen, calls))
                for unresolved in values:
                    if unresolved.key is None:
                        yield unresolved
                options = [
                    (prefix + value.key, (*steps, *value.trace[len(trace):]))
                    for prefix, steps in options for value in values if value.key is not None
                ]
                if len(options) > 64:
                    yield CopyRead(line, None, trace, "字符串拼接产生超过 64 种可能键值")
                    return
            for value, steps in options:
                yield CopyRead(line, value, steps)
            return
        name = self._token(left)
        callee = left + 2 if self._token(left + 1) in {".", "?."} else left
        if (opening := self._call_open(callee)) is not None and self.closing[opening] == right - 1:
            name = self._token(callee)
            function = self._called_function(name, callee)
            if function is not None:
                start, end = function.body
                returns = [
                    (at + 1, min(end, self._expression_end(at + 1)))
                    if at + 1 < end and self.lines[at] == self.lines[at + 1] else (at + 1, at + 1)
                    for at in self.names.get("return", ()) if start <= at < end and self._owner(at) == function
                ]
                expression_body = self._token(start - 1) == "=>"
                if expression_body:
                    returns = [(start, end)]
                for result in returns:
                    step = f"第 {self.lines[left]} 行调用 {name}，返回值见第 {self.lines[min(result[0], end - 1)]} 行"
                    yield from self._trace(result, line, (*trace, step), seen, (*calls, (function, callee)))
                if not expression_body and not self._always_returns(function.body):
                    yield CopyRead(line, None, trace, f"第 {self.lines[left]} 行调用 {name}，部分路径没有可确认的返回值")
                return
            name = self._token(left)
        member = self._member(span)
        if (right != left + 1 and not member) or not _IDENTIFIER.fullmatch(name):
            expression = " ".join(self.tokens[left:right])[:100]
            yield CopyRead(line, None, trace, f"表达式 {expression!r} 依赖运行时值或超出可解析的形式" if expression else "此调用省略了文案键参数")
            return
        binding = self._binding(name, left)
        if binding is not None:
            binding_step = f"第 {self.lines[binding.at]} 行定义 {name}"
            fields = (
                (CopyRead(line, member, trace),) if isinstance(member, str) or member is None
                else self._trace(member, line, (*trace, f"解析 {name} 的访问下标"), seen, calls)
            )
            for field in fields:
                if member is not None and field.key is None:
                    yield field
                    continue
                values = self._binding_values(binding, left, field.key)
                label = name if field.key is None else f"{name}.{field.key}"
                for value in sorted(v for v in values if v is not None):
                    step = f"第 {self.lines[value[0]]} 行 {label} 的值来源"
                    yield from self._trace(value, line, (*field.trace, binding_step, step), seen, calls)
                if None in values:
                    reason = (
                        f"无法在 {name} 中解析字段 {field.key!r} 的所有赋值路径"
                        if field.key is not None else f"无法确认 {name} 在读取前的所有赋值路径"
                    )
                    yield CopyRead(line, None, (*field.trace, binding_step), reason)
            return
        owner = self._parameter_owner(name, left)
        if owner is not None and isinstance(member, str):
            values = self._binding_values(None, left, member, owner)
            for value in sorted(v for v in values if v is not None):
                step = f"第 {self.lines[value[0]]} 行 {name}.{member} 的值来源"
                yield from self._trace(value, line, (*trace, step), seen, calls)
            if None in values:
                yield CopyRead(line, None, trace, f"参数对象 {name}.{member} 在部分路径没有可确认的赋值")
            return
        if owner is None or member:
            yield CopyRead(line, None, trace, f"找不到 {name!r} 的本文件初始化值")
            return
        writes = [
            at for at in self.names[name] if owner.body[0] <= at < left
            and not self._qualified(at)
            and (self._token(at + 1) in _ASSIGNMENTS or self._token(at - 1) in {"++", "--"})
            and self._parameter_owner(name, at) == owner and self._binding(name, at) is None
        ]
        if writes:
            yield CopyRead(line, None, trace, f"参数 {name} 在第 {self.lines[writes[0]]} 行重新赋值")
            return
        position = owner.params.index(name)
        bound_caller = next((at for function, at in reversed(calls) if function == owner), None)
        callers = (bound_caller,) if bound_caller is not None else self.callers.get(owner, ())
        if not callers:
            yield CopyRead(line, None, (*trace, f"{owner.name or '匿名函数'} 的参数 {name}"), "找不到可静态绑定的调用点，参数可能由外部调用或回调传入")
        for caller in callers:
            arguments = self._arguments(caller)
            call_line = self.lines[caller]
            argument = arguments[position] if position < len(arguments) else owner.defaults[position] or (caller, caller)
            step = f"第 {call_line} 行调用 {self.tokens[caller]} 的第 {position + 1} 个参数"
            yield from self._trace(argument, call_line, (*trace, step), seen, calls)

    def asset_reads(self) -> list[AssetRead]:
        results: dict[tuple[int, str, bool], AssetRead] = {}
        for name, positions in self.calls.items():
            for at in positions:
                audio_play = name == "play" and self._qualified(at) and self._token(at - 2) == "audio"
                if not audio_play and name not in _ASSET_LOOKUPS:
                    continue
                if self._called_function(name, at) is not None:
                    continue  # The wrapper's resource calls are checked inside its body.
                args = self._arguments(at)
                if not args:
                    continue
                line = self.lines[at]
                audio = audio_play or name in _AUDIO_LOOKUPS
                for read in self._trace(args[0], line, (f"第 {line} 行调用 {name}",)):
                    if read.key is not None and _ASSET_ID.fullmatch(read.key):
                        key = (read.line, read.key, audio)
                        results.setdefault(key, AssetRead(read.key, read.line, audio, read.trace))
        return sorted(results.values(), key=lambda read: (read.line, read.asset_id))

    def reads(self) -> list[CopyRead]:
        results: dict[tuple[int, str | None, str], CopyRead] = {}
        for at, token in enumerate(self.tokens):
            end = at + 1
            table = token == "interaction_copy"
            if token in ('"interaction_copy"', "'interaction_copy'"):
                table = self._token(at - 1) == "[" and self._token(end) == "]"
                end += table
            if self._token(end) in {"[", ".", "?."} and _IDENTIFIER.fullmatch(token) and not self._qualified(at):
                table = table or self._table_alias(at)
            if table:
                op = self._token(end)
                if op == "." or op == "?." and self._token(end + 1) != "[":
                    member = self._token(end + 1)
                    if member == "get" and self._call_open(end + 1) is not None:
                        args = self._arguments(end + 1)
                    elif _IDENTIFIER.fullmatch(member) and self._token(end + 2) != "=":
                        results.setdefault((self.lines[at], member, ""), CopyRead(self.lines[at], member))
                        continue
                    else:
                        continue
                else:
                    end += op == "?."
                    close = self.closing.get(end)
                    if self._token(end) != "[" or close is None or self._token(close + 1) == "=":
                        continue
                    args = [(end + 1, close)]
            elif token in _READERS and at in self.calls.get(token, ()):
                args = self._arguments(at)
            else:
                continue
            line = self.lines[at]
            for read in self._trace(args[0] if args else (at, at), line, (f"第 {line} 行读取 {token}",)):
                key = (read.line, read.key, read.reason)
                results.setdefault(key, read)
        return sorted(results.values(), key=lambda read: read.line)


def find_copy_reads(source: str, *, gdscript: bool = False) -> list[CopyRead]:
    return _CopyTrace(source, gdscript).reads()


def find_asset_reads(source: str, *, gdscript: bool = False) -> list[AssetRead]:
    return _CopyTrace(source, gdscript).asset_reads()


def frozen_replacement_hint(key: str, frozen_texts: dict[str, str | None]) -> str:
    """Suggest a replacement only when the registry supplies unique evidence."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).lower()
    normalized = "_".join(re.findall(r"[a-z0-9]+", words))
    registered = {
        name: text for name, text in frozen_texts.items()
        if name != key and COPY_KEY.fullmatch(name) and isinstance(text, str) and text.strip()
    }
    if normalized in registered:
        return f"将来源处的 {key!r} 改为冻结键 {normalized!r}（原文：{registered[normalized]!r}）"
    same_letters = [name for name in registered if name.replace("_", "") == normalized.replace("_", "")]
    if len(same_letters) == 1:
        name = same_letters[0]
        return f"将来源处的 {key!r} 改为冻结键 {name!r}（原文：{registered[name]!r}）"
    same_words = [name for name in registered if sorted(name.split("_")) == sorted(normalized.split("_"))]
    if len(same_words) == 1:
        name = same_words[0]
        return f"唯一同词候选是冻结键 {name!r}（原文：{registered[name]!r}）。含义吻合时替换来源值"
    if same_words:
        return f"同词冻结键有 {', '.join(sorted(same_words))}，请按调用点语义选择"
    return "契约中找不到可确认的替换键。如果确实需要新文案，请先修订冻结契约"
