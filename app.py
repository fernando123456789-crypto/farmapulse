"""
FarmaPulse - Servidor Flask
----------------------------
Red compartida para medicamentos de confianza.

Este servidor expone:
  - Vistas HTML (landing y comparador)
  - API `/api/buscar` que consulta en vivo las farmacias registradas en
    scrapers/registry.py (Inkafarma, Mifarma, ...). Agregar una farmacia
    nueva no requiere tocar este archivo — ver scrapers/base.py.
  - Autenticación con Supabase Auth (correo + contraseña).
  - Checkout de pagos con Mercado Pago y comprobantes por correo.
  - Algoritmo de ordenamiento/ahorro por precio unitario.
  - Integración con Supabase para guardar/consultar "listas de receta".

Ejecutar:
    pip install -r requirements.txt
    python app.py
    (Playwright solo lo usa el scraper nocturno: requirements-scraper.txt)
Luego abrir http://127.0.0.1:5000

"""

import os
import copy
import hashlib
import hmac
import random
import re
import smtplib
import sqlite3
import time
import uuid
import unicodedata
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
from functools import wraps, lru_cache
from pathlib import Path
from threading import Event, Lock
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv
from flask import Flask, g, jsonify, render_template, request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_talisman import Talisman
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from dao.receta_dao import RecetaDAO, RecetaDAOError
from scrapers.registry import buscar_en_farmacias, nombres_farmacias_activas
from flask_wtf.csrf import CSRFProtect
from security import validar_contrasena, validar_email, sanitizar_termino_busqueda
from identity_security import IdentitySecurity
from mailer import MailError, correo_configurado, enviar_correo
from supabase_store import (StoreError, SupabaseIdentitySecurity, SupabasePaymentLedger, SupabaseRest)
from delivery_location import district_for_point
from http_client import http_client
from resilience import CircuitOpenError, ResiliencePolicy
from request_timing import measure_stage, register_location_timing
from payment_ledger import PaymentLedger
import admin_panel
from mercado_pago import ORDER_ID, crear_orden, leer_orden

# ---------------------------------------------------------------------------
# Configuración inicial
# ---------------------------------------------------------------------------
# Cargar el archivo junto a la aplicación, aunque Flask se inicie desde otra
# carpeta (por ejemplo, desde un acceso directo o un proceso de desarrollo).
load_dotenv(Path(__file__).resolve().with_name(".env"))

app = Flask(__name__)
register_location_timing(app)
csrf = CSRFProtect(app)

# Validar que SECRET_KEY esté configurada en .env (nunca usar default inseguro en producción)
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    raise ValueError(
        "❌ ERROR CRÍTICO: SECRET_KEY no está configurada.\n"
        "Por favor, configura SECRET_KEY en tu archivo .env\n"
        "Ejemplo: SECRET_KEY=<clave-segura-de-32-caracteres>"
    )
