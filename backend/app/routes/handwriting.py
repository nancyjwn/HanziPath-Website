
import tempfile
import threading
from pathlib import Path
from io import BytesIO

import numpy as np
from flask import Blueprint, request, jsonify, current_app
from PIL import Image, UnidentifiedImageError
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from app.models.dictionary_entry import DictionaryEntry


handwriting_bp = Blueprint("handwriting", __name__)


# =========================================================
# KONFIGURASI
# =========================================================

MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB
MAX_IMAGE_PIXELS = 25_000_000     # 25 megapiksel

ALLOWED_FORMATS = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "BMP": ".bmp",
    "WEBP": ".webp"
}


# =========================================================
# MODEL AI
# =========================================================

recognizer = None
recognizer_lock = threading.Lock()


def get_recognizer():
    """
    Memuat model secara lazy.
    Lock mencegah beberapa request memuat model
    secara bersamaan saat model belum tersedia.
    """

    global recognizer

    if recognizer is None:

        with recognizer_lock:

            if recognizer is None:

                from ai_model.inference import HandwritingRecognizer

                recognizer = HandwritingRecognizer()

    return recognizer


# =========================================================
# HELPER: RESPONSE ERROR
# =========================================================

def error_response(message, status_code):

    return jsonify({
        "status": "error",
        "message": message
    }), status_code


# =========================================================
# HELPER: VALIDASI GAMBAR
# =========================================================

def validate_image(image_bytes):
    """
    Memeriksa:
    - Format gambar
    - Integritas file
    - Dimensi gambar
    - Batas jumlah piksel
    """

    try:

        with Image.open(BytesIO(image_bytes)) as image:

            image_format = image.format
            width, height = image.size

            if image_format not in ALLOWED_FORMATS:
                return None, None, "Format gambar tidak didukung."

            if width <= 0 or height <= 0:
                return None, None, "Dimensi gambar tidak valid."

            if width * height > MAX_IMAGE_PIXELS:
                return None, None, (
                    "Resolusi gambar terlalu besar. "
                    "Maksimal 25 megapiksel."
                )

            image.verify()

        return image_format, (width, height), None

    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError
    ):

        return None, None, "File yang diunggah bukan gambar yang valid."


# =========================================================
# HELPER: VALIDASI KELAYAKAN CITRA KARAKTER MANDARIN
# =========================================================

