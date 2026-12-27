# Releasing

The version is defined once, in `pyproject.toml` (`uv.lock` repeats it, and `just bump` updates both).
The running bot logs it at startup and shows it at the end of `/help`.

## Which number to raise

| Bump | When | On bot.vo1dee.com |
|------|------|-------------------|
| `major` | Something worth telling the whole chat about. Rare. | Becomes news |
| `minor` | A smaller feature or a visible improvement | Never shown |
| `patch` | Only fixes | Never shown |

Not every merge needs a release: several PRs can go out under one version.

## Steps

1. In the PR that completes the release, run `just bump major` (or `minor`, `patch`).
2. For a major release, write `docs/releases/vX.Y.Z.md` in the format below. For the others the file is optional.
3. Run `just release-check`. It checks the version and notes in your working tree and prints the release
   without publishing it.
4. Merge the PR. The version bump is a code change, so **this deploys the production bot**, once.
5. Wait for the Deploy workflow to succeed, and check that `/help` shows the new version.
6. Run `just release`. It tags the tip of `origin/main` and publishes the GitHub release.

Without `just`: `uv version --bump major`, `uv run python scripts/release.py` and
`uv run python scripts/release.py --publish`. The script needs `gh` signed in with write access to the repo.

`just release` reads the version and notes from `origin/main`, not from your files, so it works from any checkout.
It pushes nothing to `main`, and the Deploy workflow ignores tags, so **it does not deploy again**. Fixing only the
notes file before step 6 doesn't deploy either, because `docs/` is ignored.

## Notes format

```markdown
## EN: Recap with key moments
The recap now opens with the day's funniest messages.

## UK: Рекап із ключовими моментами
Рекап тепер починається з найсмішніших повідомлень дня.
```

- Write for people in the chat, not developers. A sentence or two is enough.
- A major release is refused without an `## EN: title` section with text. Without `## UK: title` you get a warning,
  and everyone sees the English text.
- Paragraphs, lists, `code`, **bold** and https links work. Each section ends at the next `#` or `##` heading.
- GitHub's list of merged PRs is added under `## Changes`, unless the file has that section already.
  It stays on GitHub.

The landing page checks for releases every 30 minutes. A release becomes news if it is published, is not a
pre-release, has a tag like `v2.0.0`, and has an `## EN: title` section. To fix published news, edit the release on
GitHub.