app.config["SECRET_KEY"] = SECRET_KEY
app.config.update(
    MAX_CONTENT_LENGTH=128 * 1024,
    MAX_FORM_MEMORY_SIZE=128 * 1024,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
# Render define RENDER_EXTERNAL_URL (https://<servicio>.onrender.com) y RENDER_EXTERNAL_HOSTNAME.
# APP_BASE_URL manda si existe (por ejemplo, con un dominio propio); si no, uso la URL de Render.
_base_configurada = (os.getenv("APP_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
_host_configurado = urlsplit(_base_configurada).hostname if _base_configurada else None
_hosts_confianza = ["localhost", "127.0.0.1", "[::1]"]
for _host in (_host_configurado, os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()):
    if _host and _host not in _hosts_confianza:
        _hosts_confianza.append(_host)
app.config["TRUSTED_HOSTS"] = _hosts_confianza
_produccion = os.getenv("APP_ENV") == "production"
# Detrás del proxy de Render, la IP real del cliente y el esquema https llegan en X-Forwarded-*.
# Sin esto, el límite de peticiones contaría a todos los usuarios como una sola IP.
if os.getenv("RENDER") or os.getenv("TRUST_PROXY") == "1":
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
if _produccion and (len(SECRET_KEY) < 32 or not _base_configurada.startswith("https://")):
    raise ValueError("Producción requiere SECRET_KEY de al menos 32 caracteres y APP_BASE_URL HTTPS")
_rate_storage = os.getenv("RATELIMIT_STORAGE_URI", "memory://")
CAPACITY_TEST_MODE = os.getenv("CAPACITY_TEST_MODE", "0").strip().lower() in {
    "1", "true", "yes", "on",
}
if _produccion and not _rate_storage.startswith(("redis://", "rediss://")):
    # Con UN solo worker de gunicorn la memoria del proceso es correcta (se reinicia al desplegar).
    # Hay que aceptarlo de forma explícita; con varios workers o instancias hace falta Redis.
    if os.getenv("RATELIMIT_ALLOW_MEMORY") == "1" and _rate_storage.startswith("memory://"):
        app.logger.warning("Límite de peticiones en memoria: use un solo worker de gunicorn")
    else:
        raise ValueError("Producción requiere RATELIMIT_STORAGE_URI con Redis compartido "
                         "(o RATELIMIT_ALLOW_MEMORY=1 con un solo worker)")

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
SUPABASE_ADMIN_KEY = (
    os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
).strip()
# En Render, reutilizo conexiones TCP/TLS a proveedores. Se mantiene apagado
# por defecto en desarrollo para que los dobles de prueba de ``requests``
# sigan siendo sencillos y no se altere el entorno local.
_default_opt = "1" if _produccion else "0"
USE_POOLED_HTTP = os.getenv("USE_POOLED_HTTP", _default_opt).strip().lower() in {"1", "true", "yes"}
ENABLE_SEARCH_CACHE = os.getenv("ENABLE_SEARCH_CACHE", _default_opt).strip().lower() in {"1", "true", "yes"}
ENABLE_SUGGESTIONS_CACHE = os.getenv(
    "ENABLE_SUGGESTIONS_CACHE", os.getenv("ENABLE_SEARCH_CACHE", _default_opt)
).strip().lower() in {"1", "true", "yes"}
SEARCH_CACHE_SECONDS = 300
_BUSCAR_RESP_CACHE = {}
_BUSCAR_RESP_LOCK = Lock()
_READ_CACHE_SECONDS = 15
_ADMIN_COMPRAS_CACHE = {}
_ADMIN_COMPRAS_INFLIGHT = {}
_ADMIN_COMPRAS_LOCK = Lock()
_HISTORIAL_CACHE = {}
_HISTORIAL_INFLIGHT = {}
_HISTORIAL_LOCK = Lock()
SEARCH_CACHE_WAIT_SECONDS = 30
SEARCH_CACHE_MAX_ENTRIES = 256
_SEARCH_CACHE = {}
_SEARCH_CACHE_INFLIGHT = {}
_SEARCH_CACHE_LOCK = Lock()
SUGGESTIONS_CACHE_SECONDS = 60
SUGGESTIONS_STALE_SECONDS = 300
SUGGESTIONS_WAIT_SECONDS = 9
SUGGESTIONS_FAILURE_SECONDS = 2
SUGGESTIONS_CACHE_MAX_ENTRIES = 256
_SUGGESTIONS_CACHE = {}
_SUGGESTIONS_INFLIGHT = {}
_SUGGESTIONS_FAILURES = {}
_SUGGESTIONS_CACHE_LOCK = Lock()


def _external_request(method, url, **kwargs):
    if USE_POOLED_HTTP:
        return http_client.request(method, url, **kwargs)
    return http_client.request_with_sender(
        method, url, getattr(requests, method.lower()), **kwargs,
    )


def _buscar_en_farmacias_optimizado(termino: str, farmacia_filtro: str | None) -> list:
    if not ENABLE_SEARCH_CACHE:
        return buscar_en_farmacias(termino, farmacia_filtro=farmacia_filtro)

    clave = (termino, farmacia_filtro or "")
    ahora = time.monotonic()
    lider = False
    with _SEARCH_CACHE_LOCK:
        entrada = _SEARCH_CACHE.get(clave)
        if entrada and entrada[0] > ahora:
            return copy.deepcopy(list(entrada[1]))
        espera = _SEARCH_CACHE_INFLIGHT.get(clave)
        if espera is None:
            espera = Event()
            _SEARCH_CACHE_INFLIGHT[clave] = espera
            lider = True

    if not lider:
        # Una sola petición consulta las farmacias. Las demás esperan ese resultado
        # en vez de iniciar el mismo scraping simultáneamente bajo carga.
        espera.wait(SEARCH_CACHE_WAIT_SECONDS)
        with _SEARCH_CACHE_LOCK:
            entrada = _SEARCH_CACHE.get(clave)
            if entrada and entrada[0] > time.monotonic():
                return copy.deepcopy(list(entrada[1]))
        return buscar_en_farmacias(termino, farmacia_filtro=farmacia_filtro)

    try:
        resultado = tuple(buscar_en_farmacias(termino, farmacia_filtro=farmacia_filtro))
        with _SEARCH_CACHE_LOCK:
            ahora = time.monotonic()
            vencidas = [k for k, (vence, _) in _SEARCH_CACHE.items() if vence <= ahora]
            for k in vencidas:
                _SEARCH_CACHE.pop(k, None)
            if len(_SEARCH_CACHE) >= SEARCH_CACHE_MAX_ENTRIES:
                mas_antigua = min(_SEARCH_CACHE, key=lambda k: _SEARCH_CACHE[k][0])
                _SEARCH_CACHE.pop(mas_antigua, None)
            _SEARCH_CACHE[clave] = (ahora + SEARCH_CACHE_SECONDS, resultado)
        return copy.deepcopy(list(resultado))
    finally:
        with _SEARCH_CACHE_LOCK:
            _SEARCH_CACHE_INFLIGHT.pop(clave, None)
            espera.set()

# Almacenamiento de pagos, bloqueos de identidad y sesiones revocadas:
#   supabase -> tablas fp_* en Postgres (producción; sobrevive a los despliegues de Render Free)
#   sqlite   -> archivos locales (solo desarrollo y pruebas)
STORAGE_BACKEND = (os.getenv("STORAGE_BACKEND") or ("supabase" if _produccion else "sqlite")).strip().lower()
if STORAGE_BACKEND == "supabase":
    # La clave secreta se usa solo aquí, en el servidor; nunca se envía al navegador.
    _supabase_rest = SupabaseRest(SUPABASE_URL, SUPABASE_ADMIN_KEY)
    identity_security = SupabaseIdentitySecurity(
        _supabase_rest,
        os.getenv("IDENTITY_SECURITY_KEY") or SECRET_KEY,
        cache_ttl=15 if _produccion else 0,
    )
    payment_ledger = SupabasePaymentLedger(_supabase_rest, SECRET_KEY)
elif STORAGE_BACKEND == "sqlite":
    if _produccion:
        raise ValueError("Producción no puede usar SQLite: configura STORAGE_BACKEND=supabase")
    identity_security = IdentitySecurity(
        os.getenv("IDENTITY_SECURITY_DB") or Path(app.instance_path) / "identity_security.sqlite3",
        os.getenv("IDENTITY_SECURITY_KEY") or SECRET_KEY,
    )
    payment_ledger = PaymentLedger(
        os.getenv("PAYMENTS_DB") or Path(app.instance_path) / "payments.sqlite3", SECRET_KEY,
    )
else:
    raise ValueError("STORAGE_BACKEND debe ser 'supabase' o 'sqlite'")


@app.errorhandler(StoreError)
def manejar_error_almacenamiento(error):
    # Detalle solo en el registro del servidor; el cliente recibe un mensaje genérico.
    app.logger.error("Almacenamiento en Supabase no disponible: %s", error)
    return jsonify({"ok": False, "error": "El servicio de registro no está disponible. Intenta nuevamente en unos minutos"}), 503


@app.errorhandler(CircuitOpenError)
def manejar_circuito_abierto(error):
    respuesta = jsonify({
        "ok": False,
        "error": "Un servicio externo está temporalmente no disponible. Intenta nuevamente más tarde.",
    })
    respuesta.headers["Retry-After"] = str(error.retry_after)
    respuesta.headers["X-Resilience-Circuit"] = "open"
    return respuesta, 503


@app.errorhandler(sqlite3.Error)
def manejar_error_seguridad_identidad(error):
    app.logger.error("El almacenamiento de seguridad de identidad no está disponible")
    return jsonify({"ok": False, "error": "No se pudo comprobar el acceso. Intenta nuevamente"}), 503


@app.errorhandler(HTTPException)
def manejar_error_http_api(error: HTTPException):
    if request.path.startswith("/api/"):
        if error.code == 429 and request.path.startswith("/api/auth/"):
            return jsonify({"ok": False, "error": "Alcanzaste el límite de intentos. Espera antes de volver a solicitarlo."}), 429
        return jsonify({"ok": False, "error": error.description}), error.code
    return error


@app.errorhandler(500)
def manejar_error_interno_api(error):
    if request.path.startswith("/api/"):
        app.logger.exception("Error interno en la ruta %s", request.path, exc_info=error)
        return jsonify({"ok": False, "error": "Ocurrió un error interno. Intenta nuevamente."}), 500
    return error

# =========================================================================
# Seguridad: Rate limiting contra fuerza bruta en autenticación
# =========================================================================
limiter = Limiter(
    app=app,
    key_func=get_remote_address,
    # En el despliegue aislado de capacidad se elimina solamente el límite
    # general heredado por rutas como /api/buscar. Los límites declarados de
    # forma explícita en autenticación, pagos y otras rutas siguen activos.
    default_limits=[] if CAPACITY_TEST_MODE else ["200 per day", "50 per hour"],
    storage_uri=_rate_storage, headers_enabled=True, strategy="moving-window",
)
if CAPACITY_TEST_MODE:
    app.logger.warning(
        "CAPACITY_TEST_MODE activo: límites generales desactivados; "
        "los límites explícitos permanecen activos"
    )

# =========================================================================
# Seguridad: Cabeceras HTTP obligatorias contra CSRF, XSS, clickjacking
# =========================================================================
talisman = Talisman(
    app,
    force_https=_produccion,
    frame_options="DENY",
    referrer_policy="no-referrer",
    strict_transport_security=True,
    strict_transport_security_max_age=31536000,
    content_security_policy={
        "default-src": "'self'",
        "base-uri": "'self'",
        "object-src": "'none'",
        "frame-ancestors": "'none'",
        "form-action": "'self'",
        "script-src": ["'self'", "https://*.mercadopago.com", "https://*.mlstatic.com",
                       "https://pagead2.googlesyndication.com", "https://*.googlesyndication.com",
                       "https://*.google.com", "https://*.doubleclick.net",
                       "https://www.googletagservices.com", "https://adservice.google.com"],
        "connect-src": ["'self'", "https://*.mercadopago.com", "https://*.mercadopago.com.pe", "https://*.mlstatic.com",
                        "https://pagead2.googlesyndication.com", "https://*.googlesyndication.com",
                        "https://*.google.com", "https://*.doubleclick.net"],
        "frame-src": ["'self'", "https://*.mercadopago.com", "https://*.mercadopago.com.pe", "https://*.mercadolibre.com", "https://*.mlstatic.com",
                      "https://googleads.g.doubleclick.net", "https://*.doubleclick.net",
                      "https://*.googlesyndication.com", "https://*.google.com"],
        "style-src": ["'self'", "cdn.jsdelivr.net", "cdnjs.cloudflare.com", "fonts.googleapis.com"],
        "img-src": ["'self'", "data:", "https:"],
        "font-src": ["'self'", "fonts.gstatic.com", "cdnjs.cloudflare.com"],
    }
)


@app.before_request
def proteger_solicitudes_api():
    # No uso cookies para autorizar la API: exijo JSON y Bearer en las rutas privadas.
    # Rechazo además formularios y peticiones iniciadas por sitios ajenos.
    if request.path.startswith("/api/") and request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if request.endpoint == "api_mercado_pago_webhook":
            return None  # El webhook usa su propia firma, nunca la sesión del navegador.
        origin = request.headers.get("Origin")
        allowed = {request.host_url.rstrip("/")}
        if _base_configurada:
            allowed.add(_base_configurada)
        if origin and origin not in allowed:
            return jsonify({"ok": False, "error": "Origen de la solicitud no permitido"}), 403
        if request.headers.get("Sec-Fetch-Site") == "cross-site":
            return jsonify({"ok": False, "error": "Origen de la solicitud no permitido"}), 403
        endpoints_sin_cuerpo = {
            "api_auth_logout",
            "api_resilience_demo_reset",
            "api_resilience_demo_llamada",
        }
        if not request.is_json and request.endpoint not in endpoints_sin_cuerpo:
            return jsonify({"ok": False, "error": "Envía la solicitud como JSON"}), 415

RENIEC_TOKEN = os.getenv("RENIEC_TOKEN", "").strip()

MERCADO_PAGO_PUBLIC_KEY = os.getenv("MERCADO_PAGO_PUBLIC_KEY", "").strip()
MERCADO_PAGO_ACCESS_TOKEN = os.getenv("MERCADO_PAGO_ACCESS_TOKEN", "").strip()
MERCADO_PAGO_WEBHOOK_SECRET = os.getenv("MERCADO_PAGO_WEBHOOK_SECRET", "").strip()
MERCADO_PAGO_NOTIFICATION_URL = os.getenv("MERCADO_PAGO_NOTIFICATION_URL", "").strip()
MAIL_HOST = os.getenv("MAIL_HOST", "")
MAIL_PORT = int(os.getenv("MAIL_PORT") or "587")
MAIL_USERNAME = os.getenv("MAIL_USERNAME", "")
MAIL_PASSWORD = os.getenv("MAIL_PASSWORD", "")
MAIL_FROM = (os.getenv("MAIL_FROM") or MAIL_USERNAME).strip()
EMAIL_PROVIDER = os.getenv("EMAIL_PROVIDER", "").strip().lower()
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "").strip()
RESEND_FROM = os.getenv("RESEND_FROM", "").strip()

# Demostración controlada del circuit breaker. Está deshabilitada por defecto,
# no usa proveedores reales y exige una clave independiente configurada en Render.
_RESILIENCE_DEMO_SERVICE = "demo-provider.farmapulse.invalid"
_RESILIENCE_DEMO_URL = f"https://{_RESILIENCE_DEMO_SERVICE}/operacion"
_resilience_demo_policy = ResiliencePolicy(
    max_attempts=1, failure_threshold=5, reset_timeout=30,
)
_RESILIENCE_DEMO_LOCK = Lock()
_RESILIENCE_DEMO_STATE = {"mode": "NORMAL", "provider_calls": 0}


def _resilience_demo_guard():
    enabled = os.getenv("RESILIENCE_DEMO_ENABLED", "").strip().lower() in {"1", "true", "yes"}
    if not enabled:
        return jsonify({"ok": False, "error": "Recurso no encontrado"}), 404
    expected = os.getenv("RESILIENCE_DEMO_KEY", "")
    supplied = request.headers.get("X-Resilience-Demo-Key", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return jsonify({"ok": False, "error": "Acceso no autorizado"}), 403
    return None


def _resilience_demo_provider():
    with _RESILIENCE_DEMO_LOCK:
        _RESILIENCE_DEMO_STATE["provider_calls"] += 1
        mode = _RESILIENCE_DEMO_STATE["mode"]
    response = requests.Response()
    response.status_code = 503 if mode == "FALLA" else 200
    response.headers["Content-Type"] = "application/json"
    return response


@app.route("/api/resilience/demo/reset", methods=["POST"])
@csrf.exempt
@limiter.exempt
def api_resilience_demo_reset():
    denied = _resilience_demo_guard()
    if denied:
        return denied
    _resilience_demo_policy.reset(_RESILIENCE_DEMO_SERVICE)
    with _RESILIENCE_DEMO_LOCK:
        _RESILIENCE_DEMO_STATE.update(mode="NORMAL", provider_calls=0)
    return jsonify({"ok": True, "mode": "NORMAL", "state": "closed"})


@app.route("/api/resilience/demo/estado", methods=["GET"])
@limiter.exempt
def api_resilience_demo_estado():
    denied = _resilience_demo_guard()
    if denied:
        return denied
    state = _resilience_demo_policy.snapshot(_RESILIENCE_DEMO_SERVICE)
    with _RESILIENCE_DEMO_LOCK:
        state.update(mode=_RESILIENCE_DEMO_STATE["mode"],
                     provider_calls=_RESILIENCE_DEMO_STATE["provider_calls"])
    return jsonify({"ok": True, **state})


@app.route("/api/resilience/demo/modo", methods=["PUT"])
@csrf.exempt
@limiter.exempt
def api_resilience_demo_modo():
    denied = _resilience_demo_guard()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    mode = body.get("modo") if isinstance(body, dict) else None
    if mode not in {"FALLA", "NORMAL"}:
        return jsonify({"ok": False, "error": "El modo debe ser FALLA o NORMAL"}), 400
    with _RESILIENCE_DEMO_LOCK:
        _RESILIENCE_DEMO_STATE["mode"] = mode
    return jsonify({"ok": True, "mode": mode})


@app.route("/api/resilience/demo/llamada", methods=["POST"])
@csrf.exempt
@limiter.exempt
def api_resilience_demo_llamada():
    denied = _resilience_demo_guard()
    if denied:
        return denied
    response = _resilience_demo_policy.request(
        "POST", _RESILIENCE_DEMO_URL, _resilience_demo_provider,
    )
    if response.status_code >= 500:
        return jsonify({
            "ok": False,
            "error": "El proveedor controlado respondió con un fallo transitorio",
            "provider_called": True,
        }), 502
    return jsonify({
        "ok": True,
        "message": "El proveedor controlado respondió correctamente",
        "provider_called": True,
    })


def _config_correo():
    return {"provider": EMAIL_PROVIDER, "resend_api_key": RESEND_API_KEY, "resend_from": RESEND_FROM,
            "host": MAIL_HOST, "port": MAIL_PORT, "username": MAIL_USERNAME,
            "password": MAIL_PASSWORD, "from": MAIL_FROM}

_COTIZACIONES = URLSafeTimedSerializer(os.getenv("SECRET_KEY", ""), salt="farmapulse-cotizaciones")
_VALIDACION_DIRECCION = URLSafeTimedSerializer(
    os.getenv("SECRET_KEY", ""), salt="farmapulse-direccion-google"
)

def _pagos_configurados():
    return bool(MERCADO_PAGO_PUBLIC_KEY and MERCADO_PAGO_ACCESS_TOKEN
                and correo_configurado(_config_correo()))


@lru_cache(maxsize=4)
def _consultar_comercio_de_pruebas(access_token, periodo):
    respuesta = _external_request("GET", "https://api.mercadopago.com/users/me",
        headers={"Authorization": f"Bearer {access_token}"}, timeout=5)
    respuesta.raise_for_status()
    datos = respuesta.json()
    return (isinstance(datos, dict) and datos.get("site_id") == "MPE"
            and isinstance(datos.get("tags"), list) and "test_user" in datos["tags"])


def _comercio_de_pruebas(access_token):
    try:
        # Revalido en ventanas de un minuto. Un fallo de red no queda en caché.
        return _consultar_comercio_de_pruebas(access_token, int(time.monotonic() // 60))
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Acceso a Supabase por petición, con el Bearer del usuario y RLS.
# ---------------------------------------------------------------------------
# La memoria local solo se usa si no hay proyecto configurado, nunca para
# ocultar errores de permisos o caídas de la base de datos real.
_MEMORIA_RECETAS = []

# ---------------------------------------------------------------------------
# Autenticación (Supabase Auth) — correo + contraseña, "lo clásico"
# ---------------------------------------------------------------------------
# Consulto Supabase Auth con conexiones reutilizables por hilo. Cada petición
# envía su propio token; no conservo identidades ni cookies entre usuarios.
AUTH_TIMEOUT = 8
receta_dao = RecetaDAO(SUPABASE_URL, SUPABASE_KEY, _MEMORIA_RECETAS, timeout=AUTH_TIMEOUT,
                       session=http_client if USE_POOLED_HTTP else None)


class AuthEmailError(ValueError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class AuthSessionError(ValueError):
    def __init__(self, message, status=401):
        super().__init__(message)
        self.status = status


def _leer_respuesta_correo_auth(respuesta, proposito="confirmación"):
    try:
        datos = respuesta.json()
        if not isinstance(datos, dict):
            raise ValueError
    except ValueError as exc:
        raise requests.RequestException("Respuesta inválida del servicio de autenticación") from exc
    if respuesta.status_code >= 400:
        code = datos.get("error_code") or datos.get("code")
        if respuesta.status_code == 429 or code in {"over_email_send_rate_limit", "over_request_rate_limit"}:
            raise AuthEmailError("El servicio de correo alcanzó su límite de envíos. Espera antes de solicitar otro correo.", 429)
        if code in {"email_address_not_authorized", "email_address_invalid"}:
            raise AuthEmailError(f"El servicio de correo no pudo enviar la {proposito} a esa dirección. Contacta a soporte.", 503)
        if respuesta.status_code >= 500:
            raise AuthEmailError(f"No se pudo enviar el correo de {proposito}. Intenta nuevamente más tarde.")
        raise AuthEmailError(f"No se pudo completar la solicitud de {proposito}. Revisa el correo e intenta nuevamente.", 400)
    return datos


def _url_confirmacion_correo():
    base_url = os.getenv("APP_BASE_URL", "").strip().rstrip("/") or request.host_url.rstrip("/")
    return f"{base_url}/comparador"


def _auth_url(ruta: str) -> str:
    return f"{SUPABASE_URL.rstrip('/')}/auth/v1{ruta}"


def _auth_headers(access_token: str | None = None) -> dict:
    headers = {"apikey": SUPABASE_KEY, "Content-Type": "application/json"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


def _supabase_configurado() -> bool:
    return bool(SUPABASE_URL and SUPABASE_KEY and "tu-proyecto" not in SUPABASE_URL)


def auth_registrar(email: str, password: str, redirect_to: str) -> dict:
    respuesta = _external_request("POST",
        _auth_url("/signup"), params={"redirect_to": redirect_to}, headers=_auth_headers(),
        json={"email": email, "password": password}, timeout=AUTH_TIMEOUT,
    )
    return _leer_respuesta_correo_auth(respuesta)


def auth_reenviar_confirmacion(email: str, redirect_to: str) -> dict:
    respuesta = _external_request("POST",
        _auth_url("/resend"), params={"redirect_to": redirect_to}, headers=_auth_headers(),
        json={"type": "signup", "email": email}, timeout=AUTH_TIMEOUT,
    )
    return _leer_respuesta_correo_auth(respuesta)


def auth_recuperar_contrasena(email: str, redirect_to: str) -> dict:
    respuesta = _external_request("POST",
        _auth_url("/recover"), params={"redirect_to": redirect_to}, headers=_auth_headers(),
        json={"email": email}, timeout=AUTH_TIMEOUT,
    )
    return _leer_respuesta_correo_auth(respuesta, "recuperación")


def _limite_correo_auth():
    return "5 per hour"


def _clave_correo_auth():
    body = request.get_json(silent=True)
    email = body.get("email", "") if isinstance(body, dict) else ""
    normalized = email.strip().lower() if isinstance(email, str) else ""
    return hmac.new(SECRET_KEY.encode(), normalized.encode(), hashlib.sha256).hexdigest()


_limite_correos_ip = limiter.shared_limit(_limite_correo_auth, scope="correos-auth")
_limite_correos_cuenta = limiter.shared_limit(_limite_correo_auth, scope="correos-auth-cuenta", key_func=_clave_correo_auth)


def auth_iniciar_sesion(email: str, password: str) -> dict:
    respuesta = _external_request("POST",
        _auth_url("/token?grant_type=password"), headers=_auth_headers(),
        json={"email": email, "password": password}, timeout=AUTH_TIMEOUT,
    )
    try:
        datos = respuesta.json()
        if not isinstance(datos, dict):
            raise ValueError
    except ValueError as exc:
        raise requests.RequestException(
            "El servicio de autenticación devolvió una respuesta inválida"
        ) from exc
    if respuesta.status_code >= 400:
        code = datos.get("error_code") or datos.get("code")
        if respuesta.status_code == 429:
            raise AuthSessionError("Demasiados intentos de acceso. Espera antes de intentarlo otra vez.", 429)
        if respuesta.status_code >= 500:
            raise AuthSessionError("El servicio de acceso no está disponible. Intenta nuevamente más tarde.", 502)
        if code == "email_not_confirmed":
            raise AuthSessionError("Confirma tu correo antes de iniciar sesión. Puedes solicitar otro enlace de confirmación.", 403)
        raise AuthSessionError("El correo o la contraseña no coinciden. Si no recuerdas tu clave, pulsa «Olvidé mi contraseña».")
    if not datos.get("access_token") or not isinstance(datos.get("user"), dict):
        raise requests.RequestException("Respuesta incompleta del servicio de autenticación")
    return datos


def auth_actualizar_contrasena(access_token: str, password: str) -> dict:
    respuesta = _external_request("PUT",
        _auth_url("/user"), headers=_auth_headers(access_token),
        json={"password": password}, timeout=AUTH_TIMEOUT,
    )
    try:
        datos = respuesta.json()
        if not isinstance(datos, dict):
            raise ValueError
    except ValueError as exc:
        raise requests.RequestException("Respuesta inválida del servicio de autenticación") from exc
    if respuesta.status_code >= 400:
        code = datos.get("error_code") or datos.get("code")
        if code == "same_password":
            raise AuthSessionError("Elige una contraseña diferente a la anterior.", 400)
        if code == "weak_password":
            raise AuthSessionError("La contraseña no cumple los requisitos de seguridad.", 400)
        if respuesta.status_code == 429:
            raise AuthSessionError("Espera antes de volver a cambiar la contraseña.", 429)
        if respuesta.status_code >= 500:
            raise AuthSessionError("No se pudo actualizar la contraseña. Intenta nuevamente más tarde.", 502)
        raise AuthSessionError("El enlace o la sesión venció. Solicita un nuevo correo de recuperación.")
    if not datos.get("id"):
        raise requests.RequestException("Respuesta incompleta del servicio de autenticación")
    return datos


def auth_cerrar_sesion(access_token: str) -> None:
    identity_security.revoke_token(access_token)
    _external_request("POST", _auth_url("/logout"), headers=_auth_headers(access_token), timeout=AUTH_TIMEOUT)


def auth_obtener_usuario(access_token: str) -> dict:
    respuesta = http_client.request("GET", _auth_url("/user"),
                                   headers=_auth_headers(access_token), timeout=AUTH_TIMEOUT)
    if respuesta.status_code >= 400:
        raise ValueError("Sesión inválida o expirada")
    usuario = respuesta.json()
    if (not isinstance(usuario, dict) or not usuario.get("id") or not usuario.get("email")
            or not usuario.get("email_confirmed_at") or usuario.get("is_anonymous")):
        raise ValueError("La cuenta no tiene un correo confirmado")
    return usuario


def consultar_dni_reniec(dni: str) -> dict:
    """Consulta nombres por DNI sin exponer el token del proveedor al navegador."""
    respuesta = _external_request("GET",
        "https://api.decolecta.com/v1/reniec/dni",
        params={"numero": dni},
        headers={"Authorization": f"Bearer {RENIEC_TOKEN}", "Accept": "application/json"},
        timeout=8,
    )
    if respuesta.status_code in (400, 404):
        raise LookupError("No encontramos datos para ese DNI")
    respuesta.raise_for_status()
    datos = respuesta.json()
    if not isinstance(datos, dict):
        raise ValueError("Respuesta de consulta DNI inválida")

    dni_devuelto = str(datos.get("document_number") or "")
    nombre = str(datos.get("full_name") or "").strip()
    if dni_devuelto != dni or not 2 <= len(nombre) <= 150:
        raise ValueError("Los datos recibidos no coinciden con el DNI consultado")
    return {"dni": dni_devuelto, "nombre": nombre, "fuente": "Decolecta"}


def _normalizar_nombre_persona(nombre: str) -> str:
    """Normaliza acentos, espacios y signos para comparar datos de identidad."""
    sin_acentos = unicodedata.normalize("NFKD", nombre)
    texto = "".join(caracter for caracter in sin_acentos if not unicodedata.combining(caracter))
    return " ".join(re.sub(r"[^A-Z0-9 ]", " ", texto.upper()).split())


def _identificadores_seguridad(usuario, cliente=None):
    identificadores = {
        "usuario": usuario.get("id"),
        "correo": (usuario.get("email") or "").strip().lower(),
    }
    if cliente:
        identificadores["dni"] = cliente["dni"]
        identificadores["identidad"] = f"{cliente['dni']}:{_normalizar_nombre_persona(cliente['nombre'])}"
    return identificadores


def _acceso_bloqueado(usuario, cliente=None):
    return identity_security.status(_identificadores_seguridad(usuario, cliente))["blocked"]


def _respuesta_acceso_bloqueado():
    return jsonify({
        "ok": False, "bloqueado": True, "intentos_restantes": 0,
        "error": "Acceso bloqueado permanentemente tras cinco fallos de validación de identidad.",
    }), 403


def _registrar_fallo_identidad(usuario, cliente):
    estado = identity_security.record_failure(_identificadores_seguridad(usuario, cliente))
    if estado["blocked"]:
        return _respuesta_acceso_bloqueado()
    restantes = estado["remaining"]
    return jsonify({
        "ok": False, "bloqueado": False, "intentos_restantes": restantes,
        "error": f"Los apellidos y nombres no coinciden con el DNI. Te quedan {restantes} intento(s) antes del bloqueo permanente.",
    }), 422


def sesion_opcional(f):
    """Adjunta g.usuario si hay un Bearer token válido. Nunca bloquea la
    petición: sin token (o inválido), la ruta sigue en modo invitado."""
    @wraps(f)
    def envoltura(*args, **kwargs):
        g.usuario = None
        validacion_unificada = False
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer ") and _supabase_configurado():
            token = auth_header.removeprefix("Bearer ").strip()
            if token and len(token) <= 8192:
                if isinstance(identity_security, SupabaseIdentitySecurity):
                    validacion_unificada = True
                    try:
                        g.usuario, blocked = identity_security.authorize(token, SUPABASE_KEY)
                    except ValueError:
                        g.usuario = None
                    else:
                        if blocked:
                            return _respuesta_acceso_bloqueado()
                elif not identity_security.token_revoked(token):
                    try:
                        g.usuario = auth_obtener_usuario(token)
                    except Exception:
                        g.usuario = None
        if g.usuario and not validacion_unificada and _acceso_bloqueado(g.usuario):
            return _respuesta_acceso_bloqueado()
        return f(*args, **kwargs)
    return envoltura


def sesion_requerida(f):
    """Igual que sesion_opcional, pero BLOQUEA la petición si no hay un
    Bearer token válido. Se usa en las rutas que ahora exigen login
    (buscar, guardar receta, ver historial)."""
    @wraps(f)
    def envoltura(*args, **kwargs):
        g.usuario = None
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer ") and _supabase_configurado():
            token = auth_header.removeprefix("Bearer ").strip()
            if not token or len(token) > 8192:
                return jsonify({"ok": False, "requiere_login": True, "error": "La sesión venció. Inicia sesión nuevamente."}), 401
            if isinstance(identity_security, SupabaseIdentitySecurity):
                try:
                    with measure_stage("seguridad"):
                        authorize = (identity_security.authorize_location
                                     if request.endpoint == "api_validar_direccion"
                                     else identity_security.authorize)
                        g.usuario, blocked = authorize(token, SUPABASE_KEY)
                except ValueError:
                    return jsonify({"ok": False, "requiere_login": True,
                                    "error": "La sesión venció. Inicia sesión nuevamente."}), 401
                if blocked:
                    return _respuesta_acceso_bloqueado()
                return f(*args, **kwargs)
            with measure_stage("revocacion"):
                revoked = identity_security.token_revoked(token)
            if revoked:
                return jsonify({"ok": False, "requiere_login": True, "error": "La sesión venció. Inicia sesión nuevamente."}), 401
            try:
                with measure_stage("autenticacion"):
                    g.usuario = auth_obtener_usuario(token)
            except Exception:
                g.usuario = None
        if not g.usuario:
            return jsonify({
                "ok": False,
                "error": "Debes iniciar sesión para usar esta función",
                "requiere_login": True,
            }), 401
        if request.endpoint != "api_auth_eliminar":
            with measure_stage("bloqueo"):
                blocked = _acceso_bloqueado(g.usuario)
            if blocked:
                return _respuesta_acceso_bloqueado()
        return f(*args, **kwargs)
    return envoltura


def _es_admin(usuario) -> bool:
    """El rol sale de la identidad verificada por Supabase (correo confirmado) y de ADMIN_EMAIL
    en el servidor; nunca de datos enviados por el navegador. Admite varios correos separados por coma."""
    if not usuario:
        return False
    correo = (usuario.get("email") or "").strip().lower()
    permitidos = [c.strip().lower() for c in os.getenv("ADMIN_EMAIL", "").split(",") if c.strip()]
    return bool(correo) and any(hmac.compare_digest(correo, c) for c in permitidos)


def admin_requerido(f):
    """Debe aplicarse DEBAJO de @sesion_requerida: exige además el rol administrador (403 si no)."""
    @wraps(f)
    def envoltura(*args, **kwargs):
        if not _es_admin(g.usuario):
            app.logger.warning("Acceso administrativo denegado al usuario %s en %s", g.usuario.get("id"), request.path)
            return jsonify({"ok": False, "error": "No tienes permisos de administrador"}), 403
        return f(*args, **kwargs)
    return envoltura


# ---------------------------------------------------------------------------
# Datos geográficos — zona de cobertura actual del servicio.
# Por ahora FarmaPulse solo opera en estos 3 distritos de Lima; agregar
# más adelante es tan simple como sumar entradas a esta lista (no hay
# que tocar nada más, el frontend arma los selects a partir de esto).
# ---------------------------------------------------------------------------
UBICACIONES_PERU = {
    "Lima": {
        "Lima": ["San Borja", "San Luis", "La Victoria"],
    },
}

# ---------------------------------------------------------------------------
# Configuración del servicio de delivery (mostrada en el resumen de
# compra / checkout). Un solo lugar para editar zona, tiempo y costo.
# ---------------------------------------------------------------------------
ZONA_DELIVERY = ["San Borja", "San Luis", "La Victoria"]
TIEMPO_DELIVERY_MINUTOS = 35
COSTO_DELIVERY = 5.00

# ---------------------------------------------------------------------------
# Catálogo base para generación de datos simulados (fallback resiliente)
# ---------------------------------------------------------------------------
FARMACIAS_CADENA = ["Inkafarma", "Mifarma", "Boticas y Salud", "Farmacia Arcángel",
                     "Boticas Fasa", "Farmacias Felicidad"]
FARMACIAS_LOCALES = ["Botica San Martín", "Botica La Merced", "Botica Divino Niño",
                      "Botica Santa Rosa", "Botica El Ahorro"]

CATALOGO_MEDICAMENTOS = [
    {"nombre": "Ibuprofeno 400mg", "dci": "Ibuprofeno", "marca": "Doloral"},
    {"nombre": "Paracetamol 500mg", "dci": "Paracetamol", "marca": "Panadol"},
    {"nombre": "Amoxicilina 500mg", "dci": "Amoxicilina", "marca": "Amoxil"},
    {"nombre": "Loratadina 10mg", "dci": "Loratadina", "marca": "Clarityne"},
    {"nombre": "Omeprazol 20mg", "dci": "Omeprazol", "marca": "Losec"},
    {"nombre": "Metformina 850mg", "dci": "Metformina", "marca": "Glucophage"},
    {"nombre": "Losartán 50mg", "dci": "Losartán Potásico", "marca": "Cozaar"},
    {"nombre": "Azitromicina 500mg", "dci": "Azitromicina", "marca": "Zitromax"},
    {"nombre": "Diclofenaco 50mg", "dci": "Diclofenaco Sódico", "marca": "Cataflam"},
    {"nombre": "Cetirizina 10mg", "dci": "Cetirizina", "marca": "Zyrtec"},
]

PRESENTACIONES = ["Blíster x 10", "Caja x 10", "Caja x 20", "Blíster x 8", "Frasco x 1"]


# ---------------------------------------------------------------------------
# Utilidades de negocio
# ---------------------------------------------------------------------------
def _generar_datos_demo(termino_busqueda, departamento=None, provincia=None,
                         distrito=None, farmacia=None):
    """
    Genera resultados de DEMOSTRACIÓN en Soles (S/) para cuando ninguna
    farmacia registrada (ver scrapers/registry.py) devolvió resultados
    reales todavía — por ejemplo, mientras se termina de completar un
    scraper, o si todas las farmacias están momentáneamente caídas. Los
    precios y establecimientos son representativos del mercado peruano,
    no datos reales de inventario.
    """
    termino = (termino_busqueda or "").strip().lower()

    # Filtra el catálogo por coincidencia de nombre o principio activo (DCI).
    coincidencias = [
        med for med in CATALOGO_MEDICAMENTOS
        if termino in med["nombre"].lower() or termino in med["dci"].lower()
    ] if termino else CATALOGO_MEDICAMENTOS

    if not coincidencias:
        return []

    resultados = []
    distrito_final = distrito or "San Borja"

    for med in coincidencias:
        # --- Versión GENÉRICA (usualmente más barata) ---
        precio_unit_generico = round(random.uniform(0.15, 0.60), 2)
        cantidad_generico = random.choice([8, 10, 20])
        farmacia_generica = farmacia or random.choice(FARMACIAS_LOCALES + FARMACIAS_CADENA)
        resultados.append({
            "id": str(uuid.uuid4()),
            "medicamento": med["nombre"],
            "dci": med["dci"],
            "tipo": "GENERICO",
            "farmacia": farmacia_generica,
            "distrito": distrito_final,
            "presentacion": f"Blíster x {cantidad_generico}",
            "precio_empaque": round(precio_unit_generico * cantidad_generico, 2),
            "precio_unitario": precio_unit_generico,
            "laboratorio": random.choice(
                ["Genfar", "Medifarma", "Portugal", "Farmindustria"]),
        })

        # --- Versión MARCA (usualmente más cara) ---
        precio_unit_marca = round(precio_unit_generico * random.uniform(2.5, 5.5), 2)
        cantidad_marca = random.choice([8, 10, 20])
        farmacia_marca = farmacia or random.choice(FARMACIAS_CADENA)
        resultados.append({
            "id": str(uuid.uuid4()),
            "medicamento": med["marca"],
            "dci": med["dci"],
            "tipo": "MARCA",
            "farmacia": farmacia_marca,
            "distrito": distrito_final,
            "presentacion": f"Caja x {cantidad_marca}",
            "precio_empaque": round(precio_unit_marca * cantidad_marca, 2),
            "precio_unitario": precio_unit_marca,
            "laboratorio": random.choice(
                ["Bayer", "Pfizer", "GSK", "Roche"]),
        })

    return resultados


def _calcular_ahorro_y_ordenar(resultados):
    """
    Ordena los resultados por precio unitario ascendente y calcula el
    porcentaje de ahorro del mejor genérico frente al precio de marca
    más alto disponible para el mismo principio activo (DCI).
    """
    if not resultados:
        return [], None

    resultados_ordenados = sorted(resultados, key=lambda r: r["precio_unitario"])

    mejor = resultados_ordenados[0]
    precios_marca = [r["precio_unitario"] for r in resultados if r["tipo"] == "MARCA"]

    ahorro_maximo = None
    if precios_marca:
        precio_marca_referencia = max(precios_marca)
        if precio_marca_referencia > 0:
            porcentaje = round(
                (1 - (mejor["precio_unitario"] / precio_marca_referencia)) * 100
            )
            ahorro_maximo = {
                "medicamento": mejor["medicamento"],
                "farmacia": mejor["farmacia"],
                "precio_unitario": mejor["precio_unitario"],
                "porcentaje_ahorro": max(porcentaje, 0),
                "precio_marca_referencia": precio_marca_referencia,
            }

    return resultados_ordenados, ahorro_maximo


# ---------------------------------------------------------------------------
# Rutas - Vistas HTML
# ---------------------------------------------------------------------------
@app.route("/admin")
def panel_administrador():
    # La app autentica con Bearer en sessionStorage (sin cookies): una navegación del navegador no puede
    # enviar ese encabezado. Esta página es solo la estructura vacía del panel; no contiene datos ni
    # correos. Toda la información se pide a /api/admin/*, que sí exige sesión válida y rol administrador.
    respuesta = app.make_response(render_template("admin_dashboard.html"))
    respuesta.headers["Cache-Control"] = "no-store"
    respuesta.headers["X-Robots-Tag"] = "noindex, nofollow"
    return respuesta

def _invalidar_cache_admin():
    with _ADMIN_COMPRAS_LOCK:
        _ADMIN_COMPRAS_CACHE.clear()


def _admin_list_cacheado(desde_utc, hasta_utc):
    if not _produccion:
        return payment_ledger.admin_list(desde_utc, hasta_utc)
    clave = (desde_utc, hasta_utc)
    ahora = time.monotonic()
    lider = False
    with _ADMIN_COMPRAS_LOCK:
        entrada = _ADMIN_COMPRAS_CACHE.get(clave)
        if entrada and entrada[0] > ahora:
            return entrada[1]
        espera = _ADMIN_COMPRAS_INFLIGHT.get(clave)
        if espera is None:
            espera = Event()
            _ADMIN_COMPRAS_INFLIGHT[clave] = espera
            lider = True
    if not lider:
        espera.wait(10)
        with _ADMIN_COMPRAS_LOCK:
            entrada = _ADMIN_COMPRAS_CACHE.get(clave)
            if entrada and entrada[0] > time.monotonic():
                return entrada[1]
        return payment_ledger.admin_list(desde_utc, hasta_utc)
    try:
        ordenes = payment_ledger.admin_list(desde_utc, hasta_utc)
        with _ADMIN_COMPRAS_LOCK:
            if len(_ADMIN_COMPRAS_CACHE) >= 32:
                _ADMIN_COMPRAS_CACHE.clear()
            _ADMIN_COMPRAS_CACHE[clave] = (time.monotonic() + _READ_CACHE_SECONDS, ordenes)
        return ordenes
    finally:
        with _ADMIN_COMPRAS_LOCK:
            _ADMIN_COMPRAS_INFLIGHT.pop(clave, None)
            espera.set()


@app.route("/api/admin/compras", methods=["GET"])
@limiter.limit("60 per minute")
@sesion_requerida
@admin_requerido
def api_admin_compras():
    try:
        parametros = admin_panel.leer_parametros(request.args)
    except admin_panel.ParametrosInvalidos as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    desde_utc, hasta_utc = admin_panel.rango_utc(parametros["desde"], parametros["hasta"])
    ordenes = _admin_list_cacheado(desde_utc, hasta_utc)
    respuesta = jsonify(admin_panel.construir_panel(ordenes, parametros))
    respuesta.headers["Cache-Control"] = "no-store"
    return respuesta


@app.route("/")
def index():
    """Pantalla 1: Home / Hero Landing."""
    return render_template("index.html")


@app.route("/comparador")
def comparador():
    """Pantalla 2: Dashboard Comparador (precios en vivo de las farmacias registradas)."""
    return render_template("comparador.html", ubicaciones=UBICACIONES_PERU)


# ---------------------------------------------------------------------------
# Rutas - API
# ---------------------------------------------------------------------------
@app.route("/api/ubicaciones", methods=["GET"])
def api_ubicaciones():
    """Devuelve el árbol Departamento -> Provincia -> Distrito para los selects."""
    return jsonify({"ok": True, "data": UBICACIONES_PERU})


@app.route("/healthz", methods=["GET"])
@limiter.exempt
@talisman(force_https=False)
def healthz():
    """Comprobación de salud para Render (Settings -> Health Check Path). No toca la base ni Mercado Pago."""
    return jsonify({"ok": True, "commit": os.getenv("RENDER_GIT_COMMIT", "")[:7]}), 200


@app.route("/api/config", methods=["GET"])
def api_config():
    """Config pública para el frontend (pasarela de pago,
    y datos del servicio de delivery mostrados en el checkout)."""
    return jsonify({
        "ok": True,
        "mercado_pago_public_key": MERCADO_PAGO_PUBLIC_KEY,
        "pasarela_configurada": _pagos_configurados() and _comercio_de_pruebas(MERCADO_PAGO_ACCESS_TOKEN),
        "zona_delivery": ZONA_DELIVERY,
        "tiempo_delivery_minutos": TIEMPO_DELIVERY_MINUTOS,
        "costo_delivery": COSTO_DELIVERY,
        "geocodificador_configurado": True,
    })


# ---------------------------------------------------------------------------
# Pagos con Mercado Pago y comprobantes por correo
# ---------------------------------------------------------------------------
def _enviar_comprobante(email: str, nombre: str, dni: str, cliente: dict, productos: list, subtotal: Decimal, delivery: Decimal, total: Decimal, pago_id: str) -> None:
    prueba = cliente.get("compra_prueba") is True
    if prueba:
        lineas = [f"Hola {nombre}, la simulación de compra en FarmaPulse se completó.", "",
                  "Este correo corresponde a una simulación. No se realizó un cobro ni se generó un pedido real.",
                  "", f"Referencia: {pago_id}", f"Nombre: {nombre}", f"DNI: {dni}", f"Correo: {email}", "", "Productos:"]
    else:
        lineas = [f"Hola {nombre}, tu compra fue realizada con éxito.", "",
                  f"Comprobante de pago: {pago_id}", f"Nombre: {nombre}", f"DNI: {dni}", f"Correo: {email}", "", "Productos:"]
    lineas.extend(f"- {p['medicamento']} ({p['presentacion']}) en {p['farmacia']}: S/ {p['precio']}" for p in productos)
    lineas.extend(["", f"Dirección: {cliente['direccion']}, {cliente['distrito']}",
                   f"Subtotal: S/ {subtotal:.2f}", f"Delivery: S/ {delivery:.2f}",
                   f"{'Total simulado' if prueba else 'Total pagado'}: S/ {total:.2f}"])
    if not prueba:
        lineas.extend(["", "Este correo confirma el pago procesado por Mercado Pago."])
    enviar_correo(_config_correo(), email, f"Comprobante de compra FarmaPulse - {pago_id}",
                  "\n".join(lineas), idempotency_key=f"comprobante-{pago_id}")

def _datos_checkout(items: list):
    if not isinstance(items, list) or not items or len(items) > 20:
        raise ValueError("El carrito no es válido")
    productos = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("El carrito no es válido")
        cotizacion = _COTIZACIONES.loads(item.get("cotizacion", ""), max_age=1800)
        precio = Decimal(cotizacion["precio"])
        if not precio.is_finite() or precio <= 0:
            raise ValueError("El precio del carrito no es válido")
        productos.append(cotizacion)
    subtotal = sum((Decimal(p["precio"]) for p in productos), Decimal("0.00"))
    delivery = Decimal(str(COSTO_DELIVERY)).quantize(Decimal("0.01"))
    return productos, subtotal, delivery, subtotal + delivery


def _firmar_precio_producto(producto):
    precio = producto.get("precio_empaque")
    if precio is None:
        precio = producto.get("precio_unitario")
    precio = Decimal(str(precio)).quantize(Decimal("0.01"))
    if not precio.is_finite() or precio <= 0:
        raise ValueError("Precio no disponible")
    datos = {"medicamento": producto["medicamento"], "farmacia": producto["farmacia"],
             "presentacion": producto.get("presentacion") or "presentación única", "precio": str(precio)}
    return {**producto, "presentacion": datos["presentacion"], "precio_empaque": float(precio),
            "cotizacion": _COTIZACIONES.dumps(datos), "comprable": True}


def _identificador_producto(producto):
    return tuple(" ".join(unicodedata.normalize("NFC", str(producto.get(campo) or defecto)).casefold().split())
                 for campo, defecto in (("medicamento", ""), ("farmacia", ""), ("presentacion", "presentación única")))


@app.route("/api/checkout/cotizar", methods=["POST"])
@csrf.exempt
@limiter.limit("5 per minute")
@sesion_requerida
def api_checkout_cotizar():
    body = request.get_json(silent=True)
    items = body.get("productos") if isinstance(body, dict) else None
    if (not isinstance(items, list) or not 1 <= len(items) <= 20
            or any(not isinstance(item, dict) or any(
                not isinstance(item.get(campo), str) or not 1 <= len(item[campo].strip()) <= 250
                for campo in ("medicamento", "farmacia"))
                or (item.get("presentacion") is not None and (
                    not isinstance(item["presentacion"], str) or len(item["presentacion"]) > 250))
                for item in items)):
        return jsonify({"ok": False, "error": "El carrito no es válido"}), 400
    actualizados, consultas = [], {}
    for item in items:
        try:
            token = item.get("cotizacion", "")
            if not isinstance(token, str):
                raise ValueError
            datos = _COTIZACIONES.loads(token, max_age=1800)
            precio = Decimal(datos["precio"])
            if not precio.is_finite() or precio <= 0 or _identificador_producto(datos) != _identificador_producto(item):
                raise ValueError
            actualizados.append({**item, "precio_empaque": float(precio), "comprable": True})
            continue
        except (BadSignature, SignatureExpired, ValueError, KeyError, TypeError, InvalidOperation):
            pass
        clave = (item["medicamento"].strip(), item["farmacia"].strip())
        if clave not in consultas:
            consultas[clave] = buscar_en_farmacias(clave[0], farmacia_filtro=clave[1])
        coincidencias = [p for p in consultas[clave] if _identificador_producto(p) == _identificador_producto(item)]
        try:
            if not coincidencias or len({str(p.get("precio_empaque") if p.get("precio_empaque") is not None
                                               else p.get("precio_unitario")) for p in coincidencias}) != 1:
                raise ValueError
            actualizados.append(_firmar_precio_producto(coincidencias[0]))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            return jsonify({"ok": False, "error": f"{item['medicamento']} ya no está disponible para compra en esa presentación. Retíralo del carrito o elige otra opción."}), 409
    subtotal = sum((Decimal(_COTIZACIONES.loads(p["cotizacion"])["precio"]) for p in actualizados), Decimal("0.00"))
    delivery = Decimal(str(COSTO_DELIVERY)).quantize(Decimal("0.01"))
    return jsonify({"ok": True, "productos": actualizados, "subtotal": str(subtotal),
                    "delivery": str(delivery), "total": str(subtotal + delivery)})


def _normalizar_texto(texto: str) -> str:
    sin_acentos = unicodedata.normalize("NFKD", texto)
    return "".join(caracter for caracter in sin_acentos if not unicodedata.combining(caracter)).casefold().strip()


def _consultar_sugerencias_direccion(texto: str, distrito: str = "") -> list:
    respuesta = _external_request("GET",
        "https://photon.komoot.io/api/",
        params={"q": f"{texto}, {distrito}, Lima, Peru", "limit": 30,
                "lat": -12.085, "lon": -77.01, "zoom": 15,
                "bbox": "-77.06,-12.14,-76.96,-12.04"},
        headers={"User-Agent": "FarmaPulse/1.0", "Accept-Language": "es"},
        # Separo conexión y lectura. El timeout escalar anterior podía agotarse
        # en ambas etapas y producir máximos cercanos a 16 segundos.
        timeout=(3, 5),
    )
    respuesta.raise_for_status()
    datos = respuesta.json()
    if not isinstance(datos, dict):
        raise ValueError("Respuesta inválida del servicio de mapas")
    palabras_omitidas = {"calle", "avenida", "av", "jiron", "jr", "pasaje", "psje", "de", "del", "la", "las", "los", "el"}
    palabras = set(re.findall(r"[a-z]+", _normalizar_texto(texto))) - palabras_omitidas
    numero_buscado = re.search(r"\b\d+[a-z]?\b", _normalizar_texto(texto))
    sugerencias, vistos = [], set()
    for feature in datos.get("features", []):
        if not isinstance(feature, dict):
            continue
        propiedades = feature.get("properties") or {}
        coordenadas = (feature.get("geometry") or {}).get("coordinates") or []
        if not isinstance(propiedades, dict) or len(coordenadas) != 2:
            continue
        longitud, latitud = coordenadas
        distrito_real = district_for_point(latitud, longitud)
        if not distrito_real or (distrito and distrito_real != distrito):
            continue
        tipo = propiedades.get("type")
        if tipo in {"country", "state", "county", "city", "district", "locality"}:
            continue
        calle = str(propiedades.get("street") or "").strip()
        numero = str(propiedades.get("housenumber") or "").strip()
        nombre = str(propiedades.get("name") or calle).strip()
        if not calle and tipo not in {"street", "house"}:
            continue
        palabras_calle = set(re.findall(r"[a-z]+", _normalizar_texto(calle or nombre)))
        if palabras and len(palabras & palabras_calle) / len(palabras) < 0.6:
            continue
        if numero_buscado and numero and _normalizar_texto(numero) != numero_buscado.group():
            continue
        principal = f"{calle} {numero}".strip() if calle else nombre
        if not principal:
            continue
        descripcion = f"{principal}, {distrito_real}"
        clave = (descripcion, round(latitud, 5), round(longitud, 5))
        if clave in vistos:
            continue
        vistos.add(clave)
        sugerencias.append({
            "descripcion": descripcion, "latitud": latitud, "longitud": longitud,
            "distrito": distrito_real, "direccion_precisa": bool(calle and numero),
        })
    return sorted(sugerencias, key=lambda lugar: not lugar["direccion_precisa"])[:6]


def _consultar_sugerencias_direccion_optimizado(texto: str, distrito: str = "") -> list:
    """Evita consultas duplicadas a Photon y tolera fallos externos breves."""
    if not ENABLE_SUGGESTIONS_CACHE:
        return _consultar_sugerencias_direccion(texto, distrito)

    clave = (_normalizar_texto(texto), _normalizar_texto(distrito))
    ahora = time.monotonic()
    lider = False
    respaldo = None
    with _SUGGESTIONS_CACHE_LOCK:
        entrada = _SUGGESTIONS_CACHE.get(clave)
        if entrada and entrada[0] > ahora:
            return copy.deepcopy(list(entrada[2]))
        if entrada and entrada[1] > ahora:
            respaldo = entrada[2]

        fallo_hasta = _SUGGESTIONS_FAILURES.get(clave, 0)
        if fallo_hasta > ahora:
            if respaldo is not None:
                return copy.deepcopy(list(respaldo))
            raise requests.RequestException("El geocodificador está temporalmente no disponible")

        espera = _SUGGESTIONS_INFLIGHT.get(clave)
        if espera is None:
            espera = Event()
            _SUGGESTIONS_INFLIGHT[clave] = espera
            lider = True
        elif respaldo is not None:
            # Mientras un hilo renueva la entrada vencida, los demás reciben la
            # última respuesta válida sin quedar en cola detrás de Photon.
            return copy.deepcopy(list(respaldo))

    if not lider:
        if not espera.wait(SUGGESTIONS_WAIT_SECONDS):
            raise requests.Timeout("Tiempo de espera agotado consultando el geocodificador")
        with _SUGGESTIONS_CACHE_LOCK:
            entrada = _SUGGESTIONS_CACHE.get(clave)
            ahora = time.monotonic()
            if entrada and entrada[1] > ahora:
                return copy.deepcopy(list(entrada[2]))
        raise requests.RequestException("El geocodificador está temporalmente no disponible")

    try:
        resultado = tuple(_consultar_sugerencias_direccion(texto, distrito))
        with _SUGGESTIONS_CACHE_LOCK:
            ahora = time.monotonic()
            vencidas = [k for k, entrada in _SUGGESTIONS_CACHE.items() if entrada[1] <= ahora]
            for k in vencidas:
                _SUGGESTIONS_CACHE.pop(k, None)
                _SUGGESTIONS_FAILURES.pop(k, None)
            if len(_SUGGESTIONS_CACHE) >= SUGGESTIONS_CACHE_MAX_ENTRIES:
                mas_antigua = min(_SUGGESTIONS_CACHE, key=lambda k: _SUGGESTIONS_CACHE[k][1])
                _SUGGESTIONS_CACHE.pop(mas_antigua, None)
                _SUGGESTIONS_FAILURES.pop(mas_antigua, None)
            _SUGGESTIONS_CACHE[clave] = (
                ahora + SUGGESTIONS_CACHE_SECONDS,
                ahora + SUGGESTIONS_STALE_SECONDS,
                resultado,
            )
            _SUGGESTIONS_FAILURES.pop(clave, None)
        return copy.deepcopy(list(resultado))
    except (requests.RequestException, ValueError):
        with _SUGGESTIONS_CACHE_LOCK:
            ahora = time.monotonic()
            fallos_vencidos = [k for k, vence in _SUGGESTIONS_FAILURES.items() if vence <= ahora]
            for k in fallos_vencidos:
                _SUGGESTIONS_FAILURES.pop(k, None)
            if len(_SUGGESTIONS_FAILURES) >= SUGGESTIONS_CACHE_MAX_ENTRIES:
                fallo_mas_antiguo = min(_SUGGESTIONS_FAILURES, key=_SUGGESTIONS_FAILURES.get)
                _SUGGESTIONS_FAILURES.pop(fallo_mas_antiguo, None)
            _SUGGESTIONS_FAILURES[clave] = ahora + SUGGESTIONS_FAILURE_SECONDS
        if respaldo is not None:
            app.logger.warning("Photon falló; se devolvieron sugerencias recientes de respaldo")
            return copy.deepcopy(list(respaldo))
        raise
    finally:
        with _SUGGESTIONS_CACHE_LOCK:
            _SUGGESTIONS_INFLIGHT.pop(clave, None)
            espera.set()


@app.route("/api/direcciones/sugerencias", methods=["POST"])
@csrf.exempt
@limiter.limit("20 per minute")
@sesion_requerida
def api_sugerencias_direccion():
    body = request.get_json(silent=True) or {}
    texto = body.get("texto", "") if isinstance(body, dict) else ""
    if not isinstance(texto, str) or not 3 <= len(texto.strip()) <= 120:
        return jsonify({"ok": False, "error": "Escribe al menos 3 caracteres de la dirección"}), 400
    try:
        distrito = body.get("distrito") or ""
        if distrito and distrito not in ZONA_DELIVERY:
            return jsonify({"ok": False, "error": "Selecciona un distrito de reparto"}), 400
        sugerencias = _consultar_sugerencias_direccion_optimizado(texto.strip(), distrito)
    except (requests.RequestException, ValueError):
        app.logger.warning("No se pudieron consultar sugerencias del geocodificador")
        return jsonify({"ok": False, "error": "No se pudo consultar el mapa abierto. Intenta nuevamente"}), 502
    return jsonify({"ok": True, "sugerencias": sugerencias})


@app.route("/api/direcciones/validar", methods=["POST"])
@csrf.exempt
@limiter.exempt
@sesion_requerida
def api_validar_direccion():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "La solicitud no es válida"}), 400
    latitud, longitud = body.get("latitud"), body.get("longitud")
    direccion = body.get("direccion")
    with measure_stage("geometria"):
        distrito = district_for_point(latitud, longitud)
    if not distrito:
        return jsonify({"ok": False, "error": "Ese punto está fuera de nuestra zona de reparto"}), 400
    if not isinstance(direccion, str) or not 5 <= len(direccion.strip()) <= 250:
        return jsonify({"ok": False, "error": "Ingresa la calle, número o referencia de entrega"}), 400
    lugar = {
        "place_id": f"punto:{latitud:.6f},{longitud:.6f}", "direccion": direccion.strip(),
        "distrito": distrito, "latitud": latitud, "longitud": longitud,
    }
    return jsonify({"ok": True, **lugar, "validacion": _VALIDACION_DIRECCION.dumps(lugar)})


def _datos_cliente_checkout(body: dict) -> dict:
    apellidos = body.get("apellidos")
    nombres = body.get("nombres")
    dni = body.get("dni")
    telefono = body.get("telefono")
    distrito = body.get("distrito")
    direccion = body.get("direccion")
    place_id = body.get("place_id")
    token_direccion = body.get("direccion_validacion")
    if (not isinstance(apellidos, str) or not 2 <= len(apellidos.strip()) <= 80
            or not isinstance(nombres, str) or not 2 <= len(nombres.strip()) <= 80
            or not isinstance(dni, str) or not re.fullmatch(r"\d{8}", dni)
            or not isinstance(telefono, str) or not re.fullmatch(r"9\d{8}", telefono)
            or distrito not in ZONA_DELIVERY
            or not isinstance(direccion, str) or not 5 <= len(direccion.strip()) <= 250
            or not isinstance(place_id, str) or not isinstance(token_direccion, str)):
        raise ValueError("Completa los datos y selecciona una dirección del mapa")
    apellidos_limpios, nombres_limpios = apellidos.strip(), nombres.strip()
    try:
        direccion_verificada = _VALIDACION_DIRECCION.loads(token_direccion, max_age=1800)
    except (BadSignature, SignatureExpired, TypeError):
        raise ValueError("La selección de la dirección venció. Búscala nuevamente en el mapa") from None
    if (not isinstance(direccion_verificada, dict)
            or district_for_point(direccion_verificada.get("latitud"), direccion_verificada.get("longitud")) != distrito
            or direccion_verificada.get("place_id") != place_id
            or direccion_verificada.get("direccion") != direccion.strip()
            or direccion_verificada.get("distrito") != distrito
            or distrito not in ZONA_DELIVERY):
        raise ValueError("La dirección o el distrito no coinciden con la selección del mapa")
    return {
        "apellidos": apellidos_limpios, "nombres": nombres_limpios,
        "nombre": f"{apellidos_limpios} {nombres_limpios}", "dni": dni,
        "telefono": telefono,
        "distrito": distrito, "direccion": direccion.strip(), "place_id": place_id,
        "latitud": direccion_verificada["latitud"], "longitud": direccion_verificada["longitud"],
    }


@app.route("/api/checkout/orden", methods=["POST"])
@csrf.exempt
@limiter.limit("5 per minute")
@sesion_requerida
def api_checkout_orden():
    if not _pagos_configurados():
        return jsonify({"ok": False, "error": "La pasarela o el correo no están configurados"}), 503
    if not _comercio_de_pruebas(MERCADO_PAGO_ACCESS_TOKEN):
        return jsonify({"ok": False, "error": "El pago de prueba no está disponible en este momento. No se realizó ningún cobro."}), 503
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "La solicitud no es válida"}), 400
    try:
        cliente = _datos_cliente_checkout(body)
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    nombre, dni = cliente["nombre"], cliente["dni"]
    if _acceso_bloqueado(g.usuario, cliente):
        return _respuesta_acceso_bloqueado()
    email = (g.usuario.get("email") or "").strip().lower()
    if len(nombre) < 2 or len(nombre) > 161 or not dni.isdigit() or len(dni) != 8 or not email:
        return jsonify({"ok": False, "error": "Ingresa tus apellidos, nombres y un DNI válido de 8 dígitos"}), 400
    try:
        _, _, _, total = _datos_checkout(body.get("productos") or [])
    except (BadSignature, SignatureExpired, KeyError, InvalidOperation, TypeError, ValueError):
        return jsonify({"ok": False, "error": "El carrito cambió o la cotización venció. Actualiza e intenta de nuevo"}), 400

    centimos = int(total * 100)
    if centimos < 1 or centimos > 700000:
        return jsonify({"ok": False, "error": "El total está fuera del rango permitido por Mercado Pago"}), 400
    if not RENIEC_TOKEN:
        return jsonify({"ok": False, "error": "La validación del DNI no está disponible en este momento"}), 503
    try:
        persona = consultar_dni_reniec(dni)
    except LookupError:
        return _registrar_fallo_identidad(g.usuario, cliente)
    except requests.Timeout:
        return jsonify({"ok": False, "error": "La consulta de DNI tardó demasiado. Intenta nuevamente"}), 504
    except (requests.RequestException, ValueError):
        app.logger.warning("No se pudo completar la consulta de DNI con el proveedor")
        return jsonify({"ok": False, "error": "No se pudo validar la identidad. Intenta nuevamente"}), 502
    if _normalizar_nombre_persona(nombre) != _normalizar_nombre_persona(persona["nombre"]):
        return _registrar_fallo_identidad(g.usuario, cliente)
    if _acceso_bloqueado(g.usuario, cliente):
        return _respuesta_acceso_bloqueado()
    orden_id = f"fp_{uuid.uuid4().hex}"
    firma = _COTIZACIONES.dumps({**cliente, "id": orden_id, "amount": centimos, "email": email,
                               "identidad_validada": True, "usuario_id": g.usuario.get("id")})
    pagador = {"nombre": f"{cliente['nombres']} {cliente['apellidos']}", "dni": dni}
    if os.getenv("MERCADO_PAGO_TEST_APPROVAL") == "1" and _comercio_de_pruebas(MERCADO_PAGO_ACCESS_TOKEN):
        pagador["nombre_tarjeta_prueba"] = "APRO-AUTH"
    return jsonify({"ok": True, "orden_id": orden_id, "orden_firma": firma, "amount": centimos,
                    "pagador": pagador})


@app.route("/api/checkout/pagar", methods=["POST"])
@csrf.exempt
@limiter.limit("5 per minute")
@sesion_requerida
def api_checkout_pagar():
    if not _pagos_configurados():
        return jsonify({"ok": False, "error": "La pasarela o el correo no están configurados"}), 503
    if not _comercio_de_pruebas(MERCADO_PAGO_ACCESS_TOKEN):
        return jsonify({"ok": False, "error": "El pago de prueba no está disponible en este momento. No se realizó ningún cobro."}), 503
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "La solicitud no es válida"}), 400
    try:
        cliente = _datos_cliente_checkout(body)
    except ValueError as error:
        return jsonify({"ok": False, "error": str(error)}), 400
    nombre, dni = cliente["nombre"], cliente["dni"]
    if _acceso_bloqueado(g.usuario, cliente):
        return _respuesta_acceso_bloqueado()
    token = body.get("token")
    method = body.get("payment_method_id")
    payment_type = body.get("payment_type_id")
    issuer = body.get("issuer_id")
    installments = body.get("installments")
    if (not isinstance(token, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", token)
            or not isinstance(method, str) or not re.fullmatch(r"[a-zA-Z0-9_]{1,40}", method)
            or not isinstance(payment_type, str) or payment_type not in {"credit_card", "debit_card"}
            or isinstance(installments, bool) or not re.fullmatch(r"\d{1,2}", str(installments))
            or not 1 <= int(installments) <= 48
            or (issuer not in (None, "") and not re.fullmatch(r"\d{1,20}", str(issuer)))):
        return jsonify({"ok": False, "error": "Los datos del pago con tarjeta no son válidos"}), 400
    orden_firma = body.get("orden_firma")
    if not isinstance(orden_firma, str):
        return jsonify({"ok": False, "error": "La orden no es válida"}), 400
    email = (g.usuario.get("email") or "").strip().lower()
    try:
        productos, subtotal, delivery, total = _datos_checkout(body.get("productos") or [])
        orden = _COTIZACIONES.loads(orden_firma, max_age=1800)
        if (not isinstance(orden, dict) or orden.get("identidad_validada") is not True
                or orden.get("email") != email or orden.get("amount") != int(total * 100)
                or any(orden.get(campo) != valor for campo, valor in cliente.items())
                or orden.get("usuario_id") != g.usuario.get("id")
                or not orden.get("id", "").startswith("fp_")):
            raise ValueError
    except (BadSignature, SignatureExpired, KeyError, InvalidOperation, TypeError, ValueError):
        return jsonify({"ok": False, "error": "La orden o la cotización no corresponden a esta compra"}), 400

    previous = payment_ledger.claim(orden["id"], token, "", str(g.usuario["id"]))
    if previous:
        result, status = previous
        return jsonify(result), status
    payment_ledger.set_context(orden["id"], {
        "email": email, "cliente": cliente, "productos": productos,
        "subtotal": str(subtotal), "delivery": str(delivery), "total": str(total), "modo_prueba": True,
    })
    payload = crear_orden(orden["id"], total, email, cliente, token, method, payment_type, int(installments))
    try:
        respuesta = _external_request("POST", "https://api.mercadopago.com/v1/orders",
            headers={"Authorization": f"Bearer {MERCADO_PAGO_ACCESS_TOKEN}", "Content-Type": "application/json",
                     "X-Idempotency-Key": orden["id"]}, json=payload, timeout=20)
        datos = respuesta.json()
    except (requests.RequestException, ValueError):
        return _pago_sin_confirmar(orden["id"])
    if respuesta.status_code >= 500 or respuesta.status_code == 429 or not isinstance(datos, dict):
        return _pago_sin_confirmar(orden["id"])
    if respuesta.status_code >= 400:
        result = {"ok": False, "estado": "rechazado", "pago_confirmado": False,
                  "error": "Mercado Pago no pudo procesar la tarjeta. Revisa los datos o utiliza otra tarjeta"}
        if respuesta.status_code in (401, 403):
            result["error"] = "La configuración de Mercado Pago necesita revisión. Contacta a soporte"
        payment_ledger.finish(orden["id"], "rejected", result, 402)
        return jsonify(result), 402
    return _procesar_resultado_mercado_pago(orden["id"], datos)


def _pago_sin_confirmar(orden_id):
    result = {"ok": False, "estado": "sin_confirmar", "referencia": orden_id,
              "error": "No se pudo confirmar el resultado. No repitas el pago; contacta a soporte con la referencia " + orden_id}
    payment_ledger.finish(orden_id, "unknown", result, 502)
    return jsonify(result), 502


def _procesar_resultado_mercado_pago(orden_id, datos):
    _invalidar_cache_admin()

    record = payment_ledger.get(orden_id)
    if not record or not record["context"]:
        return jsonify({"ok": False, "error": "La orden no existe"}), 404
    context = record["context"]
    try:
        resultado = leer_orden(datos, orden_id, Decimal(context["total"]))
    except (ValueError, InvalidOperation, KeyError, TypeError, AttributeError):
        return _pago_sin_confirmar(orden_id)
    pago_id, status = resultado["pago_id"], resultado["status"]
    base = {"ok": False, "pago_id": pago_id, "orden_proveedor": resultado["orden_proveedor"],
            "status": status, "status_detail": resultado["status_detail"],
            "pago_confirmado": False, "referencia": orden_id}
    if resultado["estado"] == "approved":
        result = {**base, "ok": True, "estado": "aprobado", "pago_confirmado": True,
                  "comprobante_enviado": False, "mensaje": "Pago aprobado; el comprobante está pendiente de envío"}
        payment_ledger.settle(orden_id, "approved", result, 200)
        return jsonify(_entregar_comprobante(orden_id)), 200
    if resultado["estado"] == "pending":
        result = {**base, "estado": "pendiente", "error": "Tu pago está pendiente de confirmación. No vuelvas a pagar"}
        if resultado.get("challenge_url"):
            result["challenge_url"] = resultado["challenge_url"]
        saved, status_code, _ = payment_ledger.settle(orden_id, "pending", result, 202)
        return jsonify(saved), status_code
    if resultado["estado"] == "rejected":
        result = {**base, "estado": "rechazado", "error": "El pago no fue aprobado. Revisa la tarjeta o utiliza otra"}
        saved, status_code, _ = payment_ledger.settle(orden_id, "rejected", result, 402)
        return jsonify(saved), status_code
    return _pago_sin_confirmar(orden_id)


def _entregar_comprobante(orden_id):
    record = payment_ledger.get(orden_id)
    if payment_ledger.claim_receipt(orden_id):
        context, result = record["context"], record["response"]
        cliente = {**context["cliente"], "compra_prueba": context.get("modo_prueba") is True or result["orden_proveedor"].startswith("ORDTST")}
        try:
            _enviar_comprobante(context["email"], cliente["nombre"], cliente["dni"], cliente,
                context["productos"], Decimal(context["subtotal"]), Decimal(context["delivery"]),
                Decimal(context["total"]), result["pago_id"])
        except (MailError, smtplib.SMTPException, OSError):
            app.logger.warning("No se pudo enviar el comprobante del pago %s", result["pago_id"])
        else:
            result.update(comprobante_enviado=True, mensaje="Tu compra fue realizada con éxito")
            payment_ledger.finish(orden_id, "approved", result, 200)
        finally:
            payment_ledger.release_receipt(orden_id)
    return payment_ledger.get(orden_id)["response"]


@app.cli.command("reenviar-comprobantes")
def reenviar_comprobantes():
    """Reintenta correos pendientes sin generar cargos nuevos."""
    for orden_id in payment_ledger.pending_receipts():
        _entregar_comprobante(orden_id)


@app.route("/api/checkout/estado/<orden_id>", methods=["GET"])
@limiter.limit("30 per minute")
@sesion_requerida
def api_checkout_estado(orden_id):
    record = payment_ledger.get(orden_id, str(g.usuario["id"]))
    if not record:
        return jsonify({"ok": False, "error": "La orden no existe"}), 404
    result = record["response"]
    if record["state"] == "approved":
        return jsonify(_entregar_comprobante(orden_id)), 200
    if record["state"] != "pending" or not result or not result.get("orden_proveedor"):
        return jsonify(result or {"ok": False, "estado": "procesando"}), record["status"] or 202
    try:
        response = _external_request("GET", f"https://api.mercadopago.com/v1/orders/{result['orden_proveedor']}",
            headers={"Authorization": f"Bearer {MERCADO_PAGO_ACCESS_TOKEN}"}, timeout=10)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        return jsonify(result), 202
    if not isinstance(data, dict) or str(data.get("id")) != result["orden_proveedor"]:
        return jsonify(result), 202
    return _procesar_resultado_mercado_pago(orden_id, data)


@app.route("/api/pagos/mercadopago/webhook", methods=["POST"])
@csrf.exempt
@limiter.limit("60 per minute")
def api_mercado_pago_webhook():
    if not MERCADO_PAGO_WEBHOOK_SECRET or not MERCADO_PAGO_ACCESS_TOKEN:
        return jsonify({"ok": False}), 503
    payment_id = request.args.get("data.id", "")
    request_id = request.headers.get("x-request-id", "")
    signature = dict(part.strip().split("=", 1) for part in request.headers.get("x-signature", "").split(",") if "=" in part)
    timestamp, supplied = signature.get("ts", ""), signature.get("v1", "")
    if not ORDER_ID.fullmatch(payment_id) or not request_id or not timestamp.isdigit() or not supplied:
        return jsonify({"ok": False}), 401
    manifest = f"id:{payment_id};request-id:{request_id};ts:{timestamp};"
    expected = hmac.new(MERCADO_PAGO_WEBHOOK_SECRET.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        return jsonify({"ok": False}), 401
    try:
        response = _external_request("GET", f"https://api.mercadopago.com/v1/orders/{payment_id}",
            headers={"Authorization": f"Bearer {MERCADO_PAGO_ACCESS_TOKEN}"}, timeout=10)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        return jsonify({"ok": False}), 502
    if not isinstance(data, dict) or str(data.get("id")) != payment_id:
        return jsonify({"ok": False}), 502
    reference = data.get("external_reference")
    if not isinstance(reference, str) or not payment_ledger.get(reference):
        return jsonify({"ok": True})
    result, status_code = _procesar_resultado_mercado_pago(reference, data)
    return jsonify({"ok": status_code < 500}), 200 if status_code < 500 else 502


# ---------------------------------------------------------------------------
# Rutas - Autenticación (Supabase Auth: correo + contraseña)
# ---------------------------------------------------------------------------
@app.route("/api/auth/registro", methods=["POST"])
@csrf.exempt
@_limite_correos_ip
@_limite_correos_cuenta
def api_auth_registro():
    if not _supabase_configurado():
        return jsonify({"ok": False, "error": "Supabase no está configurado en el servidor"}), 503

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or not isinstance(body.get("email"), str) or not isinstance(body.get("password"), str):
        return jsonify({"ok": False, "error": "Ingresa un correo y una contraseña válidos"}), 400
    email = body["email"].strip().lower()
    password = body["password"]

    if not validar_email(email)[0]:
        return jsonify({"ok": False, "error": "Ingresa un correo válido"}), 400
    if _acceso_bloqueado({"email": email}):
        return _respuesta_acceso_bloqueado()
    contrasena_valida, mensaje_contrasena = validar_contrasena(password)
    if not contrasena_valida:
        return jsonify({"ok": False, "error": mensaje_contrasena}), 400

    try:
        datos = auth_registrar(email, password, _url_confirmacion_correo())
    except AuthEmailError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except requests.RequestException:
        return jsonify({"ok": False, "error": "No se pudo contactar el servicio de autenticación"}), 502

    requiere_confirmacion = not datos.get("access_token")
    return jsonify({
        "ok": True,
        "requiere_confirmacion": requiere_confirmacion,
        "usuario": datos.get("user"),
        "access_token": datos.get("access_token"),
        "refresh_token": datos.get("refresh_token"),
    })


@app.route("/api/auth/reenviar-confirmacion", methods=["POST"])
@csrf.exempt
@limiter.limit("1 per minute")
@_limite_correos_ip
@_limite_correos_cuenta
def api_auth_reenviar_confirmacion():
    if not _supabase_configurado():
        return jsonify({"ok": False, "error": "El servicio de autenticación no está disponible"}), 503
    body = request.get_json(silent=True)
    email = body.get("email") if isinstance(body, dict) else None
    if not isinstance(email, str) or not validar_email(email)[0]:
        return jsonify({"ok": False, "error": "Ingresa un correo válido"}), 400
    email = email.strip().lower()
    if _acceso_bloqueado({"email": email}):
        return _respuesta_acceso_bloqueado()
    try:
        auth_reenviar_confirmacion(email, _url_confirmacion_correo())
    except AuthEmailError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except requests.RequestException:
        return jsonify({"ok": False, "error": "No se pudo contactar el servicio de autenticación"}), 502
    return jsonify({"ok": True, "mensaje": "Si el correo tiene una cuenta pendiente de confirmación, recibirás un nuevo enlace. Si ya la confirmaste, inicia sesión."})


@app.route("/api/auth/recuperar-contrasena", methods=["POST"])
@csrf.exempt
@limiter.limit("1 per minute")
@_limite_correos_ip
@_limite_correos_cuenta
def api_auth_recuperar_contrasena():
    if not _supabase_configurado():
        return jsonify({"ok": False, "error": "El servicio de autenticación no está disponible"}), 503
    body = request.get_json(silent=True)
    email = body.get("email") if isinstance(body, dict) else None
    if not isinstance(email, str) or not validar_email(email)[0]:
        return jsonify({"ok": False, "error": "Ingresa un correo válido"}), 400
    email = email.strip().lower()
    mensaje = "Si el correo tiene una cuenta habilitada, recibirás un enlace para crear una nueva contraseña. Revisa también Spam."
    if not _acceso_bloqueado({"email": email}):
        try:
            auth_recuperar_contrasena(email, _url_confirmacion_correo())
        except AuthEmailError as exc:
            return jsonify({"ok": False, "error": str(exc)}), exc.status
        except requests.RequestException:
            return jsonify({"ok": False, "error": "No se pudo contactar el servicio de autenticación"}), 502
    return jsonify({"ok": True, "mensaje": mensaje})


@app.route("/api/auth/nueva-contrasena", methods=["POST"])
@csrf.exempt
@limiter.limit("5 per minute")
@sesion_requerida
def api_auth_nueva_contrasena():
    body = request.get_json(silent=True)
    password = body.get("password") if isinstance(body, dict) else None
    if not isinstance(password, str):
        return jsonify({"ok": False, "error": "Ingresa una contraseña válida"}), 400
    valida, mensaje = validar_contrasena(password)
    if not valida:
        return jsonify({"ok": False, "error": mensaje}), 400
    token = request.headers["Authorization"].removeprefix("Bearer ").strip()
    try:
        usuario = auth_actualizar_contrasena(token, password)
        if usuario["id"] != g.usuario["id"]:
            raise requests.RequestException("La cuenta recibida no coincide con la sesión")
    except AuthSessionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except requests.RequestException:
        return jsonify({"ok": False, "error": "No se pudo actualizar la contraseña. Intenta nuevamente."}), 502
    return jsonify({"ok": True, "usuario": {"id": usuario["id"], "email": usuario.get("email")}})


@app.route("/api/auth/login", methods=["POST"])
@csrf.exempt
@limiter.limit("5 per 15 minutes")  # 🔒 Prevenir fuerza bruta en login
@limiter.limit("5 per 15 minutes", key_func=_clave_correo_auth)
def api_auth_login():
    if not _supabase_configurado():
        return jsonify({"ok": False, "error": "Supabase no está configurado en el servidor"}), 503

    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("email"), str) or not isinstance(body.get("password"), str):
        return jsonify({"ok": False, "error": "Ingresa correo y contraseña"}), 400
    email = body["email"].strip().lower()
    password = body["password"]
    if not validar_email(email)[0] or not password or len(password) > 1024:
        return jsonify({"ok": False, "error": "Ingresa correo y contraseña"}), 400
    if _acceso_bloqueado({"email": email}):
        return _respuesta_acceso_bloqueado()

    try:
        datos = auth_iniciar_sesion(email, password)
    except AuthSessionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 401
    except requests.RequestException:
        return jsonify({"ok": False, "error": "No se pudo contactar el servicio de autenticación"}), 502

    # Ya comprobé el correo antes de autenticar. Los bloqueos de identidad se
    # registran también con ese correo, así que repetir una segunda consulta
    # remota con el mismo identificador no aporta seguridad y sí duplica la
    # latencia del login bajo carga.
    return jsonify({
        "ok": True,
        "usuario": datos.get("user"),
        "es_admin": _es_admin(datos.get("user")),
        "access_token": datos.get("access_token"),
        "refresh_token": datos.get("refresh_token"),
    })


@app.route("/api/auth/logout", methods=["POST"])
@csrf.exempt
def api_auth_logout():
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer ") and _supabase_configurado():
        token = auth_header.removeprefix("Bearer ").strip()
        try:
            auth_cerrar_sesion(token)
        except requests.RequestException:
            pass
    return jsonify({"ok": True})


@app.route("/api/auth/eliminar", methods=["POST"])
@csrf.exempt
@limiter.limit("3 per hour")
@sesion_requerida
def api_auth_eliminar():
    if not SUPABASE_ADMIN_KEY:
        return jsonify({
            "ok": False,
            "error": "La eliminación de cuentas no está configurada en el servidor",
        }), 503

    body = request.get_json(silent=True) or {}
    password = body.get("password") if isinstance(body, dict) else None
    email = (g.usuario.get("email") or "").strip().lower()
    if not isinstance(password, str) or not password or not email:
        return jsonify({"ok": False, "error": "Confirma tu contraseña para continuar"}), 400

    try:
        sesion_confirmada = auth_iniciar_sesion(email, password)
    except ValueError:
        return jsonify({"ok": False, "error": "La contraseña no es correcta"}), 401
    except requests.RequestException:
        return jsonify({"ok": False, "error": "No se pudo verificar tu contraseña"}), 502

    usuario_confirmado = sesion_confirmada.get("user") or {}
    usuario_id = g.usuario.get("id")
    if not usuario_id or usuario_confirmado.get("id") != usuario_id:
        return jsonify({"ok": False, "error": "No se pudo verificar la cuenta actual"}), 401

    try:
        respuesta = _external_request("DELETE",
            f"{SUPABASE_URL.rstrip('/')}/auth/v1/admin/users/{usuario_id}",
            headers={
                "apikey": SUPABASE_ADMIN_KEY,
                "Authorization": f"Bearer {SUPABASE_ADMIN_KEY}",
                "Content-Type": "application/json",
            },
            timeout=AUTH_TIMEOUT,
        )
    except requests.RequestException:
        return jsonify({"ok": False, "error": "No se pudo completar la eliminación de la cuenta"}), 502

    if respuesta.status_code not in (200, 204):
        app.logger.warning("Supabase rechazó la eliminación de una cuenta (HTTP %s)", respuesta.status_code)
        return jsonify({"ok": False, "error": "No se pudo eliminar la cuenta. Inténtalo nuevamente"}), 502

    _MEMORIA_RECETAS[:] = [r for r in _MEMORIA_RECETAS if r.get("usuario_id") != usuario_id]
    return jsonify({"ok": True})


@app.route("/api/auth/sesion", methods=["GET"])
@sesion_opcional
def api_auth_sesion():
    if g.usuario:
        return jsonify({"ok": True, "autenticado": True, "usuario": g.usuario, "es_admin": _es_admin(g.usuario)})
    return jsonify({"ok": True, "autenticado": False, "usuario": None})


@app.route("/api/buscar", methods=["GET", "POST"])
@csrf.exempt
@sesion_opcional  # buscar es libre; el login solo se recomienda en el frontend
def api_buscar():
    """
    Busca `producto` en todas las farmacias activas (ver
    scrapers/registry.py — hoy Inkafarma y Mifarma; agregar una más no
    requiere tocar esta ruta). Si ninguna farmacia devuelve resultados,
    se buscan coincidencias en el catálogo de demostración, marcado
    como "fuente": "demo". Si tampoco coinciden, devuelve una lista vacía.
    """
    if request.method == "POST":
        payload = request.get_json(silent=True) or {}
    else:
        payload = request.args

    if not hasattr(payload, "get"):
        return jsonify({"ok": False, "error": "La solicitud no es válida"}), 400
    termino = payload.get("producto") or payload.get("termino") or ""
    if not isinstance(termino, str):
        return jsonify({"ok": False, "error": "Ingresa un término de búsqueda válido"}), 400
    valido, mensaje, termino = sanitizar_termino_busqueda(termino)
    if not valido:
        return jsonify({"ok": False, "error": mensaje}), 400
    departamento = payload.get("departamento") or ""
    provincia = payload.get("provincia") or ""
    distrito = payload.get("distrito") or ""
    farmacia = payload.get("farmacia") or ""
    if any(not isinstance(valor, str) or len(valor) > 100 for valor in (departamento, provincia, distrito, farmacia)):
        return jsonify({"ok": False, "error": "Los filtros no son válidos"}), 400
    if ((departamento and departamento != "Lima") or (provincia and provincia != "Lima")
            or (distrito and distrito not in ZONA_DELIVERY)):
        return jsonify({"ok": False, "error": "Selecciona una ubicación de nuestra zona de reparto"}), 400

    clave_resp = (termino, departamento, provincia, distrito, farmacia)
    if ENABLE_SEARCH_CACHE:
        with _BUSCAR_RESP_LOCK:
            entrada_resp = _BUSCAR_RESP_CACHE.get(clave_resp)
            if entrada_resp and entrada_resp[0] > time.monotonic():
                return jsonify(entrada_resp[1])

    resultados = _buscar_en_farmacias_optimizado(termino, farmacia or None)
    for r in resultados:
        r.setdefault("id", str(uuid.uuid4()))

    fuente = "farmacias" if resultados else "demo"
    if not resultados:
        resultados = _generar_datos_demo(
            termino, departamento, provincia, distrito, farmacia
        )

    resultados_ordenados, ahorro_maximo = _calcular_ahorro_y_ordenar(resultados)
    for indice, producto in enumerate(resultados_ordenados):
        producto["comprable"] = False
        if fuente == "farmacias":
            try:
                resultados_ordenados[indice] = _firmar_precio_producto(producto)
            except (KeyError, TypeError, ValueError, InvalidOperation):
                producto.pop("cotizacion", None)

    cuerpo = {
        "ok": True,
        "fuente": fuente,
        "farmacias_consultadas": nombres_farmacias_activas(),
        "total": len(resultados_ordenados),
        "ahorro_maximo": ahorro_maximo,
        "resultados": resultados_ordenados,
        "consultado_en": datetime.now(timezone.utc).isoformat(),
    }
    if ENABLE_SEARCH_CACHE and fuente == "farmacias":
        with _BUSCAR_RESP_LOCK:
            if len(_BUSCAR_RESP_CACHE) >= SEARCH_CACHE_MAX_ENTRIES:
                _BUSCAR_RESP_CACHE.clear()
            _BUSCAR_RESP_CACHE[clave_resp] = (time.monotonic() + SEARCH_CACHE_SECONDS, cuerpo)

    return jsonify(cuerpo)


@app.route("/api/receta/guardar", methods=["POST"])
@csrf.exempt
@sesion_requerida
def api_receta_guardar():
    """
    Guarda un medicamento en "Mi Receta". Ahora requiere sesión iniciada
    (ver sesion_requerida) — ya no se acepta el id anónimo de invitado.
    Sin Supabase, va a memoria local.
    """
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "La receta no es válida"}), 400

    requeridos = ["medicamento", "farmacia", "precio_unitario"]
    faltantes = [campo for campo in requeridos if campo not in body]
    if faltantes:
        return jsonify({
            "ok": False,
            "error": f"Faltan campos requeridos: {', '.join(faltantes)}"
        }), 400

    for campo in ("medicamento", "farmacia", "dci", "distrito", "presentacion"):
        valor = body.get(campo, "")
        if (not isinstance(valor, str) or len(valor) > 250
                or any(ord(c) < 32 for c in valor)
                or (campo in ("medicamento", "farmacia") and not valor.strip())):
            return jsonify({"ok": False, "error": "Los datos de la receta no son válidos"}), 400
    if body.get("tipo", "GENERICO") not in ("GENERICO", "MARCA"):
        return jsonify({"ok": False, "error": "El tipo de medicamento no es válido"}), 400
    try:
        for campo in ("precio_unitario", "precio_empaque"):
            valor = body.get(campo)
            if campo == "precio_empaque" and valor is None:
                continue
            precio = Decimal(str(valor))
            if isinstance(valor, bool) or not precio.is_finite() or not 0 < precio <= 7000:
                raise ValueError
            body[campo] = float(precio.quantize(Decimal("0.01")))
    except (ValueError, TypeError, InvalidOperation):
        return jsonify({"ok": False, "error": "El precio de la receta no es válido"}), 400

    usuario_id = g.usuario["id"]

    registro = {
        "id": str(uuid.uuid4()),
        "usuario_id": usuario_id,
        "medicamento": body["medicamento"],
        "dci": body.get("dci", ""),
        "farmacia": body["farmacia"],
        "distrito": body.get("distrito", ""),
        "presentacion": body.get("presentacion", ""),
        "precio_unitario": body["precio_unitario"],
        "precio_empaque": body.get("precio_empaque"),
        "tipo": body.get("tipo", "GENERICO"),
        "creado_en": datetime.now(timezone.utc).isoformat(),
    }

    token = request.headers["Authorization"].removeprefix("Bearer ").strip() if _supabase_configurado() else None
    try:
        fuente, data = receta_dao.guardar(registro, token)
        with _HISTORIAL_LOCK:
            _HISTORIAL_CACHE.pop(usuario_id, None)
    except RecetaDAOError:
        app.logger.warning("No se pudo guardar la receta con la sesión del usuario")
        return jsonify({"ok": False, "error": "No se pudo guardar la receta. Intenta nuevamente."}), 502
    return jsonify({"ok": True, "fuente": fuente, "data": data})


