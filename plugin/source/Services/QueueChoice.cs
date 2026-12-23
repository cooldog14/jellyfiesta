using MediaBrowser.Model.Session;

namespace JellyMusicDiscovery.Services;

internal static class QueueChoice
{
    internal static Guid Next(QueueItem[] queue, Guid current, string? playlistId, RepeatMode repeat)
    {
        if (queue.Length < 2 || repeat == RepeatMode.RepeatOne) return Guid.Empty;
        var index = -1;
        for (var i = 0; i < queue.Length; i++)
        {
            if (queue[i]?.Id != current || (!string.IsNullOrEmpty(playlistId) && queue[i].PlaylistItemId != playlistId)) continue;
            if (index >= 0) return Guid.Empty; // Ambiguous repeated track without a playlist ID.
            index = i;
        }
        if (index < 0 || (index == queue.Length - 1 && repeat != RepeatMode.RepeatAll)) return Guid.Empty;
        var next = queue[(index + 1) % queue.Length]?.Id ?? Guid.Empty;
        return next == current ? Guid.Empty : next;
    }
}
