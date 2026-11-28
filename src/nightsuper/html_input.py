import re
from html.parser import HTMLParser

from .css_selectors import compile_selector, matches, specificity, stylesheet_selectors, uncertain_subject

VOID = set("area base br col embed hr img input link meta param source track wbr".split())
NON_RENDERED = {"head", "title", "template", "script", "style", "noscript", "datalist"}
STYLE = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.I | re.S)
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
AT_RULE = re.compile(r"@[-a-z]+", re.I)
IMPORTANT = re.compile(r"!\s*important\s*$", re.I)
NUMBER = r"[+-]?(?:[0-9]*\.[0-9]+|[0-9]+\.?[0-9]*)(?:e[+-]?[0-9]+)?"
LENGTH = re.compile(rf"({NUMBER})(?:[a-z]+|%)?")
VARIABLE = re.compile(r"(?i:var)\(\s*(--[\w-]+)\s*(?:,\s*(.*))?\)", re.S)
VISIBILITY = {
    "display", "visibility", "opacity", "font-size", "height", "width", "overflow",
    "left", "top", "text-indent", "color", "background", "background-color",
    "content-visibility", "overflow-x", "overflow-y", "max-height", "max-width",
    "-webkit-text-fill-color",
}
UNSUPPORTED_VISIBILITY = {
    "all", "animation", "animation-name", "clip", "clip-path", "filter", "font",
    "inset", "inset-block", "inset-inline", "mask", "mask-image", "offset-path",
    "scale", "text-size-adjust", "transform", "translate", "-webkit-clip-path",
    "-webkit-mask", "-webkit-mask-image", "-webkit-text-size-adjust", "zoom",
}
OFFSCREEN = re.compile(r"-[0-9]{3,}(?:px|em|rem|%)?")


def declarations(value):
    result = {}
    for part in re.sub(r"/\*.*?\*/", "", value, flags=re.S).split(";"):
        if ":" not in part:
            continue
        key, setting = part.split(":", 1)
        key = key.strip()
        if not key.startswith("--"):
            key = key.lower()
        important = IMPORTANT.search(setting)
        if important or not result.get(key, (False, ""))[0]:
            result[key] = (bool(important), setting[:important.start() if important else None].strip())
    return result


def resolve_value(value, variables, *, preserve_case=False):
    seen = set()
    while match := VARIABLE.fullmatch(value):
        name, fallback = match.groups()
        if name in seen:
            return None
        resolved = variables.get(name)
        if resolved is not None:
            seen.add(name)
        value = resolved if resolved is not None else fallback
        if not value:
            return None
    return value.strip() if preserve_case else value.strip().lower()


def css_visibility(cascade, inherited):
    variables = dict(inherited)
    # Resolve at the defining element, before child overrides are applied.
    defined = {key: value for key, (_, value) in cascade.items() if key.startswith("--")}
    definitions = dict(inherited)
    for key, value in defined.items():
        keyword = value.lower()
        if keyword not in {"inherit", "unset"}:
            definitions[key] = None if keyword == "initial" else value
    for key in defined:
        value = definitions.get(key)
        variables[key] = resolve_value(value, definitions, preserve_case=True) if value is not None else None
    values, uncertain = {}, False
    for key, (_, value) in cascade.items():
        if key in UNSUPPORTED_VISIBILITY or "\\" in key:
            uncertain = True
        if key not in VISIBILITY:
            continue
        value = resolve_value(value, variables)
        if (value is None or not re.fullmatch(r"[a-z0-9#%.+ -]+", value)
                and value not in {"rgb(255,255,255)", "rgb(0,0,0)", "rgb(255, 255, 255)", "rgb(0, 0, 0)"}
                or value in {"revert", "revert-layer"}):
            uncertain = True
        else:
            values[key] = value
    return values, variables, uncertain


def is_zero(value):
    match = LENGTH.fullmatch(value)
    return match is not None and float(match[1]) <= 0


def colour(value):
    value = value.replace(" ", "").lower()
    return {"white": "#ffffff", "#fff": "#ffffff", "rgb(255,255,255)": "#ffffff",
            "black": "#000000", "#000": "#000000", "rgb(0,0,0)": "#000000"}.get(value, value)


