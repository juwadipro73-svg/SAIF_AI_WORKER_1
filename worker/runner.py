"""GitHub Actions runner for SAIF AI jobs stored in Firebase."""
import glob
import json
import os
import pathlib
import queue
import shutil
import subprocess
import sys
import threading
import time
import zipfile

import requests

from error_utils import LOG_PATH, register_secret, sanitize

MAX_BYTES = 209_715_200
MAX_DURATION = 240
WORK = pathlib.Path("work")
DB_URL = os.environ["FIREBASE_DB_URL"].strip().rstrip("/")
DB_SECRET = os.environ["FIREBASE_DB_SECRET"].strip()
USER_ID = os.environ["USER_ID"].strip()
JOB_ID = os.environ["JOB_ID"].strip()
FALLBACK_TYPE = os.environ["TASK_TYPE"].strip()
FALLBACK_SOURCE = os.environ.get("SOURCE_URL", "").strip()
FALLBACK_OUTPUT = os.environ.get("OUTPUT_NAME", "").strip()
downloaded_bytes = 0


def fb_url(path):
    encoded = "/".join(requests.utils.quote(part, safe="") for part in path.split("/"))
    return f"{DB_URL}/{encoded}.json?auth={requests.utils.quote(DB_SECRET, safe='')}"


def fb_patch(path, payload):
    response = requests.patch(fb_url(path), json=payload, timeout=20)
    response.raise_for_status()


def fb_delete(path):
    response = requests.delete(fb_url(path), timeout=20)
    response.raise_for_status()


def read_job_payload():
    response = requests.get(fb_url(f"jobs/{USER_ID}/{JOB_ID}"), timeout=20)
    response.raise_for_status()
    job = response.json() or {}
    return job.get("payload") or {}


def drive_token():
    response = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ["GDRIVE_CLIENT_ID"].strip(),
        "client_secret": os.environ["GDRIVE_CLIENT_SECRET"].strip(),
        "refresh_token": os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
        "grant_type": "refresh_token",
    }, timeout=20)
    response.raise_for_status()
    access_token = response.json()["access_token"]
    register_secret(access_token)
    return access_token


def download(url, destination, headers=None):
    global downloaded_bytes
    destination = pathlib.Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, headers=headers, stream=True, timeout=(20, 90)) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                if not chunk:
                    continue
                downloaded_bytes += len(chunk)
                if downloaded_bytes > MAX_BYTES:
                    raise ValueError("Total downloaded assets exceed 200 MB cloud limit.")
                output.write(chunk)
    return destination


def download_drive(file_id, destination, headers):
    if not isinstance(file_id, str) or not file_id.strip():
        raise ValueError("A Google Drive file ID is missing.")
    return download(
        f"https://www.googleapis.com/drive/v3/files/{requests.utils.quote(file_id, safe='')}?alt=media",
        destination,
        headers=headers,
    )


def safe_extract(zip_path, destination):
    destination = pathlib.Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        for entry in archive.infolist():
            target = (destination / entry.filename).resolve()
            if target != destination and destination not in target.parents:
                raise ValueError("Archive contains an unsafe path.")
        archive.extractall(destination)


def run(command, **kwargs):
    """Stream command output to the workflow log without exposing raw secrets."""
    timeout = kwargs.pop("timeout", None)
    cwd = kwargs.pop("cwd", None)
    env = kwargs.pop("env", None)
    if kwargs:
        raise TypeError(f"Unsupported subprocess options: {', '.join(kwargs)}")
    process = subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, bufsize=1,
    )
    lines = queue.Queue()

    def read_output():
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    captured = []
    captured_size = 0
    deadline = time.monotonic() + timeout if timeout is not None else None
    ended = False
    while not ended:
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            process.kill()
            process.wait()
            reader.join(timeout=1)
            raise RuntimeError(f"Command timed out after {timeout} seconds.")
        if line is None:
            ended = True
            continue
        clean_line = sanitize(line)
        if captured_size < 10000:
            kept = clean_line[:10000 - captured_size]
            captured.append(kept)
            captured_size += len(kept)
        print(clean_line, end="", flush=True)
    return_code = process.wait()
    output = "".join(captured)
    if return_code:
        raise subprocess.CalledProcessError(return_code, "build/render command", output=output)
    return subprocess.CompletedProcess(command, return_code, stdout=output)


def check_duration(path, claimed=None):
    result = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]).stdout.strip()
    duration = float(result or 0)
    if duration > MAX_DURATION:
        raise ValueError("Video duration exceeds the 4 minute cloud limit (240 seconds).")
    if claimed and duration > float(claimed) + 2:
        raise ValueError("Rendered video duration is longer than the requested duration.")
    return duration


