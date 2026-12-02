# Privacy Policy — X Media Grab

Last updated: 2026-12-02

X Media Grab is a browser extension that saves images from posts you like on
X.com. This policy explains what it does with your data. The short version: it
keeps everything on your computer and sends nothing anywhere.

## What the extension collects

Nothing is sent to the developer or to any third party.

The extension stores the following in your browser's local extension storage:

- The list of images waiting to be downloaded, and the ids of images already
  downloaded (so the same image is never fetched twice)
- Your download folder setting
- Whether the extension is switched on
- The last error message, if a download failed

This data never leaves your browser. It is not transmitted, not backed up to a
server, and not shared.

## Network requests

The extension makes exactly one kind of outbound request: fetching an image file
from `pbs.twimg.com` that you asked for by liking a post. These are the same
image files your browser already loads when viewing X.com.

There is no analytics, no telemetry, no crash reporting, no advertising, and no
account system.

## Permissions and why they are needed

| Permission | Why |
|---|---|
| `downloads` | Save the image files you asked for. |
| `storage` | Remember the queue and your settings between browser restarts. |
| `alarms` | Space out downloads while the browser is idle. |
| `notifications` | Tell you when downloads have paused after repeated failures. |

The extension requests no `host_permissions`. Its content script runs only on
`x.com` and `twitter.com`, and its only job there is to notice when you click a
like button and read the image URLs from that post.

## Data retention and deletion

All data lives in your browser's extension storage.

To delete it: remove the extension from `chrome://extensions`. Chrome deletes the
extension's storage when it is uninstalled. Downloaded image files remain in your
downloads folder — delete them yourself if you want them gone.

## Third parties

None. The extension has no server component, no external API calls other than
image downloads, and no dependencies that report data.

## Children

The extension is not directed at children and collects no personal information
from anyone.

## Changes

Any change to this policy will be committed to this repository, where the full
history is public.

## Contact

Open an issue at https://github.com/w0odst0ck/BriefNexus/issues