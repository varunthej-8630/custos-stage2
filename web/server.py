import cv2
import time
import os
import threading
import json
import numpy as np
from datetime import datetime
from flask import Flask, Response, render_template_string, jsonify, redirect, request, make_response
from flask_socketio import SocketIO
from authlib.integrations.flask_client import OAuth

# Suppress OpenCV MSMF warning spam
os.environ['OPENCV_VIDEOIO_PRIORITY_MSMF'] = '0'
os.environ['OPENCV_LOG_LEVEL'] = 'ERROR'

from config import settings as config
from config.logger import logger
from web.database import init_db, get_db_connection, log_audit, start_retention_thread
from web.auth import hash_password, check_password, generate_token, verify_token, check_admin_whitelist, require_role
from engine.camera_manager import CameraManager

# Initialize SQLite tables and seed Admin
init_db()

# Start background evidence retention cleaner (30 days)
start_retention_thread(interval_hours=24, retention_days=30)

app = Flask(__name__)
app.secret_key = os.getenv('CUSTOS_SECRET', 'custos_dev_secret_change_me')

# Trust standard reverse proxy headers (e.g. Caddy) for scheme and hosts
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

# SocketIO setup
socket = SocketIO(app, cors_allowed_origins='*', async_mode='threading', ping_timeout=20, ping_interval=10)

# Connect camera manager callback to SocketIO
CameraManager.register_callback(lambda event, data: socket.emit(event, data))

# Start all active camera worker threads
CameraManager.start_all_cameras()

# Google OAuth Setup
oauth = OAuth(app)
google = oauth.register(
    name='google',
    client_id=os.getenv('GOOGLE_CLIENT_ID', 'dummy_id'),
    client_secret=os.getenv('GOOGLE_CLIENT_SECRET', 'dummy_secret'),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)

# ── AUTHENTICATION & LOGIN ROUTES ────────────────────────────
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        
        conn = get_db_connection()
        try:
            cursor = conn.execute("SELECT * FROM users WHERE username = ?", (username,))
            user = cursor.fetchone()
            
            if user and check_password(password, user['password_hash']):
                # Issue JWT token
                token = generate_token(user['id'], user['username'], user['role'])
                
                # Create cookie response redirecting to dashboard
                resp = make_response(redirect('/'))
                resp.set_cookie('access_token', token, httponly=True, samesite='Strict', max_age=24*3600)
                
                log_audit(user['id'], user['username'], "LOGIN", "Successfully logged into dashboard.")
                logger.info("[AUTH] User '%s' logged in successfully with role '%s'.", username, user['role'])
                return resp
            
            logger.warning("[AUTH] Failed login attempt for user '%s'.", username)
            return render_template_string(LOGIN_HTML, error='Invalid credentials', success='', active_tab='login')
        except Exception as e:
            logger.error("[AUTH] Login error: %s", e)
            return render_template_string(LOGIN_HTML, error='Internal server error', success='', active_tab='login')
        finally:
            conn.close()
            
    return render_template_string(LOGIN_HTML, error='', success='', active_tab='login')

@app.route('/signup', methods=['POST'])
def signup():
    username = request.form.get('username')
    password = request.form.get('password')
    confirm_password = request.form.get('confirm_password')
    
    if not username or not password or not confirm_password:
        return render_template_string(LOGIN_HTML, error='Missing fields', success='', active_tab='signup')
        
    if password != confirm_password:
        return render_template_string(LOGIN_HTML, error='Passwords do not match', success='', active_tab='signup')
        
    conn = get_db_connection()
    try:
        # Check if user already exists
        cursor = conn.execute("SELECT * FROM users WHERE username = ?", (username,))
        if cursor.fetchone():
            return render_template_string(LOGIN_HTML, error='Username already exists', success='', active_tab='signup')
            
        # Hash password and save with 'Viewer' role by default
        pwd_hash = hash_password(password)
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'Viewer')",
            (username, pwd_hash)
        )
        conn.commit()
        
        logger.info("[AUTH] User '%s' signed up successfully with 'Viewer' role.", username)
        return render_template_string(LOGIN_HTML, success='Account created! Promoting to Viewer. Please log in.', error='', active_tab='login')
    except Exception as e:
        logger.error("[AUTH] Signup error: %s", e)
        return render_template_string(LOGIN_HTML, error='Internal server error', success='', active_tab='signup')
    finally:
        conn.close()

