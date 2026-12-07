"""Build submission/aegis-prototype.zip: the runnable prototype, nothing else.

Run from anywhere:  python submission/build-zip.py

Two failures shaped this script. The first is the one that already happened:
the previous archive was assembled by hand and silently went stale, built
before the signed-identity, evidence-map and report work landed, so a judge
unzipping it would have found a weaker product than the one on screen. The
second is the opposite failure, shipping the workshop along with the machine:
agent instructions, a backlog, a design system, internal design notes and a
deck storyboard are how the thing was built, not what it is.

So the contents are an allowlist, not a filter. INCLUDE below is the complete
manifest. A file that is not named there cannot end up in the archive by
accident, and a file that is named there but missing from disk is an error
rather than a quietly smaller zip. The two rules together mean the archive is
exactly what someone needs to run the demo, and always all of it.

Deliberately absent, all of it recoverable from the repository:
CLAUDE.md, TODOS.md, DESIGN.md, user_guide.md, the internal design notes and
deck storyboard under docs/, tests/, conftest.py, Dockerfile, render.yaml,
.env.example, .gitignore, .dockerignore, and the two standalone agent scripts
(`benchmark.py`, `dispatch.py`) that neither demo script drives. README.md
carries a note saying so, so nothing in the archive points at a file that is
not in it.
"""
from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "submission" / "aegis-prototype.zip"

# --- the manifest ---------------------------------------------------------
# Entry points and the two documents you need to drive them.
ENTRY = [
    "run.bat",              # gateway + API + both screens, one command
    "run.sh",               # the same, for a judge on a Mac
    "run-fleet.bat",        # the real agent workers, second terminal
    "requirements.txt",
    "START.md",             # first file to open: prerequisites and both runners
    "README.md",            # what it is and how to run it
    "DEMO.md",              # the run of show
]

# The two write-ups a judge reads rather than runs. They earn their place for
# opposite reasons: the architecture note is what README defers to whenever it
# says "this scales horizontally" or "this costs X under a burst", and the
# NIST AI RMF mapping is the document that answers the challenge's own framing
# instead of ours. Neither has an internal link, so both travel intact.
DOCS = [
    "docs/ARCHITECTURE.md",
    "docs/NIST-mapping.md",
]

# Every backend module main.py reaches, directly or transitively. Verified by
# booting the extracted archive, not by reading imports.
BACKEND = [f"backend/{name}.py" for name in [
    "audit", "auth", "config", "control", "demo", "downstream", "economics",
    "evidence_map", "fx", "gateway", "identity", "incidents", "intervention",
    "journey", "ledger", "main", "models", "policy_engine", "pricing",
    "report", "risk", "seed", "simulate", "spend", "store", "tasks",
]]

# The operator console, the customer screen, and every asset they load. The
# vendored fonts, Tailwind and Chart.js are the reason the demo needs no
# network, so they are not optional weight.
FRONTEND = [
    "frontend/index.html", "frontend/app.js",
    "frontend/journey.html", "frontend/journey.js",
    "frontend/logo.png",
    "frontend/vendor/tailwind.js", "frontend/vendor/chart.umd.min.js",
    "frontend/vendor/fonts/fonts.css",
]

# The worker fleet (run-fleet.bat) and the rogue agent the attack beat runs.
AGENTS = [
    "agents/runtime.py",    # the Claude tool-use loop both workers share
    "agents/fleet.py",      # one worker per agent
    "agents/worker.py",     # a single agent
    "agents/rogue.py",      # the prompt-injected servicing agent
    "agents/_client.py",    # signed-request helper rogue.py imports
]


def font_files() -> list[str]:
    """Globbed rather than listed: the filenames are content hashes, and a
    missing face falls back to a system font that silently breaks the type
    scale the console is built on."""
    root = REPO / "frontend" / "vendor" / "fonts"
    return sorted(f"frontend/vendor/fonts/{p.name}" for p in root.glob("*.woff2"))


def manifest() -> list[str]:
    return ENTRY + DOCS + BACKEND + FRONTEND + font_files() + AGENTS


def main() -> int:
    paths = manifest()

    duplicates = {p for p in paths if paths.count(p) > 1}
    if duplicates:
        print("[build-zip] the manifest lists a file twice:", *sorted(duplicates), sep="\n  ")
        return 1

    missing = [p for p in paths if not (REPO / p).is_file()]
    if missing:
        print("[build-zip] refusing to build an incomplete archive. Missing:",
              *missing, sep="\n  ")
        print("\nIf a file was renamed, update the manifest in this script.")
        return 1

    if len(font_files()) < 8:
        print(f"[build-zip] only {len(font_files())} font files found; the "
              "console expects the full vendored set.")
        return 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(paths):
            z.write(REPO / path, path)
            # The archive is built on Windows, which has no execute bit to
            # copy, so run.sh would arrive on a judge's Mac unrunnable. Stamp
            # the mode into the entry instead of asking them to chmod it.
            if path.endswith(".sh"):
                z.getinfo(path).external_attr = (0o100755 << 16)

    print(f"[build-zip] {OUT.relative_to(REPO)}: {len(paths)} files, "
          f"{OUT.stat().st_size / 1024:.0f} KB")

    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=REPO,
                           capture_output=True, text=True).stdout
    if dirty.strip():
        print("[build-zip] note: built from a dirty working tree. Commit the "
              "changes so the archive and the repository agree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
