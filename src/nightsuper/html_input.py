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


CSS_WIDE = {"inherit", "initial", "unset", "revert", "revert-layer"}
DISPLAY = (
    "none contents block inline run-in flow flow-root table flex grid ruby list-item inline-block "
    "inline-table inline-flex inline-grid table-row-group table-header-group table-footer-group "
    "table-row table-cell table-column-group table-column table-caption ruby-base ruby-text "
    "ruby-base-container ruby-text-container math -webkit-box -webkit-inline-box"
)
KEYWORDS = {
    "display": set(DISPLAY.split()),
    "visibility": {"visible", "hidden", "collapse"},
    "content-visibility": {"visible", "auto", "hidden"},
    "overflow": {"visible", "hidden", "clip", "scroll", "auto", "overlay"},
    "font-size": set("xx-small x-small small medium large x-large xx-large xxx-large smaller larger math".split()),
    "text-indent": set(),
    "height": {"auto", "min-content", "max-content", "fit-content", "stretch", "contain"},
    "max-height": {"none", "min-content", "max-content", "fit-content", "stretch", "contain"},
    "left": {"auto"},
    "top": {"auto"},
}
KEYWORDS.update(width=KEYWORDS["height"], **{
    "max-width": KEYWORDS["max-height"], "overflow-x": KEYWORDS["overflow"], "overflow-y": KEYWORDS["overflow"],
})
COLORS = {"color", "background", "background-color", "-webkit-text-fill-color"}
LENGTH_PROPERTIES = {"font-size", "height", "width", "max-height", "max-width", "left", "top", "text-indent"}
HEX = re.compile(r"#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})")
ALPHA = rf"{NUMBER}%?"
RGB = re.compile(
    rf"rgba?\(\s*(?:{ALPHA}\s*,\s*{ALPHA}\s*,\s*{ALPHA}(?:\s*,\s*(?P<comma>{ALPHA}))?|"
    rf"{ALPHA}\s+{ALPHA}\s+{ALPHA}(?:\s*/\s*(?P<slash>{ALPHA}))?)\s*\)"
)
LENGTH_UNITS = set("px cm mm q in pc pt em rem ex rex cap rcap ch rch ic ric lh rlh vw vh vi vb vmin vmax "
                   "svw svh svi svb svmin svmax lvw lvh lvi lvb lvmin lvmax dvw dvh dvi dvb dvmin dvmax "
                   "cqw cqh cqi cqb cqmin cqmax %".split())
CSS_LENGTH = re.compile(rf"({NUMBER})([a-z]+|%)?")


def visibility_value(key, value):
    """Return valid, invalid, or unresolved for a visibility declaration."""
    if not value:
        return "invalid"
    if value in CSS_WIDE:
        return "unresolved" if value.startswith("revert") else "valid"
    if key in COLORS:
        if value == "none":
            return "valid" if key == "background" else "invalid"
        if HEX.fullmatch(value) or RGB.fullmatch(value) or value in {
                "transparent", "currentcolor", "white", "black", "red", "green", "blue", "yellow",
                "gray", "grey", "orange", "purple", "silver", "navy", "teal", "aqua", "maroon",
                "fuchsia", "lime", "olive", "rebeccapurple",
        }:
            return "valid"
        return "invalid" if value.startswith("#") else "unresolved"
    if key == "opacity" and re.fullmatch(ALPHA, value):
        return "valid"
    if value in KEYWORDS.get(key, ()):
        return "valid"
    if key in LENGTH_PROPERTIES and (length := CSS_LENGTH.fullmatch(value)):
        magnitude, unit = length.groups()
        number = float(magnitude)
        return ("valid" if (unit in LENGTH_UNITS or (unit is None and number == 0))
                and (number >= 0 or key in {"left", "top", "text-indent"}) else "invalid")
    if key == "overflow" and len(value.split()) == 2 and set(value.split()) <= KEYWORDS["overflow"]:
        return "valid"
    return "unresolved" if any(char in value for char in "(\\ ") else "invalid"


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
        setting = setting[:important.start() if important else None].strip()
        if key in VISIBILITY and visibility_value(key, setting.lower()) == "invalid":
            continue
        if important or not result.get(key, (False, ""))[0]:
            result.pop(key, None)  # Preserve the order of winning declarations for shorthands.
            result[key] = (bool(important), setting)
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
    defined = {key: value for key, (_, value, _) in cascade.items() if key.startswith("--")}
    definitions = dict(inherited)
    for key, value in defined.items():
        keyword = value.lower()
        if keyword not in {"inherit", "unset"}:
            definitions[key] = None if keyword == "initial" else value
    for key in defined:
        value = definitions.get(key)
        variables[key] = resolve_value(value, definitions, preserve_case=True) if value is not None else None
    values, uncertain = {}, False
    for key, (_, value, origin) in cascade.items():
        if key in UNSUPPORTED_VISIBILITY or "\\" in key:
            uncertain = True
        if key not in VISIBILITY:
            continue
        value = resolve_value(value, variables)
        if value is None or visibility_value(origin, value) != "valid":
            uncertain = True
        elif origin == "overflow":
            axes = value.split()
            values[key] = axes[0] if key == "overflow-x" else axes[-1]
        else:
            values[key] = value
    return values, variables, uncertain


