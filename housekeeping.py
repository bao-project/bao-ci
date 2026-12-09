#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) Bao Project and Contributors. All rights reserved.

"""
Housekeeping for the rules of the contribution guidelines that GitHub does not enforce by itself.

Each job sweeps the whole repository and only acts where things are not as they should be, so
running it again changes nothing. A maintainer is anybody with write access to the repository.

usage: housekeeping.py JOB...

    guard   reopen review conversations not resolved by their opener or by an assignee
    assign  give an assignee to the pull requests that have none
    gate    report on each pull request whether it meets the rules to be merged
    signoff report on each pull request whether its commits are signed off by their author
    labels  mark what waits on its author and what waits on review
    stale   warn about, and later close, what its author stopped answering

Environment:
    GITHUB_REPOSITORY  owner/name
    GH_TOKEN           token for the gh command line tool
    ENFORCE_SINCE      guard: only conversations opened from this date (ISO 8601) on are considered
    DRY_RUN            if "true", only print what would be done
"""

import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

REPO = os.environ["GITHUB_REPOSITORY"]
DRY_RUN = os.environ.get("DRY_RUN") == "true"
ENFORCE_SINCE = os.environ.get("ENFORCE_SINCE", "")

GATE_CONTEXT = "ready-to-merge"
SIGNOFF_CONTEXT = "sign-off"
ON_AUTHOR = "waiting on author"
ON_REVIEW = "waiting on review"
WARN_AFTER = timedelta(days=60)
CLOSE_AFTER = timedelta(days=30)
WARNING_MARK = "<!-- waiting on author -->"

ACTOR = "author { login __typename }"
COMMENTS = f"comments(last: 40) {{ nodes {{ {ACTOR} createdAt body }} }}"
PULL_REQUEST = f"""
    number body isDraft headRefOid {ACTOR} {COMMENTS}
    assignees(first: 10) {{ nodes {{ login }} }}
    labels(first: 30) {{ nodes {{ name }} }}
    reviewRequests(first: 30) {{
        nodes {{ asCodeOwner requestedReviewer {{ ... on User {{ login }} }} }} }}
    latestOpinionatedReviews(first: 30) {{ nodes {{ {ACTOR} state }} }}
    reviews(last: 60) {{ nodes {{ {ACTOR} state createdAt: submittedAt }} }}
    commits(last: 100) {{ nodes {{ commit {{
        abbreviatedOid committedDate message author {{ name email }}
        status {{ contexts {{ context state description }} }} }} }} }}
    reviewThreads(first: 100) {{ nodes {{
        id isResolved resolvedBy {{ login }} comments(first: 1) {{ nodes {{ {ACTOR} createdAt }} }}
    }} }}"""
ISSUE = f"number {ACTOR} {COMMENTS} labels(first: 30) {{ nodes {{ name }} }}"
DISCUSSION = f"""
    id number {ACTOR}
    comments(last: 40) {{ nodes {{
        {ACTOR} createdAt body replies(last: 20) {{ nodes {{ {ACTOR} createdAt body }} }} }} }}"""

maintainers = set()


def gh(*args):
    """Run the gh command line tool and return what it prints."""
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def act(what, *args):
    """Report a change and, unless this is a dry run, make it."""
    print(what)
    if not DRY_RUN:
        gh(*args)


def fetch(connection, fields):
    """All the open pull requests, issues or discussions of the repository."""
    owner, name = REPO.split("/")
    query = f"""query($owner: String!, $name: String!, $cursor: String) {{
        repository(owner: $owner, name: $name) {{
            {connection}(first: 25, after: $cursor, states: OPEN) {{
                pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }} }} }}"""
    nodes, cursor = [], None
    while True:
        args = ["-f", f"query={query}", "-f", f"owner={owner}", "-f", f"name={name}"]
        if cursor:
            args += ["-f", f"cursor={cursor}"]
        page = json.loads(gh("api", "graphql", *args))["data"]["repository"][connection]
        nodes += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return nodes
        cursor = page["pageInfo"]["endCursor"]


def login(node):
    """Who wrote a pull request, issue, discussion, comment or review."""
    return (node.get("author") or {}).get("login")


def is_bot(node):
    """Whether something was written by a bot, such as this one."""
    return (node.get("author") or {}).get("__typename") == "Bot"


def names(item, field):
    """The assignees or the labels of an item."""
    return {node["login" if field == "assignees" else "name"] for node in item[field]["nodes"]}


