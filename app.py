import os
import random
import re
import secrets
import string
import tempfile
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

import qrcode
from flask import Flask, jsonify, render_template, request, send_file, send_from_directory, url_for
from flask_login import (
    LoginManager,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from dotenv import load_dotenv
from jinja2 import Environment, FileSystemLoader
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, NumberObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from auth import auth
from remoto import abrir_remoto
from models import CertificateRecord, GenerationAudit, Party, User, VehicleProfile, db

load_dotenv()
print("DATABASE_URL =", os.getenv("DATABASE_URL"))
app = Flask(__name__)

# === CONFIGURACIÓN DE LA BASE DE DATOS Y SEGURIDAD ===
# === CONFIGURACIÓN DE LA BASE DE DATOS Y SEGURIDAD ===

# SECRET_KEY
app.secret_key = os.environ.get("SECRET_KEY", "dev-key-cambiar-en-produccion")

# DATABASE_URL (ahora para MySQL)
database_url = os.environ.get("DATABASE_URL")

if not database_url:
    raise RuntimeError("DATABASE_URL no está configurada")

app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db.init_app(app)

# Configurar login manager
login_manager = LoginManager()
login_manager.login_view = "auth.login"
login_manager.login_message = "Debes iniciar sesión para acceder a esta página"
login_manager.init_app(app)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


app.register_blueprint(auth)

with app.app_context():
    try:
        db.create_all()
    except Exception as exc:
        print("WARN: no se pudieron crear tablas automáticamente:", exc)

env = Environment(loader=FileSystemLoader("templates"), autoescape=False)

Path("build").mkdir(exist_ok=True)

os.makedirs("generados", exist_ok=True)
os.makedirs("instance", exist_ok=True)

CERTIFICATE_SUFFIXES = ["remo5", "remo4", "remo3", "remo2", "remo", ""]

# Orden de los tipos de certificado: nuevo -> remo -> remo2 ... -> remo5
ORDEN_CERTIFICADOS = ["nuevo", "remo", "remo2", "remo3", "remo4", "remo5"]


def siguiente_tipo_certificado(actual):
    """Devuelve el siguiente tipo de renovación (nuevo→remo→remo2…remo5)."""
    actual = (actual or "").strip() or "nuevo"
    if actual not in ORDEN_CERTIFICADOS:
        return "nuevo"
    idx = ORDEN_CERTIFICADOS.index(actual)
    return ORDEN_CERTIFICADOS[min(idx + 1, len(ORDEN_CERTIFICADOS) - 1)]


def normalizar_placa(placa):
    """Mayúsculas y solo letras/números (quita espacios, guiones, etc.)."""
    return re.sub(r"[^A-Z0-9]", "", (placa or "").upper())


# Valores de la plantilla de muestra (placa PNY576): si aparecen en un PDF leído
# del FTP, el PDF es una plantilla sin rellenar y sus datos no sirven.
MARCADORES_PLANTILLA_MUESTRA = ("312422205", "PNY576")


def generar_codigo_verificacion():
    """Código 'V-' + 11 caracteres alfanuméricos en mayúscula (ej: V-WAU2FARF89T)."""
    alfabeto = string.ascii_uppercase + string.digits
    return "V-" + "".join(secrets.choice(alfabeto) for _ in range(11))


def _fecha_a_iso(valor):
    """Convierte 'AAAA-MM-DD' o 'DD/MM/AAAA' a 'AAAA-MM-DD'. None si no se puede."""
    valor = (valor or "").strip()
    for formato in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(valor, formato).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _motivo_pdf_no_confiable(parsed, placa_norm):
    """
    Devuelve un texto con el motivo si los datos leídos del PDF del FTP no son
    confiables para esta placa; None si se pueden usar.
    """
    placa_pdf = normalizar_placa(parsed.get("placa", ""))
    if placa_pdf and placa_pdf != placa_norm:
        return f"el PDF es de la placa {placa_pdf}, no de {placa_norm}"

    if placa_norm not in MARCADORES_PLANTILLA_MUESTRA:
        valores = " ".join(str(v) for v in parsed.values() if v)
        for marcador in MARCADORES_PLANTILLA_MUESTRA:
            if marcador in valores.upper():
                return f"el PDF trae datos de la plantilla de muestra ({marcador})"

    if not (parsed.get("persona") or parsed.get("marca")):
        return "el PDF no tiene propietario ni marca legibles"

    return None


def guardar_perfil_autocompletado(datos, registrar_certificado=True):
    placa = normalizar_placa(datos.get("placa", ""))
    if not placa:
        return

    nit = (datos.get("nit", "") or "").strip()
    persona = (datos.get("persona", "") or "").strip()

    owner = None
    if nit:
        owner = Party.query.filter_by(document_number=nit).first()
        if owner is None:
            owner = Party(document_number=nit, name=persona or nit, kind="company")
            db.session.add(owner)
        else:
            if persona:
                owner.name = persona
    elif persona:
        owner = Party.query.filter_by(name=persona).first()
        if owner is None:
            owner = Party(name=persona, kind="person")
            db.session.add(owner)

    if owner is not None:
        owner.phone = (datos.get("telefono", "") or "").strip() or owner.phone
        owner.email = (datos.get("correo_electronico", "") or "").strip() or owner.email
        owner.address = (
            (datos.get("direccion_notificacion", "") or "").strip() or owner.address
        )
        owner.city = (datos.get("ciudad", "") or "").strip() or owner.city
        owner.department = (
            (datos.get("departamento", "") or "").strip() or owner.department
        )

    vehicle = VehicleProfile.query.filter_by(plate=placa).first()
    if vehicle is None:
        vehicle = VehicleProfile(plate=placa)
        db.session.add(vehicle)

    if owner is not None:
        vehicle.owner = owner

    vehicle.marca = (datos.get("marca", "") or "").strip() or vehicle.marca
    vehicle.modelo = (datos.get("modelo", "") or "").strip() or vehicle.modelo
    vehicle.color = (datos.get("color", "") or "").strip() or vehicle.color
    vehicle.capacidad = (datos.get("capacidad", "") or "").strip() or vehicle.capacidad
    vehicle.tipo_transporte = (
        (datos.get("tipo_transporte", "") or "").strip() or vehicle.tipo_transporte
    )
    vehicle.clase_vehiculo = (
        (datos.get("clase_vehiculo", "") or "").strip() or vehicle.clase_vehiculo
    )
    vehicle.sistema_refrigeracion = (
        (datos.get("sistema_refrigeracion", "") or "").strip()
        or vehicle.sistema_refrigeracion
    )
    vehicle.codigo_verificacion = (
        (datos.get("codigo_verificacion", "") or "").strip()
        or vehicle.codigo_verificacion
    )
    vehicle.last_certificate_type = (
        (datos.get("tipo_certificado", "") or "").strip() or vehicle.last_certificate_type
    )
    if datos.get("es_trailer"):
        vehicle.trailer_plate = (
            (datos.get("placa_archivos", "") or "").strip() or vehicle.trailer_plate
        )
    else:
        vehicle.trailer_plate = None

    db.session.flush()
    if not registrar_certificado:
        return

    # Registrar esta inspección: así la próxima renovación puede autorrellenar
    # "fecha de la última inspección" con la fecha real de esta.
    tipo = (datos.get("tipo_certificado", "") or "").strip() or "nuevo"
    clave = f"{placa}{'' if tipo == 'nuevo' else tipo}"
    registro = CertificateRecord.query.filter_by(certificate_key=clave).first()
    if registro is None:
        registro = CertificateRecord(
            certificate_key=clave, plate=placa, certificate_type=tipo
        )
        db.session.add(registro)
    registro.vehicle_id = vehicle.id
    registro.party_id = owner.id if owner is not None else None
    registro.inspection_date = (datos.get("fecha_inspeccion", "") or "").strip() or None
    registro.expiration_date = (datos.get("fecha_vencimiento", "") or "").strip() or None
    registro.source_status = "generated"


def _datos_desde_pdf(data):
    """Convierte los marcadores 'X' del PDF a los valores que usa el formulario."""
    d = dict(data)
    for marca, valor in (
        ("clase_camioneta_check", "CAMIONETA"),
        ("clase_camion_check", "CAMION"),
        ("clase_moto_check", "MOTO"),
        ("clase_otro_check", "OTRO"),
    ):
        if d.get(marca) == "X":
            d["clase_vehiculo"] = valor
    if d.get("sistema_refrigeracion_si_check") == "X":
        d["sistema_refrigeracion"] = "SI"
    elif d.get("sistema_refrigeracion_no_check") == "X":
        d["sistema_refrigeracion"] = "NO"
    return d


# Campos del formulario que el perfil guardado debe tener para autorrellenar bien
CAMPOS_PERFIL = (
    "marca",
    "modelo",
    "color",
    "capacidad",
    "tipo_transporte",
    "clase_vehiculo",
    "sistema_refrigeracion",
    "persona",
    "nit",
    "telefono",
    "correo_electronico",
    "direccion_notificacion",
    "ciudad",
    "departamento",
)


def completar_perfil_desde_pdf(vehicle):
    """
    Devuelve los datos del perfil. Si le faltan campos (perfiles creados antes de
    corregir el guardado), los completa con el último certificado publicado del
    vehículo y los guarda, para no volver a consultar el hosting.
    """
    actual = serializar_autocompletado(vehicle)
    faltan = [c for c in CAMPOS_PERFIL if not actual.get(c)]
    if not faltan:
        return actual

    try:
        payload, error = buscar_autocompletado_en_ftp(vehicle.plate)
        if error or not payload or payload.get("unreadable"):
            return actual

        pdf = _datos_desde_pdf(payload["data"])
        nuevos = {c: pdf[c] for c in faltan if pdf.get(c)}
        if not nuevos:
            return actual

        datos = {"placa": vehicle.plate, **nuevos}
        if vehicle.owner is not None:  # se conserva el propietario ya registrado
            datos.setdefault("persona", vehicle.owner.name or "")
            datos.setdefault("nit", vehicle.owner.document_number or "")
        guardar_perfil_autocompletado(datos, registrar_certificado=False)
        db.session.commit()
        return serializar_autocompletado(vehicle)
    except Exception as exc:  # nunca debe romper la búsqueda
        db.session.rollback()
        print(f"AUTOCOMPLETAR: no se pudo completar {vehicle.plate} desde el PDF: {exc}")
        return actual


def ultimo_tipo_certificado_de(vehicle):
    """
    Último tipo de certificado generado para el vehículo. Usa el dato guardado en
    el perfil; si no existe (perfiles creados antes de corregir el guardado), lo
    deduce del historial de generaciones exitosas.
    """
    if vehicle.last_certificate_type:
        return vehicle.last_certificate_type

    placas = [vehicle.plate]
    if vehicle.trailer_plate:
        placas.append(vehicle.trailer_plate)
    auditoria = (
        GenerationAudit.query.filter(
            GenerationAudit.plate.in_(placas), GenerationAudit.status == "success"
        )
        .order_by(GenerationAudit.created_at.desc())
        .first()
    )
    return auditoria.certificate_type if auditoria else ""


def fecha_ultima_inspeccion_de(vehicle):
    """Fecha (AAAA-MM-DD) de la inspección más reciente registrada del vehículo."""
    fechas = [
        iso
        for iso in (_fecha_a_iso(c.inspection_date) for c in vehicle.certificates)
        if iso
    ]
    return max(fechas) if fechas else ""


@app.route("/_debug/autocompletar/placa/<placa>", methods=["GET"])
def debug_autocompletar_por_placa(placa):
    """Ruta de depuración: llama al buscador FTP sin requerir login.
    Úsala solo para probar desde el navegador: /_debug/autocompletar/placa/PLACA
    """
    placa_norm = normalizar_placa(placa)
    if not placa_norm:
        return jsonify({"ok": False, "message": "Placa inválida"}), 400

    payload, error = buscar_autocompletado_en_ftp(placa_norm)
    if error:
        return jsonify({"ok": False, "message": f"Error consultando el hosting: {error}"}), 500

    if payload is None:
        return jsonify({"ok": False, "message": f"No se encontró certificado remoto para la placa {placa_norm}."})

    return jsonify({"ok": True, "data": payload["data"], "index_url": payload.get("index_url"), "viewer_url": payload.get("viewer_url"), "remote_pdf_url": payload.get("remote_pdf_url"), "certificate_key": payload.get("certificate_key")})


def serializar_autocompletado(vehicle):
    owner = vehicle.owner
    return {
        "placa": vehicle.plate,
        "marca": vehicle.marca or "",
        "modelo": vehicle.modelo or "",
        "color": vehicle.color or "",
        "capacidad": vehicle.capacidad or "",
        "tipo_transporte": vehicle.tipo_transporte or "",
        "codigo_verificacion": vehicle.codigo_verificacion or "",
        "clase_vehiculo": vehicle.clase_vehiculo or "",
        "sistema_refrigeracion": vehicle.sistema_refrigeracion or "",
        # Tipo sugerido para el nuevo certificado (la siguiente renovación)
        "tipo_certificado": siguiente_tipo_certificado(
            ultimo_tipo_certificado_de(vehicle)
        )
        if ultimo_tipo_certificado_de(vehicle)
        else "nuevo",
        "ultimo_certificado": ultimo_tipo_certificado_de(vehicle),
        "fecha_ultima_inspeccion": fecha_ultima_inspeccion_de(vehicle),
        "es_trailer": bool(vehicle.trailer_plate),
        "placa_trailer": vehicle.trailer_plate or "",
        "persona": owner.name if owner else "",
        "nit": owner.document_number if owner else "",
        "telefono": owner.phone if owner else "",
        "correo_electronico": owner.email if owner else "",
        "direccion_notificacion": owner.address if owner else "",
        "ciudad": owner.city if owner else "",
        "departamento": owner.department if owner else "",
    }


def _normalize_text(value):
    return re.sub(r"\s+", " ", (value or "")).strip()


def _normalize_key(value):
    return re.sub(r"[^a-z0-9]+", "", _normalize_text(value).lower())


def _alias_pattern(alias):
    # Evita falsos positivos tipo "nit" dentro de "sanitaria".
    return re.compile(rf"(?:^|\b){re.escape(alias)}(?:\b)\s*:?(.*)$", re.I)


def _extract_form_fields(reader):
    fields = {}
    raw_fields = reader.get_fields() or {}
    for field_name, field_data in raw_fields.items():
        if not field_data:
            continue
        field_value = field_data.get("/V")
        if field_value is None:
            continue
        fields[str(field_name)] = _normalize_text(str(field_value))

    # Los PDF que publica la app conservan los campos como anotaciones (widgets)
    # pero sin el formulario global (/AcroForm), por lo que get_fields() sale
    # vacío aunque los valores estén ahí. Se leen directamente de las anotaciones.
    for page in reader.pages:
        for annot in page.get("/Annots") or []:
            try:
                annot = annot.get_object()
                parent = annot.get("/Parent")
                parent = parent.get_object() if parent else None
                name = annot.get("/T") or (parent.get("/T") if parent else None)
                value = annot.get("/V")
                if value is None and parent:
                    value = parent.get("/V")
            except Exception:
                continue
            if not name or value is None:
                continue
            value = _normalize_text(str(value))
            if not value or value == "/Off":
                continue
            fields.setdefault(str(name), value)
    return fields


def _form_field_value(form_fields, candidate_names):
    normalized_map = {_normalize_key(k): v for k, v in form_fields.items() if v}
    for name in candidate_names:
        wanted = _normalize_key(name)
        for key_norm, value in normalized_map.items():
            if key_norm == wanted:
                return _normalize_text(value)
    return ""


def _first_regex_group(text, patterns):
    if not text:
        return ""
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I | re.S)
        if match:
            return _normalize_text(match.group(1))
    return ""


