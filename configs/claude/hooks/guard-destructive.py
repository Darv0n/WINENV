"""Guard hook: refuses destructive shell commands before they run, and says the safe way instead.

The one canonical guard (WINENV). Registered in settings.json as a PreToolUse command hook on the Bash and
PowerShell tools. Reads the hook payload on stdin; exit 0 allows, exit 2 refuses with the reason on stderr
(Claude Code shows it to the model). `--selftest` runs its own cases.

Beyond the classic destructive commands, three workshop slips seen in the sidereal sprint (Dec 2026):
- killing processes by name or pattern (a critic once ran taskkill on every python.exe);
- `git stash`, which hides uncommitted work where no other session sees it (the lead once stashed its own edits);
- `git worktree remove --force` while a node_modules link sits in the worktree: the forced removal follows the
  junction and empties the main checkout's packages (an auditor did this).
"""

import json
import os
import re
import sys

ASK = " Ask the user before proceeding."
# Most recursive deletes in the sidereal sprint were agents clearing their own scratch (25 of 32 refusals), and a
# subagent cannot ask the user. The owner keeps scratch until what it holds is distilled (4 Dec 2026), so the
# refusal says what to do instead.
KEEP = (" Keep it: the owner keeps scratch folders and worktrees until what they hold has been distilled, so "
        "nothing is deleted before then. If a folder must leave its place, move it (mv, or Move-Item) into "
        "C:/Users/doubl/projects/sandbox/_trash-<date>/ and name it in your report. To retire a worktree: "
        "git worktree remove <path>.")

PATTERNS = [
    # recursive force delete, in either shell
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r"),
     "BLOCKED: rm -rf. This is irreversible." + KEEP),
    (re.compile(r"\b(Remove-Item|ri|rm|del|rd|rmdir)\b(?=[^|;&\n]*-Recurse)(?=[^|;&\n]*-Force)", re.I),
     "BLOCKED: Remove-Item -Recurse -Force, PowerShell's rm -rf. This is irreversible." + KEEP),
    (re.compile(r"git\s+push\s+(--force\b|-f\b)"),
     "BLOCKED: git push --force. This rewrites remote history." + ASK),
    (re.compile(r"git\s+reset\s+--hard"),
     "BLOCKED: git reset --hard. This discards uncommitted changes." + ASK),
    (re.compile(r"git\s+clean\s+-[a-zA-Z]*f"),
     "BLOCKED: git clean -f. This removes untracked files permanently." + ASK),
    (re.compile(r"git\s+branch\s+-D\b"),
     "BLOCKED: git branch -D. This force-deletes a branch." + ASK),
    (re.compile(r"git\s+checkout\s+(--\s+)?\.(\s|$|;|&)"),
     "BLOCKED: git checkout . discards all unstaged changes." + ASK),
    (re.compile(r"DROP\s+DATABASE|DROP\s+TABLE|TRUNCATE\s+TABLE", re.I),
     "BLOCKED: destructive SQL." + ASK),
    # killing by name or pattern
    (re.compile(r"\btaskkill\b[^|;&\n]*\s/{1,2}IM\b", re.I),
     "BLOCKED: taskkill by image name kills every process of that name, other sessions' too. Stop only the "
     "processes you started, by the PID you recorded: taskkill /PID <pid> (Git Bash: taskkill //PID <pid>)."),
    (re.compile(r"\b(pkill|killall)\b"),
     "BLOCKED: pkill/killall kill by name or pattern, other sessions' processes too. Stop only your own, by "
     "PID: kill <pid>."),
    (re.compile(r"\b(Stop-Process|spps|kill)\b[^|;&\n]*\s-(Name|ProcessName)\b", re.I),
     "BLOCKED: Stop-Process -Name kills every process of that name, other sessions' too. Stop only your own, "
     "by PID: Stop-Process -Id <pid>."),
    (re.compile(r"Get-Process\b[^;\n]*\|\s*(Stop-Process|spps|kill)\b", re.I),
     "BLOCKED: Get-Process piped into Stop-Process kills by name or pattern. Stop only your own processes, "
     "by PID: Stop-Process -Id <pid>."),
    # git stash, except reading or restoring
    (re.compile(r"\bgit\s+stash(?!\s+(list|show|pop|apply)\b)(\s|$|;|&|\|)"),
     "BLOCKED: git stash hides uncommitted work where no other session or agent sees it, and it is easy to "
     "lose. Commit to your branch instead (stage by path), or copy the files aside. To restore a stash: "
     "git stash list, then git stash pop."),
]

WORKTREE_REMOVE = re.compile(r"git\s+(?:-C\s+\S+\s+)?worktree\s+remove\b([^;&|\n]*)")
UNLINKED = re.compile(r"(rmdir|Remove-Item|Delete\s*\()[^;\n]*node_modules", re.I)
RECIPE = ("BLOCKED: git worktree remove --force with a node_modules link inside the worktree. The forced "
          "removal follows the junction and empties the main checkout's packages. Remove the link itself "
          "first, in its own call: cmd /c rmdir \"<worktree>\\node_modules\" (PowerShell: "
          "[System.IO.Directory]::Delete('<worktree>\\node_modules', $false)); then remove the worktree.")


