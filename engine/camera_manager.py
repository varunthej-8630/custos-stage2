import cv2
import os
import time
import json
import threading
import numpy as np
from collections import deque
from config import settings as config
from config.logger import logger
from engine.detector import ObjectDetector
from engine.tracker import PersonTracker
from engine.zone_monitor import ZoneMonitor
from engine.risk_engine import RiskEngine
from web.database import get_db_connection

# Frame differencing motion threshold (0.5% of frame pixels changed)
MOTION_PIXEL_THRESHOLD = 0.005 

class CameraWorker(threading.Thread):
    def __init__(self, camera_id, name, source):
        super().__init__(daemon=True)
        self.camera_id = camera_id
        self.camera_name = name
        self.source = source
        self.running = True
        self.cap = None
        
        # Latest MJPEG frame
        self.latest_frame = None
        self.frame_lock = threading.Lock()
        
        # Workers instances (isolated per camera)
        self.detector = None  # Loaded lazily inside thread to avoid thread context lockups
        self.tracker = PersonTracker()
        self.zone_monitor = ZoneMonitor()
        self.risk_engine = RiskEngine()
        
        # Dynamic frames states
        self.zones = []
        self.zone_types = []
        self.monitoring = True
        
        # Metrics
        self.fps = 0.0
        self.fps_timer = time.time()
        self.frame_count = 0
        
        # Shared alert history and queue
        self.alert_history = deque(maxlen=50)

    def load_zones_from_db(self):
        """Loads coordinates and types for this camera from the SQLite DB."""
        conn = get_db_connection()
        try:
            cursor = conn.execute(
                "SELECT coordinates, zone_type FROM zones WHERE camera_id = ?",
                (self.camera_id,)
            )
            rows = cursor.fetchall()
            zones = []
            types = []
            for r in rows:
                try:
                    coords = json.loads(r['coordinates']) # expecting [x1, y1, x2, y2]
                    zones.append(coords)
                    types.append(r['zone_type'])
                except Exception as ex:
                    logger.error("[CAMERA-%d] Error parsing zones coordinates: %s", self.camera_id, ex)
            
            self.zones = zones
            self.zone_types = types
        except Exception as e:
            logger.error("[CAMERA-%d] Failed to load zones from DB: %s", self.camera_id, e)
        finally:
            conn.close()

    def run(self):
        global MOTION_PIXEL_THRESHOLD
        
        logger.info("[CAMERA-%d] Worker thread starting for %s (Source: %s)", self.camera_id, self.camera_name, self.source)
        
        def open_camera(src):
            try:
                # If source is an integer digit, parse it
                if str(src).isdigit():
                    src = int(src)
                import platform
                if platform.system() == 'Windows':
                    cap = cv2.VideoCapture(src, cv2.CAP_DSHOW)
                    if cap.isOpened():
                        ret, _ = cap.read()
                        if ret:
                            return cap
                        cap.release()
                return cv2.VideoCapture(src)
            except Exception as e:
                logger.error("[CAMERA-%d] Failed to open source %s: %s", self.camera_id, src, e)
                return None

        # Load detector lazily in thread
        self.detector = ObjectDetector()
        
        # Load zones
        self.load_zones_from_db()
        
        # Open source
        self.cap = open_camera(self.source)
        if not self.cap or not self.cap.isOpened():
            logger.error("[CAMERA-%d] Could not open camera source: %s", self.camera_id, self.source)
        
        # Discard warmup frames
        if self.cap and self.cap.isOpened():
            for _ in range(min(10, config.CAMERA_WARMUP_FRAMES)):
                self.cap.read()

        prev_gray = None
        last_dets = []
        ref_set = False
        fail_count = 0
        
        pretamper_buf = deque(maxlen=int(config.TAMPER_BUFFER_SEC * 15))
        tamper_active = False
        
        from web.alert_manager import get_alert_manager
        alert_manager = get_alert_manager()

        while self.running:
            if not self.cap or not self.cap.isOpened():
                fail_count += 1
                time.sleep(3.0)
                logger.info("[CAMERA-%d] Attempting to reconnect...", self.camera_id)
                self.cap = open_camera(self.source)
                continue
                
            ret, frame = self.cap.read()
            if not ret:
                fail_count += 1
                time.sleep(0.1)
                if fail_count >= 30:
                    logger.warning("[CAMERA-%d] Feed lost. Releasing stream.", self.camera_id)
                    self.cap.release()
                    self.cap = None
                continue
            
            fail_count = 0
            self.frame_count += 1
            pretamper_buf.append(frame.copy())
            
            # FPS calculation
            if self.frame_count % 30 == 0:
                self.fps = 30 / max(time.time() - self.fps_timer, 0.01)
                self.fps_timer = time.time()

            # ── MOTION GATING DETECTION (Frame-differencing) ──
            # Lower-overhead: convert to gray and compare to previous frame
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.GaussianBlur(gray, (21, 21), 0)
            
            has_motion = False
            if prev_gray is not None:
                diff = cv2.absdiff(prev_gray, gray)
                thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)[1]
                thresh = cv2.dilate(thresh, None, iterations=2)
                
                # Check percentage of changed pixels
                motion_pixels = np.sum(thresh == 255)
                total_pixels = thresh.shape[0] * thresh.shape[1]
                ratio = motion_pixels / total_pixels
                
                if ratio > MOTION_PIXEL_THRESHOLD:
                    has_motion = True
            else:
                has_motion = True
                
            prev_gray = gray
            
            # Run YOLO detector with throttling:
            # - If there is motion: run every FRAME_SKIP
            # - If no motion: run once every 45 frames as a safety fallback
            run_yolo = False
            if has_motion:
                if self.frame_count % config.FRAME_SKIP == 0:
                    run_yolo = True
            else:
                if self.frame_count % 45 == 0:
                    run_yolo = True
            
            # Set reference frame for ZoneMonitor if not set
            if self.zones and not ref_set:
                self.zone_monitor.set_reference(frame, self.zones)
                ref_set = True
                
            # Process detections
            if run_yolo:
                last_dets = self.detector.detect(frame)
                
            # Draw zones and monitor events
            display = frame.copy()
            # Disable backend zone drawing to avoid mirrored text in frontend

            person_events = []
            any_tamper = False
            
            if self.monitoring and self.zones:
                tracked = self.tracker.update(last_dets)
                
                # Check zones collision using foot points
                for p in tracked:
                    in_zone = False
                    zone_idx = -1
                    for i, zone in enumerate(self.zones):
                        if self.tracker.is_person_in_zone(p['foot_x'], p['foot_y'], zone, box=p['box']):
                            in_zone = True
                            zone_idx = i
                            break
                    self.tracker.update_zone_state(p['track_id'], in_zone)
                    t_data = self.tracker.tracks.get(p['track_id'], {})
                    person_events.append({
                        'track_id': p['track_id'], 'in_zone': in_zone, 'zone_index': zone_idx,
                        'dwell_time': t_data.get('zone_total_time', 0), 'visit_count': p['visit_count'],
                        'is_crouching': p['is_crouching'], 'is_pacing': p['is_pacing'], 'is_frozen': p['is_frozen'],
                        'is_erratic': p['is_erratic'], 'is_running': p['is_running'], 'movement': p['movement']
                    })
                
                occupied = {e['zone_index'] for e in person_events if e['in_zone']}
                tamper_results = self.zone_monitor.update(frame, self.zones, occupied_zones=occupied)
                any_tamper = any(v['occluded'] for v in tamper_results.values())
                
                if any_tamper and not tamper_active:
                    tamper_active = True
                    clip_ts = time.strftime('%H:%M:%S')
                    # Save pretamper clip
                    res = self._save_pretamper_clip(list(pretamper_buf))
                    clip_path, clip_name = res if res else (None, None)
                    
                    alert_manager.send_tamper_alert(self.camera_id, pre_tamper_clip_path=clip_path)
                    
                    self.alert_history.appendleft({
                        'time': clip_ts, 'score': 100, 'events': ['CAMERA TAMPERED!'],
                        'zone': -1, 'snapshot': '', 'clip': clip_name or '', 'resolved': False
                    })
                    CameraManager.trigger_socket_event('tamper', {
                        'camera_id': self.camera_id, 'time': clip_ts, 'clip': clip_name or ''
                    })
                elif not any_tamper:
                    tamper_active = False

                if self.frame_count % 60 == 0:
                    self.risk_engine.auto_check_mode()
                
                zone_type_map = {i: self.zone_types[i] for i in range(len(self.zone_types))}
                score = self.risk_engine.update(person_events, zone_types=zone_type_map, tamper=any_tamper)
                
                # Check and trigger alerts
                alert_fired = alert_manager.check_and_send(self.camera_id, frame, score, self.risk_engine, self.zones)
                
                if alert_fired:
                    # Capture latest alert snapshot name
                    snap_file = ''
                    if os.path.exists(config.SNAPSHOT_DIR):
                        snaps = sorted([f for f in os.listdir(config.SNAPSHOT_DIR) if f.startswith(f'alert_cam{self.camera_id}_') and f.endswith('.jpg')])
                        if snaps:
                            snap_file = snaps[-1]
                    
                    # Store alert
                    alert_data = {
                        'time': time.strftime('%H:%M:%S'), 'score': round(score),
                        'events': list(self.risk_engine.event_log), 'zone': self._dominant_zone(person_events),
                        'snapshot': snap_file, 'clip': '', 'resolved': False
                    }
                    if not any(a['time'] == alert_data['time'] for a in self.alert_history):
                        self.alert_history.appendleft(alert_data)
                
                # Update visual display with risk score bar
                h_f, w_f = display.shape[:2]
                sc_col = (80, 255, 100) if score < 40 else (0, 200, 255) if score < 70 else (50, 50, 255)
                fill = int(w_f * score / 100)
                cv2.rectangle(display, (0, h_f - 4), (w_f, h_f), (20, 20, 20), -1)
                cv2.rectangle(display, (0, h_f - 4), (fill, h_f), sc_col, -1)
                
                # Emit periodic risk updates via SocketIO
                if self.frame_count % 6 == 0:
                    CameraManager.trigger_socket_event('risk_update', {
                        'camera_id': self.camera_id,
                        'score': round(score, 1),
                        'mode': self.risk_engine.mode,
                        'persons': len(tracked),
                        'in_zone': sum(1 for e in person_events if e['in_zone']),
                        'alert_active': self.risk_engine.should_alert(),
                        'tamper': any_tamper,
                        'fps': round(self.fps, 1),
                        'event_log': list(self.risk_engine.event_log),
                        'alerts': list(self.alert_history),
                        'cam_w': w_f,
                        'cam_h': h_f
                    })
            
            # Encode frame to MJPEG JPEG byte array
            _, jpeg = cv2.imencode('.jpg', display, [cv2.IMWRITE_JPEG_QUALITY, 70])
            with self.frame_lock:
                self.latest_frame = jpeg.tobytes()
                
            time.sleep(0.01) # Avoid 100% thread locking

        if self.cap:
            self.cap.release()

    def _dominant_zone(self, person_events):
        for e in person_events:
            if e['in_zone'] and e['zone_index'] >= 0:
                return e['zone_index']
        return -1

    def _save_pretamper_clip(self, buffer, fps=15):
        os.makedirs(config.SNAPSHOT_DIR, exist_ok=True)
        if not buffer:
            return None
        ts = time.strftime('%Y%m%d_%H%M%S')
        fname = f'pretamper_cam{self.camera_id}_{ts}.mp4'
        path = os.path.join(config.SNAPSHOT_DIR, fname)
        h, w = buffer[0].shape[:2]
        writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*'mp4v'), fps, (w, h))
        for f in buffer:
            writer.write(f)
        writer.release()
        logger.info("[CAMERA-%d] Pre-tamper clip saved: %s", self.camera_id, path)
        return path, fname

    def stop(self):
        self.running = False


