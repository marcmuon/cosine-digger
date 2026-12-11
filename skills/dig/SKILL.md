---
name: dig
description: Find unfamiliar music from favorite tracks, albums or links with Cosine Digger. Recommend tracks, compare seeds or create a requested private YouTube playlist. Use /dig for music discovery.
---

# Dig

Use the destination the user asked for. For SoundCloud uploads or DJ sets, hand the leads to `soundcloud-dig` if available. For playlists limited to owned Plex tracks, use `plexamp-mix` if available. Those requests do not imply a YouTube export.

Use the installed `cosine-digger`, or `uv run cosine-digger` in the source checkout. Run from the configured directory when the installation relies on a local `.env`. The CLI loads it itself. `cosine-digger doctor --offline --json` reports configuration and the database path. Keep secrets and login material out of chat and logs.

## Pick the command

- **Recommendations.** `cosine-digger quick "Artist - Track" "Artist - Album" --limit 25 --no-export --json` uses the local taste database to exclude familiar recordings. It still records a local discovery session. Use this for ideas, a shortlist or links.
- **Raw matches.** `cosine-digger dig "Artist - Track" "Artist - Track" --scorer consensus --limit 50 --json` can include owned tracks. Use it for comparisons, read-only research and leads for another service. It does not create a playlist.
- **Requested private YouTube playlist.** `cosine-digger quick "Artist - Track" "Artist - Album" --playlist "New playlist name" --limit 25 --json` writes to the configured YouTube or YouTube Music account. A reused name can replace a playlist. Use a fresh title for a new list. Only target an existing list when the user asked to replace it. A second quick run can return different picks. For an approved exact shortlist, preserve its IDs and order instead of regenerating it.

Use the supplied titles, mix versions and URLs. A single seed works. `--scorer consensus` rewards agreement, `adventurous` favors a strong match to one seed, and the default `rrf` combines rankings. `quick --deep` explores labels and artists. `dig --deep` increases the number of neighbors per seed.

## Check what matched

For `quick`, compare each `seeds[].tracks[].label` with the user's recording, even when `ok` is true. Read `notes` for misses or service errors. In `picks`, use `matched_seeds`, `via` and `why` to explain the connection. For raw `dig`, inspect `resolved_seeds`, `skipped_seeds` and each result's `seed_scores`. Claim a match to both tracks only if both intended IDs contributed. Try `cosine-digger search "Artist Title" --json` for spelling or version misses. Label substitutions explicitly.

Return direct listening links and one concrete reason per pick. State material gaps in seed coverage. The ranking compares music. It cannot certify genre exclusions, tempo or beatlessness.

For an export, read the JSON even on a nonzero exit. Report the playlist link, `export.verified` and how many requested IDs landed. Verification can pass with missing tracks. Check `missing`, `failed`, `omitted`, `skipped`, `substituted` and `inserted` before claiming completeness. If the result is ambiguous, inspect the existing playlist before another write. On failure keep the usable picks and explain the error. For login problems direct the user to complete `cosine-digger youtube login` locally. Never request browser headers or cookies in chat.
