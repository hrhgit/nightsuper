import re
from html.parser import HTMLParser

VOID = set("area base br col embed hr img input link meta param source track wbr".split())
NON_RENDERED = {"head", "title", "template", "script", "style", "noscript", "datalist"}
STYLE = re.compile(r"<style\b[^>]*>(.*?)</style\s*>", re.I | re.S)
RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
ZERO = re.compile(r"(?:0(?:\.0+)?)(?:px|em|rem|pt|%)?")
OFFSCREEN = re.compile(r"-[0-9]{3,}(?:px|em|rem|%)?")


def declarations(value):
    return {key.strip().lower(): setting.partition("!")[0].strip().lower()
            for part in value.split(";") if ":" in part
            for key, setting in [part.split(":", 1)]}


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
        self.styles = [(selector.strip().lower(), declarations(body))
                       for style in STYLE.findall(source)
                       for selectors, body in RULE.findall(style)
                       for selector in selectors.split(",")]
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
        inherited = self.stack[-1] if self.stack else ("", False, "", "#ffffff", "#000000")
        _, parent_hidden, parent_tag, background, foreground = inherited
        selectors = {tag, *(f".{name}" for name in attrs.get("class", "").lower().split())}
        if "id" in attrs:
            selectors.add("#" + attrs["id"].lower())
        css = {}
        for selector, style in self.styles:
            if selector in selectors or selector.startswith(tag) and selector[len(tag):] in selectors:
                css.update(style)
        css.update(declarations(attrs.get("style", "")))
        background = colour(css.get("background-color", css.get("background", background)))
        foreground = colour(css.get("color", foreground))
        hidden = (parent_hidden or "hidden" in attrs or css.get("display") == "none"
                  or css.get("visibility") in {"hidden", "collapse"}
                  or any(ZERO.fullmatch(css.get(key, "")) for key in ("font-size", "opacity"))
                  or (ZERO.fullmatch(css.get("height", "")) and css.get("overflow") == "hidden")
                  or (ZERO.fullmatch(css.get("width", "")) and css.get("overflow") == "hidden")
                  or any(OFFSCREEN.fullmatch(css.get(key, "")) for key in ("left", "top", "text-indent"))
                  or foreground == background)
        ignored = tag if tag in NON_RENDERED else parent_tag
        if tag not in VOID:
            self.stack.append((tag, bool(hidden), ignored, background, foreground))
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
        tag, hidden, ignored, _, _ = self.stack[-1] if self.stack else ("", False, "", "", "")
        if ignored != "style" and data.strip():
            if hidden or ignored:
                self.hide(f"<{tag}> content", data)
            else:
                self.visible.append(data)
                self.visible_spans.append((*self.getpos(), data))
                if self.table_stack and any(element[0] in {"td", "th"} for element in self.stack):
                    rows = self.table_stack[-1]
                    if rows and rows[-1]:
                        rows[-1][-1].append(data)
