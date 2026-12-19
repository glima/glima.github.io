# glima.github.io

Gustavo's nostr notes at <https://glima.github.io>, rendered by notecrumbs.

notecrumbs is a server and GitHub Pages only serves files, so the site is a
snapshot. Once a day [the Publish workflow](.github/workflows/publish.yml)
builds notecrumbs, runs it in personal mode, lets it sync from relays, saves
every page with [`tools/snapshot.py`](tools/snapshot.py) and deploys the
result. A new note shows up with the next run; **Actions > Publish > Run
workflow** runs one right away.

The site has my own posts and nothing else: my top-level notes and articles.
My replies, and other people's notes and profiles, have no page. A post
shows what it quotes and mentions, but not as links.

notecrumbs is built from [glima/notecrumbs](https://github.com/glima/notecrumbs),
a fork of [damus-io/notecrumbs](https://github.com/damus-io/notecrumbs). The
fork has the `--owner-only` flag that limits the site to my posts, and fixes
that upstream lacks.

The npub, the site's URL and the notecrumbs version are the `env` values at
the top of the workflow.

## Setup

Set **Settings > Pages > Source** to **GitHub Actions**. Nothing in this
repository is published directly.

GitHub turns a scheduled workflow off after 60 days without a commit to the
repository, and sends an email when it does. Re-enable it under **Actions**.

## Running it locally

With `notecrumbs` from the fork on the `PATH` (`cargo install --locked --git
https://github.com/glima/notecrumbs`), or its path given with `--notecrumbs`:

```sh
python3 tools/snapshot.py \
  --npub npub1c09t5gp382u2g37e4tjs73002pdgg4x9wj8kpcxwqy65r7qwyreq42tecr \
  --base-url https://glima.github.io \
  --out _site
```

The site is written to `_site`, and the synced notes are kept in `nostrdb`
for the next run. Links in the pages are absolute, so they lead to the
published site rather than to the local copy.

The site's icon is your profile picture, cut round with ImageMagick. If
ImageMagick is not installed, the icon is the picture as it is.

