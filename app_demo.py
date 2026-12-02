import os
import uuid
from datetime import datetime
import pandas as pd
from flask import Flask, render_template, request, jsonify
from werkzeug.utils import secure_filename
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret-key")
UPLOAD_FOLDER = os.getenv("UPLOAD_FOLDER", "temp_uploads")
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_CONTENT_LENGTH_MB", 25)) * 1024 * 1024

PERMITIR_ANIOS_FUTUROS = False

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

MESES_VALIDOS = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
]

COLUMNAS_METRICAS = ["Bar", "Pastelería", "Ficha Amigo", "Restaurant", "Total"]


def detectar_fila_encabezado(filepath: str) -> int:
    preview = pd.read_excel(filepath, sheet_name=0, header=None, nrows=15)
    for idx, row in preview.iterrows():
        valores = [str(v).strip().lower() for v in row.values if pd.notna(v)]
        if ("año" in valores or "anio" in valores) and "mes" in valores:
            return int(idx)
    return 4


def formatear_centro_costos(valor) -> str:
    texto = str(valor).strip()
    if texto.endswith(".0"):
        texto = texto[:-2]
    return texto.zfill(3)


def procesar_excel(filepath: str) -> tuple[pd.DataFrame, list[str]]:
    header_row = detectar_fila_encabezado(filepath)
    df = pd.read_excel(filepath, sheet_name=0, header=header_row)

    df = df.dropna(axis=1, how="all")
    df.columns = [str(col).replace("Ý", "í").strip() for col in df.columns]
    df = df.rename(columns={"Anio": "Año", "Unidad Id": "Centro de costos"})

    df["Año"] = df["Año"].ffill()
    df["Mes"] = df["Mes"].ffill()

    df_limpio = df[
        (df["Año"].astype(str).str.strip().str.lower() != "total") &
        (df["Mes"].astype(str).str.strip().isin(MESES_VALIDOS)) &
        (df["Centro de costos"].astype(str).str.strip().str.lower() != "total") &
        (df["Unidad"].astype(str).str.strip().str.lower() != "total")
    ].copy()

    df_limpio["Año"] = pd.to_numeric(df_limpio["Año"], errors="coerce").dropna().astype(int)

    if not PERMITIR_ANIOS_FUTUROS:
        df_limpio = df_limpio[df_limpio["Año"] <= datetime.now().year].copy()

    df_limpio["Mes"] = df_limpio["Mes"].astype(str).str.strip()
    df_limpio["Centro de costos"] = df_limpio["Centro de costos"].apply(formatear_centro_costos)
    df_limpio["Unidad"] = df_limpio["Unidad"].astype(str).str.strip()

    metricas = [col for col in COLUMNAS_METRICAS if col in df_limpio.columns]
    for col in metricas:
        df_limpio[col] = pd.to_numeric(df_limpio[col], errors="coerce").fillna(0)

    columnas = ["Año", "Mes", "Centro de costos", "Unidad"] + metricas
    return df_limpio[columnas], metricas


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No se envió archivo."}), 400

    file = request.files["file"]
    if not file.filename or not file.filename.lower().endswith((".xlsx", ".xls")):
        return jsonify({"ok": False, "error": "Formato inválido. Sube un .xlsx o .xls."}), 400

    file_id = str(uuid.uuid4())
    excel_path = os.path.join(UPLOAD_FOLDER, f"{file_id}_{secure_filename(file.filename)}")
    pkl_path = os.path.join(UPLOAD_FOLDER, f"{file_id}.pkl")

    try:
        file.save(excel_path)
        df_limpio, _ = procesar_excel(excel_path)

        if df_limpio.empty:
            return jsonify({"ok": False, "error": "No hay registros válidos en el archivo."}), 400

        df_limpio.to_pickle(pkl_path)
        anios = sorted(df_limpio["Año"].unique().tolist(), reverse=True)

        return jsonify({
            "ok": True,
            "file_id": file_id,
            "total_registros": int(len(df_limpio)),
            "anios": [int(a) for a in anios]
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    finally:
        if os.path.exists(excel_path):
            os.remove(excel_path)


@app.route("/datos/<file_id>/<int:anio>", methods=["GET"])
def obtener_datos(file_id: str, anio: int):
    try:
        uuid.UUID(file_id)
    except ValueError:
        return jsonify({"ok": False, "error": "ID inválido."}), 400

    pkl_path = os.path.join(UPLOAD_FOLDER, f"{file_id}.pkl")
    if not os.path.exists(pkl_path):
        return jsonify({"ok": False, "error": "Archivo no encontrado. Súbelo de nuevo."}), 404

    df = pd.read_pickle(pkl_path)
    df_anio = df[df["Año"] == anio].copy()

    mes = request.args.get("mes", "").strip()
    if mes:
        df_anio = df_anio[df_anio["Mes"] == mes]

    meses_disponibles = [m for m in MESES_VALIDOS if m in df[df["Año"] == anio]["Mes"].unique()]
    metricas = [col for col in COLUMNAS_METRICAS if col in df_anio.columns]
    totales = {col: float(df_anio[col].sum()) for col in metricas}

    return jsonify({
        "ok": True,
        "anio": anio,
        "metricas": metricas,
        "meses_disponibles": meses_disponibles,
        "total_filas": int(len(df_anio)),
        "totales": totales,
        "registros": df_anio.to_dict(orient="records")
    })


if __name__ == "__main__":
    app.run(debug=True, port=5000)