def compile_apk(payload, task_type, source_url, token):
    zip_path = WORK / "source.zip"
    if task_type == "apk_compile":
        download_drive(payload.get("sourceZipFileId"), zip_path, token)
        build_type = str(payload.get("buildType", "debug")).lower()
    else:
        download(source_url, zip_path)
        build_type = "debug"
    safe_extract(zip_path, WORK / "project")
    wrappers = glob.glob(str(WORK / "project" / "**" / "gradlew"), recursive=True)
    if not wrappers:
        raise ValueError("Project mein gradlew nahi mila.")
    project_dir = pathlib.Path(wrappers[0]).parent
    run(["chmod", "+x", "gradlew"], cwd=project_dir)
    gradle_task = "assembleRelease" if build_type == "release" else "assembleDebug"
    run(["./gradlew", gradle_task, "--no-daemon", "--stacktrace"], cwd=project_dir, timeout=900)
    apks = glob.glob(str(project_dir / "**" / "outputs" / "apk" / "**" / "*.apk"), recursive=True)
    if not apks:
        raise ValueError("APK compile hua par output file nahi mili.")
    return pathlib.Path(apks[0])


def compile_single_video(source_url, token, output_path):
    input_path = WORK / "input-media"
    download(source_url, input_path)
    check_duration(input_path)
    run([
        "ffmpeg", "-y", "-i", str(input_path), "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(output_path),
    ])
    return output_path


def compile_video_assets(payload, token, output_path):
    assets = sorted(payload["assets"], key=lambda item: int(item.get("order", 0)))
    video_assets = [asset for asset in assets if str(asset.get("type", "video")).lower() not in ("audio", "music")]
    audio_assets = [asset for asset in assets if str(asset.get("type", "")).lower() in ("audio", "music")]
    if not video_assets:
        raise ValueError("video_compile needs at least one video asset.")
    normalized = []
    for index, asset in enumerate(video_assets):
        source = download_drive(asset["fileId"], WORK / f"clip-{index}-source", token)
        trim_start = max(0.0, float(asset.get("trimStart", 0) or 0))
        trim_end = asset.get("trimEnd")
        if trim_end is not None and float(trim_end) <= trim_start:
            raise ValueError(f"assets[{index}].trimEnd must be after trimStart.")
        clip_path = WORK / f"clip-{index}.mp4"
        command = ["ffmpeg", "-y", "-ss", str(trim_start), "-i", str(source)]
        if trim_end is not None:
            command += ["-t", str(float(trim_end) - trim_start)]
        command += ["-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,fps=30,format=yuv420p",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(clip_path)]
        run(command)
        normalized.append(clip_path)

    list_path = WORK / "concat.txt"
    list_path.write_text("".join(f"file '{path.resolve()}'\n" for path in normalized))
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path), "-c", "copy", str(joined)])

    audio_id = payload.get("options", {}).get("audioFileId") if isinstance(payload.get("options"), dict) else None
    audio_id = audio_id or (audio_assets[0].get("fileId") if audio_assets else None)
    if audio_id:
        audio_path = download_drive(audio_id, WORK / "mix-audio", token)
        audio_probe = run([
            "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index",
            "-of", "csv=p=0", str(joined),
        ]).stdout.strip()
        command = ["ffmpeg", "-y", "-i", str(joined), "-i", str(audio_path)]
        if audio_probe:
            command += ["-filter_complex", "[0:a][1:a]amix=inputs=2:duration=first:dropout_transition=2[a]",
                        "-map", "0:v:0", "-map", "[a]"]
        else:
            command += ["-map", "0:v:0", "-map", "1:a:0"]
        command += ["-c:v", "copy", "-c:a", "aac", "-shortest", str(output_path)]
        run(command)
    else:
        shutil.copyfile(joined, output_path)
    check_duration(output_path, payload.get("durationSec"))
    return output_path


