import os
import re
import json
import time
import threading
import urllib.request
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import List, Dict, Any, Tuple, Optional
import database

CONFIG_FILE = os.path.join(os.path.dirname(__file__), "config_entrenador.json")
_PLAN_MEM_CACHE: Dict[Tuple[str, Any], Tuple[float, List[Dict[str, Any]]]] = {}
_PLAN_CACHE_LOCK = threading.Lock()
_PLAN_CACHE_TTL_S = 180.0

def limpiar_cache_planes() -> None:
    """Limpia la caché en memoria de documentos de planificación."""
    with _PLAN_CACHE_LOCK:
        _PLAN_MEM_CACHE.clear()

def obtener_doc_url(usuario_id: Optional[int] = None) -> Optional[str]:
    """
    Devuelve la URL del documento de Google Docs del atleta correspondiente.
    Cada atleta es 100% independiente y nunca se devuelve el plan de otro atleta.
    """
    if usuario_id is not None:
        try:
            u = database.obtener_usuario_por_id(usuario_id)
            if u and u.get("doc_plan_url"):
                return u["doc_plan_url"]
        except Exception:
            pass
        return None

    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("doc_url")
        except Exception:
            pass
    return None

def guardar_doc_url(url: str):
    """Guarda la URL del documento."""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({"doc_url": url.strip()}, f, indent=2)

def extraer_id_documento(url: str) -> Optional[str]:
    """Extrae el identificador único del Google Doc a partir de su enlace."""
    if not url:
        return None
    match = re.search(r'/document/d/([a-zA-Z0-9-_]+)', url)
    return match.group(1) if match else None

class GoogleDocTableParser(HTMLParser):
    """Parsea el HTML exportado de Google Docs para extraer tablas de entrenamiento."""
    def __init__(self):
        super().__init__()
        self.table_depth = 0
        self.in_cell = False
        self.cell_data = []
        self.rows = []
        self.curr_row = []

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.table_depth += 1
        elif tag == 'tr' and self.table_depth == 1:
            self.curr_row = []
        elif tag in ('td', 'th') and self.table_depth == 1:
            self.in_cell = True
            self.cell_data = []
        elif tag in ('p', 'div', 'br', 'li') and self.in_cell:
            self.cell_data.append('\n')

    def handle_endtag(self, tag):
        if tag == 'table':
            self.table_depth = max(0, self.table_depth - 1)
        elif tag == 'tr' and self.table_depth == 1:
            if any(self.curr_row):
                self.rows.append(self.curr_row)
        elif tag in ('td', 'th') and self.table_depth == 1:
            self.in_cell = False
            texto = ''.join(self.cell_data).strip()
            lineas = [re.sub(r'[ \t]+', ' ', l).strip() for l in texto.split('\n')]
            self.curr_row.append('\n'.join(l for l in lineas if l))
        elif tag in ('p', 'div') and self.in_cell:
            self.cell_data.append('\n')

    def handle_data(self, data):
        if self.in_cell:
            self.cell_data.append(data)

def _limpiar_texto_para_series(texto: str) -> str:
    """Enmascara ritmos (2x4'00"), sprints en segundos (4x10"), rectas y bloques de metrónomo en rodajes."""
    s = texto
    # Ritmos tipo 2x4'00" o 2x3'55" dentro de la descripción
    s = re.sub(r"\b\d+\s*x\s*\d+\s*['’]\s*\d{2}\s*[\"”]*", " ", s)
    # Cuestas/sprints en segundos tipo 4x10"
    s = re.sub(r'\b\d+(?:-\d+)?\s*x\s*\d+\s*["”](?!\s*\d)', " ", s)
    # Rectas de activación cortas acompañando rodaje
    if re.search(r'\b\d+(?:[.,]\d+)?\s*kms?\b', s, re.IGNORECASE):
        s = re.sub(r'\b\d+(?:-\d+)?\s*x\s*\d+(?:-\d+)?\s*m?\s*rectas\b', " ", s, flags=re.IGNORECASE)
        if re.search(r'metr[oó]nomo', s, re.IGNORECASE):
            s = re.sub(r"\b\d+\s*x\s*\d+\s*['’m]?\b", " ", s, flags=re.IGNORECASE)
    return s

def _formatear_km_plan(raw_km: str) -> str:
    val = float(raw_km.replace(",", "."))
    return str(int(val)) if val.is_integer() else f"{val:g}"

