"""
Batería de pruebas anti-regresiones en modo SOLO LECTURA para SportTracks AI (Team Ardil).
Verifica que ningún error ya solucionado vuelva a producirse, sin modificar sporttracks.db,
sin realizar peticiones de red a Garmin/COROS/Strava y sin ejecutar la interfaz de Streamlit.
"""
import ast
import os
import py_compile
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APP_PATH = os.path.join(BASE_DIR, "app.py")


def _leer_archivo(nombre: str) -> str:
    ruta = os.path.join(BASE_DIR, nombre)
    with open(ruta, "r", encoding="utf-8") as f:
        return f.read()


def _extraer_funcion_app(nombre_func: str, extras_ns: dict = None):
    """Extrae una función pura de app.py via AST sin ejecutar Streamlit."""
    src = _leer_archivo("app.py")
    tree = ast.parse(src, filename=APP_PATH)
    nodos = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == nombre_func]
    assert len(nodos) == 1, f"No se encontró la función '{nombre_func}' en app.py"
    ns = {"re": re, "os": os, "datetime": datetime, "timedelta": timedelta}
    if extras_ns:
        ns.update(extras_ns)
    mod = ast.Module(body=nodos, type_ignores=[])
    ast.fix_missing_locations(mod)
    exec(compile(mod, APP_PATH, "exec"), ns)
    return ns[nombre_func], src, tree


def test_01_sintaxis_modulos():
    criticos = [
        "app.py",
        "database.py",
        "garmin_sync.py",
        "coros_sync.py",
        "strava_sync.py",
        "plan_entrenador.py",
        "auto_sync_runner.py",
        "consultas_ai.py",
        "sync_sporttracks.py",
    ]
    for nombre in criticos:
        ruta = os.path.join(BASE_DIR, nombre)
        assert os.path.isfile(ruta), f"Falta archivo crítico: {nombre}"
        py_compile.compile(ruta, doraise=True)


def test_02_aislamiento_atletas_y_alcance_usuario_activo():
    import database
    import plan_entrenador

    # 1. Nunca devolver el plan de otro atleta para un usuario inexistente/sin plan
    assert plan_entrenador.obtener_doc_url(usuario_id=999999) is None, (
        "REGRESIÓN: obtener_doc_url(999999) devolvió un plan ajeno."
    )

    # 2. Verificar que en BD Salva (1) y Jose Ángel (8) mantienen plataformas y planes aislados
    u1 = database.obtener_usuario_por_id(1)
    u8 = database.obtener_usuario_por_id(8)
    assert u1 and u8, "Faltan usuarios principales (1 y 8) en sporttracks.db"
    assert u1.get("doc_plan_url") != u8.get("doc_plan_url"), (
        "REGRESIÓN: Salva y Jose Ángel comparten la misma URL de planning."
    )
    assert (u1.get("plataforma_principal") or "").lower() == "garmin"
    assert (u8.get("plataforma_principal") or "").lower() == "coros"

    # 3. En app.py, comprobar_estado_sync no debe comprobar el garmin_tokens.json de Salva para otros uids
    src_app = _leer_archivo("app.py")
    tree_app = ast.parse(src_app, filename=APP_PATH)
    fn_sync = [n for n in tree_app.body if isinstance(n, ast.FunctionDef) and n.name == "comprobar_estado_sync"]
    assert fn_sync, "Falta comprobar_estado_sync en app.py"
    src_fn = ast.get_source_segment(src_app, fn_sync[0]) or ""
    assert 'os.path.join(tok_g, "garmin_tokens.json")' not in src_fn, (
        "REGRESIÓN: comprobar_estado_sync() consulta garmin_tokens.json raíz (de Salva) para otros atletas."
    )
    assert 'f"u{uid}", "garmin_tokens.json"' in src_fn
    assert "obtener_sesion_plataforma" in src_fn, (
        "REGRESIÓN: comprobar_estado_sync() no consulta sesiones_plataformas en SQLite."
    )

    # 4. Prohibido acceder a usuario_activo antes de su definición en app.py
    lineas = src_app.splitlines()
    linea_def = next((i for i, l in enumerate(lineas) if l.startswith("usuario_activo =")), None)
    assert linea_def is not None, "No se encontró definición global de usuario_activo"
    # En la cabecera (de línea 1 a linea_def), fuera de funciones que se llamen después, no usar usuario_activo
    for idx in range(linea_def):
        l = lineas[idx]
        if l.startswith(" ") or l.strip().startswith("#"):
            continue
        assert not re.search(r'\busuario_activo\b', l), (
            f"REGRESIÓN NameError en app.py:{idx+1}: uso de usuario_activo antes de definirse."
        )

    # 5. Splits km a km al vuelo en app.py deben aislar tokens Garmin por atleta (y pasar directorio, no .json)
    assert 'conectar_garmin("", "", tok_file)' not in src_app, (
        "REGRESIÓN: splits km a km pasan un archivo .json y la sesión raíz de Salva a conectar_garmin()."
    )
    assert "obtener_directorio_tokens(usuario_id=uid_split)" in src_app
    assert "tokenstore_dir=tok_dir, usuario_id=uid_split" in src_app

    # 6. Detección de Garmin conectado no debe dar falsos positivos por directorios u{uid} vacíos
    src_db = _leer_archivo("database.py")
    assert 'os.path.isdir(os.path.join(token_dir_garmin, f"u{curr_uid_chk}"))' not in src_app, (
        "REGRESIÓN: app.py detecta Garmin por carpeta vacía u{uid} sin comprobar garmin_tokens.json."
    )
    assert 'os.path.isdir(os.path.join(token_dir_g, f"u{uid}"))' not in src_db, (
        "REGRESIÓN: database.py detecta Garmin por carpeta vacía u{uid} sin comprobar garmin_tokens.json."
    )


def test_03_widgets_streamlit_y_html_seguro():
    src_app = _leer_archivo("app.py")
    lineas = src_app.splitlines()
    linea_inst = next((i for i, l in enumerate(lineas) if 'key="selector_perfil_sidebar"' in l), None)
    assert linea_inst is not None, "Falta widget selector_perfil_sidebar"
    for idx in range(linea_inst + 1, len(lineas)):
        l = lineas[idx]
        if l.strip().startswith("#"):
            continue
        assert 'st.session_state["selector_perfil_sidebar"] =' not in l, (
            f"REGRESIÓN StreamlitWidgetAlreadyInstantiatedError en app.py:{idx+1}."
        )


