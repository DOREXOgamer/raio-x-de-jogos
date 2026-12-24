#!/usr/bin/env python3
"""
extrator.py — extrai assets de jogos (usando o REA) e separa por tipo.

Contêineres ZIP/APK/JAR, ASAR (Electron) e PCK (Godot 4) são extraídos pelo REA.
Godot usa o gdsdecomp (ferramentas/gdre), que devolve os arquivos originais; sem ele,
PCK v1 (Godot 3), que o REA não suporta, e ZIPs que ele recusar usam Python puro.
Unreal usa unreal_pak.py e, para Oodle e IoStore (.utoc), o UnrealPak.exe da Unreal Engine: pip install cryptography pillow texture2ddecoder
Unity (bundles, .assets, level*) usa o UnityPy: pip install UnityPy numpy
Modelos e animações 3D saem em .glb: unity_modelos.py e, na UE4, unreal_modelos.py (CUE4Parse.CLI)
Cenários e personagens são montados com esses modelos (cenas.py); classes e funções vêm de funcoes.py

Uso:
    python extrator.py -i C:/caminho/do/jogo -o ./recursos --carve
    python extrator.py -i jogo.zip -o ./recursos --carve --limpar
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import mmap
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import cenas
import funcoes
import godot
import unity_modelos
import unreal_modelos
import unreal_pak
from economizar import Repetidos
from godot import pck_embutido
from unreal_pak import relevo_completo

REA_PACOTE = "rea-agents@6.8.0"
REA_TIMEOUT = 1800
ESPACO_MINIMO = 3 * 1024**3  # para antes de encher o disco

UNREAL_LADO_MAX = 2048  # em 4K, um jogo grande passaria de 50 GB em PNG
UNREAL_AUXILIARES = {"uasset", "ubulk", "uptnl"}
UNREAL_SOLTOS = {"png", "jpg", "jpeg", "tga", "bmp", "dds", "wav", "ogg", "mp3", "mp4", "webm", "avi",
                 "json", "ini", "txt", "csv", "xml"}

RE_UNITY = re.compile(r"(.+\.assets|level\d+|globalgamemanagers|mainData)$", re.I)

ASSINATURAS: list[tuple[bytes, str]] = [
    (b"PK\x03\x04", "zip"),
    (b"\x1f\x8b\x08", "gzip"),
    (b"UnityFS", "unity_bundle"), (b"UnityWeb", "unity_bundle"), (b"UnityRaw", "unity_bundle"),
    (b"GDPC", "godot_pck"),
    (b"OggS", "ogg"),
    (b"ID3", "mp3"), (b"\xff\xfb", "mp3"), (b"\xff\xf3", "mp3"), (b"\xff\xf2", "mp3"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpg"),
    (b"GIF87a", "gif"), (b"GIF89a", "gif"),
    (b"DDS ", "dds"),
    (b"\xabKTX 11", "ktx"), (b"\xabKTX 20", "ktx"),
    (b"fLaC", "flac"),
    (b"glTF", "glb"),
    (b"Kaydara FBX Binary", "fbx"),
    (b"FWS", "swf"), (b"CWS", "swf"), (b"ZWS", "swf"),
    (b"\x1a\x45\xdf\xa3", "webm"),
]

# Formatos sem assinatura confiável: a extensão decide.
POR_EXTENSAO = {".asar": "asar", ".tga": "tga", ".obj": "obj", ".gltf": "gltf", ".fbx": "fbx"}

CATEGORIA = {
    **dict.fromkeys(("png", "jpg", "gif", "bmp", "webp", "dds", "ktx", "tga"), "texturas"),
    **dict.fromkeys(("ogg", "mp3", "wav", "flac", "m4a"), "audio"),
    **dict.fromkeys(("glb", "gltf", "obj", "fbx"), "modelos"),
    **dict.fromkeys(("mp4", "webm", "avi", "mov"), "videos"),
    "swf": "flash",
    "texto": "documentos",
}

FERRAMENTAS_EXTERNAS = {
    "godot_pck": ["godotpcktool"],
}

CATEGORIAS_INFO = {
    "texturas":      {"label": "Texturas",          "icon": "🖼️"},
    "audio":         {"label": "Áudio",             "icon": "🔊"},
    "sprites":       {"label": "Sprites 2D",        "icon": "👾"},
    "animacoes":     {"label": "Animações",         "icon": "🎞️"},
    "modelos":       {"label": "Modelos 3D",        "icon": "🧊"},
    "personagens":   {"label": "Personagens",       "icon": "🧍"},
    "cenarios":      {"label": "Cenários montados",          "icon": "🏞️"},
    "funcoes":       {"label": "Funções",           "icon": "🧩"},
    "videos":        {"label": "Vídeos",            "icon": "🎬"},
    "flash":         {"label": "Flash / SWF",       "icon": "⚡"},
    "documentos":    {"label": "Documentos",        "icon": "📄"},
    "carve":         {"label": "Carve (embutidos)", "icon": "🔍"},
    "desconhecidos": {"label": "Desconhecidos",     "icon": "❓"},
}


# --------------------------------------------------------------- detecção

def _parece_texto(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        texto = data.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start < len(data) - 3:  # tolera caractere cortado no fim da amostra
            return False
        texto = data[:e.start].decode("utf-8")
    ok = sum(1 for c in texto if c.isprintable() or c in "\t\n\r\ufeff")
    return bool(texto) and ok / len(texto) > 0.9


def identificar(caminho: Path) -> str:
    with open(caminho, "rb") as f:
        head = f.read(512)
    if not head:
        return "vazio"

    if head[:4] == b"RIFF":
        return {b"WAVE": "wav", b"WEBP": "webp", b"AVI ": "avi"}.get(head[8:12], "desconhecido")

    if head[4:8] == b"ftyp":
        marca = head[8:12]
        if marca == b"qt  ":
            return "mov"
        return "m4a" if marca[:3] == b"M4A" else "mp4"

    if head[:2] == b"BM" and head[6:10] == b"\0\0\0\0":
        return "bmp"

    for magic, tipo in ASSINATURAS:
        if head.startswith(magic):
            return tipo

    if caminho.suffix.lower() == ".pak":
        try:
            unreal_pak.Pak(caminho).f.close()
            return "unreal_pak"
        except ValueError:
            pass

    if head.startswith(b"-==--==--==--==-"):
        return "unreal_utoc"

    if RE_UNITY.match(caminho.name) and b"\0" in head:
        return "unity_assets"

    if head[:2] == b"MZ" and pck_embutido(caminho):
        return "godot_exe"

    tipo = POR_EXTENSAO.get(caminho.suffix.lower())
    if tipo:
        return tipo
    return "texto" if _parece_texto(head) else "desconhecido"


# ------------------------------------------------------------- extratores

def _destino_seguro(base: Path, nome: str) -> Path | None:
    """Resolve nome dentro de base; None se tentar escapar da pasta."""
    nome = re.sub(r'[<>:"|?*\x00-\x1f]', "_", nome)
    alvo = (base / nome).resolve()
    return alvo if alvo.is_relative_to(base.resolve()) else None


def comando_rea() -> list[str] | None:
    if exe := shutil.which("rea"):
        return [exe]
    if exe := shutil.which("npx"):
        return [exe, "-y", REA_PACOTE]
    return None


def extrair_rea(cmd: list[str], origem: Path, tipo: str, tmp: Path) -> None:
    """Extrai com o REA e move o resultado para tmp. Lança RuntimeError se falhar."""
    # O arquivo é apresentado com nome neutro: no Windows npx é um .cmd, e nomes
    # vindos do jogo (com & ou %) seriam interpretados pelo cmd.exe.
    ext = {"zip": ".zip", "asar": ".asar", "godot_pck": ".pck"}[tipo]
    with tempfile.TemporaryDirectory() as td:
        alvo = Path(td) / f"alvo{ext}"
        try:
            os.link(origem, alvo)
        except OSError:
            shutil.copyfile(origem, alvo)
        try:
            p = subprocess.run([*cmd, "extract-artifact", str(alvo), "--format", "json"],
                               capture_output=True, encoding="utf-8", errors="replace",
                               timeout=REA_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"REA não executou: {e}") from e
    try:
        r = json.loads(p.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"REA sem resposta válida: {p.stderr.strip()[:300]}") from None
    if p.returncode or "normalized_result" not in r:
        detalhe = r.get("details", {}).get("detail") or r.get("message") or "erro desconhecido"
        raise RuntimeError(f"REA: {detalhe}")

    raiz = Path(r["normalized_result"]["output_root"])
    if not raiz.name.startswith("rea-extracted-"):
        raise RuntimeError(f"REA devolveu pasta inesperada: {raiz}")
    shutil.move(str(raiz), str(tmp / "rea"))


def extrair_zip(origem: Path, tmp: Path) -> None:
    with zipfile.ZipFile(origem) as z:
        for info in z.infolist():
            alvo = _destino_seguro(tmp, info.filename)
            if info.is_dir() or alvo is None:
                continue
            alvo.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as s, open(alvo, "wb") as d:
                shutil.copyfileobj(s, d)


def extrair_gzip(origem: Path, tmp: Path) -> None:
    nome = origem.stem if origem.suffix.lower() == ".gz" else origem.name + ".out"
    with gzip.open(origem, "rb") as s, open(tmp / nome, "wb") as d:
        shutil.copyfileobj(s, d)


def versao_pck(origem: Path, inicio: int = 0) -> int:
    with open(origem, "rb") as f:
        f.seek(inicio + 4)
        return struct.unpack("<I", f.read(4))[0]


def extrair_pck_v1(origem: Path, tmp: Path, inicio: int = 0) -> None:
    """PCK do Godot 3. Os offsets são absolutos no arquivo, mesmo embutido em .exe."""
    total = origem.stat().st_size
    with open(origem, "rb") as f:
        f.seek(inicio + 4 + 16 + 64)
        qtd = struct.unpack("<I", f.read(4))[0]
        indice = []
        for _ in range(qtd):
            n = struct.unpack("<I", f.read(4))[0]
            if n > 65536:
                raise ValueError("índice PCK corrompido")
            nome = f.read(n).rstrip(b"\0").decode("utf-8", "replace")
            off, tam = struct.unpack("<QQ", f.read(16))
            f.seek(16, os.SEEK_CUR)  # md5
            if off + tam > total:
                raise ValueError(f"entrada PCK fora do arquivo: {nome}")
            indice.append((nome.removeprefix("res://"), off, tam))
        for nome, off, tam in indice:
            alvo = _destino_seguro(tmp, nome)
            if alvo is None:
                continue
            alvo.parent.mkdir(parents=True, exist_ok=True)
            f.seek(off)
            with open(alvo, "wb") as d:
                while tam > 0 and (bloco := f.read(min(tam, 1 << 20))):
                    d.write(bloco)
                    tam -= len(bloco)


def extrair_externa(tipo: str, arquivo: Path, destino: Path) -> str:
    nomes = FERRAMENTAS_EXTERNAS[tipo]
    ferramenta = next((f for f in nomes if shutil.which(f)), None)
    if not ferramenta:
        raise RuntimeError(f"requer uma destas ferramentas no PATH: {', '.join(nomes)}")
    exe = shutil.which(ferramenta)
    cmd = [exe, str(arquivo), "-o", str(destino)]
    if ferramenta == "godotpcktool":
        cmd[2:2] = ["-a", "extract"]
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=REA_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"{ferramenta} falhou: {e}") from e
    if p.returncode:
        raise RuntimeError(f"{ferramenta} falhou (código {p.returncode})")
    return ferramenta


# ---------------------------------------------------------- carve de mídia

def _carve_png(d, p: int):
    i = p + 8
    while i + 12 <= len(d):
        tam = int.from_bytes(d[i:i + 4], "big")
        tipo = d[i + 4:i + 8]
        i += 12 + tam
        if tipo == b"IEND":
            return (i, "png") if i <= len(d) else None
    return None


def _carve_jpg(d, p: int):
    if d[p + 6:p + 10] not in (b"JFIF", b"Exif"):  # 3 bytes sozinhos dão muito falso positivo
        return None
    fim = d.find(b"\xff\xd9", p + 2)
    return (fim + 2, "jpg") if fim != -1 else None


def _carve_riff(d, p: int):
    ext = {b"WAVE": "wav", b"WEBP": "webp", b"AVI ": "avi"}.get(d[p + 8:p + 12])
    tam = int.from_bytes(d[p + 4:p + 8], "little")
    fim = p + 8 + tam
    return (fim, ext) if ext and fim <= len(d) else None


CARVE_REGRAS = [
    (b"\x89PNG\r\n\x1a\n", _carve_png),
    (b"\xff\xd8\xff", _carve_jpg),
    (b"RIFF", _carve_riff),
]


def carve(arq: Path, dir_carve: Path) -> list[Path]:
    achados: list[Path] = []
    if not arq.stat().st_size:
        return achados
    with open(arq, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as d:
        for magic, fn in CARVE_REGRAS:
            pos = d.find(magic)
            while pos != -1:
                r = fn(d, pos)
                if r:
                    fim, ext = r
                    alvo = nome_livre(dir_carve, f"{arq.stem}_{len(achados):03d}.{ext}")
                    alvo.write_bytes(d[pos:fim])
                    achados.append(alvo)
                    pos = d.find(magic, fim)
                else:
                    pos = d.find(magic, pos + 1)
    return achados


# ------------------------------------------------------------- pipeline

def caminho_longo(p: Path) -> Path:
    """Prefixo que libera caminhos com mais de 260 caracteres no Windows."""
    s = str(p)
    return p if os.name != "nt" or s.startswith("\\\\") else Path("\\\\?\\" + s)


def _relativo(item: Path, base: Path) -> str:
    return item.relative_to(caminho_longo(base.resolve())).as_posix()


def pasta_temporaria(saida: Path) -> tempfile.TemporaryDirectory:
    """No mesmo disco da saída, com o caminho mais curto possível para as ferramentas externas."""
    curta = Path(tempfile.gettempdir()).resolve()
    normal = Path(str(saida).removeprefix("\\\\?\\"))
    return tempfile.TemporaryDirectory(dir=curta if curta.drive.lower() == normal.drive.lower() else normal,
                                       ignore_cleanup_errors=True)


def nome_seguro(nome: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", nome).strip(" .")[:120] or "sem_nome"


_proximo: dict[Path, int] = {}  # evita recontar _1, _2, _3... a cada nome repetido


def nome_livre(pasta: Path, nome: str, antigos=()) -> Path:
    """Primeiro nome sem uso; os de `antigos` podem ser substituídos."""
    pasta.mkdir(parents=True, exist_ok=True)
    base = alvo = pasta / nome
    i = _proximo.get(base, 1)
    while alvo.exists() and alvo not in antigos:
        alvo = pasta / f"{base.stem}_{i}{base.suffix}"
        i += 1
    _proximo[base] = i
    return alvo


class Cancelado(Exception):
    """Interrompe a extração mantendo o que já foi salvo."""


def _amostras_unity(clip) -> dict[str, bytes]:
    from UnityPy.helpers.ResourceReader import get_resource_data
    if not clip.m_AudioData:
        r = clip.m_Resource
        arquivo = clip.object_reader.assets_file
        # O UnityPy troca "x.resource" (áudio) por "x.assets.resS" (texturas) se só este
        # já estiver aberto, e devolve bytes errados. Abrir o arquivo exato antes evita isso.
        try:
            arquivo.environment.find_file(r.m_Source.replace("\\", "/").rsplit("/", 1)[-1])
        except FileNotFoundError:
            pass  # em bundles o recurso é interno e o UnityPy o acha sozinho
        dados = bytes(get_resource_data(r.m_Source, arquivo, r.m_Offset, r.m_Size))
        # Dados inválidos podem derrubar o FMOD (e o processo inteiro).
        if not (dados[:4] in (b"FSB5", b"OggS", b"RIFF") or dados[4:8] == b"ftyp"):
            raise ValueError("dados de áudio não reconhecidos")
    amostras = clip.samples
    if not amostras:
        raise ValueError("áudio sem amostras")
    return amostras


class Extrator:
    def __init__(self, saida: Path, usar_carve: bool, profundidade: int, rea: list[str] | None,
                 copiar_desconhecidos: bool = True, verificar=lambda: None,
                 chaves: list[bytes] = (), detalhe=lambda msg: None):
        self.saida = saida
        self.usar_carve = usar_carve
        self.profundidade = profundidade
        self.rea = rea
        self.copiar_desconhecidos = copiar_desconhecidos
        self.verificar = verificar  # chamada com frequência; pode lançar Cancelado
        self.ignorados = 0
        self.chaves = chaves
        self.detalhe = detalhe
        self.tipos_unity = {"Texture2D", "AudioClip", "TextAsset", "Sprite", "AnimationClip"}
        self.registros: list[dict] = []
        self.malhas_unity: set = set()  # malhas já salvas, pois vários arquivos usam as mesmas
        self.pastas_unreal: dict[Path, str] = {}
        self.erros: list[dict] = []
        self.metodos: Counter = Counter()
        self.etapas: list[str] = []
        self.antigos: dict[Path, dict] = {}  # itens que continuam na galeria até o novo ficar pronto
        self.repetidos = Repetidos()  # Desktop e VR costumam trazer os mesmos arquivos

    def erro(self, origem: str, msg: object) -> None:
        self.erros.append({"origem": origem, "erro": str(msg)})

    def gravar(self, categoria: str, nome: str, dados: bytes, origem: str, tipo: str, **extra) -> str:
        alvo = nome_livre(self.saida / categoria, f"{nome}.{tipo}", self.antigos)
        self.antigos.pop(alvo, None)
        tmp = alvo.with_name(alvo.name + ".novo")
        tmp.write_bytes(dados)
        os.replace(tmp, alvo)
        self.registrar(alvo, origem, tipo, categoria)
        self.registros[-1].update(extra)
        return self.registros[-1]["rel"]

    def registrar(self, destino: Path, origem: str, tipo: str, categoria: str) -> None:
        self.repetidos.ver(destino)
        self.registros.append({
            "rel": destino.relative_to(self.saida).as_posix(),
            "nome": destino.name,
            "origem": origem,
            "tamanho": destino.stat().st_size,
            "tipo": tipo,
            "categoria": categoria,
        })

    def processar(self, arq: Path, origem: str, prof: int = 0) -> None:
        self.verificar()
        try:
            tipo = identificar(arq)
            if tipo in ("unity_bundle", "unity_assets"):
                self._unity(arq, origem)
                return
            if tipo == "unreal_pak" or (tipo == "unreal_utoc" and arq.stem != "global"):
                self.pastas_unreal.setdefault(arq.parent, origem.rpartition("/")[0])
            if tipo == "unreal_pak":
                with unreal_pak.Pak(arq, self.chaves) as pak:
                    oodle = any(e[3] not in ("", "zlib", "gzip") for e in pak.entradas().values())
                (self._unrealpak if oodle else self._unreal)(arq, origem, prof)
                return
            if tipo == "unreal_utoc":
                if arq.stem != "global":  # só tabelas internas da engine
                    self._unrealpak(arq, origem, prof)
                return
            if arq.suffix.lower() == ".ucas" and arq.with_suffix(".utoc").exists():
                return  # lido junto com o .utoc
            conteiner = tipo in ("zip", "gzip", "asar", "godot_exe") or tipo in FERRAMENTAS_EXTERNAS
            if conteiner and prof < self.profundidade:
                self._conteiner(arq, origem, tipo, prof)
                return
            if conteiner:
                self.erro(origem, f"profundidade máxima ({self.profundidade}) atingida; copiado sem extrair")
            self._classificar(arq, origem, tipo)
        except Cancelado:
            raise
        except Exception as e:  # um arquivo ruim não derruba a extração inteira
            self.erro(origem, e)

    def _unreal(self, arq: Path, origem: str, prof: int) -> None:
        falhas: Counter = Counter()
        with unreal_pak.Pak(arq, self.chaves) as pak, tempfile.TemporaryDirectory() as td:
            entradas = pak.entradas()
            for i, (nome, e) in enumerate(entradas.items()):
                self.verificar()
                if i % 50 == 0:
                    self.detalhe(f"{arq.name}: {i} de {len(entradas)}")
                ext = nome.rsplit(".", 1)[-1].lower()
                if nome.startswith("Engine/") or ext in UNREAL_AUXILIARES:
                    continue  # ícones do editor, ou lidos junto com o .uexp
                if ext != "uexp" and ext not in UNREAL_SOLTOS:
                    self.ignorados += 1
                    continue
                try:
                    dados = pak.ler(e)
                    if ext == "uexp":
                        bulk = entradas.get(nome[:-5] + ".ubulk")
                        self._unreal_asset(nome, dados, lambda: pak.ler(bulk) if bulk else b"", f"{origem}::{nome}")
                    else:
                        tmp = Path(td) / nome_seguro(nome.rsplit("/", 1)[-1])
                        tmp.write_bytes(dados)
                        self.processar(tmp, f"{origem}::{nome}", prof + 1)
                        tmp.unlink()
                except Cancelado:
                    raise
                except Exception as x:
                    falhas[str(x)[:120]] += 1
        self.metodos["unreal_pak"] += 1
        for msg, n in falhas.most_common(5):
            self.erro(origem, f"{n} arquivos não lidos: {msg}")

    def _unrealpak(self, arq: Path, origem: str, prof: int) -> None:
        exe = unreal_pak.achar_unrealpak()
        if not exe:
            raise RuntimeError("Oodle/IoStore exige a Unreal Engine instalada (usa o UnrealPak.exe dela)")
        falhas: Counter = Counter()
        with pasta_temporaria(self.saida) as td:
            up = unreal_pak.UnrealPak(exe, arq, self.chaves, Path(td))
            self.detalhe(f"{arq.name}: lendo o índice")
            uteis = {n: t for n, t in up.listar().items()
                     if not n.replace("../", "").startswith("Engine/") and
                     (n.rsplit(".", 1)[-1].lower() in UNREAL_SOLTOS | UNREAL_AUXILIARES | {"uexp"})}
            limite = min(3 << 29, shutil.disk_usage(self.saida).free // 4)
            feitos, vistos = 0, set()
            for prefixo, qtd in up.lotes(uteis, limite):
                self.verificar()
                self.detalhe(f"{arq.name}: {feitos} de {len(uteis)} (descompactando)")
                lote = Path(td) / "lote"
                try:
                    try:
                        up.extrair(prefixo, lote)
                    except RuntimeError:  # costuma ser falta de memória passageira
                        shutil.rmtree(lote, ignore_errors=True)
                        up.extrair(prefixo, lote)
                except RuntimeError as x:  # um lote ruim não perde os outros
                    self.erro(origem, f"{qtd} arquivos de {prefixo or 'tudo'} perdidos: {x}")
                    shutil.rmtree(lote, ignore_errors=True)
                    feitos += qtd
                    continue
                lote = caminho_longo(lote)
                for i, p in enumerate(sorted(x for x in lote.rglob("*") if x.is_file())):
                    self.verificar()
                    if i % 50 == 0:
                        self.detalhe(f"{arq.name}: {feitos + i} de {len(uteis)}")
                    nome, ext = p.relative_to(lote).as_posix(), p.suffix[1:].lower()
                    if nome in vistos or "Engine/" in nome[:7]:
                        continue
                    vistos.add(nome)
                    # Na UE4 com IoStore o conteúdo vem todo no .uasset, sem .uexp.
                    if ext in UNREAL_AUXILIARES and not (ext == "uasset" and not p.with_suffix(".uexp").exists()):
                        continue
                    try:
                        if ext in ("uexp", "uasset"):
                            bulk = p.with_suffix(".ubulk")
                            self._unreal_asset(nome, p.read_bytes(), lambda: bulk.read_bytes() if bulk.exists() else b"",
                                               f"{origem}::{nome}")
                        elif ext in UNREAL_SOLTOS:
                            self.processar(p, f"{origem}::{nome}", prof + 1)
                    except Cancelado:
                        raise
                    except Exception as x:
                        falhas[str(x)[:120]] += 1
                feitos += qtd
                shutil.rmtree(lote, ignore_errors=True)
        self.metodos["UnrealPak"] += 1
        for msg, n in falhas.most_common(5):
            self.erro(origem, f"{n} arquivos não lidos: {msg}")

    def _unreal_asset(self, nome: str, dados: bytes, ubulk, origem: str) -> None:
        curto = nome_seguro(nome.rsplit("/", 1)[-1].rsplit(".", 1)[0])
        if b"PF_" in dados and (img := unreal_pak.achar_textura(dados, ubulk, UNREAL_LADO_MAX)):
            alvo = nome_livre(self.saida / "texturas", curto + ".png")
            img.save(alvo, compress_level=1)
            self.registrar(alvo, origem, "png", "texturas")
        elif b"OGG" in dados or b"OggS" in dados:
            if ogg := unreal_pak.achar_ogg(dados) or unreal_pak.achar_ogg(ubulk()):
                alvo = nome_livre(self.saida / "audio", curto + ".ogg")
                alvo.write_bytes(ogg)
                self.registrar(alvo, origem, "ogg", "audio")
            else:
                self.ignorados += 1
        else:
            self.ignorados += 1

    def _pacotes(self, origem: str) -> tuple[dict[str, Path], set[str]]:
        """(texturas por pacote, todos os pacotes) já extraídos dos .pak da pasta `origem`."""
        texturas, prontos = {}, set()
        for r in self.registros:
            pak, sep, nome = r["origem"].partition("::")
            if sep and pak.rpartition("/")[0] == origem:
                pacote = nome.replace("../", "").rsplit(".", 1)[0].lower()
                prontos.add(pacote)
                if r["categoria"] == "texturas":
                    texturas.setdefault(pacote, self.saida / r["rel"])
        return texturas, prontos

    def _trocar(self, r: dict, dados: bytes) -> None:
        p = self.saida / r["rel"]
        tmp = p.with_name(p.name + ".novo")
        tmp.write_bytes(dados)
        os.replace(tmp, p)
        self.repetidos.ver(p)
        r["tamanho"] = len(dados)

    def _reler_grandes(self, pasta: Path, origem: str) -> None:
        """Lê de novo do jogo as texturas com pixels no .ubulk, que saíam com ruído."""
        def png(img):
            s = io.BytesIO()
            img.save(s, "PNG", compress_level=4)
            return s.getvalue()
        for arq in sorted(pasta.glob("*.pak")):
            de = f"{origem}/{arq.name}::" if origem else f"{arq.name}::"
            regs = [r for r in self.registros if r["categoria"] == "texturas" and r["tipo"] == "png"
                    and r["origem"].startswith(de)]
            if not regs:
                continue
            with unreal_pak.Pak(arq, self.chaves) as pak, ThreadPoolExecutor(4) as ex:
                entradas = pak.entradas()
                grandes = [(r, n) for r in regs if (n := r["origem"][len(de):]).endswith(".uexp")
                           and n[:-5] + ".ubulk" in entradas]
                if any(entradas[n][3] not in ("", "zlib", "gzip") for _, n in grandes):
                    self.erro(de[:-2], "texturas grandes antigas podem ter ruído; use Extrair de novo")
                    continue
                for i in range(0, len(grandes), 16):
                    self.verificar()
                    self.detalhe(f"relendo texturas: {i} de {len(grandes)}")
                    feitas = []
                    for r, n in grandes[i:i + 16]:
                        img = unreal_pak.achar_textura(pak.ler(entradas[n]), lambda: pak.ler(entradas[n[:-5] + ".ubulk"]),
                                                       UNREAL_LADO_MAX)
                        if img:
                            feitas.append((r, ex.submit(png, img)))
                    for r, f in feitas:
                        self._trocar(r, f.result())

    def corrigir_texturas(self) -> None:
        """Refaz as texturas lidas errado e os materiais dos modelos de uma extração antiga da Unreal."""
        for pasta, origem in self.pastas_unreal.items():
            self._reler_grandes(pasta, origem)
            imagens = [r for r in self.registros if r["categoria"] == "texturas" and r["tipo"] == "png"
                       and "::" in r["origem"] and r["origem"].partition("::")[0].rpartition("/")[0] == origem]
            with ThreadPoolExecutor(4) as ex:
                for i, (r, dados) in enumerate(zip(imagens, ex.map(lambda r: _relevo_png(self.saida / r["rel"]), imagens))):
                    if i % 100 == 0:
                        self.verificar()
                        self.detalhe(f"texturas: {i} de {len(imagens)}")
                    if dados:
                        self._trocar(r, dados)
            exe = unreal_modelos.achar_cue()
            de = f"{origem or pasta.name}::"
            modelos = {r["origem"][len(de):]: r for r in self.registros
                       if r["categoria"] == "modelos" and r["origem"].startswith(de)}
            if not exe or not modelos:
                continue
            with pasta_temporaria(self.saida) as td:
                m = unreal_modelos.ModelosUnreal(exe, pasta, self.chaves, Path(td), self._pacotes(origem)[0],
                                                 self.detalhe, self.verificar)
                for pacote, dados in m.refazer({p: self.saida / r["rel"] for p, r in modelos.items()}):
                    self._trocar(modelos[pacote], dados)

    def modelos_unreal(self) -> None:
        """Depois das texturas, porque elas são embutidas nos modelos."""
        exe = unreal_modelos.achar_cue()
        for pasta, origem in self.pastas_unreal.items():
            if not exe:
                self.erro(origem, "modelos 3D da Unreal exigem o CUE4Parse.CLI em ferramentas/cue4parse")
                continue
            texturas, prontos = self._pacotes(origem)
            try:
                with pasta_temporaria(self.saida) as td:
                    m = unreal_modelos.ModelosUnreal(exe, pasta, self.chaves, Path(td), texturas,
                                                     self.detalhe, self.verificar)
                    rels, contagem = {}, Counter()
                    for pacote, tipo, dados, modelo in m.exportar(prontos):
                        nome, de = nome_seguro(pacote.rsplit("/", 1)[-1]), f"{origem or pasta.name}::{pacote}"
                        if tipo == "modelo":
                            rels[pacote] = self.gravar("modelos", nome, dados, de, "glb"), len(self.registros)
                        else:
                            self.gravar("animacoes", nome, dados, de, "glb", modelo=rels[modelo][0])
                            contagem[modelo] += 1
                    for modelo, n in contagem.items():
                        self.registros[rels[modelo][1] - 1]["animacoes"] = n
                    self.metodos["CUE4Parse"] += 1
                    for msg, n in m.falhas.most_common(5):
                        self.erro(origem or pasta.name, f"{n}x {msg}")
            except Cancelado:
                raise
            except Exception as e:
                self.erro(origem or pasta.name, e)

    # ---- cenários, personagens e funções (depois dos modelos, que são as peças)

    def cenas(self, entrada: Path) -> None:
        for pasta, origem in self.pastas_unreal.items():
            try:
                self._cenas_unreal(pasta, origem)
            except Cancelado:
                raise
            except Exception as e:
                self.erro(origem or pasta.name, f"cenários e funções: {e}")
        if entrada.is_dir():
            self._cenas_unity(entrada)
        self.detalhe("reunindo personagens")
        for nome, origem, d in cenas.personagens(self.registros, self.saida):
            self.gravar("personagens", nome_seguro(nome), json.dumps(d, ensure_ascii=False).encode(), origem,
                        "personagem", pecas=len(d["pecas"]))

    def _gravar_funcoes(self, nome: str, origem: str, classes: list[dict]) -> None:
        if classes:
            classes.sort(key=lambda c: c["classe"].lower())
            self.gravar("funcoes", nome, json.dumps(classes, ensure_ascii=False).encode(), origem, "funcoes",
                        total=sum(len(c["funcoes"]) for c in classes))

    def _cenas_unreal(self, pasta: Path, origem: str) -> None:
        exe = unreal_modelos.achar_cue()
        if not exe:
            raise RuntimeError("exigem o CUE4Parse.CLI em ferramentas/cue4parse")
        prontos, modelos = set(), {}
        for r in self.registros:
            pak, sep, nome = r["origem"].partition("::")
            if sep and (pak == origem or pak.rpartition("/")[0] == origem):
                pacote = nome.replace("../", "")
                pacote = (pacote if r["categoria"] in CATEGORIAS_3D else pacote.rsplit(".", 1)[0]).lower()
                prontos.add(pacote)
                if r["categoria"] == "modelos":
                    modelos[pacote] = self.saida / r["rel"]
        classes = []
        with pasta_temporaria(self.saida) as td:
            m = unreal_modelos.ModelosUnreal(exe, pasta, self.chaves, Path(td), self._pacotes(origem)[0],
                                             self.detalhe, self.verificar)
            for tipo, pacote, dados, n in m.cenas(prontos, modelos):
                if tipo == "funcoes":
                    classes += dados
                else:
                    self.gravar("cenarios", nome_seguro(pacote.rsplit("/", 1)[-1]), dados,
                                f"{origem or pasta.name}::{pacote}", "glb", pecas=n)
        self._gravar_funcoes("Blueprints", f"{origem or pasta.name}::Blueprints", classes)
        for msg, n in m.falhas.most_common(5):
            self.erro(origem or pasta.name, f"{n}x {msg}")

    def _cenas_unity(self, entrada: Path) -> None:
        for dll in sorted(entrada.rglob("Assembly-*.dll")):
            self.verificar()
            rel = dll.relative_to(entrada).as_posix()
            try:
                self._gravar_funcoes(dll.stem, rel, funcoes.dll(dll))
            except Exception as e:
                self.erro(rel, f"funções: {e}")
        if next(entrada.rglob("global-metadata.dat"), None):
            self.erro(entrada.name, "jogo compilado com IL2CPP: as funções C# não são listadas")
        for fases in sorted({p.parent for p in entrada.rglob("level*") if re.fullmatch(r"level\d+", p.name)}):
            import UnityPy
            nomes = {}
            try:
                for o in UnityPy.load(str(fases / "globalgamemanagers")).objects:
                    if o.type.name == "BuildSettings":
                        lista = getattr(o.read(), "scenes", None) or getattr(o.read(), "levels", None) or []
                        nomes = {f"level{i}": Path(c).stem for i, c in enumerate(lista)}
            except Exception:
                pass  # sem os nomes, vale o do arquivo
            for arq in sorted((p for p in fases.glob("level*") if re.fullmatch(r"level\d+", p.name)),
                              key=lambda p: int(p.name[5:])):
                self.verificar()
                rel = arq.relative_to(entrada).as_posix()
                self.detalhe(f"cenário {nomes.get(arq.name, arq.name)}")
                try:
                    r = unity_modelos.Modelos(set(), self.verificar).cena(UnityPy.load(str(arq)).objects)
                except Cancelado:
                    raise
                except Exception as e:
                    self.erro(rel, f"cenário: {type(e).__name__}: {e}"[:200])
                    continue
                if r:
                    self.gravar("cenarios", nome_seguro(nomes.get(arq.name) or arq.name), r[0], rel, "glb", pecas=r[1])
                    if r[2]:
                        self.erro(rel, f"cenário incompleto: {dict(r[2].most_common(4))}")

    def _unity(self, arq: Path, origem: str) -> None:
        try:
            import UnityPy
        except ImportError:
            raise RuntimeError("requer o UnityPy (pip install UnityPy)") from None
        UnityPy.config.FALLBACK_UNITY_VERSION = UnityPy.config.FALLBACK_UNITY_VERSION or "2020.3.0f1"
        falhas: Counter = Counter()
        exemplo = ""
        objetos = list(UnityPy.load(str(arq)).objects)
        for obj in objetos:
            tipo = obj.type.name
            if tipo not in self.tipos_unity:
                continue
            self.verificar()
            try:
                self._unity_objeto(obj.read(), tipo, origem)
            except Cancelado:
                raise
            except Exception as e:
                falhas[tipo] += 1
                exemplo = f"{type(e).__name__}: {e}"[:200]
        modelos = unity_modelos.Modelos(self.malhas_unity, self.verificar)
        for nome, dados, animacoes, e in modelos.exportar(objetos):
            if e is None:
                self.gravar("modelos", nome_seguro(nome), dados, origem, "glb", animacoes=animacoes)
            else:
                falhas["Modelo"] += 1
                exemplo = f"{type(e).__name__}: {e}"[:200]
        if modelos.humanoides:
            self.erro(origem, f"{sum(modelos.humanoides.values())} animações humanoides (músculos da Unity) não convertidas")
        self.metodos["unitypy"] += 1
        if falhas:
            self.erro(origem, f"objetos não exportados {dict(falhas)}; último: {exemplo}")

    def _unity_objeto(self, d, tipo: str, origem: str) -> None:
        nome = nome_seguro(d.m_Name or tipo)
        if tipo == "Texture2D":
            if d.m_Width and d.m_Height:
                imagem = d.image
                alvo = nome_livre(self.saida / "texturas", nome + ".png")
                imagem.save(alvo, compress_level=1)
                self.registrar(alvo, origem, "png", "texturas")
        elif tipo == "AudioClip":
            for arquivo, dados in _amostras_unity(d).items():
                alvo = nome_livre(self.saida / "audio", nome_seguro(arquivo))
                alvo.write_bytes(dados)
                self.registrar(alvo, origem, identificar(alvo), "audio")
        elif tipo == "Sprite":
            t = d.m_RD.texture.read() if d.m_RD.texture.m_PathID else None
            if t is None or (d.m_Rect.width, d.m_Rect.height) != (t.m_Width, t.m_Height):  # senão, já está em texturas
                b = io.BytesIO()
                unity_modelos.imagem_sprite(d).save(b, "PNG", compress_level=1)
                self.gravar("sprites", nome, b.getvalue(), origem, "png")
        elif tipo == "AnimationClip":
            for quadros, tempos in unity_modelos.animacoes_sprites(d):
                b = io.BytesIO()
                quadros[0].save(b, "WEBP", save_all=True, append_images=quadros[1:], duration=tempos, loop=0, quality=88)
                self.gravar("animacoes", nome, b.getvalue(), origem, "webp", quadros=len(quadros))
        else:
            dados = d.m_Script
            if isinstance(dados, str):
                dados = dados.encode("utf-8", "surrogateescape")
            if dados and _parece_texto(dados[:512]):
                alvo = nome_livre(self.saida / "documentos", nome + ".txt")
                alvo.write_bytes(dados)
                self.registrar(alvo, origem, "texto", "documentos")

    def _conteiner(self, arq: Path, origem: str, tipo: str, prof: int) -> None:
        self.detalhe(f"{arq.name}: extraindo")
        with pasta_temporaria(self.saida) as td:
            tmp = Path(td) / "out"
            tmp.mkdir()
            gdre = godot.achar_gdre() if tipo in ("godot_pck", "godot_exe") else None
            if gdre:
                try:
                    itens = godot.recuperar(gdre, arq, self.chaves, tmp)
                    self.metodos["gdsdecomp"] += 1
                    for item in itens:
                        self.processar(item, f"{origem}::{_relativo(item, tmp)}", prof + 1)
                    return
                except Cancelado:
                    raise
                except Exception as e:
                    self.erro(origem, f"{e}; tentando sem o gdsdecomp")
                    tmp = Path(td) / "out2"
                    tmp.mkdir()
            try:
                metodo = self._extrair(arq, tipo, tmp, Path(td))
            except Exception as e:
                self.erro(origem, f"extração falhou: {e}")
                self._classificar(arq, origem, tipo)  # preserva o original
                return
            self.metodos[metodo] += 1
            base = tmp / "rea" if metodo == "rea" else tmp
            for item in sorted(base.rglob("*")):
                if item.is_file():
                    self.processar(item, f"{origem}::{item.relative_to(base).as_posix()}", prof + 1)

    def _extrair(self, arq: Path, tipo: str, tmp: Path, td: Path) -> str:
        if tipo == "gzip":
            extrair_gzip(arq, tmp)
            return "python"
        if tipo == "godot_exe":
            inicio, tam = pck_embutido(arq)
            if versao_pck(arq, inicio) == 1:
                extrair_pck_v1(arq, tmp, inicio)
                return "python"
            pck = td / "embutido.pck"
            with open(arq, "rb") as s, open(pck, "wb") as d:
                s.seek(inicio)
                while tam > 0 and (bloco := s.read(min(tam, 1 << 20))):
                    d.write(bloco)
                    tam -= len(bloco)
            arq, tipo = pck, "godot_pck"
        elif tipo == "godot_pck" and versao_pck(arq) == 1:
            extrair_pck_v1(arq, tmp)
            return "python"

        motivo = "REA indisponível"
        if self.rea:
            try:
                extrair_rea(self.rea, arq, tipo, tmp)
                return "rea"
            except RuntimeError as e:
                motivo = str(e)
        if tipo == "zip":
            print(f"  aviso: {arq.name}: {motivo}; usando zipfile", file=sys.stderr)
            extrair_zip(arq, tmp)
            return "python"
        if tipo in FERRAMENTAS_EXTERNAS:
            try:
                return extrair_externa(tipo, arq, tmp)
            except RuntimeError as e:
                raise RuntimeError(f"{motivo}; {e}") from e
        raise RuntimeError(motivo)

    def _classificar(self, arq: Path, origem: str, tipo: str) -> None:
        cat = CATEGORIA.get(tipo)
        if not cat and self.usar_carve:
            achados = carve(arq, self.saida / "carve")
            for a in achados:
                self.registrar(a, origem, a.suffix[1:], "carve")
            if achados:
                return
        if not cat and not self.copiar_desconhecidos:
            self.ignorados += 1
            return
        cat = cat or "desconhecidos"
        destino = nome_livre(self.saida / cat, arq.name)
        shutil.copy2(arq, destino)
        self.registrar(destino, origem, tipo, cat)

    def salvar_manifest(self) -> Path:
        categorias: dict[str, dict] = {}
        for r in sorted(self.registros, key=lambda r: r["nome"].lower()):
            cid = r["categoria"]
            categorias.setdefault(cid, {**CATEGORIAS_INFO[cid], "itens": []})["itens"].append(r)
        alvo = self.saida / "manifest.json"
        tmp = self.saida / "manifest.tmp"
        tmp.write_text(json.dumps({
            "gerado_em": datetime.now().isoformat(timespec="seconds"),
            "total": len(self.registros),
            "ignorados": self.ignorados,
            "extratores": dict(self.metodos),
            "etapas": self.etapas,
            "categorias": categorias,
            "erros": self.erros,
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, alvo)
        return alvo


def executar(entrada: Path, saida: Path, *, usar_carve=False, profundidade=3, usar_rea=True,
             limpar=False, copiar_desconhecidos=True, progresso=lambda i, n, nome: None,
             cancelado=lambda: False, chaves: list[bytes] = (),
             detalhe=lambda msg: None) -> tuple[Extrator, str | None]:
    """Extrai entrada em saida. Devolve (extrator, motivo da interrupção ou None)."""
    entrada, saida = entrada.resolve(), saida.resolve()
    if not entrada.exists():
        raise ValueError(f"entrada inválida: {entrada}")
    if entrada.is_relative_to(saida):
        raise ValueError("a saída não pode conter a entrada")
    marcador = saida / ".extracao_incompleta"
    if (saida / "manifest.json").exists() or marcador.exists():
        if not limpar:
            raise ValueError(f"já existe uma extração em {saida}; use --limpar ou outra pasta")
        for cat in CATEGORIAS_INFO:  # só as pastas que este script cria
            shutil.rmtree(saida / cat, ignore_errors=True)
        (saida / "manifest.json").unlink(missing_ok=True)
    saida = caminho_longo(saida)
    saida.mkdir(parents=True, exist_ok=True)
    marcador.touch()
    _proximo.clear()

    def verificar():
        if cancelado():
            raise Cancelado("cancelado pelo usuário")
        if shutil.disk_usage(saida).free < ESPACO_MINIMO:
            raise Cancelado("pouco espaço livre no disco de saída")

    ext = Extrator(saida, usar_carve, profundidade, comando_rea() if usar_rea else None,
                   copiar_desconhecidos, verificar, chaves, detalhe)
    motivo = None
    try:
        if entrada.is_file():
            progresso(0, 1, entrada.name)
            ext.processar(entrada, entrada.name)
        else:
            arquivos = [p for p in sorted(entrada.rglob("*"))
                        if p.is_file() and not p.is_relative_to(saida)]
            for i, arq in enumerate(arquivos):
                rel = arq.relative_to(entrada).as_posix()
                progresso(i, len(arquivos), rel)
                ext.processar(arq, rel)
        ext.modelos_unreal()
        ext.etapas += ["modelos", "texturas2"]
        ext.cenas(entrada)
        ext.etapas.append("cenas")
    except Cancelado as e:
        motivo = str(e)
    ext.salvar_manifest()
    marcador.unlink()
    return ext, motivo


CATEGORIAS_3D = ("sprites", "animacoes", "modelos")
CATEGORIAS_CENAS = ("personagens", "cenarios", "funcoes")


def _relevo_png(p: Path) -> bytes | None:
    """PNG corrigido, se a imagem for um mapa de relevo gravado sem o canal azul."""
    from PIL import Image, ImageStat
    with Image.open(p) as img:
        if img.mode != "RGB":
            return None
        r, g, b = img.split()
        if b.getextrema()[1] or not (90 < ImageStat.Stat(r).mean[0] < 165 and 90 < ImageStat.Stat(g).mean[0] < 165):
            return None
        s = io.BytesIO()
        relevo_completo(img).save(s, "PNG", compress_level=4)
        return s.getvalue()


def adicionar_3d(entrada: Path, saida: Path, *, progresso=lambda i, n, nome: None, cancelado=lambda: False,
                 chaves: list[bytes] = (), detalhe=lambda msg: None) -> tuple[Extrator, str | None]:
    """Acrescenta o que falta (modelos e animações; personagens, cenários e funções) a uma extração
    pronta, sem mexer no resto."""
    entrada, saida = entrada.resolve(), caminho_longo(saida.resolve())
    m = json.loads((saida / "manifest.json").read_text(encoding="utf-8"))

    def verificar():
        if cancelado():
            raise Cancelado("cancelado pelo usuário")
        if shutil.disk_usage(saida).free < ESPACO_MINIMO:
            raise Cancelado("pouco espaço livre no disco de saída")
    ext = Extrator(saida, False, 3, None, False, verificar, chaves, detalhe)
    ext.registros = [r for c in m["categorias"].values() for r in c["itens"]]
    ext.erros, ext.ignorados, ext.metodos = m["erros"], m["ignorados"], Counter(m["extratores"])
    ext.tipos_unity = {"Sprite", "AnimationClip"}
    ext.etapas = m.get("etapas", ["modelos"] if "modelos" in m["categorias"] else [])
    refazer = CATEGORIAS_CENAS + (() if "modelos" in ext.etapas else CATEGORIAS_3D)
    ext.antigos = {saida / r["rel"]: r for r in ext.registros if r["categoria"] in CATEGORIAS_CENAS}
    ext.registros = [r for r in ext.registros if r["categoria"] not in refazer
                     or Path(r["origem"]).suffix.lower() in (".glb", ".gltf", ".obj", ".fbx")]
    conhecidos = {r["rel"] for r in ext.registros}
    for cat in refazer:  # sobras de uma tentativa que foi interrompida
        for p in (saida / cat).glob("*"):
            if f"{cat}/{p.name}" not in conhecidos and p not in ext.antigos:
                p.unlink()
    _proximo.clear()
    motivo = None
    arquivos = [entrada] if entrada.is_file() else [p for p in sorted(entrada.rglob("*")) if p.is_file()]
    try:
        for i, arq in enumerate(arquivos):
            verificar()
            rel = arq.name if arq == entrada else arq.relative_to(entrada).as_posix()
            progresso(i, len(arquivos), rel)
            try:
                tipo = identificar(arq)
                if tipo in ("unity_bundle", "unity_assets"):
                    if "modelos" not in ext.etapas:
                        ext._unity(arq, rel)
                elif tipo == "unreal_pak" or (tipo == "unreal_utoc" and arq.stem != "global"):
                    ext.pastas_unreal.setdefault(arq.parent, rel.rpartition("/")[0])
            except Cancelado:
                raise
            except Exception as e:
                ext.erro(rel, e)
        if "modelos" not in ext.etapas:
            ext.modelos_unreal()
            ext.etapas += ["modelos", "texturas2"]
        if "texturas2" not in ext.etapas:
            ext.corrigir_texturas()
            ext.etapas = [e for e in ext.etapas if e != "texturas"] + ["texturas2"]
        ext.etapas = [e for e in ext.etapas if e != "cenas"]
        ext.cenas(entrada)
        ext.etapas.append("cenas")
    except Cancelado as e:
        motivo = str(e)
        ext.registros += ext.antigos.values()  # os que não chegaram a ser refeitos continuam valendo
    else:
        for p in ext.antigos:
            p.unlink(missing_ok=True)
    ext.erros = [e for i, e in enumerate(ext.erros) if e not in ext.erros[:i]]
    ext.salvar_manifest()
    return ext, motivo


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Extrator de assets de jogos organizado por tipo")
    ap.add_argument("-i", "--entrada", required=True, type=Path, help="pasta do jogo ou um único arquivo")
    ap.add_argument("-o", "--saida", required=True, type=Path)
    ap.add_argument("--carve", action="store_true", help="varre mídia embutida em arquivos desconhecidos")
    ap.add_argument("--profundidade", type=int, default=3, help="níveis de contêineres aninhados")
    ap.add_argument("--sem-rea", action="store_true", help="não usa o REA")
    ap.add_argument("--sem-desconhecidos", action="store_true", help="não copia arquivos não reconhecidos")
    ap.add_argument("--chave", action="append", default=[], help="chave AES da Unreal (hex ou base64)")
    ap.add_argument("--limpar", action="store_true", help="apaga o resultado de uma extração anterior")
    args = ap.parse_args()

    def progresso(i, n, nome):
        if i and i % 100 == 0:
            print(f"  {i}/{n} analisados...", file=sys.stderr)

    try:
        ext, motivo = executar(args.entrada, args.saida, usar_carve=args.carve,
                               profundidade=args.profundidade, usar_rea=not args.sem_rea,
                               limpar=args.limpar, copiar_desconhecidos=not args.sem_desconhecidos,
                               progresso=progresso, chaves=[unreal_pak.ler_chave(c) for c in args.chave])
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1

    if motivo:
        print(f"INTERROMPIDO: {motivo}")
    print("\nPor categoria:")
    for c, n in Counter(r["categoria"] for r in ext.registros).most_common():
        print(f"  {c:16s} {n}")
    print(f"\nContêineres extraídos por: {dict(ext.metodos) or 'nenhum'}")
    print(f"Total: {len(ext.registros)} arquivos   |   Ignorados: {ext.ignorados}   |   Erros: {len(ext.erros)}")
    for e in ext.erros[:10]:
        print(f"  ! {e['origem']}: {e['erro']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
