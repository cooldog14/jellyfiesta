# JellyFiesta v2

Jellyfin 12.4 music discovery and a Jellyfin-native acquisition engine, forked
from [JellyMusicDiscovery](https://github.com/DrGitStone/JellyMusicDiscovery)
under the MIT license. Install **instead of** the original plugin.

## v2 shape

```text
Jellyfin + JellyFiesta plugin
        └─ private JellyFiesta engine (one container)
                ├─ Jellyfin native library lookup
                ├─ authorized audio providers
                ├─ permanent music inbox + catalog/queue
                └─ temporary YouTube fallback
```

There is no Subsonic, Navidrome, Octo-Fiesta or Feishin dependency in the v2
stack. Jellyfin remains the library and player; the engine writes only to the
configured music inbox.

Search keeps owned music first. When local matches exist, JellyFiesta waits
up to 200 ms for optional catalog results. A slower response can appear on
the next search. Without local matches, discovery gets up to 1.5 seconds.
Artist albums and videos get 250 ms with local results, otherwise 1.5 and
2.5 seconds respectively. Concurrent requests share public catalog lookups,
never user library results.

## Acquisition providers

Implemented acquisition providers:

- **Filesystem** — `ACQUISITION_SOURCE_DIR` is a mounted collection of
  authorized audio files matched by artist/title or Deezer ID.
- **Manifest** — `ACQUISITION_MANIFEST` is a local JSON allowlist of
  authorized files or HTTPS URLs. URL entries require `ACQUISITION_HOSTS` for
  the hostname allowlist; redirects and non-HTTPS URLs are rejected.
- **Deezer** — `DEEZER_ARL` enables direct track acquisition through Deezer's
  private API and media endpoint, using the same `BF_CBC_STRIPE` Blowfish-CBC
  chunk decryption as Octo-Fiesta. `DEEZER_QUALITY` selects `FLAC`, `MP3_320`
  or `MP3_128` (default `FLAC`).
- **External hook** — `ACQUISITION_EXTERNAL_PROVIDER=module:factory` loads a
  future authorized `AudioProvider` implementation. With no implementation,
  `ExternalProvider` is an explicit no-op.

The public Deezer API is also used for discovery and catalog metadata. When no
provider matches, streaming falls back temporarily to YouTube Music; fallback
audio is never published to the library.

## Configuration

Required for the v2 stack:

- `JELLYFIN_API_KEY` and `JELLYFIN_URL` (default `http://jellyfin:8096`) for
  native local-library resolution.
- `MUSIC_ROOT`, `INBOX_HOST`, `STATE_HOST` and `MEDIA_NETWORK` for the isolated
  Compose file; see [compose.v2.yaml](compose.v2.yaml).
- `AUTHORIZED_SOURCE_DIR` when using the filesystem provider.
- Optional `DEEZER_ARL` and `DEEZER_QUALITY`; see above.
- Optional `ACQUISITION_EXTERNAL_PROVIDER`; see above.

The engine stores its catalog and pending acquisitions atomically under
`JELLYFIESTA_STATE`, and writes completed audio to
`JELLYFIESTA_INBOX` under `{artist}/{album}/{track} - {title}.{ext}`. Only
completed files are published; interruption leaves no partial library file.

## Build

```sh
make -C plugin/source package
docker compose -f compose.v2.yaml build
```

The package output is `plugin/artifacts/JellyFiesta.zip`; extract it into a
versioned folder under Jellyfin's `plugins` directory and configure the
companion URL (`http://jellyfiesta:8077`) under Dashboard → Plugins →
JellyFiesta.

## Tests

```sh
python -m unittest discover -s tests -p 'test_*.py'
# or from ytmusic-stream-server:
python -m unittest test_engine
```

V2 remains isolated until the native playback, acquisition and migration
checks pass against a disposable Jellyfin instance.