def _listar_recetas_cacheado(usuario_id, token):
    if not _produccion:
        return receta_dao.listar_por_usuario(usuario_id, token)
    ahora = time.monotonic()
    lider = False
    with _HISTORIAL_LOCK:
        entrada = _HISTORIAL_CACHE.get(usuario_id)
        if entrada and entrada[0] > ahora:
            return entrada[1]
        espera = _HISTORIAL_INFLIGHT.get(usuario_id)
        if espera is None:
            espera = Event()
            _HISTORIAL_INFLIGHT[usuario_id] = espera
            lider = True
    if not lider:
        espera.wait(AUTH_TIMEOUT)
        with _HISTORIAL_LOCK:
            entrada = _HISTORIAL_CACHE.get(usuario_id)
            if entrada and entrada[0] > time.monotonic():
                return entrada[1]
        return receta_dao.listar_por_usuario(usuario_id, token)
    try:
        resultado = receta_dao.listar_por_usuario(usuario_id, token)
        with _HISTORIAL_LOCK:
            if len(_HISTORIAL_CACHE) >= 256:
                _HISTORIAL_CACHE.clear()
            _HISTORIAL_CACHE[usuario_id] = (time.monotonic() + _READ_CACHE_SECONDS, resultado)
        return resultado
    finally:
        with _HISTORIAL_LOCK:
            _HISTORIAL_INFLIGHT.pop(usuario_id, None)
            espera.set()