def _is_link(path):
    try:
        if os.path.islink(path) or os.path.isjunction(path):
            return True
        st = os.lstat(path)
        return bool(getattr(st, "st_file_attributes", 0) & 0x400)   # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def _links_in(worktree):
    """node_modules links where this repository family keeps them: the root, apps/*, packages/*."""
    found = []
    candidates = [os.path.join(worktree, "node_modules")]
    for sub in ("apps", "packages"):
        base = os.path.join(worktree, sub)
        if os.path.isdir(base):
            candidates += [os.path.join(base, d, "node_modules") for d in os.listdir(base)]
    for c in candidates:
        if _is_link(c):
            found.append(c)
    return found


def _worktree_slip(command, cwd):
    m = WORKTREE_REMOVE.search(command)
    if not m:
        return None
    args = m.group(1).split()
    if not any(a in ("--force", "-f") for a in args):
        return None
    if UNLINKED.search(command[: m.start()]):
        return None          # the link is removed earlier in the same command: the safe recipe, chained
    paths = [a.strip("'\"") for a in args if not a.startswith("-")]
    if not paths:
        return None
    path = paths[0]
    if "$" in path or "%" in path:
        return RECIPE        # cannot see the folder behind a variable; ask for the safe order
    if not os.path.isabs(path):
        path = os.path.join(cwd or os.getcwd(), path)
    return RECIPE if _links_in(path) else None


def check(command, cwd=""):
    for pattern, message in PATTERNS:
        if pattern.search(command):
            return message
    return _worktree_slip(command, cwd)


def main():
    try:
        data = json.loads(sys.stdin.read())
        command = (data.get("tool_input") or {}).get("command", "") or ""
        cwd = data.get("cwd", "") or ""
    except Exception:
        sys.exit(0)
    if not command:
        sys.exit(0)
    message = check(command, cwd)
    if message:
        print(message, file=sys.stderr)
        sys.exit(2)
    sys.exit(0)


def selftest():
    import tempfile
    blocked = [
        "rm -rf build", "Remove-Item -Recurse -Force .\\x", "ri x -Force -Recurse", "git push --force origin main",
        "git push -f origin x", "git reset --hard HEAD~1", "git clean -fd", "git branch -D old",
        "git checkout .", "git checkout -- .", "DROP TABLE users",
        "taskkill //F //IM python.exe", "taskkill /F /IM node.exe", "pkill -f chrome", "killall node",
        "Stop-Process -Name chrome -Force", "Get-Process node | Stop-Process",
        "git stash", "git stash -q", "cd x && git stash push -m wip", "git stash drop", "node a.js; git stash",
        "git worktree remove --force \"$SP/wt6b\"",
    ]
    allowed = [
        "rm file.txt", "Remove-Item x.txt", "git push origin main", "git reset HEAD file", "git branch -d done",
        "git checkout main", "git checkout -b new", "taskkill /PID 4242", "taskkill //F //PID 4242",
        "Stop-Process -Id 4242", "kill 4242", "git stash list", "git stash pop", "git stash show -p",
        "git worktree remove wt", "git worktree add ../wt main", "echo stashed", "npm run check",
        "cmd /c rmdir \"C:/w/node_modules\" && git worktree remove --force \"C:/w\"",
    ]
    bad = [c for c in blocked if not check(c)] + [c for c in allowed if check(c)]
    # a real worktree folder with and without a node_modules link
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "real_modules"); os.mkdir(target)
        wt_link = os.path.join(tmp, "wt_link"); os.mkdir(wt_link)
        wt_plain = os.path.join(tmp, "wt_plain"); os.makedirs(os.path.join(wt_plain, "node_modules"))
        linked = True
        try:
            os.symlink(target, os.path.join(wt_link, "node_modules"), target_is_directory=True)
        except OSError:
            import subprocess
            r = subprocess.run(["cmd", "/c", "mklink", "/J", os.path.join(wt_link, "node_modules"), target],
                               capture_output=True)
            linked = r.returncode == 0
        if linked and not check(f'git worktree remove --force "{wt_link}"'):
            bad.append("worktree with a node_modules junction")
        if check(f'git worktree remove --force "{wt_plain}"'):
            bad.append("worktree with a real node_modules folder")
        if linked:
            os.rmdir(os.path.join(wt_link, "node_modules")) if _is_link(os.path.join(wt_link, "node_modules")) else None
    total = len(blocked) + len(allowed) + 2
    if bad:
        print(f"GUARD: {len(bad)} of {total} cases wrong:"); [print("  " + b) for b in bad]; sys.exit(1)
    print(f"GUARD: {total} cases hold")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
