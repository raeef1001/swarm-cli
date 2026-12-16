import re


def _strip_code(text):
    """Blank out fenced and inline code while keeping string offsets stable."""
    def blank(m):
        return " " * len(m.group(0))
    cleaned = re.sub(r"```.*?```", blank, text or "", flags=re.DOTALL)
    cleaned = re.sub(r"`[^`]*`", blank, cleaned)
    return cleaned


def parse_model_commands(text, node_names):
    """Find chat model commands for known nodes.

    Supported forms:
      @node-showmodel
      @node-modelswitch-<model-id>
      @node showmodel
      @node modelswitch <model-id>

    Returns a list of {node, action, model, start, end} ordered by position.
    """
    cleaned = _strip_code(text)
    names = sorted({n for n in (node_names or []) if n}, key=len, reverse=True)
    found = []
    for name in names:
        esc = re.escape(name)
        # @node-showmodel  (also @node showmodel)
        pat_show = re.compile(
            r"(?<![A-Za-z0-9_@])@" + esc + r"(?:-showmodel(?![A-Za-z0-9_-])|\s+showmodel\b)",
            re.IGNORECASE,
        )
        for m in pat_show.finditer(cleaned):
            found.append({"node": name, "action": "showmodel", "model": None,
                          "start": m.start(), "end": m.end()})
        # @node-modelswitch-<model>  (also @node modelswitch <model>)
        pat_sw = re.compile(
            r"(?<![A-Za-z0-9_@])@" + esc + r"(?:-modelswitch(?:-([A-Za-z0-9._:/@+~-]+))?|\s+modelswitch(?:\s+([A-Za-z0-9._:/@+~-]+))?)",
            re.IGNORECASE,
        )
        for m in pat_sw.finditer(cleaned):
            model = (m.group(1) or m.group(2) or "").strip().strip(".,;:!?")
            found.append({"node": name, "action": "modelswitch", "model": model or None,
                          "start": m.start(), "end": m.end()})
    # Drop overlapping matches (longer node names win because we sort by name length,
    # but keep a stable position-sorted result and avoid duplicate spans).
    found.sort(key=lambda c: (c["start"], -(c["end"] - c["start"])))
    out, last_end = [], -1
    for c in found:
        if c["start"] < last_end:
            continue
        out.append(c)
        last_end = c["end"]
    return out


def resolve_mentions(text, node_names, master=None):
    """
    Resolve @mentions in text.

    Returns {"mentions": [...], "unknown": [...], "all": bool}
    """
    # Remove fenced code blocks and inline code before scanning.
    cleaned = _strip_code(text or "")
    commands = parse_model_commands(cleaned, node_names or [])

    node_map = {name.lower(): name for name in node_names}

    all_flag = False
    mention_seen = set()
    ordered_mentions = []
    unknown_seen = set()
    unknown = []

    def add_mention(name):
        if name not in mention_seen:
            mention_seen.add(name)
            ordered_mentions.append(name)

    # Model commands implicitly mention their target node and must not be
    # reported as unknown mentions themselves.
    masked_chars = list(cleaned)
    for c in commands:
        add_mention(c["node"])
        for i in range(c["start"], c["end"]):
            masked_chars[i] = " "
    cleaned = "".join(masked_chars)

    # Find @tokens not preceded by a word character (avoids emails like user@example.com).
    # Token: starts with alnum/underscore, may contain alnum/underscore/hyphen.
    for m in re.finditer(
        r"(?<![A-Za-z0-9_])@([A-Za-z0-9_](?:[A-Za-z0-9_-]*[A-Za-z0-9_])?|[A-Za-z0-9_])",
        cleaned,
    ):
        token = m.group(1)
        low = token.lower()

        if low in ("all", "everyone"):
            all_flag = True
            for name in node_names:
                add_mention(name)
            continue

        if low == "master":
            if master is not None:
                add_mention(master)
            else:
                if "master" not in unknown_seen:
                    unknown_seen.add("master")
                    unknown.append("master")
            continue

        # Exact case-insensitive match against known node names.
        # Longest-first matching is satisfied because we capture the full token
        # (so @rafy-a10 is token "rafy-a10", not "rafy-a1").
        if low in node_map:
            add_mention(node_map[low])
        else:
            if low not in unknown_seen:
                unknown_seen.add(low)
                unknown.append(low)

    # Preserve node order from node_names; append any non-node mentions (e.g. master) after.
    in_nodes = [n for n in node_names if n in mention_seen]
    extras = [n for n in ordered_mentions if n.lower() not in node_map]
    final_mentions = in_nodes + extras

    return {
        "mentions": final_mentions,
        "unknown": sorted(unknown),
        "all": all_flag,
    }


