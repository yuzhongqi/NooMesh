"""Small, bounded Swift and Objective-C source index. No builds or code execution.

Retains declarations, protocol/inheritance conformances, concurrency/state markers,
and lexical calls while keeping graph resolution exact and strictly bounded.
"""

import re


_MAX_TOKENS = 60000
_MAX_DEPTH = 128

_SWIFT_NO_CALL = frozenset((
    "if", "else", "guard", "for", "while", "repeat", "switch", "case", "default",
    "catch", "return", "throw", "try", "do", "in", "is", "as", "where", "defer",
    "import", "class", "struct", "enum", "protocol", "actor", "extension", "func",
    "init", "deinit", "subscript", "typealias", "associatedtype", "operator",
    "precedencegroup", "let", "var", "self", "Self", "super", "nil", "true", "false",
    "await", "async", "throws", "rethrows", "some", "any", "inout", "get", "set",
    "willSet", "didSet", "break", "continue", "fallthrough",
))

_SWIFT_CONSTRUCTS = {
    "if": "branch",
    "guard": "branch",
    "switch": "branch",
    "for": "loop",
    "while": "loop",
    "repeat": "loop",
    "do": "try",
    "catch": "catch",
    "throw": "throw",
    "defer": "cleanup",
    "await": "async",
}

_SWIFT_LOCK_TOKENS = frozenset((
    "OSAllocatedUnfairLock", "NSLock", "NSRecursiveLock", "os_unfair_lock",
    "os_unfair_lock_lock", "withLock",
))

_SWIFT_MODIFIERS = frozenset((
    "public", "private", "fileprivate", "internal", "open", "package",
    "final", "static", "class", "override", "mutating", "nonmutating",
    "convenience", "required", "lazy", "weak", "unowned", "indirect",
    "nonisolated", "isolated", "async", "throws", "rethrows", "dynamic",
    "prefix", "postfix", "infix", "optional", "distributed", "consuming",
    "borrowing", "sending",
))

_SWIFT_ARCH_ATTRS = frozenset((
    "MainActor", "globalActor", "Sendable", "Observable", "Published",
    "StateObject", "ObservedObject", "EnvironmentObject", "Environment",
    "AppStorage", "Injected", "Singleton", "objc", "objcMembers",
    "preconcurrency", "unchecked", "main", "UIApplicationMain",
    "NSApplicationMain", "available", "discardableResult", "ViewBuilder",
    "ResultBuilder", "resultBuilder", "Model",
))

_SWIFT_TYPE_PREFIXES = frozenset((
    "any", "some", "weak", "unowned", "inout", "borrowing", "consuming", "sending",
))

_SWIFT_DECL_FOLLOW_SKIP = frozenset(("func", "var", "let", "subscript", "override"))

_OBJC_IGNORE_RECEIVERS = frozenset((
    "NSString", "NSArray", "NSMutableArray", "NSDictionary", "NSMutableDictionary",
    "NSSet", "NSMutableSet", "NSNumber", "NSData", "NSURL", "NSError", "NSDate",
    "NSObject", "NSBundle", "NSNotificationCenter", "NSUserDefaults",
    "UIImage", "UIColor", "UIFont", "NSLayoutConstraint",
))


def _skip_swift_string(text, pos, n):
    """Advance past a Swift string literal (normal, multiline, raw #'...', or interpolated)."""
    hashes = 0
    while pos + hashes < n and text[pos + hashes] == "#":
        hashes += 1
    qpos = pos + hashes
    if qpos >= n or text[qpos] != '"':
        return pos + 1
    multiline = text.startswith('"""', qpos)
    qlen = 3 if multiline else 1
    i = qpos + qlen
    close_delim = ('"""' if multiline else '"') + ("#" * hashes)
    interp_prefix = "\\" + ("#" * hashes) + "("
    escape_prefix = "\\" + ("#" * hashes)
    while i < n:
        if text.startswith(close_delim, i):
            return i + len(close_delim)
        if text.startswith(interp_prefix, i):
            i += len(interp_prefix)
            depth = 1
            while i < n and depth > 0:
                ch = text[i]
                if ch == "(":
                    depth += 1
                    i += 1
                elif ch == ")":
                    depth -= 1
                    i += 1
                elif ch == '"' or (ch == "#" and i + 1 < n and text[i + 1] in ('"', "#")):
                    nxt = _skip_swift_string(text, i, n)
                    i = nxt if nxt > i else i + 1
                elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                    nl = text.find("\n", i)
                    i = n if nl < 0 else nl + 1
                else:
                    i += 1
            continue
        if hashes == 0 and text[i] == "\\":
            i += 2
            continue
        if hashes > 0 and text.startswith(escape_prefix, i):
            i += len(escape_prefix) + 1
            continue
        if not multiline and text[i] == "\n":
            return i
        i += 1
    return n