def comment(item, body):
    """The gh arguments that comment on a pull request, issue or discussion."""
    if "id" in item:
        return ["api", "graphql", "-f", f"id={item['id']}", "-f", f"body={body}", "-f",
                "query=mutation($id: ID!, $body: String!) { addDiscussionComment("
                "input: { discussionId: $id, body: $body }) { clientMutationId } }"]
    return ["api", f"repos/{REPO}/issues/{item['number']}/comments", "-f", f"body={body}"]


def report(pr, context, state, description):
    """Set a status on the head of a pull request, if it is not that already."""
    contexts = (pr["commits"]["nodes"][-1]["commit"]["status"] or {}).get("contexts", [])
    current = next((c for c in contexts if c["context"] == context), {})
    if (current.get("state", "").lower(), current.get("description")) != (state, description):
        act(f"#{pr['number']}: {context} is {state} ({description})",
            "api", f"repos/{REPO}/statuses/{pr['headRefOid']}", "-f", f"state={state}",
            "-f", f"context={context}", "-f", f"description={description}")


def guard(prs):
    """A review conversation is resolved by the reviewer who opened it or by an assignee."""
    for pr in prs:
        resolvers = []
        for thread in pr["reviewThreads"]["nodes"]:
            opener = thread["comments"]["nodes"][0]
            resolver = (thread["resolvedBy"] or {}).get("login")
            if (not thread["isResolved"] or resolver is None or login(opener) is None
                    or resolver in {login(opener)} | names(pr, "assignees")
                    or opener["createdAt"] < ENFORCE_SINCE):
                continue
            act(f"#{pr['number']}: reopen conversation of {login(opener)} resolved by {resolver}",
                "api", "graphql", "-f", f"id={thread['id']}", "-f",
                "query=mutation($id: ID!) { unresolveReviewThread(input: { threadId: $id }) "
                "{ clientMutationId } }")
            resolvers.append(resolver)
        if resolvers:
            who = " ".join(f"@{resolver}" for resolver in sorted(set(resolvers)))
            act(f"#{pr['number']}: tell {who}", *comment(
                pr, f"{who}: please leave resolving a review conversation to the reviewer who "
                "opened it or to the assignee, and reply there with the commit that addresses it "
                f"instead. Reopened {len(resolvers)} conversation(s) on this pull request."))


def assign(prs):
    """Every pull request has an assignee: the code owner or reviewer with the fewest already."""
    load = Counter(assignee for pr in prs for assignee in names(pr, "assignees"))
    for pr in prs:
        if pr["isDraft"] or pr["assignees"]["nodes"]:
            continue
        owners = {(request["requestedReviewer"] or {}).get("login")
                  for request in pr["reviewRequests"]["nodes"] if request["asCodeOwner"]}
        reviewers = {login(review) for review in pr["reviews"]["nodes"]}
        pool = ((owners | reviewers) & maintainers or maintainers) - {login(pr)}
        if not pool:
            continue
        pick = min(sorted(pool), key=lambda maintainer: load[maintainer])
        act(f"#{pr['number']}: assign {pick}",
            "api", f"repos/{REPO}/issues/{pr['number']}/assignees", "-f", f"assignees[]={pick}")
        load[pick] += 1
        pr["assignees"]["nodes"].append({"login": pick})


def gate(prs):
    """A pull request can be merged with a maintainer assigned, a maintainer's approval, and
    nothing it depends on still open."""
    still_open = {pr["number"] for pr in prs}
    for pr in prs:
        missing = []
        if not names(pr, "assignees") & maintainers:
            missing.append("no maintainer assigned")
        if not any(review["state"] == "APPROVED" and login(review) in maintainers
                   for review in pr["latestOpinionatedReviews"]["nodes"]):
            missing.append("no approval from a maintainer")
        missing += [f"depends on #{number}" for number in sorted(
            {int(number) for number in re.findall(r"[Dd]epends on #(\d+)", pr["body"])}
            & still_open)]

        report(pr, GATE_CONTEXT, "pending" if missing else "success",
               ", ".join(missing) or "all rules met")


def signoff(prs):
    """Every commit is signed off by its own author, with the name and e-mail it was authored."""
    for pr in prs:
        unsigned = [node["commit"]["abbreviatedOid"] for node in pr["commits"]["nodes"]
                    if f"Signed-off-by: {node['commit']['author']['name']} "
                       f"<{node['commit']['author']['email']}>"
                    not in node["commit"]["message"].splitlines()]
        report(pr, SIGNOFF_CONTEXT, "failure" if unsigned else "success",
               f"not signed off by the author: {' '.join(unsigned)}"[:140] if unsigned
               else "all commits signed off by their author")


