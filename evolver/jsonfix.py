"""Read the JSON object in a model's reply, tolerating the slips small models make: unescaped quotes inside
strings, raw line breaks, trailing or missing commas, an object closed too early, missing closing brackets."""

from __future__ import annotations

import json
import re

_KEY_NEXT = re.compile(r'\s*"[^"\n]{1,60}"\s*:')
_VALUE_NEXT = re.compile(r'\s*(["{\[\-\d]|true\b|false\b|null\b)')


def extract_json(text: str) -> dict:
    """Return the first JSON object in the text (it may sit in a code fence or prose). Raises ValueError."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in the reply")
    body = text[start:]
    try:
        obj, end = json.JSONDecoder(strict=False).raw_decode(body)
        if not body[end:].lstrip().startswith(","):  # a comma here means the object was closed too early
            return obj
    except json.JSONDecodeError:
        pass
    obj = json.loads(repair(body), strict=False)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def _closes_string(s: str, i: int, container: str, is_key: bool) -> bool:
    """Is the quote at s[i] the end of the string, or an unescaped quote inside it?"""
    rest = s[i + 1:].lstrip() if len(s) - i < 200 else s[i + 1:i + 200].lstrip()
    if not rest:
        return True
    if is_key:
        return rest[0] == ":"
    if rest[0] == ",":
        return bool((_KEY_NEXT if container == "{" else _VALUE_NEXT).match(rest[1:])) or rest[1:].lstrip()[:1] in ("}", "]")
    if rest[0] in "}]":
        after = rest[1:].lstrip()[:1]
        return rest[0] == ("}" if container == "{" else "]") and after in ("", ",", "}", "]", "`", "{", "\"")
    # a missing comma before the next key or value
    return bool(re.match(r'["{]', rest)) and "\n" in s[i + 1:i + 1 + 200 - len(rest)] and (
        container == "[" or bool(_KEY_NEXT.match(rest)))


def repair(s: str) -> str:
    out: list[str] = []
    stack: list[str] = []
    last = ""       # last significant character outside strings ('"' after a string)
    i, n = 0, len(s)

    def drop_trailing_comma() -> None:
        nonlocal last
        if last == ",":
            while out and out[-1].strip() == "":
                out.pop()
            out.pop()
            last = ""

    while i < n:
        ch = s[i]
        if ch.isspace():
            out.append(ch)
            i += 1
            continue
        if ch in '"{[' and stack and last and last not in "{[,:":
            out.append(",")  # missing comma between two values
            last = ","
        if ch == '"':
            is_key = bool(stack) and stack[-1] == "{" and last in ("{", ",")
            out.append('"')
            i += 1
            while i < n:
                c = s[i]
                if c == "\\" and i + 1 < n:
                    out.append(s[i:i + 2] if s[i + 1] in '"\\/bfnrtu' else "\\\\" + s[i + 1])
                    i += 2
                elif c == '"':
                    i += 1
                    if _closes_string(s, i - 1, stack[-1] if stack else "", is_key):
                        break
                    out.append('\\"')
                else:
                    out.append("\\n" if c == "\n" else c)
                    i += 1
            out.append('"')
            last = '"'
            continue
        if ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            opener = "{" if ch == "}" else "["
            if opener not in stack:
                i += 1
                continue
            if len(stack) == 1 and _KEY_NEXT.match(s[i + 1:].lstrip().removeprefix(",")) and s[i + 1:].lstrip()[:1] == ",":
                i += 1  # closed too early: more keys follow
                continue
            drop_trailing_comma()
            while stack[-1] != opener:
                out.append("}" if stack.pop() == "{" else "]")
            stack.pop()
            out.append(ch)
            last = ch
            i += 1
            if not stack:
                return "".join(out)
            continue
        elif ch == "," and last in ("", ",", "{", "["):
            i += 1
            continue
        out.append(ch)
        last = ch
        i += 1
    drop_trailing_comma()
    while stack:
        out.append("}" if stack.pop() == "{" else "]")
    return "".join(out)