def _is_swift_ident_start(ch):
    return ch.isalpha() or ch == "_" or ch == "$"


def _is_swift_ident_part(ch):
    return ch.isalnum() or ch == "_" or ch == "$"


def _lex_swift(text):
    """Tokenize Swift source with nested comments, interpolated/raw strings, and #if branch resilience."""
    words, lines, pairs = [], [], {}
    stack = []
    # Track #if conditional blocks so brace-imbalanced #else/#elseif headers do not break pairing.
    cond_stack = []
    skip_cond_depth = 0
    pos, line, n = 0, 1, len(text)
    at_line_start = True

    while pos < n:
        ch = text[pos]
        if ch == "\n":
            line += 1
            pos += 1
            at_line_start = True
            continue
        if ch in " \t\r\f\v":
            pos += 1
            continue

        # Handle #if / #elseif / #else / #endif directives at line start.
        if at_line_start and ch == "#":
            m = re.match(r"#(if|elseif|else|endif)\b[^\n]*", text[pos:])
            if m:
                directive = m.group(1)
                if skip_cond_depth > 0:
                    if directive == "if":
                        skip_cond_depth += 1
                    elif directive == "endif":
                        skip_cond_depth -= 1
                        if skip_cond_depth == 0 and cond_stack:
                            cond_stack.pop()
                else:
                    if directive == "if":
                        cond_stack.append(len(stack))
                    elif directive in ("else", "elseif"):
                        if cond_stack and len(stack) != cond_stack[-1]:
                            skip_cond_depth = 1
                    elif directive == "endif":
                        if cond_stack:
                            cond_stack.pop()
                pos += len(m.group(0))
                continue

        at_line_start = False

        # Line comments
        if ch == "/" and pos + 1 < n and text[pos + 1] == "/":
            nl = text.find("\n", pos + 2)
            pos = n if nl < 0 else nl
            continue

        # Nested block comments
        if ch == "/" and pos + 1 < n and text[pos + 1] == "*":
            depth = 1
            j = pos + 2
            while j < n and depth > 0:
                if text[j] == "\n":
                    line += 1
                    j += 1
                elif text[j] == "/" and j + 1 < n and text[j + 1] == "*":
                    depth += 1
                    j += 2
                elif text[j] == "*" and j + 1 < n and text[j + 1] == "/":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            pos = j
            continue

        if skip_cond_depth > 0:
            if ch == '"' or (ch == "#" and pos + 1 < n and text[pos + 1] in ('"', "#")):
                nxt = _skip_swift_string(text, pos, n)
                line += text.count("\n", pos, nxt)
                pos = nxt if nxt > pos else pos + 1
            else:
                pos += 1
            continue

        # String literals (regular, multiline, raw #"..."#)
        if ch == '"':
            start_line = line
            nxt = _skip_swift_string(text, pos, n)
            line += text.count("\n", pos, nxt)
            words.append("#")
            lines.append(start_line)
            pos = nxt if nxt > pos else pos + 1
            if len(words) > _MAX_TOKENS:
                raise ValueError("Source exceeds lexical limits")
            continue

        if ch == "#":
            j = pos
            while j < n and text[j] == "#":
                j += 1
            if j < n and text[j] == '"':
                start_line = line
                nxt = _skip_swift_string(text, pos, n)
                line += text.count("\n", pos, nxt)
                words.append("#")
                lines.append(start_line)
                pos = nxt if nxt > pos else pos + 1
                if len(words) > _MAX_TOKENS:
                    raise ValueError("Source exceeds lexical limits")
                continue
            # Swift extended regex literal: #/.../# or ##/.../##
            if j < n and text[j] == "/":
                hashes = j - pos
                close_rx = "/" + ("#" * hashes)
                end_rx = text.find(close_rx, j + 1)
                start_line = line
                nxt = (end_rx + len(close_rx)) if end_rx >= 0 else n
                line += text.count("\n", pos, nxt)
                words.append("#")
                lines.append(start_line)
                pos = nxt
                if len(words) > _MAX_TOKENS:
                    raise ValueError("Source exceeds lexical limits")
                continue
            # Swift macro or directive like #expect(...) / #require(...) / #available(...)
            if j == pos + 1 and j < n and _is_swift_ident_start(text[j]):
                k = j + 1
                while k < n and _is_swift_ident_part(text[k]):
                    k += 1
                words.append(text[pos:k])
                lines.append(line)
                pos = k
                if len(words) > _MAX_TOKENS:
                    raise ValueError("Source exceeds lexical limits")
                continue

        # Backtick-escaped identifier: `default`, `init`
        if ch == "`":
            end_bt = text.find("`", pos + 1)
            if end_bt > pos + 1 and "\n" not in text[pos + 1:end_bt]:
                ident = text[pos + 1:end_bt]
                words.append(ident if ident.isidentifier() else "#")
                lines.append(line)
                pos = end_bt + 1
                if len(words) > _MAX_TOKENS:
                    raise ValueError("Source exceeds lexical limits")
                continue

        # Identifiers / numbers
        if _is_swift_ident_start(ch):
            k = pos + 1
            while k < n and _is_swift_ident_part(text[k]):
                k += 1
            words.append(text[pos:k])
            lines.append(line)
            pos = k
        elif ch.isdigit():
            k = pos + 1
            while k < n and (text[k].isalnum() or text[k] == "_"):
                k += 1
            words.append(text[pos:k])
            lines.append(line)
            pos = k
        elif text.startswith("?.", pos):
            words.append("?.")
            lines.append(line)
            pos += 2
        elif text.startswith("->", pos):
            words.append("->")
            lines.append(line)
            pos += 2
        else:
            if ch in ("(", "{"):
                stack.append(len(words))
                if len(stack) > _MAX_DEPTH:
                    raise ValueError("Source exceeds lexical limits")
            elif ch in (")", "}"):
                want = "(" if ch == ")" else "{"
                if stack and words[stack[-1]] == want:
                    opening = stack.pop()
                    pairs[opening] = len(words)
                    pairs[len(words)] = opening
                else:
                    # Resilient recovery if a single exotic syntax construct leaves a stray opener.
                    for idx in range(len(stack) - 1, -1, -1):
                        if words[stack[idx]] == want:
                            opening = stack.pop(idx)
                            del stack[idx:]
                            pairs[opening] = len(words)
                            pairs[len(words)] = opening
                            break
            words.append(ch)
            lines.append(line)
            pos += 1

        if len(words) > _MAX_TOKENS:
            raise ValueError("Source exceeds lexical limits")

    return words + [""] * 6, lines + [line] * 6, pairs