def _extract_date_iso(text):
    # 2026-07-21
    direct = _first_regex_group(text, [r"\b(\d{4}-\d{2}-\d{2})\b"])
    if direct:
        return direct

    # 21/07/2026 -> 2026-07-21
    dmy = _first_regex_group(text, [r"\b(\d{1,2}/\d{1,2}/\d{4})\b"])
    if dmy:
        try:
            dt = datetime.strptime(dmy, "%d/%m/%Y")
            return dt.strftime("%Y-%m-%d")
        except Exception:
            return dmy
    return ""


def _extract_labeled_value(text, label, next_labels):
    """Extrae el valor entre una etiqueta y la siguiente etiqueta conocida."""
    if not text:
        return ""

    next_pattern = "|".join(re.escape(item) for item in next_labels)
    pattern = (
        rf"(?<![A-Z0-9]){re.escape(label)}(?![A-Z0-9])\s*:?[ \t]*"
        rf"(.+?)"
        rf"(?=\s*(?:{next_pattern})\s*:|$)"
    )
    match = re.search(pattern, text, flags=re.I | re.S)
    if not match:
        return ""

    value = _normalize_text(match.group(1))
    # Si quedó solo la misma etiqueta por mala lectura, no usar.
    if _normalize_key(value) == _normalize_key(label):
        return ""
    return value


