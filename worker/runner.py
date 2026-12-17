"""GitHub Actions runner for SAIF AI jobs stored in Firebase."""
import json
import math
import os
import pathlib
import signal
import queue
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from html.parser import HTMLParser

import requests

from error_utils import LOG_PATH, register_secret, sanitize
import drive_cleanup
from unlock_job import _delete_temporary_source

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
    if not zipfile.is_zipfile(zip_path):
        raise ValueError("Input archive is not a valid ZIP file.")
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
    check = kwargs.pop("check", True)
    if kwargs:
        raise TypeError(f"Unsupported subprocess options: {', '.join(kwargs)}")
    process = subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", bufsize=1, start_new_session=True,
    )
    lines = queue.Queue()

    def read_output():
        try:
            for line in process.stdout:
                lines.put(line)
        finally:
            lines.put(None)

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    captured = []
    captured_size = 0
    deadline = time.monotonic() + timeout if timeout is not None else None

    def kill_process_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def raise_timeout():
        kill_process_group()
        process.wait()
        reader.join(timeout=1)
        process.stdout.close()
        raise RuntimeError(f"Command timed out after {timeout} seconds.")

    ended = False
    while not ended:
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise_timeout()
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            raise_timeout()
        if line is None:
            ended = True
            continue
        clean_line = sanitize(line)
        if captured_size < 10000:
            kept = clean_line[:10000 - captured_size]
            captured.append(kept)
            captured_size += len(kept)
        print(clean_line, end="", flush=True)
    try:
        remaining = None if deadline is None else max(0, deadline - time.monotonic())
        return_code = process.wait(timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        kill_process_group()
        process.wait()
        reader.join(timeout=1)
        process.stdout.close()
        raise RuntimeError(f"Command timed out after {timeout} seconds.") from exc
    reader.join(timeout=1)
    process.stdout.close()
    output = "".join(captured)
    if return_code and check:
        raise subprocess.CalledProcessError(return_code, "build/render command", output=output)
    return subprocess.CompletedProcess(command, return_code, stdout=output)


def check_duration(path, claimed=None):
    result = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ]).stdout.strip()
    duration = float(result or 0)
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Video has an invalid or empty duration.")
    if duration > MAX_DURATION:
        raise ValueError("Video duration exceeds the 4 minute cloud limit (240 seconds).")
    if claimed and duration > float(claimed) + 2:
        raise ValueError("Rendered video duration is longer than the requested duration.")
    return duration


def validate_final_video(path):
    """Reject broken or unsupported output before upload and completion."""
    path = pathlib.Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("Rendered video is empty or missing.")
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration,format_name:stream=codec_type,codec_name,pix_fmt",
         "-of", "json", str(path)], capture_output=True, text=True, timeout=60,
    )
    if probe.returncode:
        raise ValueError("ffprobe could not read the rendered video.")
    try:
        info = json.loads(probe.stdout)
        duration = float(info["format"]["duration"])
        streams = info["streams"]
        videos = [stream for stream in streams if stream.get("codec_type") == "video"]
        audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
        if (not math.isfinite(duration) or duration <= 0 or duration > MAX_DURATION
                or "mp4" not in info["format"]["format_name"].split(",")
                or not videos or videos[0].get("codec_name") != "h264"
                or videos[0].get("pix_fmt") != "yuv420p"
                or any(stream.get("codec_name") != "aac" for stream in audio)):
            raise ValueError("Rendered video has invalid duration, container or codecs.")
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("ffprobe returned incomplete video metadata.") from exc
    # Metadata alone can be intact even when frames are damaged.
    run(["ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-"], timeout=240)


def _project_roots(extracted):
    extracted = pathlib.Path(extracted)
    roots = [extracted]
    roots.extend(sorted((path for path in extracted.iterdir() if path.is_dir()), key=lambda path: path.name.lower()))
    return roots


def _has_any(path, candidates):
    return any((path / candidate).is_file() for candidate in candidates)


def _android_source_layout(path):
    layouts = (
        ("src/main/AndroidManifest.xml", ("src/main/java", "src/main/kotlin", "src/main/res")),
        ("app/src/main/AndroidManifest.xml", ("app/src/main/java", "app/src/main/kotlin", "app/src/main/res")),
        ("AndroidManifest.xml", ("java", "kotlin", "res", "src/main/java", "src/main/kotlin", "src/main/res")),
    )
    for manifest, directories in layouts:
        if (path / manifest).is_file() and any((path / directory).is_dir() for directory in directories):
            return manifest, directories
    return None


