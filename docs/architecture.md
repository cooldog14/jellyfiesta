# Architecture

## Components

```text
Jellyfin + JellyFiesta plugin
        └─ private JellyFiesta engine
                ├─ Jellyfin local-library lookup
                ├─ inbox catalog
                ├─ acquisition providers
                └─ temporary YouTube fallback
```

The plugin handles discovery, UI injection and playback routing. The engine handles local lookup, acquisition, storage and streaming.

## Playback flow

1. The plugin sends a missing track request to `/stream`.
2. The engine checks its inbox catalog first.
3. The engine asks Jellyfin for an owned item.
4. The engine acquires from a configured provider.
5. If the request is a play (`complete_album=true`) and the track belongs to an album, the engine schedules a background backfill of the remaining album tracks after `JELLYFIESTA_ALBUM_DELAY`, with the same delay between each track.
6. If no provider matches, the engine serves temporary YouTube audio.

Owned files are returned from disk with proper audio `Content-Type` and Range support.

## Acquisition flow

The Deezer provider:

1. Logs in with the ARL and keeps session cookies.
2. Reads public track metadata and the private track token.
3. Requests a download URL from the Deezer media API.
4. Streams the file and decrypts `BF_CBC_STRIPE` chunks.
5. Writes a FLAC or MP3 file, tags it, and records it in the catalog.

Every third full 2048-byte chunk is Blowfish-CBC encrypted. The key comes from the track ID and `g4el58wc0zvf9na1`.

## Album flow

`POST /acquire/album/{deezer_album_id}`:

- Reads album metadata.
- Uses track order when Deezer omits track numbers.
- Skips cached or owned tracks.
- Waits `JELLYFIESTA_ALBUM_DELAY` seconds between missing tracks.
- Acquires remaining tracks as configured quality.
- Returns acquired, skipped and failed lists.

## Queues and efficiency

- File acquisition is bounded by `max_concurrent`.
- Locks prevent duplicate work for the same track.
- Pending jobs are stored under `JELLYFIESTA_STATE`.
- Cached files resolve before any Deezer metadata call.
- Local files never trigger a download.
- Playback acquires the requested track immediately; remaining album tracks are backfilled in the background, paced by `JELLYFIESTA_ALBUM_DELAY`, and deduplicated per album.

## Search

External catalog lookups use short deadlines when local results already exist. See [Search behavior](search.md).