def _sanitize_nit(value):
    value = _normalize_text(value)
    if not value:
        return ""

    # Permite formatos tipo 901425959 o 901425959-1
    nit_match = re.search(r"\b(\d{6,15}(?:-\d)?)\b", value)
    if nit_match:
        return nit_match.group(1)

    # Si no hay estructura numérica válida, se descarta.
    return ""


def _checkbox_value(form_fields, candidate_names):
    normalized_map = {_normalize_key(k): (v or "") for k, v in form_fields.items()}
    for name in candidate_names:
        raw_value = normalized_map.get(_normalize_key(name), "")
        if str(raw_value).strip().lower() in {"on", "x", "true", "yes", "1"}:
            return "X"
    return ""


def _extract_value_from_lines(page_text, aliases):
    lines = [_normalize_text(line) for line in page_text.splitlines() if _normalize_text(line)]
    regexes = [_alias_pattern(alias) for alias in aliases]

    normalized_aliases = [_normalize_key(alias) for alias in aliases]

    def looks_like_label(line):
        normalized_line = _normalize_key(line)
        return any(normalized_line.startswith(alias) for alias in normalized_aliases)

    for idx, line in enumerate(lines):
        for regex in regexes:
            match = regex.search(line)
            if not match:
                continue

            inline_value = _normalize_text(match.group(1))
            if inline_value:
                return inline_value

            for next_line in lines[idx + 1 : idx + 4]:
                if next_line and not looks_like_label(next_line):
                    return next_line
    return ""


def _extract_semantic_value(form_fields, page_texts, aliases):
    alias_keys = [_normalize_key(alias) for alias in aliases]

    for field_name, field_value in form_fields.items():
        normalized_name = _normalize_key(field_name)
        if any(normalized_name == alias or normalized_name.startswith(alias) for alias in alias_keys):
            if field_value:
                return field_value

    for page_text in page_texts:
        value = _extract_value_from_lines(page_text, aliases)
        if value:
            return value

    return ""


def _clean_extracted_value(field_name, value):
    value = _normalize_text(value)
    if not value:
        return ""

    # Quitar prefijos de etiqueta si vienen dentro del valor.
    prefixes = {
        "marca": ["marca"],
        "modelo": ["modelo"],
        "color": ["color"],
        "capacidad": ["capacidad"],
        "persona": ["persona", "nombre del propietario"],
        "nit": ["nit", "numero de documento", "número de documento"],
        "codigo_verificacion": ["codigo de verificacion", "código de verificación"],
        "tipo_transporte": ["tipo de transporte", "tipo de alimento transportado"],
        "ciudad": ["ciudad", "municipio"],
        "departamento": ["departamento"],
        "direccion_notificacion": ["direccion de notificacion", "dirección de notificación"],
        "telefono": ["telefonos", "teléfono", "telefono"],
        "correo_electronico": ["correo electronico", "correo electrónico"],
    }
    normalized = _normalize_key(value)
    for prefix in prefixes.get(field_name, []):
        prefix_norm = _normalize_key(prefix)
        if normalized.startswith(prefix_norm):
            value = re.sub(rf"^{re.escape(prefix)}\s*:?\s*", "", value, flags=re.I).strip()
            break

    # Cortes defensivos para no arrastrar campos siguientes.
    stop_tokens = {
        "marca": ["MODELO", "COLOR", "CAPACIDAD"],
        "modelo": ["COLOR", "CAPACIDAD", "PERSONA"],
        "color": ["CAPACIDAD", "PERSONA", "NIT"],
        "capacidad": ["PERSONA", "NIT", "CODIGO"],
        "persona": ["NIT", "CODIGO", "PLACA"],
        "nit": ["CODIGO", "PLACA", "NUMERO DE INSPECCION"],
        "tipo_transporte": ["SISTEMA DE REFRIGERACION", "SISTEMA DE REFRIGERACIÓN"],
        "telefono": ["CORREO", "DIRECCION", "DIRECCIÓN"],
    }

    upper_value = value.upper()
    for token in stop_tokens.get(field_name, []):
        idx = upper_value.find(token)
        if idx > 0:
            value = value[:idx].strip(" :-")
            upper_value = value.upper()

    return value


