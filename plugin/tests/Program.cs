using JellyMusicDiscovery.Services;
using MediaBrowser.Model.Session;

var cache = new InFlightLookup(TimeSpan.FromMinutes(5));
var pending = new TaskCompletionSource<string?>(TaskCreationOptions.RunContinuationsAsynchronously);
using var stop = new CancellationTokenSource();
Task<string?> Unexpected() => throw new Exception("Repeated provider request");
var first = cache.GetAsync("album", () => pending.Task, stop.Token);
var second = cache.GetAsync("album", Unexpected, default);
stop.Cancel();
try { await first; throw new Exception("Waiter ignored its deadline"); }
catch (OperationCanceledException) when (stop.IsCancellationRequested) { }
pending.SetResult("tracks");
if (await second != "tracks" || await cache.GetAsync("album", Unexpected, default) != "tracks")
    throw new Exception("One cancelled waiter discarded another's results");
if (await cache.GetAsync("artist", () => Task.FromResult<string?>(null), default) is not null ||
    await cache.GetAsync("artist", () => Task.FromResult<string?>("albums"), default) != "albums")
    throw new Exception("A failed lookup poisoned the cache");

var a = Guid.NewGuid();
var b = Guid.NewGuid();
var c = Guid.NewGuid();
QueueItem[] queue = [new() { Id = a, PlaylistItemId = "1" }, new() { Id = b },
                     new() { Id = a, PlaylistItemId = "2" }, new() { Id = c }];
if (QueueChoice.Next(queue, a, "2", RepeatMode.RepeatNone) != c ||
    QueueChoice.Next(queue, a, null, RepeatMode.RepeatNone) != Guid.Empty ||
    QueueChoice.Next(queue, b, null, RepeatMode.RepeatOne) != Guid.Empty ||
    QueueChoice.Next(queue, c, null, RepeatMode.RepeatNone) != Guid.Empty ||
    QueueChoice.Next(queue, c, null, RepeatMode.RepeatAll) != a)
    throw new Exception("Queue preparation picked an incorrect successor");