if __name__ == "__main__":
    nodes = ["rafy-a1", "rafy-a2", "rafy-a10"]

    # exact match
    r = resolve_mentions("hey @rafy-a1", nodes, master="rafy-master")
    assert r == {"mentions": ["rafy-a1"], "unknown": [], "all": False}

    # case-insensitive match
    r = resolve_mentions("hey @RAFY-A2", nodes, master="rafy-master")
    assert r == {"mentions": ["rafy-a2"], "unknown": [], "all": False}

    # unknown mention
    r = resolve_mentions("hey @foo", nodes, master="rafy-master")
    assert r == {"mentions": [], "unknown": ["foo"], "all": False}
    # must not fall back to master or everyone
    assert "rafy-master" not in r["mentions"]
    assert r["all"] is False

    # @all
    r = resolve_mentions("ping @all", nodes, master="rafy-master")
    assert r["all"] is True
    assert r["mentions"] == ["rafy-a1", "rafy-a2", "rafy-a10"]
    assert r["unknown"] == []

    # @everyone
    r = resolve_mentions("ping @everyone please", nodes, master="rafy-master")
    assert r["all"] is True
    assert r["mentions"] == ["rafy-a1", "rafy-a2", "rafy-a10"]

    # @master
    r = resolve_mentions("report to @master", nodes, master="rafy-master")
    assert r == {"mentions": ["rafy-master"], "unknown": [], "all": False}

    # @master when master is None -> unknown (not resolved)
    r = resolve_mentions("report to @master", nodes, master=None)
    assert r["mentions"] == []
    assert "master" in r["unknown"]

    # overlapping names (rafy-a1 vs rafy-a10)
    r = resolve_mentions("hi @rafy-a10 and @rafy-a1", nodes, master="rafy-master")
    assert r["mentions"] == ["rafy-a1", "rafy-a10"]
    assert r["unknown"] == []
    # make sure @rafy-a10 does not become rafy-a1
    r2 = resolve_mentions("@rafy-a10", nodes)
    assert r2["mentions"] == ["rafy-a10"]
    assert r2["unknown"] == []
    r3 = resolve_mentions("@rafy-a1", nodes)
    assert r3["mentions"] == ["rafy-a1"]
    assert r3["unknown"] == []

    # multiple mentions
    r = resolve_mentions("@rafy-a2 @rafy-a1 @rafy-a2", nodes)
    assert r["mentions"] == ["rafy-a1", "rafy-a2"]  # deduped, node order preserved
    assert r["unknown"] == []

    # mention in code block ignored
    r = resolve_mentions("``` @rafy-a1 ``` and `@rafy-a2` but @rafy-a10", nodes)
    assert r["mentions"] == ["rafy-a10"]
    assert r["unknown"] == []

    # fenced block multiline
    r = resolve_mentions("before\n```\n@rafy-a1\n@all\n```\nafter @rafy-a2", nodes)
    assert r["mentions"] == ["rafy-a2"]
    assert r["all"] is False

    # email not a mention
    r = resolve_mentions("contact user@example.com for info", nodes)
    assert r["mentions"] == []
    assert r["unknown"] == []
    assert r["all"] is False

    # unknown does not fall back
    r = resolve_mentions("@nobody do this", nodes, master="rafy-master")
    assert r["mentions"] == []
    assert r["unknown"] == ["nobody"]
    assert r["all"] is False

    # mixed: known, unknown, master
    r = resolve_mentions("@rafy-a1 @ghost @master @rafy-a10", ["rafy-a1", "rafy-a10"], master="boss")
    assert r["mentions"] == ["rafy-a1", "rafy-a10", "boss"]
    assert r["unknown"] == ["ghost"]

    # punctuation boundaries
    r = resolve_mentions("(@rafy-a1), @rafy-a2! @rafy-a10?", nodes)
    assert r["mentions"] == ["rafy-a1", "rafy-a2", "rafy-a10"]

    # @all gives every node name in node_names order
    r = resolve_mentions("@ALL", ["z-node", "a-node"])
    assert r["all"] is True
    assert r["mentions"] == ["z-node", "a-node"]  # preserves node_names order

    # unknown sorted unique
    r = resolve_mentions("@zebra @apple @zebra", nodes)
    assert r["unknown"] == ["apple", "zebra"]

    # no mentions
    r = resolve_mentions("hello world", nodes)
    assert r == {"mentions": [], "unknown": [], "all": False}

    print("ok")
