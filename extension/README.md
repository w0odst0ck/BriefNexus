# X Media Grab

A browser extension that saves images from X.com posts you like — quietly, in the background, one at a time.

## What it does

Turn it on, then like posts as you normally would. Images from those posts are queued and downloaded gradually to `Downloads/x-media/`.

Unlike posts remove their images from the queue.

## Usage

1. Install the extension.
2. Click the icon and switch it **On**.
3. Browse X.com and like posts that contain images.
4. Images arrive in `Downloads/x-media/` at roughly one per minute, with random delays.

## Popup

- **On / Off** — whether likes are captured.
- **Queued** — images waiting to download.
- **Saved** — images already downloaded. These are never downloaded again.
- **Download next now** — skip the wait and fetch one image immediately.

## When it stops

After 3 consecutive failed downloads the extension pauses and shows a red `!` badge. Open the popup and press **Resume** to continue.

## What it skips

Only images hosted on `pbs.twimg.com/media/` are downloaded. Avatars, emoji, and video thumbnails are ignored.

## Permissions

- `downloads` — save files.
- `storage` — keep the queue between browser restarts.
- `alarms` — schedule downloads while the browser is idle.

No access to any site other than X.com, and no data leaves your machine.

## Development

```bash
npm install
npm run dev      # Chrome with hot reload
npm run build    # production build in .output/
npm test         # unit tests for the queue core
```
