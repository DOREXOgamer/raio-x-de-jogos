"""unreal_pak.py — lê pacotes .pak da Unreal (v3 a v11) e localiza a chave AES dos criptografados.

A busca só lê os arquivos instalados (não executa nem anexa ao jogo) e uma chave
só é aceita se decifrar corretamente o índice do próprio pacote.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC = b"\xe1\x12\x6f\x5a"


def _decifrar(chave: bytes, dados: bytes) -> bytes:
    return Cipher(algorithms.AES(chave), modes.ECB()).decryptor().update(dados)


def _alinhar(n: int) -> int:
    return (n + 15) & ~15


def ler_chave(texto: str) -> bytes:
    """Aceita hexadecimal (com ou sem 0x) ou base64; precisa ter 32 bytes."""
    texto = texto.strip()
    try:
        chave = bytes.fromhex(texto.removeprefix("0x").removeprefix("0X"))
    except ValueError:
        try:
            chave = base64.b64decode(texto, validate=True)
        except binascii.Error:
            chave = b""
    if len(chave) != 32:
        raise ValueError("A chave precisa ter 32 bytes: 64 dígitos hexadecimais ou base64.")
    return chave


class PrecisaChave(Exception):
    pass


class _Leitor:
    def __init__(self, dados: bytes):
        self.d, self.p = dados, 0

    def ler(self, fmt: str):
        v = struct.unpack_from("<" + fmt, self.d, self.p)
        self.p += struct.calcsize("<" + fmt)
        return v if len(v) > 1 else v[0]

    def texto(self) -> str:
        n = self.ler("i")
        if n < 0:
            n = -n * 2
        largo = n and struct.unpack_from("<i", self.d, self.p - 4)[0] < 0
        if n > len(self.d) - self.p:
            raise ValueError("índice do .pak corrompido")
        s = self.d[self.p:self.p + n]
        self.p += n
        return s.decode("utf-16-le" if largo else "utf-8", "replace").rstrip("\0")


class Pak:
    def __init__(self, caminho: Path, chaves: list[bytes] = ()):
        self.caminho = caminho
        self.f = open(caminho, "rb")
        try:
            self._rodape()
            self.chave = None
            if chaves and (prova := self.prova()):
                self.chave = next((c for c in chaves if prova(c)), None)
        except BaseException:
            self.f.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.f.close()

    def _rodape(self) -> None:
        self.f.seek(0, 2)
        total = self.f.tell()
        n = min(total, 400)
        self.f.seek(total - n)
        fim = self.f.read(n)
        i = fim.rfind(MAGIC)
        if i < 0 or len(fim) - i < 44:
            raise ValueError("não é um .pak da Unreal")
        self.versao, self.off, self.tam = struct.unpack_from("<IQQ", fim, i + 4)
        if not 3 <= self.versao <= 11 or self.off + self.tam > total:
            raise ValueError(f"versão de .pak não suportada: {self.versao}")
        self.sha1 = fim[i + 24:i + 44]
        self.cifrado = self.versao >= 4 and i > 0 and fim[i - 1] == 1
        nomes = fim[i + 44 + (self.versao == 9):]
        self.metodos = [""] + [nomes[k:k + 32].split(b"\0")[0].decode("latin1").lower()
                               for k in range(0, len(nomes) - 31, 32)]
        self.f.seek(self.off)
        self.bloco = self.f.read(16)

    def testar(self, chave: bytes) -> bool:
        if _indice_valido(_decifrar(chave, self.bloco)):
            return True
        # Pacotes quase vazios têm outro ponto de montagem; aí vale o SHA-1 do índice.
        if self.tam > 1 << 20:
            return False
        self.f.seek(self.off)
        return hashlib.sha1(_decifrar(chave, self.f.read(self.tam))).digest() == self.sha1

    def prova(self):
        """Função bytes->bool que reconhece a chave certa, ou None se nada é cifrado."""
        if self.cifrado:
            return self.testar
        # Índice aberto, mas arquivos cifrados: a chave certa produz um zlib válido.
        cifrados = [e for e in self.entradas().values() if e[4] and e[3] == "zlib" and e[5]]
        if not cifrados:
            return None
        e = min(cifrados, key=lambda e: e[1])
        ini, fim = e[5][0]
        self.f.seek(e[0] + ini)
        dados = self.f.read(_alinhar(fim - ini))

        def testar(chave: bytes) -> bool:
            if _decifrar(chave, dados[:16])[0] != 0x78:
                return False
            try:
                zlib.decompress(_decifrar(chave, dados)[:fim - ini])
                return True
            except zlib.error:
                return False
        return testar

    def _regiao(self, off: int, tam: int) -> bytes:
        self.f.seek(off)
        d = self.f.read(tam)
        return _decifrar(self.chave, d) if self.cifrado else d

    def entradas(self) -> dict[str, tuple]:
        """nome -> (offset, comprimido, original, método, cifrado, blocos, tamanho do bloco)"""
        if self.cifrado and not self.chave:
            raise PrecisaChave("pacote criptografado: procure ou informe a chave")
        r = _Leitor(self._regiao(self.off, self.tam))
        base = re.sub(r"^(\.\./)+", "", r.texto())
        qtd = r.ler("i")
        if self.versao < 10:
            return {base + r.texto(): self._entrada(r) for _ in range(qtd)}

        r.ler("Q")
        if r.ler("i"):
            r.ler("qq20s")
        if not r.ler("i"):
            raise ValueError(".pak sem lista de nomes de arquivos")
        doff, dtam, _ = r.ler("qq20s")
        n = r.ler("i")
        codificadas = r.d[r.p:r.p + n]
        r.p += n
        soltas = [self._entrada(r) for _ in range(r.ler("i"))]

        d = _Leitor(self._regiao(doff, dtam))
        saida = {}
        for _ in range(d.ler("i")):
            pasta = d.texto().lstrip("/")
            for _ in range(d.ler("i")):
                nome, pos = d.texto(), d.ler("i")
                if pos >= 0:
                    saida[base + pasta + nome] = self._codificada(codificadas, pos)
                elif pos != -2**31:  # -2**31 = arquivo apagado
                    saida[base + pasta + nome] = soltas[-pos - 1]
        return saida

    def _entrada(self, r: _Leitor) -> tuple:
        off, comp, orig, metodo = r.ler("qqqI")
        r.ler("20s")
        blocos = [r.ler("qq") for _ in range(r.ler("i"))] if metodo else []
        cifrado, tam_bloco = r.ler("BI")
        if self.versao < 5:
            blocos = [(a - off, b - off) for a, b in blocos]
        if self.versao < 8:
            nome = {0: "", 1: "zlib", 2: "gzip"}.get(metodo, "oodle")
        else:
            nome = self.metodos[metodo]
        return off, comp, orig, nome, bool(cifrado & 1), blocos, tam_bloco

    def _codificada(self, dados: bytes, pos: int) -> tuple:
        r = _Leitor(dados)
        r.p = pos
        fl = r.ler("I")
        tam_bloco = fl & 0x3F
        tam_bloco = r.ler("I") if tam_bloco == 0x3F else tam_bloco << 11
        off = r.ler("I" if fl >> 31 & 1 else "Q")
        orig = r.ler("I" if fl >> 30 & 1 else "Q")
        metodo, cifrado, qtd = fl >> 23 & 0x3F, bool(fl >> 22 & 1), fl >> 6 & 0xFFFF
        comp = r.ler("I" if fl >> 29 & 1 else "Q") if metodo else orig
        blocos = []
        inicio = 53 + (4 + 16 * qtd if metodo else 0)
        if qtd == 1 and not cifrado:
            blocos = [(inicio, inicio + comp)]
        else:
            for _ in range(qtd):
                n = r.ler("I")
                blocos.append((inicio, inicio + n))
                inicio += _alinhar(n) if cifrado else n
        return off, comp, orig, self.metodos[metodo], cifrado, blocos, tam_bloco

    def ler(self, e: tuple) -> bytes:
        off, comp, orig, metodo, cifrado, blocos, _ = e
        if cifrado and not self.chave:
            raise PrecisaChave("arquivo criptografado: procure ou informe a chave")

        def pedaco(ini: int, tam: int) -> bytes:
            self.f.seek(off + ini)
            d = self.f.read(_alinhar(tam) if cifrado else tam)
            return (_decifrar(self.chave, d) if cifrado else d)[:tam]

        if not metodo:
            return pedaco(53, orig)
        if metodo not in ("zlib", "gzip"):
            raise NotImplementedError(f"compressão {metodo} não suportada")
        d = b"".join(zlib.decompress(pedaco(a, b - a), 47) for a, b in blocos)
        if len(d) != orig:
            raise ValueError("tamanho descomprimido não confere")
        return d


def _indice_valido(bloco: bytes) -> bool:
    # O índice começa com o ponto de montagem: int32 tamanho + "../../../..."
    return bloco[4:13] == b"../../../" and 0 < struct.unpack_from("<i", bloco)[0] < 4096


# ------------------------------------------------- texturas e sons nos .uexp

_BLOCOS = {"PF_DXT1": ("bc1", 8), "PF_DXT5": ("bc3", 16), "PF_BC4": ("bc4", 8),
           "PF_BC5": ("bc5", 16), "PF_BC7": ("bc7", 16)}
_PIXELS = {"PF_B8G8R8A8": ("RGBA", "BGRA", 4), "PF_G8": ("L", "L", 1)}
_FORMATO = re.compile(rb"(.)\0\0\0(PF_[A-Z0-9a-z_]+)\0", re.S)


def achar_textura(uexp: bytes, ubulk, limite: int):
    """Imagem PIL do maior mip até limite pixels, ou None se não for textura 2D.

    Lê direto o FTexturePlatformData, sem interpretar as propriedades do asset;
    ubulk é uma função que devolve o conteúdo do .ubulk.
    """
    for m in _FORMATO.finditer(uexp):
        formato = m[2].decode()
        if m[1][0] != len(formato) + 1 or m.start() < 12 or formato not in {**_BLOCOS, **_PIXELS}:
            continue
        larg, alt = struct.unpack_from("<ii", uexp, m.start() - 12)
        # Três gerações do formato: UE4 (int32 "bCooked" por mip), UE5.0 e UE5 atual.
        for leitor in (lambda: _mips(uexp, m.end(), larg, alt, 4, formato),
                       lambda: _mips(uexp, m.end(), larg, alt, 0, formato),
                       lambda: _mips_ue5(uexp, m.end(), larg, alt, formato, len(ubulk()))):
            try:
                mips = leitor()
            except (struct.error, ValueError):
                continue
            separados = [x for x in mips if x[4]]
            for l, a, off, tam, separado in mips:
                if max(l, a) > limite and (l, a) != mips[-1][:2]:
                    continue
                if separado:
                    # A posição gravada conta desde um ponto que varia por arquivo: vale a distância até o
                    # primeiro mip, que abre o .ubulk quando ele só tem esta textura.
                    bulk = ubulk()
                    if len(bulk) == sum(x[3] for x in separados) or not all(
                            0 <= x[2] <= len(bulk) - x[3] for x in separados):
                        off -= separados[0][2]
                    dados = bulk[off:off + tam] if off >= 0 else b""
                else:
                    dados = uexp[off:off + tam]
                if len(dados) == tam:
                    return _imagem(dados, l, a, formato)
    return None


def _tamanho_mip(l: int, a: int, formato: str) -> int:
    if formato in _BLOCOS:
        return ((l + 3) // 4) * ((a + 3) // 4) * _BLOCOS[formato][1]
    return l * a * _PIXELS[formato][2]


def _mips(d: bytes, p: int, larg: int, alt: int, cozido: int, formato: str) -> list[tuple]:
    primeiro, qtd = struct.unpack_from("<ii", d, p)
    if not (0 <= primeiro < 20 and 1 <= qtd <= 20 and 0 < larg <= 16384 and 0 < alt <= 16384):
        raise ValueError
    p += 8
    saida = []
    for _ in range(qtd):
        p += cozido
        flags, _n, tam, off = struct.unpack_from("<Iiiq", d, p)
        p += 20
        separado, no_fim = bool(flags & 0x100), bool(flags & 0x1) and not flags & 0x40
        if not separado and not no_fim:
            off, p = p, p + tam
        l, a, _z = struct.unpack_from("<iii", d, p)
        p += 12
        if not (0 < l <= larg and 0 < a <= alt) or tam != _tamanho_mip(l, a, formato):
            raise ValueError
        if not flags & 0x800 and not (no_fim and not separado):  # 0x800: mip opcional, fora do .ubulk
            saida.append((l, a, off, tam, separado))
    if not saida:
        raise ValueError
    return saida


def _mips_ue5(d: bytes, p: int, larg: int, alt: int, formato: str, bulk: int) -> list[tuple]:
    """Cada mip é: índice, [dados, se embutidos], largura, altura, profundidade.

    Os mips fora do .uexp ficam em sequência no .ubulk.
    """
    primeiro, qtd = struct.unpack_from("<ii", d, p)
    if not (0 <= primeiro < 20 and 1 <= qtd <= 20 and 0 < larg <= 16384 and 0 < alt <= 16384):
        raise ValueError
    p += 8
    mips = []
    for i in range(primeiro, primeiro + qtd):
        l, a = max(1, larg >> i), max(1, alt >> i)
        tam = _tamanho_mip(l, a, formato)
        p += 4
        separado = struct.unpack_from("<ii", d, p) == (l, a)
        ini = p
        if not separado:
            p += tam
        if struct.unpack_from("<ii", d, p) != (l, a):
            raise ValueError
        p += 12
        mips.append((l, a, ini, tam, separado))
    # Mips opcionais (.uptnl) vêm primeiro e não estão no .ubulk.
    sobra = sum(m[3] for m in mips if m[4]) - bulk
    saida, off = [], 0
    for l, a, ini, tam, separado in mips:
        if separado and sobra > 0:
            sobra -= tam
            continue
        saida.append((l, a, off if separado else ini, tam, separado))
        off += tam * separado
    if not saida:
        raise ValueError
    return saida


def _imagem(dados: bytes, l: int, a: int, formato: str):
    from PIL import Image
    if formato in _PIXELS:
        modo, bruto, _ = _PIXELS[formato]
        return Image.frombytes(modo, (l, a), dados, "raw", bruto)
    import texture2ddecoder
    rgba = getattr(texture2ddecoder, "decode_" + _BLOCOS[formato][0])(dados, l, a)
    img = Image.frombytes("RGBA", (l, a), rgba, "raw", "BGRA")
    if formato == "PF_BC5":
        return relevo_completo(img)
    return img.getchannel("R") if formato == "PF_BC4" else img


def relevo_completo(img):
    """O BC5 só guarda X e Y do mapa de relevo; o Z (azul) sai deles."""
    import numpy as np
    from PIL import Image
    a = np.array(img.convert("RGB"))
    xy = a[..., :2].astype(np.float32) / 127.5 - 1
    a[..., 2] = np.round((np.sqrt(np.clip(1 - (xy ** 2).sum(-1), 0, 1)) + 1) * 127.5)
    return Image.fromarray(a)


def achar_ogg(d: bytes) -> bytes | None:
    ini = p = d.find(b"OggS")
    if ini < 0:
        return None
    while d[p:p + 4] == b"OggS" and p + 27 <= len(d):
        segs = d[p + 26]
        p += 27 + segs + sum(d[p + 27:p + 27 + segs])
    return d[ini:p] if p <= len(d) else None


# ----------------------------------------- UnrealPak (Oodle e IoStore/.utoc)

def achar_unrealpak() -> Path | None:
    """UnrealPak.exe da Unreal Engine mais nova instalada pela Epic."""
    manifestos = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData"), "Epic/UnrealEngineLauncher/LauncherInstalled.dat")
    pastas = {Path(p) for p in Path("C:/Program Files/Epic Games").glob("UE_*")}
    try:
        for i in json.loads(manifestos.read_text("utf-8"))["InstallationList"]:
            if i["AppName"].startswith("UE_"):
                pastas.add(Path(i["InstallLocation"]))
    except (OSError, ValueError, KeyError):
        pass
    exes = [p / "Engine/Binaries/Win64/UnrealPak.exe" for p in pastas]
    exes = [e for e in exes if e.exists()]
    return max(exes, key=lambda e: [int(n) for n in re.findall(r"\d+", e.parts[-5])], default=None)


class UnrealPak:
    """Extrai um contêiner em lotes, para não precisar do jogo inteiro duas vezes no disco."""

    def __init__(self, exe: Path, arquivo: Path, chaves: list[bytes], pasta: Path):
        self.exe, self.arquivo, self.pasta = exe, arquivo, pasta
        self.extra = []
        chave = None
        if chaves and arquivo.suffix == ".pak":
            with Pak(arquivo, chaves) as p:
                chave = p.chave
        elif chaves:
            chave = chaves[0]
        if chave:
            cripto = pasta / "cripto.json"
            cripto.write_text(json.dumps({"EncryptionKey": {
                "Name": "Embedded", "Guid": "0" * 32, "Key": base64.b64encode(chave).decode()}}))
            self.extra = [f"-cryptokeys={cripto}"]

    def _rodar(self, *args: str) -> str:
        p = subprocess.run([str(self.exe), str(self.arquivo), *args, *self.extra, "-utf8output"],
                           capture_output=True, encoding="utf-8", errors="replace", timeout=3600)
        if p.returncode:
            erro = next((l for l in p.stdout.splitlines() if "Error:" in l), "sem detalhes")
            raise RuntimeError(f"UnrealPak falhou: {erro[-200:]}")
        return p.stdout

    def listar(self) -> dict[str, int]:
        achados = re.findall(r'Display: "([^"<]+)" offset: \d+, size: (\d+) bytes', self._rodar("-List"))
        return {n: int(t) for n, t in achados}

    def lotes(self, arquivos: dict[str, int], limite: int) -> list[tuple[str, int]]:
        """Filtros (com a quantidade de arquivos) que cobrem arquivos sem passar de limite bytes."""
        saida = []

        def dividir(prefixo: str, itens: dict[str, int]):
            if sum(itens.values()) <= limite or len(itens) == 1:
                saida.append((prefixo, len(itens)))
                return
            grupos: dict[str, dict] = {}
            for n, t in itens.items():
                resto = n[len(prefixo):]
                corte = resto.find("/") + 1 or len(resto.split(".")[0])
                grupos.setdefault(prefixo + resto[:max(corte, 1)], {})[n] = t
            if len(grupos) == 1 and prefixo in grupos:
                saida.append((prefixo, len(itens)))
                return
            for p, g in grupos.items():
                dividir(p, g)
        if arquivos:
            dividir("", arquivos)
        return saida

    def extrair(self, prefixo: str, destino: Path) -> None:
        # O filtro compara com o caminho completo, que pode ou não ter "../../../".
        self._rodar("-Extract", str(destino), f"-Filter=*{prefixo.replace('../', '')}*")


# ------------------------------------------------------------ busca da chave

def paks(raiz: Path) -> list[Path]:
    return [raiz] if raiz.is_file() else sorted(raiz.rglob("*.pak"))


def situacao(raiz: Path, chaves: list[bytes]) -> tuple[int, list[Path]]:
    """(total de .pak da Unreal, criptografados que nenhuma das chaves abre)."""
    total, faltam = 0, []
    for p in paks(raiz):
        try:
            with Pak(p, chaves) as pak:
                total += 1
                if not pak.chave and pak.prova():
                    faltam.append(p)
        except (ValueError, OSError):
            continue  # .pak do Chromium e outros formatos
    return total, faltam


def _secoes(exe: bytes):
    pe = struct.unpack_from("<I", exe, 0x3C)[0]
    qtd, opc = struct.unpack_from("<H", exe, pe + 6)[0], struct.unpack_from("<H", exe, pe + 20)[0]
    for i in range(qtd):
        s = pe + 24 + opc + 40 * i
        tam, off = struct.unpack_from("<II", exe, s + 16)
        yield exe[s:s + 8].rstrip(b"\0").decode("latin1"), exe[off:off + tam]


# 8 instruções "mov dword [reg+desloc], imm32" seguidas montam os 32 bytes da chave.
_MOV = rb"(?:\xC7[\x00-\x07].{4}|\xC7[\x40-\x47].{5}|\xC7\x44\x24.{5}|\xC7[\x80-\x87].{8}|\xC7\x84\x24.{8})"
_MOVS = re.compile(_MOV + rb"(?:.{0,8}?" + _MOV + rb"){7}", re.S)
_UM_MOV = re.compile(_MOV, re.S)


def _candidatas_codigo(codigo: bytes):
    pos = 0
    while m := _MOVS.search(codigo, pos):
        imediatos = [x[-4:] for x in _UM_MOV.findall(m.group())]
        if len(imediatos) >= 8:
            yield b"".join(imediatos[:8])
        pos = m.start() + 1


def _candidatas_dados(dados: bytes):
    """Janelas de 32 bytes com cara de aleatórias, alinhadas a 4."""
    import numpy as np
    passo = 1 << 20
    for ini in range(0, len(dados) - 32, passo):
        a = np.frombuffer(dados, np.uint8, count=min(passo + 28, len(dados) - ini) & ~3, offset=ini)
        if len(a) < 32:
            return
        j = np.lib.stride_tricks.sliding_window_view(a, 32)[::4]
        o = np.sort(j, axis=1)
        distintos = (o[:, 1:] != o[:, :-1]).sum(axis=1) + 1
        altos = (j >= 0x80).sum(axis=1)  # exclui textos
        for k in np.flatnonzero((distintos >= 24) & (altos >= 5)):
            yield j[k].tobytes()


def procurar_chave(raiz: Path, pak: Path, progresso=lambda msg: None) -> bytes | None:
    """Procura nos executáveis do jogo a chave que abre pak."""
    with Pak(pak) as p:
        if not (prova := p.prova()):
            return None
        return procurar_em_exes(raiz, pak, prova, progresso)


def procurar_em_exes(raiz: Path, pak: Path, prova, progresso) -> bytes | None:
    """Testa com prova() cada sequência de 32 bytes dos executáveis com cara de chave."""
    exes = [e for e in (raiz if raiz.is_dir() else raiz.parent).rglob("*.exe")
            if e.stat().st_size > 5_000_000 and "Redist" not in e.parts]
    # O executável do mesmo projeto que o .pak vem primeiro.
    exes.sort(key=lambda e: (-len(set(e.parents) & set(pak.parents)), "Shipping" not in e.name))
    for exe in exes:
        secoes = list(_secoes(exe.read_bytes()))
        for rotulo, gerador, alvos in (
                ("código", _candidatas_codigo, [d for n, d in secoes if n == ".text"]),
                ("dados", _candidatas_dados, [d for n, d in secoes if n in (".rdata", ".data")])):
            progresso(f"Procurando em {exe.name} ({rotulo})")
            vistas = set()
            for dados in alvos:
                for c in gerador(dados):
                    if c not in vistas:
                        vistas.add(c)
                        if prova(c):
                            return c
    return None
