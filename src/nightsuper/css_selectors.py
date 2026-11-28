"""Match the static CSS selectors used to decide which mail text can be read."""
import re

NAME = r"[\w-]+"
TOKEN = re.compile(
    rf"""(?P<tag>{NAME}|\*)|(?P<id>\#{NAME})|(?P<css_class>\.{NAME})|"""
    r"""(?P<attribute>\[(?:[^\]"']|"[^"]*"|'[^']*')+\])|(?P<child>>)|(?P<space>\s+)"""
)
ATTRIBUTE = re.compile(
    rf"""\[\s*({NAME})\s*(?:(~=|\|=|\^=|\$=|\*=|=)\s*"""
    r"""(?:"([^"]*)"|'([^']*)'|([\w-]+))\s*([is])?\s*)?\]""", re.I,
)
SELECTOR_LIST = re.compile(
    r"""\[(?:[^\]"']|"[^"]*"|'[^']*')*\]|\([^()]*\)|[^,\[(]+|,"""
)


def attribute_matches(expression, attrs):
    name, operation, double, single, unquoted, mode = ATTRIBUTE.fullmatch(expression).groups()
    actual = attrs.get(name.lower())
    if actual is None or operation is None:
        return actual is not None
    expected = next(value for value in (double, single, unquoted) if value is not None)
    if mode and mode.lower() == "i":
        actual, expected = actual.casefold(), expected.casefold()
    if operation == "=":
        return actual == expected
    if operation == "~=":
        return expected in actual.split()
    if operation == "|=":
        return actual == expected or actual.startswith(expected + "-")
    if not expected:
        return False
    if operation == "^=":
        return actual.startswith(expected)
    if operation == "$=":
        return actual.endswith(expected)
    return expected in actual


def subject_matches(tests, element):
    tag, attrs = element
    for kind, value in tests:
        if kind == "tag" and value not in {"*", tag}:
            return False
        if kind == "id" and attrs.get("id") != value[1:]:
            return False
        if kind == "css_class" and value[1:] not in attrs.get("class", "").split():
            return False
        if kind == "attribute" and not attribute_matches(value, attrs):
            return False
    return True


def parse_selector(tokens):
    compounds, ties, current = [], [], []
    pending = None
    for match in tokens:
        kind, value = match.lastgroup, match.group()
        if kind in {"child", "space"}:
            if current:
                compounds.append(current)
                current = []
            if kind == "child" or pending is None:
                pending = kind
        else:
            if pending:
                ties.append(pending)
                pending = None
            current.append((kind, value.lower() if kind == "tag" else value))
    return [*compounds, current], ties


def compile_selector(selector):
    selector = selector.strip()
    tokens = list(TOKEN.finditer(selector))
    valid = (selector and "".join(match.group() for match in tokens) == selector
             and all(match.lastgroup != "attribute" or ATTRIBUTE.fullmatch(match.group()) for match in tokens))
    if valid:
        compounds, ties = parse_selector(tokens)
        if (all(compounds) and len(ties) == len(compounds) - 1
                and all(not any(kind == "tag" for kind, _ in item[1:]) for item in compounds)):
            return compounds, ties
    return None


def stylesheet_selectors(group):
    start = 0
    for token in SELECTOR_LIST.finditer(group):
        if token.group() == ",":
            yield group[start:token.start()]
            start = token.end()
    yield group[start:]


def matches(selector, elements):
    compounds, ties = selector

    def walk(compound, position):
        if position < 0 or not subject_matches(compounds[compound], elements[position]):
            return False
        if compound == 0:
            return True
        if ties[compound - 1] == "child":
            return walk(compound - 1, position - 1)
        return any(walk(compound - 1, ancestor) for ancestor in range(position - 1, -1, -1))

    return walk(len(compounds) - 1, len(elements) - 1)


def specificity(selector):
    compounds, _ = selector
    return tuple(sum(kind in kinds and value != "*" for item in compounds for kind, value in item)
                 for kinds in ({"id"}, {"css_class", "attribute"}, {"tag"}))


def uncertain_subject(selector):
    # Removing an unsupported trailing pseudo-class only broadens its
    # possible match. When the subject itself is unknown, assume any element.
    match = re.fullmatch(r"([^:]+)(?::[\w-]+(?:\([^()]*\))?)+", selector.strip())
    if match and (compiled := compile_selector(match[1].strip())):
        return compiled
    return ([[]], [])