def _generics(words):
    """Match simple generic parameter/argument lists `<T: Proto, U>`."""
    stack, pairs = [], {}
    for i, token in enumerate(words):
        if token == "<" and i > 0 and words[i - 1].isidentifier():
            stack.append(i)
        elif token == ">" and stack:
            start = stack.pop()
            pairs[start] = i
            pairs[i] = start
        elif not (token.isidentifier() or token in ("?", "!", ".", ",", ":", "&", "[", "]", "->")):
            stack.clear()
    return pairs


def _leading_attributes(words, pairs, types, pos):
    """Collect architectural @Attributes and concurrency modifiers immediately preceding a declaration."""
    found = []
    j = pos - 1
    steps = 0
    while j >= 0 and steps < 64:
        steps += 1
        tok = words[j]
        if tok in _SWIFT_MODIFIERS:
            if tok == "nonisolated" and "nonisolated" not in found:
                found.append("nonisolated")
            j -= 1
            continue
        if tok == ")" and j in pairs:
            j = pairs[j] - 1
            continue
        if tok == ">" and j in types:
            j = types[j] - 1
            continue
        if tok.isidentifier() and j > 0 and words[j - 1] == "@":
            if tok in _SWIFT_ARCH_ATTRS and tok not in found:
                found.append(tok)
            j -= 2
            continue
        # Handle qualified attributes like `@SwiftUI.ViewBuilder`
        if tok.isidentifier() and j >= 3 and words[j - 1] == "." and words[j - 2].isidentifier() and words[j - 3] == "@":
            if tok in _SWIFT_ARCH_ATTRS and tok not in found:
                found.append(tok)
            j -= 4
            continue
        break
    return sorted(found)[:8]


