"""Prepare the pinned diff, build a comment-only preview, or submit that preview."""

import json
import os
import re
import subprocess
import sys

from github_auth import AuthError, query, scrub


def read_patch(worktree, base, head):
    result = subprocess.run(
        ["git", "-C", worktree, "-c", "core.quotePath=false", "diff", "--no-color",
         "--no-ext-diff", "--no-textconv", "--no-renames", f"{base}...{head}", "--"],
        capture_output=True, check=True, timeout=60,
    )
    if not result.stdout or len(result.stdout) > 120_000:
        raise ValueError("This example requires a nonempty patch of at most 120,000 bytes.")
    return result.stdout.decode("utf-8")


def additions(patch):
    """Only added lines on the right side of the pinned diff can be inline."""
    path = line = None
    for row in patch.split("\n"):
        if row.startswith("diff --git "):
            path = line = None
        elif line is None and row.startswith("+++ b/"):
            path = row[6:].removesuffix("\t")
        elif match := re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", row):
            line = int(match[1])
        elif line is not None and row.startswith(("+", " ")):
            if path and row.startswith("+"):
                yield path, line
            line += 1


def draft(patch, findings):
    if not isinstance(findings, list):
        raise ValueError("Expected a list of findings.")
    anchors = set(additions(patch))
    general, comments = [], []
    for item in findings:
        if not isinstance(item, dict) or not isinstance(item.get("body"), str) or not item["body"].strip():
            raise ValueError("Each finding needs a nonempty body.")
        body = item["body"].strip()
        path, line = item.get("path", ""), item.get("line", 0)
        if not isinstance(path, str) or type(line) is not int or line < 0:
            raise ValueError("Invalid finding location.")
        if (path, line) in anchors:
            comments.append({"path": path, "line": line, "side": "RIGHT", "body": body})
        else:
            location = f"{path}:{line}" if path and line else path
            general.append(f"`{location}`: {body}" if location else body)
    body = "\n\n".join(general) or "I left my feedback inline."
    preview = [body, *(f"### Inline: `{c['path']}:{c['line']}`\n\n{c['body']}" for c in comments)]
    text = "\n\n".join(preview) if findings else ""
    if len(text) > 50_000:
        raise ValueError("Review too large to confirm in full.")
    return {"body": body, "comments": comments, "preview": text}


def publish(repository, number, base, head, review):
    if not review["preview"]:
        raise ValueError("No findings to post.")
    endpoint = f"repos/{repository}/pulls/{number}"
    env = dict(os.environ)
    pr = query(["api", endpoint], env)
    if (pr.get("state") != "open" or pr.get("merged") is not False
            or pr["head"]["sha"] != head or pr["base"]["sha"] != base):
        raise ValueError("PR closed or changed since review. Start a new review; nothing was posted.")
    payload = {"event": "COMMENT", "commit_id": head, "body": review["body"], "comments": review["comments"]}
    try:
        result = subprocess.run(
            ["gh", "api", "--method", "POST", f"{endpoint}/reviews", "--input", "-"],
            input=json.dumps(payload), capture_output=True, text=True, timeout=60,
        )
        if result.returncode:
            raise ValueError(scrub(result.stderr.strip(), env))
        url = json.loads(result.stdout)["html_url"]
        if not isinstance(url, str) or not url:
            raise ValueError("Missing review URL.")
        return url
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Submission not confirmed. Check GitHub before retrying. {exc}") from exc


def main(action, *args):
    if action == "patch":
        return {"patch": read_patch(*args)}
    data = json.load(sys.stdin)
    if action == "draft":
        return draft(data["patch"], data["findings"])
    if action == "publish":
        return {"url": publish(*args, data)}
    raise ValueError("Unknown review step.")


if __name__ == "__main__":
    try:
        print(json.dumps({"ok": True, **main(*sys.argv[1:])}))
    except (AuthError, OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
