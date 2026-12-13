import sys
import time
import threading
import webbrowser
from .utils import cleanup_stale_processes, get_local_ip
from .manager import CameraManager
from .linux_network import LinuxNetworkManager
from .config import WEB_UI_PORT, MEDIAMTX_PORT
from .web import create_web_app
from .version import CURRENT_VERSION
from .updater import check_for_updates
from .module_manager import ModuleManager

# Global events for signaling
shutdown_event = threading.Event()
restart_requested = False

def main():
    """Main application entry point"""
    # Clean up before starting
    cleanup_stale_processes()
    
    # Clean up virtual network interfaces (Linux)
    if LinuxNetworkManager.is_linux():
        net_mgr = LinuxNetworkManager()
        net_mgr.cleanup_all_vnics()

    print(f"\nTonys Onvif-RTSP-AI Server\n")
    
    # Check for updates in background (non-blocking)
    def check_updates_background():
        try:
            update_info = check_for_updates()
            if update_info and update_info.get('update_available'):
                print("\n" + "=" * 60)
                print("UPDATE AVAILABLE!")
                print("=" * 60)
                print(f"Current Version: {update_info['current_version']}")
                print(f"Latest Version:  {update_info['latest_version']}")
                print(f"\nOpen the Web UI to download and install the update.")
                print("=" * 60 + "\n")
        except Exception as e:
            # Silently fail - don't interrupt startup
            pass
    
    update_thread = threading.Thread(target=check_updates_background, daemon=True)
    update_thread.start()
    
    manager = CameraManager()
    
    # Check FFmpeg version and prompt upgrade if needed
    from .ffmpeg_manager import FFmpegManager
    ffmpeg_mgr = FFmpegManager()
    ffmpeg_mgr.check_and_prompt_upgrade()
    
    # Initialize module manager (addon system)
    module_manager = ModuleManager()
    manager.module_manager = module_manager
    
    # Check for MediaMTX updates BEFORE starting cameras to ensure prompt is visible
    manager.mediamtx.download_mediamtx()
    
    # Pre-import AI modules on the main thread before starting cameras.
    # This prevents a race condition where multiple camera AI threads try to
    # import cv2/ultralytics simultaneously, causing transient ImportErrors
    # for all threads except the first one that grabs the import lock.
    # See: https://github.com/BigTonyTones/Tonys-Onvf-RTSP-Server/issues/38
    #
    # Also auto-heal broken OpenCV installs (e.g. GUI opencv-python overwriting
    # opencv-python-headless or uninstall deleting site-packages/cv2/) when
    # ultralytics is already installed in this environment.
    # See: https://github.com/BigTonyTones/Tonys-Onvf-RTSP-Server/issues/77
    try:
        import cv2
        from ultralytics import YOLO
        print("AI dependencies loaded successfully.")
    except (ImportError, OSError) as _ai_err:
        try:
            import importlib
            import importlib.metadata
            import subprocess
            importlib.metadata.distribution("ultralytics")
            # ultralytics IS installed, so cv2/ultralytics should be importable.
            # Attempt a one-time headless OpenCV repair before starting cameras.
            print(f"AI dependency import failed ({_ai_err}) while ultralytics is installed.")
            print("Auto-repairing OpenCV (removing GUI opencv-python and reinstalling opencv-python-headless)...")
            subprocess.run(
                [sys.executable, "-m", "pip", "uninstall", "-y", "opencv-python"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False
            )
            rc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir",
                 "--force-reinstall", "--no-deps", "opencv-python-headless"],
                check=False
            ).returncode
            if rc == 0:
                for _mod in [m for m in list(sys.modules) if m == 'cv2' or m.startswith('cv2.')]:
                    sys.modules.pop(_mod, None)
                importlib.invalidate_caches()
                import cv2
                from ultralytics import YOLO
                print("AI dependencies auto-repaired and loaded successfully.")
            else:
                print(f"Warning: OpenCV auto-repair exited with code {rc}.")
        except importlib.metadata.PackageNotFoundError:
            pass  # AI not installed — individual camera threads will handle gracefully
        except Exception as _repair_err:
            print(f"Warning: AI dependency auto-repair failed: {_repair_err}")

    # Load settings to get RTSP port and Web UI port
    settings = manager.load_settings()
    rtsp_port = settings.get('rtspPort', MEDIAMTX_PORT)
    web_ui_port = settings.get('webPort', WEB_UI_PORT)
    debug_mode = settings.get('debugMode', False)
    advanced_settings = settings.get('advancedSettings', {})
    
    # Get credentials only if RTSP auth is enabled
    rtsp_auth_enabled = settings.get('rtspAuthEnabled', False)
    rtsp_username = settings.get('globalUsername', 'admin') if rtsp_auth_enabled else ''
    rtsp_password = settings.get('globalPassword', 'admin') if rtsp_auth_enabled else ''
    
    # Auto-start cameras that have autoStart enabled
    # Note: We check auto_start setting, NOT the saved status
    # This ensures cameras start fresh based on their auto-start preference
    auto_start_cameras = [cam for cam in manager.cameras if cam.auto_start]
    if auto_start_cameras:
        print(f"\nAuto-starting {len(auto_start_cameras)} camera(s)...")
        for camera in auto_start_cameras:
            camera.start()
            print(f"  Started: {camera.name}")
            print("-" * 40)
        print("\n" + "=" * 60)
    else:
        print("\n  No cameras configured for auto-start")
        print("=" * 60)

    # Start MediaMTX
    # Pass manager.cameras so it can generate config
    print("\nInitializing MediaMTX RTSP Server...")
    # Pass authentication details to start()
    if not manager.mediamtx.start(manager.cameras, rtsp_port=rtsp_port, rtsp_username=rtsp_username, rtsp_password=rtsp_password, grid_fusion=manager.get_grid_fusion(), debug_mode=debug_mode, advanced_settings=advanced_settings, web_port=web_ui_port):
        print("\nFailed to start MediaMTX. Exiting...")
        sys.exit(1)
    
    web_app = create_web_app(manager)
    
    # Notify active modules that the server is starting
    module_manager.on_startup(manager)
    
    print(f"\nStarting Web UI on http://localhost:{web_ui_port}")
    web_thread = threading.Thread(
        target=lambda: web_app.run(
            host='0.0.0.0',
            port=web_ui_port,
            debug=False,
            use_reloader=False,
            threaded=True  # Enable threading for better concurrency
        ),
        daemon=True
    )
    web_thread.start()

    time.sleep(2)

    print(f"Web UI started!")

    # Check settings to see if we should open the browser (default to False)
    settings = manager.load_settings()
    if settings.get('openBrowser', False) is True:
        print(f"Opening browser...\n")
        try:
            webbrowser.open(f'http://localhost:{web_ui_port}')
        except:
            pass

    local_ip = get_local_ip()
    print("=" * 60)
    print("SERVER RUNNING")
    print("=" * 60)
    print(f"Web Interface: http://{local_ip}:{web_ui_port}")
    print(f"RTSP Server: rtsp://{local_ip}:{rtsp_port}")
    print("Press Ctrl+C to stop the server")
    print("=" * 60 + "\n")
    
    import signal
    
    shutdown_event = threading.Event()
    
    def signal_handler(sig, frame):
        print(f"\n\nShutdown requested (Signal {sig})...")
        shutdown_event.set()
        
    def trigger_restart():
        global restart_requested
        print("\nRestart requested from Web UI...")
        restart_requested = True
        shutdown_event.set()

    # Pass trigger_restart to camera manager or store it where web app can reach it
    manager.trigger_restart = trigger_restart
    
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    try:
        # Wait until shutdown is triggered
        while not shutdown_event.is_set():
            time.sleep(1)
            
    except KeyboardInterrupt:
        print("\n\nShutdown requested (KeyboardInterrupt)...")
        
    # Perform clean shutdown
    print("Stopping MediaMTX...")
    manager.mediamtx.stop()
    print("Stopping all cameras...")
    for camera in manager.cameras:
        camera.stop()
        
    print("Server stopped successfully.")
    
    # Shutdown addon modules
    if hasattr(manager, 'module_manager') and manager.module_manager:
        manager.module_manager.on_shutdown(manager)
    
    return 5 if restart_requested else 0
