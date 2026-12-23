.PHONY: build package clean

build:
	dotnet build -c Release

package: build
	mkdir -p ../artifacts
	zip -j ../artifacts/JellyFiesta.zip bin/Release/net10.0/JellyFiesta.dll bin/Release/net10.0/TagLibSharp.dll meta.json

clean:
	rm -rf bin obj ../artifacts
