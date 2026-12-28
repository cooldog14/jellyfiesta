# Configuration

## Compose variables

| Variable | Required | Default | Purpose |
|---|---:|---|---|
| `JELLYFIN_URL` | no | `http://jellyfin:8096` | Engine access to Jellyfin. |
| `JELLYFIN_API_KEY` | yes | — | Jellyfin API key for library lookup. |
| `JELLYFIN_MUSIC_ROOT` | no | `/music` | Music root inside the engine container. |
| `JELLYFIN_REMOTE_MUSIC_ROOT` | no | `/data/media/music` | Jellyfin path prefix mapped to `JELLYFIN_MUSIC_ROOT`. |
| `JELLYFIESTA_INBOX` | no | `/music/inbox/jellyfiesta` | Inbox inside the engine container. |
| `JELLYFIESTA_STATE` | no | `/var/lib/jellyfiesta` | State directory inside the engine container. |
| `MUSIC_ROOT` | yes | — | Host music library root. Mounted read-only. |
| `INBOX_HOST` | yes | — | Host inbox directory. Mounted writable. |
| `STATE_HOST` | yes | — | Host state directory. Mounted writable. |
| `YOUTUBE_CACHE_HOST` | no | `./youtube-cache` | Host cache for temporary YouTube fallback. |
| `MEDIA_NETWORK` | no | `media_default` | External Docker network shared with Jellyfin. |
| `DEEZER_ARL` | no | — | Deezer account ARL. Enables direct Deezer acquisition. |
| `DEEZER_QUALITY` | no | `FLAC` | Prefer `FLAC`, `MP3_320` or `MP3_128`. |
| `QOBUZ_USER_AUTH_TOKEN` | no | — | Qobuz user auth token. Enables direct Qobuz acquisition with `QOBUZ_USER_ID`. |
| `QOBUZ_USER_ID` | no | — | Qobuz user ID. |
| `QOBUZ_QUALITY` | no | `FLAC_24_HIGH` | Prefer `FLAC_24_HIGH`, `FLAC_24_LOW`, `FLAC_16` or `MP3_320`. |
| `QOBUZ_APP_ID` | no | — | Optional Qobuz App ID. Set with `QOBUZ_APP_SECRET` to skip web bundle extraction. |
| `QOBUZ_APP_SECRET` | no | — | Optional Qobuz App Secret paired with `QOBUZ_APP_ID`. |
| `JELLYFIESTA_ALBUM_DELAY` | no | `2` | Seconds to wait before and between background album backfill tracks. |
| `ACQUISITION_SOURCE_DIR` | no | — | Read-only local collection of owned audio. |
| `ACQUISITION_MANIFEST` | no | — | JSON allowlist of local files or HTTPS URLs. |
| `ACQUISITION_HOSTS` | no | — | Comma-separated allowlist for manifest HTTPS hosts. |
| `ACQUISITION_EXTERNAL_PROVIDER` | no | — | Optional `module:factory` external provider. |
| `HOME` | no | `/tmp` | Writable home for tools inside the container. |

Keep secrets out of Git. Put the real values in a root-readable env file.

## Plugin settings

Set **JellyFiesta companion → Base URL** to `http://jellyfiesta:8077`.

Other plugin settings control discovery: search source, result limit, iTunes augmentation, radio blocklist, Lidarr and optional slskd fallback.

## Acquisition providers

### Filesystem

Map an authorized collection to `/authorized-music` and set `ACQUISITION_SOURCE_DIR=/authorized-music`.

Files match by Deezer ID or normalized artist/title.

### Manifest

Set `ACQUISITION_MANIFEST` to a JSON file. Example:

```json
{
  "deezer:123": {"path": "/mounted/file.flac"},
  "deezer:456": {"url": "https://allowed.example/file.flac"}
}
```

HTTPS URLs require `ACQUISITION_HOSTS`. Redirects and unapproved hosts are rejected.

### Deezer

Set `DEEZER_ARL` to enable direct acquisition through Deezer's private API and media endpoint.

Tracks use `BF_CBC_STRIPE` Blowfish-CBC chunks. Quality is `FLAC` by default.

To add public Deezer playlists to Jellyfin's discovery playlists, put playlist IDs or playlist links (one per line or comma-separated) in `deezer-playlists.txt` inside the JellyFiesta plugin data folder (`/config/data/jellyfiesta/deezer-playlists.txt`). The plugin also reads `JELLYFIESTA_DEEZER_PLAYLISTS` from the Jellyfin container environment as a fallback. The public Deezer API only exposes public playlists.

### Qobuz

Set `QOBUZ_USER_AUTH_TOKEN` and `QOBUZ_USER_ID` to enable direct acquisition through Qobuz. When both providers are configured, Qobuz is tried before Deezer and Deezer remains the fallback.

The provider searches Qobuz for a matching artist/title/album, then calls `track/getFileUrl` with a fresh MD5-signed request and downloads the returned FLAC or MP3. Tracks available only as samples are skipped.

Without `QOBUZ_APP_ID`/`QOBUZ_APP_SECRET`, the app ID and signing secrets are extracted from Qobuz's web player bundle and refreshed once on an authorization failure. Tokens issued by non-web apps require the matching App ID/Secret pair.

### External hook

`ACQUISITION_EXTERNAL_PROVIDER=module:factory` loads a custom `AudioProvider`. Without a backend it is a no-op.

## Storage layout

The engine writes completed files under:

```text
{artist}/{album}/{track} - {title}.{ext}
```

Catalog and pending queue state live under `JELLYFIESTA_STATE`.

Only completed files are published. Interrupted downloads leave no partial library file.