def generar_titulo_amigable(texto_plan: str) -> str:
    """Genera un título corto y representativo a partir de la descripción del entrenador."""
    t = texto_plan.strip()
    # Ignorar encabezados genéricos como "Todo Seguido" para priorizar el contenido real (series, rodaje, etc.)
    t = re.sub(r'[“"]?\btodo\s+seguido\b[”"]?', '', t, flags=re.IGNORECASE).strip()
    # Separar con espacios zonas como @z1, @z2 para evitar que se peguen a números
    t = re.sub(r'(@z\d+)', r'\1 ', t)
    t = re.sub(r'([A-Za-z]+)(\d+x\d+)', r'\1 \2', t)
    t_series = _limpiar_texto_para_series(t)

    # Caso competición real (descartar sesiones de series/rodajes que mencionan @Ritmo Maratón o @Ritmo Carrera)
    es_sesion_con_series = bool(re.search(r'\b\d+\s*x\s*\d+', t_series, re.IGNORECASE))
    es_ref_ritmo = bool(re.search(r'@?\s*ritmo\s+(?:de\s+)?(?:marat[oó]n|media|carrera)', t, re.IGNORECASE))
    if not es_sesion_con_series and not es_ref_ritmo and any(
        k in t.upper() for k in ("MEDIA MARATÓN", "MARATÓN", "CARRERA", "SAN SILVESTRE", "COMPETICIÓN")
    ):
        match_carrera = re.search(
            r'“?([A-ZÁÉÍÓÚÑ\s]*(?:MARATÓN|SAN SILVESTRE)[A-ZÁÉÍÓÚÑ\s]*)”?|“([^”]+)”',
            t,
            re.IGNORECASE,
        )
        if match_carrera:
            tit_c = (match_carrera.group(1) or match_carrera.group(2)).strip().strip('“”"')
            tit_c = re.sub(r'^[^\wA-ZÁÉÍÓÚÑ]+', '', tit_c).strip()
            if tit_c:
                return tit_c
        t_sin_emoji = re.sub(r'^[^\w\d]+', '', t).strip()
        m_nombre = re.match(r'^([^\n\r(—–]+)', t_sin_emoji)
        if m_nombre:
            cand_c = m_nombre.group(1).strip().strip('“”"')
            if len(cand_c) >= 4:
                return cand_c[:45]
        return "Competición"

    # Caso Series (ej: 8x1000, 15x400, 5x2000, 8x300 + 1000m, 5x1.000m, 5x1k) usando límites de palabra
    match_series = re.search(r'\b(\d+\s*x\s*\d+(?:\.\d{3})*(?:km?|m)?)\b\s*(?:Rec\s*([0-9’"”\s]+))?', t_series, re.IGNORECASE)
    if match_series:
        serie_name = re.sub(r'\s+', '', match_series.group(1))
        serie_name = re.sub(r'(\d+)\.(\d{3})', r'\1\2', serie_name)
        m_km_rep = re.match(r'^(\d+x)(\d+)km?$', serie_name, re.IGNORECASE)
        if m_km_rep:
            serie_name = f"{m_km_rep.group(1)}{int(m_km_rep.group(2)) * 1000}m"
        rec = match_series.group(2).strip() if match_series.group(2) else ""

        # Comprobar si hay una serie o bloque adicional posterior (ej: 1000m @ 3.30, + 1x1000, + 1000m)
        pos_fin = match_series.end()
        resto = t_series[pos_fin:]
        m_extra = re.search(r'(?:[\+\n\r]+|\brec\s+[^\n\r]+[\n\r]+)\s*(?:(\d+\s*x\s*\d+m?)|(\b\d{3,4}\s*m?\b))\s*(?:@\s*([0-9\.:]+))?', resto, re.IGNORECASE)
        extra = ""
        if m_extra:
            cand = m_extra.group(1) or m_extra.group(2)
            if cand and not any(cand.strip().lower().startswith(x) for x in ['km', 'kms', 'min', 'seg', 'z']):
                cd = cand.strip()
                if not cd.endswith('m') and 'x' not in cd:
                    cd += 'm'
                extra = f" + {cd}"
                if m_extra.group(3):
                    extra += f" @{m_extra.group(3)}"

        base = f"Series {serie_name}"
        if rec and not extra:
            return f"{base} (Rec {rec})"
        elif extra:
            return f"{base}{extra}"
        return base

    # Caso Long Run / Tirada Larga
    if "LONG RUN" in t.upper() or "TIRADA" in t.upper():
        match_km = re.search(r'(?:\d+(?:[.,]\d+)?\s*-\s*)?(\d+(?:[.,]\d+)?)\s*kms?\b', t, re.IGNORECASE)
        km_str = f" {_formatear_km_plan(match_km.group(1))}k" if match_km else ""
        return f"Long Run{km_str} @z1/z2"

    # Caso Test / Control
    if "test" in t.lower() or "control" in t.lower():
        match_km = re.search(r'(?:\d+(?:[.,]\d+)?\s*-\s*)?(\d+(?:[.,]\d+)?)\s*kms?\b', t, re.IGNORECASE)
        km_str = f" {_formatear_km_plan(match_km.group(1))}k" if match_km else ""
        return f"Test{km_str}"

    # Caso Rodaje estándar (soporta 8,20 km -> 8.2 kms y rangos 5-6 km -> 6 kms)
    match_rodaje = re.search(r'(?:\d+(?:[.,]\d+)?\s*-\s*)?(\d+(?:[.,]\d+)?)\s*kms?\b', t, re.IGNORECASE)
    if match_rodaje:
        km = _formatear_km_plan(match_rodaje.group(1))
        t_l = t.lower()
        if "fuerza" in t_l:
            return f"Rodaje {km}k + Fuerza"
        elif "cuestas" in t_l:
            return f"Rodaje {km}k + Cuestas"
        elif "metrónomo" in t_l or "metronomo" in t_l:
            return f"Rodaje {km}k (Metrónomo)"
        elif "rectas" in t_l:
            return f"Activación {km}k + Rectas"
        elif "progresivo" in t_l or "4x100" in t_l:
            return f"Activación {km}k + 4x100m"
        return f"Rodaje {km} kms"

    if "descanso" in t.lower():
        return "Descanso"

    t_clean = re.sub(r'[\n\r]+', ' ', t)
    return t_clean[:35]

def _parsear_anio_opcional(raw_y: Optional[str]) -> Optional[int]:
    if not raw_y:
        return None
    y = int(raw_y)
    return 2000 + y if y < 100 else y

