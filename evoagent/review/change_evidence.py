"""Facts recoverable from an actual patch, without executing the target project."""

from collections import defaultdict
import hashlib
import re

from ..diff_parser import HUNK_HEADER


def change_map(files):
    """Map 1:1 replacements to their base statements. Never guess across edit blocks."""
    replacements = {}
    owners = {}
    removed_context = {}
    truncated = 0
    reviewed = []
    for path, rows in files.items():
        owner = ""
        prior = []
        fresh = []
        has_anchor = False
        old = 0
        removed_context[path] = []
        for row in [*rows[2:], ""]:
            if len(row) > 9500 and not row.startswith("@@"):
                truncated += 1
            if row.startswith("-"):
                prior.append((path, old, row[1:].strip()))
                old += 1
                continue
            if row.startswith("A"):
                key, _, text = row.partition(" +")
                if not has_anchor:
                    reviewed.append(path)
                has_anchor = True
                owner = _owner(text, owner)
                owners[key] = owner
                fresh.append(key)
                continue
            if len(prior) == len(fresh):
                replacements.update(zip(fresh, prior))
            elif prior and not fresh:
                removed_context[path].extend("-" + text for _, _, text in prior)
            prior, fresh = [], []
            if header := HUNK_HEADER.match(row):
                old = int(header["old"])
                owner = header["label"].strip()
            elif row.startswith(" "):
                old += 1
                owner = _owner(row[1:], owner)
    return replacements, owners, reviewed, removed_context, truncated


def _owner(text, default):
    match = re.match(r"\s*(?:(?:async|export|public|private|static)\s+)*(?:def|class|func|function|fn)\s+(\w+)", text)
    return match[1] if match else default


def cause_id(draft):
    """Keep identity stable across prose changes. Distinguish mechanisms at one statement."""
    mechanism = draft.get("mechanism", "")
    if mechanism not in MECHANISMS:
        description = draft["title"].lower()
        mechanism = next((term for term in MECHANISMS if term in description), "logic")
    key = (mechanism, draft.get("owner", ""), draft["evidence"].strip())
    return "BEHAVIOR-" + hashlib.sha256("\0".join(key).encode()).hexdigest()[:16]


MECHANISMS = ("overflow", "boundary", "race", "exception", "compatibility", "overwrite",
              "performance", "lifetime", "duplicate", "stale", "ordering", "logic")


def coverage(trace, anchors, files):
    replacements, owners, reviewed, removed_context, truncated = change_map(files)
    trace["reviewed_paths"] = reviewed
    removed_only = sum(bool(rows) and path not in reviewed for path, rows in removed_context.items())
    trace["coverage"] = {
        "assigned": 0, "total": len(anchors),
        "excluded": sum(row.path not in files for row in anchors.values()),
        "removed_only": removed_only, "truncated": truncated,
    }
    return replacements, owners, removed_context


def select_sources(draft, sources, flow):
    """A batch shares text, but each proposal has a different evidence scope."""
    path, line = draft["path"], draft["line"]
    site = (path, line)
    linked = set(flow.sites(*site)) if flow.links.get(site) else set()
    related = {(path, n) for item in flow.observations.get(site, ()) for n in item["related"]}
    related.update(flow.path_sites(path, line))
    identifiers = set(re.findall(r"\b[a-zA-Z_]\w{2,}", draft["evidence"]))
    identifiers -= {"const", "return", "def", "let", "var", "function", "new", "this", "self", "true",
                    "false", "null", "None", "await", "async", "public", "class", "string", "int", "bool"}
    # When only a patch is available, include one preceding assignment feeding
    # the expression. Ignore unrelated identifiers merely in the same file.
    upstream = set()
    for file, n, text in sources.values():
        if file == path and 0 < line - n <= 8:
            binding = re.match(r"(?:(?:let|var|const) )?(\w+)\s*=(?!=)(.*)", text)
            if binding and binding[1] in identifiers:
                upstream.update(re.findall(r"\b[a-zA-Z_]\w{2,}", binding[2]))
    ranked = defaultdict(list)
    for key, (file, n, text) in sources.items():
        if text == draft["evidence"].strip() or text.startswith(("//", "#", "/*", "<!--")):
            continue
        if key.startswith("D"):
            if key[1:] == draft["anchor"][1:]:
                ranked[1].append(key)
            continue
        if (file, n) == site:
            continue
        if (file, n) in related:
            ranked[0].append(key)
        elif (file, n) in linked:
            ranked[2].append(key)
        elif file == path:
            if (identifiers | upstream).intersection(re.findall(r"\w+", text)):
                ranked[3].append(key)
            elif abs(line - n) <= 8 and re.search(
                    r"\b(if|unless|guard|when|case|catch|except|for|while|else|finally|throw|raise|return)\b", text):
                ranked[4].append(key)
    return [key for rank in sorted(ranked) for key in ranked[rank]][:16]


def inconsistent(item):
    """Reject direct contradictions. Free text cannot establish a proof by itself."""
    actual = item.get("actual")
    expected = item.get("expected")
    if actual is not None or expected is not None:
        if not all(isinstance(s, str) and s.strip() for s in (actual, expected)):
            return True
        if actual.strip() == expected.strip():
            return True
    text = item["reason"] + " " + str(item.get("outcome", ""))
    return bool(re.search(
        r"\b(?:claim is false|works as intended|no (?:actual )?(?:defect|regression|violation)|"
        r"actual (?:result )?matches (?:the )?expected|actual\s*[:=]?\s*([-\w.]+)[,; ]+\s*expected\s*[:=]?\s*\1\b)",
        text, re.I,
    ))
