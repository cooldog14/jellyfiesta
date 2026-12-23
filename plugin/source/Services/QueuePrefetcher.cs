using System.Buffers;
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Controller.Entities.Audio;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Session;
using Microsoft.Extensions.Caching.Memory;
using Microsoft.Extensions.Logging;

namespace JellyMusicDiscovery.Services;

public sealed class QueuePrefetcher(DiscoveryItemCache cache, ILibraryManager library,
    IHttpClientFactory clients, ILogger<QueuePrefetcher> log)
{
    private sealed class State
    {
        public Guid Current;
        public Guid Next;
        public CancellationTokenSource? Work;
    }

    private readonly MemoryCache _sessions = new(new MemoryCacheOptions { SizeLimit = 128 });
    private readonly SemaphoreSlim _slots = new(2);

    public void Observe(User user, string device, PlaybackProgressInfo? progress, Guid stopped)
    {
        if (string.IsNullOrEmpty(device)) return;
        var key = (user.Id, device);
        var current = progress?.ItemId ?? stopped;
        if (current == Guid.Empty) return;
        lock (_sessions)
        {
            var state = _sessions.Get<State>(key);
            if (progress is null)
            {
                if (state?.Current == current)
                {
                    state.Work?.Cancel();
                    _sessions.Remove(key);
                }
                return;
            }
            var next = progress.NowPlayingQueue is { } queue
                ? QueueChoice.Next(queue, current, progress.PlaylistItemId, progress.RepeatMode)
                : state?.Current == current ? state.Next : Guid.Empty;
            if (state?.Current != current || state.Next != next)
            {
                state?.Work?.Cancel();
                state = new State { Current = current, Next = next };
                _sessions.Set(key, state, new MemoryCacheEntryOptions { Size = 1, SlidingExpiration = TimeSpan.FromHours(2) });
            }
            if (next == Guid.Empty || state.Work != null || progress.IsPaused || progress.PositionTicks is not > 0) return;
            var runtime = cache.TryGet(current, out var stub) && stub is { Kind: "track", DurationSeconds: > 0 }
                ? stub.DurationSeconds * TimeSpan.TicksPerSecond : library.GetItemById<Audio>(current, user)?.RunTimeTicks;
            if (runtime is not > 0 || progress.PositionTicks < runtime * 0.7 || !_slots.Wait(0)) return;
            state.Work = new CancellationTokenSource(TimeSpan.FromSeconds(8));
            var token = state.Work.Token;
            _ = Task.Run(() => WarmAsync(next, user, token));
        }
    }

    private async Task WarmAsync(Guid id, User user, CancellationToken token)
    {
        try
        {
            token.ThrowIfCancellationRequested();
            if (cache.TryGet(id, out var entry) && entry is { Kind: "track", RadioStreamUrl: null })
            {
                var url = Plugin.Instance?.Configuration.YtMusicStreamServerUrl;
                if (string.IsNullOrWhiteSpace(url)) return;
                using var client = clients.CreateClient();
                using var response = await client.PostAsync($"{url.TrimEnd('/')}/prepare?{TrackQuery(entry)}", null, token);
                response.EnsureSuccessStatusCode();
            }
            else if (library.GetItemById<Audio>(id, user) is { IsVirtualItem: false, Path: { } path }
                && Path.IsPathFullyQualified(path))
            {
                await using var file = File.OpenRead(path);
                var buffer = ArrayPool<byte>.Shared.Rent(131072);
                try { await file.ReadAsync(buffer.AsMemory(0, 131072), token); }
                finally { ArrayPool<byte>.Shared.Return(buffer); }
            }
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested) { }
        catch (Exception ex) { log.LogDebug("Next-track preparation skipped: {Reason}", ex.GetType().Name); }
        finally { _slots.Release(); }
    }

    internal static string TrackQuery(DiscoveryItemCache.Entry entry)
    {
        var query = $"artist={Uri.EscapeDataString(entry.Artist ?? string.Empty)}&title={Uri.EscapeDataString(entry.TrackTitle ?? string.Empty)}";
        if (entry.DeezerTrackId is > 0) query += $"&deezer_id={entry.DeezerTrackId}";
        if (entry.DurationSeconds is > 0) query += $"&duration={entry.DurationSeconds}";
        if (entry.DeezerAlbumId is > 0) query += $"&album_id={entry.DeezerAlbumId}";
        if (!string.IsNullOrEmpty(entry.AlbumName)) query += $"&album={Uri.EscapeDataString(entry.AlbumName)}";
        return query;
    }
}