def _inferir_anio_inicial_semanas(semanas_meta: List[Tuple[int, int, Optional[int]]], anio_forzado: Optional[int] = None) -> int:
    """Determina el año de la primera semana del documento alineando lunes y cambio de año (Dec -> Jan)."""
    if anio_forzado is not None:
        return anio_forzado
    if semanas_meta and semanas_meta[0][2] is not None:
        return semanas_meta[0][2]
    hoy = datetime.now()
    candidatos = [hoy.year - 2, hoy.year - 1, hoy.year, hoy.year + 1]
    mejor_anio = hoy.year
    mejor_score = (-1, -1, -999)

    for y_start in candidatos:
        y = y_start
        prev_m = None
        lunes_ok = 0
        fechas = []
        for d_ini, m_ini, y_exp in semanas_meta:
            if y_exp is not None:
                y = y_exp
            elif prev_m is not None and (prev_m - m_ini) >= 6:
                y += 1
            prev_m = m_ini
            try:
                dt = datetime(y, m_ini, d_ini)
                fechas.append(dt)
                if dt.weekday() == 0:
                    lunes_ok += 1
            except ValueError:
                pass
        cubre_hoy = 1 if (fechas and fechas[0] <= hoy <= fechas[-1] + timedelta(days=7)) else 0
        cercania = -abs(y_start - hoy.year)
        score = (lunes_ok, cubre_hoy, cercania)
        if score > mejor_score:
            mejor_score = score
            mejor_anio = y_start
    return mejor_anio

