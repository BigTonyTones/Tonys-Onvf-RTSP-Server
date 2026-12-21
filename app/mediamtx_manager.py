import os
import sys
import time
import platform
import subprocess
import requests
import yaml
import zipfile
import tarfile
import shlex
import secrets
import threading
from pathlib import Path
from .config import MEDIAMTX_PORT, MEDIAMTX_API_PORT, WEB_UI_PORT, DATA_DIR

class MediaMTXManager:
    """Manages MediaMTX RTSP server"""
    
    def __init__(self):
        self.process = None
        self.config_file = os.path.join(DATA_DIR, "mediamtx.yml")
        self.executable = self._get_executable_name()
        self.log_buffer = [] # Store last 100 lines for debug
        self._log_lock = threading.Lock()
        self.debug_mode = False
        # Cache of probed source video codecs, keyed by stream URL -> (codec, expiry_ts).
        # Used to auto-transcode H.265/HEVC substreams to H.264 for browser playback.
        self._codec_cache = {}
        self._codec_cache_lock = threading.Lock()
        
    def _get_executable_name(self):
        """Get the correct executable name for the platform"""
        system = platform.system().lower()
        if system == "windows":
            return "mediamtx.exe"
        return "mediamtx"
    
    # MediaMTX version this server is built and tested against.
    # On every boot the server makes sure EXACTLY this version is installed
    # (upgrading or downgrading as needed). To revert, change this value back
    # (e.g. "v1.18.2") and restart the server.
    REQUIRED_VERSION = "v1.23.0"

    def _get_latest_version(self):
        """Required (pinned) version of MediaMTX"""
        return self.REQUIRED_VERSION

    def _parse_version(self, version_str):
        """Parse version string like 'v1.18.1' into a list of integers [1, 18, 1]"""
        try:
            # Remove 'v' prefix and split by '.'
            parts = version_str.lstrip('v').split('.')
            return [int(p) for p in parts]
        except:
            return [0, 0, 0]

    def _version_is_newer(self, current, latest):
        """Returns True if latest version is actually newer than current"""
        curr_parts = self._parse_version(current)
        late_parts = self._parse_version(latest)
        
        for i in range(max(len(curr_parts), len(late_parts))):
            curr = curr_parts[i] if i < len(curr_parts) else 0
            late = late_parts[i] if i < len(late_parts) else 0
            if late > curr: return True
            if late < curr: return False
        return False

    def _get_installed_version(self, exe_path=None):
        """Return the version reported by a MediaMTX executable (e.g. 'v1.23.0'), or None."""
        import errno
        exe_path = os.path.abspath(exe_path or self.executable)
        if not Path(exe_path).exists():
            return None
        result = None
        # Retry loop in case the file is temporarily busy
        for attempt in range(5):
            try:
                result = subprocess.run([exe_path, "--version"], capture_output=True,
                                        text=True, check=False, timeout=15)
                break
            except OSError as e:
                if e.errno == getattr(errno, 'ETXTBSY', 26) and attempt < 4:
                    time.sleep(0.2)
                    continue
                raise
        version = (result.stdout or '').strip() if result else ''
        if not version:
            return None
        version = version.splitlines()[0].strip()
        if not version.startswith('v'):
            version = 'v' + version
        return version

    def _get_download_info(self, version):
        """Return (url, archive_name) for this platform, or (None, None) if unsupported."""
        system = platform.system().lower()
        machine = platform.machine().lower()
        if system == "windows":
            if "64" in machine or "amd64" in machine or "x86_64" in machine:
                archive_name = f"mediamtx_{version}_windows_amd64.zip"
            else:
                print("Unsupported Windows architecture:", machine)
                return None, None
        elif system == "darwin":  # macOS
            if "arm" in machine or "aarch64" in machine:
                archive_name = f"mediamtx_{version}_darwin_arm64.tar.gz"
            else:
                archive_name = f"mediamtx_{version}_darwin_amd64.tar.gz"
        else:  # Linux and other unix
            if "aarch64" in machine or "arm64" in machine:
                archive_name = f"mediamtx_{version}_linux_arm64.tar.gz"
            elif "arm" in machine:
                archive_name = f"mediamtx_{version}_linux_armv7.tar.gz"
            elif "64" in machine or "x86_64" in machine or "amd64" in machine:
                archive_name = f"mediamtx_{version}_linux_amd64.tar.gz"
            else:
                archive_name = f"mediamtx_{version}_linux_386.tar.gz"
        print(f"  Platform: {system} {machine}")
        url = f"https://github.com/bluenviron/mediamtx/releases/download/{version}/{archive_name}"
        return url, archive_name

    def download_mediamtx(self):
        """Make sure exactly REQUIRED_VERSION of MediaMTX is installed.

        Runs on every boot. If a different version is installed (older OR newer),
        the required one is downloaded and swapped in. The replaced executable is
        kept as mediamtx_previous(.exe). If the download fails, the existing
        executable is kept so the server still starts.
        """
        required = self.REQUIRED_VERSION
        exe_exists = Path(self.executable).exists()

        if exe_exists:
            try:
                current_version = self._get_installed_version()
            except Exception as e:
                print(f"Could not check MediaMTX version: {e}")
                return True
            if not current_version:
                print("Could not read MediaMTX version - keeping existing executable.")
                return True
            if current_version == required:
                print(f"MediaMTX is up to date ({current_version})")
                return True
            action = "Upgrading" if self._version_is_newer(current_version, required) else "Switching"
            print(f"MediaMTX {current_version} is installed but {required} is required. {action} automatically...")
        else:
            print(f"MediaMTX not found. Downloading required version: {required}")

        ok = self._install_version(required)
        if not ok and exe_exists:
            print(f"Could not install MediaMTX {required} - keeping the existing MediaMTX so the server can still start.")
            return True
        return ok

    def _install_version(self, version):
        """Download `version`, verify it, and swap it in place of the current executable."""
        import shutil
        import tempfile

        print(f"Installing MediaMTX {version}...")
        url, archive_name = self._get_download_info(version)
        if not url:
            return False
        print(f"  Downloading from: {url}")

        system = platform.system().lower()
        exe_name = self.executable
        exe_path = os.path.abspath(exe_name)
        root, ext = os.path.splitext(exe_name)
        previous_path = os.path.abspath(f"{root}_previous{ext}")

        tmp_dir = tempfile.mkdtemp(prefix="mediamtx_update_", dir=os.path.dirname(exe_path) or None)
        try:
            archive_path = os.path.join(tmp_dir, archive_name)
            response = requests.get(url, stream=True, timeout=60)
            response.raise_for_status()
            total_size = int(response.headers.get('content-length', 0))
            downloaded = 0
            with open(archive_path, 'wb') as f:
                for chunk in response.iter_content(chunk_size=65536):
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total_size > 0:
                        print(f"\r  Progress: {(downloaded / total_size) * 100:.1f}%", end='', flush=True)
            print("\nDownloaded MediaMTX")

            # Extract only the executable (leave the bundled mediamtx.yml/LICENSE out)
            new_exe = os.path.join(tmp_dir, exe_name)
            if archive_path.endswith('.zip'):
                with zipfile.ZipFile(archive_path, 'r') as zf:
                    with zf.open(exe_name) as src, open(new_exe, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
            else:
                with tarfile.open(archive_path, 'r:gz') as tf:
                    src = tf.extractfile(exe_name)
                    if src is None:
                        raise RuntimeError(f"{exe_name} not found in archive")
                    with src, open(new_exe, 'wb') as dst:
                        shutil.copyfileobj(src, dst)
            if system in ["darwin", "linux"]:
                os.chmod(new_exe, 0o755)

            # Verify the new binary actually runs and reports the right version
            got = self._get_installed_version(new_exe)
            if got != version:
                print(f"Downloaded MediaMTX reports version {got!r}, expected {version} - not installing it.")
                return False

            # Swap in: keep the old executable as *_previous so it can be restored
            if os.path.exists(exe_path):
                os.replace(exe_path, previous_path)
                print(f"  Previous MediaMTX kept as {os.path.basename(previous_path)}")
            try:
                os.replace(new_exe, exe_path)
            except Exception:
                if os.path.exists(previous_path) and not os.path.exists(exe_path):
                    os.replace(previous_path, exe_path)
                raise

            print(f"MediaMTX {version} ready: {exe_name}")
            return True

        except requests.exceptions.RequestException as e:
            print(f"Download failed: {e}")
            return False
        except Exception as e:
            print(f"Installation failed: {e}")
            import traceback
            traceback.print_exc()
            return False
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    
    def _get_source_codec(self, stream_url):
        """Return the source video codec (e.g. 'h264', 'hevc') for a stream URL,
        caching results so repeated config rebuilds don't re-probe every camera.

        Returns the lowercased codec string, or None if it could not be probed.
        Successful probes are cached for 10 minutes; failures for 30 seconds so a
        camera that comes online later is re-checked soon.
        """
        if not stream_url:
            return None
        now = time.time()
        with self._codec_cache_lock:
            cached = self._codec_cache.get(stream_url)
            if cached and cached[1] > now:
                return cached[0]
        try:
            from .ffmpeg_manager import FFmpegManager
            info = FFmpegManager().probe_stream(stream_url, timeout=8)
            codec = (info or {}).get('codec') or None
        except Exception:
            codec = None
        ttl = 600 if codec else 30
        with self._codec_cache_lock:
            self._codec_cache[stream_url] = (codec, now + ttl)
        return codec

    def create_config(self, cameras, rtsp_port=None, rtsp_username=None, rtsp_password=None, grid_fusion=None, debug_mode=False, advanced_settings=None, web_port=None):
        """Create MediaMTX configuration optimized for multiple cameras and viewers"""
        if rtsp_port is None:
            rtsp_port = MEDIAMTX_PORT
        if web_port is None:
            web_port = WEB_UI_PORT
        
        print(f"DEBUG: create_config called with user='{rtsp_username}', pass={'*' * len(rtsp_password) if rtsp_password else 'None'}")
            
        system = platform.system().lower()

        config = {

            # ===== NETWORK SETTINGS =====
            'rtspAddress': f':{rtsp_port}',
            'rtpAddress': ':18000',
            'rtcpAddress': ':18001',
            'webrtcAddress': ':8889',
            'hlsAddress': ':8888',
            
            # ===== HLS SETTINGS - Optimized for multiple viewers =====
            'hlsAlwaysRemux': True,
            'hlsVariant': 'fmp4',  # LL-HLS (fMP4) handles multi-track/Opus better than mpegts
            'hlsSegmentCount': advanced_settings.get('mediamtx', {}).get('hlsSegmentCount', 10) if advanced_settings else 10,
            'hlsSegmentDuration': advanced_settings.get('mediamtx', {}).get('hlsSegmentDuration', '1s') if advanced_settings else '1s',
            'hlsPartDuration': advanced_settings.get('mediamtx', {}).get('hlsPartDuration', '200ms') if advanced_settings else '200ms',
            'hlsSegmentMaxSize': '50M',  # Max 50MB per segment
            'hlsAllowOrigins': ['*'],       # Allow CORS for web players
            'hlsEncryption': False,      # Clear text for local streaming
            
            # ===== API SETTINGS =====
            'api': True,
            'apiAddress': f':{MEDIAMTX_API_PORT}',
            
            # ===== AUTHENTICATION =====
            'authMethod': 'http',
            'authHTTPAddress': f'http://localhost:{web_port}/api/auth',
            
            # ===== PROTOCOL SETTINGS =====
            'rtspTransports': ['tcp'],  # TCP only for reliability
            
            # ===== PERFORMANCE TUNING =====
            # Timeout settings - prevent premature disconnects
            'readTimeout': advanced_settings.get('mediamtx', {}).get('readTimeout', '30s') if advanced_settings else '30s',
            'writeTimeout': advanced_settings.get('mediamtx', {}).get('writeTimeout', '30s') if advanced_settings else '30s',
            
            # Ensure timeouts are valid and not empty or zero
            # MediaMTX will crash if these are "0", "0s", or empty
        }
        
        # Sanitize timeouts
        for key in ['readTimeout', 'writeTimeout']:
            val = config.get(key)
            if not val or str(val).strip() in ['0', '0s', '']:
                config[key] = '30s'
            elif isinstance(val, (int, float)):
                # If it's a number, convert to string with 's' suffix
                config[key] = f"{int(val)}s"
            elif isinstance(val, str) and val.isdigit():
                 # If it's a digits-only string, add 's'
                 config[key] = f"{val}s"

        # Continue with other settings
        config.update({
            # Buffer and queue settings
            'writeQueueSize': advanced_settings.get('mediamtx', {}).get('writeQueueSize', 32768) if advanced_settings else 32768,
            'udpMaxPayloadSize': advanced_settings.get('mediamtx', {}).get('udpMaxPayloadSize', 1472) if advanced_settings else 1472,
            
            # ===== MEMORY MANAGEMENT =====
            # Reduce log verbosity to save CPU
            'logLevel': 'info' if debug_mode else 'error',  # Show more info if debug mode is on
            
            # ===== CONNECTION HANDLING =====
            'runOnConnect': '',
            'runOnConnectRestart': False,
            'runOnDisconnect': '',
            
            # ===== PATHS (CAMERAS) =====
            'paths': {}
        })
        
        # Find FFmpeg using the manager
        from .ffmpeg_manager import FFmpegManager
        ffmpeg_mgr = FFmpegManager()
        ffmpeg_exe = ffmpeg_mgr.get_ffmpeg_path()
        
        # Use absolute path for ffmpeg to ensure mediamtx finds it
        if os.path.exists(ffmpeg_exe):
            ffmpeg_exe = os.path.abspath(ffmpeg_exe)
            
            # Ensure execution permissions on Unix-like systems
            if system in ["linux", "darwin"]:
                try:
                    if not os.access(ffmpeg_exe, os.X_OK):
                        print(f"   Fixing permissions for FFmpeg: {ffmpeg_exe}")
                except Exception as e:
                    print(f"   Could not set execution permissions on FFmpeg: {e}")
            
        print(f"   Using FFmpeg: {ffmpeg_exe}")
        
        # Get advanced ffmpeg args
        ff_advanced = advanced_settings.get('ffmpeg', {}) if advanced_settings else {}
        ff_global = ff_advanced.get('globalArgs', '-hide_banner -loglevel error')
        # Optimized for stability: using -timeout (correct option name, not -stimeout)
        # Timeout is in microseconds: 10000000 = 10 seconds
        ff_input = ff_advanced.get('inputArgs', '-rtsp_transport tcp -timeout 10000000 -fflags +genpts')
        ff_process = ff_advanced.get('processArgs', '-c:v libx264 -preset ultrafast -tune zerolatency -g 30')

        # Issue #72: with "-tune zerolatency" plus multiple threads, libx264 uses
        # sliced threads and splits every frame into one slice per thread. The
        # UniFi Protect web console only draws the first slice (top half of the
        # picture). Force one slice per frame whenever we encode with libx264.
        def _single_slice(enc_args):
            if 'libx264' in enc_args and 'sliced-threads' not in enc_args:
                return f'{enc_args} -x264-params sliced-threads=0'
            return enc_args
        
        
        # Resolve hardware acceleration once so camera transcoding and GridFusion
        # can both use the configured GPU encoder / decoder (Issue #73).
        from . import hw_encoders
        hw_cfg = hw_encoders.resolve(ffmpeg_exe, ff_advanced)
        hw_encoders.guard_reset()
        default_process_args = '-c:v libx264 -preset ultrafast -tune zerolatency -g 30'
        use_hw_for_cam = (
            hw_cfg['kind'] != 'software'
            and ff_process.strip() == default_process_args
        )
        cam_global_hw = f' {hw_cfg["global_args"]}' if (use_hw_for_cam or hw_cfg.get('hw_decode')) and hw_cfg.get('global_args') else ''
        cam_input_hw = f' {hw_cfg["input_args"]}' if hw_cfg.get('hw_decode') and hw_cfg.get('input_args') else ''

        # Auth handling is now external via the Python web app
        from urllib.parse import quote as _url_quote
        enable_global_auth = bool(rtsp_username and rtsp_password)
        sys_user = _url_quote(str(rtsp_username), safe='') if enable_global_auth else ''
        sys_pass = _url_quote(str(rtsp_password), safe='') if enable_global_auth else ''

        # Pre-collect camera streams actively consumed by enabled GridFusion layouts
        # (issue #81). For those proxy paths we disable sourceOnDemand so MediaMTX
        # keeps auto-reconnecting to the upstream NVR instead of tearing down the
        # path 10s after a transient reader hiccup.
        gf_used_streams = set()
        if grid_fusion:
            _cam_by_id = {c.id: c for c in cameras}
            _gf_layouts_scan = grid_fusion.get('layouts', []) if 'layouts' in grid_fusion else ([grid_fusion] if grid_fusion.get('enabled') else [])
            for _lay in _gf_layouts_scan:
                if not _lay.get('enabled'):
                    continue
                for _gc in (_lay.get('cameras') or []):
                    _cid = _gc.get('id')
                    _stype = 'main' if _gc.get('stream_type', 'sub') == 'main' else 'sub'
                    _cam_obj = _cam_by_id.get(_cid)
                    if _cam_obj and getattr(_cam_obj, 'disable_substream', False):
                        _stype = 'main'
                    if _cid is not None:
                        gf_used_streams.add((_cid, _stype))

        # Only add paths for RUNNING cameras
        running_count = 0
        for camera in cameras:
            if camera.status == "running":
                running_count += 1
                
                enable_audio = getattr(camera, 'enable_audio', False)

                # ===== MAIN STREAM - High Quality =====
                
                # Check for transcoding preference
                transcode_main = getattr(camera, 'transcode_main', False)
                transcode_main_audio = getattr(camera, 'transcode_main_audio', False)

                main_source = camera.main_stream_url
                if transcode_main or (enable_audio and transcode_main_audio):
                    print(f"    Transcoding enabled for {camera.name} main-stream")
                    tgt_w = getattr(camera, 'main_width', 1920)
                    tgt_h = getattr(camera, 'main_height', 1080)
                    tgt_fps = getattr(camera, 'main_framerate', 30)
                    
                    # Inject credentials if global auth is on
                    if enable_global_auth:
                        dest_url = f"rtsp://{sys_user}:{sys_pass}@127.0.0.1:{rtsp_port}/{camera.path_name}_main"
                    else:
                        dest_url = f"rtsp://127.0.0.1:{rtsp_port}/{camera.path_name}_main"
                    
                    # Command for main stream (Baseline profile, strict GOP, NAL-HRD)
                    if system == "windows":
                        safe_source = f'"{main_source}"'
                        safe_dest = f'"{dest_url}"'
                    else:
                        safe_source = shlex.quote(main_source)
                        safe_dest = shlex.quote(dest_url)
                    
                    if enable_audio:
                        if transcode_main_audio:
                            codec_map = {
                                'aac': 'aac',
                                'g711ulaw': 'pcm_mulaw',
                                'g711alaw': 'pcm_alaw',
                                'mp2l2': 'mp2',
                                'g726': 'g726',
                                'pcm': 'pcm_s16le',
                                'mp3': 'libmp3lame',
                                'g722.1': 'g722'
                            }
                            enc = getattr(camera, 'audio_encoding_main', 'aac').lower()
                            ff_codec = codec_map.get(enc, 'aac')
                            sr = str(getattr(camera, 'audio_sample_rate_main', '44100')).lower().replace('khz', '000')
                            br = str(getattr(camera, 'audio_bitrate_main', '64k'))
                            if br.isdigit(): br = f"{br}k"
                            elif 'kbps' in br.lower(): br = br.lower().replace('kbps', 'k')
                            audio_args = f'-c:a {ff_codec} -ar {sr} -ac 1 -b:a {br} -af "aresample=async=1"'
                        else:
                            audio_args = f'-c:a copy'
                    else:
                        audio_args = '-an'
                    
                    if transcode_main:
                        if use_hw_for_cam:
                            up_vf = f',{hw_cfg["upload_filter"]}' if hw_cfg.get('upload_filter') else ',format=yuv420p'
                            cam_enc_args = hw_cfg['encoder_args']
                            sc_flag = ''
                        else:
                            up_vf = ',format=yuv420p'
                            cam_enc_args = _single_slice(ff_process)
                            sc_flag = '-sc_threshold 0 '
                        video_args = (
                            f'-vf "scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=decrease,pad={tgt_w}:{tgt_h}:(ow-iw)/2:(oh-ih)/2{up_vf}" '
                            f'{cam_enc_args} '
                            f'-profile:v high -level 4.2 '
                            f'-b:v 2500k -maxrate 2500k -bufsize 5000k '
                            f'-threads 2 -g {tgt_fps} {sc_flag}'
                            f'-r {tgt_fps} '
                        )
                    else:
                        video_args = '-c:v copy'
                    
                    cmd = (
                        f'"{ffmpeg_exe}" {ff_global}{cam_global_hw} -nostdin '
                        f'{ff_input} -use_wallclock_as_timestamps 1{cam_input_hw if transcode_main else ""} '
                        f'-i {safe_source} '
                        f'{video_args} '
                        f'{audio_args} -f rtsp -rtsp_transport tcp {safe_dest}'
                    )
                    
                    if transcode_main and cam_input_hw:
                        # Fall back to CPU decoding if the GPU decoder fails (issue #73).
                        cmd = hw_encoders.guard_command(f'{camera.path_name}_main', f'{camera.name} (main)', cmd, cam_input_hw, DATA_DIR)

                    main_path_cfg = {
                        'source': 'publisher',
                        'runOnInit': cmd,
                        'runOnInitRestart': True,  # Auto-restart enabled to recover from connection failures
                        'rtspTransport': 'tcp',
                        'overridePublisher': True,
                    }
                else:
                    if (camera.id, 'main') in gf_used_streams:
                        main_path_cfg = {
                            'source': main_source,
                            'rtspTransport': 'tcp',
                            'sourceOnDemand': False,
                            'record': False,
                            'overridePublisher': True,
                        }
                    else:
                        main_path_cfg = {
                            'source': main_source,
                            'rtspTransport': 'tcp',
                            'sourceOnDemand': True,
                            'sourceOnDemandStartTimeout': '10s',
                            'sourceOnDemandCloseAfter': '10s',
                            'record': False,
                            'overridePublisher': True,
                        }
                

                
                config['paths'][f'{camera.path_name}_main'] = main_path_cfg
                
                # ===== SUB STREAM - Lower Quality, Optimized for Viewing =====
                
                # Check if sub-stream is disabled
                if getattr(camera, 'disable_substream', False):
                    print(f"    Sub-stream disabled for {camera.name}")
                    continue
                
                # Check for transcoding preference
                transcode_sub = getattr(camera, 'transcode_sub', False)
                transcode_sub_audio = getattr(camera, 'transcode_sub_audio', False)
                use_main_as_sub = getattr(camera, 'use_main_as_substream', False)
                
                # Use main stream URL as source if requested
                if use_main_as_sub:
                    sub_source = camera.main_stream_url
                else:
                    sub_source = camera.sub_stream_url

                # Auto-transcode H.265/HEVC substreams to H.264 so the web dashboard
                # (WebRTC and HLS) can play them — browsers can't decode HEVC. The main
                # stream is left untouched so the NVR keeps the original H.265 feed.
                auto_h264_sub = False
                if not transcode_sub:
                    src_codec = self._get_source_codec(sub_source)
                    if src_codec in ('hevc', 'h265'):
                        auto_h264_sub = True
                        print(f"    Auto-transcoding {camera.name} sub-stream H.265 -> H.264 for browser playback")
                transcode_sub_video = transcode_sub or auto_h264_sub

                if transcode_sub_video or (enable_audio and transcode_sub_audio):
                    print(f"    Transcoding enabled for {camera.name} sub-stream")
                    
                    # Target resolution and frame rate
                    # Target resolution and frame rate
                    tgt_w = getattr(camera, 'sub_width', 640)
                    tgt_h = getattr(camera, 'sub_height', 480)
                    tgt_fps = getattr(camera, 'sub_framerate', 15)
                    
                    # Destination URL (Local MediaMTX)
                    if enable_global_auth:
                        dest_url = f"rtsp://{sys_user}:{sys_pass}@127.0.0.1:{rtsp_port}/{camera.path_name}_sub"
                    else:
                        dest_url = f"rtsp://127.0.0.1:{rtsp_port}/{camera.path_name}_sub"
                    
                    # Build FFmpeg command (Baseline profile, strict GOP, NAL-HRD)
                    if system == "windows":
                        safe_source = f'"{sub_source}"'
                        safe_dest = f'"{dest_url}"'
                    else:
                        safe_source = shlex.quote(sub_source)
                        safe_dest = shlex.quote(dest_url)
                    
                    if enable_audio:
                        if transcode_sub_audio:
                            codec_map = {
                                'aac': 'aac',
                                'g711ulaw': 'pcm_mulaw',
                                'g711alaw': 'pcm_alaw',
                                'mp2l2': 'mp2',
                                'g726': 'g726',
                                'pcm': 'pcm_s16le',
                                'mp3': 'libmp3lame',
                                'g722.1': 'g722'
                            }
                            enc = getattr(camera, 'audio_encoding_sub', 'aac').lower()
                            ff_codec = codec_map.get(enc, 'aac')
                            sr = str(getattr(camera, 'audio_sample_rate_sub', '44100')).lower().replace('khz', '000')
                            br = str(getattr(camera, 'audio_bitrate_sub', '64k'))
                            if br.isdigit(): br = f"{br}k"
                            elif 'kbps' in br.lower(): br = br.lower().replace('kbps', 'k')
                            audio_args = f'-c:a {ff_codec} -ar {sr} -ac 1 -b:a {br} -af "aresample=async=1"'
                        else:
                            audio_args = f'-c:a copy'
                    else:
                        audio_args = '-an'
                    
                    if transcode_sub_video:
                        if use_hw_for_cam:
                            up_vf = f',{hw_cfg["upload_filter"]}' if hw_cfg.get('upload_filter') else ',format=yuv420p'
                            cam_enc_args = hw_cfg['encoder_args']
                            # VAAPI/QSV often do not support Constrained Baseline on newer Intel GPUs;
                            # Main profile is universally supported by VAAPI/QSV and browsers (WebRTC/HLS).
                            sub_profile = 'main' if hw_cfg['kind'] in ('vaapi', 'qsv') else 'baseline'
                            sc_flag = ''
                        else:
                            up_vf = ',format=yuv420p'
                            cam_enc_args = _single_slice(ff_process)
                            sub_profile = 'baseline'
                            sc_flag = '-sc_threshold 0 '
                        video_args = (
                            f'-vf "scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=decrease,pad={tgt_w}:{tgt_h}:(ow-iw)/2:(oh-ih)/2{up_vf}" '
                            f'{cam_enc_args} '
                            f'-profile:v {sub_profile} -level 4.1 '
                            f'-b:v 800k -maxrate 800k -bufsize 1600k '
                            f'-threads 2 -g {tgt_fps} {sc_flag}'
                            f'-r {tgt_fps} '
                        )
                    else:
                        video_args = '-c:v copy'
                    
                    cmd = (
                        f'"{ffmpeg_exe}" {ff_global}{cam_global_hw} -nostdin '
                        f'{ff_input} -use_wallclock_as_timestamps 1{cam_input_hw if transcode_sub_video else ""} '
                        f'-i {safe_source} '
                        f'{video_args} '
                        f'{audio_args} -f rtsp -rtsp_transport tcp {safe_dest}'
                    )
                    
                    if transcode_sub_video and cam_input_hw:
                        cmd = hw_encoders.guard_command(f'{camera.path_name}_sub', f'{camera.name} (sub)', cmd, cam_input_hw, DATA_DIR)

                    sub_path_cfg = {
                        'source': 'publisher',
                        'runOnInit': cmd,
                        'runOnInitRestart': True,  # Auto-restart enabled to recover from connection failures
                        'rtspTransport': 'tcp',
                        'sourceOnDemand': False,
                        'overridePublisher': True,
                    }
                else:
                    # Standard Proxy Mode
                    if (camera.id, 'sub') in gf_used_streams:
                        sub_path_cfg = {
                            'source': sub_source,
                            'rtspTransport': 'tcp',
                            'sourceOnDemand': False,
                            'record': False,
                            'overridePublisher': True,
                        }
                    else:
                        sub_path_cfg = {
                            'source': sub_source,
                            'rtspTransport': 'tcp',
                            'sourceOnDemand': True,
                            'sourceOnDemandStartTimeout': '10s',
                            'sourceOnDemandCloseAfter': '10s',
                            'record': False,
                            'overridePublisher': True,
                        }
                
                config['paths'][f'{camera.path_name}_sub'] = sub_path_cfg
                
                print(f"  Added {camera.name}: {camera.path_name}_main and {camera.path_name}_sub")
        
        print("-" * 40)
        print(f"  Total running cameras: {running_count}")
        print(f"  Total streams: {running_count * 2} (main + sub)")
        print("-" * 40)

        # ===== GRIDFUSION COMPOSITE STREAM =====
        # ===== GRIDFUSION COMPOSITE STREAM (Multi-Layout Support) =====
        grid_fusion_layouts = []
        if grid_fusion:
            if 'layouts' in grid_fusion:
                grid_fusion_layouts = grid_fusion.get('layouts', [])
            elif grid_fusion.get('enabled'):
                # Legacy single layout (backward compat)
                grid_fusion['id'] = 'matrix'
                grid_fusion_layouts = [grid_fusion]

        if grid_fusion_layouts:
            print(f"    Configuring GridFusion Composite Streams ({len(grid_fusion_layouts)} layouts)...")
            
            for layout in grid_fusion_layouts:
                if not layout.get('enabled'):
                    continue
                    
                layout_id = layout.get('id', 'matrix')
                layout_name = layout.get('name', 'Matrix')
                res = layout.get('resolution', '1920x1080')
                fps = int(layout.get('outputFramerate', 5))
                
                try:
                    res_w, res_h = map(int, res.split('x'))
                except:
                    res_w, res_h = 1920, 1080
                
                gf_cams = layout.get('cameras', [])
                if gf_cams:
                    # Pick the GridFusion encoder once per layout (result is cached).
                    # Issue #73: real test encode + VAAPI support, see hw_encoders.py.
                    from . import hw_encoders
                    gf_hw = hw_encoders.resolve(ffmpeg_exe, ff_advanced)
                    if gf_hw['kind'] != 'software':
                        print(f"      GridFusion hardware encoder: {gf_hw['name']}")
                    # Build FFmpeg command for composition
                    inputs = []
                    filters = []
                    active_gf_cams_data = []
                    for gf_cam in gf_cams:
                        cam_id = gf_cam.get('id')
                        cam = next((c for c in cameras if c.id == cam_id), None)
                        if cam and cam.status == "running":
                            # Store both for easier access
                            active_gf_cams_data.append((gf_cam, cam))
                    
                    # Sort: False < True, so True (always on top) comes last in the list
                    # and thus last in the overlay chain (appearing on top)
                    active_gf_cams_data.sort(key=lambda x: bool(x[0].get('always_on_top', False)))

                    active_gf_cams = []
                    gf_watch_paths = []
                    input_idx = 0
                    for gf_cam, cam in active_gf_cams_data:
                        # Determine stream type (default to sub if not specified; fall back
                        # to main if this camera has its sub-stream disabled)
                        stream_type = gf_cam.get('stream_type', 'sub')
                        if getattr(cam, 'disable_substream', False):
                            stream_type = 'main'
                        suffix = "_main" if stream_type == "main" else "_sub"
                        upstream_path = f"{cam.path_name}{suffix}"
                        if upstream_path not in gf_watch_paths:
                            gf_watch_paths.append(upstream_path)
                        
                        # Source is the local MediaMTX stream
                        if enable_global_auth:
                            src_url = f"rtsp://{sys_user}:{sys_pass}@127.0.0.1:{rtsp_port}/{upstream_path}"
                        else:
                            src_url = f"rtsp://127.0.0.1:{rtsp_port}/{upstream_path}"
                        
                        if system == "windows":
                            safe_src = f'"{src_url}"'
                        else:
                            safe_src = shlex.quote(src_url)
                        
                        # Low-latency startup: analyzeduration 0 drops the time-based
                        # probe wait so FFmpeg opens the stream as soon as it sees data.
                        # probesize 500k keeps enough byte budget to reliably find the
                        # H.264 SPS/PPS headers (going lower, e.g. 32, causes intermittent
                        # "could not find codec parameters" failures on RTSP substreams).
                        # When GPU hardware decoding is active (Issue #73), give FFmpeg
                        # enough probe budget (2s / 5MB) and drop -flags low_delay so it
                        # catches the first IDR keyframe instead of feeding mid-GOP P/B
                        # frames (missing POC references) into the VAAPI/NVDEC decoder.
                        if gf_hw.get("hw_decode"):
                            probe_flags = "-analyzeduration 2000000 -probesize 5000000"
                        else:
                            probe_flags = "-flags low_delay -analyzeduration 0 -probesize 500k"
                        inputs.append(f'-allowed_media_types video -fflags nobuffer+genpts+discardcorrupt -rtsp_transport tcp -timeout 5000000 {probe_flags} -thread_queue_size 16 -use_wallclock_as_timestamps 1 {gf_hw["input_args"]} -i {safe_src}')
                        
                        # Keep tile dimensions even (required by yuv420p / xstack)
                        w = max(2, int(round(float(gf_cam.get('w', 640)))) & ~1)
                        h = max(2, int(round(float(gf_cam.get('h', 480)))) & ~1)
                        # Optional per-tile crop / zoom: 'crop' holds fractions (0-1) of the
                        # source picture. Width/height are kept even for the encoder.
                        crop_vf = ''
                        _c = gf_cam.get('crop')
                        if isinstance(_c, dict):
                            try:
                                cx = min(max(float(_c.get('x', 0)), 0.0), 0.97)
                                cy = min(max(float(_c.get('y', 0)), 0.0), 0.97)
                                cw = min(max(float(_c.get('w', 1)), 0.03), 1.0 - cx)
                                ch = min(max(float(_c.get('h', 1)), 0.03), 1.0 - cy)
                                if cw < 0.999 or ch < 0.999:
                                    crop_vf = (f'crop=trunc(iw*{cw:.5f}/2)*2:trunc(ih*{ch:.5f}/2)*2:'
                                               f'trunc(iw*{cx:.5f}):trunc(ih*{cy:.5f}),')
                            except (TypeError, ValueError):
                                crop_vf = ''
                        # Stamp each tile with live elapsed wallclock time and normalize
                        # to the matrix output FPS *before* crop/scale so:
                        #   1) High-FPS cameras (e.g. 30fps) aren't scaled 6x needlessly
                        #   2) xstack stays locked to real time across mixed-FPS inputs
                        #      instead of buffering a growing backlog of stale frames.
                        #   3) format=yuv420p,setsar=1 prevents pixel-format/SAR mismatches in xstack.
                        filters.append(f'[{input_idx}:v]setpts=(RTCTIME-RTCSTART)/(TB*1000000),fps={fps},{crop_vf}scale={w}:{h},format=yuv420p,setsar=1[v{input_idx}]')
                        active_gf_cams.append(gf_cam)
                        input_idx += 1
                    
                    if inputs:
                        # ===== Hybrid compositor =====
                        # Base (grid) cameras are composited in a single parallel xstack
                        # pass — lower CPU and tighter frame sync than a long overlay chain.
                        # Cameras flagged always_on_top (PiP), and any base cameras that
                        # overlap each other, fall back to sequential overlay so that
                        # arbitrary / overlapping layouts still render correctly (xstack
                        # cannot represent overlapping or z-ordered tiles).
                        # The [base] color source provides the master clock for the matrix.
                        def _rect(gc):
                            return (
                                int(round(float(gc.get('x', 0)))), int(round(float(gc.get('y', 0)))),
                                int(round(float(gc.get('w', 640)))), int(round(float(gc.get('h', 480)))),
                            )

                        base_idxs = [i for i, gc in enumerate(active_gf_cams)
                                     if not bool(gc.get('always_on_top', False))]
                        top_idxs = [i for i, gc in enumerate(active_gf_cams)
                                    if bool(gc.get('always_on_top', False))]

                        # Detect overlap among base cameras; if present, xstack can't be
                        # used for them (it has no z-order), so fall back to overlay.
                        base_overlap = False
                        for a in range(len(base_idxs)):
                            ax, ay, aw, ah = _rect(active_gf_cams[base_idxs[a]])
                            for b in range(a + 1, len(base_idxs)):
                                bx, by, bw, bh = _rect(active_gf_cams[base_idxs[b]])
                                if ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah:
                                    base_overlap = True
                                    break
                            if base_overlap:
                                break

                        # xstack requires at least 2 inputs and non-negative coordinates.
                        has_neg_coord = any(
                            _rect(active_gf_cams[i])[0] < 0 or _rect(active_gf_cams[i])[1] < 0
                            for i in base_idxs
                        )
                        use_xstack = len(base_idxs) >= 2 and not base_overlap and not has_neg_coord

                        chain_parts = [f'color=black:s={res_w}x{res_h}:r={fps}[base]']
                        last_label = '[base]'

                        # Single-camera layouts (e.g. crop/zoom): exit immediately on
                        # input EOF (eof_action=endall) so runOnInitRestart / guard
                        # reconnects instead of encoding a frozen frame forever (issue #81).
                        # Multi-camera layouts keep eof_action=pass:repeatlast=1 so one
                        # rebooting tile doesn't drop the other tiles, while the upstream
                        # watchdog in hw_decode_guard.py recycles FFmpeg if a tile stays dead.
                        ov_eof = 'eof_action=endall' if len(active_gf_cams) == 1 else 'eof_action=pass:repeatlast=1'

                        if use_xstack:
                            xs_inputs = ''.join(f'[v{i}]' for i in base_idxs)
                            # Absolute pixel coordinates per tile; fill=black so any gaps
                            # match the canvas. Composited in one parallel pass.
                            layout = '|'.join(
                                f'{int(round(float(active_gf_cams[i].get("x", 0))))}_'
                                f'{int(round(float(active_gf_cams[i].get("y", 0))))}'
                                for i in base_idxs
                            )
                            chain_parts.append(
                                f'{xs_inputs}xstack=inputs={len(base_idxs)}:layout={layout}:fill=black[grid]'
                            )
                            # Overlay the composited grid onto the full-size canvas at origin.
                            grid_label = '[tmp_base]' if top_idxs else '[outv]'
                            chain_parts.append(
                                f'[base][grid]overlay=0:0:{ov_eof}{grid_label}'
                            )
                            last_label = grid_label
                        else:
                            # 0/1 base camera, or overlapping base tiles: sequential overlay.
                            for n, i in enumerate(base_idxs):
                                x, y, _, _ = _rect(active_gf_cams[i])
                                is_last = (n == len(base_idxs) - 1) and not top_idxs
                                nxt = '[outv]' if is_last else f'[b{n}]'
                                chain_parts.append(
                                    f'{last_label}[v{i}]overlay={x}:{y}:{ov_eof}{nxt}'
                                )
                                last_label = nxt

                        # Always-on-top PiP cameras, layered last so they sit on top.
                        for n, i in enumerate(top_idxs):
                            x, y, _, _ = _rect(active_gf_cams[i])
                            is_last = (n == len(top_idxs) - 1)
                            nxt = '[outv]' if is_last else f'[t{n}]'
                            chain_parts.append(
                                f'{last_label}[v{i}]overlay={x}:{y}:{ov_eof}{nxt}'
                            )
                            last_label = nxt

                        filter_complex = ";".join(filters) + ";" + ";".join(chain_parts)
                        
                        if enable_global_auth:
                            dest_url = f"rtsp://{sys_user}:{sys_pass}@127.0.0.1:{rtsp_port}/{layout_id}"
                        else:
                            dest_url = f"rtsp://127.0.0.1:{rtsp_port}/{layout_id}"
                            
                        if system == "windows":
                            safe_dest = f'"{dest_url}"'
                        else:
                            safe_dest = shlex.quote(dest_url)
                            
                        # Encoder chosen above (hw_encoders.resolve). For VAAPI/QSV the
                        # composited picture is converted (and for VAAPI uploaded to the
                        # GPU) right before the encoder.
                        encoder_args = gf_hw['encoder_args']
                        out_label = '[outv]'
                        if gf_hw['upload_filter']:
                            filter_complex += f";[outv]{gf_hw['upload_filter']}[outenc]"
                            out_label = '[outenc]'

                        # Final command - optimized for multi-core CPU utilization and stability
                        # -threads 0: Auto-detect and use all available CPU cores
                        # -filter_complex_threads 0: Parallelize filter graph processing across cores
                        gf_cmd = (
                            f'"{ffmpeg_exe}" {ff_global} {gf_hw["global_args"]} -nostdin -stats '
                            f'{" ".join(inputs)} '
                            f'-filter_complex "{filter_complex}" '
                            f'-filter_complex_threads 0 '
                            f'-map "{out_label}" '
                            f'{_single_slice(encoder_args)} '
                            f'-profile:v high -level 4.2 '
                            f'-threads 0 '
                            f'-b:v 2500k -maxrate 2500k -bufsize 5000k -g {fps} '
                            f'-r {fps} -vsync cfr -max_delay 500000 -f rtsp -rtsp_transport tcp {safe_dest}'
                        )
                        
                        # Wrap GridFusion with hw_decode_guard.py for both:
                        #   - GPU-decode fallback to CPU decode (issue #73)
                        #   - Upstream MediaMTX path stall/EOF watchdog (issue #81)
                        gf_hw_in = gf_hw['input_args'] if (gf_hw.get('hw_decode') and gf_hw.get('input_args')) else ''
                        gf_cmd = hw_encoders.guard_command(
                            f'gf_{layout_id}',
                            f'GridFusion {layout_name}',
                            gf_cmd,
                            gf_hw_in,
                            DATA_DIR,
                            watch_paths=gf_watch_paths,
                            api_url=f'http://127.0.0.1:{MEDIAMTX_API_PORT}',
                        )

                        config['paths'][layout_id] = {
                            'source': 'publisher',
                            'runOnInit': gf_cmd,
                            'runOnInitRestart': True,  # Auto-restart enabled to recover from initial connection failures
                        }
                        print(f"      {layout_name} stream added at /{layout_id} ({res})")

        
        # External auth handled via hook
        
        with open(self.config_file, 'w') as f:
            yaml.dump(config, f, default_flow_style=False, sort_keys=False)
    
    def _detect_hardware_acceleration(self, ffmpeg_exe):
        """Kept for compatibility. Returns the first hardware encoder that passes a
        real test encode (see hw_encoders.py), or None."""
        from . import hw_encoders
        r = hw_encoders.resolve(ffmpeg_exe, {'hardwareEncoder': 'auto'})
        if r['kind'] == 'software':
            return None
        return {"name": r['name'], "type": r['kind'],
                "encoder": r['encoder_args'].split()[1],
                "params": ' '.join(r['encoder_args'].split()[2:])}

    def start(self, cameras, rtsp_port=None, rtsp_username=None, rtsp_password=None, grid_fusion=None, debug_mode=False, advanced_settings=None, web_port=None):
        """Start MediaMTX server"""
        self.debug_mode = debug_mode
        if not self.download_mediamtx():
            return False

        self.create_config(cameras, rtsp_port=rtsp_port, rtsp_username=rtsp_username, rtsp_password=rtsp_password, grid_fusion=grid_fusion, debug_mode=debug_mode, advanced_settings=advanced_settings, web_port=web_port)
        
        print("\nStarting MediaMTX RTSP Server...")
        
        try:
            # Use absolute path for executable
            exe_path = os.path.abspath(self.executable)
            config_path = os.path.abspath(self.config_file)
            
            print(f"   Executable: {exe_path}")
            print(f"   Config: {config_path}")
            
            import errno
            for attempt in range(5):
                try:
                    self.process = subprocess.Popen(
                        [exe_path, config_path],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        bufsize=1  # Line buffered
                    )
                    break
                except OSError as e:
                    if e.errno == getattr(errno, 'ETXTBSY', 26) and attempt < 4:
                        print(f"   MediaMTX binary busy (ETXTBSY), retrying in 0.2s... (attempt {attempt+1}/5)")
                        time.sleep(0.2)
                        continue
                    raise
            
            # Start thread to capture output and send to our Logger
            def capture_output(process):
                for line in process.stdout:
                    if line:
                        # Update buffer
                        with self._log_lock:
                            self.log_buffer.append(line.strip())
                            if len(self.log_buffer) > 100:
                                self.log_buffer.pop(0)
                        
                        # Only write to console if debug mode is ON OR it's not a spammy ffmpeg status line
                        # ffmpeg status lines contain "frame=" and "fps="
                        is_ffmpeg_status = "frame=" in line and "fps=" in line
                        
                        if self.debug_mode or not is_ffmpeg_status:
                            # Write to sys.stdout so our Logger captures it
                            sys.stdout.write(line)
                            sys.stdout.flush()
            
            output_thread = threading.Thread(target=capture_output, args=(self.process,), daemon=True)
            output_thread.start()
            
            time.sleep(3)
            
            if self.process.poll() is None:
                print(f"MediaMTX running on RTSP port {MEDIAMTX_PORT}")
                return True
            else:
                print("MediaMTX failed to start or was stopped. Check console output above.")
                return False
                
        except Exception as e:
            print(f"Error starting MediaMTX: {e}")
            import traceback
            traceback.print_exc()
            return False

    def stop(self):
        """Stop MediaMTX server"""
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except:
                self.process.kill()
            self.process = None
            print("MediaMTX stopped")
    
    def restart(self, cameras, rtsp_port=None, rtsp_username=None, rtsp_password=None, grid_fusion=None, debug_mode=False, advanced_settings=None, web_port=None):
        """Restart MediaMTX with new configuration"""
        print("\nRestarting MediaMTX...")
        self.stop()
        time.sleep(3)
        return self.start(cameras, rtsp_port=rtsp_port, rtsp_username=rtsp_username, rtsp_password=rtsp_password, grid_fusion=grid_fusion, debug_mode=debug_mode, advanced_settings=advanced_settings, web_port=web_port)
