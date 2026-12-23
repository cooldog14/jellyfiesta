# JellyFiesta

Jellyfin 12.4 music discovery plugin, forked from [JellyMusicDiscovery](https://github.com/DrGitStone/JellyMusicDiscovery) under the MIT license. Install **instead of** the original: both intercept the same Jellyfin routes.

Search in Jellyfin for an artist, album or track. Discovery tracks use [Octo-Fiesta v0.11](https://github.com/V1ck3s/octo-fiesta/tree/v0.11) first, with Deezer FLAC preferred. Octo can return an owned copy or a lower-quality format. If the provider cannot supply audio before streaming starts, the companion tries YouTube Music. It does not splice sources mid-track. Clients need direct playback support for the returned format.

## Private deployment

1. Provide an existing private Docker network with Jellyfin and Navidrome. Set `MEDIA_NETWORK` and, if needed, `NAVIDROME_URL` (default `http://navidrome:4533`). Keep this network restricted to trusted services: the companion has no independent authentication and must not be published.
2. In an untracked, mode-0600 `.env`, set `SUBSONIC_USERNAME` and `SUBSONIC_PASSWORD` for a dedicated Navidrome account, `DEEZER_ARL` for the provider, and `STAGING_PATH` to an absolute directory writable by UID 1000 **outside the library**. Do not share rendered Compose output.
3. Run `docker compose up -d --build`. This starts a private companion, a temporary track cache and a separate permanent track staging service. It does not change any existing Octo-Fiesta instance.
4. With .NET 10 SDK, make and zip installed, run `make -C plugin/source package`. Extract `plugin/artifacts/JellyFiesta.zip` into `plugins/JellyFiesta_0.1.0.0` under Jellyfin's configuration directory. Restart Jellyfin. Under Dashboard → Plugins → JellyFiesta, the companion URL defaults to `http://jellyfiesta:8077`.
5. Optionally set `JELLYFIESTA_DEEZER_PLAYLISTS` **on Jellyfin** to comma-separated public Deezer playlist IDs. The discovery feed refreshes after startup and every six hours. These are shared, read-only snapshots, not two-way synchronization.

Favoriting a discovered Deezer track requests permanent staging. Unfavoriting does not delete files. Only grant access to users allowed to request downloads. The plugin does not promote staged tracks into the library. Existing optional Lidarr and slskd integrations are separate from this path.

## Checks

`GET /mdiscover/health` identifies the loaded plugin. Test search and playback on an isolated server before deploying. For isolated companion tests, install `ytmusic-stream-server/requirements.txt` in a virtual environment and run `python -m unittest test_octo` from that directory. Tests use simulated provider responses; they do not validate account access or audio quality.
