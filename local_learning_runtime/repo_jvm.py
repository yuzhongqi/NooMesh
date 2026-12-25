"""Small, bounded Kotlin/Java source index. No builds or class loading.

Retain declarations, structural markers and calls with a lexical receiver.
The graph must still resolve both ends uniquely in the indexed workspace.
"""

import re


_TOKEN = re.compile(r'''\s+|//[^\n]*|/\*|\"\"\"|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|
                      \x60[^\x60\n]*\x60|[\w$]+|\?\.|::|.''', re.X)
_BLOCK = re.compile(r"/\*|\*/")
_NO_CALL = frozenset("if for while when switch catch synchronized return throw super this try do new class "
                     "interface enum object fun assert else in is throws import package".split())
_CONSTRUCTS = {"if": "branch", "when": "branch", "switch": "branch", "for": "loop", "while": "loop",
               "try": "try", "catch": "catch", "throw": "throw", "finally": "cleanup", "synchronized": "lock"}


def _lex(text, kotlin):
    words, lines, pairs, stack = [], [], {}, []
    pos, line = 0, 1
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        word, end = match[0], match.end()
        if word == "/*":
            depth = 1
            for boundary in _BLOCK.finditer(text, end):
                if boundary[0] == "*/":
                    depth -= 1
                elif kotlin:
                    depth += 1
                if not depth:
                    end = boundary.end()
                    break
            else:
                raise ValueError("Unclosed comment")
        elif not (word.isspace() or word.startswith("//")):
            if word == '"""':
                end = text.index(word, end) + 3
            if word in ('"', "'", chr(96)):
                raise ValueError("Unclosed literal")
            if word.startswith(('"', "'", chr(96))):
                word = "#"
            if word in ("(", "{"):
                stack.append(len(words))
            elif word in (")", "}"):
                if not stack or words[stack[-1]] != ("(" if word == ")" else "{"):
                    raise ValueError("Unbalanced source")
                opening = stack.pop()
                pairs[opening] = len(words)
                pairs[len(words)] = opening
            words.append(word)
            lines.append(line)
            if len(words) > 60000 or len(stack) > 128:
                raise ValueError("Source exceeds lexical limits")
        line += text.count("\n", pos, end)
        pos = end
    if stack:
        raise ValueError("Unbalanced source")
    # Sentinels keep short look-aheads and look-behinds inside the token array.
    return words + [""] * 5, lines + [line] * 5, pairs


def _header(words, lines, pairs, start, kotlin, method):
    """Find a body or the end of a declaration without consuming its sibling."""
    i = start
    for _ in range(128):
        token = words[i]
        if token == "{":
            return pairs[i]
        if token in ("", "}", ";"):
            return i - 1
        if (kotlin and lines[i] > lines[i-1] and token not in (":", ".", "?.", ",", "=")
                and words[i-1] not in (":", "=", ",", ".", "?.", "+", "->")):
            return i - 1
        if token == "=" and not (kotlin and method):
            return i - 1
        i = pairs[i] + 1 if token == "(" else i + 1
    raise ValueError("Declaration exceeds token limit")


def _generics(words):
    """Match simple type argument lists without treating '<' in expressions as a delimiter."""
    stack, pairs = [], {}
    for i, token in enumerate(words):
        if token == "<" and words[i-1].isidentifier():
            stack.append(i)
        elif token == ">" and stack:
            start = stack.pop()
            pairs[start] = i
            pairs[i] = start
        elif not (token.isidentifier() or token in ("?", ".", ",", ":", "*", "[", "]")):
            stack.clear()
    return pairs


def _bindings(words, i, kotlin, types):
    """Recognize explicit types and simple constructor assignments only."""
    name, next_word = words[i:i+2]
    if not name.isidentifier() or name in _NO_CALL:
        return None
    if kotlin and words[i-1] in ("val", "var", "(", ",") and next_word == ":":
        return words[i+2]
    if next_word == "=" and words[i-1] in ("val", "var"):
        start = i + 3 if words[i+2] == "new" else i + 2
        after = types[start+1] + 1 if start+1 in types else start+1
        return words[start] if words[start][:1].isupper() and words[after] == "(" else ""
    if not kotlin and next_word in (",", ";", "=", ")"):
        previous = words[types.get(i-1, i)-1]
        if previous.isidentifier() and previous not in _NO_CALL:
            return previous
    return None


def _bases(words, lines, pairs, types, start, end, kotlin):
    # Skip constructor parameters and generic bounds so their colons and
    # extends clauses cannot be mistaken for a class's own supertypes.
    structure = {}
    i = start
    while i <= end and words[i] not in ("{", "where"):
        token = words[i]
        if token == "(":
            i = pairs[i] + 1
        elif token == "<" and i in types:
            i = types[i] + 1
        else:
            if token == (":" if kotlin else "extends"):
                structure.setdefault("base", lines[i])
            elif not kotlin and token == "implements":
                structure.setdefault("implements", lines[i])
            i += 1
    return structure