def _parse_autocomplete_pdf(pdf_path):
    reader = PdfReader(pdf_path)
    form_fields = _extract_form_fields(reader)
    page_texts = [(page.extract_text() or "") for page in reader.pages]
    page1 = page_texts[0] if len(page_texts) >= 1 else ""
    page2 = page_texts[1] if len(page_texts) >= 2 else page1
    all_text = "\n".join(page_texts)

    data = {
        # Contrato de campos exactos que me pasaste.
        "fecha_inspeccion": _form_field_value(form_fields, ["fecha_inspeccion"]),
        "placa": _form_field_value(form_fields, ["placa"]),
        "marca": _form_field_value(form_fields, ["marca"]),
        "modelo": _form_field_value(form_fields, ["modelo"]),
        "color": _form_field_value(form_fields, ["color"]),
        "capacidad": _form_field_value(form_fields, ["capacidad"]),
        "persona": _form_field_value(form_fields, ["persona"]),
        "nit": _form_field_value(form_fields, ["nit"]),
        "codigo_verificacion": _form_field_value(form_fields, ["codigo_verificacion"]),
        # Página 2 trae el texto completo; la 1 lo trae partido en dos líneas
        "tipo_transporte": _form_field_value(
            form_fields, ["tipodealimento", "tipodetransporte"]
        )
        or _normalize_text(
            _form_field_value(form_fields, ["tipodetransporte_1"])
            + " "
            + _form_field_value(form_fields, ["tipodetransporte_2"])
        ),
        "fecha_vencimiento": _form_field_value(form_fields, ["fecha_vencimiento"]),
        "fecha_acta": _form_field_value(form_fields, ["fecha_acta"]),
        "numero_inspeccion": _form_field_value(form_fields, ["numero_inspeccion"]),
        "telefonos": _form_field_value(form_fields, ["telefonos"]),
        "telefono": _form_field_value(form_fields, ["telefonos", "telefono", "teléfono"]),
        "correo_electronico": _form_field_value(form_fields, ["correo_electronico"]),
        "direccion_notificacion": _form_field_value(form_fields, ["direccion_notificacion"]),
        "departamento": _form_field_value(form_fields, ["departamento"]),
        "ciudad": _form_field_value(form_fields, ["ciudad"]),
        "fecha_ultima_inspeccion": _form_field_value(form_fields, ["fecha_ultima_inspeccion"]),
        "clase_camioneta_check": _checkbox_value(form_fields, ["clase_camioneta_check"]),
        "clase_camion_check": _checkbox_value(form_fields, ["clase_camion_check"]),
        "clase_moto_check": _checkbox_value(form_fields, ["clase_moto_check"]),
        "clase_otro_check": _checkbox_value(form_fields, ["clase_otro_check"]),
        "clase_otro_especifique": _form_field_value(form_fields, ["clase_otro_especifique"]),
        "sistema_refrigeracion_si_check": _checkbox_value(form_fields, ["sistema_refrigeracion_si_check"]),
        "sistema_refrigeracion_no_check": _checkbox_value(
            form_fields,
            ["sistema_refrigeracion_no_check", "sistema_refrigeración_no_check"],
        ),
    }

    # Valores leídos exactamente de los campos del PDF: no se "limpian" después
    # (la limpieza es solo para texto adivinado y dañaría nombres reales, p. ej.
    # cortaría "BENITEZ" por contener "NIT").
    valores_exactos = {k for k, v in data.items() if v}

    # Fallback regex estricto: prioriza la página 2 para evitar texto legal de la página 1.
    if not data["persona"]:
        data["persona"] = _first_regex_group(
            page2,
            [r"NOMBRE\s+DEL\s+PROPIETARIO\s+([A-Z0-9\s\.\-]+?)\s+(?:DOCUMENTO|CC|CE|NIT)"]
        )

    if not data["nit"]:
        data["nit"] = _first_regex_group(
            page2,
            [r"NUMERO\s+DE\s+DOCUMENTO\s+([0-9]{5,20})", r"N[ÚU]MERO\s+DE\s+DOCUMENTO\s+([0-9]{5,20})"],
        )

    if not data["placa"]:
        data["placa"] = _first_regex_group(
            page2,
            [r"PLACA\s+DEL\s+VEH[ÍI]CULO\s+([A-Z0-9\-]{4,12})"],
        )

    if not data["telefono"]:
        data["telefono"] = _first_regex_group(
            page2,
            [r"TELEFONOS\s+([0-9\s\-]{7,25})", r"TEL[ÉE]FONOS\s+([0-9\s\-]{7,25})"],
        )

    if not data["correo_electronico"]:
        data["correo_electronico"] = _first_regex_group(
            page2,
            [r"CORREO\s+ELECTR[ÓO]NICO\s+DEL\s+PROPIETARIO\s+([A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,})"],
        )

    if not data["direccion_notificacion"]:
        data["direccion_notificacion"] = _first_regex_group(
            page2,
            [r"DIRECCI[ÓO]N\s+DE\s+NOTIFICACI[ÓO]N\s+(.+?)\s+(?:DEPARTAMENTO|MUNICIPIO|CLASE)"],
        )

    if not data["departamento"]:
        data["departamento"] = _first_regex_group(
            page2,
            [r"DEPARTAMENTO\s+([A-Z\s]+?)\s+MUNICIPIO"],
        )

    if not data["ciudad"]:
        data["ciudad"] = _first_regex_group(
            page2,
            [r"MUNICIPIO\s+([A-Z\s]+?)\s+CLASE", r"CIUDAD\s+([A-Z\s]+?)\s+FECHA"],
        )

    if not data["marca"] or not data["modelo"] or not data["color"]:
        trio = re.search(
            r"MARCA\s+(.+?)\s+MODELO\s+(.+?)\s+COLOR\s+(.+?)\s+(?:TIPO\s+DE\s+ALIMENTO|SISTEMA|$)",
            page2,
            flags=re.I | re.S,
        )
        if trio:
            if not data["marca"]:
                data["marca"] = _normalize_text(trio.group(1))
            if not data["modelo"]:
                data["modelo"] = _normalize_text(trio.group(2))
            if not data["color"]:
                data["color"] = _normalize_text(trio.group(3))

    if not data["tipo_transporte"]:
        data["tipo_transporte"] = _first_regex_group(
            page2,
            [r"TIPO\s+DE\s+ALIMENTO\s+TRANSPORTADO\s+(.+?)\s+SISTEMA\s+DE\s+REFRIGERACI[ÓO]N"],
        )

    if not data["capacidad"]:
        data["capacidad"] = _first_regex_group(
            page1,
            [r"Capacidad\s*:?\s*([A-Z0-9\s\.,\-]+?)\s+Persona", r"CAPACIDAD\s*:?\s*([A-Z0-9\s\.,\-]+)"],
        )

    if not data["codigo_verificacion"]:
        data["codigo_verificacion"] = _first_regex_group(
            page1,
            [r"C[ÓO]DIGO\s+DE\s+VERIFICACI[ÓO]N\s*:?\s*([A-Z0-9\-]+)"],
        )

    if not data["fecha_inspeccion"]:
        data["fecha_inspeccion"] = _extract_date_iso(page1) or _extract_date_iso(page2)

    # Fallback final: bloque de etiquetas de la página 1 del certificado.
    page1_labels = [
        "Placa",
        "Marca",
        "Modelo",
        "Color",
        "Capacidad",
        "Persona",
        "Nit",
        "Código de verificación",
        "Codigo de verificacion",
    ]

    if not data["placa"]:
        data["placa"] = _extract_labeled_value(page1, "Placa", page1_labels)
    if not data["marca"]:
        data["marca"] = _extract_labeled_value(page1, "Marca", page1_labels)
    if not data["modelo"]:
        data["modelo"] = _extract_labeled_value(page1, "Modelo", page1_labels)
    if not data["color"]:
        data["color"] = _extract_labeled_value(page1, "Color", page1_labels)
    if not data["capacidad"]:
        data["capacidad"] = _extract_labeled_value(page1, "Capacidad", page1_labels)
    if not data["persona"]:
        data["persona"] = _extract_labeled_value(page1, "Persona", page1_labels)
    if not data["nit"]:
        data["nit"] = _extract_labeled_value(page1, "Nit", page1_labels)
    if not data["codigo_verificacion"]:
        data["codigo_verificacion"] = _extract_labeled_value(
            page1,
            "Código de verificación",
            page1_labels,
        ) or _extract_labeled_value(page1, "Codigo de verificacion", page1_labels)

    if not data["tipo_transporte"]:
        data["tipo_transporte"] = _first_regex_group(
            page1,
            [
                r"para\s+el\s+transporte\s+de\s+(.+?)\s+Esta\s+certificaci[óo]n",
                r"para\s+el\s+transporte\s+de\s+(.+?)\s+De\s+conformidad",
            ],
        )

    # Limpieza final y guardrails: no aceptar valores contaminados por etiquetas.
    for key in list(data.keys()):
        if key in valores_exactos:
            continue
        cleaned = _clean_extracted_value(key, data.get(key, ""))

        # Si el valor contiene muchas etiquetas, se descarta para no llenar basura.
        upper = cleaned.upper()
        contamination_tokens = [
            "SISTEMA DE REFRIGERACION",
            "CORREO ELECTRONICO",
            "NUMERO DE INSPECCION",
            "LEY 715",
            "MUNICIPIO DE ITAGUI",
        ]
        hits = sum(1 for token in contamination_tokens if token in upper)
        if hits >= 2:
            cleaned = ""

        if key == "nit":
            cleaned = _sanitize_nit(cleaned)

        data[key] = cleaned

    return data


