"""GitHub's PR identity fields shared by webhook and live-response tests."""


def trusted_pull(repository, number, base, head):
    return {
        "number": number, "state": "open", "draft": False,
        "user": {"type": "User"}, "author_association": "OWNER",
        "base": {"sha": base, "ref": "main", "repo": {"full_name": repository}},
        "head": {"sha": head, "repo": {"full_name": repository}},
        "diff_url": f"https://github.com/{repository}/pull/{number}.diff",
    }
