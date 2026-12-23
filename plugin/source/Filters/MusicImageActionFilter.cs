using System;
using System.Threading.Tasks;
using JellyMusicDiscovery.Services;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.Filters;
using Microsoft.Extensions.Logging;
using SkiaSharp;

namespace JellyMusicDiscovery.Filters;

/// <summary>
/// Mark discovery albums on the cover itself so native clients see the same badge.
/// </summary>
public class MusicImageActionFilter : IAsyncActionFilter
{
    private readonly DiscoveryItemCache _cache;
    private readonly DiscoveryPlaylistFeed _discoveryFeed;
    private readonly ILogger<MusicImageActionFilter> _log;

    public MusicImageActionFilter(
        DiscoveryItemCache cache,
        DiscoveryPlaylistFeed discoveryFeed,
        ILogger<MusicImageActionFilter> log)
    {
        _cache = cache;
        _discoveryFeed = discoveryFeed;
        _log = log;
    }

    private static readonly HttpClient Covers = new(new HttpClientHandler { AllowAutoRedirect = false })
    {
        Timeout = TimeSpan.FromSeconds(5),
        MaxResponseContentBufferSize = 4 * 1024 * 1024
    };

    private static async Task<IActionResult> OnlineCoverAsync(HttpContext http, Uri url)
    {
        try
        {
            var bytes = await Covers.GetByteArrayAsync(url, http.RequestAborted);
            var info = SKBitmap.DecodeBounds(bytes);
            if (info.Width is > 0 and <= 2000 && info.Height is > 0 and <= 2000)
            {
                using var cover = SKBitmap.Decode(bytes);
                if (cover is not null)
                {
                    using var canvas = new SKCanvas(cover);
                    canvas.Scale(Math.Min(info.Width, info.Height) / 100f);
                    using var paint = new SKPaint { IsAntialias = true, Color = new SKColor(10, 15, 25, 215) };
                    canvas.DrawCircle(12, 12, 9, paint);
                    paint.Color = SKColors.White;
                    canvas.DrawCircle(8.7f, 13, 2.7f, paint);
                    canvas.DrawCircle(12, 11.5f, 3.8f, paint);
                    canvas.DrawCircle(15.7f, 13.4f, 2.3f, paint);
                    canvas.DrawRect(8.7f, 12.5f, 7, 3.2f, paint);
                    using var jpeg = cover.Encode(SKEncodedImageFormat.Jpeg, 90);
                    http.Response.Headers.CacheControl = "private, max-age=86400";
                    return new FileContentResult(jpeg.ToArray(), "image/jpeg");
                }
            }
        }
        catch (HttpRequestException) { }
        catch (TaskCanceledException) when (!http.RequestAborted.IsCancellationRequested) { }
        return new RedirectResult(url.AbsoluteUri);
    }

    private static async Task SetOnlineCoverAsync(ActionExecutingContext ctx, Uri url) =>
        ctx.Result = await OnlineCoverAsync(ctx.HttpContext, url);

    public Task OnActionExecutionAsync(ActionExecutingContext ctx, ActionExecutionDelegate next)
    {
        try
        {
            // Bail fast unless this looks like a /Items/{id}/Images/... route.
            var route = ctx.RouteData.Values;
            var controller = route.TryGetValue("controller", out var c) ? c?.ToString() : null;
            if (!string.Equals(controller, "Image", StringComparison.OrdinalIgnoreCase)
                && !string.Equals(controller, "Images", StringComparison.OrdinalIgnoreCase))
                return next();

            // Pull the item id out of any of the usual route slots.
            string? idStr = null;
            foreach (var key in new[] { "itemId", "ItemId", "id", "Id" })
                if (route.TryGetValue(key, out var v) && v is not null) { idStr = v.ToString(); break; }
            if (idStr is null && ctx.HttpContext.Request.RouteValues.TryGetValue("itemId", out var rv))
                idStr = rv?.ToString();

            if (idStr is null || !Guid.TryParse(idStr, out var itemId)) return next();

            // Discovery playlist? Different storage from the item cache —
            // its image URL lives in the playlist DTO.
            var dp = _discoveryFeed.Get(itemId);
            if (dp is not null && !string.IsNullOrEmpty(dp.ImageUrl))
            {
                ctx.Result = new RedirectResult(dp.ImageUrl);
                return Task.CompletedTask;
            }

            if (!_cache.TryGet(itemId, out var entry) || entry?.PrimaryImageUrl is null)
                return next();

            if (entry.Kind == "album" && Uri.TryCreate(entry.PrimaryImageUrl, UriKind.Absolute, out var cover)
                && cover.Scheme == Uri.UriSchemeHttps && cover.IsDefaultPort
                && cover.Host.EndsWith(".dzcdn.net", StringComparison.OrdinalIgnoreCase))
                return SetOnlineCoverAsync(ctx, cover);

            // Short-circuit with a 302 to the Deezer image. Saves the bandwidth
            // hop through Jellyfin and lets the browser cache directly.
            ctx.Result = new RedirectResult(entry.PrimaryImageUrl);
            return Task.CompletedTask;
        }
        catch (Exception ex)
        {
            _log.LogDebug(ex, "Image filter passthrough on error.");
            return next();
        }
    }
}
