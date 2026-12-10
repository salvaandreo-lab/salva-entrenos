import sqlite3
import os
import sys
import json
import shutil
import tempfile
import threading
from datetime import date, timedelta, datetime
from typing import List, Dict, Any, Optional, Tuple

REPO_DB_PATH = os.path.join(os.path.dirname(__file__), "sporttracks.db")

def _es_entorno_cloud() -> bool:
    return (
        os.path.isdir("/mount/src")
        or bool(os.environ.get("STREAMLIT_SHARING_MODE"))
        or (not sys.platform.startswith("win") and os.environ.get("GITHUB_ACTIONS") != "true")
    )

def _resolver_db_path() -> str:
    if _es_entorno_cloud():
        runtime_db = os.path.join(tempfile.gettempdir(), "sporttracks_cloud_runtime.db")
        if not os.path.isfile(runtime_db) and os.path.isfile(REPO_DB_PATH):
            try:
                tmp_copy = runtime_db + ".seed.tmp"
                shutil.copy2(REPO_DB_PATH, tmp_copy)
                os.replace(tmp_copy, runtime_db)
            except Exception:
                return REPO_DB_PATH
        return runtime_db
    return REPO_DB_PATH

DB_PATH = _resolver_db_path()
_BATCH_SYNC_LOCAL = threading.local()

def set_batch_sync(activo: bool) -> None:
    """Activa o desactiva el modo lote de persistencia solo para el hilo actual."""
    _BATCH_SYNC_LOCAL.activo = bool(activo)

def is_batch_sync() -> bool:
    return bool(getattr(_BATCH_SYNC_LOCAL, "activo", False))

def get_connection():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def init_db():
    """Crea las tablas necesarias si no existen y asegura soporte multi-atleta."""
    conn = get_connection()
    cursor = conn.cursor()

    # 1. Tabla de usuarios / atletas
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS usuarios (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre TEXT NOT NULL,
        alias TEXT UNIQUE NOT NULL,
        rol TEXT NOT NULL DEFAULT 'atleta',
        entrenador_id INTEGER,
        email TEXT,
        avatar TEXT DEFAULT '🏃',
        doc_plan_url TEXT,
        plataforma_principal TEXT DEFAULT 'garmin',
        activo INTEGER DEFAULT 1,
        fecha_creacion TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (entrenador_id) REFERENCES usuarios(id)
    )
    """)

    # Migración de columna de plataforma principal por atleta si no existiera
    try:
        cursor.execute("ALTER TABLE usuarios ADD COLUMN plataforma_principal TEXT DEFAULT 'garmin'")
    except Exception:
        pass

    # 2. Tabla de entrenamientos generales
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS entrenamientos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        usuario_id INTEGER DEFAULT 1,
        fecha TEXT NOT NULL,
        titulo TEXT,
        deporte TEXT DEFAULT 'running',
        distancia_km REAL,
        tiempo_total_s INTEGER,
        tiempo_formateado TEXT,
        ritmo_medio_minkm TEXT,
        fc_media INTEGER,
        fc_max INTEGER,
        cadencia_media INTEGER,
        calorias INTEGER,
        ubicacion TEXT,
        notas_entrenador TEXT,
        fit_hash TEXT,
        FOREIGN KEY (usuario_id) REFERENCES usuarios(id),
        UNIQUE(usuario_id, fit_hash)
    )
    """)

    # Comprobar si columna usuario_id ya existe en instalaciones previas
    cursor.execute("PRAGMA table_info(entrenamientos)")
    columns = [col[1] for col in cursor.fetchall()]
    if "usuario_id" not in columns:
        cursor.execute("ALTER TABLE entrenamientos ADD COLUMN usuario_id INTEGER DEFAULT 1")
        cursor.execute("UPDATE entrenamientos SET usuario_id = 1 WHERE usuario_id IS NULL")

    # Migración única de fit_hash UNIQUE global -> UNIQUE(usuario_id, fit_hash) para aislar entre atletas
    row_sql_e = cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='entrenamientos'").fetchone()
    if row_sql_e and row_sql_e[0] and "fit_hash TEXT UNIQUE" in row_sql_e[0]:
        cursor.execute("PRAGMA foreign_keys = OFF")
        cursor.execute("BEGIN TRANSACTION")
        cursor.execute("""
        CREATE TABLE entrenamientos_mig (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER DEFAULT 1,
            fecha TEXT NOT NULL,
            titulo TEXT,
            deporte TEXT DEFAULT 'running',
            distancia_km REAL,
            tiempo_total_s INTEGER,
            tiempo_formateado TEXT,
            ritmo_medio_minkm TEXT,
            fc_media INTEGER,
            fc_max INTEGER,
            cadencia_media INTEGER,
            calorias INTEGER,
            ubicacion TEXT,
            notas_entrenador TEXT,
            fit_hash TEXT,
            FOREIGN KEY (usuario_id) REFERENCES usuarios(id),
            UNIQUE(usuario_id, fit_hash)
        )
        """)
        cursor.execute("""
        INSERT INTO entrenamientos_mig (
            id, usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s,
            tiempo_formateado, ritmo_medio_minkm, fc_media, fc_max,
            cadencia_media, calorias, ubicacion, notas_entrenador, fit_hash
        )
        SELECT
            id, COALESCE(usuario_id, 1), fecha, titulo, deporte, distancia_km, tiempo_total_s,
            tiempo_formateado, ritmo_medio_minkm, fc_media, fc_max,
            cadencia_media, calorias, ubicacion, notas_entrenador, fit_hash
        FROM entrenamientos
        """)
        cursor.execute("DROP TABLE entrenamientos")
        cursor.execute("ALTER TABLE entrenamientos_mig RENAME TO entrenamientos")
        cursor.execute("COMMIT")
        cursor.execute("PRAGMA foreign_keys = ON")

    # 3. Tabla de laps / series detalladas
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS series_laps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entrenamiento_id INTEGER NOT NULL,
        lap_numero INTEGER NOT NULL,
        distancia_m REAL,
        tiempo_s REAL,
        tiempo_formateado TEXT,
        ritmo_minkm TEXT,
        fc_media INTEGER,
        fc_max INTEGER,
        cadencia INTEGER,
        tipo_intervalo TEXT DEFAULT 'serie',
        FOREIGN KEY (entrenamiento_id) REFERENCES entrenamientos(id) ON DELETE CASCADE
    )
    """)

    # 4. Tabla de parciales métricos kilómetro a kilómetro (estilo Strava)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS entrenamientos_splits_km (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entrenamiento_id INTEGER NOT NULL,
        km_numero INTEGER NOT NULL,
        etiqueta TEXT NOT NULL,
        distancia_m REAL NOT NULL,
        tiempo_s REAL NOT NULL,
        tiempo_formateado TEXT NOT NULL,
        ritmo_minkm TEXT NOT NULL,
        desnivel_m REAL DEFAULT 0.0,
        desviacion_ritmo_s REAL DEFAULT 0.0,
        fc_media INTEGER,
        fc_max INTEGER,
        cadencia INTEGER,
        FOREIGN KEY (entrenamiento_id) REFERENCES entrenamientos(id) ON DELETE CASCADE
    )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_splits_entrenamiento ON entrenamientos_splits_km(entrenamiento_id)")

    # 5. Tabla de sesiones de plataformas externas (para persistir tokens en Streamlit Cloud)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sesiones_plataformas (
        usuario_id INTEGER NOT NULL,
        plataforma TEXT NOT NULL,
        token_json TEXT NOT NULL,
        actualizado_en TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (usuario_id, plataforma)
    )
    """)

    # 6. Ajustes manuales de planificación por atleta (intercambios/reorganización de días sin alterar Google Docs)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS plan_ajustes_dias (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        usuario_id INTEGER NOT NULL,
        fecha TEXT NOT NULL,
        descripcion TEXT NOT NULL,
        titulo_sugerido TEXT NOT NULL,
        es_descanso INTEGER DEFAULT 0,
        es_series INTEGER DEFAULT 0,
        es_carrera INTEGER DEFAULT 0,
        nota_cambio TEXT DEFAULT '',
        actualizado_en TEXT DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE,
        UNIQUE(usuario_id, fecha)
    )
    """)

    # 7. Usuarios iniciales del Team Ardil si la tabla está vacía (Míster id=2 primero por FK entrenador_id)
    cursor.execute("SELECT COUNT(*) FROM usuarios")
    if cursor.fetchone()[0] == 0:
        usuarios_seed = [
            (2, 'Míster (Team Ardil)', 'mister', 'entrenador', None, 'mister@teamardil.com', 'TA', None, 'garmin'),
            (1, 'Salva Andreo', 'salva', 'admin', 2, 'salva@teamardil.com', 'SA', 'https://docs.google.com/document/d/1rUeBFG0vL3ZaOXP5nxQKOPA5MVtfr_NuQWOWZ51VodM/edit?usp=sharing', 'garmin'),
            (4, 'Jose Ángel', 'joseangel', 'atleta', 2, 'joseangel@teamardil.com', 'JA', 'https://docs.google.com/document/d/1FrB3aRO878XL7rPsc2T8oS4J-L3qIYemlldzFGnbuj4/edit?tab=t.0#heading=h.wfb0fq8xptvj', 'coros')
        ]
        cursor.executemany("""
        INSERT INTO usuarios (id, nombre, alias, rol, entrenador_id, email, avatar, doc_plan_url, plataforma_principal)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, usuarios_seed)

    # Solo inicializar URL por defecto si el atleta correspondiente aún no tiene planning asignado (nunca pisar por id=8)
    cursor.execute("""
    UPDATE usuarios
    SET doc_plan_url = 'https://docs.google.com/document/d/1FrB3aRO878XL7rPsc2T8oS4J-L3qIYemlldzFGnbuj4/edit?tab=t.0#heading=h.wfb0fq8xptvj'
    WHERE alias = 'joseangel' AND (doc_plan_url IS NULL OR doc_plan_url = '')
    """)
    cursor.execute("""
    UPDATE usuarios
    SET doc_plan_url = 'https://docs.google.com/document/d/1rUeBFG0vL3ZaOXP5nxQKOPA5MVtfr_NuQWOWZ51VodM/edit?usp=sharing'
    WHERE alias = 'salva' AND (doc_plan_url IS NULL OR doc_plan_url = '')
    """)

    conn.commit()
    conn.close()

