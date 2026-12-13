# Prepare repo for public release

Complete list of what blocks switching `thowi/unthread` from private to public.
Research done 2026-12-08: Gitleaks, a scan of every commit patch and message,
a review of every Markdown file, a security and license audit, and the
WhatsApp brand guidelines and terms. Remove an item once it is done or
decided. Delete this file when the repo is public.

This file names paths and commits only, never the private values.

Already clean: Gitleaks finds no secret in 587 commits. No real WhatsApp ID,
LID or phone number is in any commit. The `.private-names` terms have no
whole-word hit. No database, dump, photo or audio file was ever committed.

## 0. Basic choice

- Public repo: Everything below applies.
- Private repo, other person invited as collaborator: Only the security
  items (S) apply. This was the first goal of the migration.

## S. Security (live in prod today, fix whatever the choice)

Checked and fine: Cookie flags, CSRF (SameSite=Lax), CORS, path traversal in
media and ingest, SQL parameters, SSRF, the bridge status port (localhost
only), ingest tokens (256-bit random).

## P. Private data (tree and history)

P4. Deleted files in history: `launchd/*.plist` and `launchd/install.sh`
    (home path, own domain as label), `extension/README.md` and
    `extension/src/options.html` (old prod URL).
P5. Author email on all commits, full name on 9. Fix: Map to the GitHub
    noreply address and the handle.
P8. Design docs moved private or deleted in the tree. They stay in history
    (section H).
P9. Commit messages with group names, thread titles, quoted messages or an
    address: 6847e7e, dbdb4d0, 01ed909, a3554b0, fb16649, cb72580, 1558459,
    3f2b3a7, bdbcdb3, e04de24.
P13. The old eval pins stay in history (section H).
P16. Real API spend in about 40 commit messages. Low.

## B. Brand and WhatsApp terms

Sources: [WhatsApp brand guidelines](https://www.meta.com/brand/resources/whatsapp/whatsapp-brand/),
[WhatsApp terms](https://www.whatsapp.com/legal/terms-of-service),
[EEA terms](https://www.whatsapp.com/legal/terms-of-service-eea). Not legal
advice.

B1. The old icons with the WhatsApp glyph remain in history only. The
    tree has an own icon now. Section H covers the history.
B3. The old code name played on the mark. The guidelines forbid a
    "variation, phonetic equivalent" in a name. Done: Code,
    paths, units and the bridge device name say unthread, and prod runs on
    the new names since the 2026-12-10 cutover. Left: The label of the
    already linked device on the phone, which changes only on a re-link.
    Also left (owner, in the Google Cloud console, optional): The app
    name on the OAuth consent screen still says "WhatWasApp". The GCP
    project name may too. Neither is in the repo.
    Also left (owner, local): The Mac checkout folder is still
    `~/Code/whatwasapp`. Rename it, and move the Claude memory folder
    with it, since Claude keys that folder on the path.
B5. WhatsApp terms forbid reverse engineering, derivative works, automated
    access and software "that function substantially the same as our
    Services". WhatsApp may disable the account. A public repo under the
    owner's name ties this code to the owner's live account (risk of a
    ban, not of a lawsuit as far as the terms say). whatsmeow itself is
    public. Whether a Swiss resident falls under the EEA terms is not
    verified.
    Decision 2026-12-10: The owner accepts the risk and publishes under
    their own account.

Fine as is: UI text that names WhatsApp to say what an action does.

## L. Licenses

Done: The root `LICENSE` is MIT. `bridge/LICENSE` is GPL-3.0, because the
bridge links `go.mau.fi/libsignal` (GPL-3.0).

Checked and fine: All other direct dependencies are MIT, BSD, Apache-2.0,
ISC or MPL-2.0. The deleted vendored wa-js (Apache-2.0) kept its header.

## G. GitHub and local repo

G1. 24 Actions run logs become public. They hold leak-check output only.
    Low, can be deleted.
G2. Issues and Projects are on. Decision 2026-12-13: Strangers may open
    issues.
G3. Local unreachable objects (old stash entries) and the local
    `.git/config` never leave the machine. Never `git push --mirror` or copy
    `.git`. Run `git gc --prune=now` first anyway.
G4. The old private repo `thowi/whatwasapp` holds the unscrubbed history.
    Decision 2026-12-13: Archive it once it is no longer needed.

Checked and fine: Read-only deploy key, no secrets, webhooks or releases.

## H. How to clean the history

Items P1 to P16 and B1 are in old commits too.

- Option A: `git filter-repo` pass 3. Remove paths (`docs/` design docs,
  `whatsapp_extract.sh`, `launchd/`, `extension/`), replace text (host,
  domain, IPs, employer, names), rewrite about 10 commit messages and the
  spend lines, map the author. Hard to verify over 589 commits.
- Option B: Publish one squashed commit of the cleaned tree. Keep the full
  history in a private repo. Simple to verify. Prod then pulls from the new
  public history once, like the last migration.

Both need a force-push or a new repo, and a one-time reset of the prod clone.

Decision: Option B. `output/plans/squash-public/build.sh` (gitignored)
builds the squash and checks it. It solves P4, P5, P8, P9, P13, P16, B1 and
G1 (a new repo has no Actions logs).
