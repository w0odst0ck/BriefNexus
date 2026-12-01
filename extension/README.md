# X Media Grab

Save the images from posts you like on X.com — automatically, quietly, one at a time.

Like posts as you normally would. The images come to you.

---

## Install

Chrome 137 and later no longer load extensions from the command line, so install it yourself once:

1. Download or clone this repository.
2. Open `chrome://extensions` in Chrome.
3. Turn on **Developer mode** (top right).
4. Click **Load unpacked** and select the `extension` folder.

The extension icon appears in your toolbar. Pin it to keep it visible.

---

## Use it

1. Click the icon and switch it **On**.
2. Browse X.com and **like** posts that contain images.
3. Images land in `Downloads/x-media/`.

Downloads are spaced out — roughly one every 4–16 seconds, and one per minute at most. This keeps the load low and stays out of the way.

**Unlike** a post and its images leave the queue before they download.

---

## The popup

| | |
|---|---|
| **On / Off** | Whether likes are captured at all. Default is Off. |
| **Queued** | Images waiting to be downloaded. |
| **Saved** | Images already downloaded. Same image is never fetched twice. |
| **Download next now** | Skip the wait and fetch one image immediately. |

---

## What it downloads

Only images served from `pbs.twimg.com/media/`, always at original resolution.

Not downloaded:

- Avatars and banners
- Emoji
- Video and GIF thumbnails
- Images you have already saved

---

## When it pauses

After 3 failed downloads in a row, the extension stops and puts a red `!` badge on its icon. Open the popup to see the reason, then press **Resume**.

Clicking **Resume** puts the queue back to work. The image that kept failing is skipped.

If the browser is closed and reopened, the queue picks up where it left off. Nothing needs to be re-liked.

---

## Permissions

| Permission | Why |
|---|---|
| `downloads` | Save the images. |
| `storage` | Remember the queue across browser restarts. |
| `alarms` | Schedule downloads while the browser is idle. |
| `notifications` | Tell you when downloads have paused. |

The extension runs only on `x.com` and `twitter.com`. It does not read pages anywhere else, and nothing is sent off your machine.

---

## Requirements

Chrome, Edge, or any Chromium browser with Manifest V3 support. X.com must be open in a tab for likes to be captured.