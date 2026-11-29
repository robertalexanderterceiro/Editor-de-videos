import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
from pathlib import Path

import streamlit as st

st.set_page_config(page_title="Montador de vídeo", page_icon="🎬", layout="centered")

MAX_SHORT_SIDE = 720  # lado menor máximo quando "reduzir" está ligado (economiza RAM)

FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]

# ------------------------------------------------------------------ utilidades


def run(cmd, cwd=None, timeout=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          errors="replace", timeout=timeout)


@st.cache_resource
def ffmpeg_status():
    """Verifica ffmpeg, ffprobe e o filtro drawtext (uma vez só)."""
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        return False, "FFmpeg/ffprobe não encontrados no sistema."
    r = run(["ffmpeg", "-hide_banner", "-filters"])
    if "drawtext" not in r.stdout:
        return False, "Este FFmpeg não tem o filtro drawtext (falta libfreetype)."
    return True, ""


def find_font() -> str:
    """Procura uma fonte .ttf que realmente exista no sistema."""
    for p in FONT_CANDIDATES:
        if os.path.isfile(p):
            return p
    if shutil.which("fc-match"):
        p = run(["fc-match", "-f", "%{file}", "sans:bold"]).stdout.strip()
        if p and os.path.isfile(p):
            return p
    for pattern in ("/usr/share/fonts/**/*.ttf", "/usr/share/fonts/**/*.otf"):
        found = sorted(glob.glob(pattern, recursive=True))
        if found:
            return found[0]
    return ""


def esc_filter(value: str) -> str:
    """Escapa um caminho para ficar entre aspas simples dentro de um filtro."""
    return value.replace("\\", "/").replace(":", "\\:").replace("'", "\\'")


