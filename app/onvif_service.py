
import json
import time
import socket
import struct
import threading
from pathlib import Path
from flask import Flask, request, Response
from flask_cors import CORS
from datetime import datetime, timezone, timedelta
import sys
import os
import tempfile
import queue
from urllib.parse import quote
from .ffmpeg_manager import FFmpegManager


def onvif_audio_encoding(codec):
    """Map a codec name to the ONVIF tt:AudioEncoding enum (G711/G726/AAC).

    Returns None for codecs ONVIF can't describe (e.g. Opus); callers should
    then omit the AudioEncoderConfiguration. Issue #66: strict clients such as
    ONVIF Device Manager reject the whole reply on an out-of-enum value.
    """
    c = str(codec or '').strip().upper().replace('-', '').replace('_', '')
    if c in ('PCMU', 'PCMA', 'G711', 'G711U', 'G711A', 'ULAW', 'ALAW', 'MULAW'):
        return 'G711'
    if c.startswith('G726'):
        return 'G726'
    if c in ('AAC', 'MPEG4GENERIC', 'MP4A', 'MP4ALATM'):
        return 'AAC'
    return None


class VirtualSubscription:
    def __init__(self, sub_id, client_ip=None):
        self.sub_id = sub_id
        self.client_ip = client_ip
        self.queue = queue.Queue(maxsize=100)
        self.created = time.time()
        self.last_active = self.created

    def put(self, evt):
        """Queue an event; if the queue is full, drop the oldest one."""
        try:
            self.queue.put_nowait(evt)
        except queue.Full:
            try:
                self.queue.get_nowait()
                self.queue.put_nowait(evt)
            except Exception:
                pass


# A pull-point subscription that hasn't been pulled or renewed for this long is
# treated as abandoned and removed (issue #71). Protect pulls every ~5s.
SUBSCRIPTION_IDLE_TIMEOUT = 120
SUBSCRIPTION_SWEEP_INTERVAL = 30


def _subscription_sweeper(service_ref):
    """Background loop that expires idle subscriptions while the service exists."""
    while True:
        time.sleep(SUBSCRIPTION_SWEEP_INTERVAL)
        service = service_ref()
        if service is None:
            return
        try:
            service.expire_idle_subscriptions()
        except Exception as e:
            print(f"  [ONVIF Events] Subscription sweep error: {e}")
        del service

# Try to import zoneinfo
if sys.version_info >= (3, 9):
    try:
        import zoneinfo
    except ImportError:
        # Fallback will be handled in _get_system_date_time
        pass
else:
    try:
        from backports import zoneinfo
    except ImportError:
        pass

from .config import CONFIG_FILE
from .utils import get_local_ip