def events(item):
    """Who wrote on an item and when, oldest first. A push counts as the author writing."""
    found = list(item["comments"]["nodes"])
    for node in item["comments"]["nodes"]:
        found += node.get("replies", {}).get("nodes", [])
    # An approval asks nothing of the author, and a review not yet submitted has no date.
    found += [review for review in item.get("reviews", {}).get("nodes", [])
              if review["state"] not in ("APPROVED", "PENDING")]
    for node in item.get("commits", {}).get("nodes", []):
        found.append({"author": item["author"], "createdAt": node["commit"]["committedDate"]})
    return sorted(found, key=lambda event: event["createdAt"])


def waiting_on_author(item):
    """Since when an item waits on its author, i.e., a maintainer wrote last. None if not."""
    written = [event for event in events(item) if not is_bot(event)]
    theirs = max((e["createdAt"] for e in written if login(e) == login(item)), default="")
    ours = max((e["createdAt"] for e in written
                if login(e) != login(item) and login(e) in maintainers), default="")
    return ours if ours > theirs else None


def labels(prs, issues):
    """Pull requests carry who they wait on; issues are marked when they wait on their author."""
    existing = gh("api", f"repos/{REPO}/labels", "--paginate", "--jq", ".[].name").splitlines()
    for label in {ON_AUTHOR, ON_REVIEW} - set(existing):
        act(f"create label '{label}'", "api", f"repos/{REPO}/labels", "-f", f"name={label}")

    for item in prs + issues:
        wanted = set()
        if waiting_on_author(item):
            wanted = {ON_AUTHOR}
        elif "isDraft" in item and not item["isDraft"]:
            wanted = {ON_REVIEW}
        current = names(item, "labels") & {ON_AUTHOR, ON_REVIEW}
        url = f"repos/{REPO}/issues/{item['number']}/labels"
        for label in wanted - current:
            act(f"#{item['number']}: add '{label}'", "api", url, "-f", f"labels[]={label}")
        for label in current - wanted:
            act(f"#{item['number']}: remove '{label}'", "api", "-X", "DELETE",
                f"{url}/{quote(label)}")


def stale(items):
    """What a maintainer answered and its author then left alone is warned about, then closed."""
    now = datetime.now(timezone.utc)

    def age(since):
        return now - datetime.fromisoformat(since.replace("Z", "+00:00"))

    for item in items:
        since = waiting_on_author(item)
        if login(item) in maintainers or since is None or age(since) < WARN_AFTER:
            continue
        warned = max((event["createdAt"] for event in events(item) if is_bot(event)
                      and WARNING_MARK in event.get("body", "") and event["createdAt"] > since),
                     default=None)
        if warned is None:
            act(f"#{item['number']}: warn {login(item)}, no reply for {age(since).days} days",
                *comment(item, f"@{login(item)} this has been waiting for your reply for "
                         f"{age(since).days} days. Without one it will be closed in "
                         f"{CLOSE_AFTER.days} days. It can be reopened at any time.\n\n"
                         f"{WARNING_MARK}"))
        elif age(warned) >= CLOSE_AFTER:
            act(f"#{item['number']}: close, no reply from {login(item)}",
                *comment(item, "Closing for lack of a reply. Feel free to reopen."))
            if "id" in item:
                act(f"#{item['number']}: closed", "api", "graphql", "-f", f"id={item['id']}", "-f",
                    "query=mutation($id: ID!) { closeDiscussion(input: { discussionId: $id, "
                    "reason: OUTDATED }) { clientMutationId } }")
            else:
                act(f"#{item['number']}: closed", "api", "-X", "PATCH",
                    f"repos/{REPO}/issues/{item['number']}", "-f", "state=closed")


def main(jobs):
    """Fetch what the given jobs need and run them in order."""
    maintainers.update(gh("api", f"repos/{REPO}/collaborators", "--paginate", "--jq",
                          ".[] | select(.permissions.push) | .login").split())
    prs = fetch("pullRequests", PULL_REQUEST)
    issues = fetch("issues", ISSUE) if {"labels", "stale"} & set(jobs) else []
    discussions = fetch("discussions", DISCUSSION) if "stale" in jobs else []
    for job in jobs:
        if job == "guard":
            guard(prs)
        elif job == "assign":
            assign(prs)
        elif job == "gate":
            gate(prs)
        elif job == "signoff":
            signoff(prs)
        elif job == "labels":
            labels(prs, issues)
        elif job == "stale":
            stale(prs + issues + discussions)
        else:
            sys.exit(f"unknown job '{job}'\n{__doc__}")


if __name__ == "__main__":
    main(sys.argv[1:])
