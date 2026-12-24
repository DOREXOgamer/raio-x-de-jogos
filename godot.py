"""godot.py — recupera projetos Godot com o gdsdecomp (GDRE Tools) e localiza a chave dos PCK cifrados.

O gdsdecomp (MIT, https://github.com/GDRETools/gdsdecomp) fica em ferramentas/gdre/.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms

try:  # o CFB mudou de módulo nas versões novas do cryptography
    from cryptography.hazmat.decrepit.ciphers.modes import CFB
except ImportError:
    from cryptography.hazmat.primitives.ciphers.modes import CFB

import unreal_pak

GDRE = Path(__file__).parent / "ferramentas" / "gdre" / "gdre_tools.exe"
# Arquivos internos do projeto recuperado; os originais já saem convertidos ao lado.
_INTERNOS = {".godot", ".import", ".autoconverted"}


def pck_embutido(exe: Path) -> tuple[int, int] | None:
    """(início, tamanho) do PCK anexado ao fim de um executável Godot."""
    total = exe.stat().st_size
    if total < 12:
        return None
    with open(exe, "rb") as f:
        f.seek(-12, os.SEEK_END)
        tam, magic = struct.unpack("<Q4s", f.read(12))
        inicio = total - 12 - tam
        if magic != b"GDPC" or inicio < 0:
            return None
        f.seek(inicio)
        return (inicio, tam) if f.read(4) == b"GDPC" else None


def achar_gdre() -> str | None:
    return str(GDRE) if GDRE.exists() else shutil.which("gdre_tools")


def recuperar(exe: str, pck: Path, chaves: list[bytes], destino: Path) -> list[Path]:
    """Recupera o projeto em destino e devolve os arquivos que interessam."""
    prova = _prova(pck)
    chave = next((c for c in chaves if prova(c)), None) if prova else None
    if prova and not chave:
        raise RuntimeError("PCK criptografado: procure ou informe a chave")
    cmd = [exe, "--headless", f"--recover={pck}", f"--output={destino}"]
    if chave:
        cmd.append(f"--key={chave.hex()}")
    p = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=3600)
    if p.returncode:
        erros = [l for l in (p.stdout + p.stderr).splitlines() if l.lower().startswith("error")]
        raise RuntimeError(f"gdsdecomp: {erros[-1][:200] if erros else f'código {p.returncode}'}")
    if os.name == "nt":
        destino = Path("\\\\?\\" + str(destino.resolve()))  # caminhos com mais de 260 caracteres
    return [a for a in sorted(destino.rglob("*")) if a.is_file()
            and not _INTERNOS & set(a.relative_to(destino).parts)
            and a.suffix not in (".import", ".uid") and a.name != "gdre_export.log"]


# ------------------------------------------------------------------- chave

def _prova(caminho: Path):
    """Função bytes->bool que reconhece a chave certa, ou None se nada é cifrado (PCK do Godot 4)."""
    if caminho.suffix.lower() == ".exe":
        achado = pck_embutido(caminho)
        if not achado:
            raise ValueError("sem PCK embutido")
        inicio = achado[0]
    else:
        inicio = 0
    with open(caminho, "rb") as f:
        f.seek(inicio)
        cab = f.read(40)
        if cab[:4] != b"GDPC":
            raise ValueError("não é um PCK")
        versao = struct.unpack_from("<I", cab, 4)[0]
        if versao < 2:
            return None  # Godot 3: só scripts podem ser cifrados, num formato próprio
        marcas, base = struct.unpack_from("<IQ", cab, 20)
        rel = inicio if marcas & 2 else 0
        f.seek(rel + struct.unpack_from("<Q", cab, 32)[0] if versao >= 3 else inicio + 96)
        qtd = struct.unpack("<I", f.read(4))[0]
        if marcas & 1:
            return _testador(f, diretorio=True)
        menor = None
        for _ in range(qtd):
            f.seek(struct.unpack("<I", f.read(4))[0], os.SEEK_CUR)
            off, tam, _md5, fl = struct.unpack("<QQ16sI", f.read(36))
            if fl & 1 and tam and (menor is None or tam < menor[1]):
                menor = off, tam
        if not menor:
            return None
        f.seek(rel + base + menor[0])
        return _testador(f, diretorio=False)


def _testador(f, diretorio: bool):
    md5, tam, iv = struct.unpack("<16sQ16s", f.read(40))
    if tam > 1 << 28:
        raise ValueError("PCK cifrado em formato desconhecido")
    dados = f.read((tam + 15) & ~15)

    def testar(chave: bytes) -> bool:
        # O índice começa com o tamanho do primeiro caminho; descarta quase tudo num só bloco.
        if diretorio and not 0 < struct.unpack_from("<I", _cfb(chave, iv, dados[:16]))[0] < 4096:
            return False
        return hashlib.md5(_cfb(chave, iv, dados)[:tam]).digest() == md5
    return testar


def _cfb(chave: bytes, iv: bytes, dados: bytes) -> bytes:
    return Cipher(algorithms.AES(chave), CFB(iv)).decryptor().update(dados)


def paks(raiz: Path) -> list[Path]:
    if raiz.is_file():
        return [raiz]
    return sorted(raiz.rglob("*.pck")) + [e for e in sorted(raiz.rglob("*.exe")) if pck_embutido(e)]


def situacao(raiz: Path, chaves: list[bytes]) -> tuple[int, list[Path]]:
    """(total de PCK, cifrados que nenhuma das chaves abre)."""
    total, faltam = 0, []
    for p in paks(raiz):
        try:
            prova = _prova(p)
        except (ValueError, OSError, struct.error):
            continue
        total += 1
        if prova and not any(prova(c) for c in chaves):
            faltam.append(p)
    return total, faltam


def procurar_chave(raiz: Path, pck: Path, progresso=lambda msg: None) -> bytes | None:
    prova = _prova(pck)
    return unreal_pak.procurar_em_exes(raiz, pck, prova, progresso) if prova else None
