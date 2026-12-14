#!/bin/zsh
# Publish this week's website figures to GitHub Pages (branch main, folder docs/).
#
#   ./scripts/publish_site.sh            commit + push if the figures changed
#   ./scripts/publish_site.sh --dry-run  show what would be committed, push nothing
#
# Works in a separate checkout of origin/main (~/gnss_staging/site-main), so the
# branch you are working on is never touched. Only two things are published:
#   docs/figures/vod_12h.png, docs/figures/hemi_latest.png   (images, no data)
#   the date line and image ?v= stamps in docs/index.html     (nothing else in the page)
# Page edits (text, layout) still go to main through a pull request as usual.

REPO="${0:A:h:h}"
WT=~/gnss_staging/site-main
FIGS=(vod_12h.png hemi_latest.png)
DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
export GIT_TERMINAL_PROMPT=0        # fail rather than wait for a password at night

git -C "$REPO" fetch -q origin main || { echo "fetch failed"; exit 1; }
if [ ! -d "$WT/.git" ] && [ ! -f "$WT/.git" ]; then
  git -C "$REPO" worktree prune
  git -C "$REPO" worktree add -q --detach "$WT" origin/main || exit 1
fi
git -C "$WT" checkout -q --detach origin/main && git -C "$WT" reset -q --hard origin/main || exit 1

for f in $FIGS; do
  [ -f "$REPO/docs/figures/$f" ] || { echo "missing docs/figures/$f"; exit 1; }
  cp "$REPO/docs/figures/$f" "$WT/docs/figures/$f"
done

# carry over only the date line and the ?v= stamps
"$REPO/.venv/bin/python" - "$REPO/docs/index.html" "$WT/docs/index.html" <<'EOF' || exit 1
import re, sys
src, dst = (open(p).read() for p in sys.argv[1:3])
meta = re.search(r"<!--meta-->.*?<!--/meta-->", src, re.S)
ver = re.search(r'src="figures/[^"?]+\.png\?v=([^"]*)"', src)
if not meta or not ver:
    sys.exit("no <!--meta--> line or ?v= stamp in the working copy of docs/index.html")
dst = re.sub(r"<!--meta-->.*?<!--/meta-->", lambda m: meta.group(0), dst, flags=re.S)
dst = re.sub(r'(src="figures/[^"?]+\.png)(\?v=[^"]*)?"', rf'\1?v={ver.group(1)}"', dst)
open(sys.argv[2], "w").write(dst)
EOF

cd "$WT" || exit 1
git add docs/index.html ${FIGS/#/docs/figures/}
if git diff --cached --quiet; then echo "website already up to date"; exit 0; fi
git diff --cached --stat
if (( DRY )); then git reset -q --hard origin/main; echo "dry run: nothing pushed"; exit 0; fi

git commit -q -m "Weekly website figures $(date +%F)" || exit 1
git push -q origin HEAD:main && { echo "pushed to main"; exit 0; }
# main moved meanwhile (e.g. a merged pull request): replay on top and try once more
git fetch -q origin main && git rebase -q origin/main && git push -q origin HEAD:main \
  && { echo "pushed to main (after rebase)"; exit 0; }
echo "push failed"; exit 1
