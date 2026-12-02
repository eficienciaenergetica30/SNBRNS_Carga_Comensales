import os
import json
import uuid
import logging
import traceback
from datetime import datetime
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import pandas as pd
from flask import Flask, render_template, request, jsonify
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from hdbcli import dbapi

load_dotenv()

app = Flask(__name__)
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("carga_comensales")
app.secret_key = os.getenv("FLASK_SECRET_KEY") or os.urandom(32)
UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "temp_uploads")
URL_PROCESO_POSTERIOR = os.getenv(
    "URL_PROCESO_POSTERIOR",
    "https://snbrns-processes-hub-noisy-baboon-ll.cfapps.us10.hana.ondemand.com/snbrns-hub/hana/procedures/sp-snbrs-21",
)
TIMEOUT_PROCESO_POSTERIOR = int(os.getenv("TIMEOUT_PROCESO_POSTERIOR", "60"))
_ejecutar_proceso_default = "true" if os.getenv("VCAP_APPLICATION") else "false"
EJECUTAR_PROCESO_POSTERIOR = os.getenv(
    "EJECUTAR_PROCESO_POSTERIOR", _ejecutar_proceso_default
).strip().lower() in {"1", "true", "yes", "si", "sí", "on"}
logger.info(
    "Proceso posterior %s por configuración.",
    "habilitado" if EJECUTAR_PROCESO_POSTERIOR else "deshabilitado",
)
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_CONTENT_LENGTH_MB", 25)) * 1024 * 1024

# ==============================================================================
# CONFIGURACIÓN RÁPIDA
# False = Oculta años mayores al año actual (ej. 2050)
# True  = Muestra todos los años encontrados en el archivo Excel
# ==============================================================================
PERMITIR_ANIOS_FUTUROS = False

os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def limpiar_archivos_temporales_vencidos() -> None:
    """Retira archivos de sesiones abandonadas al iniciar la aplicación."""
    horas_limite = max(1, int(os.getenv("TEMP_FILE_TTL_HOURS", "24")))
    limite = datetime.now().timestamp() - horas_limite * 60 * 60
    eliminados = 0
    try:
        for nombre in os.listdir(UPLOAD_FOLDER):
            if not nombre.endswith(".pkl"):
                continue
            ruta = os.path.join(UPLOAD_FOLDER, nombre)
            try:
                if os.path.getmtime(ruta) < limite:
                    os.remove(ruta)
                    eliminados += 1
            except FileNotFoundError:
                continue
            except OSError:
                logger.exception("No se pudo limpiar un archivo temporal vencido: %s", nombre)
        if eliminados:
            logger.info("Limpieza de inicio: %s archivos temporales vencidos eliminados.", eliminados)
    except OSError:
        logger.exception("No se pudo revisar la carpeta de archivos temporales.")


limpiar_archivos_temporales_vencidos()

MAPA_MESES = {
    "Enero": "01",
    "Febrero": "02",
    "Marzo": "03",
    "Abril": "04",
    "Mayo": "05",
    "Junio": "06",
    "Julio": "07",
    "Agosto": "08",
    "Septiembre": "09",
    "Octubre": "10",
    "Noviembre": "11",
    "Diciembre": "12",
}

MESES_VALIDOS = list(MAPA_MESES.keys())
COLUMNAS_METRICAS_POSIBLES = ["Bar", "Pastelería", "Ficha Amigo", "Restaurant", "Total"]


