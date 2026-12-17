# Worker video rendering

`motion_graphics_render` accepts inline HTML/JavaScript or a Drive `bundleFileId`
containing a ZIP or a standalone UTF-8 HTML file. It captures JPEG frames and
streams them into FFmpeg. The default is 30 fps, or 24 fps when `durationSec` is
more than 30 seconds; set `fps` explicitly to override it. Scenes can use the
`saif:frame` event and `window.__SAIF_TIME` for frame-based animation. Capture
speed depends on the scene, resolution, runner and browser; no fixed speedup is
guaranteed.

For longer timelines made of existing media, use `task_type: "video_compile"`
rather than rendering the entire timeline in Chromium. Supply `assets` ordered
by `order`, each with `fileId`, `filename` and `type` (`video`, `image`, or
`audio`/`music`). Images default to five seconds; set an image's `durationSec`
or `trimStart`/`trimEnd` to change this. Video trims use `trimStart` and
`trimEnd` in seconds. Supply the overall `durationSec` and `totalSizeBytes` as
usual. Clips are normalized and stitched with FFmpeg, including silent audio
for media without an audio stream; the first audio asset or `options.audioFileId`
is mixed over the assembled clips. Use `motion_graphics_render` separately to
make a motion-graphics plate, then include that MP4 as a video asset.