def test_04_conciliacion_dos_pasadas_y_no_descanso():
    import database
    import plan_entrenador

    # Crear BD temporal aislada para probar sin tocar sporttracks.db real
    fd, tmp_db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    orig_get_conn = database.get_connection

    try:
        conn = sqlite3.connect(tmp_db)
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE entrenamientos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER,
                fecha TEXT,
                titulo TEXT,
                distancia_km REAL,
                tiempo_formateado TEXT,
                ritmo_medio_minkm TEXT,
                notas_entrenador TEXT
            )
        """)
        # Simular escenario real del 21-23 nov: entreno el lunes 23, descanso sin entreno el sábado 21,
        # más un entreno el viernes 20 que era día de Descanso.
        conn.execute(
            "INSERT INTO entrenamientos (id, usuario_id, fecha, titulo, distancia_km, tiempo_formateado, ritmo_medio_minkm, notas_entrenador) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (101, 1, "2026-11-20 11:55:08", "Murcia Carrera", 12.0, "58:56", "4:54", ""),
        )
        conn.execute(
            "INSERT INTO entrenamientos (id, usuario_id, fecha, titulo, distancia_km, tiempo_formateado, ritmo_medio_minkm, notas_entrenador) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (102, 1, "2026-11-23 18:54:48", "Murcia Carrera", 10.21, "50:47", "4:58", ""),
        )
        conn.commit()
        conn.close()

        def _fake_conn():
            c = sqlite3.connect(tmp_db)
            c.row_factory = sqlite3.Row
            return c

        database.get_connection = _fake_conn

        plan_dias = [
            {"fecha": "2026-11-20", "dia_semana": "Viernes", "descripcion": "Descanso", "titulo_sugerido": "Descanso", "es_series": False, "es_descanso": True},
            {"fecha": "2026-11-21", "dia_semana": "Sábado", "descripcion": "6 kms @z0\nProgresivos\n4x100m", "titulo_sugerido": "Series 4x100m", "es_series": True, "es_descanso": False},
            {"fecha": "2026-11-23", "dia_semana": "Lunes", "descripcion": "10kms\n@z1\nTabla de Fuerza", "titulo_sugerido": "Rodaje 10k + Fuerza", "es_series": False, "es_descanso": False},
        ]

        res = plan_entrenador.conciliar_plan_con_garmin(plan_dias, usuario_id=1)
        mapa_comp = {c["fecha"]: c for c in res["comparativa"]}

        # El sábado 21 NO debe robar el entreno del lunes 23
        assert mapa_comp["2026-11-21"]["garmin_entreno"] is None, (
            "REGRESIÓN: El sábado 21 robó el entrenamiento del lunes 23."
        )
        assert mapa_comp["2026-11-23"]["garmin_entreno"]["id"] == 102
        assert "Mismo día" in mapa_comp["2026-11-23"]["estado"]

        # Aplicar etiquetas en la BD temporal
        plan_entrenador.aplicar_etiquetas_entrenador(res["comparativa"])
        c_chk = _fake_conn()
        tit_20 = c_chk.execute("SELECT titulo FROM entrenamientos WHERE id = 101").fetchone()[0]
        tit_23 = c_chk.execute("SELECT titulo FROM entrenamientos WHERE id = 102").fetchone()[0]
        c_chk.close()

        assert tit_20 == "Murcia Carrera", (
            f"REGRESIÓN: Un entreno hecho en día de descanso se renombró a '{tit_20}'."
        )
        assert tit_23 == "Rodaje 10k + Fuerza", (
            f"REGRESIÓN: El entreno del lunes 23 quedó como '{tit_23}' en vez de 'Rodaje 10k + Fuerza'."
        )
    finally:
        database.get_connection = orig_get_conn
        if os.path.exists(tmp_db):
            os.remove(tmp_db)


def test_05_tests_controles_y_clasificacion_3_vueltas():
    import database
    import plan_entrenador

    # 1. TEST 2 KMS debe titularse Test 2k y marcarse como es_series = True
    assert plan_entrenador.generar_titulo_amigable("TEST 2 KMS") == "Test 2k"
    src_plan = _leer_archivo("plan_entrenador.py")
    assert '"test" in texto_entreno.lower()' in src_plan

    # 2. es_sesion_series_real debe aceptar Test 2k en el plan y rechazar maratones sin series
    import database as db_mod
    es_serie_fn, src_app, _ = _extraer_funcion_app("es_sesion_series_real", {"database": db_mod})
    comp_mock = [
        {"fecha": "2026-11-25", "plan_descripcion": "TEST 2 KMS", "titulo_sugerido": "Test 2k", "es_series": True},
        {"fecha": "2026-11-15", "plan_descripcion": "MEDIA MARATÓN ORIHUELA", "titulo_sugerido": "MEDIA MARATÓN ORIHUELA", "es_series": False},
    ]
    assert es_serie_fn(2397, "2026-11-25 19:01:16", "Test 2k", "TEST 2 KMS", comp_mock) is True, (
        "REGRESIÓN: es_sesion_series_real() oculta el Test 2k."
    )
    assert es_serie_fn(1298, "2026-11-15 10:00:25", "MEDIA MARATÓN ORIHUELA", "", comp_mock) is False

    # 3. Preselección en app.py debe mapear 2k/2 kms -> 2000 mtrs
    assert 'km_aliases' in src_app and '"2000": "2"' in src_app

    # 4. clasificar_vueltas_sesion con 3 tramos: Calentamiento + Test 2k + Enfriamiento
    laps_test = [
        {"lap_numero": 1, "distancia_m": 5042.0, "tiempo_s": 1488.4, "ritmo_minkm": "4:55"},
        {"lap_numero": 2, "distancia_m": 2024.6, "tiempo_s": 426.1, "ritmo_minkm": "3:30"},
        {"lap_numero": 3, "distancia_m": 3129.9, "tiempo_s": 944.2, "ritmo_minkm": "5:01"},
    ]
    clasif, resumen = database.clasificar_vueltas_sesion(laps_test)
    assert clasif[0]["tipo_clasificado"] == "Calentamiento", f"Fallo warmup: {clasif[0]}"
    assert clasif[1]["tipo_clasificado"] == "Serie #1", f"Fallo test rep: {clasif[1]}"
    assert clasif[2]["tipo_clasificado"] == "Enfriamiento", f"Fallo cooldown: {clasif[2]}"
    assert resumen["num_series"] == 1

    # 5. Sesión pura 3x2000m (todas rápidas): ninguna debe degradarse a calentamiento/enfriamiento
    laps_3x2k = [
        {"lap_numero": 1, "distancia_m": 2000.0, "tiempo_s": 440.0, "ritmo_minkm": "3:40"},
        {"lap_numero": 2, "distancia_m": 2000.0, "tiempo_s": 438.0, "ritmo_minkm": "3:39"},
        {"lap_numero": 3, "distancia_m": 2000.0, "tiempo_s": 436.0, "ritmo_minkm": "3:38"},
    ]
    clasif_3, res_3 = database.clasificar_vueltas_sesion(laps_3x2k)
    assert res_3["num_series"] == 3, f"REGRESIÓN en 3x2000m: {res_3}"

    # 6. 5x1600m con calentamiento partido (auto-lap 1km + 3.97km) y recuperaciones de 400m al trote (~5:00/km)
    laps_5x1600 = [
        {"lap_numero": 1, "distancia_m": 1002.4, "tiempo_s": 324.9, "ritmo_minkm": "5:24"},
        {"lap_numero": 2, "distancia_m": 3973.9, "tiempo_s": 1152.8, "ritmo_minkm": "4:50"},
        {"lap_numero": 3, "distancia_m": 1602.8, "tiempo_s": 399.9, "ritmo_minkm": "4:09"},
        {"lap_numero": 4, "distancia_m": 408.6, "tiempo_s": 121.6, "ritmo_minkm": "4:57"},
        {"lap_numero": 5, "distancia_m": 1605.3, "tiempo_s": 401.5, "ritmo_minkm": "4:10"},
        {"lap_numero": 6, "distancia_m": 408.9, "tiempo_s": 141.5, "ritmo_minkm": "5:46"},
        {"lap_numero": 7, "distancia_m": 1621.5, "tiempo_s": 393.2, "ritmo_minkm": "4:02"},
        {"lap_numero": 8, "distancia_m": 2410.8, "tiempo_s": 676.6, "ritmo_minkm": "4:40"},
    ]
    clasif_16, res_16 = database.clasificar_vueltas_sesion(laps_5x1600)
    assert res_16["num_series"] == 3, f"REGRESIÓN 1600m clasificó rec/warmup como serie: {res_16}"
    assert res_16["num_recuperaciones"] == 2
    assert clasif_16[0]["tipo_clasificado"] == "Calentamiento" and clasif_16[1]["tipo_clasificado"] == "Calentamiento"
    assert clasif_16[3]["tipo_clasificado"] == "Recuperación" and clasif_16[5]["tipo_clasificado"] == "Recuperación"


def test_06_persistencia_tokens_y_nube():
    src_g = _leer_archivo("garmin_sync.py")
    # import json debe estar a nivel de módulo, NO dentro de conectar_garmin (causaba UnboundLocalError)
    assert re.search(r'^import json\b', src_g, re.MULTILINE), "Falta 'import json' global en garmin_sync.py"
    assert "import json, database" not in src_g, (
        "REGRESIÓN UnboundLocalError: 'import json' local dentro de conectar_garmin."
    )
    assert "database.guardar_sesion_plataforma" in src_g

    src_c = _leer_archivo("coros_sync.py")
    src_s = _leer_archivo("strava_sync.py")
    assert "database.guardar_sesion_plataforma" in src_c and "obtener_sesion_plataforma" in src_c
    assert "database.guardar_sesion_plataforma" in src_s and "obtener_sesion_plataforma" in src_s

    src_app = _leer_archivo("app.py")
    assert 'mensajes.append(f"Garmin error: {e}")' in src_app, (
        "REGRESIÓN UI: los fallos de Garmin deben etiquetarse con 'error' para no mostrar 'Todo al día'."
    )
    assert 'database.persistir_base_datos(' in src_app


def test_07_auto_sync_multiatleta_y_cron():
    src_auto = _leer_archivo("auto_sync_runner.py")
    for marcador in [
        'AUTO_SYNC_BATCH',
        'sync_sporttracks.pull_file("sporttracks.db")',
        'database.obtener_usuarios()',
        '_sincronizar_garmin_atleta',
        '_sincronizar_coros_atleta',
        '_sincronizar_strava_atleta',
        'plan_entrenador',
    ]:
        assert marcador in src_auto, f"REGRESIÓN en auto_sync_runner.py: falta '{marcador}'"

    src_db = _leer_archivo("database.py")
    assert 'AUTO_SYNC_BATCH' in src_db and 'GITHUB_ACTIONS' in src_db

    yml_path = os.path.join(BASE_DIR, ".github", "workflows", "auto_sync.yml")
    assert os.path.isfile(yml_path), "Falta .github/workflows/auto_sync.yml"
    with open(yml_path, "r", encoding="utf-8") as f:
        yml = f.read()
    assert "5 20 * * *" in yml, "REGRESIÓN: se alteró el cron '5 20 * * *' en auto_sync.yml"


def test_08_coros_gzip_laps_y_series_miles():
    import gzip
    import json
    import coros_sync
    import database
    import plan_entrenador

    # 1. Títulos con separador de miles (5x1.000m) o sufijo k (5x1k) no deben truncarse a 5x1
    assert plan_entrenador.generar_titulo_amigable(
        '2,5 km Z1 + 5x1.000m Pista Rec 90" @3\'48"-3\'52"/km + 1,5 km Z1'
    ) == "Series 5x1000m"
    assert plan_entrenador.generar_titulo_amigable("5x1k Rec 90") == "Series 5x1000m (Rec 90)"

    # 2. _decodificar_respuesta_json debe descomprimir respuestas gzip de COROS
    class _FakeGzipResp:
        headers = {"Content-Encoding": "gzip"}
        def read(self):
            return gzip.compress(json.dumps({"result": "0000", "data": {"ok": True}}).encode("utf-8"))

    assert coros_sync._decodificar_respuesta_json(_FakeGzipResp())["data"]["ok"] is True

    # 3. parsear_actividad_coros debe priorizar type==2 sobre type==-1 y convertir cm/cs a m/s
    act_mock = {"labelId": "999", "distance": 10029.43, "totalTime": 2957, "name": "Carrera", "sportType": 100}
    detail_mock = {
        "lapList": [
            {"type": 10, "lapItemList": [{"lapIndex": 1, "distance": 100000, "time": 32000}]},
            {"type": 2, "lapItemList": [
                {"lapIndex": 1, "distance": 251579, "time": 79465},
                {"lapIndex": 2, "distance": 100374, "time": 22968},
                {"lapIndex": 3, "distance": 12637, "time": 8834},
                {"lapIndex": 4, "distance": 100089, "time": 23037},
                {"lapIndex": 5, "distance": 12271, "time": 8970},
                {"lapIndex": 6, "distance": 100423, "time": 22758},
                {"lapIndex": 7, "distance": 15050, "time": 9084},
                {"lapIndex": 8, "distance": 100651, "time": 22603},
                {"lapIndex": 9, "distance": 12210, "time": 8847},
                {"lapIndex": 10, "distance": 101778, "time": 22219},
                {"lapIndex": 11, "distance": 151895, "time": 44798},
            ]},
            {"type": -1, "lapItemList": [{"lapIndex": 1, "distance": 1002943, "time": 295618}]},
        ]
    }
    _, laps = coros_sync.parsear_actividad_coros(act_mock, detail_mock, usuario_id=8)
    assert len(laps) == 11, f"REGRESIÓN COROS lapList: esperaba 11 laps (type==2), obtuvo {len(laps)}"
    assert 990 <= laps[1]["distancia_m"] <= 1020, f"REGRESIÓN unidades cm->m COROS: {laps[1]}"
    assert 220 <= laps[1]["tiempo_s"] <= 235, f"REGRESIÓN unidades cs->s COROS: {laps[1]}"
    _, res = database.clasificar_vueltas_sesion(laps)
    assert res["num_series"] == 5, f"REGRESIÓN clasificación 5x1000m COROS: {res}"

    # 4. Desplegable de Análisis de Series debe incluir 1600 mtrs y auto-sync en apertura para todos los atletas
    src_app = _leer_archivo("app.py")
    for marcador in ['"1600 mtrs": (1500, 1700)', "BETWEEN 1500 AND 1700 THEN '1600 mtrs'", '"1600"', "_ejecutar_auto_sync_apertura"]:
        assert marcador in src_app, f"Falta '{marcador}' en app.py"
    src_coros = _leer_archivo("coros_sync.py")
    assert "solo_recientes=(not es_modo_historial)" in src_coros

    # 5. HTML de tarjetas Inicio sin sangría/líneas vacías y series con "@Ritmo Maratón" no son Competición
    assert "_render_card_html(" in src_app and "todo seguido" in src_app
    assert plan_entrenador.generar_titulo_amigable(
        '“Todo Seguido”\n5kms @z1\n6x1600 Rec 400m\n@Ritmo Maratón\n3kms z1'
    ) == "Series 6x1600 (Rec 400)"
    assert plan_entrenador.generar_titulo_amigable('“Todo Seguido”\n12kms @z1') == "Rodaje 12 kms"
    assert plan_entrenador.generar_titulo_amigable(
        '5kms @z1\n10x400 rec 1’\n@Ritmo Carrera\n2kms z1'
    ) == "Series 10x400 (Rec 1’)"
    assert plan_entrenador.generar_titulo_amigable('“SAN SILVESTRE LA BRUJA”') == "SAN SILVESTRE LA BRUJA"
    assert plan_entrenador.generar_titulo_amigable('8,20 km @Z1 con bloques de metrónomo') == "Rodaje 8.2k (Metrónomo)"
    assert plan_entrenador.generar_titulo_amigable('2,5-3 km Z1 + 5x1.000m Subumbral Controlado Rec 90" (2x4\'00" + 2x3\'55" + 1x3\'50")') == "Series 5x1000m"
    assert plan_entrenador.generar_titulo_amigable('6 km @Z1-Z2 + 3-4x10" Cuestas Cortas') == "Rodaje 6k + Cuestas"
    assert plan_entrenador.generar_titulo_amigable('11-12 km @Z2 con 3x6\' Metrónomo 172 ppm') == "Rodaje 12k (Metrónomo)"
    assert plan_entrenador.generar_titulo_amigable('🏁 5K CARRERA DE LA BRUJA (Alcantarilla — 18:30 h)') == "5K CARRERA DE LA BRUJA"
    src_db = _leer_archivo("database.py")
    assert "timeout=" in src_db and '"tiempo_s" in l' in src_app


def test_09_oleada1_aislamiento_2027_y_persistencia():
    import urllib.request
    import database
    import plan_entrenador

    fd, tmp_db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    orig_db = database.DB_PATH
    database.DB_PATH = tmp_db
    os.environ["AUTO_SYNC_BATCH"] = "1"
    try:
        database.init_db()
        # 1. El usuario con id=8 en BD nueva NO debe recibir el plan de Jose Ángel al ejecutar init_db()
        for idx in range(5, 9):
            uid = database.crear_o_actualizar_usuario(f"Atleta {idx}", f"atleta{idx}", rol="atleta", sync_remoto=False)
            if uid == 8:
                u8_new = database.obtener_usuario_por_id(8)
        database.init_db()
        u8_after = database.obtener_usuario_por_id(8)
        assert u8_after["doc_plan_url"] is None, f"REGRESIÓN init_db() pisó id=8: {u8_after}"

        # 2. Alias duplicado en alta nueva debe lanzar ValueError (no sobrescribir Míster ni otro atleta)
        try:
            database.crear_o_actualizar_usuario("Fake", "mister", rol="atleta", sync_remoto=False)
            raise AssertionError("REGRESIÓN: crear_o_actualizar_usuario sobrescribió al alias 'mister'")
        except ValueError:
            pass

        # 3. Dos atletas distintos pueden guardar el mismo fit_hash sin colisión
        u5 = 5
        u6 = 6
        id5 = database.guardar_entrenamiento({
            "fecha": "2026-11-20 09:00:00", "titulo": "Test", "distancia_km": 10.0,
            "tiempo_total_s": 2400, "fit_hash": "same_fit_hash_abc"
        }, [{"lap_numero": 1, "distancia_m": 1000.0, "tiempo_s": 240.0, "ritmo_minkm": "4:00"}], usuario_id=u5)
        id6 = database.guardar_entrenamiento({
            "fecha": "2026-11-20 09:00:00", "titulo": "Test", "distancia_km": 10.0,
            "tiempo_total_s": 2400, "fit_hash": "same_fit_hash_abc"
        }, [], usuario_id=u6)
        assert id5 and id6 and id5 != id6, f"REGRESIÓN colisión fit_hash entre atletas: id5={id5}, id6={id6}"

        # 4. ejecutar_actualizacion_sql debe persistir UPDATE con commit()
        database.ejecutar_actualizacion_sql("UPDATE entrenamientos SET titulo = ? WHERE id = ?", ("Actualizado", id5))
        e5, _ = database.obtener_detalle_entrenamiento(id5)
        assert e5["titulo"] == "Actualizado"

        # 5. eliminar_usuario debe limpiar sesiones_plataformas y series_laps
        database.guardar_sesion_plataforma(u5, "coros", {"accessToken": "tok"})
        assert database.eliminar_usuario(u5) is True
        assert database.obtener_sesion_plataforma(u5, "coros") is None
        conn_chk = database.get_connection()
        assert conn_chk.execute("SELECT COUNT(*) FROM series_laps WHERE entrenamiento_id = ?", (id5,)).fetchone()[0] == 0
        conn_chk.close()

        # 6. clasificar_vueltas_sesion con None y con 8x300m lentos; calcular_splits_km parcial 40%-99%
        clasif_none, _ = database.clasificar_vueltas_sesion([{"lap_numero": 1, "distancia_m": None, "tiempo_s": None, "ritmo_minkm": None}])
        assert len(clasif_none) == 1
        laps_slow_300 = [{"lap_numero": i + 1, "distancia_m": 300.0, "tiempo_s": 87.0, "ritmo_minkm": "4:50"} for i in range(4)]
        _, res_slow = database.clasificar_vueltas_sesion(laps_slow_300)
        assert res_slow["num_series"] == 4, f"REGRESIÓN 300m lentos clasificados como recuperación: {res_slow}"
        splits_p = database.calcular_splits_km(10.0, 3000.0, [{"distancia_m": 5000.0, "tiempo_s": 1500.0}])
        assert all(sp["tiempo_s"] >= 200.0 for sp in splits_p), f"REGRESIÓN splits 0:01/km: {splits_p}"

        # 7. Cambio de año 2026 -> 2027 en descargar_plan_entrenador
        html_2027 = """<html><body><table>
          <tr><td>Semana</td><td>Lunes</td><td>Martes</td><td>Miércoles</td><td>Jueves</td><td>Viernes</td><td>Sábado</td><td>Domingo</td></tr>
          <tr><td>28-12 al 03-01</td><td>Descanso</td><td>Rodaje 10 kms</td><td>Series 5x1000</td><td>Descanso</td><td>Rodaje 8 kms</td><td>Descanso</td><td>Long Run 20 kms</td></tr>
          <tr><td>04-01 al 10-01</td><td>Descanso</td><td>Rodaje 12 kms</td><td>Series 4x2000</td><td>Descanso</td><td>Rodaje 10 kms</td><td>Descanso</td><td>Long Run 22 kms</td></tr>
        </table></body></html>"""
        class _R:
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return html_2027.encode("utf-8")
        orig_u = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **kw: _R()
        try:
            dias = plan_entrenador.descargar_plan_entrenador("https://docs.google.com/document/d/test_rollover_2027_xyz/edit")
            fechas = [d["fecha"] for d in dias]
            assert "2027-01-01" in fechas and "2027-01-04" in fechas, f"REGRESIÓN 2026->2027: {fechas}"
            assert "2026-01-04" not in fechas
        finally:
            urllib.request.urlopen = orig_u

        # 8. app.py y sync_sporttracks.py: import json, guardar URL, >1MB Trees API
        src_app = _leer_archivo("app.py")
        assert re.search(r'^import json\b', src_app, re.MULTILINE)
        assert "cargar_plan_y_comparativa" not in src_app
        assert "descargar_plan_cached.clear()" in src_app
        assert "input_doc_url_tab_plan_{usuario_id}" in src_app
        assert "ejecutar_actualizacion_sql" in src_app
        src_sync = _leer_archivo("sync_sporttracks.py")
        assert "_obtener_sha_remoto(" in src_sync
    finally:
        database.DB_PATH = orig_db
        os.environ.pop("AUTO_SYNC_BATCH", None)
        if os.path.exists(tmp_db):
            try:
                os.remove(tmp_db)
            except OSError:
                pass
        cache_fake = os.path.join(BASE_DIR, ".cache_plan_test_rollover_2027_xyz_auto.json")
        if os.path.exists(cache_fake):
            os.remove(cache_fake)
        cache_fake = os.path.join(BASE_DIR, ".cache_plan_test_rollover_2027_xyz_auto.json")
        if os.path.exists(cache_fake):
            try:
                os.remove(cache_fake)
            except OSError:
                pass
        cache_fake = os.path.join(BASE_DIR, ".cache_plan_test_rollover_2027_xyz_auto.json")
        if os.path.exists(cache_fake):
            try:
                os.remove(cache_fake)
            except OSError:
                pass
        cache_fake = os.path.join(BASE_DIR, ".cache_plan_test_rollover_2027_xyz_auto.json")
        if os.path.exists(cache_fake):
            try:
                os.remove(cache_fake)
            except OSError:
                pass


def test_10_oleada2_ia_sync_y_ui():
    import consultas_ai
    import strava_sync

    # 1. Text-to-SQL seguro: bloquea tablas sensibles, multi-statement y fugas entre atletas
    res_sec = consultas_ai.ejecutar_sql_ia_seguro("SELECT * FROM sesiones_plataformas WHERE usuario_id = 1", usuario_id=1)
    assert res_sec and "error" in res_sec[0], f"Debe bloquear sesiones_plataformas: {res_sec}"

    res_cross = consultas_ai.ejecutar_sql_ia_seguro("SELECT id FROM entrenamientos WHERE usuario_id = 1", usuario_id=4)
    assert res_cross and "error" in res_cross[0], f"Debe bloquear lectura de otro atleta: {res_cross}"

    res_multi = consultas_ai.ejecutar_sql_ia_seguro("SELECT id FROM entrenamientos WHERE usuario_id = 1; DROP TABLE entrenamientos", usuario_id=1)
    assert res_multi and "error" in res_multi[0], f"Debe bloquear multi-statement: {res_multi}"

    res_ok = consultas_ai.ejecutar_sql_ia_seguro("SELECT COUNT(*) as n FROM entrenamientos WHERE usuario_id = 1", usuario_id=1)
    assert res_ok and "error" not in res_ok[0] and "n" in res_ok[0], f"Consulta válida falló: {res_ok}"

    # 2. Strava: mapeo de deporte y resistencia a None
    d_ride, l_ride = strava_sync.parsear_actividad_strava(
        {"id": 123, "name": "Bici", "sport_type": "Ride", "distance": None, "moving_time": 600},
        laps=[{"distance": None, "moving_time": 600}],
        usuario_id=1,
    )
    assert d_ride["deporte"] == "cycling" and d_ride["distancia_km"] == 0.0 and len(l_ride) == 1

    # 3. Verificación estática de protecciones Oleada 2 en los módulos
    src_ai = _leer_archivo("consultas_ai.py")
    assert "x-goog-api-key" in src_ai and "set_authorizer" in src_ai and "mode=ro" in src_ai

    src_strava = _leer_archivo("strava_sync.py")
    assert "_reintento: bool = False" in src_strava and "page={page}" in src_strava

    src_garmin = _leer_archivo("garmin_sync.py")
    assert "hashes_existentes" in src_garmin and "if split_dist < 50" in src_garmin

    src_coros = _leer_archivo("coros_sync.py")
    assert 'res_code != "0000"' in src_coros

    src_auto = _leer_archivo("auto_sync_runner.py")
    assert 'alias.lower() == "joseangel"' in src_auto and "max_actividades=25" in src_auto

    src_app = _leer_archivo("app.py")
    for marcador in [
        'chat_key = f"chat_history_u{usuario_id}"',
        'faf_open_u{usuario_id}_{idx}',
        'COROS error:',
        'Strava error:',
        '_extraer_fits_de_archivo',
        'database.set_batch_sync(',
        'Sin vincular',
    ]:
        assert marcador in src_app, f"Falta '{marcador}' en app.py"


def test_11_oleada3_cache_monitor_y_sync_atomico():
    import urllib.request
    import plan_entrenador

    # 1. Caché en memoria TTL para descargar_plan_entrenador (evita N descargas repetidas en Monitor)
    plan_entrenador.limpiar_cache_planes()
    html_fake = """<html><body><table>
      <tr><td>Semana</td><td>Lunes</td><td>Martes</td><td>Miércoles</td><td>Jueves</td><td>Viernes</td><td>Sábado</td><td>Domingo</td></tr>
      <tr><td>01-12 al 07-12</td><td>Descanso</td><td>Rodaje 10 kms</td><td>Series 5x1000</td><td>Descanso</td><td>Rodaje 8 kms</td><td>Descanso</td><td>Long Run 20 kms</td></tr>
    </table></body></html>"""
    llamadas = [0]
    class _R:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return html_fake.encode("utf-8")

    orig_u = urllib.request.urlopen
    def _fake_open(*a, **kw):
        llamadas[0] += 1
        return _R()
    urllib.request.urlopen = _fake_open
    try:
        u_test = "https://docs.google.com/document/d/test_cache_ttl_oleada3_xyz/edit"
        d1 = plan_entrenador.descargar_plan_entrenador(u_test)
        d2 = plan_entrenador.descargar_plan_entrenador(u_test)
        assert len(d1) == len(d2) and llamadas[0] == 1, f"REGRESIÓN caché plan: {llamadas[0]} llamadas"
        plan_entrenador.limpiar_cache_planes()
    finally:
        urllib.request.urlopen = orig_u
        cf = os.path.join(BASE_DIR, ".cache_plan_test_cache_ttl_oleada3_xyz_auto.json")
        if os.path.exists(cf):
            try:
                os.remove(cf)
            except OSError:
                pass

    # 2. database.py: cierre previo de SQLite antes de HTTP y wal_checkpoint antes de sync
    src_db = _leer_archivo("database.py")
    assert "wal_checkpoint(TRUNCATE)" in src_db
    pos_close = src_db.find("# Plan previsto para hoy (100% independiente para cada atleta, fuera de la conexión SQLite)")
    assert pos_close != -1 and "conn.close()" in src_db[pos_close - 120:pos_close]

    # 3. sync_sporttracks.py: lookup dinámico de token y reintento en conflicto 409
    src_sync = _leer_archivo("sync_sporttracks.py")
    assert "_obtener_github_token" in src_sync and "e.code == 409" in src_sync

    # 4. app.py: sin monkey-patch de calcular_splits_km, Monitor escapado y keys aisladas
    src_app = _leer_archivo("app.py")
    assert "database.calcular_splits_km = calcular_splits_km" not in src_app, "REGRESIÓN: sigue monkey-patch obsoleto"
    for marcador in [
        "database.calcular_splits_km(",
        "avatar_esc = html.escape",
        'key=f"hist_sel_dia_{target_uid}"',
        'key=f"series_ses_sel_{usuario_id}_{dist_sel}"',
        'key=f"sel_personal_sec_{usuario_id}"',
        'rol=at.get("rol") or "atleta"',
        "plan_entrenador.limpiar_cache_planes()",
    ]:
        assert marcador in src_app, f"Falta '{marcador}' en app.py"


def test_12_coros_autorenovacion_silenciosa():
    import json
    import urllib.request
    import coros_sync
    import database

    # 1. Cifrado + HMAC para pwd_enc (solo con clave externa, nunca en texto plano)
    clave_test = "clave_secreta_prueba_coros_123"
    h_orig = "5f4dcc3b5aa765d61d8327deb882cf99"
    enc = coros_sync._cifrar_pwd_hash(h_orig, clave_test)
    assert enc and enc != h_orig and h_orig not in enc
    assert coros_sync._descifrar_pwd_hash(enc, clave_test) == h_orig
    assert coros_sync._descifrar_pwd_hash(enc, "otra_clave_distinta") is None

    # 2. Renovación automática silenciosa ante result=1019 sin pedir cerrar sesión
    fd, tmp_db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    orig_db = database.DB_PATH
    database.DB_PATH = tmp_db
    os.environ["AUTO_SYNC_BATCH"] = "1"
    orig_u = urllib.request.urlopen
    try:
        database.init_db()
        uid_t = 99
        f_tok = os.path.join(coros_sync.COROS_TOKENS_DIR, f"coros_tokens_u{uid_t}.json")
        f_cred = os.path.join(coros_sync.COROS_TOKENS_DIR, f"coros_creds_u{uid_t}.json")
        coros_sync.guardar_tokens_coros({
            "account": "test@coros.com",
            "accessToken": "TOKEN_CADUCADO",
            "userId": "u99",
            "region": "eu",
            "api_base": "https://teameuapi.coros.com",
        }, usuario_id=uid_t)
        coros_sync._guardar_credenciales_renovacion_coros(uid_t, "test@coros.com", h_orig, "eu")
        assert coros_sync.tiene_autorenovacion_coros(uid_t) is True

        estado = {"renovado": False}
        class _Resp:
            headers = {}
            def __init__(self, payload):
                self._payload = json.dumps(payload).encode("utf-8")
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def read(self): return self._payload

        def _fake_urlopen(req, timeout=15):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/account/login" in url:
                estado["renovado"] = True
                return _Resp({"result": "0000", "data": {"accessToken": "TOKEN_NUEVO", "userId": "u99", "nickname": "Test"}})
            if "/activity/query" in url:
                tok_hdr = req.headers.get("Accesstoken") or req.headers.get("accesstoken")
                if tok_hdr == "TOKEN_CADUCADO":
                    return _Resp({"result": "1019", "message": "Access token is invalid"})
                return _Resp({"result": "0000", "data": {"dataList": []}})
            return _Resp({"result": "0000", "data": {}})

        urllib.request.urlopen = _fake_urlopen
        res = coros_sync.sincronizar_actividades_coros(usuario_id=uid_t, historial_completo=False, max_actividades=5)
        assert res["status"] == "ok" and estado["renovado"] is True, f"REGRESIÓN auto-renovación 1019: {res}"
        toks_act = coros_sync.obtener_tokens_guardados(usuario_id=uid_t)
        assert toks_act["accessToken"] == "TOKEN_NUEVO"
    finally:
        urllib.request.urlopen = orig_u
        database.DB_PATH = orig_db
        os.environ.pop("AUTO_SYNC_BATCH", None)
        for p in (
            tmp_db,
            os.path.join(coros_sync.COROS_TOKENS_DIR, "coros_tokens_u99.json"),
            os.path.join(coros_sync.COROS_TOKENS_DIR, "coros_creds_u99.json"),
        ):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    src_app = _leer_archivo("app.py")
    assert "form_coros_renovar_{usuario_id}" in src_app and "tiene_autorenovacion_coros" in src_app


def test_13_sync_nube_blob_y_dedup_garmin():
    import json
    import database
    import coros_sync
    import strava_sync

    # 1. Deduplicación de formato legacy garmin_connect_<id> frente a garmin_u1_<id>
    fd, tmp_db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    orig_db = database.DB_PATH
    database.DB_PATH = tmp_db
    os.environ["AUTO_SYNC_BATCH"] = "1"
    try:
        database.init_db()
        id_orig = database.guardar_entrenamiento({
            "fecha": "2026-11-17 18:55:19", "titulo": "Rodaje 12 kms", "distancia_km": 12.0,
            "tiempo_total_s": 3000, "fit_hash": "garmin_connect_99887766"
        }, [], usuario_id=1)
        id_dup = database.guardar_entrenamiento({
            "fecha": "2026-11-17 18:55:19", "titulo": "Alcantarilla Carrera", "distancia_km": 12.0,
            "tiempo_total_s": 3000, "fit_hash": "garmin_u1_99887766"
        }, [], usuario_id=1)
        assert id_orig is not None and id_dup is None, f"REGRESIÓN duplicado garmin_connect_: orig={id_orig}, dup={id_dup}"

        # 2. coros_sync y strava_sync deben priorizar SQLite si es más reciente que el caché en disco
        uid_t = 98
        f_tok = os.path.join(coros_sync.COROS_TOKENS_DIR, f"coros_tokens_u{uid_t}.json")
        os.makedirs(coros_sync.COROS_TOKENS_DIR, exist_ok=True)
        with open(f_tok, "w", encoding="utf-8") as f:
            json.dump({"account": "t@c.com", "accessToken": "OLD_DISK", "saved_at": "2026-11-24 12:00:00"}, f)
        database.guardar_sesion_plataforma(uid_t, "coros", {
            "account": "t@c.com", "accessToken": "FRESH_DB", "saved_at": "2026-12-02 18:30:00"
        })
        tok = coros_sync.obtener_tokens_guardados(usuario_id=uid_t)
        assert tok and tok["accessToken"] == "FRESH_DB", f"REGRESIÓN disco pisó token fresco COROS de SQLite: {tok}"

        f_str = os.path.join(strava_sync.STRAVA_TOKENS_DIR, f"strava_tokens_u{uid_t}.json")
        os.makedirs(strava_sync.STRAVA_TOKENS_DIR, exist_ok=True)
        with open(f_str, "w", encoding="utf-8") as f:
            json.dump({"access_token": "OLD_STRAVA", "saved_at": "2026-11-24 12:00:00"}, f)
        database.guardar_sesion_plataforma(uid_t, "strava", {
            "access_token": "FRESH_STRAVA", "saved_at": "2026-12-02 18:30:00"
        })
        tok_s = strava_sync.obtener_tokens_strava(usuario_id=uid_t)
        assert tok_s and tok_s["access_token"] == "FRESH_STRAVA", f"REGRESIÓN disco pisó token fresco Strava de SQLite: {tok_s}"
    finally:
        database.DB_PATH = orig_db
        os.environ.pop("AUTO_SYNC_BATCH", None)
        for p in (
            tmp_db,
            os.path.join(coros_sync.COROS_TOKENS_DIR, "coros_tokens_u98.json"),
            os.path.join(strava_sync.STRAVA_TOKENS_DIR, "strava_tokens_u98.json"),
        ):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    src_app = _leer_archivo("app.py")
    assert "_sincronizar_db_remota_si_hay_cambios" in src_app and "_calcular_git_blob_sha" in src_app
    assert "local_dest_path=database.DB_PATH" in src_app
    src_db = _leer_archivo("database.py")
    assert "_es_entorno_cloud" in src_db and "sporttracks_cloud_runtime.db" in src_db
    src_garmin = _leer_archivo("garmin_sync.py")
    assert "ids_garmin_existentes" in src_garmin and "SELECT actualizado_en FROM sesiones_plataformas" in src_garmin
    src_sync = _leer_archivo("sync_sporttracks.py")
    assert 'SELECT COUNT(*) FROM usuarios' in src_sync and "local_source_path" in src_sync and "local_dest_path" in src_sync


def test_14_conciliacion_intercambio_series_rodaje():
    """
    Evita falsos positivos al intercambiar días (ej. hacer el rodaje de mañana en el día de series):
    (a) Si hoy tocaba 'Series 5x2000 (Rec 400)' pero se hizo un rodaje continuo (1 lap 16.3 km),
        NO debe marcarse cumplido el día de series ni etiquetar el rodaje como Series 5x2000;
        el plan de mañana ('Rodaje 14 kms') debe reclamar ese entreno adelantado (-1 día) y
        es_sesion_series_real debe devolver False.
    (b) Al completar al día siguiente las 5x2000, el intercambio completo concilia ambos días
        correctamente y _buscar_plan_para_entreno empareja por garmin_entreno.id antes que por fecha.
    """
    import database
    import plan_entrenador
    from typing import Any, Dict, Optional

    orig_db = database.DB_PATH
    tmp_db = os.path.join(tempfile.gettempdir(), "sporttracks_test_swap_plan.db")
    if os.path.exists(tmp_db):
        os.remove(tmp_db)

    try:
        database.DB_PATH = tmp_db
        database.set_batch_sync(True)
        database.init_db()
        uid_t = 97
        conn = database.get_connection()
        conn.execute(
            "INSERT OR IGNORE INTO usuarios (id, nombre, alias, rol) VALUES (?, ?, ?, ?)",
            (uid_t, "Atleta Swap", "atleta_swap_97", "atleta"),
        )
        d1 = datetime.now().strftime("%Y-%m-%d")
        d2 = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        cur = conn.execute(
            """
            INSERT INTO entrenamientos
                (usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, fit_hash)
            VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?)
            """,
            (uid_t, f"{d1} 09:14:52", "Series 5x2000 (Rec 400)", 16.3, 5117, "01:25:17", "5:13", "swap_rodaje_1"),
        )
        id_rodaje = cur.lastrowid
        conn.execute(
            """
            INSERT INTO series_laps
                (entrenamiento_id, lap_numero, distancia_m, tiempo_s, tiempo_formateado, ritmo_minkm, tipo_intervalo)
            VALUES (?, 1, 16296.7, 5117.2, '01:25:17', '5:14', 'serie')
            """,
            (id_rodaje,),
        )
        conn.commit()
        conn.close()

        plan_semana = [
            {
                "fecha": d1,
                "dia_semana": "Martes",
                "descripcion": "5x2000\nrec 400",
                "titulo_sugerido": "Series 5x2000 (Rec 400)",
                "es_descanso": False,
                "es_series": True,
            },
            {
                "fecha": d2,
                "dia_semana": "Miércoles",
                "descripcion": "14kms\n@z1",
                "titulo_sugerido": "Rodaje 14 kms",
                "es_descanso": False,
                "es_series": False,
            },
        ]

        # (a) Día 1: solo está hecho el rodaje continuo
        res_a = plan_entrenador.conciliar_plan_con_garmin(plan_semana, usuario_id=uid_t)
        comp_a = res_a["comparativa"]
        dia_series_a = next(c for c in comp_a if c["fecha"] == d1)
        dia_rodaje_a = next(c for c in comp_a if c["fecha"] == d2)
        assert dia_series_a["garmin_entreno"] is None, f"REGRESIÓN: rodaje continuo marcó cumplidas las series: {dia_series_a}"
        assert dia_rodaje_a["garmin_entreno"] and dia_rodaje_a["garmin_entreno"]["id"] == id_rodaje, (
            f"REGRESIÓN: el plan de mañana no reclamó el rodaje adelantado: {dia_rodaje_a}"
        )
        assert "Movido (-1" in dia_rodaje_a.get("estado", ""), f"Estado inesperado: {dia_rodaje_a.get('estado')}"

        plan_entrenador.aplicar_etiquetas_entrenador(comp_a)
        conn = database.get_connection()
        tit_a = conn.execute("SELECT titulo FROM entrenamientos WHERE id = ?", (id_rodaje,)).fetchone()["titulo"]
        conn.close()
        assert tit_a == "Rodaje 14 kms", f"REGRESIÓN: título tras conciliar fue '{tit_a}' en lugar de 'Rodaje 14 kms'"

        es_series_fn, _, _ = _extraer_funcion_app("es_sesion_series_real", {"database": database})
        assert es_series_fn(id_rodaje, f"{d1} 09:14:52", tit_a, "", plan_comparativa=comp_a) is False, (
            "REGRESIÓN: es_sesion_series_real clasificó el rodaje continuo como sesión de series"
        )

        # (b) Al día siguiente (ayer=Series con rodaje, hoy=Rodaje con las 5x2000 hechas) -> intercambio completo
        d_ayer = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        d_hoy = d1
        conn = database.get_connection()
        conn.execute("UPDATE entrenamientos SET fecha = ? WHERE id = ?", (f"{d_ayer} 09:14:52", id_rodaje))
        cur_s = conn.execute(
            """
            INSERT INTO entrenamientos
                (usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, fit_hash)
            VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?)
            """,
            (uid_t, f"{d_hoy} 09:30:00", "Rodaje", 12.4, 3100, "51:40", "4:10", "swap_series_2"),
        )
        id_series = cur_s.lastrowid
        for lap_idx in range(1, 10):
            es_rep = (lap_idx % 2 == 1)
            conn.execute(
                """
                INSERT INTO series_laps
                    (entrenamiento_id, lap_numero, distancia_m, tiempo_s, tiempo_formateado, ritmo_minkm, tipo_intervalo)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    id_series,
                    lap_idx,
                    2000.0 if es_rep else 400.0,
                    460.0 if es_rep else 136.0,
                    "07:40" if es_rep else "02:16",
                    "3:50" if es_rep else "5:40",
                    "serie" if es_rep else "recuperacion",
                ),
            )
        conn.commit()
        conn.close()

        plan_semana_b = [
            {
                "fecha": d_ayer,
                "dia_semana": "Martes",
                "descripcion": "5x2000\nrec 400",
                "titulo_sugerido": "Series 5x2000 (Rec 400)",
                "es_descanso": False,
                "es_series": True,
            },
            {
                "fecha": d_hoy,
                "dia_semana": "Miércoles",
                "descripcion": "14kms\n@z1",
                "titulo_sugerido": "Rodaje 14 kms",
                "es_descanso": False,
                "es_series": False,
            },
        ]

        res_b = plan_entrenador.conciliar_plan_con_garmin(plan_semana_b, usuario_id=uid_t)
        comp_b = res_b["comparativa"]
        dia_series_b = next(c for c in comp_b if c["fecha"] == d_ayer)
        dia_rodaje_b = next(c for c in comp_b if c["fecha"] == d_hoy)
        assert dia_series_b["garmin_entreno"] and dia_series_b["garmin_entreno"]["id"] == id_series, (
            f"REGRESIÓN intercambio completo series: {dia_series_b}"
        )
        assert dia_rodaje_b["garmin_entreno"] and dia_rodaje_b["garmin_entreno"]["id"] == id_rodaje, (
            f"REGRESIÓN intercambio completo rodaje: {dia_rodaje_b}"
        )

        plan_entrenador.aplicar_etiquetas_entrenador(comp_b)
        conn = database.get_connection()
        tit_r_b = conn.execute("SELECT titulo FROM entrenamientos WHERE id = ?", (id_rodaje,)).fetchone()["titulo"]
        tit_s_b = conn.execute("SELECT titulo FROM entrenamientos WHERE id = ?", (id_series,)).fetchone()["titulo"]
        conn.close()
        assert tit_r_b == "Rodaje 14 kms" and tit_s_b == "Series 5x2000 (Rec 400)", (
            f"REGRESIÓN etiquetas tras swap: rodaje='{tit_r_b}', series='{tit_s_b}'"
        )

        buscar_plan_fn, _, _ = _extraer_funcion_app(
            "_buscar_plan_para_entreno", {"Optional": Optional, "Dict": Dict, "Any": Any}
        )
        match_id = buscar_plan_fn(comp_b, id_rodaje, d_ayer)
        assert match_id and match_id["titulo_sugerido"] == "Rodaje 14 kms", (
            f"REGRESIÓN: _buscar_plan_para_entreno priorizó fecha sobre garmin_entreno.id: {match_id}"
        )

        # (c) Blindaje extra: Auto-Lap 1km (COROS) / Auto-Lap 5km (Garmin), unidades '6x2k'/'3x6'' e intercambio ±3 días
        assert plan_entrenador._es_plan_series_estructuradas({"descripcion": "6x2k rec 400", "titulo_sugerido": "Series 6x2000"})
        assert plan_entrenador._es_plan_series_estructuradas({"descripcion": "3x6' rec 2'", "titulo_sugerido": "Series 3x6"})
        assert not plan_entrenador._es_plan_series_estructuradas({"descripcion": "14kms + 4x100m", "titulo_sugerido": "Rodaje 14 kms"})

        d_p0 = d_hoy
        d_p3 = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d")
        conn = database.get_connection()
        conn.execute(
            "INSERT OR IGNORE INTO usuarios (id, nombre, alias, rol) VALUES (?, ?, ?, ?)",
            (96, "Atleta AutoLap", "atleta_autolap_96", "atleta"),
        )
        cur_al = conn.execute(
            """
            INSERT INTO entrenamientos
                (usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, fit_hash)
            VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?)
            """,
            (96, f"{d_p0} 08:30:00", "Rodaje", 8.36, 2760, "46:00", "5:30", "autolap_1km_test"),
        )
        id_autolap = cur_al.lastrowid
        for idx_l, d_m in enumerate([1000.0] * 8 + [362.0], start=1):
            t_s = 330.0 if d_m == 1000.0 else 120.0
            conn.execute(
                """
                INSERT INTO series_laps
                    (entrenamiento_id, lap_numero, distancia_m, tiempo_s, tiempo_formateado, ritmo_minkm, tipo_intervalo)
                VALUES (?, ?, ?, ?, '05:30', '5:30', 'serie')
                """,
                (id_autolap, idx_l, d_m, t_s),
            )
        conn.commit()
        conn.close()

        plan_autolap = [
            {
                "fecha": d_p0,
                "dia_semana": "Martes",
                "descripcion": "6x2k\nrec 400",
                "titulo_sugerido": "Series 6x2k",
                "es_descanso": False,
                "es_series": True,
            },
            {
                "fecha": d_p3,
                "dia_semana": "Viernes",
                "descripcion": "8kms\n@z1",
                "titulo_sugerido": "Rodaje 8 kms",
                "es_descanso": False,
                "es_series": False,
            },
        ]
        res_c = plan_entrenador.conciliar_plan_con_garmin(plan_autolap, usuario_id=96)
        comp_c = res_c["comparativa"]
        dia_s_c = next(c for c in comp_c if c["fecha"] == d_p0)
        dia_r_c = next(c for c in comp_c if c["fecha"] == d_p3)
        assert dia_s_c["garmin_entreno"] is None, f"REGRESIÓN Auto-Lap 1km marcó cumplidas Series 6x2k: {dia_s_c}"
        assert dia_r_c["garmin_entreno"] and dia_r_c["garmin_entreno"]["id"] == id_autolap, (
            f"REGRESIÓN intercambio ±3 días con Auto-Lap 1km no asignado: {dia_r_c}"
        )

        # (d) Vista visual del calendario reordena días intercambiados (parcial y completo)
        cal_a = plan_entrenador.organizar_calendario_semana(comp_a)
        cal_a_d1 = next(c for c in cal_a if c["fecha"] == d1)
        cal_a_d2 = next(c for c in cal_a if c["fecha"] == d2)
        assert cal_a_d1["titulo_sugerido"] == "Rodaje 14 kms" and "Cumplido" in cal_a_d1["estado"], (
            f"REGRESIÓN calendario parcial día hoy: {cal_a_d1}"
        )
        assert cal_a_d2["titulo_sugerido"] == "Series 5x2000 (Rec 400)" and cal_a_d2["garmin_entreno"] is None, (
            f"REGRESIÓN calendario parcial día mañana: {cal_a_d2}"
        )

        cal_b = plan_entrenador.organizar_calendario_semana(comp_b)
        cal_b_d1 = next(c for c in cal_b if c["fecha"] == d_ayer)
        cal_b_d2 = next(c for c in cal_b if c["fecha"] == d_hoy)
        assert cal_b_d1["titulo_sugerido"] == "Rodaje 14 kms" and cal_b_d1["garmin_entreno"]["id"] == id_rodaje
        assert cal_b_d2["titulo_sugerido"] == "Series 5x2000 (Rec 400)" and cal_b_d2["garmin_entreno"]["id"] == id_series

        # (e) Semana real con intercambio recíproco (Mar<->Mié) + otro entreno adelantado hoy (Jue<->Sáb):
        #     cero robos al +1 y biyección sin duplicados ni pautas desaparecidas (Series 20x300)
        d_m = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d")
        d_x = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        d_j = datetime.now().strftime("%Y-%m-%d")
        d_v = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        d_s = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
        conn = database.get_connection()
        conn.execute(
            "INSERT OR IGNORE INTO usuarios (id, nombre, alias, rol) VALUES (?, ?, ?, ?)",
            (95, "Atleta Cadena", "atleta_cadena_95", "atleta"),
        )
        cur_e1 = conn.execute(
            "INSERT INTO entrenamientos (usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, fit_hash) VALUES (?, ?, 'Rodaje', 'running', 16.3, 5117, '01:25:17', '5:13', 'cad_e1')",
            (95, f"{d_m} 09:14:52"),
        )
        e1_id = cur_e1.lastrowid
        conn.execute("INSERT INTO series_laps (entrenamiento_id, lap_numero, distancia_m, tiempo_s, tiempo_formateado, ritmo_minkm, tipo_intervalo) VALUES (?, 1, 16297.0, 5117.0, '01:25:17', '5:14', 'tramo')", (e1_id,))

        cur_e2 = conn.execute(
            "INSERT INTO entrenamientos (usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, fit_hash) VALUES (?, ?, 'Series', 'running', 20.24, 5653, '01:34:13', '4:39', 'cad_e2')",
            (95, f"{d_x} 18:36:03"),
        )
        e2_id = cur_e2.lastrowid
        for li in range(1, 10):
            rep = (li % 2 == 1)
            conn.execute(
                "INSERT INTO series_laps (entrenamiento_id, lap_numero, distancia_m, tiempo_s, tiempo_formateado, ritmo_minkm, tipo_intervalo) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (e2_id, li, 2000.0 if rep else 400.0, 480.0 if rep else 130.0, "08:00" if rep else "02:10", "4:00" if rep else "5:25", "serie" if rep else "recuperacion"),
            )

        cur_e3 = conn.execute(
            "INSERT INTO entrenamientos (usuario_id, fecha, titulo, deporte, distancia_km, tiempo_total_s, tiempo_formateado, ritmo_medio_minkm, fit_hash) VALUES (?, ?, 'Rodaje', 'running', 15.12, 4671, '01:17:51', '5:08', 'cad_e3')",
            (95, f"{d_j} 18:28:55"),
        )
        e3_id = cur_e3.lastrowid
        conn.execute("INSERT INTO series_laps (entrenamiento_id, lap_numero, distancia_m, tiempo_s, tiempo_formateado, ritmo_minkm, tipo_intervalo) VALUES (?, 1, 15121.0, 4671.0, '01:17:51', '5:08', 'tramo')", (e3_id,))
        conn.commit()
        conn.close()

        plan_cad = [
            {"fecha": d_m, "dia_semana": "Martes", "descripcion": "5x2000 Rec 400m", "titulo_sugerido": "Series 5x2000 (Rec 400)", "es_descanso": False, "es_series": True},
            {"fecha": d_x, "dia_semana": "Miércoles", "descripcion": "14kms @z1", "titulo_sugerido": "Rodaje 14 kms", "es_descanso": False, "es_series": False},
            {"fecha": d_j, "dia_semana": "Jueves", "descripcion": "20x300 rec 100m", "titulo_sugerido": "Series 20x300", "es_descanso": False, "es_series": True},
            {"fecha": d_v, "dia_semana": "Viernes", "descripcion": "Descanso", "titulo_sugerido": "Descanso", "es_descanso": True, "es_series": False},
            {"fecha": d_s, "dia_semana": "Sábado", "descripcion": "12kms @z1", "titulo_sugerido": "Rodaje 12 kms", "es_descanso": False, "es_series": False},
        ]
        comp_cad = plan_entrenador.conciliar_plan_con_garmin(plan_cad, usuario_id=95)["comparativa"]
        by_f_cad = {c["fecha"]: c for c in comp_cad}
        assert by_f_cad[d_m]["garmin_entreno"]["id"] == e2_id, f"REGRESIÓN intercambio recíproco Martes: {by_f_cad[d_m]}"
        assert by_f_cad[d_x]["garmin_entreno"]["id"] == e1_id, f"REGRESIÓN Miércoles robó Jueves en vez de -1: {by_f_cad[d_x]}"
        assert by_f_cad[d_j]["garmin_entreno"] is None, f"REGRESIÓN Jueves 20x300 asignado a rodaje: {by_f_cad[d_j]}"
        assert by_f_cad[d_s]["garmin_entreno"]["id"] == e3_id, f"REGRESIÓN Sábado no reclamó rodaje adelantado del Jueves: {by_f_cad[d_s]}"

        cal_cad = plan_entrenador.organizar_calendario_semana(comp_cad)
        assert sorted(c["titulo_sugerido"] for c in cal_cad) == sorted(c["titulo_sugerido"] for c in comp_cad), (
            f"REGRESIÓN calendario perdió o duplicó una pauta: {[c['titulo_sugerido'] for c in cal_cad]}"
        )
        g_ids_cal = [c["garmin_entreno"]["id"] for c in cal_cad if c.get("garmin_entreno")]
        assert len(g_ids_cal) == len(set(g_ids_cal)) == 3, f"REGRESIÓN entrenos duplicados en calendario: {g_ids_cal}"
        by_f_cal = {c["fecha"]: c for c in cal_cad}
        assert by_f_cal[d_m]["titulo_sugerido"] == "Rodaje 14 kms" and by_f_cal[d_x]["titulo_sugerido"] == "Series 5x2000 (Rec 400)"
        assert by_f_cal[d_j]["titulo_sugerido"] == "Rodaje 12 kms" and by_f_cal[d_s]["titulo_sugerido"] == "Series 20x300"

        # (f) Ajustes manuales en plan_ajustes_dias (Jue=Rodaje 12 kms, Vie=Series 20x300, Sáb=Descanso)
        database.guardar_ajustes_plan_dias(95, [
            {"fecha": d_j, "descripcion": "12kms @z1", "titulo_sugerido": "Rodaje 12 kms", "es_descanso": False, "es_series": False, "nota_cambio": "Del Sábado"},
            {"fecha": d_v, "descripcion": "20x300 rec 100m", "titulo_sugerido": "Series 20x300", "es_descanso": False, "es_series": True, "nota_cambio": "Del Jueves"},
            {"fecha": d_s, "descripcion": "Descanso", "titulo_sugerido": "Descanso", "es_descanso": True, "es_series": False, "nota_cambio": "Del Viernes"},
        ])
        comp_aj = plan_entrenador.conciliar_plan_con_garmin(plan_cad, usuario_id=95)["comparativa"]
        cal_aj = {c["fecha"]: c for c in plan_entrenador.organizar_calendario_semana(comp_aj)}
        assert cal_aj[d_j]["titulo_sugerido"] == "Rodaje 12 kms" and cal_aj[d_j]["garmin_entreno"]["id"] == e3_id
        assert cal_aj[d_v]["titulo_sugerido"] == "Series 20x300" and cal_aj[d_v]["garmin_entreno"] is None
        assert cal_aj[d_s]["titulo_sugerido"] == "Descanso" and cal_aj[d_s]["es_descanso"] is True
        database.eliminar_ajustes_plan_fechas(95, [d_j, d_v, d_s])
        assert database.obtener_ajustes_plan_usuario(95) == {}
    finally:
        database.DB_PATH = orig_db
        database.set_batch_sync(False)
        if os.path.exists(tmp_db):
            try:
                os.remove(tmp_db)
            except OSError:
                pass