def render_motion_graphics(payload, token, output_path):
    bundle = payload.get("bundleFileId")
    if bundle:
        bundle_path = download_drive(bundle, WORK / "bundle.zip", token)
        safe_extract(bundle_path, WORK / "motion")
        candidates = list((WORK / "motion").rglob("index.html"))
        if not candidates:
            candidates = list((WORK / "motion").rglob("*.html"))
        if not candidates:
            raise ValueError("Motion graphics bundle must contain an HTML entry file.")
        html_path = candidates[0]
    else:
        code = payload.get("code", "")
        html = code if "<html" in code.lower() else f"<!doctype html><html><head><meta charset='utf-8'></head><body><script>{code}</script></body></html>"
        html_path = WORK / "motion" / "index.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")

    fps = max(1, min(60, int(payload.get("fps", 30))))
    width, height = [int(value) for value in str(payload.get("resolution", "1280x720")).lower().split("x", 1)]
    if width < 320 or height < 240 or width > 3840 or height > 2160:
        raise ValueError("Motion graphics resolution must be between 320x240 and 3840x2160.")
    duration = float(payload["durationSec"])
    if duration <= 0 or duration > MAX_DURATION:
        raise ValueError("Motion graphics duration must be between 0 and 240 seconds.")
    frames = WORK / "frames"
    frames.mkdir(exist_ok=True)
    capture_script = WORK / "capture-motion.cjs"
    capture_script.write_text("""const { chromium } = require('playwright');
(async () => {
 const browser = await chromium.launch({headless:true,args:['--no-sandbox']});
 const page = await browser.newPage({viewport:{width:Number(process.env.WIDTH),height:Number(process.env.HEIGHT)}});
 await page.goto('file://' + process.env.HTML_FILE, {waitUntil:'load'});
 const fps=Number(process.env.FPS), frames=Number(process.env.FRAME_COUNT);
 for(let i=0;i<frames;i++){
   await page.evaluate(t=>{window.__SAIF_TIME=t;window.dispatchEvent(new CustomEvent('saif:frame',{detail:{time:t}}));},i/fps);
   await page.screenshot({path:process.env.FRAMES_DIR+'/'+String(i).padStart(6,'0')+'.png'});
 }
 await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
""", encoding="utf-8")
    frame_count = max(1, int(duration * fps))
    env = os.environ.copy()
    env.update({"WIDTH": str(width), "HEIGHT": str(height), "FPS": str(fps), "FRAME_COUNT": str(frame_count),
                "HTML_FILE": str(html_path.resolve()), "FRAMES_DIR": str(frames.resolve())})
    run(["node", str(capture_script)], env=env, timeout=720)
    command = ["ffmpeg", "-y", "-framerate", str(fps), "-i", str(frames / "%06d.png")]
    audio_id = payload.get("audioFileId")
    if audio_id:
        audio_path = download_drive(audio_id, WORK / "motion-audio", token)
        command += ["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-shortest"]
    command += ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", str(output_path)]
    run(command)
    check_duration(output_path, duration)
    return output_path


def main():
    global downloaded_bytes
    task = read_job_payload()
    task_type = str(task.get("task_type") or FALLBACK_TYPE).lower()
    source_url = str(task.get("source_url") or FALLBACK_SOURCE)
    output_name = str(task.get("outputName") or task.get("output_name") or FALLBACK_OUTPUT or f"{JOB_ID}.out")
    if pathlib.Path(output_name).name != output_name:
        raise ValueError("outputName must be a filename, not a path.")
    token = {"Authorization": f"Bearer {drive_token()}"}
    WORK.mkdir(exist_ok=True)
    output_path = WORK / output_name
    fb_patch(f"jobs/{USER_ID}/{JOB_ID}", {"status": "processing", "task_type": task_type, "started_at": int(time.time())})

    if task_type == "test":
        output_path.write_text(f"SAIF AI Main Worker Test OK for job {JOB_ID}")
        result = output_path
    elif task_type in ("apk", "apk_compile"):
        result = compile_apk(task, task_type, source_url, token)
        if not output_name.lower().endswith(".apk"):
            output_name = f"saif_ai_{JOB_ID}.apk"
            output_path = WORK / output_name
    elif task_type == "video":
        result = compile_single_video(source_url, token, output_path)
    elif task_type == "video_compile":
        result = compile_video_assets(task, token, output_path)
    elif task_type == "motion_graphics_render":
        result = render_motion_graphics(task, token, output_path)
    else:
        raise ValueError(f"Unknown task_type: {task_type}")

    if downloaded_bytes > MAX_BYTES:
        raise ValueError("Total downloaded assets exceed 200 MB cloud limit.")
    if result.stat().st_size > MAX_BYTES:
        raise ValueError("Output file exceeds the 200 MB cloud limit.")
    output_name = output_path.name if result != output_path else output_name
    metadata = {"name": output_name, "parents": [os.environ["GDRIVE_FOLDER_ID"].strip()]}
    with result.open("rb") as source_file:
        response = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true",
            headers=token,
            files={"data": ("metadata", json.dumps(metadata), "application/json; charset=UTF-8"), "file": source_file},
            timeout=180,
        )
    response.raise_for_status()
    file_id = response.json()["id"]
    requests.post(
        f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions?supportsAllDrives=true",
        headers=token, json={"role": "reader", "type": "anyone"}, timeout=20,
    ).raise_for_status()
    fb_patch(f"jobs/{USER_ID}/{JOB_ID}", {
        "status": "completed",
        "download_url": f"https://drive.google.com/uc?export=download&id={file_id}",
        "file_name": output_name,
        "completed_at": int(time.time()),
    })


try:
    pathlib.Path(LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(LOG_PATH).write_text("", encoding="utf-8")
    main()
except Exception as error:
    # The workflow-level tee captures this line; the dedicated failure handler
    # builds the sanitized, bounded RTDB error contract from the same log.
    print("JOB FAILED:", sanitize(error), flush=True)
    sys.exit(1)