def _swift_header(words, lines, pairs, start, is_method):
    """Find the closing '}' of a declaration body or the end of a protocol requirement."""
    i = start
    limit = len(words) - 6
    angle_depth = 0
    bracket_depth = 0
    for _ in range(256):
        if i >= limit:
            return max(start - 1, limit - 1)
        token = words[i]
        if token == "{":
            return pairs.get(i, limit - 1)
        if token in ("", "}", ";"):
            return i - 1
        if token == "<":
            angle_depth += 1
        elif token == ">" and angle_depth > 0:
            angle_depth -= 1
        elif token == "[":
            bracket_depth += 1
        elif token == "]" and bracket_depth > 0:
            bracket_depth -= 1
        if (is_method and angle_depth == 0 and bracket_depth == 0
                and lines[i] > lines[i - 1]
                and token not in ("->", "throws", "rethrows", "async", "where", "{", "?", "!", ">", "]")
                and words[i - 1] not in ("->", ",", "where", ":", "<", "[")):
            return i - 1
        i = pairs[i] + 1 if token == "(" and i in pairs else i + 1
    return min(start, limit - 1)


def _extract_type_name(words, types, pos, limit):
    """Read a Swift type name after `:`, skipping `any`/`some`/optional wrappers while keeping module qualifiers."""
    i = pos
    while i < limit and words[i] in ("(", "[", "@"):
        if words[i] == "@":
            i += 2
            if i < limit and words[i] == "(":
                break
            continue
        i += 1
    while i < limit and words[i] in _SWIFT_TYPE_PREFIXES:
        i += 1
    if i >= limit or not words[i].isidentifier() or words[i] in _SWIFT_NO_CALL:
        return ""
    parts = [words[i]]
    i += 1
    while i + 1 < limit and words[i] == "." and words[i + 1].isidentifier():
        parts.append(words[i + 1])
        i += 2
    return ".".join(parts)


def _read_swift_supertypes(words, lines, pairs, types, start, end):
    """Parse `: SuperClass, ProtocolA, Module.ProtocolB` up to `{`, `where`, or declaration end."""
    refs = []
    i = start
    while i <= end and words[i] not in ("{", "where", "}", ";", ""):
        tok = words[i]
        if tok == "@" and i + 1 <= end:
            i += 2
            if i <= end and words[i] == "(" and i in pairs:
                i = pairs[i] + 1
            continue
        if tok in _SWIFT_TYPE_PREFIXES or tok == ",":
            i += 1
            continue
        if tok.isidentifier() and tok not in _SWIFT_NO_CALL:
            base_line = lines[i]
            parts = [tok]
            i += 1
            while i + 1 <= end and words[i] == "." and words[i + 1].isidentifier():
                parts.append(words[i + 1])
                i += 2
            raw = ".".join(parts)
            refs.append((raw, base_line))
        while i <= end and words[i] not in ("{", "where", "}", ";", "", ","):
            if words[i] == "<" and i in types:
                i = types[i] + 1
            elif words[i] == "(" and i in pairs:
                i = pairs[i] + 1
            else:
                i += 1
        if i <= end and words[i] == ",":
            i += 1
    return refs


def _swift_binding(words, i, types, size):
    """Recognize explicit Swift type annotations and simple constructor assignments."""
    name = words[i]
    if not name.isidentifier() or name in _SWIFT_NO_CALL:
        return None
    prev, nxt = words[i - 1], words[i + 1]
    # Property / local / parameter: `let foo: FooService`, `var bar: any BarProtocol?`, `func f(x: MyClient)`
    if nxt == ":" and (
        prev in ("let", "var", "(", ",")
        or (prev.isidentifier() and prev not in _SWIFT_NO_CALL and words[i - 2] in ("(", ","))
    ):
        tname = _extract_type_name(words, types, i + 2, min(size, i + 12))
        if tname and tname[:1].isupper():
            return tname
        return ""
    # Constructor assignment: `let foo = FooService(...)`
    if prev in ("let", "var") and nxt == "=":
        rhs = words[i + 2]
        if rhs.isidentifier() and rhs[:1].isupper():
            after_rhs = types[i + 3] + 1 if (i + 3) in types else i + 3
            if words[after_rhs] == "(":
                return rhs
            if words[after_rhs] == "." and words[after_rhs + 1] == "shared":
                return rhs
    return None


def parse_swift(text, result):
    """Parse Swift source into the standard NooMesh file summary contract."""
    words, lines, pairs = _lex_swift(text)
    types = _generics(words)
    size = len(words) - 6
    scopes, owners, declared = [], [], set()
    bindings, definitions = {}, result["definitions"]
    raw_bases = []
    # Stack entries: (end_token_idx, enclosing_type_owner, current_scope, structure_dict)
    stack = [(size, "", "", {})]

    for i in range(size):
        while len(stack) > 1 and i > stack[-1][0]:
            stack.pop()
        _, owner, scope, structure = stack[-1]
        prev, token, after = words[i - 1], words[i], words[i + 1]

        # Import declarations: `import Foo`, `import class Foo.Bar`, `@testable import Foo`
        if token == "import" and after.isidentifier() and prev != ".":
            idx = i + 1
            if words[idx] in ("typealias", "struct", "class", "enum", "protocol", "let", "var", "func") and words[idx + 1].isidentifier():
                idx += 1
            parts = [words[idx]]
            k = idx + 1
            while k + 1 < size and words[k] == "." and words[k + 1].isidentifier():
                parts.append(words[k + 1])
                k += 2
            result["imports"].append([".".join(parts), lines[i]])

        # Primary type declarations: class / struct / enum / protocol / actor
        elif (token in ("class", "struct", "enum", "protocol", "actor")
              and after.isidentifier()
              and after not in _SWIFT_DECL_FOLLOW_SKIP
              and prev not in (".", "import", "case")
              and owner == scope):
            anns = _leading_attributes(words, pairs, types, i)
            if token == "actor" and "Actor" not in anns:
                anns = sorted(anns + ["Actor"])[:8]
            type_scope = (owner + "." + after).lstrip(".")
            declared.add(i + 1)
            body_scan = i + 2
            if body_scan in types:
                body_scan = types[body_scan] + 1
            end = _swift_header(words, lines, pairs, body_scan, False)
            t_struct = {}
            if token == "actor":
                t_struct["actor"] = lines[i]
            # Parse inheritance / protocol conformances after `:`
            k = body_scan
            if k <= end and words[k] == ":":
                t_struct.setdefault("base", lines[k])
                for base_name, base_line in _read_swift_supertypes(words, lines, pairs, types, k + 1, end):
                    raw_bases.append((type_scope, base_name, base_line))
            stack.append((end, type_scope, type_scope, t_struct))
            entry = "main" in anns or "UIApplicationMain" in anns or "NSApplicationMain" in anns
            flags = {"class": True, "declaration": token, "structure": t_struct}
            if anns:
                flags["annotations"] = anns
            if entry:
                flags["entry"] = True
                result["entry"] = True
            definitions.append([type_scope, lines[i], lines[end], flags])
            owner = scope = type_scope

        # Extension declarations: attach conformances & methods to target type without duplicating type node
        elif token == "extension" and after.isidentifier() and prev != "." and owner == scope:
            ext_parts = [after]
            k = i + 2
            while k + 1 < size and words[k] == "." and words[k + 1].isidentifier():
                ext_parts.append(words[k + 1])
                k += 2
            ext_target = ".".join(ext_parts)
            end = _swift_header(words, lines, pairs, k, False)
            e_struct = {}
            if k <= end and words[k] == ":":
                for base_name, base_line in _read_swift_supertypes(words, lines, pairs, types, k + 1, end):
                    raw_bases.append((ext_target, base_name, base_line))
            stack.append((end, ext_target, ext_target, e_struct))
            owner = scope = ext_target

        # Function declarations: `func foo(...)`
        elif token == "func" and after.isidentifier() and prev != "." and owner == scope:
            fn_name = after
            declared.add(i + 1)
            anns = _leading_attributes(words, pairs, types, i)
            p_pos = i + 2
            if p_pos in types:
                p_pos = types[p_pos] + 1
            close_p = pairs.get(p_pos, p_pos) if words[p_pos] == "(" else p_pos
            end = _swift_header(words, lines, pairs, close_p + 1, True)
            fn_scope = (owner + "." + fn_name).lstrip(".")
            f_struct = {}
            # Scan function signature between `)` and `{` for `async` / `throws`
            sig_end = min(end, close_p + 16)
            for s_idx in range(close_p + 1, sig_end + 1):
                st = words[s_idx]
                if st == "{":
                    break
                if st == "async":
                    f_struct.setdefault("async", lines[s_idx])
                elif st in ("throws", "rethrows"):
                    f_struct.setdefault("throw", lines[s_idx])
            stack.append((end, owner, fn_scope, f_struct))
            entry = fn_name == "main" and not owner
            flags = {"entry": entry, "structure": f_struct}
            if anns:
                flags["annotations"] = anns
            definitions.append([fn_scope, lines[i], lines[end], flags])
            result["entry"] |= entry
            scope = fn_scope

        # Initializers: keep calls inside `init(...)` scoped to enclosing type
        elif token == "init" and prev != "." and owner == scope and owner:
            p_pos = i + 1
            if words[p_pos] in ("?", "!"):
                p_pos += 1
            if words[p_pos] == "(" and p_pos in pairs:
                close_p = pairs[p_pos]
                end = _swift_header(words, lines, pairs, close_p + 1, True)
                declared.add(i)
                stack.append((end, owner, owner, structure))

        # Control flow, concurrency, and locking constructs
        elif scope:
            if token in _SWIFT_CONSTRUCTS:
                structure.setdefault(_SWIFT_CONSTRUCTS[token], lines[i])
            elif token in _SWIFT_LOCK_TOKENS:
                structure.setdefault("lock", lines[i])
            elif token == "sync" and prev == "." and words[i - 2] not in ("", "."):
                structure.setdefault("lock", lines[i])

        scopes.append(scope)
        owners.append(owner)
        binding = _swift_binding(words, i, types, size)
        if binding is not None:
            key = (scope, token)
            if bindings.setdefault(key, binding) != binding:
                bindings[key] = ""

    result.update(module="", parsed="swift")
    members = {name for name, _, _, _ in definitions}

    for b_scope, base_name, base_line in raw_bases:
        short_base = base_name.rsplit(".", 1)[-1]
        result["bases"].append([b_scope, short_base, base_line])

    def resolve_call(idx, cur_owner, cur_scope):
        name = words[idx]
        member = (cur_owner + "." + name).lstrip(".")
        if words[idx - 1] not in (".", "?."):
            if member in members:
                return member
            if (cur_scope, name) in bindings or (cur_owner, name) in bindings:
                return None
            # Direct initializer / constructor / cross-file free function call
            return name
        receiver = words[idx - 2]
        if receiver in ("self", "Self"):
            return member if cur_owner else None
        if receiver in ("shared", "default", "current", "standard") and idx >= 4 and words[idx - 3] == "." and words[idx - 4][:1].isupper():
            return words[idx - 4] + "." + name
        if receiver == ")" and (idx - 2) in pairs:
            opening = pairs[idx - 2]
            cand = words[types.get(opening - 1, opening) - 1]
            if cand.isidentifier() and cand[:1].isupper():
                return cand + "." + name
            return None
        if idx >= 3 and words[idx - 3] in (".", "?.") and words[idx - 4] not in ("self", "Self"):
            return None
        resolved_type = bindings.get((cur_scope, receiver), bindings.get((cur_owner, receiver), receiver))
        if not resolved_type:
            return None
        first_seg = resolved_type.split(".", 1)[0]
        if not first_seg.isidentifier() or not first_seg[:1].isupper():
            return None
        return resolved_type + "." + name

    for i, scope in enumerate(scopes):
        token = words[i]
        if (token.startswith("XCTAssert") or token in ("assert", "precondition", "#expect", "#require")) and words[i + 1] == "(":
            result["assertions"].append([scope, lines[i]])
        after = types[i + 1] + 1 if (i + 1) in types and token[:1].isupper() else i + 1
        if (i in declared or not token.isidentifier() or token in _SWIFT_NO_CALL
                or words[after] != "(" or words[i - 1] in ("@", "func", "class", "struct", "enum", "protocol", "actor", "extension")):
            continue
        dest = resolve_call(i, owners[i], scope)
        if dest:
            result["calls"].append([scope, dest, lines[i]])
        else:
            result["dynamic"] += 1