def probe(path: str) -> dict:
    r = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries",
        "stream=width,height:stream_tags=rotate:stream_side_data=rotation",
        "-of", "json", path,
    ])
    data = json.loads(r.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError("Não consegui ler o vídeo (sem faixa de vídeo). " + r.stderr[-500:])
    s = streams[0]
    w, h = int(s["width"]), int(s["height"])
    rot = (s.get("tags") or {}).get("rotate")
    for sd in s.get("side_data_list") or []:
        if "rotation" in sd:
            rot = sd["rotation"]
    if rot is not None and abs(int(float(rot))) in (90, 270):
        w, h = h, w  # o FFmpeg aplica a rotação automaticamente
    return {"w": w, "h": h}


def clean_text(raw: str) -> str:
    """Normaliza quebras de linha e remove caracteres de controle."""
    t = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    t = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", t)
    lines = [" ".join(line.split()) for line in t.split("\n")]
    return "\n".join(line for line in lines if line)


def wrap_text(text: str, max_chars: int) -> list:
    out = []
    for line in text.split("\n"):
        out.extend(textwrap.wrap(line, width=max_chars, break_long_words=True) or [])
    return out


def save_upload(uploaded, dest: Path):
    """Grava o upload em disco em blocos (sem criar cópia extra na RAM)."""
    uploaded.seek(0)
    with open(dest, "wb") as f:
        shutil.copyfileobj(uploaded, f, 1024 * 1024)


def cleanup_old(current: str):
    now = time.time()
    for d in Path(tempfile.gettempdir()).glob("montador_*"):
        try:
            if str(d) != current and now - d.stat().st_mtime > 3600:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def build_video(take, ref, raw_text, workdir: Path, font, size_pct, boxed, shortest, reduce):
    info = probe(take)
    w, h = info["w"], info["h"]
    if reduce and min(w, h) > MAX_SHORT_SIDE:
        f = MAX_SHORT_SIDE / min(w, h)
        w, h = round(w * f), round(h * f)
    w, h = w - w % 2, h - h % 2  # libx264 exige dimensões pares

    fs = max(int(h * size_pct / 100), 16)
    lh = int(fs * 1.3)  # altura de cada linha
    max_chars = max(int(w * 0.88 / (fs * 0.58)), 8)
    lines = wrap_text(clean_text(raw_text), max_chars)
    if not lines:
        raise RuntimeError("A frase está vazia.")

    n = len(lines)
    bw = max(2, fs // 15)
    draws = []
    for i, line in enumerate(lines):
        # um arquivo por linha => cada linha fica realmente centralizada
        (workdir / f"linha_{i}.txt").write_text(line, encoding="utf-8")
        opts = [
            f"fontfile='{esc_filter(font)}'",
            f"textfile='linha_{i}.txt'",
            "expansion=none",  # trata % e \ como texto literal
            f"fontsize={fs}",
            "fontcolor=white",
            f"borderw={bw}",
            "bordercolor=black",
            "x=(w-text_w)/2",
            f"y=(h-{n}*{lh})/2+{i}*{lh}",
        ]
        if boxed:
            opts += ["box=1", "boxcolor=black@0.45", f"boxborderw={fs // 4}"]
        draws.append("drawtext=" + ":".join(opts))

    vf = f"scale={w}:{h},setsar=1," + ",".join(draws)

    out = workdir / "final.mp4"
    out.unlink(missing_ok=True)
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "warning",
        "-i", Path(take).name, "-i", Path(ref).name,
        "-map", "0:v:0", "-map", "1:a:0",
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-threads", "2", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k",
        "-movflags", "+faststart",
    ]
    if shortest:
        cmd.append("-shortest")
    cmd.append("final.mp4")

    r = run(cmd, cwd=str(workdir), timeout=1200)
    ok = r.returncode == 0 and out.exists() and out.stat().st_size > 0
    return (out if ok else None), r.stderr, vf


# ------------------------------------------------------------------ interface

st.title("🎬 Montador de vídeo")
st.caption("meu_take + áudio da referência + frase centralizada")

ok, msg = ffmpeg_status()
if not ok:
    st.error(msg)
    st.stop()

if "workdir" not in st.session_state:
    st.session_state.workdir = tempfile.mkdtemp(prefix="montador_")
workdir = Path(st.session_state.workdir)
cleanup_old(str(workdir))

with st.expander("⚙️ Opções"):
    size_pct = st.slider("Tamanho da letra (% da altura)", 2.0, 10.0, 4.5, 0.5)
    boxed = st.checkbox("Fundo escuro atrás do texto", value=False)
    reduce = st.checkbox("Reduzir para 720p (usa menos memória)", value=True)
    shortest = st.checkbox("Cortar no menor entre vídeo e áudio", value=True)
    preview = st.checkbox("Mostrar prévia do resultado", value=False)
    font = st.text_input("Fonte (.ttf)", value=find_font())

take_up = st.file_uploader("meu_take", type=["mp4", "mov", "m4v", "mkv", "webm"], key="take")
ref_up = st.file_uploader("referencia", type=["mp4", "mov", "m4v", "mkv", "webm"], key="ref")
frase = st.text_area("Frase", height=120, placeholder="Digite a frase que vai aparecer no vídeo")

font_ok = bool(font) and os.path.isfile(font)
if not font_ok:
    st.error("Nenhuma fonte .ttf válida encontrada. Informe o caminho em ⚙️ Opções.")

ready = bool(take_up and ref_up and frase.strip() and font_ok)
if st.button("🎞️ Gerar vídeo final", type="primary", disabled=not ready):
    try:
        with st.spinner("Preparando arquivos..."):
            take_path = workdir / ("meu_take" + (Path(take_up.name).suffix or ".mp4"))
            ref_path = workdir / ("referencia" + (Path(ref_up.name).suffix or ".mp4"))
            save_upload(take_up, take_path)
            save_upload(ref_up, ref_path)
        with st.spinner("Rodando FFmpeg... (pode levar alguns minutos)"):
            out, err, vf = build_video(str(take_path), str(ref_path), frase, workdir,
                                       font, size_pct, boxed, shortest, reduce)
        st.session_state["log"] = f"Filtro:\n{vf}\n\nSaída do FFmpeg:\n{err or '(sem avisos)'}"
        st.session_state["out"] = str(out) if out else None
        # libera espaço: os originais não são mais necessários
        take_path.unlink(missing_ok=True)
        ref_path.unlink(missing_ok=True)
        if not out:
            st.error("O FFmpeg falhou. Veja o log abaixo.")
    except subprocess.TimeoutExpired:
        st.session_state["out"] = None
        st.error("O FFmpeg demorou demais e foi interrompido. Tente vídeos menores.")
    except Exception as e:  # noqa: BLE001
        st.session_state["out"] = None
        st.session_state["log"] = str(e)
        st.error(f"Erro: {e}")

out_path = st.session_state.get("out")
if out_path and os.path.isfile(out_path):
    st.success("Vídeo pronto!")
    if preview:
        st.video(out_path)
    with open(out_path, "rb") as fh:
        st.download_button("⬇️ Baixar vídeo", fh, file_name="video_final.mp4", mime="video/mp4")

if st.session_state.get("log"):
    with st.expander("Detalhes técnicos (log do FFmpeg)", expanded=not out_path):
        st.code(st.session_state["log"][-4000:])