def descargar_plan_entrenador(doc_url: Optional[str] = None, anio_defecto: Optional[int] = None, forzar_refresco: bool = False) -> List[Dict[str, Any]]:
    """
    Descarga el documento de Google Docs en tiempo real y parsea los días de entrenamiento.
    Soporta transiciones de año (ej. 28-12 al 03-01 seguido de 04-01 al 10-01) y formatos dd-mm o dd/mm[-YYYY].
    PRINCIPIO DE INDEPENDENCIA TOTAL: Cada atleta tiene su propio documento. Si un atleta
    no tiene URL asignada, se devuelve lista vacía y NUNCA se recurre al plan de otro atleta.
    """
    if not doc_url or not doc_url.strip():
        return []

    doc_id = extraer_id_documento(doc_url)
    if not doc_id:
        return []

    cache_key = (doc_id, anio_defecto)
    if not forzar_refresco:
        with _PLAN_CACHE_LOCK:
            cached_entry = _PLAN_MEM_CACHE.get(cache_key)
            if cached_entry and (time.monotonic() - cached_entry[0]) < _PLAN_CACHE_TTL_S:
                return [dict(item) for item in cached_entry[1]]

    cache_file = os.path.join(os.path.dirname(__file__), f".cache_plan_{doc_id}_{anio_defecto or 'auto'}.json")

    export_url = f"https://docs.google.com/document/d/{doc_id}/export?format=html"
    req = urllib.request.Request(export_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            html_content = resp.read().decode("utf-8")
    except Exception as e:
        # Si falla la descarga en vivo (timeout de red, sin conexión), recuperar del caché local si existe
        if os.path.exists(cache_file):
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        raise e

    parser = GoogleDocTableParser()
    parser.feed(html_content)

    pat_semana = re.compile(r'(\d{1,2})[-/](\d{1,2})(?:[-/](\d{2,4}))?\s*(?:al?|a)\s*(\d{1,2})[-/](\d{1,2})(?:[-/](\d{2,4}))?')
    filas_validas = []
    semanas_meta = []
    for fila in parser.rows:
        if len(fila) < 8:
            continue
        col_semana = fila[0].strip()
        match_semana = pat_semana.search(col_semana)
        if not match_semana:
            continue
        d_ini, m_ini = int(match_semana.group(1)), int(match_semana.group(2))
        y_exp = _parsear_anio_opcional(match_semana.group(3))
        filas_validas.append((fila, col_semana, d_ini, m_ini, y_exp))
        semanas_meta.append((d_ini, m_ini, y_exp))

    anio_actual = _inferir_anio_inicial_semanas(semanas_meta, anio_forzado=anio_defecto)
    prev_m_ini = None
    prev_fecha_lunes = None

    dias_nombre = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    plan_dias = []

    for fila, col_semana, d_ini, m_ini, y_exp in filas_validas:
        if y_exp is not None:
            anio_actual = y_exp
        elif prev_m_ini is not None and (prev_m_ini - m_ini) >= 6:
            anio_actual += 1
        prev_m_ini = m_ini

        try:
            fecha_lunes = datetime(anio_actual, m_ini, d_ini)
        except ValueError:
            continue
        if prev_fecha_lunes is not None and fecha_lunes < prev_fecha_lunes - timedelta(days=200):
            anio_actual += 1
            try:
                fecha_lunes = datetime(anio_actual, m_ini, d_ini)
            except ValueError:
                continue
        prev_fecha_lunes = fecha_lunes

        for i, dia_nombre in enumerate(dias_nombre):
            indice_col = i + 1
            if indice_col < len(fila):
                texto_entreno = fila[indice_col].strip()
                if not texto_entreno:
                    continue

                fecha_dia = fecha_lunes + timedelta(days=i)
                fecha_str = fecha_dia.strftime("%Y-%m-%d")

                t_low = texto_entreno.lower()
                t_limpio_ser = _limpiar_texto_para_series(texto_entreno)
                es_descanso = (
                    "descanso" in t_low
                    and not ("descanso activo" in t_low and bool(re.search(r'\d+(?:[.,]\d+)?\s*kms?\b', t_low)))
                )
                es_series = bool(
                    re.search(r'\b\d+\s*x\s*\d+', t_limpio_ser, re.IGNORECASE)
                    or "test" in texto_entreno.lower()
                    or "control" in texto_entreno.lower()
                )
                es_ref_ritmo_carrera = bool(re.search(r'@?\s*ritmo\s+(?:de\s+)?(?:marat[oó]n|media|carrera)', t_low))
                es_carrera = (
                    not es_series
                    and not es_ref_ritmo_carrera
                    and any(k in t_low for k in ("maratón", "maraton", "carrera", "san silvestre", "competición", "competicion"))
                )

                plan_dias.append({
                    "fecha": fecha_str,
                    "dia_semana": dia_nombre,
                    "semana": col_semana,
                    "descripcion": texto_entreno,
                    "titulo_sugerido": generar_titulo_amigable(texto_entreno),
                    "es_descanso": es_descanso,
                    "es_series": es_series,
                    "es_carrera": es_carrera
                })

    if plan_dias:
        with _PLAN_CACHE_LOCK:
            _PLAN_MEM_CACHE[cache_key] = (time.monotonic(), [dict(item) for item in plan_dias])
        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(plan_dias, f, ensure_ascii=False)
        except Exception:
            pass

    return plan_dias

def _es_plan_series_estructuradas(p: Dict[str, Any]) -> bool:
    """Devuelve True si el día del plan prescribe series/test estructurados (excluyendo progresivos 4x100m)."""
    desc = f"{p.get('descripcion') or ''} {p.get('titulo_sugerido') or ''}".lower()
    if "test" in desc or "control" in desc:
        return True
    for m in re.finditer(r"(\d+)\s*x\s*(\d+(?:[.,]\d{1,3})?)\s*(km|k|m|'|min)?", desc):
        reps = int(m.group(1))
        raw_num = m.group(2)
        unit = m.group(3) or ""
        if reps < 2:
            continue
        if unit in ("k", "km"):
            if float(raw_num.replace(",", ".")) >= 1.0:
                return True
            continue
        if unit in ("'", "min"):
            if float(raw_num.replace(",", ".")) >= 2.0:
                return True
            continue
        clean_digits = re.sub(r'[.,]', '', raw_num) if re.match(r'^\d+\.\d{3}$', raw_num) else raw_num.replace(",", ".")
        if float(clean_digits) >= 150:
            return True
    return False

def _clasificar_estructura_real(e: Dict[str, Any], laps: List[Dict[str, Any]]) -> Optional[str]:
    """
    Clasifica un entrenamiento real según sus laps:
    - 'series': sesiones con >= 2 series y >= 1 recuperación, o test estructurado de 3-4 laps con tramo rápido central.
    - 'continuo': sesión continua de 1 vuelta (> 5 km), 2 laps estables o auto-lap uniforme (1 km / 5 km) sin recuperaciones.
    - None: estructura ambigua o sin tabla de laps disponible.
    """
    if not laps:
        return None
    dist_km = float(e.get("distancia_km") or 0.0)
    if len(laps) == 1 and dist_km > 5.0:
        return "continuo"
    paces = [(i, float(l.get("distancia_m") or 0), float(l.get("tiempo_s") or 0)) for i, l in enumerate(laps)]
    pace_skm = {i: (t / d) * 1000.0 for i, d, t in paces if d > 0 and t > 0}
    if len(laps) == 2 and dist_km > 5.0:
        d0, d1 = paces[0][1], paces[1][1]
        if d0 > 500 and d1 > 500 and 0 in pace_skm and 1 in pace_skm and abs(pace_skm[0] - pace_skm[1]) <= 30.0:
            return "continuo"
        return None
    if len(laps) >= 3:
        try:
            _, res = database.clasificar_vueltas_sesion(laps)
            n_ser = res.get("num_series", 0)
            n_rec = res.get("num_recuperaciones", 0)
            if n_ser >= 2 and n_rec >= 1:
                return "series"
            if len(laps) in (3, 4) and n_ser == 1 and pace_skm:
                i0 = min(pace_skm, key=lambda idx: pace_skm[idx])
                if 0 < i0 < len(laps) - 1:
                    d_s = paces[i0][1]
                    otros_p = [pace_skm[j] for j in range(len(laps)) if j != i0 and j in pace_skm and paces[j][1] >= 800]
                    if 1500 <= d_s <= 4000 and otros_p and (min(otros_p) - pace_skm[i0]) >= 25.0:
                        return "series"
            if dist_km > 5.0:
                if n_ser == 0:
                    return "continuo"
                long_paces = [pace_skm[i] for i, d, _ in paces if d >= 800 and i in pace_skm]
                spread = (max(long_paces) - min(long_paces)) if len(long_paces) >= 2 else 0.0
                if n_rec == 0 and spread <= 35.0:
                    dists_interior = [d for _, d, _ in paces[:-1]]
                    max_d = max(d for _, d, _ in paces)
                    if len(laps) <= 5 and all(d >= 2500 for d in dists_interior):
                        return "continuo"
                    if len(laps) >= 4 and max_d <= 1150 and all(850 <= d <= 1150 for d in dists_interior):
                        return "continuo"
        except Exception:
            pass
    return None

def _hay_desajuste_estructural(p: Dict[str, Any], e: Dict[str, Any], laps: List[Dict[str, Any]]) -> bool:
    """Indica si el entreno real contradice claramente el tipo de sesión del plan (p.ej. rodaje 1 lap vs 5x2000)."""
    if p.get("es_descanso") or p.get("es_carrera"):
        return False
    est_real = _clasificar_estructura_real(e, laps)
    if est_real is None:
        return False
    es_plan_series = _es_plan_series_estructuradas(p)
    if es_plan_series and est_real == "continuo":
        return True
    if not es_plan_series and est_real == "series":
        desc_l = (p.get("descripcion") or "").lower()
        if "progresivo" not in desc_l and "long run" not in desc_l:
            return True
    return False

def aplicar_ajustes_usuario(plan_dias: List[Dict[str, Any]], usuario_id: int = 1) -> List[Dict[str, Any]]:
    """Aplica los reajustes manuales de días guardados en SQLite por el atleta sobre su planning."""
    if not plan_dias:
        return []
    try:
        ajustes = database.obtener_ajustes_plan_usuario(usuario_id)
    except Exception:
        ajustes = {}
    if not ajustes:
        return [dict(p) for p in plan_dias]
    res = []
    for p in plan_dias:
        item = dict(p)
        aj = ajustes.get(item.get("fecha"))
        if aj:
            item["descripcion"] = aj["descripcion"]
            item["titulo_sugerido"] = aj["titulo_sugerido"]
            item["es_descanso"] = bool(aj.get("es_descanso"))
            item["es_series"] = bool(aj.get("es_series"))
            item["es_carrera"] = bool(aj.get("es_carrera"))
            if aj.get("nota_cambio"):
                item["nota_cambio"] = aj["nota_cambio"]
        res.append(item)
    return res

def conciliar_plan_con_garmin(plan_dias: List[Dict[str, Any]], usuario_id: int = 1) -> Dict[str, Any]:
    """
    Compara el plan del entrenador contra los entrenamientos reales en la base de datos de Garmin para un atleta específico.
    Detecta:
    - Entrenamientos cumplidos en el mismo día.
    - Entrenamientos intercambiados o desplazados de día (ej: hacer hoy el rodaje de mañana y mañana las series de hoy).
    - Entrenamientos pendientes o futuros.
    - Preguntas de confirmación para el usuario.
    """
    conn = database.get_connection()
    cursor = conn.cursor()

    # Obtener entrenamientos reales desde la fecha inicial del plan
    if not plan_dias:
        conn.close()
        return {"comparativa": [], "preguntas_discrepancias": []}

    plan_dias = aplicar_ajustes_usuario(plan_dias, usuario_id=usuario_id)

    fecha_min = min(p["fecha"] for p in plan_dias)
    fecha_max = max(p["fecha"] for p in plan_dias)
    # Extender 3 días por posibles desplazamientos e intercambios (±3 días)
    fecha_min_ext = (datetime.strptime(fecha_min, "%Y-%m-%d") - timedelta(days=3)).strftime("%Y-%m-%d")
    fecha_max_ext = (datetime.strptime(fecha_max, "%Y-%m-%d") + timedelta(days=3)).strftime("%Y-%m-%d")

    cursor.execute("""
        SELECT id, fecha, titulo, distancia_km, tiempo_formateado, ritmo_medio_minkm, notas_entrenador
        FROM entrenamientos
        WHERE usuario_id = ? AND fecha >= ? AND fecha <= ? || ' 23:59:59'
        ORDER BY fecha ASC
    """, (usuario_id, fecha_min_ext, fecha_max_ext))
    entrenos_reales = [dict(r) for r in cursor.fetchall()]

    laps_por_entreno: Dict[int, List[Dict[str, Any]]] = {}
    try:
        ids_list = [e["id"] for e in entrenos_reales]
        if ids_list:
            placeholders = ",".join("?" * len(ids_list))
            cursor.execute(
                f"SELECT entrenamiento_id, lap_numero, distancia_m, tiempo_s, ritmo_minkm FROM series_laps WHERE entrenamiento_id IN ({placeholders}) ORDER BY lap_numero ASC",
                tuple(ids_list)
            )
            for r in cursor.fetchall():
                laps_por_entreno.setdefault(r["entrenamiento_id"], []).append(dict(r))
    except Exception:
        laps_por_entreno = {}
    conn.close()

    # Mapear entrenos por fecha (YYYY-MM-DD)
    mapa_reales = {}
    for e in entrenos_reales:
        f_dia = e["fecha"][:10]
        if f_dia not in mapa_reales:
            mapa_reales[f_dia] = []
        mapa_reales[f_dia].append(e)

    plan_por_fecha = {p["fecha"]: p for p in plan_dias if p.get("fecha")}
    hoy_str = datetime.now().strftime("%Y-%m-%d")
    ids_reales_asignados = set()
    items_map = {}
    preguntas_discrepancias = []
    posibles_diferidos = set()

    # ==================== PASO 1: EMPAREJAMIENTO EXACTO POR FECHA (CON DETECCIÓN DE INTERCAMBIOS) ====================
    for idx, p in enumerate(plan_dias):
        f_plan = p["fecha"]
        plan_desc = p["descripcion"]
        es_descanso = p["es_descanso"]

        item = {
            "fecha": f_plan,
            "dia_semana": p["dia_semana"],
            "plan_descripcion": plan_desc,
            "titulo_sugerido": p["titulo_sugerido"],
            "es_series": p["es_series"],
            "es_descanso": es_descanso,
            "es_carrera": bool(p.get("es_carrera")),
            "estado": "Pendiente",
            "garmin_entreno": None,
            "diferencia_dias": 0
        }
        if p.get("nota_cambio"):
            item["nota_cambio"] = p["nota_cambio"]

        # Comprobar si hay entreno en la fecha exacta
        if f_plan in mapa_reales and mapa_reales[f_plan]:
            candidatos_dia = mapa_reales[f_plan]
            e_real = max(candidatos_dia, key=lambda x: float(x.get("distancia_km") or 0.0))
            laps_real = laps_por_entreno.get(e_real["id"], [])

            diferir_por_intercambio = False
            if not es_descanso and _hay_desajuste_estructural(p, e_real, laps_real):
                if f_plan >= hoy_str:
                    diferir_por_intercambio = True
                else:
                    f_dt = datetime.strptime(f_plan, "%Y-%m-%d")
                    for offset in (1, -1, 2, -2, 3, -3):
                        f_adj = (f_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
                        p_adj = plan_por_fecha.get(f_adj)
                        if not p_adj or p_adj.get("es_descanso"):
                            continue
                        if _hay_desajuste_estructural(p_adj, e_real, laps_real):
                            continue
                        cands_adj = mapa_reales.get(f_adj, [])
                        if not cands_adj:
                            diferir_por_intercambio = True
                            break
                        e_adj = max(cands_adj, key=lambda x: float(x.get("distancia_km") or 0.0))
                        if _hay_desajuste_estructural(p_adj, e_adj, laps_por_entreno.get(e_adj["id"], [])):
                            diferir_por_intercambio = True
                            break
            elif es_descanso and _clasificar_estructura_real(e_real, laps_real) == "series":
                # Si se hicieron series reales en un día de Descanso, comprobar si pertenecen a un día de series adyacente
                f_dt = datetime.strptime(f_plan, "%Y-%m-%d")
                for offset in (-1, 1, -2, 2):
                    f_adj = (f_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
                    p_adj = plan_por_fecha.get(f_adj)
                    if p_adj and not p_adj.get("es_descanso") and _es_plan_series_estructuradas(p_adj):
                        cands_adj = mapa_reales.get(f_adj, [])
                        if not cands_adj or _hay_desajuste_estructural(
                            p_adj,
                            max(cands_adj, key=lambda x: float(x.get("distancia_km") or 0.0)),
                            laps_por_entreno.get(max(cands_adj, key=lambda x: float(x.get("distancia_km") or 0.0))["id"], []),
                        ):
                            diferir_por_intercambio = True
                            break

            if diferir_por_intercambio:
                posibles_diferidos.add(idx)
                if f_plan == hoy_str:
                    item["estado"] = "⏳ Programado para hoy"
                elif f_plan > hoy_str:
                    item["estado"] = "📅 Futuro"
            else:
                item["garmin_entreno"] = e_real
                for cand in candidatos_dia:
                    ids_reales_asignados.add(cand["id"])

                if es_descanso:
                    item["estado"] = "⚠️ Entreno en día de descanso"
                    preguntas_discrepancias.append({
                        "tipo": "descanso_con_entreno",
                        "plan_fecha": f_plan,
                        "entreno_id": e_real["id"],
                        "mensaje": f"El {p['dia_semana']} {f_plan} estaba planificado como Descanso, pero registraste un entreno de {e_real['distancia_km']} km en Garmin (*{e_real['titulo']}*)."
                    })
                else:
                    item["estado"] = "✅ Cumplido (Mismo día)"

        elif es_descanso:
            if f_plan <= hoy_str:
                item["estado"] = "💤 Descanso respetado"
            else:
                item["estado"] = "📅 Futuro"
        else:
            if f_plan == hoy_str:
                item["estado"] = "⏳ Programado para hoy"
            elif f_plan > hoy_str:
                item["estado"] = "📅 Futuro"

        items_map[idx] = item

    # ==================== PASO 2: BUSCAR DESPLAZAMIENTOS E INTERCAMBIOS EN ENTRENOS LIBRES ====================
    # Paso 2A-0: Resolver primero pares de intercambio recíproco (A tiene entreno de B y B tiene entreno de A)
    idx_por_fecha = {p["fecha"]: idx for idx, p in enumerate(plan_dias) if p.get("fecha")}
    for dist_swap in (1, 2, 3):
        for idx_a, p_a in enumerate(plan_dias):
            item_a = items_map[idx_a]
            f_a = p_a.get("fecha")
            if not f_a or p_a["es_descanso"] or item_a["garmin_entreno"] is not None:
                continue
            f_b = (datetime.strptime(f_a, "%Y-%m-%d") + timedelta(days=dist_swap)).strftime("%Y-%m-%d")
            idx_b = idx_por_fecha.get(f_b)
            if idx_b is None:
                continue
            p_b = plan_dias[idx_b]
            item_b = items_map[idx_b]
            if p_b["es_descanso"] or item_b["garmin_entreno"] is not None:
                continue
            libres_a = [c for c in mapa_reales.get(f_a, []) if c["id"] not in ids_reales_asignados]
            libres_b = [c for c in mapa_reales.get(f_b, []) if c["id"] not in ids_reales_asignados]
            if not libres_a or not libres_b:
                continue
            cand_para_b = next((c for c in libres_a if not _hay_desajuste_estructural(p_b, c, laps_por_entreno.get(c["id"], []))), None)
            cand_para_a = next((c for c in libres_b if not _hay_desajuste_estructural(p_a, c, laps_por_entreno.get(c["id"], []))), None)
            if cand_para_a and cand_para_b and cand_para_a["id"] != cand_para_b["id"]:
                item_a["garmin_entreno"] = cand_para_a
                item_a["diferencia_dias"] = dist_swap
                item_a["estado"] = f"🔄 Movido (+{dist_swap} días)"
                ids_reales_asignados.add(cand_para_a["id"])

                item_b["garmin_entreno"] = cand_para_b
                item_b["diferencia_dias"] = -dist_swap
                item_b["estado"] = f"🔄 Movido (-{dist_swap} días)"
                ids_reales_asignados.add(cand_para_b["id"])

                preguntas_discrepancias.append({
                    "tipo": "entreno_movido",
                    "plan_fecha": f_a,
                    "real_fecha": f_b,
                    "entreno_id": cand_para_a["id"],
                    "plan_desc": p_a["titulo_sugerido"],
                    "mensaje": f"¿El entrenamiento del {p_a['dia_semana']} {f_a} (*{p_a['titulo_sugerido']}*) lo realizaste el día {f_b}? En tu Garmin aparece ese día una sesión de {cand_para_a['distancia_km']} km (*{cand_para_a['titulo']}*)."
                })
                preguntas_discrepancias.append({
                    "tipo": "entreno_movido",
                    "plan_fecha": f_b,
                    "real_fecha": f_a,
                    "entreno_id": cand_para_b["id"],
                    "plan_desc": p_b["titulo_sugerido"],
                    "mensaje": f"¿El entrenamiento del {p_b['dia_semana']} {f_b} (*{p_b['titulo_sugerido']}*) lo realizaste el día {f_a}? En tu Garmin aparece ese día una sesión de {cand_para_b['distancia_km']} km (*{cand_para_b['titulo']}*)."
                })

    # Paso 2A-1/2: Emparejar desplazamientos unidireccionales compatibles (-1/+1/-2/+2 antes que -3/+3)
    for ronda_offsets in ((-1, 1, -2, 2), (-3, 3)):
        for idx, p in enumerate(plan_dias):
            f_plan = p["fecha"]
            item = items_map[idx]
            if p["es_descanso"] or item["garmin_entreno"] is not None:
                continue

            f_dt = datetime.strptime(f_plan, "%Y-%m-%d")
            offsets_buscar = tuple(o for o in ronda_offsets if o < 0) if f_plan > hoy_str else ronda_offsets
            desplazado_encontrado = None

            for offset in offsets_buscar:
                f_cand = (f_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
                if f_plan >= hoy_str and f_cand > hoy_str:
                    continue
                if ronda_offsets == (-3, 3) and idx not in posibles_diferidos and not any(
                    _hay_desajuste_estructural(plan_por_fecha.get(f_cand, {}), c, laps_por_entreno.get(c["id"], []))
                    for c in mapa_reales.get(f_cand, [])
                    if c["id"] not in ids_reales_asignados and f_cand in plan_por_fecha
                ):
                    # Solo ampliar a ±3 días si el entreno proviene de un día con intercambio estructural diferido
                    if f_cand not in {plan_dias[j]["fecha"] for j in posibles_diferidos}:
                        continue
                if f_cand in mapa_reales:
                    for cand in mapa_reales[f_cand]:
                        if cand["id"] not in ids_reales_asignados:
                            laps_c = laps_por_entreno.get(cand["id"], [])
                            if not _hay_desajuste_estructural(p, cand, laps_c):
                                desplazado_encontrado = (cand, offset, f_cand)
                                break
                if desplazado_encontrado:
                    break

            if desplazado_encontrado:
                e_mov, offset, f_mov = desplazado_encontrado
                item["garmin_entreno"] = e_mov
                item["diferencia_dias"] = offset
                item["estado"] = f"🔄 Movido ({'+' if offset > 0 else ''}{offset} días)"
                ids_reales_asignados.add(e_mov["id"])

                preguntas_discrepancias.append({
                    "tipo": "entreno_movido",
                    "plan_fecha": f_plan,
                    "real_fecha": f_mov,
                    "entreno_id": e_mov["id"],
                    "plan_desc": p["titulo_sugerido"],
                    "mensaje": f"¿El entrenamiento del {p['dia_semana']} {f_plan} (*{p['titulo_sugerido']}*) lo realizaste el día {f_mov}? En tu Garmin aparece ese día una sesión de {e_mov['distancia_km']} km (*{e_mov['titulo']}*)."
                })

    # Paso 2B: Fallback para días pasados aún sin asignar (solo si queda entreno huérfano sin mejor destino)
    for idx, p in enumerate(plan_dias):
        f_plan = p["fecha"]
        item = items_map[idx]
        if p["es_descanso"] or item["garmin_entreno"] is not None or f_plan >= hoy_str:
            continue

        f_dt = datetime.strptime(f_plan, "%Y-%m-%d")
        desplazado_encontrado = None
        for offset in (1, -1, 2, -2):
            f_cand = (f_dt + timedelta(days=offset)).strftime("%Y-%m-%d")
            if f_cand in mapa_reales:
                for cand in mapa_reales[f_cand]:
                    if cand["id"] not in ids_reales_asignados:
                        desplazado_encontrado = (cand, offset, f_cand)
                        break
            if desplazado_encontrado:
                break

        if desplazado_encontrado:
            e_mov, offset, f_mov = desplazado_encontrado
            item["garmin_entreno"] = e_mov
            item["diferencia_dias"] = offset
            item["estado"] = f"🔄 Movido ({'+' if offset > 0 else ''}{offset} días)"
            ids_reales_asignados.add(e_mov["id"])
            preguntas_discrepancias.append({
                "tipo": "entreno_movido",
                "plan_fecha": f_plan,
                "real_fecha": f_mov,
                "entreno_id": e_mov["id"],
                "plan_desc": p["titulo_sugerido"],
                "mensaje": f"¿El entrenamiento del {p['dia_semana']} {f_plan} (*{p['titulo_sugerido']}*) lo realizaste el día {f_mov}? En tu Garmin aparece ese día una sesión de {e_mov['distancia_km']} km (*{e_mov['titulo']}*)."
            })
        else:
            item["estado"] = "❌ No registrado en Garmin"
            preguntas_discrepancias.append({
                "tipo": "no_realizado",
                "plan_fecha": f_plan,
                "plan_desc": p["titulo_sugerido"],
                "mensaje": f"El entrenamiento del {p['dia_semana']} {f_plan} (*{p['titulo_sugerido']}*) no aparece registrado en tu Garmin. ¿Fue día de descanso imprevisto o cambiaste de día?"
            })

    comparativa = [items_map[idx] for idx in range(len(plan_dias))]

    return {
        "comparativa": comparativa,
        "preguntas_discrepancias": preguntas_discrepancias
    }

def aplicar_etiquetas_entrenador(comparativa: List[Dict[str, Any]]) -> int:
    """
    Renombra los entrenamientos genéricos de Garmin con el título del míster
    y guarda la prescripción en notas_entrenador.
    Prioriza estrictamente los emparejamientos de fecha exacta sobre los desplazados.
    """
    conn = database.get_connection()
    cursor = conn.cursor()
    actualizados = 0
    ids_procesados = set()

    # Priorizar emparejamientos exactos ("✅ Cumplido (Mismo día)") sobre desplazados
    items_ordenados = sorted(
        comparativa,
        key=lambda x: 0 if "Mismo día" in x.get("estado", "") else 1
    )

    for item in items_ordenados:
        e = item.get("garmin_entreno")
        if not e or not item.get("titulo_sugerido"):
            continue

        if item.get("es_descanso"):
            # No sobreescribir el título de un entreno real con "Descanso"
            continue

        e_id = e["id"]
        if e_id in ids_procesados:
            continue

        nuevo_titulo = item["titulo_sugerido"]
        notas = item.get("plan_descripcion", "")

        cursor.execute("SELECT titulo, notas_entrenador FROM entrenamientos WHERE id = ?", (e_id,))
        row_actual = cursor.fetchone()
        if row_actual:
            tit_db, notas_db = row_actual[0], row_actual[1]
            if tit_db != nuevo_titulo or notas_db != notas:
                cursor.execute("""
                    UPDATE entrenamientos
                    SET titulo = ?, notas_entrenador = ?
                    WHERE id = ?
                """, (nuevo_titulo, notas, e_id))
                actualizados += 1

        ids_procesados.add(e_id)

    conn.commit()
    conn.close()
    return actualizados

def organizar_calendario_semana(comparativa: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Reordena visualmente los días intercambiados o adelantados para mostrar en cada fecha del calendario
    la sesión realmente realizada o pendiente tras el intercambio (sin alterar 'comparativa' ni el etiquetado).
    """
    if not comparativa:
        return []
    hoy_str = datetime.now().strftime("%Y-%m-%d")
    orig = [dict(item) for item in comparativa]
    out = [dict(item) for item in comparativa]
    by_date = {item.get("fecha"): idx for idx, item in enumerate(orig) if item.get("fecha")}

    moves: Dict[int, int] = {}
    occupied_dst = set()
    for idx_src, item in enumerate(orig):
        g = item.get("garmin_entreno")
        if not isinstance(g, dict) or not g.get("fecha"):
            continue
        f_plan = item.get("fecha")
        f_real = str(g["fecha"])[:10]
        if f_real == f_plan or f_real not in by_date:
            continue
        idx_dst = by_date[f_real]
        if idx_dst in occupied_dst:
            continue
        dst_item = orig[idx_dst]
        g_dst = dst_item.get("garmin_entreno")
        if isinstance(g_dst, dict) and str(g_dst.get("fecha", ""))[:10] == f_real:
            continue
        moves[idx_src] = idx_dst
        occupied_dst.add(idx_dst)

    if not moves:
        return out

    def _asignar_slot(slot_idx: int, src_item: Dict[str, Any], con_entreno: bool, origen_item: Dict[str, Any]) -> None:
        base = out[slot_idx]
        f_slot = base["fecha"]
        base["plan_descripcion"] = src_item.get("plan_descripcion", "")
        base["titulo_sugerido"] = src_item.get("titulo_sugerido", "")
        base["es_series"] = src_item.get("es_series", False)
        base["es_descanso"] = src_item.get("es_descanso", False)
        base["diferencia_dias"] = 0
        base["nota_cambio"] = f"Del {origen_item.get('dia_semana', '')} ({str(origen_item.get('fecha', ''))[5:]})"
        if con_entreno:
            g_src = src_item.get("garmin_entreno")
            base["garmin_entreno"] = g_src
            f_real_g = str((g_src or {}).get("fecha", ""))[:10]
            if f_real_g == f_slot:
                base["estado"] = "✅ Cumplido (Cambio de día)"
                base["diferencia_dias"] = 0
            else:
                try:
                    diff_d = (datetime.strptime(f_real_g, "%Y-%m-%d") - datetime.strptime(f_slot, "%Y-%m-%d")).days
                except Exception:
                    diff_d = src_item.get("diferencia_dias", 0)
                base["diferencia_dias"] = diff_d
                base["estado"] = f"🔄 Movido ({'+' if diff_d > 0 else ''}{diff_d} días)" if diff_d else "✅ Cumplido (Cambio de día)"
        else:
            base["garmin_entreno"] = None
            if base["es_descanso"]:
                if f_slot < hoy_str:
                    base["estado"] = "💤 Descanso respetado"
                elif f_slot == hoy_str:
                    base["estado"] = "💤 Descanso hoy"
                else:
                    base["estado"] = "📅 Futuro"
            else:
                if f_slot == hoy_str:
                    base["estado"] = "⏳ Programado para hoy"
                elif f_slot > hoy_str:
                    base["estado"] = "📅 Futuro"
                else:
                    base["estado"] = "❌ No registrado en Garmin"

    slots = list(range(len(orig)))
    for idx_src, idx_dst in moves.items():
        pos_src = slots.index(idx_src)
        if pos_src != idx_dst:
            slots[pos_src], slots[idx_dst] = slots[idx_dst], slots[pos_src]

    for slot_idx, src_idx in enumerate(slots):
        if src_idx == slot_idx:
            continue
        src_item = orig[src_idx]
        _asignar_slot(slot_idx, src_item, isinstance(src_item.get("garmin_entreno"), dict), src_item)

    return out

if __name__ == "__main__":
    plan = descargar_plan_entrenador()
    print(f"Total sesiones planificadas: {len(plan)}")
    res = conciliar_plan_con_garmin(plan)
    print(f"Comparativas generadas: {len(res['comparativa'])}")
    print(f"Discrepancias detectadas: {len(res['preguntas_discrepancias'])}")
    for p in res['preguntas_discrepancias']:
        print(" ->", p["mensaje"])