def get_hana_connection():
    """Obtiene conexión a SAP HANA desde .env (local) o VCAP_SERVICES (BTP)."""
    vcap = os.getenv("VCAP_SERVICES")
    schema = os.getenv("HANA_SCHEMA", "4A87446945C9455A8EAAFEC276742578").strip('"')

    if vcap:
        services = json.loads(vcap)
        hana_creds = None
        for svc_type in ("hana", "hanatrial", "user-provided"):
            if svc_type in services and services[svc_type]:
                hana_creds = services[svc_type][0]["credentials"]
                break
        if hana_creds:
            conn = dbapi.connect(
                address=hana_creds["host"],
                port=int(hana_creds["port"]),
                user=hana_creds["user"],
                password=hana_creds["password"],
                encrypt=True,
                sslValidateCertificate=False,
            )
            schema = hana_creds.get("schema", schema).strip('"')
            return conn, schema

    host = os.getenv("HANA_HOST")
    port = int(os.getenv("HANA_PORT", 443))
    user = os.getenv("HANA_USER")
    password = os.getenv("HANA_PASSWORD")

    if not all([host, user, password]):
        raise RuntimeError("Faltan credenciales de SAP HANA en el archivo .env.")

    conn = dbapi.connect(
        address=host,
        port=port,
        user=user,
        password=password,
        encrypt=True,
        sslValidateCertificate=False,
    )
    return conn, schema


def detectar_fila_encabezado(filepath: str) -> tuple[int, str]:
    preview = pd.read_excel(filepath, sheet_name=0, header=None, nrows=15)
    header_idx = 4
    empresa = ""

    for idx, row in preview.iterrows():
        valores = [str(v).strip().lower() for v in row.values if pd.notna(v)]
        if ("año" in valores or "anio" in valores) and "mes" in valores:
            header_idx = int(idx)
            break

    for idx in range(header_idx):
        val = preview.iloc[idx, 0]
        if pd.notna(val) and "clientes de ayb" not in str(val).strip().lower():
            empresa = str(val).strip()
            break

    return header_idx, empresa


def formatear_centro_costos(valor) -> str:
    texto = str(valor).strip()
    if texto.endswith(".0"):
        texto = texto[:-2]
    return texto.zfill(3)


