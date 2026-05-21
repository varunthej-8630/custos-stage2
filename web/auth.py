import os
import hashlib
import hmac
import time
import json
import functools
from flask import request, jsonify, session, redirect
from config.logger import logger

JWT_SECRET = os.getenv('CUSTOS_SECRET', 'custos_dev_secret_change_me')

# Standard PBKDF2 parameters
PBKDF2_ITERATIONS = 100000

# Try to import jwt, install if missing is handled during command run
try:
    import jwt
except ImportError:
    # A lightweight fallback signature scheme in case PyJWT fails to load
    # (keeps server running without crash)
    import hmac
    class FallbackJWT:
        @staticmethod
        def encode(payload, secret, algorithm='HS256'):
            data_str = json.dumps(payload, sort_keys=True)
            sig = hmac.new(secret.encode(), data_str.encode(), hashlib.sha256).hexdigest()
            return f"fallback.{data_str.encode().hex()}.{sig}"
        
        @staticmethod
        def decode(token, secret, algorithms=None):
            parts = token.split('.')
            if len(parts) != 3 or parts[0] != 'fallback':
                raise Exception("Invalid fallback token")
            data = json.loads(bytes.fromhex(parts[1]).decode())
            sig = parts[2]
            expected_sig = hmac.new(secret.encode(), bytes.fromhex(parts[1]), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected_sig):
                raise Exception("Invalid signature")
            if data.get('exp', 0) < time.time():
                raise Exception("Token expired")
            return data
    import json
    jwt = FallbackJWT

def hash_password(password: str) -> str:
    """Hashes a password using PBKDF2-HMAC-SHA256 which is safe and pure-python."""
    salt = os.urandom(16)
    pw_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, PBKDF2_ITERATIONS)
    # Format: method:iterations$salt$hash
    return f"pbkdf2:sha256:{PBKDF2_ITERATIONS}${salt.hex()}${pw_hash.hex()}"

def check_password(password: str, pw_hash: str) -> bool:
    """Verifies a plain text password against a saved PBKDF2 hash."""
    try:
        if not pw_hash.startswith("pbkdf2:sha256:"):
            return False
        parts = pw_hash.split('$')
        if len(parts) != 3:
            return False
        method_part = parts[0]
        salt = bytes.fromhex(parts[1])
        orig_hash = bytes.fromhex(parts[2])
        
        iterations = int(method_part.split(':')[-1])
        new_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
        return hmac.compare_digest(orig_hash, new_hash) if 'hmac' in globals() else orig_hash == new_hash
    except Exception as e:
        logger.error("[AUTH] Password verification crashed: %s", e)
        return False

def generate_token(user_id: int, username: str, role: str, expires_in_hours: int = 24) -> str:
    """Generates a signed JWT token containing user details."""
    payload = {
        'sub': str(user_id),  # Ensure subject is a string for PyJWT compatibility
        'username': username,
        'role': role,
        'iat': int(time.time()),
        'exp': int(time.time() + (expires_in_hours * 3600))
    }
    return jwt.encode(payload, JWT_SECRET, algorithm='HS256')

def verify_token(token: str) -> dict:
    """Decodes and validates a JWT token. Returns payload or None if invalid."""
    try:
        # If token is in form "Bearer <token>", strip "Bearer "
        if token.startswith("Bearer "):
            token = token[7:]
        return jwt.decode(token, JWT_SECRET, algorithms=['HS256'])
    except Exception as e:
        logger.debug("[AUTH] JWT verification failed: %s", e)
        return None

def check_admin_whitelist(email: str) -> str:
    """
    Checks if a Google email is inside the admin whitelist env.
    Returns 'Admin' if matched, otherwise 'Viewer'.
    """
    if not email:
        return 'Viewer'
    whitelist_str = os.getenv('CUSTOS_ADMIN_WHITELIST', '')
    whitelist = [e.strip().lower() for e in whitelist_str.split(',') if e.strip()]
    if email.lower() in whitelist:
        logger.info("[AUTH] Email %s is matched in the admin whitelist.", email)
        return 'Admin'
    return 'Viewer'

# ── FLASK DECORATOR ───────────────────────────────────────────
def require_role(*allowed_roles):
    """
    Decorator for Flask routes to restrict access by role.
    Checks JWT token in Authorization header or in cookies.
    """
    def decorator(f):
        @functools.wraps(f)
        def wrapped(*args, **kwargs):
            # Check Authorization Header first, then cookies
            token = request.headers.get('Authorization')
            if not token:
                token = request.cookies.get('access_token')
            
            if not token:
                logger.warning("[AUTH] Unauthorized access attempt: No token provided.")
                return jsonify({'error': 'Unauthorized. Missing token.'}), 401
            
            payload = verify_token(token)
            if not payload:
                logger.warning("[AUTH] Unauthorized access attempt: Invalid token.")
                return jsonify({'error': 'Unauthorized. Invalid or expired token.'}), 401
            
            user_role = payload.get('role')
            if user_role not in allowed_roles:
                logger.warning("[AUTH] Forbidden access: Role '%s' attempted to access route allowed only for %s.", user_role, allowed_roles)
                return jsonify({'error': f'Forbidden. Required role: {allowed_roles}'}), 403
            
            # Inject user information into request context
            request.user = payload
            return f(*args, **kwargs)
        return wrapped
    return decorator
