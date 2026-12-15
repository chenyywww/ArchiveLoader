"""Optional per-post info file (title, date, link, text, attachments)."""
import os
from html.parser import HTMLParser
from typing import Any, Dict, List

INFO_NAME = "post_info"


class _HTMLToText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: List[str] = []
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.link = dict(attrs).get("href", "")
            self.parts.append("[")
        elif tag in ("p", "br"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None:
            self.parts.append(f"]({self.link})")
            self.link = None

    def handle_data(self, data):
        self.parts.append(data.strip())


def html_to_text(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html or "")
    return "".join(parser.parts).strip()


def save_post_info(detail: Dict[str, Any], folder: str, post_url: str, fmt: str) -> None:
    post = detail.get("post", detail)
    markdown = fmt == "md"
    lines = []
    title = html_to_text(post.get("title", ""))
    lines.append(f"# {title}" if markdown else f"标题：{title}")
    lines.append("")
    lines.append(f"发布日期：{(post.get('published') or '')[:10]}")
    lines.append(f"链接：{post_url}")
    lines.append("")
    content = html_to_text(post.get("content", ""))
    if content:
        lines.append("## 正文" if markdown else "正文：")
        lines.append(content)
        lines.append("")
    embed = post.get("embed") or {}
    if embed.get("url"):
        lines.append("## 嵌入内容" if markdown else "嵌入内容：")
        lines.append(f"- {embed.get('subject', '')} {embed['url']}")
        lines.append("")
    attachments = post.get("attachments") or []
    if attachments:
        lines.append("## 附件" if markdown else "附件：")
        lines.extend(f"- {a.get('name', '')}" for a in attachments)
    ext = ".md" if markdown else ".txt"
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, INFO_NAME + ext), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines).rstrip() + "\n")