class ONVIFService:
    def __init__(self, camera):
        self.camera = camera
        self.app = None
        # Cache for authenticated IPs: {ip: timestamp}
        # Prevents repetitive 401 challenges for recently authenticated clients (30 min TTL)
        self.auth_cache = {}
        self.subscriptions = {}
        self._sub_lock = threading.Lock()
        # Latest event per (topic, data_name), replayed as PropertyOperation="Initialized"
        # to every new subscription so it starts from the current state (issue #71).
        self._event_state = {}
        import weakref
        threading.Thread(target=_subscription_sweeper, args=(weakref.ref(self),),
                         daemon=True, name=f"onvif-sub-sweep-{getattr(camera, 'id', '?')}").start()

    # ------------------------------------------------------------------
    # Event subscriptions
    # ------------------------------------------------------------------
    @staticmethod
    def _event_key(evt):
        topic = str(evt.get('topic', ''))
        if topic.startswith('tns1:'):
            topic = topic[5:]
        return (topic, evt.get('data_name') or '')

    def broadcast_event(self, evt):
        """Record the event as the current state of its topic and queue it for all subscribers."""
        evt = dict(evt)
        evt['property_op'] = 'Changed'
        with self._sub_lock:
            self._event_state[self._event_key(evt)] = evt
            subs = list(self.subscriptions.values())
        for sub in subs:
            sub.put(evt)

    def expire_idle_subscriptions(self, max_idle=SUBSCRIPTION_IDLE_TIMEOUT):
        """Remove subscriptions that haven't pulled or renewed for max_idle seconds."""
        now = time.time()
        with self._sub_lock:
            stale = [sid for sid, sub in self.subscriptions.items() if now - sub.last_active > max_idle]
            for sid in stale:
                sub = self.subscriptions.pop(sid)
                print(f"  [ONVIF Events] Expired idle subscription {sid[:8]} from {sub.client_ip} "
                      f"(camera {getattr(self.camera, 'name', '?')})")
        return len(stale)

    def _unknown_subscription_fault(self):
        return self._soap_fault('ter:InvalidArgVal', 'Unknown or expired subscription')
        
    def create_app(self):
        """Create the Flask app for ONVIF service"""
        app = Flask(f"onvif_camera_{self.camera.id}")
        CORS(app)
        self.app = app
        
        # Disable Flask logging if not in debug mode
        import logging
        log = logging.getLogger('werkzeug')
        if getattr(self.camera, 'debug_mode', False):
            log.setLevel(logging.INFO)
        else:
            log.setLevel(logging.ERROR)
        
        # Disable Flask development server warnings
        import os
        os.environ['FLASK_ENV'] = 'production'
        
        # Get correct local IP for ONVIF URLs (Use camera's effective IP)
        local_ip = self.camera.get_effective_ip()
        
        # Authentication decorator for ONVIF endpoints
        def require_auth(f):
            from functools import wraps
            @wraps(f)
            def decorated(*args, **kwargs):
                client_ip = request.remote_addr

                # Check for IP whitelist bypass
                if self.camera.manager and self.camera.manager.is_ip_whitelisted(request.remote_addr):
                    if getattr(self.camera, 'debug_mode', False):
                        print(f"  [ONVIF] Auth bypass for whitelisted IP: {client_ip}")
                    return f(*args, **kwargs)
                
                current_time = time.time()
                
                # Check if IP is in auth cache (30 minute TTL)
                if client_ip in self.auth_cache:
                    if current_time - self.auth_cache[client_ip] < 1800:  # 30 minutes
                        return f(*args, **kwargs)
                    else:
                        # Expired, remove from cache
                        del self.auth_cache[client_ip]
                
                # Check for Basic Auth
                auth = request.authorization
                if auth and auth.username == self.camera.onvif_username and auth.password == self.camera.onvif_password:
                    # Cache successful authentication
                    self.auth_cache[client_ip] = current_time
                    return f(*args, **kwargs)
                
                # Check for SOAP WS-UsernameToken (in request body)
                data = request.get_data(as_text=True)
                
                if 'UsernameToken' in data:
                    import re, hashlib, base64

                    # Extract username (supports wsse: namespace prefix or none)
                    user_match = re.search(r'(?:<|:)Username>(.*?)</', data)
                    token_user = user_match.group(1).strip() if user_match else ''
                    has_user = (token_user == self.camera.onvif_username)

                    auth_ok = False
                    if has_user:
                        # Check if this is a PasswordDigest request
                        if 'PasswordDigest' in data:
                            try:
                                digest_match  = re.search(r'(?:<|:)Password[^>]*>(.*?)</', data)
                                nonce_match   = re.search(r'(?:<|:)Nonce[^>]*>(.*?)</', data)
                                created_match = re.search(r'(?:<|:)Created[^>]*>(.*?)</', data)
                                if digest_match and nonce_match and created_match:
                                    client_digest = digest_match.group(1).strip()
                                    nonce_b64     = nonce_match.group(1).strip()
                                    created       = created_match.group(1).strip()
                                    nonce_bytes   = base64.b64decode(nonce_b64)
                                    raw           = nonce_bytes + created.encode('utf-8') + self.camera.onvif_password.encode('utf-8')
                                    expected      = base64.b64encode(hashlib.sha1(raw).digest()).decode('utf-8')
                                    auth_ok       = (client_digest == expected)
                            except Exception:
                                auth_ok = False
                        else:
                            # PasswordText (cleartext) fallback
                            has_pass = f'>{self.camera.onvif_password}</' in data and \
                                       ('<Password' in data or ':Password' in data)
                            auth_ok = has_pass

                    if auth_ok:
                        # Cache successful authentication
                        self.auth_cache[client_ip] = current_time
                        return f(*args, **kwargs)
                
                # Authentication failed - return 401
                return Response(
                    'Authentication required', 401,
                    {'WWW-Authenticate': 'Basic realm="ONVIF"'}
                )
            return decorated
        
        # ONVIF Device Management
        @app.route('/onvif/device_service', methods=['GET', 'POST'], endpoint=f'device_service_{self.camera.id}')
        @require_auth
        def device_service():
            try:
                if request.method == 'GET':
                    return self._get_device_wsdl()
                
                # Parse SOAP request
                soap_body = request.data.decode('utf-8')
                
                # GetDeviceInformation
                if 'GetDeviceInformation' in soap_body:
                    return self._handle_get_device_info()
                
                # GetCapabilities
                elif 'GetCapabilities' in soap_body:
                    return self._handle_get_capabilities(local_ip)
                
                # GetServices
                elif 'GetServices' in soap_body:
                    return self._handle_get_services(local_ip)
                
                # GetSystemDateAndTime
                elif 'GetSystemDateAndTime' in soap_body:
                    return self._handle_get_system_date_time()
                
                # GetScopes
                elif 'GetScopes' in soap_body:
                    return self._handle_get_scopes()
                
                # GetNetworkInterfaces
                elif 'GetNetworkInterfaces' in soap_body:
                    return self._handle_get_network_interfaces()
                
                # Default response
                return self._handle_get_device_info()
                
            except Exception as e:
                print(f"  Error handling request: {e}")
                import traceback
                traceback.print_exc()
                return Response("Internal Server Error", status=500)
            
        # Root Route: Handle ONVIF Device Service at the root for convenience
        @app.route('/', methods=['GET', 'POST'], endpoint=f'root_service_{self.camera.id}')
        @require_auth
        def root_service():
            return device_service()

        # ONVIF Snapshot Endpoint (Used by GetSnapshotUri)
        @app.route('/onvif/snapshot', methods=['GET'], endpoint=f'snapshot_{self.camera.id}')
        @require_auth
        def snapshot():
            """Capture and return a real-time snapshot for ONVIF"""
            # Capture from the MAIN stream so the snapshot dimensions match the
            # advertised main resolution. Serving sub-resolution snapshots made
            # NVRs (UniFi Protect) flap the camera's resolution class (issue #42).
            stream_path = f"{self.camera.path_name}_main"
            
            # Construct local MediaMTX URL
            rtsp_port = self.camera.rtsp_port
            if getattr(self.camera.manager, 'rtsp_auth_enabled', False):
                user = quote(getattr(self.camera.manager, 'global_username', 'admin'))
                pw = quote(getattr(self.camera.manager, 'global_password', 'admin'))
                stream_url = f"rtsp://{user}:{pw}@localhost:{rtsp_port}/{stream_path}"
            else:
                stream_url = f"rtsp://localhost:{rtsp_port}/{stream_path}"
            
            ffmpeg_mgr = FFmpegManager()
            
            # Create a temp file
            fd, path = tempfile.mkstemp(suffix='.jpg')
            os.close(fd)
            
            try:
                success, error = ffmpeg_mgr.capture_snapshot(stream_url, path)
                if not success:
                    # Fallback to direct camera main URL if MediaMTX failed
                    success, error = ffmpeg_mgr.capture_snapshot(self.camera.main_stream_url, path)
                if not success and self.camera.sub_stream_url and not getattr(self.camera, 'disable_substream', False):
                    # Last resort: sub stream (wrong resolution beats no snapshot)
                    success, error = ffmpeg_mgr.capture_snapshot(self.camera.sub_stream_url, path)
                
                if success:
                    with open(path, 'rb') as f:
                        content = f.read()
                    
                    from flask import make_response
                    response = make_response(content)
                    response.headers['Content-Type'] = 'image/jpeg'
                    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                    return response
                else:
                    return Response(f"Snapshot capture failed: {error}", status=500)
                    
            except Exception as e:
                return Response(f"Error: {str(e)}", status=500)
            finally:
                if os.path.exists(path):
                    try: os.remove(path)
                    except: pass

        # ONVIF Media Service
        @app.route('/onvif/media_service', methods=['GET', 'POST'], endpoint=f'media_service_{self.camera.id}')
        @require_auth
        def media_service():
            try:
                if request.method == 'GET':
                    return self._get_media_wsdl()
                
                # Parse SOAP request
                soap_body = request.data.decode('utf-8')

                # Order matters: longer action names must be checked before their
                # prefixes (GetProfiles before GetProfile, ...ConfigurationOptions
                # before ...Configurations before ...Configuration).

                # GetProfiles
                if 'GetProfiles' in soap_body:
                    return self._handle_get_profiles()

                # GetProfile (singular, by token)
                elif 'GetProfile' in soap_body:
                    return self._handle_get_profile()

                # GetStreamUri
                elif 'GetStreamUri' in soap_body:
                    return self._handle_get_stream_uri(local_ip)

                # GetSnapshotUri
                elif 'GetSnapshotUri' in soap_body:
                    return self._handle_get_snapshot_uri(local_ip)

                # GetVideoSources
                elif 'GetVideoSources' in soap_body:
                    return self._handle_get_video_sources()

                # GetAudioSources (empty list when audio is disabled)
                elif 'GetAudioSources' in soap_body:
                    if getattr(self.camera, 'enable_audio', False):
                        return self._handle_get_audio_sources()
                    return self._handle_empty_media_response('GetAudioSources')

                # GetAudioEncoderConfigurations
                elif 'GetAudioEncoderConfigurations' in soap_body:
                    if getattr(self.camera, 'enable_audio', False):
                        return self._handle_get_audio_encoder_configs()
                    return self._handle_empty_media_response('GetAudioEncoderConfigurations')

                # GetAudioSourceConfigurations
                elif 'GetAudioSourceConfigurations' in soap_body:
                    if getattr(self.camera, 'enable_audio', False):
                        return self._handle_get_audio_source_configs()
                    return self._handle_empty_media_response('GetAudioSourceConfigurations')

                # SetVideoEncoderConfiguration: accept as a no-op (the stream is a fixed relay of the source camera)
                elif 'SetVideoEncoderConfiguration' in soap_body:
                    return self._handle_set_video_encoder_config_noop()

                # GetVideoEncoderConfigurationOptions
                elif 'GetVideoEncoderConfigurationOptions' in soap_body:
                    return self._handle_get_video_encoder_config_options()

                # GetVideoEncoderConfigurations
                elif 'GetVideoEncoderConfigurations' in soap_body:
                    return self._handle_get_video_encoder_configs()

                # GetVideoEncoderConfiguration (singular, by token)
                elif 'GetVideoEncoderConfiguration' in soap_body:
                    return self._handle_get_video_encoder_config()

                # GetVideoSourceConfigurationOptions
                elif 'GetVideoSourceConfigurationOptions' in soap_body:
                    return self._handle_get_video_source_config_options()

                # GetVideoSourceConfigurations
                elif 'GetVideoSourceConfigurations' in soap_body:
                    return self._handle_get_video_source_configs()

                # GetVideoSourceConfiguration (singular, by token)
                elif 'GetVideoSourceConfiguration' in soap_body:
                    return self._handle_get_video_source_config()

                # GetServiceCapabilities
                elif 'GetServiceCapabilities' in soap_body:
                    return self._handle_get_media_service_capabilities()

                # Unknown action: return a proper SOAP fault. Answering with
                # GetProfiles data here made NVRs parse the wrong profile's
                # resolution (UniFi Protect HD/4K flapping, issue #42).
                return self._soap_fault()
                
            except Exception as e:
                print(f"  Error in media service: {e}")
                import traceback
                traceback.print_exc()
                return Response("Internal Server Error", status=500)

        # ONVIF Events Service
        @app.route('/onvif/events_service', methods=['GET', 'POST'], endpoint=f'events_service_{self.camera.id}')
        @require_auth
        def events_service():
            try:
                if request.method == 'GET':
                    return self._get_events_wsdl()
                
                soap_body = request.data.decode('utf-8')
                
                if 'CreatePullPointSubscription' in soap_body:
                    return self._handle_create_pull_point_subscription(local_ip)
                elif 'GetEventProperties' in soap_body:
                    return self._handle_get_event_properties()
                elif 'GetServiceCapabilities' in soap_body:
                    return self._handle_get_event_service_capabilities()
                    
                return self._handle_get_event_properties()
            except Exception as e:
                print(f"  Error in events service: {e}")
                import traceback
                traceback.print_exc()
                return Response("Internal Server Error", status=500)

        # ONVIF Subscription Service
        @app.route('/onvif/subscription/<sub_id>', methods=['POST'], endpoint=f'subscription_service_{self.camera.id}')
        @require_auth
        def subscription_service(sub_id):
            try:
                soap_body = request.data.decode('utf-8')
                
                if 'PullMessages' in soap_body:
                    return self._handle_pull_messages(sub_id)
                elif 'Unsubscribe' in soap_body:
                    return self._handle_unsubscribe(sub_id)
                elif 'Renew' in soap_body:
                    return self._handle_renew_subscription(sub_id)
                    
                return Response("Bad Request", status=400)
            except Exception as e:
                print(f"  Error in subscription service: {e}")
                import traceback
                traceback.print_exc()
                return Response("Internal Server Error", status=500)
                
        return app

    def start_discovery_service(self, local_ip):
        """Start WS-Discovery multicast service for ONVIF discovery"""
        # Check if discovery is already running for this camera
        if hasattr(self, '_discovery_thread') and self._discovery_thread and self._discovery_thread.is_alive():
            return
        
        def discovery_responder():
            MCAST_GRP = '239.255.255.250'
            MCAST_PORT = 3702
            
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.settimeout(2.0)
            
            try:
                sock.bind(('', MCAST_PORT))
                try:
                    mreq = struct.pack('4s4s', socket.inet_aton(MCAST_GRP), socket.inet_aton(local_ip))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                except Exception:
                    mreq = struct.pack('4sl', socket.inet_aton(MCAST_GRP), socket.INADDR_ANY)
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                print(f"  WS-Discovery listener started for {self.camera.name} on {local_ip}:{self.camera.onvif_port}")
            except Exception as e:
                print(f"  Discovery service error: {e}")
                print(f"  You can still add camera manually in ODM: {local_ip}:{self.camera.onvif_port}")
                return
            
            while self.camera.status == "running":
                try:
                    data, addr = sock.recvfrom(10240)
                    message = data.decode('utf-8', errors='ignore')
                    
                    # Respond to any Probe request
                    if 'Probe' in message or 'probe' in message.lower():
                        # Extract MessageID if present
                        msg_id = "uuid:probe-request"
                        if 'MessageID' in message:
                            try:
                                start = message.find('<a:MessageID>') + 13
                                end = message.find('</a:MessageID>')
                                if start > 12 and end > start:
                                    msg_id = message[start:end]
                            except:
                                pass
                        
                        response = f'''<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:SOAP-ENC="http://www.w3.org/2003/05/soap-encoding"
                   xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing"
                   xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
                   xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
    <SOAP-ENV:Header>
        <wsa:MessageID>uuid:{self.camera.id}-{time.time()}</wsa:MessageID>
        <wsa:RelatesTo>{msg_id}</wsa:RelatesTo>
        <wsa:To SOAP-ENV:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2004/08/addressing/role/anonymous</wsa:To>
        <wsa:Action SOAP-ENV:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/ProbeMatches</wsa:Action>
    </SOAP-ENV:Header>
    <SOAP-ENV:Body>
        <d:ProbeMatches>
            <d:ProbeMatch>
                <wsa:EndpointReference>
                    <wsa:Address>urn:uuid:{self.camera.uuid}</wsa:Address>
                </wsa:EndpointReference>
                <d:Types>dn:NetworkVideoTransmitter</d:Types>
                <d:Scopes>onvif://www.onvif.org/type/NetworkVideoTransmitter onvif://www.onvif.org/name/{self.camera.name.replace(' ', '_')}</d:Scopes>
                <d:XAddrs>http://{local_ip}:{self.camera.onvif_port}/</d:XAddrs>
                <d:MetadataVersion>1</d:MetadataVersion>
            </d:ProbeMatch>
        </d:ProbeMatches>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>'''
                        
                        try:
                            # Create a temporary socket bound to the virtual IP to send the response.
                            # This ensures the UDP packet has the correct virtual IP as the source.
                            reply_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                            try:
                                reply_sock.bind((local_ip, 0))
                                reply_sock.sendto(response.encode('utf-8'), addr)
                            finally:
                                reply_sock.close()
                        except Exception as e:
                            print(f"  Failed to send discovery response from {local_ip}: {e}")
                        
                except socket.timeout:
                    continue
                except Exception as e:
                    if self.camera.status == "running":
                        print(f"  Discovery error: {e}")
                    break
            
            try:
                sock.close()
            except:
                pass
        
        # Start discovery thread and store reference
        self._discovery_thread = threading.Thread(target=discovery_responder, daemon=True)
        self._discovery_thread.start()

    def _handle_get_device_info(self):
        """Handle GetDeviceInformation request"""
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
    <SOAP-ENV:Body>
        <tds:GetDeviceInformationResponse>
            <tds:Manufacturer></tds:Manufacturer>
            <tds:Model>ONVIF {self.camera.name}</tds:Model>
            <tds:FirmwareVersion>1.0.0</tds:FirmwareVersion>
            <tds:SerialNumber>{self.camera.mac_address.replace(':', '').upper()}</tds:SerialNumber>
            <tds:HardwareId>{self.camera.mac_address.replace(':', '').upper()}</tds:HardwareId>
        </tds:GetDeviceInformationResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_capabilities(self, local_ip):
        """Handle GetCapabilities request"""
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <tds:GetCapabilitiesResponse>
            <tds:Capabilities>
                <tt:Analytics>
                    <tt:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/analytics_service</tt:XAddr>
                    <tt:RuleSupport>false</tt:RuleSupport>
                    <tt:AnalyticsModuleSupport>false</tt:AnalyticsModuleSupport>
                </tt:Analytics>
                <tt:Device>
                    <tt:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/device_service</tt:XAddr>
                    <tt:Network>
                        <tt:IPFilter>false</tt:IPFilter>
                        <tt:ZeroConfiguration>false</tt:ZeroConfiguration>
                        <tt:IPVersion6>false</tt:IPVersion6>
                        <tt:DynDNS>false</tt:DynDNS>
                    </tt:Network>
                    <tt:System>
                        <tt:DiscoveryResolve>false</tt:DiscoveryResolve>
                        <tt:DiscoveryBye>false</tt:DiscoveryBye>
                        <tt:RemoteDiscovery>false</tt:RemoteDiscovery>
                        <tt:SystemBackup>false</tt:SystemBackup>
                        <tt:SystemLogging>false</tt:SystemLogging>
                        <tt:FirmwareUpgrade>false</tt:FirmwareUpgrade>
                        <tt:SupportedVersions>
                            <tt:Major>2</tt:Major>
                            <tt:Minor>5</tt:Minor>
                        </tt:SupportedVersions>
                    </tt:System>
                    <tt:IO>
                        <tt:InputConnectors>0</tt:InputConnectors>
                        <tt:RelayOutputs>0</tt:RelayOutputs>
                    </tt:IO>
                    <tt:Security>
                        <tt:TLS1.1>false</tt:TLS1.1>
                        <tt:TLS1.2>false</tt:TLS1.2>
                        <tt:OnboardKeyGeneration>false</tt:OnboardKeyGeneration>
                        <tt:AccessPolicyConfig>false</tt:AccessPolicyConfig>
                        <tt:X.509Token>false</tt:X.509Token>
                        <tt:SAMLToken>false</tt:SAMLToken>
                        <tt:KerberosToken>false</tt:KerberosToken>
                        <tt:RELToken>false</tt:RELToken>
                    </tt:Security>
                </tt:Device>
                <tt:Events>
                    <tt:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/events_service</tt:XAddr>
                    <tt:WSSubscriptionPolicySupport>true</tt:WSSubscriptionPolicySupport>
                    <tt:WSPullPointSupport>true</tt:WSPullPointSupport>
                    <tt:WSPausableSubscriptionManagerInterfaceSupport>false</tt:WSPausableSubscriptionManagerInterfaceSupport>
                </tt:Events>
                <tt:Imaging>
                    <tt:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/imaging_service</tt:XAddr>
                </tt:Imaging>
                <tt:Media>
                    <tt:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/media_service</tt:XAddr>
                    <tt:StreamingCapabilities>
                        <tt:RTPMulticast>false</tt:RTPMulticast>
                        <tt:RTP_TCP>true</tt:RTP_TCP>
                        <tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP>
                        <tt:NonAggregateControl>false</tt:NonAggregateControl>
                        <tt:NoRTSPStreaming>false</tt:NoRTSPStreaming>
                    </tt:StreamingCapabilities>
                    <tt:Extension>
                        <tt:ProfileCapabilities>
                            <tt:MaximumNumberOfProfiles>10</tt:MaximumNumberOfProfiles>
                        </tt:ProfileCapabilities>
                    </tt:Extension>
                </tt:Media>
                <tt:Extension>
                    <tt:DeviceIO>
                        <tt:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/deviceio_service</tt:XAddr>
                        <tt:VideoSources>1</tt:VideoSources>
                        <tt:VideoOutputs>0</tt:VideoOutputs>
                        <tt:AudioSources>{1 if getattr(self.camera, 'enable_audio', False) else 0}</tt:AudioSources>
                        <tt:AudioOutputs>0</tt:AudioOutputs>
                        <tt:RelayOutputs>0</tt:RelayOutputs>
                    </tt:DeviceIO>
                </tt:Extension>
            </tds:Capabilities>
        </tds:GetCapabilitiesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_services(self, local_ip):
        """Handle GetServices request"""
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tds="http://www.onvif.org/ver10/device/wsdl">
    <SOAP-ENV:Body>
        <tds:GetServicesResponse>
            <tds:Service>
                <tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
                <tds:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/device_service</tds:XAddr>
                <tds:Version>
                    <tt:Major xmlns:tt="http://www.onvif.org/ver10/schema">2</tt:Major>
                    <tt:Minor xmlns:tt="http://www.onvif.org/ver10/schema">5</tt:Minor>
                </tds:Version>
            </tds:Service>
            <tds:Service>
                <tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>
                <tds:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/media_service</tds:XAddr>
                <tds:Version>
                    <tt:Major xmlns:tt="http://www.onvif.org/ver10/schema">2</tt:Major>
                    <tt:Minor xmlns:tt="http://www.onvif.org/ver10/schema">5</tt:Minor>
                </tds:Version>
            </tds:Service>
            <tds:Service>
                <tds:Namespace>http://www.onvif.org/ver10/events/wsdl</tds:Namespace>
                <tds:XAddr>http://{local_ip}:{self.camera.onvif_port}/onvif/events_service</tds:XAddr>
                <tds:Version>
                    <tt:Major xmlns:tt="http://www.onvif.org/ver10/schema">2</tt:Major>
                    <tt:Minor xmlns:tt="http://www.onvif.org/ver10/schema">5</tt:Minor>
                </tds:Version>
            </tds:Service>
        </tds:GetServicesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_system_date_time(self):
        """Handle GetSystemDateAndTime request - Always uses UTC"""
        now = datetime.now(timezone.utc)
        utc_now = now
        tz_string = "UTC"
        
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <tds:GetSystemDateAndTimeResponse>
            <tds:SystemDateAndTime>
                <tt:DateTimeType>NTP</tt:DateTimeType>
                <tt:DaylightSavings>false</tt:DaylightSavings>
                <tt:TimeZone>
                    <tt:TZ>{tz_string}</tt:TZ>
                </tt:TimeZone>
                <tt:UTCDateTime>
                    <tt:Time>
                        <tt:Hour>{utc_now.hour}</tt:Hour>
                        <tt:Minute>{utc_now.minute}</tt:Minute>
                        <tt:Second>{utc_now.second}</tt:Second>
                    </tt:Time>
                    <tt:Date>
                        <tt:Year>{utc_now.year}</tt:Year>
                        <tt:Month>{utc_now.month}</tt:Month>
                        <tt:Day>{utc_now.day}</tt:Day>
                    </tt:Date>
                </tt:UTCDateTime>
                <tt:LocalDateTime>
                    <tt:Time>
                        <tt:Hour>{now.hour}</tt:Hour>
                        <tt:Minute>{now.minute}</tt:Minute>
                        <tt:Second>{now.second}</tt:Second>
                    </tt:Time>
                    <tt:Date>
                        <tt:Year>{now.year}</tt:Year>
                        <tt:Month>{now.month}</tt:Month>
                        <tt:Day>{now.day}</tt:Day>
                    </tt:Date>
                </tt:LocalDateTime>
            </tds:SystemDateAndTime>
        </tds:GetSystemDateAndTimeResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_network_interfaces(self):
        """Handle GetNetworkInterfaces request"""
        mac = self.camera.mac_address
        
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <tds:GetNetworkInterfacesResponse>
            <tds:NetworkInterfaces token="eth0">
                <tt:Enabled>true</tt:Enabled>
                <tt:Info>
                    <tt:Name>Ethernet0</tt:Name>
                    <tt:HwAddress>{mac}</tt:HwAddress>
                    <tt:MTU>1500</tt:MTU>
                </tt:Info>
                <tt:IPv4>
                    <tt:Enabled>true</tt:Enabled>
                    <tt:Config>
                        <tt:Manual>
                            <tt:Address>{self.camera.assigned_ip if self.camera.assigned_ip else '0.0.0.0'}</tt:Address>
                            <tt:PrefixLength>24</tt:PrefixLength>
                        </tt:Manual>
                        <tt:DHCP>{'true' if self.camera.ip_mode == 'dhcp' else 'false'}</tt:DHCP>
                    </tt:Config>
                </tt:IPv4>
            </tds:NetworkInterfaces>
        </tds:GetNetworkInterfacesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    @staticmethod
    def _sample_rate_khz(value, default_hz=8000):
        """ONVIF tt:SampleRate is an integer in kHz (issue #68): 16000 Hz -> 16."""
        try:
            v = str(value or '').strip().lower().replace('khz', '').replace('hz', '').strip()
            hz = float(v) if v else float(default_hz)
            if hz < 1000:  # already kHz, e.g. "16" or "44.1"
                hz *= 1000
        except (TypeError, ValueError):
            hz = float(default_hz)
        return max(1, int(round(hz / 1000.0)))

    @staticmethod
    def _kbps(value, default):
        try:
            v = str(value or '').strip().lower().replace('kbps', '').replace('k', '').strip()
            return max(1, int(round(float(v)))) if v else default
        except (TypeError, ValueError):
            return default

    def _audio_advert(self, which):
        """(encoding, bitrate kbps, sample rate kHz) to advertise for 'main'/'sub'.

        Issue #68: when audio is copied we used to always claim G711/64/8000,
        even for AAC 16 kHz cameras. Now the probed source track is used.
        encoding is None when ONVIF can't describe the codec (see issue #66).
        """
        cam = self.camera
        if getattr(cam, f'transcode_{which}_audio', False):
            enc = onvif_audio_encoding(getattr(cam, f'audio_encoding_{which}', 'aac'))
            return (enc,
                    self._kbps(getattr(cam, f'audio_bitrate_{which}', '64k'), 64),
                    self._sample_rate_khz(getattr(cam, f'audio_sample_rate_{which}', '8000')))
        audio = ((getattr(cam, 'probed_media', None) or {}).get(which) or {}).get('audio')
        if audio and audio.get('codec'):
            codec = audio['codec']
            ff_names = {'pcm_mulaw': 'PCMU', 'pcm_alaw': 'PCMA'}
            if codec.startswith('adpcm_g726') or codec == 'g726':
                codec = 'G726'
            enc = onvif_audio_encoding(ff_names.get(codec, codec))
            default_br = 64 if enc in ('G711', 'AAC') else 32
            return (enc,
                    audio.get('bitrate') or default_br,
                    self._sample_rate_khz(audio.get('sample_rate') or 8000))
        return ("G711", 64, 8)

    def _video_advert(self, which):
        """(bitrate kbps, H264 profile) to advertise for 'main'/'sub' (issue #68).

        Transcoded streams report what our encoder produces (see
        mediamtx_manager.py); copied streams report the probed source, falling
        back to the old fixed values until the probe has run.
        """
        cam = self.camera
        if which == 'main':
            if getattr(cam, 'transcode_main', False):
                return 2500, "High"
            bitrate, profile = 4096, "Main"
        else:
            if getattr(cam, 'transcode_sub', False):
                return 800, "Baseline"
            bitrate, profile = 1024, "Baseline"
        probed = (getattr(cam, 'probed_media', None) or {}).get(which) or {}
        if probed.get('bitrate'):
            bitrate = int(probed['bitrate'])
        p = str(probed.get('profile') or '').lower()
        if 'baseline' in p:
            profile = "Baseline"
        elif 'high' in p:
            profile = "High"
        elif 'extended' in p:
            profile = "Extended"
        elif 'main' in p:
            profile = "Main"
        return bitrate, profile

    def _handle_get_profiles(self):
        """Handle GetProfiles request with unique tokens"""
        cam_id = self.camera.id
        use_count = 2 if not getattr(self.camera, 'disable_substream', False) else 1
        
        # Determine actual audio encoding for ONVIF reporting
        # Transcoded: target codec. Copied: probed source track (issue #68).
        audio_enc, audio_bitrate, audio_rate = self._audio_advert('main')
            
        audio_src_main = f"""<tt:AudioSourceConfiguration token="AudioSourceConfig_Main_{cam_id}">
                    <tt:Name>Main Audio Source</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:SourceToken>AudioSource_{cam_id}</tt:SourceToken>
                </tt:AudioSourceConfiguration>"""
        audio_encoder_main = "" if not audio_enc else f"""<tt:AudioEncoderConfiguration token="AudioEncoder_Main_{cam_id}">
                    <tt:Name>Main Audio Encoder</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:Encoding>{audio_enc}</tt:Encoding>
                    <tt:Bitrate>{audio_bitrate}</tt:Bitrate>
                    <tt:SampleRate>{audio_rate}</tt:SampleRate>
                    <tt:Multicast>
                        <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                        <tt:Port>0</tt:Port>
                        <tt:TTL>1</tt:TTL>
                        <tt:AutoStart>false</tt:AutoStart>
                    </tt:Multicast>
                    <tt:SessionTimeout>PT60S</tt:SessionTimeout>
                </tt:AudioEncoderConfiguration>"""
        
        # Audio for sub stream
        audio_enc_sub, audio_bitrate_sub, audio_rate_sub = self._audio_advert('sub')
        main_bitrate, main_profile = self._video_advert('main')
        sub_bitrate, sub_profile = self._video_advert('sub')

        audio_src_sub = f"""<tt:AudioSourceConfiguration token="AudioSourceConfig_Sub_{cam_id}">
                    <tt:Name>Sub Audio Source</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:SourceToken>AudioSource_{cam_id}</tt:SourceToken>
                </tt:AudioSourceConfiguration>"""
        audio_encoder_sub = "" if not audio_enc_sub else f"""<tt:AudioEncoderConfiguration token="AudioEncoder_Sub_{cam_id}">
                    <tt:Name>Sub Audio Encoder</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:Encoding>{audio_enc_sub}</tt:Encoding>
                    <tt:Bitrate>{audio_bitrate_sub}</tt:Bitrate>
                    <tt:SampleRate>{audio_rate_sub}</tt:SampleRate>
                    <tt:Multicast>
                        <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                        <tt:Port>0</tt:Port>
                        <tt:TTL>1</tt:TTL>
                        <tt:AutoStart>false</tt:AutoStart>
                    </tt:Multicast>
                    <tt:SessionTimeout>PT60S</tt:SessionTimeout>
                </tt:AudioEncoderConfiguration>"""

        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetProfilesResponse>
            <trt:Profiles token="mainStream_{cam_id}" fixed="true">
                <tt:Name>mainStream</tt:Name>
                <tt:VideoSourceConfiguration token="VideoSource_{cam_id}">
                    <tt:Name>Main Video Source</tt:Name>
                    <tt:UseCount>{use_count}</tt:UseCount>
                    <tt:SourceToken>VideoSource_{cam_id}</tt:SourceToken>
                    <tt:Bounds x="0" y="0" width="{self.camera.main_width}" height="{self.camera.main_height}"/>
                </tt:VideoSourceConfiguration>
                {audio_src_main if getattr(self.camera, 'enable_audio', False) else ""}
                <tt:VideoEncoderConfiguration token="VideoEncoderMain_{cam_id}">
                    <tt:Name>Main Video Encoder</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:Encoding>H264</tt:Encoding>
                    <tt:Resolution>
                        <tt:Width>{self.camera.main_width}</tt:Width>
                        <tt:Height>{self.camera.main_height}</tt:Height>
                    </tt:Resolution>
                    <tt:Quality>5</tt:Quality>
                    <tt:RateControl>
                        <tt:FrameRateLimit>{self.camera.main_framerate}</tt:FrameRateLimit>
                        <tt:EncodingInterval>1</tt:EncodingInterval>
                        <tt:BitrateLimit>{main_bitrate}</tt:BitrateLimit>
                    </tt:RateControl>
                    <tt:H264>
                        <tt:GovLength>{self.camera.main_framerate}</tt:GovLength>
                        <tt:H264Profile>{main_profile}</tt:H264Profile>
                    </tt:H264>
                    <tt:Multicast>
                        <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                        <tt:Port>0</tt:Port>
                        <tt:TTL>1</tt:TTL>
                        <tt:AutoStart>false</tt:AutoStart>
                    </tt:Multicast>
                    <tt:SessionTimeout>PT60S</tt:SessionTimeout>
                </tt:VideoEncoderConfiguration>
                {audio_encoder_main if getattr(self.camera, 'enable_audio', False) else ""}
            </trt:Profiles>
        """
        
        if not getattr(self.camera, 'disable_substream', False):
            soap_response += f"""
            <trt:Profiles token="subStream_{cam_id}" fixed="true">
                <tt:Name>subStream</tt:Name>
                <tt:VideoSourceConfiguration token="VideoSource_{cam_id}">
                    <tt:Name>Sub Video Source</tt:Name>
                    <tt:UseCount>{use_count}</tt:UseCount>
                    <tt:SourceToken>VideoSource_{cam_id}</tt:SourceToken>
                    <tt:Bounds x="0" y="0" width="{self.camera.main_width}" height="{self.camera.main_height}"/>
                </tt:VideoSourceConfiguration>
                {audio_src_sub if getattr(self.camera, 'enable_audio', False) else ""}
                <tt:VideoEncoderConfiguration token="VideoEncoderSub_{cam_id}">
                    <tt:Name>Sub Video Encoder</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:Encoding>H264</tt:Encoding>
                    <tt:Resolution>
                        <tt:Width>{self.camera.sub_width}</tt:Width>
                        <tt:Height>{self.camera.sub_height}</tt:Height>
                    </tt:Resolution>
                    <tt:Quality>3</tt:Quality>
                    <tt:RateControl>
                        <tt:FrameRateLimit>{self.camera.sub_framerate}</tt:FrameRateLimit>
                        <tt:EncodingInterval>1</tt:EncodingInterval>
                        <tt:BitrateLimit>{sub_bitrate}</tt:BitrateLimit>
                    </tt:RateControl>
                    <tt:H264>
                        <tt:GovLength>{self.camera.sub_framerate}</tt:GovLength>
                        <tt:H264Profile>{sub_profile}</tt:H264Profile>
                    </tt:H264>
                    <tt:Multicast>
                        <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                        <tt:Port>0</tt:Port>
                        <tt:TTL>1</tt:TTL>
                        <tt:AutoStart>false</tt:AutoStart>
                    </tt:Multicast>
                    <tt:SessionTimeout>PT60S</tt:SessionTimeout>
                </tt:VideoEncoderConfiguration>
                {audio_encoder_sub if getattr(self.camera, 'enable_audio', False) else ""}
            </trt:Profiles>
            """
        
        soap_response += """
        </trt:GetProfilesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_stream_uri(self, local_ip):
        """Handle GetStreamUri request"""
        # Parse the SOAP request to determine which profile is being requested
        soap_body = request.data.decode('utf-8')
        
        # Check which profile token is requested
        stream_path = f"{self.camera.path_name}_main"  # Default to main stream
        if f'subStream_{self.camera.id}' in soap_body or 'subStream' in soap_body:
            stream_path = f"{self.camera.path_name}_sub"
        
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetStreamUriResponse>
            <trt:MediaUri>
                <tt:Uri>rtsp://{local_ip}:{self.camera.rtsp_port}/{stream_path}</tt:Uri>
                <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
                <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
                <tt:Timeout>PT60S</tt:Timeout>
            </trt:MediaUri>
        </trt:GetStreamUriResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_snapshot_uri(self, local_ip):
        """Handle GetSnapshotUri request"""
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetSnapshotUriResponse>
            <trt:MediaUri>
                <tt:Uri>http://{local_ip}:{self.camera.onvif_port}/onvif/snapshot</tt:Uri>
                <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
                <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
                <tt:Timeout>PT60S</tt:Timeout>
            </trt:MediaUri>
        </trt:GetSnapshotUriResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _get_device_wsdl(self):
        """Return device service WSDL"""
        local_ip = self.camera.get_effective_ip()
        
        wsdl = f"""<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
             xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
             xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap12/"
             targetNamespace="http://www.onvif.org/ver10/device/wsdl">
    <service name="DeviceService">
        <port name="DevicePort" binding="tds:DeviceBinding">
            <soap:address location="http://{local_ip}:{self.camera.onvif_port}/"/>
        </port>
    </service>
</definitions>"""
        return Response(wsdl, mimetype='text/xml')

    def _get_media_wsdl(self):
        """Return media service WSDL"""
        local_ip = self.camera.get_effective_ip()
        
        wsdl = f"""<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
             xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
             xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap12/"
             targetNamespace="http://www.onvif.org/ver10/media/wsdl">
    <service name="MediaService">
        <port name="MediaPort" binding="trt:MediaBinding">
            <soap:address location="http://{local_ip}:{self.camera.onvif_port}/onvif/media_service"/>
        </port>
    </service>
</definitions>"""
        return Response(wsdl, mimetype='text/xml')

    def _handle_get_video_sources(self):
        """Handle GetVideoSources request with unique tokens"""
        cam_id = self.camera.id
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoSourcesResponse>
            <trt:VideoSources token="VideoSource_{cam_id}">
                <tt:Framerate>{self.camera.main_framerate}</tt:Framerate>
                <tt:Resolution>
                    <tt:Width>{self.camera.main_width}</tt:Width>
                    <tt:Height>{self.camera.main_height}</tt:Height>
                </tt:Resolution>
            </trt:VideoSources>
        </trt:GetVideoSourcesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_audio_sources(self):
        """Handle GetAudioSources request with unique tokens"""
        cam_id = self.camera.id
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetAudioSourcesResponse>
            <trt:AudioSources token="AudioSource_{cam_id}">
                <tt:Channels>1</tt:Channels>
            </trt:AudioSources>
        </trt:GetAudioSourcesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_audio_encoder_configs(self):
        """Handle GetAudioEncoderConfigurations request"""
        cam_id = self.camera.id
        
        # Determine actual audio encoding for ONVIF reporting
        audio_enc, audio_bitrate, audio_rate = self._audio_advert('main')
        audio_enc_sub, audio_bitrate_sub, audio_rate_sub = self._audio_advert('sub')

        main_cfg = "" if not audio_enc else f"""
            <trt:Configurations token="AudioEncoder_Main_{cam_id}">
                <tt:Name>Main Audio Encoder</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:Encoding>{audio_enc}</tt:Encoding>
                <tt:Bitrate>{audio_bitrate}</tt:Bitrate>
                <tt:SampleRate>{audio_rate}</tt:SampleRate>
                <tt:Multicast>
                    <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                    <tt:Port>0</tt:Port>
                    <tt:TTL>1</tt:TTL>
                    <tt:AutoStart>false</tt:AutoStart>
                </tt:Multicast>
                <tt:SessionTimeout>PT60S</tt:SessionTimeout>
            </trt:Configurations>"""
        sub_cfg = "" if not audio_enc_sub else f"""
            <trt:Configurations token="AudioEncoder_Sub_{cam_id}">
                <tt:Name>Sub Audio Encoder</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:Encoding>{audio_enc_sub}</tt:Encoding>
                <tt:Bitrate>{audio_bitrate_sub}</tt:Bitrate>
                <tt:SampleRate>{audio_rate_sub}</tt:SampleRate>
                <tt:Multicast>
                    <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                    <tt:Port>0</tt:Port>
                    <tt:TTL>1</tt:TTL>
                    <tt:AutoStart>false</tt:AutoStart>
                </tt:Multicast>
                <tt:SessionTimeout>PT60S</tt:SessionTimeout>
            </trt:Configurations>"""

        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetAudioEncoderConfigurationsResponse>{main_cfg}{sub_cfg}
        </trt:GetAudioEncoderConfigurationsResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_audio_source_configs(self):
        """Handle GetAudioSourceConfigurations request"""
        cam_id = self.camera.id
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetAudioSourceConfigurationsResponse>
            <trt:Configurations token="AudioSourceConfig_Main_{cam_id}">
                <tt:Name>Main Audio Source</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:SourceToken>AudioSource_{cam_id}</tt:SourceToken>
            </trt:Configurations>
            <trt:Configurations token="AudioSourceConfig_Sub_{cam_id}">
                <tt:Name>Sub Audio Source</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:SourceToken>AudioSource_{cam_id}</tt:SourceToken>
            </trt:Configurations>
        </trt:GetAudioSourceConfigurationsResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_video_encoder_configs(self):
        """Handle GetVideoEncoderConfigurations request"""
        cam_id = self.camera.id
        main_bitrate, main_profile = self._video_advert('main')
        sub_bitrate, sub_profile = self._video_advert('sub')
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoEncoderConfigurationsResponse>
            <trt:Configurations token="VideoEncoderMain_{cam_id}">
                <tt:Name>Main Video Encoder</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:Encoding>H264</tt:Encoding>
                <tt:Resolution>
                    <tt:Width>{self.camera.main_width}</tt:Width>
                    <tt:Height>{self.camera.main_height}</tt:Height>
                </tt:Resolution>
                <tt:Quality>5</tt:Quality>
                <tt:RateControl>
                    <tt:FrameRateLimit>{self.camera.main_framerate}</tt:FrameRateLimit>
                    <tt:EncodingInterval>1</tt:EncodingInterval>
                    <tt:BitrateLimit>{main_bitrate}</tt:BitrateLimit>
                </tt:RateControl>
                <tt:H264>
                    <tt:GovLength>{self.camera.main_framerate}</tt:GovLength>
                    <tt:H264Profile>{main_profile}</tt:H264Profile>
                </tt:H264>
                <tt:Multicast>
                    <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                    <tt:Port>0</tt:Port>
                    <tt:TTL>1</tt:TTL>
                    <tt:AutoStart>false</tt:AutoStart>
                </tt:Multicast>
                <tt:SessionTimeout>PT60S</tt:SessionTimeout>
            </trt:Configurations>
            <trt:Configurations token="VideoEncoderSub_{cam_id}">
                <tt:Name>Sub Video Encoder</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:Encoding>H264</tt:Encoding>
                <tt:Resolution>
                    <tt:Width>{self.camera.sub_width}</tt:Width>
                    <tt:Height>{self.camera.sub_height}</tt:Height>
                </tt:Resolution>
                <tt:Quality>3</tt:Quality>
                <tt:RateControl>
                    <tt:FrameRateLimit>{self.camera.sub_framerate}</tt:FrameRateLimit>
                    <tt:EncodingInterval>1</tt:EncodingInterval>
                    <tt:BitrateLimit>{sub_bitrate}</tt:BitrateLimit>
                </tt:RateControl>
                <tt:H264>
                    <tt:GovLength>{self.camera.sub_framerate}</tt:GovLength>
                    <tt:H264Profile>{sub_profile}</tt:H264Profile>
                </tt:H264>
                <tt:Multicast>
                    <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                    <tt:Port>0</tt:Port>
                    <tt:TTL>1</tt:TTL>
                    <tt:AutoStart>false</tt:AutoStart>
                </tt:Multicast>
                <tt:SessionTimeout>PT60S</tt:SessionTimeout>
            </trt:Configurations>
        </trt:GetVideoEncoderConfigurationsResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_video_source_configs(self):
        """Handle GetVideoSourceConfigurations request"""
        cam_id = self.camera.id
        use_count = 2 if not getattr(self.camera, 'disable_substream', False) else 1
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoSourceConfigurationsResponse>
            <trt:Configurations token="VideoSource_{cam_id}">
                <tt:Name>Video Source</tt:Name>
                <tt:UseCount>{use_count}</tt:UseCount>
                <tt:SourceToken>VideoSource_{cam_id}</tt:SourceToken>
                <tt:Bounds x="0" y="0" width="{self.camera.main_width}" height="{self.camera.main_height}"/>
            </trt:Configurations>
        </trt:GetVideoSourceConfigurationsResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _soap_fault(self, subcode='ter:ActionNotSupported', reason='Action not supported'):
        """Return a standard ONVIF SOAP fault for unsupported/invalid requests."""
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:ter="http://www.onvif.org/ver10/error">
    <SOAP-ENV:Body>
        <SOAP-ENV:Fault>
            <SOAP-ENV:Code>
                <SOAP-ENV:Value>SOAP-ENV:Sender</SOAP-ENV:Value>
                <SOAP-ENV:Subcode>
                    <SOAP-ENV:Value>{subcode}</SOAP-ENV:Value>
                </SOAP-ENV:Subcode>
            </SOAP-ENV:Code>
            <SOAP-ENV:Reason>
                <SOAP-ENV:Text xml:lang="en">{reason}</SOAP-ENV:Text>
            </SOAP-ENV:Reason>
        </SOAP-ENV:Fault>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml', status=400)

    def _handle_empty_media_response(self, action):
        """Return an empty-but-valid response for list-type requests
        (e.g. audio queries when audio is disabled)."""
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:{action}Response></trt:{action}Response>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _requested_sub_profile(self, soap_body):
        """True if the request body references the sub stream profile/encoder."""
        cam_id = self.camera.id
        return (f'subStream_{cam_id}' in soap_body or 'subStream' in soap_body
                or f'VideoEncoderSub_{cam_id}' in soap_body or 'VideoEncoderSub' in soap_body)

    def _handle_get_profile(self):
        """Handle GetProfile (singular) — return ONLY the requested profile.

        Answering this with a two-profile GetProfilesResponse lets clients
        latch onto the wrong stream's resolution (UniFi Protect HD/4K
        classification flapping, issue #42).
        """
        soap_body = request.data.decode('utf-8')
        cam_id = self.camera.id
        want_sub = self._requested_sub_profile(soap_body)
        if want_sub and getattr(self.camera, 'disable_substream', False):
            return self._soap_fault('ter:InvalidArgVal', 'The requested profile token does not exist')

        use_count = 2 if not getattr(self.camera, 'disable_substream', False) else 1
        if want_sub:
            token, name = f"subStream_{cam_id}", "subStream"
            enc_token, enc_name = f"VideoEncoderSub_{cam_id}", "Sub Video Encoder"
            width, height = self.camera.sub_width, self.camera.sub_height
            framerate = self.camera.sub_framerate
            quality, (bitrate, h264_profile) = 3, self._video_advert('sub')
        else:
            token, name = f"mainStream_{cam_id}", "mainStream"
            enc_token, enc_name = f"VideoEncoderMain_{cam_id}", "Main Video Encoder"
            width, height = self.camera.main_width, self.camera.main_height
            framerate = self.camera.main_framerate
            quality, (bitrate, h264_profile) = 5, self._video_advert('main')

        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetProfileResponse>
            <trt:Profile token="{token}" fixed="true">
                <tt:Name>{name}</tt:Name>
                <tt:VideoSourceConfiguration token="VideoSource_{cam_id}">
                    <tt:Name>Video Source</tt:Name>
                    <tt:UseCount>{use_count}</tt:UseCount>
                    <tt:SourceToken>VideoSource_{cam_id}</tt:SourceToken>
                    <tt:Bounds x="0" y="0" width="{self.camera.main_width}" height="{self.camera.main_height}"/>
                </tt:VideoSourceConfiguration>
                <tt:VideoEncoderConfiguration token="{enc_token}">
                    <tt:Name>{enc_name}</tt:Name>
                    <tt:UseCount>1</tt:UseCount>
                    <tt:Encoding>H264</tt:Encoding>
                    <tt:Resolution>
                        <tt:Width>{width}</tt:Width>
                        <tt:Height>{height}</tt:Height>
                    </tt:Resolution>
                    <tt:Quality>{quality}</tt:Quality>
                    <tt:RateControl>
                        <tt:FrameRateLimit>{framerate}</tt:FrameRateLimit>
                        <tt:EncodingInterval>1</tt:EncodingInterval>
                        <tt:BitrateLimit>{bitrate}</tt:BitrateLimit>
                    </tt:RateControl>
                    <tt:H264>
                        <tt:GovLength>{framerate}</tt:GovLength>
                        <tt:H264Profile>{h264_profile}</tt:H264Profile>
                    </tt:H264>
                    <tt:Multicast>
                        <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                        <tt:Port>0</tt:Port>
                        <tt:TTL>1</tt:TTL>
                        <tt:AutoStart>false</tt:AutoStart>
                    </tt:Multicast>
                    <tt:SessionTimeout>PT60S</tt:SessionTimeout>
                </tt:VideoEncoderConfiguration>
            </trt:Profile>
        </trt:GetProfileResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_video_encoder_config(self):
        """Handle GetVideoEncoderConfiguration (singular, by token)"""
        soap_body = request.data.decode('utf-8')
        cam_id = self.camera.id
        if self._requested_sub_profile(soap_body):
            token, name = f"VideoEncoderSub_{cam_id}", "Sub Video Encoder"
            width, height = self.camera.sub_width, self.camera.sub_height
            framerate = self.camera.sub_framerate
            quality, (bitrate, h264_profile) = 3, self._video_advert('sub')
        else:
            token, name = f"VideoEncoderMain_{cam_id}", "Main Video Encoder"
            width, height = self.camera.main_width, self.camera.main_height
            framerate = self.camera.main_framerate
            quality, (bitrate, h264_profile) = 5, self._video_advert('main')

        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoEncoderConfigurationResponse>
            <trt:Configuration token="{token}">
                <tt:Name>{name}</tt:Name>
                <tt:UseCount>1</tt:UseCount>
                <tt:Encoding>H264</tt:Encoding>
                <tt:Resolution>
                    <tt:Width>{width}</tt:Width>
                    <tt:Height>{height}</tt:Height>
                </tt:Resolution>
                <tt:Quality>{quality}</tt:Quality>
                <tt:RateControl>
                    <tt:FrameRateLimit>{framerate}</tt:FrameRateLimit>
                    <tt:EncodingInterval>1</tt:EncodingInterval>
                    <tt:BitrateLimit>{bitrate}</tt:BitrateLimit>
                </tt:RateControl>
                <tt:H264>
                    <tt:GovLength>{framerate}</tt:GovLength>
                    <tt:H264Profile>{h264_profile}</tt:H264Profile>
                </tt:H264>
                <tt:Multicast>
                    <tt:Address><tt:Type>IPv4</tt:Type><tt:IPv4Address>0.0.0.0</tt:IPv4Address></tt:Address>
                    <tt:Port>0</tt:Port>
                    <tt:TTL>1</tt:TTL>
                    <tt:AutoStart>false</tt:AutoStart>
                </tt:Multicast>
                <tt:SessionTimeout>PT60S</tt:SessionTimeout>
            </trt:Configuration>
        </trt:GetVideoEncoderConfigurationResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_set_video_encoder_config_noop(self):
        """Accept SetVideoEncoderConfiguration without changing anything.

        The relayed stream cannot be re-encoded, so NVRs that try to apply
        their own settings (e.g. UniFi Protect) get a success response
        instead of a SOAP fault."""
        soap_response = """<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl">
    <SOAP-ENV:Body>
        <trt:SetVideoEncoderConfigurationResponse/>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_video_encoder_config_options(self):
        """Handle GetVideoEncoderConfigurationOptions request"""
        soap_body = request.data.decode('utf-8')
        cam_id = self.camera.id
        stream = 'main'  # advertise fixed values, like real cameras with non-editable encoders
        if self._requested_sub_profile(soap_body):
            resolutions = [(self.camera.sub_width, self.camera.sub_height)]
            max_fps = self.camera.sub_framerate
            stream = 'sub'
        elif f'VideoEncoderMain_{cam_id}' in soap_body or f'mainStream_{cam_id}' in soap_body:
            resolutions = [(self.camera.main_width, self.camera.main_height)]
            max_fps = self.camera.main_framerate
        else:
            # No token specified: advertise both streams' resolutions
            resolutions = [
                (self.camera.main_width, self.camera.main_height),
                (self.camera.sub_width, self.camera.sub_height),
            ]
            max_fps = max(self.camera.main_framerate, self.camera.sub_framerate)

        res_xml = "".join(
            f"""
                    <tt:ResolutionsAvailable>
                        <tt:Width>{w}</tt:Width>
                        <tt:Height>{h}</tt:Height>
                    </tt:ResolutionsAvailable>""" for w, h in resolutions
        )

        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoEncoderConfigurationOptionsResponse>
            <trt:Options>
                <tt:QualityRange>
                    <tt:Min>1</tt:Min>
                    <tt:Max>5</tt:Max>
                </tt:QualityRange>
                <tt:H264>{res_xml}
                    <tt:GovLengthRange>
                        <tt:Min>{max_fps}</tt:Min>
                        <tt:Max>{max_fps}</tt:Max>
                    </tt:GovLengthRange>
                    <tt:FrameRateRange>
                        <tt:Min>{max_fps}</tt:Min>
                        <tt:Max>{max_fps}</tt:Max>
                    </tt:FrameRateRange>
                    <tt:EncodingIntervalRange>
                        <tt:Min>1</tt:Min>
                        <tt:Max>1</tt:Max>
                    </tt:EncodingIntervalRange>
                    <tt:H264ProfilesSupported>{self._video_advert(stream)[1]}</tt:H264ProfilesSupported>
                </tt:H264>
            </trt:Options>
        </trt:GetVideoEncoderConfigurationOptionsResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_video_source_config(self):
        """Handle GetVideoSourceConfiguration (singular) — there is only one source."""
        cam_id = self.camera.id
        use_count = 2 if not getattr(self.camera, 'disable_substream', False) else 1
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoSourceConfigurationResponse>
            <trt:Configuration token="VideoSource_{cam_id}">
                <tt:Name>Video Source</tt:Name>
                <tt:UseCount>{use_count}</tt:UseCount>
                <tt:SourceToken>VideoSource_{cam_id}</tt:SourceToken>
                <tt:Bounds x="0" y="0" width="{self.camera.main_width}" height="{self.camera.main_height}"/>
            </trt:Configuration>
        </trt:GetVideoSourceConfigurationResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_video_source_config_options(self):
        """Handle GetVideoSourceConfigurationOptions — bounds are fixed to the source size."""
        cam_id = self.camera.id
        w, h = self.camera.main_width, self.camera.main_height
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <trt:GetVideoSourceConfigurationOptionsResponse>
            <trt:Options>
                <tt:BoundsRange>
                    <tt:XRange><tt:Min>0</tt:Min><tt:Max>0</tt:Max></tt:XRange>
                    <tt:YRange><tt:Min>0</tt:Min><tt:Max>0</tt:Max></tt:YRange>
                    <tt:WidthRange><tt:Min>{w}</tt:Min><tt:Max>{w}</tt:Max></tt:WidthRange>
                    <tt:HeightRange><tt:Min>{h}</tt:Min><tt:Max>{h}</tt:Max></tt:HeightRange>
                </tt:BoundsRange>
                <tt:VideoSourceTokensAvailable>VideoSource_{cam_id}</tt:VideoSourceTokensAvailable>
            </trt:Options>
        </trt:GetVideoSourceConfigurationOptionsResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_media_service_capabilities(self):
        """Handle GetServiceCapabilities on the media service"""
        max_profiles = 1 if getattr(self.camera, 'disable_substream', False) else 2
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:trt="http://www.onvif.org/ver10/media/wsdl">
    <SOAP-ENV:Body>
        <trt:GetServiceCapabilitiesResponse>
            <trt:Capabilities SnapshotUri="true" Rotation="false">
                <trt:ProfileCapabilities MaximumNumberOfProfiles="{max_profiles}"/>
                <trt:StreamingCapabilities RTPMulticast="false" RTP_TCP="true" RTP_RTSP_TCP="true"/>
            </trt:Capabilities>
        </trt:GetServiceCapabilitiesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_scopes(self):
        """Handle GetScopes request with unique device markers"""
        scopes = [
            "onvif://www.onvif.org/type/NetworkVideoTransmitter",
            f"onvif://www.onvif.org/name/{self.camera.name.replace(' ', '_')}",
            f"onvif://www.onvif.org/hardware/{self.camera.mac_address.replace(':', '').upper()}",
            f"onvif://www.onvif.org/location/Home"
        ]
        
        scope_xml = ""
        for s in scopes:
            scope_xml += f"""
            <tds:Scopes>
                <tt:ScopeDef>Fixed</tt:ScopeDef>
                <tt:ScopeItem>{s}</tt:ScopeItem>
            </tds:Scopes>"""

        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema">
    <SOAP-ENV:Body>
        <tds:GetScopesResponse>{scope_xml}
        </tds:GetScopesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        
        return Response(soap_response, mimetype='application/soap+xml')

    def _get_events_wsdl(self):
        """Return events service WSDL"""
        local_ip = self.camera.get_effective_ip()
        wsdl = f"""<?xml version="1.0" encoding="UTF-8"?>
