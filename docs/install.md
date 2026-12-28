# Install

JellyFiesta has two parts: the Jellyfin plugin and the private engine.

## Requirements

- Jellyfin 12.4.
- Docker Compose for the engine.
- .NET 10 SDK only when building the plugin.
- A Jellyfin API key for the engine.

## 1. Prepare directories

Create the host directories: music library root, inbox, engine state and YouTube cache.

The inbox must be inside the music library so Jellyfin can index new files.

```text
/mnt/data/media/music                 # library (read-only in engine)
/mnt/data/media/music/inbox/jellyfiesta
/mnt/fast/jellyfiesta/state
/mnt/fast/jellyfiesta/youtube
```

## 2. Configure environment

Copy the settings from [Configuration](configuration.md) into an env file.

At minimum, set:

```text
JELLYFIN_API_KEY=<jellyfin-api-key>
MUSIC_ROOT=/mnt/data/media/music
INBOX_HOST=/mnt/data/media/music/inbox/jellyfiesta
STATE_HOST=/mnt/fast/jellyfiesta/state
YOUTUBE_CACHE_HOST=/mnt/fast/jellyfiesta/youtube
MEDIA_NETWORK=media_default
DEEZER_ARL=<deezer-arl>
```

Optional Qobuz acquisition uses:

```text
QOBUZ_USER_AUTH_TOKEN=<qobuz-user-auth-token>
QOBUZ_USER_ID=<qobuz-user-id>
QOBUZ_QUALITY=FLAC_24_HIGH
```

Add `QOBUZ_APP_ID` and `QOBUZ_APP_SECRET` only for tokens issued outside the Qobuz web player.

Create the Jellyfin API key under Dashboard → Administration → API Keys.

## 3. Start the engine

```sh
docker compose -f compose.v2.yaml up -d --build
```

Do not publish the engine port. Keep it on a private network.

Check health:

```sh
docker exec jellyfiesta-jellyfiesta-1 curl -fsS http://127.0.0.1:8077/health
```

Expected: `ok: true`, `provider: filesystem+qobuz+deezer`, `local_library_configured: true` (or the providers configured for that deployment).

## 4. Install the plugin

```sh
make -C plugin/source package
```

Extract `plugin/artifacts/JellyFiesta.zip` into a versioned folder under Jellyfin's `plugins` directory, for example `plugins/JellyFiesta_0.2.0.0/`.

Restart Jellyfin.

Check:

```sh
curl -fsS https://<jellyfin-host>/mdiscover/health \
  -H 'Authorization: MediaBrowser Token="<jellyfin-api-key>"'
```

## 5. Configure the plugin

Open Dashboard → Plugins → JellyFiesta.

Set **JellyFiesta companion → Base URL** to the engine URL. Default: `http://jellyfiesta:8077`.

## Verify

- Open a search. Owned tracks appear first.
- Play an owned track. Jellyfin serves the local file.
- Play a missing Deezer track. The engine acquires a FLAC into the inbox.
- Check the second play. It should serve the stored file without downloading again.
