# Development

## Plugin build

Requires .NET 10 SDK.

```sh
make -C plugin/source package
```

Output: `plugin/artifacts/JellyFiesta.zip`.

## Plugin lookup test

```sh
dotnet run --project plugin/tests/LookupCheck.csproj
```

## Engine tests

Install Python dependencies first:

```sh
python3 -m pip install -r ytmusic-stream-server/requirements.txt
```

Run tests:

```sh
cd ytmusic-stream-server
python3 -m unittest test_engine test_deezer test_qobuz
```

## Engine build

```sh
docker compose -f compose.v2.yaml build
```

## Manual checks

- `/health` reports provider and local-library state.
- Owned track streams from disk with `audio/flac` and Range `206`.
- Album acquisition produces FLAC files and tags.
- A second album request skips existing tracks.
- Cached tracks resolve without Deezer metadata calls.

## Repository layout

- `plugin/source/` — plugin source.
- `plugin/tests/` — small lookup tests.
- `ytmusic-stream-server/` — engine source and tests.
- `docs/` — user and operator documentation.
