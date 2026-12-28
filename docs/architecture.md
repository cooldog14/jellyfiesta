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

The Qobuz provider:

1. Uses configured Qobuz App ID/Secret or extracts the app ID and signing secrets from the web player bundle.
2. Searches Qobuz for a track matching the requested artist, title and album.
3. Requests a signed `track/getFileUrl` URL for the configured quality, falling back to lower formats.
4. Skips sample-only tracks and streams the returned file into the inbox.
5. Tags the file and records it in the catalog.

Configured providers run in order: filesystem, manifest, external hook, Qobuz, Deezer. A provider that finds no match passes the track to the next one.

## Album flow

- `GET /search/albums?q=&limit=` searches Deezer albums with summary metadata.
- `GET /albums/{deezer_album_id}` returns album metadata and its tracklist.
- `POST /acquire/album/{deezer_album_id}` acquires synchronously and returns acquired, skipped and failed lists.
- `POST /jobs/acquire-album` with `{"album_id": 123}` creates an async album job; `GET /jobs/{job_id}` reports `queued`, `running`, `done` or `failed` with progress, files and errors.

Album jobs and synchronous album requests are serialized, and a duplicate request for an active album returns the existing job. Jobs are persisted under `JELLYFIESTA_STATE`; interrupted jobs resume on startup and completed tracks are skipped. Album work never blocks `/stream` or `/prepare`. Each album acquisition uses track order when Deezer omits track numbers and skips cached or owned tracks.

## Queues and efficiency

- File acquisition is bounded by `max_concurrent`.
- Locks prevent duplicate work for the same track.
- Pending jobs are stored under `JELLYFIESTA_STATE`.
- Cached files resolve before any Deezer metadata call.
- Local files never trigger a download.
- Playback acquires the requested track immediately; remaining album tracks are backfilled in the background, paced by `JELLYFIESTA_ALBUM_DELAY`, and deduplicated per album.

## Search

External catalog lookups use short deadlines when local results already exist. See [Search behavior](search.md).
