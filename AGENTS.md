# Workspace

Work only when the folder opened in the editor contains `backend`, `frontend`, and `docs` side by side.

The root is the folder opened in the editor, not the directory of the current file and not the git root of one repository. All three directories must be there:

```bash
test -d backend && test -d frontend && test -d docs
```

Run that in the opened root. Directories that sit outside the opened window do not count.

If the check fails, stop. Do not read code, edit files, or run commands. Ask to open the parent folder that contains the three repositories and run `docs/scripts/link-workspace.sh` on macOS and Linux, or `docs/scripts/link-workspace.cmd` on Windows.

If the check passes, read the GitHub rules from `docs/AGENTS.md` in the opened folder.