def main():
    tests = [
        ("01. Sintaxis de todos los módulos", test_01_sintaxis_modulos),
        ("02. Aislamiento de atletas, planes y alcance", test_02_aislamiento_atletas_y_alcance_usuario_activo),
        ("03. Widgets de Streamlit y estado", test_03_widgets_streamlit_y_html_seguro),
        ("04. Conciliación en 2 pasadas y días de descanso", test_04_conciliacion_dos_pasadas_y_no_descanso),
        ("05. Tests/Controles y clasificación de 3 tramos", test_05_tests_controles_y_clasificacion_3_vueltas),
        ("06. Persistencia de tokens Garmin/COROS/Strava", test_06_persistencia_tokens_y_nube),
        ("07. Auto-Sync multi-atleta, pull previo y cron", test_07_auto_sync_multiatleta_y_cron),
        ("08. COROS gzip, laps type==2 (cm/cs) y 5x1.000m", test_08_coros_gzip_laps_y_series_miles),
        ("09. Oleada 1: aislamiento, 2027 rollover y >1MB", test_09_oleada1_aislamiento_2027_y_persistencia),
        ("10. Oleada 2: IA read-only, sync seguro y UI aislada", test_10_oleada2_ia_sync_y_ui),
        ("11. Oleada 3: caché planes, Monitor XSS y sync atómico", test_11_oleada3_cache_monitor_y_sync_atomico),
        ("12. COROS auto-renovación silenciosa ante result=1019", test_12_coros_autorenovacion_silenciosa),
        ("13. Pull automático Git SHA en app.py y dedup garmin_connect_", test_13_sync_nube_blob_y_dedup_garmin),
        ("14. Conciliación con intercambio de días Series ↔ Rodaje", test_14_conciliacion_intercambio_series_rodaje),
    ]
    for titulo, fn in tests:
        fn()
        print(f"[OK] {titulo}")
    print("\nTODAS LAS PRUEBAS DE GUARDIAN SPORTTRACKS PASARON CON EXITO.")


if __name__ == "__main__":
    main()