def ejecutar_proceso_posterior() -> bool:
    """Ejecuta el proceso posterior y acepta únicamente una respuesta HTTP 200."""
    req = Request(
        URL_PROCESO_POSTERIOR,
        data=json.dumps({"param1": 0, "param2": "string"}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=TIMEOUT_PROCESO_POSTERIOR) as response:
            status = response.status
            cuerpo = response.read().decode("utf-8", errors="replace")
    except HTTPError as error:
        cuerpo_error = error.read().decode("utf-8", errors="replace")
        logger.error(
            "El proceso posterior respondió con error HTTP. status=%s reason=%r body=%s",
            error.code,
            error.reason,
            cuerpo_error,
        )
        raise

    logger.info(
        "Respuesta completa del proceso posterior. status=%s body=%s",
        status,
        cuerpo,
    )
    if status != 200:
        raise RuntimeError(f"Respuesta HTTP inesperada: {status}")
    return True


def procesar_excel_clientes(filepath: str) -> tuple[pd.DataFrame, str, list[str]]:
    header_row, empresa = detectar_fila_encabezado(filepath)
    df = pd.read_excel(filepath, sheet_name=0, header=header_row)

    df = df.dropna(axis=1, how="all")
    df.columns = [str(col).replace("Ý", "í").strip() for col in df.columns]

    df = df.rename(columns={
        "Anio": "Año",
        "Unidad Id": "Centro de costos"
    })

    df["Año"] = df["Año"].ffill()
    df["Mes"] = df["Mes"].ffill()

    mask_anio_valido = df["Año"].astype(str).str.strip().str.lower() != "total"
    mask_mes_valido = df["Mes"].astype(str).str.strip().isin(MESES_VALIDOS)
    mask_cc_valido = df["Centro de costos"].astype(str).str.strip().str.lower() != "total"
    mask_unidad_valida = df["Unidad"].astype(str).str.strip().str.lower() != "total"

    df_limpio = df[
        mask_anio_valido & mask_mes_valido & mask_cc_valido & mask_unidad_valida
    ].copy()

    df_limpio["Año"] = pd.to_numeric(df_limpio["Año"], errors="coerce").dropna().astype(int)

    if not PERMITIR_ANIOS_FUTUROS:
        anio_actual = datetime.now().year
        df_limpio = df_limpio[df_limpio["Año"] <= anio_actual].copy()

    df_limpio["Mes"] = df_limpio["Mes"].astype(str).str.strip()
    df_limpio["MesNum"] = df_limpio["Mes"].map(MAPA_MESES)
    df_limpio["Centro de costos"] = df_limpio["Centro de costos"].apply(formatear_centro_costos)
    df_limpio["Unidad"] = df_limpio["Unidad"].astype(str).str.strip()

    metricas_presentes = [col for col in COLUMNAS_METRICAS_POSIBLES if col in df_limpio.columns]
    for col in metricas_presentes:
        df_limpio[col] = pd.to_numeric(df_limpio[col], errors="coerce").fillna(0)

    columnas_finales = ["Año", "Mes", "MesNum", "Centro de costos", "Unidad"] + metricas_presentes
    df_limpio = df_limpio[columnas_finales]

    return df_limpio, empresa, metricas_presentes


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


def eliminar_archivo_temporal(file_id: str) -> None:
    """Elimina el archivo procesado asociado a una carga, si existe."""
    pkl_path = os.path.join(UPLOAD_FOLDER, f"{file_id}.pkl")
    try:
        os.remove(pkl_path)
        logger.info("Archivo temporal eliminado. file_id=%s", file_id)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("No se pudo eliminar el archivo temporal. file_id=%s", file_id)


@app.route("/limpiar-archivo", methods=["POST"])
def limpiar_archivo():
    payload = request.get_json(silent=True) or {}
    file_id = str(payload.get("file_id", "")).strip()
    try:
        uuid.UUID(file_id)
    except ValueError:
        return jsonify({"ok": False}), 400

    eliminar_archivo_temporal(file_id)
    return jsonify({"ok": True})


@app.route("/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No se recibió ningún archivo."}), 400

    file = request.files["file"]
    if not file.filename or not file.filename.lower().endswith((".xlsx", ".xls")):
        return jsonify({"ok": False, "error": "Por favor selecciona un archivo Excel (.xlsx o .xls)."}), 400

    file_id = str(uuid.uuid4())
    safe_name = secure_filename(file.filename)
    excel_path = os.path.join(UPLOAD_FOLDER, f"{file_id}_{safe_name}")
    pkl_path = os.path.join(UPLOAD_FOLDER, f"{file_id}.pkl")

    try:
        file.save(excel_path)
        df_limpio, empresa, metricas_presentes = procesar_excel_clientes(excel_path)

        if df_limpio.empty:
            return jsonify({"ok": False, "error": "No se encontraron registros válidos con los filtros actuales."}), 400

        df_limpio.to_pickle(pkl_path)

        anios_disponibles = sorted(df_limpio["Año"].unique().tolist(), reverse=True)
        conteo_por_anio = df_limpio.groupby("Año").size().to_dict()

        return jsonify({
            "ok": True,
            "file_id": file_id,
            "filename": file.filename,
            "empresa": empresa,
            "metricas": metricas_presentes,
            "total_registros": int(len(df_limpio)),
            "anios": [
                {"anio": int(a), "registros": int(conteo_por_anio[a])}
                for a in anios_disponibles
            ]
        })
    except Exception as e:
        logger.exception(
            "Error procesando archivo Excel. filename=%r file_id=%s",
            file.filename,
            file_id,
        )
        return jsonify({"ok": False, "error": "No se pudo leer el archivo. Verifica que tenga el formato esperado e inténtalo de nuevo."}), 500
    finally:
        if os.path.exists(excel_path):
            os.remove(excel_path)


