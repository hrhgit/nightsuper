import re
from html.parser import HTMLParser

from .css_selectors import compile_selector, matches, specificity, stylesheet_selectors, uncertain_subject

VOID = set("area base br col embed hr img input link meta param source track wbr".split())
NON_RENDERED = {"head", "title", "template", "script", "style", "noscript", "datalist"}
STYLE = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.I | re.S)
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
AT_RULE = re.compile(r"@[-a-z]+", re.I)
IMPORTANT = re.compile(r"!\s*important\s*$", re.I)
ZERO = re.compile(r"(?:0(?:\.0+)?)(?:px|em|rem|pt|%)?")
OFFSCREEN = re.compile(r"-[0-9]{3,}(?:px|em|rem|%)?")


def declarations(value):
    result = {}
    for part in value.split(";"):
        if ":" not in part:
            continue
        key, setting = part.split(":", 1)
        key = key.strip().lower()
        important = IMPORTANT.search(setting)
        if important or not result.get(key, (False, ""))[0]:
            result[key] = (bool(important), setting[:important.start() if important else None].strip().lower())
    return result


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
                    compiled = compile_selector(selector)
                    target = compiled or uncertain_subject(selector)
                    self.styles.append((target, declarations(body), conditional or compiled is None,
                                        (0, *specificity(target))))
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
        inherited = self.stack[-1] if self.stack else ("", False, "", "#ffffff", "#000000", {}, False)
        _, parent_hidden, parent_tag, background, foreground, _, uncertain = inherited
        elements = [(item[0], item[5]) for item in self.stack] + [(tag, attrs)]
        uncertain |= self.unknown_stylesheet
        cascade = {}

        def apply(style, priority):
            for key, (important, value) in style.items():
                rank = (important, *priority)
                if key not in cascade or rank >= cascade[key][0]:
                    cascade[key] = (rank, value)

        for selector, style, unknown, priority in self.styles:
            if matches(selector, elements):
                if unknown:
                    uncertain = True
                else:
                    apply(style, priority)
        apply(declarations(attrs.get("style", "")), (1, 0, 0, 0))
        css = {key: value for key, (_, value) in cascade.items()}
        background = colour(css.get("background-color", css.get("background", background)))
        foreground = colour(css.get("color", foreground))
        hidden = (uncertain or parent_hidden or "hidden" in attrs or css.get("display") == "none"
                  or css.get("visibility") in {"hidden", "collapse"}
                  or any(ZERO.fullmatch(css.get(key, "")) for key in ("font-size", "opacity"))
                  or (ZERO.fullmatch(css.get("height", "")) and css.get("overflow") == "hidden")
                  or (ZERO.fullmatch(css.get("width", "")) and css.get("overflow") == "hidden")
                  or any(OFFSCREEN.fullmatch(css.get(key, "")) for key in ("left", "top", "text-indent"))
                  or foreground == background)
        ignored = tag if tag in NON_RENDERED else parent_tag
        if tag not in VOID:
            self.stack.append((tag, bool(hidden), ignored, background, foreground, attrs, uncertain))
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
        tag, hidden, ignored, _, _, _, uncertain = self.stack[-1] if self.stack else ("", False, "", "", "", {}, False)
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