def buscar_autocompletado_en_ftp(placa_norm):
    """
    Busca el certificado más reciente y legible de la placa entre los publicados
    en el hosting (por HTTPS o, de respaldo, FTP; ver remoto.py).
    """
    base_publica = "https://itaguigov-com.us.stackstaging.com"
    carpeta_visor = quote("___ Busqueda de certificados electronicos __._files")

    try:
        remoto = abrir_remoto()
    except Exception as exc:
        return None, str(exc)

    try:
        visor_files = set(remoto.listar("visor"))

        # Certificados de esta placa publicados, del más reciente
        # (remo5) al más antiguo (nuevo)
        candidatos = []
        for suffix in CERTIFICATE_SUFFIXES:
            key = f"{placa_norm}{suffix}"
            if f"{key}.pdf" in visor_files:
                candidatos.append((key, suffix or "nuevo"))

        if not candidatos:
            return None, None

        def urls_de(key):
            return {
                "index_url": f"{base_publica}/index{key}.html",
                "viewer_url": f"{base_publica}/{carpeta_visor}/{quote(key + '.html')}",
                "remote_pdf_url": f"{base_publica}/{carpeta_visor}/{quote(key + '.pdf')}",
                "certificate_key": key,
            }

        motivos = []
        for cert_key, cert_type in candidatos:
            pdf_file = f"{cert_key}.pdf"

            temp_path = None
            try:
                with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as temp_file:
                    temp_path = temp_file.name
                    temp_file.write(remoto.descargar("visor", pdf_file))

                parsed = _parse_autocomplete_pdf(temp_path)
            finally:
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)

            motivo = _motivo_pdf_no_confiable(parsed, placa_norm)
            if motivo:
                # Este PDF no sirve: se prueba con el certificado anterior
                print(f"AUTOCOMPLETAR: se descarta {pdf_file}: {motivo}")
                motivos.append(f"{pdf_file}: {motivo}")
                continue

            parsed["placa"] = parsed.get("placa") or placa_norm
            parsed["tipo_certificado"] = cert_type
            return {"data": parsed, **urls_de(cert_key)}, None

        # Hay certificados publicados pero ninguno legible: se informa cuál fue
        # el último para poder sugerir la siguiente renovación.
        ultimo_key, ultimo_tipo = candidatos[0]
        return {
            "data": {"placa": placa_norm, "tipo_certificado": ultimo_tipo},
            "unreadable": "; ".join(motivos),
            **urls_de(ultimo_key),
        }, None
    except Exception as exc:
        return None, str(exc)
    finally:
        remoto.cerrar()


def dividir_tipo_transporte(texto, palabras_linea1=3):
    """Divide el tipo de transporte en dos líneas - Página 1"""
    if not texto:
        return {"tipodetransporte_1": "", "tipodetransporte_2": ""}

    palabras = texto.split()

    if len(palabras) <= palabras_linea1:
        return {"tipodetransporte_1": texto, "tipodetransporte_2": ""}

    return {
        "tipodetransporte_1": " ".join(palabras[:palabras_linea1]),
        "tipodetransporte_2": " ".join(palabras[palabras_linea1:]),
    }


def cm_to_points(cm):
    """Convierte centímetros a puntos (1 cm = 28.3465 puntos)"""
    return cm * 28.3465


def generar_numero_acta(fecha_inspeccion, placa):
    """
    Genera número de acta en formato YYYYMMDDPLACA
    Ejemplo: 20260120PRY576
    """
    try:
        fecha_obj = datetime.strptime(fecha_inspeccion, "%Y-%m-%d")
        fecha_formateada = fecha_obj.strftime("%Y%m%d")
        return f"{fecha_formateada}{placa}"
    except:
        return f"{placa}"


def generar_numero_inspeccion(placa):
    """
    Genera número de inspección con 5 dígitos aleatorios + PLACA
    Ejemplo: 16560PRY576
    """
    aleatorio = random.randint(10000, 99999)
    return f"{aleatorio}{placa}"


def convertir_fecha_formato_acta(fecha_inspeccion):
    """
    Convierte fecha de YYYY-MM-DD a DD/MM/YYYY
    Ejemplo: 2026-01-20 → 20/01/2026
    """
    try:
        fecha_obj = datetime.strptime(fecha_inspeccion, "%Y-%m-%d")
        return fecha_obj.strftime("%d/%m/%Y")
    except:
        return fecha_inspeccion


def convertir_fecha_formato_firma(fecha_inspeccion):
    """
    Convierte fecha para el formato de firma en página 4
    Retorna: {'dia': '20', 'mes': 'ENERO', 'anio': '2026'}
    """
    try:
        fecha_obj = datetime.strptime(fecha_inspeccion, "%Y-%m-%d")

        meses = {
            1: "ENERO",
            2: "FEBRERO",
            3: "MARZO",
            4: "ABRIL",
            5: "MAYO",
            6: "JUNIO",
            7: "JULIO",
            8: "AGOSTO",
            9: "SEPTIEMBRE",
            10: "OCTUBRE",
            11: "NOVIEMBRE",
            12: "DICIEMBRE",
        }

        return {
            "dia": f"{fecha_obj.day:02d}",
            "mes": meses[fecha_obj.month],
            "anio": str(fecha_obj.year),
        }
    except:
        return {"dia": "", "mes": "", "anio": ""}


def generar_overlay_fecha_firma(fecha_firma):
    """
    Dibuja la frase de la fecha de la página 4 ("en la visita, hoy DD mes MES
    del año AAAA en la Ciudad de ITAGUI.") con día, mes y año en negrita y los
    conectores en normal. Tapa la línea original (texto fijo + campos de ancho
    fijo, que hacían que los meses largos se montaran y los cortos dejaran hueco)
    y la reescribe con el espacio que ocupe cada mes.

    Returns:
        BytesIO con una página de 612x792 pt lista para hacer merge.
    """
    y = 293.07
    size = 9.014
    x_inicio = 54.59
    # Línea original llega hasta ~335 pt; tapamos al menos hasta ahí
    x_fin_tapado = 340

    tramos = [
        ("en la visita, hoy ", "Helvetica"),
        (fecha_firma["dia"], "Helvetica-Bold"),
        (" mes ", "Helvetica"),
        (fecha_firma["mes"], "Helvetica-Bold"),
        (" del año ", "Helvetica"),
        (fecha_firma["anio"], "Helvetica-Bold"),
        (" en la Ciudad de ITAGUI.", "Helvetica"),
    ]

    buffer = BytesIO()
    c = canvas.Canvas(buffer, pagesize=(612, 792))

    # Tapar la línea original
    c.setFillColorRGB(1, 1, 1)
    c.rect(x_inicio - 2, y - 2.5, x_fin_tapado - (x_inicio - 2), 9, stroke=0, fill=1)

    # Escribir la frase completa con negrita donde corresponde
    c.setFillColorRGB(0, 0, 0)
    x = x_inicio
    for texto, fuente in tramos:
        c.setFont(fuente, size)
        c.drawString(x, y, texto)
        x += stringWidth(texto, fuente, size)

    c.save()
    buffer.seek(0)
    return buffer


