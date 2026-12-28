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
_MODIFIERS = frozenset(
    "public private protected internal abstract open final sealed data value inner override suspend "
    "inline operator infix tailrec external companion enum static synchronized native strictfp "
    "default fun actual expect annotation const lateinit transient volatile".split()
)
_ARCH_ANNOTATIONS = frozenset((
    "Singleton", "MainThread", "UiThread", "WorkerThread", "AnyThread", "Synchronized", "Volatile",
    "GuardedBy", "Inject", "Module", "Binds", "Provides", "InstallIn", "EntryPoint", "HiltViewModel",
    "ContributesBinding", "ContributesMultibinding", "IntoSet", "IntoMap", "Qualifier", "Named",
    "Composable", "Immutable", "Stable", "Deprecated", "VisibleForTesting", "RestrictTo", "Keep",
    "Serializable", "Reusable", "BindsInstance",
))


def _leading_annotations(words, pairs, types, pos):
    """Collect architectural annotations immediately preceding a class/method declaration."""
    found = []
    j = pos - 1
    steps = 0
    while j >= 0 and steps < 64:
        steps += 1
        tok = words[j]
        if tok in _MODIFIERS:
            j -= 1
            continue
        if tok == ")" and j in pairs:
            j = pairs[j] - 1
            continue
        if tok == ">" and j in types:
            j = types[j] - 1
            continue
        if tok.isidentifier():
            if j > 0 and words[j - 1] == "@":
                if tok in _ARCH_ANNOTATIONS and tok not in found:
                    found.append(tok)
                j -= 2
                continue
            if j >= 3 and words[j - 1] == ":" and words[j - 2].isidentifier() and words[j - 3] == "@":
                if tok in _ARCH_ANNOTATIONS and tok not in found:
                    found.append(tok)
                j -= 4
                continue
            # Java method return type precedes the method name; step over one simple return type
            if j > 0 and (words[j - 1] in _MODIFIERS or words[j - 1] in (")", ">", "@")):
                j -= 1
                continue
        break
    return sorted(found)[:8]


def _extract_di_types(words, pairs, types, method_pos, close_p, kotlin):
    """Extract (first_param_type, return_type) for @Binds/@Provides DI binding methods."""
    ret_type = None
    if kotlin:
        if words[close_p + 1] == ":" and words[close_p + 2].isidentifier():
            parts = [words[close_p + 2]]
            k = close_p + 3
            while words[k] == "." and words[k + 1].isidentifier():
                parts.append(words[k + 1])
                k += 2
            ret_type = ".".join(parts)
    else:
        cand = words[types.get(method_pos - 1, method_pos) - 1]
        if cand.isidentifier() and cand not in _NO_CALL and cand != "void":
            ret_type = cand

    param_type = None
    open_p = method_pos + 1
    if kotlin:
        k = open_p + 1
        while k < close_p:
            if words[k] == ":" and k + 1 < close_p and words[k + 1].isidentifier():
                parts = [words[k + 1]]
                m = k + 2
                while m + 1 < close_p and words[m] == "." and words[m + 1].isidentifier():
                    parts.append(words[m + 1])
                    m += 2
                param_type = ".".join(parts)
                break
            k += 1
    else:
        k = open_p + 1
        while k < close_p:
            if words[k] == "@":
                k += 2
                if k < close_p and words[k] == "(" and k in pairs:
                    k = pairs[k] + 1
                continue
            if words[k] in _MODIFIERS:
                k += 1
                continue
            if words[k].isidentifier() and words[k] not in _NO_CALL:
                param_type = words[k]
                break
            k += 1
    return param_type, ret_type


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


def _read_supertype_list(words, lines, pairs, types, i, end, kotlin, stops):
    """Parse comma-separated supertype names until a stop token or declaration end."""
    refs = []
    while i <= end and words[i] not in stops:
        while i <= end and words[i] == "@":
            i += 1
            while i <= end and (words[i].isidentifier() or words[i] == "."):
                i += 1
            if i <= end and words[i] == "(" and i in pairs:
                i = pairs[i] + 1
        if i > end or words[i] in stops:
            break
        if words[i].isidentifier() and words[i] not in _NO_CALL:
            base_line = lines[i]
            parts = [words[i]]
            i += 1
            while i + 1 <= end and words[i] == "." and words[i + 1].isidentifier():
                parts.append(words[i + 1])
                i += 2
            refs.append((".".join(parts), base_line))
        # Skip generic arguments, constructor calls, and Kotlin `by delegate` clauses.
        while i <= end and words[i] not in stops and words[i] != ",":
            if words[i] == "(" and i in pairs:
                i = pairs[i] + 1
            elif words[i] == "<" and i in types:
                i = types[i] + 1
            else:
                i += 1
        if i <= end and words[i] == ",":
            i += 1
    return refs, i


