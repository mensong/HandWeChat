# -*- coding: utf-8 -*-
"""`[@用户名]` 与 `[@]`（@所有人）提及语法解析。"""

from __future__ import annotations

import re

_MENTION_PATTERN = re.compile(r"\[@([^\[\]\r\n]*)\]")
_ALIAS_PATTERN = re.compile(r"\[[ \t\u3000]*@([^\[\]\r\n]*)\]")
_ALL_ALIASES = frozenset({"", "所有人", "all"})

Segment = tuple[str, str]


def _is_all_alias(content: str) -> bool:
    return content.strip().casefold() in _ALL_ALIASES


def normalize_mention_all(text: str) -> str:
    """把 @所有人 的别名统一改写为 [@]。

    [@]、[@ ]、[ @]、[@所有人]、[@all] 都改写为 [@]，其余 @ 记法原样保留。
    """

    def replace(match: re.Match[str]) -> str:
        return "[@]" if _is_all_alias(match.group(1)) else match.group(0)

    return _ALIAS_PATTERN.sub(replace, text)


def split_mentions(text: str) -> list[Segment]:
    """按 [@用户名] 切分文本，返回 ("text", 文本)、("mention", 用户名) 与
    ("mention_all", "") 段。

    [@] 及其别名产出 ("mention_all", "")；未闭合的 [@abc 按普通文本处理。
    """

    segments: list[Segment] = []
    position = 0
    for match in _MENTION_PATTERN.finditer(text):
        name = match.group(1).strip()
        if match.start() > position:
            segments.append(("text", text[position : match.start()]))
        if not name or _is_all_alias(name):
            segments.append(("mention_all", ""))
        else:
            segments.append(("mention", name))
        position = match.end()
    if position < len(text):
        segments.append(("text", text[position:]))
    return segments