def generar_link_certificado(placa, tipo_certificado):
    """
    Genera el link de verificación del certificado

    Args:
        placa: Placa del vehículo (ej: PRY576)
        tipo_certificado: nuevo, remo, remo2, remo3, remo4, remo5

    Returns:
        URL completa del certificado
    """
    base_url = "https://itaguigov-com.us.stackstaging.com/index"

    if tipo_certificado == "nuevo":
        return f"{base_url}{placa}.html"
    else:
        return f"{base_url}{placa}{tipo_certificado}.html"


def generar_qr_code(link):
    """
    Genera un código QR a partir del link

    Args:
        link: URL completa del certificado

    Returns:
        PIL Image del código QR
    """
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=10,
        border=4,
    )
    qr.add_data(link)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")
    return img


def generar_certificado(datos):
    """Genera el certificado PDF con los datos proporcionados"""
    try:
        # Leer la plantilla
        reader = PdfReader("plantilla/pny_prueba.pdf")
        writer = PdfWriter()

        # Agregar todas las páginas
        writer.append(reader)

        # Usar placa_archivos para nombres de archivos
        placa_display = datos.get("placa", "")  # Placa completa para mostrar
        placa_archivos = datos.get("placa_archivos", placa_display)  # Para archivos

        # Dividir tipo de transporte (Página 1: 2 palabras)
        tipo_dividido = dividir_tipo_transporte(
            datos.get("tipo_transporte", ""), palabras_linea1=3
        )

        # Generar campos automáticos
        placa = datos.get("placa", "")
        fecha_inspeccion = datos.get("fecha_inspeccion", "")
        tipo_certificado = datos.get("tipo_certificado", "nuevo")

        #################################
        #################################

        print("\n===== DEBUG CERTIFICADO =====")
        print("TIPO:", tipo_certificado)
        print("PLACA:", placa)
        print("PLACA_ARCHIVOS:", placa_archivos)

        #################################
        #################################

        numero_acta = generar_numero_acta(fecha_inspeccion, placa)
        numero_inspeccion = generar_numero_inspeccion(placa)
        fecha_acta = convertir_fecha_formato_acta(fecha_inspeccion)
        fecha_firma = convertir_fecha_formato_firma(fecha_inspeccion)
        link_certificado = generar_link_certificado(placa, tipo_certificado)

        #################################
        #################################

        print("LINK:", link_certificado)
        print("=============================\n")

        #################################
        #################################

        # Generar código QR
        qr_image = generar_qr_code(link_certificado)

        # Guardar QR temporalmente
        qr_buffer = BytesIO()
        qr_image.save(qr_buffer, format="PNG")
        qr_buffer.seek(0)

        # === DETERMINAR QUÉ CHECKBOXES MARCAR ===
        sistema_refrigeracion = datos.get("sistema_refrigeracion", "NO")
        clase_vehiculo = datos.get("clase_vehiculo", "CAMION")

        # Sistema de refrigeración
        refri_si = "X" if sistema_refrigeracion == "SI" else ""
        refri_no = "X" if sistema_refrigeracion == "NO" else ""

        # Clase de vehículo
        check_camioneta = "X" if clase_vehiculo == "CAMIONETA" else ""
        check_camion = "X" if clase_vehiculo == "CAMION" else ""
        check_moto = "X" if clase_vehiculo == "MOTO" else ""
        check_otro = "X" if clase_vehiculo == "OTRO" else ""

        # PÁGINA 1 - Datos del formulario
        datos_pagina1 = {
            "placa": str(datos.get("placa", "")),
            "marca": str(datos.get("marca", "")),
            "modelo": str(datos.get("modelo", "")),
            "color": str(datos.get("color", "")),
            "capacidad": str(datos.get("capacidad", "")),
            "persona": str(datos.get("persona", "")),
            "nit": str(datos.get("nit", "")),
            "codigo_verificacion": str(datos.get("codigo_verificacion", "")),
            "fecha_inspeccion": str(datos.get("fecha_inspeccion", "")),
            "fecha_inspeccion2": str(datos.get("fecha_inspeccion", "")),
            "fecha_vencimiento": str(datos.get("fecha_vencimiento", "")),
            "tipo_transporte": str(datos.get("tipo_transporte", "")),
            "tipodetransporte_1": str(tipo_dividido["tipodetransporte_1"]),
            "tipodetransporte_2": str(tipo_dividido["tipodetransporte_2"]),
            "link_certificado": link_certificado,
        }

        # PÁGINA 2 - Datos del acta
        datos_pagina2 = {
            # Campos duplicados de página 1 (con _2)
            "placa_2": str(datos.get("placa", "")),
            "marca_2": str(datos.get("marca", "")),
            "modelo_2": str(datos.get("modelo", "")),
            "color_2": str(datos.get("color", "")),
            "persona_2": str(datos.get("persona", "")),
            "nit_2": str(datos.get("nit", "")),
            # Tipo de alimento completo (sin split)
            "tipodealimento": str(datos.get("tipo_transporte", "")),
            # Campos específicos de página 2
            "ciudad": str(datos.get("ciudad", "")),
            "direccion_notificacion": str(datos.get("direccion_notificacion", "")),
            "departamento": str(datos.get("departamento", "")),
            "telefonos": str(datos.get("telefono", "")),
            "correo_electronico": str(datos.get("correo_electronico", "")),
            "fecha_ultima_inspeccion": str(datos.get("fecha_ultima_inspeccion", "")),
            "numero_acta": numero_acta,
            "numero_inspeccion": numero_inspeccion,
            "fecha_acta": fecha_acta,
            # Campo "Otro" especifique
            "clase_otro_especifique": str(datos.get("clase_otro_especifique", "")),
            # === CHECKBOXES CON X ===
            "sistema_refrigeracion_si_check": refri_si,
            "sistema_refrigeracion_no_check": refri_no,
            "clase_camioneta_check": check_camioneta,
            "clase_camion_check": check_camion,
            "clase_moto_check": check_moto,
            "clase_otro_check": check_otro,
        }

        # === GENERAR NOMBRE DE ARCHIVO CON PLACA DEL TRAILER ===
        placa_limpia = placa_archivos.replace(" ", "_")

        if tipo_certificado != "nuevo":
            nombre_archivo = f"{placa_limpia}{tipo_certificado}.pdf"
        else:
            nombre_archivo = f"{placa_limpia}.pdf"

        # Actualizar cada página por separado
        if len(writer.pages) >= 1:
            writer.update_page_form_field_values(writer.pages[0], datos_pagina1)

        if len(writer.pages) >= 2:
            writer.update_page_form_field_values(writer.pages[1], datos_pagina2)

        # Página 3 no tiene campos (estática)

        # Página 4: la fecha de firma NO usa campos de formulario; se dibuja
        # con overlay (ver generar_overlay_fecha_firma) para que la negrita
        # y el espaciado se ajusten al mes.

        # === YA NO MANEJAMOS RADIO BUTTONS MANUALMENTE ===
        # (Eliminada toda la sección anterior de radio buttons)

        # === INSERTAR CÓDIGO QR EN LA PÁGINA 1 ===
        # Primero guardamos el PDF con los campos rellenados
        temp_path = os.path.join("generados", "temp_sin_qr.pdf")
        with open(temp_path, "wb") as temp_file:
            writer.write(temp_file)

        # Ahora usamos ReportLab para agregar el QR
        # Crear overlay con el QR
        qr_overlay_path = os.path.join("generados", "qr_overlay.pdf")
        c = canvas.Canvas(qr_overlay_path)

        # --- Posición y tamaño del QR en CM ---
        pos_x_cm = 16.60
        pos_y_cm = 14.75
        width_cm = 3.04
        height_cm = 3.04
        # ------------------------------------

        # Conversión a puntos
        x = cm_to_points(pos_x_cm)
        y = cm_to_points(pos_y_cm)
        width = cm_to_points(width_cm)
        height = cm_to_points(height_cm)

        c.drawImage(ImageReader(qr_buffer), x, y, width, height)
        c.save()

        # Combinar el PDF con campos y el overlay del QR
        final_writer = PdfWriter()

        # Overlay de la fecha de firma (página 4)
        overlay_fecha_reader = PdfReader(generar_overlay_fecha_firma(fecha_firma))

        with open(qr_overlay_path, "rb") as qr_file, open(temp_path, "rb") as temp_file:
            qr_reader = PdfReader(qr_file)
            temp_reader = PdfReader(temp_file)

            # Página 1: Combinar con el QR
            page1 = temp_reader.pages[0]
            qr_page = qr_reader.pages[0]
            page1.merge_page(qr_page)
            final_writer.add_page(page1)

            # Resto de páginas; la página 4 lleva la fecha de firma
            for i in range(1, len(temp_reader.pages)):
                pagina = temp_reader.pages[i]
                if i == 3:
                    pagina.merge_page(overlay_fecha_reader.pages[0])
                final_writer.add_page(pagina)

        ruta_salida = os.path.join("generados", nombre_archivo)

        # Guardar el PDF final
        with open(ruta_salida, "wb") as output_file:
            final_writer.write(output_file)

        # Limpiar archivos temporales
        os.remove(temp_path)
        os.remove(qr_overlay_path)

        # Publicar en web
        ok, publicacion = publicar_certificado_web(datos, ruta_salida)

        if not ok:
            return None, f"Error al publicar: {publicacion}", None

        return ruta_salida, None, publicacion

    except Exception as e:
        return None, str(e), None