class CameraManager:
    """Manages the lifecycle of active camera workers."""
    _workers = {}
    _callback = None
    _lock = threading.Lock()

    @classmethod
    def register_callback(cls, callback):
        """Registers callback to bubble up event updates to Flask SocketIO."""
        cls._callback = callback

    @classmethod
    def trigger_socket_event(cls, event_name, data):
        """Triggers the registered SocketIO callback securely."""
        if cls._callback:
            try:
                cls._callback(event_name, data)
            except Exception as e:
                logger.error("[CAMERA_MANAGER] Socket callback dispatch failed: %s", e)

    @classmethod
    def start_all_cameras(cls):
        """Loads and spawns worker threads for all active cameras in the SQLite database."""
        with cls._lock:
            # Stop existing workers if any
            cls.stop_all_cameras()
            
            conn = get_db_connection()
            try:
                cursor = conn.execute("SELECT id, name, source FROM cameras WHERE is_active = 1")
                rows = cursor.fetchall()
                for r in rows:
                    cam_id = r['id']
                    name = r['name']
                    source = r['source']
                    
                    worker = CameraWorker(cam_id, name, source)
                    worker.start()
                    cls._workers[cam_id] = worker
                logger.info("[CAMERA_MANAGER] Successfully spawned %d camera worker threads.", len(cls._workers))
            except Exception as e:
                logger.error("[CAMERA_MANAGER] Error launching camera threads: %s", e, exc_info=True)
            finally:
                conn.close()

    @classmethod
    def stop_all_cameras(cls):
        """Safely shuts down all camera workers."""
        for cam_id, worker in list(cls._workers.items()):
            worker.stop()
            worker.join(timeout=2.0)
            logger.info("[CAMERA_MANAGER] Camera %d worker thread stopped.", cam_id)
        cls._workers.clear()

    @classmethod
    def get_worker(cls, camera_id) -> CameraWorker:
        """Returns the CameraWorker thread object for the specified ID."""
        return cls._workers.get(camera_id)

    @classmethod
    def get_active_workers(cls):
        """Returns the dictionary of all currently active workers."""
        return cls._workers

    @classmethod
    def restart_camera(cls, camera_id):
        """Restarts a specific camera worker."""
        with cls._lock:
            worker = cls._workers.get(camera_id)
            if worker:
                worker.stop()
                worker.join(timeout=2.0)
                
            conn = get_db_connection()
            try:
                cursor = conn.execute("SELECT id, name, source FROM cameras WHERE id = ? AND is_active = 1", (camera_id,))
                row = cursor.fetchone()
                if row:
                    new_worker = CameraWorker(row['id'], row['name'], row['source'])
                    new_worker.start()
                    cls._workers[camera_id] = new_worker
                    logger.info("[CAMERA_MANAGER] Camera %d worker thread restarted.", camera_id)
            except Exception as e:
                logger.error("[CAMERA_MANAGER] Failed to restart camera %d: %s", camera_id, e)
            finally:
                conn.close()