@app.route('/login/google')
def login_google():
    redirect_uri = request.url_root.rstrip('/') + '/auth/callback'
    return google.authorize_redirect(redirect_uri)

@app.route('/auth/callback')
def auth_callback():
    try:
        token = google.authorize_access_token()
        user_info = token.get('userinfo')
        if not user_info or not user_info.get('email'):
            return render_template_string(LOGIN_HTML, error='OAuth failed to retrieve email.', success='', active_tab='login')
            
        email = user_info.get('email')
        name = user_info.get('name', email)
        
        # Check admin whitelist
        role = check_admin_whitelist(email)
        
        conn = get_db_connection()
        try:
            # Check if user already exists
            cursor = conn.execute("SELECT * FROM users WHERE username = ?", (email,))
            user = cursor.fetchone()
            
            if not user:
                # Register new OAuth user dynamically
                conn.execute(
                    "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                    (email, 'oauth_user_no_password', role)
                )
                conn.commit()
                cursor = conn.execute("SELECT * FROM users WHERE username = ?", (email,))
                user = cursor.fetchone()
            else:
                # Update role if whitelist status changed
                if user['role'] != role:
                    conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, user['id']))
                    conn.commit()
                    cursor = conn.execute("SELECT * FROM users WHERE username = ?", (email,))
                    user = cursor.fetchone()
                
            token = generate_token(user['id'], user['username'], user['role'])
            
            resp = make_response(redirect('/'))
            resp.set_cookie('access_token', token, httponly=True, samesite='Strict', max_age=24*3600)
            
            log_audit(user['id'], user['username'], "LOGIN_OAUTH", f"Google logged in. Role: {role}")
            logger.info("[AUTH] Google Login Successful: %s (Role: %s)", email, role)
            return resp
        finally:
            conn.close()
            
    except Exception as e:
        logger.error("[AUTH] Google Sign-In error: %s", e)
        return render_template_string(LOGIN_HTML, error='Google Sign-In failed.', success='', active_tab='login')

@app.route('/logout')
def logout():
    # Clear cookies and redirect
    resp = make_response(redirect('/login'))
    resp.delete_cookie('access_token')
    return resp


# ── ROOT ROUTE (DASHBOARD) ───────────────────────────────────
@app.route('/')
def index():
    # Manual verification to redirect to /login rather than 401 JSON
    token = request.cookies.get('access_token')
    payload = verify_token(token) if token else None
    if not payload:
        return redirect('/login')
        
    p = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'frontend', 'index.html')
    if os.path.exists(p):
        with open(p, 'r', encoding='utf-8') as f:
            return f.read()
    return "Frontend index.html not found.", 404

# ── REST API ENDPOINTS ────────────────────────────────────────
@app.route('/api/user_info')
def user_info():
    """Returns the currently authenticated user's profile and role."""
    token = request.cookies.get('access_token')
    payload = verify_token(token) if token else None
    if not payload:
        return jsonify({'error': 'Unauthorized'}), 401
    return jsonify({
        'username': payload['username'],
        'role': payload['role']
    })

@app.route('/api/get_zones/<int:camera_id>')
@require_role('Admin', 'Operator', 'Viewer')
def get_zones(camera_id):
    """Retrieves zones persistent configuration for a specific camera."""
    conn = get_db_connection()
    try:
        cursor = conn.execute("SELECT coordinates, zone_type FROM zones WHERE camera_id = ?", (camera_id,))
        rows = cursor.fetchall()
        zones = []
        for r in rows:
            zones.append({
                'coordinates': json.loads(r['coordinates']),
                'zone_type': r['zone_type']
            })
        return jsonify({'zones': zones})
    except Exception as e:
        logger.error("[SERVER] Error getting zones: %s", e)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/video_feed/<int:camera_id>')
def video_feed(camera_id):
    """Dynamic multipart MJPEG stream endpoint for a specific camera."""
    def generate():
        while True:
            worker = CameraManager.get_worker(camera_id)
            frame = worker.latest_frame if worker else None
            if frame:
                yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + frame + b'\r\n'
            else:
                # Keep connection alive with simple blank frame during disconnect
                blank = cv2.imencode('.jpg', cv2.imread('data/snapshots/placeholder.jpg') if os.path.exists('data/snapshots/placeholder.jpg') else np.zeros((480, 640, 3), dtype=np.uint8))[1].tobytes()
                yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + blank + b'\r\n'
            time.sleep(0.04) # target ~25 FPS
            
    return Response(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route('/list_cameras')
@require_role('Admin', 'Operator', 'Viewer')
def list_cameras():
    """Lists all cameras from the SQLite database."""
    conn = get_db_connection()
    try:
        cursor = conn.execute("SELECT id, name, source, is_active FROM cameras")
        rows = cursor.fetchall()
        cameras = []
        for r in rows:
            # Map index type
            icon = '💻' if r['source'] == '0' else '📷'
            sub = f"Source: {r['source']}"
            cameras.append({
                'id': r['id'],
                'index': r['id'], # index alias for frontend app.js
                'name': r['name'],
                'source': r['source'],
                'is_active': r['is_active'],
                'icon': icon,
                'sub': sub
            })
        return jsonify({'cameras': cameras})
    finally:
        conn.close()

@app.route('/list_evidence')
@require_role('Admin', 'Operator', 'Viewer')
def list_evidence():
    """Retrieves list of evidence from snapshots and recordings folder."""
    d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), config.SNAPSHOT_DIR)
    files = []
    if os.path.exists(d):
        for f in sorted(os.listdir(d), reverse=True):
            if f.endswith(('.jpg', '.mp4')):
                files.append({'name': f})
    return jsonify({'files': files})

@app.route('/alerts_history')
@require_role('Admin', 'Operator', 'Viewer')
def alerts_history():
    """Retrieves structured, persistent history of all alerts from the database."""
    conn = get_db_connection()
    try:
        cursor = conn.execute(
            """SELECT a.id, a.camera_id, c.name as camera_name, a.timestamp, a.score, a.event_log, a.snapshot_path, a.clip_path, a.resolved
               FROM alerts a JOIN cameras c ON a.camera_id = c.id ORDER BY a.id DESC LIMIT 100"""
        )
        rows = cursor.fetchall()
        alerts = []
        for r in rows:
            alerts.append({
                'id': r['id'],
                'camera_id': r['camera_id'],
                'camera_name': r['camera_name'],
                'time': r['timestamp'].split(' ')[1] if ' ' in r['timestamp'] else r['timestamp'],
                'date': r['timestamp'].split(' ')[0] if ' ' in r['timestamp'] else '',
                'score': r['score'],
                'events': json.loads(r['event_log']) if r['event_log'] else [],
                'snapshot': r['snapshot_path'],
                'clip': r['clip_path'],
                'resolved': bool(r['resolved'])
            })
        return jsonify({'alerts': alerts})
    finally:
        conn.close()

@app.route('/snapshots/<path:filename>')
@require_role('Admin', 'Operator', 'Viewer')
def serve_snapshot(filename):
    from flask import send_from_directory
    d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), config.SNAPSHOT_DIR)
    return send_from_directory(d, filename, conditional=True)

# ── ADMIN API ENDPOINTS (RBAC LOCKED) ──────────────────────────
@app.route('/admin/add_camera', methods=['POST'])
@require_role('Admin')
def add_camera():
    name = request.json.get('name')
    source = request.json.get('source')
    if not name or not source:
        return jsonify({'error': 'Missing fields.'}), 400
        
    conn = get_db_connection()
    try:
        conn.execute("INSERT INTO cameras (name, source, is_active) VALUES (?, ?, 1)", (name, source))
        conn.commit()
        
        # Get new camera ID and start it
        cursor = conn.execute("SELECT id FROM cameras WHERE source = ?", (source,))
        cam_id = cursor.fetchone()['id']
        CameraManager.restart_camera(cam_id)
        
        log_audit(getattr(request, 'user', {}).get('sub'), getattr(request, 'user', {}).get('username'), "ADD_CAMERA", f"Added camera: {name} (source: {source})")
        return jsonify({'status': 'ok', 'camera_id': cam_id})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/admin/delete_camera/<int:camera_id>', methods=['POST'])
@require_role('Admin')
def delete_camera(camera_id):
    conn = get_db_connection()
    try:
        # Stop worker first
        worker = CameraManager.get_worker(camera_id)
        if worker:
            worker.stop()
            worker.join(timeout=2.0)
            
        conn.execute("DELETE FROM cameras WHERE id = ?", (camera_id,))
        conn.commit()
        
        log_audit(getattr(request, 'user', {}).get('sub'), getattr(request, 'user', {}).get('username'), "DELETE_CAMERA", f"Deleted camera ID: {camera_id}")
        return jsonify({'status': 'ok'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

@app.route('/admin/dismiss_alert/<int:alert_id>', methods=['POST'])
@require_role('Admin', 'Operator')
def dismiss_alert(alert_id):
    """Dismisses (resolves) an alert."""
    conn = get_db_connection()
    try:
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        username = getattr(request, 'user', {}).get('username', 'unknown')
        conn.execute(
            "UPDATE alerts SET resolved = 1, resolved_at = ?, resolved_by = ? WHERE id = ?",
            (now_str, username, alert_id)
        )
        conn.commit()
        
        # Alert resolved socket push
        socket.emit('alert_resolved', {'alert_id': alert_id})
        
        log_audit(getattr(request, 'user', {}).get('sub'), getattr(request, 'user', {}).get('username'), "RESOLVE_ALERT", f"Resolved alert ID: {alert_id}")
        return jsonify({'status': 'ok'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

# ── SOCKET.IO HANDLERS ───────────────────────────────────────
@socket.on('connect')
def on_connect():
    """Authenticates SocketIO connection using cookie JWT."""
    # SocketIO provides request.cookies in context
    token = request.cookies.get('access_token')
    payload = verify_token(token) if token else None
    if not payload:
        logger.warning("[SOCKET] Connection rejected: Invalid credentials.")
        return False # disconnects client
    logger.debug("[SOCKET] Client connected securely: %s", payload['username'])

@socket.on('set_zones')
def on_set_zones(data):
    """Saves zones persistent configuration for a specific camera in the DB."""
    # Authenticate socket event
    token = request.cookies.get('access_token')
    payload = verify_token(token) if token else None
    if not payload or payload.get('role') != 'Admin':
        logger.warning("[SOCKET] Blocked zone setup attempt. Role must be Admin.")
        return

    camera_id = data.get('camera_id', 1)
    zones = data.get('zones', [])
    types = data.get('types', [])
    monitoring = data.get('monitoring', True)
    
    conn = get_db_connection()
    try:
        conn.execute("DELETE FROM zones WHERE camera_id = ?", (camera_id,))
        for z, t in zip(zones, types):
            conn.execute(
                "INSERT INTO zones (camera_id, coordinates, zone_type) VALUES (?, ?, ?)",
                (camera_id, json.dumps(z), t)
            )
        conn.commit()
        
        log_audit(payload.get('sub'), payload.get('username'), "UPDATE_ZONES", f"Saved {len(zones)} zones for camera {camera_id}")
        logger.info("[SOCKET] Persistence saved %d zones configuration for Camera %d.", len(zones), camera_id)
        
        # Hot-reload camera worker configurations
        worker = CameraManager.get_worker(camera_id)
        if worker:
            worker.load_zones_from_db()
            worker.monitoring = monitoring
            
    except Exception as e:
        logger.error("[SOCKET] Failed to persist zones settings: %s", e)
    finally:
        conn.close()

@socket.on('set_camera')
def on_set_camera(data):
    """Triggered on manual client camera config modifications."""
    pass

# LOGIN PAGE DESIGN (PREMIUM DARK AESTHETICS)
LOGIN_HTML = '''<!DOCTYPE html>
<html lang="en">
<head>
    <title>CUSTOS Dashboard Authentication</title>
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <link href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@700;900&family=Outfit:wght@300;400;500;600;700&display=swap" rel="stylesheet">
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            background: radial-gradient(circle at center, #0f0f15 0%, #050508 100%);
            display: flex;
            align-items: center;
            justify-content: center;
            height: 100vh;
            font-family: 'Outfit', sans-serif;
            color: #e2e8f0;
            overflow: hidden;
            position: relative;
        }
        .ambient-glow {
            position: absolute;
            width: 500px;
            height: 500px;
            border-radius: 50%;
            filter: blur(140px);
            opacity: 0.12;
            z-index: 0;
            pointer-events: none;
        }
        .glow-blue {
            background: #3b7ff5;
            top: -10%;
            left: 10%;
        }
        .glow-red {
            background: #ef4444;
            bottom: -10%;
            right: 10%;
        }
        .box {
            background: rgba(18, 18, 26, 0.72);
            border: 1px solid rgba(255, 255, 255, 0.06);
            backdrop-filter: blur(24px);
            -webkit-backdrop-filter: blur(24px);
            border-radius: 24px;
            padding: 40px;
            width: 440px;
            box-shadow: 0 30px 60px rgba(0,0,0,0.65), inset 0 1px 0 rgba(255,255,255,0.08);
            text-align: center;
            position: relative;
            z-index: 10;
        }
        .box::after {
            content: '';
            position: absolute;
            top: -2px; left: -2px; right: -2px; bottom: -2px;
            background: linear-gradient(135deg, rgba(59, 127, 245, 0.35), transparent 40%, transparent 60%, rgba(239, 68, 68, 0.25));
            z-index: -1;
            border-radius: 26px;
            pointer-events: none;
        }
        h2 {
            font-family: 'Barlow Condensed', sans-serif;
            font-size: 40px;
            font-weight: 900;
            letter-spacing: 3px;
            background: linear-gradient(to right, #3b7ff5, #ef4444);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            margin-bottom: 4px;
            text-transform: uppercase;
        }
        .subtitle {
            color: #71717a;
            font-size: 12px;
            margin-bottom: 30px;
            font-weight: 400;
            text-transform: uppercase;
            letter-spacing: 2.5px;
        }
        .tabs {
            display: flex;
            background: rgba(24, 24, 37, 0.6);
            border-radius: 14px;
            margin-bottom: 25px;
            position: relative;
            padding: 4px;
            border: 1px solid rgba(255, 255, 255, 0.04);
        }
        .tab-btn {
            flex: 1;
            background: transparent;
            border: none;
            color: #71717a;
            padding: 12px 0;
            font-family: 'Outfit', sans-serif;
            font-size: 13px;
            font-weight: 600;
            cursor: pointer;
            z-index: 2;
            transition: color 0.3s ease;
            text-transform: uppercase;
            letter-spacing: 1px;
            outline: none;
        }
        .tab-btn.active {
            color: #fff;
        }
        .tab-slider {
            position: absolute;
            top: 4px;
            left: 4px;
            width: calc(50% - 4px);
            height: calc(100% - 8px);
            background: linear-gradient(135deg, #3b7ff5 0%, #2563eb 100%);
            border-radius: 10px;
            z-index: 1;
            transition: transform 0.35s cubic-bezier(0.25, 1, 0.5, 1);
            box-shadow: 0 4px 15px rgba(37, 99, 235, 0.3);
        }
        .alert {
            display: flex;
            align-items: center;
            gap: 12px;
            padding: 12px 16px;
            border-radius: 12px;
            margin-bottom: 25px;
            font-size: 13px;
            text-align: left;
            line-height: 1.4;
            animation: alertFadeIn 0.3s ease forwards;
        }
        @keyframes alertFadeIn {
            from { opacity: 0; transform: translateY(-8px); }
            to { opacity: 1; transform: translateY(0); }
        }
        .alert-error {
            background: rgba(239, 68, 68, 0.1);
            border: 1px solid rgba(239, 68, 68, 0.22);
            color: #fca5a5;
        }
        .alert-success {
            background: rgba(16, 185, 129, 0.1);
            border: 1px solid rgba(16, 185, 129, 0.22);
            color: #a7f3d0;
        }
        .alert-icon {
            width: 18px;
            height: 18px;
            flex-shrink: 0;
        }
        .alert-error .alert-icon {
            fill: #f87171;
        }
        .alert-success .alert-icon {
            fill: #34d399;
        }
        .forms-container {
            width: 100%;
            overflow: hidden;
            margin-bottom: 10px;
        }
        .forms-slider {
            display: flex;
            width: 200%;
            transition: transform 0.45s cubic-bezier(0.25, 1, 0.5, 1);
        }
        .form-pane {
            width: 50%;
            padding: 0 2px;
            flex-shrink: 0;
            display: flex;
            flex-direction: column;
        }
        .input-group {
            margin-bottom: 20px;
            text-align: left;
        }
        .input-group label {
            display: block;
            color: #9494a8;
            font-size: 11px;
            margin-bottom: 8px;
            text-transform: uppercase;
            font-weight: 600;
            letter-spacing: 0.8px;
        }
        .input-wrapper {
            position: relative;
            width: 100%;
        }
        .input-wrapper input {
            width: 100%;
            background: rgba(24, 24, 37, 0.7);
            border: 1px solid rgba(255, 255, 255, 0.08);
            border-radius: 12px;
            padding: 14px 14px 14px 44px;
            color: #f4f4f8;
            font-size: 14px;
            outline: none;
            transition: all 0.3s ease;
        }
        .input-wrapper input:focus {
            border-color: #3b7ff5;
            box-shadow: 0 0 15px rgba(59, 127, 245, 0.18);
            background: rgba(30, 30, 46, 0.8);
        }
        .form-pane:nth-child(2) .input-wrapper input:focus {
            border-color: #ef4444;
            box-shadow: 0 0 15px rgba(239, 68, 68, 0.18);
        }
        .input-icon {
            position: absolute;
            left: 14px;
            top: 50%;
            transform: translateY(-50%);
            width: 18px;
            height: 18px;
            fill: #52525b;
            transition: fill 0.3s ease, filter 0.3s ease;
            pointer-events: none;
        }
        .input-wrapper input:focus ~ .input-icon {
            fill: #3b7ff5;
            filter: drop-shadow(0 0 4px rgba(59, 127, 245, 0.4));
        }
        .form-pane:nth-child(2) .input-wrapper input:focus ~ .input-icon {
            fill: #ef4444;
            filter: drop-shadow(0 0 4px rgba(239, 68, 68, 0.4));
        }
        .submit-btn {
            width: 100%;
            background: linear-gradient(135deg, #3b7ff5 0%, #2563eb 100%);
            color: #fff;
            border: none;
            border-radius: 12px;
            padding: 14px;
            font-size: 14px;
            font-weight: 700;
            cursor: pointer;
            transition: all 0.3s cubic-bezier(0.25, 1, 0.5, 1);
            box-shadow: 0 4px 15px rgba(37,99,235,0.25);
            text-transform: uppercase;
            letter-spacing: 0.8px;
            margin-top: 5px;
            outline: none;
        }
        .submit-btn:hover {
            transform: translateY(-2px);
            box-shadow: 0 8px 25px rgba(37,99,235,0.4);
            background: linear-gradient(135deg, #4f8df7 0%, #3b7ff5 100%);
        }
        .submit-btn:active {
            transform: translateY(0);
        }
        .submit-btn.register-btn {
            background: linear-gradient(135deg, #ef4444 0%, #dc2626 100%);
            box-shadow: 0 4px 15px rgba(239,68,68,0.25);
        }
        .submit-btn.register-btn:hover {
            background: linear-gradient(135deg, #f87171 0%, #ef4444 100%);
            box-shadow: 0 8px 25px rgba(239,68,68,0.4);
        }
        .divider {
            text-align: center;
            color: #3f3f46;
            font-size: 10px;
            margin: 25px 0;
            letter-spacing: 1px;
            position: relative;
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 15px;
        }
        .divider::before, .divider::after {
            content: '';
            flex: 1;
            height: 1px;
            background: rgba(255,255,255,0.06);
        }
        .google-btn {
            background: rgba(255, 255, 255, 0.04);
            color: #e2e8f0;
            border: 1px solid rgba(255, 255, 255, 0.08);
            text-decoration: none;
            display: flex;
            align-items: center;
            justify-content: center;
            border-radius: 12px;
            padding: 13px;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            transition: all 0.3s ease;
            outline: none;
        }
        .google-btn img {
            width: 18px;
            height: 18px;
            margin-right: 12px;
        }
        .google-btn:hover {
            background: rgba(255, 255, 255, 0.08);
            border-color: rgba(255, 255, 255, 0.18);
            transform: translateY(-2px);
            box-shadow: 0 6px 20px rgba(0,0,0,0.3);
        }
        .google-btn:active {
            transform: translateY(0);
        }
    </style>
</head>
<body>
    <div class="ambient-glow glow-blue"></div>
    <div class="ambient-glow glow-red"></div>

    <div class="box">
        <h2>Custos</h2>
        <div class="subtitle">Asset interaction anomaly detection</div>
        
        <div class="tabs">
            <button type="button" class="tab-btn active" id="tab-login" onclick="switchTab('login')">Sign In</button>
            <button type="button" class="tab-btn" id="tab-signup" onclick="switchTab('signup')">Register</button>
            <div class="tab-slider" id="tab-slider"></div>
        </div>

        {% if error %}
            <div class="alert alert-error" id="alert-box">
                <svg class="alert-icon" viewBox="0 0 24 24">
                    <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z"/>
                </svg>
                <span>{{ error }}</span>
            </div>
        {% endif %}
        
        {% if success %}
            <div class="alert alert-success" id="alert-box">
                <svg class="alert-icon" viewBox="0 0 24 24">
                    <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10 14.17l7.59-7.59L19 8l-9 9z"/>
                </svg>
                <span>{{ success }}</span>
            </div>
        {% endif %}
        
        <div class="forms-container">
            <div class="forms-slider" id="forms-slider">
                <!-- Login Form -->
                <form class="form-pane" method="POST" action="/login">
                    <div class="input-group">
                        <label for="login_username">Username</label>
                        <div class="input-wrapper">
                            <input type="text" id="login_username" name="username" placeholder="Enter username" autocomplete="username" required>
                            <svg class="input-icon" viewBox="0 0 24 24">
                                <path d="M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z"/>
                            </svg>
                        </div>
                    </div>
                    
                    <div class="input-group">
                        <label for="login_password">Password</label>
                        <div class="input-wrapper">
                            <input type="password" id="login_password" name="password" placeholder="Enter password" autocomplete="current-password" required>
                            <svg class="input-icon" viewBox="0 0 24 24">
                                <path d="M18 8h-1V6c0-2.76-2.24-5-5-5S7 3.24 7 6v2H6c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V10c0-1.1-.9-2-2-2zm-6 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2zm3.1-9H8.9V6c0-1.71 1.39-3.1 3.1-3.1 1.71 0 3.1 1.39 3.1 3.1v2z"/>
                            </svg>
                        </div>
                    </div>
                    
                    <button type="submit" class="submit-btn">Access Dashboard</button>
                </form>
                
                <!-- Signup Form -->
                <form class="form-pane" method="POST" action="/signup">
                    <div class="input-group">
                        <label for="signup_username">Username</label>
                        <div class="input-wrapper">
                            <input type="text" id="signup_username" name="username" placeholder="Choose a username" autocomplete="username" required>
                            <svg class="input-icon" viewBox="0 0 24 24">
                                <path d="M12 12c2.21 0 4-1.79 4-4s-1.79-4-4-4-4 1.79-4 4 1.79 4 4 4zm0 2c-2.67 0-8 1.34-8 4v2h16v-2c0-2.66-5.33-4-8-4z"/>
                            </svg>
                        </div>
                    </div>
                    
                    <div class="input-group">
                        <label for="signup_password">Password</label>
                        <div class="input-wrapper">
                            <input type="password" id="signup_password" name="password" placeholder="Create a strong password" autocomplete="new-password" required>
                            <svg class="input-icon" viewBox="0 0 24 24">
                                <path d="M18 8h-1V6c0-2.76-2.24-5-5-5S7 3.24 7 6v2H6c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V10c0-1.1-.9-2-2-2zm-6 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2zm3.1-9H8.9V6c0-1.71 1.39-3.1 3.1-3.1 1.71 0 3.1 1.39 3.1 3.1v2z"/>
                            </svg>
                        </div>
                    </div>
                    
                    <div class="input-group">
                        <label for="signup_confirm_password">Confirm Password</label>
                        <div class="input-wrapper">
                            <input type="password" id="signup_confirm_password" name="confirm_password" placeholder="Confirm your password" autocomplete="new-password" required>
                            <svg class="input-icon" viewBox="0 0 24 24">
                                <path d="M18 8h-1V6c0-2.76-2.24-5-5-5S7 3.24 7 6v2H6c-1.1 0-2 .9-2 2v10c0 1.1.9 2 2 2h12c1.1 0 2-.9 2-2V10c0-1.1-.9-2-2-2zm-6 9c-1.1 0-2-.9-2-2s.9-2 2-2 2 .9 2 2-.9 2-2 2zm3.1-9H8.9V6c0-1.71 1.39-3.1 3.1-3.1 1.71 0 3.1 1.39 3.1 3.1v2z"/>
                            </svg>
                        </div>
                    </div>
                    
                    <button type="submit" class="submit-btn register-btn">Register Account</button>
                </form>
            </div>
        </div>
        
        <div class="divider">OR</div>
        
        <a href="/login/google" class="google-btn">
            <img src="https://upload.wikimedia.org/wikipedia/commons/c/c1/Google_%22G%22_logo.svg" alt="Google Logo">
            Continue with Google
        </a>
    </div>

    <script>
        function switchTab(tab) {
            const slider = document.getElementById('forms-slider');
            const tabSlider = document.getElementById('tab-slider');
            const btnLogin = document.getElementById('tab-login');
            const btnSignup = document.getElementById('tab-signup');
            const alertBox = document.getElementById('alert-box');
            
            // Clear alert if we explicitly switch tabs
            if (alertBox) {
                // Keep it if we just loaded, but hide if clicked
                if (window.custosLoaded) {
                    alertBox.style.display = 'none';
                }
            }
            
            if (tab === 'signup') {
                slider.style.transform = 'translateX(-50%)';
                tabSlider.style.transform = 'translateX(100%)';
                btnSignup.classList.add('active');
                btnLogin.classList.remove('active');
            } else {
                slider.style.transform = 'translateX(0)';
                tabSlider.style.transform = 'translateX(0)';
                btnLogin.classList.add('active');
                btnSignup.classList.remove('active');
            }
        }
        
        document.addEventListener("DOMContentLoaded", function() {
            const initialTab = "{{ active_tab }}";
            if (initialTab === 'signup') {
                switchTab('signup');
                document.getElementById('signup_username').focus();
            } else {
                switchTab('login');
                document.getElementById('login_username').focus();
            }
            // Mark loaded so tab switches after load hide alerts
            setTimeout(() => {
                window.custosLoaded = true;
            }, 100);
        });
    </script>
</body>
</html>'''

def start(host='0.0.0.0', port=5000, debug=False):
    os.makedirs(os.path.join(os.path.dirname(os.path.dirname(__file__)), 'frontend'), exist_ok=True)
    logger.info('[SERVER] Starting Custos Flask + Socket.IO Server on http://localhost:%d', port)
    logger.info('[TUNNEL] Expose securely with Caddy proxy serving SSL TLS termination.')
    socket.run(app, host=host, port=port, debug=debug, use_reloader=False, allow_unsafe_werkzeug=True)

if __name__ == '__main__':
    start()