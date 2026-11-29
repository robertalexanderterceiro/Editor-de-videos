import json
import os
import platform
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import streamlit as st

st.set_page_config(page_title="Montador de vídeo", page_icon="🎬", layout="centered")

# ---------------------------------------------------------------- utilidades


def run(cmd, cwd=None):
    """Roda um comando e devolve o resultado (sem lançar exceção)."""
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)


def ffmpeg_ok() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def probe(path: str) -> dict:
    """Retorna largura, altura (já considerando rotação) e duração."""
    r = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
        "-of", "json", path,
    ])
    data = json.loads(r.stdout or "{}")
    stream = (data.get("streams") or [{}])[0]
    w, h = int(stream.get("width", 1080)), int(stream.get("height", 1920))
    rot = stream.get("tags", {}).get("rotate")
    for sd in stream.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = sd["rotation"]
    if rot is not None and abs(int(float(rot))) in (90, 270):
        w, h = h, w
    dur = float(data.get("format", {}).get("duration", 0) or 0)
    return {"w": w, "h": h, "dur": dur}


def default_font() -> str:
    candidates = {
        "Windows": ["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/arial.ttf"],
        "Darwin": [
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
        ],
    }.get(platform.system(), [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    ])
    return next((p for p in candidates if os.path.exists(p)), "")


def esc_filter(value: str) -> str:
    """Escapa um valor para uso dentro de um filtro do FFmpeg."""
    return value.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


@st.cache_resource(show_spinner="Carregando modelo do EasyOCR (na 1ª vez baixa os modelos)...")
def get_reader(langs: tuple):
    import easyocr

    return easyocr.Reader(list(langs))


def extract_frames(video: str, outdir: Path, n: int):
    outdir.mkdir(exist_ok=True)
    for old in outdir.glob("*.png"):
        old.unlink()
    dur = probe(video)["dur"] or 1
    fps = max(n / dur, 0.01)
    run([
        "ffmpeg", "-y", "-i", video,
        "-vf", f"fps={fps:.5f},scale='min(1280,iw)':-2",
        "-frames:v", str(n), str(outdir / "f_%03d.png"),
    ])
    return sorted(outdir.glob("*.png"))


def ocr_best_phrase(frames, reader, min_conf: float):
    """Faz OCR em cada frame e devolve (frase, frame) do frame mais 'confiável'."""
    best_score, best_text, best_frame = 0.0, "", None
    for fr in frames:
        items = [(b, t, c) for b, t, c in reader.readtext(str(fr)) if c >= min_conf and t.strip()]
        if not items:
            continue
        # ordena de cima para baixo e da esquerda para a direita
        items.sort(key=lambda it: (round(it[0][0][1] / 25), it[0][0][0]))
        text = " ".join(t.strip() for _, t, _ in items)
        score = sum(c * len(t) for _, t, c in items)
        if score > best_score:
            best_score, best_text, best_frame = score, text, fr
    return best_text, best_frame


def save_upload(uploaded, workdir: Path, name: str) -> str:
    path = workdir / f"{name}{Path(uploaded.name).suffix or '.mp4'}"
    path.write_bytes(uploaded.getbuffer())
    return str(path)


def build_video(take, ref, text, workdir, font, size_pct, boxed, shortest):
    info = probe(take)
    w, h = info["w"], info["h"]
    fontsize = max(int(h * size_pct / 100), 12)
    max_chars = max(int((w * 0.86) / (fontsize * 0.55)), 8)
    wrapped = "\n".join(textwrap.fill(line, max_chars) for line in text.splitlines() if line.strip())
    (workdir / "frase.txt").write_text(wrapped, encoding="utf-8")

    draw = [
        "textfile=frase.txt",
        f"fontsize={fontsize}",
        "fontcolor=white",
        "borderw=3",
        "bordercolor=black",
        "line_spacing=10",
        "x=(w-text_w)/2",
        "y=(h-text_h)/2",
    ]
    if font:
        draw.insert(0, f"fontfile='{esc_filter(font)}'")
    if boxed:
        draw += ["box=1", "boxcolor=black@0.45", f"boxborderw={int(fontsize*0.4)}"]
    vf = "drawtext=" + ":".join(draw)

    out = "final.mp4"
    cmd = [
        "ffmpeg", "-y",
        "-i", Path(take).name,
        "-i", Path(ref).name,
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
    ]
    if shortest:
        cmd.append("-shortest")
    cmd.append(out)
    r = run(cmd, cwd=str(workdir))
    return (workdir / out if r.returncode == 0 else None), r.stderr


