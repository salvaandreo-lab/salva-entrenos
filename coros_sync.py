import os
import json
import gzip
import hmac
import base64
import hashlib
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime
from typing import List, Dict, Any, Tuple, Optional, Callable

import database
from garmin_sync import segundos_a_formato, calcular_ritmo

COROS_TOKENS_DIR = os.path.join(os.path.dirname(__file__), ".coros_tokens")
COROS_TOKENS_FILE = os.path.join(COROS_TOKENS_DIR, "coros_tokens.json")

def _leer_secreto_app(nombre: str) -> str:
    """Lee un secreto desde st.secrets, .streamlit/secrets.toml o variable de entorno."""
    try:
        import streamlit as st
        if hasattr(st, "secrets") and nombre in st.secrets:
            val = str(st.secrets[nombre]).strip()
            if val:
                return val
    except Exception:
        pass

    secrets_path = os.path.join(os.path.dirname(__file__), ".streamlit", "secrets.toml")
    if os.path.isfile(secrets_path):
        try:
            with open(secrets_path, "r", encoding="utf-8") as f:
                for line in f:
                    ls = line.strip()
                    if ls.startswith(nombre) and "=" in ls:
                        k, v = ls.split("=", 1)
                        if k.strip() == nombre:
                            val = v.strip().strip('"').strip("'")
                            if val:
                                return val
        except Exception:
            pass

    return os.getenv(nombre, "").strip()

