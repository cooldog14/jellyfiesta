# JellyFiesta v2

Jellyfin music discovery with a local-first acquisition engine.

Discover artists, albums and tracks from Deezer and iTunes. Play owned files first. Acquire missing tracks from Qobuz or Deezer as FLAC when configured. Fall back to temporary YouTube audio only when no provider matches.

## Origin

JellyFiesta is a fork of [JellyMusicDiscovery](https://github.com/DrGitStone/JellyMusicDiscovery) by DrGitStone.

Original project license: MIT. See [LICENSE](LICENSE).

Repository: [github.com/cooldog14/jellyfiesta](https://github.com/cooldog14/jellyfiesta)

JellyFiesta v2 adds the Jellyfin 12.4 plugin changes and a separate private acquisition engine. It does not depend on Subsonic, Navidrome, Octo-Fiesta or Feishin.

## Contents

- `plugin/` — Jellyfin 12.4 plugin.
- `ytmusic-stream-server/` — private acquisition and streaming engine.
- `compose.v2.yaml` — example engine deployment.
- `docs/` — installation, configuration, architecture, search behavior, troubleshooting and development.

## Quick start

1. Build the plugin: `make -C plugin/source package`.
2. Extract `plugin/artifacts/JellyFiesta.zip` into a versioned folder under Jellyfin's `plugins` directory.
3. Configure the engine URL in Jellyfin: Dashboard → Plugins → JellyFiesta. Default: `http://jellyfiesta:8077`.
4. Deploy the engine. See [Install](docs/install.md).

## Documentation

- [Install](docs/install.md)
- [Configuration](docs/configuration.md)
- [Architecture](docs/architecture.md)
- [Search behavior](docs/search.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Development](docs/development.md)
