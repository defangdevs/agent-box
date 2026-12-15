#!/usr/bin/env python3
"""Say whether a pull request already passed CI on exactly this tree.

A push to master re-ran the tests its pull request had just passed. When the
tree of the pushed commit equals the tree CI tested in the pull request, the
result cannot differ, so the run can be skipped. ci.yml's `gate` job records
the tree it passed as a `verified-tree` annotation on its check run; this
script looks for that annotation on the "CI gate" runs of the pull requests
associated with the commit.

Prints `true` only with positive evidence. Every failure (no pull request,
no matching annotation, an API error) prints `false`, so the caller runs the
full suite: this can skip work but never hide a failure.
"""
import argparse
import json
import subprocess
import sys

GATE = "CI gate"
TITLE = "verified-tree"


def gh_api(path):
    out = subprocess.run(["gh", "api", "--paginate", "--slurp", path],
                         check=True, capture_output=True, text=True).stdout
    pages = json.loads(out)
    return [item for page in pages for item in (page if isinstance(page, list) else [page])]


def verified(repo, sha, tree, api=gh_api):
    for pull in api(f"repos/{repo}/commits/{sha}/pulls"):
        head = pull["head"]["sha"]
        runs = api(f"repos/{repo}/commits/{head}/check-runs?check_name=CI%20gate&per_page=100")
        for page in runs:
            for run in page.get("check_runs", []):
                if (run.get("name") != GATE or run.get("conclusion") != "success"
                        or (run.get("app") or {}).get("slug") != "github-actions"):
                    continue
                for note in api(f"repos/{repo}/check-runs/{run['id']}/annotations"):
                    if note.get("title") == TITLE and note.get("message") == tree:
                        return f"pull request #{pull['number']}, check run {run['id']}"
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--tree", required=True)
    args = parser.parse_args(argv)
    try:
        evidence = verified(args.repo, args.sha, args.tree)
    except (subprocess.CalledProcessError, KeyError, ValueError, OSError) as error:
        print(f"::warning::cannot look up pull request evidence ({error}); running full CI",
              file=sys.stderr)
        evidence = None
    if evidence:
        print(f"::notice::tree {args.tree} already passed CI in {evidence}; skipping the rerun",
              file=sys.stderr)
    print("true" if evidence else "false")


if __name__ == "__main__":
    main()
