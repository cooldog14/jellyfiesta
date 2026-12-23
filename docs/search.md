# Search behavior

Search keeps owned music first.

When local matches exist, JellyFiesta waits up to 200 ms for optional catalog results.

A slower response can appear on the next search.

Without local matches, discovery gets up to 1.5 seconds.

## Artist enrichment

Artist album and video enrichment uses short deadlines:

- 250 ms when the page already has results.
- 1.5 seconds for albums without local results.
- 2.5 seconds for videos without local results.

## Shared lookups

Concurrent requests share public catalog lookups.

User library results are never shared between requests.

## Verify

Compare cold and repeated `/Search/Hints` requests.

Check that owned hits precede remote tracks.

A slow provider must not block a search page.
