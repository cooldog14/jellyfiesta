using System;
using System.Collections.Generic;
using System.IO;
using JellyMusicDiscovery.Configuration;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;

namespace JellyMusicDiscovery;

public class Plugin : BasePlugin<PluginConfiguration>, IHasWebPages
{
    public Plugin(IApplicationPaths appPaths, IXmlSerializer xmlSerializer)
        : base(appPaths, xmlSerializer)
    {
        DataPath = Path.Combine(appPaths.DataPath, "jellyfiesta");
        Directory.CreateDirectory(DataPath);
        Instance = this;
    }

    public static Plugin? Instance { get; private set; }

    /// <summary>Persistent plugin state; kept out of /config/plugins so Jellyfin's plugin scanner never touches it.</summary>
    public string DataPath { get; }

    /// <summary>Captured at plugin registration so filters can stamp BaseItemDto.ServerId on synthetic items.</summary>
    public static string? ServerSystemId { get; set; }

    public override string Name => "JellyFiesta";

    public override Guid Id => Guid.Parse("56d74858-664e-4411-a27c-4ed1f6463542");

    public override string Description =>
        "Discover music, acquire authorized audio locally and fall back to YouTube Music.";

    public IEnumerable<PluginPageInfo> GetPages()
    {
        var prefix = GetType().Namespace;
        yield return new PluginPageInfo
        {
            Name = "MusicDiscoveryConfig",
            EnableInMainMenu = true,
            DisplayName = Name,
            EmbeddedResourcePath = $"{prefix}.Configuration.configPage.html",
        };
    }
}
