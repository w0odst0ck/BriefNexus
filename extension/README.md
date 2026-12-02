# X Media Grab

Save the images from posts you like on X.com — automatically, quietly, one at a time.

Like posts as you normally would. The images come to you.

---

## Install

### From a release (recommended)

1. Download `x-media-grab-vX.Y.Z.zip` from the [releases page](https://github.com/w0odst0ck/BriefNexus/releases).
2. Unzip it somewhere permanent — the browser reads the folder on every start, so do not delete it.
3. Open `chrome://extensions` in Chrome.
4. Turn on **Developer mode** (top right).
5. Click **Load unpacked** and select the unzipped folder.

The extension icon appears in your toolbar. Pin it to keep it visible.

> Chrome 137 and later no longer load extensions from the command line. Loading
> unpacked is the only way to install an extension that is not in the Chrome Web
> Store.

### From source

```bash
cd extension
npm install
npm run build      # output in extension/.output/chrome-mv3
npm run zip        # packaged zip next to the output folder
```

Then load `extension/.output/chrome-mv3` the same way as above.

---

## Use it

1. Click the icon and switch it **On**.
2. Browse X.com and **like** posts that contain images.
3. Images land in `Downloads/x-media/`.

Downloads are spaced out — roughly one every 4–16 seconds, and one per minute at
most. This keeps the load low and stays out of the way.

**Unlike** a post and its images leave the queue before they download.

---

## The popup

| | |
|---|---|
| **On / Off** | Whether likes are captured at all. Default is Off. |
| **Queued** | Images waiting to be downloaded. |
| **Saved** | Images already downloaded. Same image is never fetched twice. |
| **Failed** | Images that failed three times. Hidden until something fails. |
| **Clear** | Empties the queue. Already saved images are untouched and will not be downloaded again. |
| **Download next now** | Skip the wait and fetch one image immediately. |
| **Settings** | Opens the settings page. |

---

## Settings

**Download location** — a folder relative to your browser's default download
directory. Defaults to `x-media/`. Absolute paths, drive letters, `..` and
characters like `:` `*` `?` are rejected.

Changing the folder applies to the next image; nothing already downloaded moves.

---

## What it downloads

Only images served from `pbs.twimg.com/media/`, always at original resolution.

Not downloaded:

- Avatars and banners
- Emoji
- Video and GIF thumbnails
- Images you have already saved

---

## When it fails

A download that fails is retried after 30 seconds, then 2 minutes, then 10
minutes. If all three fail, the image is marked **Failed** and skipped — the
queue keeps moving.

After three failed images in a row the extension pauses and puts a red `!` badge
on its icon. Open the popup to see the reason, then press **Resume**.

A failed image is forgotten after a week, so liking that post again will try it
once more.

If the browser is closed and reopened, the queue picks up where it left off.
Nothing needs to be re-liked.

---

## Permissions

| Permission | Why |
|---|---|
| `downloads` | Save the images. |
| `storage` | Remember the queue and settings across browser restarts. |
| `alarms` | Schedule downloads while the browser is idle. |
| `notifications` | Tell you when downloads have paused. |

The extension runs only on `x.com` and `twitter.com`. It does not read pages
anywhere else, and nothing is sent off your machine. There is no account, no
analytics and no network call other than fetching the images you asked for.

---

## Requirements

Chrome, Edge, or any Chromium browser with Manifest V3 support. X.com must be
open in a tab for likes to be captured.

---

## Known limitation

X.com changes its page structure from time to time. When that happens, liking a
post stops adding anything to the queue — the extension is not broken, the
detection rule needs updating. The queue count in the popup is the quickest way
to notice.

---

## Licence

MIT, same as the rest of this repository.