def publicar_certificado_web(datos, ruta_pdf):
    try:
        placa = datos["placa"]
        tipo_certificado = datos.get("tipo_certificado", "nuevo")
        archivo_certificado = f"{placa}{'' if tipo_certificado == 'nuevo' else tipo_certificado}"

        # =========================
        # Render HTML
        # =========================
        tpl_index = env.get_template("index_certificado.html")
        html_index = tpl_index.render(**datos, archivo_certificado=archivo_certificado)

        # indexPRY576.html / indexPRY576remo.html / indexPRY576remo2.html ...
        print("\n========== FTP ==========")
        print("Placa:", placa)
        print("Tipo:", tipo_certificado)

        sufijo = "" if tipo_certificado == "nuevo" else tipo_certificado

        print("Sufijo:", repr(sufijo))
        print("PDF remoto:", f"{archivo_certificado}.pdf")
        print("HTML remoto:", f"{archivo_certificado}.html")
        print("INDEX remoto:", f"index{archivo_certificado}.html")
        print("=========================\n")
        index_path = f"build/index{archivo_certificado}.html"

        with open(index_path, "w", encoding="utf-8") as f:
            f.write(html_index)

        tpl_visor = env.get_template("visor_pdf.html")
        html_visor = tpl_visor.render(**datos, archivo_pdf=f"{archivo_certificado}.pdf")

        visor_path = f"build/{archivo_certificado}.html"
        with open(visor_path, "w", encoding="utf-8") as f:
            f.write(html_visor)

        # =========================
        # Publicación en el hosting (HTTPS; FTP de respaldo)
        # =========================
        remoto = abrir_remoto()
        try:
            print("Publicando por:", remoto.modo)

            with open(index_path, "rb") as f:
                remoto.subir("root", f"index{archivo_certificado}.html", f.read())

            with open(visor_path, "rb") as f:
                remoto.subir("visor", f"{archivo_certificado}.html", f.read())

            with open(ruta_pdf, "rb") as f:
                remoto.subir("visor", f"{archivo_certificado}.pdf", f.read())

            # Comprobar que el PDF quedó publicado
            if f"{archivo_certificado}.pdf" not in remoto.listar("visor"):
                raise RuntimeError(
                    f"El PDF {archivo_certificado}.pdf no aparece en el hosting tras subirlo"
                )
        finally:
            remoto.cerrar()

        base_publica = "https://itaguigov-com.us.stackstaging.com"
        carpeta_visor = quote("___ Busqueda de certificados electronicos __._files")

        pdf_filename = f"{placa}{sufijo}.pdf"
        viewer_filename = f"{placa}{sufijo}.html"
        index_filename = f"index{placa}{sufijo}.html"

        return True, {
            "pdf_filename": pdf_filename,
            "viewer_filename": viewer_filename,
            "index_filename": index_filename,
            "index_url": f"{base_publica}/{index_filename}",
            "viewer_url": f"{base_publica}/{carpeta_visor}/{quote(viewer_filename)}",
            "remote_pdf_url": f"{base_publica}/{carpeta_visor}/{quote(pdf_filename)}",
        }

    except Exception as e:
        return False, str(e)


@app.route("/")
@login_required
def index():
    """Página principal con el formulario"""
    recientes = (
        GenerationAudit.query.filter_by(user_id=current_user.id)
        .order_by(GenerationAudit.created_at.desc())
        .limit(10)
        .all()
    )
    return render_template("index.html", user=current_user, recientes=recientes)


@app.route("/descargar/<path:filename>")
@login_required
def descargar_generado(filename):
    return send_from_directory("generados", filename, as_attachment=True)