# ==================== FUNCIONES DE GESTIÓN DE USUARIOS / ATLETAS ====================
def persistir_base_datos(commit_msg: str = "Actualización de base de datos [skip ci]") -> bool:
    """Sincroniza sporttracks.db con el repositorio de GitHub para persistencia permanente en Streamlit Cloud."""
    if os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("AUTO_SYNC_BATCH") == "1" or is_batch_sync():
        # En lotes automáticos o GitHub Actions se persiste una única vez al finalizar
        return True
    try:
        conn_chk = get_connection()
        conn_chk.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn_chk.close()
    except Exception:
        pass
    try:
        import sync_sporttracks
        return sync_sporttracks.sync_file("sporttracks.db", commit_msg=commit_msg, local_source_path=DB_PATH)
    except Exception as e:
        print(f"Aviso de sincronización remota de sporttracks.db: {e}")
        return False

def obtener_usuarios(filtro_rol: Optional[str] = None) -> List[Dict[str, Any]]:
    """Obtiene la lista de atletas o entrenadores."""
    conn = get_connection()
    cursor = conn.cursor()
    if filtro_rol:
        cursor.execute("SELECT * FROM usuarios WHERE rol = ? AND activo = 1 ORDER BY id ASC", (filtro_rol,))
    else:
        cursor.execute("SELECT * FROM usuarios WHERE activo = 1 ORDER BY id ASC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def obtener_usuario_por_id(usuario_id: int) -> Optional[Dict[str, Any]]:
    """Devuelve la información de perfil de un atleta."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM usuarios WHERE id = ?", (usuario_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def crear_o_actualizar_usuario(nombre: str, alias: str, rol: str = "atleta", entrenador_id: Optional[int] = 2,
                               email: str = "", avatar: str = "🏃", doc_plan_url: Optional[str] = None,
                               plataforma_principal: Optional[str] = None,
                               usuario_id: Optional[int] = None, sync_remoto: bool = True) -> int:
    """Crea un nuevo atleta o actualiza su perfil de forma segura y permanente, preservando siempre su enlace a Google Docs y su dispositivo principal."""
    conn = get_connection()
    cursor = conn.cursor()
    alias_clean = alias.lower().strip()
    limpiar_doc = isinstance(doc_plan_url, str) and doc_plan_url.strip() == ""
    doc_url_valida = doc_plan_url.strip() if (doc_plan_url and isinstance(doc_plan_url, str) and doc_plan_url.strip().startswith("http")) else None

    try:
        if usuario_id:
            if doc_url_valida or limpiar_doc:
                val_doc = doc_url_valida if doc_url_valida else None
                if plataforma_principal:
                    cursor.execute("""
                    UPDATE usuarios SET
                        nombre = ?, alias = ?, rol = ?, entrenador_id = ?,
                        email = ?, avatar = ?, doc_plan_url = ?, plataforma_principal = ?
                    WHERE id = ?
                    """, (nombre.strip(), alias_clean, rol, entrenador_id, email, avatar, val_doc, plataforma_principal.lower().strip(), usuario_id))
                else:
                    cursor.execute("""
                    UPDATE usuarios SET
                        nombre = ?, alias = ?, rol = ?, entrenador_id = ?,
                        email = ?, avatar = ?, doc_plan_url = ?
                    WHERE id = ?
                    """, (nombre.strip(), alias_clean, rol, entrenador_id, email, avatar, val_doc, usuario_id))
            else:
                if plataforma_principal:
                    cursor.execute("""
                    UPDATE usuarios SET
                        nombre = ?, alias = ?, rol = ?, entrenador_id = ?,
                        email = ?, avatar = ?, plataforma_principal = ?
                    WHERE id = ?
                    """, (nombre.strip(), alias_clean, rol, entrenador_id, email, avatar, plataforma_principal.lower().strip(), usuario_id))
                else:
                    cursor.execute("""
                    UPDATE usuarios SET
                        nombre = ?, alias = ?, rol = ?, entrenador_id = ?,
                        email = ?, avatar = ?
                    WHERE id = ?
                    """, (nombre.strip(), alias_clean, rol, entrenador_id, email, avatar, usuario_id))
            conn.commit()
            if sync_remoto:
                persistir_base_datos(f"Actualizado atleta '{nombre}' [skip ci]")
            return usuario_id

        # En alta nueva, rechazar cualquier colisión con un alias existente (evita secuestrar perfiles)
        cursor.execute("SELECT id FROM usuarios WHERE alias = ?", (alias_clean,))
        if cursor.fetchone():
            raise ValueError(f"El alias '{alias_clean}' ya está en uso por otro usuario.")

        plat_def = plataforma_principal.lower().strip() if plataforma_principal else ("coros" if "jose" in alias_clean else "garmin")
        cursor.execute("""
        INSERT INTO usuarios (nombre, alias, rol, entrenador_id, email, avatar, doc_plan_url, plataforma_principal)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (nombre.strip(), alias_clean, rol, entrenador_id, email, avatar, doc_url_valida, plat_def))
        conn.commit()
        uid = cursor.lastrowid
    finally:
        conn.close()

    if sync_remoto:
        persistir_base_datos(f"Alta permanente de atleta '{nombre}' [skip ci]")
    return uid