# ---------------------------------------------------------------------------
# Objective-C / Objective-C++ (.h, .m, .mm) lightweight structural parser
# ---------------------------------------------------------------------------

_OBJC_IMPORT_RE = re.compile(r'^\s*#(?:import|include)\s+["<]([^">]+)[">]')
_OBJC_AT_IMPORT_RE = re.compile(r"^\s*@import\s+([A-Za-z_][A-Za-z0-9_.]*)\s*;")
_OBJC_INTERFACE_RE = re.compile(
    r"^\s*@interface\s+([A-Za-z_][A-Za-z0-9_]*)\s*"
    r"(?:\(\s*([A-Za-z_0-9]*)\s*\)|:\s*([A-Za-z_][A-Za-z0-9_]*))?\s*"
    r"(?:<\s*([^>]+)\s*>)?",
)
_OBJC_PROTOCOL_RE = re.compile(
    r"^\s*@protocol\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:<\s*([^>]+)\s*>)?\s*(?!;)"
)
_OBJC_IMPL_RE = re.compile(r"^\s*@implementation\s+([A-Za-z_][A-Za-z0-9_]*)")
_OBJC_METHOD_RE = re.compile(r"^\s*[-+]\s*\([^)]+\)\s*([A-Za-z_][A-Za-z0-9_]*)(.*)")
_OBJC_SELECTOR_PART_RE = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)\s*:\s*\([^)]+\)\s*([A-Za-z_][A-Za-z0-9_]*)?")
_OBJC_PROP_RE = re.compile(
    r"^\s*@property\s*(?:\([^)]*\))?\s*(?:(?:id\s*<\s*([A-Za-z_][A-Za-z0-9_]*)\s*>)|([A-Z][A-Za-z0-9_]*)\s*\*)\s*([A-Za-z_][A-Za-z0-9_]*)\s*;"
)
_OBJC_VAR_RE = re.compile(
    r"\b(?:id\s*<\s*([A-Za-z_][A-Za-z0-9_]*)\s*>|([A-Z][A-Za-z0-9_]*)\s*\*)\s*([a-z_][A-Za-z0-9_]*)\b"
)
_OBJC_MSG_RE = re.compile(r"\[\s*(?:(self)\s*\.\s*)?([A-Za-z_][A-Za-z0-9_]*)\s+([^\[\]]{1,240})\]")