def validate_character_content(image_bytes):
    """
    Menyaring citra non-karakter sebelum inferensi model (seperti tangkapan layar
    tabel/dokumen teks panjang, foto berwarna/pemandangan, gambar kosong, atau
    blok padat/noise) agar model tidak memaksakan prediksi karakter yang salah.
    """
    try:
        with Image.open(BytesIO(image_bytes)) as raw_im:
            if raw_im.mode in ("RGBA", "LA") or (
                raw_im.mode == "P" and "transparency" in raw_im.info
            ):
                bg = Image.new("RGB", raw_im.size, (255, 255, 255))
                if raw_im.mode == "P":
                    raw_im = raw_im.convert("RGBA")
                bg.paste(raw_im, mask=raw_im.split()[-1])
                rgb = bg
            else:
                rgb = raw_im.convert("RGB")

            # Analisis warna dan latar pada resolusi standar agar cepat dan konsisten
            preview = rgb.copy()
            preview.thumbnail((320, 320), Image.Resampling.BILINEAR)
            arr = np.array(preview)
            gray = np.array(preview.convert("L"))

            min_val, max_val = int(gray.min()), int(gray.max())
            if max_val - min_val < 30:
                return (
                    "Gambar tidak valid atau kosong. "
                    "Pastikan gambar memuat goresan karakter Mandarin yang jelas."
                )

            # 1. Cek foto berwarna kompleks / ilustrasi (tinta tunggal tetap lolos)
            max_c = arr.max(axis=2).astype(np.float32)
            min_c = arr.min(axis=2).astype(np.float32)
            color_ratio = float(((max_c - min_c) > 40).mean())
            if color_ratio > 0.14:
                return (
                    "Gambar tidak valid. Unggah gambar tulisan tangan satu karakter "
                    "Mandarin dengan latar polos (bukan foto atau gambar berwarna kompleks)."
                )

            # 2. Cek keseragaman latar tepi (menolak foto pemandangan/tekstur rumit)
            border = np.concatenate([gray[0, :], gray[-1, :], gray[:, 0], gray[:, -1]])
            bg_std = float(np.std(border))
            if bg_std > 28.0:
                return (
                    "Gambar tidak valid. Latar belakang gambar terlalu kompleks; "
                    "gunakan latar polos yang kontras dengan tulisan tangan."
                )

            # 3. Deteksi area tinta (bounding box) lalu analisis komponen pada skala 128x128
            thresh = min(240, int(min_val + (max_val - min_val) * 0.7))
            ys, xs = np.where(gray < thresh)
            if len(ys) < 12:
                return (
                    "Gambar tidak valid atau goresan terlalu sedikit. "
                    "Gambarlah satu karakter Mandarin secara utuh."
                )

            ymin, ymax = int(ys.min()), int(ys.max())
            xmin, xmax = int(xs.min()), int(xs.max())
            w = xmax - xmin + 1
            h = ymax - ymin + 1
            size = max(w, h)
            pad = max(4, int(size * 0.1))
            cx, cy = (xmin + xmax) // 2, (ymin + ymax) // 2
            half = (size // 2) + pad
            x0, y0 = max(0, cx - half), max(0, cy - half)
            x1, y1 = min(preview.width, cx + half), min(preview.height, cy + half)

            cropped = preview.crop((x0, y0, x1, y1))
            sq_size = max(cropped.width, cropped.height)
            corners = [
                preview.getpixel((0, 0)),
                preview.getpixel((preview.width - 1, 0)),
                preview.getpixel((0, preview.height - 1)),
                preview.getpixel((preview.width - 1, preview.height - 1)),
            ]
            bg_color = tuple(int(np.mean([c[i] for c in corners])) for i in range(3))
            square_im = Image.new("RGB", (sq_size, sq_size), bg_color)
            square_im.paste(
                cropped,
                ((sq_size - cropped.width) // 2, (sq_size - cropped.height) // 2),
            )

            g128 = np.array(square_im.convert("L").resize((128, 128), Image.Resampling.BILINEAR))
            c_min, c_max = int(g128.min()), int(g128.max())
            if c_max - c_min < 25:
                return "Gambar tidak valid atau kontras tulisan terlalu rendah."

            t128 = min(240, int(c_min + (c_max - c_min) * 0.65))
            b128 = g128 < t128
            ink_ratio = float(b128.mean())

            if ink_ratio < 0.008 or ink_ratio > 0.50:
                return (
                    "Gambar tidak valid. Pola gambar tidak sesuai dengan struktur "
                    "goresan karakter Mandarin."
                )

            # Hitung komponen terhubung (menolak tabel, dokumen teks, atau ilustrasi ramai)
            visited = np.zeros_like(b128, dtype=bool)
            comps = 0
            small_comps = 0
            for y in range(128):
                for x in range(128):
                    if b128[y, x] and not visited[y, x]:
                        comps += 1
                        stack = [(y, x)]
                        visited[y, x] = True
                        area = 0
                        while stack:
                            cy_p, cx_p = stack.pop()
                            area += 1
                            for ny in (cy_p - 1, cy_p, cy_p + 1):
                                for nx in (cx_p - 1, cx_p, cx_p + 1):
                                    if (
                                        0 <= ny < 128
                                        and 0 <= nx < 128
                                        and b128[ny, nx]
                                        and not visited[ny, nx]
                                    ):
                                        visited[ny, nx] = True
                                        stack.append((ny, nx))
                        if area < 25:
                            small_comps += 1
                        if comps > 20 or small_comps >= 10:
                            return (
                                "Gambar tidak valid. Terdeteksi terlalu banyak objek, "
                                "teks, atau garis tabel. Pastikan gambar hanya memuat "
                                "satu karakter Mandarin."
                            )

        return None
    except Exception:
        return "Gambar tidak dapat diproses. Pastikan file berupa gambar karakter Mandarin yang valid."


# =========================================================
# HELPER: MENCARI DATA KAMUS
# =========================================================

def get_dictionary_data(character):

    # Prioritaskan karakter simplified.
    entries = (
        DictionaryEntry.query
        .filter(DictionaryEntry.simplified == character)
        .order_by(DictionaryEntry.id)
        .all()
    )

    # Jika tidak ditemukan, cari karakter traditional.
    if not entries:

        entries = (
            DictionaryEntry.query
            .filter(DictionaryEntry.traditional == character)
            .order_by(DictionaryEntry.id)
            .all()
        )

    return [
        {
            "id": entry.id,
            "simplified": entry.simplified,
            "traditional": entry.traditional,
            "pinyin_display": entry.pinyin_display,
            "pinyin_numbered": entry.pinyin_numbered,
            "meanings": (entry.meanings or [])[:3]
        }
        for entry in entries
    ]


# =========================================================
# POST: PENGENALAN TULISAN TANGAN
# =========================================================

@handwriting_bp.route("/recognize", methods=["POST"])
def recognize_handwriting():

    # -----------------------------------------------------
    # 1. VALIDASI FILE
    # -----------------------------------------------------

    if "image" not in request.files:

        return error_response(
            "File gambar wajib diunggah dengan field 'image'.",
            400
        )

    image_file = request.files["image"]

    if not image_file.filename:

        return error_response(
            "File gambar belum dipilih.",
            400
        )

    # -----------------------------------------------------
    # 2. BACA GAMBAR DENGAN BATAS UKURAN
    # -----------------------------------------------------

    image_bytes = image_file.read(MAX_IMAGE_SIZE + 1)

    if not image_bytes:

        return error_response(
            "File gambar kosong.",
            400
        )

    if len(image_bytes) > MAX_IMAGE_SIZE:

        return error_response(
            "Ukuran gambar maksimal 5 MB.",
            413
        )

    # -----------------------------------------------------
    # 3. VALIDASI FORMAT DAN DIMENSI
    # -----------------------------------------------------

    image_format, image_dimensions, validation_error = (
        validate_image(image_bytes)
    )

    if validation_error:

        return error_response(
            validation_error,
            400
        )

    # -----------------------------------------------------
    # 3B. VALIDASI KELAYAKAN CITRA KARAKTER MANDARIN
    # -----------------------------------------------------

    content_error = validate_character_content(image_bytes)

    if content_error:

        return error_response(
            content_error,
            422
        )

    # -----------------------------------------------------
    # 4. SIMPAN GAMBAR SEMENTARA
    # -----------------------------------------------------

    temporary_path = None

    try:

        with tempfile.NamedTemporaryFile(
            suffix=ALLOWED_FORMATS[image_format],
            delete=False
        ) as temporary_file:

            temporary_file.write(image_bytes)

            temporary_path = Path(temporary_file.name)

        # -------------------------------------------------
        # 5. JALANKAN MODEL ZERO-SHOT LEARNING
        # -------------------------------------------------

        model = get_recognizer()

        prediction = model.recognize(temporary_path)

        if not isinstance(prediction, dict):

            current_app.logger.error(
                "Output model tidak berbentuk dictionary."
            )

            return error_response(
                "Model menghasilkan respons yang tidak valid.",
                500
            )

        character = prediction.get("character")
        stroke_sequence = prediction.get("stroke_sequence")
        raw_stroke_sequence = prediction.get("raw_stroke_sequence")

        if not isinstance(character, str) or not character.strip():

            current_app.logger.error(
                "Model tidak menghasilkan karakter yang valid."
            )

            return error_response(
                "Karakter Mandarin tidak berhasil dikenali.",
                422
            )

        if not isinstance(stroke_sequence, str):

            current_app.logger.error(
                "Stroke sequence tidak valid."
            )

            return error_response(
                "Urutan goresan tidak berhasil diperoleh.",
                500
            )

        if not isinstance(raw_stroke_sequence, str):

            current_app.logger.error(
                "Raw stroke sequence tidak valid."
            )

            return error_response(
                "Hasil urutan goresan mentah tidak valid.",
                500
            )

        # -------------------------------------------------
        # 5B. VALIDASI KEPERCAYAAN PREDIKSI MODEL (OOD GATE)
        # -------------------------------------------------

        eos_found = prediction.get("eos_found", True)
        edit_distance = prediction.get("edit_distance")
        mean_token_prob = prediction.get("mean_token_prob")
        min_token_prob = prediction.get("min_token_prob")
        visual_similarity = prediction.get("visual_similarity")
        verify_mse = prediction.get("verify_mse")

        is_low_confidence = (
            (eos_found is False)
            or (isinstance(mean_token_prob, (int, float)) and mean_token_prob < 0.88)
            or (
                isinstance(edit_distance, int)
                and edit_distance >= 2
                and isinstance(min_token_prob, (int, float))
                and min_token_prob < 0.65
            )
            or (isinstance(edit_distance, int) and edit_distance >= 4)
            or (isinstance(visual_similarity, (int, float)) and visual_similarity < 0.74)
            or (isinstance(verify_mse, (int, float)) and verify_mse > 0.25)
        )

        if is_low_confidence:

            return error_response(
                "Gambar tidak valid atau bukan karakter Mandarin yang dapat dikenali. "
                "Pastikan gambar hanya memuat satu karakter Mandarin yang jelas.",
                422
            )

        # -------------------------------------------------
        # 6. AMBIL DATA KAMUS & CONFIDENCE
        # -------------------------------------------------

        dictionary_data = get_dictionary_data(character)
        confidence = None

        # -------------------------------------------------
        # 7. KIRIM RESPONSE
        # -------------------------------------------------

        return jsonify({
            "status": "success",
            "message": "Pengenalan tulisan tangan berhasil.",
            "data": {
                "character": character,
                "stroke_sequence": stroke_sequence,
                "raw_stroke_sequence": raw_stroke_sequence,
                "confidence": confidence,
                "edit_distance": prediction.get("edit_distance"),
                "nearest_stroke_tie_count": prediction.get("nearest_stroke_tie_count"),
                "matching_method": prediction.get("matching_method"),
                "visual_mse": prediction.get("visual_mse"),
                "eos_found": prediction.get("eos_found"),
                "candidate_split": prediction.get("candidate_split"),
                "candidate_count": prediction.get("candidate_count"),
                "dictionary": dictionary_data
            }
        }), 200

    except SQLAlchemyError:

        db.session.rollback()

        current_app.logger.exception(
            "Gagal mengambil data kamus hasil pengenalan."
        )

        return error_response(
            "Terjadi kesalahan saat mengambil data kamus.",
            500
        )

    except Exception:

        current_app.logger.exception(
            "Terjadi kesalahan pada proses pengenalan tulisan tangan."
        )

        return error_response(
            "Terjadi kesalahan saat mengenali tulisan tangan.",
            500
        )

    finally:

        # -------------------------------------------------
        # 8. HAPUS FILE SEMENTARA
        # -------------------------------------------------

        if temporary_path is not None:

            try:

                temporary_path.unlink(missing_ok=True)

            except OSError:

                current_app.logger.exception(
                    "Gagal menghapus file gambar sementara."
                )


# =========================================================
# GET: WARMUP MODEL AI
# =========================================================

@handwriting_bp.route("/warmup", methods=["GET"])
def warmup_model():
    """
    Endpoint ringan untuk menginisialisasi model AI di latar belakang
    untuk mengurangi waktu pemuatan pada permintaan pertama.
    """
    try:
        def _bg_warmup():
            rec = get_recognizer()
            if rec:
                try:
                    rec.load_templates()
                except Exception:
                    import logging
                    logging.getLogger(__name__).exception("Template warmup failed")

        threading.Thread(target=_bg_warmup, daemon=True).start()

        return jsonify({
            "status": "success",
            "message": "Model AI warmup initiated."
        }), 200
    except Exception as e:
        return jsonify({
            "status": "error",
            "message": str(e)
        }), 500