def guardar_sesion_plataforma(usuario_id: int, plataforma: str, token_data: Dict[str, Any]) -> bool:
    """Guarda tokens y sesión de plataformas externas en SQLite para que no se pierdan al reiniciar en la nube."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        token_str = json.dumps(token_data)
        cursor.execute("""
        INSERT INTO sesiones_plataformas (usuario_id, plataforma, token_json, actualizado_en)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(usuario_id, plataforma) DO UPDATE SET
            token_json = excluded.token_json,
            actualizado_en = excluded.actualizado_en
        """, (usuario_id, plataforma.lower().strip(), token_str, now_str))
        conn.commit()
        conn.close()
        persistir_base_datos(f"Sesión {plataforma} usuario {usuario_id} [skip ci]")
        return True
    except Exception as e:
        print(f"Error al guardar sesión {plataforma} en DB: {e}")
        return False

def obtener_sesion_plataforma(usuario_id: int, plataforma: str) -> Optional[Dict[str, Any]]:
    """Recupera la sesión guardada de una plataforma externa desde SQLite."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT token_json FROM sesiones_plataformas WHERE usuario_id = ? AND plataforma = ?", (usuario_id, plataforma.lower().strip()))
        row = cursor.fetchone()
        conn.close()
        if row and row[0]:
            return json.loads(row[0])
    except Exception as e:
        print(f"Error al obtener sesión {plataforma} de DB: {e}")
    return None