def _is_native_android(path):
    gradle_files = (
        "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
        "app/build.gradle", "app/build.gradle.kts",
    )
    if _has_any(path, gradle_files) or (path / "gradlew").is_file():
        return True
    return _android_source_layout(path) is not None


def _find_html_root(path):
    for candidate in _project_roots(path):
        if (candidate / "index.html").is_file():
            return candidate
    return None


def _top_level_listing(path):
    entries = sorted((item.name + ("/" if item.is_dir() else "") for item in pathlib.Path(path).iterdir()), key=str.lower)
    return ", ".join(entries[:60]) or "(empty archive)"


def _copy_android_sources(source_root, destination):
    """Copy the conventional source/resource layout into generated Gradle files."""
    manifest_options = ("src/main/AndroidManifest.xml", "app/src/main/AndroidManifest.xml", "AndroidManifest.xml")
    manifest = next((source_root / item for item in manifest_options if (source_root / item).is_file()), None)
    if manifest:
        target = destination / "app/src/main/AndroidManifest.xml"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(manifest, target)
    mappings = (
        ("src/main/java", "app/src/main/java"),
        ("src/main/kotlin", "app/src/main/kotlin"),
        ("src/main/res", "app/src/main/res"),
        ("java", "app/src/main/java"),
        ("kotlin", "app/src/main/kotlin"),
        ("res", "app/src/main/res"),
    )
    for source_name, target_name in mappings:
        source = source_root / source_name
        target = destination / target_name
        if source.is_dir() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, target)


def _write_generated_gradle_project(project_dir, *, namespace="com.saif.generated", kotlin=False):
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "settings.gradle").write_text("""pluginManagement {
    repositories { google(); mavenCentral(); gradlePluginPortal() }
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories { google(); mavenCentral() }
}
rootProject.name = 'SaifGeneratedAndroid'
include(':app')
""", encoding="utf-8")
    root_plugins = ["plugins {", "    id 'com.android.application' version '8.6.1' apply false"]
    if kotlin:
        root_plugins.append("    id 'org.jetbrains.kotlin.android' version '2.0.21' apply false")
    root_plugins.append("}")
    (project_dir / "build.gradle").write_text("\n".join(root_plugins) + "\n", encoding="utf-8")
    app_plugins = "plugins { id 'com.android.application'"
    if kotlin:
        app_plugins += "; id 'org.jetbrains.kotlin.android'"
    app_plugins += " }"
    app_gradle = project_dir / "app/build.gradle"
    app_gradle.parent.mkdir(parents=True, exist_ok=True)
    app_gradle.write_text(f"""{app_plugins}
android {{
    namespace '{namespace}'
    compileSdk 35
    defaultConfig {{
        applicationId '{namespace}'
        minSdk 23
        targetSdk 35
        versionCode 1
        versionName '1.0'
    }}
}}
""", encoding="utf-8")


def _generate_minimal_native_project(source_root):
    project_dir = WORK / "generated-native"
    if project_dir.exists():
        shutil.rmtree(project_dir)
    has_kotlin = any((source_root / candidate).is_dir() for candidate in ("kotlin", "src/main/kotlin", "app/src/main/kotlin"))
    _write_generated_gradle_project(project_dir, kotlin=has_kotlin)
    _copy_android_sources(source_root, project_dir)
    return project_dir


def _generate_webview_project(html_root):
    project_dir = WORK / "generated-webview"
    if project_dir.exists():
        shutil.rmtree(project_dir)
    _write_generated_gradle_project(project_dir, namespace="com.saif.webview")
    assets = project_dir / "app/src/main/assets"
    shutil.copytree(html_root, assets, dirs_exist_ok=True)
    java_dir = project_dir / "app/src/main/java/com/saif/webview"
    java_dir.mkdir(parents=True, exist_ok=True)
    (java_dir / "MainActivity.java").write_text("""package com.saif.webview;
import android.app.Activity;
import android.os.Bundle;
import android.webkit.WebView;
import android.webkit.WebSettings;
public final class MainActivity extends Activity {
    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        WebView view = new WebView(this);
        WebSettings settings = view.getSettings();
        settings.setJavaScriptEnabled(true);
        view.setWebChromeClient(new android.webkit.WebChromeClient());
        setContentView(view);
        view.loadUrl("file:///android_asset/index.html");
    }
}
""", encoding="utf-8")
    manifest = project_dir / "app/src/main/AndroidManifest.xml"
    manifest.write_text("""<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <uses-permission android:name="android.permission.INTERNET" />
    <application android:theme="@android:style/Theme.Material.Light.NoActionBar" android:label="SAIF AI App">
        <activity android:name=".MainActivity" android:exported="true">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>
        </activity>
    </application>
</manifest>
""", encoding="utf-8")
    return project_dir


