"""Godot 文本资源结构校验（GDScript / tscn / tres 通用）。

只做确定性的括号配对与字符串闭合检查，不启动 Godot、不解析完整语法。写入
这类文件前必须先通过本校验：缺一个闭合括号就会让编辑器持续报解析错误，而
调用方只看到「写入成功」。
"""

from __future__ import annotations

__all__ = ["TEXT_RESOURCE_SUFFIXES", "validate_godot_text"]

TEXT_RESOURCE_SUFFIXES = (".gd", ".tscn", ".tres")


def validate_godot_text(text: str) -> str | None:
    """返回首个结构问题的描述；结构完整时返回 ``None``。"""

    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int]] = []
    quote: str | None = None
    triple = False
    escaped = False
    line = 1
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\n":
            line += 1
            if quote is not None and not triple:
                return f"第 {line - 1} 行字符串未闭合"
            escaped = False
            index += 1
            continue
        if quote is None:
            if char == "#":
                while index < length and text[index] != "\n":
                    index += 1
                continue
            if text.startswith("//", index):
                while index < length and text[index] != "\n":
                    index += 1
                continue
            if char in {'"', "'"}:
                if text.startswith(char * 3, index):
                    quote = char
                    triple = True
                    index += 3
                    continue
                quote = char
                triple = False
                index += 1
                continue
            if char in "([{":
                stack.append((char, line))
            elif char in ")]}":
                if not stack or stack[-1][0] != pairs[char]:
                    return f"第 {line} 行括号不匹配"
                stack.pop()
            index += 1
            continue
        if triple:
            if text.startswith(quote * 3, index):
                quote = None
                triple = False
                index += 3
                continue
            index += 1
            continue
        if escaped:
            escaped = False
            index += 1
            continue
        if char == "\\":
            escaped = True
            index += 1
            continue
        if char == quote:
            quote = None
        index += 1
    if quote is not None:
        return "文件结束时字符串未闭合"
    if stack:
        opener, opened_line = stack[-1]
        return f"第 {opened_line} 行括号 {opener} 未闭合"
    return None
