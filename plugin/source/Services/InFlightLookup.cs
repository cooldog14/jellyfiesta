using Microsoft.Extensions.Caching.Memory;

namespace JellyMusicDiscovery.Services;

// Only public catalog data is shared. Each request can stop waiting without cancelling the fill.
internal sealed class InFlightLookup(TimeSpan lifetime)
{
    private readonly MemoryCache _cache = new(new MemoryCacheOptions { SizeLimit = 1024 });

    public Task<T?> GetAsync<T>(string key, Func<Task<T?>> fetch, CancellationToken ct) where T : class
    {
        ct.ThrowIfCancellationRequested();
        Task<T?> task;
        lock (_cache)
        {
            if (_cache.Get(key) is Task<T?> hit &&
                (!hit.IsCompleted || (hit.IsCompletedSuccessfully && hit.Result is not null)))
                task = hit;
            else
                task = _cache.Set(key, fetch(), new MemoryCacheEntryOptions
                {
                    AbsoluteExpirationRelativeToNow = lifetime, Size = 1
                });
        }
        return task.WaitAsync(ct);
    }
}