def _run_android_build(project_dir, build_type):
    wrapper = project_dir / "gradlew"
    if wrapper.is_file():
        run(["chmod", "+x", "gradlew"], cwd=project_dir)
        command = ["./gradlew"]
    else:
        if not shutil.which("gradle"):
            raise RuntimeError("Gradle is unavailable; Android project could not be built.")
        command = ["gradle"]
    task = "assembleRelease" if build_type == "release" else "assembleDebug"
    run(command + ["clean", task, "--no-daemon", "--stacktrace"], cwd=project_dir, timeout=900)
    output_root = project_dir / "app/build/outputs/apk"
    apks = sorted(output_root.glob(f"**/{build_type}/**/*.apk")) if output_root.exists() else []
    if not apks:
        apks = sorted(project_dir.glob(f"**/outputs/apk/**/{build_type}/**/*.apk"))
    if not apks:
        apks = sorted(project_dir.glob("**/outputs/apk/**/*.apk"))
    if not apks:
        raise ValueError("Android build completed but no APK output was found.")
    return _ensure_signed_aligned_apk(apks[0])


def _ensure_signed_aligned_apk(apk_path):
    build_tools = pathlib.Path(os.environ.get("ANDROID_HOME", os.environ.get("ANDROID_SDK_ROOT", ""))) / "build-tools" / "35.0.0"
    zipalign = shutil.which("zipalign") or (str(build_tools / "zipalign") if (build_tools / "zipalign").is_file() else None)
    apksigner = shutil.which("apksigner") or (str(build_tools / "apksigner") if (build_tools / "apksigner").is_file() else None)
    if not zipalign or not apksigner:
        raise RuntimeError("Android zipalign/apksigner tools are unavailable.")
    apk_path = pathlib.Path(apk_path)
    aligned_check = run([zipalign, "-c", "4", str(apk_path)], check=False)
    signed_check = run([apksigner, "verify", str(apk_path)], check=False)
    if aligned_check.returncode == 0 and signed_check.returncode == 0:
        return apk_path
    aligned = WORK / "worker-aligned.apk"
    run([zipalign, "-f", "4", str(apk_path), str(aligned)])
    keystore = WORK / "worker-debug.keystore"
    if not keystore.is_file():
        run([
            "keytool", "-genkeypair", "-noprompt", "-keystore", str(keystore),
            "-storepass", "android", "-keypass", "android", "-alias", "androiddebugkey",
            "-dname", "CN=Android Debug,O=Android,C=US", "-keyalg", "RSA", "-keysize", "2048", "-validity", "10000",
        ], timeout=60)
    signed = WORK / "worker-signed.apk"
    run([
        apksigner, "sign", "--ks", str(keystore), "--ks-pass", "pass:android",
        "--key-pass", "pass:android", "--out", str(signed), str(aligned),
    ])
    run([apksigner, "verify", str(signed)])
    run([zipalign, "-c", "4", str(signed)])
    return signed


def compile_apk(payload, task_type, source_url, token):
    zip_path = WORK / "source.zip"
    if task_type == "apk_compile":
        download_drive(payload.get("sourceZipFileId") or payload.get("input_file_id"), zip_path, token)
        build_type = str(payload.get("buildType", "debug")).lower()
    else:
        download(source_url, zip_path)
        build_type = "debug"
    extracted = WORK / "project"
    safe_extract(zip_path, extracted)
    roots = _project_roots(extracted)
    native_root = next((root for root in roots if _is_native_android(root)), None)
    html_root = None if native_root else _find_html_root(extracted)
    if native_root:
        # Plain manifest/source/resource drops get a minimal Android Gradle app;
        # established Gradle projects remain unmodified.
        if not _has_any(native_root, ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "app/build.gradle", "app/build.gradle.kts")):
            native_root = _generate_minimal_native_project(native_root)
        return _run_android_build(native_root, build_type)
    if html_root:
        # Plain web bundles are wrapped as an Android WebView app. A prebuilt
        # Gradle HTML project is still handled by its existing Gradle project.
        if _is_native_android(html_root):
            return _run_android_build(html_root, build_type)
        return _run_android_build(_generate_webview_project(html_root), build_type)
    raise ValueError(
        "No valid native Android project or index.html was found. Extracted top-level files: "
        + _top_level_listing(extracted)
    )