@app.route("/datos/<file_id>/<int:anio>", methods=["GET"])
def obtener_datos_anio(file_id: str, anio: int):
    try:
        uuid.UUID(file_id)
    except ValueError:
        return jsonify({"ok": False, "error": "No se pudo identificar el archivo. Súbelo nuevamente."}), 400

    pkl_path = os.path.join(UPLOAD_FOLDER, f"{file_id}.pkl")
    if not os.path.exists(pkl_path):
        return jsonify({"ok": False, "error": "El archivo ya no está disponible. Súbelo nuevamente."}), 404

    df = pd.read_pickle(pkl_path)
    df_anio = df[df["Año"] == anio].copy()

    mes_filtro = request.args.get("mes", "").strip()
    if mes_filtro:
        df_anio = df_anio[df_anio["Mes"] == mes_filtro]

    meses_presentes = [
        m for m in MESES_VALIDOS
        if m in df[df["Año"] == anio]["Mes"].unique()
    ]

    metricas_presentes = [col for col in COLUMNAS_METRICAS_POSIBLES if col in df_anio.columns]
    totales = {col: float(df_anio[col].sum()) for col in metricas_presentes}

    return jsonify({
        "ok": True,
        "anio": anio,
        "metricas": metricas_presentes,
        "meses_disponibles": meses_presentes,
        "total_filas": int(len(df_anio)),
        "totales": totales,
        "registros": df_anio.to_dict(orient="records")
    })