def eliminar_sesion_plataforma(usuario_id: int, plataforma: str) -> bool:
    """Elimina la sesión de una plataforma externa en SQLite."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM sesiones_plataformas WHERE usuario_id = ? AND plataforma = ?", (usuario_id, plataforma.lower().strip()))
        conn.commit()
        conn.close()
        persistir_base_datos(f"Cerrada sesión {plataforma} usuario {usuario_id} [skip ci]")
        return True
    except Exception as e:
        print(f"Error al eliminar sesión {plataforma} de DB: {e}")
        return False

def eliminar_usuario(usuario_id: int) -> bool:
    """Elimina un atleta (excepto Salva y el Míster), sus entrenos, laps, splits y sesiones/tokens."""
    if usuario_id in (1, 2):
        return False
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM series_laps WHERE entrenamiento_id IN (SELECT id FROM entrenamientos WHERE usuario_id = ?)", (usuario_id,))
        cursor.execute("DELETE FROM entrenamientos_splits_km WHERE entrenamiento_id IN (SELECT id FROM entrenamientos WHERE usuario_id = ?)", (usuario_id,))
        cursor.execute("DELETE FROM sesiones_plataformas WHERE usuario_id = ?", (usuario_id,))
        cursor.execute("DELETE FROM entrenamientos WHERE usuario_id = ?", (usuario_id,))
        cursor.execute("DELETE FROM usuarios WHERE id = ?", (usuario_id,))
        conn.commit()
    finally:
        conn.close()

    base_dir = os.path.dirname(__file__)
    for p_dir in [os.path.join(base_dir, ".garmin_tokens", f"u{usuario_id}")]:
        if os.path.isdir(p_dir):
            shutil.rmtree(p_dir, ignore_errors=True)
    for p_file in [
        os.path.join(base_dir, ".garmin_tokens", f"garmin_tokens_u{usuario_id}.json"),
        os.path.join(base_dir, ".coros_tokens", f"coros_tokens_u{usuario_id}.json"),
        os.path.join(base_dir, ".strava_tokens", f"strava_tokens_u{usuario_id}.json"),
    ]:
        if os.path.isfile(p_file):
            try:
                os.remove(p_file)
            except Exception:
                pass

    persistir_base_datos(f"Eliminado atleta id {usuario_id} [skip ci]")
    return True

def guardar_entrenamiento(datos_entreno: Dict[str, Any], laps: List[Dict[str, Any]], usuario_id: int = 1) -> Optional[int]:
    """Guarda un entrenamiento completo con sus vueltas/series para un atleta específico."""
    conn = get_connection()
    cursor = conn.cursor()

    try:
        f_hash = datos_entreno.get("fit_hash")
        fecha = datos_entreno.get("fecha")
        if f_hash:
            act_base_id = f_hash.split("_")[-1] if "_" in f_hash else ""
            pref = f_hash.split("_")[0] if "_" in f_hash else ""
            if pref in ("garmin", "coros", "strava") and act_base_id and len(act_base_id.strip()) >= 3:
                cursor.execute(
                    "SELECT id FROM entrenamientos WHERE usuario_id = ? AND fit_hash IN (?, ?, ?)",
                    (usuario_id, f_hash, f"{pref}_{act_base_id}", f"{pref}_connect_{act_base_id}")
                )
            else:
                cursor.execute(
                    "SELECT id FROM entrenamientos WHERE usuario_id = ? AND fit_hash = ?",
                    (usuario_id, f_hash)
                )
            if cursor.fetchone():
                return None
        elif fecha:
            cursor.execute("SELECT id FROM entrenamientos WHERE fecha = ? AND usuario_id = ?", (fecha, usuario_id))
            if cursor.fetchone():
                return None

        cursor.execute("""
        INSERT INTO entrenamientos (
            usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s,
            tiempo_formateado, ritmo_medio_minkm, fc_media, fc_max,
            cadencia_media, calorias, ubicacion, notas_entrenador, fit_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            usuario_id,
            datos_entreno.get("fecha"),
            datos_entreno.get("titulo", "Entrenamiento"),
            datos_entreno.get("deporte", "running"),
            datos_entreno.get("distancia_km", 0.0),
            datos_entreno.get("tiempo_total_s", 0),
            datos_entreno.get("tiempo_formateado", "00:00"),
            datos_entreno.get("ritmo_medio_minkm", "--:--"),
            datos_entreno.get("fc_media"),
            datos_entreno.get("fc_max"),
            datos_entreno.get("cadencia_media"),
            datos_entreno.get("calorias"),
            datos_entreno.get("ubicacion", ""),
            datos_entreno.get("notas_entrenador", ""),
            datos_entreno.get("fit_hash")
        ))
        entrenamiento_id = cursor.lastrowid

        for lap in laps:
            cursor.execute("""
            INSERT INTO series_laps (
                entrenamiento_id, lap_numero, distancia_m, tiempo_s,
                tiempo_formateado, ritmo_minkm, fc_media, fc_max,
                cadencia, tipo_intervalo
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entrenamiento_id,
                lap.get("lap_numero", 1),
                lap.get("distancia_m", 0.0),
                lap.get("tiempo_s", 0.0),
                lap.get("tiempo_formateado", "00:00"),
                lap.get("ritmo_minkm", "--:--"),
                lap.get("fc_media"),
                lap.get("fc_max"),
                lap.get("cadencia"),
                lap.get("tipo_intervalo", "serie")
            ))

        conn.commit()
        return entrenamiento_id
    except sqlite3.IntegrityError:
        # Ya existía (mismo fit_hash)
        return None
    finally:
        conn.close()

def obtener_resumen_estadisticas(usuario_id: Optional[int] = None) -> Dict[str, Any]:
    """Obtiene totales para mostrar métricas clave de un atleta o globales."""
    conn = get_connection()
    cursor = conn.cursor()
    
    where_sql = "WHERE usuario_id = ?" if usuario_id is not None else ""
    params = (usuario_id,) if usuario_id is not None else ()

    cursor.execute(f"SELECT COUNT(*) as total_entrenos, IFNULL(SUM(distancia_km), 0) as total_km FROM entrenamientos {where_sql}", params)
    row = cursor.fetchone()
    total_entrenos = row["total_entrenos"]
    total_km = round(row["total_km"], 1)

    if usuario_id is not None:
        cursor.execute("""
            SELECT COUNT(*) as total_series 
            FROM series_laps s
            JOIN entrenamientos e ON s.entrenamiento_id = e.id
            WHERE e.usuario_id = ?
        """, (usuario_id,))
    else:
        cursor.execute("SELECT COUNT(*) as total_series FROM series_laps")
    total_series = cursor.fetchone()["total_series"]

    conn.close()
    return {
        "total_entrenos": total_entrenos,
        "total_km": total_km,
        "total_series": total_series
    }

def ejecutar_consulta_sql(query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    """Ejecuta una consulta SQL de solo lectura para el asistente IA o vistas."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(query, params)
        rows = [dict(row) for row in cursor.fetchall()]
        return rows
    except Exception as e:
        return [{"error": str(e)}]
    finally:
        conn.close()

def ejecutar_actualizacion_sql(query: str, params: tuple = ()) -> int:
    """Ejecuta una sentencia UPDATE/DELETE confirmando la transacción con commit()."""
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        return cursor.rowcount
    finally:
        conn.close()

def obtener_records_personales(usuario_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Calcula y devuelve las mejores marcas históricas en distancias clave de un atleta (atletismo/running)."""
    conn = get_connection()
    cursor = conn.cursor()
    records = []

    u_filter_series = "AND e.usuario_id = ?" if usuario_id is not None else ""
    u_filter_entrenos = "AND usuario_id = ?" if usuario_id is not None else ""

    filtro_deporte_series = """
        AND (e.deporte IN ('running', 'track_running', 'trail_running') OR e.deporte IS NULL)
        AND e.titulo NOT LIKE '%Piscina%' AND e.titulo NOT LIKE '%Natación%' AND e.titulo NOT LIKE '%Natacion%'
        AND e.titulo NOT LIKE '%Ciclismo%' AND e.titulo NOT LIKE '%Bici%' AND e.titulo NOT LIKE '%Bike%'
        AND e.titulo NOT LIKE '%Caminata%' AND e.titulo NOT LIKE '%Andar%'
    """

    filtro_deporte_carrera = """
        AND (deporte IN ('running', 'track_running', 'trail_running') OR deporte IS NULL)
        AND titulo NOT LIKE '%Piscina%' AND titulo NOT LIKE '%Natación%' AND titulo NOT LIKE '%Natacion%'
        AND titulo NOT LIKE '%Ciclismo%' AND titulo NOT LIKE '%Bici%' AND titulo NOT LIKE '%Bike%'
        AND titulo NOT LIKE '%Caminata%' AND titulo NOT LIKE '%Andar%'
    """

    # 1. Series en pista / intervalos (con tiempo mínimo realista para descartar errores GPS y soporte para tests de 1 vuelta)
    intervalos = [
        ("400m (Serie)", 380, 430, "s.distancia_m BETWEEN 380 AND 430 AND s.tiempo_s >= 40"),
        ("1.000m (Serie)", 950, 1050, "s.distancia_m BETWEEN 950 AND 1050 AND s.tiempo_s >= 140"),
        ("2.000m (Serie)", 1900, 2100, "s.distancia_m BETWEEN 1900 AND 2100 AND s.tiempo_s >= 300"),
    ]
    for nombre, _, _, condicion in intervalos:
        query = f"""
            SELECT '{nombre}' as categoria, s.tiempo_formateado as marca, s.ritmo_minkm as ritmo,
                   e.fecha, e.titulo, s.fc_media, s.tiempo_s
            FROM series_laps s
            JOIN entrenamientos e ON s.entrenamiento_id = e.id
            WHERE {condicion}
              {filtro_deporte_series}
              AND (s.tipo_intervalo IS NULL OR s.tipo_intervalo NOT IN ('calentamiento', 'enfriamiento', 'recuperacion'))
              {u_filter_series}
            ORDER BY s.tiempo_s ASC
            LIMIT 1
        """
        params = (usuario_id,) if usuario_id is not None else ()
        cursor.execute(query, params)
        row = cursor.fetchone()
        if row:
            records.append(dict(row))

    # Si no se encontró marca de 1.000m en series_laps, buscar en parciales km reales si existen
    categorias_presentes = [r["categoria"] for r in records]
    if "1.000m (Serie)" not in categorias_presentes:
        query_split_1k = f"""
            SELECT '1.000m (Mejor Km)' as categoria, esk.tiempo_formateado as marca, esk.ritmo_minkm as ritmo,
                   e.fecha, e.titulo, esk.fc_media, esk.tiempo_s
            FROM entrenamientos_splits_km esk
            JOIN entrenamientos e ON esk.entrenamiento_id = e.id
            WHERE esk.distancia_m BETWEEN 950 AND 1050 AND esk.tiempo_s > 140
              {filtro_deporte_series}
              {u_filter_series}
            ORDER BY esk.tiempo_s ASC
            LIMIT 1
        """
        params_split = (usuario_id,) if usuario_id is not None else ()
        cursor.execute(query_split_1k, params_split)
        row_split = cursor.fetchone()
        if row_split:
            records.append(dict(row_split))

    # 2. Distancias estándar en entrenamientos / competiciones
    distancias_carrera = [
        ("5K", 4.9, 5.4),
        ("10K", 9.8, 10.5),
        ("Media Maratón (21.1k)", 20.8, 22.0),
        ("Maratón (42.2k)", 41.5, 43.5)
    ]
    for nombre, d_min, d_max in distancias_carrera:
        query = f"""
            SELECT ? as categoria, tiempo_formateado as marca, ritmo_medio_minkm as ritmo,
                   fecha, titulo, fc_media, tiempo_total_s as tiempo_s
            FROM entrenamientos
            WHERE distancia_km BETWEEN ? AND ? AND tiempo_total_s > 0
              {filtro_deporte_carrera}
              {u_filter_entrenos}
            ORDER BY tiempo_total_s ASC
            LIMIT 1
        """
        params = (nombre, d_min, d_max, usuario_id) if usuario_id is not None else (nombre, d_min, d_max)
        cursor.execute(query, params)
        row = cursor.fetchone()
        if row:
            records.append(dict(row))

    # 3. Sesión más larga (tirada ultra o fondo)
    query_larga = f"""
        SELECT 'Tirada más larga' as categoria,
               PRINTF('%.2f km', distancia_km) as marca,
               ritmo_medio_minkm as ritmo,
               fecha, titulo, fc_media, tiempo_total_s as tiempo_s
        FROM entrenamientos
        WHERE 1=1
          {filtro_deporte_carrera}
          {u_filter_entrenos}
        ORDER BY distancia_km DESC
        LIMIT 1
    """
    params_larga = (usuario_id,) if usuario_id is not None else ()
    cursor.execute(query_larga, params_larga)
    row = cursor.fetchone()
    if row:
        records.append(dict(row))

    conn.close()
    return records

def obtener_volumen_anual(usuario_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Calcula el resumen de kms y sesiones por año de un atleta."""
    conn = get_connection()
    cursor = conn.cursor()
    u_sql = "AND usuario_id = ?" if usuario_id is not None else ""
    params = (usuario_id,) if usuario_id is not None else ()
    cursor.execute(f"""
        SELECT strftime('%Y', fecha) as anio,
               COUNT(*) as sesiones,
               ROUND(SUM(distancia_km), 1) as total_km,
               ROUND(AVG(distancia_km), 2) as media_km
        FROM entrenamientos
        WHERE distancia_km > 0 {u_sql}
        GROUP BY anio
        ORDER BY anio DESC
    """, params)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def obtener_volumen_mensual(usuario_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Calcula kms y sesiones agrupados por mes de un atleta."""
    conn = get_connection()
    cursor = conn.cursor()
    u_sql = "AND usuario_id = ?" if usuario_id is not None else ""
    params = (usuario_id,) if usuario_id is not None else ()
    cursor.execute(f"""
        SELECT strftime('%Y-%m', fecha) as mes,
               COUNT(*) as sesiones,
               ROUND(SUM(distancia_km), 1) as total_km
        FROM entrenamientos
        WHERE distancia_km > 0 {u_sql}
        GROUP BY mes
        ORDER BY mes ASC
    """, params)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def obtener_volumen_semanal(usuario_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Calcula kms y sesiones agrupados por semana (ISO week) de un atleta."""
    conn = get_connection()
    cursor = conn.cursor()
    u_sql = "AND usuario_id = ?" if usuario_id is not None else ""
    params = (usuario_id,) if usuario_id is not None else ()
    cursor.execute(f"""
        SELECT strftime('%Y-W%W', fecha) as semana,
               COUNT(*) as sesiones,
               ROUND(SUM(distancia_km), 1) as total_km
        FROM entrenamientos
        WHERE distancia_km > 0 {u_sql}
        GROUP BY semana
        ORDER BY semana ASC
    """, params)
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def obtener_detalle_entrenamiento(entrenamiento_id: int) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Obtiene la cabecera completa de un entrenamiento y todos sus laps/series."""
    conn = get_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM entrenamientos WHERE id = ?", (entrenamiento_id,))
    row_entreno = cursor.fetchone()
    entreno = dict(row_entreno) if row_entreno else None

    cursor.execute("""
        SELECT * FROM series_laps
        WHERE entrenamiento_id = ?
        ORDER BY lap_numero ASC
    """, (entrenamiento_id,))
    laps = [dict(r) for r in cursor.fetchall()]

    conn.close()
    return entreno, laps

def clasificar_vueltas_sesion(laps: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Clasifica de forma inteligente cada vuelta distinguiendo:
    - Calentamiento
    - Series activas (Serie #1, #2...)
    - Recuperaciones entre series (pausas de 1', trote suave)
    - Enfriamiento
    """
    total = len(laps)
    resultado = []
    num_serie = 1
    num_recup = 0
    series_distancias = []
    calentamiento_km = 0.0
    enfriamiento_km = 0.0

    # Ritmo mínimo (más rápido en s/km) de entre las vueltas significativas para detectar calentamientos/enfriamientos en sesiones de 3 tramos (p.ej. Calentamiento + Test 2k + Enfriamiento)
    ritmos_s_km = [
        float(l.get("tiempo_s") or 0.0) / (float(l.get("distancia_m") or 0.0) / 1000.0)
        for l in laps
        if float(l.get("distancia_m") or 0.0) >= 150 and float(l.get("tiempo_s") or 0.0) > 0
    ]
    min_ritmo_s_km = min(ritmos_s_km) if ritmos_s_km else 0.0

    for i, lap in enumerate(laps):
        item = dict(lap)
        dist = float(lap.get("distancia_m") or 0.0)
        t_s = float(lap.get("tiempo_s") or 0.0)
        ritmo = str(lap.get("ritmo_minkm") or "")
        pace_s_km = (t_s / (dist / 1000.0)) if (dist > 0 and t_s > 0) else 0.0
        es_lento_vs_rapida = (min_ritmo_s_km > 0 and pace_s_km - min_ritmo_s_km >= 25.0)
        es_ritmo_lento = (pace_s_km >= 280.0) if pace_s_km > 0 else any(ritmo.startswith(p) for p in ["4:4", "4:5", "5:", "6:", "7:", "8:", "9:", "10:", "11:", "12:", "13:", "14:", "15:", "16:", "17:", "18:", "19:", "20:", "25:", "30:", "--"])

        # 1. Calentamiento: primer lap largo (> 1200m) o bloques iniciales suaves (>= 800m y >= 25 s/km más lentos que la serie rápida)
        if (i == 0 and dist >= 1200 and (total > 3 or (total == 3 and es_lento_vs_rapida))) or (
            total > 3 and i < total - 1 and num_serie == 1 and num_recup == 0 and dist >= 800 and es_ritmo_lento and es_lento_vs_rapida
        ):
            item["tipo_clasificado"] = "Calentamiento"
            calentamiento_km = round(calentamiento_km + dist / 1000.0, 2)
        # 2. Enfriamiento: último lap largo (> 1000m)
        elif i == total - 1 and dist >= 1000 and (total > 3 or (total == 3 and es_lento_vs_rapida)):
            item["tipo_clasificado"] = "Enfriamiento"
            enfriamiento_km = round(dist / 1000.0, 2)
        # 3. Recuperación: descanso parado (< 120m), trote suave significativamente más lento que la serie rápida o pausas muy lentas
        else:
            if (
                dist < 120
                or (dist < 380 and es_ritmo_lento and (es_lento_vs_rapida or total <= 2 or pace_s_km >= 360.0))
                or (dist <= 450 and es_ritmo_lento and es_lento_vs_rapida)
                or (t_s <= 300 and pace_s_km >= 600.0)
                or (t_s <= 300 and any(k in ritmo for k in ["10:", "11:", "12:", "15:", "20:", "25:", "30:", "--"]))
            ):
                item["tipo_clasificado"] = "Recuperación"
                num_recup += 1
            # 4. Serie principal (incluyendo series rápidas de 200m y 300m)
            else:
                item["tipo_clasificado"] = f"Serie #{num_serie}"
                num_serie += 1
                series_distancias.append(dist)

        resultado.append(item)

    dist_media_serie = round(sum(series_distancias) / max(1, len(series_distancias))) if series_distancias else 0

    resumen = {
        "num_series": num_serie - 1,
        "distancia_aprox": dist_media_serie,
        "num_recuperaciones": num_recup,
        "calentamiento_km": calentamiento_km,
        "enfriamiento_km": enfriamiento_km
    }
    return resultado, resumen

def calcular_splits_km(distancia_km: float, tiempo_total_s: float, laps: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """
    Calcula los parciales métricos kilómetro a kilómetro (estilo Strava)
    a partir de la distancia total, tiempo total y los laps registrados.
    """
    total_m = float(distancia_km or 0.0) * 1000.0
    total_s = float(tiempo_total_s or 0.0)
    if total_m <= 0 or total_s <= 0:
        return []

    ritmo_medio_seg_km = total_s / (total_m / 1000.0)

    laps = laps or []
    cum_pts = [(0.0, 0.0, None, None, None)]  # (dist_m, time_s, fc_media, fc_max, cadencia)
    cur_d = 0.0
    cur_t = 0.0
    for l in laps:
        d = float(l.get("distancia_m") or 0.0)
        t = float(l.get("tiempo_s") or 0.0)
        cur_d += d
        cur_t += t
        cum_pts.append((cur_d, cur_t, l.get("fc_media"), l.get("fc_max"), l.get("cadencia")))

    # Si no hay laps o cubren menos del 40% del recorrido, repartir linealmente por distancia total
    if cur_d < total_m * 0.4:
        cum_pts = [(0.0, 0.0, None, None, None), (total_m, total_s, None, None, None)]
    elif cur_d < total_m - 50 and total_s > cur_t:
        cum_pts.append((total_m, total_s, None, None, None))

    def time_and_stats_at(target_d):
        for i in range(1, len(cum_pts)):
            d0, t0, hr0, hrmax0, cad0 = cum_pts[i - 1]
            d1, t1, hr1, hrmax1, cad1 = cum_pts[i]
            if d0 <= target_d <= d1:
                frac = (target_d - d0) / (d1 - d0) if d1 > d0 else 0
                t = t0 + frac * (t1 - t0)
                hr = hr1 if hr1 is not None else hr0
                hrmax = hrmax1 if hrmax1 is not None else hrmax0
                cad = cad1 if cad1 is not None else cad0
                return t, hr, hrmax, cad
        return cum_pts[-1][1], cum_pts[-1][2], cum_pts[-1][3], cum_pts[-1][4]

    max_dist = max(total_m, cum_pts[-1][0])
    num_kms = int(max_dist // 1000)
    resto_m = max_dist % 1000

    def seg_a_fmt(s_val):
        s_int = int(round(s_val))
        h = s_int // 3600
        m = (s_int % 3600) // 60
        sec = s_int % 60
        if h > 0:
            return f"{h}:{m:02d}:{sec:02d}"
        return f"{m:02d}:{sec:02d}"

    def calc_ritmo_fmt(dist_m, dur_s):
        if dist_m <= 0 or dur_s <= 0:
            return "--:--"
        min_km = (dur_s / 60.0) / (dist_m / 1000.0)
        m = int(min_km)
        s = int(round((min_km - m) * 60))
        if s >= 60:
            m += 1
            s = 0
        return f"{m}:{s:02d}"

    splits = []
    prev_t = 0.0
    for k in range(1, num_kms + 1):
        target_d = k * 1000.0
        tk, hr, hrmax, cad = time_and_stats_at(target_d)
        dur = max(1.0, tk - prev_t)
        prev_t = tk
        diff_s = dur - ritmo_medio_seg_km
        splits.append({
            "split_numero": k,
            "etiqueta": f"Km {k}",
            "distancia_m": 1000.0,
            "tiempo_s": round(dur, 1),
            "tiempo_formateado": seg_a_fmt(dur),
            "ritmo_minkm": calc_ritmo_fmt(1000.0, dur),
            "desviacion_ritmo_s": round(diff_s, 1),
            "fc_media": int(round(hr)) if hr else None,
            "fc_max": int(round(hrmax)) if hrmax else None,
            "cadencia": int(round(cad)) if cad else None
        })

    if resto_m >= 50:
        dur = max(1.0, cum_pts[-1][1] - prev_t)
        pace_s = dur / (resto_m / 1000.0)
        diff_s = pace_s - ritmo_medio_seg_km
        splits.append({
            "split_numero": num_kms + 1,
            "etiqueta": f"Km {num_kms+1} ({int(round(resto_m))}m)",
            "distancia_m": round(resto_m, 1),
            "tiempo_s": round(dur, 1),
            "tiempo_formateado": seg_a_fmt(dur),
            "ritmo_minkm": calc_ritmo_fmt(resto_m, dur),
            "desviacion_ritmo_s": round(diff_s, 1),
            "fc_media": int(round(cum_pts[-1][2])) if cum_pts[-1][2] else None,
            "fc_max": int(round(cum_pts[-1][3])) if cum_pts[-1][3] else None,
            "cadencia": int(round(cum_pts[-1][4])) if cum_pts[-1][4] else None
        })

    return splits

def guardar_splits_km(entrenamiento_id: int, splits: List[Dict[str, Any]]):
    """Guarda o actualiza los parciales métricos kilómetro a kilómetro en la base de datos."""
    if not splits:
        return
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("DELETE FROM entrenamientos_splits_km WHERE entrenamiento_id = ?", (entrenamiento_id,))
        for s in splits:
            cursor.execute("""
            INSERT INTO entrenamientos_splits_km (
                entrenamiento_id, km_numero, etiqueta, distancia_m, tiempo_s,
                tiempo_formateado, ritmo_minkm, desnivel_m, desviacion_ritmo_s,
                fc_media, fc_max, cadencia
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                entrenamiento_id,
                int(s.get("km_numero") or s.get("split_numero") or 1),
                s.get("etiqueta") or f"Km {s.get('km_numero', 1)}",
                float(s.get("distancia_m") or 1000.0),
                float(s.get("tiempo_s") or 0.0),
                s.get("tiempo_formateado") or "00:00",
                s.get("ritmo_minkm") or "--:--",
                float(s.get("desnivel_m") or 0.0),
                float(s.get("desviacion_ritmo_s") or 0.0),
                s.get("fc_media"),
                s.get("fc_max"),
                s.get("cadencia")
            ))
        conn.commit()
    except Exception as e:
        print(f"Error al guardar splits km en DB: {e}")
    finally:
        conn.close()

def obtener_splits_km(entrenamiento_id: int) -> List[Dict[str, Any]]:
    """Recupera los parciales métricos reales km a km almacenados para un entrenamiento."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT * FROM entrenamientos_splits_km
            WHERE entrenamiento_id = ?
            ORDER BY km_numero ASC
        """, (entrenamiento_id,))
        filas = [dict(r) for r in cursor.fetchall()]
        return filas
    except Exception as e:
        print(f"Error al obtener splits km de DB: {e}")
        return []
    finally:
        conn.close()

def obtener_resumen_equipo(entrenador_id: Optional[int] = None) -> Dict[str, Any]:
    """Obtiene el estado general de todos los atletas asignados a un entrenador."""
    conn = get_connection()
    cursor = conn.cursor()

    # Incluir a todos los atletas y a Salva, excluyendo únicamente al perfil Míster (id 2)
    cursor.execute("""
        SELECT * FROM usuarios 
        WHERE (rol IN ('atleta', 'admin') OR id = 1 OR alias = 'salva')
          AND id != 2 
          AND (activo = 1 OR activo IS NULL)
        ORDER BY CASE WHEN id = 1 THEN 0 ELSE 1 END, nombre ASC
    """)

    atletas = [dict(r) for r in cursor.fetchall()]
    hoy = date.today()
    hoy_str = hoy.strftime("%Y-%m-%d")
    lunes_actual = (hoy - timedelta(days=hoy.weekday())).strftime("%Y-%m-%d")

    total_km_equipo = 0.0
    total_entrenos_equipo = 0
    atletas_entrenados_hoy = 0

    for a in atletas:
        uid = a["id"]
        cursor.execute("SELECT COUNT(*), SUM(distancia_km) FROM entrenamientos WHERE usuario_id = ?", (uid,))
        r_stats = cursor.fetchone()
        a["total_entrenos"] = r_stats[0] or 0
        a["total_km"] = round(r_stats[1] or 0.0, 1)

        total_km_equipo += (r_stats[1] or 0.0)
        total_entrenos_equipo += (r_stats[0] or 0)

        cursor.execute("SELECT SUM(distancia_km), COUNT(*) FROM entrenamientos WHERE usuario_id = ? AND fecha >= ?", (uid, lunes_actual))
        r_sem = cursor.fetchone()
        a["km_semana"] = round(r_sem[0] or 0.0, 1)
        a["entrenos_semana"] = r_sem[1] or 0

        # Entreno realizado hoy
        cursor.execute("""
            SELECT id, fecha, titulo, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, ubicacion, fc_media, fit_hash
            FROM entrenamientos
            WHERE usuario_id = ? AND fecha LIKE ?
            ORDER BY fecha DESC LIMIT 1
        """, (uid, f"{hoy_str}%"))
        r_hoy = cursor.fetchone()
        if r_hoy:
            f_hash = (r_hoy["fit_hash"] or "").lower()
            orig = "COROS" if "coros" in f_hash else ("Garmin" if "garmin" in f_hash else ("Strava" if "strava" in f_hash else "GPS"))
            a["entreno_hoy"] = {
                "id": r_hoy["id"],
                "hecho": True,
                "hora": r_hoy["fecha"][11:16] if len(r_hoy["fecha"]) >= 16 else "",
                "fecha": r_hoy["fecha"],
                "titulo": r_hoy["titulo"],
                "km": r_hoy["distancia_km"],
                "tiempo": r_hoy["tiempo_formateado"],
                "ritmo": r_hoy["ritmo_medio_minkm"],
                "fc": r_hoy["fc_media"],
                "ubicacion": r_hoy["ubicacion"] or "",
                "origen": orig
            }
            atletas_entrenados_hoy += 1
        else:
            a["entreno_hoy"] = None

        # Último entreno histórico
        cursor.execute("""
            SELECT id, fecha, titulo, distancia_km, tiempo_formateado, ritmo_medio_minkm, fit_hash
            FROM entrenamientos
            WHERE usuario_id = ?
            ORDER BY fecha DESC LIMIT 1
        """, (uid,))
        r_ult = cursor.fetchone()
        if r_ult:
            f_hash = (r_ult["fit_hash"] or "").lower()
            orig = "COROS" if "coros" in f_hash else ("Garmin" if "garmin" in f_hash else ("Strava" if "strava" in f_hash else "GPS"))
            a["ultimo_fecha"] = r_ult["fecha"][:10]
            a["ultimo_hora"] = r_ult["fecha"][11:16] if len(r_ult["fecha"]) >= 16 else ""
            a["ultimo_titulo"] = r_ult["titulo"]
            a["ultimo_km"] = r_ult["distancia_km"]
            a["ultimo_ritmo"] = r_ult["ritmo_medio_minkm"]
            a["ultimo_tiempo"] = r_ult["tiempo_formateado"]
            a["ultimo_origen"] = orig
        else:
            a["ultimo_fecha"] = None
            a["ultimo_hora"] = None
            a["ultimo_titulo"] = None
            a["ultimo_km"] = None
            a["ultimo_ritmo"] = None
            a["ultimo_tiempo"] = None
            a["ultimo_origen"] = None

        # Inicializar campo plan_hoy (se resuelve tras cerrar la conexión SQLite para no bloquear la BD con HTTP)
        a["plan_hoy"] = None

        # Plataformas conectadas
        plataformas = []
        try:
            import coros_sync
            if coros_sync.obtener_tokens_guardados(usuario_id=uid) is not None:
                plataformas.append("COROS")
        except Exception:
            pass
        try:
            token_dir_g = os.path.join(os.path.dirname(__file__), ".garmin_tokens")
            if (
                (uid == 1 and os.path.isfile(os.path.join(token_dir_g, "garmin_tokens.json")))
                or os.path.isfile(os.path.join(token_dir_g, f"u{uid}", "garmin_tokens.json"))
                or os.path.isfile(os.path.join(token_dir_g, f"garmin_tokens_u{uid}.json"))
                or (obtener_sesion_plataforma(uid, "garmin") is not None)
            ):
                plataformas.append("Garmin")
        except Exception:
            pass
        try:
            import strava_sync
            if strava_sync.obtener_tokens_strava(usuario_id=uid) is not None:
                plataformas.append("Strava")
        except Exception:
            pass
        if not plataformas:
            plat_p = a.get("plataforma_principal")
            if plat_p:
                plataformas.append("COROS" if plat_p.lower() == "coros" else ("Garmin" if plat_p.lower() == "garmin" else plat_p.capitalize()))
        a["plataformas"] = plataformas

    conn.close()

    # Plan previsto para hoy (100% independiente para cada atleta, fuera de la conexión SQLite)
    for a in atletas:
        doc_url = a.get("doc_plan_url")
        if not doc_url:
            continue
        try:
            import plan_entrenador
            p_dias = plan_entrenador.descargar_plan_entrenador(doc_url)
            p_dias = plan_entrenador.aplicar_ajustes_usuario(p_dias, usuario_id=a["id"])
            for p in p_dias:
                if p.get("fecha") == hoy_str:
                    a["plan_hoy"] = {
                        "descripcion": p.get("descripcion", ""),
                        "titulo": p.get("titulo_sugerido", p.get("descripcion", "")),
                        "es_descanso": p.get("es_descanso", False),
                        "es_series": p.get("es_series", False)
                    }
                    break
        except Exception:
            pass

    return {
        "total_atletas": len(atletas),
        "entrenados_hoy": atletas_entrenados_hoy,
        "pendientes_hoy": len(atletas) - atletas_entrenados_hoy,
        "total_entrenos_equipo": total_entrenos_equipo,
        "total_km_equipo": round(total_km_equipo, 1),
        "atletas": atletas
    }

def obtener_ajustes_plan_usuario(usuario_id: int) -> Dict[str, Dict[str, Any]]:
    """Devuelve los ajustes manuales de días guardados para un atleta, indexados por fecha YYYY-MM-DD."""
    conn = None
    try:
        conn = get_connection()
        rows = conn.execute(
            """
            SELECT fecha, descripcion, titulo_sugerido, es_descanso, es_series, es_carrera, nota_cambio
            FROM plan_ajustes_dias
            WHERE usuario_id = ?
            """,
            (usuario_id,),
        ).fetchall()
        return {r["fecha"]: dict(r) for r in rows}
    except Exception:
        return {}
    finally:
        if conn is not None:
            conn.close()


def guardar_ajustes_plan_dias(usuario_id: int, ajustes: List[Dict[str, Any]]) -> int:
    """Guarda o actualiza ajustes manuales por fecha para un atleta aislado por usuario_id."""
    if not ajustes:
        return 0
    conn = get_connection()
    try:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS plan_ajustes_dias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL,
            fecha TEXT NOT NULL,
            descripcion TEXT NOT NULL,
            titulo_sugerido TEXT NOT NULL,
            es_descanso INTEGER DEFAULT 0,
            es_series INTEGER DEFAULT 0,
            es_carrera INTEGER DEFAULT 0,
            nota_cambio TEXT DEFAULT '',
            actualizado_en TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (usuario_id) REFERENCES usuarios(id) ON DELETE CASCADE,
            UNIQUE(usuario_id, fecha)
        )
        """)
        for aj in ajustes:
            conn.execute(
                """
                INSERT INTO plan_ajustes_dias
                    (usuario_id, fecha, descripcion, titulo_sugerido, es_descanso, es_series, es_carrera, nota_cambio, actualizado_en)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(usuario_id, fecha) DO UPDATE SET
                    descripcion = excluded.descripcion,
                    titulo_sugerido = excluded.titulo_sugerido,
                    es_descanso = excluded.es_descanso,
                    es_series = excluded.es_series,
                    es_carrera = excluded.es_carrera,
                    nota_cambio = excluded.nota_cambio,
                    actualizado_en = CURRENT_TIMESTAMP
                """,
                (
                    usuario_id,
                    aj["fecha"],
                    aj.get("descripcion", ""),
                    aj.get("titulo_sugerido", ""),
                    1 if aj.get("es_descanso") else 0,
                    1 if aj.get("es_series") else 0,
                    1 if aj.get("es_carrera") else 0,
                    aj.get("nota_cambio", "") or "",
                ),
            )
        conn.commit()
        return len(ajustes)
    finally:
        conn.close()


def eliminar_ajustes_plan_fechas(usuario_id: int, fechas: List[str]) -> int:
    """Elimina los ajustes manuales de unas fechas concretas para restaurar el orden del Google Doc."""
    if not fechas:
        return 0
    conn = None
    try:
        conn = get_connection()
        placeholders = ",".join("?" * len(fechas))
        cur = conn.execute(
            f"DELETE FROM plan_ajustes_dias WHERE usuario_id = ? AND fecha IN ({placeholders})",
            tuple([usuario_id] + list(fechas)),
        )
        eliminados = cur.rowcount
        conn.commit()
        return eliminados
    except Exception:
        return 0
    finally:
        if conn is not None:
            conn.close()


def obtener_ultimos_entrenos_equipo(limite: int = 15) -> List[Dict[str, Any]]:
    """Devuelve las últimas actividades de todos los atletas para el feed del Míster."""
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT e.id, e.fecha, e.titulo, e.distancia_km, e.tiempo_formateado, e.ritmo_medio_minkm, e.fc_media,
               u.nombre as atleta_nombre, u.avatar as atleta_avatar, u.id as usuario_id
        FROM entrenamientos e
        JOIN usuarios u ON e.usuario_id = u.id
        WHERE u.rol = 'atleta'
        ORDER BY e.fecha DESC
        LIMIT ?
    """, (limite,))
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

if __name__ == "__main__":
    init_db()
    print("Base de datos SportTracks inicializada correctamente.")