<definitions xmlns="http://schemas.xmlsoap.org/wsdl/"
             xmlns:tev="http://www.onvif.org/ver10/events/wsdl"
             xmlns:soap="http://schemas.xmlsoap.org/wsdl/soap12/"
             targetNamespace="http://www.onvif.org/ver10/events/wsdl">
    <service name="EventsService">
        <port name="EventsPort" binding="tev:EventBinding">
            <soap:address location="http://{local_ip}:{self.camera.onvif_port}/onvif/events_service"/>
        </port>
    </service>
</definitions>"""
        return Response(wsdl, mimetype='text/xml')

    def _handle_create_pull_point_subscription(self, local_ip):
        import uuid
        sub_id = str(uuid.uuid4())
        client_ip = request.remote_addr
        sub = VirtualSubscription(sub_id, client_ip)
        with self._sub_lock:
            # Start the new subscriber from the current state of every known topic,
            # so a "motion cleared" sent just before a resubscribe isn't lost.
            for evt in self._event_state.values():
                init_evt = dict(evt)
                init_evt['property_op'] = 'Initialized'
                sub.put(init_evt)
            self.subscriptions[sub_id] = sub
        
        # Build subscription reference URL
        sub_ref = f"http://{local_ip}:{self.camera.onvif_port}/onvif/subscription/{sub_id}"
        
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:wsa="http://www.w3.org/2005/08/addressing"
                   xmlns:tet="http://www.onvif.org/ver10/events/wsdl">
    <SOAP-ENV:Header>
        <wsa:Action>http://www.onvif.org/ver10/events/wsdl/EventPortType/CreatePullPointSubscriptionResponse</wsa:Action>
    </SOAP-ENV:Header>
    <SOAP-ENV:Body>
        <tet:CreatePullPointSubscriptionResponse>
            <tet:SubscriptionReference>
                <wsa:Address>{sub_ref}</wsa:Address>
            </tet:SubscriptionReference>
            <tet:CurrentTime>{datetime.utcnow().isoformat()}Z</tet:CurrentTime>
            <tet:TerminationTime>{(datetime.utcnow() + timedelta(minutes=10)).isoformat()}Z</tet:TerminationTime>
        </tet:CreatePullPointSubscriptionResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_pull_messages(self, sub_id):
        import queue
        sub = self.subscriptions.get(sub_id)
        if not sub:
            return self._unknown_subscription_fault()
        
        sub.last_active = time.time()
        
        soap_body = request.data.decode('utf-8')
        timeout_seconds = 5
        try:
            if 'Timeout' in soap_body:
                import re
                match = re.search(r'Timeout[^>]*>PT(\d+)S', soap_body)
                if match:
                    timeout_seconds = int(match.group(1))
        except Exception:
            pass
            
        events = []
        try:
            evt = sub.queue.get(timeout=timeout_seconds)
            events.append(evt)
            while len(events) < 10:
                try:
                    events.append(sub.queue.get_nowait())
                except queue.Empty:
                    break
        except queue.Empty:
            pass
            
        messages_xml = ""
        cam_id = self.camera.id
        source_token = f"VideoSource_{cam_id}"
        
        for evt in events:
            from xml.sax.saxutils import escape
            
            # Normalize topic prefix (must start with tns1:)
            raw_topic = evt.get('topic', 'RuleEngine/CellMotionDetector/Motion')
            if not raw_topic.startswith('tns1:'):
                topic = f"tns1:{raw_topic}"
            else:
                topic = raw_topic
            topic = escape(topic)
            
            # Normalize value to standard boolean
            raw_val = str(evt.get('value', 'false')).lower().strip()
            if raw_val in ['true', '1', 'on', 'active']:
                val = 'true'
            else:
                val = 'false'
                
            # Normalize data property name depending on topic
            data_name = evt.get('data_name')
            if not data_name:
                if 'MotionAlarm' in topic or 'UserAlarm' in topic or 'VehicleAlarm' in topic or 'HumanShapeDetect' in topic or 'VehicleDetect' in topic or 'AnimalDetect' in topic or 'PackageDetect' in topic:
                    data_name = 'State'
                else:
                    data_name = 'IsMotion'
                
            timestamp = escape(evt.get('timestamp') or (datetime.utcnow().isoformat() + 'Z'))
            property_op = evt.get('property_op', 'Changed')
            if property_op not in ('Initialized', 'Changed', 'Deleted'):
                property_op = 'Changed'
            
            messages_xml += f"""<wsnt:NotificationMessage>
                <wsnt:Topic Dialect="http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet">{topic}</wsnt:Topic>
                <wsnt:Message>
                    <tt:Message UtcTime="{timestamp}" PropertyOperation="{property_op}">
                        <tt:Source>
                            <tt:SimpleItem Name="VideoSourceConfigurationToken" Value="{source_token}"/>
                        </tt:Source>
                        <tt:Data>
                            <tt:SimpleItem Name="{data_name}" Value="{val}"/>
                        </tt:Data>
                    </tt:Message>
                </wsnt:Message>
            </wsnt:NotificationMessage>"""
            
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:wsa="http://www.w3.org/2005/08/addressing"
                   xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2"
                   xmlns:tt="http://www.onvif.org/ver10/schema"
                   xmlns:tns1="http://www.onvif.org/ver10/topics"
                   xmlns:xs="http://www.w3.org/2001/XMLSchema">
    <SOAP-ENV:Header>
        <wsa:Action>http://www.onvif.org/ver10/events/wsdl/PullPointSubscription/PullMessagesResponse</wsa:Action>
    </SOAP-ENV:Header>
    <SOAP-ENV:Body>
        <tet:PullMessagesResponse xmlns:tet="http://www.onvif.org/ver10/events/wsdl">
            {messages_xml}
        </tet:PullMessagesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_unsubscribe(self, sub_id):
        with self._sub_lock:
            self.subscriptions.pop(sub_id, None)
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:wsa="http://www.w3.org/2005/08/addressing"
                   xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2">
    <SOAP-ENV:Header>
        <wsa:Action>http://docs.oasis-open.org/wsn/b-2/SubscriptionManager/UnsubscribeResponse</wsa:Action>
    </SOAP-ENV:Header>
    <SOAP-ENV:Body>
        <wsnt:UnsubscribeResponse/>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_renew_subscription(self, sub_id):
        sub = self.subscriptions.get(sub_id)
        if not sub:
            return self._unknown_subscription_fault()
        sub.last_active = time.time()
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:wsa="http://www.w3.org/2005/08/addressing"
                   xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2">
    <SOAP-ENV:Header>
        <wsa:Action>http://docs.oasis-open.org/wsn/b-2/SubscriptionManager/RenewResponse</wsa:Action>
    </SOAP-ENV:Header>
    <SOAP-ENV:Body>
        <wsnt:RenewResponse>
            <wsnt:TerminationTime>{(datetime.utcnow() + timedelta(minutes=10)).isoformat()}Z</wsnt:TerminationTime>
        </wsnt:RenewResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_event_properties(self):
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tet="http://www.onvif.org/ver10/events/wsdl"
                   xmlns:tt="http://www.onvif.org/ver10/schema"
                   xmlns:xs="http://www.w3.org/2001/XMLSchema">
    <SOAP-ENV:Body>
        <tet:GetEventPropertiesResponse>
            <tet:TopicNamespaceLocation>http://www.onvif.org/onvif/ver10/topics/topicns.xml</tet:TopicNamespaceLocation>
            <tet:TopicExpressionDialect>http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet</tet:TopicExpressionDialect>
            <tet:MessageContentFilterDialect>http://www.onvif.org/ver10/tev/messageContentFilter/ItemFilter</tet:MessageContentFilterDialect>
            <tet:MessageContentSchemaLocation>http://www.onvif.org/ver10/schema/onvif.xsd</tet:MessageContentSchemaLocation>
            <tet:TopicSet>
                <tt:VideoSource xmlns:tt="http://www.onvif.org/ver10/schema">
                    <tt:MotionAlarm tt:UserLevel="User">
                        <tt:MessageDescription IsProperty="true">
                            <tt:Source>
                                <tt:SimpleItemDescription Name="VideoSourceConfigurationToken" Type="tt:ReferenceToken"/>
                            </tt:Source>
                            <tt:Data>
                                <tt:SimpleItemDescription Name="State" Type="xs:boolean"/>
                            </tt:Data>
                        </tt:MessageDescription>
                    </tt:MotionAlarm>
                </tt:VideoSource>
                <tt:RuleEngine xmlns:tt="http://www.onvif.org/ver10/schema">
                    <tt:CellMotionDetector tt:UserLevel="User">
                        <tt:Motion tt:UserLevel="User">
                            <tt:MessageDescription IsProperty="true">
                                <tt:Source>
                                    <tt:SimpleItemDescription Name="VideoSourceConfigurationToken" Type="tt:ReferenceToken"/>
                                    <tt:SimpleItemDescription Name="VideoAnalyticsConfigurationToken" Type="tt:ReferenceToken"/>
                                    <tt:SimpleItemDescription Name="Rule" Type="xs:string"/>
                                </tt:Source>
                                <tt:Data>
                                    <tt:SimpleItemDescription Name="IsMotion" Type="xs:boolean"/>
                                </tt:Data>
                            </tt:MessageDescription>
                        </tt:Motion>
                    </tt:CellMotionDetector>
                </tt:RuleEngine>
            </tet:TopicSet>
        </tet:GetEventPropertiesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')

    def _handle_get_event_service_capabilities(self):
        soap_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://www.w3.org/2003/05/soap-envelope"
                   xmlns:tet="http://www.onvif.org/ver10/events/wsdl">
    <SOAP-ENV:Body>
        <tet:GetServiceCapabilitiesResponse>
            <tet:Capabilities PullPointSupport="true" SubscriptionPolicySupport="false" WSSubscriptionPolicySupport="false"/>
        </tet:GetServiceCapabilitiesResponse>
    </SOAP-ENV:Body>
</SOAP-ENV:Envelope>"""
        return Response(soap_response, mimetype='application/soap+xml')