@app.route("/cargar-hana", methods=["POST"])
def cargar_hana():
    payload = request.get_json(silent=True) or {}
    file_id = str(payload.get("file_id", "")).strip()
    anio = payload.get("anio")
    mes = str(payload.get("mes", "")).strip()
    ignorar_duplicados = bool(payload.get("ignorar_duplicados", False))

    try:
        uuid.UUID(file_id)
        anio = int(anio)
    except (ValueError, TypeError):
        return jsonify({"ok": False, "error": "No se pudo completar la solicitud. Actualiza la página e inténtalo de nuevo."}), 400

    pkl_path = os.path.join(UPLOAD_FOLDER, f"{file_id}.pkl")
    if not os.path.exists(pkl_path):
        return jsonify({"ok": False, "error": "El archivo ya no está disponible. Súbelo nuevamente."}), 404

    df = pd.read_pickle(pkl_path)
    df_carga = df[df["Año"] == anio].copy()

    if mes:
        df_carga = df_carga[df_carga["Mes"] == mes]

    if df_carga.empty:
        eliminar_archivo_temporal(file_id)
        return jsonify({"ok": False, "error": "No hay registros disponibles para los filtros seleccionados."}), 400

    # Validar duplicados por llave compuesta: Año + MesNum + Centro de costos
    llaves = ["Año", "MesNum", "Centro de costos"]
    mask_duplicados = df_carga.duplicated(subset=llaves, keep=False)

    if mask_duplicados.any():
        if not ignorar_duplicados:
            df_dups = df_carga[mask_duplicados][["Año", "Mes", "MesNum", "Centro de costos", "Unidad", "Total"]]
            muestra_dups = df_dups.head(20).to_dict(orient="records")
            df_validos = df_carga.drop_duplicates(subset=llaves, keep="first")

            return jsonify({
                "ok": False,
                "requiere_confirmacion": True,
                "total_duplicados": int(mask_duplicados.sum()),
                "total_validos": int(len(df_validos)),
                "duplicados": muestra_dups,
                "mensaje": (
                    f"Se encontraron {int(mask_duplicados.sum())} filas repetidas. Revisa el archivo o, si lo prefieres, "
                    f"continúa con los {int(len(df_validos))} registros sin repetir."
                )
            }), 409

        # Si el usuario eligió continuar cargando solo registros válidos
        df_carga = df_carga.drop_duplicates(subset=llaves, keep="first").copy()

    # Preparar columnas faltantes según el formato de Excel cargado
    for col in ("Bar", "Pastelería", "Ficha Amigo", "Restaurant", "Total"):
        if col not in df_carga.columns:
            df_carga[col] = 0

    filas_insertar = [
        (
            int(row["Año"]),
            str(row["MesNum"]),
            str(row["Centro de costos"]),
            str(row["Unidad"]),
            float(row["Bar"]),
            float(row["Pastelería"]),
            float(row["Restaurant"]),
            float(row["Total"]),
            float(row["Ficha Amigo"]),
        )
        for _, row in df_carga.iterrows()
    ]
    descripcion_periodo = f"{mes} de {anio}" if mes else f"el año {anio}"
    mensaje_carga_correcta = (
        f"La carga de comensales de {descripcion_periodo} se realizó correctamente. "
        f"Registros cargados: {len(filas_insertar):,}."
    )

    conn = None
    etapa = "conectar a SAP HANA"
    try:
        conn, schema = get_hana_connection()
        cursor = conn.cursor()

        tabla_destino = f'"{schema}".GLOBALHITSS_EE_TEMPGUESTCOUNTS'

        # 1. Truncate preventivo de la tabla temporal
        etapa = f"vaciar tabla {tabla_destino}"
        cursor.execute(f"TRUNCATE TABLE {tabla_destino}")

        # 2. Inserción masiva
        sql_insert = f"""
            INSERT INTO {tabla_destino}
            ("YEAR", MONTHDESCRIPTION, COSTCENTER, SITENAME, BAR, BAKERY, RESTAURANT, TOTAL, FRIENDPASS)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        etapa = f"insertar {len(filas_insertar)} filas en {tabla_destino}"
        cursor.executemany(sql_insert, filas_insertar)
        etapa = "confirmar transacción"
        conn.commit()
        cursor.close()

        # En local se omite por defecto; se puede cambiar desde el entorno.
        if not EJECUTAR_PROCESO_POSTERIOR:
            logger.info(
                "Proceso posterior omitido por configuración. anio=%s mes=%r filas_cargadas=%s",
                anio,
                mes,
                len(filas_insertar),
            )
            return jsonify({
                "ok": True,
                "mensaje": mensaje_carga_correcta,
                "aviso": False,
            })

        # Ejecutar el proceso adicional solo cuando la carga principal terminó.
        etapa = "ejecutar proceso posterior"
        try:
            ejecutar_proceso_posterior()
        except (HTTPError, URLError, TimeoutError, ValueError, RuntimeError):
            logger.exception(
                "La carga principal terminó, pero falló el proceso posterior. "
                "anio=%s mes=%r filas_cargadas=%s url=%s",
                anio,
                mes,
                len(filas_insertar),
                URL_PROCESO_POSTERIOR,
            )
            return jsonify({
                "ok": True,
                "mensaje": "La información se guardó correctamente, pero no se pudo completar el paso siguiente. Inténtalo de nuevo más tarde o contacta a soporte.",
                "registros_movidos": 0,
                "aviso": True,
            })
        except Exception:
            logger.exception(
                "Error inesperado en el proceso posterior. anio=%s mes=%r filas_cargadas=%s url=%s",
                anio,
                mes,
                len(filas_insertar),
                URL_PROCESO_POSTERIOR,
            )
            return jsonify({
                "ok": True,
                "mensaje": "La información se guardó correctamente, pero no se pudo completar el paso siguiente. Inténtalo de nuevo más tarde o contacta a soporte.",
                "registros_movidos": 0,
                "aviso": True,
            })

        return jsonify({
            "ok": True,
            "insertados": len(filas_insertar),
            "mensaje": mensaje_carga_correcta,
            "aviso": False,
        })
    except Exception as e:
        logger.exception(
            "Error durante carga HANA. etapa=%s file_id=%s anio=%s mes=%r "
            "ignorar_duplicados=%s filas_preparadas=%s tabla=%s",
            etapa,
            file_id,
            anio,
            mes,
            ignorar_duplicados,
            len(filas_insertar),
            tabla_destino if "tabla_destino" in locals() else "no determinada",
        )
        logger.error("Detalle completo del error HANA:\n%s", traceback.format_exc())
        if conn:
            try:
                conn.rollback()
                logger.info("Rollback ejecutado después del error HANA.")
            except Exception:
                logger.exception("También falló el rollback de la transacción HANA.")
        return jsonify({"ok": False, "error": "No se pudo procesar la información. Inténtalo de nuevo y, si el problema continúa, contacta a soporte."}), 500
    finally:
        if conn:
            conn.close()


if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG", "false").strip().lower() in {"1", "true", "yes", "on"}
    app.run(host="0.0.0.0", debug=debug, port=int(os.getenv("PORT", "5000")))
