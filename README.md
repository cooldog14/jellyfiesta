# JellyFiesta

Jellyfin 12.4 music discovery plugin, forked from [JellyMusicDiscovery](https://github.com/DrGitStone/JellyMusicDiscovery) under the MIT license. Install **instead of** the original: both intercept the same Jellyfin routes.

Search in Jellyfin for an artist, album or track. Discovery tracks use an existing [Octo-Fiesta v0.11](https://github.com/V1ck3s/octo-fiesta/tree/v0.11) instance with **Permanent** storage and its download directory inside the Navidrome/Jellyfin music library. Deezer FLAC is preferred. A missing track is downloaded when played; future plays use the local file. With Octo-Fiesta `DownloadMode: Album`, playing one missing track fills the rest of that album too. The companion falls back to temporary YouTube Music streaming only when Octo-Fiesta cannot supply audio before streaming starts.

## Private deployment

1. Provide an existing private Docker network with Jellyfin, Navidrome and Octo-Fiesta. Keep this network restricted to trusted services: the companion has no independent authentication and must not be published. Octo-Fiesta must use `StorageMode: Permanent` and a `Library__DownloadPath` that is mounted into the music library so its files are indexed.
2. In an untracked, mode-0600 `.env`, set `MEDIA_NETWORK`, `SUBSONIC_USERNAME` and `SUBSONIC_PASSWORD`. Use a dedicated Navidrome account with access to the full music library so Octo-Fiesta can recognize owned tracks. `OCTO_URL` and `OCTO_DOWNLOAD_URL` default to `http://octo-fiesta:8080`; override them only if the service name differs. Do not share rendered Compose output.
3. Run `docker compose up -d --build`. This starts only the private JellyFiesta companion; it reuses the existing Octo-Fiesta downloader instead of running another cache or staging instance.
4. With .NET 10 SDK, make and zip installed, run `make -C plugin/source package`. Extract `plugin/artifacts/JellyFiesta.zip` into `plugins/JellyFiesta_0.1.0.0` under Jellyfin's configuration directory. Restart Jellyfin. Under Dashboard → Plugins → JellyFiesta, the companion URL defaults to `http://jellyfiesta:8077`.
5. Optionally set `JELLYFIESTA_DEEZER_PLAYLISTS` **on Jellyfin** to comma-separated public Deezer playlist IDs. The discovery feed refreshes after startup and every six hours. These are shared, read-only snapshots, not two-way synchronization.

Playback-triggered downloads use Octo-Fiesta's album filling and library registration. Favoriting a discovered Deezer track also asks that same downloader to save it. The YouTube fallback is temporary and is not added to the library. Existing optional Lidarr and slskd integrations are separate from this path.

## Checks

`GET /mdiscover/health` identifies the loaded plugin. Test search and playback on an isolated server before deploying. For isolated companion tests, install `ytmusic-stream-server/requirements.txt` in a virtual environment and run `python -m unittest test_octo` from that directory. Tests use simulated provider responses; they do not validate account access or audio quality.