class HtmlInput(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.visible, self.hidden, self.stack = [], [], []
        self.hidden_spans, self.visible_spans = [], []
        self.tables, self.table_stack = [], []
        self.styles = []
        self.unknown_stylesheet = False
        for style in STYLE.findall(source):
            style = re.sub(r"/\*.*?\*/", "", style, flags=re.S)
            conditional = bool(AT_RULE.search(style))
            if re.search(r"@import\b", style, re.I):
                self.unknown_stylesheet = True
            for group, body in RULE.findall(style):
                for selector in stylesheet_selectors(group):
                    root = selector.strip().lower() == ":root"
                    compiled = compile_selector("html" if root else selector)
                    target = compiled or uncertain_subject(selector)
                    priority = (0, 0, 1, 0) if root else (0, *specificity(target))
                    self.styles.append((target, declarations(body), conditional or compiled is None,
                                        priority, root))
        self.defaults = ("", False, "", "#ffffff", "#000000", {}, False, {})
        self.root = self.element_state([("html", {})], self.defaults)
        self.feed(source)
        self.close()

    def hide(self, label, value):
        line, column = self.getpos()
        self.hidden.append(value)
        self.hidden_spans.append((label, line, column + 1, len(value)))

    def handle_starttag(self, tag, attributes):
        attrs = {key: value or "" for key, value in attributes}
        for key, value in attrs.items():
            if value and (key in {"alt", "title"} or key.startswith("data-")
                          or (tag == "meta" and key == "content")):
                self.hide(f"<{tag}> {key} attribute", value)
        elements = [(item[0], item[5]) for item in self.stack] + [(tag, attrs)]
        inherited = self.stack[-1] if self.stack else self.defaults
        if elements[0][0] != "html":
            elements.insert(0, ("html", {}))
            if not self.stack:
                inherited = self.root
        state = self.element_state(elements, inherited)
        _, hidden, ignored, *_ = state
        if tag not in VOID:
            self.stack.append(state)
        if tag == "table":
            rows = []
            self.table_stack.append(rows)
            if not hidden and not ignored:
                self.tables.append(rows)
        elif not hidden and not ignored and self.table_stack:
            rows = self.table_stack[-1]
            if tag == "tr":
                rows.append([])
            elif tag in {"td", "th"} and rows:
                rows[-1].append([])

    def element_state(self, elements, inherited):
        tag, attrs = elements[-1]
        _, parent_hidden, parent_tag, background, foreground, _, uncertain, variables = inherited
        uncertain |= self.unknown_stylesheet
        cascade = {}

        def apply(style, priority):
            for key, (important, value) in style.items():
                rank = (important, *priority)
                if key not in cascade or rank >= cascade[key][0]:
                    cascade[key] = (rank, value)

        for selector, style, unknown, priority, root in self.styles:
            if (len(elements) == 1 if root else matches(selector, elements)):
                if unknown:
                    uncertain = True
                else:
                    apply(style, priority)
        apply(declarations(attrs.get("style", "")), (1, 0, 0, 0))
        css, variables, unresolved = css_visibility(cascade, variables)
        uncertain |= unresolved
        background = colour(css.get("background-color", css.get("background", background)))
        foreground = colour(css.get("color", foreground))
        hidden = (uncertain or parent_hidden or "hidden" in attrs or css.get("display") == "none"
                  or css.get("visibility") in {"hidden", "collapse"}
                  or css.get("content-visibility") == "hidden"
                  or any(is_zero(css.get(key, "")) for key in ("font-size", "opacity"))
                  or (css.get("overflow-y", css.get("overflow")) in {"hidden", "clip"}
                      and any(is_zero(css.get(key, "")) for key in ("height", "max-height")))
                  or (css.get("overflow-x", css.get("overflow")) in {"hidden", "clip"}
                      and any(is_zero(css.get(key, "")) for key in ("width", "max-width")))
                  or any(OFFSCREEN.fullmatch(css.get(key, "")) for key in ("left", "top", "text-indent"))
                  or foreground in {background, "transparent", "#0000", "#00000000"}
                  or css.get("-webkit-text-fill-color") == "transparent")
        ignored = tag if tag in NON_RENDERED else parent_tag
        return tag, bool(hidden), ignored, background, foreground, attrs, uncertain, variables

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "table" and self.table_stack:
            self.table_stack.pop()
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break

    def handle_comment(self, data):
        if data.strip():
            self.hide("HTML comment", data)

    def handle_data(self, data):
        tag, hidden, ignored, _, _, _, uncertain, _ = self.stack[-1] if self.stack else self.root
        uncertain |= self.unknown_stylesheet
        if ignored != "style" and data.strip():
            if hidden or ignored or uncertain:
                note = " (visibility uncertain under stylesheet)" if uncertain else ""
                self.hide(f"<{tag}> content{note}", data)
            else:
                self.visible.append(data)
                self.visible_spans.append((*self.getpos(), data))
                if self.table_stack and any(element[0] in {"td", "th"} for element in self.stack):
                    rows = self.table_stack[-1]
                    if rows and rows[-1]:
                        rows[-1][-1].append(data)