def _bases(words, lines, pairs, types, start, end, kotlin):
    # Skip constructor parameters and generic bounds so their colons and
    # extends clauses cannot be mistaken for a class's own supertypes.
    structure = {}
    refs = []
    i = start
    while i <= end and words[i] not in ("{", "where"):
        token = words[i]
        if token == "(":
            i = pairs[i] + 1
        elif token == "<" and i in types:
            i = types[i] + 1
        elif kotlin and token == ":":
            structure.setdefault("base", lines[i])
            found, i = _read_supertype_list(
                words, lines, pairs, types, i + 1, end, True, ("{", "where", "}", ";", ""),
            )
            refs.extend(found)
        elif not kotlin and token in ("extends", "implements"):
            structure.setdefault("base" if token == "extends" else "implements", lines[i])
            found, i = _read_supertype_list(
                words, lines, pairs, types, i + 1, end, False,
                ("{", "where", "extends", "implements", "permits", "}", ";", ""),
            )
            refs.extend(found)
        else:
            i += 1
    return structure, refs


def parse(text, result, *, kotlin):
    words, lines, pairs = _lex(text, kotlin)
    types = _generics(words)
    size = len(words) - 5
    package, imports = "", {}
    # The stack tracks the nearest named type and method, including parameters.
    scopes, owners, declared = [], [], set()
    bindings, definitions = {}, result["definitions"]
    raw_bases = []
    raw_di = []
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
            anns = _leading_annotations(words, pairs, types, i)
            if kotlin:
                # Recognize Kotlin primary constructor @Inject: `class Foo @Inject constructor(...)`
                k = i + 2
                if k in types:
                    k = types[k] + 1
                if words[k] == "@" and words[k + 1] == "Inject" and "Inject" not in anns:
                    anns = sorted(anns + ["Inject"])[:8]
            owner = scope = (owner + "." + after).lstrip(".")
            declared.add(i+1)
            end = _header(words, lines, pairs, i+2, kotlin, False)
            structure, base_refs = _bases(words, lines, pairs, types, i+2, end, kotlin)
            for base_name, base_line in base_refs:
                raw_bases.append((scope, base_name, base_line))
            stack.append((end, owner, scope, structure))
            flags = {"class": True, "structure": structure}
            if anns:
                flags["annotations"] = anns
            definitions.append([scope, lines[i], lines[end], flags])
        elif owner == scope and token.isidentifier() and token not in _NO_CALL and after == "(":
            close = pairs[i+1]
            method = (words[types.get(i-1, i)-1] == "fun" if kotlin else owner and prev not in _NO_CALL
                      and (prev.isidentifier() or prev in (">", "]")) and words[close+1] in ("{", "throws", ";"))
            if method:
                declared.add(i)
                decl_start = (types.get(i - 1, i) - 1) if kotlin else i
                anns = _leading_annotations(words, pairs, types, decl_start)
                end = _header(words, lines, pairs, close+1, kotlin, True)
                enclosing_owner = owner
                scope = (owner + "." + token).lstrip(".")
                structure = {}
                if synchronized_line is not None:
                    structure["lock"] = synchronized_line
                    synchronized_line = None
                if kotlin and words[types.get(i-1, i)-2] == "suspend":
                    structure["suspend"] = lines[types.get(i-1, i)-2]
                stack.append((end, owner, scope, structure))
                entry = token in ("main", "onCreate")
                flags = {"entry": entry, "structure": structure}
                if anns:
                    flags["annotations"] = anns
                    if "Binds" in anns or "Provides" in anns:
                        param_t, ret_t = _extract_di_types(words, pairs, types, i, close, kotlin)
                        if "Binds" in anns and param_t and ret_t:
                            raw_di.append((enclosing_owner, param_t, ret_t, "binds", lines[i]))
                        elif "Provides" in anns and ret_t and enclosing_owner:
                            raw_di.append((enclosing_owner, enclosing_owner, ret_t, "provides", lines[i]))
                definitions.append([scope, lines[i], lines[end], flags])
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

    def resolve_type(enclosing_scope, raw_name):
        first, dot, rest = raw_name.partition(".")
        enclosing = enclosing_scope.rpartition(".")[0]
        if raw_name in imports and imports[raw_name]:
            return imports[raw_name]
        if first in imports and imports[first]:
            return imports[first] + dot + rest
        if raw_name in members:
            return qualify(raw_name)
        if enclosing and (enclosing + "." + raw_name) in members:
            return qualify(enclosing + "." + raw_name)
        if dot and first[:1].islower():
            return raw_name
        return qualify(raw_name)

    for scope, raw_name, base_line in raw_bases:
        result["bases"].append([scope, resolve_type(scope, raw_name), base_line])

    di_out = result.setdefault("di_bindings", [])
    for enclosing_owner, src_raw, dst_raw, kind, di_line in raw_di:
        src_res = qualify(enclosing_owner) if kind == "provides" else resolve_type(enclosing_owner, src_raw)
        dst_res = resolve_type(enclosing_owner, dst_raw)
        if src_res and dst_res and src_res != dst_res:
            di_out.append([src_res, dst_res, kind, di_line])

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