@app.route("/api/autocompletar/placa/<placa>", methods=["GET"])
@login_required
def autocompletar_por_placa(placa):
    placa_norm = normalizar_placa(placa)
    if not placa_norm:
        return jsonify({"ok": False, "message": "Placa inválida"}), 400

    # 1) Fuente principal: perfil guardado en la base de datos (se actualiza
    #    cada vez que se genera un certificado; es confiable y rápido).
    vehicle = VehicleProfile.query.filter_by(plate=placa_norm).first()
    if vehicle is not None:
        data = completar_perfil_desde_pdf(vehicle)
        ultimo = data["ultimo_certificado"] or "nuevo"
        sugerido = data["tipo_certificado"]
        return jsonify(
            {
                "ok": True,
                "message": (
                    f"Datos cargados para la placa {placa_norm}. "
                    f"Último certificado: {ultimo}; sugerido: {sugerido}."
                ),
                "source": "db",
                "data": data,
            }
        )

    # 2) Respaldo: placas antiguas que aún no están en la base de datos.
    #    Se lee el PDF publicado en el FTP (extracción heurística).
    payload, error = buscar_autocompletado_en_ftp(placa_norm)
    if error:
        return jsonify({"ok": False, "message": f"Error consultando el hosting: {error}"}), 500

    if payload is None:
        return jsonify(
            {
                "ok": False,
                "message": f"No se encontró certificado remoto para la placa {placa_norm}.",
            }
        )

    if payload.get("unreadable"):
        ultimo = payload["data"]["tipo_certificado"]
        return jsonify(
            {
                "ok": False,
                "message": (
                    f"La placa {placa_norm} tiene publicado un certificado «{ultimo}», pero "
                    "su PDF no trae datos legibles: llena el formulario a mano."
                ),
                # Aun sin datos, se sugiere la siguiente renovación
                "data": {"tipo_certificado": siguiente_tipo_certificado(ultimo)},
            }
        )

    # Los datos del PDF son del certificado anterior: sus fechas no valen para
    # la renovación. La fecha de inspección anterior pasa a "última inspección"
    # y el tipo sugerido es la siguiente renovación.
    data = _datos_desde_pdf(payload["data"])
    data["fecha_ultima_inspeccion"] = data.get("fecha_inspeccion") or ""
    data.pop("fecha_inspeccion", None)
    data.pop("fecha_vencimiento", None)
    data["ultimo_certificado"] = data.get("tipo_certificado") or "nuevo"
    data["tipo_certificado"] = siguiente_tipo_certificado(data["ultimo_certificado"])

    return jsonify(
        {
            "ok": True,
            "message": (
                f"Datos cargados desde los certificados publicados para la placa {placa_norm}. "
                f"Revisa los campos: la lectura del PDF puede ser imprecisa."
            ),
            "source": "ftp",
            "data": data,
            "index_url": payload["index_url"],
            "viewer_url": payload["viewer_url"],
            "remote_pdf_url": payload["remote_pdf_url"],
            "certificate_key": payload["certificate_key"],
        }
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form["email"]
        password = request.form["password"]

        # validación (luego BD)
        if email == "test@test.com" and password == "1234":
            return redirect("/dashboard")

        return render_template("login.html", error="Credenciales incorrectas")

    return render_template("login.html")


@app.route("/generar", methods=["POST"])
@login_required
def generar():
    """Procesa el formulario y genera el PDF"""

    # Capturar datos del trailer
    es_trailer = request.form.get("es_trailer") == "true"
    placa_vehiculo = normalizar_placa(request.form.get("placa", ""))
    placa_trailer = normalizar_placa(request.form.get("placa_trailer", ""))

    # Si es trailer, combinar placas
    if es_trailer and placa_trailer:
        placa_completa = f"{placa_vehiculo} TRAILER: {placa_trailer}"
        placa_archivos = placa_trailer  # Usar placa del trailer para archivos
    else:
        placa_completa = placa_vehiculo
        placa_archivos = placa_vehiculo

    print("====== FORM ======")
    print(request.form)
    print("tipo_certificado =", request.form.get("tipo_certificado"))
    print(
        "tipo_certificado_hidden =",
        request.form.get("tipo_certificado_hidden"),
    )
    print("==================")

    tipo_certificado = (
        request.form.get("tipo_certificado")
        or request.form.get("tipo_certificado_hidden")
        or "nuevo"
    )

    datos = {
        # Tipo de certificado
        "tipo_certificado": tipo_certificado,
        # Placas
        "placa": placa_completa,  # Para mostrar en el PDF
        "placa_archivos": placa_archivos,  # Para nombres de archivos
        "es_trailer": es_trailer,
        # Página 1
        "placa": placa_vehiculo,
        "marca": request.form.get("marca", ""),
        "modelo": request.form.get("modelo", ""),
        "color": request.form.get("color", ""),
        "capacidad": request.form.get("capacidad", ""),
        "persona": request.form.get("persona", ""),
        "nit": request.form.get("nit", ""),
        # Si llega vacío, se genera uno nuevo (la página ya lo genera al cargar)
        "codigo_verificacion": request.form.get("codigo_verificacion", "").strip()
        or generar_codigo_verificacion(),
        "tipo_transporte": request.form.get("tipo_transporte", ""),
        "fecha_inspeccion": request.form.get("fecha_inspeccion", ""),
        "fecha_vencimiento": request.form.get("fecha_vencimiento", ""),
        # Página 2
        "ciudad": request.form.get("ciudad", ""),
        "direccion_notificacion": request.form.get("direccion_notificacion", ""),
        "departamento": request.form.get("departamento", ""),
        "telefono": request.form.get("telefono", ""),
        "correo_electronico": request.form.get("correo_electronico", ""),
        "fecha_ultima_inspeccion": request.form.get("fecha_ultima_inspeccion", ""),
        "sistema_refrigeracion": request.form.get("sistema_refrigeracion", "NO"),
        "clase_vehiculo": request.form.get("clase_vehiculo", "CAMION"),
        "clase_otro_especifique": request.form.get("clase_otro_especifique", ""),
    }

    # Avisar si este certificado (misma placa y tipo) ya fue generado: evita
    # sobrescribir sin querer una renovación ya publicada.
    if request.form.get("confirmar_existente") != "1":
        clave = f"{placa_vehiculo}{'' if tipo_certificado == 'nuevo' else tipo_certificado}"
        ya_existe = (
            CertificateRecord.query.filter_by(certificate_key=clave).first()
            is not None
            or GenerationAudit.query.filter_by(
                plate=placa_archivos, certificate_type=tipo_certificado, status="success"
            ).first()
            is not None
        )
        if ya_existe:
            return (
                jsonify(
                    {
                        "ok": False,
                        "requires_confirmation": True,
                        "message": (
                            f"Ya existe un certificado «{tipo_certificado}» para la placa "
                            f"{placa_vehiculo}. Si continúas, se reemplazará el publicado. "
                            "¿Quieres sobrescribirlo?"
                        ),
                    }
                ),
                409,
            )

    ruta_pdf, error, publicacion = generar_certificado(datos)

    if error:
        audit_error = GenerationAudit(
            user_id=current_user.id,
            plate=placa_archivos,
            certificate_type=tipo_certificado,
            status="error",
            message=error,
        )
        db.session.add(audit_error)
        db.session.commit()

        return jsonify({"ok": False, "message": f"Error al generar el certificado: {error}"}), 500

    pdf_filename = os.path.basename(ruta_pdf)
    descarga_url = url_for("descargar_generado", filename=pdf_filename)

    audit_ok = GenerationAudit(
        user_id=current_user.id,
        plate=placa_archivos,
        certificate_type=tipo_certificado,
        status="success",
        message="Certificado generado y publicado correctamente",
        pdf_filename=pdf_filename,
        index_url=publicacion.get("index_url") if publicacion else None,
        viewer_url=publicacion.get("viewer_url") if publicacion else None,
        remote_pdf_url=publicacion.get("remote_pdf_url") if publicacion else None,
    )
    db.session.add(audit_ok)

    try:
        # Savepoint: si falla el guardado del perfil no se pierde la auditoría
        with db.session.begin_nested():
            guardar_perfil_autocompletado(datos)
    except Exception as profile_exc:
        print("WARN: no se pudo guardar perfil para autocompletado:", profile_exc)

    db.session.commit()

    return jsonify(
        {
            "ok": True,
            "message": "Certificado generado y publicado correctamente.",
            "download_url": descarga_url,
            "pdf_filename": pdf_filename,
            "index_url": publicacion.get("index_url") if publicacion else None,
            "viewer_url": publicacion.get("viewer_url") if publicacion else None,
            "remote_pdf_url": publicacion.get("remote_pdf_url") if publicacion else None,
            "generated_at": audit_ok.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            "recent_item": {
                "plate": audit_ok.plate,
                "certificate_type": audit_ok.certificate_type,
                "status": audit_ok.status,
                "generated_at": audit_ok.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                "index_url": audit_ok.index_url,
                "viewer_url": audit_ok.viewer_url,
                "remote_pdf_url": audit_ok.remote_pdf_url,
            },
        }
    )


## **3. Agrega el campo en LibreOffice Draw:**

# En la **Página 1**, donde va el link de verificación (debajo del código QR):

# - **Campo de texto:** `link_certificado`

# ---

## **Cómo funciona:**

# 1. ✅ Usuario selecciona tipo de certificado al inicio
# 2. ✅ El preview del link se actualiza automáticamente al escribir la placa
# 3. ✅ Según el tipo seleccionado:
#   - **Nuevo:** `https://itaguigov-com.us.stackstaging.com/indexPRY576.html`
#   - **Primera Renovación:** `https://itaguigov-com.us.stackstaging.com/indexPRY576remo.html`
#   - **Segunda Renovación:** `https://itaguigov-com.us.stackstaging.com/indexPRY576remo2.html`
#   - ... hasta la quinta

## **Ejemplos de links generados:**

# Placa: PRY576 + Nuevo → indexPRY576.html
# Placa: PRY576 + Primera Renovación → indexPRY576remo.html
# Placa: TLK235 + Segunda Renovación → indexTLK235remo2.html
# Placa: ABC123 + Quinta Renovación → indexABC123remo5.html


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