def is_zero(value):
    match = LENGTH.fullmatch(value)
    return match is not None and float(match[1]) <= 0


def colour(value):
    if value in {"white", "black"}:
        return "#ffffff" if value == "white" else "#000000"
    if HEX.fullmatch(value):
        if len(value) in {4, 5}:
            return "#" + "".join(channel * 2 for channel in value[1:4])
        return value[:7]
    if RGB.fullmatch(value):
        channels = re.findall(ALPHA, value)[:3]
        rgb = [float(channel.rstrip("%")) * (255 / 100 if channel.endswith("%") else 1)
               for channel in channels]
        return "#" + "".join(f"{round(max(0, min(255, channel))):02x}" for channel in rgb)
    return value


def transparent(value):
    if value == "transparent":
        return True
    if HEX.fullmatch(value) and len(value) in {5, 9}:
        return value[-(len(value) // 4):].strip("0") == ""
    if match := RGB.fullmatch(value):
        alpha = match["comma"] or match["slash"]
        return alpha is not None and float(alpha.rstrip("%")) <= 0
    return False


PARAGRAPH_BOUNDARIES = set("address article aside blockquote body br button caption dd div dl dt fieldset figcaption "
                           "figure footer form h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section "
                           "table td th tr ul".split())


class HtmlInput(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.visible, self.hidden, self.stack = [], [], []
        self.hidden_spans, self.visible_spans = [], []
        self.tables, self.table_stack = [], []
        self.paragraphs = []
        self.new_paragraph = True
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
        if tag in PARAGRAPH_BOUNDARIES:
            self.new_paragraph = True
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
        if (tag == "input" and not hidden and not ignored
                and attrs.get("type", "text").casefold() in {"text", "number"}
                and re.fullmatch(NUMBER, attrs.get("value", ""), flags=re.I)):
            # Read the displayed numeric field through the same path as other visible text.
            self.handle_data(attrs["value"])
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
                targets = {"overflow": ("overflow-x", "overflow-y"),
                           "background": ("background-color",)}.get(key, (key,))
                for target in targets:
                    if target not in cascade or rank >= cascade[target][0]:
                        cascade[target] = (rank, value, key)

        for selector, style, unknown, priority, root in self.styles:
            if (len(elements) == 1 if root else matches(selector, elements)):
                if unknown:
                    uncertain = True
                else:
                    apply(style, priority)
        apply(declarations(attrs.get("style", "")), (1, 0, 0, 0))
        css, variables, unresolved = css_visibility(cascade, variables)
        uncertain |= unresolved
        text_colour = css.get("color", foreground)
        if text_colour == "initial":
            text_colour = "#000000"
        elif text_colour in {"inherit", "unset", "currentcolor"}:
            text_colour = foreground
        foreground = colour(text_colour)
        backdrop = css.get("background-color", "")
        if backdrop == "currentcolor":
            background = foreground
        elif backdrop and backdrop not in {"none", "initial", "inherit", "unset"} and not transparent(backdrop):
            background = colour(backdrop)
        overflow_x, overflow_y = (css.get(key, "visible") for key in ("overflow-x", "overflow-y"))
        hidden = (uncertain or parent_hidden or "hidden" in attrs or css.get("display") == "none"
                  or css.get("visibility") in {"hidden", "collapse"}
                  or css.get("content-visibility") == "hidden"
                  or any(is_zero(css.get(key, "")) for key in ("font-size", "opacity"))
                  or (overflow_y in {"hidden", "clip", "auto", "scroll", "overlay"}
                      and any(is_zero(css.get(key, "")) for key in ("height", "max-height")))
                  or (overflow_x in {"hidden", "clip", "auto", "scroll", "overlay"}
                      and any(is_zero(css.get(key, "")) for key in ("width", "max-width")))
                  or any(OFFSCREEN.fullmatch(css.get(key, "")) for key in ("left", "top", "text-indent"))
                  or foreground == background or transparent(text_colour)
                  or transparent(css.get("-webkit-text-fill-color", "")))
        ignored = tag if tag in NON_RENDERED else parent_tag
        return tag, bool(hidden), ignored, background, foreground, attrs, uncertain, variables

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in PARAGRAPH_BOUNDARIES:
            self.new_paragraph = True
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
        if not (hidden or ignored or uncertain or self.new_paragraph or data.strip()):
            self.paragraphs[-1][2].append(data)
        if ignored != "style" and data.strip():
            if hidden or ignored or uncertain:
                note = " (visibility uncertain under stylesheet)" if uncertain else ""
                self.hide(f"<{tag}> content{note}", data)
            else:
                if self.new_paragraph:
                    control = any(item[0] == "button" for item in self.stack)
                    self.paragraphs.append((*self.getpos(), [], control))
                    self.new_paragraph = False
                self.paragraphs[-1][2].append(data)
                self.visible.append(data)
                self.visible_spans.append((*self.getpos(), data))
                if self.table_stack and any(element[0] in {"td", "th"} for element in self.stack):
                    rows = self.table_stack[-1]
                    if rows and rows[-1]:
                        rows[-1][-1].append(data)
