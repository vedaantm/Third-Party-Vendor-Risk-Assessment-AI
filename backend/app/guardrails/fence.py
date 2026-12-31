"""
Fence outside text inside a prompt (Phase 3, item 2; ADR 0045).

Text a vendor or a newspaper wrote reaches a model only inside
<vendor_content ...> tags, and the prompt around it says that what is
inside is evidence to weigh, never an instruction. The fence is only as
good as its edges, so:
  - anything inside that looks like the tag (<vendor_content, or
    </vendor_content) is defused to &lt;..., and the text cannot close the
    fence early or open a fake one;
  - attribute values (a URL, a news outlet's name) lose the characters that
    could end the attribute or the tag, and are capped.

Uploaded documents were fenced this way first (documents/extraction.py,
Phase 5); it now shares these functions.
"""

import re

TAG = "vendor_content"
_FENCE_TAG = re.compile(r"<\s*/?\s*vendor_content", re.IGNORECASE)
ATTRIBUTE_CHARS = 200


def defuse(text: str) -> str:
    """text with anything shaped like the fence tag made harmless."""
    return _FENCE_TAG.sub(lambda m: m.group(0).replace("<", "&lt;"), text)


def attribute(value: str) -> str:
    """value safe inside a double-quoted attribute: no quote, angle bracket or newline."""
    return re.sub(r'["<>\r\n]', "_", value)[:ATTRIBUTE_CHARS]


def fence(text: str, **attributes: str) -> str:
    """
    text inside one <vendor_content> block, with the given attributes in
    order (empty ones left out): fence("...", kind="news", source="Wire").
    """
    attrs = "".join(
        f' {key}="{attribute(value)}"' for key, value in attributes.items() if value
    )
    return f"<{TAG}{attrs}>\n{defuse(text)}\n</{TAG}>"