# ---------------------------------------------------------------- interface

st.title("🎬 Montador de vídeo")
st.caption("meu_take + áudio da referência + frase centralizada")

if not ffmpeg_ok():
    st.error("FFmpeg/ffprobe não encontrados no PATH. Instale o FFmpeg e reinicie o app.")
    st.stop()

if "workdir" not in st.session_state:
    st.session_state.workdir = tempfile.mkdtemp(prefix="montador_")
workdir = Path(st.session_state.workdir)

with st.sidebar:
    st.header("Configurações")
    langs = st.multiselect("Idiomas do OCR", ["pt", "en", "es", "fr", "it", "de"], default=["pt", "en"])
    n_frames = st.slider("Frames analisados da referência", 3, 20, 8)
    min_conf = st.slider("Confiança mínima do OCR", 0.1, 0.9, 0.35, 0.05)
    st.divider()
    font = st.text_input("Arquivo de fonte (.ttf)", value=default_font())
    size_pct = st.slider("Tamanho da fonte (% da altura)", 2.0, 10.0, 4.5, 0.5)
    boxed = st.checkbox("Fundo semitransparente atrás do texto", value=False)
    shortest = st.checkbox("Cortar no menor entre vídeo e áudio", value=True)

col1, col2 = st.columns(2)
with col1:
    take_up = st.file_uploader("meu_take", type=["mp4", "mov", "mkv", "webm", "m4v"], key="take")
with col2:
    ref_up = st.file_uploader("referencia", type=["mp4", "mov", "mkv", "webm", "m4v"], key="ref")

if take_up and ref_up:
    take_path = save_upload(take_up, workdir, "meu_take")
    ref_path = save_upload(ref_up, workdir, "referencia")

    st.subheader("1. Ler a frase da referência")
    if st.button("🔍 Ler frase com OCR", disabled=not langs):
        with st.spinner("Extraindo frames e rodando OCR..."):
            reader = get_reader(tuple(langs))
            frames = extract_frames(ref_path, workdir / "frames", n_frames)
            text, frame = ocr_best_phrase(frames, reader, min_conf)
        st.session_state["frase"] = text
        st.session_state["frame_ocr"] = str(frame) if frame else None
        if not text:
            st.warning("Nenhum texto detectado. Digite a frase manualmente ou ajuste as configurações.")

    if st.session_state.get("frame_ocr"):
        with st.expander("Frame usado no OCR"):
            st.image(st.session_state["frame_ocr"])

    st.subheader("2. Confirme ou edite a frase")
    frase = st.text_area("Frase", key="frase", height=120)

    st.subheader("3. Gerar vídeo")
    if st.button("🎞️ Gerar vídeo final", type="primary", disabled=not frase.strip()):
        with st.spinner("Rodando FFmpeg..."):
            out, err = build_video(take_path, ref_path, frase, workdir, font, size_pct, boxed, shortest)
        if out:
            st.session_state["resultado"] = out.read_bytes()
        else:
            st.session_state.pop("resultado", None)
            st.error("O FFmpeg falhou.")
            st.code(err[-2000:])

    if st.session_state.get("resultado"):
        st.success("Vídeo pronto!")
        st.video(st.session_state["resultado"])
        st.download_button(
            "⬇️ Baixar vídeo", st.session_state["resultado"],
            file_name="video_final.mp4", mime="video/mp4",
        )
else:
    st.info("Envie os dois vídeos para começar.")