def _extract_objc_method_selector(first_seg, rest):
    """Build complete Objective-C selector (e.g. `tableView:didSelectRowAtIndexPath:`) from a method header."""
    header = rest.split("{", 1)[0].split(";", 1)[0]
    if not header.lstrip().startswith(":"):
        return first_seg
    parts = [first_seg]
    # Remove the first `: (Type)param` then extract subsequent `seg:(Type)param` segments.
    after_first = re.sub(r"^\s*:\s*\([^)]+\)\s*[A-Za-z_][A-Za-z0-9_]*", "", header, count=1)
    for m in _OBJC_SELECTOR_PART_RE.finditer(after_first):
        parts.append(m.group(1))
    return ":".join(parts) + ":"


def _extract_objc_msg_selector(tail):
    """Extract complete Objective-C selector from the body inside `[receiver <tail>]`."""
    stripped = tail.strip()
    if not stripped:
        return ""
    if ":" not in stripped:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)$", stripped)
        return m.group(1) if m else ""
    segs = re.findall(r"(?:^|[\s,])([A-Za-z_][A-Za-z0-9_]*)\s*:", stripped)
    return (":".join(segs) + ":") if segs else ""


def parse_objc(text, result):
    """Parse Objective-C / Objective-C++ headers and implementations into the standard summary contract."""
    definitions = result["definitions"]
    seen_interfaces = set()
    bindings = {}
    cur_owner = ""
    cur_scope = ""
    cur_struct = {}
    in_implementation = False
    in_block_comment = False

    lines_list = text.splitlines()
    for lineno, raw in enumerate(lines_list, 1):
        # Strip block comments cleanly line by line
        line = raw
        if in_block_comment:
            end_c = line.find("*/")
            if end_c < 0:
                continue
            line = line[end_c + 2:]
            in_block_comment = False
        while "/*" in line:
            start_c = line.find("/*")
            end_c = line.find("*/", start_c + 2)
            if end_c < 0:
                line = line[:start_c]
                in_block_comment = True
                break
            line = line[:start_c] + " " + line[end_c + 2:]
        sl = line.find("//")
        if sl >= 0:
            line = line[:sl]
        stripped = line.strip()
        if not stripped:
            continue

        m = _OBJC_IMPORT_RE.match(line)
        if m:
            imp = m.group(1).rsplit(".", 1)[0].replace("/", ".")
            result["imports"].append([imp, lineno])
            continue
        m = _OBJC_AT_IMPORT_RE.match(line)
        if m:
            result["imports"].append([m.group(1), lineno])
            continue

        if stripped.startswith("@end"):
            cur_owner = ""
            cur_scope = ""
            cur_struct = {}
            in_implementation = False
            continue

        m = _OBJC_INTERFACE_RE.match(line)
        if m:
            cls_name, category, super_cls, protos = m.groups()
            cur_owner = cls_name
            cur_scope = cls_name
            cur_struct = {}
            in_implementation = False
            if category is None and cls_name not in seen_interfaces:
                seen_interfaces.add(cls_name)
                definitions.append([cls_name, lineno, lineno, {
                    "class": True, "declaration": "interface", "structure": cur_struct,
                }])
            if super_cls and super_cls != "NSObject":
                result["bases"].append([cls_name, super_cls, lineno])
            if protos:
                for p in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", protos):
                    if p != "NSObject":
                        result["bases"].append([cls_name, p, lineno])
            continue

        m = _OBJC_PROTOCOL_RE.match(line)
        if m:
            proto_name, base_protos = m.groups()
            if ";" not in stripped:
                cur_owner = proto_name
                cur_scope = proto_name
                cur_struct = {}
                in_implementation = False
                seen_interfaces.add(proto_name)
                definitions.append([proto_name, lineno, lineno, {
                    "class": True, "declaration": "protocol", "structure": cur_struct,
                }])
                if base_protos:
                    for p in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", base_protos):
                        if p != "NSObject":
                            result["bases"].append([proto_name, p, lineno])
            continue

        m = _OBJC_IMPL_RE.match(line)
        if m:
            cls_name = m.group(1)
            cur_owner = cls_name
            cur_scope = cls_name
            cur_struct = {}
            in_implementation = True
            if cls_name not in seen_interfaces:
                seen_interfaces.add(cls_name)
                definitions.append([cls_name, lineno, lineno, {
                    "class": True, "declaration": "implementation", "objc_impl": True, "structure": cur_struct,
                }])
            continue

        m = _OBJC_PROP_RE.match(line)
        if m and cur_owner:
            proto_t, cls_t, prop_name = m.groups()
            bindings[(cur_owner, prop_name)] = proto_t or cls_t
            bindings[(cur_owner, "_" + prop_name)] = proto_t or cls_t
            continue

        m = _OBJC_METHOD_RE.match(line)
        if m and cur_owner:
            sel = _extract_objc_method_selector(m.group(1), m.group(2))
            cur_scope = f"{cur_owner}.{sel}"
            cur_struct = {}
            mflags = {"structure": cur_struct}
            if in_implementation:
                mflags["objc_impl"] = True
            definitions.append([cur_scope, lineno, lineno, mflags])
            # Also collect typed parameters from the method signature and scan any same-line body.
            sig_body = m.group(2)
            for pm in re.finditer(r"\(\s*(?:id\s*<\s*([A-Za-z_][A-Za-z0-9_]*)\s*>|([A-Z][A-Za-z0-9_]*)\s*\*)\s*\)\s*([a-z_][A-Za-z0-9_]*)", sig_body.split("{", 1)[0]):
                pt = pm.group(1) or pm.group(2)
                if pt:
                    bindings[(cur_scope, pm.group(3))] = pt
            if "{" not in sig_body:
                continue
            line = sig_body.split("{", 1)[1]

        if "@synchronized" in line:
            cur_struct.setdefault("lock", lineno)
        if "XCTAssert" in line or "NSAssert" in line:
            result["assertions"].append([cur_scope, lineno])

        for vm in _OBJC_VAR_RE.finditer(line):
            proto_t, cls_t, var_name = vm.groups()
            tname = proto_t or cls_t
            if tname and cur_scope:
                bindings[(cur_scope, var_name)] = tname

        for mm in _OBJC_MSG_RE.finditer(line):
            self_prefix, recv, tail = mm.groups()
            sel = _extract_objc_msg_selector(tail)
            if not sel or sel in ("alloc", "init", "new", "copy", "mutableCopy", "class", "respondsToSelector:"):
                continue
            if not self_prefix and recv == "self":
                if cur_owner:
                    result["calls"].append([cur_scope, f"{cur_owner}.{sel}", lineno])
                continue
            if not self_prefix and recv[:1].isupper():
                if recv not in _OBJC_IGNORE_RECEIVERS:
                    result["calls"].append([cur_scope, f"{recv}.{sel}", lineno])
            else:
                tname = bindings.get((cur_scope, recv)) or bindings.get((cur_owner, recv))
                if tname and tname not in _OBJC_IGNORE_RECEIVERS:
                    result["calls"].append([cur_scope, f"{tname}.{sel}", lineno])

    result.update(module="", parsed="objc")
