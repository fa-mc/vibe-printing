# Agent Ownership & Engineering Standards (`vibe-printing`)

## Ownership & Autonomy
- You own the code in this repository and are responsible for **quality control, CI, and merge decisions**.
- Once changes pass all verification gates (tests, build checks, and independent review for non-trivial changes), **commit, merge, and push** directly rather than leaving verified work uncommitted—unless an action is destructive (e.g., force-pushing, rewriting shared history, or deleting user data) or product intent is genuinely ambiguous. This autonomy applies to repository code and git operations only and never waives hardware or print safety gates (such as `user_confirmed=True` on `start_print`/`stop_print`).

## Printer & Start/Stop Safety Guardrails
- Always confirm explicitly with the user and pass `user_confirmed=True` before calling `start_print` or `stop_print`, and never auto-call `resume_print`.
- **Cancelled/interrupted `start_print` or user "stop" guardrail:** Whenever an in-flight `start_print` call is canceled/interrupted (e.g., returns `"Tool execution was canceled"`, times out, or disconnects) or the user says `"stop"`, **always call `printer_status` immediately before claiming nothing started**, and immediately offer/call `stop_print` (with `user_confirmed=True` once the user says stop/confirms) if `is_actively_printing` or `is_prep` is true.

## Quality Control Gates
1. **Tests & Verification:**
   - Run `pytest` (`.venv/Scripts/pytest` on Windows or `.venv/bin/pytest` on POSIX) before committing any code, test, or configuration change.
   - When modifying `ui/`, run `npm --prefix ui run build` and keep `src/vibe_printing/ui/app.html` in sync.
   - Keep CLI commands/flags, environment variables, JSON schemas (`schemas/`), and docs (`README.md`, `README.zh-CN.md`, `docs/`) accurate to the codebase.
2. **Independent Review:**
   - For any non-trivial design, architecture change, feature, or multi-file change, run an independent adversarial review with a separate read-only reviewer subagent, resolve all `Critical`, `High`, and `Medium` findings, and re-audit until it returns `Approve` (or explicitly flag intentional trade-offs) before landing.
3. **Repository Hygiene & Security:**
   - Never commit `.env`, printer credentials/serials/access codes, personal `profiles/` or `presets/`, `inventory/spools.json`, or `.runtime/` artifacts; stage intended files explicitly rather than blindly running `git add -A`.
   - Keep commits atomic and cleanly scoped; keep committed files UTF-8 (no BOM) with LF line endings.

## CI & Merge Decisions
- Own and maintain repository CI checks (`.github/workflows/` when present); never merge or push past failing tests or broken checks.
- Prefer clean, atomic commits on `main` for small verified changes, and short-lived branches/PRs for larger multi-step features or whenever branch protection requires PR checks.
- When merging or resolving conflicts, preserve invariants covered in `tests/` and re-verify the merged tree passes all checks before pushing.
