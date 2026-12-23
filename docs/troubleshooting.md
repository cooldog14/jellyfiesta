# Troubleshooting

## Engine health

```sh
docker exec jellyfiesta-jellyfiesta-1 curl -fsS http://127.0.0.1:8077/health
```

Check:

- `provider` includes `deezer` when direct acquisition is enabled.
- `local_library_configured` is `true` when the Jellyfin API key is valid.
- `pending` and `active_tasks` are expected values.

## Existing track downloads again

Check `JELLYFIN_API_KEY` and `JELLYFIN_REMOTE_MUSIC_ROOT`.

The engine maps Jellyfin paths under that prefix to `JELLYFIN_MUSIC_ROOT`.

Check that the engine can read the mapped file.

## Local file returns 409

The engine found a Jellyfin item but cannot map its path to a readable file.

Fix the volume mapping or `JELLYFIN_REMOTE_MUSIC_ROOT`.

## Deezer acquisition fails

Check:

- `DEEZER_ARL` is valid.
- The track is readable in your region.
- Media URL requests return `data[0].media`.
- Logs do not contain a decryption or token error.

Run the unit tests for decryption and provider behavior. See [Development](development.md).

## Album downloads skip tracks

The engine skips cached, owned or locally known tracks.

Check the album response:

- `acquired` — new files.
- `skipped` — cached, owned or already present.
- `failed` — acquisition errors.

## YouTube fallback plays instead of FLAC

No acquisition provider matched the track.

Check provider configuration and track availability.

Fallback audio is temporary and never published to the library.

## Plugin is missing

Check:

- `JellyFiesta.dll`, `TagLibSharp.dll` and `meta.json` are in a versioned plugin folder.
- Only one JellyFiesta plugin folder exists.
- Jellyfin was restarted.
- `/mdiscover/health` responds.