def compile_single_video(source_url, token, output_path):
    input_path = WORK / "input-media"
    download(source_url, input_path)
    check_duration(input_path)
    run([
        "ffmpeg", "-y", "-i", str(input_path), "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(output_path),
    ])
    return output_path


def compile_video_assets(payload, token, output_path):
    assets = sorted(payload["assets"], key=lambda item: int(item.get("order", 0)))
    video_assets = [asset for asset in assets if str(asset.get("type", "video")).lower() not in ("audio", "music")]
    audio_assets = [asset for asset in assets if str(asset.get("type", "")).lower() in ("audio", "music")]
    if not video_assets:
        raise ValueError("video_compile needs at least one video asset.")
    normalized = []
    total_duration = 0.0
    for index, asset in enumerate(video_assets):
        source = download_drive(asset["fileId"], WORK / f"clip-{index}-source", token)
        trim_start = float(asset.get("trimStart", 0) or 0)
        trim_end = asset.get("trimEnd")
        if not math.isfinite(trim_start) or trim_start < 0:
            raise ValueError(f"assets[{index}].trimStart must be non-negative.")
        if trim_end is not None:
            trim_end = float(trim_end)
            if not math.isfinite(trim_end) or trim_end <= trim_start:
                raise ValueError(f"assets[{index}].trimEnd must be after trimStart.")
        kind = str(asset.get("type", "video")).lower()
        is_image = kind in ("image", "photo", "still")
        if is_image:
            duration = trim_end - trim_start if trim_end is not None else float(asset.get("durationSec", 5))
            if not math.isfinite(duration) or duration <= 0 or duration > MAX_DURATION:
                raise ValueError(f"assets[{index}].durationSec must be between 0 and 240 seconds.")
        else:
            raw_duration = run([
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(source),
            ]).stdout.strip()
            source_duration = float(raw_duration or 0)
            end = min(source_duration, trim_end) if trim_end is not None else source_duration
            duration = end - trim_start
            if not math.isfinite(duration) or duration <= 0 or duration > MAX_DURATION:
                raise ValueError(f"assets[{index}] has an invalid or excessive duration.")
        total_duration += duration
        if total_duration > MAX_DURATION:
            raise ValueError("Video duration exceeds the 4 minute cloud limit (240 seconds).")
        clip_path = WORK / f"clip-{index}.mp4"
        command = ["ffmpeg", "-y"]
        if is_image:
            command += ["-loop", "1", "-framerate", "30", "-i", str(source)]
            has_audio = False
        else:
            command += ["-ss", str(trim_start), "-i", str(source)]
            has_audio = bool(run([
                "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=index",
                "-of", "csv=p=0", str(source),
            ]).stdout.strip())
        if not has_audio:
            command += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
        command += ["-t", str(duration)]
        command += ["-map", "0:v:0", "-map", "0:a:0" if has_audio else "1:a:0",
                    "-vf", "scale=1280:720:force_original_aspect_ratio=decrease:out_range=tv,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p",
                    "-af", "apad", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-color_range", "tv", "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k", "-shortest", str(clip_path)]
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
        command += ["-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", str(output_path)]
        run(command)
    else:
        run(["ffmpeg", "-y", "-i", str(joined), "-c", "copy", "-movflags", "+faststart", str(output_path)])
    check_duration(output_path, payload.get("durationSec"))
    return output_path



def _looks_like_html(content):
    class TagDetector(HTMLParser):
        found = False
        def handle_starttag(self, tag, attrs):
            self.found = True
        def handle_startendtag(self, tag, attrs):
            self.found = True
        def handle_decl(self, decl):
            if decl.lower().startswith("doctype html"):
                self.found = True
    parser = TagDetector()
    parser.feed(content)
    return parser.found


def render_motion_graphics(payload, token, output_path):
    bundle = payload.get("bundleFileId")
    if bundle:
        bundle_path = download_drive(bundle, WORK / "bundle.zip", token)
        motion_dir = WORK / "motion"
        if zipfile.is_zipfile(bundle_path):
            safe_extract(bundle_path, motion_dir)
        else:
            # Drive IDs do not carry a reliable filename or MIME type. Accept
            # recognizable UTF-8 HTML only, rather than rendering an error page
            # or treating a corrupt/binary archive as HTML.
            try:
                html = bundle_path.read_text(encoding="utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ValueError("Motion graphics bundle is neither a ZIP archive nor UTF-8 HTML.") from exc
            if not _looks_like_html(html):
                raise ValueError("Motion graphics bundle is neither a ZIP archive nor recognizable HTML.")
            motion_dir.mkdir(parents=True, exist_ok=True)
            (motion_dir / "index.html").write_text(html, encoding="utf-8")
        candidates = list((WORK / "motion").rglob("index.html"))
        if not candidates:
            candidates = list((WORK / "motion").rglob("*.html"))
        if not candidates:
            raise ValueError("Motion graphics bundle must contain an HTML entry file.")
        html_path = candidates[0]
    else:
        code = payload.get("code") or payload.get("inlineCode") or payload.get("inline_code") or ""
        html = code if "<html" in code.lower() else f"<!doctype html><html><head><meta charset='utf-8'></head><body><script>{code}</script></body></html>"
        html_path = WORK / "motion" / "index.html"
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")

    duration = float(payload["durationSec"])
    if not math.isfinite(duration) or duration <= 0 or duration > MAX_DURATION:
        raise ValueError("Motion graphics duration must be between 0 and 240 seconds.")
    fps = int(payload.get("fps", 24 if duration > 30 else 30))
    if not 1 <= fps <= 60:
        raise ValueError("Motion graphics fps must be between 1 and 60.")
    width, height = [int(value) for value in str(payload.get("resolution", "1280x720")).lower().split("x", 1)]
    if width < 320 or height < 240 or width > 3840 or height > 2160:
        raise ValueError("Motion graphics resolution must be between 320x240 and 3840x2160.")
    audio_id = payload.get("audioFileId")
    audio_path = download_drive(audio_id, WORK / "motion-audio", token) if audio_id else None
    env = os.environ.copy()
    env.update({"WIDTH": str(width), "HEIGHT": str(height), "FPS": str(fps),
                "FRAME_COUNT": str(max(1, math.ceil(duration * fps))),
                "HTML_FILE": str(html_path.resolve()), "OUTPUT_FILE": str(output_path.resolve()),
                "FFMPEG": shutil.which("ffmpeg") or "ffmpeg", "AUDIO_FILE": str(audio_path.resolve()) if audio_path else ""})
    run(["node", str(pathlib.Path(__file__).with_name("capture-motion.cjs"))], env=env, timeout=720)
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
    if task_type in ("video", "video_compile", "motion_graphics_render"):
        if not all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
            raise RuntimeError("Video rendering requires ffmpeg and ffprobe on PATH.")
        if not output_name.lower().endswith(".mp4"):
            output_name = f"saif_ai_{JOB_ID}.mp4"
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
    if task_type in ("video", "video_compile", "motion_graphics_render"):
        validate_final_video(result)
    if result.stat().st_size > MAX_BYTES:
        raise ValueError("Output file exceeds the 200 MB cloud limit.")
    output_name = output_path.name if result != output_path else output_name
    metadata = {"name": output_name, "parents": [os.environ["GDRIVE_FOLDER_ID"].strip()],
                "appProperties": {"saif_worker_staging": "true"}}
    with result.open("rb") as source_file:
        response = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&supportsAllDrives=true",
            headers=token,
            files={"data": ("metadata", json.dumps(metadata), "application/json; charset=UTF-8"), "file": source_file},
            timeout=180,
        )
    response.raise_for_status()
    file_id = response.json()["id"]
    drive_cleanup.remember(file_id)
    requests.post(
        f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions?supportsAllDrives=true",
        headers=token, json={"role": "reader", "type": "anyone"}, timeout=20,
    ).raise_for_status()
    requests.patch(
        f"https://www.googleapis.com/drive/v3/files/{file_id}", headers=token,
        params={"supportsAllDrives": "true"},
        json={"appProperties": {"saif_worker_staging": None}}, timeout=20,
    ).raise_for_status()
    fb_patch(f"jobs/{USER_ID}/{JOB_ID}", {
        "status": "completed",
        "download_url": f"https://drive.google.com/uc?export=download&id={file_id}",
        "file_name": output_name,
        "completed_at": int(time.time()),
    })
    drive_cleanup.forget()


if __name__ == "__main__":
    try:
        pathlib.Path(LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
        pathlib.Path(LOG_PATH).write_text("", encoding="utf-8")
        try:
            main()
        finally:
            _delete_temporary_source()
            drive_cleanup.cleanup()
    except Exception as error:
        # The workflow-level tee captures this line; the dedicated failure handler
        # builds the sanitized, bounded RTDB error contract from the same log.
        print("JOB FAILED:", sanitize(error), flush=True)
        sys.exit(1)