def parse(text, result, *, kotlin):
    words, lines, pairs = _lex(text, kotlin)
    types = _generics(words)
    size = len(words) - 5
    package, imports = "", {}
    # The stack tracks the nearest named type and method, including parameters.
    scopes, owners, declared = [], [], set()
    bindings, definitions = {}, result["definitions"]
    stack = [(size, "", "", {})]
    synchronized_line = None
    for i in range(size):
        while i > stack[-1][0]:
            stack.pop()
        _, owner, scope, structure = stack[-1]
        prev, token, after = words[i-1], words[i], words[i+1]
        if token in (";", "{", "}"):
            synchronized_line = None
        elif token == "synchronized" and after != "(":
            # A Java modifier precedes the method name and belongs to that
            # method. A synchronized (...) block belongs to the current scope.
            if not kotlin and owner and scope == owner:
                synchronized_line = lines[i]
        elif token in ("package", "import"):
            begin = i + 1 + (after == "static")
            end = begin + 1
            while words[end] == "." and words[end+1].isidentifier():
                end += 2
            name = "".join(words[begin:end])
            if token == "package":
                package = name
            elif words[end] != ".":
                alias = words[end+1] if words[end] == "as" else words[end-1]
                imports[alias] = name if alias not in imports else ""
                result["imports"].append([name, lines[i]])
        elif (token in ("class", "object", "interface", "record", "enum") and after.isidentifier()
              and prev not in (".", "::") and not (kotlin and token == "enum") and owner == scope):
            owner = scope = (owner + "." + after).lstrip(".")
            declared.add(i+1)
            end = _header(words, lines, pairs, i+2, kotlin, False)
            structure = _bases(words, lines, pairs, types, i+2, end, kotlin)
            stack.append((end, owner, scope, structure))
            definitions.append([scope, lines[i], lines[end], {"class": True, "structure": structure}])
        elif owner == scope and token.isidentifier() and token not in _NO_CALL and after == "(":
            close = pairs[i+1]
            method = (words[types.get(i-1, i)-1] == "fun" if kotlin else owner and prev not in _NO_CALL
                      and (prev.isidentifier() or prev in (">", "]")) and words[close+1] in ("{", "throws", ";"))
            if method:
                declared.add(i)
                end = _header(words, lines, pairs, close+1, kotlin, True)
                scope = (owner + "." + token).lstrip(".")
                structure = {}
                if synchronized_line is not None:
                    structure["lock"] = synchronized_line
                    synchronized_line = None
                if kotlin and words[types.get(i-1, i)-2] == "suspend":
                    structure["suspend"] = lines[types.get(i-1, i)-2]
                stack.append((end, owner, scope, structure))
                entry = token in ("main", "onCreate")
                definitions.append([scope, lines[i], lines[end], {"entry": entry, "structure": structure}])
                result["entry"] |= entry
        elif scope and token in _CONSTRUCTS and (token != "when" or kotlin):
            structure.setdefault(_CONSTRUCTS[token], lines[i])
        scopes.append(scope)
        owners.append(owner)
        binding = _bindings(words, i, kotlin, types)
        if binding is not None:
            key = (scope, token)
            if bindings.setdefault(key, binding) != binding:
                bindings[key] = ""

    result.update(module=package, parsed="jvm")
    members = {name for name, _, _, _ in definitions}

    def qualify(name):
        return (package + "." + name).lstrip(".")

    def target(i, owner, scope):
        name = words[i]
        member = (owner + "." + name).lstrip(".")
        if words[i-1] not in (".", "?."):
            if member in members:
                return qualify(member)
            if (scope, name) in bindings or (owner, name) in bindings:
                return None
            return imports.get(name, qualify(name))
        receiver = words[i-2]
        if receiver == "this":
            return qualify(member) if owner else None
        if receiver == ")":
            # Foo().method() or new Foo().method(). Do not guess factory results.
            opening = pairs[i-2]
            receiver = words[types.get(opening-1, opening)-1]
            if not receiver[:1].isupper():
                return None
        elif words[i-3] in (".", "?.") and words[i-4] != "this":
            return None
        else:
            receiver = bindings.get((scope, receiver), bindings.get((owner, receiver), receiver))
        if not receiver or not receiver.isidentifier() or not (receiver[:1].isupper() or receiver in imports):
            return None
        resolved = imports.get(receiver, qualify(receiver))
        return resolved + "." + name if resolved else None

    for i, scope in enumerate(scopes):
        token = words[i]
        if token == "assert" or (token.startswith("assert") and words[i+1] == "("):
            result["assertions"].append([scope, lines[i]])
        after = types[i+1] + 1 if i+1 in types and token[:1].isupper() else i+1
        if (i in declared or not token.isidentifier() or token in _NO_CALL or words[after] != "("
                or words[i-1] in ("@", "::")):
            continue
        name = target(i, owners[i], scope)
        if name:
            result["calls"].append([scope, name, lines[i]])
        else:
            result["dynamic"] += 1
