// Screenshots are streamed to FFmpeg with backpressure; no frame files are created.
const { chromium } = require('playwright');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { pathToFileURL } = require('node:url');

async function main() {
  const fps = Number(process.env.FPS);
  const frameCount = Number(process.env.FRAME_COUNT);
  const args = ['-hide_banner', '-loglevel', 'error', '-y', '-f', 'image2pipe',
    '-vcodec', 'mjpeg', '-framerate', String(fps), '-i', 'pipe:0'];
  if (process.env.AUDIO_FILE) {
    args.push('-i', process.env.AUDIO_FILE, '-map', '0:v:0', '-map', '1:a:0', '-af', 'apad', '-c:a', 'aac', '-shortest', '-t', String(frameCount / fps));
  }
  args.push('-vf', 'scale=in_range=full:out_range=tv,pad=ceil(iw/2)*2:ceil(ih/2)*2', '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
    '-color_range', 'tv', '-movflags', '+faststart', process.env.OUTPUT_FILE);
  const encoder = spawn(process.env.FFMPEG || 'ffmpeg', args, { stdio: ['pipe', 'ignore', 'inherit'] });
  // Attach handlers immediately: FFmpeg can fail before Chromium starts.
  let encoderError;
  const finished = new Promise((resolve) => {
    encoder.on('error', error => { encoderError = error; resolve(); });
    encoder.on('close', (code, signal) => {
      if (code !== 0) encoderError = new Error(`FFmpeg failed (exit ${code}, signal ${signal}).`);
      resolve();
    });
  });
  encoder.stdin.on('error', error => { encoderError = encoderError || error; });
  let browser;
  try {
    browser = await chromium.launch({headless: true, args: ['--no-sandbox'],
      ...(process.env.SAIF_CHROMIUM_EXECUTABLE ? {executablePath: process.env.SAIF_CHROMIUM_EXECUTABLE} : {})});
    const page = await browser.newPage({viewport: {width: Number(process.env.WIDTH), height: Number(process.env.HEIGHT)}});
    await page.goto(pathToFileURL(process.env.HTML_FILE).href, {waitUntil: 'load'});
    for (let i = 0; i < frameCount; i++) {
      if (encoderError || encoder.exitCode !== null || encoder.signalCode !== null) throw encoderError || new Error('FFmpeg exited early.');
      await page.evaluate(t => {window.__SAIF_TIME = t; window.dispatchEvent(new CustomEvent('saif:frame', {detail: {time: t}}));}, i / fps);
      const frame = await page.screenshot({type: 'jpeg', quality: 85});
      if (!encoder.stdin.write(frame)) await once(encoder.stdin, 'drain');
    }
    encoder.stdin.end();
    await finished;
    if (encoderError) throw encoderError;
  } finally {
    if (browser) await browser.close();
    if (encoder.exitCode === null && encoder.signalCode === null) {
      encoder.kill('SIGKILL');
      await finished;
    }
  }
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });
