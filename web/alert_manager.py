import cv2
import time
import os
import json
import asyncio
import threading
import queue
from datetime import datetime
from config import settings as config
from config.logger import logger
from web.database import get_db_connection

try:
    import telegram
    TELEGRAM_AVAILABLE = True
except ImportError:
    TELEGRAM_AVAILABLE = False
    logger.info('[ALERTS] python-telegram-bot not installed.')

try:
    from plyer import notification
    PLYER_AVAILABLE = True
except ImportError:
    PLYER_AVAILABLE = False

try:
    import pygame
    pygame.mixer.init()
    PYGAME_AVAILABLE = True
except Exception:
    PYGAME_AVAILABLE = False


class AlertManager:
    def __init__(self):
        # Per-camera & per-zone cooldown engine: maps (camera_id, zone_id) -> timestamp
        self.last_alerts = {}
        self.last_tamper = {}
        self._running = True
        self._send_queue = queue.Queue()
        os.makedirs(config.SNAPSHOT_DIR, exist_ok=True)

        self._alarm_sound = None
        if PYGAME_AVAILABLE:
            self._alarm_sound = self._generate_beep()

        if TELEGRAM_AVAILABLE and config.TELEGRAM_TOKEN:
            try:
                self.bot = telegram.Bot(token=config.TELEGRAM_TOKEN)
                self._sender_thread = threading.Thread(
                    target=self._sender_loop, name="TelegramSender", daemon=True)
                self._sender_thread.start()
                logger.info('[ALERTS] Telegram bot ready.')
            except Exception as e:
                self.bot = None
                logger.error('[ALERTS] Failed to initialize Telegram Bot: %s', e)
        else:
            self.bot = None
            logger.info('[ALERTS] No Telegram token — terminal alerts only.')

    # ── MAIN ALERT (ZONE-BASED COOLDOWN) ─────────────────────
    def check_and_send(self, camera_id, frame, score, risk_engine, zones):
        if not risk_engine.should_alert():
            return False

        # Determine dominant zone index
        dominant_zone_id = -1
        for e in risk_engine.event_log:
            # Parse event log to find zone index, e.g. "Z1", "#1 in zone"
            # Or identify by checking person events in worker
            pass
            
        # Simplified: Check person events from risk engine or extract Z index from events
        for event in risk_engine.event_log:
            for idx in range(len(zones)):
                if f"Z{idx+1}" in event or f"zone" in event.lower():
                    dominant_zone_id = idx
                    break
        
        now = time.time()
        cooldown_key = (camera_id, dominant_zone_id)
        last_fired = self.last_alerts.get(cooldown_key, 0)
        
        if now - last_fired < config.ALERT_COOLDOWN:
            return False
            
        self.last_alerts[cooldown_key] = now

        # Save snapshot
        snap = self._save_snapshot(camera_id, frame, score)
        msg = self._build_message(camera_id, score, risk_engine.event_log, dominant_zone_id)
        
        logger.info('[ALERT] Camera %d Zone %d - Score=%.0f — queuing telegram and saving to DB', 
                    camera_id, dominant_zone_id + 1, score)

        # Trigger physical/desktop alerts
        self._play_alarm()
        self._desktop_popup(score, risk_engine.event_log)

        # Save alert record to SQLite DB
        conn = get_db_connection()
        try:
            conn.execute(
                """INSERT INTO alerts (camera_id, timestamp, score, event_log, snapshot_path, clip_path, resolved) 
                   VALUES (?, ?, ?, ?, ?, ?, 0)""",
                (
                    camera_id, 
                    datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 
                    score, 
                    json.dumps(list(risk_engine.event_log)), 
                    os.path.basename(snap), 
                    ''
                )
            )
            conn.commit()
        except Exception as e:
            logger.error("[ALERT] Failed to save alert to SQLite: %s", e)
        finally:
            conn.close()

        # Send Telegram notification
        if self.bot:
            self._send_queue.put(('photo', msg, snap))
        else:
            logger.info('[ALERT-TERMINAL] %s', msg.replace('\n', ' | '))

        return True

    # ── TAMPER ALERT ──────────────────────────────────────────
    def send_tamper_alert(self, camera_id, pre_tamper_clip_path=None):
        now = time.time()
        last_tamper_time = self.last_tamper.get(camera_id, 0)
        if now - last_tamper_time < 30:
            return
        self.last_tamper[camera_id] = now

        now_str = time.strftime("%I:%M:%S %p")
        msg = (
            f'📵 Camera {camera_id} Tamper Detected!\n'
            f'━━━━━━━━━━━━━━━━━━━━\n'
            f'🕐 Time: {now_str}\n'
            f'⚠️ The camera is being blocked or covered\n'
            f'━━━━━━━━━━━━━━━━━━━━\n'
            f'SmartGuard 🛡'
        )
        logger.warning('[TAMPER] Camera %d tamper detected!', camera_id)
        self._play_alarm(repeat=3)

        # Save tamper alert to SQLite DB
        conn = get_db_connection()
        try:
            conn.execute(
                """INSERT INTO alerts (camera_id, timestamp, score, event_log, snapshot_path, clip_path, resolved) 
                   VALUES (?, ?, ?, ?, ?, ?, 0)""",
                (
                    camera_id, 
                    datetime.now().strftime('%Y-%m-%d %H:%M:%S'), 
                    100.0, 
                    json.dumps(['CAMERA TAMPERED!']), 
                    '', 
                    os.path.basename(pre_tamper_clip_path) if pre_tamper_clip_path else ''
                )
            )
            conn.commit()
        except Exception as e:
            logger.error("[TAMPER] Failed to save tamper alert to DB: %s", e)
        finally:
            conn.close()

        if self.bot:
            self._send_queue.put(('text', msg, None))
            if pre_tamper_clip_path and os.path.exists(pre_tamper_clip_path):
                self._send_queue.put(('video', msg, pre_tamper_clip_path))

    def shutdown(self):
        self._running = False

    # ── SENDER THREAD ─────────────────────────────────────────
    def _sender_loop(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        while self._running or not self._send_queue.empty():
            try:
                item = self._send_queue.get(timeout=1)
                kind, msg, payload = item
                try:
                    loop.run_until_complete(
                        self._send_with_timeout(kind, msg, payload))
                except RuntimeError:
                    pass
            except queue.Empty:
                continue
            except Exception as e:
                logger.error("[ALERTS] Telegram sender loop error: %s", e)
        try:
            loop.close()
        except Exception:
            pass

    async def _send_with_timeout(self, kind, msg, payload):
        try:
            async with asyncio.timeout(8):
                async with self.bot:
                    if kind == 'photo':
                        await self.bot.send_message(
                            chat_id=config.TELEGRAM_CHAT_ID,
                            text=msg)
                        if payload and os.path.exists(payload):
                            await self.bot.send_photo(
                                chat_id=config.TELEGRAM_CHAT_ID,
                                photo=open(payload, 'rb'),
                                caption='📸 Alert snapshot')
                    elif kind == 'text':
                        await self.bot.send_message(
                            chat_id=config.TELEGRAM_CHAT_ID,
                            text=msg)
                    elif kind == 'video' and payload and os.path.exists(payload):
                        await self.bot.send_video(
                            chat_id=config.TELEGRAM_CHAT_ID,
                            video=open(payload, 'rb'),
                            caption=msg)
        except asyncio.TimeoutError:
            logger.warning('[ALERT] Telegram timeout (8s) — check internet connection.')
        except Exception as e:
            logger.error('[ALERT] Telegram api error: %s', e)

    # ── OFFLINE ALERTS ────────────────────────────────────────
    def _generate_beep(self):
        try:
            import numpy as np
            sr = 44100
            t = np.linspace(0, 0.4, int(sr * 0.4))
            wave = (np.sin(2 * 3.14159 * 880 * t) * 32767).astype(np.int16)
            stereo = np.column_stack([wave, wave])
            return pygame.sndarray.make_sound(stereo)
        except Exception:
            return None

    def _play_alarm(self, repeat=2):
        if not PYGAME_AVAILABLE or not self._alarm_sound:
            return
        def _play():
            for _ in range(repeat):
                try:
                    self._alarm_sound.play()
                    time.sleep(0.5)
                except Exception:
                    pass
        threading.Thread(target=_play, name="AlarmBeep", daemon=True).start()

    def _desktop_popup(self, score, event_log):
        if not PLYER_AVAILABLE:
            return
        reason = 'Suspicious activity detected'
        for e in event_log:
            if 'HIGH' in e:
                reason = 'Person entered restricted area!'
                break
            if 'CROUCH' in e.upper():
                reason = 'Person crouching in zone'
                break
            if 'PACING' in e.upper():
                reason = 'Person pacing in zone'
                break
            if 'linger' in e:
                reason = 'Person lingering too long'
                break
        def _notify():
            try:
                notification.notify(
                    title=f'🚨 Alert — Risk Score: {score:.0f}/100',
                    message=reason, app_name='SmartGuard', timeout=8)
            except Exception:
                pass
        threading.Thread(target=_notify, name="DesktopPopup", daemon=True).start()

    # ── SNAPSHOT ──────────────────────────────────────────────
    def _save_snapshot(self, camera_id, frame, score):
        ts = time.strftime('%Y%m%d_%H%M%S')
        snap = f'{config.SNAPSHOT_DIR}/alert_cam{camera_id}_{ts}.jpg'
        f = frame.copy()
        h, w = f.shape[:2]
        cv2.rectangle(f, (0, 0), (w, h), (0, 0, 255), 8)
        cv2.putText(f, f'CAM-{camera_id} ALERT! RISK={score:.0f}',
                    (20, 50), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (0, 0, 255), 3)
        cv2.imwrite(snap, f, [cv2.IMWRITE_JPEG_QUALITY, 60])
        return snap

    # ── TELEGRAM MESSAGE — plain simple English ───────────────
    def _build_message(self, camera_id, score, event_log, dominant_zone_id):
        now_str = time.strftime("%I:%M:%S %p")

        # Zone
        zone_info = f'Observation Area (Zone {dominant_zone_id + 1})'
        for e in event_log:
            if 'HIGH' in e:
                zone_info = f'Restricted Area (Zone {dominant_zone_id + 1})'
                break

        # What the person is doing in plain words
        actions = []
        for e in event_log:
            el = e.upper()
            if 'ENTERED HIGH' in el or 'HIGH ZONE' in el:
                actions.append('entered a restricted area')
            elif 'PACING' in el:
                actions.append('walking back and forth repeatedly')
            elif 'CROUCH' in el:
                actions.append('crouching down in the zone')
            elif 'FROZE' in el:
                actions.append('stopped moving suddenly')
            elif 'CIRCLING' in el or 'RETURNED' in el:
                actions.append('keeps coming back to the same spot')
            elif 'ERRATIC' in el:
                actions.append('moving in an unusual way')
            elif 'RUNNING' in el:
                actions.append('running inside the zone')
            elif 'LINGER' in el:
                actions.append('standing in the zone for too long')
            elif 'TAMPER' in el:
                actions.append('camera is being blocked or covered')

        actions = list(dict.fromkeys(actions))

        # Risk level
        if score >= 80:
            level_icon = '🔴'
            level_text = 'High Risk'
        elif score >= 60:
            level_icon = '🟠'
            level_text = 'Medium Risk'
        else:
            level_icon = '🟡'
            level_text = 'Low Risk'

        # Build message
        msg = f'{level_icon} Security Alert (Camera {camera_id}) — {level_text}\n'
        msg += f'━━━━━━━━━━━━━━━━━━━━\n'
        msg += f'🕐 Time: {now_str}\n'
        msg += f'📍 Location: {zone_info}\n'
        msg += f'📊 Risk Score: {score:.0f} / 100\n'
        if actions:
            msg += f'━━━━━━━━━━━━━━━━━━━━\n'
            msg += f'👁 What is happening:\n'
            for a in actions:
                msg += f'  • Person is {a}\n'
        msg += f'━━━━━━━━━━━━━━━━━━━━\n'
        msg += f'SmartGuard 🛡'
        return msg


# Global singleton AlertManager
_alert_manager = None
_am_lock = threading.Lock()

def get_alert_manager():
    global _alert_manager
    with _am_lock:
        if _alert_manager is None:
            _alert_manager = AlertManager()
        return _alert_manager