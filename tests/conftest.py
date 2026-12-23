import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

# Tests make commits: a fixed identity, so they pass on machines with no git config (GitHub's runners).
for _who in ("AUTHOR", "COMMITTER"):
    os.environ.setdefault(f"GIT_{_who}_NAME", "t")
    os.environ.setdefault(f"GIT_{_who}_EMAIL", "t@example.com")