def _cifrar_pwd_hash(pwd_hash: str, clave_secreta: str) -> Optional[str]:
    """Cifra e integra HMAC para pwd_hash usando únicamente una clave en Secrets/Entorno (nunca en repo público)."""
    if not pwd_hash or not clave_secreta:
        return None
    iv = os.urandom(16)
    enc_key = hashlib.sha256(clave_secreta.encode("utf-8") + b"|enc|" + iv).digest()
    mac_key = hashlib.sha256(clave_secreta.encode("utf-8") + b"|mac|" + iv).digest()
    pt = pwd_hash.encode("utf-8")
    stream = bytearray()
    ctr = 0
    while len(stream) < len(pt):
        stream.extend(hashlib.sha256(enc_key + ctr.to_bytes(4, "big")).digest())
        ctr += 1
    ct = bytes(a ^ b for a, b in zip(pt, stream[:len(pt)]))
    tag = hmac.new(mac_key, iv + ct, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(iv + tag + ct).decode("ascii")

def _descifrar_pwd_hash(token_enc: str, clave_secreta: str) -> Optional[str]:
    """Descifra pwd_hash verificado con HMAC."""
    if not token_enc or not clave_secreta:
        return None
    try:
        raw = base64.urlsafe_b64decode(token_enc.encode("ascii"))
        if len(raw) < 49:
            return None
        iv, tag, ct = raw[:16], raw[16:48], raw[48:]
        mac_key = hashlib.sha256(clave_secreta.encode("utf-8") + b"|mac|" + iv).digest()
        if not hmac.compare_digest(tag, hmac.new(mac_key, iv + ct, hashlib.sha256).digest()):
            return None
        enc_key = hashlib.sha256(clave_secreta.encode("utf-8") + b"|enc|" + iv).digest()
        stream = bytearray()
        ctr = 0
        while len(stream) < len(ct):
            stream.extend(hashlib.sha256(enc_key + ctr.to_bytes(4, "big")).digest())
            ctr += 1
        pt = bytes(a ^ b for a, b in zip(ct, stream[:len(ct)]))
        return pt.decode("utf-8")
    except Exception:
        return None

def _es_error_token_coros(exc_o_msg: Any) -> bool:
    txt = str(exc_o_msg or "").lower()
    return ("result=1019" in txt) or ("access token is invalid" in txt) or ("token" in txt and ("invalid" in txt or "expir" in txt or "caduc" in txt))

def _decodificar_respuesta_json(resp) -> Dict[str, Any]:
    """Lee una respuesta HTTP de COROS descomprimiendo gzip si el servidor lo envía."""
    raw = resp.read()
    if raw[:2] == b"\x1f\x8b" or "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))

REGIONS = {
    "eu": {
        "name": "Europa (trainingeu.coros.com)",
        "api_base": "https://teameuapi.coros.com"
    },
    "global": {
        "name": "Global / América (training.coros.com)",
        "api_base": "https://teamapi.coros.com"
    }
}

def _marca_tiempo_sesion(d: Optional[Dict[str, Any]]) -> str:
    if not isinstance(d, dict):
        return ""
    return str(d.get("saved_at") or d.get("last_sync") or "")

def obtener_tokens_guardados(usuario_id: Optional[int] = None, *args, **kwargs) -> Optional[Dict[str, Any]]:
    """Devuelve los datos de sesión de COROS para el atleta correspondiente, priorizando la versión más reciente entre SQLite y disco."""
    uid = usuario_id if usuario_id is not None else kwargs.get("usuario_id")
    if uid is None and len(args) > 0 and isinstance(args[0], int):
        uid = args[0]
    target_uid = uid if uid is not None else 1

    os.makedirs(COROS_TOKENS_DIR, exist_ok=True)
    f_user = os.path.join(COROS_TOKENS_DIR, f"coros_tokens_u{target_uid}.json")

    disk_tokens = None
    if os.path.isfile(f_user):
        try:
            with open(f_user, "r", encoding="utf-8") as f:
                d = json.load(f)
                if d.get("accessToken"):
                    disk_tokens = d
        except Exception:
            pass

    db_tokens = None
    try:
        cand = database.obtener_sesion_plataforma(target_uid, "coros")
        if cand and cand.get("accessToken"):
            db_tokens = cand
    except Exception:
        pass

    if db_tokens and (
        not disk_tokens
        or _marca_tiempo_sesion(db_tokens) >= _marca_tiempo_sesion(disk_tokens)
    ):
        if db_tokens != disk_tokens:
            try:
                with open(f_user, "w", encoding="utf-8") as f:
                    json.dump(db_tokens, f, indent=2)
            except Exception:
                pass
        return db_tokens

    if disk_tokens:
        return disk_tokens

    # 3. Comprobar si coros_tokens.json es de este usuario o es usuario 1
    if os.path.isfile(COROS_TOKENS_FILE):
        try:
            with open(COROS_TOKENS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
                if d.get("usuario_id") == target_uid or (target_uid == 1 and d.get("accessToken")):
                    return d
        except Exception:
            pass

    return None

def guardar_tokens_coros(data: Dict[str, Any], usuario_id: Optional[int] = None):
    """Guarda los tokens de sesión de COROS en disco y en SQLite de forma estrictamente aislada por atleta."""
    os.makedirs(COROS_TOKENS_DIR, exist_ok=True)
    uid = usuario_id if usuario_id is not None else 1
    data["usuario_id"] = uid

    f_user = os.path.join(COROS_TOKENS_DIR, f"coros_tokens_u{uid}.json")
    with open(f_user, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

    if uid == 1:
        with open(COROS_TOKENS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    # Persistir en la base de datos sporttracks.db para sobrevivir a reinicios de contenedor en Streamlit Cloud
    try:
        database.guardar_sesion_plataforma(uid, "coros", data)
    except Exception as e:
        print(f"Aviso al guardar sesión COROS en SQLite: {e}")

def _ruta_creds_coros(usuario_id: int) -> str:
    os.makedirs(COROS_TOKENS_DIR, exist_ok=True)
    return os.path.join(COROS_TOKENS_DIR, f"coros_creds_u{usuario_id}.json")

def _guardar_credenciales_renovacion_coros(usuario_id: int, account: str, pwd_hash: str, region_key: str) -> Optional[str]:
    """
    Guarda credenciales de auto-renovación SOLO en disco local gitignored (.coros_tokens/)
    y devuelve versión cifrada únicamente si existe SPORTTRACKS_SECRET_KEY en Secrets/Entorno.
    """
    if not account or not pwd_hash:
        return None
    try:
        with open(_ruta_creds_coros(usuario_id), "w", encoding="utf-8") as f:
            json.dump({"account": account, "pwd_hash": pwd_hash, "region": region_key}, f, indent=2)
    except Exception:
        pass

    clave_sec = _leer_secreto_app("SPORTTRACKS_SECRET_KEY") or _leer_secreto_app("COROS_CREDS_KEY")
    if clave_sec:
        return _cifrar_pwd_hash(pwd_hash, clave_sec)
    return None

def _obtener_credenciales_renovacion_coros(usuario_id: Optional[int] = None) -> Optional[Dict[str, str]]:
    """
    Busca credenciales de auto-renovación para COROS en:
    1) Secrets / variables de entorno (COROS_EMAIL_U{id} + COROS_PASS_U{id} o COROS_PWD_HASH_U{id} o COROS_ACCOUNTS_JSON)
    2) Archivo local gitignored (.coros_tokens/coros_creds_u{id}.json)
    3) pwd_enc cifrado en SQLite si existe SPORTTRACKS_SECRET_KEY
    """
    uid = usuario_id if usuario_id is not None else 1

    # 1. Secrets / variables de entorno por atleta
    acc_sec = _leer_secreto_app(f"COROS_EMAIL_U{uid}")
    pwd_sec = _leer_secreto_app(f"COROS_PASS_U{uid}")
    hash_sec = _leer_secreto_app(f"COROS_PWD_HASH_U{uid}")
    reg_sec = _leer_secreto_app(f"COROS_REGION_U{uid}") or "eu"
    if acc_sec and (pwd_sec or hash_sec):
        return {
            "account": acc_sec,
            "pwd_hash": hash_sec or hashlib.md5(pwd_sec.encode("utf-8")).hexdigest(),
            "region": reg_sec
        }

    raw_accounts = _leer_secreto_app("COROS_ACCOUNTS_JSON")
    if raw_accounts:
        try:
            cuentas = json.loads(raw_accounts)
            u_obj = cuentas.get(str(uid))
            if not u_obj:
                u_info = database.obtener_usuario_por_id(uid)
                if u_info and u_info.get("alias"):
                    u_obj = cuentas.get(str(u_info["alias"]).lower())
            if isinstance(u_obj, dict) and u_obj.get("account") and (u_obj.get("password") or u_obj.get("pwd_hash")):
                ph = u_obj.get("pwd_hash") or hashlib.md5(str(u_obj["password"]).encode("utf-8")).hexdigest()
                return {"account": u_obj["account"], "pwd_hash": ph, "region": u_obj.get("region") or "eu"}
        except Exception:
            pass

    # 2. Archivo local gitignored
    f_creds = _ruta_creds_coros(uid)
    if os.path.isfile(f_creds):
        try:
            with open(f_creds, "r", encoding="utf-8") as f:
                c = json.load(f)
            if c.get("account") and c.get("pwd_hash"):
                return {"account": c["account"], "pwd_hash": c["pwd_hash"], "region": c.get("region") or "eu"}
        except Exception:
            pass

    # 3. pwd_enc cifrado dentro de la sesión guardada si existe clave secreta
    clave_sec = _leer_secreto_app("SPORTTRACKS_SECRET_KEY") or _leer_secreto_app("COROS_CREDS_KEY")
    if clave_sec:
        toks = obtener_tokens_guardados(usuario_id=uid)
        if toks and toks.get("account") and toks.get("pwd_enc"):
            ph = _descifrar_pwd_hash(toks["pwd_enc"], clave_sec)
            if ph:
                return {"account": toks["account"], "pwd_hash": ph, "region": toks.get("region") or "eu"}

    return None

def tiene_autorenovacion_coros(usuario_id: Optional[int] = None) -> bool:
    """Indica si este atleta tiene habilitada la renovación automática silenciosa de COROS."""
    return _obtener_credenciales_renovacion_coros(usuario_id=usuario_id) is not None

def cerrar_sesion_coros(usuario_id: Optional[int] = None):
    """Elimina la sesión guardada de COROS en disco y en SQLite para el atleta correspondiente."""
    uid = usuario_id if usuario_id is not None else 1
    for path_del in (
        os.path.join(COROS_TOKENS_DIR, f"coros_tokens_u{uid}.json"),
        os.path.join(COROS_TOKENS_DIR, f"coros_creds_u{uid}.json"),
    ):
        if os.path.isfile(path_del):
            try:
                os.remove(path_del)
            except Exception:
                pass

    try:
        database.eliminar_sesion_plataforma(uid, "coros")
    except Exception:
        pass

    if uid == 1 and os.path.isfile(COROS_TOKENS_FILE):
        try:
            os.remove(COROS_TOKENS_FILE)
        except Exception:
            pass

def _autenticar_con_hash_coros(
    account: str,
    pwd_hash: str,
    region_key: str = "eu",
    usuario_id: Optional[int] = None,
    recordar_renovacion: bool = True,
    _fallback_global: bool = True
) -> Tuple[bool, str, Dict[str, Any]]:
    """Autentica contra COROS Training Hub usando el hash MD5 de la contraseña y persiste el token."""
    account = (account or "").strip()
    if not account or not pwd_hash:
        return False, "Debes introducir email y contraseña.", {}

    target_uid = usuario_id if usuario_id is not None else 1
    reg_info = REGIONS.get(region_key, REGIONS["eu"])
    api_base = reg_info["api_base"]
    login_url = f"{api_base}/account/login"

    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    payload = json.dumps({
        "account": account,
        "accountType": 2,
        "pwd": pwd_hash
    }).encode("utf-8")

    try:
        req = urllib.request.Request(login_url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=12) as response:
            res_data = _decodificar_respuesta_json(response)

        if str(res_data.get("result")) in ("0000", "0") or ("data" in res_data and "accessToken" in res_data["data"]):
            token_data = res_data["data"]
            access_token = token_data.get("accessToken")
            user_id = token_data.get("userId")
            nick = token_data.get("nickname") or token_data.get("nickName") or account.split("@")[0]

            sesion_info = {
                "account": account,
                "accessToken": access_token,
                "userId": user_id,
                "nickname": nick,
                "region": region_key,
                "api_base": api_base,
                "usuario_id": target_uid,
                "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            }
            if recordar_renovacion:
                pwd_enc = _guardar_credenciales_renovacion_coros(target_uid, account, pwd_hash, region_key)
                if pwd_enc:
                    sesion_info["pwd_enc"] = pwd_enc
            guardar_tokens_coros(sesion_info, usuario_id=target_uid)
            return True, f"¡Sesión iniciada con éxito! Usuario: {nick}", sesion_info
        else:
            msg = res_data.get("message") or "Credenciales incorrectas o región no coincidente."
            if region_key == "eu" and _fallback_global:
                return _autenticar_con_hash_coros(account, pwd_hash, region_key="global", usuario_id=target_uid, recordar_renovacion=recordar_renovacion, _fallback_global=False)
            return False, f"Error al conectar con COROS: {msg}", {}

    except urllib.error.HTTPError as e:
        err_msg = e.read().decode("utf-8", errors="ignore")
        return False, f"Error HTTP {e.code} al conectar con COROS: {err_msg}", {}
    except Exception as e:
        return False, f"Excepción de conexión con COROS: {str(e)}", {}

def renovar_sesion_coros_automatica(usuario_id: Optional[int] = None) -> Tuple[bool, str, Dict[str, Any]]:
    """Renueva silenciosamente el accessToken de COROS usando credenciales locales/Secrets sin intervención del usuario."""
    uid = usuario_id if usuario_id is not None else 1
    creds = _obtener_credenciales_renovacion_coros(usuario_id=uid)
    if not creds:
        return False, "No hay credenciales guardadas para auto-renovación de COROS.", {}
    return _autenticar_con_hash_coros(
        creds["account"],
        creds["pwd_hash"],
        region_key=creds.get("region") or "eu",
        usuario_id=uid,
        recordar_renovacion=True
    )

def iniciar_sesion_coros(account: str, password: str, region_key: str = "eu", usuario_id: Optional[int] = None, recordar_renovacion: bool = True) -> Tuple[bool, str, Dict[str, Any]]:
    """
    Inicia sesión en COROS Training Hub utilizando el endpoint de autenticación.
    Hashea la contraseña con MD5 como requiere la API de COROS.
    """
    account = (account or "").strip()
    if not account or not password:
        return False, "Debes introducir email y contraseña.", {}

    pwd_hash = hashlib.md5(password.encode("utf-8")).hexdigest()
    return _autenticar_con_hash_coros(
        account,
        pwd_hash,
        region_key=region_key,
        usuario_id=usuario_id,
        recordar_renovacion=recordar_renovacion
    )

def consultar_actividades_coros(
    api_base: str,
    access_token: str,
    size: int = 50,
    page: int = 1,
    start_day: Optional[str] = None,
    end_day: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Obtiene una página de actividades desde el Training Hub de COROS con rango de fechas."""
    query_url = f"{api_base}/activity/query"
    headers = {
        "accesstoken": access_token,
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0"
    }

    if not start_day:
        start_day = "20150101"
    if not end_day:
        end_day = datetime.now().strftime("%Y%m%d")

    params = urllib.parse.urlencode({
        "size": size,
        "pageNumber": page,
        "modeList": "",
        "startDay": start_day,
        "endDay": end_day
    })
    full_url = f"{query_url}?{params}"

    req = urllib.request.Request(full_url, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        res = _decodificar_respuesta_json(resp)

    res_code = str(res.get("result", "")).strip()
    if res_code and res_code != "0000":
        raise RuntimeError(f"Error API COROS (result={res_code}): {res.get('message') or 'Sesión expirada o inválida'}")

    if "data" in res and isinstance(res["data"], dict) and "dataList" in res["data"]:
        return res["data"]["dataList"] or []
    elif "data" in res and isinstance(res["data"], list):
        return res["data"] or []
    return []

def extraer_coros_act_id(act: Dict[str, Any]) -> str:
    """Extrae el identificador único de la actividad de COROS soportando labelId, sportDataId, activityId, id, etc."""
    for k in ("labelId", "sportDataId", "activityId", "id", "hId", "workoutId", "fileId"):
        val = act.get(k)
        if val is not None and str(val).strip() != "":
            return str(val).strip()

    st = act.get("startTime")
    if st is not None and str(st).strip() != "":
        return str(st).strip()

    date_val = act.get("date")
    if date_val is not None and str(date_val).strip() != "":
        dist = int(float(act.get("distance") or 0))
        dur = int(float(act.get("duration") or act.get("totalTime") or 0))
        return f"{date_val}_{dist}_{dur}"

    return ""

SPORT_TYPE_MAP = {
    100: "running",
    101: "running",
    102: "trail_running",
    103: "track_running",
    200: "cycling",
    201: "indoor_cycling",
    300: "swimming",
    301: "open_water_swimming",
    400: "walking"
}

def consultar_detalle_actividad_coros(
    api_base: str,
    access_token: str,
    activity_id: str,
    sport_type: int = 100,
    user_id: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """
    Obtiene el detalle y las vueltas (laps) de una actividad COROS específica.
    Implementa application/x-www-form-urlencoded (requerido por COROS Training Hub API)
    con fallbacks robustos a GET y JSON.
    """
    if not activity_id:
        return None

    detail_url = f"{api_base}/activity/detail/query"
    headers_base = {
        "accesstoken": access_token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    form_data = {
        "labelId": str(activity_id),
        "sportType": str(sport_type)
    }
    if user_id:
        form_data["userId"] = str(user_id)

    # 1. Intento POST application/x-www-form-urlencoded (método oficial COROS Training Hub)
    try:
        body_encoded = urllib.parse.urlencode(form_data).encode("utf-8")
        h_post = {**headers_base, "Content-Type": "application/x-www-form-urlencoded"}
        req = urllib.request.Request(detail_url, data=body_encoded, headers=h_post, method="POST")
        with urllib.request.urlopen(req, timeout=12) as resp:
            data = _decodificar_respuesta_json(resp)
            if data and data.get("data"):
                return data.get("data")
    except Exception:
        pass

    # 2. Intento GET /activity/detail?labelId=...&sportType=...
    try:
        q_params = urllib.parse.urlencode(form_data)
        get_url = f"{detail_url}?{q_params}"
        req_get = urllib.request.Request(get_url, headers=headers_base, method="GET")
        with urllib.request.urlopen(req_get, timeout=12) as resp:
            data = _decodificar_respuesta_json(resp)
            if data and data.get("data"):
                return data.get("data")
    except Exception:
        pass

    # 3. Intento POST JSON
    try:
        json_payload = json.dumps({
            "activityId": str(activity_id),
            "labelId": str(activity_id),
            "sportType": int(sport_type),
            **({"userId": str(user_id)} if user_id else {})
        }).encode("utf-8")
        h_json = {**headers_base, "Content-Type": "application/json"}
        req_json = urllib.request.Request(detail_url, data=json_payload, headers=h_json, method="POST")
        with urllib.request.urlopen(req_json, timeout=12) as resp:
            data = _decodificar_respuesta_json(resp)
            if data and data.get("data"):
                return data.get("data")
    except Exception:
        pass

    return None

def parsear_actividad_coros(
    act: Dict[str, Any],
    detail: Optional[Dict[str, Any]] = None,
    usuario_id: int = 1
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Convierte el formato JSON de COROS a la estructura estándar de SportTracks."""
    act_id = extraer_coros_act_id(act)
    if not act_id:
        dist_m = int(float(act.get("distance") or 0.0))
        dur_s = int(float(act.get("duration") or act.get("totalTime") or 0.0))
        st_val = act.get("startTime") or act.get("date") or "0"
        act_id = f"act_{st_val}_{dist_m}_{dur_s}"
    fit_hash = f"coros_u{usuario_id}_{act_id}"

    # Fecha
    start_time = act.get("startTime")
    if start_time and isinstance(start_time, (int, float)):
        fecha_dt = datetime.fromtimestamp(start_time / 1000.0 if start_time > 1e11 else start_time)
        fecha_str = fecha_dt.strftime("%Y-%m-%d %H:%M:%S")
    else:
        date_raw = str(act.get("date") or datetime.now().strftime("%Y%m%d"))
        try:
            fecha_str = f"{date_raw[:4]}-{date_raw[4:6]}-{date_raw[6:8]} 09:00:00"
        except Exception:
            fecha_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    titulo = act.get("name") or act.get("activityName") or "Carrera COROS"
    distancia_m = float(act.get("distance") or 0.0)
    tiempo_total_s = int(act.get("duration") or act.get("totalTime") or 0)
    distancia_km = round(distancia_m / 1000.0, 2)
    tiempo_formateado = segundos_a_formato(tiempo_total_s)
    ritmo_medio = calcular_ritmo(distancia_m, tiempo_total_s)

    fc_media = act.get("avgHeartRate") or act.get("avgHr")
    fc_max = act.get("maxHeartRate") or act.get("maxHr")
    cadencia_media = act.get("avgCadence") or act.get("avgStepCadence")
    calorias = act.get("calorie") or act.get("calories")

    # Mapeo de deporte para no contaminar atletismo con piscina o ciclismo
    sport_num = act.get("sportType")
    deporte = SPORT_TYPE_MAP.get(sport_num, "running")
    tit_low = titulo.lower()
    if any(k in tit_low for k in ["ciclismo", "bici", "bike"]):
        deporte = "cycling"
    elif any(k in tit_low for k in ["piscina", "natación", "natacion", "swim"]):
        deporte = "swimming"
    elif any(k in tit_low for k in ["caminata", "andar", "walk"]):
        deporte = "walking"

    datos_entreno = {
        "fecha": fecha_str,
        "titulo": titulo,
        "deporte": deporte,
        "distancia_km": distancia_km,
        "tiempo_total_s": tiempo_total_s,
        "tiempo_formateado": tiempo_formateado,
        "ritmo_medio_minkm": ritmo_medio,
        "fc_media": int(fc_media) if fc_media else None,
        "fc_max": int(fc_max) if fc_max else None,
        "cadencia_media": int(cadencia_media) if cadencia_media else None,
        "calorias": int(calorias) if calorias else None,
        "ubicacion": "COROS",
        "notas_entrenador": "",
        "fit_hash": fit_hash
    }

    # Procesar Laps/Vueltas reales de COROS
    laps_resultado = []
    lap_items_extraidos = []

    if detail:
        # Estructura oficial COROS Training Hub:
        # type == 2: vueltas manuales/estructuradas reales del entrenamiento
        # type == 10: parciales automáticos de 1 km; type == -1: resumen total único
        raw_lap_list = detail.get("lapList") or []
        grupo_manual = None
        grupo_km = None
        grupo_mayor = None
        grupo_resumen = None
        for group in raw_lap_list:
            if isinstance(group, dict):
                items = group.get("lapItemList")
                if items and isinstance(items, list):
                    gtype = group.get("type")
                    if gtype == 2:
                        grupo_manual = items
                    elif gtype == 10 and not grupo_km:
                        grupo_km = items
                    elif gtype == -1:
                        grupo_resumen = items
                    elif not grupo_mayor or len(items) > len(grupo_mayor):
                        grupo_mayor = items
                elif "distance" in group or "totalTime" in group or "duration" in group or "time" in group:
                    lap_items_extraidos.append(group)
            elif isinstance(group, list):
                lap_items_extraidos.extend(group)

        if not lap_items_extraidos:
            lap_items_extraidos = grupo_manual or grupo_mayor or grupo_km or grupo_resumen or []

        if not lap_items_extraidos:
            lap_items_extraidos = detail.get("laps") or detail.get("splits") or []

    if not lap_items_extraidos and "lapList" in act:
        act_laps = act.get("lapList")
        if isinstance(act_laps, list):
            for item in act_laps:
                if isinstance(item, dict) and "lapItemList" in item:
                    lap_items_extraidos.extend(item["lapItemList"])
                else:
                    lap_items_extraidos.append(item)

    if lap_items_extraidos:
        # Detectar escala real de distancia (en COROS lapItemList viene en cm: /100) y tiempo (en cs: /100)
        sum_raw_dist = sum(float(l.get("distance") or 0.0) for l in lap_items_extraidos)
        dist_scale = 100.0 if sum_raw_dist > 50000 else 1.0
        if distancia_m > 0 and sum_raw_dist > 0:
            ratio_d = sum_raw_dist / distancia_m
            if 500.0 <= ratio_d <= 2000.0:
                dist_scale = 1000.0
            elif 50.0 <= ratio_d <= 200.0:
                dist_scale = 100.0
            elif 0.5 <= ratio_d <= 2.0:
                dist_scale = 1.0

        sum_raw_time = sum(
            float(l.get("time") or l.get("duration") or l.get("totalTime") or 0.0)
            for l in lap_items_extraidos
        )
        time_scale = 100.0 if sum_raw_time > 20000 else 1.0
        if tiempo_total_s > 0 and sum_raw_time > 0:
            ratio_t = sum_raw_time / tiempo_total_s
            if 500.0 <= ratio_t <= 2000.0:
                time_scale = 1000.0
            elif 50.0 <= ratio_t <= 200.0:
                time_scale = 100.0
            elif 0.5 <= ratio_t <= 2.0:
                time_scale = 1.0

        for idx, lap in enumerate(lap_items_extraidos):
            raw_dist = float(lap.get("distance") or 0.0)
            lap_dist = round(raw_dist / dist_scale, 2)

            raw_time = float(lap.get("time") or lap.get("duration") or lap.get("totalTime") or 0.0)
            lap_time = round(raw_time / time_scale, 1)

            if lap_dist <= 0 and lap_time <= 0:
                continue

            ritmo_str = calcular_ritmo(lap_dist, lap_time)
            fc_med = lap.get("avgHr") or lap.get("avgHeartRate")
            fc_mx = lap.get("maxHr") or lap.get("maxHeartRate")
            cad = lap.get("avgCadence") or lap.get("cadence") or 0

            # Clasificación de tipo de intervalo
            tipo_int = "serie" if 150 <= lap_dist <= 3500 else "tramo"

            laps_resultado.append({
                "lap_numero": int(lap.get("lapIndex") or (idx + 1)),
                "distancia_m": lap_dist,
                "tiempo_s": lap_time,
                "tiempo_formateado": segundos_a_formato(int(lap_time)),
                "ritmo_minkm": ritmo_str,
                "fc_media": int(fc_med) if fc_med else None,
                "fc_max": int(fc_mx) if fc_mx else None,
                "cadencia": int(cad),
                "tipo_intervalo": tipo_int
            })

    if not laps_resultado:
        # Vuelta única por defecto solo si no se obtuvo ningún desglose
        laps_resultado.append({
            "lap_numero": 1,
            "distancia_m": distancia_m,
            "tiempo_s": tiempo_total_s,
            "tiempo_formateado": tiempo_formateado,
            "ritmo_minkm": ritmo_medio,
            "fc_media": datos_entreno["fc_media"],
            "fc_max": datos_entreno["fc_max"],
            "cadencia": datos_entreno["cadencia_media"] or 0,
            "tipo_intervalo": "serie" if 350 <= distancia_m <= 1100 else "tramo"
        })

    return datos_entreno, laps_resultado

def sincronizar_actividades_coros(
    progreso_callback: Optional[Callable[[int, int, str], None]] = None,
    max_actividades: int = 0,
    usuario_id: int = 1,
    historial_completo: Optional[bool] = None
) -> Dict[str, Any]:
    """
    Descarga e importa actividades desde COROS Training Hub para un atleta específico.
    - Primera vez: descarga todo el historial de forma paginada hacia atrás.
    - Sincronizaciones posteriores: descarga solo las actividades nuevas que no estén en la app.
    """
    tokens = obtener_tokens_guardados(usuario_id=usuario_id)
    if not tokens or not tokens.get("accessToken"):
        ok_init, _, tokens_init = renovar_sesion_coros_automatica(usuario_id=usuario_id)
        if ok_init and tokens_init.get("accessToken"):
            tokens = tokens_init
        else:
            return {"status": "error", "mensaje": "No hay ninguna sesión activa de COROS. Inicia sesión primero.", "nuevos": 0}

    api_base = tokens.get("api_base", REGIONS["eu"]["api_base"])
    token = tokens["accessToken"]

    conn = database.get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT fit_hash FROM entrenamientos WHERE usuario_id = ? AND fit_hash IS NOT NULL", (usuario_id,))
    hashes_existentes = set(r[0] for r in cursor.fetchall())
    conn.close()

    tiene_entrenos_previos = len(hashes_existentes) > 0

    # Si historial_completo no se especifica, se activa automáticamente si no tiene entrenos previos
    if historial_completo is None:
        es_modo_historial = not tiene_entrenos_previos
    else:
        es_modo_historial = historial_completo

    page = 1
    page_size = 50
    nuevos_guardados = 0
    ya_existentes = 0
    consecutivos_existentes = 0
    total_analizadas = 0
    reintento_auth = False

    end_day = datetime.now().strftime("%Y%m%d")
    start_day = "20150101"

    while True:
        try:
            lote = consultar_actividades_coros(
                api_base, token,
                size=page_size,
                page=page,
                start_day=start_day,
                end_day=end_day
            )
        except Exception as e:
            if not reintento_auth and _es_error_token_coros(e):
                ok_ren, _, new_tokens = renovar_sesion_coros_automatica(usuario_id=usuario_id)
                if ok_ren and new_tokens.get("accessToken"):
                    tokens = new_tokens
                    token = new_tokens["accessToken"]
                    api_base = new_tokens.get("api_base", api_base)
                    reintento_auth = True
                    continue
                if page == 1:
                    return {
                        "status": "error",
                        "mensaje": "COROS error: La sesión caducó (result=1019) y falta clave de auto-renovación en este entorno. Ve a 'Personal -> Sincronizar Coros -> Renovar sesión' (sin cerrar sesión) para reactivarla.",
                        "nuevos": 0,
                        "codigo": "1019"
                    }
            if page == 1:
                return {"status": "error", "mensaje": f"Error al consultar actividades en COROS: {e}", "nuevos": 0}
            break

        if not lote:
            break

        for act in lote:
            total_analizadas += 1
            act_id = extraer_coros_act_id(act)
            if not act_id:
                dist_m = int(float(act.get("distance") or 0.0))
                dur_s = int(float(act.get("duration") or act.get("totalTime") or 0.0))
                st_val = act.get("startTime") or act.get("date") or total_analizadas
                act_id = f"act_{st_val}_{dist_m}_{dur_s}"

            fit_hash = f"coros_u{usuario_id}_{act_id}"
            nombre_act = act.get("name") or act.get("activityName") or f"Actividad {act_id}"

            if progreso_callback:
                progreso_callback(total_analizadas, total_analizadas + 1, nombre_act)

            # Comprobar si ya existe en la base de datos (tanto formato con uX como sin uX)
            ya_esta = (fit_hash in hashes_existentes) or (act_id and f"coros_{act_id}" in hashes_existentes)
            if ya_esta:
                ya_existentes += 1
                consecutivos_existentes += 1

                # Comprobación de enriquecimiento: si ya existe pero solo tiene 1 vuelta dummy en la base de datos,
                # intentar consultar el detalle de laps para que las series se desglosen correctamente
                if consecutivos_existentes <= 20:
                    try:
                        conn_chk = database.get_connection()
                        c_chk = conn_chk.cursor()
                        c_chk.execute(
                            "SELECT id FROM entrenamientos WHERE (fit_hash = ? OR fit_hash = ?) AND usuario_id = ?",
                            (fit_hash, f"coros_{act_id}", usuario_id)
                        )
                        row_e = c_chk.fetchone()
                        if row_e:
                            entreno_id_existente = row_e[0]
                            c_chk.execute(
                                "SELECT COUNT(*) FROM series_laps WHERE entrenamiento_id = ?",
                                (entreno_id_existente,)
                            )
                            cnt_laps = c_chk.fetchone()[0]
                            if cnt_laps <= 1:
                                user_id_coros = tokens.get("userId") or act.get("userId")
                                detail = consultar_detalle_actividad_coros(
                                    api_base, token, act_id, act.get("sportType", 100), user_id=user_id_coros
                                )
                                if detail:
                                    _, nuevas_vueltas = parsear_actividad_coros(act, detail, usuario_id=usuario_id)
                                    if len(nuevas_vueltas) > 1:
                                        c_chk.execute("DELETE FROM series_laps WHERE entrenamiento_id = ?", (entreno_id_existente,))
                                        for nl in nuevas_vueltas:
                                            c_chk.execute("""
                                                INSERT INTO series_laps (
                                                    entrenamiento_id, lap_numero, distancia_m, tiempo_s,
                                                    tiempo_formateado, ritmo_minkm, fc_media, fc_max, cadencia, tipo_intervalo
                                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                            """, (
                                                entreno_id_existente, nl["lap_numero"], nl["distancia_m"], nl["tiempo_s"],
                                                nl["tiempo_formateado"], nl["ritmo_minkm"], nl["fc_media"], nl["fc_max"],
                                                nl["cadencia"], nl["tipo_intervalo"]
                                            ))
                                        conn_chk.commit()
                        conn_chk.close()
                    except Exception:
                        pass

                # En sincronización incremental normal, si encontramos 5 entrenamientos consecutivos ya guardados,
                # significa que ya hemos alcanzado el último entreno conocido.
                if not es_modo_historial and tiene_entrenos_previos and consecutivos_existentes >= 5:
                    break
                continue

            consecutivos_existentes = 0

            # Obtener detalle de laps si está disponible
            detail = None
            try:
                user_id_coros = tokens.get("userId") or act.get("userId")
                detail = consultar_detalle_actividad_coros(
                    api_base, token, act_id, act.get("sportType", 100), user_id=user_id_coros
                )
            except Exception:
                pass

            datos_entreno, laps = parsear_actividad_coros(act, detail, usuario_id=usuario_id)
            nuevo_id = database.guardar_entrenamiento(datos_entreno, laps, usuario_id=usuario_id)

            if nuevo_id:
                nuevos_guardados += 1
                hashes_existentes.add(fit_hash)

                # Calcular y guardar splits de 1 km
                try:
                    splits_km = database.calcular_splits_km(
                        datos_entreno.get("distancia_km", 0.0),
                        datos_entreno.get("tiempo_total_s", 0.0),
                        laps
                    )
                    if splits_km:
                        database.guardar_splits_km(nuevo_id, splits_km)
                except Exception:
                    pass

            if max_actividades > 0 and nuevos_guardados >= max_actividades:
                break

        # Condición de parada temprana en modo incremental
        if not es_modo_historial and tiene_entrenos_previos and consecutivos_existentes >= 5:
            break

        if len(lote) < page_size:
            # Fin del historial disponible en COROS
            break

        if max_actividades > 0 and nuevos_guardados >= max_actividades:
            break

        page += 1
        time.sleep(0.3)

    # Actualizar fecha de última sincronización solo si hubo novedades
    if nuevos_guardados > 0:
        tokens["last_sync"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        guardar_tokens_coros(tokens, usuario_id=usuario_id)
        try:
            database.persistir_base_datos(f"Sincronizados {nuevos_guardados} entrenos de COROS (atleta id {usuario_id}) [skip ci]")
        except Exception:
            pass

    # Auto-reprocesar laps de actividades recientes que solo tengan 1 vuelta
    # En sincronización incremental limitar a 5 recientes (últimos 30 días) para no ralentizar cada apertura/cron
    try:
        lim_reproc = 50 if es_modo_historial else 5
        reprocesar_laps_actividades_existentes(
            usuario_id=usuario_id,
            limite=lim_reproc,
            solo_recientes=(not es_modo_historial)
        )
    except Exception:
        pass

    modo_txt = "historial completo" if es_modo_historial else "sincronización incremental"
    return {
        "status": "ok",
        "mensaje": f"Sincronización COROS completada ({modo_txt}): {nuevos_guardados} nuevos entrenamientos importados ({ya_existentes} ya existían).",
        "nuevos": nuevos_guardados,
        "existentes": ya_existentes,
        "total": total_analizadas
    }

def reprocesar_laps_actividades_existentes(usuario_id: int = 1, limite: int = 30, solo_recientes: bool = False) -> Dict[str, Any]:
    """
    Recorre las actividades de un usuario que solo tienen 1 vuelta dummy y consulta
    a COROS para descargar el desglose real de laps y repeticiones de series.
    """
    tokens = obtener_tokens_guardados(usuario_id=usuario_id)
    if not tokens or not tokens.get("accessToken"):
        return {"status": "error", "mensaje": "No hay sesión activa de COROS para este usuario."}

    api_base = tokens.get("api_base", REGIONS["eu"]["api_base"])
    token = tokens["accessToken"]
    user_id_coros = tokens.get("userId")

    conn = database.get_connection()
    cursor = conn.cursor()

    # Buscar entrenamientos con fit_hash de COROS y que solo tengan 1 vuelta
    filtro_fecha = "AND e.fecha >= date('now', '-30 days')" if solo_recientes else ""
    query = f"""
    SELECT e.id, e.fit_hash, e.titulo, e.distancia_km, e.tiempo_total_s, e.fecha
    FROM entrenamientos e
    JOIN series_laps s ON s.entrenamiento_id = e.id
    WHERE e.usuario_id = ? AND e.fit_hash LIKE 'coros_%' {filtro_fecha}
    GROUP BY e.id
    HAVING COUNT(s.id) <= 1
    ORDER BY e.fecha DESC
    LIMIT ?
    """
    cursor.execute(query, (usuario_id, limite))
    candidatos = cursor.fetchall()

    actualizados = 0
    for entreno in candidatos:
        entreno_id, fit_hash, tit, dist_km, dur_s, fecha_s = entreno
        partes = fit_hash.split("_")
        act_id = partes[-1]
        if not act_id or not act_id.isdigit():
            continue

        try:
            detail = consultar_detalle_actividad_coros(
                api_base, token, act_id, sport_type=100, user_id=user_id_coros
            )
            if detail:
                dummy_act = {
                    "distance": dist_km * 1000.0,
                    "duration": dur_s,
                    "name": tit,
                    "startTime": fecha_s
                }
                _, laps = parsear_actividad_coros(dummy_act, detail, usuario_id=usuario_id)
                if len(laps) > 1:
                    cursor.execute("DELETE FROM series_laps WHERE entrenamiento_id = ?", (entreno_id,))
                    for l in laps:
                        cursor.execute("""
                            INSERT INTO series_laps (
                                entrenamiento_id, lap_numero, distancia_m, tiempo_s,
                                tiempo_formateado, ritmo_minkm, fc_media, fc_max, cadencia, tipo_intervalo
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            entreno_id, l["lap_numero"], l["distancia_m"], l["tiempo_s"],
                            l["tiempo_formateado"], l["ritmo_minkm"], l["fc_media"], l["fc_max"],
                            l["cadencia"], l["tipo_intervalo"]
                        ))
                    actualizados += 1
                    conn.commit()
                    try:
                        splits_km = database.calcular_splits_km(dist_km, dur_s, laps)
                        if splits_km:
                            database.guardar_splits_km(entreno_id, splits_km)
                    except Exception:
                        pass
        except Exception:
            pass

    conn.close()
    if actualizados > 0:
        try:
            database.persistir_base_datos(f"Actualizados laps de {actualizados} sesiones de COROS (usuario {usuario_id}) [skip ci]")
        except Exception:
            pass

    return {
        "status": "ok",
        "mensaje": f"Se han desglosado y actualizado las series de {actualizados} sesiones.",
        "actualizados": actualizados
    }