@app.route("/api/receta/historial", methods=["GET"])
@sesion_requerida
def api_receta_historial():
    """Historial de "Mi Receta": ahora requiere sesión iniciada."""
    usuario_id = g.usuario["id"]

    token = request.headers["Authorization"].removeprefix("Bearer ").strip() if _supabase_configurado() else None
    try:
        fuente, data = _listar_recetas_cacheado(usuario_id, token)
    except RecetaDAOError:
        app.logger.warning("No se pudo consultar el historial con la sesión del usuario")
        return jsonify({"ok": False, "error": "No se pudo consultar el historial. Intenta nuevamente."}), 502
    return jsonify({"ok": True, "fuente": fuente, "data": data})

# ---------------------------------------------------------------------------
# Manejo de errores
# ---------------------------------------------------------------------------
@app.errorhandler(404)
def not_found(_error):
    return jsonify({"ok": False, "error": "Recurso no encontrado"}), 404


@app.errorhandler(500)
def server_error(_error):
    return jsonify({"ok": False, "error": "Error interno del servidor"}), 500

@app.after_request
def add_security_headers(response):
    """Agrega headers de seguridad HTTPS/HSTS"""
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
    if request.path.startswith("/static/") and response.status_code == 200:
        if request.path.startswith("/static/vendor/"):
            response.headers["Cache-Control"] = "public, max-age=2592000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=604800"
    return response
    
# ---------------------------------------------------------------------------
# Punto de entrada
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    from local_https import run_local_server
    run_local_server(app)
